"""A client can HSET a field called "__type__" (and one called "data"). The snapshot
used to write such a hash exactly as it writes a typed value (a list, set, sorted set,
stream or HyperLogLog), so a restore, on a follower or at boot, took the hash for one:
it crashed, or lost the key. Now a hash that has a "__type__" field is wrapped as a hash,
every other hash is written as it always was, and a restore trusts a typed wrapper only
when its shape is exactly right."""

import base64
import json

import pytest

from kedis_python import snapshot
from kedis_python.hyperloglog import M, HyperLogLog
from kedis_python.skiplist import SkipList
from kedis_python.store import KedisStore
from test_snapshot_chunks import frame_body, handler, populate  # noqa: F401  (handler is a fixture)

REGISTERS = base64.b64encode(bytes(M)).decode("ascii")  # a valid HyperLogLog, as text

COLLIDING = {
    "type-only": {"__type__": "x"},
    "type-empty": {"__type__": ""},
    "set-no-data": {"__type__": "set"},
    "set": {"__type__": "set", "data": "x"},
    "deque": {"__type__": "deque", "data": "x"},
    "skiplist": {"__type__": "skiplist", "data": "x"},
    "stream": {"__type__": "stream", "data": "x"},
    "hll-not-base64": {"__type__": "hll", "data": "not base64!"},
    "hll-wrong-size": {"__type__": "hll", "data": "AAAA"},
    "hll-valid-registers": {"__type__": "hll", "data": REGISTERS},
    "hash": {"__type__": "hash", "data": "x"},
    "hash-twice": {"__type__": "hash", "data": "x", "more": "y"},
    "unknown": {"__type__": "future", "data": "x"},
    "extra-field": {"__type__": "set", "data": "x", "other": "y"},
    "hll-valid-registers-extra": {"__type__": "hll", "data": REGISTERS, "other": "y"},
    "hll-valid-registers-and-junk": {"__type__": "hll", "data": REGISTERS + "!!"},
    "plain-two-fields": {"a": "1", "data": "2"},  # no "__type__": not a collision, still a hash
}


def fresh_store(tmp_path, name):
    return KedisStore(aof_filename=str(tmp_path / f"{name}.aof"), appendfsync="always", lru_maxsize=1_000_000)


def put_colliding(handler):
    for name, fields in COLLIDING.items():
        for field, value in fields.items():
            handler.execute(["HSET", f"h-{name}", field, value])


def same(a, b):
    if isinstance(a, SkipList):
        return isinstance(b, SkipList) and dict(a.member_map) == dict(b.member_map)
    if isinstance(a, HyperLogLog):
        return isinstance(b, HyperLogLog) and bytes(a.registers) == bytes(b.registers)
    if hasattr(a, "to_state"):
        return type(a) is type(b) and a.to_state() == b.to_state()
    return type(a) is type(b) and a == b


def assert_restored(original, restored):
    assert list(restored._data) == list(original._data)
    for key, value in original._data.items():
        assert same(value, restored._data[key]), key


def test_only_a_hash_with_a_type_field_is_wrapped(handler):
    populate(handler, 3)
    handler.execute(["HSET", "mine", "a", "1"])
    handler.execute(["HSET", "mine", "data", "2"])
    handler.execute(["HSET", "odd", "__type__", "set"])
    data = handler.store.get_snapshot_state()["data"]
    assert data["mine"] == {"a": "1", "data": "2"}  # written as it always was
    assert data["odd"] == {"__type__": "hash", "data": {"__type__": "set"}}
    assert handler.store._data["odd"] == {"__type__": "set"}  # the store itself is untouched


def test_the_wrapped_hash_is_a_copy_the_commands_cannot_change(handler):
    handler.execute(["HSET", "odd", "__type__", "set"])
    state = handler.store.get_snapshot_state()
    handler.execute(["HSET", "odd", "later", "1"])  # after the copy, as the lock is let go
    assert state["data"]["odd"] == {"__type__": "hash", "data": {"__type__": "set"}}


def test_a_follower_restores_every_kind_of_hash_and_every_other_type(handler, tmp_path):
    populate(handler, 6)
    put_colliding(handler)
    body = frame_body(handler.snapshot_chunks())
    follower = fresh_store(tmp_path, "follower")
    follower.restore_snapshot_state(json.loads(body))  # what the follower does with a baseline
    assert_restored(handler.store, follower)
    assert follower._data["h-set"] == {"__type__": "set", "data": "x"}
    follower.shutdown()


def test_a_store_that_saves_and_boots_gets_every_hash_back(handler, tmp_path):
    populate(handler, 6)
    put_colliding(handler)
    assert handler.store.save() is True
    booted = fresh_store(tmp_path, "booted")
    booted.load()  # what a restart does with kedis.snapshot
    assert_restored(handler.store, booted)
    booted.shutdown()


def test_the_hash_survives_the_same_round_trip_twice(handler, tmp_path):
    put_colliding(handler)
    once = fresh_store(tmp_path, "once")
    once.restore_snapshot_state(json.loads(json.dumps(handler.store.get_snapshot_state())))
    twice = fresh_store(tmp_path, "twice")
    twice.restore_snapshot_state(json.loads(json.dumps(once.get_snapshot_state())))
    assert_restored(handler.store, twice)
    once.shutdown()
    twice.shutdown()


@pytest.mark.parametrize("name", [n for n in COLLIDING if n != "hll-valid-registers"])
def test_a_snapshot_written_before_the_fix_restores_as_a_hash_not_a_crash(name, tmp_path):
    # An old master wrote such a hash as it was; there is no wrapper to go by.
    store = fresh_store(tmp_path, "old")
    store.restore_snapshot_state({"data": {"k": dict(COLLIDING[name]), "after": "1"}, "expires": {}})
    assert store._data == {"k": COLLIDING[name], "after": "1"}
    store.shutdown()


def test_real_typed_values_are_still_restored_as_what_they_are(handler, tmp_path):
    populate(handler, 6)
    kinds = {type(v).__name__ for v in handler.store._data.values()}
    assert {"set", "deque", "SkipList", "Stream", "HyperLogLog"} <= kinds
    restored = fresh_store(tmp_path, "kinds")
    restored.restore_snapshot_state(json.loads(json.dumps(handler.store.get_snapshot_state())))
    assert_restored(handler.store, restored)
    restored.shutdown()


def test_a_big_hash_with_a_type_field_is_still_written_in_slices(handler, monkeypatch):
    n = 50_000
    big = {f"field-{i:08d}": f"value-{i:08d}" for i in range(n)}
    big["__type__"] = "set"
    handler.store._data["big"] = big
    sizes = []
    real_dumps = json.dumps

    def spy(obj, *args, **kwargs):
        text = real_dumps(obj, *args, **kwargs)
        sizes.append(len(text))
        return text

    monkeypatch.setattr(json, "dumps", spy)
    body = frame_body(handler.snapshot_chunks())
    assert len(body) > 1_500_000 and max(sizes) < 1_000_000  # never one json.dumps call
    assert json.loads(body)["data"]["big"] == {"__type__": "hash", "data": big}
