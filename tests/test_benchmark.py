"""The load test script finishes against the real server and cleans up."""

import asyncio

from kedis_python import benchmark
from test_stream_server import serve, srv  # noqa: F401  (srv is a fixture)


def test_benchmark_runs_and_removes_its_keys(srv, capsys):
    async def scenario(connect, errors):
        c = await connect()
        port = c.w.get_extra_info("peername")[1]
        args = ["--port", str(port), "--clients", "3", "--requests", "25"]
        assert await asyncio.to_thread(benchmark.main, args) == 0
        assert await c.call("KEYS") == []

    serve(srv, scenario)
    assert "150 requests" in capsys.readouterr().out
