"""BITPOS, BITFIELD and the bit offset limit. Expected values come from Redis 7.0."""

import pytest

from kedis_python.commands import CommandHandler
from kedis_python.store import KedisStore
from kedis_python.textcodec import to_text


@pytest.fixture
def handler(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return CommandHandler(KedisStore(appendfsync="no"))


def run(handler, line):
    return handler.execute(line.split(), None)


@pytest.mark.parametrize(
    "raw, args, expected",
    [
        (b"\xff\xf0\x00", "0", 12),
        (b"\x00\xff\xf0", "1", 8),
        (b"\x00\xff\xf0", "1 2", 16),
        (b"\x00\xff\xf0", "1 2 -1 BYTE", 16),
        (b"\x00\xff\xf0", "1 7 15 BIT", 8),
        (b"\x00\xff\xf0", "0 9 12 BIT", -1),
        (b"\xff\xff", "0", 16),
        (b"\xff\xff", "0 0", 16),
        (b"\xff\xff", "0 0 -1", -1),
        (b"\x00", "1", -1),
        (b"", "0", -1),
    ],
)
def test_bitpos(handler, raw, args, expected):
    handler.store.set("k", to_text(raw))
    assert run(handler, f"BITPOS k {args}") == expected


def test_bitpos_missing_key_and_errors(handler):
    assert run(handler, "BITPOS none 1") == -1
    assert run(handler, "BITPOS none 0") == 0
    assert run(handler, "BITPOS none 2") == "-ERR The bit argument must be 1 or 0."
    run(handler, "SET k a")
    assert run(handler, "BITPOS k 1 0 1 NOPE") == "-ERR syntax error"
    run(handler, "RPUSH l a")
    assert run(handler, "BITPOS l 1").startswith("-WRONGTYPE") or "WRONGTYPE" in run(handler, "BITPOS l 1")


def test_bitfield_get_set_incrby(handler):
    assert run(handler, "BITFIELD k SET u8 0 200 GET u8 0 INCRBY u8 0 100") == [0, 200, 44]
    assert run(handler, "BITFIELD k OVERFLOW SAT INCRBY u8 0 999") == [255]
    assert run(handler, "BITFIELD k OVERFLOW FAIL INCRBY u8 0 1") == [None]
    assert run(handler, "BITFIELD k SET i8 #1 -1 GET i8 #1 GET u8 #1") == [0, -1, 255]
    assert run(handler, "BITFIELD k GET u8 800") == [0]


def test_bitfield_read_only_does_not_create_the_key(handler):
    assert run(handler, "BITFIELD none GET u8 0") == [0]
    assert run(handler, "BITFIELD none") == []
    assert run(handler, "EXISTS none") == 0


def test_bitfield_runs_nothing_when_any_operation_is_bad(handler):
    for bad in ("SET u64 0 1", "SET u8 -1 1", "SET u8 0 x", "OVERFLOW NO", "GET u8"):
        assert run(handler, f"BITFIELD k SET u8 0 1 {bad}").startswith("-ERR")
    assert run(handler, "EXISTS k") == 0


def test_signed_set_far_below_the_range_saturates_to_the_minimum(handler):
    # Redis 7.0 answers 127 here: its overflow check itself overflows.
    low = -(2**63)
    assert run(handler, f"BITFIELD k OVERFLOW SAT SET i8 0 {low} GET i8 0") == [0, -128]


def test_bit_offset_limit(handler):
    error = "-ERR bit offset is not an integer or out of range"
    assert run(handler, f"SETBIT k {2**32} 1") == error
    assert run(handler, f"GETBIT k {2**32}") == error
    assert run(handler, f"BITFIELD k SET u8 {2**32} 1") == error
    assert run(handler, f"GETBIT k {2**32 - 1}") == 0
    assert run(handler, "EXISTS k") == 0


@pytest.mark.parametrize("compact", [False, True])
def test_bitfield_survives_a_restart(handler, compact):
    run(handler, "BITFIELD k SET u8 0 250 INCRBY u8 0 10 OVERFLOW SAT INCRBY i8 #1 500")
    run(handler, "BITFIELD k INCRBY u8 0 1")
    run(handler, "BITFIELD grown OVERFLOW FAIL SET u8 8 999")  # pads, sets nothing
    before = {k: handler.store.get(k) for k in ("k", "grown")}
    if compact:
        handler.store.compact_aof()
    handler.store.aof_file.flush()
    again = KedisStore(appendfsync="no")
    assert {k: again.get(k) for k in before} == before


def test_followers_refuse_bitfield_but_not_bitpos(handler):
    assert "BITFIELD" in handler.WRITE_COMMANDS
    assert "BITPOS" not in handler.WRITE_COMMANDS
