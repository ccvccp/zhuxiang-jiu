"""训练循环：小批量 AdamW、早停、按验证损失恢复最优权重、延迟测量。"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

import numpy as np

from selfevo.nn.metrics import classification_metrics, cross_entropy_loss
from selfevo.nn.model import MLP
from selfevo.nn.optim import AdamW


@dataclass
class TrainConfig:
    epochs: int = 20
    batch_size: int = 256
    lr: float = 1e-3
    weight_decay: float = 0.0
    label_smoothing: float = 0.0
    patience: int = 4
    min_delta: float = 1e-4
    clip_norm: float = 5.0
    seed: int = 0
    eval_every: int = 1
    restore_best: bool = True
    lr_schedule: str = "constant"  # constant | cosine

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EpochRecord:
    epoch: int
    train_loss: float
    val_loss: float
    val_acc: float
    train_acc: float
    grad_norm: float
    lr: float
    seconds: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TrainResult:
    history: list[EpochRecord] = field(default_factory=list)
    best_epoch: int = 0
    best_val_acc: float = 0.0
    best_val_loss: float = float("inf")
    seconds: float = 0.0
    stopped_early: bool = False
    epochs_run: int = 0
    grad_norms: list[float] = field(default_factory=list)

    @property
    def final(self) -> EpochRecord:
        return self.history[-1]

    def curve(self, key: str) -> list[float]:
        return [float(getattr(rec, key)) for rec in self.history]

    def to_dict(self) -> dict[str, Any]:
        return {
            "best_epoch": self.best_epoch,
            "best_val_acc": self.best_val_acc,
            "best_val_loss": self.best_val_loss,
            "seconds": self.seconds,
            "stopped_early": self.stopped_early,
            "epochs_run": self.epochs_run,
            "history": [r.to_dict() for r in self.history],
        }


def _eval_loss_acc(model: MLP, x: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    logits, _ = model.forward(x, train=False)
    loss, _ = cross_entropy_loss(logits, y, 0.0)
    acc = float((logits.argmax(axis=1) == y).mean())
    return loss, acc


def train_model(
    model: MLP,
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_val: np.ndarray,
    y_val: np.ndarray,
    config: TrainConfig,
    *,
    init_params: bool = True,
    callback: Callable[[int, EpochRecord], None] | None = None,
) -> TrainResult:
    rng = np.random.default_rng(config.seed)
    if init_params:
        model.params = model.init_params(rng)
    opt = AdamW(
        model.params,
        lr=config.lr,
        weight_decay=config.weight_decay,
    )
    n = len(x_train)
    batch_size = min(config.batch_size, n)
    result = TrainResult()
    best_params = {k: v.copy() for k, v in model.params.items()}
    best_acc_at_best = 0.0
    stale = 0
    t_start = time.perf_counter()

    for epoch in range(config.epochs):
        t_epoch = time.perf_counter()
        if config.lr_schedule == "cosine":
            opt.lr = config.lr * (0.05 + 0.95 * 0.5 * (1.0 + np.cos(np.pi * epoch / max(config.epochs, 1))))
        else:
            opt.lr = config.lr
        order = rng.permutation(n)
        train_losses: list[float] = []
        grad_norms: list[float] = []
        correct = 0
        for start in range(0, n, batch_size):
            idx = order[start : start + batch_size]
            xb, yb = x_train[idx], y_train[idx]
            logits, cache = model.forward(xb, train=True, rng=rng)
            loss, dlogits = cross_entropy_loss(logits, yb, config.label_smoothing)
            grads = model.backward(cache, dlogits)
            if config.clip_norm > 0:
                total = np.sqrt(sum(float(np.sum(g * g)) for g in grads.values()))
                if total > config.clip_norm:
                    scale = config.clip_norm / (total + 1e-12)
                    grads = {k: g * scale for k, g in grads.items()}
            else:
                total = np.sqrt(sum(float(np.sum(g * g)) for g in grads.values()))
            grad_norms.append(total)
            opt.step(model.params, grads)
            train_losses.append(loss)
            correct += int((logits.argmax(axis=1) == yb).sum())

        val_loss, val_acc = _eval_loss_acc(model, x_val, y_val)
        train_loss = float(np.mean(train_losses))
        train_acc = correct / n
        rec = EpochRecord(
            epoch=epoch,
            train_loss=train_loss,
            val_loss=val_loss,
            val_acc=val_acc,
            train_acc=train_acc,
            grad_norm=float(np.mean(grad_norms)),
            lr=config.lr,
            seconds=time.perf_counter() - t_epoch,
        )
        result.history.append(rec)
        result.grad_norms.append(rec.grad_norm)
        result.epochs_run = epoch + 1
        if callback is not None:
            callback(epoch, rec)

        if val_loss < result.best_val_loss - config.min_delta:
            result.best_val_loss = val_loss
            result.best_val_acc = val_acc
            result.best_epoch = epoch
            best_acc_at_best = val_acc
            best_params = {k: v.copy() for k, v in model.params.items()}
            stale = 0
        else:
            stale += 1
            if stale >= config.patience:
                result.stopped_early = True
                break

    result.seconds = time.perf_counter() - t_start
    if config.restore_best and best_params:
        model.params = best_params
        result.best_val_acc = best_acc_at_best
    return result


def evaluate(
    model: MLP,
    x: np.ndarray,
    y: np.ndarray,
    *,
    num_classes: int | None = None,
) -> dict[str, Any]:
    probs = model.predict_proba(x)
    metrics = classification_metrics(y, probs, num_classes=num_classes or model.num_classes)
    logits, _ = model.forward(x, train=False)
    loss, _ = cross_entropy_loss(logits, y, 0.0)
    metrics["loss"] = loss
    return metrics


def measure_latency(
    model: MLP,
    sample: np.ndarray,
    *,
    repeats: int = 80,
    warmup: int = 10,
    blocks: int = 5,
) -> dict[str, float]:
    """单样本推理延迟：分块计时取最优块，降低系统负载与计时器开销的干扰。"""
    x = np.asarray(sample, dtype=np.float64).reshape(1, -1)
    for _ in range(warmup):
        model.forward(x, train=False)
    block_ms: list[float] = []
    for _ in range(blocks):
        t0 = time.perf_counter()
        for _ in range(repeats):
            model.forward(x, train=False)
        block_ms.append((time.perf_counter() - t0) / repeats * 1000.0)
    best = float(min(block_ms))
    return {
        "latency_ms": best,
        "latency_p90_ms": float(np.quantile(block_ms, 0.9)),
        "throughput_single": float(1000.0 / max(best, 1e-9)),
    }
