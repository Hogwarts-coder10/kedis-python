"""XCLAIM: taking over pending entries, its options, and that the result
survives an AOF replay, compaction and replication."""

import asyncio

import pytest

from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore
from test_stream_groups_server import FakeFollower, srv  # noqa: F401 (fixture)
from test_stream_server import serve


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stores = []

    def build(name="test.aof"):
        stores.append(
            KedisStore(aof_filename=name, appendfsync="always", lru_maxsize=100_000)
        )
        return CommandHandler(stores[-1])

    yield build
    for s in stores:
        s.shutdown()


@pytest.fixture
def h(make):
    """Stream s with entries 1-0..3-0, all pending for consumer a."""
    handler = make()
    for i in (1, 2, 3):
        run(handler, f"XADD s {i}-0 n {i}")
    run(handler, "XGROUP CREATE s g 0")
    run(handler, "XREADGROUP GROUP g a STREAMS s >")
    return handler


def run(h, line):
    return h.execute(line.split())


def pending(h):
    """{id: (consumer, delivery count)}"""
    return {r[0]: (r[1], r[3]) for r in run(h, "XPENDING s g - + 100")}


def idle(h, sid):
    return run(h, f"XPENDING s g {sid} {sid} 1")[0][2]


def age(h, sid, ms):
    h.store._data["s"].groups["g"].pel[(sid, 0)].delivery_ms -= ms


def consumers(h):
    return [c[1] for c in run(h, "XINFO CONSUMERS s g")]


class TestClaim:
    def test_moves_entries_and_counts_a_delivery(self, h):
        assert run(h, "XCLAIM s g b 0 1-0 3-0") == [["1-0", ["n", "1"]], ["3-0", ["n", "3"]]]
        assert pending(h) == {"1-0": ("b", 2), "2-0": ("a", 1), "3-0": ("b", 2)}

    def test_only_entries_idle_long_enough(self, h):
        age(h, 2, 60_000)
        assert run(h, "XCLAIM s g b 30000 1-0 2-0 JUSTID") == ["2-0"]
        assert pending(h)["1-0"] == ("a", 1)
        assert idle(h, "2-0") < 5000  # the claim restarts the idle time
        assert run(h, "XCLAIM s g c 30000 2-0") == []  # so a second claimer loses

    def test_the_consumer_is_created_even_when_nothing_is_claimed(self, h):
        assert run(h, "XCLAIM s g b 999999 1-0") == []
        assert consumers(h) == ["a", "b"]

    def test_claiming_your_own_entry_is_a_redelivery(self, h):
        run(h, "XCLAIM s g a 0 1-0")
        assert pending(h)["1-0"] == ("a", 2)

    def test_justid_does_not_count(self, h):
        assert run(h, "XCLAIM s g b 0 1-0 justid") == ["1-0"]
        assert pending(h)["1-0"] == ("b", 1)

    def test_a_repeated_id_counts_once(self, h):
        assert run(h, "XCLAIM s g b 0 1-0 1 1-0 JUSTID") == ["1-0"]
        assert len(run(h, "XCLAIM s g b 0 2-0 2-0")) == 1
        assert pending(h)["2-0"] == ("b", 2)

    def test_not_pending_is_skipped_unless_forced(self, h):
        run(h, "XADD s 4-0 n 4")
        assert run(h, "XCLAIM s g b 0 4-0 9-0") == []
        assert run(h, "XCLAIM s g b 99999 4-0 9-0 FORCE") == [["4-0", ["n", "4"]]]
        assert pending(h)["4-0"] == ("b", 2)
        assert "9-0" not in pending(h)  # FORCE cannot invent an entry

    def test_forced_with_justid(self, h):
        run(h, "XADD s 4-0 n 4")
        assert run(h, "XCLAIM s g b 0 4-0 FORCE JUSTID") == ["4-0"]
        assert pending(h)["4-0"] == ("b", 1)

    def test_a_deleted_entry_leaves_the_pending_list(self, h):
        run(h, "XDEL s 2-0")
        assert run(h, "XCLAIM s g b 999999 1-0 2-0") == []  # even if not idle
        assert set(pending(h)) == {"1-0", "3-0"}
        assert run(h, "XCLAIM s g b 0 2-0 FORCE") == []


