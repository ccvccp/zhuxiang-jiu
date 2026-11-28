"""知识驱动的进化规则库：把“缺陷 → 改进动作”的专家经验形式化。

每条规则接收当前基因组与感知证据，输出一个或多个候选基因组，并附带
可解释的理由与预期影响。规则只负责**生成候选**，是否采纳由预判与验证决定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from selfevo.model.genome import Genome
from selfevo.perception.defects import Defect


@dataclass
class Action:
    code: str
    label: str
    rationale: str
    genome: Genome
    addresses: list[str] = field(default_factory=list)
    expected: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "rationale": self.rationale,
            "genome": self.genome.to_dict(),
            "genome_uid": self.genome.uid,
            "addresses": self.addresses,
            "expected": self.expected,
        }


def _clip_widths(widths: tuple[int, ...], low: int = 16, high: int = 1024) -> tuple[int, ...]:
    return tuple(int(min(high, max(low, w))) for w in widths)


def scale_widths(genome: Genome, factor: float, low: int = 16) -> Genome:
    return genome.with_updates(widths=_clip_widths(tuple(round(w * factor) for w in genome.widths), low=low))


def set_widths(genome: Genome, widths: tuple[int, ...]) -> Genome:
    return genome.with_updates(widths=_clip_widths(widths))


def drop_layer(genome: Genome, index: int | None = None) -> Genome:
    if len(genome.widths) <= 1:
        return genome
    idx = len(genome.widths) - 1 if index is None else index
    widths = list(genome.widths)
    widths.pop(idx)
    return genome.with_updates(widths=tuple(widths))


def add_layer(genome: Genome, width: int | None = None, index: int | None = None) -> Genome:
    if len(genome.widths) >= 5:
        return genome
    widths = list(genome.widths)
    pos = len(widths) if index is None else index
    widths.insert(pos, int(width or widths[-1]))
    return genome.with_updates(widths=tuple(widths))


def with_norm(genome: Genome) -> Genome:
    return genome.with_updates(norm="layernorm")


def with_dropout(genome: Genome, value: float) -> Genome:
    return genome.with_updates(dropout=round(float(min(0.6, max(0.0, value))), 3))


def scale_lr(genome: Genome, factor: float) -> Genome:
    return genome.with_updates(lr=float(np.clip(genome.lr * factor, 1e-5, 0.05)))


def with_activation(genome: Genome, activation: str) -> Genome:
    return genome.with_updates(activation=activation)


def with_label_smoothing(genome: Genome, value: float) -> Genome:
    return genome.with_updates(label_smoothing=round(float(min(0.2, max(0.0, value))), 3))


def with_weight_decay(genome: Genome, value: float) -> Genome:
    return genome.with_updates(weight_decay=float(min(0.05, max(0.0, value))))


def fit_param_budget(genome: Genome, input_dim: int, num_classes: int, budget: int) -> Genome:
    """按参数预算等比缩放宽度（保留深度），返回不超过预算的最近基因组。"""
    if genome.param_count(input_dim, num_classes) <= budget:
        return genome
    scale = 1.0
    for _ in range(24):
        candidate = scale_widths(genome, scale, low=16)
        if candidate.param_count(input_dim, num_classes) <= budget:
            return candidate
        scale *= 0.85
    return scale_widths(genome, 0.25, low=16)


class RuleLibrary:
    """规则库：按缺陷类型注册候选动作生成器。"""

    def __init__(self, *, param_budget: int = 60_000, target_latency_ms: float = 0.35) -> None:
        self.param_budget = param_budget
        self.target_latency_ms = target_latency_ms

    # ------------------------------------------------------------------ #
    def for_defect(self, defect: Defect, genome: Genome, input_dim: int, num_classes: int) -> list[Action]:
        code = defect.code
        acts: list[Action] = []
        if code == "overfitting":
            acts.append(Action(
                "reg_norm_dropout", "归一化 + Dropout", "过拟合通常源于缺乏正则；LayerNorm 稳定激活分布，Dropout 抑制共适应。",
                with_dropout(with_norm(genome), max(0.12, genome.dropout + 0.12)),
                addresses=["overfitting"], expected={"accuracy": 0.008, "ece": -0.01},
            ))
            acts.append(Action(
                "reg_shrink_ls", "收窄容量 + 标签平滑", "降低参数/样本比以缓解过参数化，标签平滑抑制过度自信。",
                with_label_smoothing(scale_widths(genome, 0.65), 0.04),
                addresses=["overfitting"], expected={"accuracy": 0.006, "params": -0.4, "ece": -0.015},
            ))
            acts.append(Action(
                "reg_wd", "权重衰减 + 轻量 Dropout", "通过 L2 约束与随机失活降低有效容量。",
                with_dropout(with_weight_decay(genome, 1e-4), max(0.08, genome.dropout + 0.08)),
                addresses=["overfitting"], expected={"accuracy": 0.004, "ece": -0.008},
            ))
        elif code == "structural_redundancy":
            acts.append(Action(
                "red_shrink", "等比收窄隐藏层", "激活有效秩远低于层宽，收窄冗余通道可在几乎不损失精度的前提下降低计算量。",
                scale_widths(genome, 0.6),
                addresses=["structural_redundancy", "latency_bottleneck"], expected={"params": -0.55, "accuracy": 0.002},
            ))
            acts.append(Action(
                "red_budget", "按参数预算重设宽度", "把参数量压到部署预算内，保留深度以维持表达能力。",
                fit_param_budget(genome, input_dim, num_classes, self.param_budget),
                addresses=["structural_redundancy"], expected={"params": -0.4},
            ))
            acts.append(Action(
                "red_drop_layer", "移除末层冗余", "最深层的有效秩最低时，移除该层可同时降低延迟与冗余。",
                drop_layer(genome),
                addresses=["structural_redundancy", "latency_bottleneck"], expected={"params": -0.25, "latency": -0.2},
            ))
        elif code == "dead_units":
            acts.append(Action(
                "dead_lr_norm", "降低学习率 + LayerNorm", "大学习率导致 ReLU 单元被负偏置永久关闭；归一化与降 lr 可恢复梯度。",
                with_norm(scale_lr(genome, 0.4)),
                addresses=["dead_units", "training_instability"], expected={"accuracy": 0.01, "dead_ratio": -0.3},
            ))
            acts.append(Action(
                "dead_switch_act", "切换平滑激活", "以 tanh/gelu 替代 ReLU，避免硬零区导致的不可逆死亡。",
                with_activation(with_norm(genome), "tanh"),
                addresses=["dead_units", "vanishing_gradient"], expected={"accuracy": 0.012, "dead_ratio": -0.6},
            ))
            acts.append(Action(
                "dead_lr_only", "保守降低学习率", "先稳定优化过程，再观察容量是否需要调整。",
                scale_lr(genome, 0.3),
                addresses=["dead_units"], expected={"accuracy": 0.006},
            ))
        elif code == "vanishing_gradient":
            acts.append(Action(
                "grad_norm", "加入 LayerNorm", "逐层归一化把激活尺度拉回可传播范围，缓解浅层梯度衰减。",
                with_norm(genome),
                addresses=["vanishing_gradient"], expected={"accuracy": 0.008, "grad_balance": 0.3},
            ))
            acts.append(Action(
                "grad_act_norm", "平滑激活 + 归一化", "tanh 的饱和区会放大梯度衰减，配合归一化恢复信号增益。",
                with_activation(with_norm(genome), "gelu"),
                addresses=["vanishing_gradient", "dead_units"], expected={"accuracy": 0.01, "grad_balance": 0.4},
            ))
            acts.append(Action(
                "grad_depth", "减少深度", "梯度连乘导致指数衰减，减少一层可直接缩短传播路径。",
                drop_layer(genome),
                addresses=["vanishing_gradient", "latency_bottleneck"], expected={"grad_balance": 0.25, "params": -0.25},
            ))
        elif code == "latency_bottleneck":
            acts.append(Action(
                "lat_budget", "压缩到延迟/参数预算", "以预算为硬约束重设宽度，优先满足部署要求。",
                fit_param_budget(genome, input_dim, num_classes, self.param_budget),
                addresses=["latency_bottleneck", "structural_redundancy"], expected={"latency": -0.5, "params": -0.5},
            ))
            acts.append(Action(
                "lat_drop", "移除高开销层", "减少一层矩阵乘可近似线性降低延迟。",
                drop_layer(genome),
                addresses=["latency_bottleneck"], expected={"latency": -0.3, "params": -0.2},
            ))
        elif code == "underfitting":
            acts.append(Action(
                "fit_widen", "适度扩宽", "训练与测试同时偏低，增加容量可能提升拟合能力。",
                scale_widths(genome, 1.5),
                addresses=["underfitting"], expected={"accuracy": 0.01, "params": 0.5},
            ))
            acts.append(Action(
                "fit_add_layer", "增加一层", "提升非线性表达深度，但需配合归一化控制优化难度。",
                with_norm(add_layer(genome)),
                addresses=["underfitting"], expected={"accuracy": 0.008, "params": 0.3},
            ))
            acts.append(Action(
                "fit_lr_up", "提高学习率", "损失下降过慢时，适度提高 lr 以加速收敛。",
                scale_lr(genome, 2.0),
                addresses=["underfitting"], expected={"accuracy": 0.006},
            ))
        elif code == "calibration_error":
            acts.append(Action(
                "cal_ls", "标签平滑", "降低过度自信，使置信度更接近真实正确率。",
                with_label_smoothing(genome, max(0.04, genome.label_smoothing + 0.03)),
                addresses=["calibration_error"], expected={"ece": -0.02},
            ))
            acts.append(Action(
                "cal_dropout", "增加 Dropout", "随机失活可缓解过拟合导致的过度自信。",
                with_dropout(genome, max(0.1, genome.dropout + 0.1)),
                addresses=["calibration_error", "overfitting"], expected={"ece": -0.015},
            ))
        elif code == "training_instability":
            acts.append(Action(
                "stab_lr", "降低学习率 + 归一化", "损失反弹常由步长过大引起；归一化改善条件数。",
                with_norm(scale_lr(genome, 0.25)),
                addresses=["training_instability"], expected={"accuracy": 0.008},
            ))
            acts.append(Action(
                "stab_clip_smooth", "平滑激活", "切换 gelu 减少硬拐点造成的梯度突变。",
                with_activation(with_norm(genome), "gelu"),
                addresses=["training_instability", "dead_units"], expected={"accuracy": 0.006},
            ))
        elif code == "class_imbalance":
            acts.append(Action(
                "imb_capacity", "提升少数类表达能力", "在不改变数据分布的前提下，增加容量并配合标签平滑缓解多数类偏置。",
                with_label_smoothing(scale_widths(genome, 1.25), 0.03),
                addresses=["class_imbalance"], expected={"recall_gap": -0.02},
            ))
        elif code == "distribution_sensitivity":
            acts.append(Action(
                "drift_reg", "归一化 + Dropout", "更强的正则与归一化可降低对特定分布特征的依赖。",
                with_dropout(with_norm(genome), max(0.12, genome.dropout + 0.1)),
                addresses=["distribution_sensitivity", "overfitting"], expected={"drift_drop": -0.02},
            ))
        return acts

    # ------------------------------------------------------------------ #
    def propose(
        self,
        defects: list[Defect],
        genome: Genome,
        input_dim: int,
        num_classes: int,
        *,
        max_actions: int = 10,
    ) -> list[Action]:
        """按缺陷严重度依次生成候选，并补充组合式“全局修复”方案。"""
        actions: list[Action] = []
        seen: set[str] = set()
        for defect in defects:
            for action in self.for_defect(defect, genome, input_dim, num_classes):
                if action.genome.uid in seen or action.genome.uid == genome.uid:
                    continue
                seen.add(action.genome.uid)
                actions.append(action)
                if len(actions) >= max_actions:
                    break
            if len(actions) >= max_actions:
                break

        combined = self._global_repairs(genome, input_dim, num_classes, defects)
        for action in combined:
            if action.genome.uid not in seen and action.genome.uid != genome.uid:
                seen.add(action.genome.uid)
                actions.append(action)
        return actions[: max_actions + 2]

    def _global_repairs(
        self, genome: Genome, input_dim: int, num_classes: int, defects: list[Defect]
    ) -> list[Action]:
        codes = {d.code for d in defects}
        acts: list[Action] = []
        if codes & {"overfitting", "structural_redundancy", "latency_bottleneck", "dead_units"}:
            g = fit_param_budget(genome, input_dim, num_classes, self.param_budget)
            g = with_dropout(with_norm(g), max(0.1, genome.dropout + 0.1))
            g = scale_lr(g, 0.5)
            acts.append(Action(
                "global_compact", "全局收缩：预算内 + 归一化 + 正则",
                "同时处理过拟合、冗余与不稳定：先压到参数预算内，再补归一化与 Dropout，最后降低步长。",
                g, addresses=sorted(codes), expected={"params": -0.4, "accuracy": 0.01, "latency": -0.3},
            ))
            compact = Genome(
                widths=(128, 64), activation="relu", norm="layernorm",
                dropout=0.1, lr=1.5e-3, weight_decay=1e-5, label_smoothing=0.03,
            )
            acts.append(Action(
                "global_reference", "紧凑参考架构",
                "以通用的紧凑配置作为对照候选，用于检验进化方向是否偏离稳健区域。",
                compact, addresses=sorted(codes), expected={"params": -0.9, "accuracy": 0.008},
            ))
        return acts
