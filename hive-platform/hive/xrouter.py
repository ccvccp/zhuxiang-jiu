"""W1 · 代码 29-3 路由(X-Router)。

先规则后分类器, 规则命中即定档; 分类器三档:
- p >= 0.75  => small(小模型够用)
- 0.50 <= p < 0.75 => large-uncertain(走大模型但打标, 进训练集最有价值)
- p < 0.50 或无分类器 => large(兜底宁可贵不可错)
档位切换样本落 router_dataset, 供后续蒸馏。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable

SMALL_PROB = 0.75
UNCERTAIN_PROB = 0.50
LONG_CONTEXT_TOKENS = 6000
SHORT_CONTEXT_TOKENS = 1500
SHORT_TASK_CHARS = 120


class Tier(StrEnum):
    SMALL = "small"
    LARGE_UNCERTAIN = "large-uncertain"
    LARGE = "large"


@dataclass(frozen=True)
class RouteInput:
    task: str
    context_tokens: int = 0
    has_code: bool = False
    needs_tools: bool = False


@dataclass(frozen=True)
class Route:
    tier: str
    reason: str
    confidence: float | None = None
    rule: str | None = None


@dataclass(frozen=True)
class Rule:
    name: str
    tier: str
    match: Callable[[RouteInput], bool] = field(compare=False)


RULES: tuple[Rule, ...] = (
    Rule("code_or_refactor", Tier.LARGE, lambda i: i.has_code),
    Rule("long_context", Tier.LARGE, lambda i: i.context_tokens > LONG_CONTEXT_TOKENS),
    Rule("tool_call", Tier.LARGE_UNCERTAIN, lambda i: i.needs_tools),
    Rule(
        "short_qa",
        Tier.SMALL,
        lambda i: i.context_tokens <= SHORT_CONTEXT_TOKENS
        and len(i.task) <= SHORT_TASK_CHARS
        and not i.has_code,
    ),
)


def decide(item: RouteInput, *, small_prob: float | None = None) -> Route:
    """规则优先(顺序即优先级), 未命中再问分类器。"""
    for rule in RULES:
        if rule.match(item):
            return Route(tier=rule.tier, reason=f"rule:{rule.name}", rule=rule.name)
    if small_prob is None:
        return Route(tier=Tier.LARGE, reason="no-classifier:fallback")
    if small_prob >= SMALL_PROB:
        return Route(tier=Tier.SMALL, reason="classifier:small", confidence=small_prob)
    if small_prob >= UNCERTAIN_PROB:
        return Route(tier=Tier.LARGE_UNCERTAIN, reason="classifier:uncertain", confidence=small_prob)
    return Route(tier=Tier.LARGE, reason="classifier:fallback", confidence=small_prob)


def record(conn: Any, item: RouteInput, route: Route, *, label: str | None = None) -> int:
    """落一条路由样本; 用 %s 占位符 + 参数绑定, 禁止拼 SQL。"""
    features = {
        "task_len": len(item.task),
        "context_tokens": item.context_tokens,
        "has_code": item.has_code,
        "needs_tools": item.needs_tools,
        "reason": route.reason,
    }
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO router_dataset (features, label, source) VALUES (%s, %s, %s)",
            (json.dumps(features, ensure_ascii=False), label or route.tier, "xrouter"),
        )
        return cur.rowcount
