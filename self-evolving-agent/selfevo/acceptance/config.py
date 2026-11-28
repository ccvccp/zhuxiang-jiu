"""验收门禁配置：加载、校验与规范化。

对应 `acceptance/acceptance_gate_config.yaml`（源自设计实施方案第六章）。
加载器只做解释与校验，不修改原配置；缺失的守护指标阈值会以
“设计文档默认值”补齐，并在 `warnings` 中显式记录来源。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

def _default_config_path() -> Path:
    # WinFsp/rclone 挂载卷上 Path.resolve() 会抛 WinError 0, 回退 absolute()
    try:
        return Path(__file__).resolve().parents[2] / "acceptance" / "acceptance_gate_config.yaml"
    except OSError:
        return Path(__file__).absolute().parents[2] / "acceptance" / "acceptance_gate_config.yaml"


DEFAULT_CONFIG_PATH = _default_config_path()

# 《设计与实施方案》表 6 的示例阈值，用于提示配置中的 effect_floor 是否偏低
DOC_RECOMMENDED_FLOOR = {
    "ttft_pct": 10.0,
    "decode_pct": 8.0,
    "throughput_pct": 5.0,
    "pass_at_1": 0.015,
}

# 原配置未显式给出的守护指标上限；取设计文档表 6 的口径
DEFAULT_GUARDRAIL_LIMITS = {
    "memory_peak": {"mode": "degradation_pct", "limit": 3.0},
    "error_rate": {"mode": "ratio", "limit": 1.02},
    "oob_rate": {"mode": "ratio", "limit": 1.02},
    "p99_latency": {"mode": "degradation_pct", "limit": 15.0},
    "safety_violation": {"mode": "max_count", "limit": 0.0},
    "psi": {"mode": "upper_abs", "limit": 0.05},
}


@dataclass(frozen=True)
class MetricDef:
    name: str
    desc: str
    direction: str  # lower_is_better | higher_is_better
    unit: str
    value_kind: str  # relative_pct | absolute | ratio | count


@dataclass(frozen=True)
class NoiseSpec:
    sigma: float
    n: int
    unit: str


@dataclass(frozen=True)
class GateSpec:
    gate_id: str
    name: str
    purpose: str
    primary: tuple[str, ...]
    threshold: tuple[str, ...]
    observe: tuple[str, ...]
    n_runs: int
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class AcceptanceConfig:
    path: str
    raw: dict[str, Any]
    metrics: dict[str, MetricDef]
    noise: dict[str, NoiseSpec]
    floors: dict[str, float]
    change_type_floors: dict[str, dict[str, float]]
    fixed: dict[str, float]
    guardrail_limits: dict[str, dict[str, Any]]
    k_primary: float
    k_threshold: float
    gates: dict[str, GateSpec]
    validity: dict[str, Any]
    approvals: list[dict[str, Any]]
    overrides: dict[str, dict[str, Any]]
    noise_overrides: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ #
    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(Path(self.path).read_bytes()).hexdigest()[:16]

    @property
    def fdr_target(self) -> float:
        return float(self.validity.get("fdr_target", 0.05))

    @property
    def min_runs(self) -> int:
        return int(self.validity.get("min_runs", 3))

    @property
    def power(self) -> float:
        return float(self.validity.get("power", 0.8))

    def floor_for(self, metric: str, change_type: str | None = None) -> float:
        if change_type:
            per_type = self.change_type_floors.get(change_type, {})
            if metric in per_type:
                return float(per_type[metric])
        return float(self.floors.get(metric, 0.0))

    def fixed_for(self, metric: str) -> float | None:
        value = self.fixed.get(metric)
        if value is None:
            return None
        spec = self.metrics.get(metric)
        if spec is not None and spec.direction == "lower_is_better":
            return abs(float(value))
        return float(value)

    def guardrail(self, metric: str) -> dict[str, Any]:
        return self.guardrail_limits.get(metric, {"mode": "degradation_pct", "limit": self.floor_for(metric)})

    def with_noise(self, overrides: dict[str, tuple[float, int]]) -> "AcceptanceConfig":
        """返回覆盖了 sigma/n 的副本；用于团队实测噪声的临时标定。"""
        import copy

        clone = copy.deepcopy(self)
        for metric, (sigma, n) in overrides.items():
            if metric not in clone.metrics:
                raise KeyError(f"未知指标: {metric}")
            clone.noise[metric] = NoiseSpec(float(sigma), int(n), clone.metrics[metric].unit)
            clone.noise_overrides[metric] = {"sigma": float(sigma), "n": int(n)}
        if overrides:
            clone.warnings.append(f"已用实测噪声覆盖 {len(overrides)} 个指标: {sorted(overrides)}")
        return clone

    # ------------------------------------------------------------------ #
    @classmethod
    def load(cls, path: str | Path | None = None) -> "AcceptanceConfig":
        p = Path(path) if path else DEFAULT_CONFIG_PATH
        if not p.exists():
            raise FileNotFoundError(f"门禁配置不存在: {p}")
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("门禁配置顶层必须是 mapping")
        return cls.from_dict(raw, path=str(p))

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, path: str = "<memory>") -> "AcceptanceConfig":
        warnings: list[str] = []
        metrics_raw = raw.get("metrics_dict") or {}
        metrics: dict[str, MetricDef] = {}
        for name, spec in metrics_raw.items():
            unit = str(spec.get("unit", "abs"))
            metrics[name] = MetricDef(
                name=name,
                desc=str(spec.get("desc", "")),
                direction=str(spec.get("direction", "higher_is_better")),
                unit=unit,
                value_kind=_value_kind(name, unit),
            )

        cal = raw.get("calibration") or {}
        noise: dict[str, NoiseSpec] = {}
        for name, spec in (cal.get("eval_noise") or {}).items():
            noise[name] = NoiseSpec(float(spec["sigma"]), int(spec["n"]), str(spec.get("unit", "abs")))

        floor_raw = cal.get("effect_floor") or {}
        floors: dict[str, float] = {}
        for name in metrics:
            key = _floor_key(name)
            if key in floor_raw:
                floors[name] = abs(float(floor_raw[key]))
        fixed_raw = cal.get("fixed_threshold") or {}
        fixed: dict[str, float] = {}
        for name in metrics:
            key = _floor_key(name)
            if key in fixed_raw:
                fixed[name] = abs(float(fixed_raw[key]))
        type_floor_raw = cal.get("effect_floor_by_change_type") or {}
        change_type_floors: dict[str, dict[str, float]] = {}
        for change_type, per_metric in type_floor_raw.items():
            mapped: dict[str, float] = {}
            for name, value in (per_metric or {}).items():
                metric = _metric_from_floor_key(name)
                if metric not in metrics:
                    warnings.append(f"effect_floor_by_change_type[{change_type}] 引用了未知指标: {name}")
                    continue
                mapped[metric] = abs(float(value))
            change_type_floors[str(change_type)] = mapped
        unknown_floor = set(floor_raw) - {_floor_key(m) for m in metrics}
        if unknown_floor:
            warnings.append(f"effect_floor 中存在未映射到 metrics_dict 的键: {sorted(unknown_floor)}")

        guardrail_limits = dict(DEFAULT_GUARDRAIL_LIMITS)
        guardrail_limits.update(cal.get("guardrail_limits") or {})
        if "psi" in floors:
            guardrail_limits["psi"] = {"mode": "upper_abs", "limit": floors["psi"]}

        k = cal.get("k") or {}
        k_primary = float(k.get("primary", 1.65))
        k_threshold = float(k.get("threshold_metric", 2.33))

        gates: dict[str, GateSpec] = {}
        for gate_id, spec in (raw.get("gates") or {}).items():
            gates[gate_id] = GateSpec(
                gate_id=gate_id,
                name=str(spec.get("name", gate_id)),
                purpose=str(spec.get("purpose", "")),
                primary=tuple(spec.get("metrics", {}).get("primary", [])),
                threshold=tuple(spec.get("metrics", {}).get("threshold", [])),
                observe=tuple(spec.get("metrics", {}).get("observe", [])),
                n_runs=int((spec.get("data") or {}).get("n_runs", 0)),
                raw=spec,
            )

        order = (raw.get("meta") or {}).get("pipeline_order") or list(gates)
        missing_order = [g for g in order if g not in gates]
        if missing_order:
            warnings.append(f"pipeline_order 中缺少 gates 定义: {missing_order}")

        # 交叉校验
        for gate in gates.values():
            for metric in gate.primary + gate.threshold + gate.observe:
                if metric not in metrics:
                    warnings.append(f"{gate.gate_id} 引用了 metrics_dict 未定义的指标: {metric}")
            for metric in gate.primary:
                if metric not in noise and metric not in fixed:
                    warnings.append(f"{gate.gate_id} 主指标 {metric} 缺少噪声/固定阈值标定")
            for metric in gate.threshold:
                if metric not in noise and metric not in fixed and metric not in guardrail_limits:
                    warnings.append(f"{gate.gate_id} 门槛指标 {metric} 缺少噪声/固定阈值与守护上限")
            if gate.n_runs and gate.n_runs < int((raw.get("statistical_validity") or {}).get("min_runs", 3)):
                warnings.append(f"{gate.gate_id} 要求 {gate.n_runs} 次重复，低于 min_runs")

        covered_by_type = {metric for per_type in change_type_floors.values() for metric in per_type}
        for metric, floor in floors.items():
            doc_floor = DOC_RECOMMENDED_FLOOR.get(metric)
            if doc_floor is not None and floor + 1e-12 < doc_floor:
                if metric in covered_by_type:
                    warnings.append(
                        f"effect_floor[{metric}]={floor} 是兜底值，低于表 6 的 {doc_floor}；"
                        "命名改进类型已由 effect_floor_by_change_type 覆盖"
                    )
                else:
                    warnings.append(
                        f"effect_floor[{metric}]={floor} 低于设计文档表 6 的建议值 {doc_floor}；"
                        "请确认是否刻意放宽"
                    )
        if "ttft_pct" in fixed and fixed["ttft_pct"] < 0:
            warnings.append("fixed_threshold.ttft_pct 为负数，已按“改善幅度”取绝对值；建议配置为正的幅度")
        if "budget.compute_unit" in str(raw.get("human_approvals")):
            warnings.append("人工审批条件引用 budget.compute_unit，但门禁预算字段为 max_compute_unit")
        g2 = gates.get("G2_full_offline")
        if g2 and g2.n_runs > int((raw.get("statistical_validity") or {}).get("min_runs", 3)):
            warnings.append("G2 要求 n_runs=5，而 min_runs=3；实际判定将按 G2 的更高要求执行")

        return cls(
            path=path,
            raw=raw,
            metrics=metrics,
            noise=noise,
            floors=floors,
            change_type_floors=change_type_floors,
            fixed=fixed,
            guardrail_limits=guardrail_limits,
            k_primary=k_primary,
            k_threshold=k_threshold,
            gates=gates,
            validity=dict(raw.get("statistical_validity") or {}),
            approvals=list(raw.get("human_approvals") or []),
            overrides=dict(raw.get("change_type_overrides") or {}),
            warnings=warnings,
        )

    # ------------------------------------------------------------------ #
    def gate_metrics(
        self, gate_id: str, change_type: str, *, apply_override: bool = True
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """返回 (primary, threshold, observe, notes)，应用改进类型覆盖。"""
        gate = self.gates[gate_id]
        primary = list(gate.primary)
        observe = list(gate.observe)
        notes: list[str] = []
        override = self.overrides.get(change_type) if apply_override else None
        if override and override.get("primary"):
            new_primary = [m for m in override["primary"] if m in self.metrics]
            de_emphasize = [m for m in override.get("de_emphasize", []) if m in self.metrics]
            moved = [m for m in primary if m not in new_primary]
            primary = new_primary
            observe = list(dict.fromkeys(observe + moved))
            for metric in de_emphasize:
                if metric in primary:
                    primary.remove(metric)
                    observe.append(metric)
            notes.append(f"change_type={change_type} 覆盖主指标为 {primary}")
        observe = [m for m in dict.fromkeys(observe) if m not in primary and m not in gate.threshold]
        return primary, list(gate.threshold), observe, notes


def _floor_key(metric: str) -> str:
    return {"pass_at_1": "pass_at_1_abs", "psi": "psi_abs"}.get(metric, metric)


def _metric_from_floor_key(key: str) -> str:
    return {"pass_at_1_abs": "pass_at_1", "psi_abs": "psi"}.get(key, key)


def _value_kind(name: str, unit: str) -> str:
    if name.endswith("_pct"):
        return "relative_pct"
    if unit == "ratio":
        return "ratio"
    if unit == "count":
        return "count"
    return "absolute"
