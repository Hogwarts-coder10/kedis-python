# Changelog

## Unreleased

### Fixed
- `EXEC` checked watched keys before taking the engine lock, so another client's write could land in between and be overwritten. The check and the block now run as one step.

## 0.5.1 — 2027-01-02

Fixes for expiry across restarts and replication, and much faster writes.

Upgrading: upgrade followers before their leader, and restart or resync followers so they pick up expiries set earlier. Back up the AOF first. In a log written by an older version, a key recreated with the **same type** after expiring cannot be told apart from one written before the expiry, so it may come back with the old data and expiry.

### Removed
- Unused scripts, including `kedis_python.benchmark_asyncio` and `kedis_python.simulator`, which shipped in the package.

### Fixed
- Writing to a key after it expired could stop the server from restarting, or bring the old data back. The expiry is now logged. Logs already affected by the first problem load again; see the note below.
- `COMPACT` no longer makes an expired key permanent.
- `EXPIRE` is now replicated, as an absolute time, and a follower refuses it from clients. Upgrade followers before their leader, and resync a follower that ran older versions to pick up expiries set before.
- The server and followers no longer print a line for every write, which more than halved throughput.
- `python -m kedis_python.benchmark` hung without sending a complete command. It now uses KESP framing, checks each reply, reports latency and takes options.

## 0.5.0 — 2026-12-29

The commands that the hash, set, sorted set, list and bitmap families were missing, including blocking pops, and fixes for rounded scores and leftover expiries.

Upgrading: upgrade followers before their leader. An older follower does not know the new write commands, such as `HDEL` or `ZREM`, so its data would fall behind. For the same reason, do not downgrade while the AOF holds them.

### Added
- Hash commands `HDEL`, `HLEN`, `HEXISTS`, `HMGET`, `HKEYS`, `HVALS` and `HINCRBY`.
- Set commands `SISMEMBER`, `SCARD`, `SINTER`, `SUNION`, `SDIFF` and `SPOP`. `SPOP` is logged and replicated as an `SREM` of the members it picked.
- Sorted set commands `ZREM`, `ZSCORE`, `ZRANK`, `ZCARD`, `ZREVRANGE`, `ZRANGEBYSCORE` and `ZINCRBY`.
- List commands `LLEN`, `LINDEX`, `LSET`, `LTRIM`, `LINSERT` and `LREM`.
- Bitmap commands `BITPOS` and `BITFIELD`.
- `BLPOP` and `BRPOP`.
- `BITCOUNT` takes `BYTE` or `BIT` ranges.

### Fixed
- Sorted set scores are no longer rounded to six digits. `ZRANGE ... WITHSCORES` showed rounded values, and `COMPACT` wrote them to the AOF, so scores changed after a restart (`1798284239` became `1798280000`). Scores already rounded by a compaction cannot be recovered.
- After a restart, a list or set emptied by `LPOP`, `RPOP` or `SREM` no longer leaves its expiry behind, which a new key with the same name would inherit.
- `HGET` on a key that is not a hash answers `WRONGTYPE` instead of nil.
- `ZRANGE` with a stop before the first member, such as `0 -100`, is empty.
- `BITCOUNT` with two negative indexes in the wrong order answers 0.
- Replies to `MULTI`, `WATCH` and related commands no longer carry a stray `\r`.
- `SETBIT` and `GETBIT` reject bit offsets of 2^32 and above, as Redis does; a huge offset could exhaust memory. A larger offset already in an AOF is skipped on restart.
- Bitmap commands use about an eighth of the temporary memory they did.

## 0.4.1 — 2026-12-25

### Fixed
- A leader and its followers no longer evict different keys above the 1,024-key cap. Only the leader evicts, and it sends followers a `DEL` for each key. Upgrade both ends to get this: with either one older, a follower evicts for itself as before.

## 0.4.0 — 2026-12-24

Stream consumer groups can now hand work over between consumers, and several ways of losing or duplicating data on restart are fixed. KESP fragmentation is deferred to a later release.

### Removed
- `kedis_python/kesp_cli.py`, an old standalone client that cut off replies over 4 KB (use `kedis-cli`), and with it the `pyfiglet` dependency.

