# -*- coding: utf-8 -*-
"""W4 验收闭环: 表 71-1 第 4~9 步 + 表 71-4 四情形仲裁 + P1457 验收预算。

验收的核心不是"给个结论", 而是"结论可被复算": must 未过必须 fail,
引用悬空必须 fail, 规则不符必须拒绝入库, 回调失败必须重试且不污染落库结果。
"""
from __future__ import annotations

import pytest

from hive.acceptance import (
    ACCEPTANCE_BUDGET_SHARE,
    ARBITRATION_RULES,
    ArbitrationKind,
    acceptance_budget,
    arbitrate,
    check_acceptance_budget,
    dispatch,
    judge_scores,
    make_verdict,
    score_should,
    verify_refs,
)
from hive.evidence_check import audit_report


# ---------------------------------------------------------------- 夹具
def rule(
    rid: str,
    gate: str = "should",
    evidence: tuple[str, ...] = ("diff",),
    weight: float = 1.0,
    requirement: str = "",
) -> dict:
    return {
        "id": rid,
        "gate": gate,
        "judge": "deterministic",
        "evidence": list(evidence),
        "weight": weight,
        "requirement": requirement or f"检查项 {rid}",
    }


def contract(rubric: list[dict] | None = None, **overrides) -> dict:
    base = {
        "contract_id": "c-20261115-0001",
        "tenant": "zxjiu",
        "entry": "trae-cn",
        "goal": "把首页首屏可交互时间压到 1.5 秒以内并留下测试报告",
        "deliverables": ["file:首页首屏改造"],
        "rubric": rubric if rubric is not None else [
            rule("R01", "must", ("test_report",), requirement="首屏 1.5 秒内可交互"),
            rule("R02", "should", ("diff",), weight=3.0, requirement="改动面收敛"),
            rule("R03", "should", ("metric",), weight=1.0, requirement="指标留档"),
        ],
        "budget": {"token": 200_000, "calls": 40, "minutes": 60},
    }
    base.update(overrides)
    return base


def ev(eid: str, kind: str, outcome: str | None = None) -> dict:
    item = {"id": eid, "kind": kind, "hash": "a" * 64, "producer": "worker-a"}
    if outcome is not None:
        item["outcome"] = outcome
    return item


def pack(*items: dict) -> dict:
    return {"items": list(items) or [ev("ev-1", "test_report")]}


def verification(ok: bool = True, needs_human: bool = False, **overrides) -> dict:
    base = {"ok": ok, "needs_human": needs_human, "problems": [] if ok else [{"id": "ev-1"}]}
    base.update(overrides)
    return base


class FakeRepo:
    """最小落库面: 只记下被写入的记录。"""

    def __init__(self) -> None:
        self.saved: list[dict] = []

    def save(self, record: dict) -> None:
        self.saved.append(record)


def codes(problems: list[dict]) -> list[str]:
    return [str(p.get("code")) for p in problems]


# ---------------------------------------------------------------- 第 4 步: 逐项判定
def test_judge_scores_passes_with_evidence_refs():
    scores = judge_scores(contract(), pack(ev("ev-1", "test_report"), ev("ev-2", "diff")))
    assert [s["result"] for s in scores] == ["pass", "pass", "fail"]
    assert scores[0]["evidence_refs"] == ["ev-1"]
    assert scores[1]["evidence_refs"] == ["ev-2"]


def test_judge_scores_marks_evidence_insufficient():
    scores = judge_scores(contract(), pack(ev("ev-1", "test_report")))
    gap = [s for s in scores if s["result"] == "fail"]
    assert {s["id"] for s in gap} == {"R02", "R03"}
    assert all(s["reason"] == "证据不足" for s in gap)
    assert all(s["evidence_refs"] == [] for s in gap)


def test_judge_scores_fails_on_explicit_failure():
    scores = judge_scores(contract(), pack(ev("ev-1", "test_report", outcome="fail")))
    assert scores[0]["result"] == "fail"
    assert scores[0]["reason"] == "证据结论为失败"
    assert scores[0]["evidence_refs"] == ["ev-1"]


def test_judge_scores_ignores_unverified_evidence():
    # 只有 metric 通过核验: must 要的 test_report 不能算数
    scores = judge_scores(contract(), pack(ev("ev-1", "test_report"), ev("ev-2", "metric")),
                          verified=["ev-2"])
    assert scores[0]["result"] == "fail"
    assert scores[0]["reason"] == "证据不足"
    assert scores[2]["result"] == "pass"


def test_judge_scores_follows_rubric_order():
    scores = judge_scores(contract(), pack(ev("ev-1", "test_report")))
    assert [s["id"] for s in scores] == ["R01", "R02", "R03"]


def test_judge_scores_rejects_empty_pack():
    with pytest.raises(ValueError):
        judge_scores(contract(), {"items": []})


