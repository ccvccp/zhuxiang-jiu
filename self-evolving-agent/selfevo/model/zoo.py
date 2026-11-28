"""模型动物园：任务基线架构、缺陷注入模板与健康先验。"""

from __future__ import annotations

import numpy as np

from selfevo.model.genome import Genome


def flawed_baseline() -> Genome:
    """初始“待进化”模型：深而宽、无归一化、无正则、学习率偏高。

    该架构在自建任务上会同时暴露过拟合、结构冗余与延迟偏高等缺陷，
    是 Agent 的进化起点（对应论文 3.1 节的缺陷类型）。
    """
    return Genome(
        widths=(256, 256, 256),
        activation="relu",
        norm="none",
        dropout=0.0,
        lr=3e-3,
        weight_decay=0.0,
        label_smoothing=0.0,
    )


def compact_reference() -> Genome:
    """紧凑参考架构，用于估计延迟/参数预算。"""
    return Genome(
        widths=(96, 48),
        activation="relu",
        norm="layernorm",
        dropout=0.1,
        lr=1.5e-3,
        weight_decay=1e-5,
        label_smoothing=0.03,
    )


def expert_design() -> Genome:
    """模拟“人工专家经验”基线：较强的容量与正则，但不针对预算优化。"""
    return Genome(
        widths=(224, 128),
        activation="gelu",
        norm="layernorm",
        dropout=0.15,
        lr=1.5e-3,
        weight_decay=1e-4,
        label_smoothing=0.05,
    )


def tiny_reference() -> Genome:
    return Genome(widths=(48, 32), activation="relu", norm="none", dropout=0.0, lr=1e-3)


def healthy_prior(rng: np.random.Generator) -> Genome:
    """用于缺陷模式识别“健康类”采样的先验分布。"""
    depth = int(rng.integers(2, 4))
    widths = tuple(int(rng.choice([64, 96, 128, 192])) for _ in range(depth))
    return Genome(
        widths=widths,
        activation=str(rng.choice(["relu", "gelu"])),
        norm="layernorm",
        dropout=float(rng.choice([0.05, 0.1, 0.15])),
        lr=float(10 ** rng.uniform(-3.3, -2.6)),
        weight_decay=float(rng.choice([0.0, 1e-5])),
        label_smoothing=float(rng.choice([0.0, 0.03, 0.05])),
    )


# 缺陷注入模板：用于构造模式识别分类器的有监督训练语料。
# 每个模板返回若干“带有该缺陷倾向”的基因组，标签由注入类型给出。
def defect_templates() -> dict[str, list[Genome]]:
    return {
        "vanishing_gradient": [
            Genome(widths=(256,) * 5, activation="tanh", norm="none", dropout=0.0, lr=1e-3),
            Genome(widths=(192,) * 4, activation="sigmoid", norm="none", dropout=0.0, lr=1e-3),
            Genome(widths=(256, 256, 256, 256, 128), activation="tanh", norm="none", dropout=0.0),
        ],
        "dead_units": [
            Genome(widths=(256, 256, 256), activation="relu", norm="none", dropout=0.0, bias_init=-2.5),
            Genome(widths=(384, 256), activation="relu", norm="none", dropout=0.0, bias_init=-3.0),
            Genome(widths=(192, 192, 192), activation="relu", norm="none", dropout=0.0, bias_init=-2.0),
        ],
        "structural_redundancy": [
            Genome(widths=(512, 512, 512), activation="relu", norm="none", dropout=0.0, lr=1e-3),
            Genome(widths=(768, 512), activation="relu", norm="none", dropout=0.0, lr=1e-3),
            Genome(widths=(512, 384, 256), activation="relu", norm="none", dropout=0.0, lr=1e-3),
        ],
        "underfitting": [
            Genome(widths=(8, 8), activation="relu", norm="none", dropout=0.0, lr=1e-3),
            Genome(widths=(12,), activation="tanh", norm="none", dropout=0.0, lr=1e-4),
            Genome(widths=(16, 8), activation="relu", norm="none", dropout=0.2, lr=1e-4),
        ],
        "overfitting": [
            Genome(widths=(512, 256), activation="relu", norm="none", dropout=0.0, lr=2e-3),
            Genome(widths=(384, 384), activation="relu", norm="none", dropout=0.0, lr=2e-3),
            Genome(widths=(256, 256, 256), activation="relu", norm="none", dropout=0.0, lr=2e-3),
        ],
        "latency_bottleneck": [
            Genome(widths=(1024, 1024), activation="relu", norm="none", dropout=0.0, lr=1e-3),
            Genome(widths=(768, 768, 768), activation="relu", norm="none", dropout=0.0, lr=1e-3),
            Genome(widths=(1024, 512, 512), activation="relu", norm="none", dropout=0.0, lr=1e-3),
        ],
        "training_instability": [
            Genome(widths=(256, 256, 256), activation="relu", norm="none", dropout=0.0, lr=5e-2),
            Genome(widths=(192, 192), activation="tanh", norm="none", dropout=0.0, lr=3e-2),
            Genome(widths=(384, 128), activation="relu", norm="none", dropout=0.0, lr=4e-2),
        ],
        "healthy": [
            Genome(widths=(128, 64), activation="relu", norm="layernorm", dropout=0.1, lr=1e-3),
            Genome(widths=(96, 48), activation="gelu", norm="layernorm", dropout=0.1, lr=1.5e-3),
            Genome(widths=(192, 96), activation="relu", norm="layernorm", dropout=0.15, lr=1e-3),
        ],
    }
