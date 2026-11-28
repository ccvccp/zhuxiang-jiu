"""缺陷模式识别：用有监督分类器从画像特征中识别缺陷类型。

训练语料由“受控缺陷注入”构造：对每类缺陷采样若干基因组，短训练后采集画像，
标签即注入类型。该分类器与阈值规则互补——规则提供可解释证据，分类器捕捉
高维特征间的联合模式。
"""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from selfevo.model.genome import Genome
from selfevo.model.transplant import build_model
from selfevo.model.zoo import defect_templates, healthy_prior
from selfevo.nn.train import TrainConfig, train_model
from selfevo.perception.defects import DEFECT_CATALOG, Defect
from selfevo.perception.profile import PerceptionConfig, ProfileReport, profile_model
from selfevo.utils import make_rng

FEATURE_NAMES: tuple[str, ...] = (
    "accuracy",
    "macro_f1",
    "ece",
    "generalization_gap",
    "dead_ratio_max",
    "saturation_ratio_max",
    "grad_balance",
    "grad_first_last_log",
    "redundancy_index",
    "rank_utilization_mean",
    "param_ratio_log",
    "latency_ratio_log",
    "flops_ratio_log",
    "recall_gap",
    "drift_drop",
    "hard_drop",
    "loss_slope",
    "grad_cv",
    "depth",
    "width_mean_log",
    "log_params",
    "dropout",
    "norm_flag",
    "act_tanh",
)


def profile_features(report: ProfileReport) -> np.ndarray:
    """把 ProfileReport 转成定长特征向量（对重尾指标做对数压缩）。"""
    ind = report.indicators
    values = [
        ind["accuracy"],
        ind["macro_f1"],
        ind["ece"],
        ind["generalization_gap"],
        ind["dead_ratio_max"],
        ind["saturation_ratio_max"],
        ind["grad_balance"],
        np.log10(np.clip(ind["grad_first_last"], 1e-4, 1e4)),
        ind["redundancy_index"],
        ind["rank_utilization_mean"],
        np.log1p(max(ind["param_ratio"], 0.0)),
        np.log1p(max(ind["latency_ratio"], 0.0)),
        np.log1p(max(ind["flops_ratio"], 0.0)),
        ind["recall_gap"],
        ind["drift_drop"],
        ind["hard_drop"],
        ind["loss_slope"],
        min(ind["grad_cv"], 5.0),
        ind["depth"],
        np.log2(max(ind["width_mean"], 1.0)),
        ind["log_params"],
        ind["dropout"],
        ind["norm_flag"],
        ind["act_tanh"],
    ]
    return np.asarray(values, dtype=np.float64)


@dataclass
class PatternEval:
    accuracy: float
    macro_f1: float
    per_class_recall: dict[str, float]
    confusion: list[list[int]]
    n: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "accuracy": self.accuracy,
            "macro_f1": self.macro_f1,
            "per_class_recall": self.per_class_recall,
            "confusion": self.confusion,
            "n": self.n,
        }


