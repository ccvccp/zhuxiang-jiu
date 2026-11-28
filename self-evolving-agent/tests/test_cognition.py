# -*- coding: utf-8 -*-
"""认知层测试 (P2-9/10/11/13): KB 三件事 / 准入闸门 / 排序配额 / 审批位① / 假设池完备。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.cognition.hypotheses import ProductionHypothesis, admit
from selfevo.cognition.knowledge_base import FALSIFIED, KBRecord, KnowledgeBase
from selfevo.cognition.pool import POOL, pool_dicts
from selfevo.cognition.ranker import (
    EARLY,
    approval_position_1,
    rank,
    score_one,
    select_with_novelty_quota,
)

import pytest


@pytest.fixture()
def kb(tmp_path):
    base = KnowledgeBase(tmp_path / "kb.db", mirror_path=tmp_path / "kb.jsonl")
    yield base
    base.close()


def _rec(**kw):
    d = dict(defect_id="D-1", hypothesis_id="H-X", change_id="C-1", gate_verdict="pass",
             status="verified", direction="inference.prefix_caching",
             realized_gain={"ttft_improved_pct": 12}, gpu_hours=1.0, human_minutes=30,
             failure_code="-")
    d.update(kw)
    return KBRecord(**d)


def test_kb_rejects_nonpositive_gain(kb):
    with pytest.raises(ValueError, match="改善幅度"):
        _rec(realized_gain={"ttft_improved_pct": -12})


# ---------------------------------------------------------------- KB
def test_kb_roundtrip_and_mirror(kb, tmp_path):
    kb.put(_rec())
    rows = kb.all()
    assert len(rows) == 1 and rows[0]["realized_gain"] == {"ttft_improved_pct": 12}
    assert (tmp_path / "kb.jsonl").read_text(encoding="utf-8").count("\n") == 1


def test_kb_failure_requires_code(kb):
    with pytest.raises(ValueError):
        _rec(status=FALSIFIED, failure_code="-")     # 失败必须带原因码
    kb.put(_rec(status=FALSIFIED, failure_code="STAT_INSIGNIFICANT"))  # 合法
    assert kb.dedup_check("inference.prefix_caching")["requires_difference_statement"] is True


def test_kb_prior_gain_ladder(kb):
    empty = kb.prior_gain("any.direction")
    assert empty["basis"] == "empty_kb_default"
    kb.put(_rec())                                                # 12
    kb.put(_rec(realized_gain={"ttft_improved_pct": 8}))          # 8
    same = kb.prior_gain("inference.prefix_caching")
    assert same["basis"] == "same_direction_mean" and same["n"] == 2
    assert same["e_gain"] == pytest.approx(10.0)
    new_dir = kb.prior_gain("brand.new.direction")
    assert new_dir["basis"] == "new_direction_conservative_0.6x_median"


def test_kb_migration_and_redline(kb):
    kb.put(_rec())
    kb.put(_rec(status=FALSIFIED, failure_code="REDLINE_REGRESSION"))
    assert len(kb.migration_templates("inference.prefix_caching")) == 1   # 仅 verified
    assert kb.has_redline_regression("inference.prefix_caching") is True


# ---------------------------------------------------------------- 准入闸门
def _hyp(**kw):
    d = dict(id="H-T", defect_id="D-1", claim="开启X可提升Y≥10%",
             target="cfg", direction="test.dir", expected_gain={"y_pct": 10},
             cost_gpu_hours=1.0, cost_human_minutes=30, experiment_draft="exp-1",
             falsification="Y 增益 CI 下界≤0")
    d.update(kw)
    return ProductionHypothesis(**d)


def test_admit_rejects_missing_falsification(kb):
    d = admit(_hyp(falsification=""), kb)
    assert d.admitted is False and "NO_FALSIFICATION" in d.reason


def test_admit_requires_difference_statement_after_falsified(kb):
    kb.put(_rec(direction="test.dir", status=FALSIFIED, failure_code="REPRO_FAIL"))
    no_diff = admit(_hyp(), kb)
    assert no_diff.admitted is False and "DUPLICATE_DIRECTION" in no_diff.reason
    with_diff = admit(_hyp(difference_statement="换用独立种子重跑且改分层抽样"), kb)
    assert with_diff.admitted is True


# ---------------------------------------------------------------- 排序与配额
def test_score_formula():
    class _KB:
        def prior_gain(self, direction):
            return {"e_gain": 0.10}
    r = score_one(_hyp(novelty=0.5, risk=0.2, cost_gpu_hours=2.4).to_dict(), _KB(),
                  detector_accuracy=0.8, feasibility=0.5, preset=EARLY)
    # 0.10*0.4 - 0.05*(2.4/24) - 0.10*0.2 + 0.20*0.5 = 0.04-0.005-0.02+0.10
    assert r.score == pytest.approx(0.115, abs=1e-3)


def test_novelty_quota_reserve():
    class _KB:
        def prior_gain(self, direction):
            return {"e_gain": 0.05}
    # 10 候选只取 6 槽: main 5 + novelty 1(取未入选者中最高 Novelty, 保底探索)
    hyps = [_hyp(id="H-%d" % i, novelty=round(0.1 * (i % 3), 2), direction="d%d" % i,
                 risk=0.0, cost_gpu_hours=0.0) for i in range(10)]
    ranked = rank([h.to_dict() for h in hyps], _KB())
    selected = select_with_novelty_quota(ranked, total_slots=6)
    assert len(selected) == 6
    novel = [r for r in selected if r.quota_bucket == "novelty"]
    assert len(novel) == 1
    main_ids = {r.hypothesis["id"] for r in selected if r.quota_bucket == "main"}
    rest = [r for r in ranked if r.hypothesis["id"] not in main_ids]
    assert novel[0].novelty == max(r.novelty for r in rest)       # 保底给落选最高 Novelty


# ---------------------------------------------------------------- 审批位①
def test_approval_position1_conditions(kb):
    ok = approval_position_1(_hyp().to_dict(), kb, gpu_quota_hours=8.0)
    assert ok.auto_passed is True                                  # 1h ≤ 8×0.25 且无红线
    over = approval_position_1(_hyp(cost_gpu_hours=3.0).to_dict(), kb, gpu_quota_hours=8.0)
    assert over.auto_passed is False and "OVER_QUOTA" in over.reasons
    kb.put(_rec(direction="test.dir", status=FALSIFIED, failure_code="REDLINE_REGRESSION"))
    red = approval_position_1(_hyp().to_dict(), kb, gpu_quota_hours=8.0)
    assert red.auto_passed is False and "REDLINE_HISTORY" in red.reasons
    risky = approval_position_1(_hyp(novelty=0.8, risk=0.6).to_dict(), kb, gpu_quota_hours=99)
    assert risky.auto_passed is False and "HIGH_NOVELTY_HIGH_RISK_MANUAL" in risky.reasons


# ---------------------------------------------------------------- 假设池
def test_pool_contract_completeness():
    assert len(POOL) == 8
    for h in POOL:
        assert h.falsification.strip(), h.id + " 缺否证条件"
        assert h.defect_id.startswith("D-ENV-")
        assert 0.0 <= h.novelty <= 1.0 and 0.0 <= h.risk <= 1.0
    ids = {h.id for h in POOL}
    assert {"H-01", "H-02", "H-03", "H-04", "H-05", "H-06", "H-07", "H-08"} == ids
    h06 = next(h for h in POOL if h.id == "H-06")
    assert h06.status == "validated"


def test_pool_all_admit(kb):
    for h in POOL:
        d = admit(h, kb)
        assert d.admitted, h.id + ": " + d.reason
