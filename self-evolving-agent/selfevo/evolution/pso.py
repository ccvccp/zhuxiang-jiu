"""粒子群优化（PSO）：在连续超参空间中搜索，解码为离散架构基因组。"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

import numpy as np

from selfevo.model.genome import Genome

# 维度: 宽度缩放(log2), 深度偏移, dropout, log10(lr), norm 开关, 激活选择
BOUNDS = np.array(
    [
        [-1.0, 1.0],
        [-1.5, 1.5],
        [0.0, 0.4],
        [-3.5, -2.0],
        [0.0, 1.0],
        [0.0, 1.0],
    ],
    dtype=np.float64,
)


@dataclass
class PSOConfig:
    particles: int = 12
    iterations: int = 6
    inertia: float = 0.62
    c1: float = 1.6
    c2: float = 1.6
    max_params: int = 200_000
    seed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PSOResult:
    best: Genome
    best_fitness: float
    history: list[dict[str, Any]] = field(default_factory=list)
    evaluated: dict[str, float] = field(default_factory=dict)

    @property
    def evaluations(self) -> int:
        return len(self.evaluated)


def decode(position: np.ndarray, base: Genome, input_dim: int, num_classes: int, max_params: int) -> Genome:
    scale = float(2.0 ** position[0])
    widths = [int(np.clip(round(w * scale), 16, 512)) for w in base.widths]
    target_depth = int(np.clip(len(widths) + round(float(position[1])), 1, 5))
    while len(widths) < target_depth:
        widths.append(int(np.clip(round(widths[-1] * 0.6), 16, 512)))
    widths = widths[:target_depth]
    dropout = float(np.clip(position[2], 0.0, 0.6))
    lr = float(np.clip(10.0 ** position[3], 1e-5, 0.05))
    norm = "layernorm" if position[4] > 0.5 else "none"
    act_idx = int(np.clip(np.floor(position[5] * 3), 0, 2))
    activation = ("relu", "tanh", "gelu")[act_idx]
    genome = Genome(
        widths=tuple(widths),
        activation=activation,
        norm=norm,
        dropout=round(dropout, 3),
        lr=lr,
        weight_decay=base.weight_decay,
        label_smoothing=base.label_smoothing,
    )
    while genome.param_count(input_dim, num_classes) > max_params and max(genome.widths) > 16:
        genome = genome.with_updates(widths=tuple(max(16, round(w * 0.8)) for w in genome.widths))
    return genome


def _encode_base(base: Genome) -> np.ndarray:
    act_idx = {"relu": 0, "tanh": 1, "gelu": 2}.get(base.activation, 0)
    return np.array(
        [
            0.0,
            0.0,
            base.dropout,
            math.log10(base.lr),
            1.0 if base.norm == "layernorm" else 0.0,
            (act_idx + 0.5) / 3.0,
        ]
    )


def run_pso(
    base: Genome,
    fitness_fn: Callable[[Genome], float],
    *,
    input_dim: int,
    num_classes: int,
    config: PSOConfig | None = None,
) -> PSOResult:
    cfg = config or PSOConfig()
    rng = np.random.default_rng(cfg.seed)
    center = _encode_base(base)
    n = cfg.particles
    positions = np.clip(center + rng.normal(0, 0.18, size=(n, len(center))), BOUNDS[:, 0], BOUNDS[:, 1])
    velocities = rng.normal(0, 0.05, size=(n, len(center)))
    pbest = positions.copy()
    pbest_val = np.full(n, -1e9)
    gbest = positions[0].copy()
    gbest_val = -1e9
    cache: dict[str, float] = {}
    history: list[dict[str, Any]] = []

    def evaluate(pos: np.ndarray) -> tuple[Genome, float]:
        nonlocal gbest, gbest_val
        genome = decode(pos, base, input_dim, num_classes, cfg.max_params)
        if genome.uid not in cache:
            cache[genome.uid] = float(fitness_fn(genome))
        value = cache[genome.uid]
        return genome, value

    for it in range(cfg.iterations):
        for i in range(n):
            genome, value = evaluate(positions[i])
            if value > pbest_val[i]:
                pbest_val[i] = value
                pbest[i] = positions[i].copy()
            if value > gbest_val:
                gbest_val = value
                gbest = positions[i].copy()
        history.append(
            {
                "iteration": it,
                "best_fitness": float(gbest_val),
                "mean_fitness": float(np.mean(pbest_val)),
                "evaluations": len(cache),
            }
        )
        for i in range(n):
            r1, r2 = rng.random(), rng.random()
            velocities[i] = (
                cfg.inertia * velocities[i]
                + cfg.c1 * r1 * (pbest[i] - positions[i])
                + cfg.c2 * r2 * (gbest - positions[i])
            )
            positions[i] = np.clip(positions[i] + velocities[i], BOUNDS[:, 0], BOUNDS[:, 1])

    best_genome = decode(gbest, base, input_dim, num_classes, cfg.max_params)
    return PSOResult(
        best=best_genome,
        best_fitness=float(gbest_val),
        history=history,
        evaluated=cache,
    )
