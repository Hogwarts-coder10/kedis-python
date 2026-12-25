# Limits & Budgets

What one client can make the server spend, and where each cap lives.

Every limit can be set when the server starts:

```
kedis-server --port 7001 --max-clients 500 --max-command-bytes 64MiB --stall-timeout 10s
```

`kedis-server --help` lists every flag with the default in effect. Sizes take `B`, `KiB`, `MiB`, `GiB` (or `K`, `M`, `G`; all binary, so 1 KB is 1024 bytes), durations take `s`, `ms`, `m`, `h`, and plain numbers mean bytes or seconds. A value that makes no sense (zero, negative, not a number, an unknown unit) is refused before the server starts, with status 2 and a message naming the flag; no flag is applied unless all of them are valid. The server prints the settings it was started with.

| Flag | Setting | Takes |
|---|---|---|
| `--host` | `HOST` | address |
| `--port` | `PORT` | 1-65535 |
| `--max-clients` | `MAX_CLIENTS` | whole number |
| `--stall-timeout` | `STALL_TIMEOUT` | duration |
| `--frame-deadline` | `FRAME_DEADLINE` | duration |
| `--frame-min-rate` | `FRAME_MIN_RATE` | size per second |
| `--write-deadline` | `WRITE_DEADLINE` | duration |
| `--write-min-rate` | `WRITE_MIN_RATE` | size per second |
| `--yield-every` | `YIELD_EVERY` | whole number |
| `--encode-chunk` | `ENCODE_CHUNK` | whole number |
| `--max-multi-commands` | `MAX_MULTI_COMMANDS` | whole number |
| `--max-multi-bytes` | `MAX_MULTI_BYTES` | size |
| `--max-sync-backlog` | `MAX_SYNC_BACKLOG` | size |
| `--max-inline-length` | `MAX_INLINE_LENGTH` | size |
| `--max-array-length` | `MAX_ARRAY_LENGTH` | whole number |
| `--max-bulk-length` | `MAX_BULK_LENGTH` | size |
| `--max-command-bytes` | `MAX_COMMAND_BYTES` | size |
| `--max-reply-elements` | `MAX_REPLY_ELEMENTS` | whole number |
| `--max-reply-payload` | `MAX_REPLY_PAYLOAD` | size |
| `--max-subscriber-buffer` | `MAX_SUBSCRIBER_BUFFER` | size |

The tables below give each setting's default and what it does. Lowering a limit is always safe. Raising `--max-reply-elements` or `--max-reply-payload` above the defaults only helps clients that raise the same limits in their own decoder (`KESPDecoder`); `MAX_HEADER_LINE` and the client-side limits in "The client" are not flags.

Every value is also a module or class attribute, so code that embeds the server can set them directly. Pass `argv=[]` so the script's own command line is not read as flags:

```python
from kedis_python import server
from kedis_python.parser import CommandParser

server.MAX_CLIENTS = 500
CommandParser.MAX_COMMAND_BYTES = 64 * 1024 * 1024
server.run([])
```

## What a command may be (`CommandParser`)

| Limit | Default | When it is exceeded |
|---|---|---|
| `MAX_HEADER_LINE` | 32 bytes | the `A<n>` / `S<n>` lines |
| `MAX_INLINE_LENGTH` | 64 KiB | one inline (plain text) command line |
| `MAX_ARRAY_LENGTH` | 1,048,576 | elements in one command |
| `MAX_BULK_LENGTH` | 512 MiB | one string |
| `MAX_COMMAND_BYTES` | 512 MiB | **all** string payload in one command, added up |

The aggregate cap is checked as each string header arrives, before its payload is sent, so a command that declares too much is refused immediately. Breaking any of these gets one error reply and the connection is closed (see [protocol.md](protocol.md)).

A command at the cap needs several times its size in memory for a moment (the receive buffer, the decoded text, and the AOF record), so lower `MAX_COMMAND_BYTES` if the host is small.

## What a connection may cost (`server.py`)