class TestOptions:
    def test_idle_and_time_set_the_delivery_time(self, h):
        run(h, "XCLAIM s g b 0 1-0 IDLE 50000")
        assert 50000 <= idle(h, "1-0") < 55000
        now = h.store._now_ms()
        run(h, f"XCLAIM s g b 0 2-0 TIME {now - 70000}")
        assert 70000 <= idle(h, "2-0") < 75000
        run(h, f"XCLAIM s g b 0 3-0 IDLE 50000 TIME {now - 90000}")  # last wins
        assert 90000 <= idle(h, "3-0") < 95000

    @pytest.mark.parametrize("option", ["IDLE -5000", "TIME 99999999999999", "IDLE 9999999999999999"])
    def test_an_impossible_time_means_now(self, h, option):
        run(h, f"XCLAIM s g b 0 1-0 {option}")
        assert idle(h, "1-0") < 5000
        stored = h.store._data["s"].groups["g"].pel[(1, 0)].delivery_ms
        assert 0 <= h.store._now_ms() - stored < 5000  # XPENDING would hide a future one

    def test_backdating_does_not_age_the_consumer(self, h):
        run(h, "XCLAIM s g b 0 1-0 IDLE 500000")
        info = run(h, "XINFO CONSUMERS s g")[1]
        assert info[5] < 5000 and 0 <= info[7] < 5000

    def test_retrycount(self, h):
        run(h, "XCLAIM s g b 0 1-0 RETRYCOUNT 7")
        assert pending(h)["1-0"] == ("b", 7)
        run(h, "XCLAIM s g b 0 1-0 RETRYCOUNT -1")  # ignored
        assert pending(h)["1-0"] == ("b", 8)

    def test_lastid_only_moves_forward(self, h):
        run(h, "XCLAIM s g b 0 1-0 LASTID 9-0")
        run(h, "XCLAIM s g b 0 1-0 LASTID 2-0")
        assert run(h, "XINFO GROUPS s")[0][7] == "9-0"


class TestErrors:
    @pytest.mark.parametrize(
        "line, message",
        [
            ("XCLAIM s g b 0", "wrong number of arguments"),
            ("XCLAIM s nope b 0 1-0", "NOGROUP"),
            ("XCLAIM missing g b 0 1-0", "NOGROUP"),
            ("XCLAIM s g b soon 1-0", "Invalid min-idle-time"),
            ("XCLAIM s g b 0 1-0 IDLE x", "Invalid IDLE"),
            ("XCLAIM s g b 0 1-0 TIME 99999999999999999999", "Invalid TIME"),
            ("XCLAIM s g b 0 1-0 RETRYCOUNT x", "Invalid RETRYCOUNT"),
            ("XCLAIM s g b 0 1-0 IDLE", "Unrecognized XCLAIM option 'IDLE'"),
            ("XCLAIM s g b 0 1-0 2-0 oops", "Unrecognized XCLAIM option 'oops'"),
            ("XCLAIM s g b 0 1-0 LASTID x", "Invalid stream ID"),
            ("XCLAIM s g bad\x01 0 1-0", "Invalid group or consumer name"),
        ],
    )
    def test_error_and_nothing_changes(self, h, line, message):
        before = pending(h), consumers(h)
        assert message in str(run(h, line))
        assert (pending(h), consumers(h)) == before

    def test_wrong_type(self, h):
        run(h, "SET k v")
        assert "WRONGTYPE" in str(run(h, "XCLAIM k g b 0 1-0"))


def snapshot(h):
    g = h.store._data["s"].groups["g"]
    return (
        g.last_id,
        {sid: (p.consumer, p.delivery_ms, p.count) for sid, p in g.pel.items()},
        {n: (c.seen_ms, c.active_ms) for n, c in g.consumers.items()},
    )


class TestPersistence:
    def test_replay_and_compaction_keep_the_claim(self, h, make):
        run(h, "XADD s 4-0 n 4")
        run(h, "XDEL s 2-0")
        run(h, "XCLAIM s g b 0 1-0 2-0 4-0 FORCE IDLE 40000 LASTID 8-0")
        run(h, "XCLAIM s g idler 999999 3-0")
        expected = snapshot(h)
        assert snapshot(make()) == expected
        assert h.store.compact_aof()
        assert snapshot(make()) == expected


class TestServer:
    def test_followers_get_records_and_replicas_refuse(self, srv):  # noqa: F811
        async def scenario(connect, errors):
            c = await connect()
            await c.call("XADD", "s", "1-0", "k", "v")
            await c.call("XGROUP", "CREATE", "s", "g", "0")
            await c.call("XREADGROUP", "GROUP", "g", "a", "STREAMS", "s", ">")
            follower = FakeFollower()
            srv.connected_replicas.append(follower)
            try:
                assert await c.call("XCLAIM", "s", "g", "b", "0", "1-0") == [["1-0", ["k", "v"]]]
                assert (await c.call("MULTI")).strip() == "OK"
                await c.call("XCLAIM", "s", "g", "c", "0", "1-0", "JUSTID")
                assert await c.call("EXEC") == [["1-0"]]
                await asyncio.sleep(0.1)
            finally:
                srv.connected_replicas.remove(follower)
            sent = [t for t in follower.commands() if t[0] != "TXBATCH"]
            assert {t[0] for t in sent} == {"XGAPPLY"}
            assert [t[1] for t in sent] == ["XGCONS", "XGPEL", "XGCONS"] * 2

            srv.server_role = "replica"
            try:
                assert "EREADONLY" in await c.call("XCLAIM", "s", "g", "b", "0", "1-0")
            finally:
                srv.server_role = "master"

        assert serve(srv, scenario) == []
