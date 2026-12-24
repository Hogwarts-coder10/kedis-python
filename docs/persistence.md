# 💾 Persistence: The I/O Drivetrain

In-memory databases are inherently volatile; if the power goes out, the RAM clears, and the data is lost. Kedis solves this using a heavily optimized **Append-Only File (AOF)** architecture that guarantees crash resilience without choking the `asyncio` network loop.

## Why AOF? (Write-Ahead Logging)

Instead of pausing the engine to take massive, blocking snapshots of the entire memory state, Kedis treats the disk as a continuous stream of events. 

Every mutating command (e.g., `SET`, `DEL`, `HSET`) is logged sequentially to an `.aof` file on the disk *before* it is finalized in memory. When the engine reboots, it reads this log from top to bottom, feeding the historical commands back through the internal execution router to perfectly rebuild the database state in RAM.

## The Blocking Problem & Thread Delegation

Writing to a physical SSD is significantly slower than writing to RAM. In a single-threaded Python `asyncio` environment, waiting for a disk write to finish will freeze the event loop, causing thousands of connected network clients to time out. 

**The Solution:** Kedis strictly decouples disk I/O from network I/O.
Using `asyncio.to_thread()`, the engine pushes the actual file writing operation into a background OS worker thread. The main event loop instantly returns a `+OK` to the client while the disk safely finalizes the write in the background.

## Adjustable Fsync Policies

Kedis allows administrators to tune the I/O Drivetrain based on their specific need for speed vs. safety. 

* **`appendfsync always` (Maximum Safety):** 
  Every single write command is immediately flushed to the physical disk before the next command is processed. Slower, but mathematically guarantees zero data loss in a crash.
  
* **`appendfsync everysec` (Maximum Throughput):** 
  The engine pools the logs in memory and hands them off to the background thread to be bulk-flushed to the SSD exactly once per second. This is the default setting and massively boosts Transactions Per Second (TPS) while only risking a maximum of 1 second of data loss.

## What a restart loads

The AOF holds the whole history, so when it has any records it alone is replayed. The snapshot written by `SAVE` is loaded only when the AOF is missing, empty or unreadable from its first record; its data is then written straight into a new AOF. To restore from a snapshot on purpose, stop the server, move the AOF away and start it again.

So that the AOF stays complete, a follower rewrites its AOF after each full sync, and a compacted AOF starts with `FLUSHALL`.

**Upgrading from 0.3.x.** Older versions could leave an AOF that lacked data held only in the snapshot (after a follower's full sync, or a start from a snapshot with no AOF). On the first start, if `kedis.snapshot` was written by an older version and an AOF exists, the snapshot is copied to `kedis.snapshot.pre-0.4` and a notice is printed. If keys are missing, stop the server, move the AOF away, copy that file back to `kedis.snapshot` and start again. Writes made after the snapshot are then not loaded.

## Log Compaction (`COMPACT`)

Because AOF logs every single mutation, a counter that changes from 1 to 100 will generate 100 lines in the log file, even though the final state is just `100`. 

To prevent the `.aof` file from infinitely bloating, Kedis features a `COMPACT` command. When triggered:
1. The engine pauses the background logger.
2. A background thread scans the current, precise state of the RAM.
3. It writes a completely fresh, minimized `.aof` file containing only the commands needed to recreate the current state.
4. The old, bloated log is hot-swapped for the new one, and normal logging resumes.

## The Record Format

Each logged command is one **KESP-framed record**, the same shape the wire protocol uses for commands:

```
A3\nS3\nSET\nS1\nk\nS5\na b\nc\n      <- SET k "a b\nc"
```

`A<count>` starts a record, and each token is `S<length>` followed by exactly that many bytes of UTF-8 and a `\n`. Because the length is counted, a token can hold anything: spaces, newlines, tabs, an empty string, even text that looks like another command. Earlier versions wrote one space-joined line per command, which could not hold such values and let a value containing a newline plant commands in the log.

- **Old files still load.** Lines written by earlier versions are read as before, and a file may mix both: old lines first, framed records after. `COMPACT` rewrites everything in the new format.
- **A crash while writing** can leave half a record at the end. Recovery drops it, cuts the file back to the last complete record and prints a notice, so later writes are never stranded behind the fragment.
- **A malformed record** in the middle stops replay there. The original file is first saved as `<name>.corrupt`, then the log is cut back to the last good record so new writes stay replayable. Nothing after the damage is applied automatically; recover it from the backup if you need it.
- **Compaction** writes lists and sets in records of at most 1,000 values, so no single record gets huge.

## 🌊 Streams in the Log

Streams ([details](streams.md)) are logged as **fully resolved records**: every ID, timestamp and delivery count is fixed when the command runs, never recomputed at replay. Replaying the log therefore rebuilds the same entries (including every `*` ID) and the same group state, and replay never re-logs what it reads.

**Entries and trimming**

| Record | Meaning |
| :-- | :-- |
| `XADD key id field value ...` | One entry, with its final ID. Used when every field and value is a plain token. |
| `XADDB64 key id <base64>` | The same entry, with the field list stored as base64-encoded JSON. Kept from the old line format: still written when an entry's text isn't plain (spaces, newlines, empty or non-ASCII text) and always readable. |
| `XDEL key id ...` | Entries removed. |
| `XTRIM key MAXLEN n` | A trim, always written as the exact resulting length (also used for `MAXLEN`/`MINID` on `XADD`). |
| `XSTATE key last-id entries-added` | Written by `COMPACT` only: restores a stream's top ID and lifetime counter, which entries alone can't (an emptied stream still remembers its top ID). |

**Consumer groups**

| Record | Meaning |
| :-- | :-- |
| `XGROUP key group last-id` | Creates the group, or moves its cursor if it exists. `$` is already resolved to a real ID. Also creates the stream for `MKSTREAM`. |
| `XGDEL key group` | Group destroyed. |
| `XGCONS key group consumer seen-ms active-ms` | A consumer exists (`active-ms` is `-1` until it is handed an entry). |
| `XGCDEL key group consumer` | Consumer removed, along with its pending entries. |
| `XGPEL key group consumer id delivery-ms count` | One pending entry: who holds it, when it was last delivered, how many times. |
| `XGLAST key group last-id` | The group's cursor advanced. |
| `XACK key group id ...` | Entries acknowledged (only IDs that were pending are logged). |

These are the same records a master sends to replicas, wrapped in the internal `XGAPPLY` command (see [Streams: Persistence & Replication](streams.md#-persistence--replication)).

**Compaction and snapshots.** `COMPACT` rewrites each stream as one `XADD`/`XADDB64` per entry, then `XSTATE`, then its groups as `XGROUP`, `XGCONS` and `XGPEL` records. Snapshots store the same state as JSON, including groups, consumers and pending entries. A record that can't be applied during replay (wrong type, unknown group, malformed number) is skipped and the rest of the log still loads.
