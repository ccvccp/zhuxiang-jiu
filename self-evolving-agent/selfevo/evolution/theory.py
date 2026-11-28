"""进化方案的理论分析：参数量、计算复杂度、容量压力与梯度流先验。

这里的“理论分析”是**可解释的工程近似**，不是严格的学习理论定理：
它用于在训练前快速排除不可行方案，并为方案排序提供先验。真正的效果
仍由预判模型与仿真验证决定。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from selfevo.model.genome import Genome
from selfevo.nn.activations import activation_smoothness
from selfevo.perception.profile import PerceptionConfig


@dataclass
class TheoryReport:
    params: int
    flops: int
    model_kb: float
    depth: int
    width_mean: float
    param_ratio: float
    flops_ratio: float
    capacity_pressure: float
    overfit_risk: float
    gradient_flow: float
    gradient_risk: float
    feasible: bool
    risk_flags: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    prior_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary(self) -> str:
        return (
            f"params={self.params} ({self.param_ratio:.2f}x预算) "
            f"flops={self.flops} ({self.flops_ratio:.2f}x) "
            f"overfit_risk={self.overfit_risk:.2f} grad_flow={self.gradient_flow:.2f} "
            f"feasible={self.feasible}"
        )


def analyze(
    genome: Genome,
    input_dim: int,
    num_classes: int,
    n_train: int,
    config: PerceptionConfig | None = None,
) -> TheoryReport:
    cfg = config or PerceptionConfig()
    params = genome.param_count(input_dim, num_classes)
    flops = genome.flops(input_dim, num_classes)
    param_ratio = params / max(cfg.param_budget, 1)
    flops_ratio = flops / max(cfg.flops_budget, 1)
    capacity_pressure = params / max(n_train, 1)

    # 容量压力：参数/样本比超过 1 后过拟合风险快速上升（工程经验先验）
    overfit_risk = float(np.clip(np.log1p(capacity_pressure) / np.log1p(12.0), 0.0, 1.0))

    # 梯度流先验：平滑激活 + 归一化 + 深度惩罚
    smooth = float(np.mean([activation_smoothness(genome.activation)]))
    depth_penalty = 1.0 / (1.0 + 0.18 * max(0, genome.depth - 2))
    norm_bonus = 1.12 if genome.norm == "layernorm" else 1.0
    gradient_flow = float(np.clip(smooth * depth_penalty * norm_bonus, 0.0, 1.2))
    gradient_risk = float(np.clip(1.0 - gradient_flow, 0.0, 1.0))

    flags: list[str] = []
    if param_ratio > 1.2:
        flags.append(f"参数量为预算的 {param_ratio:.2f} 倍")
    if flops_ratio > 1.5:
        flags.append(f"FLOPs 为预算的 {flops_ratio:.2f} 倍")
    if overfit_risk > 0.6:
        flags.append(f"参数/样本比 {capacity_pressure:.1f}，过拟合风险高")
    if genome.depth >= 5 and genome.norm == "none":
        flags.append("深层且无归一化，梯度衰减风险高")
    if genome.dropout == 0 and overfit_risk > 0.4:
        flags.append("高容量但无 Dropout")

    feasible = param_ratio <= 1.2 and flops_ratio <= 1.6 and genome.depth <= 5
    notes = [
        f"前向计算量约 {flops / 1e6:.3f} MFLOPs/样本",
        f"模型参数占用约 {params * 8 / 1024:.1f} KB (float64)",
        f"梯度流先验评分 {gradient_flow:.2f}（平滑激活、深度、归一化）",
    ]
    prior = float(
        0.35 * (1.0 - overfit_risk)
        + 0.25 * gradient_flow / 1.2
        + 0.25 * (1.0 - min(param_ratio, 2.0) / 2.0)
        + 0.15 * (1.0 - min(flops_ratio, 2.0) / 2.0)
    )
    return TheoryReport(
        params=params,
        flops=flops,
        model_kb=float(params * 8 / 1024),
        depth=genome.depth,
        width_mean=float(np.mean(genome.widths)),
        param_ratio=float(param_ratio),
        flops_ratio=float(flops_ratio),
        capacity_pressure=float(capacity_pressure),
        overfit_risk=overfit_risk,
        gradient_flow=gradient_flow,
        gradient_risk=gradient_risk,
        feasible=feasible,
        risk_flags=flags,
        notes=notes,
        prior_score=prior,
    )
