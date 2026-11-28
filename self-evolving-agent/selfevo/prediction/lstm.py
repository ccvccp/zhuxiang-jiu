"""纯 NumPy LSTM + 注意力池化，用于进化趋势预测。

序列按时间优先组织：X[t] 形状为 (batch, input_dim)。注意力在时间维上学习
每个历史观测的权重，输出上下文向量后接线性回归头。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.utils import sigmoid, softmax


class LSTMRegressor:
    def __init__(self, input_dim: int, hidden: int = 24, seed: int = 0, output_bias: float = 0.85) -> None:
        self.input_dim = int(input_dim)
        self.hidden = int(hidden)
        rng = np.random.default_rng(seed)
        h = self.hidden
        scale = 1.0 / np.sqrt(h)
        self.params: dict[str, np.ndarray] = {
            "Wx": rng.normal(0, 1.0 / np.sqrt(input_dim), (input_dim, 4 * h)),
            "Wh": rng.normal(0, scale, (h, 4 * h)),
            "b": np.zeros(4 * h),
            "Wa": rng.normal(0, scale, (h, 1)),
            "ba": np.zeros(1),
            "Wo": rng.normal(0, 1.0 / np.sqrt(h), (h, 1)),
            "bo": np.array([output_bias]),
        }
        # 遗忘门偏置初始化为 1，缓解长序列梯度消失
        self.params["b"][h : 2 * h] = 1.0

    # ------------------------------------------------------------------ #
    def forward(self, X: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
        """X: (T, B, D) -> (B,) 预测。"""
        T, B, _ = X.shape
        h = self.hidden
        p = self.params
        hs = np.zeros((T, B, h))
        cs = np.zeros((T, B, h))
        gates = np.zeros((T, B, 4 * h))
        h_prev = np.zeros((B, h))
        c_prev = np.zeros((B, h))
        for t in range(T):
            z = X[t] @ p["Wx"] + h_prev @ p["Wh"] + p["b"]
            gates[t] = z
            i = sigmoid(z[:, :h])
            f = sigmoid(z[:, h : 2 * h])
            o = sigmoid(z[:, 2 * h : 3 * h])
            g = np.tanh(z[:, 3 * h :])
            c = f * c_prev + i * g
            h_new = o * np.tanh(c)
            hs[t] = h_new
            cs[t] = c
            h_prev, c_prev = h_new, c

        scores = (hs @ p["Wa"] + p["ba"])[:, :, 0]  # (T, B)
        alpha = softmax(scores, axis=0)  # 时间维 softmax
        context = np.sum(alpha[:, :, None] * hs, axis=0)  # (B,H)
        pred = (context @ p["Wo"] + p["bo"])[:, 0]
        cache = {
            "X": X,
            "hs": hs,
            "cs": cs,
            "gates": gates,
            "alpha": alpha,
            "context": context,
            "h0": np.zeros((B, h)),
            "c0": np.zeros((B, h)),
        }
        return pred, cache

    def backward(self, cache: dict[str, Any], dpred: np.ndarray) -> dict[str, np.ndarray]:
        X = cache["X"]
        hs = cache["hs"]
        cs = cache["cs"]
        gates = cache["gates"]
        alpha = cache["alpha"]
        context = cache["context"]
        T, B, D = X.shape
        h = self.hidden
        p = self.params
        grads = {k: np.zeros_like(v) for k, v in p.items()}

        dpred = dpred.reshape(B, 1)
        grads["Wo"] = context.T @ dpred
        grads["bo"] = dpred.sum(axis=0)
        dcontext = dpred @ p["Wo"].T  # (B,H)

        # 注意力反传
        dalpha = np.sum(dcontext[None, :, :] * hs, axis=2)  # (T,B)
        # softmax 雅可比
        dscores = alpha * (dalpha - np.sum(alpha * dalpha, axis=0, keepdims=True))
        grads["Wa"] = np.einsum("tbh,tb->h", hs, dscores)[:, None]
        grads["ba"] = np.array([dscores.sum()])
        dh = alpha[:, :, None] * dcontext[None, :, :]  # (T,B,H)
        dh += dscores[:, :, None] * p["Wa"][None, None, :, 0]

        dh_next = np.zeros((B, h))
        dc_next = np.zeros((B, h))
        for t in range(T - 1, -1, -1):
            dh_t = dh[t] + dh_next
            c_t = cs[t]
            tanh_c = np.tanh(c_t)
            o = sigmoid(gates[t, :, 2 * h : 3 * h])
            i = sigmoid(gates[t, :, :h])
            f = sigmoid(gates[t, :, h : 2 * h])
            g = np.tanh(gates[t, :, 3 * h :])
            c_prev = cs[t - 1] if t > 0 else cache["c0"]
            h_prev = hs[t - 1] if t > 0 else cache["h0"]

            do = dh_t * tanh_c
            dc = dc_next + dh_t * o * (1.0 - tanh_c**2)
            di = dc * g
            dg = dc * i
            df = dc * c_prev
            dc_prev = dc * f

            dz = np.concatenate(
                [
                    di * i * (1.0 - i),
                    df * f * (1.0 - f),
                    do * o * (1.0 - o),
                    dg * (1.0 - g * g),
                ],
                axis=1,
            )
            grads["Wx"] += X[t].T @ dz
            grads["Wh"] += h_prev.T @ dz
            grads["b"] += dz.sum(axis=0)
            dh_next = dz @ p["Wh"].T
            dc_next = dc_prev
        return grads

    # ------------------------------------------------------------------ #
    def predict(self, X: np.ndarray) -> np.ndarray:
        pred, _ = self.forward(np.asarray(X, dtype=np.float64))
        return pred

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        epochs: int = 400,
        lr: float = 3e-3,
        l2: float = 1e-5,
        clip: float = 5.0,
        seed: int = 0,
    ) -> list[float]:
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        m = {k: np.zeros_like(v) for k, v in self.params.items()}
        v = {k: np.zeros_like(v) for k, v in self.params.items()}
        b1, b2, eps = 0.9, 0.999, 1e-8
        losses: list[float] = []
        for t in range(1, epochs + 1):
            pred, cache = self.forward(X)
            diff = pred - y
            loss = float(np.mean(diff**2))
            losses.append(loss)
            grads = self.backward(cache, 2.0 * diff / len(y))
            total = np.sqrt(sum(float(np.sum(g * g)) for g in grads.values()))
            if total > clip:
                grads = {k: g * (clip / (total + 1e-12)) for k, g in grads.items()}
            for k in self.params:
                g = grads[k] + l2 * self.params[k]
                m[k] = b1 * m[k] + (1 - b1) * g
                v[k] = b2 * v[k] + (1 - b2) * g * g
                self.params[k] -= lr * (m[k] / (1 - b1**t)) / (np.sqrt(v[k] / (1 - b2**t)) + eps)
        return losses

    # ------------------------------------------------------------------ #
    def save(self, path: str | Path, meta: dict[str, Any] | None = None) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(self.params)
        payload["__meta__"] = np.array(
            json.dumps(
                {"input_dim": self.input_dim, "hidden": self.hidden, "extra": meta or {}},
                ensure_ascii=False,
            )
        )
        np.savez_compressed(p, **payload)
        return p

    @classmethod
    def load(cls, path: str | Path) -> tuple["LSTMRegressor", dict[str, Any]]:
        with np.load(Path(path)) as d:
            meta = json.loads(str(d["__meta__"]))
            model = cls(meta["input_dim"], meta["hidden"])
            model.params = {k: d[k].copy() for k in d.files if k != "__meta__"}
        return model, meta