def test_judge_scores_rejects_empty_rubric():
    with pytest.raises(ValueError):
        judge_scores(contract(rubric=[]), pack())


# ---------------------------------------------------------------- 第 5~6 步: must / should
def test_should_score_is_weighted_ratio():
    scores = [
        {"id": "R01", "result": "pass"},
        {"id": "R02", "result": "fail"},
        {"id": "R03", "result": "pass"},
    ]
    assert score_should(contract(), scores) == 0.25  # 1 / (3 + 1)


def test_should_score_skipped_when_must_fails():
    scores = [{"id": "R01", "result": "fail"}, {"id": "R02", "result": "pass"},
              {"id": "R03", "result": "pass"}]
    assert score_should(contract(), scores) is None


def test_should_score_counts_missing_as_failed():
    scores = [{"id": "R01", "result": "pass"}, {"id": "R02", "result": "pass"}]
    assert score_should(contract(), scores) == 0.75  # R03 缺项计入分母


def test_should_score_none_without_should_rules():
    only_must = contract(rubric=[rule("R01", "must", ("test_report",))])
    assert score_should(only_must, [{"id": "R01", "result": "pass"}]) is None


def test_should_score_none_when_weights_are_zero():
    zero = contract(rubric=[
        rule("R01", "must", ("test_report",)),
        rule("R02", "should", ("diff",), weight=0.0),
    ])
    assert score_should(zero, [{"id": "R01", "result": "pass"}, {"id": "R02", "result": "pass"}]) is None


# ---------------------------------------------------------------- 第 7 步: 引用核验
def test_verify_refs_flags_dangling_reference():
    scores = [{"id": "R01", "result": "pass", "evidence_refs": ["ev-1", "ev-404"]}]
    problems = verify_refs(scores, ["ev-1"])
    assert codes(problems) == ["E_EVIDENCE_GAP"]
    assert problems[0]["id"] == "R01"
    assert "ev-404" in problems[0]["detail"]


def test_verify_refs_clean_when_all_exist():
    scores = [{"id": "R01", "result": "pass", "evidence_refs": ["ev-1"]}]
    assert verify_refs(scores, ["ev-1", "ev-2"]) == []


# ---------------------------------------------------------------- 第 8 步: verdict
def test_full_chain_yields_pass():
    c = contract()
    p = pack(ev("ev-1", "test_report"), ev("ev-2", "diff"), ev("ev-3", "metric"))
    ids = [it["id"] for it in p["items"]]
    scores = judge_scores(c, p)
    record = make_verdict(
        c,
        verification(),
        scores,
        should_score=score_should(c, scores),
        ref_problems=verify_refs(scores, ids),
    )
    assert record["verdict"] == "pass"
    assert record["must_ok"] is True
    assert record["should_score"] == 1.0
    assert record["rework"] == []
    assert record["reason"] == "must 全过且证据核验通过"


def test_verdict_fail_when_must_not_passed():
    c = contract()
    scores = judge_scores(c, pack(ev("ev-2", "diff"), ev("ev-3", "metric")))
    record = make_verdict(c, verification(), scores, should_score=score_should(c, scores))
    assert record["verdict"] == "fail"
    assert record["must_ok"] is False
    assert record["should_score"] is None  # must 未过 → 跳过 should
    assert [r["id"] for r in record["rework"]] == ["R01"]
    assert "must 未全过: R01" in record["reason"]


def test_verdict_fail_when_verification_not_ok():
    c = contract()
    scores = judge_scores(c, pack(ev("ev-1", "test_report")))
    record = make_verdict(c, verification(ok=False), scores, should_score=1.0)
    assert record["verdict"] == "fail"
    assert record["must_ok"] is True
    assert "证据核验未通过" in record["reason"]


def test_verdict_fail_on_dangling_refs():
    c = contract()
    scores = judge_scores(c, pack(ev("ev-1", "test_report")))
    refs = verify_refs(scores, [])  # 全部悬空
    record = make_verdict(c, verification(), scores, should_score=1.0, ref_problems=refs)
    assert record["verdict"] == "fail"
    assert "悬空引用" in record["reason"]
    assert len(record["ref_problems"]) == 1


def test_verdict_conditional_when_human_needed():
    c = contract()
    scores = judge_scores(c, pack(ev("ev-1", "test_report")))
    record = make_verdict(c, verification(ok=True, needs_human=True), scores, should_score=0.5)
    assert record["verdict"] == "conditional"


# ---------------------------------------------------------------- 第 9 步: 落库与回调
def test_dispatch_saves_then_notifies():
    repo, notified = FakeRepo(), []
    result = dispatch({"verdict": "fail", "must_ok": False}, repo=repo, callback=notified.append)
    assert repo.saved and result["saved"] is True
    assert result["notified"] is True
    assert result["attempts"] == 1
    assert repo.saved[0] is notified[0]


