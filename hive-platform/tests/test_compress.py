"""代码 29-4 压缩: 头尾截断、数字保真、摘要退化、10MB 时限。"""
from __future__ import annotations

import re
import time

from hive.compress import NUMBER_PATTERN, compress, fidelity_ok, head_tail


class FakeLLM:
    """把原文数字原样回填, 模拟"只摘录不推测"的合格摘要。"""

    def __init__(self, drop: str | None = None) -> None:
        self.drop = drop

    def json(self, prompt: str, text: str, max_tokens: int = 400) -> dict:
        numbers = set(NUMBER_PATTERN.findall(text))
        if self.drop:
            numbers.discard(self.drop)
        return {"conclusion": "结论", "entities": [], "numbers": sorted(numbers), "todos": [], "pointer": None}


class FakeStore:
    def __init__(self) -> None:
        self.puts: list[str] = []

    def put(self, raw: str) -> str:
        self.puts.append(raw)
        return f"l4://{len(raw)}"


def test_head_tail_keeps_short_text():
    assert head_tail("短文本", 10) == "短文本"


def test_head_tail_keeps_head_and_tail():
    text = "HEAD" + "x" * 5000 + "TAIL"
    out = head_tail(text, 100)
    assert out.startswith("HEAD")
    assert out.endswith("TAIL")
    assert "已截断" in out


def test_fidelity_ok_pass():
    assert fidelity_ok("耗时 3.2 秒, 报错码 1204", {"numbers": ["3.2", "1204"]}) is True


def test_fidelity_ok_fail_on_dropped_number():
    assert fidelity_ok("耗时 3.2 秒, 报错码 1204", {"numbers": ["3.2"]}) is False


def test_fidelity_ok_without_numbers():
    assert fidelity_ok("没有任何数字", {"numbers": []}) is True


def test_compress_keeps_pointer_and_summary():
    store = FakeStore()
    text = "耗时 3.2 秒, 报错码 1204"
    out = compress(text, 400, FakeLLM(), store)
    assert out["pointer"] == f"l4://{len(text)}"
    assert store.puts == [text]
    assert "1204" in out["numbers"]


def test_compress_degrades_when_fidelity_lost():
    store = FakeStore()
    text = "耗时 3.2 秒, 报错码 1204"
    out = compress(text, 400, FakeLLM(drop="1204"), store)
    assert out["numbers"] == []
    assert len(out["conclusion"]) <= 800
    assert out["pointer"] == f"l4://{len(text)}"


def test_compress_10mb_within_two_seconds():
    raw = ("Error: connect timeout 1200ms\n" * 400_000)[:10_000_000]
    store = FakeStore()
    started = time.perf_counter()
    out = compress(raw, 8000, FakeLLM(), store)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
    assert out["pointer"]
    assert len(store.puts[0]) == len(raw)


def test_number_regex_hits_key_facts():
    assert re.findall(r"\d+(?:\.\d+)?", "3.2 秒 1204 次") == ["3.2", "1204"]
