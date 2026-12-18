"""A joining follower's baseline is built while writes go on. The writes made
meanwhile are queued for it, in the order they were applied, and sent right after the
baseline: each reaches it exactly once. The queue is bounded by MAX_SYNC_BACKLOG."""

import asyncio
import threading

from kedis_python import commands as commands_module
from test_stream_server import serve
from test_sync_race import read_snapshot, read_stream, srv, start_sync, times  # noqa: F401


def hold_encoding(monkeypatch):
    """Makes every encode wait for `release`, and says when one has started."""
    encoding, release = threading.Event(), threading.Event()
    real = commands_module.encode_state

    def encode(state):
        encoding.set()
        assert release.wait(20)
        return real(state)

    monkeypatch.setattr(commands_module, "encode_state", encode)
    return encoding, release


async def until(flag):
    for _ in range(1000):
        if flag.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never reached")


def test_writes_made_during_the_build_reach_the_follower_once_and_in_order(srv, monkeypatch):
    encoding, release = hold_encoding(monkeypatch)

    async def scenario(connect, errors):
        w = await connect()
        await w.call("SET", "before", "1")
        f = await start_sync(connect)
        await until(encoding)
        for i in range(20):  # none of these waits for the baseline
            assert await asyncio.wait_for(w.call("SET", f"during{i}", "1"), 3) == "OK"
        assert len(srv.joining_followers) == 1 and srv.connected_replicas == []
        release.set()
        snap = await read_snapshot(f)
        await w.call("SET", "after", "1")
        stream = await read_stream(f)
        assert times(snap, stream, "before") == 1
        for i in range(20):
            assert times(snap, stream, f"during{i}") == 1
            assert f"during{i}" not in snap  # taken before them: they come down the stream
        assert times(snap, stream, "after") == 1
        sent = [c[1] for c in stream if c[0] == "SET"]
        assert sent == [f"during{i}" for i in range(20)] + ["after"]  # in the order applied
        assert srv.joining_followers == [] and len(srv.connected_replicas) == 1

    assert serve(srv, scenario) == []


def test_a_transaction_made_during_the_build_arrives_whole_after_the_baseline(srv, monkeypatch):
    encoding, release = hold_encoding(monkeypatch)

    async def scenario(connect, errors):
        w = await connect()
        f = await start_sync(connect)
        await until(encoding)
        await w.call("MULTI")
        await w.call("RPUSH", "l", "1")
        await w.call("RPUSH", "l", "2")
        await asyncio.wait_for(w.call("EXEC"), 3)
        release.set()
        snap = await read_snapshot(f)
        stream = await read_stream(f)
        assert "l" not in snap
        assert [c for c in stream if c[0] in ("TXBATCH", "RPUSH")] == [
            ["TXBATCH", "2"],
            ["RPUSH", "l", "1"],
            ["RPUSH", "l", "2"],
        ]

    assert serve(srv, scenario) == []


class RecordingList(list):
    """connected_replicas, remembering everything that was ever put in it."""

    def __init__(self):
        super().__init__()
        self.ever = []

    def append(self, item):
        self.ever.append(item)
        super().append(item)


def test_a_follower_over_the_backlog_limit_is_dropped_and_can_sync_again(srv, monkeypatch):
    monkeypatch.setattr(srv, "MAX_SYNC_BACKLOG", 2048)
    live = RecordingList()
    monkeypatch.setattr(srv, "connected_replicas", live)
    encoding, release = hold_encoding(monkeypatch)

    async def scenario(connect, errors):
        w = await connect()
        f = await start_sync(connect)
        await until(encoding)
        for i in range(10):
            assert await asyncio.wait_for(w.call("SET", f"big{i}", "x" * 500), 3) == "OK"
        assert srv.joining_followers[0].overflowed  # over 2,048 bytes: dropped, queue freed
        assert srv.joining_followers[0].backlog == []
        release.set()
        assert await asyncio.wait_for(f.r.read(), 10) == b""  # its connection was closed
        for _ in range(100):
            if not srv.joining_followers:
                break
            await asyncio.sleep(0.05)
        assert srv.joining_followers == [] and srv.connected_replicas == []
        assert live.ever == []  # it was never made a live follower, not even briefly
        assert await w.call("SET", "k", "v") == "OK"  # the master is unharmed
        g = await start_sync(connect)  # and a new SYNC works: the writes are now in its baseline
        snap = await read_snapshot(g)
        assert all(f"big{i}" in snap for i in range(10))

    assert serve(srv, scenario) == []


def test_a_follower_that_leaves_while_joining_is_forgotten(srv, monkeypatch):
    encoding, release = hold_encoding(monkeypatch)

    async def scenario(connect, errors):
        w = await connect()
        f = await start_sync(connect)
        await until(encoding)
        assert len(srv.joining_followers) == 1
        f.close()
        assert await asyncio.wait_for(w.call("SET", "k", "v"), 3) == "OK"
        release.set()
        for _ in range(100):
            if not srv.joining_followers:
                break
            await asyncio.sleep(0.05)
        assert srv.joining_followers == []
        assert await w.call("SET", "k2", "v") == "OK"

    assert serve(srv, scenario) == []


def test_two_followers_joining_together_each_get_every_write_once(srv, monkeypatch):
    encoding, release = hold_encoding(monkeypatch)

    async def scenario(connect, errors):
        w = await connect()
        await w.call("SET", "before", "1")
        f1 = await start_sync(connect)
        await until(encoding)
        await w.call("SET", "mid", "1")  # queued for the first follower only
        f2 = await start_sync(connect)
        for _ in range(200):
            if len(srv.joining_followers) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(srv.joining_followers) == 2  # the second froze while the first was building
        await w.call("SET", "late", "1")
        release.set()
        for f in (f1, f2):
            snap = await read_snapshot(f)
            stream = await read_stream(f)
            for key in ("before", "mid", "late"):
                assert times(snap, stream, key) == 1, (key, snap, stream)

    assert serve(srv, scenario) == []


def test_a_sync_that_fails_before_the_copy_frees_the_barrier(srv, monkeypatch):
    def boom(copied=None):
        raise RuntimeError("no snapshot today")

    monkeypatch.setattr(srv.global_handler, "snapshot_chunks", boom)

    async def scenario(connect, errors):
        w = await connect()
        f = await start_sync(connect)
        await asyncio.wait_for(f.r.read(), 10)  # the handler failed; the connection is closed
        assert await asyncio.wait_for(w.call("SET", "k", "v"), 3) == "OK"
        assert srv.joining_followers == [] and not srv.replication_barrier.syncing

    serve(srv, scenario)


def test_the_flag_sets_the_limit_and_defaults_to_64_mib(srv, monkeypatch):
    import pytest

    from kedis_python import settings

    assert srv.MAX_SYNC_BACKLOG == 64 * 1024 * 1024
    monkeypatch.setattr(srv, "MAX_SYNC_BACKLOG", srv.MAX_SYNC_BACKLOG)  # put back afterwards
    settings.parse_and_apply(["--max-sync-backlog", "8MiB"])
    assert srv.MAX_SYNC_BACKLOG == 8 * 1024 * 1024
    with pytest.raises(SystemExit):
        settings.parse_and_apply(["--max-sync-backlog", "0"])
