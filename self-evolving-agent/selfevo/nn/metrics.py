"""分类评估指标：准确率、宏平均 F1、逐类召回、ECE、NLL 等。"""

from __future__ import annotations

import numpy as np

from selfevo.utils import softmax


def confusion_matrix(y_true: np.ndarray, y_pred: np.ndarray, num_classes: int) -> np.ndarray:
    cm = np.zeros((num_classes, num_classes), dtype=np.int64)
    for t, p in zip(y_true, y_pred):
        cm[int(t), int(p)] += 1
    return cm


def classification_metrics(
    y_true: np.ndarray,
    probs: np.ndarray,
    *,
    num_classes: int | None = None,
    n_bins: int = 10,
) -> dict[str, object]:
    y_true = np.asarray(y_true, dtype=np.int64)
    probs = np.asarray(probs, dtype=np.float64)
    if num_classes is None:
        num_classes = probs.shape[1]
    pred = probs.argmax(axis=1)
    n = len(y_true)
    cm = confusion_matrix(y_true, pred, num_classes)

    per_class_recall = []
    per_class_precision = []
    f1s = []
    for c in range(num_classes):
        tp = cm[c, c]
        fn = cm[c, :].sum() - tp
        fp = cm[:, c].sum() - tp
        recall = tp / (tp + fn) if tp + fn > 0 else 0.0
        precision = tp / (tp + fp) if tp + fp > 0 else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall > 0 else 0.0
        per_class_recall.append(float(recall))
        per_class_precision.append(float(precision))
        f1s.append(float(f1))

    conf = probs.max(axis=1)
    correct = (pred == y_true).astype(np.float64)
    ece = 0.0
    bin_edges = np.linspace(0.0, 1.0, n_bins + 1)
    for i in range(n_bins):
        lo, hi = bin_edges[i], bin_edges[i + 1]
        mask = (conf > lo) & (conf <= hi) if i > 0 else (conf >= lo) & (conf <= hi)
        if not np.any(mask):
            continue
        acc_bin = correct[mask].mean()
        conf_bin = conf[mask].mean()
        ece += (mask.sum() / n) * abs(acc_bin - conf_bin)
    p_true = np.clip(probs[np.arange(n), y_true], 1e-12, 1.0)
    nll = float(-np.mean(np.log(p_true)))
    brier = float(np.mean(np.sum((probs - np.eye(num_classes)[y_true]) ** 2, axis=1)))
    recalls = np.asarray(per_class_recall)
    return {
        "accuracy": float(correct.mean()),
        "macro_f1": float(np.mean(f1s)),
        "macro_recall": float(recalls.mean()),
        "min_class_recall": float(recalls.min()),
        "max_class_recall": float(recalls.max()),
        "recall_gap": float(recalls.max() - recalls.min()),
        "per_class_recall": per_class_recall,
        "per_class_precision": per_class_precision,
        "ece": float(ece),
        "nll": nll,
        "brier": brier,
        "confusion": cm.tolist(),
        "n": int(n),
    }


def accuracy(y_true: np.ndarray, probs: np.ndarray) -> float:
    return float((probs.argmax(axis=1) == y_true).mean())


def cross_entropy_loss(
    logits: np.ndarray, y: np.ndarray, label_smoothing: float = 0.0
) -> tuple[float, np.ndarray]:
    """返回损失与对 logits 的梯度。标签平滑按 q=(1-eps)*onehot+eps/K 计算。"""
    n = logits.shape[0]
    k = logits.shape[1]
    probs = softmax(logits)
    if label_smoothing > 0:
        q = np.full((n, k), label_smoothing / k, dtype=np.float64)
        q[np.arange(n), y] += 1.0 - label_smoothing
    else:
        q = np.zeros((n, k), dtype=np.float64)
        q[np.arange(n), y] = 1.0
    loss = float(-np.sum(q * np.log(np.clip(probs, 1e-12, 1.0))) / n)
    grad = (probs - q) / n
    return loss, grad


def labeled_loss(logits: np.ndarray, y: np.ndarray) -> float:
    """无平滑的监控损失。"""
    loss, _ = cross_entropy_loss(logits, y, 0.0)
    return loss
