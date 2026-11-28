"""表 69-3 计分与边界: must 一票否决、should 加权、临界按不通过。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from hive.scoring import Verdict, round3, score
from hive.schema import Budget, Contract, RubricItem

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)


def _rubric(*items: RubricItem) -> list[RubricItem]:
    return list(items)


def _must(rid: str = "M1", **kw) -> RubricItem:
    base = {
        "id": rid,
        "requirement": "首屏可交互 ≤1.5 秒",
        "gate": "must",
        "judge": "deterministic",
        "evidence": ["lighthouse.json"],
        "deliverable": "file:web/index.html",
        "threshold": "all",
    }
    base.update(kw)
    return RubricItem(**base)


def _should(rid: str, weight: float, threshold: str = "ratio>=0.9") -> RubricItem:
    return RubricItem(
        id=rid,
        requirement="无新增报错",
        gate="should",
        judge="review",
        weight=weight,
        threshold=threshold,
    )


def _contract(*items: RubricItem) -> Contract:
    return Contract(
        tenant="zxjiu",
        goal="把站点首页首屏可交互时间优化到 1.5 秒以内",
        deliverables=["file:web/index.html"],
        rubric=_rubric(*items),
        budget=Budget(token=100000, calls=20, minutes=40),
        deadline=NOW + timedelta(hours=2),
        signed_at=NOW,
    )


def test_must_failure_short_circuits():
    result = score(_contract(_must(), _should("S1", 1.0)), {"M1": False, "S1": 1.0})
    assert result.verdict == Verdict.FAIL
    assert result.score is None
    assert result.must_all_passed is False


def test_all_should_pass():
    result = score(_contract(_must(), _should("S1", 2.0), _should("S2", 1.0)), {"M1": True, "S1": 1.0, "S2": 0.95})
    assert result.verdict == Verdict.PASS
    assert result.score == 1.0


def test_weighted_partial_score():
    result = score(_contract(_must(), _should("S1", 2.0), _should("S2", 1.0)), {"M1": True, "S1": 1.0, "S2": 0.1})
    assert result.score == 0.667
    assert result.verdict == Verdict.CONDITIONAL


def test_exact_pass_line_is_not_pass():
    """恰好 0.8 按"临界不通过"落 conditional。"""
    result = score(_contract(_must(), _should("S1", 4.0), _should("S2", 1.0)), {"M1": True, "S1": 1.0, "S2": 0.0})
    assert result.score == 0.8
    assert result.verdict == Verdict.CONDITIONAL


def test_exact_conditional_line_is_fail():
    result = score(_contract(_must(), _should("S1", 3.0), _should("S2", 2.0)), {"M1": True, "S1": 1.0, "S2": 0.0})
    assert result.score == 0.6
    assert result.verdict == Verdict.FAIL


def test_no_should_relies_on_must():
    result = score(_contract(_must()), {"M1": True})
    assert result.verdict == Verdict.PASS
    assert result.score == 1.0


def test_missing_measurement_counts_as_failed_and_gap():
    result = score(_contract(_must(), _should("S1", 1.0)), {"M1": True})
    item = next(i for i in result.items if i.id == "S1")
    assert item.passed is False
    assert item.evidence_gap is True
    assert "S1" in result.evidence_gaps


def test_threshold_is_inclusive():
    result = score(_contract(_must(), _should("S1", 1.0)), {"M1": True, "S1": 0.9})
    assert result.verdict == Verdict.PASS
    assert result.score == 1.0


@pytest.mark.parametrize("value,expected", [(0.6665, 0.667), (0.6664, 0.666), (2 / 3, 0.667)])
def test_round3_half_up(value, expected):
    assert round3(value) == expected


def test_zero_weight_should_fails_closed():
    result = score(_contract(_must(), _should("S1", 0.0)), {"M1": True, "S1": 1.0})
    assert result.verdict == Verdict.FAIL
    assert result.score is None
