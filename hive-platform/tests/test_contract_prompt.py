# -*- coding: utf-8 -*-
"""W2 提示词装配: 表 72-2 第 7 项「提示词质量」的前置门禁。"""
from __future__ import annotations

from pathlib import Path

import pytest

from hive.contract_prompt import (
    EVIDENCE_TYPES,
    JUDGE_VALUES,
    MAX_CLARIFY_ROUNDS,
    build_messages,
    load_system_prompt,
    prompt_fingerprint,
)

INTENT = "把站点首页首屏可交互时间从 3.2 秒优化到 1.5 秒以内"


def test_system_prompt_carries_hard_rules():
    text = load_system_prompt()
    for token in ('"gate": "must"', "deterministic", "review", "evidence", "refused"):
        assert token in text
    # 七条硬规则与三条拒绝条件必须留在提示词里, 缺一即视为提示词退化
    assert "必须写 `evidence`" in text
    assert "只输出这一个 JSON 对象" in text


def test_missing_or_empty_prompt_fails_loudly(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        load_system_prompt(tmp_path / "nope.md")
    empty = tmp_path / "empty.md"
    empty.write_text("   \n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_system_prompt(empty)


def test_fingerprint_is_16_hex_and_content_sensitive():
    fingerprint = prompt_fingerprint()
    assert len(fingerprint) == 16
    assert set(fingerprint) <= set("0123456789abcdef")
    assert prompt_fingerprint() == fingerprint
    assert prompt_fingerprint("a") != prompt_fingerprint("b")


def test_judge_values_exclude_human():
    assert JUDGE_VALUES == ("deterministic", "review")
    assert set(EVIDENCE_TYPES) == {
        "test_report",
        "diff",
        "scan",
        "trace",
        "metric",
        "human_note",
    }


def test_build_messages_injects_runtime_quota(tenant_rule):
    messages = build_messages(INTENT, tenant_rule=tenant_rule)
    assert [item["role"] for item in messages] == ["system", "user"]
    assert str(tenant_rule["daily_tokens"]) in messages[0]["content"]
    assert tenant_rule["tenant"] in messages[0]["content"]
    assert INTENT in messages[1]["content"]
    assert messages[1]["content"].strip().endswith("不要输出解释文字。")


def test_build_messages_carries_clarifications(tenant_rule):
    messages = build_messages(
        INTENT,
        tenant_rule=tenant_rule,
        round_no=1,
        clarifications=["1.5 秒是 P75 还是 P95?", "只改首页吗?"],
    )
    user = messages[1]["content"]
    assert "## 已澄清结果" in user
    assert "P75" in user
    assert "第 1 轮" in messages[0]["content"]


def test_build_messages_fails_closed_on_bad_input(tenant_rule):
    with pytest.raises(ValueError):
        build_messages("搞一下", tenant_rule=tenant_rule)
    with pytest.raises(ValueError):
        build_messages(INTENT, tenant_rule=tenant_rule, round_no=MAX_CLARIFY_ROUNDS + 1)
    # 配额缺失时无法约束预算, 必须报错而不是放行
    with pytest.raises(ValueError):
        build_messages(INTENT, tenant_rule={"tenant": "zxjiu"})
