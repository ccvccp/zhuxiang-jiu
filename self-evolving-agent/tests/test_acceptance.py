from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from selfevo.acceptance import (
    AcceptanceConfig,
    ChangeSpec,
    GateEngine,
    bh_fdr,
    build_policy,
    calibration_table,
    paired_stats,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "acceptance" / "examples"
V11 = ROOT / "acceptance" / "acceptance_gate_config.v1.1.yaml"

# 门禁配置基线（与 _delivery/05_交付清单与截图.md 登记的 SHA-256 一致）。
# 阈值变更权归人工评审委员会；研究闭环（selfevo/research/）对门禁配置零引用、
# 只读，gate-calibrate 也只把 overlay 结果写到 artifacts/，不覆盖源文件。
# 任何漂移都意味着自动化改写了只读资源（安全硬规则「只读资源不得被自动化改写」），
# 本基线即权限边界的钉子：漂移即判失败，不做静默放行（fail-closed）。
GATE_CONFIG_SHA256 = {
    "acceptance_gate_config.yaml": "19d7f3c859422b297d4498bca126045fdfd610d5512df541888c6545e6c6e096",
    "acceptance_gate_config.v1.1.yaml": "d79507f0bb41d57c3592cb90589a5509e9cf1229c7efff08881b1bc170273bb3",
}


@pytest.fixture(scope="module")
def config() -> AcceptanceConfig:
    return AcceptanceConfig.load()


@pytest.fixture()
def blocked_change() -> ChangeSpec:
    return ChangeSpec.load(EXAMPLES / "change_g2_blocked.json")


@pytest.fixture()
def promote_change() -> ChangeSpec:
    return ChangeSpec.load(EXAMPLES / "change_full_promote.json")


def test_gate_config_matches_registered_sha256_baseline():
    """钉死权限边界：门禁配置的 SHA-256 必须与人工登记基线逐字一致。"""
    for name, expected in GATE_CONFIG_SHA256.items():
        path = ROOT / "acceptance" / name
        assert path.exists(), f"门禁配置缺失: {name}"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == expected, (
            f"{name} 漂移：期望 {expected}，实得 {digest}。"
            "阈值变更须由人工评审委员会批准并重新登记基线，自动化不得改写。"
        )


def test_research_loop_has_no_gate_config_access():
    """研究闭环不得引用门禁配置：Agent 只能改代码/数据/实验，不能改判据。"""
    research_dir = ROOT / "selfevo" / "research"
    forbidden = ("AcceptanceConfig", "acceptance_gate_config", "gate_config")
    for path in sorted(research_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{path.relative_to(ROOT)} 引用了门禁配置标识 {token}"


def test_config_loads_and_validates(config):
    assert len(config.gates) == 5
    assert "G0_static" in config.gates and "G4_canary" in config.gates
    assert len(config.metrics) == 12
    assert any("低于设计文档" in w for w in config.warnings)
    assert config.k_primary == pytest.approx(1.65)
    assert config.fdr_target == 0.05


def test_threshold_policies(config):
    pass_policy = build_policy(config, "pass_at_1", "primary")
    assert pass_policy.kind == "gain"
    assert pass_policy.threshold == pytest.approx(0.01)
    psi_policy = build_policy(config, "psi", "threshold")
    assert psi_policy.kind == "upper_abs"
    assert psi_policy.threshold == pytest.approx(0.05)
    memory_policy = build_policy(config, "memory_peak", "threshold")
    assert memory_policy.kind == "degradation_pct"
    assert memory_policy.threshold == pytest.approx(3.0)


def test_mde_warns_when_noise_exceeds_floor(config):
    policy = build_policy(config, "pass_at_1", "primary")
    assert policy.mde is not None
    assert policy.mde > policy.floor
    assert "MDE" in (policy.warning or "")


def test_bh_fdr_known_values():
    result = bh_fdr([0.001, 0.008, 0.039, 0.041], q=0.05)
    assert result["rejected"] == [True, True, True, True]
    result2 = bh_fdr([0.01, 0.03, 0.06, 0.07], q=0.05)
    assert result2["rejected"] == [True, False, False, False]
    assert result2["q_values"][0] == pytest.approx(0.04)


def test_paired_stats_zero_variance():
    stats = paired_stats([0.01] * 5)
    assert stats.mean == pytest.approx(0.01)
    assert stats.p_value == 0.0
    assert stats.ci_low == pytest.approx(0.01)
    assert paired_stats([0.0] * 5).p_value == 1.0


def test_g1_g2_pass_then_blocked_at_shadow(config, blocked_change):
    verdict = GateEngine(config).evaluate(blocked_change)
    assert verdict.decision == "blocked"
    statuses = {o.gate: o.status for o in verdict.outcomes}
    assert statuses["G0_static"] == "pass"
    assert statuses["G1_proxy"] == "pass"
    assert statuses["G2_full_offline"] == "pass"
    assert statuses["G3_shadow_replay"] == "not_run"
    assert verdict.audit["change"]["change_id"] == "hyperparam-lr-schedule-001"


def test_full_pipeline_promotes_with_approval(config, promote_change):
    verdict = GateEngine(config).evaluate(promote_change)
    assert verdict.decision == "promote"
    assert all(o.status == "pass" for o in verdict.outcomes)
    assert verdict.audit["change"]["compute_unit"] == 12


def test_g3_regression_rejects_even_if_g2_passed(config, promote_change):
    change = copy.deepcopy(promote_change)
    base = change.gate_metrics["G3_shadow_replay"]["pass_at_1"].baseline
    change.gate_metrics["G3_shadow_replay"]["pass_at_1"].candidate = [b - 0.002 for b in base]
    verdict = GateEngine(config).evaluate(change)
    assert verdict.decision == "reject"
    assert verdict.failed_gate == "G3_shadow_replay"


def test_guardrail_breach_rejects(config, promote_change):
    change = copy.deepcopy(promote_change)
    change.metrics["memory_peak"].candidate = [9.5, 9.6, 9.4, 9.5, 9.6]
    verdict = GateEngine(config).evaluate(change)
    assert verdict.decision == "reject"
    assert verdict.failed_gate == "G2_full_offline"
    detail = next(o for o in verdict.outcomes if o.gate == "G2_full_offline")
    assert detail.metrics["memory_peak"]["passed"] is False


def test_contamination_is_veto(config, blocked_change):
    change = copy.deepcopy(blocked_change)
    change.context["contamination"] = True
    verdict = GateEngine(config).evaluate(change)
    assert verdict.decision == "reject"
    assert verdict.failed_gate == "contamination"


def test_g0_requires_rollback_plan(config, blocked_change):
    change = copy.deepcopy(blocked_change)
    change.g0["rollback_plan"] = False
    verdict = GateEngine(config).evaluate(change)
    assert verdict.decision == "reject"
    assert verdict.failed_gate == "G0_static"
    assert "rollback_plan" in verdict.reasons[0]


def test_unpaired_or_short_runs_are_insufficient(config, blocked_change):
    change = copy.deepcopy(blocked_change)
    change.metrics["pass_at_1"].candidate = change.metrics["pass_at_1"].candidate[:3]
    verdict = GateEngine(config).evaluate(change)
    assert verdict.decision == "insufficient"
    assert "未配对" in " ".join(verdict.reasons)


def test_audit_is_idempotent_and_records_noise(config):
    change = ChangeSpec.load(EXAMPLES / "change_g2_blocked.json")
    engine = GateEngine(config)
    first = engine.evaluate(change)
    second = engine.evaluate(change)
    assert first.decision == second.decision
    assert [o.status for o in first.outcomes] == [o.status for o in second.outcomes]
    assert first.audit["change"]["fingerprint"] == second.audit["change"]["fingerprint"]
    assert first.audit["config_fingerprint"] == second.audit["config_fingerprint"]


def test_noise_override_changes_only_effective_noise(config):
    updated = config.with_noise({"psi": (0.015, 5), "pass_at_1": (0.006, 8)})
    assert updated.noise["psi"].sigma == 0.015
    assert updated.noise["pass_at_1"].n == 8
    assert updated.noise_overrides["psi"]["sigma"] == 0.015
    rows = calibration_table(updated)
    psi_row = next(r for r in rows if r["metric"] == "psi")
    assert psi_row["se"] < 0.01
    assert psi_row["guardrail_threshold"] == pytest.approx(0.05)


def test_v11_type_specific_floors():
    config = AcceptanceConfig.load(V11)
    assert config.raw["meta"]["version"] == "1.1"
    assert config.floor_for("decode_pct", "inference_kernel") == pytest.approx(8.0)
    assert config.floor_for("ttft_pct", "inference_kernel") == pytest.approx(10.0)
    assert config.floor_for("throughput_pct", "training_infra") == pytest.approx(5.0)
    assert config.floor_for("pass_at_1", "data_recipe") == pytest.approx(0.015)
    assert config.floor_for("pass_at_1", "architecture") == pytest.approx(0.015)
    assert config.floor_for("pass_at_1", "hyperparam") == pytest.approx(0.01)
    policy = build_policy(config, "decode_pct", "primary", change_type="inference_kernel")
    assert policy.threshold == pytest.approx(8.0)
    assert policy.source == "noise_aware"


def test_v11_guardrail_limits_are_explicit():
    config = AcceptanceConfig.load(V11)
    assert config.guardrail("memory_peak")["limit"] == pytest.approx(3.0)
    assert config.guardrail("error_rate")["limit"] == pytest.approx(1.02)
    assert config.guardrail("p99_latency")["limit"] == pytest.approx(15.0)
    assert config.guardrail("psi")["limit"] == pytest.approx(0.05)
    assert config.guardrail("safety_violation")["limit"] == pytest.approx(0.0)
    assert config.power == pytest.approx(0.8)
    assert config.validity["require_mde_below_floor"] is True


def test_v11_examples_still_route():
    config = AcceptanceConfig.load(V11)
    engine = GateEngine(config)
    blocked = engine.evaluate(ChangeSpec.load(EXAMPLES / "change_g2_blocked.json"))
    promoted = engine.evaluate(ChangeSpec.load(EXAMPLES / "change_full_promote.json"))
    assert blocked.decision == "blocked"
    assert promoted.decision == "promote"


def test_v11_calibration_changes_by_change_type():
    config = AcceptanceConfig.load(V11)
    kernel = {r["metric"]: r for r in calibration_table(config, change_type="inference_kernel")}
    training = {r["metric"]: r for r in calibration_table(config, change_type="training_infra")}
    assert kernel["decode_pct"]["primary_threshold"] == pytest.approx(8.0)
    assert kernel["ttft_pct"]["primary_threshold"] == pytest.approx(10.0)
    assert training["throughput_pct"]["primary_threshold"] == pytest.approx(5.0)


def test_change_spec_roundtrip():
    raw = json.loads((EXAMPLES / "change_g2_blocked.json").read_text(encoding="utf-8"))
    change = ChangeSpec.from_dict(raw)
    restored = ChangeSpec.from_dict(change.to_dict())
    assert restored.change_id == change.change_id
    assert restored.metrics["pass_at_1"].candidate == change.metrics["pass_at_1"].candidate
