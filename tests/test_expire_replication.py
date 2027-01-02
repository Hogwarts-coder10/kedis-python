"""EXPIRE reaches followers as an absolute time (issue #19)."""

import time

from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore
from test_stream_server import serve, srv  # noqa: F401  (srv is a fixture)


def make(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return CommandHandler(KedisStore(appendfsync="no"))


def forwarded(handler, line):
    tokens = line.split()
    result, records = handler.execute_records(tokens, None)
    return handler.replication_payloads(tokens, result, records)


def test_expire_is_forwarded_as_the_time_the_leader_chose(tmp_path, monkeypatch):
    leader = make(tmp_path, monkeypatch)
    leader.execute(["SET", "k", "v"])
    (command,) = forwarded(leader, "EXPIRE k 300")
    assert command[:2] == ["EXPIREAT", "k"]
    assert float(command[2]) == leader.store.expiry_of("k")
    assert "EXPIRE" in leader.WRITE_COMMANDS


def test_nothing_is_forwarded_when_nothing_changed(tmp_path, monkeypatch):
    leader = make(tmp_path, monkeypatch)
    assert forwarded(leader, "EXPIRE missing 300") == []
    assert forwarded(leader, "EXPIRE missing soon") == []


def test_a_follower_applies_the_same_time(tmp_path, monkeypatch):
    follower = make(tmp_path, monkeypatch)
    when = time.time() + 300
    follower.execute(["SET", "k", "v"])
    assert follower.execute(["EXPIREAT", "k", repr(when)]) == 1
    assert follower.store.expiry_of("k") == when


def test_clients_cannot_send_expireat(srv):
    async def scenario(connect, errors):
        c = await connect()
        await c.call("SET", "k", "v")
        assert (await c.call("EXPIREAT", "k", "1"))[0] == "ERR"
        assert await c.call("TTL", "k") == -1

    serve(srv, scenario)
