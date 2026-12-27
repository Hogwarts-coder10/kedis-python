"""LLEN, LINDEX, LSET, LTRIM, LINSERT and LREM."""

import asyncio

import pytest

from test_hash_commands import make, run  # noqa: F401 (fixture)
from test_stream_groups_server import FakeFollower, srv  # noqa: F401 (fixture)
from test_stream_server import serve


@pytest.fixture
def h(make):  # noqa: F811
    handler = make()
    run(handler, "RPUSH l a b a c a")
    return handler


def items(h):
    return run(h, "LRANGE l 0 -1")


def test_len_and_index(h):
    assert run(h, "LLEN l") == 5 and run(h, "LLEN no") == 0
    assert run(h, "LINDEX l 0") == "a" and run(h, "LINDEX l -2") == "c"
    for line in ("LINDEX l 5", "LINDEX l -6", "LINDEX no 0"):
        assert run(h, line) is None


def test_lset(h):
    assert run(h, "LSET l 1 B") == "OK" and run(h, "LSET l -1 Z") == "OK"
    assert items(h) == ["a", "B", "a", "c", "Z"]
    assert "out of range" in run(h, "LSET l 5 x")
    assert "out of range" in run(h, "LSET l -6 x")
    assert "no such key" in run(h, "LSET no 0 x")


@pytest.mark.parametrize(
    "start, stop",
    [(s, t) for s in (-9, -5, -2, 0, 1, 4, 5, 9) for t in (-9, -5, -2, 0, 1, 4, 5, 9)],
)
def test_ltrim_keeps_what_lrange_shows(h, start, stop):
    size = 5
    low = max(start + size, 0) if start < 0 else start
    high = stop + size if stop < 0 else min(stop, size - 1)
    expected = ["a", "b", "a", "c", "a"][low : high + 1] if low <= high else []
    assert run(h, f"LTRIM l {start} {stop}") == "OK"
    assert items(h) == expected
    assert ("l" in h.store._data) == bool(expected)


@pytest.mark.parametrize(
    "line, reply, expected",
    [
        ("LINSERT l BEFORE a x", 6, ["x", "a", "b", "a", "c", "a"]),
        ("LINSERT l after c x", 6, ["a", "b", "a", "c", "x", "a"]),
        ("LINSERT l BEFORE zz x", -1, ["a", "b", "a", "c", "a"]),
        ("LREM l 0 a", 3, ["b", "c"]),
        ("LREM l 2 a", 2, ["b", "c", "a"]),
        ("LREM l -2 a", 2, ["a", "b", "c"]),
        ("LREM l 9 a", 3, ["b", "c"]),
        ("LREM l -9223372036854775808 a", 3, ["b", "c"]),
        ("LREM l 1 zz", 0, ["a", "b", "a", "c", "a"]),
    ],
)
def test_insert_and_remove(h, line, reply, expected):
    assert run(h, line) == reply
    assert items(h) == expected


def test_missing_key_is_not_created(h):
    assert run(h, "LINSERT no BEFORE a x") == 0 == run(h, "LREM no 0 a")
    assert run(h, "LTRIM no 0 1") == "OK"
    assert "no" not in h.store._data


@pytest.mark.parametrize("empty", ["LTRIM l 1 0", "LREM l 0 v"])
def test_emptying_drops_the_expiry_now_and_after_restart(make, empty):  # noqa: F811
    h = make()
    run(h, "RPUSH l v v")
    run(h, "EXPIRE l 1000")
    run(h, empty)
    assert "l" not in h.store._data and "l" not in h.store._expires
    again = make()
    assert "l" not in again.store._data and "l" not in again.store._expires


def test_replay_and_compaction(h, make):  # noqa: F811
    for line in ("LSET l -1 last", "LINSERT l AFTER b BEFORE", "LREM l -1 a",
                 "LTRIM l 1 -1", "LSET l 0 first"):  # fmt: skip
        run(h, line)
    h.execute(["LINSERT", "l", "BEFORE", "first", "two words"])
    expected = items(h)
    again = make()
    assert items(again) == expected
    assert again.store.compact_aof()
    assert items(make()) == expected


@pytest.mark.parametrize(
    "line",
    ["LLEN s", "LINDEX s 0", "LSET s 0 x", "LTRIM s 0 1", "LINSERT s BEFORE a x",
     "LREM s 0 a"],  # fmt: skip
)
def test_wrong_type(h, line):
    run(h, "SET s v")
    assert "WRONGTYPE" in run(h, line)
    assert run(h, "GET s") == "v"


@pytest.mark.parametrize(
    "line, message",
    [
        ("LLEN", "wrong number"),
        ("LINDEX l x", "not an integer"),
        ("LSET l 0", "wrong number"),
        ("LTRIM l 0 x", "not an integer"),
        ("LINSERT l NEXT a x", "syntax error"),
        ("LINSERT l BEFORE a", "wrong number"),
        ("LREM l x a", "not an integer"),
    ],
)
def test_bad_arguments(h, line, message):
    assert message in run(h, line)
    assert items(h) == ["a", "b", "a", "c", "a"]


def test_followers_and_replicas(srv):  # noqa: F811
    writes = [("LSET", "rl", "0", "z"), ("LINSERT", "rl", "AFTER", "z", "y"),
              ("LREM", "rl", "0", "y"), ("LTRIM", "rl", "0", "0")]  # fmt: skip

    async def scenario(connect, errors):
        c = await connect()
        await c.call("RPUSH", "rl", "a", "b")
        follower = FakeFollower()
        srv.connected_replicas.append(follower)
        try:
            for command in writes:
                await c.call(*command)
            await asyncio.sleep(0.1)
        finally:
            srv.connected_replicas.remove(follower)
        assert follower.commands() == [list(command) for command in writes]
        srv.server_role = "replica"
        try:
            for command in writes:
                assert "EREADONLY" in await c.call(*command)
        finally:
            srv.server_role = "master"

    assert serve(srv, scenario) == []
