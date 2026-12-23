"""XAUTOCLAIM: the cursor scan, its limits, deleted entries, persistence and
replication."""

import asyncio

import pytest

from test_stream_groups_server import FakeFollower, srv  # noqa: F401 (fixture)
from test_stream_server import serve
from test_xclaim import age, consumers, h, make, pending, run, snapshot  # noqa: F401


def ids(reply):
    return [e if isinstance(e, str) else e[0] for e in reply[1]]


def add_pending(h, upto):
    """Extends the fixture's pending entries to 1-0..upto-0, all held by a."""
    for i in range(4, upto + 1):
        run(h, f"XADD s {i}-0 n {i}")
    run(h, "XREADGROUP GROUP g a STREAMS s >")


class TestScan:
    def test_claims_everything_idle(self, h):
        assert run(h, "XAUTOCLAIM s g b 0 0") == [
            "0-0",
            [["1-0", ["n", "1"]], ["2-0", ["n", "2"]], ["3-0", ["n", "3"]]],
            [],
        ]
        assert set(pending(h).values()) == {("b", 2)}

    def test_cursor_walks_the_whole_list(self, h):
        assert run(h, "XAUTOCLAIM s g b 0 - COUNT 2 JUSTID") == ["3-0", ["1-0", "2-0"], []]
        assert run(h, "XAUTOCLAIM s g b 0 3-0 COUNT 2 JUSTID") == ["0-0", ["3-0"], []]

    def test_exact_count_ends_the_scan(self, h):
        assert run(h, "XAUTOCLAIM s g b 0 0 COUNT 3")[0] == "0-0"

    def test_exclusive_start(self, h):
        assert ids(run(h, "XAUTOCLAIM s g b 0 (1-0")) == ["2-0", "3-0"]

    def test_only_idle_entries(self, h):
        age(h, 2, 60_000)
        assert run(h, "XAUTOCLAIM s g b 30000 0 JUSTID") == ["0-0", ["2-0"], []]
        assert pending(h)["1-0"] == ("a", 1)
        assert pending(h)["2-0"] == ("b", 1)  # JUSTID does not count
        assert run(h, "XAUTOCLAIM s g c 30000 0") == ["0-0", [], []]

    def test_scans_ten_entries_per_count(self, h):
        add_pending(h, 25)
        age(h, 25, 60_000)
        assert run(h, "XAUTOCLAIM s g b 30000 0 COUNT 1") == ["11-0", [], []]
        assert run(h, "XAUTOCLAIM s g b 30000 11-0 COUNT 1") == ["21-0", [], []]
        assert ids(run(h, "XAUTOCLAIM s g b 30000 21-0 COUNT 1")) == ["25-0"]

    def test_count_is_capped(self, h, monkeypatch):
        monkeypatch.setattr(type(h.store), "XAUTOCLAIM_MAX_COUNT", 2)
        assert run(h, "XAUTOCLAIM s g b 0 0 COUNT 999999 JUSTID")[:2] == ["3-0", ["1-0", "2-0"]]

    def test_default_count_is_100(self, h):
        add_pending(h, 101)
        reply = run(h, "XAUTOCLAIM s g b 0 0 JUSTID")
        assert (reply[0], len(reply[1])) == ("101-0", 100)

    def test_deleted_entries_are_dropped_and_use_up_count(self, h):
        run(h, "XDEL s 1-0 2-0")
        assert run(h, "XAUTOCLAIM s g b 999999 0 COUNT 1") == ["2-0", [], ["1-0"]]
        assert run(h, "XAUTOCLAIM s g b 0 2-0") == ["0-0", [["3-0", ["n", "3"]]], ["2-0"]]
        assert set(pending(h)) == {"3-0"}

    def test_the_consumer_is_created_even_when_nothing_is_claimed(self, h):
        run(h, "XAUTOCLAIM s g b 999999 0")
        assert consumers(h) == ["a", "b"]


@pytest.mark.parametrize(
    "line, message",
    [
        ("XAUTOCLAIM s g b 0", "wrong number of arguments"),
        ("XAUTOCLAIM s nope b 0 0", "NOGROUP"),
        ("XAUTOCLAIM missing g b 0 0", "NOGROUP"),
        ("XAUTOCLAIM s g b x 0", "Invalid min-idle-time"),
        ("XAUTOCLAIM s g b 0 x", "Invalid stream ID"),
        ("XAUTOCLAIM s g b 0 0 COUNT 0", "COUNT must be > 0"),
        ("XAUTOCLAIM s g b 0 0 COUNT", "syntax error"),
        ("XAUTOCLAIM s g b 0 0 FORCE", "syntax error"),
    ],
)
def test_error_and_nothing_changes(h, line, message):
    before = pending(h), consumers(h)
    assert message in str(run(h, line))
    assert (pending(h), consumers(h)) == before


def test_replay_and_compaction_keep_the_result(h, make):
    run(h, "XDEL s 2-0")
    run(h, "XAUTOCLAIM s g b 0 0")
    run(h, "XAUTOCLAIM s g idler 999999 0")
    expected = snapshot(h)
    assert snapshot(make()) == expected
    assert h.store.compact_aof()
    assert snapshot(make()) == expected


def test_followers_get_records_and_replicas_refuse(srv):  # noqa: F811
    async def scenario(connect, errors):
        c = await connect()
        await c.call("XADD", "s", "1-0", "k", "v")
        await c.call("XGROUP", "CREATE", "s", "g", "0")
        await c.call("XREADGROUP", "GROUP", "g", "a", "STREAMS", "s", ">")
        follower = FakeFollower()
        srv.connected_replicas.append(follower)
        try:
            assert await c.call("XAUTOCLAIM", "s", "g", "b", "0", "0") == [
                "0-0", [["1-0", ["k", "v"]]], [],
            ]  # fmt: skip
            await asyncio.sleep(0.1)
        finally:
            srv.connected_replicas.remove(follower)
        sent = follower.commands()
        assert [t[:2] for t in sent] == [["XGAPPLY", k] for k in ("XGCONS", "XGPEL", "XGCONS")]

        srv.server_role = "replica"
        try:
            assert "EREADONLY" in await c.call("XAUTOCLAIM", "s", "g", "b", "0", "0")
        finally:
            srv.server_role = "master"

    assert serve(srv, scenario) == []


@pytest.mark.parametrize(
    "value, drawn",
    [
        (["0-0", [["1-0", ["k", "v"]]], ["2-0"]], True),
        (["0-0", ["1-0"], []], False),  # JUSTID: the plain text view
        (["0-0", [], []], False),
    ],
)
def test_cli_table(value, drawn, capsys):
    from kedis_python import main

    cli = next(
        c for c in vars(main).values() if isinstance(c, type) and "STREAM_VIEWS" in vars(c)
    )
    out = cli.__new__(cli)._render_stream_reply("XAUTOCLAIM", "XAUTOCLAIM s g b 0 0", value)
    assert out is drawn
