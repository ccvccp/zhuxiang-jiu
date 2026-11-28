"""代码 29-1 预算熔断: 80% 告警 / 100% 熔断 / 墙钟兜底 / 账本交叉校验。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hive.budget_fuse import Action, FuseState, add_usage, check, decide, fuse_key, read_state, reconcile

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
BUDGET = {"token": 1000, "round": 4, "ms": 60_000}


class FakeRedis:
    """只实现本模块用到的最小面: eval(固定 Lua) + hgetall。"""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, int]] = {}
        self.ttl: dict[str, int] = {}

    def eval(self, script: str, numkeys: int, key: str, token: int, rounds: int, ms: int, ttl: int):
        bucket = self.data.setdefault(key, {})
        bucket["token"] = bucket.get("token", 0) + int(token)
        bucket["round"] = bucket.get("round", 0) + int(rounds)
        bucket["ms"] = bucket.get("ms", 0) + int(ms)
        self.ttl[key] = int(ttl)
        return [bucket["token"], bucket["round"], bucket["ms"]]

    def hgetall(self, key: str) -> dict[str, int]:
        return dict(self.data.get(key, {}))


def _state(**kw) -> FuseState:
    base = {
        "key": "k",
        "token_used": 0,
        "token_budget": 100,
        "round_used": 0,
        "round_budget": 4,
        "ms_used": 0,
        "ms_budget": 60_000,
    }
    base.update(kw)
    return FuseState(**base)


def test_continue_below_warn():
    assert decide(_state(token_used=79)) == Action.CONTINUE


def test_warn_at_80_percent():
    assert decide(_state(token_used=80)) == Action.WARN


def test_fuse_at_100_percent():
    assert decide(_state(token_used=100)) == Action.FUSE


def test_fuse_when_round_exhausted():
    assert decide(_state(token_used=1, round_used=4)) == Action.FUSE


def test_zero_budget_does_not_fuse():
    assert decide(_state(token_budget=0, round_budget=0, ms_budget=0)) == Action.CONTINUE


def test_add_usage_accumulates():
    redis_client = FakeRedis()
    assert add_usage(redis_client, "t1", token=300, rounds=1, ms=500) == (300, 1, 500)
    assert add_usage(redis_client, "t1", token=200, rounds=1, ms=100) == (500, 2, 600)
    assert redis_client.ttl[fuse_key("t1")] > 0


def test_read_state_merges_budget():
    redis_client = FakeRedis()
    add_usage(redis_client, "t1", token=900)
    state = read_state(redis_client, "t1", budget=BUDGET)
    assert state.token_used == 900
    assert state.token_budget == 1000
    assert decide(state) == Action.WARN


def test_check_fuses_on_wall_clock():
    redis_client = FakeRedis()
    action, _ = check(
        redis_client,
        "t1",
        budget=BUDGET,
        started_at=NOW - timedelta(minutes=5),
        now=NOW,
    )
    assert action == Action.FUSE


def test_check_continues_when_fresh():
    redis_client = FakeRedis()
    action, state = check(redis_client, "t1", budget=BUDGET, started_at=NOW, now=NOW)
    assert action == Action.CONTINUE
    assert state.token_used == 0


def test_reconcile_match():
    redis_client = FakeRedis()
    add_usage(redis_client, "t1", token=400)
    got = reconcile(redis_client, "t1", budget=BUDGET, ledger_token=400)
    assert got["match"] is True
    assert got["delta"] == 0
    assert got["action"] == Action.CONTINUE


def test_reconcile_mismatch_fails_closed():
    redis_client = FakeRedis()
    add_usage(redis_client, "t1", token=400)
    got = reconcile(redis_client, "t1", budget=BUDGET, ledger_token=520)
    assert got["match"] is False
    assert got["delta"] == 120
    assert got["action"] == Action.FUSE
