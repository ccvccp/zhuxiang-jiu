"""权重移植：当结构变异改变层宽/深度时，尽可能复用已训练权重（warm-start）。

这使 Agent 能在已有模型基础上“增量进化”，而不是每次从零训练，显著降低
验证成本，也更接近真实自进化系统的在线适应过程。
"""

from __future__ import annotations

import numpy as np

from selfevo.nn.model import MLP


def transplant_weights(old: MLP, new: MLP) -> dict[str, float]:
    """把 old 中形状兼容的参数块复制到 new，返回覆盖比例统计。"""
    copied = 0
    total = 0
    for name, dst in new.params.items():
        total += dst.size
        src = old.params.get(name)
        if src is None:
            continue
        if dst.ndim == 1:
            n = min(dst.shape[0], src.shape[0])
            dst[:n] = src[:n]
            copied += n
        else:
            r = min(dst.shape[0], src.shape[0])
            c = min(dst.shape[1], src.shape[1])
            dst[:r, :c] = src[:r, :c]
            copied += r * c
    return {
        "copied_fraction": copied / total if total else 0.0,
        "copied_values": float(copied),
        "total_values": float(total),
    }


def build_model(
    genome,
    input_dim: int,
    num_classes: int,
    *,
    seed: int = 0,
    params: dict[str, np.ndarray] | None = None,
) -> MLP:
    """由基因组构建 MLP（可选注入参数）。"""
    rng = np.random.default_rng(seed)
    return MLP(
        genome.layer_specs(),
        input_dim,
        num_classes,
        bias_init=genome.bias_init,
        init=genome.init,
        params=params,
        rng=rng,
    )
