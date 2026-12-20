"""A SYNC baseline is built in pieces: no single json.dumps call sees a big
container (a call over millions of elements holds the GIL and freezes the event
loop), the text is never held as one str and again as one bytes, and the cyclic
garbage collector stays out of the way while the state is read. The pieces must
still add up to exactly what one json.dumps call would have produced."""

import asyncio
import gc
import json
import os
import tracemalloc

import pytest

from kedis_python import snapshot
from kedis_python.commands import CommandHandler
from kedis_python.snapshot import encode_state, paused_gc
from kedis_python.store import KedisStore
from test_sync_race import read_snapshot, srv, start_sync  # noqa: F401  (srv is a fixture)
from test_stream_server import serve


@pytest.fixture
def handler(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # no disk wait; "always" has no sync thread
    store = KedisStore(aof_filename="test.aof", appendfsync="always", lru_maxsize=1_000_000)
    yield CommandHandler(store)
    store.shutdown()


def populate(handler, n):
    """Every value type the snapshot knows, `n` elements in each container, a
    stream with two consumer groups and a pending list, and `n` expiring keys."""
    run = handler.execute
    run(["SET", "plain", 'caf\u00e9 "quoted"\n\u2603'])
    run(["SET", "num", "42"])
    run(["EXPIRE", "plain", "1000"])
    if n:
        run(["RPUSH", "l", *[f"i{i}" for i in range(n)]])
        run(["SADD", "s", *[f"m{i}" for i in range(n)]])
        run(["ZADD", "z", *[x for i in range(n) for x in (str(i + 0.5), f"m{i}")]])
        run(["PFADD", "h", *[f"e{i}" for i in range(n)]])
        for i in range(n):
            run(["HSET", "hh", f"field{i}", f"value{i}"])
        for i in range(n):
            run(["XADD", "st", f"{i + 1}-0", "f", f"v{i}"])
        run(["XGROUP", "CREATE", "st", "g1", "0"])
        run(["XGROUP", "CREATE", "st", "g2", "0"])
        run(["XREADGROUP", "GROUP", "g1", "c1", "COUNT", str(n), "STREAMS", "st", ">"])
        run(["XREADGROUP", "GROUP", "g1", "c2", "STREAMS", "st", ">"])
        for i in range(n):
            run(["SET", f"ex{i}", "v"])
            run(["EXPIRE", f"ex{i}", "1000"])
    run(["SET", "last", "x"])


def frame_body(chunks):
    assert chunks[0].startswith(b"A1\nS") and chunks[-1] == b"\n"
    return b"".join(chunks[1:-1])


# --- the pieces add up to exactly what json.dumps would have written ----------------------------


@pytest.mark.parametrize("n", range(0, 10))
def test_pieces_equal_one_json_dumps_at_every_size_around_the_chunk_boundary(handler, monkeypatch, n):
    monkeypatch.setattr(snapshot, "CHUNK_ITEMS", 3)  # n = 0..9: under, at, over, 2x, 2x+1, 3x
    populate(handler, n)
    state = handler.store.get_snapshot_state()
    if n:
        typed = [v for v in state["data"].values() if isinstance(v, dict) and "__type__" in v]
        assert {v["__type__"] for v in typed} == {"deque", "set", "skiplist", "stream", "hll"}
        assert len(state["data"]["hh"]) == n  # a hash: a plain dict, no "__type__"
        groups = state["data"]["st"]["data"]["groups"]
        assert len(groups) == 2 and len(groups[0]["pel"]) == n  # a pending list to split
        assert len(state["expires"]) == n + 1
    assert b"".join(encode_state(state)) == json.dumps(state).encode("utf-8")


def test_pieces_equal_one_json_dumps_with_the_real_chunk_size(handler):
    n = min(snapshot.CHUNK_ITEMS, 20_000) + 800  # every container is cut into two pieces
    populate(handler, n)
    state = handler.store.get_snapshot_state()
    assert b"".join(encode_state(state)) == json.dumps(state).encode("utf-8")


def test_an_empty_store_and_a_value_shape_it_does_not_know_still_encode():
    for state in (
        {"data": {}, "expires": {}},
        {"data": {"k": {"__type__": "future", "data": [1, 2, 3]}, "a": "b"}, "expires": {}},
        {"data": {"k": {"__type__": "set", "data": []}}, "expires": {"k": 1.5}, "extra": [1]},
    ):
        assert b"".join(encode_state(state)) == json.dumps(state).encode("utf-8")


def test_plain_keys_around_typed_values_keep_their_order(handler, monkeypatch):
    monkeypatch.setattr(snapshot, "CHUNK_ITEMS", 2)
    run = handler.execute
    for key in ("a", "b", "c"):
        run(["SET", key, "1"])
    run(["RPUSH", "l1", "x"])
    run(["SET", "d", "1"])
    run(["RPUSH", "l2", "y"])
    run(["SET", "e", "1"])
    state = handler.store.get_snapshot_state()
    wire = b"".join(encode_state(state))
    assert wire == json.dumps(state).encode("utf-8")
    assert list(json.loads(wire)["data"]) == ["a", "b", "c", "l1", "d", "l2", "e"]


@pytest.mark.parametrize("kind", ["set", "deque", "skiplist", "stream", "hll", "other"])
@pytest.mark.parametrize("data", ["abc", 7, None, {"a": 1}, [1, 2], {"entries": 5, "groups": "x"}, {"groups": ["x", 1]}, []])
def test_a_value_that_only_looks_like_a_typed_wrapper_is_written_as_json_dumps_writes_it(kind, data):
    # A client can HSET fields called "__type__" and "data"; the encoder must not
    # trust the shape, or one HSET would make every later SYNC fail.
    state = {"data": {"a": "1", "h": {"__type__": kind, "data": data}, "z": "2"}, "expires": {}}
    wire = b"".join(encode_state(state))
    assert wire == json.dumps(state).encode("utf-8")
    assert json.loads(wire) == state


def test_sync_survives_a_hash_with_wrapper_looking_fields(handler):
    run = handler.execute
    for kind in ("set", "skiplist", "stream", "deque", "hll"):
        run(["HSET", f"h-{kind}", "__type__", kind])
        run(["HSET", f"h-{kind}", "data", "not a list or a dict"])
    state = handler.store.get_snapshot_state()
    body = frame_body(handler.snapshot_chunks())
    assert body == json.dumps(state).encode("utf-8")
    assert json.loads(body)["data"]["h-skiplist"] == {
        "__type__": "hash",
        "data": {"__type__": "skiplist", "data": "not a list or a dict"},
    }  # marked as a hash, so a reader does not take it for a sorted set


def test_a_big_hash_is_cut_into_slices(handler, monkeypatch):
    n = 50_000
    handler.store._data["big-hash"] = {f"field-{i:08d}": f"value-{i:08d}" for i in range(n)}
    sizes = []
    real_dumps = json.dumps

    def spy(obj, *args, **kwargs):
        text = real_dumps(obj, *args, **kwargs)
        sizes.append(len(text))
        return text

    monkeypatch.setattr(json, "dumps", spy)
    body = frame_body(handler.snapshot_chunks())
    assert len(body) > 1_500_000  # a 50,000-field hash ...
    assert max(sizes) < 1_000_000  # ... is never one json.dumps call
    assert len(json.loads(body)["data"]["big-hash"]) == n


# --- the frame ------------------------------------------------------------------------------------


def test_the_frame_has_the_right_length_and_holds_the_state(handler):
    populate(handler, 50)
    chunks = handler.snapshot_chunks()
    body = frame_body(chunks)
    assert chunks[0] == b"A1\n" + b"S%d\n" % len(body)
    assert handler.snapshot_bytes() == b"".join(chunks)
    assert json.loads(body) == json.loads(json.dumps(handler.store.get_snapshot_state()))


# --- no call sees a big container ------------------------------------------------------------------


def test_no_single_json_dumps_call_covers_a_big_container(handler, monkeypatch):
    n = 50_000
    run = handler.execute
    run(["RPUSH", "l", *[f"item-{i:010d}-abcdefgh" for i in range(n)]])
    run(["SADD", "s", *[f"member-{i:010d}-abcdef" for i in range(n)]])
    run(["ZADD", "z", *[x for i in range(n) for x in (str(i), f"member-{i:010d}")]])
    for i in range(n):
        run(["XADD", "st", f"{i + 1}-0", "field", f"value-{i:08d}"])
    sizes = []
    real_dumps = json.dumps

    def spy(obj, *args, **kwargs):
        text = real_dumps(obj, *args, **kwargs)
        sizes.append(len(text))
        return text

    monkeypatch.setattr(json, "dumps", spy)
    wire = handler.snapshot_bytes()
    assert len(wire) > 4_000_000  # the whole baseline is big ...
    assert max(sizes) < 1_000_000  # ... but no call produced more than a slice of it


def test_every_container_inside_a_typed_value_is_cut_up(handler, monkeypatch):
    monkeypatch.setattr(snapshot, "CHUNK_ITEMS", 100)
    populate(handler, 3000)
    handler.execute(["DEL", "h"])  # a HyperLogLog is one fixed-size string, not a container
    sizes = []
    real_dumps = json.dumps

    def spy(obj, *args, **kwargs):
        text = real_dumps(obj, *args, **kwargs)
        sizes.append(len(text))
        return text

    monkeypatch.setattr(json, "dumps", spy)
    encode_state(handler.store.get_snapshot_state())
    # 100 elements, each under 100 characters, per call. Every container here (list, set,
    # sorted set, expiry map, stream entries, a group's 3000-entry pending list) is over
    # 10,000 characters when written whole.
    assert max(sizes) < 100 * 100


def test_many_plain_keys_are_written_in_runs_not_one_call_each_or_all_at_once(handler, monkeypatch):
    monkeypatch.setattr(snapshot, "CHUNK_ITEMS", 3)
    for i in range(30):
        handler.execute(["SET", f"key{i:02d}", "value"])
    sizes = []
    real_dumps = json.dumps

    def spy(obj, *args, **kwargs):
        text = real_dumps(obj, *args, **kwargs)
        sizes.append(len(text))
        return text

    monkeypatch.setattr(json, "dumps", spy)
    encode_state(handler.store.get_snapshot_state())
    assert max(sizes) < 3 * 20  # three `"keyNN": "value", ` pairs at most
    assert sum(1 for n in sizes if n > 20) >= 10  # and in runs: 30 keys / 3, not 30 calls of one


def test_big_elements_get_short_slices_not_the_element_count_limit(handler, monkeypatch):
    for i in range(200):
        handler.execute(["RPUSH", "l", f"{i:03d}" + "x" * 100_000])
    for i in range(60):
        handler.execute(["SET", f"blob{i}", "y" * 100_000])  # plain values count by size too
    sizes = []
    real_dumps = json.dumps

    def spy(obj, *args, **kwargs):
        text = real_dumps(obj, *args, **kwargs)
        sizes.append(len(text))
        return text

    monkeypatch.setattr(json, "dumps", spy)
    wire = handler.snapshot_bytes()
    assert len(wire) > 25_000_000  # 20 MB of list elements and 6 MB of plain values
    assert max(sizes) < 2 * snapshot.TARGET_CHARS  # about 256 KB a call, not 8192 elements of 100 KB


# --- memory ---------------------------------------------------------------------------------------------


MEMORY_PROBE = """
import os, sys, tracemalloc
os.fsync = lambda fd: None
from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore
store = KedisStore(aof_filename="probe.aof", appendfsync="always", lru_maxsize=1_000_000)
handler = CommandHandler(store)
handler.execute(["RPUSH", "l", *[f"item-{i:010d}-abcdefgh" for i in range(100_000)]])
tracemalloc.start()
chunks = handler.snapshot_chunks()
peak = tracemalloc.get_traced_memory()[1]
print(peak, sum(map(len, chunks)))
store.shutdown()
"""


def test_building_the_frame_does_not_keep_the_text_twice(tmp_path):
    # A fresh process: tracemalloc counts every thread, and other tests leave some running.
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-c", MEMORY_PROBE], cwd=tmp_path, capture_output=True, text=True, timeout=120
    )
    assert out.returncode == 0, out.stderr
    peak, size = map(int, out.stdout.split())
    assert size > 2_000_000
    # Measured peak over frame size: 1.46x on 3.12 and 3.13, 1.65x on 3.10 and 3.11. Holding the
    # text as one str and then one bytes peaks at 2.3x on 3.12 and 2.9x on 3.10 and 3.11; 2.0x
    # sits between the two on every version.
    assert peak < 2.0 * size


