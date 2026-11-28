# -*- coding: utf-8 -*-
"""P3 三件套测试: G3 回放判据 / G4 分档灰度 / 门禁回写闭环。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.acceptance.engine import ChangeSpec
from selfevo.execution.canary import STAGES, CanaryState, advance, approve
from selfevo.execution.g3_replay import ReplayWindow, attach_to_changespec, g3_verdict
from selfevo.perception.env_defects import DefectEvent, DefectEventStore
from selfevo.perception.feedback_loop import GateFeedbackLoop
from selfevo.perception.false_positive import FeedbackLedger

import pytest


# ================================================================ G3
def _win(wid, ttft_base=None, ttft_cand=None, tp_base=600.0, tp_cand=660.0):
    return ReplayWindow(window_id=wid, samples={
        "ttft": {"baseline": ttft_base or [0.40] * 6, "candidate": ttft_cand or [0.40] * 6},
        "throughput": {"baseline": [tp_base] * 4, "candidate": [tp_cand] * 4},
    })


def test_g3_same_sign_low_decay_passes():
    # g2_gain 的键 = 回放样本指标名; 值 = 改善幅度%(ttft 记降幅为正)
    g2 = {"ttft": 12.0, "throughput": 10.0}
    # 回放: ttft 0.40→0.352 (降12%), 吞吐 +10% → 同号且衰减~0
    w1 = _win("w1", [0.40] * 6, [0.352] * 6)
    w2 = _win("w2", [0.41] * 6, [0.362] * 6)
    v = g3_verdict(g2, [w1, w2], higher_is_better={"ttft": False, "throughput": True})
    assert v["pass"] is True
    assert v["per_metric"]["ttft"]["replay_gain_pct"] == pytest.approx(12.0, abs=1.5)


def test_g3_sign_flip_rejects():
    g2 = {"throughput": 10.0}
    w1 = _win("w1", tp_cand=580.0)     # 线上反而变差
    w2 = _win("w2", tp_cand=590.0)
    v = g3_verdict(g2, [w1, w2])
    assert v["pass"] is False
    assert any("SIGN_FLIP" in r for r in v["reasons"])


def test_g3_decay_over_30pct_rejects():
    g2 = {"throughput": 20.0}
    w1 = _win("w1", tp_cand=620.0)     # 线上只 +3.3% → 衰减 83%
    w2 = _win("w2", tp_cand=622.0)
    v = g3_verdict(g2, [w1, w2])
    assert v["pass"] is False
    assert any("DECAY" in r for r in v["reasons"])


def test_g3_requires_two_windows():
    v = g3_verdict({"throughput": 10.0}, [_win("w1")])
    assert v["pass"] is False and "WINDOWS_LT_2" in v["reasons"][0]


def test_g3_window_validation():
    bad = ReplayWindow("bad", samples={"ttft": {"baseline": [1.0], "candidate": []}})
    with pytest.raises(ValueError, match="不配对|缺"):
        g3_verdict({"ttft": 5.0}, [bad, _win("w2", [1, 1], [1, 1])])


def test_attach_to_changespec():
    spec = ChangeSpec(change_id="CHG-G3", change_type="inference_kernel")
    w1, w2 = _win("w1", [0.4], [0.36]), _win("w2", [0.41], [0.37])
    info = attach_to_changespec(spec, [w1, w2])
    assert info["metrics"] == ["throughput", "ttft"]
    g = spec.gate_metrics["G3_shadow_replay"]
    assert len(g["ttft"].baseline) == 2 and len(g["ttft"].candidate) == 2


# ================================================================ G4
def test_canary_requires_human_for_first_1p():
    s = CanaryState("CHG-1")
    s = advance(s, now_h=0)
    assert s.traffic_share == 0.0 and s.awaiting == "enter_first_1p"
    s = approve(s, "enter_first_1p")
    s = advance(s, now_h=0.1)
    assert s.traffic_share == 0.01


def test_canary_dwell_24h_and_ladder():
    s = approve(CanaryState("CHG-1"), "enter_first_1p")
    advance(s, now_h=0)
    advance(s, now_h=23.9)                       # 驻留不足 → 原地
    assert s.traffic_share == 0.01
    advance(s, now_h=24.1)
    assert s.traffic_share == 0.05
    advance(s, now_h=48.2)
    assert s.traffic_share == 0.20


def test_canary_100p_needs_human_and_blocks_before():
    s = approve(CanaryState("CHG-1"), "enter_first_1p")
    advance(s, now_h=0)
    advance(s, now_h=24)                          # →5%
    advance(s, now_h=48)                          # →20%
    s = advance(s, now_h=72)                      # 驻留满, 想进100%
    assert s.traffic_share == 0.20 and s.awaiting == "enter_100p"
    s = approve(s, "enter_100p")
    s = advance(s, now_h=72.1)
    assert s.traffic_share == 1.00


def test_canary_redline_auto_rollback():
    s = approve(CanaryState("CHG-1"), "enter_first_1p")
    advance(s, now_h=0)
    s = advance(s, now_h=1.0, redlines={"error_rate": 0.05})
    assert s.rolled_back is True and s.traffic_share == 0.0
    assert "error_rate" in s.rolled_back_reason
    assert any("ROLLBACK" in a for a in s.audit)
    after = advance(s, now_h=10)                  # 回滚为终态
    assert after.rolled_back and after.traffic_share == 0.0


def test_canary_stages_constant():
    assert STAGES == (0.01, 0.05, 0.20, 1.00)


# ================================================================ P3-16 回写闭环
def _store(tmp_path):
    st = DefectEventStore(tmp_path / "defect_events.jsonl")
    st.upsert(DefectEvent(defect_id="D-ENV-X1", layer="structure", detector="probe_a",
                          title="测试缺陷", scope={"hardware": "4090D"},
                          severity={"score": 0.7, "grade": "S2"}))
    return st


def test_feedback_loop_writes_three_layers(tmp_path):
    st = _store(tmp_path)
    led = FeedbackLedger()
    loop = GateFeedbackLoop(st, led, tmp_path / "labels.jsonl")
    r1 = loop.record("D-ENV-X1", "probe_a", "tp", note="门禁拒绝后复现确认")
    assert set(r1["applied"]) >= {"ledger", "status->promoted", "label"}
    assert st.load()[0]["status"] == "promoted"
    r2 = loop.record("D-ENV-X1", "probe_a", "fp", note="复现失败, 判误报")
    assert st.load()[0]["false_positive_history"] == 1
    lines = (tmp_path / "labels.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and '"label": "tp"' in lines[0]
    snap = loop.detector_accuracy_snapshot()
    assert snap["probe_a"] == pytest.approx((1 + 1) / (1 + 1 + 2))   # Laplace 0.5


def test_feedback_loop_unknown_defect_still_ledger_and_label(tmp_path):
    st = _store(tmp_path)
    loop = GateFeedbackLoop(st, FeedbackLedger(), tmp_path / "labels.jsonl")
    r = loop.record("D-UNKNOWN", "probe_b", "fp")
    assert "fp_history+1" not in r["applied"]        # 无此缺陷不假装更新
    assert "label" in r["applied"]
    with pytest.raises(ValueError):
        loop.record("D-UNKNOWN", "probe_b", "bogus")
