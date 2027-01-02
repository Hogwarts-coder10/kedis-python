"""Writes must not print: a console line per write more than halved throughput."""

from test_stream_server import serve, srv  # noqa: F401  (srv is a fixture)


def test_writes_print_nothing(srv, monkeypatch):
    printed = []

    async def scenario(connect, errors):
        c = await connect()
        monkeypatch.setattr(srv.console, "print", lambda *a, **k: printed.append(a))
        await c.call("SET", "k", "v")
        await c.call("RPUSH", "l", "a")
        await c.call("MULTI")
        await c.call("INCR", "n")
        await c.call("EXEC")
        assert printed == []

    serve(srv, scenario)
