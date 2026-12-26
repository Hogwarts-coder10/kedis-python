"""SISMEMBER, SCARD, SINTER, SUNION, SDIFF and SPOP."""

import asyncio

import pytest

from test_hash_commands import make, run  # noqa: F401 (fixture)
from test_stream_groups_server import FakeFollower, srv  # noqa: F401 (fixture)
from test_stream_server import serve


@pytest.fixture
def h(make):  # noqa: F811
    handler = make()
    run(handler, "SADD a 1 2 3")
    run(handler, "SADD b 2 3 4")
    run(handler, "SADD c 3")
    return handler


def test_member_and_count(h):
    assert run(h, "SISMEMBER a 1") == 1 and run(h, "SISMEMBER a 9") == 0
    assert run(h, "SCARD a") == 3
    assert run(h, "SCARD no") == 0 == run(h, "SISMEMBER no 1")


@pytest.mark.parametrize(
    "line, expected",
    [
        ("SINTER a", ["1", "2", "3"]),
        ("SINTER a b c", ["3"]),
        ("SINTER a no", []),
        ("SUNION a b no", ["1", "2", "3", "4"]),
        ("SDIFF a b", ["1"]),
        ("SDIFF a c no", ["1", "2"]),
        ("SDIFF no a", []),
    ],
)
def test_combine(h, line, expected):
    assert sorted(run(h, line)) == expected
    assert h.store._data["a"] == {"1", "2", "3"}  # sources are never changed


def test_spop_one(h):
    member = run(h, "SPOP a")
    assert member in {"1", "2", "3"} and h.store._data["a"] == {"1", "2", "3"} - {member}
    assert run(h, "SPOP no") is None


def test_spop_count(h):
    assert run(h, "SPOP a 0") == []
    got = run(h, "SPOP a 2")
    assert len(set(got)) == 2
    assert len(run(h, "SPOP a 99")) == 1
    assert "a" not in h.store._data and "a" not in h.store._lru_tracker
    assert run(h, "SPOP a 1") == []


def test_replay_and_compaction_keep_the_same_members(h, make):  # noqa: F811
    run(h, "SADD big " + " ".join(map(str, range(100))))
    run(h, "SPOP big 40")
    run(h, "SPOP big")
    expected = {k: set(v) for k, v in h.store._data.items()}
    again = make()
    assert again.store._data == expected
    assert again.store.compact_aof()
    assert make().store._data == expected


@pytest.mark.parametrize("empty", ["SPOP k 9", "SREM k x", "LPOP l", "RPOP l"])
def test_an_emptied_key_keeps_no_expiry_after_restart(make, empty):  # noqa: F811
    h = make()
    run(h, "SADD k x")
    run(h, "RPUSH l x")
    key = empty.split()[1]
    run(h, f"EXPIRE {key} 1000")
    run(h, empty)
    again = make()
    assert key not in again.store._expires


@pytest.mark.parametrize(
    "line",
    ["SISMEMBER s x", "SCARD s", "SINTER s", "SINTER no s", "SUNION a s", "SDIFF a s",
     "SPOP s", "SPOP s 1"],  # fmt: skip
)
def test_wrong_type(h, line):
    run(h, "SET s v")
    assert "WRONGTYPE" in run(h, line)


@pytest.mark.parametrize(
    "line, message",
    [
        ("SISMEMBER a", "wrong number"),
        ("SCARD a b", "wrong number"),
        ("SINTER", "wrong number"),
        ("SPOP a 1 2", "wrong number"),
        ("SPOP a -1", "must be positive"),
        ("SPOP a x", "must be positive"),
    ],
)
def test_bad_arguments(h, line, message):
    assert message in run(h, line)
    assert len(h.store._data["a"]) == 3


def test_followers_are_told_which_members_went(srv):  # noqa: F811
    async def scenario(connect, errors):
        c = await connect()
        await c.call("SADD", "rs", "x", "y", "z")
        follower = FakeFollower()
        srv.connected_replicas.append(follower)
        try:
            one = await c.call("SPOP", "rs")
            assert await c.call("SPOP", "nothing") is None
            assert await c.call("MULTI")
            await c.call("SPOP", "rs", "5")
            (rest,) = await c.call("EXEC")
            await asyncio.sleep(0.1)
        finally:
            srv.connected_replicas.remove(follower)
        sent = [t for t in follower.commands() if t[0] != "TXBATCH"]
        assert [t[:2] for t in sent] == [["SREM", "rs"]] * 2
        assert sent[0][2:] == [one] and sorted(sent[1][2:]) == sorted(rest)

        srv.server_role = "replica"
        try:
            assert "EREADONLY" in await c.call("SPOP", "rs")
        finally:
            srv.server_role = "master"

    assert serve(srv, scenario) == []
