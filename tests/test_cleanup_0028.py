"""BRPOP, BITCOUNT ranges and three reply fixes. Expected values match Redis 7.0."""

import pytest

from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore

from test_blpop import blocked
from test_stream_server import serve, srv  # noqa: F401  (srv is a fixture)


@pytest.fixture
def handler(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return CommandHandler(KedisStore(appendfsync="no"))


def run(handler, line):
    return handler.execute(line.split(), None)


def test_hget_on_the_wrong_type(handler):
    run(handler, "SET s v")
    assert run(handler, "HGET s f").startswith("-ERR WRONGTYPE")
    assert run(handler, "HGET none f") is None


@pytest.mark.parametrize("command", ["ZRANGE", "ZREVRANGE"])
def test_a_stop_before_the_first_member_is_an_empty_range(handler, command):
    run(handler, "ZADD z 1 a 2 b")
    assert run(handler, f"{command} z 0 -100") == []
    assert len(run(handler, f"{command} z -100 -1")) == 2


@pytest.mark.parametrize(
    "args, expected",
    [("", 26), ("0 0", 4), ("1 1", 6), ("5 30 BIT", 17), ("-8 -1 BIT", 4),
     ("-1 -2", 0), ("-100 -200", 0), ("0 -100", 4)],
)
def test_bitcount_ranges(handler, args, expected):
    run(handler, "SET k foobar")
    assert run(handler, f"BITCOUNT k {args}") == expected


def test_brpop_takes_from_the_tail_and_shares_the_queue_with_blpop(srv):
    async def scenario(connect, errors):
        first, second, pusher = await connect(), await connect(), await connect()
        await first.send("BRPOP", "q", "0")
        await blocked(srv, 1)
        await second.send("BLPOP", "q", "0")
        await blocked(srv, 2)
        await pusher.call("RPUSH", "q", "a", "b", "c")
        assert await first.read() == ["q", "c"]
        assert await second.read() == ["q", "a"]
        assert await pusher.call("BRPOP", "q", "0") == ["q", "b"]

    serve(srv, scenario)
    payloads = srv.global_handler.replication_payloads(["BRPOP", "q", "0"], ["q", "c"], [])
    assert payloads == [["RPOP", "q"]]
    srv.global_store.aof_file.flush()
    assert type(srv.global_store)(appendfsync="no").lrange("q", 0, -1) == []


def test_transaction_replies_end_in_a_bare_newline(srv):
    async def scenario(connect, errors):
        c = await connect()
        for command in (["MULTI"], ["MULTI"], ["DISCARD"], ["DISCARD"], ["EXEC"],
                        ["WATCH", "k"], ["UNWATCH"]):
            await c.send(*command)
            assert not (await c.r.readline()).endswith(b"\r\n"), command

    serve(srv, scenario)
