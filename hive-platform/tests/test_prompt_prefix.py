"""代码 29-2 提示词前缀: 固定序、指纹只覆盖前缀、漂移即报错。"""
from __future__ import annotations

import pytest

from hive.prompt_prefix import (
    PromptParts,
    PrefixDriftError,
    assert_stable,
    prefix_fingerprint,
    render,
)


def _parts(**kw) -> PromptParts:
    base = {
        "role": "你是 Hive 验收工人。",
        "rules": ("只依据证据判定", "不确定就判不通过"),
        "contract_digest": "c-20261115-0001",
        "tools": ("read_file", "run_pytest"),
        "output_format": "JSON: {verdict, reason, evidence}",
        "context": "站点首页 3.2s",
        "task": "验收 R1",
    }
    base.update(kw)
    return PromptParts(**base)


def test_sections_follow_fixed_order():
    text = render(_parts())
    order = ["你是 Hive", "【铁律】", "【契约】", "【可用工具】", "【输出格式】", "【上下文】", "【任务】"]
    positions = [text.index(token) for token in order]
    assert positions == sorted(positions)


def test_rules_are_numbered():
    text = render(_parts())
    assert "1. 只依据证据判定" in text
    assert "2. 不确定就判不通过" in text


def test_fingerprint_ignores_volatile_tail():
    left = prefix_fingerprint(_parts())
    right = prefix_fingerprint(_parts(context="另一段上下文", task="另一个任务"))
    assert left == right
    assert len(left) == 16


def test_fingerprint_changes_with_prefix():
    assert prefix_fingerprint(_parts()) != prefix_fingerprint(_parts(rules=("只依据证据判定",)))


def test_assert_stable_returns_fingerprint():
    parts = _parts()
    assert assert_stable(prefix_fingerprint(parts), parts) == prefix_fingerprint(parts)


def test_assert_stable_raises_on_drift():
    with pytest.raises(PrefixDriftError):
        assert_stable("deadbeefdeadbeef", _parts())


def test_render_skips_empty_sections():
    text = render(PromptParts(role="只做摘要", task="压缩这段日志"))
    assert "【铁律】" not in text
    assert text.splitlines()[-2:] == ["【任务】", "压缩这段日志"]
