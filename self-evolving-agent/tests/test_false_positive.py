# -*- coding: utf-8 -*-
"""误报治理四道手段 + 空闲样本夹具测试 (P1-7)。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.perception.false_positive import (
    AlarmBudget,
    FeedbackLedger,
    count_downclock,
    cross_validate,
    is_idle_sample,
    reproduction_gate,
    split_idle_samples,
)

import pytest


# ---------------------------------------------------------------- 夹具: 空闲样本误报降频(67 案例)
def _telemetry_fixture(n_idle=67, n_active=120, baseline_mhz=2805):
    """复现 4090D 压测报告形态: 空闲期(210MHz/0%/28-34℃) + 满载期(≈2790-2820MHz)。"""
    samples = []
    for i in range(n_idle):
        samples.append({"sm_mhz": 210, "util_pct": 0, "temp_c": 28.0 + (i % 7)})
    for i in range(n_active):
        # 少量真掉频(基线 2805 → 2580, 降 225MHz ≥ 210 判掉频), 其余正常抖动
        mhz = 2580 if i % 40 == 0 else 2790 + (i % 30)
        samples.append({"sm_mhz": mhz, "util_pct": 80 + (i % 20), "temp_c": 60.0 + (i % 10)})
    return samples, baseline_mhz


def test_is_idle_sample_criteria():
    assert is_idle_sample(210, 0, 30.0)
    assert not is_idle_sample(210, 5, 30.0)      # util 非零 → 非空闲
    assert not is_idle_sample(2700, 0, 30.0)     # 频率在跑 → 非空闲
    assert not is_idle_sample(210, 0, 45.0)      # 温度出空闲窗 → 非空闲


def test_idle_filter_fixture_67_false_downclocks():
    """未过滤 → 误报 70 个降频(67 假 + 3 真, 假 FAIL); 过滤后仅剩 3 个真实掉频。"""
    samples, baseline = _telemetry_fixture()
    raw_down = count_downclock(samples, baseline)
    assert raw_down == 70                                             # 67 空闲假 + 3 真掉频
    active, idle = split_idle_samples(samples)
    assert idle == 67
    assert len(active) == 120
    assert count_downclock(active, baseline) == 3                     # 只剩 3 个真实掉频(120//40)


def test_reproduction_gate():
    assert reproduction_gate("S1", [True])["demoted"] is False
    assert reproduction_gate("S2", [True, True])["demoted"] is False
    demoted = reproduction_gate("S1", [True, False])
    assert demoted["demoted"] is True and demoted["grade"] == "S3"
    no_attempt = reproduction_gate("S2", [])
    assert no_attempt["demoted"] is True and no_attempt["reason"] == "no_reproduction_attempt"
    assert reproduction_gate("S3", [False])["demoted"] is False        # 低等级不过闸


def test_cross_validate_single_source_downweighted():
    events = [
        {"title": "KV碎片化", "scope": {"hardware": "4090D"}, "detector": "kv_probe",
         "severity": {"score": 0.8}},
        {"title": "KV碎片化", "scope": {"hardware": "4090D"}, "detector": "behavior_probe",
         "severity": {"score": 0.6}},
        {"title": "单源告警", "scope": {"hardware": "6000D"}, "detector": "kv_probe",
         "severity": {"score": 0.9}},
    ]
    out = cross_validate(events)
    dual_events = [e for e in out if e["title"] == "KV碎片化"]
    assert len(dual_events) == 2
    for e in dual_events:
        assert e["single_source"] is False
        # 双源不降权: 调整分 = 原分(0.8 与 0.6 各自保持)
        assert e["adjusted_score"] == pytest.approx(e["severity"]["score"])
        assert set(e["corroborated_by"]) == {"kv_probe", "behavior_probe"}
    single = [e for e in out if e["title"] == "单源告警"][0]
    assert single["single_source"] is True
    assert single["adjusted_score"] == pytest.approx(0.9 * 0.7)       # 单源降权
    assert set(single["corroborated_by"]) == {"kv_probe"}


def test_feedback_ledger_accuracy_and_suppression():
    led = FeedbackLedger(min_n=5)
    assert led.suppression_factor("p1") == 1.0                        # 冷启动不抑制
    for _ in range(8):
        led.record("p1", "tp")
    for _ in range(2):
        led.record("p1", "fp")
    # Laplace: (8+1)/(8+2+2)=0.75
    assert led.accuracy("p1") == pytest.approx(0.75)
    assert led.suppression_factor("p1") == pytest.approx(0.75)
    with pytest.raises(ValueError):
        led.record("p1", "bogus")


def test_feedback_ledger_from_bugfix_rows():
    led = FeedbackLedger(min_n=1)
    led.from_accuracy_ledger_rows([
        {"scope": "distill", "verdict": "correct"},
        {"scope": "distill", "verdict": "incorrect"},
        {"scope": "capture", "verdict": "correct"},
    ])
    assert led.records["distill"] == {"tp": 1, "fp": 1}
    assert led.records["capture"] == {"tp": 1, "fp": 0}


def test_alarm_budget_scales_with_accuracy_and_suppresses():
    led = FeedbackLedger(min_n=5)
    for _ in range(9):
        led.record("good_probe", "tp")
    for _ in range(9):
        led.record("bad_probe", "fp")
    budget = AlarmBudget(base_quota=10, ledger=led)
    assert budget.quota_for("good_probe") == 9                        # 10*(10/12)
    assert budget.quota_for("bad_probe") == 1                         # 10*(1/12)→1
    assert budget.quota_for("unknown_probe") == 10                    # 冷启动全额
    # 周内耗尽即抑制: bad_probe 配额=1, 第 2 条起被抑制
    results = [budget.allow("bad_probe", "2026-W46") for _ in range(3)]
    assert results[0]["allowed"] is True
    assert results[0]["quota"] == 1
    assert results[1]["allowed"] is False
    assert results[1].get("suppressed") is True
    assert results[2]["allowed"] is False
