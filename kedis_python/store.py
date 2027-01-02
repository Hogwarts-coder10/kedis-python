import base64
import contextlib
import itertools
import json
import math
import mmap
import os
import random
import re
import shutil
import sys
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Optional

from . import aof
from .hyperloglog import HyperLogLog
from .textcodec import to_bytes, to_text
from .skiplist import SkipList
from .stream import (
    GROUP_RECORD_KINDS,
    MIN_ID,
    Stream,
    StreamError,
    check_name,
    format_id,
    parse_bound,
    parse_id,
)


def _is_bare_token(text: str) -> bool:
    """True if `text` survives the whitespace-tokenized AOF unchanged:
    non-empty, ASCII, printable, no spaces."""
    return bool(text) and text.isascii() and text.isprintable() and " " not in text


# Housekeeping thresholds: only rebuild a container that is both big enough to
# matter and at least a quarter wasted.
_HK_MIN_BYTES = 4096
_HK_MIN_GAIN = 2048


# Values per RPUSH/SADD record when compacting, so one record stays small.
AOF_CHUNK = 1000


_NOT_TYPED = object()  # see KedisStore._restore_typed

INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1


def parse_int64(text: str) -> Optional[int]:
    """A signed 64-bit integer written plainly (no spaces, "+" or leading zeros),
    or None. int() alone also accepts " 1", "+1" and "1_000"."""
    if len(text) > 20 or not re.fullmatch(r"0|-?[1-9][0-9]*", text):
        return None
    number = int(text)
    return number if INT64_MIN <= number <= INT64_MAX else None


def _strict_int(text: str) -> int:
    number = parse_int64(text)
    if number is None:
        raise ValueError("value is not an integer or out of range")
    return number


def _parse_type(text: str) -> tuple:
    signed = text[:1] == "i"
    digits = text[1:]
    if text[:1] in ("i", "u") and digits.isascii() and digits.isdigit():
        width = int(digits)
        if str(width) == digits and 1 <= width <= (64 if signed else 63):
            return signed, width
    raise ValueError(
        "Invalid bitfield type. Use something like i16 u8. "
        "Note that u64 is not supported but i64 is."
    )


def _parse_offset(text: str, width: int, limit: int) -> int:
    try:
        indexed = text.startswith("#")
        offset = _strict_int(text[1:] if indexed else text)
    except ValueError:
        offset = -1
        indexed = False
    if indexed:
        offset *= width
    if not 0 <= offset <= limit:
        raise ValueError("bit offset is not an integer or out of range")
    return offset


def parse_bitfield(args: list, limit: int) -> list:
    """The operations as (name, signed, width, offset, value, overflow)."""
    ops = []
    overflow = "WRAP"
    i = 0
    while i < len(args):
        name = args[i].upper()
        left = len(args) - i - 1
        if name == "OVERFLOW" and left >= 1:
            overflow = args[i + 1].upper()
            if overflow not in ("WRAP", "SAT", "FAIL"):
                raise ValueError("Invalid OVERFLOW type specified")
            i += 2
            continue
        needed = 2 if name == "GET" else 3
        if name not in ("GET", "SET", "INCRBY") or left < needed:
            raise ValueError("syntax error")
        signed, width = _parse_type(args[i + 1])
        offset = _parse_offset(args[i + 2], width, limit)
        value = None if name == "GET" else _strict_int(args[i + 3])
        ops.append((name, signed, width, offset, value, overflow))
        i += needed + 1
    return ops


def trim_list(items: deque, start: int, stop: int) -> bool:
    """Keeps items[start..stop] (inclusive, negatives from the tail). True if
    anything was removed."""
    size = len(items)
    start = max(start + size, 0) if start < 0 else start
    stop = stop + size if stop < 0 else min(stop, size - 1)
    if start > stop or start >= size:
        items.clear()
        return size > 0
    for _ in range(size - 1 - stop):
        items.pop()
    for _ in range(start):
        items.popleft()
    return len(items) != size


def insert_in_list(items: deque, before: bool, pivot: str, value: str) -> bool:
    """Inserts next to the first `pivot`. False if there is none."""
    try:
        at = items.index(pivot)
    except ValueError:
        return False
    items.insert(at if before else at + 1, value)
    return True


def remove_from_list(items: deque, count: int, value: str) -> int:
    """Removes `value`: the first `count` from the head, or from the tail if
    `count` is negative, or all of them if it is 0. Returns how many."""
    order = list(items) if count >= 0 else list(reversed(items))
    limit = abs(count) or len(order)
    kept, removed = [], 0
    for item in order:
        if removed < limit and item == value:
            removed += 1
        else:
            kept.append(item)
    if removed:
        items.clear()
        items.extend(kept if count >= 0 else reversed(kept))
    return removed


