"""纯 NumPy 多层感知机：Dense + 可选 LayerNorm + 激活 + Dropout。

设计目标：
1. 训练/推理速度快，可在 CPU 上完成数百次架构搜索评估；
2. 前向可记录逐层缓存，支撑“探针”式架构缺陷感知；
3. 参数以 dict 形式暴露，便于权重移植（warm-start）与检查点存取。
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.nn.activations import backward as act_backward
from selfevo.nn.activations import forward as act_forward
from selfevo.utils import softmax

_EPS = 1e-5


@dataclass(frozen=True)
class LayerSpec:
    width: int
    activation: str
    norm: bool = False
    dropout: float = 0.0


def layernorm_forward(
    x: np.ndarray, gamma: np.ndarray, beta: np.ndarray, eps: float = _EPS
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    mu = x.mean(axis=1, keepdims=True)
    var = x.var(axis=1, keepdims=True)
    inv_std = 1.0 / np.sqrt(var + eps)
    xhat = (x - mu) * inv_std
    y = gamma * xhat + beta
    return y, {"xhat": xhat, "inv_std": inv_std, "gamma": gamma}


def layernorm_backward(
    dy: np.ndarray, cache: dict[str, np.ndarray]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    xhat = cache["xhat"]
    inv_std = cache["inv_std"]
    gamma = cache["gamma"]
    n = dy.shape[1]
    dxhat = dy * gamma
    dgamma = np.sum(dy * xhat, axis=0)
    dbeta = np.sum(dy, axis=0)
    dx = (inv_std / n) * (
        n * dxhat - dxhat.sum(axis=1, keepdims=True) - xhat * (dxhat * xhat).sum(axis=1, keepdims=True)
    )
    return dx, dgamma, dbeta


class MLP:
    """由架构基因组实例化的可训练 MLP。"""

    def __init__(
        self,
        layer_specs: list[LayerSpec],
        input_dim: int,
        num_classes: int,
        *,
        bias_init: float = 0.0,
        init: str = "he",
        params: dict[str, np.ndarray] | None = None,
        rng: np.random.Generator | None = None,
    ) -> None:
        self.layer_specs = layer_specs
        self.input_dim = int(input_dim)
        self.num_classes = int(num_classes)
        self.bias_init = float(bias_init)
        self.init = init
        rng = rng or np.random.default_rng(0)
        self.params: dict[str, np.ndarray] = params if params is not None else self._init_params(rng)

    # ------------------------------------------------------------------ #
    # 初始化
    # ------------------------------------------------------------------ #
    def _init_params(self, rng: np.random.Generator) -> dict[str, np.ndarray]:
        params: dict[str, np.ndarray] = {}
        prev = self.input_dim
        for i, spec in enumerate(self.layer_specs):
            if self.init == "he" and spec.activation in ("relu", "leaky_relu", "gelu"):
                scale = np.sqrt(2.0 / prev)
            else:
                scale = np.sqrt(1.0 / prev)
            params[f"W{i}"] = rng.normal(0.0, scale, size=(prev, spec.width))
            params[f"b{i}"] = np.full(spec.width, self.bias_init, dtype=np.float64)
            if spec.norm:
                params[f"g{i}"] = np.ones(spec.width, dtype=np.float64)
                params[f"beta{i}"] = np.zeros(spec.width, dtype=np.float64)
            prev = spec.width
        params["W_out"] = rng.normal(0.0, np.sqrt(1.0 / prev), size=(prev, self.num_classes))
        params["b_out"] = np.zeros(self.num_classes, dtype=np.float64)
        return params

    def init_params(self, rng: np.random.Generator | None = None) -> dict[str, np.ndarray]:
        return self._init_params(rng or np.random.default_rng(0))

    # ------------------------------------------------------------------ #
    # 前向 / 反向
    # ------------------------------------------------------------------ #
    def forward(
        self,
        x: np.ndarray,
        *,
        train: bool = False,
        rng: np.random.Generator | None = None,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        """返回 logits 与缓存。缓存包含每一层的输入/中间量，供探针使用。"""
        p = self.params
        h = np.asarray(x, dtype=np.float64)
        layers_cache: list[dict[str, Any]] = []
        for i, spec in enumerate(self.layer_specs):
            x_in = h
            z = x_in @ p[f"W{i}"] + p[f"b{i}"]
            norm_cache = None
            if spec.norm:
                zn, norm_cache = layernorm_forward(z, p[f"g{i}"], p[f"beta{i}"])
            else:
                zn = z
            a, act_cache = act_forward(spec.activation, zn)
            mask = None
            if train and spec.dropout > 0:
                keep = 1.0 - spec.dropout
                mask = (rng.random(a.shape) < keep).astype(np.float64) / keep
                a = a * mask
            layers_cache.append(
                {
                    "x_in": x_in,
                    "z": z,
                    "zn": zn,
                    "a": a,
                    "mask": mask,
                    "norm_cache": norm_cache,
                    "act_cache": act_cache,
                }
            )
            h = a
        logits = h @ p["W_out"] + p["b_out"]
        cache = {"layers": layers_cache, "h": h, "logits": logits}
        return logits, cache

    def backward(self, cache: dict[str, Any], dlogits: np.ndarray) -> dict[str, np.ndarray]:
        p = self.params
        grads: dict[str, np.ndarray] = {}
        h = cache["h"]
        grads["W_out"] = h.T @ dlogits
        grads["b_out"] = dlogits.sum(axis=0)
        dh = dlogits @ p["W_out"].T
        for i in range(len(self.layer_specs) - 1, -1, -1):
            spec = self.layer_specs[i]
            lc = cache["layers"][i]
            da = dh if lc["mask"] is None else dh * lc["mask"]
            dzn = act_backward(spec.activation, da, lc["act_cache"])
            if spec.norm:
                dz, dgamma, dbeta = layernorm_backward(dzn, lc["norm_cache"])
                grads[f"g{i}"] = dgamma
                grads[f"beta{i}"] = dbeta
            else:
                dz = dzn
            grads[f"W{i}"] = lc["x_in"].T @ dz
            grads[f"b{i}"] = dz.sum(axis=0)
            dh = dz @ p[f"W{i}"].T
        return grads

    # ------------------------------------------------------------------ #
    # 推理
    # ------------------------------------------------------------------ #
    def predict_proba(self, x: np.ndarray, batch_size: int = 4096) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        if len(x) <= batch_size:
            logits, _ = self.forward(x, train=False)
            return softmax(logits)
        chunks = []
        for start in range(0, len(x), batch_size):
            logits, _ = self.forward(x[start : start + batch_size], train=False)
            chunks.append(softmax(logits))
        return np.concatenate(chunks, axis=0)

    def predict(self, x: np.ndarray) -> np.ndarray:
        return self.predict_proba(x).argmax(axis=1)

    # ------------------------------------------------------------------ #
    # 结构统计
    # ------------------------------------------------------------------ #
    def param_count(self) -> int:
        return int(sum(v.size for v in self.params.values()))

    def flops_per_sample(self) -> int:
        """前向乘加近似 FLOPs（Dense 按 2*fan_in*fan_out 计）。"""
        total = 0
        prev = self.input_dim
        for spec in self.layer_specs:
            total += 2 * prev * spec.width
            prev = spec.width
        total += 2 * prev * self.num_classes
        return int(total)

    def param_nbytes(self) -> int:
        return int(sum(v.nbytes for v in self.params.values()))

    def layer_shapes(self) -> list[dict[str, Any]]:
        return [
            {
                "index": i,
                "width": s.width,
                "activation": s.activation,
                "norm": s.norm,
                "dropout": s.dropout,
                "params": int(s.width * (self.input_dim if i == 0 else self.layer_specs[i - 1].width) + s.width),
            }
            for i, s in enumerate(self.layer_specs)
        ]

    # ------------------------------------------------------------------ #
    # 序列化
    # ------------------------------------------------------------------ #
    def save(self, path: str | Path, meta: dict[str, Any] | None = None) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: v for k, v in self.params.items()}
        spec_meta = {
            "layer_specs": [s.__dict__ for s in self.layer_specs],
            "input_dim": self.input_dim,
            "num_classes": self.num_classes,
            "bias_init": self.bias_init,
            "init": self.init,
            "extra": meta or {},
        }
        payload["__meta__"] = np.array(json.dumps(spec_meta, ensure_ascii=False))
        np.savez_compressed(p, **payload)
        return p

    @classmethod
    def load(cls, path: str | Path) -> "MLP":
        with np.load(Path(path), allow_pickle=False) as data:
            meta = json.loads(str(data["__meta__"]))
            params = {k: data[k].copy() for k in data.files if k != "__meta__"}
        specs = [LayerSpec(**s) for s in meta["layer_specs"]]
        return cls(
            specs,
            meta["input_dim"],
            meta["num_classes"],
            bias_init=meta["bias_init"],
            init=meta["init"],
            params=params,
        )

    def clone(self) -> "MLP":
        return MLP(
            list(self.layer_specs),
            self.input_dim,
            self.num_classes,
            bias_init=self.bias_init,
            init=self.init,
            params={k: v.copy() for k, v in self.params.items()},
        )

    def to_bytes(self) -> bytes:
        buf = io.BytesIO()
        np.savez_compressed(buf, **self.params)
        return buf.getvalue()