def test_dispatch_retries_callback_three_times():
    repo, calls = FakeRepo(), []

    def boom(record: dict) -> None:
        calls.append(record)
        raise RuntimeError("回调入口 502")

    result = dispatch({"verdict": "fail", "must_ok": False}, repo=repo, callback=boom)
    assert result["saved"] is True
    assert result["notified"] is False
    assert result["attempts"] == 3
    assert "RuntimeError" in result["error"]
    assert len(calls) == 3

    attempts = []

    def flaky(record: dict) -> None:
        attempts.append(record)
        if len(attempts) < 2:
            raise RuntimeError("第一次失败")

    ok = dispatch({"verdict": "fail", "must_ok": False}, repo=repo, callback=flaky)
    assert ok["notified"] is True and ok["attempts"] == 2


def test_dispatch_without_callback():
    result = dispatch({"verdict": "fail", "must_ok": False}, repo=FakeRepo())
    assert result == {"saved": True, "notified": False, "attempts": 0, "error": "未配置回调"}


def test_dispatch_rejects_illegal_pass_before_saving():
    repo = FakeRepo()
    illegal = {"verdict": "pass", "must_ok": False, "verification_ok": True, "needs_human": False}
    with pytest.raises(ValueError):
        dispatch(illegal, repo=repo)
    assert repo.saved == []


def test_dispatch_rejects_unknown_verdict():
    with pytest.raises(ValueError):
        dispatch({"verdict": "maybe"}, repo=FakeRepo())


# ---------------------------------------------------------------- P1457 预算
def test_acceptance_budget_is_fifteen_percent():
    assert ACCEPTANCE_BUDGET_SHARE == 0.15
    assert acceptance_budget(contract()) == 30_000


def test_acceptance_budget_requires_token_budget():
    with pytest.raises(ValueError):
        acceptance_budget({"budget": {"token": 0}})


def test_check_acceptance_budget_flags_overrun():
    assert check_acceptance_budget(contract(), 30_000) == {
        "limit": 30_000, "used": 30_000, "over": False,
    }
    assert check_acceptance_budget(contract(), 30_001)["over"] is True


# ---------------------------------------------------------------- 表 71-4 仲裁
def test_human_override_requires_reason_and_compensation():
    with pytest.raises(ValueError):
        arbitrate(ArbitrationKind.HUMAN_OVERRIDE, compensation="补一次人工复核")
    with pytest.raises(ValueError):
        arbitrate(ArbitrationKind.HUMAN_OVERRIDE, reason="口径有误")


def test_human_override_record():
    record = arbitrate(
        ArbitrationKind.HUMAN_OVERRIDE,
        reason="交付物口径理解错误",
        compensation="返工一轮并补测试报告",
    )
    assert record["status"] == "overridden"
    assert record["immediate"] is True
    assert record["ledger"] == "override"
    assert (record["from_verdict"], record["to_verdict"]) == ("pass", "fail")


@pytest.mark.parametrize(
    ("recheck", "status"),
    [(True, "human_final"), (False, "overturned"), (None, "reviewing")],
)
def test_executor_dispute_three_outcomes(recheck, status):
    record = arbitrate(ArbitrationKind.EXECUTOR_DISPUTE, reason="执行方认为误判", recheck=recheck)
    assert record["status"] == status
    assert record["deadline_hours"] == 4
    assert record["ledger"] == "arbitration"


def test_not_reproducible_suspends_auto_acceptance():
    record = arbitrate(ArbitrationKind.NOT_REPRODUCIBLE, reason="三次复跑结果不一致")
    assert record["status"] == "suspended"
    assert record["to_verdict"] == "suspended"
    assert record["deadline_hours"] == 24
    assert record["ledger"] == "defect"


def test_undecidable_standard_requires_rule_id():
    with pytest.raises(ValueError):
        arbitrate(ArbitrationKind.UNDECIDABLE_STANDARD, reason="rubric 写得无法判定")
    record = arbitrate(ArbitrationKind.UNDECIDABLE_STANDARD, rule_id="R02")
    assert record["status"] == "void"
    assert record["ledger"] == "contract_fix"
    assert record["rule_id"] == "R02"


def test_unknown_arbitration_kind():
    with pytest.raises(ValueError):
        arbitrate("something-else")


def test_arbitration_rules_cover_four_kinds():
    assert set(ARBITRATION_RULES) == set(ArbitrationKind)


# ---------------------------------------------------------------- 审计口径一致
def test_audit_report_prefers_explicit_verdict():
    text = audit_report(
        contract(),
        {"ok": True, "needs_human": False, "verdict": "conditional", "checked": 3,
         "problems": [], "sample": 1, "seed": "s", "reproduce_rate": 1.0, "should_score": 0.5},
        scores=[{"id": "R01", "result": "pass"}],
    )
    assert "- verdict：conditional" in text
