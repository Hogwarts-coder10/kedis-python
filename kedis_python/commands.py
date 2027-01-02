import math
from itertools import islice
import sys
import threading
import time
from typing import Any

from .parser import BulkString, KESPEncoder
from .snapshot import encode_state, paused_gc
from .store import KedisStore
from .skiplist import format_score
from .store import parse_bitfield, parse_int64
from .store import _strict_int
from .stream import StreamError, parse_bound, parse_id


class BlockedPop:
    """A client waiting in BLPOP. `alive` says whether it is still connected and
    `wake` rouses it; both may be called from any thread. Everything else is
    read and written under the engine lock."""

    def __init__(self, keys: list, alive, wake, pop: str = "LPOP"):
        self.pop = pop  # "LPOP" for BLPOP, "RPOP" for BRPOP
        self.keys = keys
        self.alive = alive
        self.wake = wake
        self.reply = None


def parse_blpop(tokens: list) -> tuple:
    """(keys, timeout in seconds, 0 meaning for ever)."""
    if len(tokens) < 3:
        raise ValueError(f"wrong number of arguments for '{tokens[0].lower()}' command")
    text = tokens[-1]
    try:
        timeout = float(text) if text == text.strip() and "_" not in text else None
    except ValueError:
        timeout = None
    if timeout is None or not timeout * 1000 < 2**63:  # also refuses nan and inf
        raise ValueError("timeout is not a float or out of range")
    if timeout < 0:
        raise ValueError("timeout is negative")
    return tokens[1:-1], timeout


