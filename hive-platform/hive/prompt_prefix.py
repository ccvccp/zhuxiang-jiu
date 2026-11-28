"""W1 · 代码 29-2 提示词前缀稳定性(prompt_prefix)。

前缀缓存(vLLM prefix caching)只在"字面前缀完全一致"时命中, 因此:
- 段落顺序固定为 角色 → 铁律 → 契约摘要 → 可用工具 → 输出格式 → 上下文 → 任务;
- 易变内容(context/task)必须放最后, 不能插进前缀;
- prefix_fingerprint 只算前缀部分, 漂移即抛 PrefixDriftError(不要静默降级)。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

SECTION_RULES = "【铁律】"
SECTION_CONTRACT = "【契约】"
SECTION_TOOLS = "【可用工具】"
SECTION_OUTPUT = "【输出格式】"
SECTION_CONTEXT = "【上下文】"
SECTION_TASK = "【任务】"


class PrefixDriftError(RuntimeError):
    """前缀指纹变了: 缓存会整段失效, 必须定位到改动源。"""


@dataclass(frozen=True)
class PromptParts:
    role: str
    rules: tuple[str, ...] = ()
    contract_digest: str = ""
    tools: tuple[str, ...] = ()
    output_format: str = ""
    context: str = ""
    task: str = ""


def _prefix_lines(parts: PromptParts) -> list[str]:
    lines = [parts.role.strip()]
    if parts.rules:
        lines.append(SECTION_RULES)
        lines.extend(f"{i}. {r.strip()}" for i, r in enumerate(parts.rules, 1))
    if parts.contract_digest:
        lines.extend([SECTION_CONTRACT, parts.contract_digest.strip()])
    if parts.tools:
        lines.append(SECTION_TOOLS)
        lines.extend(f"- {t.strip()}" for t in parts.tools)
    if parts.output_format:
        lines.extend([SECTION_OUTPUT, parts.output_format.strip()])
    return lines


def render(parts: PromptParts) -> str:
    """按固定序拼装; 前缀部分与 render 的前 N 行严格一致。"""
    lines = _prefix_lines(parts)
    if parts.context:
        lines.extend([SECTION_CONTEXT, parts.context.strip()])
    if parts.task:
        lines.extend([SECTION_TASK, parts.task.strip()])
    return "\n".join(line for line in lines if line)


def prefix_fingerprint(parts: PromptParts) -> str:
    """只覆盖前缀(角色..输出格式), 与 context/task 无关。"""
    return hashlib.sha256("\n".join(_prefix_lines(parts)).encode("utf-8")).hexdigest()[:16]


def assert_stable(expected: str, parts: PromptParts) -> str:
    """发布前校验: 期望指纹与当前指纹不符即抛错, 由人确认后再改基线。"""
    got = prefix_fingerprint(parts)
    if got != expected:
        raise PrefixDriftError(f"提示词前缀漂移: 期望 {expected}, 实际 {got}")
    return got
