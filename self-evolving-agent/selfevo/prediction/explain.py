"""预判模型的可解释性：PCA 方差分解与动作维度的 Shapley 归因。"""

from __future__ import annotations

from typing import Any, Callable

import numpy as np

from selfevo.model.genome import Genome
from selfevo.perception.profile import ProfileReport
from selfevo.prediction.features import (
    ACTION_DIM,
    action_vector,
    pad_history,
    state_from_profile,
    zero_action,
)

ACTION_NAMES = (
    "深度变化",
    "宽度对数比",
    "Dropout 变化",
    "学习率对数变化",
    "归一化切换",
    "激活切换",
    "参数对数比",
    "FLOPs 对数比",
)


def pca(X: np.ndarray, n_components: int = 5) -> dict[str, Any]:
    """对特征矩阵做 PCA（SVD 实现），返回解释方差比与载荷。"""
    X = np.asarray(X, dtype=np.float64)
    if X.ndim != 2 or len(X) < 2:
        raise ValueError("PCA 需要至少两行的二维矩阵")
    mean = X.mean(axis=0)
    Xc = X - mean
    _, s, vt = np.linalg.svd(Xc, full_matrices=False)
    variance = s**2 / max(len(X) - 1, 1)
    total = float(variance.sum())
    ratios = variance / total if total > 0 else np.zeros_like(variance)
    k = min(n_components, len(ratios))
    return {
        "mean": mean.tolist(),
        "components": vt[:k].tolist(),
        "explained_variance": variance[:k].tolist(),
        "explained_variance_ratio": ratios[:k].tolist(),
        "cumulative_ratio": np.cumsum(ratios[:k]).tolist(),
        "n_samples": int(len(X)),
        "n_features": int(X.shape[1]),
    }


def permutation_shapley(
    predict_fn: Callable[[np.ndarray], float],
    instance: np.ndarray,
    baseline: np.ndarray,
    *,
    n_permutations: int = 64,
    seed: int = 0,
) -> np.ndarray:
    """排列采样估计 Shapley 值；满足 Σφ ≈ f(x) − f(baseline)。"""
    x = np.asarray(instance, dtype=np.float64)
    b = np.asarray(baseline, dtype=np.float64)
    if x.shape != b.shape:
        raise ValueError("instance 与 baseline 形状必须一致")
    d = len(x)
    rng = np.random.default_rng(seed)
    phi = np.zeros(d, dtype=np.float64)
    for _ in range(n_permutations):
        perm = rng.permutation(d)
        current = b.copy()
        prev = float(predict_fn(current))
        for idx in perm:
            current[idx] = x[idx]
            value = float(predict_fn(current))
            phi[idx] += value - prev
            prev = value
    return phi / max(n_permutations, 1)


def explain_action(
    predictor,
    history: list[np.ndarray],
    report: ProfileReport,
    candidate: Genome,
    *,
    input_dim: int,
    num_classes: int,
    n_permutations: int = 48,
    seed: int = 0,
) -> dict[str, Any]:
    """把“候选相对当前模型的验证精度增量”分解到 8 个动作维度。"""
    current_genome = Genome.from_dict(report.genome)
    state = state_from_profile(report)
    action = action_vector(current_genome, candidate, input_dim, num_classes)
    zero = zero_action()
    base_history = list(history)

    def predict(vec: np.ndarray) -> float:
        seq = pad_history(base_history + [np.concatenate([state, vec])])
        return float(predictor.predict_batch(seq[None, :, :])[0])

    phi = permutation_shapley(predict, action, zero, n_permutations=n_permutations, seed=seed)
    baseline_value = predict(zero)
    predicted_value = predict(action)
    return {
        "features": list(ACTION_NAMES),
        "action": action.tolist(),
        "shapley": phi.tolist(),
        "baseline_prediction": baseline_value,
        "predicted_value": predicted_value,
        "delta": predicted_value - baseline_value,
        "sum_shapley": float(phi.sum()),
        "n_permutations": n_permutations,
    }
