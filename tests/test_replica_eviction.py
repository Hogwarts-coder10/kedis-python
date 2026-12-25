"""Only the leader evicts; followers are sent a DEL for each evicted key."""

import asyncio
import json

import pytest

from test_replica_snapshot import follow, kesp, srv  # noqa: F401 (fixture)
from test_stream_groups_server import FakeFollower
from test_stream_server import serve


@pytest.fixture
def small(srv, monkeypatch):  # noqa: F811
    """A server that keeps two keys."""
    srv.global_store.flushall()
    monkeypatch.setattr(srv.global_store, "_lru_maxsize", 2)
    srv.global_store.drain_group_records()
    yield srv
    srv.global_store.leader_evicts = False


def sent_by(srv, commands):
    """What a follower is sent while a client runs `commands`."""
    follower = FakeFollower()

    async def scenario(connect, errors):
        c = await connect()
        srv.connected_replicas.append(follower)
        try:
            for command in commands:
                await c.call(*command.split())
            await asyncio.sleep(0.1)
        finally:
            srv.connected_replicas.remove(follower)

    assert serve(srv, scenario) == []
    return [" ".join(t) for t in follower.commands()]


def test_the_del_follows_the_write_and_respects_reads(small):
    sent = sent_by(small, ["SET a 1", "SET b 2", "GET a", "SET c 3"])
    assert sent == ["SET a 1", "SET b 2", "SET c 3", "DEL b"]


def test_in_a_transaction_each_del_stays_next_to_its_write(small):
    """A key evicted and then written again must end up present."""
    sent = sent_by(small, ["MULTI", "SET a 1", "SET b 2", "SET c 3", "SET a 4", "EXEC"])
    assert sent == ["TXBATCH 6", "SET a 1", "SET b 2", "SET c 3", "DEL a", "SET a 4", "DEL b"]


def test_group_commands_send_the_del_unwrapped(small):
    sent = sent_by(small, ["SET a 1", "SET b 2", "XGROUP CREATE s g $ MKSTREAM"])
    assert "DEL a" in sent
    assert not [line for line in sent if line.startswith("XGAPPLY DEL")]


def snapshot(**extra):
    return json.dumps({"data": {"a": "1", "b": "2"}, "expires": {}, **extra}).encode()


LIVE = kesp(b"SET", b"c", b"3") + kesp(b"SET", b"later", b"1")


def test_a_follower_of_a_new_leader_does_not_evict(small):
    follow(small, snapshot(sends_evictions=True), LIVE)
    assert sorted(small.global_store._data) == ["a", "b", "c", "later"]


def test_a_follower_of_an_old_leader_still_evicts(small):
    follow(small, snapshot(), LIVE)
    assert sorted(small.global_store._data) == ["c", "later"]


def test_promotion_turns_eviction_back_on(small):
    follow(small, snapshot(sends_evictions=True), LIVE)
    small.stop_replication()  # what REPLICAOF NO ONE calls
    small.global_store.set("new", "1")
    assert len(small.global_store._data) == 2


def test_the_leader_says_it_sends_evictions(small):
    assert small.global_store.get_snapshot_state()["sends_evictions"] is True
