"""架构缺陷目录、阈值规则检测与多源融合。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from selfevo.perception.profile import PerceptionConfig, ProfileReport

DEFECT_CATALOG: dict[str, dict[str, str]] = {
    "overfitting": {
        "name": "过拟合",
        "description": "训练集表现显著优于测试集，泛化间隙过大",
        "family": "regularization",
    },
    "underfitting": {
        "name": "欠拟合 / 容量不足",
        "description": "训练与测试表现同时偏低，模型容量或优化不足",
        "family": "capacity",
    },
    "structural_redundancy": {
        "name": "结构冗余",
        "description": "隐藏层宽度远超数据有效秩，参数利用率低",
        "family": "structure",
    },
    "dead_units": {
        "name": "死亡神经元",
        "description": "大量隐藏单元在激活后恒为零，容量被浪费",
        "family": "optimization",
    },
    "vanishing_gradient": {
        "name": "梯度衰减",
        "description": "浅层梯度显著小于深层，参数几乎不更新",
        "family": "optimization",
    },
    "latency_bottleneck": {
        "name": "推理延迟瓶颈",
        "description": "单样本推理延迟超出预算，难以满足实时部署",
        "family": "efficiency",
    },
    "calibration_error": {
        "name": "置信度校准偏差",
        "description": "预测置信度与实际正确率不匹配，影响决策可靠性",
        "family": "reliability",
    },
    "class_imbalance": {
        "name": "类别召回不均衡",
        "description": "少数类召回显著低于多数类，存在系统性偏差",
        "family": "data",
    },
    "distribution_sensitivity": {
        "name": "分布漂移敏感",
        "description": "分布漂移后精度下降明显，鲁棒性不足",
        "family": "robustness",
    },
    "training_instability": {
        "name": "训练不稳定",
        "description": "损失反弹或梯度方差过大，优化过程不稳定",
        "family": "optimization",
    },
}


@dataclass
class Defect:
    code: str
    severity: float
    confidence: float
    evidence: dict[str, Any] = field(default_factory=dict)
    layers: list[int] = field(default_factory=list)
    source: str = "rule"
    actions: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return DEFECT_CATALOG.get(self.code, {}).get("name", self.code)

    @property
    def description(self) -> str:
        return DEFECT_CATALOG.get(self.code, {}).get("description", "")

    @property
    def family(self) -> str:
        return DEFECT_CATALOG.get(self.code, {}).get("family", "unknown")

    @property
    def score(self) -> float:
        return float(self.severity * self.confidence)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "description": self.description,
            "family": self.family,
            "severity": self.severity,
            "confidence": self.confidence,
            "score": self.score,
            "evidence": self.evidence,
            "layers": self.layers,
            "source": self.source,
            "actions": self.actions,
        }

    def merge(self, other: "Defect") -> "Defect":
        """融合同一缺陷的规则证据与模式识别证据。"""
        confidence = 1.0 - (1.0 - self.confidence) * (1.0 - other.confidence)
        evidence = dict(self.evidence)
        evidence.update({f"pattern_{k}": v for k, v in other.evidence.items()})
        sources = sorted({self.source, other.source})
        pattern_severity = other.severity * 0.75 if other.source == "pattern" else other.severity
        rule_severity = self.severity * 0.75 if self.source == "pattern" else self.severity
        return Defect(
            code=self.code,
            severity=max(rule_severity, pattern_severity),
            confidence=float(min(1.0, confidence)),
            evidence=evidence,
            layers=sorted(set(self.layers) | set(other.layers)),
            source="+".join(sources),
            actions=list(dict.fromkeys(self.actions + other.actions)),
        )


def _sev(value: float, threshold: float, span: float) -> float:
    if span <= 0:
        return 0.0
    return float(min(1.0, max(0.0, (value - threshold) / span)))


def detect_by_thresholds(report: ProfileReport, config: PerceptionConfig | None = None) -> list[Defect]:
    """基于可解释阈值的缺陷检测（论文 4.2.1）。"""
    cfg = config or PerceptionConfig()
    ind = report.indicators
    defects: list[Defect] = []

    gap = ind["generalization_gap"]
    if gap > cfg.max_gap:
        defects.append(
            Defect(
                code="overfitting",
                severity=_sev(gap, cfg.max_gap, 0.12),
                confidence=0.9 if report.accuracy > 0.7 else 0.7,
                evidence={
                    "train_accuracy": round(report.train_accuracy, 4),
                    "test_accuracy": round(report.accuracy, 4),
                    "gap": round(gap, 4),
                    "threshold": cfg.max_gap,
                },
            )
        )

    if report.accuracy < cfg.target_accuracy and gap <= cfg.max_gap:
        defects.append(
            Defect(
                code="underfitting",
                severity=_sev(cfg.target_accuracy - report.accuracy, 0.0, 0.12),
                confidence=0.8,
                evidence={
                    "test_accuracy": round(report.accuracy, 4),
                    "target": cfg.target_accuracy,
                    "gap": round(gap, 4),
                },
            )
        )

    redundancy = ind["redundancy_index"]
    if redundancy > cfg.max_redundancy:
        weak_layers = [
            x["index"]
            for x in report.layers
            if x["rank_utilization"] < 0.35 and x["width"] >= 64
        ]
        defects.append(
            Defect(
                code="structural_redundancy",
                severity=_sev(redundancy, cfg.max_redundancy, 0.4),
                confidence=0.85,
                evidence={
                    "redundancy_index": round(redundancy, 4),
                    "param_ratio": round(ind["param_ratio"], 3),
                    "rank_utilization_mean": round(ind["rank_utilization_mean"], 4),
                    "params": report.params,
                    "param_budget": cfg.param_budget,
                },
                layers=weak_layers,
            )
        )

    dead = ind["dead_ratio_max"]
    if dead > cfg.max_dead_ratio:
        worst = max(report.layers, key=lambda x: x["dead_ratio"])
        defects.append(
            Defect(
                code="dead_units",
                severity=_sev(dead, cfg.max_dead_ratio, 0.5),
                confidence=0.9,
                evidence={
                    "dead_ratio_max": round(dead, 4),
                    "layer": worst["index"],
                    "activation": worst["activation"],
                    "threshold": cfg.max_dead_ratio,
                },
                layers=[int(worst["index"])],
            )
        )

    grad_balance = ind["grad_balance"]
    if grad_balance < cfg.min_grad_balance and len(report.layers) >= 2:
        weak = [
            g["index"]
            for g in report.gradients[:-1]
            if g["grad_norm"] < 0.25 * max(x["grad_norm"] for x in report.gradients[:-1])
        ]
        defects.append(
            Defect(
                code="vanishing_gradient",
                severity=_sev(cfg.min_grad_balance - grad_balance, 0.0, cfg.min_grad_balance),
                confidence=0.85,
                evidence={
                    "grad_balance": round(grad_balance, 5),
                    "first_last_ratio": round(ind["grad_first_last"], 5),
                    "threshold": cfg.min_grad_balance,
                },
                layers=weak,
            )
        )

    latency_ratio = ind["latency_ratio"]
    if latency_ratio > 1.0:
        heaviest = max(report.timing["layers"], key=lambda x: x["flops"])
        defects.append(
            Defect(
                code="latency_bottleneck",
                severity=_sev(latency_ratio, 1.0, 2.0),
                confidence=0.9,
                evidence={
                    "latency_ms": round(report.latency_ms, 4),
                    "budget_ms": cfg.latency_budget_ms,
                    "ratio": round(latency_ratio, 3),
                    "flops": report.flops,
                },
                layers=[int(heaviest["index"])],
            )
        )

    if report.ece > cfg.max_ece:
        defects.append(
            Defect(
                code="calibration_error",
                severity=_sev(report.ece, cfg.max_ece, 0.15),
                confidence=0.75,
                evidence={"ece": round(report.ece, 4), "threshold": cfg.max_ece},
            )
        )

    if ind["recall_gap"] > cfg.max_recall_gap:
        worst_class = int(min(range(len(report.metrics["per_class_recall"])), key=lambda i: report.metrics["per_class_recall"][i]))
        defects.append(
            Defect(
                code="class_imbalance",
                severity=_sev(ind["recall_gap"], cfg.max_recall_gap, 0.2),
                confidence=0.7,
                evidence={
                    "recall_gap": round(ind["recall_gap"], 4),
                    "worst_class": worst_class,
                    "per_class_recall": report.metrics["per_class_recall"],
                },
            )
        )

    if ind["drift_drop"] > cfg.max_drift_drop:
        defects.append(
            Defect(
                code="distribution_sensitivity",
                severity=_sev(ind["drift_drop"], cfg.max_drift_drop, 0.12),
                confidence=0.7,
                evidence={
                    "drift_drop": round(ind["drift_drop"], 4),
                    "drift_accuracy": round(report.drift_accuracy, 4),
                    "threshold": cfg.max_drift_drop,
                },
            )
        )

    if ind["loss_slope"] > 0.03 or ind["grad_cv"] > 1.2:
        defects.append(
            Defect(
                code="training_instability",
                severity=max(_sev(ind["loss_slope"], 0.03, 0.1), _sev(ind["grad_cv"], 1.2, 2.0)),
                confidence=0.7,
                evidence={
                    "loss_slope": round(ind["loss_slope"], 4),
                    "grad_cv": round(ind["grad_cv"], 4),
                },
            )
        )
    return defects


def fuse(rule_defects: list[Defect], pattern_defects: list[Defect]) -> list[Defect]:
    """多源证据融合：同码缺陷取并集，冲突时保留证据更强者。"""
    merged: dict[str, Defect] = {d.code: d for d in rule_defects}
    for defect in pattern_defects:
        if defect.code in merged:
            merged[defect.code] = merged[defect.code].merge(defect)
        else:
            merged[defect.code] = defect
    return sorted(merged.values(), key=lambda d: (d.score, d.severity), reverse=True)