class CommandHandler:
    # Bytes a pub/sub subscriber may leave unread before the server cuts it off.
    MAX_SUBSCRIBER_BUFFER = 32 * 1024 * 1024

    def __init__(self, store: KedisStore):
        self.store = store

        # Global Engine lock
        self._engine_lock = threading.Lock()

        # Pub / Sub SwitchBoard
        self._channels = {}
        # The server's event loop, set per connection; pub/sub pushes are queued
        # onto it because commands run in worker threads.
        self.event_loop = None

        # Clients waiting in BLPOP, longest-waiting first.
        self._blocked_pops: list = []
        self._blocking_refused = False  # True while this node is a follower

        # The O(1) Dispatch Table
        self._commands = {
            "SET": self._handle_set,
            "GET": self._handle_get,
            "DEL": self._handle_del,
            "EXISTS": self._handle_exists,
            "EXPIRE": self._handle_expire,
            "KEYS": self._handle_keys,
            "TTL": self._handle_ttl,
            "FLUSHALL": self._handle_flushall,
            "SAVE": self._handle_save,
            "COMPACT": self._handle_compact,
            "LPUSH": self._handle_lpush,
            "LRANGE": self._handle_lrange,
            "LLEN": self._handle_llen,
            "LINDEX": self._handle_lindex,
            "LSET": self._handle_lset,
            "LTRIM": self._handle_ltrim,
            "LINSERT": self._handle_linsert,
            "LREM": self._handle_lrem,
            "RPUSH": self._handle_rpush,
            "LPOP": self._handle_lpop,
            "BLPOP": self._handle_blpop,
            "BRPOP": self._handle_blpop,
            "RPOP": self._handle_rpop,
            "SADD": self._handle_sadd,
            "SMEMBERS": self._handle_smembers,
            "SREM": self._handle_srem,
            "SISMEMBER": self._handle_sismember,
            "SCARD": self._handle_scard,
            "SINTER": self._handle_sinter,
            "SUNION": self._handle_sunion,
            "SDIFF": self._handle_sdiff,
            "SPOP": self._handle_spop,
            "HSET": self._handle_hset,
            "HGET": self._handle_hget,
            "HGETALL": self._handle_hgetall,
            "HDEL": self._handle_hdel,
            "HLEN": self._handle_hlen,
            "HEXISTS": self._handle_hexists,
            "HMGET": self._handle_hmget,
            "HKEYS": self._handle_hkeys,
            "HVALS": self._handle_hvals,
            "HINCRBY": self._handle_hincrby,
            "ZADD": self._handle_zadd,
            "ZRANGE": self._handle_zrange,
            "ZREM": self._handle_zrem,
            "ZSCORE": self._handle_zscore,
            "ZRANK": self._handle_zrank,
            "ZCARD": self._handle_zcard,
            "ZREVRANGE": self._handle_zrevrange,
            "ZRANGEBYSCORE": self._handle_zrangebyscore,
            "ZINCRBY": self._handle_zincrby,
            "TYPE": self._handle_type,
            "STATS": self._handle_stats,
            "CONFIG": self._handle_config,
            "SUBSCRIBE": self._handle_subscribe,
            "PUBLISH": self._handle_publish,
            "SLOWLOG": self.cmd_slowlog,
            "LATENCY": self.cmd_latency,
            "SETBIT": self._handle_setbit,
            "GETBIT": self._handle_getbit,
            "BITCOUNT": self._handle_bitcount,
            "BITOP": self._handle_bitop,
            "BITPOS": self._handle_bitpos,
            "BITFIELD": self._handle_bitfield,
            "PFADD": self._handle_pfadd,
            "PFCOUNT": self._handle_pfcount,
            "PFMERGE": self._handle_pfmerge,
            "HOUSEKEEP": self._handle_housekeep,
            "XADD": self._handle_xadd,
            "XLEN": self._handle_xlen,
            "XRANGE": self._handle_xrange,
            "XREVRANGE": self._handle_xrevrange,
            "XREAD": self._handle_xread,
            "XDEL": self._handle_xdel,
            "XTRIM": self._handle_xtrim,
            "XGROUP": self._handle_xgroup,
            "XREADGROUP": self._handle_xreadgroup,
            "XACK": self._handle_xack,
            "XPENDING": self._handle_xpending,
            "XCLAIM": self._handle_xclaim,
            "XAUTOCLAIM": self._handle_xautoclaim,
            "XINFO": self._handle_xinfo,
            "XGAPPLY": self._handle_xgapply,  # internal: replication only
            "EXPIREAT": self._handle_expireat,  # internal: replication only
        }

    @property
    def WRITE_COMMANDS(self) -> set[str]:
        """
        The definitive list of all engine commands that mutate database state.
        Used by the replication slipstream to broadcast changes and enforce read-only firewalls.
        """
        return {
            "SET",
            "DEL",
            "EXPIRE",
            "EXPIREAT",
            "FLUSHALL",
            "LPUSH",
            "RPUSH",
            "LPOP",
            "RPOP",
            "BLPOP",
            "BRPOP",
            "LSET",
            "LTRIM",
            "LINSERT",
            "LREM",
            "SADD",
            "SREM",
            "SPOP",
            "HSET",
            "HDEL",
            "HINCRBY",
            "ZADD",
            "ZREM",
            "ZINCRBY",
            "SETBIT",
            "BITOP",
            "BITFIELD",
            "PFADD",
            "PFMERGE",
            "XADD",
            "XDEL",
            "XTRIM",
            "XGROUP",
            "XREADGROUP",
            "XACK",
            "XCLAIM",
            "XAUTOCLAIM",
        }

    # Commands whose effect is carried to replicas as resolved records.
    GROUP_COMMANDS = frozenset(
        {"XGROUP", "XREADGROUP", "XACK", "XCLAIM", "XAUTOCLAIM"}
    )

    # Dispatchable, but never meant for a person to type (replication only).
    INTERNAL_COMMANDS = frozenset({"XGAPPLY", "EXPIREAT"})

    @property
    def public_commands(self) -> list[str]:
        """Every command a client may issue: what the CLI offers for
        autocomplete and typo suggestions."""
        return [c for c in self._commands if c not in self.INTERNAL_COMMANDS]

    def execute(self, tokens: list[str], client_socket=None):
        """
        Routes parsed tokens to the correct storage operations in O(1) time.
        Returns raw Python types (int, list, str, None) for the KESP Encoder.
        """
        return self.execute_records(tokens, client_socket)[0]

    def execute_records(self, tokens: list[str], client_socket=None):
        """Like execute(), but returns (result, group_records): the resolved
        consumer-group records this command produced, which a master forwards
        to replicas (see replication_payloads)."""
        if not tokens:
            return "-ERR empty command or syntax error", []

        # 🚀 TRACK A: Start the high-precision telemetry stopwatch (in nanoseconds)
        start_time = time.perf_counter_ns()
        try:
            with self._engine_lock:
                result, records = self._run_locked(tokens, client_socket)
                if tokens[0].upper() in ("LPUSH", "RPUSH"):
                    records += self._serve_blocked()
                return result, records
        finally:
            self._record_duration(tokens, start_time)

    def snapshot_chunks(self, copied=None) -> list:
        """The baseline a new follower is sent, as one KESP frame in pieces: the
        header, the JSON in chunks (see snapshot.py), the closing newline.

        The engine lock is held only to copy the state: the copy is taken in one
        step, so it is never half of a transaction, and it is detached from the
        store (see get_snapshot_state), so nothing that runs after the lock is
        let go can change it. The slow part, encoding it, runs without the lock:
        reads and every other command that is not held up by the SYNC barrier
        carry on.

        `copied`, if given, is called (in this thread) the moment the copy is
        taken and the lock is released, before the encoding starts: a SYNC uses it
        to let writes go on while the baseline is built."""
        with paused_gc():
            with self._engine_lock:
                state = self.store.get_snapshot_state()
            if copied is not None:
                copied()
            body = encode_state(state)
            del state  # freed before the collector is switched back on
        size = sum(map(len, body))
        return [b"A1\n" + f"S{size}\n".encode("utf-8"), *body, b"\n"]

    def snapshot_bytes(self) -> bytes:
        """`snapshot_chunks` as one bytes object."""
        return b"".join(self.snapshot_chunks())

    def execute_batch(self, batch: list, client_socket=None, watched=None):
        """Runs several commands as one unit: the engine lock is taken once, so
        no other client's command can run between them, and the AOF records
        them back to back. Returns (results, forwards): one result per command,
        and the commands a master must send to replicas, in order (see
        replication_payloads). Commands are not skipped or reordered; one that
        fails gives an error result and the rest still run, like the one-at-a-
        time path.

        `watched` maps each WATCHed key to the version it had then. It is
        compared under the same lock hold that runs the block, so no write can
        slip in between. If any key changed, nothing runs and results is None."""
        results: list = []
        forwards: list = []
        write_commands = self.WRITE_COMMANDS
        starts: list = []
        pushed = False
        with self._engine_lock:
            for key, version in (watched or {}).items():
                if self.store._versions.get(key, 0) != version:
                    return None, []
            for tokens in batch:
                if not tokens:
                    results.append("-ERR empty command or syntax error")
                    starts.append(None)
                    continue
                starts.append(time.perf_counter_ns())
                result, records = self._run_locked(tokens, client_socket)
                results.append(result)
                if tokens[0].upper() in write_commands:
                    forwards.extend(self.replication_payloads(tokens, result, records))
                pushed = pushed or tokens[0].upper() in ("LPUSH", "RPUSH")
            if pushed:  # blocked clients see the block's end state, as in Redis
                forwards.extend(self._serve_blocked())
        for tokens, started in zip(batch, starts):
            if started is not None:
                self._record_duration(tokens, started)
        return results, forwards

    def _run_locked(self, tokens: list[str], client_socket=None):
        """Runs one command. The caller holds the engine lock."""
        cmd = tokens[0].upper()
        result = None
        records = []

        try:
            try:
                if cmd in self.INTERNAL_COMMANDS and client_socket is not None:
                    # Internal replication command: a network client
                    # must not be able to write raw group records.
                    result = f"-ERR unknown command '{cmd}'"
                elif cmd in self._commands:
                    handler_function = self._commands[cmd]
                    if cmd in ["SUBSCRIBE", "PUBLISH"]:
                        result = handler_function(tokens, client_socket)
                    else:
                        # Handlers take the whole token list, command name included.
                        result = handler_function(tokens)
                else:
                    result = f"-ERR unknown command '{cmd}'"
            finally:
                records = self.store.drain_group_records()
            return result, records
        except TypeError:
            return f"-ERR wrong number of arguments for '{cmd}' command", records
        except Exception as e:
            return f"-ERR {str(e)}", records

    # ---------------------------------------------------------
    # BLOCKING POPS
    # A push hands elements to the waiting clients itself, under the same lock
    # hold, so they are served in the order they arrived and no other command
    # can take an element from under them.
    # ---------------------------------------------------------

    def _pop_first(self, keys: list, pop: str):
        """[key, value] from the first key with an element, or None."""
        take = self.store.lpop if pop == "LPOP" else self.store.rpop
        for key in keys:
            value = take(key)  # raises TypeError on a wrong type
            if value is not None:
                return [self._data(key), self._data(value)]
        return None

    def _serve_blocked(self) -> list:
        """The caller holds the engine lock. Returns the pops it performed."""
        records = []
        waiting = []
        for blocked in self._blocked_pops:
            if not blocked.alive():
                continue  # gone: its element stays for the next one
            for key in blocked.keys:
                try:
                    blocked.reply = self._pop_first([key], blocked.pop)
                except TypeError:
                    continue  # that key holds something else now
                if blocked.reply is not None:
                    records.append([blocked.pop, key])
                    blocked.wake()
                    break
            else:
                waiting.append(blocked)
        self._blocked_pops = waiting
        return records

    def blpop_attempt(self, blocked: BlockedPop):
        """Pops at once if it can, and otherwise queues `blocked`, in one step.
        Returns the reply, or None if now waiting."""
        with self._engine_lock:
            if self._blocking_refused:
                return "-ERR UNBLOCKED this server is now a read-only replica"
            try:
                reply = self._pop_first(blocked.keys, blocked.pop)
            except TypeError as e:
                return f"-ERR {e}"
            if reply is None:
                self._blocked_pops.append(blocked)
            return reply

    def blpop_finish(self, blocked: BlockedPop):
        """Stops waiting. Returns the reply if one arrived in the meantime."""
        with self._engine_lock:
            if blocked in self._blocked_pops:
                self._blocked_pops.remove(blocked)
            return blocked.reply

    def refuse_blocking(self, refused: bool) -> None:
        """A follower must not pop on its own, so becoming one releases every
        waiting client with an error."""
        with self._engine_lock:
            self._blocking_refused = refused
            if refused:
                for blocked in self._blocked_pops:
                    blocked.reply = "-ERR UNBLOCKED this server is now a read-only replica"
                    blocked.wake()
                self._blocked_pops = []

    def _record_duration(self, tokens: list[str], start_time: int) -> None:
        # 🚀 TRACK A: Stop the stopwatch, convert nanoseconds to microseconds
        duration_us = (time.perf_counter_ns() - start_time) // 1000

        # Feed the metrics to the store's slowlog ring buffer if available
        if (
            hasattr(self, "store")
            and self.store
            and hasattr(self.store, "_log_slow_command")
        ):
            self.store._log_slow_command(tokens, duration_us)

    # ---------------------------------------------------------
    # COMMAND HANDLERS (The isolated engine components)
    # ---------------------------------------------------------

    def _handle_config(self, tokens: list[str]):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'CONFIG' command"

        sub_cmd = tokens[1].upper()
        param = tokens[2].lower()

        if param != "appendfsync":
            return f"-ERR unsupported CONFIG parameter '{param}'"

        if sub_cmd == "SET":
            if len(tokens) != 4:
                return "-ERR wrong number of arguments for 'CONFIG SET'"
            new_mode = tokens[3].lower()
            return self.store.set_appendfsync(new_mode)

        elif sub_cmd == "GET":
            if len(tokens) != 3:
                return "-ERR wrong number of arguments for 'CONFIG GET'"
            return [param, self.store.appendfsync]

        else:
            return f"-ERR unknown CONFIG subcommand '{sub_cmd}'"

    def _handle_set(self, tokens: list[str]):
        if len(tokens) != 3:
            return "-ERR wrong number of arguments for 'SET' command"
        self.store.set(tokens[1], tokens[2])
        return "OK"

    @staticmethod
    def _data(value):
        """A stored value as a reply: always data, never read as a status or
        an error, whatever it looks like ("OK", "ERROR x", "-ERR y")."""
        return BulkString(value) if isinstance(value, str) else value

    def _handle_get(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'GET' command"
        try:
            return self._data(self.store.get(tokens[1]))
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_del(self, tokens: list[str]):
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'DEL' command"
        return sum(self.store.delete(key) for key in tokens[1:])

    def _handle_exists(self, tokens: list[str]):
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'EXISTS' command"
        # Like Redis, a key named twice counts twice.
        return sum(self.store.exists(key) for key in tokens[1:])

    def _handle_expire(self, tokens: list[str]):
        if len(tokens) != 3:
            return "-ERR wrong number of arguments for 'EXPIRE' command"
        try:
            seconds = int(tokens[2])
        except ValueError:
            return "-ERR value is not an integer or out of range"
        return self.store.set_expire(tokens[1], seconds)

    def _handle_expireat(self, tokens: list[str]):
        """Internal: EXPIREAT key unix-time. What a leader forwards for EXPIRE,
        so that a follower ends the key at the same moment however late the
        command reaches it."""
        if len(tokens) != 3:
            return "-ERR wrong number of arguments for 'EXPIREAT' command"
        try:
            when = float(tokens[2])
        except ValueError:
            return "-ERR value is not a valid float"
        return self.store.set_expire_at(tokens[1], when)

    def _handle_keys(self, tokens: list[str]):
        if len(tokens) != 1:
            return "-ERR wrong number of arguments for 'KEYS' command"
        all_keys = self.store.keys()
        if not all_keys:
            return []

        return [
            f"{k} | {data['type']} | {data['ttl']} | {data['length']}"
            for k, data in all_keys.items()
        ]

    def _handle_ttl(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'TTL' command"
        return self.store.ttl(tokens[1])

    def _handle_flushall(self, tokens: list[str]):
        if len(tokens) != 1:
            return "-ERR wrong number of arguments for 'FLUSHALL' command"
        self.store.flushall()
        return "OK"

    def _handle_save(self, tokens: list[str]):
        if len(tokens) != 1:
            return "-ERR wrong number of arguments for 'SAVE' command"
        success = self.store.save()
        return "OK" if success else "-ERR failed to save data"

    def _handle_compact(self, tokens: list[str]):
        if len(tokens) > 1:
            return "-ERR wrong number of arguments for 'compact' command"
        success = self.store.compact_aof()
        return (
            "+OK AOF log compacted successfully"
            if success
            else "-ERR Failed to compact AOF log"
        )

    def _handle_lpush(self, tokens: list[str]):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'lpush' command"
        try:
            return self.store.lpush(tokens[1], *tokens[2:])
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_lrange(self, tokens: list[str]):
        if len(tokens) != 4:
            return "-ERR wrong number of arguments for 'lrange' command"
        try:
            result = self.store.lrange(tokens[1], int(tokens[2]), int(tokens[3]))
            return result if result else []
        except (TypeError, ValueError) as e:
            return f"-ERR {str(e)}"

    @staticmethod
    def _int_arg(text: str) -> int:
        number = parse_int64(text)
        if number is None:
            raise ValueError("value is not an integer or out of range")
        return number

    def _handle_llen(self, tokens: list[str]):
        return self._typed_command(
            tokens, len(tokens) == 2, lambda: self.store.llen(tokens[1])
        )

    def _handle_lindex(self, tokens: list[str]):
        def run():
            return self._data(self.store.lindex(tokens[1], self._int_arg(tokens[2])))

        return self._typed_command(tokens, len(tokens) == 3, run)

    def _handle_lset(self, tokens: list[str]):
        def run():
            self.store.lset(tokens[1], self._int_arg(tokens[2]), tokens[3])
            return "OK"

        return self._typed_command(tokens, len(tokens) == 4, run)

    def _handle_ltrim(self, tokens: list[str]):
        def run():
            start, stop = self._int_arg(tokens[2]), self._int_arg(tokens[3])
            self.store.ltrim(tokens[1], start, stop)
            return "OK"

        return self._typed_command(tokens, len(tokens) == 4, run)

    def _handle_linsert(self, tokens: list[str]):
        def run():
            where = tokens[2].upper()
            if where not in ("BEFORE", "AFTER"):
                return "-ERR syntax error"
            return self.store.linsert(tokens[1], where == "BEFORE", *tokens[3:5])

        return self._typed_command(tokens, len(tokens) == 5, run)

    def _handle_lrem(self, tokens: list[str]):
        def run():
            count = self._int_arg(tokens[2])
            return self.store.lrem(tokens[1], count, tokens[3])

        return self._typed_command(tokens, len(tokens) == 4, run)

    def _handle_rpush(self, tokens: list[str]):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'rpush' command"
        try:
            return self.store.rpush(tokens[1], *tokens[2:])
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_lpop(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'lpop' command"
        try:
            return self._data(self.store.lpop(tokens[1]))
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_blpop(self, tokens: list[str]):
        # One try, no waiting: what BLPOP does inside MULTI. The server does
        # the waiting outside it (see blpop_attempt).
        try:
            keys, _ = parse_blpop(tokens)
            return self._pop_first(keys, tokens[0].upper()[1:])
        except (ValueError, TypeError) as e:
            return f"-ERR {e}"

    def _handle_rpop(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'rpop' command"
        try:
            return self._data(self.store.rpop(tokens[1]))
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_sadd(self, tokens: list[str]):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'sadd' command"
        try:
            return self.store.sadd(tokens[1], *tokens[2:])
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_smembers(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'smembers' command"
        try:
            members = self.store.smembers(tokens[1])
            return members if members else []
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_srem(self, tokens: list[str]):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'srem' command"
        try:
            return self.store.srem(tokens[1], *tokens[2:])
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_sismember(self, tokens: list[str]):
        return self._typed_command(
            tokens,
            len(tokens) == 3,
            lambda: int(tokens[2] in self.store.sfields(tokens[1])),
        )

    def _handle_scard(self, tokens: list[str]):
        return self._typed_command(
            tokens, len(tokens) == 2, lambda: len(self.store.sfields(tokens[1]))
        )

    def _set_combine(self, tokens, operation):
        return self._typed_command(
            tokens,
            len(tokens) >= 2,
            lambda: self.store.scombine(operation, tokens[1:]),
        )

    def _handle_sinter(self, tokens: list[str]):
        return self._set_combine(tokens, set.intersection)

    def _handle_sunion(self, tokens: list[str]):
        return self._set_combine(tokens, set.union)

    def _handle_sdiff(self, tokens: list[str]):
        return self._set_combine(tokens, set.difference)

    def _handle_spop(self, tokens: list[str]):
        def run():
            if len(tokens) == 2:
                picked = self.store.spop(tokens[1])
                return self._data(picked[0]) if picked else None
            count = parse_int64(tokens[2])
            if count is None or count < 0:
                raise ValueError("value is out of range, must be positive")
            return self.store.spop(tokens[1], count)

        return self._typed_command(tokens, len(tokens) in (2, 3), run)

    def _handle_hset(self, tokens: list[str]):
        if len(tokens) < 4:
            return "-ERR wrong number of arguments for 'hset' command"
        try:
            val = " ".join(tokens[3:])
            return self.store.hset(tokens[1], tokens[2], val)
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_hget(self, tokens: list[str]):
        if len(tokens) != 3:
            return "-ERR wrong number of arguments for 'hget' command"
        try:
            return self._data(self.store.hget(tokens[1], tokens[2]))
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_hgetall(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'hgetall' command"
        try:
            data = self.store.hgetall(tokens[1])
            if not data:
                return []

            # Flattens dict into [key1, val1, key2, val2]
            flat_list = []
            for k, v in data.items():
                flat_list.extend([k, v])
            return flat_list
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _typed_command(self, tokens, arity_ok: bool, run):
        if not arity_ok:
            return f"-ERR wrong number of arguments for '{tokens[0].lower()}' command"
        try:
            return run()
        except (TypeError, ValueError) as e:
            return f"-ERR {e}"

    def _handle_hdel(self, tokens: list[str]):
        return self._typed_command(
            tokens, len(tokens) >= 3, lambda: self.store.hdel(tokens[1], *tokens[2:])
        )

    def _handle_hlen(self, tokens: list[str]):
        return self._typed_command(
            tokens, len(tokens) == 2, lambda: len(self.store.hfields(tokens[1]))
        )

    def _handle_hexists(self, tokens: list[str]):
        return self._typed_command(
            tokens,
            len(tokens) == 3,
            lambda: int(tokens[2] in self.store.hfields(tokens[1])),
        )

    def _handle_hmget(self, tokens: list[str]):
        def run():
            h = self.store.hfields(tokens[1])
            return [self._data(h.get(field)) for field in tokens[2:]]

        return self._typed_command(tokens, len(tokens) >= 3, run)

    def _handle_hkeys(self, tokens: list[str]):
        return self._typed_command(
            tokens, len(tokens) == 2, lambda: list(self.store.hfields(tokens[1]))
        )

    def _handle_hvals(self, tokens: list[str]):
        return self._typed_command(
            tokens,
            len(tokens) == 2,
            lambda: list(self.store.hfields(tokens[1]).values()),
        )

    def _handle_hincrby(self, tokens: list[str]):
        def run():
            amount = parse_int64(tokens[3])
            if amount is None:
                raise ValueError("value is not an integer or out of range")
            return self.store.hincrby(tokens[1], tokens[2], amount)

        return self._typed_command(tokens, len(tokens) == 4, run)

    def _handle_zadd(self, tokens: list[str]):
        if len(tokens) < 4 or len(tokens) % 2 != 0:
            return "-ERR wrong number of arguments for 'zadd' command"
        key = tokens[1]
        added = 0
        try:
            # Validate every pair before applying any: a bad score anywhere
            # means nothing is added.
            pairs = []
            for i in range(2, len(tokens), 2):
                score = float(tokens[i])
                if math.isnan(score):
                    raise ValueError
                pairs.append((score, tokens[i + 1]))
            for score, member in pairs:
                added += self.store.zadd(key, score, member)
            return added
        except ValueError:
            return "-ERR value is not a valid float"
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_zrange(self, tokens: list[str]):
        if len(tokens) < 4 or len(tokens) > 5:
            return "-ERR wrong number of arguments for 'zrange' command"

        key = tokens[1]
        withscores = False

        if len(tokens) == 5:
            if tokens[4].upper() == "WITHSCORES":
                withscores = True
            else:
                return "-ERR syntax error"

        try:
            start = int(tokens[2])
            stop = int(tokens[3])
            result = self.store.zrange(key, start, stop, withscores)
            return result if result else []
        except ValueError:
            return "-ERR value is not an integer or out of range"
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_zrem(self, tokens: list[str]):
        return self._typed_command(
            tokens, len(tokens) >= 3, lambda: self.store.zrem(tokens[1], *tokens[2:])
        )

    def _handle_zcard(self, tokens: list[str]):
        return self._typed_command(
            tokens, len(tokens) == 2, lambda: len(self.store.zfields(tokens[1]))
        )

    def _handle_zscore(self, tokens: list[str]):
        def run():
            score = self.store.zfields(tokens[1]).member_map.get(tokens[2])
            return None if score is None else BulkString(format_score(score))

        return self._typed_command(tokens, len(tokens) == 3, run)

    def _handle_zrank(self, tokens: list[str]):
        return self._typed_command(
            tokens,
            len(tokens) == 3,
            lambda: self.store.zfields(tokens[1]).rank(tokens[2]),
        )

    def _handle_zincrby(self, tokens: list[str]):
        def run():
            try:
                increment = float(tokens[2])
            except ValueError:
                increment = math.nan
            if math.isnan(increment):
                raise ValueError("value is not a valid float")
            total = self.store.zincrby(tokens[1], increment, tokens[3])
            return BulkString(format_score(total))

        return self._typed_command(tokens, len(tokens) == 4, run)

    def _handle_zrevrange(self, tokens: list[str]):
        def run():
            if len(tokens) == 5 and tokens[4].upper() != "WITHSCORES":
                return "-ERR syntax error"
            start = parse_int64(tokens[2])
            stop = parse_int64(tokens[3])
            if start is None or stop is None:
                raise ValueError("value is not an integer or out of range")
            zset = self.store.zfields(tokens[1])
            size = len(zset)
            start = max(start + size, 0) if start < 0 else start
            stop = stop + size if stop < 0 else min(stop, size - 1)
            if start > stop or start >= size:
                return []
            # Ranks counted from the top, mapped to ranks from the bottom.
            low, high = size - 1 - stop, size - 1 - start
            if len(tokens) == 4:
                return zset.get_range(low, high)[::-1]
            flat = zset.get_range(low, high, withscores=True)
            return [x for i in range(len(flat) - 2, -1, -2) for x in flat[i : i + 2]]

        return self._typed_command(tokens, len(tokens) in (4, 5), run)

    @staticmethod
    def _score_bound(text: str):
        """ZRANGEBYSCORE's min or max: (score, True if "(" excludes it)."""
        excluded = text.startswith("(")
        try:
            score = float(text[1:] if excluded else text)
        except ValueError:
            score = math.nan
        if math.isnan(score):
            raise ValueError("min or max is not a float")
        return score, excluded

    def _handle_zrangebyscore(self, tokens: list[str]):
        def run():
            low, high = self._score_bound(tokens[2]), self._score_bound(tokens[3])
            withscores, offset, count, i = False, 0, -1, 4
            while i < len(tokens):
                option = tokens[i].upper()
                if option == "WITHSCORES":
                    withscores, i = True, i + 1
                elif option == "LIMIT" and i + 2 < len(tokens):
                    offset = parse_int64(tokens[i + 1])
                    count = parse_int64(tokens[i + 2])
                    if offset is None or count is None:
                        raise ValueError("value is not an integer or out of range")
                    i += 3
                else:
                    return "-ERR syntax error"
            found = self.store.zfields(tokens[1]).by_score(*low, *high)
            if offset < 0:
                return []
            stop = None if count < 0 else min(offset + count, sys.maxsize)
            page = islice(found, min(offset, sys.maxsize), stop)
            if not withscores:
                return [member for member, _ in page]
            return [x for m, s in page for x in (m, format_score(s))]

        return self._typed_command(tokens, len(tokens) >= 4, run)

    def _handle_setbit(self, tokens: list[str]):
        if len(tokens) != 4:
            return "-ERR wrong number of arguments for 'setbit' command"
        try:
            offset = int(tokens[2])
            bit = int(tokens[3])
            return self.store.setbit(tokens[1], offset, bit)
        except ValueError as e:
            return f"-ERR {str(e)}"
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_getbit(self, tokens: list[str]):
        if len(tokens) != 3:
            return "-ERR wrong number of arguments for 'getbit' command"
        try:
            offset = int(tokens[2])
            return self.store.getbit(tokens[1], offset)
        except ValueError as e:
            return f"-ERR {str(e)}"
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_bitcount(self, tokens: list[str]):
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'bitcount' command"
        if len(tokens) not in (2, 4, 5):
            return "-ERR syntax error"
        try:
            if len(tokens) == 2:
                return self.store.bitcount(tokens[1])
            start, end = _strict_int(tokens[2]), _strict_int(tokens[3])
            unit = tokens[4].upper() if len(tokens) == 5 else "BYTE"
            if unit not in ("BYTE", "BIT"):
                return "-ERR syntax error"
            return self.store.bitcount(tokens[1], start, end, unit == "BIT")
        except ValueError:
            return "-ERR value is not an integer or out of range"
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_bitop(self, tokens: list[str]):
        if len(tokens) < 4:
            return "-ERR wrong number of arguments for 'bitop' command"
        try:
            operation = tokens[1]
            destkey = tokens[2]
            srckeys = tokens[3:]
            return self.store.bitop(operation, destkey, *srckeys)
        except ValueError as e:
            return f"-ERR {str(e)}"
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_bitpos(self, tokens: list[str]):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'bitpos' command"
        key = tokens[1]
        try:
            bit = _strict_int(tokens[2])
            if bit not in (0, 1):
                return "-ERR The bit argument must be 1 or 0."
            # Redis answers for a missing key before reading the range.
            if not self.store.exists(key):
                return -1 if bit else 0
            if len(tokens) > 6:
                return "-ERR syntax error"
            start = _strict_int(tokens[3]) if len(tokens) > 3 else None
            unit = tokens[5].upper() if len(tokens) == 6 else "BYTE"
            if unit not in ("BYTE", "BIT"):
                return "-ERR syntax error"
            end = _strict_int(tokens[4]) if len(tokens) > 4 else None
            return self.store.bitpos(key, bit, start, end, unit == "BIT")
        except ValueError:
            return "-ERR value is not an integer or out of range"
        except TypeError as e:
            return f"-ERR {e}"

    def _handle_bitfield(self, tokens: list[str]):
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'bitfield' command"
        try:
            # Everything is parsed first: a bad operation means nothing runs.
            ops = parse_bitfield(tokens[2:], self.store.MAX_BIT_OFFSET)
            return self.store.bitfield(tokens[1], ops, tokens[2:])
        except (ValueError, TypeError) as e:
            return f"-ERR {e}"

    def _handle_pfadd(self, tokens: list[str]):
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'pfadd' command"
        try:
            return self.store.pfadd(tokens[1], *tokens[2:])
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_pfcount(self, tokens: list[str]):
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'pfcount' command"
        try:
            return self.store.pfcount(*tokens[1:])
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_pfmerge(self, tokens: list[str]):
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'pfmerge' command"
        try:
            self.store.pfmerge(tokens[1], *tokens[2:])
            return "OK"
        except TypeError as e:
            return f"-ERR {str(e)}"

    def _handle_type(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'type' command"
        return self.store.type_of(tokens[1])

    def _handle_stats(self, tokens: list[str]):
        stats = self.store.get_engine_stats()
        lru = stats.get("lru_cache", {})
        hk = stats.get("housekeeping", {})

        return (
            f"Total Keys:{stats.get('total_keys', 0)}\n"
            f"String Chars:{stats.get('string_chars', 0)}\n"
            f"List Items:{stats.get('list_items', 0)}\n"
            f"Set Members:{stats.get('set_members', 0)}\n"
            f"Hash Fields:{stats.get('hash_fields', 0)}\n"
            f"ZSet Nodes:{stats.get('zset_nodes', 0)}\n"
            f"HLL Keys:{stats.get('hll_keys', 0)}\n"
            "---\n"
            f"LRU Hits:{lru.get('hits', 0)}\n"
            f"LRU Misses:{lru.get('misses', 0)}\n"
            f"Hit Rate:{lru.get('hit_rate_pct', 0.0)}%\n"
            f"LRU Tracked:{lru.get('tracked_keys', 0)} / {lru.get('max_size', 1024)}\n"
            "---\n"
            f"Housekeeping Runs:{hk.get('runs', 0)}\n"
            f"Expired Swept:{hk.get('expired', 0)}\n"
            f"LRU Ghosts Fixed:{hk.get('lru_orphans', 0)}\n"
            f"Bytes Reclaimed:{hk.get('reclaimed_bytes', 0)}"
        )

    # ------------------------------------------------------------------
    # STREAMS
    # Replies are nested arrays exactly like Redis: XRANGE -> [[id, [f, v..]]],
    # XREAD -> [[key, [[id, [f, v..]]]]]. Everything that is user data is
    # wrapped in BulkString so values like "OK" or "ERROR ..." stay data.
    # ------------------------------------------------------------------

    @staticmethod
    def _to_int(text: str, message: str = "ERR value is not an integer or out of range"):
        try:
            return int(text)
        except ValueError:
            raise StreamError(message)

    @staticmethod
    def _format_entries(entries) -> list:
        return [
            [BulkString(sid), [BulkString(x) for x in fields]] for sid, fields in entries
        ]

    def _parse_trim(self, tokens: list, i: int, command: str):
        """Parses `MAXLEN|MINID [=|~] threshold [LIMIT n]` starting at tokens[i].
        Returns (maxlen, minid, next_index). '~' is accepted but trimming is
        always exact, and LIMIT is accepted and ignored."""
        strategy = tokens[i].upper()
        i += 1
        if i < len(tokens) and tokens[i] in ("=", "~"):
            i += 1
        if i >= len(tokens):
            raise StreamError("ERR syntax error")
        maxlen = minid = None
        if strategy == "MAXLEN":
            maxlen = self._to_int(tokens[i])
        else:
            minid = tokens[i]
        i += 1
        if i < len(tokens) and tokens[i].upper() == "LIMIT":
            if i + 1 >= len(tokens):
                raise StreamError("ERR syntax error")
            self._to_int(tokens[i + 1])
            i += 2
        return maxlen, minid, i

    def _parse_xadd(self, tokens: list) -> dict:
        """XADD key [NOMKSTREAM] [MAXLEN|MINID [=|~] n [LIMIT c]] id|* field value ..."""
        i = 2
        opts = {"nomkstream": False, "maxlen": None, "minid": None}
        while i < len(tokens):
            word = tokens[i].upper()
            if word == "NOMKSTREAM":
                opts["nomkstream"] = True
                i += 1
            elif word in ("MAXLEN", "MINID"):
                if opts["maxlen"] is not None or opts["minid"] is not None:
                    raise StreamError("ERR syntax error")
                opts["maxlen"], opts["minid"], i = self._parse_trim(tokens, i, "xadd")
            else:
                break
        if i >= len(tokens):
            raise StreamError("ERR wrong number of arguments for 'xadd' command")
        fields = tokens[i + 1 :]
        if not fields or len(fields) % 2:
            raise StreamError("ERR wrong number of arguments for 'xadd' command")
        return {**opts, "id_index": i, "id": tokens[i], "fields": fields}

    def _handle_xadd(self, tokens: list[str]):
        if len(tokens) < 5:
            return "-ERR wrong number of arguments for 'xadd' command"
        try:
            p = self._parse_xadd(tokens)
            sid = self.store.xadd(
                tokens[1],
                p["fields"],
                p["id"],
                maxlen=p["maxlen"],
                minid=p["minid"],
                nomkstream=p["nomkstream"],
            )
        except StreamError as e:
            return f"-{e}"
        except TypeError as e:
            return f"-ERR {e}"
        return None if sid is None else BulkString(sid)

    def replication_tokens(self, tokens: list, response) -> list:
        """What a master should forward to replicas for this command.
        XADD must carry the ID the master actually assigned: a replica that
        saw '*' would pick its own clock-based ID and the two would diverge."""
        if (
            tokens
            and tokens[0].upper() == "XADD"
            and isinstance(response, str)
            and not response.startswith("-")
        ):
            try:
                id_index = self._parse_xadd(tokens)["id_index"]
            except StreamError:
                return tokens
            forwarded = list(tokens)
            forwarded[id_index] = str(response)
            return forwarded
        return tokens

    def _handle_xlen(self, tokens: list[str]):
        if len(tokens) != 2:
            return "-ERR wrong number of arguments for 'xlen' command"
        try:
            return self.store.xlen(tokens[1])
        except TypeError as e:
            return f"-ERR {e}"

    def _range_command(self, tokens: list, reverse: bool):
        name = "xrevrange" if reverse else "xrange"
        if len(tokens) not in (4, 6):
            return f"-ERR wrong number of arguments for '{name}' command"
        count = None
        try:
            if len(tokens) == 6:
                if tokens[4].upper() != "COUNT":
                    return "-ERR syntax error"
                count = self._to_int(tokens[5])
            if reverse:
                entries = self.store.xrevrange(tokens[1], tokens[2], tokens[3], count)
            else:
                entries = self.store.xrange(tokens[1], tokens[2], tokens[3], count)
        except StreamError as e:
            return f"-{e}"
        except TypeError as e:
            return f"-ERR {e}"
        return self._format_entries(entries)

    def _handle_xrange(self, tokens: list[str]):
        return self._range_command(tokens, reverse=False)

    def _handle_xrevrange(self, tokens: list[str]):
        return self._range_command(tokens, reverse=True)

    @staticmethod
    def parse_xread(tokens: list):
        """XREAD [COUNT n] [BLOCK ms] STREAMS key... id...
        Returns (count, block_ms, [(key, id), ...]); count None = unlimited,
        block_ms None = do not block (0 = block forever)."""
        count = block_ms = None
        i = 1
        while i < len(tokens):
            word = tokens[i].upper()
            if word == "COUNT":
                if i + 1 >= len(tokens):
                    raise StreamError("ERR syntax error")
                n = CommandHandler._to_int(tokens[i + 1])
                count = None if n <= 0 else n  # Redis: COUNT 0 means no limit
                i += 2
            elif word == "BLOCK":
                if i + 1 >= len(tokens):
                    raise StreamError("ERR syntax error")
                block_ms = CommandHandler._to_int(
                    tokens[i + 1], "ERR timeout is not an integer or out of range"
                )
                if block_ms < 0:
                    raise StreamError("ERR timeout is negative")
                i += 2
            elif word == "STREAMS":
                i += 1
                break
            else:
                raise StreamError("ERR syntax error")
        else:
            raise StreamError("ERR syntax error")
        rest = tokens[i:]
        if not rest or len(rest) % 2:
            raise StreamError(
                "ERR Unbalanced 'xread' list of streams: for each stream key "
                "an ID or '$' must be specified."
            )
        half = len(rest) // 2
        return count, block_ms, list(zip(rest[:half], rest[half:]))

    def _xread_reply(self, streams: list, count):
        out = self.store.xread(streams, count)
        if not out:
            return None
        return [[BulkString(key), self._format_entries(entries)] for key, entries in out]

    def _handle_xread(self, tokens: list[str]):
        # Executed inline (also inside MULTI) this never blocks: BLOCK is
        # honoured by the async server, which waits for writers to wake it.
        try:
            count, _block, streams = self.parse_xread(tokens)
            return self._xread_reply(streams, count)
        except StreamError as e:
            return f"-{e}"
        except TypeError as e:
            return f"-ERR {e}"

    @staticmethod
    def requested_block_ms(tokens: list):
        """The BLOCK timeout (ms) an XREAD/XREADGROUP asked for, or None if it
        has no BLOCK, is malformed, or is some other command."""
        try:
            cmd = tokens[0].upper() if tokens else ""
            if cmd == "XREAD":
                return CommandHandler.parse_xread(tokens)[1]
            if cmd == "XREADGROUP":
                return CommandHandler.parse_xreadgroup(tokens)[3]
        except StreamError:
            pass
        return None

    def resolve_stream_ids(self, streams: list) -> list:
        with self._engine_lock:
            return self.store.xresolve_ids(streams)

    def xread_nonblocking(self, streams: list, count):
        with self._engine_lock:
            return self._xread_reply(streams, count)

    def _handle_xdel(self, tokens: list[str]):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'xdel' command"
        try:
            return self.store.xdel(tokens[1], *tokens[2:])
        except StreamError as e:
            return f"-{e}"
        except TypeError as e:
            return f"-ERR {e}"

    def _handle_xtrim(self, tokens: list[str]):
        if len(tokens) < 4:
            return "-ERR wrong number of arguments for 'xtrim' command"
        try:
            maxlen, minid, end = self._parse_trim(tokens, 2, "xtrim")
            if end != len(tokens):
                return "-ERR syntax error"
            return self.store.xtrim(tokens[1], maxlen=maxlen, minid=minid)
        except StreamError as e:
            return f"-{e}"
        except TypeError as e:
            return f"-ERR {e}"

    # ------------------------------------------------------------------
    # CONSUMER GROUPS
    # ------------------------------------------------------------------
    @staticmethod
    def error_reply(e) -> str:
        """An error string the KESP encoder turns into an error reply. Codes
        such as NOGROUP/BUSYGROUP are kept as the start of the message."""
        msg = str(e)
        return f"-{msg}" if msg.startswith("ERR ") else f"-ERR {msg}"

    def _guarded(self, call):
        try:
            return call()
        except (StreamError, TypeError) as e:
            return self.error_reply(e)

    @staticmethod
    def _format_group_entries(entries) -> list:
        # fields is None for a pending entry whose stream entry was deleted
        return [
            [BulkString(sid), None if fields is None else [BulkString(x) for x in fields]]
            for sid, fields in entries
        ]

    def _handle_xgroup(self, tokens: list[str]):
        """XGROUP CREATE key group id|$ [MKSTREAM] | SETID key group id|$ |
        DESTROY key group | CREATECONSUMER key group c | DELCONSUMER key group c"""
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'xgroup' command"
        sub = tokens[1].upper()
        store, n = self.store, len(tokens)

        def create():
            mkstream = False
            for word in (w.upper() for w in tokens[5:]):
                if word == "MKSTREAM":
                    mkstream = True
                elif word == "ENTRIESREAD":
                    raise StreamError("ERR ENTRIESREAD is not supported")
                else:
                    raise StreamError("ERR syntax error")
            return store.xgroup_create(tokens[2], tokens[3], tokens[4], mkstream)

        def setid():
            if n > 5:
                if tokens[5].upper() == "ENTRIESREAD":
                    raise StreamError("ERR ENTRIESREAD is not supported")
                raise StreamError("ERR syntax error")
            return store.xgroup_setid(tokens[2], tokens[3], tokens[4])

        arity = {"CREATE": 5, "SETID": 5, "DESTROY": 4, "CREATECONSUMER": 5, "DELCONSUMER": 5}
        if sub not in arity:
            return f"-ERR unknown subcommand '{tokens[1]}' for 'xgroup' command"
        if n < arity[sub]:
            return "-ERR wrong number of arguments for 'xgroup' command"
        if sub == "CREATE":
            return self._guarded(create)
        if sub == "SETID":
            return self._guarded(setid)
        if n != arity[sub]:
            return "-ERR wrong number of arguments for 'xgroup' command"
        if sub == "DESTROY":
            return self._guarded(lambda: store.xgroup_destroy(tokens[2], tokens[3]))
        if sub == "CREATECONSUMER":
            return self._guarded(
                lambda: store.xgroup_createconsumer(tokens[2], tokens[3], tokens[4])
            )
        return self._guarded(
            lambda: store.xgroup_delconsumer(tokens[2], tokens[3], tokens[4])
        )

    @staticmethod
    def parse_xreadgroup(tokens: list):
        """XREADGROUP GROUP group consumer [COUNT n] [BLOCK ms] [NOACK]
        STREAMS key... id...  Returns (group, consumer, count, block_ms, noack,
        [(key, id), ...]); count None = unlimited, block_ms None = no BLOCK."""
        group = consumer = count = block_ms = None
        noack = False
        i = 1
        while i < len(tokens):
            word = tokens[i].upper()
            if word == "GROUP":
                if i + 2 >= len(tokens):
                    raise StreamError("ERR syntax error")
                group, consumer = tokens[i + 1], tokens[i + 2]
                i += 3
            elif word == "COUNT":
                if i + 1 >= len(tokens):
                    raise StreamError("ERR syntax error")
                n = CommandHandler._to_int(tokens[i + 1])
                count = None if n <= 0 else n  # Redis: COUNT 0 means no limit
                i += 2
            elif word == "BLOCK":
                if i + 1 >= len(tokens):
                    raise StreamError("ERR syntax error")
                block_ms = CommandHandler._to_int(
                    tokens[i + 1], "ERR timeout is not an integer or out of range"
                )
                if block_ms < 0:
                    raise StreamError("ERR timeout is negative")
                i += 2
            elif word == "NOACK":
                noack = True
                i += 1
            elif word == "STREAMS":
                i += 1
                break
            else:
                raise StreamError("ERR syntax error")
        else:
            raise StreamError("ERR syntax error")
        if group is None:
            raise StreamError("ERR syntax error")
        rest = tokens[i:]
        if not rest or len(rest) % 2:
            raise StreamError(
                "ERR Unbalanced 'xreadgroup' list of streams: for each stream "
                "key an ID or '>' must be specified."
            )
        half = len(rest) // 2
        return group, consumer, count, block_ms, noack, list(zip(rest[:half], rest[half:]))

    def _xreadgroup_reply(self, group, consumer, streams, count, noack):
        out = self.store.xreadgroup(group, consumer, streams, count, noack)
        if not out:
            return None
        return [[BulkString(key), self._format_group_entries(e)] for key, e in out]

    def _handle_xreadgroup(self, tokens: list[str]):
        # Executed inline (also inside MULTI) this never blocks: BLOCK is
        # honoured by the async server, like XREAD.
        def run():
            group, consumer, count, _block, noack, streams = self.parse_xreadgroup(tokens)
            return self._xreadgroup_reply(group, consumer, streams, count, noack)

        return self._guarded(run)

    def xreadgroup_attempt(self, group, consumer, streams, count, noack):
        """One non-blocking XREADGROUP pass for the async server's wait loop.
        Returns (reply, records): reply is None when there is nothing yet,
        and the records must be forwarded to replicas."""
        with self._engine_lock:
            try:
                reply = self._guarded(
                    lambda: self._xreadgroup_reply(group, consumer, streams, count, noack)
                )
            finally:
                records = self.store.drain_group_records()
        return reply, records

    def _handle_xack(self, tokens: list[str]):
        if len(tokens) < 4:
            return "-ERR wrong number of arguments for 'xack' command"
        return self._guarded(lambda: self.store.xack(tokens[1], tokens[2], *tokens[3:]))

    def _handle_xpending(self, tokens: list[str]):
        """XPENDING key group [[IDLE min-idle] start end count [consumer]]"""
        n = len(tokens)
        if n < 3:
            return "-ERR wrong number of arguments for 'xpending' command"
        key, group = tokens[1], tokens[2]

        def run():
            if n == 3:
                total, lo, hi, consumers = self.store.xpending_summary(key, group)
                return [
                    total,
                    None if lo is None else BulkString(lo),
                    None if hi is None else BulkString(hi),
                    [[BulkString(c), BulkString(str(k))] for c, k in consumers] or None,
                ]
            i, min_idle = 3, None
            if tokens[i].upper() == "IDLE":
                if i + 1 >= n:
                    raise StreamError("ERR syntax error")
                min_idle = self._to_int(tokens[i + 1])
                i += 2
            if n - i not in (3, 4):
                raise StreamError("ERR syntax error")
            count = self._to_int(tokens[i + 2])
            consumer = tokens[i + 3] if n - i == 4 else None
            rows = self.store.xpending_range(
                key, group, tokens[i], tokens[i + 1], count, consumer, min_idle
            )
            return [[BulkString(sid), BulkString(c), idle, k] for sid, c, idle, k in rows]

        return self._guarded(run)

    def _handle_xclaim(self, tokens: list[str]):
        """XCLAIM key group consumer min-idle-time id [id ...] [IDLE ms]
        [TIME unix-ms] [RETRYCOUNT n] [FORCE] [JUSTID] [LASTID id]"""
        n = len(tokens)
        if n < 6:
            return "-ERR wrong number of arguments for 'xclaim' command"
        key, group, consumer = tokens[1:4]

        number = self._to_int64

        def run():
            min_idle = number(tokens[4], "ERR Invalid min-idle-time argument for XCLAIM")
            i, ids = 5, []
            while i < n:  # IDs run until the first token that is not one
                try:
                    ids.append(parse_id(tokens[i]))
                except StreamError:
                    break
                i += 1

            options = {}
            while i < n:
                option = tokens[i].upper()
                if option in ("FORCE", "JUSTID"):
                    options[option.lower()] = True
                elif option in ("IDLE", "TIME", "RETRYCOUNT") and i + 1 < n:
                    i += 1
                    value = number(tokens[i], f"ERR Invalid {option} option argument for XCLAIM")
                    if option == "RETRYCOUNT":
                        options["retrycount"] = value
                    else:  # IDLE and TIME set the same thing: the last one wins
                        options.pop("idle", None)
                        options.pop("unix_time", None)
                        options["idle" if option == "IDLE" else "unix_time"] = value
                elif option == "LASTID" and i + 1 < n:
                    i += 1
                    options["lastid"] = parse_id(tokens[i])
                else:
                    raise StreamError(f"ERR Unrecognized XCLAIM option '{tokens[i]}'")
                i += 1

            claimed = self.store.xclaim(key, group, consumer, min_idle, ids, **options)
            if options.get("justid"):
                return [BulkString(sid) for sid, _ in claimed]
            return self._format_entries(claimed)

        return self._guarded(run)

    def _to_int64(self, text: str, message: str) -> int:
        value = self._to_int(text, message)
        if not -(2**63) <= value < 2**63:
            raise StreamError(message)
        return value

    def _handle_xautoclaim(self, tokens: list[str]):
        """XAUTOCLAIM key group consumer min-idle-time start [COUNT n] [JUSTID]"""
        n = len(tokens)
        if n < 6:
            return "-ERR wrong number of arguments for 'xautoclaim' command"
        key, group, consumer = tokens[1:4]

        def run():
            min_idle = self._to_int64(
                tokens[4], "ERR Invalid min-idle-time argument for XAUTOCLAIM"
            )
            start = parse_bound(tokens[5], True)
            i, count, justid = 6, 100, False
            while i < n:
                option = tokens[i].upper()
                if option == "JUSTID":
                    justid = True
                elif option == "COUNT" and i + 1 < n:
                    i += 1
                    count = self._to_int64(tokens[i], "ERR COUNT must be > 0")
                    if count < 1:
                        raise StreamError("ERR COUNT must be > 0")
                else:
                    raise StreamError("ERR syntax error")
                i += 1

            cursor, claimed, deleted = self.store.xautoclaim(
                key, group, consumer, min_idle, start, count, justid
            )
            return [
                BulkString(cursor),
                [BulkString(sid) for sid, _ in claimed]
                if justid
                else self._format_entries(claimed),
                [BulkString(sid) for sid in deleted],
            ]

        return self._guarded(run)

    def _handle_xinfo(self, tokens: list[str]):
        """XINFO STREAM key | XINFO GROUPS key | XINFO CONSUMERS key group"""
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'xinfo' command"
        sub = tokens[1].upper()

        def groups():
            return [
                [
                    "name", BulkString(name),
                    "consumers", consumers,
                    "pending", pending,
                    "last-delivered-id", BulkString(last_id),
                    "entries-read", None,  # not tracked
                    "lag", None,  # not tracked
                ]
                for name, consumers, pending, last_id in self.store.xinfo_groups(tokens[2])
            ]

        def consumers():
            return [
                [
                    "name", BulkString(name),
                    "pending", pending,
                    "idle", idle,
                    "inactive", inactive,
                ]
                for name, pending, idle, inactive in self.store.xinfo_consumers(
                    tokens[2], tokens[3]
                )
            ]

        def stream():
            length, last_id, added, group_count, first, last = self.store.xinfo_stream(
                tokens[2]
            )
            return [
                "length", length,
                "last-generated-id", BulkString(last_id),
                "entries-added", added,
                "recorded-first-entry-id", BulkString(first[0] if first else "0-0"),
                "groups", group_count,
                "first-entry", self._format_entries([first])[0] if first else None,
                "last-entry", self._format_entries([last])[0] if last else None,
            ]  # fmt: skip

        if sub == "STREAM" and len(tokens) == 3:
            return self._guarded(stream)
        if sub == "STREAM" and tokens[3].upper() == "FULL":
            return "-ERR XINFO STREAM FULL is not supported"
        if sub == "GROUPS" and len(tokens) == 3:
            return self._guarded(groups)
        if sub == "CONSUMERS" and len(tokens) == 4:
            return self._guarded(consumers)
        if sub in ("STREAM", "GROUPS", "CONSUMERS"):
            return "-ERR wrong number of arguments for 'xinfo' command"
        return f"-ERR unknown subcommand '{tokens[1]}' for 'xinfo' command (supported: STREAM, GROUPS, CONSUMERS)"

    def _handle_xgapply(self, tokens: list[str]):
        """Internal: XGAPPLY KIND key args... applies one resolved group
        record sent by a master. execute() refuses it from network clients."""
        if len(tokens) < 4:
            return "-ERR wrong number of arguments for 'xgapply' command"

        def apply():
            self.store.apply_group_record(tokens[1:])
            return "OK"

        return self._guarded(apply)

    def replication_payloads(self, tokens: list, response, records: list) -> list:
        """The commands a master forwards to replicas for one executed write.
        Group commands forward the resolved records they produced (wrapped in
        XGAPPLY), never the raw command: a replica re-running XREADGROUP
        would choose its own entries and timestamps.

        A ["DEL", key] record is a key this command pushed out of the store. It
        is sent as it is, after the command that caused it."""
        if tokens and tokens[0].upper() in self.GROUP_COMMANDS:
            return [r if r[0] == "DEL" else ["XGAPPLY", *r] for r in records]
        if tokens and tokens[0].upper() == "EXPIRE":
            # The resolved time, never the delay, which would start again here.
            if response != 1:
                return []
            return [["EXPIREAT", tokens[1], repr(self.store.expiry_of(tokens[1]))]]
        if tokens and tokens[0].upper() == "SPOP":
            return records  # an SREM of the members picked here, if any
        if tokens and tokens[0].upper() in ("BLPOP", "BRPOP"):
            # A follower must never block: it is told what was popped.
            pop = tokens[0].upper()[1:]
            return [[pop, response[0]]] if isinstance(response, list) else []
        # DELs for evicted keys, and pops that served blocked clients.
        evicted = [r for r in records if r[0] in ("DEL", "LPOP", "RPOP")]
        return [self.replication_tokens(tokens, response), *evicted]

    def run_housekeeping(self) -> dict:
        """Entry point for the background task: one pass under the engine lock."""
        with self._engine_lock:
            return self.store.housekeeping()

    def _handle_housekeep(self, tokens: list[str]):
        if len(tokens) != 1:
            return "-ERR wrong number of arguments for 'housekeep' command"
        report = self.store.housekeeping()  # execute() already holds the lock
        return "\n".join(f"{k}:{v}" for k, v in report.items())

    def _handle_subscribe(self, tokens: list[str], client_socket):
        if client_socket is None:
            return "-ERR network socket not found"
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'subscribe' command"

        channel = tokens[1]

        if channel not in self._channels:
            self._channels[channel] = []

        if client_socket not in self._channels[channel]:
            self._channels[channel].append(client_socket)

        return ["subscribe", channel, 1]

    def _handle_publish(self, tokens: list[str], client_socket):
        if len(tokens) < 3:
            return "-ERR wrong number of arguments for 'publish' command"

        channel = tokens[1]
        message = " ".join(tokens[2:])

        if channel not in self._channels:
            return 0

        subscribers = self._channels[channel]
        receivers = 0

        # Construct raw KESP bytes for the broadcast push
        kesp_payload = KESPEncoder.encode_command(["message", channel, message])

        dead_sockets = []
        for sock in subscribers:
            try:
                self._push(sock, kesp_payload)
                receivers += 1
            except Exception:
                dead_sockets.append(sock)

        for dead in dead_sockets:
            subscribers.remove(dead)
        if not subscribers:
            del self._channels[channel]

        return receivers

    def _push(self, sub, payload: bytes) -> None:
        """Delivers one pub/sub message to a subscriber, raising if it is gone.

        The server hands subscribers over as asyncio StreamWriters, and it runs
        commands in worker threads, where a StreamWriter must not be touched
        directly: the write is queued onto the event loop instead. A plain
        socket (any object with sendall) is written to directly."""
        if hasattr(sub, "sendall"):
            sub.sendall(payload)
            return
        if sub.is_closing():
            raise ConnectionError("subscriber is gone")
        transport = getattr(sub, "transport", None)
        if (
            transport is not None
            and transport.get_write_buffer_size() > self.MAX_SUBSCRIBER_BUFFER
        ):
            # A subscriber that isn't reading would otherwise make the server
            # hold every message for it, without limit. Cut it off instead.
            loop = self.event_loop
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(sub.close)
            else:
                sub.close()
            raise ConnectionError("subscriber output buffer limit exceeded")
        loop = self.event_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(sub.write, payload)
        else:
            sub.write(payload)

    def cmd_slowlog(self, tokens: list[str]) -> Any:
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'slowlog' command"

        subcmd = tokens[1].upper()

        if subcmd == "GET":
            count = None
            if len(tokens) > 2:
                try:
                    count = int(tokens[2])
                except ValueError:
                    return "-ERR value is not an integer or out of range"

            # Fetch raw logs
            raw_logs = self.store.slowlog_get(count)
            if not raw_logs:
                return []

            # Formatting raw logs for client UI
            formatted_logs = []

            for entry in raw_logs:
                log_id = entry[0]
                timestamp = entry[1]
                duration_us = entry[2]
                cmd_string = " ".join(entry[3])

                formatted_logs.append(
                    f"ID: {log_id} | Time: {timestamp} | {duration_us}µs | Cmd: {cmd_string}"
                )

            return formatted_logs

        elif subcmd == "LEN":
            return self.store.slowlog_len()

        elif subcmd == "RESET":
            self.store.slowlog_reset()
            return "+OK"

        else:
            return f"-ERR Unknown subcommand '{subcmd}'. Try SLOWLOG <GET|LEN|RESET>"

    def cmd_latency(self, tokens: list[str]) -> Any:
        if len(tokens) < 2:
            return "-ERR wrong number of arguments for 'latency' command"

        subcmd = tokens[1].upper()
        # Safely fetch the lag, defaulting to 0.0 if in Local Mode without a heartbeat
        lag_ms = getattr(self.store, "current_lag_ms", 0.0)

        if subcmd == "LAG":
            return f"{lag_ms}ms"

        elif subcmd == "DOCTOR":
            # The Engine Health Diagnostic Report
            drivetrain = self.store.appendfsync.upper()
            keys = len(getattr(self.store, "_data", {}))

            # Determine health status based on lag severity
            if lag_ms < 5.0:
                health = "[green]EXCELLENT[/green]"
            elif lag_ms < 20.0:
                health = "[yellow]WARNING (Mild Loop Delay)[/yellow]"
            else:
                health = "[red]CRITICAL (Heavy Blocking)[/red]"

            report = (
                f"--- KEDIS ENGINE HEALTH ---\n"
                f"Event Loop Lag : {lag_ms}ms\n"
                f"Status         : {health}\n"
                f"I/O Drivetrain : {drivetrain}\n"
                f"Active Keys    : {keys}\n"
            )
            return report

        else:
            return f"-ERR Unknown subcommand '{subcmd}'. Try LATENCY <LAG|DOCTOR>"
