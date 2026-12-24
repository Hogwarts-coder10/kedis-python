"""XINFO STREAM (summary form only)."""

import pytest

from test_stream_server import serve
from test_stream_groups_server import srv  # noqa: F401 (fixture)
from test_xclaim import make, run  # noqa: F401 (fixture)


def info(h):
    reply = run(h, "XINFO STREAM s")
    return dict(zip(reply[::2], reply[1::2]))


@pytest.fixture
def h(make):
    handler = make()
    for i in (1, 2, 3):
        run(handler, f"XADD s {i}-0 n {i}")
    return handler


def test_fields_in_order(h):
    run(h, "XGROUP CREATE s g 0")
    assert run(h, "xinfo stream s") == [
        "length", 3,
        "last-generated-id", "3-0",
        "entries-added", 3,
        "recorded-first-entry-id", "1-0",
        "groups", 1,
        "first-entry", ["1-0", ["n", "1"]],
        "last-entry", ["3-0", ["n", "3"]],
    ]  # fmt: skip


def test_deleting_the_ends(h):
    run(h, "XDEL s 1-0 3-0")
    got = info(h)
    assert (got["length"], got["entries-added"], got["last-generated-id"]) == (1, 3, "3-0")
    assert got["first-entry"] == got["last-entry"] == ["2-0", ["n", "2"]]
    assert got["recorded-first-entry-id"] == "2-0"


def test_empty_stream(h):
    run(h, "XDEL s 1-0 2-0 3-0")
    got = info(h)
    assert (got["length"], got["first-entry"], got["last-entry"]) == (0, None, None)
    assert got["recorded-first-entry-id"] == "0-0"
    assert got["last-generated-id"] == "3-0"


def test_same_after_replay_and_compaction(h, make):
    run(h, "XDEL s 3-0")
    run(h, "XGROUP CREATE s g 0")
    expected = info(h)
    assert info(make()) == expected
    assert h.store.compact_aof()
    assert info(make()) == expected


@pytest.mark.parametrize(
    "line, message",
    [
        ("XINFO STREAM missing", "no such key"),
        ("XINFO STREAM", "wrong number of arguments"),
        ("XINFO STREAM s extra", "wrong number of arguments"),
        ("XINFO STREAM s FULL", "FULL is not supported"),
        ("XINFO STREAM s full COUNT 1", "FULL is not supported"),
    ],
)
def test_errors(h, line, message):
    assert message in str(run(h, line))


def test_wrong_type(h):
    run(h, "SET k v")
    assert "WRONGTYPE" in str(run(h, "XINFO STREAM k"))


def test_over_the_wire_and_on_a_replica(srv):  # noqa: F811
    async def scenario(connect, errors):
        c = await connect()
        await c.call("XADD", "s", "1-0", "k", "v")
        srv.server_role = "replica"
        try:
            reply = await c.call("XINFO", "STREAM", "s")
        finally:
            srv.server_role = "master"
        assert reply[1] == 1 and reply[-1] == ["1-0", ["k", "v"]]

    assert serve(srv, scenario) == []
