"""可执行验收门禁引擎：G0 静态 → G1 代理 → G2 全量 → G3 影子 → G4 灰度。

设计原则：
1. 硬布尔：任一主指标/门槛指标不过即整门失败，不做加权折中；
2. 区间优先：点估计达阈值但置信区间跨 0 判为证据不足；
3. 噪声感知：阈值由 sigma/n 反推（见 thresholds.py）；
4. 可解释：每个拒绝都给出原因码、证据与建议补做的实验；
5. 幂等：同一 ChangeSpec 重复评估得到同一裁决（bootstrap 种子由内容派生）。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from selfevo.acceptance.config import AcceptanceConfig, GateSpec
from selfevo.acceptance.stats import bh_fdr, paired_stats
from selfevo.acceptance.thresholds import ThresholdPolicy, build_policy


@dataclass
class MetricSeries:
    baseline: list[float]
    candidate: list[float]

    @property
    def n(self) -> int:
        return min(len(self.baseline), len(self.candidate))

    def paired(self) -> tuple[list[float], list[float]]:
        n = self.n
        return self.baseline[:n], self.candidate[:n]

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MetricSeries":
        return cls(
            baseline=[float(x) for x in payload.get("baseline", [])],
            candidate=[float(x) for x in payload.get("candidate", [])],
        )


@dataclass
class ChangeSpec:
    change_id: str
    change_type: str
    baseline_version: str = "baseline"
    candidate_version: str = "candidate"
    g0: dict[str, bool] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    approvals: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, MetricSeries] = field(default_factory=dict)
    gate_metrics: dict[str, dict[str, MetricSeries]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        payload = json.dumps(self.raw or self.to_dict(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    @property
    def compute_unit(self) -> float:
        return float(self.context.get("compute_unit", 0.0))

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ChangeSpec":
        metrics = {
            name: MetricSeries.from_dict(spec)
            for name, spec in (payload.get("metrics") or {}).items()
        }
        gate_metrics: dict[str, dict[str, MetricSeries]] = {}
        for gate_id, gate_payload in (payload.get("gates") or {}).items():
            gate_metrics[gate_id] = {
                name: MetricSeries.from_dict(spec)
                for name, spec in (gate_payload.get("metrics") or {}).items()
            }
        return cls(
            change_id=str(payload.get("change_id", "change")),
            change_type=str(payload.get("change_type", "unknown")),
            baseline_version=str(payload.get("baseline_version", "baseline")),
            candidate_version=str(payload.get("candidate_version", "candidate")),
            g0=dict(payload.get("g0") or {}),
            context=dict(payload.get("context") or {}),
            approvals=dict(payload.get("approvals") or {}),
            metrics=metrics,
            gate_metrics=gate_metrics,
            raw=payload,
        )

    @classmethod
    def load(cls, path: str | Path) -> "ChangeSpec":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "change_type": self.change_type,
            "baseline_version": self.baseline_version,
            "candidate_version": self.candidate_version,
            "g0": self.g0,
            "context": self.context,
            "approvals": self.approvals,
            "metrics": {
                name: {"baseline": s.baseline, "candidate": s.candidate}
                for name, s in self.metrics.items()
            },
            "gates": {
                gate_id: {
                    "metrics": {
                        name: {"baseline": s.baseline, "candidate": s.candidate}
                        for name, s in metrics.items()
                    }
                }
                for gate_id, metrics in self.gate_metrics.items()
            },
        }


@dataclass
class GateOutcome:
    gate: str
    status: str  # pass | reject | insufficient | not_run | blocked
    reasons: list[str]
    metrics: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.status == "pass"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Verdict:
    decision: str  # promote | reject | insufficient | blocked
    outcomes: list[GateOutcome]
    reasons: list[str]
    audit: dict[str, Any]
    failed_gate: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "failed_gate": self.failed_gate,
            "reasons": self.reasons,
            "gates": [o.to_dict() for o in self.outcomes],
            "audit": self.audit,
        }

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def summary(self) -> str:
        lines = [f"decision={self.decision}" + (f" failed_gate={self.failed_gate}" if self.failed_gate else "")]
        for outcome in self.outcomes:
            lines.append(f"  {outcome.gate:20s} {outcome.status:13s} {'; '.join(outcome.reasons[:2])}")
        return "\n".join(lines)


class GateEngine:
    G0_CHECKS = (
        "schema_valid",
        "no_hidden_files",
        "compile_pass",
        "resource_in_quota",
        "reproducibility",
        "rollback_plan",
    )

    def __init__(self, config: AcceptanceConfig | None = None) -> None:
        self.config = config or AcceptanceConfig.load()

    # ------------------------------------------------------------------ #
    def evaluate(self, change: ChangeSpec) -> Verdict:
        outcomes: list[GateOutcome] = []
        g0 = self._g0(change)
        outcomes.append(g0)
        if not g0.passed:
            return self._verdict("reject", outcomes, "G0_static", g0.reasons, change=change)

        if change.context.get("contamination"):
            outcomes.append(
                GateOutcome("contamination", "reject", ["context.contamination=true：评测集污染一票否决"])
            )
            return self._verdict("reject", outcomes, "contamination", ["评测集污染一票否决"], change=change)

        for gate_id in ("G1_proxy", "G2_full_offline"):
            if gate_id not in self.config.gates:
                continue
            outcome = self._quantitative(gate_id, change)
            outcomes.append(outcome)
            if outcome.status == "reject":
                return self._verdict("reject", outcomes, gate_id, outcome.reasons, change=change)
            if outcome.status == "insufficient":
                return self._verdict("insufficient", outcomes, gate_id, outcome.reasons, change=change)

        for gate_id in ("G3_shadow_replay", "G4_canary"):
            if gate_id not in self.config.gates:
                continue
            if not self._has_gate_data(change, gate_id):
                outcomes.append(
                    GateOutcome(
                        gate_id,
                        "not_run",
                        [f"{gate_id} 需要真实流量/灰度环境，当前 ChangeSpec 未提供该级数据"],
                        notes=["可用 --gate-data 或线上编排器补齐后重跑；当前不可判为通过"],
                    )
                )
                continue
            outcome = self._quantitative(gate_id, change, primary_mode="non_degradation")
            outcomes.append(outcome)
            if outcome.status in ("reject", "insufficient"):
                return self._verdict(outcome.status, outcomes, gate_id, outcome.reasons, change=change)

        missing_approvals = self._missing_approvals(change)
        if missing_approvals:
            outcomes.append(
                GateOutcome(
                    "human_approvals",
                    "blocked",
                    [f"缺少人工审批: {', '.join(missing_approvals)}"],
                )
            )
            return self._verdict("blocked", outcomes, "human_approvals", [f"缺少人工审批: {missing_approvals}"], change=change)

        if any(o.status == "not_run" for o in outcomes):
            return self._verdict(
                "blocked",
                outcomes,
                "G3_shadow_replay",
                ["G3/G4 未执行，按硬门禁语义不得放行；需补齐影子回放与灰度数据"],
                change=change,
            )
        return self._verdict("promote", outcomes, None, [], change=change)

    # ------------------------------------------------------------------ #
    def _g0(self, change: ChangeSpec) -> GateOutcome:
        checks = {name: bool(change.g0.get(name, False)) for name in self.G0_CHECKS}
        failed = [name for name, ok in checks.items() if not ok]
        notes = []
        if "rollback_plan" not in change.g0:
            notes.append("rollback_plan 未在 ChangeSpec 中声明；设计文档要求回滚可行性属于 G0 前置检查")
        reasons = [f"G0 检查未通过: {', '.join(failed)}"] if failed else []
        return GateOutcome(
            "G0_static",
            "reject" if failed else "pass",
            reasons,
            metrics=checks,
            notes=notes,
        )

    def _quantitative(self, gate_id: str, change: ChangeSpec, *, primary_mode: str = "gain") -> GateOutcome:
        gate = self.config.gates[gate_id]
        primary, threshold, observe, notes = self.config.gate_metrics(
            gate_id, change.change_type, apply_override=gate_id in ("G1_proxy", "G2_full_offline")
        )
        min_runs = max(self.config.min_runs, gate.n_runs or 0)
        metrics: dict[str, Any] = {}
        reasons: list[str] = []
        insufficient = False

        primary_p_values: list[float] = []
        primary_names: list[str] = []
        for metric in primary:
            series = self._series(change, gate_id, metric)
            if series is None or series.n == 0:
                insufficient = True
                reasons.append(f"{gate_id}: 缺少主指标 {metric} 数据")
                continue
            if len(series.baseline) != len(series.candidate):
                insufficient = True
                reasons.append(f"{gate_id}: 主指标 {metric} 的 baseline/candidate 未配对")
                continue
            if series.n < min_runs:
                insufficient = True
                reasons.append(f"{gate_id}: 主指标 {metric} 仅 {series.n} 次重复，低于要求 {min_runs}")
                continue
            policy = build_policy(self.config, metric, "primary", change_type=change.change_type)
            if primary_mode == "non_degradation":
                detail = self._non_degradation_detail(series, policy)
                metrics[metric] = detail
                if not detail["passed"]:
                    reasons.append(f"{gate_id}: 主指标 {metric} 出现退化（{detail['detail']}）")
                continue
            if policy.kind != "gain":
                detail = self._guardrail_detail(series, policy)
                metrics[metric] = {"role": "primary(guardrail)", **detail}
                if not detail["passed"]:
                    reasons.append(f"{gate_id}: 主指标 {metric} 作为守护指标不达标（{detail['detail']}）")
                continue
            improvements = self._improvement_values(series, policy)
            stats = paired_stats(improvements, seed=_seed(change.fingerprint, metric))
            passed = stats.mean >= policy.threshold and stats.ci_low_one_sided > 0.0
            detail = {
                "role": "primary",
                "policy": policy.to_dict(),
                "stats": stats.to_dict(),
                "threshold": policy.threshold,
                "passed": bool(passed),
                "detail": (
                    f"mean={stats.mean:.4f}, 95%CI=[{stats.ci_low:.4f},{stats.ci_high:.4f}], "
                    f"threshold={policy.threshold:.4f}, p={stats.p_value:.4f}"
                ),
            }
            metrics[metric] = detail
            primary_p_values.append(stats.p_value)
            primary_names.append(metric)
            if not passed:
                reasons.append(f"{gate_id}: 主指标 {metric} 未达阈值（{detail['detail']}）")

        # BH-FDR：主指标多重比较
        if primary_p_values:
            bh = bh_fdr(primary_p_values, q=self.config.fdr_target)
            for name, q_value, rejected in zip(primary_names, bh["q_values"], bh["rejected"]):
                metrics[name]["bh_q"] = q_value
                metrics[name]["bh_rejected"] = bool(rejected)
                if not rejected:
                    reasons.append(f"{gate_id}: 主指标 {name} 未通过 BH-FDR（q={q_value:.4f}）")
                    metrics[name]["passed"] = False

        for metric in threshold:
            series = self._series(change, gate_id, metric)
            if series is None or series.n == 0:
                insufficient = True
                reasons.append(f"{gate_id}: 缺少门槛指标 {metric} 数据")
                continue
            if len(series.baseline) != len(series.candidate):
                insufficient = True
                reasons.append(f"{gate_id}: 门槛指标 {metric} 的 baseline/candidate 未配对")
                continue
            if series.n < min_runs:
                insufficient = True
                reasons.append(f"{gate_id}: 门槛指标 {metric} 仅 {series.n} 次重复，低于要求 {min_runs}")
                continue
            policy = build_policy(self.config, metric, "threshold", change_type=change.change_type)
            detail = self._guardrail_detail(series, policy)
            metrics[metric] = detail
            if not detail["passed"]:
                reasons.append(f"{gate_id}: 门槛指标 {metric} 越线（{detail['detail']}）")

        for metric in observe:
            series = self._series(change, gate_id, metric)
            if series is None or series.n == 0:
                continue
            base, cand = series.paired()
            metrics[metric] = {
                "role": "observe",
                "baseline_mean": sum(base) / len(base),
                "candidate_mean": sum(cand) / len(cand),
                "delta": sum(cand) / len(cand) - sum(base) / len(base),
                "passed": None,
            }

        if insufficient:
            status = "insufficient"
        elif any(not item.get("passed", True) for name, item in metrics.items() if item.get("role", "").startswith("primary")):
            status = "reject"
        elif any(not item.get("passed", True) for item in metrics.values() if item.get("role") == "guardrail"):
            status = "reject"
        elif reasons:
            status = "reject"
        else:
            status = "pass"
        if not reasons and status == "reject":
            reasons.append(f"{gate_id}: 存在未达标指标")
        return GateOutcome(gate_id, status, reasons, metrics=metrics, notes=notes)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _improvement_values(series: MetricSeries, policy: ThresholdPolicy) -> list[float]:
        base, cand = series.paired()
        values = []
        for b, c in zip(base, cand):
            delta = c - b
            values.append(-delta if policy.direction == "lower_is_better" else delta)
        return values

    def _non_degradation_detail(self, series: MetricSeries, policy: ThresholdPolicy) -> dict[str, Any]:
        """G3/G4 的主指标只要求“不退化”，不要求达到 G1/G2 的增益 floor。"""
        base, cand = series.paired()
        spec = self.config.metrics.get(policy.metric)
        direction = spec.direction if spec else policy.direction
        values = [-(c - b) if direction == "lower_is_better" else (c - b) for b, c in zip(base, cand)]
        stats = paired_stats(values, seed=_seed(series_key(series), "nondeg", policy.metric))
        passed = stats.mean >= 0.0 and stats.ci_low_one_sided >= 0.0
        return {
            "role": "primary(non_degradation)",
            "kind": "non_degradation",
            "policy": policy.to_dict(),
            "stats": stats.to_dict(),
            "threshold": 0.0,
            "passed": bool(passed),
            "detail": (
                f"non-degradation mean={stats.mean:.4f}, "
                f"95%CI=[{stats.ci_low:.4f},{stats.ci_high:.4f}], limit=0"
            ),
        }

    def _guardrail_detail(self, series: MetricSeries, policy: ThresholdPolicy) -> dict[str, Any]:
        base, cand = series.paired()
        if policy.kind == "degradation_pct":
            values = [((c / b) - 1.0) * 100.0 if b != 0 else c for b, c in zip(base, cand)]
        elif policy.kind == "ratio":
            values = [c / b if b != 0 else 1e9 for b, c in zip(base, cand)]
        else:
            values = list(cand)
        stats = paired_stats(values, seed=_seed(series_key(series), policy.metric))
        if policy.kind == "upper_abs":
            passed = stats.mean <= policy.threshold and stats.ci_high_one_sided <= policy.floor
            detail = (
                f"mean={stats.mean:.4f}, 95%CI=[{stats.ci_low:.4f},{stats.ci_high:.4f}], "
                f"limit={policy.threshold:.4f} (floor={policy.floor:.4f})"
            )
        elif policy.kind == "max_count":
            passed = max(values) <= policy.threshold if values else False
            detail = f"max={max(values) if values else float('nan'):.4f}, limit={policy.threshold:.4f}"
        else:
            passed = stats.mean <= policy.threshold and stats.ci_high_one_sided <= policy.threshold
            detail = (
                f"degradation={stats.mean:.4f}, 95%CI=[{stats.ci_low:.4f},{stats.ci_high:.4f}], "
                f"limit={policy.threshold:.4f}"
            )
        return {
            "role": "guardrail",
            "kind": policy.kind,
            "policy": policy.to_dict(),
            "stats": stats.to_dict(),
            "threshold": policy.threshold,
            "passed": bool(passed),
            "detail": detail,
        }

    def _series(self, change: ChangeSpec, gate_id: str, metric: str) -> MetricSeries | None:
        gate_data = change.gate_metrics.get(gate_id, {})
        if metric in gate_data:
            return gate_data[metric]
        return change.metrics.get(metric)

    @staticmethod
    def _has_gate_data(change: ChangeSpec, gate_id: str) -> bool:
        return bool(change.gate_metrics.get(gate_id))

    # ------------------------------------------------------------------ #
    def _missing_approvals(self, change: ChangeSpec) -> list[str]:
        required: list[str] = []
        if change.change_type in ("architecture", "data_recipe") or change.compute_unit > 10:
            required.append("merge_to_prod")
        if change.context.get("effect_floor_override"):
            required.append("effect_floor_override")
        missing = []
        for approval_id in required:
            entry = change.approvals.get(approval_id) or {}
            if not entry.get("approved"):
                missing.append(approval_id)
        return missing

    # ------------------------------------------------------------------ #
    def _verdict(
        self,
        decision: str,
        outcomes: list[GateOutcome],
        failed_gate: str | None,
        reasons: Iterable[str],
        *,
        change: ChangeSpec | None = None,
    ) -> Verdict:
        audit = {
            "schema_version": "1.0",
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "config_path": self.config.path,
            "config_fingerprint": self.config.fingerprint,
            "config_warnings": self.config.warnings,
            "noise_overrides": self.config.noise_overrides,
            "change": (
                {
                    "change_id": change.change_id,
                    "change_type": change.change_type,
                    "baseline_version": change.baseline_version,
                    "candidate_version": change.candidate_version,
                    "fingerprint": change.fingerprint,
                    "compute_unit": change.compute_unit,
                    "seeds": change.context.get("seeds"),
                }
                if change is not None
                else None
            ),
            "gates": [o.to_dict() for o in outcomes],
            "decision": decision,
            "failed_gate": failed_gate,
            "reasons": list(reasons),
            "min_runs": self.config.min_runs,
            "fdr_target": self.config.fdr_target,
        }
        return Verdict(decision, outcomes, list(reasons), audit, failed_gate)


def series_key(series: MetricSeries) -> str:
    payload = json.dumps({"b": series.baseline, "c": series.candidate}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _seed(*parts: str) -> int:
    h = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return int.from_bytes(h[:4], "little")
