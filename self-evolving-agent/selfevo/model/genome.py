"""架构基因组：把模型结构、正则与优化超参数编码为可进化、可序列化的对象。"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, replace
from typing import Iterable, Sequence

import numpy as np

from selfevo.nn.activations import ACTIVATIONS
from selfevo.nn.model import LayerSpec

MAX_LAYERS = 5
MIN_WIDTH = 8
MAX_WIDTH = 1024


@dataclass(frozen=True)
class Genome:
    """一次“进化候选”的完整基因型。

    widths 为隐藏层宽度序列；训练相关超参数也纳入基因组，使 GA/PSO 可以同时
    搜索拓扑与优化配置。
    """

    widths: tuple[int, ...] = (128, 64)
    activation: str = "relu"
    norm: str = "none"
    dropout: float = 0.0
    lr: float = 1e-3
    weight_decay: float = 0.0
    label_smoothing: float = 0.0
    bias_init: float = 0.0
    init: str = "he"

    def __post_init__(self) -> None:
        if not (1 <= len(self.widths) <= MAX_LAYERS):
            raise ValueError(f"隐藏层数必须在 1..{MAX_LAYERS}，收到 {len(self.widths)}")
        for w in self.widths:
            if not (MIN_WIDTH <= int(w) <= MAX_WIDTH):
                raise ValueError(f"层宽必须在 {MIN_WIDTH}..{MAX_WIDTH}，收到 {w}")
        if self.activation not in ACTIVATIONS:
            raise ValueError(f"未知激活函数 {self.activation}")
        if self.norm not in ("none", "layernorm"):
            raise ValueError(f"未知归一化 {self.norm}")
        if not (0.0 <= self.dropout < 0.9):
            raise ValueError("dropout 必须在 [0, 0.9)")
        if not (1e-5 <= self.lr <= 0.1):
            raise ValueError("lr 必须在 [1e-5, 0.1]")
        if not (0.0 <= self.weight_decay <= 0.1):
            raise ValueError("weight_decay 必须在 [0, 0.1]")
        if not (0.0 <= self.label_smoothing < 0.5):
            raise ValueError("label_smoothing 必须在 [0, 0.5)")
        if not (-5.0 <= self.bias_init <= 1.0):
            raise ValueError("bias_init 必须在 [-5, 1]")

    # ------------------------------------------------------------------ #
    # 描述与派生量
    # ------------------------------------------------------------------ #
    def to_dict(self) -> dict:
        return {
            "widths": list(self.widths),
            "activation": self.activation,
            "norm": self.norm,
            "dropout": round(self.dropout, 4),
            "lr": float(self.lr),
            "weight_decay": float(self.weight_decay),
            "label_smoothing": float(self.label_smoothing),
            "bias_init": float(self.bias_init),
            "init": self.init,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> "Genome":
        data = dict(payload)
        data["widths"] = tuple(int(w) for w in data["widths"])
        return cls(**data)

    @property
    def uid(self) -> str:
        raw = json.dumps(self.to_dict(), sort_keys=True).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:10]

    @property
    def depth(self) -> int:
        return len(self.widths)

    def layer_specs(self) -> list[LayerSpec]:
        return [
            LayerSpec(
                width=int(w),
                activation=self.activation,
                norm=self.norm == "layernorm",
                dropout=float(self.dropout),
            )
            for w in self.widths
        ]

    def param_count(self, input_dim: int, num_classes: int) -> int:
        total = 0
        prev = input_dim
        for w in self.widths:
            total += prev * w + w
            if self.norm == "layernorm":
                total += 2 * w
            prev = w
        total += prev * num_classes + num_classes
        return int(total)

    def flops(self, input_dim: int, num_classes: int) -> int:
        total = 0
        prev = input_dim
        for w in self.widths:
            total += 2 * prev * w
            prev = w
        total += 2 * prev * num_classes
        return int(total)

    def activation_memory_bytes(self, input_dim: int, batch: int = 1) -> int:
        """推理时逐层激活的近似峰值内存（字节，float64）。"""
        peak = batch * input_dim * 8
        for w in self.widths:
            peak = max(peak, batch * w * 8)
        return int(peak)

    def describe(self) -> str:
        widths = "-".join(str(w) for w in self.widths)
        bits = [f"{widths}", self.activation, self.norm, f"drop={self.dropout:.2f}"]
        bits.append(f"lr={self.lr:.1e}")
        if self.weight_decay:
            bits.append(f"wd={self.weight_decay:.1e}")
        if self.label_smoothing:
            bits.append(f"ls={self.label_smoothing:.2f}")
        return " | ".join(bits)

    def key(self) -> tuple:
        return (
            self.widths,
            self.activation,
            self.norm,
            round(self.dropout, 3),
            round(math.log10(self.lr), 2),
            round(self.weight_decay, 5),
            round(self.label_smoothing, 3),
            round(self.bias_init, 2),
        )

    def with_updates(self, **kwargs) -> "Genome":
        return replace(self, **kwargs)

    # ------------------------------------------------------------------ #
    # 变异 / 交叉
    # ------------------------------------------------------------------ #
    def mutate(self, rng: np.random.Generator, n_ops: int | None = None) -> "Genome":
        """随机施加 1~2 个结构或超参变异，返回新的合法基因组。"""
        if n_ops is None:
            n_ops = 1 + int(rng.random() < 0.3)
        genome = self
        for _ in range(n_ops):
            genome = genome._mutate_once(rng)
        return genome

    def _mutate_once(self, rng: np.random.Generator) -> "Genome":
        ops = [
            "widen",
            "narrow",
            "add_layer",
            "remove_layer",
            "activation",
            "norm",
            "dropout",
            "lr",
            "weight_decay",
            "label_smoothing",
        ]
        weights = np.array([0.14, 0.14, 0.08, 0.08, 0.10, 0.10, 0.10, 0.12, 0.07, 0.07])
        op = str(rng.choice(ops, p=weights / weights.sum()))
        widths = list(self.widths)

        if op == "widen":
            i = int(rng.integers(0, len(widths)))
            factor = float(rng.choice([1.25, 1.5, 2.0]))
            widths[i] = int(min(MAX_WIDTH, max(MIN_WIDTH, round(widths[i] * factor))))
            return replace(self, widths=tuple(widths))
        if op == "narrow":
            i = int(rng.integers(0, len(widths)))
            factor = float(rng.choice([0.5, 0.75]))
            widths[i] = int(min(MAX_WIDTH, max(MIN_WIDTH, round(widths[i] * factor))))
            if len(widths) > 1 and max(widths) < MIN_WIDTH * 2:
                widths[i] = MIN_WIDTH * 2
            return replace(self, widths=tuple(widths))
        if op == "add_layer" and len(widths) < MAX_LAYERS:
            pos = int(rng.integers(0, len(widths) + 1))
            base = widths[min(pos, len(widths) - 1)] if widths else 128
            width = int(min(MAX_WIDTH, max(MIN_WIDTH, round(base * float(rng.choice([0.5, 1.0]))))))
            widths.insert(pos, width)
            return replace(self, widths=tuple(widths))
        if op == "remove_layer" and len(widths) > 1:
            i = int(rng.integers(0, len(widths)))
            widths.pop(i)
            return replace(self, widths=tuple(widths))
        if op == "activation":
            options = [a for a in ("relu", "tanh", "gelu", "leaky_relu") if a != self.activation]
            return replace(self, activation=str(rng.choice(options)))
        if op == "norm":
            return replace(self, norm="none" if self.norm == "layernorm" else "layernorm")
        if op == "dropout":
            value = float(min(0.6, max(0.0, self.dropout + rng.uniform(-0.15, 0.25))))
            return replace(self, dropout=round(value, 2))
        if op == "lr":
            value = float(np.clip(self.lr * math.exp(rng.uniform(-0.8, 0.8)), 1e-5, 0.05))
            return replace(self, lr=value)
        if op == "weight_decay":
            base = self.weight_decay if self.weight_decay > 0 else 1e-4
            value = float(np.clip(base * math.exp(rng.uniform(-1.2, 1.2)), 0.0, 0.05))
            return replace(self, weight_decay=value)
        if op == "label_smoothing":
            value = float(np.clip(self.label_smoothing + rng.uniform(-0.05, 0.1), 0.0, 0.2))
            return replace(self, label_smoothing=round(value, 2))
        return self

    @staticmethod
    def crossover(a: "Genome", b: "Genome", rng: np.random.Generator) -> "Genome":
        """结构按位继承、超参随机继承并做轻微混合。"""
        n = max(len(a.widths), len(b.widths))
        widths = []
        for i in range(n):
            wa = a.widths[i] if i < len(a.widths) else None
            wb = b.widths[i] if i < len(b.widths) else None
            choices = [w for w in (wa, wb) if w is not None]
            widths.append(int(rng.choice(choices)))
        widths = widths[:MAX_LAYERS]
        activation = str(rng.choice([a.activation, b.activation]))
        norm = str(rng.choice([a.norm, b.norm]))
        dropout = round(float(rng.uniform(min(a.dropout, b.dropout), max(a.dropout, b.dropout))), 2)
        lr = float(math.exp((math.log(a.lr) + math.log(b.lr)) / 2 + rng.normal(0, 0.15)))
        wd = float(rng.uniform(min(a.weight_decay, b.weight_decay), max(a.weight_decay, b.weight_decay)))
        ls = round(float(rng.uniform(min(a.label_smoothing, b.label_smoothing), max(a.label_smoothing, b.label_smoothing))), 2)
        bias = round(float(rng.choice([a.bias_init, b.bias_init])), 2)
        return Genome(
            widths=tuple(widths),
            activation=activation,
            norm=norm,
            dropout=dropout,
            lr=float(np.clip(lr, 1e-5, 0.05)),
            weight_decay=float(np.clip(wd, 0.0, 0.05)),
            label_smoothing=float(np.clip(ls, 0.0, 0.2)),
            bias_init=float(np.clip(bias, -3.0, 0.5)),
            init=str(rng.choice([a.init, b.init])),
        )

    def distance(self, other: "Genome") -> float:
        """归一化基因距离，用于种群多样性统计。"""
        n = max(len(self.widths), len(other.widths))
        width_diff = 0.0
        for i in range(n):
            wa = self.widths[i] if i < len(self.widths) else 0
            wb = other.widths[i] if i < len(other.widths) else 0
            width_diff += abs(math.log2(max(wa, 1)) - math.log2(max(wb, 1)))
        width_diff /= max(n, 1)
        struct = (self.activation != other.activation) + (self.norm != other.norm)
        hyper = (
            abs(self.dropout - other.dropout) * 2
            + abs(math.log10(self.lr) - math.log10(other.lr)) * 0.5
            + abs(math.log10(self.weight_decay + 1e-6) - math.log10(other.weight_decay + 1e-6)) * 0.2
        )
        return float(width_diff + 0.5 * struct + hyper)


def random_genome(
    rng: np.random.Generator,
    *,
    depth_range: tuple[int, int] = (1, 4),
    width_range: tuple[int, int] = (16, 384),
    allow_norm: bool = True,
) -> Genome:
    depth = int(rng.integers(depth_range[0], depth_range[1] + 1))
    widths = tuple(
        int(2 ** rng.integers(int(math.log2(width_range[0])), int(math.log2(width_range[1])) + 1)) for _ in range(depth)
    )
    return Genome(
        widths=widths,
        activation=str(rng.choice(["relu", "tanh", "gelu"])),
        norm="layernorm" if allow_norm and rng.random() < 0.5 else "none",
        dropout=round(float(rng.choice([0.0, 0.0, 0.05, 0.1, 0.2])), 2),
        lr=float(10 ** rng.uniform(-3.5, -2.0)),
        weight_decay=float(rng.choice([0.0, 0.0, 1e-5, 1e-4])),
        label_smoothing=float(rng.choice([0.0, 0.0, 0.05])),
        bias_init=0.0,
    )


def unique_genomes(genomes: Iterable[Genome]) -> list[Genome]:
    seen: set[str] = set()
    out: list[Genome] = []
    for g in genomes:
        if g.uid in seen:
            continue
        seen.add(g.uid)
        out.append(g)
    return out


def dedupe_preserve(genomes: Sequence[Genome]) -> list[Genome]:
    return unique_genomes(genomes)
