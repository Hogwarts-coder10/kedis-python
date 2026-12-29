"""A key that expired must stay expired after a restart, and whatever was
written under its name afterwards must come back as it was."""

import time

import pytest

from kedis_python import aof
from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore

MAKE = {
    "string": "SET k v",
    "list": "RPUSH k old",
    "set": "SADD k old",
    "hash": "HSET k old 1",
    "zset": "ZADD k 1 old",
    "hll": "PFADD k old",
    "stream": "XADD k 5-1 f old",
}
# Each of these starts a new key; BITFIELD and SETBIT make strings.
WRITE = [
    "RPUSH k new",
    "LPUSH k new",
    "SADD k new",
    "HSET k new 1",
    "ZADD k 2 new",
    "PFADD k new",
    "XADD k 9-1 f new",
    "SETBIT k 9 1",
    "BITFIELD k SET u8 0 7",
    "HDEL k old",
    "ZREM k old",
]


@pytest.fixture(autouse=True)
def in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def open_engine():
    return CommandHandler(KedisStore(appendfsync="no"))


def observable(handler):
    store = handler.store
    out = {}
    for key, value in store._data.items():
        if store._expires.get(key, float("inf")) <= time.time():
            continue
        if hasattr(value, "get_range"):
            value = value.get_range(0, -1, withscores=True)
        elif hasattr(value, "to_bytes"):
            value = value.to_bytes()
        elif hasattr(value, "range"):
            value = value.range()
        out[key] = (value, store._expires.get(key))
    return out


def restart(handler):
    handler.store.aof_file.flush()
    return open_engine()


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("write", WRITE)
@pytest.mark.parametrize("kind", MAKE)
def test_a_write_after_expiry_survives_a_restart(kind, write, compact):
    handler = open_engine()
    handler.execute(MAKE[kind].split())
    handler.execute("EXPIRE k -1".split())
    if compact:
        handler.store.compact_aof()
    handler.execute(write.split())
    assert observable(restart(handler)) == observable(handler)


@pytest.mark.parametrize("kind", MAKE)
def test_compaction_does_not_revive_an_expired_key(kind):
    handler = open_engine()
    handler.execute(MAKE[kind].split())
    handler.execute("EXPIRE k -1".split())
    handler.store.compact_aof()
    assert observable(restart(handler)) == {}


def test_the_expiry_del_is_logged_but_not_forwarded():
    handler = open_engine()
    handler.execute("SET k v".split())
    handler.execute("EXPIRE k -1".split())
    result, records = handler.execute_records("RPUSH k new".split(), None)
    # Forwarded after the write, a DEL would delete the new key on a follower.
    assert handler.replication_payloads(["RPUSH", "k", "new"], result, records) == [
        ["RPUSH", "k", "new"]
    ]


@pytest.mark.parametrize(
    "old, write",
    [
        (["SET", "k", "v"], ["RPUSH", "k", "new"]),
        (["SET", "k", "v"], ["HSET", "k", "f", "new"]),
        (["RPUSH", "k", "a"], ["SADD", "k", "new"]),
        (["SADD", "k", "a"], ["ZADD", "k", "1", "new"]),
        (["SET", "k", "v"], ["XADD", "k", "9-1", "f", "new"]),
        (["RPUSH", "k", "a"], ["SETBIT", "k", "1", "1"]),
        (["RPUSH", "k", "a"], ["PFADD", "k", "new"]),
    ],
)
def test_a_log_without_the_del_still_loads(old, write):
    past = str(time.time() - 60)
    with open("kedis.aof", "wb") as f:
        for record in (old, ["EXPIREAT", "k", past], write):
            f.write(aof.encode_record(record))
    handler = open_engine()
    assert "k" in observable(handler)
    assert handler.store._expires == {}
