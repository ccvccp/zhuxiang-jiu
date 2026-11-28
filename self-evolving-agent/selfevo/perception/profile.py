"""模型运行状态画像：把一次训练后的模型转化为“可诊断的结构化观测”。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from selfevo.experiments.workload import Workload
from selfevo.model.genome import Genome
from selfevo.nn.metrics import classification_metrics
from selfevo.nn.model import MLP
from selfevo.nn.train import TrainResult
from selfevo.perception.probes import (
    layer_activation_stats,
    layer_gradient_stats,
    timing_breakdown,
)


@dataclass
class PerceptionConfig:
    """感知阈值与预算。默认值针对自建任务标定，可在实验中覆盖。"""

    target_accuracy: float = 0.86
    param_budget: int = 100_000
    latency_budget_ms: float = 0.075
    flops_budget: int = 300_000
    max_gap: float = 0.05
    max_dead_ratio: float = 0.30
    min_grad_balance: float = 0.08
    max_redundancy: float = 0.55
    max_ece: float = 0.08
    max_recall_gap: float = 0.12
    max_drift_drop: float = 0.05
    max_hard_drop: float = 0.10

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProfileReport:
    genome: dict[str, Any]
    genome_uid: str
    metrics: dict[str, Any]
    train_accuracy: float
    val_accuracy: float
    val_ece: float
    drift_accuracy: float
    hard_accuracy: float
    latency_ms: float
    latency_p90_ms: float
    params: int
    flops: int
    model_kb: float
    layers: list[dict[str, Any]]
    gradients: list[dict[str, Any]]
    timing: dict[str, Any]
    indicators: dict[str, float]
    history: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)

    @property
    def accuracy(self) -> float:
        return float(self.metrics["accuracy"])

    @property
    def macro_f1(self) -> float:
        return float(self.metrics["macro_f1"])

    @property
    def ece(self) -> float:
        return float(self.metrics["ece"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "genome": self.genome,
            "genome_uid": self.genome_uid,
            "metrics": self.metrics,
            "train_accuracy": self.train_accuracy,
            "val_accuracy": self.val_accuracy,
            "val_ece": self.val_ece,
            "drift_accuracy": self.drift_accuracy,
            "hard_accuracy": self.hard_accuracy,
            "latency_ms": self.latency_ms,
            "latency_p90_ms": self.latency_p90_ms,
            "equiv_latency_ms": self.indicators.get("equiv_latency_ms", 0.0),
            "params": self.params,
            "flops": self.flops,
            "model_kb": self.model_kb,
            "layers": self.layers,
            "gradients": self.gradients,
            "timing": self.timing,
            "indicators": self.indicators,
            "history": self.history,
            "config": self.config,
        }

    def summary(self) -> str:
        ind = self.indicators
        return (
            f"acc={self.accuracy:.4f} gap={ind['generalization_gap']:+.3f} "
            f"dead={ind['dead_ratio_max']:.3f} grad_bal={ind['grad_balance']:.3f} "
            f"redund={ind['redundancy_index']:.3f} lat={self.latency_ms:.3f}ms "
            f"params={self.params} ece={self.ece:.3f} drift_drop={ind['drift_drop']:.3f}"
        )


def _linear_slope(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    xs = np.arange(len(values), dtype=np.float64)
    ys = np.asarray(values, dtype=np.float64)
    denom = float(np.sum((xs - xs.mean()) ** 2))
    if denom <= 0:
        return 0.0
    return float(np.sum((xs - xs.mean()) * (ys - ys.mean())) / denom)


def _history_summary(result: TrainResult | None, model: MLP, workload: Workload, train_acc: float) -> dict[str, Any]:
    if result is None or not result.history:
        return {
            "best_epoch": 0,
            "epochs_run": 0,
            "best_val_acc": 0.0,
            "final_train_acc": train_acc,
            "final_val_acc": train_acc,
            "final_val_loss": 0.5,
            "loss_slope": 0.0,
            "grad_cv": 0.0,
            "stopped_early": False,
        }
    losses = [h.val_loss for h in result.history]
    grads = [h.grad_norm for h in result.history]
    tail = losses[-3:]
    loss_slope = _linear_slope(tail) / max(abs(np.mean(tail)), 1e-9)
    grad_cv = float(np.std(grads) / (np.mean(grads) + 1e-12)) if grads else 0.0
    return {
        "best_epoch": result.best_epoch,
        "epochs_run": result.epochs_run,
        "best_val_acc": result.best_val_acc,
        "final_train_acc": result.history[-1].train_acc,
        "final_val_acc": result.history[-1].val_acc,
        "final_val_loss": result.history[-1].val_loss,
        "loss_slope": float(loss_slope),
        "grad_cv": grad_cv,
        "stopped_early": result.stopped_early,
        "train_seconds": result.seconds,
    }


def profile_model(
    model: MLP,
    genome: Genome,
    workload: Workload,
    *,
    history: TrainResult | None = None,
    config: PerceptionConfig | None = None,
    latency_repeats: int = 15,
) -> ProfileReport:
    """采集模型在测试集、漂移集、难样本集上的表现与内部结构指标。"""
    cfg = config or PerceptionConfig()
    probs = model.predict_proba(workload.test.x)
    metrics = classification_metrics(workload.test.y, probs, num_classes=model.num_classes)

    train_sub = workload.train.take(2500, seed=11)
    train_probs = model.predict_proba(train_sub.x)
    train_acc = float((train_probs.argmax(axis=1) == train_sub.y).mean())

    val_probs = model.predict_proba(workload.val.x)
    val_metrics = classification_metrics(workload.val.y, val_probs, num_classes=model.num_classes)
    val_acc = float(val_metrics["accuracy"])
    val_ece = float(val_metrics["ece"])

    drift_probs = model.predict_proba(workload.drift.x)
    drift_acc = float((drift_probs.argmax(axis=1) == workload.drift.y).mean())
    hard_probs = model.predict_proba(workload.hard.x)
    hard_acc = float((hard_probs.argmax(axis=1) == workload.hard.y).mean())

    layers = layer_activation_stats(model, workload.test.x, max_samples=512)
    grad_batch = workload.train.take(512, seed=12)
    gradients = layer_gradient_stats(model, grad_batch.x, grad_batch.y)
    timing = timing_breakdown(model, workload.test.x[0], repeats=latency_repeats)

    hidden_grads = [g["grad_norm"] for g in gradients[:-1]]
    grad_balance = float(min(hidden_grads) / (max(hidden_grads) + 1e-12)) if hidden_grads else 1.0
    grad_first_last = float(hidden_grads[0] / (hidden_grads[-1] + 1e-12)) if len(hidden_grads) >= 2 else 1.0

    layer_shapes = model.layer_shapes()
    total_layer_params = sum(x["params"] for x in layer_shapes) + model.params["W_out"].size + model.params["b_out"].size
    weighted_deficit = 0.0
    for layer_stat, shape in zip(layers, layer_shapes):
        share = shape["params"] / max(total_layer_params, 1)
        weighted_deficit += share * (1.0 - float(layer_stat["rank_utilization"]))
    # 输出层不计入冗余（类别数固定），对隐藏层做归一化
    hidden_param_share = sum(x["params"] for x in layer_shapes) / max(total_layer_params, 1)
    redundancy_index = weighted_deficit / max(hidden_param_share, 1e-9)

    hist = _history_summary(history, model, workload, train_acc)
    params = model.param_count()
    flops = model.flops_per_sample()
    indicators = {
        "accuracy": float(metrics["accuracy"]),
        "macro_f1": float(metrics["macro_f1"]),
        "val_accuracy": val_acc,
        "val_ece": val_ece,
        "generalization_gap": float(train_acc - metrics["accuracy"]),
        "train_accuracy": train_acc,
        "dead_ratio_max": float(max((x["dead_ratio"] for x in layers), default=0.0)),
        "saturation_ratio_max": float(max((x["saturation_ratio"] for x in layers), default=0.0)),
        "grad_balance": grad_balance,
        "grad_first_last": grad_first_last,
        "grad_cv": float(hist["grad_cv"]),
        "redundancy_index": float(np.clip(redundancy_index, 0.0, 1.0)),
        "rank_utilization_mean": float(np.mean([x["rank_utilization"] for x in layers])) if layers else 1.0,
        "param_ratio": params / max(cfg.param_budget, 1),
        "latency_ratio": (0.25 * flops / 1e6) / max(cfg.latency_budget_ms, 1e-9),
        "equiv_latency_ms": 0.25 * flops / 1e6,
        "flops_ratio": flops / max(cfg.flops_budget, 1),
        "ece": float(metrics["ece"]),
        "recall_gap": float(metrics["recall_gap"]),
        "drift_drop": float(metrics["accuracy"] - drift_acc),
        "hard_drop": float(metrics["accuracy"] - hard_acc),
        "loss_slope": float(hist["loss_slope"]),
        "accuracy_deficit": float(max(0.0, cfg.target_accuracy - metrics["accuracy"])),
        "depth": float(genome.depth),
        "width_mean": float(np.mean(genome.widths)),
        "log_params": float(np.log10(max(params, 1))),
        "dropout": float(genome.dropout),
        "norm_flag": 1.0 if genome.norm == "layernorm" else 0.0,
        "act_tanh": 1.0 if genome.activation == "tanh" else 0.0,
        "act_gelu": 1.0 if genome.activation == "gelu" else 0.0,
        "param_budget_ratio": params / max(cfg.param_budget, 1),
    }
    return ProfileReport(
        genome=genome.to_dict(),
        genome_uid=genome.uid,
        metrics=metrics,
        train_accuracy=train_acc,
        val_accuracy=val_acc,
        val_ece=val_ece,
        drift_accuracy=drift_acc,
        hard_accuracy=hard_acc,
        latency_ms=float(timing["latency_ms"]),
        latency_p90_ms=float(timing["latency_p90_ms"]),
        params=params,
        flops=flops,
        model_kb=float(model.param_nbytes() / 1024.0),
        layers=layers,
        gradients=gradients,
        timing=timing,
        indicators=indicators,
        history=hist,
        config=cfg.to_dict(),
    )