# --- the garbage collector ----------------------------------------------------------------------------


def test_an_element_bigger_than_a_slice_is_still_written_whole(monkeypatch):
    # One element can be bigger than the 256 KB a slice aims at: the encoder must take
    # it whole and move on, not stall on a slice of nothing. A guard stops a stalled
    # encoder after a few thousand pieces instead of letting it fill the memory.
    big = "x" * (2 * snapshot.TARGET_CHARS)
    state = {
        "data": {
            "l": {"__type__": "deque", "data": [big, "a", big, big, "b"]},
            "h": {"f": big, "g": "1", "h": big},
            "s": big,
        },
        "expires": {"l": 1.5},
    }
    calls = 0
    real_add = snapshot._Out.add

    def counted(self, text):
        nonlocal calls
        calls += 1
        assert calls < 5_000, "the encoder is not making progress"
        real_add(self, text)

    monkeypatch.setattr(snapshot._Out, "add", counted)
    assert b"".join(encode_state(state)) == json.dumps(state).encode("utf-8")


def test_the_state_is_freed_before_the_collector_comes_back(handler, monkeypatch):
    # Reading the state allocates a lot of small objects the collector would scan; the
    # copy has to be gone when it is switched back on, or the first pass walks all of it.
    import contextlib
    import weakref

    from kedis_python import commands as commands_module

    class State(dict):  # a dict that can be weakly referenced
        pass

    populate(handler, 5)
    refs = []
    real_state = handler.store.get_snapshot_state

    def state():
        made = State(real_state())
        refs.append(weakref.ref(made))
        return made

    monkeypatch.setattr(handler.store, "get_snapshot_state", state)
    freed = []
    real_pause = commands_module.paused_gc

    @contextlib.contextmanager
    def watched():
        with real_pause():
            yield
        freed.append(refs[0]() is None)  # the collector is back on: is the copy gone?

    monkeypatch.setattr(commands_module, "paused_gc", watched)
    handler.snapshot_chunks()
    assert freed == [True]