class DefectPatternModel:
    """多分类逻辑回归（softmax）+ 标准化，纯 NumPy 训练。"""

    def __init__(self, classes: Sequence[str] | None = None) -> None:
        self.classes: list[str] = list(classes or [])
        self.W: np.ndarray | None = None
        self.b: np.ndarray | None = None
        self.mean: np.ndarray | None = None
        self.std: np.ndarray | None = None
        self.meta: dict[str, Any] = {}

    # ------------------------------------------------------------------ #
    def _standardize(self, X: np.ndarray) -> np.ndarray:
        assert self.mean is not None and self.std is not None
        return (X - self.mean) / self.std

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        epochs: int = 800,
        lr: float = 0.05,
        l2: float = 2e-3,
        seed: int = 0,
    ) -> "DefectPatternModel":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.int64)
        self.mean = X.mean(axis=0)
        self.std = X.std(axis=0) + 1e-8
        Xs = self._standardize(X)
        n, f = Xs.shape
        c = len(self.classes)
        rng = np.random.default_rng(seed)
        self.W = rng.normal(0, 0.01, size=(f, c))
        self.b = np.zeros(c)
        # 类别均衡权重
        counts = np.bincount(y, minlength=c).astype(np.float64)
        class_weight = np.where(counts > 0, n / (c * np.maximum(counts, 1)), 0.0)
        sw = class_weight[y]
        Y = np.zeros((n, c))
        Y[np.arange(n), y] = 1.0

        mW = np.zeros_like(self.W)
        vW = np.zeros_like(self.W)
        mb = np.zeros_like(self.b)
        vb = np.zeros_like(self.b)
        beta1, beta2, eps = 0.9, 0.999, 1e-8
        for t in range(1, epochs + 1):
            logits = Xs @ self.W + self.b
            logits -= logits.max(axis=1, keepdims=True)
            probs = np.exp(logits)
            probs /= probs.sum(axis=1, keepdims=True)
            diff = (probs - Y) * sw[:, None] / sw.sum()
            gW = Xs.T @ diff + l2 * self.W
            gb = diff.sum(axis=0)
            mW = beta1 * mW + (1 - beta1) * gW
            vW = beta2 * vW + (1 - beta2) * gW**2
            mb = beta1 * mb + (1 - beta1) * gb
            vb = beta2 * vb + (1 - beta2) * gb**2
            self.W -= lr * (mW / (1 - beta1**t)) / (np.sqrt(vW / (1 - beta2**t)) + eps)
            self.b -= lr * (mb / (1 - beta1**t)) / (np.sqrt(vb / (1 - beta2**t)) + eps)
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        assert self.W is not None and self.b is not None
        X = np.atleast_2d(np.asarray(X, dtype=np.float64))
        logits = self._standardize(X) @ self.W + self.b
        logits -= logits.max(axis=1, keepdims=True)
        probs = np.exp(logits)
        return probs / probs.sum(axis=1, keepdims=True)

    def predict(self, X: np.ndarray) -> np.ndarray:
        return self.predict_proba(X).argmax(axis=1)

    def evaluate(self, X: np.ndarray, y: np.ndarray) -> PatternEval:
        pred = self.predict(X)
        y = np.asarray(y)
        c = len(self.classes)
        cm = np.zeros((c, c), dtype=int)
        for t, p in zip(y, pred):
            cm[int(t), int(p)] += 1
        recalls = {}
        f1s = []
        for i, name in enumerate(self.classes):
            tp = cm[i, i]
            fn = cm[i].sum() - tp
            fp = cm[:, i].sum() - tp
            rec = tp / (tp + fn) if tp + fn else 0.0
            prec = tp / (tp + fp) if tp + fp else 0.0
            f1s.append(2 * prec * rec / (prec + rec) if prec + rec else 0.0)
            recalls[name] = float(rec)
        return PatternEval(
            accuracy=float((pred == y).mean()),
            macro_f1=float(np.mean(f1s)),
            per_class_recall=recalls,
            confusion=cm.tolist(),
            n=int(len(y)),
        )

    # ------------------------------------------------------------------ #
    def save(self, path: str | Path, extra: dict[str, Any] | None = None) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        meta = {**self.meta, "classes": self.classes, "features": list(FEATURE_NAMES), "extra": extra or {}}
        np.savez_compressed(
            p,
            W=self.W,
            b=self.b,
            mean=self.mean,
            std=self.std,
            meta=np.array(json.dumps(meta, ensure_ascii=False)),
        )
        return p

    @classmethod
    def load(cls, path: str | Path) -> "DefectPatternModel":
        with np.load(Path(path)) as d:
            meta = json.loads(str(d["meta"]))
            model = cls(meta["classes"])
            model.W = d["W"].copy()
            model.b = d["b"].copy()
            model.mean = d["mean"].copy()
            model.std = d["std"].copy()
            model.meta = meta
        return model

    # ------------------------------------------------------------------ #
    def detect(self, report: ProfileReport, *, min_confidence: float = 0.5) -> list[Defect]:
        proba = self.predict_proba(profile_features(report)[None, :])[0]
        order = np.argsort(proba)[::-1]
        defects: list[Defect] = []
        for idx in order:
            code = self.classes[int(idx)]
            conf = float(min(0.85, proba[int(idx)]))
            if code == "healthy" or conf < min_confidence:
                continue
            catalog = DEFECT_CATALOG.get(code, {})
            defects.append(
                Defect(
                    code=code,
                    severity=0.65 * conf,
                    confidence=conf,
                    evidence={
                        "pattern_probability": round(conf, 4),
                        "pattern_classes": dict(
                            sorted(
                                {name: round(float(p), 3) for name, p in zip(self.classes, proba)}.items(),
                                key=lambda kv: kv[1],
                                reverse=True,
                            )
                        ),
                        "family": catalog.get("family", "unknown"),
                    },
                    source="pattern",
                )
            )
        return defects


