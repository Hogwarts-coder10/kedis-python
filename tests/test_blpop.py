"""BLPOP against the real async server."""

import asyncio

import pytest

from test_stream_server import serve, srv  # noqa: F401  (srv is a fixture)

NIL = None


async def blocked(srv, count):
    """Waits until `count` clients are queued."""
    for _ in range(200):
        if len(srv.global_handler._blocked_pops) == count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{len(srv.global_handler._blocked_pops)} blocked, not {count}")


def test_answers_at_once_from_the_first_key_with_an_element(srv):
    async def scenario(connect, errors):
        c = await connect()
        await c.call("RPUSH", "b", "1", "2")
        assert await c.call("BLPOP", "a", "b", "0") == ["b", "1"]

    serve(srv, scenario)


def test_waits_then_times_out(srv):
    async def scenario(connect, errors):
        c = await connect()
        start = asyncio.get_running_loop().time()
        assert await c.call("BLPOP", "a", "0.2") is NIL
        assert asyncio.get_running_loop().time() - start >= 0.19
        assert srv.global_handler._blocked_pops == []

    serve(srv, scenario)


def test_waiting_clients_are_served_in_arrival_order(srv):
    async def scenario(connect, errors):
        waiters = [await connect() for _ in range(5)]
        for n, c in enumerate(waiters):
            await c.send("BLPOP", "q", "0")
            await blocked(srv, n + 1)
        pusher = await connect()
        assert await pusher.call("RPUSH", "q", "0", "1", "2") == 3
        assert [await c.read() for c in waiters[:3]] == [["q", "0"], ["q", "1"], ["q", "2"]]
        assert await pusher.call("LLEN", "q") == 0
        await pusher.call("RPUSH", "q", "3", "4")
        assert [await c.read() for c in waiters[3:]] == [["q", "3"], ["q", "4"]]

    serve(srv, scenario)


def test_a_client_that_left_takes_nothing(srv):
    async def scenario(connect, errors):
        gone = await connect()
        await gone.send("BLPOP", "q", "0")
        await blocked(srv, 1)
        gone.close()
        await blocked(srv, 0)
        c = await connect()
        await c.call("RPUSH", "q", "x")
        assert await c.call("LRANGE", "q", "0", "-1") == ["x"]

    serve(srv, scenario)


def test_a_push_in_multi_serves_after_the_whole_block(srv):
    async def scenario(connect, errors):
        waiter, pusher = await connect(), await connect()
        await waiter.send("BLPOP", "q", "0")
        await blocked(srv, 1)
        await pusher.call("MULTI")
        await pusher.call("RPUSH", "q", "a")
        await pusher.call("LPUSH", "q", "b")
        await pusher.call("EXEC")
        assert await waiter.read() == ["q", "b"]

    serve(srv, scenario)


def test_never_waits_inside_multi(srv):
    async def scenario(connect, errors):
        c = await connect()
        await c.call("MULTI")
        await c.call("BLPOP", "q", "0")
        assert await c.call("EXEC") == [NIL]

    serve(srv, scenario)


@pytest.mark.parametrize("timeout", ["-1", "x", "nan", "inf", "1_0"])
def test_bad_timeouts(srv, timeout):
    async def scenario(connect, errors):
        c = await connect()
        assert (await c.call("BLPOP", "q", timeout))[0] == "ERR"

    serve(srv, scenario)


def test_wrong_type(srv):
    async def scenario(connect, errors):
        c = await connect()
        await c.call("SET", "s", "v")
        assert "WRONGTYPE" in (await c.call("BLPOP", "s", "0"))[1]

    serve(srv, scenario)


def test_becoming_a_follower_releases_waiting_clients(srv):
    async def scenario(connect, errors):
        c = await connect()
        await c.send("BLPOP", "q", "0")
        await blocked(srv, 1)
        srv.global_handler.refuse_blocking(True)
        try:
            assert "UNBLOCKED" in (await c.read())[1]
        finally:
            srv.global_handler.refuse_blocking(False)

    serve(srv, scenario)


def test_the_log_and_followers_get_plain_pops_after_the_push(srv):
    async def scenario(connect, errors):
        waiter, pusher = await connect(), await connect()
        await waiter.send("BLPOP", "q", "0")
        await blocked(srv, 1)
        await pusher.call("RPUSH", "q", "a", "b")
        await waiter.read()
        assert await waiter.call("BLPOP", "q", "0") == ["q", "b"]

    serve(srv, scenario)
    handler = srv.global_handler
    assert handler.replication_payloads(["BLPOP", "q", "0"], ["q", "b"], []) == [["LPOP", "q"]]
    assert handler.replication_payloads(["BLPOP", "q", "1"], None, []) == []
    assert handler.replication_payloads(["RPUSH", "q", "a"], 1, [["LPOP", "q"]]) == [
        ["RPUSH", "q", "a"],
        ["LPOP", "q"],
    ]
    srv.global_store.aof_file.flush()
    assert type(srv.global_store)(appendfsync="no").lrange("q", 0, -1) == []
