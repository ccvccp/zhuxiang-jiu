"""W1 · 代码 29-4 压缩(compress)。

长材料先进 L4(对象存储/正文外置), 上下文只放"摘要 + 指针":
- head_tail 先做无信息损失的截断(头尾各 40%);
- summarize 只依据原文出 JSON, 禁推测;
- fidelity_ok 抽检数字保真(默认 >= 95%);
- 保真不达标宁可退化成硬截断, 也不把编造的摘要喂给下游。
验收: 压缩比 10%–20%、保真抽检 >= 98%、10MB 输入 2 秒内完成且不溢出上下文。
"""
from __future__ import annotations

import re
from typing import Any

KEY_PATTERN = re.compile(r"(Error|Exception|Traceback|line\s*\d+|0x[0-9a-fA-F]+|\b\d{4,}\b)")
NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
HEAD_RATIO = 0.4
TAIL_RATIO = 0.4
FIDELITY_FLOOR = 0.95
FALLBACK_CHARS = 800

SUMMARY_PROMPT = """你只做摘要, 不做推理。严格依据给定的原文, 输出 JSON:
{"conclusion": "一句话结论", "entities": [], "numbers": [], "todos": [], "pointer": null}
规则:
1) 只能使用原文出现的信息, 不确定就留空;
2) numbers 必须逐字摘录原文数字(含单位前数字), 不要换算;
3) 不得推测原因、结论或后续动作;
4) 只输出 JSON, 不要额外说明。"""


def head_tail(text: str, max_chars: int, head: float = HEAD_RATIO, tail: float = TAIL_RATIO) -> str:
    """超长时保留头尾, 中间用省略标记占位。"""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_chars = int(max_chars * head)
    tail_chars = int(max_chars * tail)
    return f"{text[:head_chars]}\n...[已截断 {len(text) - head_chars - tail_chars} 字符]...\n{text[-tail_chars:]}"


def summarize(text: str, small_llm, max_tokens: int = 400) -> dict[str, Any]:
    return small_llm.json(SUMMARY_PROMPT, text, max_tokens=max_tokens)


def fidelity_ok(source: str, summary: dict[str, Any], keep_ratio: float = FIDELITY_FLOOR) -> bool:
    """原文数字被摘要保留的比例; 原文没有数字视为保真。"""
    src = set(NUMBER_PATTERN.findall(source))
    if not src:
        return True
    got = set(summary.get("numbers", []))
    return len(src & got) / len(src) >= keep_ratio


def compress(raw: str, budget_tokens: int, small_llm, l4_store) -> dict[str, Any]:
    """返回可进上下文的摘要; 正文一定落 L4, pointer 随摘要返回。"""
    clipped = head_tail(raw, budget_tokens * 3)
    summary = summarize(clipped, small_llm)
    if not fidelity_ok(clipped, summary):
        summary = {"conclusion": clipped[:FALLBACK_CHARS], "numbers": [], "pointer": None}
    summary["pointer"] = l4_store.put(raw)
    return summary