| Setting | Default | Effect |
|---|---|---|
| `MAX_CLIENTS` | 10,000 | The next connection gets `Emax number of clients reached` and is closed. A slot frees when a client disconnects. |
| `STALL_TIMEOUT` | 30 s | A half-received command that gets no new byte for this long is dropped. |
| `FRAME_DEADLINE` + `FRAME_MIN_RATE` | 60 s + size / 256 KiB per s | A half-received command still unfinished after this long is dropped, even if bytes keep trickling in. A 64 MiB upload is allowed about 5 minutes. |
| `WRITE_DEADLINE` + `WRITE_MIN_RATE` | 30 s + queued bytes / 256 KiB per s | A client, or a replication follower, that does not read what it is sent is dropped once a send has waited this long for the socket to drain. A client's slot is freed. |
| `YIELD_EVERY` | 256 | Commands run back to back before other clients get a turn. |
| `ENCODE_CHUNK` | 512 | Reply elements encoded before other clients get a turn (see below). |
| `MAX_MULTI_COMMANDS` | 10,000 | Most commands one client's open `MULTI` block may queue. |
| `MAX_MULTI_BYTES` | 64 MiB | Most bytes of arguments (UTF-8) the block may hold, summed over its commands. |

Past either `MULTI` limit the queue is dropped and the block is poisoned, not ended: the command that crossed the limit, and every command after it, gets `-ERR MULTI queue limit reached; EXEC will abort the transaction` and is not queued, and `EXEC` replies `-EXECABORT Transaction discarded: the MULTI queue limit was exceeded` without running anything. `DISCARD`, or the `EXEC`, leaves the block and the next `MULTI` starts clean. Ending the block at the limit instead would run the rest of what the client meant to be atomic one command at a time. The limits are per connection.

Both timeouts send `EProtocol error: timed out waiting for the rest of a command` and close the connection. They only apply while a command is half-sent: a connection with nothing pending can idle for as long as it likes, so `SUBSCRIBE` and blocking reads are not affected.

The write deadline covers every reply a session sends to its own client (pub/sub pushes have their own cap, below, and the one-line `max number of clients` refusal is written before a session exists). When a reply does not fit in the socket buffers, the server waits for the client to read; if that wait passes `WRITE_DEADLINE` plus the time `WRITE_MIN_RATE` would need for the bytes still queued for that client, the socket is aborted (nothing more is sent, not even an error line), and the session ends. Commands the client had already pipelined behind that reply are not run. A client that reads promptly, or pauses for less than the deadline, is not affected, and a connection with nothing to send is never timed. Other clients keep being served while one is stuck.

The master's broadcast to followers uses the same deadline. A write command's payload is queued for every follower first, then all of them are waited for together, so a follower that stops reading costs the command that wrote to it one deadline (not one per follower), and then loses its place in the live stream. That connection is closed; a follower that comes back has to `SYNC` again. Until the deadline passes, the connection that ran the write cannot run its next command, and a stuck follower holds each concurrent write up in the same way.

A follower reads its leader's stream under the same rules (`LeaderStream` in `server.py`): the parser's size limits, `STALL_TIMEOUT`, and `FRAME_DEADLINE` + `FRAME_MIN_RATE` for a command that is only partly received. The leader also gets `FRAME_DEADLINE` to begin sending the baseline snapshot. A leader that is merely quiet between commands is left alone. A follower stops following, and closes the connection, when the leader:

- sends bytes that are not valid KESP (the stream cannot be resynchronised), or stalls or trickles a command past the limits above, or closes in the middle of one;
- sends a baseline that is not a single JSON object (the store is left as it was).

A transaction (a `MULTI`/`EXEC` block that wrote at least two commands) reaches the follower as a `TXBATCH <n>` header followed by its `n` commands. The follower reads all of them before it applies any, then applies them under one hold of the engine lock, so no reader sees half of it. Each command is held to the usual limits, and the whole transaction to `MAX_COMMAND_BYTES`; a command that sits idle for `STALL_TIMEOUT` inside a transaction counts as a stall. A follower also stops following, and applies none of it, when the leader sends a header that is not a number from 2 to `MAX_ARRAY_LENGTH`, nests a transaction inside one, or closes in the middle of one. `TXBATCH` is internal: a client that sends it gets `unknown command`.

