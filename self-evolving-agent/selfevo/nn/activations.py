"""激活函数及其解析导数（前向返回缓存，反向复用）。"""

from __future__ import annotations

from typing import Any

import numpy as np

_SQRT_2_OVER_PI = float(np.sqrt(2.0 / np.pi))


def _gelu(x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    inner = _SQRT_2_OVER_PI * (x + 0.044715 * x**3)
    t = np.tanh(inner)
    return 0.5 * x * (1.0 + t), t


def forward(name: str, x: np.ndarray) -> tuple[np.ndarray, Any]:
    """返回 (激活值, 反向缓存)。"""
    if name == "relu":
        y = np.maximum(x, 0.0)
        return y, y
    if name == "leaky_relu":
        y = np.where(x > 0, x, 0.01 * x)
        return y, y
    if name == "tanh":
        y = np.tanh(x)
        return y, y
    if name == "sigmoid":
        y = 1.0 / (1.0 + np.exp(-np.clip(x, -60.0, 60.0)))
        return y, y
    if name == "gelu":
        y, t = _gelu(x)
        return y, (x, t)
    if name == "linear":
        return x, None
    raise ValueError(f"未知激活函数: {name}")


def backward(name: str, dy: np.ndarray, cache: Any) -> np.ndarray:
    """给定上游梯度 dy，返回对输入的梯度。"""
    if name == "relu":
        return dy * (cache > 0)
    if name == "leaky_relu":
        return dy * np.where(cache > 0, 1.0, 0.01)
    if name == "tanh":
        return dy * (1.0 - cache * cache)
    if name == "sigmoid":
        return dy * cache * (1.0 - cache)
    if name == "gelu":
        x, t = cache
        dt = (1.0 - t * t) * _SQRT_2_OVER_PI * (1.0 + 3.0 * 0.044715 * x * x)
        return dy * (0.5 * (1.0 + t) + 0.5 * x * dt)
    if name == "linear":
        return dy
    raise ValueError(f"未知激活函数: {name}")


ACTIVATIONS = ("relu", "leaky_relu", "tanh", "sigmoid", "gelu", "linear")


def activation_smoothness(name: str) -> float:
    """粗略刻画梯度传播的平滑程度，用于理论评估中的梯度流打分。"""
    return {"relu": 0.8, "leaky_relu": 0.85, "gelu": 0.9, "tanh": 0.6, "sigmoid": 0.35, "linear": 1.0}[name]
