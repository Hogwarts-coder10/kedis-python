"""Loading data never evicts; the next write trims to the cap and logs it."""

import pytest

from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stores = []

    def build(cap, aof="test.aof"):
        stores.append(KedisStore(aof_filename=aof, appendfsync="always", lru_maxsize=cap))
        return stores[-1]

    yield build
    for s in stores:
        s.shutdown()


def run(store, line):
    return CommandHandler(store).execute(line.split())


def fill(store, n=10):
    for i in range(n):
        store.set(f"k{i}", "v")


def keys(store):
    return sorted(store._data)


def saved(make):
    """Writes a 10-key snapshot, then removes the AOF so only it is loaded."""
    big = make(100, aof="big.aof")
    fill(big)
    assert big.save()


class TestSnapshot:
    def test_boot_keeps_every_key(self, make, capsys):
        saved(make)
        small = make(3)
        assert len(small._data) == 10 == len(small._lru_tracker)
        assert "failed" not in capsys.readouterr().out.lower()

    def test_load_command_keeps_every_key(self, make):
        store = make(3)
        saved(make)
        store.load()
        assert len(store._data) == 10

    def test_next_write_trims_and_the_trim_survives_restart(self, make):
        saved(make)
        small = make(3)
        small.set("new", "1")
        assert keys(small) == ["k8", "k9", "new"]
        # Replayed over the same snapshot, the logged DELs remove the same keys.
        assert keys(make(3)) == ["k8", "k9", "new"]

    def test_reads_protect_a_key_from_the_trim(self, make):
        saved(make)
        small = make(3)
        small.get("k0")
        small.set("new", "1")
        assert keys(small) == ["k0", "k9", "new"]

    def test_overwriting_a_key_also_trims(self, make):
        saved(make)
        small = make(3)
        small.set("k0", "2")
        assert keys(small) == ["k0", "k8", "k9"]


class TestReplay:
    def test_restart_keeps_what_the_live_store_kept(self, make):
        live = make(2)
        live.set("a", "1")
        live.set("b", "2")
        live.get("a")  # reads are not logged
        live.set("c", "3")
        assert keys(live) == ["a", "c"]
        assert keys(make(2)) == ["a", "c"]

    def test_replay_with_a_smaller_cap_keeps_everything(self, make):
        fill(make(100))
        assert len(make(3)._data) == 10

    def test_eviction_resumes_after_replay(self, make):
        fill(make(100))
        small = make(3)
        small.set("new", "1")
        assert len(small._data) == 3
        assert len(make(3)._data) == 3


SETUP = ["RPUSH l a b", "SADD s1 a b", "SADD s2 b", "HSET h f v", "ZADD z 1 m",
         "PFADD p1 a", "PFADD p2 b", "SET b1 x", "XADD st 1-0 f v",
         "XGROUP CREATE st g 0"]  # fmt: skip

WRITES = ["LPUSH l c", "LPOP l", "RPOP l", "SADD s1 z", "SREM s1 a", "HSET h g w",
          "ZADD z 2 n", "PFADD p1 c", "PFMERGE p1 p2", "PFMERGE dest p1 p2",
          "BITOP AND dest b1 b1", "SETBIT b1 3 1", "XADD st 2-0 f v", "XDEL st 1-0",
          "XTRIM st MAXLEN 0", "XREADGROUP GROUP g c STREAMS st >"]  # fmt: skip


@pytest.mark.parametrize("write", WRITES)
def test_every_write_survives_a_mass_eviction(make, write):
    """The keys a write reads are the oldest, so the trim removes them."""
    big = make(100, aof="big.aof")
    for line in SETUP:
        run(big, line)
    fill(big)
    assert big.save()
    small = make(2)
    reply = run(small, write)
    assert not str(reply).startswith("-"), reply
    assert len(small._data) == 2