It stays a read-only replica when that happens: a follower never promotes itself because its leader misbehaved. A command that fails to apply is logged and skipped rather than retried, since retrying it could never succeed and everything behind it would wait.

A follower that joins gets every write exactly once: in its baseline, or down the live stream, never both and never neither. The master copies its state under the engine lock (a detached copy, encoded after the lock is released) and registers the follower as joining in the same step, and every write (a plain command, a whole `EXEC` block, or one pass of an `XREADGROUP`) is applied and put in the followers' buffers behind a `SyncBarrier`, so a `SYNC` cannot fall between the two halves of a write. Writes do not wait for each other; they wait only for a `SYNC` that is in its freeze, which is the writes already in flight finishing and the copy of the state. The writes made after that, while the baseline is built and sent, are queued for the joining follower in the order they were applied (up to `--max-sync-backlog`, default 64 MiB) and sent to it right after the baseline. A blocked `XREADGROUP` holds the barrier for one pass at a time, never while it waits, and its group changes (a new consumer, say) reach followers as each pass makes them, not when the read ends. Followers also hear writes in the order the master applied them: a write is handed to the event loop for buffering from inside a write-order lock, taken before the engine lock, so a worker thread that is slow to report back cannot let a later write overtake it. Building and sending the baseline happen after the freeze and hold nothing up. A follower that cannot take its baseline within the write deadline is dropped at once, and so is one whose queue passes `--max-sync-backlog` while its baseline is built: its connection is closed and it can `SYNC` again.

A big reply is encoded in slices of `ENCODE_CHUNK` elements, with the event loop running in between. Encoding is pure Python and costs about a second per million elements; done in one go it stopped every client for that long (an `LRANGE` of a 1,000,000-item list held the loop for about 0.85 s, and now for under 50 ms, in the same total time). Nothing is written until the whole reply is encoded, and then every part is written in one call, so a reply that cannot be encoded is still a single error line (never half a frame) and a pub/sub push cannot land in the middle of one. A reply of `ENCODE_CHUNK` elements or fewer is encoded in one piece, as before. Only a flat top-level array or dict is sliced; a reply that is one huge nested value is still encoded in one go. The reply budgets are the ones the client's decoder enforces (1,048,576 elements in an array, 4,194,304 in all, 1 GiB of strings); a reply over the element limits is refused before anything is encoded.

Replies are encoded after the engine lock is released, with other commands running meanwhile, so a reply must never contain a list, set, dict or deque that the store still owns. `tests/test_reply_snapshots.py` checks every command, and fails when a new command has not been classified.

The server also parses large values once rather than after every 64 KiB chunk: when a string is on its way, it keeps reading until the bytes have arrived. A 32 MiB `SET` took about 2.6 s of server time when every chunk re-parsed the buffer, and about 0.2 s now.

## Pub/sub (`CommandHandler.MAX_SUBSCRIBER_BUFFER`)

A subscriber that stops reading may leave up to 32 MiB queued. Past that it is disconnected and unsubscribed, instead of the server holding every message for it.

## The client (`network.py`, `KESPDecoder`)

| Limit | Default |
|---|---|
| `MAX_REPLY_BYTES` buffered for one reply | 1 GiB (the connection is dropped past it) |
| numeric header lines | 32 bytes |
| status / error lines | 64 KiB, counting the sigil but not the `\n` |
| nesting depth | 32 |
| values in one reply (`MAX_REPLY_ELEMENTS`) | 4,194,304, containers included |
| string and text-line bytes in one reply (`MAX_REPLY_PAYLOAD`) | 1 GiB, added up |

The last two are budgets for the whole reply, so many small values cannot add up to an unbounded amount of work or memory. An array that declares more elements than remain in the budget, or a string longer than the payload that remains, is refused on its header, before the bytes arrive. `KESPEncoder` applies the same two budgets, so a reply that would go over leaves the server as one `E` line instead.

