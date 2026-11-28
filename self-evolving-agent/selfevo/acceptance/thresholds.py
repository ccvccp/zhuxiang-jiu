"""噪声感知阈值：把“通过门槛”从常数改成 max(effect_floor, k·SE)。

与源脚本的差异（见 docs/验收门禁.md）：
- 方向感知：lower_is_better 的指标以“改善幅度”参与比较；
- PSI 是上限型指标，阈值随噪声 **收紧**（floor − k·SE），而不是放宽；
- 主指标与门槛指标分别使用 k=1.65 / 2.33；
- 固定阈值模式与噪声模式显式区分，并标注来源。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from selfevo.acceptance.config import AcceptanceConfig, DEFAULT_GUARDRAIL_LIMITS

Z_POWER_80 = 0.8416  # 单侧 alpha=0.05、power=0.8 的正态分位


@dataclass(frozen=True)
class ThresholdPolicy:
    metric: str
    role: str
    kind: str  # gain | degradation_pct | ratio | upper_abs | max_count | observe
    direction: str
    unit: str
    floor: float
    sigma: float | None
    n: int | None
    se: float | None
    k: float
    threshold: float
    source: str
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def mde(self) -> float | None:
        if self.se is None:
            return None
        return (self.k + Z_POWER_80) * self.se


def _kind_for(metric: str, role: str, config: AcceptanceConfig) -> str:
    if role == "observe":
        return "observe"
    if metric == "psi":
        return "upper_abs"
    if metric in ("memory_peak", "p99_latency"):
        return "degradation_pct"
    if metric in ("error_rate", "oob_rate"):
        return "ratio"
    if metric == "safety_violation":
        return "max_count"
    if role == "primary":
        return "gain"
    spec = config.metrics.get(metric)
    if spec is not None and spec.value_kind == "ratio":
        return "ratio"
    return "degradation_pct"


def _floor_for(
    metric: str, kind: str, config: AcceptanceConfig, change_type: str | None = None
) -> tuple[float, str]:
    if kind == "upper_abs":
        limit = float(config.guardrail(metric).get("limit", config.floor_for(metric)))
        source = "config" if metric in (config.raw.get("calibration", {}).get("guardrail_limits") or {}) else "doc_default"
        if metric == "psi":
            source = "config"
        return limit, source
    if kind == "ratio":
        limit = float(config.guardrail(metric).get("limit", 1.02))
        return limit, "config" if metric in (config.raw.get("calibration", {}).get("guardrail_limits") or {}) else "doc_default"
    if kind == "max_count":
        return 0.0, "config"
    if kind == "degradation_pct":
        if metric in ("memory_peak", "p99_latency"):
            source = "config" if metric in (config.raw.get("calibration", {}).get("guardrail_limits") or {}) else "doc_default"
            return float(config.guardrail(metric).get("limit", 3.0)), source
        return config.floor_for(metric, change_type), "config"
    floor = config.floor_for(metric, change_type)
    source = "type_floor" if change_type and metric in config.change_type_floors.get(change_type, {}) else (
        "config" if metric in config.floors else "default"
    )
    return floor, source


def build_policy(
    config: AcceptanceConfig,
    metric: str,
    role: str,
    *,
    change_type: str | None = None,
) -> ThresholdPolicy:
    kind = _kind_for(metric, role, config)
    spec = config.metrics.get(metric)
    direction = spec.direction if spec else "higher_is_better"
    unit = spec.unit if spec else "abs"

    if kind == "observe":
        return ThresholdPolicy(metric, role, kind, direction, unit, 0.0, None, None, None, 0.0, 0.0, "observe")

    floor, floor_source = _floor_for(metric, kind, config, change_type)
    noise = config.noise.get(metric)
    sigma = noise.sigma if noise else None
    n = noise.n if noise else None
    se = (sigma / (n**0.5)) if (sigma is not None and n) else None
    k = config.k_primary if role == "primary" else config.k_threshold
    fixed = config.fixed_for(metric)

    warning: str | None = None
    if se is not None:
        source = "noise_aware"
        if kind in ("gain", "degradation_pct"):
            threshold = max(floor, k * se)
        elif kind == "ratio":
            threshold = max(floor, 1.0 + (k * se) / 100.0)
        elif kind == "upper_abs":
            # 上限型指标不随噪声放宽；判定使用单侧置信上界 <= floor
            threshold = floor
            warning = "上限型指标使用固定上限 + 单侧置信上界判定，不随噪声放宽"
        else:
            threshold = floor
    elif fixed is not None:
        source = "fixed"
        threshold = fixed
        warning = "缺少噪声标定，回退到 fixed_threshold"
    else:
        source = floor_source
        threshold = floor
        warning = "缺少噪声标定且无固定阈值，直接使用 effect_floor/默认值"

    if se is not None and kind == "gain" and floor > 0:
        mde = (k + Z_POWER_80) * se
        if mde > floor:
            warning = f"MDE={mde:.4f} > effect_floor={floor:.4f}，当前噪声/样本量难以检出目标增益"

    return ThresholdPolicy(
        metric=metric,
        role=role,
        kind=kind,
        direction=direction,
        unit=unit,
        floor=float(floor),
        sigma=sigma,
        n=n,
        se=se,
        k=k,
        threshold=float(threshold),
        source=source,
        warning=warning,
    )


def explain(config: AcceptanceConfig, *, change_type: str | None = None) -> list[ThresholdPolicy]:
    """以 G2 全量门禁为主视图给出策略；其余门禁只补充缺失指标的角色。

    G3/G4 的 primary 是“非退化”判定，不应覆盖 G2 的增益 floor，因此只从
    其他门禁补充 threshold/observe 角色。
    """
    gate_id = "G2_full_offline" if "G2_full_offline" in config.gates else next(iter(config.gates))
    primary, threshold, observe, _ = config.gate_metrics(
        gate_id, change_type or "", apply_override=bool(change_type)
    )
    roles: dict[str, str] = {}
    for metric in primary:
        roles[metric] = "primary"
    for metric in threshold:
        roles.setdefault(metric, "threshold")
    for metric in observe:
        roles.setdefault(metric, "observe")
    for gid, gate in config.gates.items():
        if gid == gate_id:
            continue
        for metric in gate.threshold:
            if metric not in roles or roles[metric] == "observe":
                roles[metric] = "threshold"
        for metric in gate.observe:
            roles.setdefault(metric, "observe")
    return [build_policy(config, metric, role, change_type=change_type) for metric, role in roles.items()]


def calibration_table(
    config: AcceptanceConfig,
    overrides: dict[str, tuple[float, int]] | None = None,
    *,
    change_type: str | None = None,
) -> list[dict[str, Any]]:
    """重标定表：逐指标展示 sigma/n/SE/floor/primary/guardrail/PSI 上限。"""
    overrides = overrides or {}
    roles = {policy.metric: policy.role for policy in explain(config, change_type=change_type)}
    guardrail_metrics = {m for gate in config.gates.values() for m in gate.threshold}
    rows: list[dict[str, Any]] = []
    for metric in config.metrics:
        if metric not in config.noise and metric not in overrides:
            continue
        sigma = overrides.get(metric, (config.noise[metric].sigma if metric in config.noise else 0.0,))[0]
        n = overrides[metric][1] if metric in overrides else (config.noise[metric].n if metric in config.noise else 1)
        se = sigma / (n**0.5)
        primary = build_policy(config, metric, "primary", change_type=change_type)
        guard = build_policy(config, metric, "threshold", change_type=change_type)
        floor = config.floor_for(metric, change_type)
        is_primary = roles.get(metric) == "primary"
        is_guardrail = metric in guardrail_metrics
        rows.append(
            {
                "metric": metric,
                "role": roles.get(metric, "observe"),
                "unit": config.metrics[metric].unit,
                "sigma": float(sigma),
                "n": int(n),
                "se": round(se, 4),
                "effect_floor": round(floor, 4),
                "primary_threshold": round(primary.threshold, 4) if is_primary else None,
                "guardrail_threshold": round(guard.threshold, 4) if is_guardrail else None,
                "primary_kind": primary.kind,
                "guardrail_kind": guard.kind,
                "is_primary": is_primary,
                "is_guardrail": is_guardrail,
            }
        )
    return rows


def overlay(config: AcceptanceConfig, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """生成可合并回配置的 overlay（仅 noise_aware 阈值，不改原文件）。"""
    return {
        "meta": {"source_config": config.path, "config_fingerprint": config.fingerprint},
        "calibration": {
            "mode": "noise_aware",
            "recalibrated_threshold": {
                row["metric"]: {
                    "primary_pass": (
                        row["primary_threshold"] if row["is_primary"] and row["primary_kind"] == "gain" else None
                    ),
                    "guardrail_max": (
                        row["guardrail_threshold"]
                        if row["is_guardrail"] and row["guardrail_kind"] in ("degradation_pct", "ratio", "max_count")
                        else None
                    ),
                    "upper_bound": (
                        row["guardrail_threshold"]
                        if row["is_guardrail"] and row["guardrail_kind"] == "upper_abs"
                        else None
                    ),
                    "se": row["se"],
                    "unit": row["unit"],
                    "sigma": row["sigma"],
                    "n": row["n"],
                    "kind": row["primary_kind"],
                }
                for row in rows
            },
        },
    }


def effective_floor_note(metric: str) -> str | None:
    if metric in DEFAULT_GUARDRAIL_LIMITS:
        return f"{metric} 的守护上限来自设计文档默认值，建议在配置中显式声明"
    return None
