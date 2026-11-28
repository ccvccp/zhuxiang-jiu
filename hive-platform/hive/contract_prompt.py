# -*- coding: utf-8 -*-
"""第 70 章: 意图 -> 契约的提示词装配(代码 70-1 落地)。

只做三件事: 加载提示词、算指纹(审计用)、按澄清轮次装配消息。
不做契约合法性判断 —— 唯一裁决仍是 validator.validate()。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Sequence

# prompts/ 与 hive/ 平级, prompts 不得挪进包内(否则打包会丢)
PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "contract_prompt.md"

# 证据类型(表 70-1 第 5 步 + 代码 70-1 规则 3)
EVIDENCE_TYPES: tuple[str, ...] = (
    "test_report",
    "diff",
    "scan",
    "trace",
    "metric",
    "human_note",
)

# 校验器只接受这两种; 代码 70-1 的 human 由 normalize_draft() 归一化
JUDGE_VALUES: tuple[str, ...] = ("deterministic", "review")

MAX_CLARIFY_ROUNDS = 3        # 表 70-2: 最多 3 轮
MAX_CLARIFY_QUESTIONS = 5     # 表 70-1 第 8 步: 歧义 <=5 条
MIN_USER_INTENT_CHARS = 4     # 太短的意图无法抽取(例如"搞一下")


def load_system_prompt(path: Path | None = None) -> str:
    """读取提示词原文; 缺失或空白一律报错, 不静默降级。"""
    target = path or PROMPT_PATH
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        raise FileNotFoundError(f"提示词文件缺失: {target.name}") from None
    if not text.strip():
        raise ValueError(f"提示词文件为空: {target.name}")
    return text


def prompt_fingerprint(text: str | None = None) -> str:
    """提示词指纹(sha256 前 16 位): 写进审计, 保证"跑的是哪版提示词"可追溯。"""
    body = text if text is not None else load_system_prompt()
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def build_messages(
    intent: str,
    *,
    tenant_rule: dict,
    round_no: int = 0,
    clarifications: Sequence[str] | None = None,
    context: str = "",
) -> list[dict[str, str]]:
    """装配 system + user 两条消息。

    租户配额必须存在: 代码 70-1 规则 7 要求"预算不超租户配额",
    配额缺失就无法约束模型, 按 fail-closed 直接报错而不是放行。
    """
    if not isinstance(intent, str) or len(intent.strip()) < MIN_USER_INTENT_CHARS:
        raise ValueError(f"意图描述至少 {MIN_USER_INTENT_CHARS} 个字符")
    if not (0 <= int(round_no) <= MAX_CLARIFY_ROUNDS):
        raise ValueError(f"澄清轮次须为 0..{MAX_CLARIFY_ROUNDS}")

    cap = int(tenant_rule.get("daily_tokens") or 0)
    if cap <= 0:
        raise ValueError("租户日配额缺失, 无法装配提示词")

    system = load_system_prompt()
    system += (
        "\n\n## 平台附加约束（运行时注入，优先于上文示例）\n"
        f"- 当前租户：{tenant_rule.get('tenant')}\n"
        f"- 租户日配额：{cap} token；`budget.token` 不得超过该值\n"
        f"- 澄清轮次：第 {round_no} 轮 / 最多 {MAX_CLARIFY_ROUNDS} 轮\n"
        "- `tenant` / `entry` / `deadline` / `signed_at` / `contract_id` / `signature` "
        "由平台补齐，不要输出\n"
    )

    parts = [f"## 用户意图\n{intent.strip()}"]
    if context.strip():
        parts.append(f"## 上下文\n{context.strip()}")
    if clarifications:
        lines = [f"{i}. {str(q).strip()}" for i, q in enumerate(clarifications, 1) if str(q).strip()]
        if lines:
            parts.append("## 已澄清结果\n" + "\n".join(lines))
    parts.append("只输出一个 JSON 对象（字段见 system 提示词），不要输出解释文字。")

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(parts)},
    ]
