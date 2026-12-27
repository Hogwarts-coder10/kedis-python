"""ZREM, ZSCORE, ZRANK, ZCARD, ZREVRANGE, ZRANGEBYSCORE, ZINCRBY, and exact scores."""

import asyncio
import random

import pytest

from kedis_python.skiplist import format_score
from kedis_python.ui import UI
from test_hash_commands import make, run  # noqa: F401 (fixture)
from test_stream_groups_server import FakeFollower, srv  # noqa: F401 (fixture)
from test_stream_server import serve


@pytest.fixture
def h(make):  # noqa: F811
    handler = make()
    run(handler, "ZADD z 1 a 2 b 2 c 3 d")
    return handler


@pytest.mark.parametrize(
    "line, expected",
    [
        ("ZCARD z", 4),
        ("ZCARD no", 0),
        ("ZSCORE z b", "2"),
        ("ZSCORE z no", None),
        ("ZSCORE no a", None),
        ("ZRANK z a", 0),
        ("ZRANK z d", 3),
        ("ZRANK z no", None),
        ("ZREVRANGE z 0 -1", ["d", "c", "b", "a"]),
        ("ZREVRANGE z 0 1 withscores", ["d", "3", "c", "2"]),
        ("ZREVRANGE z -2 -1", ["b", "a"]),
        ("ZREVRANGE z 0 -100", []),
        ("ZREVRANGE z -100 0", ["d"]),
        ("ZREVRANGE z 4 9", []),
        ("ZREVRANGE no 0 -1", []),
        ("ZRANGEBYSCORE z 2 3", ["b", "c", "d"]),
        ("ZRANGEBYSCORE z (1 (3", ["b", "c"]),
        ("ZRANGEBYSCORE z -inf +inf WITHSCORES LIMIT 1 2", ["b", "2", "c", "2"]),
        ("ZRANGEBYSCORE z -inf +inf LIMIT 2 -1", ["c", "d"]),
        ("ZRANGEBYSCORE z -inf +inf LIMIT -1 2", []),
        ("ZRANGEBYSCORE z 3 1", []),
        ("ZRANGEBYSCORE no 0 1", []),
    ],
)
def test_reads(h, line, expected):
    assert run(h, line) == expected


def test_rank_and_score_ranges_match_a_sorted_list(make):  # noqa: F811
    h = make()
    random.seed(7)
    model = {f"m{i}": random.randrange(50) for i in range(600)}
    for member, score in model.items():
        h.store.zadd("big", score, member)
    for member in random.sample(sorted(model), 200):
        del model[member]
        assert run(h, f"ZREM big {member}") == 1
    ordered = sorted(model, key=lambda m: (model[m], m))
    assert [run(h, f"ZRANK big {m}") for m in ordered] == list(range(400))
    for low, high in ((0, 49), (10, 10), (20, 35)):
        expected = [m for m in ordered if low <= model[m] <= high]
        assert run(h, f"ZRANGEBYSCORE big {low} {high}") == expected


def test_zrem_and_emptying(h):
    run(h, "EXPIRE z 100")
    assert run(h, "ZREM z a a nope") == 1
    assert run(h, "ZREM z b c d") == 3
    assert "z" not in h.store._data and "z" not in h.store._expires
    assert run(h, "ZREM z a") == 0


def test_zincrby(h):
    assert run(h, "ZINCRBY z 2.5 a") == "3.5"
    assert run(h, "ZINCRBY z -1 new") == "-1"
    assert run(h, "ZINCRBY fresh 1 m") == "1"
    assert run(h, "ZRANK z a") == 4
    run(h, "ZADD z inf top")
    assert "NaN" in run(h, "ZINCRBY z -inf top")
    assert run(h, "ZSCORE z top") == "inf"


SCORES = [1798284239.0, 0.123456789, 1234567.0, 1e300, -1e-300, float("inf"),
          float("-inf"), 2.0**53 + 2, 0.1 + 0.2, -0.0]  # fmt: skip


@pytest.mark.parametrize("score", SCORES)
def test_score_text_reads_back_exactly(score):
    assert float(format_score(score)) == score


def test_exact_scores_survive_compaction_and_replay(make):  # noqa: F811
    h = make()
    for i, score in enumerate(SCORES):
        h.store.zadd("z", score, f"m{i}")
    run(h, "ZINCRBY z 0.000001 m0")
    run(h, "ZREM z m1")
    expected = dict(h.store._data["z"].member_map)
    again = make()
    assert again.store._data["z"].member_map == expected
    assert again.store.compact_aof()
    assert make().store._data["z"].member_map == expected


@pytest.mark.parametrize(
    "line",
    ["ZREM s a", "ZSCORE s a", "ZRANK s a", "ZCARD s", "ZREVRANGE s 0 1",
     "ZRANGEBYSCORE s 0 1", "ZINCRBY s 1 a"],  # fmt: skip
)
def test_wrong_type(h, line):
    run(h, "SET s v")
    assert "WRONGTYPE" in run(h, line)


@pytest.mark.parametrize(
    "line, message",
    [
        ("ZREM z", "wrong number"),
        ("ZSCORE z", "wrong number"),
        ("ZREVRANGE z 0 1 nope", "syntax error"),
        ("ZREVRANGE z x 1", "not an integer"),
        ("ZRANGEBYSCORE z x 1", "min or max"),
        ("ZRANGEBYSCORE z 1 nan", "min or max"),
        ("ZRANGEBYSCORE z 1 2 LIMIT 1", "syntax error"),
        ("ZRANGEBYSCORE z 1 2 LIMIT a 1", "not an integer"),
        ("ZINCRBY z nan a", "not a valid float"),
        ("ZINCRBY z x new", "not a valid float"),
    ],
)
def test_bad_arguments(h, line, message):
    assert message in run(h, line)
    assert run(h, "ZCARD z") == 4


def test_followers_and_replicas(srv):  # noqa: F811
    async def scenario(connect, errors):
        c = await connect()
        follower = FakeFollower()
        srv.connected_replicas.append(follower)
        try:
            assert await c.call("ZINCRBY", "rz", "5", "m") == "5"
            assert await c.call("ZREM", "rz", "m") == 1
            await asyncio.sleep(0.1)
        finally:
            srv.connected_replicas.remove(follower)
        assert follower.commands() == [["ZINCRBY", "rz", "5", "m"], ["ZREM", "rz", "m"]]
        srv.server_role = "replica"
        try:
            for command in (("ZREM", "rz", "m"), ("ZINCRBY", "rz", "1", "m")):
                assert "EREADONLY" in await c.call(*command)
        finally:
            srv.server_role = "master"

    assert serve(srv, scenario) == []


@pytest.mark.parametrize(
    "command",
    ["HMGET", "HKEYS", "HVALS", "LRANGE", "SMEMBERS", "SINTER", "SUNION", "SDIFF",
     "KEYS", "ZRANGE", "ZREVRANGE", "ZRANGEBYSCORE", "HGETALL"],  # fmt: skip
)
def test_the_cli_can_draw_every_table_command(command):
    row = "1) a | string | -1 | 1" if command == "KEYS" else '1) "a"\n2) "1"'
    UI.render_table(command, row, f"{command} k 0 1 WITHSCORES")
