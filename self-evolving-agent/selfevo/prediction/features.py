"""进化状态 / 动作特征：把“当前模型状态 + 候选编辑”编码为固定长度向量。"""

from __future__ import annotations

import numpy as np

from selfevo.model.genome import Genome
from selfevo.perception.profile import PerceptionConfig, ProfileReport

STATE_DIM = 13
ACTION_DIM = 8
STEP_DIM = STATE_DIM + ACTION_DIM
WINDOW = 4


def _lr_norm(lr: float) -> float:
    return float((np.log10(max(lr, 1e-8)) + 3.0) / 2.0)


def state_vector(
    *,
    val_accuracy: float,
    train_accuracy: float,
    val_loss: float,
    grad_norm: float,
    genome: Genome,
    params: int,
    flops: int,
    config: PerceptionConfig,
) -> np.ndarray:
    gap = train_accuracy - val_accuracy
    return np.asarray(
        [
            val_accuracy,
            train_accuracy,
            gap,
            min(val_loss, 3.0) / 3.0,
            float(np.log1p(max(grad_norm, 0.0)) / 10.0),
            float(np.log1p(params / max(config.param_budget, 1))),
            float(np.log1p(flops / max(config.flops_budget, 1))),
            genome.depth / 5.0,
            genome.dropout,
            _lr_norm(genome.lr),
            1.0 if genome.norm == "layernorm" else 0.0,
            1.0 if genome.activation == "tanh" else 0.0,
            1.0 if genome.activation == "gelu" else 0.0,
        ],
        dtype=np.float64,
    )


def state_from_profile(report: ProfileReport, config: PerceptionConfig | None = None) -> np.ndarray:
    cfg = config or PerceptionConfig()
    genome = Genome.from_dict(report.genome)
    hist = report.history
    val_acc = float(hist.get("best_val_acc") or report.accuracy)
    train_acc = float(hist.get("final_train_acc") or report.train_accuracy)
    grad_mean = float(np.mean([g["grad_norm"] for g in report.gradients[:-1]])) if report.gradients else 0.0
    return state_vector(
        val_accuracy=val_acc,
        train_accuracy=train_acc,
        val_loss=float(hist.get("final_val_loss", 0.5)),
        grad_norm=grad_mean,
        genome=genome,
        params=report.params,
        flops=report.flops,
        config=cfg,
    )


def action_vector(before: Genome, after: Genome, input_dim: int, num_classes: int) -> np.ndarray:
    p_before = before.param_count(input_dim, num_classes)
    p_after = after.param_count(input_dim, num_classes)
    f_before = before.flops(input_dim, num_classes)
    f_after = after.flops(input_dim, num_classes)
    width_ratio = float(np.mean(after.widths) / max(np.mean(before.widths), 1))
    return np.asarray(
        [
            (after.depth - before.depth) / 5.0,
            float(np.log2(max(width_ratio, 1e-6)) / 2.0),
            after.dropout - before.dropout,
            (np.log10(max(after.lr, 1e-9)) - np.log10(max(before.lr, 1e-9))) / 2.0,
            float(np.sign((1.0 if after.norm == "layernorm" else 0.0) - (1.0 if before.norm == "layernorm" else 0.0))),
            1.0 if after.activation != before.activation else 0.0,
            float(np.log(max(p_after / max(p_before, 1), 1e-6))),
            float(np.log(max(f_after / max(f_before, 1), 1e-6))),
        ],
        dtype=np.float64,
    )


def zero_action() -> np.ndarray:
    return np.zeros(ACTION_DIM, dtype=np.float64)


def pad_history(history: list[np.ndarray], window: int = WINDOW) -> np.ndarray:
    """history 为若干 STEP_DIM 向量；不足 window 时在最前面重复首项。"""
    if not history:
        return np.zeros((window, STEP_DIM), dtype=np.float64)
    steps = [np.asarray(s, dtype=np.float64) for s in history][-window:]
    while len(steps) < window:
        steps.insert(0, steps[0].copy())
    return np.stack(steps, axis=0)