def test_the_collector_is_off_while_the_state_is_read_and_back_on_after(handler, monkeypatch):
    seen = []
    real = handler.store.get_snapshot_state

    def state():
        seen.append(gc.isenabled())
        return real()

    monkeypatch.setattr(handler.store, "get_snapshot_state", state)
    assert gc.isenabled()
    handler.snapshot_bytes()
    assert seen == [False]
    assert gc.isenabled()


def test_a_collector_that_was_off_stays_off(handler):
    gc.disable()
    try:
        handler.snapshot_chunks()
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_the_collector_comes_back_when_reading_the_state_fails(handler, monkeypatch):
    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(handler.store, "get_snapshot_state", boom)
    with pytest.raises(RuntimeError):
        handler.snapshot_chunks()
    assert gc.isenabled()
    with pytest.raises(ValueError):
        with paused_gc():
            raise ValueError
    assert gc.isenabled()


# --- the SYNC path ---------------------------------------------------------------------------------------


def test_sync_sends_the_baseline_in_pieces_and_the_follower_gets_all_of_it(srv, monkeypatch):
    def not_this(*_):
        raise AssertionError("SYNC must not build the baseline as one bytes object")

    monkeypatch.setattr(srv.global_handler, "snapshot_bytes", not_this)

    async def scenario(connect, errors):
        w = await connect()
        await w.call("RPUSH", "l", *[f"i{i}" for i in range(20_000)])
        await w.call("SET", "k", "v")
        f = await start_sync(connect)
        snap = await asyncio.wait_for(read_snapshot(f), 20)
        assert snap["l"]["data"] == [f"i{i}" for i in range(20_000)]
        assert snap["k"] == "v"
        await w.call("SET", "after", "1")  # the live stream follows the baseline
        await asyncio.sleep(0.3)
        assert b"after" in await asyncio.wait_for(f.r.read(1 << 16), 5)

    assert serve(srv, scenario) == []