While waiting for a large reply, `read_reply` does not decode again until the bytes the decoder asked for have arrived.

## How many keys the store keeps (`KedisStore`, `lru_maxsize`)

The server keeps at most **1,024 keys**. That is the default of `lru_maxsize`; the server has no flag for it (the interactive local mode uses 1,024 too), so it can be changed only by building the store yourself. A write that adds a 1,025th key deletes the least recently used key and writes the deletion to the AOF as a `DEL`. A read counts as a use. The store cannot be told to keep more keys or to refuse the write instead.

Loading data never evicts. A snapshot load, a full sync on a follower or an AOF replay keeps every key it is given, even above the cap (a snapshot written by a store with a larger cap, for example). The next write that adds or changes a value then deletes the least recently used keys, all at once, until 1,024 remain, and logs a `DEL` for each. Reads are not saved to disk, so after a load "least recently used" goes by the order the keys were loaded.

Only a leader evicts. It sends its followers a `DEL` for each key it removes, straight after the write that caused it, and a follower does not evict on its own, because it is not sent reads and would choose differently. A follower promoted with `REPLICAOF NO ONE` evicts again. Upgrade order does not matter, but both ends need 0.4.1: a 0.4.1 follower of an older leader evicts for itself, as before, and an older follower of a 0.4.1 leader still evicts for itself as well, so their data can differ.

## Not covered yet

- **Whole-store commands hold the engine lock.** `SAVE` and `COMPACT` dump the whole store while holding it, so every other command waits: about 1 s for 3 million items.
- **A `SYNC` holds up every write only while it copies the state.** The copy is taken under the engine lock, after the writes already in flight finish; the baseline is then encoded and sent without the lock and without the barrier, so reads and writes go on. The freeze lasts as long as the copy: about 66 ms for 1 million plain keys, and about 25 ms for a list of 3 million elements, on one test machine (one core, Python 3.12, short strings). The writes made meanwhile are queued for the joining follower, so the master's memory grows by up to `--max-sync-backlog` per joining follower (and by one copy of the state each, until it is encoded); a follower that falls further behind than that is dropped and must `SYNC` again. A write's reply does not mean a still-joining follower has it: only the followers already live are waited for. Several followers can join at once. The baseline is written in slices of about 256 KB (and at most 8,192 elements) and the cyclic garbage collector is switched off meanwhile, so the event loop keeps running. Building the baseline took about 0.5 s for a list of 3 million elements (an 84 MB baseline), 0.3 s to 0.35 s for a set or a sorted set of 1 million, and 0.6 s for a stream of 500,000 entries. The extra memory while it builds is about 1.2 times the size of the baseline, plus the copy of the state, which exists until it is encoded. Compared with 0.3.3, which encoded the whole state in one call under the engine lock, building a baseline takes longer for a hash or a sorted set (about 25% for a sorted set of 1 million members and 30% to 50% for a hash of 1 million fields, on one test machine) and less for a set, a list or a keyspace of plain keys; the lock is held only for the copy. Your numbers will differ; the cost grows with the size of the data. A single value is never split, so one 100 MB string is still encoded in one call. A huge baseline or a huge write is still sent as one frame; splitting those is planned for 0.4.0.
- **Replication broadcast encoding.** A write command forwarded to followers is encoded on the event loop in one go: about 0.55 s for a command with 1,000,000 arguments, once per write while a follower is attached. A `MULTI`/`EXEC` block is encoded the same way, once per `EXEC`, and its size is bounded by `MAX_MULTI_COMMANDS` and `MAX_MULTI_BYTES`.
- **One huge nested reply** is encoded in one go (see `ENCODE_CHUNK`), and its memory is about the size of the reply.
- **`KEYS`** is not a problem at the default size: the store keeps at most 1,024 keys (LRU), and `KEYS` over that takes about 13 ms. That cap is a constructor argument, not a runtime setting.