def jitter_genome(genome: Genome, rng: np.random.Generator) -> Genome:
    widths = tuple(
        int(np.clip(round(w * rng.uniform(0.8, 1.25)), 8, 1024)) for w in genome.widths
    )
    lr = float(np.clip(genome.lr * rng.uniform(0.7, 1.4), 1e-5, 0.05))
    dropout = float(np.clip(genome.dropout + rng.uniform(-0.03, 0.03), 0.0, 0.6))
    return Genome(
        widths=widths,
        activation=genome.activation,
        norm=genome.norm,
        dropout=round(dropout, 3),
        lr=lr,
        weight_decay=genome.weight_decay,
        label_smoothing=genome.label_smoothing,
        bias_init=genome.bias_init,
    )


def build_pattern_dataset(
    workload,
    *,
    seed: int = 0,
    n_variants: int = 3,
    train_epochs: int = 5,
    max_train_samples: int = 3000,
    config: PerceptionConfig | None = None,
    verbose: bool = False,
) -> tuple[list[ProfileReport], list[str], dict[str, Any]]:
    """构造缺陷模式识别语料：缺陷注入 -> 短训练 -> 画像 -> 标签。"""
    rng = make_rng(seed)
    templates = defect_templates()
    reports: list[ProfileReport] = []
    labels: list[str] = []
    for code, genomes in templates.items():
        epochs = train_epochs + (3 if code == "healthy" else 0)
        for v in range(n_variants):
            base = genomes[v % len(genomes)]
            genome = jitter_genome(base, rng) if code != "healthy" else healthy_prior(rng)
            subset = workload.train.take(
                max_train_samples, seed=seed + 17 * v + zlib.crc32(code.encode("utf-8")) % 1000
            )
            model = build_model(genome, workload.input_dim, workload.num_classes, seed=seed + v)
            cfg = TrainConfig(
                epochs=epochs,
                batch_size=512,
                lr=genome.lr,
                weight_decay=genome.weight_decay,
                label_smoothing=genome.label_smoothing,
                patience=99,
                seed=seed + v,
                restore_best=True,
            )
            result = train_model(model, subset.x, subset.y, workload.val.x, workload.val.y, cfg)
            report = profile_model(
                model,
                genome,
                workload,
                history=result,
                config=config,
                latency_repeats=5,
            )
            reports.append(report)
            labels.append(code)
            if verbose:
                print(f"  [{code:22s}] {genome.describe():48s} acc={report.accuracy:.3f} "
                      f"gap={report.indicators['generalization_gap']:+.3f}")
    meta = {
        "n_samples": len(reports),
        "classes": list(templates.keys()),
        "train_epochs": train_epochs,
        "max_train_samples": max_train_samples,
        "seed": seed,
    }
    return reports, labels, meta


def train_pattern_model(
    workload,
    out_dir: str | Path,
    *,
    seed: int = 0,
    n_variants: int = 3,
    train_epochs: int = 5,
    holdout: float = 0.25,
    config: PerceptionConfig | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """训练并持久化缺陷模式模型，按注入模板分层留出验证集。"""
    reports, labels, meta = build_pattern_dataset(
        workload,
        seed=seed,
        n_variants=n_variants,
        train_epochs=train_epochs,
        config=config,
        verbose=verbose,
    )
    classes = sorted(set(labels))
    X = np.stack([profile_features(r) for r in reports])
    y = np.asarray([classes.index(lab) for lab in labels])
    # 每个类别按顺序留出最后若干样本，保证验证集覆盖所有缺陷类型
    rng = make_rng(seed + 1)
    train_idx: list[int] = []
    test_idx: list[int] = []
    for c in range(len(classes)):
        idx = np.flatnonzero(y == c)
        rng.shuffle(idx)
        n_test = max(1, int(round(holdout * len(idx))))
        test_idx.extend(idx[:n_test].tolist())
        train_idx.extend(idx[n_test:].tolist())
    model = DefectPatternModel(classes)
    model.fit(X[train_idx], y[train_idx], seed=seed)
    eval_res = model.evaluate(X[test_idx], y[test_idx])
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    model.save(out / "pattern_model.npz", extra={"eval": eval_res.to_dict(), "dataset": meta})
    (out / "pattern_dataset.json").write_text(
        json.dumps(
            {
                "meta": meta,
                "labels": labels,
                "eval": eval_res.to_dict(),
                "train_size": len(train_idx),
                "test_size": len(test_idx),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "model": model,
        "eval": eval_res,
        "meta": meta,
        "train_size": len(train_idx),
        "test_size": len(test_idx),
        "reports": reports,
        "labels": labels,
    }
