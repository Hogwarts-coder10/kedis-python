"""HDEL, HLEN, HEXISTS, HMGET, HKEYS, HVALS and HINCRBY."""

import asyncio

import pytest

from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore
from test_stream_groups_server import FakeFollower, srv  # noqa: F401 (fixture)
from test_stream_server import serve

MAX, MIN = 2**63 - 1, -(2**63)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stores = []

    def build():
        for s in stores:
            s.shutdown()
        stores.append(KedisStore(aof_filename="test.aof", appendfsync="always"))
        return CommandHandler(stores[-1])

    yield build
    for s in stores:
        s.shutdown()


@pytest.fixture
def h(make):
    handler = make()
    for field, value in (("a", "1"), ("b", "two words"), ("c", "3")):
        handler.execute(["HSET", "h", field, value])
    return handler


def run(h, line):
    return h.execute(line.split())


def test_reads(h):
    assert run(h, "HLEN h") == 3
    assert run(h, "HEXISTS h a") == 1 and run(h, "HEXISTS h z") == 0
    assert run(h, "HMGET h c z a") == ["3", None, "1"]
    assert run(h, "HKEYS h") == ["a", "b", "c"]
    assert run(h, "HVALS h") == ["1", "two words", "3"]


def test_reads_of_a_missing_key(h):
    assert run(h, "HLEN no") == 0 and run(h, "HEXISTS no a") == 0
    assert run(h, "HMGET no a b") == [None, None]
    assert run(h, "HKEYS no") == [] == run(h, "HVALS no")
    assert "no" not in h.store._data


def test_hdel_counts_only_what_it_removed(h):
    assert run(h, "HDEL h a a z") == 1
    assert run(h, "HDEL h z") == 0 and run(h, "HDEL no a") == 0
    assert run(h, "HKEYS h") == ["b", "c"]


def test_deleting_the_last_field_removes_the_key_and_its_ttl(h):
    run(h, "EXPIRE h 100")
    assert run(h, "HDEL h a b c") == 3
    assert "h" not in h.store._data and "h" not in h.store._expires
    assert "h" not in h.store._lru_tracker


def test_hincrby(h):
    assert run(h, "HINCRBY h a 5") == 6
    assert run(h, "HINCRBY h a -10") == -4
    assert run(h, "HINCRBY h new 2") == 2
    assert run(h, "HINCRBY fresh f -1") == -1
    assert run(h, "HGET h a") == "-4"


def test_hincrby_keeps_the_ttl(h):
    run(h, "EXPIRE h 100")
    run(h, "HINCRBY h a 1")
    assert "h" in h.store._expires


@pytest.mark.parametrize("value", ["two words", "1.5", "+1", "01", " 1", "1_000", str(MAX + 1)])
def test_hincrby_refuses_a_value_that_is_not_an_integer(h, value):
    h.execute(["HSET", "h", "x", value])
    assert "hash value is not an integer" in run(h, "HINCRBY h x 1")
    assert h.store._data["h"]["x"] == value


@pytest.mark.parametrize("amount", ["x", "1.5", "+1", str(MAX + 1), "9" * 5000])
def test_hincrby_refuses_a_bad_increment_without_creating_the_key(h, amount):
    assert "not an integer" in run(h, f"HINCRBY new f {amount}")
    assert "new" not in h.store._data


@pytest.mark.parametrize("start, step", [(MAX, 1), (MIN, -1)])
def test_hincrby_overflow(h, start, step):
    h.execute(["HSET", "h", "n", str(start)])
    assert "would overflow" in run(h, f"HINCRBY h n {step}")
    assert run(h, "HGET h n") == str(start)


@pytest.mark.parametrize(
    "line",
    ["HDEL s f", "HLEN s", "HEXISTS s f", "HMGET s f", "HKEYS s", "HVALS s",
     "HINCRBY s f 1"],  # fmt: skip
)
def test_wrong_type(h, line):
    run(h, "SET s v")
    assert "WRONGTYPE" in run(h, line)
    assert run(h, "GET s") == "v"


@pytest.mark.parametrize(
    "line", ["HDEL h", "HLEN", "HEXISTS h", "HMGET h", "HKEYS h x", "HVALS", "HINCRBY h a"]
)
def test_arity(h, line):
    assert "wrong number of arguments" in run(h, line)


def test_replay_and_compaction(h, make):
    run(h, "HDEL h b")
    run(h, "HINCRBY h a 41")
    run(h, "HSET gone f v")
    run(h, "HDEL gone f")
    expected = {"h": {"a": "42", "c": "3"}}
    again = make()
    assert again.store._data == expected
    assert again.store.compact_aof()
    assert make().store._data == expected


def test_writes_reach_followers_and_replicas_refuse_them(srv):  # noqa: F811
    async def scenario(connect, errors):
        c = await connect()
        await c.call("HSET", "rh", "n", "1")
        follower = FakeFollower()
        srv.connected_replicas.append(follower)
        try:
            assert await c.call("HINCRBY", "rh", "n", "4") == 5
            assert await c.call("HDEL", "rh", "n") == 1
            assert await c.call("HMGET", "rh", "n") == [None]
            await asyncio.sleep(0.1)
        finally:
            srv.connected_replicas.remove(follower)
        assert follower.commands() == [["HINCRBY", "rh", "n", "4"], ["HDEL", "rh", "n"]]
        srv.server_role = "replica"
        try:
            for command in (("HDEL", "rh", "n"), ("HINCRBY", "rh", "n", "1")):
                assert "EREADONLY" in await c.call(*command)
        finally:
            srv.server_role = "master"

    assert serve(srv, scenario) == []