### Fixed
- Restarting after `SAVE` no longer applies earlier writes twice (lists gained duplicate items). A restart now replays the AOF alone, and loads the snapshot only when there is no AOF. Upgrading: an older snapshot that is not loaded is copied to `kedis.snapshot.pre-0.4`; see `docs/persistence.md`.
- A follower's AOF is rewritten after a full sync, so restarting it no longer mixes in the data it held before.
- `COMPACT` flushes the new log to disk before replacing the old one.
- Loading a snapshot with more keys than the 1,024-key cap no longer fails partway through, leaving keys out. All keys are loaded, and the next write trims to the cap.
- AOF replay no longer evicts keys. It does not see reads, so it could delete keys the server had kept, in addition to the ones it really evicted: data was lost on restart once the cap had been reached.

### Added
- `XCLAIM` takes over another consumer's pending entries, with `IDLE`, `TIME`, `RETRYCOUNT`, `FORCE`, `JUSTID` and `LASTID`. It is logged and replicated as the same resolved records as the other group commands. An ID given twice is claimed once.
- `XAUTOCLAIM` scans the pending list from a cursor and takes over entries idle long enough, with `COUNT` (default 100, at most 10,000) and `JUSTID`. Pending entries that were deleted from the stream are dropped and reported.
- `XINFO STREAM key` summarises a stream: length, last generated ID, entries added, first entry ID, number of groups, and the first and last entries. The `FULL` form is not supported.
- Releases are published to PyPI by a GitHub Actions workflow (`release.yml`) with Trusted Publishing and signed build-provenance attestations (PEP 740), so no API token is stored anywhere. The publish jobs run no code of ours and have no permission but the one that publishing needs, every action in the workflow is pinned to a commit, and tests read the workflows to keep it that way (and to reject a workflow file that defines a key twice). See `docs/releasing.md`.

## 0.3.4 — 2026-12-21

A `SYNC` no longer freezes the master. The follower's baseline is built in slices, outside the engine lock and without holding writes back: reads and writes both carry on while it is built. Every write made meanwhile is queued for the joining follower (up to the new `--max-sync-backlog`) and sent right after the baseline, so each still reaches it exactly once and in the order the master applied it. A hash with a field called `__type__` no longer breaks a restore. Python 3.9 is no longer supported.

### Changed
- Python 3.9 is no longer supported: the package now requires Python 3.10 or newer (3.9 reached end of life in October 2025). `pip` on 3.9 skips this version and installs the last release that supports it, and the test workflow runs on 3.10 to 3.13.

