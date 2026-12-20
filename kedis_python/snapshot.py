"""Encodes a snapshot state (see KedisStore.get_snapshot_state) as JSON in pieces.

``b"".join(encode_state(state))`` is byte for byte what
``json.dumps(state).encode("utf-8")`` returns. The difference is how it gets there.
One ``json.dumps`` call over a big container runs in C and never lets go of the
GIL, so the event loop is frozen for the whole call, and the finished text exists
as a ``str`` and then again as ``bytes``. Here a container is written a slice at a
time: each ``json.dumps`` call covers at most ``CHUNK_ITEMS`` elements and aims at
``TARGET_CHARS`` of output (a few milliseconds of work), sized from what the
previous call produced, so a list of 100 KB strings gets short slices and a list of
small integers long ones. The pieces are encoded as they are made, and the only
full-size copy is the list of pieces itself. One element is never split: a single
100 MB string is still one call.

Only the shapes ``get_snapshot_state`` produces are split up: the data map, the
expiry map, hashes, and the lists and dicts inside a typed value (list, set,
sorted set, stream). Anything else, or a value that is not the shape its handler
expects (a hash can have fields called "__type__" and "data"), is encoded in one
call, so the text is always what json.dumps would write, and a new value type is
still correct, just not chunked, until it is added here.
"""

import contextlib
import gc
import json
import threading
from itertools import islice

CHUNK_ITEMS = 8192  # most elements one json.dumps call covers
TARGET_CHARS = 1 << 18  # the output one call aims at
_FLUSH_CHARS = 1 << 16  # small pieces are joined into one of about this size


class _Out:
    """Collects text and hands back encoded pieces."""

    __slots__ = ("parts", "_text", "_size")

    def __init__(self):
        self.parts = []
        self._text = []
        self._size = 0

    def add(self, text: str) -> None:
        self._text.append(text)
        self._size += len(text)
        if self._size >= _FLUSH_CHARS:
            self.flush()

    def flush(self) -> None:
        if self._text:
            self.parts.append("".join(self._text).encode("utf-8"))
            self._text = []
            self._size = 0


def _whole(out: _Out, value) -> None:
    out.add(json.dumps(value))


def _pieces(out: _Out, total: int, take) -> None:
    """Writes `total` elements as slices. `take(start, count)` encodes up to `count`
    elements from `start` and returns (their text without the outer brackets, how
    many it covered). The next slice is sized from the last one's output: aimed at
    TARGET_CHARS, at most CHUNK_ITEMS. A container whose elements suddenly get much
    bigger part way through still gets one oversized slice before it adapts."""
    done = 0
    count = 1
    while done < total:
        text, taken = take(done, min(count, total - done))
        if done:
            out.add(", ")
        out.add(text)
        done += taken
        count = max(1, min(CHUNK_ITEMS, taken * TARGET_CHARS // max(len(text), 1)))


def _flat_list(out: _Out, items) -> None:
    """A list of small elements, written a slice at a time."""
    if type(items) is not list:  # not the shape this handler is for: one plain call
        return _whole(out, items)
    if not items:
        out.add("[]")
        return

    def take(start, count):
        part = items[start : start + count]
        return json.dumps(part)[1:-1], len(part)

    out.add("[")
    _pieces(out, len(items), take)
    out.add("]")


def _flat_dict(out: _Out, mapping) -> None:
    """A dict of small values, written a slice at a time."""
    if type(mapping) is not dict:
        return _whole(out, mapping)
    if not mapping:
        out.add("{}")
        return
    pairs = iter(mapping.items())

    def take(_start, count):
        group = dict(islice(pairs, count))
        return json.dumps(group)[1:-1], len(group)

    out.add("{")
    _pieces(out, len(mapping), take)
    out.add("}")


def _object(out: _Out, mapping, handlers) -> None:
    """A dict with a few known string keys; `handlers` says how to write the
    value of a key (the default is one json.dumps call). Key order is kept."""
    out.add("{")
    first = True
    for key, value in mapping.items():
        if not first:
            out.add(", ")
        first = False
        out.add(json.dumps(key) + ": ")
        handlers.get(key, _whole)(out, value)
    out.add("}")


def _groups(out: _Out, groups) -> None:
    """A stream's consumer groups: few, but each can hold a long PEL."""
    if type(groups) is not list:
        return _whole(out, groups)
    out.add("[")
    for index, group in enumerate(groups):
        if index:
            out.add(", ")
        if type(group) is dict:
            _object(out, group, {"consumers": _flat_list, "pel": _flat_list})
        else:
            _whole(out, group)
    out.add("]")


def _stream(out: _Out, state) -> None:
    if type(state) is not dict:
        return _whole(out, state)
    _object(out, state, {"entries": _flat_list, "groups": _groups})


_TYPED_DATA = {
    "hash": _flat_dict,
    "skiplist": _flat_dict,
    "set": _flat_list,
    "deque": _flat_list,
    "stream": _stream,
}


def _typed(out: _Out, value) -> None:
    """A value wrapped as {"__type__": kind, "data": ...} by get_snapshot_state."""
    handler = _TYPED_DATA.get(value.get("__type__"))
    _object(out, value, {"data": handler} if handler else {})


def _data_map(out: _Out, data) -> None:
    """The whole keyspace. Typed values (list, set, sorted set, stream, HyperLogLog)
    and hashes (plain dicts) are written one by one, each cut into slices; runs of
    plain values (strings) in bulk, so a store with very many small keys does not
    pay a Python call per key. A hash that has a field called "__type__" is
    written like a typed value; every handler falls back to one plain call for a
    value that is not the shape it expects, so the text is the same either way."""
    out.add("{")
    run = {}
    run_chars = 0
    wrote = False

    def flush_run():
        nonlocal wrote, run_chars
        run_chars = 0
        if run:
            if wrote:
                out.add(", ")
            out.add(json.dumps(run)[1:-1])
            run.clear()
            wrote = True

    for key, value in data.items():
        if type(value) is dict:
            flush_run()
            if wrote:
                out.add(", ")
            out.add(json.dumps(key) + ": ")
            if "__type__" in value:
                _typed(out, value)
            else:
                _flat_dict(out, value)  # a hash
            wrote = True
        else:
            run[key] = value
            run_chars += len(value) if type(value) is str else 16
            if len(run) >= CHUNK_ITEMS or run_chars >= TARGET_CHARS:
                flush_run()
    flush_run()
    out.add("}")


def encode_state(state) -> list:
    """The snapshot state as a list of byte pieces whose concatenation is
    ``json.dumps(state).encode("utf-8")``."""
    out = _Out()
    _object(out, state, {"data": _data_map, "expires": _flat_dict})
    out.flush()
    return out.parts


_gc_lock = threading.Lock()
_gc_depth = 0
_gc_was_enabled = False


@contextlib.contextmanager
def paused_gc():
    """Switches the cyclic garbage collector off for the block, and back on after
    only if it was on. Building a snapshot allocates one small list per stream
    entry; the collector re-scanning the whole heap meanwhile took about 1 s of
    the 1.1 s that 500,000 entries needed. Blocks may overlap (a snapshot is now
    encoded after the engine lock is released): the collector comes back when the
    last one ends, and only if it was on before the first one began."""
    global _gc_depth, _gc_was_enabled
    with _gc_lock:
        if _gc_depth == 0:
            _gc_was_enabled = gc.isenabled()
            gc.disable()
        _gc_depth += 1
    try:
        yield
    finally:
        with _gc_lock:
            _gc_depth -= 1
            if _gc_depth == 0 and _gc_was_enabled:
                gc.enable()
