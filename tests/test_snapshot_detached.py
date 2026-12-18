"""A SYNC baseline is copied under the engine lock and encoded after it is let go,
so reads are not held up while a big snapshot is written out. The copy must be
detached from the store: what the commands do after the lock is released may not
show up in it, or break its encoding."""

import asyncio
import json
import threading

import pytest

from kedis_python import commands as commands_module
from kedis_python.snapshot import paused_gc
from test_snapshot_chunks import frame_body, handler, populate  # noqa: F401  (handler is a fixture)
from test_stream_server import serve
from test_sync_race import read_snapshot, read_stream, srv, start_sync, times  # noqa: F401


def hook_encode(monkeypatch, before):
    """Runs `before()` at the start of every encode, the point where the lock is let go."""
    real = commands_module.encode_state

    def encode(state):
        before()
        return real(state)

    monkeypatch.setattr(commands_module, "encode_state", encode)


def test_the_lock_is_held_for_the_copy_and_not_for_the_encoding(handler, monkeypatch):
    seen = {}
    real_state = handler.store.get_snapshot_state

    def state():
        seen["copy"] = handler._engine_lock.locked()
        return real_state()

    monkeypatch.setattr(handler.store, "get_snapshot_state", state)
    hook_encode(monkeypatch, lambda: seen.update(encode=handler._engine_lock.locked()))
    populate(handler, 5)
    handler.snapshot_chunks()
    assert seen == {"copy": True, "encode": False}


def test_a_read_is_answered_while_the_snapshot_is_being_encoded(handler, monkeypatch):
    populate(handler, 5)
    encoding, release = threading.Event(), threading.Event()

    def hold():
        encoding.set()
        assert release.wait(10)

    hook_encode(monkeypatch, hold)
    snapshot = threading.Thread(target=handler.snapshot_chunks)
    snapshot.start()
    try:
        assert encoding.wait(10)
        answers = []
        reader = threading.Thread(target=lambda: answers.append(handler.execute(["GET", "num"])))
        reader.start()
        reader.join(5)  # the lock is free: the read does not wait for the encoding
        assert not reader.is_alive()
        assert answers == ["42"]
    finally:
        release.set()
        snapshot.join(10)


def test_the_baseline_is_the_state_at_the_copy_not_at_the_encoding(handler, monkeypatch):
    populate(handler, 6)
    run = handler.execute
    expected = json.loads(json.dumps(handler.store.get_snapshot_state()))

    def change_everything():  # after the copy, before the encoding
        run(["SET", "plain", "changed"])
        run(["SET", "new", "1"])
        run(["EXPIRE", "num", "5"])
        run(["EXPIRE", "plain", "7"])
        run(["HSET", "hh", "field0", "other"])
        run(["HSET", "hh", "added", "1"])
        run(["ZADD", "z", "99", "m0"])
        run(["ZADD", "z", "1", "extra"])
        run(["SADD", "s", "extra"])
        run(["RPUSH", "l", "extra"])
        run(["XADD", "st", "99-0", "f", "extra"])
        run(["DEL", "hh"])

    hook_encode(monkeypatch, change_everything)
    body = json.loads(frame_body(handler.snapshot_chunks()))
    assert body == expected


def test_the_state_shares_no_dict_with_the_store(handler):
    populate(handler, 3)
    state = handler.store.get_snapshot_state()
    assert state["expires"] == handler.store._expires
    assert state["expires"] is not handler.store._expires
    assert state["data"]["hh"] == handler.store._data["hh"]  # a hash
    assert state["data"]["hh"] is not handler.store._data["hh"]
    members = handler.store._data["z"].member_map  # a sorted set
    assert state["data"]["z"]["data"] == members
    assert state["data"]["z"]["data"] is not members


def test_overlapping_pauses_leave_the_collector_as_it_was():
    import gc

    assert gc.isenabled()
    with paused_gc():
        with paused_gc():
            assert not gc.isenabled()
        assert not gc.isenabled()  # the outer block is still running
    assert gc.isenabled()

    first_in, second_in, first_out = threading.Event(), threading.Event(), threading.Event()

    def first():
        with paused_gc():
            first_in.set()
            second_in.wait(5)

    def second():
        first_in.wait(5)
        with paused_gc():
            second_in.set()
            first_out.wait(0.3)  # the first has left; the second's pause still holds
            assert not gc.isenabled()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert gc.isenabled()


def test_sync_answers_reads_during_the_encoding_and_still_sends_every_write_once(srv, monkeypatch):
    encoding, release = threading.Event(), threading.Event()
    real = commands_module.encode_state

    def encode(state):
        encoding.set()
        assert release.wait(15)
        return real(state)

    monkeypatch.setattr(commands_module, "encode_state", encode)

    async def scenario(connect, errors):
        w, r = await connect(), await connect()
        await w.call("SET", "before", "1")
        f = await start_sync(connect)
        while not encoding.is_set():
            await asyncio.sleep(0.01)
        assert await asyncio.wait_for(r.call("GET", "before"), 3) == "1"  # a read does not wait
        write = asyncio.create_task(w.call("SET", "during", "1"))
        await asyncio.sleep(0.4)
        assert not write.done()  # a write still waits for the SYNC barrier
        release.set()
        snap = await read_snapshot(f)
        await asyncio.wait_for(write, 10)
        stream = await read_stream(f)
        assert times(snap, stream, "before") == 1
        assert times(snap, stream, "during") == 1

    assert serve(srv, scenario) == []
