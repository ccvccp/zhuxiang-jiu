"""W1 · 代码 29-1 预算熔断(budget_fuse)。

- 计数走 Redis Hash(HINCRBY), 用一段 Lua 保证"三计数 + 续期"原子完成;
- 80% 发 WARN, 100% 直接 FUSE, 不靠事后对账;
- 墙钟兜底: 即使 token 没花完, 超 minutes 也熔断;
- reconcile 用账本(llm_call 汇总)交叉校验 Redis 计数, 不一致即 fail-closed。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

KEY_PREFIX = "hive:fuse:"
WARN_RATIO = 0.80
FUSE_RATIO = 1.00
DEFAULT_TTL = 86_400

# KEYS[1]=hash key; ARGV[1..3]=token/round/ms 增量; ARGV[4]=ttl 秒
LUA_ADD = """
local t = redis.call('HINCRBY', KEYS[1], 'token', ARGV[1])
local r = redis.call('HINCRBY', KEYS[1], 'round', ARGV[2])
local m = redis.call('HINCRBY', KEYS[1], 'ms', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[4])
return {t, r, m}
"""


class Action(StrEnum):
    CONTINUE = "continue"
    WARN = "warn"
    FUSE = "fuse"


@dataclass(frozen=True)
class FuseState:
    key: str
    token_used: int = 0
    token_budget: int = 0
    round_used: int = 0
    round_budget: int = 0
    ms_used: int = 0
    ms_budget: int = 0

    def ratios(self) -> dict[str, float]:
        def ratio(used: int, budget: int) -> float:
            return (used / budget) if budget > 0 else 0.0

        return {
            "token": ratio(self.token_used, self.token_budget),
            "round": ratio(self.round_used, self.round_budget),
            "ms": ratio(self.ms_used, self.ms_budget),
        }


def fuse_key(task_id: str) -> str:
    return f"{KEY_PREFIX}{task_id}"


def decide(state: FuseState) -> Action:
    """任一口径到 100% 即熔断; 任一口径到 80% 即告警。"""
    ratios = state.ratios().values()
    if any(r >= FUSE_RATIO for r in ratios):
        return Action.FUSE
    if any(r >= WARN_RATIO for r in ratios):
        return Action.WARN
    return Action.CONTINUE


def _wall_clock_exceeded(started_at: datetime | None, ms_budget: int, now: datetime | None) -> bool:
    if started_at is None:
        return False
    ref = now or datetime.now(timezone.utc)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return (ref - started_at).total_seconds() * 1000 >= ms_budget


def add_usage(
    redis_client,
    task_id: str,
    *,
    token: int = 0,
    rounds: int = 0,
    ms: int = 0,
    ttl: int = DEFAULT_TTL,
) -> tuple[int, int, int]:
    """原子累加三项用量, 返回 (token_used, round_used, ms_used)。"""
    key = fuse_key(task_id)
    got = redis_client.eval(LUA_ADD, 1, key, int(token), int(rounds), int(ms), int(ttl))
    return int(got[0]), int(got[1]), int(got[2])


def read_state(redis_client, task_id: str, *, budget: dict[str, int]) -> FuseState:
    key = fuse_key(task_id)
    raw = redis_client.hgetall(key) or {}
    data = {
        (k.decode() if isinstance(k, bytes) else str(k)): int(v)
        for k, v in raw.items()
    }
    return FuseState(
        key=key,
        token_used=data.get("token", 0),
        token_budget=int(budget.get("token", 0)),
        round_used=data.get("round", 0),
        round_budget=int(budget.get("round", 0)),
        ms_used=data.get("ms", 0),
        ms_budget=int(budget.get("ms", 0)),
    )


def check(
    redis_client,
    task_id: str,
    *,
    budget: dict[str, int],
    started_at: datetime | None = None,
    now: datetime | None = None,
) -> tuple[Action, FuseState]:
    """调用前查一次: 先看计数, 再看墙钟(墙钟超时直接 FUSE)。"""
    state = read_state(redis_client, task_id, budget=budget)
    if _wall_clock_exceeded(started_at, state.ms_budget, now or datetime.now(timezone.utc)):
        return Action.FUSE, state
    return decide(state), state


def reconcile(redis_client, task_id: str, *, budget: dict[str, int], ledger_token: int) -> dict[str, object]:
    """Redis 计数与账本交叉校验; 不一致即建议熔断(不让少记的一方蒙混过关)。"""
    state = read_state(redis_client, task_id, budget=budget)
    delta = int(ledger_token) - state.token_used
    return {
        "match": delta == 0,
        "redis_token": state.token_used,
        "ledger_token": int(ledger_token),
        "delta": delta,
        "action": Action.CONTINUE if delta == 0 else Action.FUSE,
        "checked_at": time.time(),
    }
