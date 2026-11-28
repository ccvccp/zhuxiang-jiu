"""运行时探针：逐层激活、梯度、权重谱与延迟统计。"""

from __future__ import annotations

import time
from typing import Any

import numpy as np

from selfevo.nn.model import MLP
from selfevo.utils import effective_rank, stable_rank


def _activation_pathology(name: str, a: np.ndarray) -> dict[str, float]:
    """不同激活函数下的“病态激活”比例。"""
    if name in ("relu", "leaky_relu", "gelu"):
        dead = float(np.mean(a <= 1e-7))
        sat = 0.0
    elif name == "tanh":
        dead = float(np.mean(np.abs(a) < 1e-3))
        sat = float(np.mean(np.abs(a) > 0.95))
    elif name == "sigmoid":
        dead = float(np.mean((a < 0.01) | (a > 0.99)))
        sat = float(np.mean((a < 0.05) | (a > 0.95)))
    else:
        dead = float(np.mean(np.abs(a) < 1e-6))
        sat = 0.0
    return {"dead_ratio": dead, "saturation_ratio": sat}


def layer_activation_stats(model: MLP, x: np.ndarray, *, max_samples: int = 512) -> list[dict[str, Any]]:
    """逐层激活统计。使用 eval 模式（关闭 dropout），观测真实推理行为。"""
    sample = x[:max_samples]
    _, cache = model.forward(sample, train=False)
    stats: list[dict[str, Any]] = []
    for i, (spec, lc) in enumerate(zip(model.layer_specs, cache["layers"])):
        a = lc["a"]
        width = a.shape[1]
        er = effective_rank(a)
        path = _activation_pathology(spec.activation, a)
        stats.append(
            {
                "index": i,
                "width": int(width),
                "activation": spec.activation,
                "norm": spec.norm,
                "act_mean": float(a.mean()),
                "act_std": float(a.std()),
                "dead_ratio": path["dead_ratio"],
                "saturation_ratio": path["saturation_ratio"],
                "effective_rank": er,
                "rank_utilization": float(er / max(min(width, len(a)), 1)),
                "zero_fraction": float(np.mean(np.abs(a) < 1e-8)),
            }
        )
    return stats


def layer_gradient_stats(
    model: MLP, x: np.ndarray, y: np.ndarray
) -> list[dict[str, Any]]:
    """在固定小批量上做一次反向传播，统计逐层梯度/权重范数与谱。"""
    logits, cache = model.forward(x, train=False)
    from selfevo.nn.metrics import cross_entropy_loss

    _, dlogits = cross_entropy_loss(logits, y, 0.0)
    grads = model.backward(cache, dlogits)
    stats: list[dict[str, Any]] = []
    for i, spec in enumerate(model.layer_specs):
        gw = grads[f"W{i}"]
        w = model.params[f"W{i}"]
        gnorm = float(np.linalg.norm(gw))
        wnorm = float(np.linalg.norm(w))
        stats.append(
            {
                "index": i,
                "grad_norm": gnorm,
                "weight_norm": wnorm,
                "grad_to_weight": gnorm / (wnorm + 1e-12),
                "weight_stable_rank": stable_rank(w),
                "weight_rank_ratio": stable_rank(w) / max(w.shape[0], 1),
                "fan_in": int(w.shape[0]),
                "fan_out": int(w.shape[1]),
            }
        )
    stats.append(
        {
            "index": len(model.layer_specs),
            "grad_norm": float(np.linalg.norm(grads["W_out"])),
            "weight_norm": float(np.linalg.norm(model.params["W_out"])),
            "grad_to_weight": float(np.linalg.norm(grads["W_out"]) / (np.linalg.norm(model.params["W_out"]) + 1e-12)),
            "weight_stable_rank": stable_rank(model.params["W_out"]),
            "weight_rank_ratio": stable_rank(model.params["W_out"]) / max(model.params["W_out"].shape[0], 1),
            "fan_in": int(model.params["W_out"].shape[0]),
            "fan_out": int(model.params["W_out"].shape[1]),
        }
    )
    return stats


def timing_breakdown(model: MLP, sample: np.ndarray, repeats: int = 60) -> dict[str, Any]:
    """单样本端到端延迟与逐层估算耗时占比（按 FLOPs 近似）。

    采用分块计时并取最优块，避免 Python/计时器开销与系统噪声主导小模型测量。
    """
    x = np.asarray(sample, dtype=np.float64).reshape(1, -1)
    for _ in range(10):
        model.forward(x, train=False)
    block_ms = []
    for _ in range(5):
        t0 = time.perf_counter()
        for _ in range(repeats):
            model.forward(x, train=False)
        block_ms.append((time.perf_counter() - t0) / repeats * 1000.0)
    total_flops = model.flops_per_sample()
    layers = []
    prev = model.input_dim
    for i, spec in enumerate(model.layer_specs):
        flops = 2 * prev * spec.width
        layers.append(
            {
                "index": i,
                "flops": flops,
                "flops_share": flops / total_flops,
                "width": spec.width,
            }
        )
        prev = spec.width
    layers.append(
        {
            "index": len(model.layer_specs),
            "flops": 2 * prev * model.num_classes,
            "flops_share": 2 * prev * model.num_classes / total_flops,
            "width": model.num_classes,
        }
    )
    arr = np.asarray(block_ms)
    return {
        "latency_ms": float(np.min(arr)),
        "latency_p90_ms": float(np.quantile(arr, 0.9)),
        "latency_std_ms": float(arr.std()),
        "times_ms": block_ms,
        "layers": layers,
        "flops_per_sample": total_flops,
    }
