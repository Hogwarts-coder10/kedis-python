"""Which files a restart loads: the AOF alone, or the snapshot when there is no AOF."""

import json
import os

import pytest

from kedis_python import aof
from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore
from test_replica_snapshot import follow, srv  # noqa: F401 (fixture)


@pytest.fixture
def boot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stores = []

    def build():
        for s in stores:
            s.shutdown()
        stores.append(KedisStore(aof_filename="test.aof", appendfsync="always"))
        return stores[-1]

    yield build
    for s in stores:
        s.shutdown()


def run(store, line):
    return CommandHandler(store).execute(line.split())


WRITES = ["RPUSH l a b", "SADD s a", "HSET h f v", "ZADD z 1 m", "SET k v",
          "PFADD p a", "XADD st 1-0 f v", "XGROUP CREATE st g 0"]  # fmt: skip
READS = ["LRANGE l 0 -1", "SMEMBERS s", "HGETALL h", "ZRANGE z 0 -1", "GET k",
         "PFCOUNT p", "XRANGE st - +", "XINFO GROUPS st"]  # fmt: skip


def state(store):
    return [run(store, line) for line in READS]


def filled(boot):
    store = boot()
    for line in WRITES:
        run(store, line)
    return store


def test_save_then_restart_does_not_apply_writes_twice(boot):
    store = filled(boot)
    assert store.save()
    run(store, "RPUSH l c")
    expected = state(store)
    assert state(boot()) == expected


def test_without_an_aof_the_snapshot_is_loaded_and_logged(boot):
    store = filled(boot)
    assert store.save()
    expected = state(store)
    store.shutdown()
    os.remove("test.aof")

    store = boot()
    assert state(store) == expected
    run(store, "SET later 1")
    store = boot()  # the AOF now has to hold the snapshot's data too
    assert state(store) == expected and run(store, "GET later") == "1"


def test_an_aof_with_only_a_torn_record_falls_back(boot):
    assert filled(boot).save()
    with open("test.aof", "wb") as f:
        f.write(aof.encode_record(("SET", "k", "v"))[:-2])
    assert run(boot(), "GET k") == "v"


@pytest.mark.parametrize("empty", ["FLUSHALL", "DEL k"])
def test_an_emptied_store_stays_empty_after_compaction(boot, empty):
    store = boot()
    run(store, "SET k v")
    assert store.save()
    run(store, empty)
    assert store.compact_aof()
    assert boot()._data == {}


class TestOldSnapshot:
    def old_layout(self, boot):
        """An AOF missing what the snapshot holds, as 0.3.x could leave it."""
        run(boot(), "SET new 1")
        with open("kedis.snapshot", "w") as f:
            json.dump({"data": {"old": "1"}, "expires": {}}, f)

    def test_is_copied_once_and_not_loaded(self, boot, capsys):
        self.old_layout(boot)
        store = boot()
        assert list(store._data) == ["new"]
        assert "kedis.snapshot.pre-0.4" in capsys.readouterr().out
        store = boot()
        assert "NOTICE" not in capsys.readouterr().out
        assert store.save()  # overwrites the original, not the copy
        with open("kedis.snapshot.pre-0.4") as f:
            assert json.load(f)["data"] == {"old": "1"}
        boot()
        assert "NOTICE" not in capsys.readouterr().out

    def test_a_new_snapshot_is_not_copied(self, boot, capsys):
        assert filled(boot).save()
        boot()
        assert not os.path.exists("kedis.snapshot.pre-0.4")


def test_a_followers_aof_matches_the_leader_after_a_full_sync(srv):  # noqa: F811
    srv.global_handler.execute(["SET", "stale", "1"], None)
    srv.global_store._data.clear()  # still in the log; follow() waits for new data
    follow(srv, json.dumps({"data": {"l": {"__type__": "deque", "data": ["a"]}},
                            "expires": {}}).encode())  # fmt: skip
    again = KedisStore(aof_filename=srv.global_store.aof_filename)
    try:
        assert list(again._data) == ["l"]
    finally:
        again.shutdown()