class KedisStore:
    def __init__(
        self,
        aof_filename="kedis.aof",
        lru_maxsize: int = 1024,
        appendfsync: str = "everysec",
    ):
        self.debug_mode = False
        # The primary hash map for storing key-value pairs of ANY type
        self._data: dict[str, Any] = {}
        # A secondary hash map to track expiration timestamps (Unix time)
        self._expires: dict[str, float] = {}
        # Track the exact mutation of every key to prevent race conditions
        self._versions: dict[str, int] = {}

        # Resolved consumer-group records produced by the command being
        # executed. The command layer drains them (under the engine lock) so
        # the server can forward exactly these records to replicas.
        self._group_outbox: list = []
        # Evictions are recorded there too, as ["DEL", key], for followers.

        # True on a follower whose leader sends a DEL for each key it evicts.
        # Followers are sent no reads, so they must not choose for themselves.
        self.leader_evicts = False

        # ---------------------------------------------------------
        # TRUE LRU SURVIVAL TRACKER
        # Uses OrderedDict purely to track the timeline of access.
        # Values are None to save RAM. Protects ALL data types globally.
        # ---------------------------------------------------------
        self._lru_tracker: OrderedDict[str, None] = OrderedDict()
        self._lru_maxsize = lru_maxsize
        self._lru_hits = 0
        self._lru_misses = 0

        # Housekeeping telemetry (see housekeeping())
        self._hk_totals = {
            "runs": 0,
            "expired": 0,
            "expire_orphans": 0,
            "lru_orphans": 0,
            "lru_adopted": 0,
            "reclaimed_bytes": 0,
        }
        self._hk_last_run = 0.0
        self._hk_last_ms = 0.0

        self._is_recovering = True

        self.aof_filename = aof_filename

        # --- THE I/O DRIVETRAIN ---
        self.appendfsync = appendfsync
        self._shutdown_flag = False

        replayed = self.recover_from_aof()

        self._is_recovering = False

        # The AOF holds the whole history, so it alone is replayed. The snapshot
        # is the fallback for when there is no log. Using both applied every
        # write made before a SAVE a second time.
        if replayed:
            self._keep_old_snapshot()
        else:
            self._load_snapshot()

        self.aof_file = open(self.aof_filename, "ab")

        # Booted from the snapshot: write it into the log, or the next boot
        # would replay only what came after and lose the rest.
        if not replayed and self._data and not self.compact_aof():
            raise RuntimeError("could not write the snapshot's data to the AOF")

        # SLOWLOG TELEMETRY ENGINE
        self.slowlog_slower_than = (
            10000  # Default threshold: 10,000 microseconds (10ms)
        )
        self.slowlog_max_len = 128  # Maximum number of logged items to retain in RAM
        self.slowblog_id_counter = 0  # Maximum number of logged items to retain in RAM
        self._slowlog_queue: deque = deque(maxlen=self.slowlog_max_len)

        # Start the background sync engine if using high-performance mode
        if self.appendfsync == "everysec":
            self._sync_thread = threading.Thread(
                target=self._background_fsync, daemon=True
            )
            self._sync_thread.start()

    # ------------------------------------------------------------------
    # SNAPSHOT SERIALIZATION ENVELOPES (Used by SAVE and REPLICATION)
    # ------------------------------------------------------------------
    def get_snapshot_state(self) -> dict:
        """
        Packages the complex memory map into a JSON-safe dictionary envelope.

        The result shares no mutable container with the store (the expiry map, a
        hash and a sorted set's member map are copied), so it can be encoded after
        the engine lock is released while commands go on changing the data. The
        caller holds the lock for this call.
        """
        # A C-speed copy of the map; only the values that are not strings are then
        # rewritten (replacing a value while iterating is allowed, the keys are
        # fixed), so a keyspace of plain strings costs almost nothing per key.
        serializable_data = dict(self._data)
        for k, v in serializable_data.items():
            if type(v) is str:
                continue
            v_type = type(v).__name__
            if v_type == "SkipList":
                serializable_data[k] = {
                    "__type__": "skiplist",
                    "data": dict(v.member_map),
                }
            elif v_type == "set":
                serializable_data[k] = {"__type__": "set", "data": list(v)}
            elif v_type == "deque":
                serializable_data[k] = {"__type__": "deque", "data": list(v)}
            elif isinstance(v, Stream):
                serializable_data[k] = {"__type__": "stream", "data": v.to_state()}
            elif isinstance(v, HyperLogLog):
                serializable_data[k] = {
                    "__type__": "hll",
                    "data": base64.b64encode(v.to_bytes()).decode("ascii"),
                }
            elif type(v) is dict:  # a hash
                v = dict(v)
                if "__type__" in v:
                    # A client can HSET a field called "__type__": left as it is, a
                    # reader would take the hash for a typed value. Only such a hash
                    # is wrapped; every other hash is written as it always was.
                    v = {"__type__": "hash", "data": v}
                serializable_data[k] = v
            else:
                serializable_data[k] = v

        return {
            "data": serializable_data,
            "sends_evictions": True,  # read by a follower (see leader_evicts)
            "expires": dict(getattr(self, "_expires", {})),
        }

    @staticmethod
    def _restore_typed(v):
        """The object a typed wrapper {"__type__": kind, "data": ...} stands for, or
        _NOT_TYPED when `v` is not one. A wrapper is taken for a typed value only if
        it has exactly those two keys, a kind that is known, and data of the shape
        that kind has. Anything else is a hash (one a client gave a field called
        "__type__", written by a version that did not wrap it), and is kept as it
        is: it never makes a restore fail or loses the key."""
        if type(v) is not dict or "__type__" not in v or len(v) != 2 or "data" not in v:
            return _NOT_TYPED
        kind, data = v["__type__"], v["data"]
        if kind == "hash" and type(data) is dict:
            return dict(data)
        if kind == "skiplist" and type(data) is dict:
            sl = SkipList()
            for member, score in data.items():
                sl.insert(score, member)
            return sl
        if kind == "set" and type(data) is list:
            return set(data)
        if kind == "deque" and type(data) is list:
            return deque(data)
        if kind == "stream" and type(data) is dict:
            return Stream.from_state(data)
        if kind == "hll" and type(data) is str:
            try:
                return HyperLogLog.from_bytes(base64.b64decode(data, validate=True))
            except ValueError:  # not base64, or not the size of a HyperLogLog
                return _NOT_TYPED
        return _NOT_TYPED

    def restore_snapshot_state(self, state: dict) -> None:
        """
        Restores memory and rebuilds complex objects from a JSON-safe envelope.
        """
        raw_data = state.get("data", {})
        self._expires = state.get("expires", {})
        self._data = {}

        for k, v in raw_data.items():
            restored = self._restore_typed(v)
            self._data[k] = v if restored is _NOT_TYPED else restored

        if hasattr(self, "_lru_clear"):
            self._lru_clear()
            # Restoring keeps every key, even above the cap: nothing is dropped
            # just by loading. The next write trims (see _touch_write).
            for k in self._data:
                self._bump_version(k)
                self._lru_tracker[k] = None

    def set_appendfsync(self, mode: str) -> str:
        """
        Dynamically shifts the I/O drivetrain while the engine is running.
        """

        if mode not in ("always", "everysec"):
            return "-ERR unsupported sync mode. Use 'always' or 'everysec'"

        self.appendfsync = mode

        if mode == "always":
            # Shifting to MAX SAFETY: Immediately flush any pending RAM buffers to disk
            if getattr(self, "aof_file", None) and not self.aof_file.closed:
                try:
                    self.aof_file.flush()
                    os.fsync(self.aof_file.fileno())
                except OSError:
                    pass
            return "+OK appendfsync set to always"

        if mode == "everysec":
            # Shifting to MAX SPEED: Make sure the background thread is actually alive
            if not hasattr(self, "_sync_thread") or not self._sync_thread.is_alive():
                self._shutdown_flag = False
                self._sync_thread = threading.Thread(
                    target=self._background_fsync, daemon=True
                )
                self._sync_thread.start()
            return "+OK appendfsync set to everysec"

    def _bump_version(self, key: str) -> None:
        """
        Increments the mutation tracker for a key (used for WATCH/EXEC locking)
        """

        self._versions[key] = self._versions.get(key, 0) + 1

    def shutdown(self):
        """
        Executes a clean shutdown. Stops the background I/O thread,
        and forces a final synchronous write to the physical disk

        (Basically Gracefully shutting down)....
        """

        self._shutdown_flag = (
            True  # signals the background thread to safely exit it's loop
        )

        if hasattr(self, "_sync_thread") and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=2.0)

        # Force one final, blocking flush of the RAM buffer to the SSD
        if hasattr(self, "aof_file") and not self.aof_file.closed:
            try:
                self.aof_file.flush()
                os.fsync(self.aof_file.fileno())
                self.aof_file.close()
                if self.debug_mode:
                    print(
                        "💾 [SHUTDOWN] Final AOF buffer flushed to disk successfully."
                    )

            except OSError as e:
                if self.debug_mode:
                    print(f"⚠️ [SHUTDOWN] Failed to flush final buffer: {e}")

    def _background_fsync(self):
        """
        The background I/O thread that flushes the OS buffer to disk once per second.
        """

        while not self._shutdown_flag:
            time.sleep(1.0)
            # Only hit the metal if the drivetrain is currently set to 'everysec'
            if (
                self.appendfsync == "everysec"
                and getattr(self, "aof_file", None)
                and not self.aof_file.closed
            ):
                try:
                    self.aof_file.flush()
                    os.fsync(self.aof_file.fileno())
                except OSError:
                    pass

    def _log_operation(self, *tokens):
        """
        Appends the raw command to AOF based on the active appendfsync policy.
        """

        if getattr(self, "_is_recovering", False):
            return

        if not tokens or not tokens[0]:
            return

        self.aof_file.write(aof.encode_record(tokens))

        # Only block the main Python thread if the user demands absolute safety
        if self.appendfsync == "always":
            self.aof_file.flush()
            try:
                os.fsync(self.aof_file.fileno())
            except OSError:
                pass

    def _evict_if_expired(self, key: str) -> bool:
        """Helper to passively check and evict an expired key. Returns True if evicted.

        The removal is logged, so that replay does not apply later writes on top
        of the dead key. It is not forwarded: followers expire keys themselves.
        Replay never expires anything, because it runs later than the writes did.
        """
        if getattr(self, "_is_recovering", False):
            return False
        if key in self._expires:
            if time.time() >= self._expires[key]:
                del self._data[key]
                del self._expires[key]
                self._lru_invalidate(key)  # keep cache coherent
                self._log_operation("DEL", key)
                return True
        return False

    def _evict_all_expired(self) -> int:
        """The Active Sweeper: Scans the entire engine for expired keys.
        Returns how many keys it removed."""
        current_time = time.time()
        keys_to_delete = []

        for key, exp_time in self._expires.items():
            if current_time > exp_time:
                keys_to_delete.append(key)

        for key in keys_to_delete:
            if key in self._data:
                del self._data[key]
            if key in self._expires:
                del self._expires[key]
            self._lru_invalidate(key)
            self._log_operation("DEL", key)
        return len(keys_to_delete)

    # ------------------------------------------------------------------
    # LRU ENGINE INTERNALS (Upgraded to True Global Eviction)
    # ------------------------------------------------------------------

    def _touch_read(self, key: str) -> None:
        """Tracks a read access. Bumps to MRU if found, updates telemetry."""
        if key in self._lru_tracker:
            self._lru_tracker.move_to_end(key)
            self._lru_hits += 1
        else:
            self._lru_misses += 1

    def _touch_write(self, key: str) -> None:
        """Tracks a write. If the engine hits the redline, executes the oldest key."""
        self._bump_version(key)

        if key in self._lru_tracker:
            self._lru_tracker.move_to_end(key)
        else:
            self._lru_tracker[key] = None

        # AOF replay never evicts: the log already holds a DEL for every real
        # eviction, and replay, which sees no reads, would pick other victims.
        # A follower leaves eviction to its leader, for the same reason.
        if getattr(self, "_is_recovering", False) or self.leader_evicts:
            return

        # RUTHLESS OOM PREVENTION
        while len(self._lru_tracker) > self._lru_maxsize:
            oldest_key, _ = self._lru_tracker.popitem(last=False)  # pop from head

            # Kill the actual data
            if oldest_key in self._data:
                del self._data[oldest_key]
                self._expires.pop(oldest_key, None)
                self._log_operation("DEL", oldest_key)
                self._group_outbox.append(["DEL", oldest_key])
                if self.debug_mode:
                    print(f"⚠️ [OOM PREVENTION] Evicted '{oldest_key}' to free up RAM.")

    def _lru_invalidate(self, key: str) -> None:
        """Removes a single key from the tracker (call on explicitly delete/expire)."""
        self._lru_tracker.pop(key, None)

    def _lru_clear(self) -> None:
        """Wipes the entire cache tracker (call on FLUSHALL)."""
        self._lru_tracker.clear()

    def lru_stats(self) -> dict:
        """Returns  brilliant cache telemetry."""
        total = self._lru_hits + self._lru_misses
        hit_rate = (self._lru_hits / total * 100) if total else 0.0
        return {
            "hits": self._lru_hits,
            "misses": self._lru_misses,
            "hit_rate_pct": round(hit_rate, 2),
            "tracked_keys": len(self._lru_tracker),
            "max_size": self._lru_maxsize,
        }

    # ------------------------------------------------------------------
    # PERIODIC HOUSEKEEPING
    # CPython cannot move live objects, so there is no Redis-style active
    # defrag. What a pure-Python store can do is keep its bookkeeping honest:
    # expire keys nobody touches, keep the LRU tracker and the expiry map in
    # step with the data, and rebuild containers that never shrink on delete.
    # The caller must hold the engine lock (CommandHandler.run_housekeeping
    # and the HOUSEKEEP command both do).
    # ------------------------------------------------------------------

    def _compact_container(self, name: str) -> int:
        """Rebuilds a dict-like attribute if deletions left it mostly empty.
        Returns the bytes reclaimed (0 when it was already compact)."""
        old = getattr(self, name)
        old_size = sys.getsizeof(old)
        if old_size < _HK_MIN_BYTES:
            return 0
        fresh = type(old)(old)  # a copy is built compactly, order preserved
        gain = old_size - sys.getsizeof(fresh)
        if gain >= _HK_MIN_GAIN and gain >= old_size // 4:
            setattr(self, name, fresh)
            return gain
        return 0

    def housekeeping(self) -> dict:
        """One maintenance pass. Safe to run at any time under the engine lock."""
        started = time.perf_counter()

        # 1. Active expiry: free keys that expired but were never touched again.
        expired = self._evict_all_expired()

        # 2. Expiry entries whose key is gone (a stale one would make
        #    _evict_if_expired fail on its `del self._data[key]`).
        stale_exp = [k for k in self._expires if k not in self._data]
        for k in stale_exp:
            del self._expires[k]

        # 3. LRU tracker <-> data. A ghost tracker entry holds a slot that a
        #    live key needs, so the engine evicts live data too early.
        ghosts = [k for k in self._lru_tracker if k not in self._data]
        for k in ghosts:
            del self._lru_tracker[k]
        # Data the tracker lost sight of would escape the eviction bound.
        # Adopt it at the cold end, so it is the first to go under pressure.
        untracked = [k for k in self._data if k not in self._lru_tracker]
        for k in untracked:
            self._lru_tracker[k] = None
            self._lru_tracker.move_to_end(k, last=False)

        # 4. Containers that never shrink after mass deletes.
        reclaimed = sum(
            self._compact_container(n) for n in ("_data", "_expires", "_lru_tracker")
        )

        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        self._hk_last_run = time.time()
        self._hk_last_ms = duration_ms
        t = self._hk_totals
        t["runs"] += 1
        t["expired"] += expired
        t["expire_orphans"] += len(stale_exp)
        t["lru_orphans"] += len(ghosts)
        t["lru_adopted"] += len(untracked)
        t["reclaimed_bytes"] += reclaimed

        return {
            "expired": expired,
            "expire_orphans": len(stale_exp),
            "lru_orphans": len(ghosts),
            "lru_adopted": len(untracked),
            "reclaimed_bytes": reclaimed,
            "duration_ms": duration_ms,
            "keys": len(self._data),
        }

    def housekeeping_stats(self) -> dict:
        return {
            **self._hk_totals,
            "last_run": self._hk_last_run,
            "last_duration_ms": self._hk_last_ms,
        }

    def _log_slow_command(self, tokens: list, duration_us: int):
        """
        Checks if a command exceeded the execution threshold and logs it.
        """

        if self.slowlog_slower_than < 0:
            return  # Slowlog is disabled if threshold is negative

        if duration_us >= self.slowlog_slower_than:
            self.slowblog_id_counter += 1
            entry = [
                self.slowblog_id_counter,
                int(time.time()),
                duration_us,
                [str(t) for t in tokens],
            ]
            self._slowlog_queue.append(entry)

    def slowlog_get(self, count: Optional[int] = None) -> list:
        """
        Retuns the most recent slow log queries
        """

        logs = list(self._slowlog_queue)
        logs.reverse()

        if count is not None and count >= 0:
            return logs[:count]

        return logs

    def slowlog_len(self) -> int:
        """
        Returns the total number of items currently in slowlog
        """

        return len(self._slowlog_queue)

    def slowlog_reset(self) -> None:
        """
        Clears all slowlog entries
        """

        self._slowlog_queue.clear()

    # ------------------------------------------------------------------
    # COMMANDS (Wired into the LRU Tracker globally)
    # ------------------------------------------------------------------

    def set(self, key: str, value: str) -> None:
        self._log_operation("SET", key, value)
        self._data[key] = value
        if key in self._expires:
            del self._expires[key]
        self._touch_write(key)

    def get(self, key: str) -> Optional[str]:
        if self.debug_mode:
            print(f"\n🕵️  DEBUG REPL: Engine asked for key -> '{key}'")

        if self._evict_if_expired(key):
            self._touch_read(key)  # will register as a miss
            return None

        self._touch_read(key)
        val = self._data.get(key)
        if isinstance(val, (HyperLogLog, Stream)):
            raise TypeError(self._WRONGTYPE)
        return val

    def delete(self, key: str) -> int:
        self._evict_if_expired(key)
        if key in self._data:
            self._bump_version(key)
            self._log_operation("DEL", key)
            del self._data[key]
            self._expires.pop(key, None)
            self._lru_invalidate(key)
            return 1
        return 0

    def exists(self, key: str) -> int:
        self._evict_if_expired(key)
        self._touch_read(key)
        return 1 if key in self._data else 0

    def expiry_of(self, key: str) -> Optional[float]:
        """The unix time at which `key` expires, or None."""
        return self._expires.get(key)

    def set_expire(self, key: str, seconds: int) -> int:
        return self.set_expire_at(key, time.time() + seconds)

    def set_expire_at(self, key: str, absolute_expire_time: float) -> int:
        if self._evict_if_expired(key) or key not in self._data:
            return 0
        self._log_operation("EXPIREAT", key, absolute_expire_time)
        self._expires[key] = absolute_expire_time
        return 1

    def keys(self) -> dict:
        self._evict_all_expired()
        result = {}
        for k, val in self._data.items():
            if k in self._expires and self._expires[k] < time.time():
                continue

            if isinstance(val, deque):
                k_type, k_len = "list", str(len(val))
            elif isinstance(val, set):
                k_type, k_len = "set", str(len(val))
            elif isinstance(val, dict):
                k_type, k_len = "hash", str(len(val))
            elif isinstance(val, SkipList):
                k_type, k_len = "zset", str(len(val))
            elif isinstance(val, Stream):
                k_type, k_len = "stream", str(len(val))
            elif isinstance(val, HyperLogLog):
                k_type, k_len = "string", str(len(val.registers))
            else:
                k_type, k_len = "string", str(len(str(val)))

            ttl = int(self._expires[k] - time.time()) if k in self._expires else -1
            result[k] = {"type": k_type, "ttl": ttl, "length": k_len}
        return result

    def ttl(self, key: str) -> int:
        self._evict_if_expired(key)
        if key not in self._data:
            return -2
        if key not in self._expires:
            return -1
        return int(self._expires[key] - time.time())

    def flushall(self) -> None:
        self._log_operation("FLUSHALL")
        self._data.clear()
        self._expires.clear()
        self._lru_clear()
        self._versions.clear()

    def save(self):
        """
        Safely flushes memory to a snapshot file using an atomic swap.
        """
        main_file = "kedis.snapshot"
        temp_file = "kedis.snapshot.tmp"

        try:
            # 🚀 FIX: Use the extracted snapshot state method
            safe_state = self.get_snapshot_state()
            # Written by a version that keeps the AOF complete (see _keep_old_snapshot).
            safe_state["aof_complete"] = True

            # 1. Write to a temporary file first
            with open(temp_file, "w") as f:
                json.dump(safe_state, f)

                f.flush()
                os.fsync(f.fileno())

            # 🚀 Issue 10 FIX: Added atomic swap
            # 3. Atomically swap the temp file over the main file
            os.replace(temp_file, main_file)
            return True

        except Exception as e:
            # Cleanup the debris if the write exploded mid-flight
            if os.path.exists(temp_file):
                os.remove(temp_file)
            print(f"SAVE ERROR: {e}")
            return False

    def load(self, filename: str = "kedis.snapshot") -> None:
        """
        Rebuilds the memory map and restores complex data structures from disk.
        """
        if os.path.exists(filename):
            try:
                with open(filename, "r") as f:
                    state = json.load(f)
                    # 🚀 FIX: Use the extracted restoration method
                    self.restore_snapshot_state(state)
            except Exception as e:
                print(f"DEBUG: Load failed - {e}")

    @contextlib.contextmanager
    def _aof_records(self):
        """Yields an iterator of token lists, one per logged command, read from
        framed records or legacy lines (see aof.py). When the loop finishes, a
        file that ends in a torn or malformed record is cut back to its last
        good record so later appends are never stranded behind it."""
        result = aof.ScanResult()
        if os.path.getsize(self.aof_filename) == 0:
            yield iter(())
            return
        with open(self.aof_filename, "rb") as f:
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf:
                yield (tokens for tokens, _ in aof.scan(buf, result))
        if result.status != "ok":
            self._repair_aof(result)

    def _repair_aof(self, result):
        path = self.aof_filename
        if result.status == "corrupt":
            backup = f"{path}.corrupt"
            if os.path.exists(backup):
                backup = f"{backup}.{int(time.time())}"
            shutil.copyfile(path, backup)
            print(
                f"AOF: malformed record at byte {result.good_end} "
                f"({result.reason}); replay stopped there. The original file was "
                f"saved as {backup} and the log was cut back to the last good record."
            )
        else:
            lost = os.path.getsize(path) - result.good_end
            print(
                f"AOF: discarded an incomplete final record ({lost} bytes) "
                "left by an interrupted write."
            )
        with open(path, "r+b") as f:
            f.truncate(result.good_end)
            f.flush()
            os.fsync(f.fileno())

    def _drop_if_replaced(self, cmd: str, key: str) -> None:
        """Older logs have no DEL for a key that expired while the server ran.
        A write of another type to such a key proves it was gone by then, so
        replay starts the key afresh instead of failing on the old value."""
        kinds = {
            "LPUSH": deque,
            "RPUSH": deque,
            "SADD": set,
            "HSET": dict,
            "ZADD": SkipList,
            "SETBIT": str,
            "BITFIELD": str,
            "PFADD": HyperLogLog,
            "PFMERGE": HyperLogLog,
            "XADD": Stream,
            "XADDB64": Stream,
        }
        kind = kinds.get(cmd)
        if kind is None or key not in self._data:
            return
        expired = self._expires.get(key, float("inf")) <= time.time()
        if expired and not isinstance(self._data[key], kind):
            del self._data[key]
            del self._expires[key]
            self._lru_invalidate(key)

    def recover_from_aof(self) -> int:
        """Replays the log. Returns how many records it held."""
        if not os.path.exists(self.aof_filename):
            return 0

        replayed = 0
        with self._aof_records() as records:
            for tokens in records:
                if not tokens:
                    continue
                replayed += 1
                cmd = tokens[0].upper()

                if len(tokens) >= 2:
                    self._drop_if_replaced(cmd, tokens[1])

                if cmd == "SET" and len(tokens) >= 3:
                    self._data[tokens[1]] = " ".join(tokens[2:])
                    self._expires.pop(tokens[1], None)
                    self._touch_write(tokens[1])
                elif cmd == "DEL" and len(tokens) >= 2:
                    self._data.pop(tokens[1], None)
                    self._expires.pop(tokens[1], None)
                    self._lru_invalidate(tokens[1])
                elif cmd == "EXPIREAT" and len(tokens) >= 3:
                    self._expires[tokens[1]] = float(tokens[2])
                elif cmd == "FLUSHALL":
                    self.flushall()
                elif cmd == "LPUSH" and len(tokens) >= 3:
                    key = tokens[1]
                    if key not in self._data:
                        self._data[key] = deque()
                    for val in tokens[2:]:
                        self._data[key].appendleft(val)
                    self._touch_write(key)
                elif cmd == "RPUSH" and len(tokens) >= 3:
                    key = tokens[1]
                    if key not in self._data:
                        self._data[key] = deque()
                    self._data[key].extend(tokens[2:])
                    self._touch_write(key)
                elif cmd in ("LSET", "LTRIM", "LINSERT", "LREM"):
                    key = tokens[1]
                    items = self._data.get(key)
                    if isinstance(items, deque):
                        if cmd == "LSET":
                            items[int(tokens[2])] = tokens[3]
                        elif cmd == "LTRIM":
                            trim_list(items, int(tokens[2]), int(tokens[3]))
                        elif cmd == "LINSERT":
                            before = tokens[2] == "BEFORE"
                            insert_in_list(items, before, tokens[3], tokens[4])
                        else:
                            remove_from_list(items, int(tokens[2]), tokens[3])
                        self._list_changed(key)
                elif cmd == "LPOP" and len(tokens) >= 2:
                    key = tokens[1]
                    if (
                        key in self._data
                        and isinstance(self._data[key], deque)
                        and self._data[key]
                    ):
                        self._data[key].popleft()
                        self._touch_write(key)
                        if not self._data[key]:
                            del self._data[key]
                            self._expires.pop(key, None)
                            self._lru_invalidate(key)
                elif cmd == "RPOP" and len(tokens) >= 2:
                    key = tokens[1]
                    if (
                        key in self._data
                        and isinstance(self._data[key], deque)
                        and self._data[key]
                    ):
                        self._data[key].pop()
                        self._touch_write(key)
                        if not self._data[key]:
                            del self._data[key]
                            self._expires.pop(key, None)
                            self._lru_invalidate(key)
                elif cmd == "SADD" and len(tokens) >= 3:
                    key = tokens[1]
                    if key not in self._data:
                        self._data[key] = set()
                    self._data[key].update(tokens[2:])
                    self._touch_write(key)
                elif cmd == "SREM" and len(tokens) >= 3:
                    key = tokens[1]
                    if key in self._data and isinstance(self._data[key], set):
                        self._data[key].difference_update(tokens[2:])
                        self._touch_write(key)
                        if not self._data[key]:
                            del self._data[key]
                            self._expires.pop(key, None)
                            self._lru_invalidate(key)
                elif cmd == "HDEL" and len(tokens) >= 3:
                    key = tokens[1]
                    if isinstance(self._data.get(key), dict):
                        for field in tokens[2:]:
                            self._data[key].pop(field, None)
                        self._touch_write(key)
                        if not self._data[key]:
                            del self._data[key]
                            self._expires.pop(key, None)
                            self._lru_invalidate(key)
                elif cmd == "HSET" and len(tokens) >= 4:
                    key = tokens[1]
                    if key not in self._data:
                        self._data[key] = {}
                    self._data[key][tokens[2]] = " ".join(tokens[3:])
                    self._touch_write(key)
                elif cmd == "ZREM" and len(tokens) >= 3:
                    key = tokens[1]
                    if isinstance(self._data.get(key), SkipList):
                        for member in tokens[2:]:
                            self._data[key].remove(member)
                        self._touch_write(key)
                        if not len(self._data[key]):
                            del self._data[key]
                            self._expires.pop(key, None)
                            self._lru_invalidate(key)
                elif cmd == "ZADD" and len(tokens) >= 4:
                    key = tokens[1]
                    if key not in self._data:
                        self._data[key] = SkipList()
                    self._data[key].insert(float(tokens[2]), " ".join(tokens[3:]))
                    self._touch_write(key)
                elif cmd == "PFADD" and len(tokens) >= 2:
                    key = tokens[1]
                    hll = self._data.get(key)
                    if hll is None:
                        hll = HyperLogLog()
                        self._data[key] = hll
                    elif not isinstance(hll, HyperLogLog):
                        continue
                    for element in tokens[2:]:
                        hll.add(element)
                    self._touch_write(key)
                elif cmd == "PFMERGE" and len(tokens) >= 2:
                    dest = tokens[1]
                    hll = self._data.get(dest)
                    if hll is None:
                        hll = HyperLogLog()
                        self._data[dest] = hll
                    elif not isinstance(hll, HyperLogLog):
                        continue
                    for src in tokens[2:]:
                        other = self._data.get(src)
                        if isinstance(other, HyperLogLog):
                            hll.merge(other)
                    self._touch_write(dest)
                elif cmd == "PFLOAD" and len(tokens) == 3:
                    self._data[tokens[1]] = HyperLogLog.from_bytes(
                        base64.b64decode(tokens[2])
                    )
                    self._touch_write(tokens[1])
                elif cmd == "SETBIT" and len(tokens) == 4:
                    # _log_operation is a no-op while recovering, so replaying
                    # through the public method cannot re-log the command.
                    try:
                        self.setbit(tokens[1], int(tokens[2]), int(tokens[3]))
                    except (ValueError, TypeError):
                        continue
                elif cmd == "BITFIELD" and len(tokens) >= 2:
                    try:
                        ops = parse_bitfield(tokens[2:], self.MAX_BIT_OFFSET)
                        self.bitfield(tokens[1], ops, tokens[2:])
                    except (ValueError, TypeError):
                        continue
                elif cmd == "BITOP" and len(tokens) >= 4:
                    try:
                        self.bitop(tokens[1], tokens[2], *tokens[3:])
                    except (ValueError, TypeError):
                        continue
                elif cmd == "SETB64" and len(tokens) == 3:
                    # Internal AOF-only record: a string value that cannot be
                    # written as a bare token (whitespace, control or non-ASCII
                    # characters, empty). Bitmaps routinely contain such bytes.
                    # "-" is the sentinel for the empty string (base64 of ""
                    # is empty, which would vanish from a tokenized line).
                    try:
                        decoded = (
                            ""
                            if tokens[2] == "-"
                            else base64.b64decode(tokens[2]).decode(
                                "utf-8", "surrogatepass"
                            )
                        )
                    except ValueError:
                        continue
                    self._data[tokens[1]] = decoded
                    self._expires.pop(tokens[1], None)
                    self._touch_write(tokens[1])
                elif cmd in ("XADD", "XADDB64") and len(tokens) >= 4:
                    # Records always carry the resolved ID, never '*'.
                    key, id_text = tokens[1], tokens[2]
                    try:
                        if cmd == "XADD":
                            fields = tokens[3:]
                        else:
                            fields = json.loads(
                                base64.b64decode(tokens[3]).decode("ascii")
                            )
                        stream = self._data.get(key)
                        if stream is None:
                            stream = Stream()
                        elif not isinstance(stream, Stream):
                            continue
                        stream.add(fields, id_text)
                    except (ValueError, StreamError):
                        continue
                    self._data[key] = stream
                    self._touch_write(key)
                elif cmd == "XDEL" and len(tokens) >= 3:
                    stream = self._data.get(tokens[1])
                    if isinstance(stream, Stream):
                        try:
                            stream.delete(*[parse_id(t) for t in tokens[2:]])
                        except StreamError:
                            continue
                        self._touch_write(tokens[1])
                elif cmd == "XTRIM" and len(tokens) == 4:
                    stream = self._data.get(tokens[1])
                    if isinstance(stream, Stream):
                        try:
                            if tokens[2].upper() == "MAXLEN":
                                stream.trim(maxlen=int(tokens[3]))
                            elif tokens[2].upper() == "MINID":
                                stream.trim(minid=parse_id(tokens[3]))
                            else:
                                continue
                        except (ValueError, StreamError):
                            continue
                        self._touch_write(tokens[1])
                elif cmd in GROUP_RECORD_KINDS and len(tokens) >= 3:
                    # Resolved consumer-group records (see Stream.apply_group_record).
                    # _log_operation is a no-op while recovering: no re-logging.
                    try:
                        self.apply_group_record(tokens)
                    except (StreamError, TypeError, ValueError):
                        continue
                elif cmd == "XSTATE" and len(tokens) == 4:
                    # Internal AOF-only record written by compaction: restores
                    # the top ID and lifetime counter (also for empty streams).
                    try:
                        last_id = parse_id(tokens[2])
                        added = int(tokens[3])
                    except (ValueError, StreamError):
                        continue
                    stream = self._data.get(tokens[1])
                    if stream is None:
                        stream = Stream()
                        self._data[tokens[1]] = stream
                    if isinstance(stream, Stream):
                        stream.last_id = last_id
                        stream.entries_added = added
                        self._touch_write(tokens[1])
        return replayed

    def compact_aof(self):
        """Compacts the AOF size down to only active and living keys"""
        aof_dir, aof_base = os.path.split(self.aof_filename)
        temp_file = os.path.join(aof_dir, f"temp_{aof_base}")
        try:
            with open(temp_file, "wb") as f:

                def emit(*tokens):
                    f.write(aof.encode_record(tokens))

                # "Start from nothing": a compacted log is never empty, so an
                # empty store cannot be refilled from an old snapshot.
                emit("FLUSHALL")

                for key, value in self._data.items():
                    if isinstance(value, deque):
                        items = list(value)
                        for i in range(0, len(items), AOF_CHUNK):
                            emit("RPUSH", key, *items[i : i + AOF_CHUNK])
                    elif isinstance(value, set):
                        members = list(value)
                        for i in range(0, len(members), AOF_CHUNK):
                            emit("SADD", key, *members[i : i + AOF_CHUNK])
                    elif isinstance(value, dict):
                        for h_field, h_val in value.items():
                            emit("HSET", key, h_field, h_val)
                    elif isinstance(value, SkipList):
                        flat_list = value.get_range(0, -1, withscores=True)
                        for i in range(0, len(flat_list), 2):
                            emit("ZADD", key, flat_list[i + 1], flat_list[i])
                    elif isinstance(value, Stream):
                        for sid_text, fields in value.range():
                            emit(*self._stream_entry_tokens(key, sid_text, fields))
                        emit(
                            "XSTATE",
                            key,
                            format_id(value.last_id),
                            value.entries_added,
                        )
                        for g in value.groups.values():
                            emit("XGROUP", key, g.name, format_id(g.last_id))
                            for c in g.consumers.values():
                                emit(
                                    "XGCONS", key, g.name, c.name, c.seen_ms, c.active_ms
                                )
                            for sid in g._pel_ids:
                                p = g.pel[sid]
                                emit(
                                    "XGPEL",
                                    key,
                                    g.name,
                                    p.consumer,
                                    format_id(sid),
                                    p.delivery_ms,
                                    p.count,
                                )
                    elif isinstance(value, HyperLogLog):
                        emit(
                            "PFLOAD",
                            key,
                            base64.b64encode(value.to_bytes()).decode("ascii"),
                        )
                    else:
                        emit("SET", key, str(value))

                for key, exp_time in self._expires.items():
                    # A past time is kept too: without it, a key that expired
                    # but was not yet removed would come back for good.
                    emit("EXPIREAT", key, exp_time)

                f.flush()
                os.fsync(f.fileno())

            if os.name == "nt":
                if hasattr(self, "aof_file") and not self.aof_file.closed:
                    self.aof_file.close()
                time.sleep(0.1)
                if os.path.exists(self.aof_filename):
                    os.remove(self.aof_filename)
                os.rename(temp_file, self.aof_filename)
                self.aof_file = open(self.aof_filename, "ab")
            else:
                os.replace(temp_file, self.aof_filename)
                if hasattr(self, "aof_file") and not self.aof_file.closed:
                    self.aof_file.close()
                self.aof_file = open(self.aof_filename, "ab")
            return True
        except Exception as e:
            if os.path.exists(temp_file):
                os.remove(temp_file)
            print(f"Compaction failed: {e}")
            return False

    def _keep_old_snapshot(self):
        """Before 0.4.0 the log could be partial (after a follower's full sync, or
        a boot from a snapshot alone), with the rest only in the snapshot. Such a
        snapshot is no longer loaded, so copy it where a SAVE won't overwrite it."""
        main_file, kept = "kedis.snapshot", "kedis.snapshot.pre-0.4"
        if not os.path.exists(main_file) or os.path.exists(kept):
            return
        try:
            with open(main_file, "r") as f:
                if json.load(f).get("aof_complete"):
                    return
        except (OSError, ValueError, AttributeError):
            pass  # unreadable: keep a copy all the same
        shutil.copyfile(main_file, kept)
        print(
            f"NOTICE: started from the AOF alone. {main_file} is from an older "
            f"version and was not loaded; a copy is in {kept}."
        )

    def _load_snapshot(self):
        """
        Restores database state from atomic snapshot file on boot
        """
        main_file = "kedis.snapshot"

        if os.path.exists(main_file):
            try:
                # 🚀 FIX: Delegate to the new load method to safely unpack envelopes on startup
                self.load(main_file)
                print(
                    f"✓ Snapshot recovery successful: {len(self._data)} keys restored to RAM."
                )

            except Exception as e:
                print(f"❌ CRITICAL: Failed to load snapshot: {e}")
                self._data = {}  # Failsafe to an empty engine if the file is completely destroyed

    # LIST OPERATIONS
    def lpush(self, key: str, *values: str) -> int:
        self._evict_if_expired(key)
        if key in self._data and not isinstance(self._data[key], deque):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        if key not in self._data:
            self._data[key] = deque()

        for val in values:
            self._data[key].appendleft(val)

        self._log_operation("LPUSH", key, *values)
        self._touch_write(key)
        return len(self._data[key])

    def lrange(self, key: str, start: int, stop: int) -> list:
        self._evict_if_expired(key)
        self._touch_read(key)
        if key not in self._data:
            return []
        if not isinstance(self._data[key], deque):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )

        target_list = self._data[key]
        length = len(target_list)
        # Negative indexes count from the tail (-1 is the last element); an
        # out-of-range start is clamped to the head, a stop past the end to
        # the tail, and an inverted or empty range yields [].
        if start < 0:
            start = max(length + start, 0)
        if stop < 0:
            stop = length + stop
        stop = min(stop, length - 1)
        if start > stop:
            return []
        return list(itertools.islice(target_list, start, stop + 1))

    def _list_at(self, key: str) -> Optional[deque]:
        """The list at `key`, or None if there is no such key."""
        self._evict_if_expired(key)
        value = self._data.get(key)
        if value is not None and not isinstance(value, deque):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return value

    def _list_changed(self, key: str) -> None:
        """After a removal: marks the write and drops a list left empty."""
        self._touch_write(key)
        if not self._data[key]:
            del self._data[key]
            self._expires.pop(key, None)
            self._lru_invalidate(key)

    def llen(self, key: str) -> int:
        items = self._list_at(key)
        self._touch_read(key)
        return 0 if items is None else len(items)

    def lindex(self, key: str, index: int) -> Optional[str]:
        items = self._list_at(key)
        self._touch_read(key)
        if items is None or not -len(items) <= index < len(items):
            return None
        return items[index]

    def lset(self, key: str, index: int, value: str) -> None:
        items = self._list_at(key)
        if items is None:
            raise ValueError("no such key")
        if not -len(items) <= index < len(items):
            raise ValueError("index out of range")
        items[index] = value
        self._log_operation("LSET", key, index, value)
        self._touch_write(key)

    def ltrim(self, key: str, start: int, stop: int) -> None:
        items = self._list_at(key)
        if items is not None and trim_list(items, start, stop):
            self._log_operation("LTRIM", key, start, stop)
            self._list_changed(key)

    def linsert(self, key: str, before: bool, pivot: str, value: str) -> int:
        """The new length, -1 if `pivot` is not in the list, 0 if no list."""
        items = self._list_at(key)
        if items is None:
            return 0
        if not insert_in_list(items, before, pivot, value):
            return -1
        where = "BEFORE" if before else "AFTER"
        self._log_operation("LINSERT", key, where, pivot, value)
        self._touch_write(key)
        return len(items)

    def lrem(self, key: str, count: int, value: str) -> int:
        items = self._list_at(key)
        if items is None:
            return 0
        removed = remove_from_list(items, count, value)
        if removed:
            self._log_operation("LREM", key, count, value)
            self._list_changed(key)
        return removed

    def rpush(self, key: str, *values: str) -> int:
        self._evict_if_expired(key)
        if key in self._data and not isinstance(self._data[key], deque):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        if key not in self._data:
            self._data[key] = deque()

        for val in values:
            self._data[key].append(val)

        self._log_operation("RPUSH", key, *values)
        self._touch_write(key)
        return len(self._data[key])

    def lpop(self, key: str) -> Optional[str]:
        self._evict_if_expired(key)
        if key not in self._data:
            return None
        if not isinstance(self._data[key], deque):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        if not self._data[key]:
            return None

        popped_value = self._data[key].popleft()
        self._log_operation("LPOP", key)
        self._touch_write(key)

        if len(self._data[key]) == 0:
            del self._data[key]
            self._expires.pop(key, None)
            self._lru_invalidate(key)
        return popped_value

    def rpop(self, key: str) -> Optional[str]:
        self._evict_if_expired(key)
        if key not in self._data:
            return None
        if not isinstance(self._data[key], deque):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        if not self._data[key]:
            return None

        popped_value = self._data[key].pop()
        self._log_operation("RPOP", key)
        self._touch_write(key)

        if len(self._data[key]) == 0:
            del self._data[key]
            self._expires.pop(key, None)
            self._lru_invalidate(key)
        return popped_value

    # SET OPERATIONS
    def sadd(self, key: str, *members: str) -> int:
        self._evict_if_expired(key)
        if key in self._data and not isinstance(self._data[key], set):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        if key not in self._data:
            self._data[key] = set()

        initial_len = len(self._data[key])
        self._data[key].update(members)
        added_count = len(self._data[key]) - initial_len

        if added_count > 0:
            self._log_operation("SADD", key, *members)
        self._touch_write(key)
        return added_count

    def smembers(self, key: str) -> list[str]:
        self._evict_if_expired(key)
        self._touch_read(key)
        if key not in self._data:
            return []
        if not isinstance(self._data[key], set):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return list(self._data[key])

    def srem(self, key: str, *members: str) -> int:
        self._evict_if_expired(key)
        if key not in self._data:
            return 0
        if not isinstance(self._data[key], set):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )

        initial_len = len(self._data[key])
        self._data[key].difference_update(members)
        removed_count = initial_len - len(self._data[key])

        if removed_count > 0:
            self._log_operation("SREM", key, *members)
            self._touch_write(key)

        if len(self._data[key]) == 0:
            del self._data[key]
            self._expires.pop(key, None)
            self._lru_invalidate(key)
        return removed_count

    def _set_at(self, key: str) -> Optional[set]:
        """The set at `key`, or None if there is no such key."""
        self._evict_if_expired(key)
        value = self._data.get(key)
        if value is not None and not isinstance(value, set):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return value

    def sfields(self, key: str) -> set:
        """The set at `key` for reading (do not modify): empty if missing."""
        members = self._set_at(key)
        self._touch_read(key)
        return set() if members is None else members

    def scombine(self, operation, keys) -> list:
        """set.intersection / union / difference over the sets at `keys`. Every
        key's type is checked, even when the answer is already known."""
        sets = [self.sfields(key) for key in keys]
        return list(operation(*sets))

    def spop(self, key: str, count: int = 1) -> list:
        """Removes up to `count` random members and returns them."""
        members = self._set_at(key)
        if members is None or count == 0:
            return []
        picked = random.sample(list(members), min(count, len(members)))
        # AOF and followers get the members chosen here: they must not choose.
        self.srem(key, *picked)
        self._group_outbox.append(["SREM", key, *picked])
        return picked

    # HASH OPERATIONS
    def hset(self, key: str, field: str, value: str) -> int:
        self._evict_if_expired(key)
        if key in self._data and not isinstance(self._data[key], dict):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        if key not in self._data:
            self._data[key] = {}

        is_new = 1 if field not in self._data[key] else 0
        self._data[key][field] = value

        self._log_operation("HSET", key, field, value)
        self._touch_write(key)
        return is_new

    def hget(self, key: str, field: str) -> Optional[str]:
        self._evict_if_expired(key)
        self._touch_read(key)
        if key not in self._data:
            return None
        if not isinstance(self._data[key], dict):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return self._data[key].get(field)

    def hgetall(self, key: str) -> dict:
        self._evict_if_expired(key)
        self._touch_read(key)
        if key not in self._data:
            return {}
        if not isinstance(self._data[key], dict):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return self._data[key]

    def _hash_at(self, key: str) -> Optional[dict]:
        """The hash at `key`, or None if there is no such key."""
        self._evict_if_expired(key)
        value = self._data.get(key)
        if value is not None and not isinstance(value, dict):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return value

    def hdel(self, key: str, *fields: str) -> int:
        h = self._hash_at(key)
        if h is None:
            return 0
        removed = [f for f in dict.fromkeys(fields) if f in h]
        if not removed:
            return 0
        for field in removed:
            del h[field]
        self._log_operation("HDEL", key, *removed)
        self._touch_write(key)
        if not h:  # no empty hashes
            del self._data[key]
            self._expires.pop(key, None)
            self._lru_invalidate(key)
        return len(removed)

    def hfields(self, key: str) -> dict:
        """The hash at `key` for reading: empty if there is no such key."""
        h = self._hash_at(key)
        self._touch_read(key)
        return {} if h is None else h

    def hincrby(self, key: str, field: str, amount: int) -> int:
        h = self._hash_at(key)
        current = "0" if h is None else h.get(field, "0")
        number = parse_int64(current)
        if number is None:
            raise ValueError("hash value is not an integer")
        total = number + amount
        if not INT64_MIN <= total <= INT64_MAX:
            raise ValueError("increment or decrement would overflow")
        self.hset(key, field, str(total))  # logged as the result, not the step
        return total

    # ZSET OPERATIONS
    def zadd(self, key: str, score: float, member: str) -> int:
        self._evict_if_expired(key)
        if key in self._data and not isinstance(self._data[key], SkipList):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        score = float(score)
        if math.isnan(score):
            raise ValueError("value is not a valid float")
        if key not in self._data:
            self._data[key] = SkipList()

        is_new = self._data[key].insert(score, member)
        self._log_operation("ZADD", key, score, member)
        self._touch_write(key)
        return is_new

    def zrange(self, key: str, start: int, stop: int, withscores: bool = False) -> list:
        self._evict_if_expired(key)
        self._touch_read(key)
        if key not in self._data:
            return []
        if not isinstance(self._data[key], SkipList):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return self._data[key].get_range(start, stop, withscores)

    def _zset_at(self, key: str) -> Optional[SkipList]:
        """The sorted set at `key`, or None if there is no such key."""
        self._evict_if_expired(key)
        value = self._data.get(key)
        if value is not None and not isinstance(value, SkipList):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return value

    def zfields(self, key: str) -> SkipList:
        """The sorted set at `key` for reading: empty if there is no such key."""
        zset = self._zset_at(key)
        self._touch_read(key)
        return SkipList() if zset is None else zset

    def zrem(self, key: str, *members: str) -> int:
        zset = self._zset_at(key)
        if zset is None:
            return 0
        removed = [m for m in dict.fromkeys(members) if zset.remove(m)]
        if not removed:
            return 0
        self._log_operation("ZREM", key, *removed)
        self._touch_write(key)
        if not len(zset):  # no empty sorted sets
            del self._data[key]
            self._expires.pop(key, None)
            self._lru_invalidate(key)
        return len(removed)

    def zincrby(self, key: str, increment: float, member: str) -> float:
        zset = self._zset_at(key)
        old = None if zset is None else zset.member_map.get(member)
        total = increment if old is None else old + increment
        if math.isnan(total):  # inf + -inf
            raise ValueError("resulting score is not a number (NaN)")
        self.zadd(key, total, member)  # logged as the result, not the step
        return total

    # ------------------------------------------------------------------
    # BITMAP OPERATIONS
    # Real Redis has no separate "bitmap" type — SETBIT/GETBIT/BITCOUNT
    # all operate directly on the String type's raw bytes. We do the
    # same: a bitmap-backed key is stored as an ordinary str, where each
    # character's ordinal (0-255) represents one byte. This keeps
    # bitmap keys fully compatible with TYPE (already reports "string"
    # for anything that isn't a list/set/hash/zset) and with the
    # existing KESP string encoder — no wire-protocol changes needed.
    #
    # A bitmap is the value's bytes: its UTF-8 encoding, with bytes that
    # are not valid UTF-8 carried as U+DC80..U+DCFF (see textcodec.py). So
    # SETBIT/BITOP write exact bytes, GET returns them unchanged, and
    # BITCOUNT on plain text counts the bits of its UTF-8 bytes, as Redis does.
    # ------------------------------------------------------------------

    # Redis's limit: a bit offset must fall inside a 512 MB string.
    MAX_BIT_OFFSET = 2**32 - 1

    def _get_bitmap_bytes(self, key: str) -> bytearray:
        """Returns the bytes backing a key, empty if absent."""
        if key not in self._data:
            return bytearray()
        val = self._data[key]
        if not isinstance(val, str):
            raise TypeError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return bytearray(to_bytes(val))

    def setbit(self, key: str, offset: int, bit: int) -> int:
        self._evict_if_expired(key)
        if not 0 <= offset <= self.MAX_BIT_OFFSET:
            raise ValueError("bit offset is not an integer or out of range")
        if bit not in (0, 1):
            raise ValueError("bit is not an integer or out of range")

        byte_index, bit_index = divmod(offset, 8)

        raw_bytes = self._get_bitmap_bytes(key)
        # Grow with zero bytes until the target byte actually exists,
        # matching Redis's auto-extension behavior on SETBIT.
        if byte_index >= len(raw_bytes):
            raw_bytes.extend(bytes(byte_index + 1 - len(raw_bytes)))

        old_byte = raw_bytes[byte_index]
        mask = 1 << (7 - bit_index)  # MSB-first, matching Redis's bit numbering
        old_bit = 1 if (old_byte & mask) else 0

        raw_bytes[byte_index] = (old_byte | mask) if bit == 1 else (old_byte & ~mask & 0xFF)

        self._data[key] = to_text(bytes(raw_bytes))
        self._log_operation("SETBIT", key, offset, bit)
        self._touch_write(key)
        return old_bit

    def getbit(self, key: str, offset: int) -> int:
        self._evict_if_expired(key)
        self._touch_read(key)
        if not 0 <= offset <= self.MAX_BIT_OFFSET:
            raise ValueError("bit offset is not an integer or out of range")

        raw_bytes = self._get_bitmap_bytes(key)
        byte_index, bit_index = divmod(offset, 8)
        if byte_index >= len(raw_bytes):
            return 0

        mask = 1 << (7 - bit_index)
        return 1 if (raw_bytes[byte_index] & mask) else 0

    def bitcount(
        self,
        key: str,
        start: Optional[int] = None,
        end: Optional[int] = None,
        by_bit: bool = False,
    ) -> int:
        self._evict_if_expired(key)
        self._touch_read(key)
        raw_bytes = self._get_bitmap_bytes(key)
        if start is None:
            return int.from_bytes(raw_bytes, "big").bit_count() if raw_bytes else 0

        total = len(raw_bytes) * (8 if by_bit else 1)
        if start < 0 and end < 0 and start > end:
            return 0
        if start < 0:
            start = max(0, total + start)
        if end < 0:
            end = max(0, total + end)
        end = min(end, total - 1)
        if start > end:
            return 0

        unit = 1 if by_bit else 8
        low, high = start * unit, end * unit + unit - 1
        window = raw_bytes[low // 8 : high // 8 + 1]
        value = int.from_bytes(window, "big") >> (7 - high % 8)
        return (value & ((1 << (high - low + 1)) - 1)).bit_count()

    def bitpos(
        self,
        key: str,
        bit: int,
        start: Optional[int] = None,
        end: Optional[int] = None,
        by_bit: bool = False,
    ) -> int:
        """Position of the first bit equal to `bit`, or -1."""
        self._evict_if_expired(key)
        self._touch_read(key)
        if key not in self._data:
            return -1 if bit else 0
        raw = self._get_bitmap_bytes(key)
        unit = 1 if by_bit else 8
        total = len(raw) * 8 // unit
        first = 0 if start is None else start
        last = total - 1 if end is None else end
        if first < 0:
            first = max(0, total + first)
        if last < 0:
            last = max(0, total + last)
        last = min(last, total - 1)
        if first > last:
            return -1

        # The range as bit positions, then the bytes that hold it.
        low, high = first * unit, last * unit + unit - 1
        window = raw[low // 8 : high // 8 + 1]
        # Bits outside the range are set to the value NOT being looked for.
        head = (0xFF << (8 - low % 8)) & 0xFF
        tail = 0xFF >> (high % 8 + 1)
        if bit:
            window[0] &= ~head & 0xFF
            window[-1] &= ~tail & 0xFF
        else:
            window[0] |= head
            window[-1] |= tail

        rest = window.lstrip(b"\x00" if bit else b"\xff")
        if not rest:
            # With no end given, a clear bit is found just past the string.
            return len(raw) * 8 if not bit and end is None else -1
        byte = rest[0] if bit else rest[0] ^ 0xFF
        skipped = len(window) - len(rest)
        return (low // 8 + skipped) * 8 + 8 - byte.bit_length()

    def bitfield(self, key: str, ops: list, args: list) -> list:
        """Runs parsed BITFIELD operations in order. Each op is
        (name, signed, width, offset, value, overflow). `args` are the
        command's own words, logged so that replay recomputes the same result."""
        self._evict_if_expired(key)
        raw = self._get_bitmap_bytes(key)
        writes = [op for op in ops if op[0] != "GET"]
        changed = False
        if writes:
            # As in Redis, the string grows to fit every write before any runs,
            # even one that OVERFLOW FAIL then refuses.
            needed = max((op[3] + op[2] - 1) // 8 + 1 for op in writes)
            if needed > len(raw):
                raw.extend(bytes(needed - len(raw)))
                changed = True
        else:
            self._touch_read(key)

        replies = []
        for name, signed, width, offset, value, overflow in ops:
            begin, stop = offset // 8, (offset + width + 7) // 8
            chunk = raw[begin:stop]
            chunk.extend(bytes(stop - begin - len(chunk)))  # reads past the end are 0
            number = int.from_bytes(chunk, "big")
            shift = len(chunk) * 8 - offset % 8 - width
            mask = (1 << width) - 1
            old = (number >> shift) & mask
            if signed and old >> (width - 1):
                old -= 1 << width
            if name == "GET":
                replies.append(old)
                continue

            if name == "INCRBY":
                new = old + value
            else:
                # Redis reads an unsigned SET value as an unsigned 64-bit number.
                new = value if signed else value % 2**64
            low = -(1 << (width - 1)) if signed else 0
            high = (1 << (width - 1)) - 1 if signed else mask
            if not low <= new <= high:
                if overflow == "FAIL":
                    replies.append(None)
                    continue
                if overflow == "SAT":
                    new = high if new > high else low
                else:  # WRAP
                    new = (new - low) % (1 << width) + low

            number = (number & ~(mask << shift)) | ((new & mask) << shift)
            raw[begin:stop] = number.to_bytes(len(chunk), "big")
            changed = True
            replies.append(new if name == "INCRBY" else old)

        if changed:
            self._data[key] = to_text(raw)
            self._log_operation("BITFIELD", key, *args)
            self._touch_write(key)
        return replies

    def bitop(self, operation: str, destkey: str, *srckeys: str) -> int:
        operation = operation.upper()
        if operation not in ("AND", "OR", "XOR", "NOT"):
            raise ValueError(f"syntax error in BITOP operation '{operation}'")
        if operation == "NOT" and len(srckeys) != 1:
            raise ValueError("BITOP NOT must be called with a single source key")
        if operation != "NOT" and len(srckeys) < 1:
            raise ValueError("wrong number of arguments for 'bitop' command")

        self._evict_if_expired(destkey)
        for k in srckeys:
            self._evict_if_expired(k)

        # Redis pads every source shorter than the longest one with
        # zero bytes rather than erroring on length mismatch.
        src_byte_lists = [self._get_bitmap_bytes(k) for k in srckeys]
        max_len = max((len(b) for b in src_byte_lists), default=0)
        padded = [b + bytes(max_len - len(b)) for b in src_byte_lists]

        if operation == "NOT":
            result = [(~b) & 0xFF for b in padded[0]]
        else:
            result = list(padded[0]) if padded else []
            for other in padded[1:]:
                if operation == "AND":
                    result = [a & b for a, b in zip(result, other)]
                elif operation == "OR":
                    result = [a | b for a, b in zip(result, other)]
                elif operation == "XOR":
                    result = [a ^ b for a, b in zip(result, other)]

        if result:
            self._data[destkey] = to_text(bytes(result))
        elif destkey in self._data:
            del self._data[destkey]
            self._expires.pop(destkey, None)
            self._lru_invalidate(destkey)

        self._log_operation("BITOP", operation, destkey, *srckeys)
        if destkey in self._data:
            self._touch_write(destkey)
        else:
            # Empty result removed the key. Do not re-add it to the LRU tracker
            # (that would leave a ghost slot), but WATCH must still see a change.
            self._bump_version(destkey)
        return len(result)

    # ------------------------------------------------------------------
    # HYPERLOGLOG OPERATIONS
    # Stored as a HyperLogLog object directly in _data. Snapshots use a
    # base64 envelope; AOF compaction uses an internal PFLOAD record.
    # ------------------------------------------------------------------

    _WRONGTYPE = "WRONGTYPE Operation against a key holding the wrong kind of value"

    def pfadd(self, key: str, *elements: str) -> int:
        self._evict_if_expired(key)
        hll = self._data.get(key)
        if hll is not None and not isinstance(hll, HyperLogLog):
            raise TypeError(self._WRONGTYPE)

        created = hll is None
        if created:
            hll = HyperLogLog()
            self._data[key] = hll

        changed = created
        for element in elements:
            if hll.add(element):
                changed = True

        if changed:
            self._log_operation("PFADD", key, *elements)
            self._touch_write(key)
            return 1
        self._touch_read(key)
        return 0

    def pfcount(self, *keys: str) -> int:
        hlls = []
        for k in keys:
            self._evict_if_expired(k)
            self._touch_read(k)
            val = self._data.get(k)
            if val is None:
                continue
            if not isinstance(val, HyperLogLog):
                raise TypeError(self._WRONGTYPE)
            hlls.append(val)

        if not hlls:
            return 0
        if len(hlls) == 1:
            return hlls[0].count()  # uses the cached cardinality

        union = hlls[0].copy()  # never mutate the stored keys
        for other in hlls[1:]:
            union.merge(other)
        return union.count()

    def pfmerge(self, destkey: str, *srckeys: str) -> None:
        for k in (destkey, *srckeys):
            self._evict_if_expired(k)
            val = self._data.get(k)
            if val is not None and not isinstance(val, HyperLogLog):
                raise TypeError(self._WRONGTYPE)  # validate BEFORE mutating

        dest = self._data.get(destkey)
        if dest is None:
            dest = HyperLogLog()
            self._data[destkey] = dest

        for k in srckeys:
            src = self._data.get(k)
            if src is not None:
                dest.merge(src)

        self._log_operation("PFMERGE", destkey, *srckeys)
        self._touch_write(destkey)

    # ------------------------------------------------------------------
    # STREAM OPERATIONS
    # A Stream object lives directly in _data (see stream.py). Every record in
    # the AOF carries a fully resolved ID, so replay rebuilds identical
    # entries. Field text that cannot survive the whitespace-tokenized AOF is
    # stored as XADDB64 (base64 of a JSON list). Compaction rewrites a stream
    # as one XADD per entry plus an internal XSTATE record that restores the
    # top ID and lifetime counter.
    # ------------------------------------------------------------------

    def _stream_or_none(self, key: str):
        self._evict_if_expired(key)
        val = self._data.get(key)
        if val is not None and not isinstance(val, Stream):
            raise TypeError(self._WRONGTYPE)
        return val

    @staticmethod
    def _stream_entry_tokens(key: str, sid_text: str, fields: list) -> list:
        if all(_is_bare_token(f) for f in fields):
            return ["XADD", key, sid_text, *fields]
        blob = base64.b64encode(json.dumps(list(fields)).encode("ascii")).decode(
            "ascii"
        )
        return ["XADDB64", key, sid_text, blob]

    def xadd(
        self,
        key: str,
        fields: list,
        id_spec: str = "*",
        maxlen=None,
        minid=None,
        nomkstream: bool = False,
    ):
        """Appends an entry. Returns its ID, or None when NOMKSTREAM and the
        key does not exist. Raises StreamError / TypeError without changing
        anything."""
        if maxlen is not None and maxlen < 0:
            raise StreamError("ERR The MAXLEN argument must be >= 0.")
        minid_t = parse_id(minid) if minid is not None else None

        stream = self._stream_or_none(key)
        created = stream is None
        if created:
            if nomkstream:
                return None
            stream = Stream()

        sid = stream.add(fields, id_spec)  # validates before it mutates
        if created:
            self._data[key] = stream
        removed = 0
        if maxlen is not None or minid_t is not None:
            removed = stream.trim(maxlen=maxlen, minid=minid_t)

        self._log_operation(*self._stream_entry_tokens(key, sid, fields))
        if removed:
            self._log_operation("XTRIM", key, "MAXLEN", len(stream))
        self._touch_write(key)
        return sid

    def xlen(self, key: str) -> int:
        stream = self._stream_or_none(key)
        self._touch_read(key)
        return 0 if stream is None else len(stream)

    def xrange(self, key: str, start: str = "-", end: str = "+", count=None) -> list:
        lo, hi = parse_bound(start, True), parse_bound(end, False)
        stream = self._stream_or_none(key)
        self._touch_read(key)
        return [] if stream is None else stream.range(lo, hi, count)

    def xrevrange(self, key: str, end: str = "+", start: str = "-", count=None) -> list:
        hi, lo = parse_bound(end, False), parse_bound(start, True)
        stream = self._stream_or_none(key)
        self._touch_read(key)
        return [] if stream is None else stream.revrange(hi, lo, count)

    def xread(self, streams: list, count=None) -> list:
        """streams: [(key, id_text)]. '$' means "the stream's current last ID".
        Returns [(key, entries)] for the streams that have new entries."""
        plan = []
        for key, id_text in streams:  # validate everything before reading
            stream = self._stream_or_none(key)
            if stream is None:
                sid = None
            elif id_text == "$":
                sid = stream.last_id
            else:
                sid = parse_id(id_text)
            plan.append((key, stream, sid))
        out = []
        for key, stream, sid in plan:
            self._touch_read(key)
            if stream is None:
                continue
            entries = stream.read_after(sid, count)
            if entries:
                out.append((key, entries))
        return out

    def xresolve_ids(self, streams: list) -> list:
        """Pins every '$' to a concrete ID. A blocking XREAD must do this once,
        up front, or it would miss entries added while it waits."""
        resolved = []
        for key, id_text in streams:
            if id_text == "$":
                stream = self._stream_or_none(key)
                id_text = "0-0" if stream is None else format_id(stream.last_id)
            resolved.append((key, id_text))
        return resolved

    def xdel(self, key: str, *id_texts: str) -> int:
        ids = [parse_id(t) for t in id_texts]
        stream = self._stream_or_none(key)
        if stream is None:
            return 0
        removed = stream.delete(*ids)
        if removed:
            self._log_operation("XDEL", key, *[format_id(i) for i in ids])
            self._touch_write(key)
        return removed

    def xtrim(self, key: str, maxlen=None, minid=None) -> int:
        if (maxlen is None) == (minid is None):
            raise StreamError("ERR syntax error, XTRIM needs MAXLEN or MINID")
        minid_t = parse_id(minid) if minid is not None else None
        stream = self._stream_or_none(key)
        if stream is None:
            return 0
        removed = stream.trim(maxlen=maxlen, minid=minid_t)
        if removed:
            self._log_operation("XTRIM", key, "MAXLEN", len(stream))
            self._touch_write(key)
        return removed

    # ------------------------------------------------------------------
    # CONSUMER GROUPS
    # Group state lives inside the Stream. A command first works out what it
    # will do, expresses that as fully resolved records (ids, timestamps and
    # delivery counts are decided here, never at replay time) and then pushes
    # every record through apply_group_record. That one function is also what
    # AOF replay and replicas call, so a replayed or replicated record always
    # produces the state the master had.
    # ------------------------------------------------------------------
    _ERR_NEEDS_KEY = (
        "ERR The XGROUP subcommand requires the key to exist. Note that for "
        "CREATE you may want to use the MKSTREAM option to create an empty "
        "stream automatically."
    )
    _ERR_DOLLAR = (
        "ERR The $ ID is meaningless in the context of XREADGROUP: you want to "
        "read the history of this consumer by specifying a proper ID, or use "
        "the > ID to get new messages."
    )

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    def apply_group_record(self, tokens: list, log: bool = True):
        """Applies one resolved group record: [KIND, key, *args]. Used by live
        commands, AOF replay (where logging is a no-op) and replicas."""
        kind, key = tokens[0].upper(), tokens[1]
        if kind not in GROUP_RECORD_KINDS:
            raise StreamError("ERR Invalid consumer group record")
        stream = self._data.get(key)
        created = stream is None
        if created:
            if kind != "XGROUP":  # only a group create may make the stream (MKSTREAM)
                raise StreamError("ERR Invalid consumer group record")
            stream = Stream()
        elif not isinstance(stream, Stream):
            raise TypeError(self._WRONGTYPE)
        result = stream.apply_group_record(kind, tokens[2:])  # validates first
        if created:
            self._data[key] = stream
        self._touch_write(key)
        if log:
            self._log_operation(kind, key, *tokens[2:])
        return result

    def _commit_group_records(self, records: list) -> None:
        for record in records:
            self.apply_group_record(record)
            self._group_outbox.append(record)

    def drain_group_records(self) -> list:
        """Hands over (and forgets) the records the last command produced."""
        out, self._group_outbox = self._group_outbox, []
        return out

    def _group_of(self, key: str, group: str, context: str):
        """(stream, group) or a NOGROUP error worded like Redis for `context`."""
        stream = self._stream_or_none(key)
        found = None if stream is None else stream.groups.get(group)
        if found is None:
            if context == "xreadgroup":
                raise StreamError(
                    f"NOGROUP No such key '{key}' or consumer group '{group}' "
                    "in XREADGROUP with GROUP option"
                )
            if context in ("xpending", "xclaim"):  # XAUTOCLAIM too
                raise StreamError(
                    f"NOGROUP No such key '{key}' or consumer group '{group}'"
                )
            raise StreamError(
                f"NOGROUP No such consumer group '{group}' for key name '{key}'"
            )
        return stream, found

    def _stream_for_xgroup(self, key: str):
        stream = self._stream_or_none(key)
        if stream is None:
            raise StreamError(self._ERR_NEEDS_KEY)
        return stream

    def xgroup_create(self, key, group, id_text, mkstream: bool = False) -> str:
        check_name(group)
        stream = self._stream_or_none(key)
        if stream is None and not mkstream:
            raise StreamError(self._ERR_NEEDS_KEY)
        if stream is not None and group in stream.groups:
            raise StreamError("BUSYGROUP Consumer Group name already exists")
        if id_text == "$":
            last_id = MIN_ID if stream is None else stream.last_id
        else:
            last_id = parse_id(id_text)
        self._commit_group_records([["XGROUP", key, group, format_id(last_id)]])
        return "OK"

    def xgroup_setid(self, key, group, id_text) -> str:
        stream = self._stream_for_xgroup(key)
        self._group_of(key, group, "xgroup")
        last_id = stream.last_id if id_text == "$" else parse_id(id_text)
        self._commit_group_records([["XGROUP", key, group, format_id(last_id)]])
        return "OK"

    def xgroup_destroy(self, key, group) -> int:
        stream = self._stream_for_xgroup(key)
        if group not in stream.groups:
            return 0
        self._commit_group_records([["XGDEL", key, group]])
        return 1

    def xgroup_createconsumer(self, key, group, consumer) -> int:
        check_name(consumer)
        self._stream_for_xgroup(key)
        _, g = self._group_of(key, group, "xgroup")
        if consumer in g.consumers:
            return 0
        self._commit_group_records(
            [["XGCONS", key, group, consumer, str(self._now_ms()), "-1"]]
        )
        return 1

    def xgroup_delconsumer(self, key, group, consumer) -> int:
        """Returns how many pending entries the consumer still had."""
        self._stream_for_xgroup(key)
        _, g = self._group_of(key, group, "xgroup")
        if consumer not in g.consumers:
            return 0
        pending = g.pending_counts().get(consumer, 0)
        self._commit_group_records([["XGCDEL", key, group, consumer]])
        return pending

    def xreadgroup(self, group, consumer, streams, count=None, noack=False) -> list:
        """streams: [(key, '>' | id)]. Returns [(key, entries)] where entries
        are (id, fields) and fields is None for a pending entry that has since
        been deleted. '>' streams with nothing new are left out; history
        streams (an explicit id) are always present, even when empty."""
        check_name(group)
        check_name(consumer)
        plan = []
        for key, id_text in streams:  # validate everything before mutating anything
            stream, g = self._group_of(key, group, "xreadgroup")
            if id_text == "$":
                raise StreamError(self._ERR_DOLLAR)
            plan.append((key, stream, g, None if id_text == ">" else parse_id(id_text)))

        now = str(self._now_ms())
        out = []
        for key, stream, g, from_id in plan:  # sequential: a repeated key sees its own deliveries
            records = []
            if consumer not in g.consumers:
                records.append(["XGCONS", key, group, consumer, now, "-1"])
            entries = []
            if from_id is None:  # '>' : entries nobody in the group has seen
                entries = stream.read_after(g.last_id, count)
                if entries:
                    if not noack:
                        for id_text, _fields in entries:
                            prev = g.pel.get(parse_id(id_text))
                            tries = 1 if prev is None else prev.count + 1
                            records.append(
                                ["XGPEL", key, group, consumer, id_text, now, str(tries)]
                            )
                    records.append(["XGLAST", key, group, entries[-1][0]])
                    out.append((key, entries))
            else:  # history: this consumer's own pending entries after from_id
                for pid in g.pending_after(consumer, from_id, count):
                    id_text, fields = format_id(pid), stream.entry_fields(pid)
                    entries.append((id_text, fields))
                    if fields is not None:  # a redelivery, so it counts as an attempt
                        tries = str(g.pel[pid].count + 1)
                        records.append(["XGPEL", key, group, consumer, id_text, now, tries])
                out.append((key, entries))
            self._commit_group_records(records)
            self._touch_read(key)
        return out

    def xack(self, key, group, *id_texts) -> int:
        ids = [parse_id(t) for t in id_texts]
        stream = self._stream_or_none(key)
        g = None if stream is None else stream.groups.get(group)
        if g is None:
            return 0
        owned = [sid for sid in dict.fromkeys(ids) if sid in g.pel]
        if owned:
            self._commit_group_records(
                [["XACK", key, group, *[format_id(sid) for sid in owned]]]
            )
        return len(owned)

    def xclaim(
        self, key, group, consumer, min_idle, ids, *, idle=None, unix_time=None,
        retrycount=None, force=False, justid=False, lastid=None,
    ) -> list:  # fmt: skip
        """Moves pending entries to `consumer`. `ids` are ID tuples. Returns
        [(id, fields)] for the entries claimed; fields is None with `justid`.

        An entry is skipped if it has been delivered within `min_idle` ms, or
        is not pending (unless `force`). A pending entry that no longer exists
        in the stream is dropped from the PEL. A repeated ID counts once."""
        check_name(group)
        check_name(consumer)
        stream, g = self._group_of(key, group, "xclaim")
        now = self._now_ms()
        delivered = now
        if idle is not None:
            delivered = now - idle
        elif unix_time is not None:
            delivered = unix_time
        if not 0 <= delivered <= now:
            delivered = now

        if lastid is not None and lastid > g.last_id:
            self._commit_group_records([["XGLAST", key, group, format_id(lastid)]])
        self._add_claimer(key, g, consumer, now)
        claimed = []
        for sid in dict.fromkeys(ids):
            id_text, fields = format_id(sid), stream.entry_fields(sid)
            pending = g.pel.get(sid)
            if fields is None:
                if pending is not None:
                    self._commit_group_records([["XACK", key, group, id_text]])
                continue
            if pending is None:
                if not force:
                    continue
                tries = 1  # as in Redis, a forced entry starts with one delivery
            else:
                if min_idle > 0 and now - pending.delivery_ms < min_idle:
                    continue
                tries = pending.count
            if retrycount is not None and retrycount >= 0:
                tries = retrycount
            elif not justid:
                tries = min(tries + 1, 2**63 - 1)
            self._commit_group_records(
                [["XGPEL", key, group, consumer, id_text, str(delivered), str(tries)]]
            )
            claimed.append((id_text, None if justid else fields))

        if claimed:  # XGPEL may be backdated (IDLE/TIME): record the activity now
            self._mark_claimer_active(key, group, consumer, now)
        self._touch_read(key)
        return claimed

    def _add_claimer(self, key, g, consumer, now: int) -> None:
        """The claiming consumer is created even if nothing gets claimed."""
        if consumer not in g.consumers:
            self._commit_group_records(
                [["XGCONS", key, g.name, consumer, str(now), "-1"]]
            )

    def _mark_claimer_active(self, key, group, consumer, now: int) -> None:
        self._commit_group_records(
            [["XGCONS", key, group, consumer, str(now), str(now)]]
        )

    # One call runs under the engine lock and logs one record per claim.
    XAUTOCLAIM_MAX_COUNT = 10_000
    XAUTOCLAIM_SCAN_FACTOR = 10  # as in Redis: entries examined per COUNT

    def xautoclaim(
        self, key, group, consumer, min_idle, start, count=100, justid=False
    ) -> tuple:
        """Scans the PEL from the ID tuple `start` and claims entries idle for
        at least `min_idle` ms. Returns (cursor, [(id, fields)], [deleted ids]).

        At most `count` entries are claimed or dropped as deleted, and at most
        10 * count examined. The cursor is where the next call should start,
        "0-0" once the scan has reached the end."""
        check_name(group)
        check_name(consumer)
        stream, g = self._group_of(key, group, "xclaim")
        now = self._now_ms()
        count = min(count, self.XAUTOCLAIM_MAX_COUNT)
        attempts = count * self.XAUTOCLAIM_SCAN_FACTOR
        # A copy, one longer than we may examine so it holds the next cursor.
        page = g.pending_page(start, attempts + 1)

        self._add_claimer(key, g, consumer, now)
        claimed, deleted, examined = [], [], 0
        for sid in page[:attempts]:
            if count == 0:
                break
            examined += 1
            id_text, fields = format_id(sid), stream.entry_fields(sid)
            if fields is None:
                self._commit_group_records([["XACK", key, group, id_text]])
                deleted.append(id_text)
                count -= 1
                continue
            pending = g.pel[sid]
            if min_idle > 0 and now - pending.delivery_ms < min_idle:
                continue
            tries = pending.count if justid else min(pending.count + 1, 2**63 - 1)
            self._commit_group_records(
                [["XGPEL", key, group, consumer, id_text, str(now), str(tries)]]
            )
            claimed.append((id_text, None if justid else fields))
            count -= 1

        if claimed:
            self._mark_claimer_active(key, group, consumer, now)
        self._touch_read(key)
        cursor = format_id(page[examined]) if examined < len(page) else "0-0"
        return cursor, claimed, deleted

    def xpending_summary(self, key, group):
        """(total, min_id, max_id, [(consumer, count), ...]); ids None when empty."""
        _, g = self._group_of(key, group, "xpending")
        if not g.pel:
            return 0, None, None, []
        counts = sorted(g.pending_counts().items())
        return len(g.pel), format_id(g._pel_ids[0]), format_id(g._pel_ids[-1]), counts

    def xpending_range(
        self, key, group, start, end, count, consumer=None, min_idle=None
    ) -> list:
        """[(id, consumer, idle_ms, delivery_count), ...]"""
        lo, hi = parse_bound(start, True), parse_bound(end, False)
        _, g = self._group_of(key, group, "xpending")
        now = self._now_ms()
        out = []
        if count <= 0:
            return out
        for sid in g.pending_ids(lo, hi):
            p = g.pel[sid]
            idle = max(0, now - p.delivery_ms)
            if consumer is not None and p.consumer != consumer:
                continue
            if min_idle is not None and idle < min_idle:
                continue
            out.append((format_id(sid), p.consumer, idle, p.count))
            if len(out) >= count:
                break
        return out

    def xinfo_stream(self, key) -> tuple:
        """(length, last_id, entries_added, groups, first, last), where first
        and last are (id, fields), or None when the stream is empty."""
        stream = self._stream_or_none(key)
        if stream is None:
            raise StreamError("ERR no such key")
        first = last = None
        if len(stream):
            first_id, last_id = stream.first_id, stream.final_id
            first = (format_id(first_id), stream.entry_fields(first_id))
            last = (format_id(last_id), stream.entry_fields(last_id))
        return (
            len(stream),
            format_id(stream.last_id),
            stream.entries_added,
            len(stream.groups),
            first,
            last,
        )

    def xinfo_groups(self, key) -> list:
        """[(name, consumers, pending, last_delivered_id), ...] sorted by name."""
        stream = self._stream_or_none(key)
        if stream is None:
            raise StreamError("ERR no such key")
        return [
            (g.name, len(g.consumers), len(g.pel), format_id(g.last_id))
            for g in sorted(stream.groups.values(), key=lambda g: g.name)
        ]

    def xinfo_consumers(self, key, group) -> list:
        """[(name, pending, idle_ms, inactive_ms), ...] sorted by name."""
        stream = self._stream_or_none(key)
        if stream is None:
            raise StreamError("ERR no such key")
        _, g = self._group_of(key, group, "xgroup")
        now = self._now_ms()
        pending = g.pending_counts()
        return [
            (
                c.name,
                pending.get(c.name, 0),
                max(0, now - c.seen_ms),
                -1 if c.active_ms < 0 else max(0, now - c.active_ms),
            )
            for c in sorted(g.consumers.values(), key=lambda c: c.name)
        ]

    def type_of(self, key: str) -> str:
        self._evict_if_expired(key)
        self._touch_read(key)
        if key not in self._data:
            return "none"
        val = self._data[key]
        if isinstance(val, deque):
            return "list"
        elif isinstance(val, set):
            return "set"
        elif isinstance(val, dict):
            return "hash"
        elif isinstance(val, SkipList):
            return "zset"
        elif isinstance(val, Stream):
            return "stream"
        else:
            return "string"

    def get_engine_stats(self) -> dict[str, Any]:
        self._evict_all_expired()
        stats = {
            "total_keys": len(self._data),
            "string_chars": 0,
            "list_items": 0,
            "set_members": 0,
            "hash_fields": 0,
            "zset_nodes": 0,
            "hll_keys": 0,
            "stream_entries": 0,
        }
        for val in self._data.values():
            if isinstance(val, deque):
                stats["list_items"] += len(val)
            elif isinstance(val, set):
                stats["set_members"] += len(val)
            elif isinstance(val, dict):
                stats["hash_fields"] += len(val)
            elif type(val).__name__ == "SkipList":
                stats["zset_nodes"] += len(val)
            elif isinstance(val, HyperLogLog):
                stats["hll_keys"] += 1
            elif isinstance(val, Stream):
                stats["stream_entries"] += len(val)
            else:
                stats["string_chars"] += len(str(val))

        stats["lru_cache"] = self.lru_stats()
        stats["housekeeping"] = self.housekeeping_stats()
        return stats