### Replication
- The baseline is encoded a slice at a time, each about 256 KB of output and at most 8,192 elements, instead of in one call. One `json.dumps` call over a big container holds the GIL until it finishes, so the whole server, event loop included, was frozen for the length of the call; the event loop now keeps running during a `SYNC`. The engine lock is now held only to copy the state, and the copy is encoded after the lock is released, so reads are answered while a baseline is being built. Writes wait only for the freeze, the writes already in flight finishing and the copy, because none may fall between the snapshot and the follower being registered: the follower is registered as joining in the same step, and every write made while its baseline is built is queued for it, in the order it was applied, and sent right after the baseline. Each reaches it exactly once.
- New flag `--max-sync-backlog` (default 64 MiB): how many bytes of writes may be queued for one joining follower. A follower that passes it is dropped (its connection is closed) and must `SYNC` again. The master's memory can grow by that much per joining follower while a baseline is built.
- The text is no longer held as one `str`, then as one `bytes`, then copied into the frame. The extra memory while a baseline builds fell from about 3 times its size to about 1.2 times (a list of 3 million elements: 285 MB to 103 MB).
- The cyclic garbage collector is switched off while the baseline is built and back on after (only if it was on). With 500,000 stream entries the collector accounted for about 1 s of the 1.2 s it took to read the state.
- A value is split where it is a list, set, sorted set, hash, stream, or the keyspace or expiry map. Any single element, and any value that is not the shape its handler expects, is encoded in one call, so the text is always exactly what `json.dumps` writes. (A hash can have fields called `__type__` and `data`, and looks like a typed value to the encoder; an earlier build of this release raised on it and a `SYNC` failed.)
- `get_snapshot_state` now returns a state that shares no mutable container with the store (the expiry map, each hash and each sorted set's member map are copied), and builds it from a C-speed copy of the keyspace in which only non-string values are rewritten. That copy is what runs under the lock: 1 million plain keys took 444 ms, now 66 ms.
- The garbage-collector pause is safe for overlapping blocks (it comes back when the last one ends, and only if it was on before the first).

### Documented
- The server keeps at most 1,024 keys (the `lru_maxsize` default; there is no flag for it) and evicts the least recently used key past that. Because followers are not sent reads, a master and its followers can evict different keys. See `docs/limits.md`.

### Fixed
- A hash with a field called `__type__` was written to a snapshot exactly as a typed value (a list, set, sorted set, stream or HyperLogLog) is, so a restore took it for one: a follower's baseline or a boot from `kedis.snapshot` could crash, or silently lose the key. This was already so in 0.3.3. A hash that has a `__type__` field is now written wrapped as `{"__type__": "hash", "data": {...}}`; every other hash is written exactly as before, so ordinary snapshots are unchanged. A restore takes a wrapper for a typed value only if it has exactly the keys `__type__` and `data`, a known kind and data of that kind's shape; anything else is kept as a hash, so snapshot files and masters from before this release restore too (the one exception is a hash that happens to look like a valid HyperLogLog, which cannot be told apart).
- Compatibility: a 0.3.3 follower does not know the `hash` wrapper and leaves that one hash out of the baseline it restores (as it left it out before, or crashed). Upgrade followers first.

### Measured
One test machine (one core, Python 3.12, short strings), median of 7 builds, old to new. Time to build the baseline: list of 3 million elements 623 ms to 524 ms; set of 1 million 358 ms to 318 ms; stream of 500,000 entries 1679 ms to 572 ms; 900 strings of 100 KB 485 ms to 287 ms. Longest event-loop gap while it ran: 355 ms to 50 ms, 231 ms to 51 ms, 378 ms to 81 ms, 300 ms to 10 ms; a hash of 1 million fields 106 ms to 10 ms (build time 147 ms to 164 ms). Extra memory while it built: 285 MB to 103 MB (list), 99 MB to 30 MB (stream), 257 MB to 86 MB (strings). Timings on this machine varied by 20% or more between identical runs, so treat small differences as noise.

Reads during a `SYNC` (a list of 3 million elements, a read every 2 ms, same machine, 3 runs): the longest a read waited fell from between 179 and 219 ms (the whole build) to 5 ms. Copying the state under the lock took about 25 ms for that list and 66 ms for 1 million plain keys (444 ms before); the baseline itself took about the same time to build as before (0.2 s).

### Known
- Building a baseline takes longer than in 0.3.3 for the two kinds of value that are a dict, and less for the others. On one test machine (one core, Python 3.12, alternating runs against 0.3.3, best of nine builds): a sorted set of 1 million members took about 25% longer (about 316 ms, now about 404 ms) and a hash of 1 million fields about 30% to 50% longer (about 148 ms, now 190 ms to 220 ms). A set of 1 million members, a list of 3 million elements and 1 million plain keys took about 20%, 30% and 50% less (one run each). Splitting a dict into slices costs more than the chunking saves, but the engine lock is held only for the copy (27 ms for the sorted set, against the whole build before) and the event loop keeps running.
- A write's reply does not mean a follower that is still joining has the write; followers already live are waited for as before.
- A huge baseline (or a huge write) is still sent as one frame. Splitting them into fragments needs a change to the wire format and is planned for 0.4.0.
- The copy of the state exists, next to the live data, until it is encoded; peak memory is higher by that copy.
- Restoring a snapshot (a follower's baseline, or a boot from `kedis.snapshot`) that holds more keys than the store's cap raises `RuntimeError: dictionary changed size during iteration`. The server enforces the same cap of 1,024 keys on every node, so such a snapshot is not expected, but a store built with a different cap could produce one. The fix is planned for 0.4.0.

## 0.3.3 — 2026-10-28

Followers now hear writes in the order the master applied them, and a cancelled write can no longer let a joining follower see it twice. Both are rare races, reproduced by tests and never seen under load. `rich` is now bounded to `<16`.

### Replication
- A write whose connection is cancelled while its worker thread is still applying it (this happens at shutdown) now keeps the `SyncBarrier` until the thread has finished and the write is buffered for followers. Before, the barrier was released at once, so a `SYNC` could take its snapshot with the write half done and the follower could receive it twice. A client that merely hangs up mid-write was already handled correctly.
- Followers now hear writes in the order the master applied them. Before, a worker thread that was slow to report back after applying its write (it had released the engine lock, but not yet told the event loop) could let a later write overtake it on the way to the followers, so a follower could end with a different value or list order than the master. Plain commands, `EXEC` blocks and `XREADGROUP` passes are all covered. This was never seen under load (no reordering in about 46,000 concurrent writes), but a test reproduces it.

### Packaging
- `rich` is now limited to `>=14,<16` and `pyfiglet` to `>=1,<2` in `pyproject.toml`, matching `requirements.txt` (which said `rich<15` while installs got `rich` 15). The test suite passes on `rich` 14.3.4 and 15.0.0. A test keeps the two files in step.

## 0.3.2 — 2026-10-28

Upgrade if you run followers and consumer groups: 0.3.1 can send a joining follower a group change twice or out of order, which can move its group cursor backwards.

### Replication
- `XREADGROUP` is now covered by the exactly-once guarantee for a joining follower. Before, a group change could reach a follower twice (in its snapshot and again down the stream) or arrive after a later one, and because those records set absolute values, a late `XGLAST` could move the follower's group cursor backwards.
- A blocked `XREADGROUP` sends its group changes to followers as each pass makes them. Before, they were held back until the read ended, so a consumer registered by a read blocked with `BLOCK 0` was invisible to followers for as long as it stayed blocked.
- Removed the known gap about `XREADGROUP` from `docs/limits.md`.

## 0.3.1 — 2026-10-28

Upgrade if you run followers: 0.3.0 can lose a write, or deliver one twice, to a follower that joins while the master is taking writes.

### Replication
- A follower that joins now gets every write exactly once. Before, a write made while its baseline was being sent could be lost, and a write applied just before the baseline could arrive twice (in the baseline and again down the stream), which corrupts lists, counters and the like.
- The baseline is taken under the engine lock, so it can no longer be half of a `MULTI`/`EXEC` block or fail with a dictionary-changed error.
- A follower whose baseline cannot be sent is dropped at once, not at the next write.
- Known gap: `XREADGROUP` is not covered by this (see `docs/limits.md`).
- `XREAD`/`XREADGROUP` now put what they changed into the followers' buffers before the client gets its reply, as plain writes and `EXEC` already did. Before, a follower that attached just after a reply could receive that read's changes, depending on the Python version's event-loop scheduling.

### Packaging and CI
- A GitHub Actions workflow runs the test suite on Python 3.9 to 3.13 and builds, checks and smoke-tests the wheel.

## 0.3.0 — 2026-10-27

### Replication
- `MULTI`/`EXEC` is now replicated. The master runs the block under one hold of the engine lock and sends it to followers as one `TXBATCH` transaction, which a follower applies as a unit. A bad or cut-off batch drops the leader.
- `EXEC` is isolated: another client's command can no longer run in the middle of a block.
- A read-only follower refuses writes inside `MULTI` too. The write gets `-EREADONLY` when it is queued, the block is poisoned, and `EXEC` aborts with `-EXECABORT` (also when the node became a follower after the write was queued).
- A follower loads the leader's snapshot without upper-casing it, keeps its follower task alive, stops it on `REPLICAOF NO ONE`, and reads the leader's stream under the same client budgets as any client.
- The master drops followers that stop reading.

### Server
- Every limit can be set with a command-line flag.
- One `MULTI` block may queue at most `max-multi-commands` commands and `max-multi-bytes` bytes; past either, the block is poisoned and `EXEC` aborts.
- Clients that do not read their replies are dropped.
- Big replies are encoded in slices so other clients keep moving.

### KESP
- Whole-reply budgets for the reply decoder and encoder.
- Oversized server error lines are cut so our own client accepts them.

### Testing and docs
- A mutation fuzzer, reference readers and property tests; a fuzzing guide, the line-limit and collection-order rules, and the new budgets are documented.

### Packaging
- Removed `kedis_python/replica.py`, an old unused copy of the server that was shipped in the wheel.
