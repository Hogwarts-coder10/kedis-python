"""WATCH is checked in the same step that runs the block (issue #23)."""

import asyncio

import pytest

from test_stream_server import serve, srv  # noqa: F401  (srv is a fixture)


@pytest.mark.parametrize("queued", [["SET", "watched", "transaction"], None])
def test_a_write_just_before_exec_runs_aborts_it(srv, monkeypatch, queued):
    original = srv.apply_in_order

    async def scenario(connect, errors):
        entered, resume = asyncio.Event(), asyncio.Event()

        async def gated(run, frames_of, label):
            if label == "EXEC":
                entered.set()
                await resume.wait()
            return await original(run, frames_of, label)

        monkeypatch.setattr(srv, "apply_in_order", gated)
        a, b = await connect(), await connect()
        await b.call("SET", "watched", "original")
        await a.call("WATCH", "watched")
        await a.call("MULTI")
        if queued:
            await a.call(*queued)
        task = asyncio.ensure_future(a.call("EXEC"))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            await b.call("SET", "watched", "concurrent")
        finally:
            resume.set()
        assert await task is None
        assert await b.call("GET", "watched") == "concurrent"

    serve(srv, scenario)


def test_concurrent_increments_with_watch_are_not_lost(srv):
    async def scenario(connect, errors):
        clients = [await connect() for _ in range(8)]
        await clients[0].call("SET", "n", "0")

        async def add(c):
            done = 0
            while done < 15:
                await c.call("WATCH", "n")
                value = int(await c.call("GET", "n"))
                await c.call("MULTI")
                await c.call("SET", "n", str(value + 1))
                if await c.call("EXEC") is not None:
                    done += 1

        await asyncio.gather(*(add(c) for c in clients))
        assert await clients[0].call("GET", "n") == str(8 * 15)

    serve(srv, scenario)
