"""多目标效用：精度、计算成本、参数与校准的加权组合（决策用，不含测试集）。

计算成本采用 **FLOPs 归一化的等效延迟**，而不是墙钟时间：在共享 CPU 上
单样本墙钟延迟受调度与计时器噪声影响很大，FLOPs 则是确定、可复现的代理。
真实延迟仍会在画像中单独测量与报告。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass
class ObjectiveConfig:
    accuracy_weight: float = 1.0
    latency_weight: float = 0.03
    param_weight: float = 0.02
    ece_weight: float = 0.20
    latency_budget_ms: float = 0.075
    flops_budget: int = 300_000
    param_budget: int = 100_000

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# 固定成本模型：约 4 GFLOP/s 单线程等效，即 0.25 ms / MFLOP。
MS_PER_MFLOP = 0.25


def estimated_latency_ms(flops: int, config: ObjectiveConfig | None = None) -> float:
    """按 FLOPs 折算的等效延迟（毫秒），不受运行时负载影响。"""
    return float(MS_PER_MFLOP * flops / 1e6)


def utility(
    accuracy: float,
    latency_ms: float,
    params: int,
    ece: float,
    config: ObjectiveConfig | None = None,
) -> float:
    cfg = config or ObjectiveConfig()
    latency_ratio = latency_ms / max(cfg.latency_budget_ms, 1e-9)
    param_ratio = params / max(cfg.param_budget, 1)
    return float(
        cfg.accuracy_weight * accuracy
        - cfg.latency_weight * latency_ratio
        - cfg.param_weight * param_ratio
        - cfg.ece_weight * ece
    )


def utility_for_flops(
    accuracy: float,
    flops: int,
    params: int,
    ece: float,
    config: ObjectiveConfig | None = None,
) -> float:
    cfg = config or ObjectiveConfig()
    return utility(accuracy, estimated_latency_ms(flops, cfg), params, ece, cfg)


def utility_breakdown(
    accuracy: float,
    latency_ms: float,
    params: int,
    ece: float,
    config: ObjectiveConfig | None = None,
) -> dict[str, float]:
    cfg = config or ObjectiveConfig()
    latency_ratio = latency_ms / max(cfg.latency_budget_ms, 1e-9)
    param_ratio = params / max(cfg.param_budget, 1)
    return {
        "accuracy": accuracy,
        "latency_penalty": -cfg.latency_weight * latency_ratio,
        "param_penalty": -cfg.param_weight * param_ratio,
        "ece_penalty": -cfg.ece_weight * ece,
        "utility": utility(accuracy, latency_ms, params, ece, cfg),
        "latency_ratio": latency_ratio,
        "param_ratio": param_ratio,
    }
