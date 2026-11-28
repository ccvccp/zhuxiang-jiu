"""仿真验证：按保真度分级训练候选架构，输出可比较的验证结果。"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from selfevo.experiments.workload import Workload
from selfevo.model.genome import Genome
from selfevo.model.transplant import build_model
from selfevo.nn.metrics import classification_metrics
from selfevo.nn.model import MLP
from selfevo.nn.train import TrainConfig, TrainResult, evaluate, measure_latency, train_model
from selfevo.perception.profile import PerceptionConfig


@dataclass(frozen=True)
class Fidelity:
    name: str
    epochs: int
    train_samples: int
    patience: int
    cosine: bool
    measure_latency: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


FIDELITIES: dict[str, Fidelity] = {
    "probe": Fidelity("probe", epochs=2, train_samples=2000, patience=99, cosine=False),
    "proxy": Fidelity("proxy", epochs=8, train_samples=3500, patience=99, cosine=False),
    "full": Fidelity("full", epochs=30, train_samples=7000, patience=8, cosine=True, measure_latency=True),
}


@dataclass
class SimulationResult:
    genome: Genome
    fidelity: str
    seed: int
    val_accuracy: float
    val_loss: float
    val_ece: float
    test_accuracy: float | None
    test_macro_f1: float | None
    test_ece: float | None
    latency_ms: float
    params: int
    flops: int
    seconds: float
    epochs_run: int
    best_epoch: int
    history: dict[str, list[float]] = field(default_factory=dict)
    model: MLP | None = None
    train_result: TrainResult | None = None

    @property
    def uid(self) -> str:
        return self.genome.uid

    @property
    def equiv_latency_ms(self) -> float:
        return float(0.25 * self.flops / 1e6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "genome": self.genome.to_dict(),
            "genome_uid": self.genome.uid,
            "fidelity": self.fidelity,
            "seed": self.seed,
            "val_accuracy": self.val_accuracy,
            "val_loss": self.val_loss,
            "val_ece": self.val_ece,
            "test_accuracy": self.test_accuracy,
            "test_macro_f1": self.test_macro_f1,
            "test_ece": self.test_ece,
            "latency_ms": self.latency_ms,
            "equiv_latency_ms": self.equiv_latency_ms,
            "params": self.params,
            "flops": self.flops,
            "seconds": self.seconds,
            "epochs_run": self.epochs_run,
            "best_epoch": self.best_epoch,
            "history": self.history,
        }


class Simulator:
    """带内存缓存的训练模拟器，保证同一候选在同一保真度下只评估一次。"""

    def __init__(
        self,
        workload: Workload,
        *,
        config: PerceptionConfig | None = None,
        seed: int = 0,
    ) -> None:
        self.workload = workload
        self.config = config or PerceptionConfig()
        self.seed = seed
        self._cache: dict[tuple[str, str, int], SimulationResult] = {}
        self.evaluations = 0
        self.training_seconds = 0.0

    # ------------------------------------------------------------------ #
    def run(
        self,
        genome: Genome,
        fidelity: str | Fidelity = "proxy",
        *,
        seed: int | None = None,
        force: bool = False,
    ) -> SimulationResult:
        fid = FIDELITIES[fidelity] if isinstance(fidelity, str) else fidelity
        use_seed = self.seed if seed is None else seed
        key = (genome.uid, fid.name, use_seed)
        if key in self._cache and not force:
            return self._cache[key]

        subset = self.workload.train
        if fid.train_samples < len(self.workload.train):
            subset = self.workload.train.take(fid.train_samples, seed=use_seed + 31)
        model = build_model(genome, self.workload.input_dim, self.workload.num_classes, seed=use_seed)
        cfg = TrainConfig(
            epochs=fid.epochs,
            batch_size=512,
            lr=genome.lr,
            weight_decay=genome.weight_decay,
            label_smoothing=genome.label_smoothing,
            patience=fid.patience,
            seed=use_seed,
            lr_schedule="cosine" if fid.cosine else "constant",
        )
        t0 = time.perf_counter()
        result = train_model(model, subset.x, subset.y, self.workload.val.x, self.workload.val.y, cfg)
        seconds = time.perf_counter() - t0
        self.training_seconds += seconds
        self.evaluations += 1

        val_probs = model.predict_proba(self.workload.val.x)
        val_acc = float((val_probs.argmax(axis=1) == self.workload.val.y).mean())
        val_metrics = classification_metrics(self.workload.val.y, val_probs, num_classes=model.num_classes)
        val_loss = result.best_val_loss

        test_acc = test_f1 = test_ece = None
        latency_ms = 0.0
        if fid.name == "full":
            test = evaluate(model, self.workload.test.x, self.workload.test.y)
            test_acc = float(test["accuracy"])
            test_f1 = float(test["macro_f1"])
            test_ece = float(test["ece"])
            latency_ms = measure_latency(model, self.workload.test.x[0], repeats=20)["latency_ms"]
        if fid.measure_latency and latency_ms == 0.0:
            latency_ms = measure_latency(model, self.workload.test.x[0], repeats=10)["latency_ms"]

        sim = SimulationResult(
            genome=genome,
            fidelity=fid.name,
            seed=use_seed,
            val_accuracy=val_acc,
            val_loss=float(val_loss),
            val_ece=float(val_metrics["ece"]),
            test_accuracy=test_acc,
            test_macro_f1=test_f1,
            test_ece=test_ece,
            latency_ms=float(latency_ms),
            params=model.param_count(),
            flops=model.flops_per_sample(),
            seconds=float(seconds),
            epochs_run=result.epochs_run,
            best_epoch=result.best_epoch,
            history={
                "val_acc": result.curve("val_acc"),
                "val_loss": result.curve("val_loss"),
                "train_acc": result.curve("train_acc"),
            },
            model=model if fid.name == "full" else None,
            train_result=result,
        )
        self._cache[key] = sim
        return sim

    def profile_metrics(self, result: SimulationResult) -> dict[str, Any]:
        if result.model is None:
            raise ValueError("只有 full 保真度的仿真结果保留模型")
        return evaluate(result.model, self.workload.test.x, self.workload.test.y)
