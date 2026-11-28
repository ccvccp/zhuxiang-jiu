"""W1 · 表 69-3 计分与边界判定(纯函数, 不碰 IO)。

规则严格照表 69-3:
- must 未全过 => 直接 fail, 不参与计分(score 为 None, "不算分");
- should 得分 = Σ(通过的 should 权重) / Σ(全部 should 权重), 缺项按未通过;
- 没有 should 时 score = 1.0(收口全交给 must);
- 判定: score > 0.8 => pass; 0.6 < score <= 0.8 => conditional; score <= 0.6 => fail。
  "临界按不通过"落在整体判定: 恰好 0.8 归 conditional, 恰好 0.6 归 fail;
- 分数四舍五入保留 3 位小数(ROUND_HALF_UP), 判定用舍入后的分数;
- 单项阈值按字面语义(`ratio>=0.9` 即 >=0.9); 证据/测量缺失记未通过并计入证据缺口。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from .schema import Contract, RubricItem

PASS_LINE = Decimal("0.8")
CONDITIONAL_LINE = Decimal("0.6")
THRESHOLD_RE = re.compile(r"^(?:ratio|score)>=(\d+(?:\.\d+)?)$")


class Verdict(StrEnum):
    PASS = "pass"
    CONDITIONAL = "conditional"
    FAIL = "fail"


@dataclass(frozen=True)
class ItemResult:
    id: str
    gate: str
    judge: str
    weight: float
    passed: bool
    measured: float | None = None
    threshold: float | None = None
    evidence_gap: bool = False
    reason: str = ""


@dataclass(frozen=True)
class ScoreResult:
    verdict: Verdict
    score: float | None
    must_all_passed: bool
    items: tuple[ItemResult, ...]
    evidence_gaps: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "verdict": self.verdict.value,
            "score": self.score,
            "must_all_passed": self.must_all_passed,
            "evidence_gaps": list(self.evidence_gaps),
            "items": [
                {
                    "id": i.id,
                    "gate": i.gate,
                    "judge": i.judge,
                    "weight": i.weight,
                    "passed": i.passed,
                    "measured": i.measured,
                    "threshold": i.threshold,
                    "evidence_gap": i.evidence_gap,
                    "reason": i.reason,
                }
                for i in self.items
            ],
        }


def round3(value: float) -> float:
    """四舍五入保留 3 位小数; 用 Decimal 避开二进制浮点的 .xxx5 抖动。"""
    return float(Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))


def threshold_of(item: RubricItem) -> float | None:
    """解析 should 的阈值; must 的阈值是 "all", 不参与数值比较。"""
    if item.threshold is None or isinstance(item.threshold, int | float):
        return float(item.threshold) if item.threshold is not None else None
    matched = THRESHOLD_RE.match(str(item.threshold).strip())
    return float(matched.group(1)) if matched else None


def _numeric(value: object) -> float | None:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, int | float):
        return float(value)
    return None


def _judge_item(item: RubricItem, measured: dict[str, object], evidence: dict[str, list[str]]) -> ItemResult:
    threshold = threshold_of(item)
    raw = measured.get(item.id)
    value = _numeric(raw)
    refs = evidence.get(item.id) or []

    if raw is None:
        passed = False
        reason = "缺测量值, 按未通过"
    elif threshold is not None and value is not None:
        passed = value >= threshold
        reason = "" if passed else f"实测 {value} 低于阈值 {threshold}"
    else:
        passed = bool(value) if value is not None else bool(raw)
        reason = "" if passed else "判定未通过"

    gap = (not passed) and (item.judge == "deterministic" or not refs)
    return ItemResult(
        id=item.id,
        gate=item.gate,
        judge=item.judge,
        weight=float(item.weight),
        passed=passed,
        measured=value,
        threshold=threshold,
        evidence_gap=gap,
        reason=reason,
    )


def score(
    contract: Contract,
    measured: dict[str, object] | None = None,
    *,
    evidence: dict[str, list[str]] | None = None,
) -> ScoreResult:
    """按表 69-3 计分。measured: rubric.id -> 实测值(bool/数值); evidence: rubric.id -> 证据引用。"""
    measured = measured or {}
    evidence = evidence or {}
    results = tuple(_judge_item(item, measured, evidence) for item in contract.rubric)

    must = tuple(r for r in results if r.gate == "must")
    should = tuple(r for r in results if r.gate == "should")
    must_all_passed = all(r.passed for r in must)
    gaps = tuple(r.id for r in results if r.evidence_gap)

    if not must_all_passed:
        return ScoreResult(Verdict.FAIL, None, False, results, gaps)

    if not should:
        return ScoreResult(Verdict.PASS, 1.0, True, results, gaps)

    total = sum(r.weight for r in should)
    if total <= 0:
        return ScoreResult(Verdict.FAIL, None, True, results, gaps)

    value = round3(sum(r.weight for r in should if r.passed) / total)
    dec = Decimal(str(value))
    if dec > PASS_LINE:
        verdict = Verdict.PASS
    elif dec > CONDITIONAL_LINE:
        verdict = Verdict.CONDITIONAL
    else:
        verdict = Verdict.FAIL
    return ScoreResult(verdict, value, True, results, gaps)
