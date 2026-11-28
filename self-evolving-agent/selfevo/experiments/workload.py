"""自建任务与数据工作负载。

为了在离线环境下得到**可复现、可解释、可学习**的评测场景，本模块用固定的
生成式教师网络构造一个 5 类表格分类任务：

* 24 维特征 = 14 维潜因子投影 + 4 维线性冗余特征 + 6 维纯噪声；
* 标签由固定教师 MLP 的 argmax 给出，并通过分层重采样保证类别均衡；
* 按 3% 比例注入标签噪声；
* 提供独立测试集、分布漂移集与“难样本”切片，用于评估鲁棒性。

所有随机性均由种子决定，生成结果与运行环境无关。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.utils import ensure_dir, make_rng


@dataclass
class Split:
    x: np.ndarray
    y: np.ndarray

    def __len__(self) -> int:
        return int(len(self.y))

    def take(self, n: int, seed: int = 0) -> "Split":
        if n >= len(self):
            return self
        rng = make_rng(seed)
        idx = rng.choice(len(self), size=n, replace=False)
        return Split(self.x[idx], self.y[idx])


@dataclass
class Workload:
    name: str
    input_dim: int
    num_classes: int
    train: Split
    val: Split
    test: Split
    drift: Split
    hard: Split
    teacher_accuracy: float
    meta: dict[str, Any] = field(default_factory=dict)
    _scaler: tuple[np.ndarray, np.ndarray] | None = None

    @property
    def train_size(self) -> int:
        return len(self.train)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "input_dim": self.input_dim,
            "num_classes": self.num_classes,
            "sizes": {
                "train": len(self.train),
                "val": len(self.val),
                "test": len(self.test),
                "drift": len(self.drift),
                "hard": len(self.hard),
            },
            "class_distribution": np.bincount(self.train.y, minlength=self.num_classes).tolist(),
            "teacher_accuracy": self.teacher_accuracy,
            **self.meta,
        }

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        ensure_dir(p.parent)
        np.savez_compressed(
            p,
            x_train=self.train.x,
            y_train=self.train.y,
            x_val=self.val.x,
            y_val=self.val.y,
            x_test=self.test.x,
            y_test=self.test.y,
            x_drift=self.drift.x,
            y_drift=self.drift.y,
            x_hard=self.hard.x,
            y_hard=self.hard.y,
            meta=np.array(json.dumps(self.describe(), ensure_ascii=False)),
        )
        return p

    @classmethod
    def load(cls, path: str | Path) -> "Workload":
        with np.load(Path(path)) as d:
            meta = json.loads(str(d["meta"]))
            return cls(
                name=meta["name"],
                input_dim=int(meta["input_dim"]),
                num_classes=int(meta["num_classes"]),
                train=Split(d["x_train"].copy(), d["y_train"].copy()),
                val=Split(d["x_val"].copy(), d["y_val"].copy()),
                test=Split(d["x_test"].copy(), d["y_test"].copy()),
                drift=Split(d["x_drift"].copy(), d["y_drift"].copy()),
                hard=Split(d["x_hard"].copy(), d["y_hard"].copy()),
                teacher_accuracy=float(meta["teacher_accuracy"]),
                meta={
                    k: v
                    for k, v in meta.items()
                    if k not in ("sizes", "class_distribution", "name", "input_dim", "num_classes", "teacher_accuracy")
                },
            )


def _make_teacher(
    input_dim: int, hidden: int, num_classes: int, rng: np.random.Generator, depth: int = 1
) -> dict[str, np.ndarray]:
    params = {
        "W1": rng.normal(0, np.sqrt(2.0 / input_dim), (input_dim, hidden)),
        "b1": np.zeros(hidden),
        "W2": rng.normal(0, np.sqrt(2.0 / hidden), (hidden, hidden)),
        "b2": np.zeros(hidden),
        "W3": rng.normal(0, np.sqrt(1.0 / hidden), (hidden, num_classes)),
        "b3": np.zeros(num_classes),
    }
    params["_depth"] = np.array(depth)
    return params


def _teacher_logits(params: dict[str, np.ndarray], x: np.ndarray) -> np.ndarray:
    h = np.tanh(x @ params["W1"] + params["b1"])
    if int(params["_depth"]) >= 2:
        h = np.tanh(h @ params["W2"] + params["b2"])
    return h @ params["W3"] + params["b3"]


def _select_balanced(y: np.ndarray, n_per_class: int, rng: np.random.Generator) -> np.ndarray:
    """按类别分层抽样，返回样本索引。"""
    chosen: list[np.ndarray] = []
    for c in range(int(y.max()) + 1):
        idx = np.flatnonzero(y == c)
        replace = len(idx) < n_per_class
        chosen.append(rng.choice(idx, size=n_per_class, replace=replace))
    return np.concatenate(chosen)


def make_workload(
    seed: int = 7,
    *,
    n_total: int = 10_000,
    input_dim: int = 20,
    num_classes: int = 5,
    label_noise: float = 0.03,
    drift_strength: float = 1.0,
    teacher_hidden: int = 24,
    teacher_depth: int = 1,
    feature_noise: float = 0.08,
) -> Workload:
    """生成自建任务数据；返回已标准化、已切分的工作负载。"""
    rng = make_rng(seed)
    n_per_class = n_total // num_classes
    n_total = n_per_class * num_classes
    n_informative = 12
    n_redundant = 4
    n_noise = input_dim - n_informative - n_redundant
    if n_noise < 1:
        raise ValueError("input_dim 至少为 17")

    pool_size = max(n_total * 4, 40_000)
    z = rng.normal(size=(pool_size, n_informative))
    proj = rng.normal(0, 1.0 / np.sqrt(n_informative), (n_informative, input_dim - n_redundant - n_noise))
    x_core = np.tanh(z @ proj) * rng.uniform(0.8, 1.3, size=(1, proj.shape[1]))
    x_core += rng.normal(0, feature_noise, size=x_core.shape)

    # 冗余特征：已有特征的线性组合 + 很小的噪声
    mix = rng.normal(0, 0.55, size=(x_core.shape[1], n_redundant))
    x_redundant = x_core @ mix + rng.normal(0, 0.03, size=(pool_size, n_redundant))
    x_noise = rng.normal(0, 1.0, size=(pool_size, n_noise))
    x_pool = np.concatenate([x_core, x_redundant, x_noise], axis=1)

    teacher = _make_teacher(input_dim, teacher_hidden, num_classes, make_rng(seed + 991), depth=teacher_depth)
    logits = _teacher_logits(teacher, x_pool)
    logits = logits - logits.mean(axis=1, keepdims=True)
    y_clean_pool = logits.argmax(axis=1)

    # 类别均衡：每类抽取相同数量（不足则重复采样）
    idx = _select_balanced(y_clean_pool, n_per_class, rng)
    rng.shuffle(idx)
    x = x_pool[idx]
    y_clean = y_clean_pool[idx]

    y = y_clean.copy()
    flip = rng.random(n_total) < label_noise
    y[flip] = rng.integers(0, num_classes, size=int(flip.sum()))

    # 分层切分：保证训练/验证/测试的类别分布一致（避免切分偶然性）
    train_idx_l: list[np.ndarray] = []
    val_idx_l: list[np.ndarray] = []
    test_idx_l: list[np.ndarray] = []
    for c in range(num_classes):
        idx_c = np.flatnonzero(y == c)
        rng.shuffle(idx_c)
        n_c = len(idx_c)
        n_tr = int(round(0.70 * n_c))
        n_va = int(round(0.15 * n_c))
        train_idx_l.append(idx_c[:n_tr])
        val_idx_l.append(idx_c[n_tr : n_tr + n_va])
        test_idx_l.append(idx_c[n_tr + n_va :])
    train_idx = np.concatenate(train_idx_l)
    val_idx = np.concatenate(val_idx_l)
    test_idx = np.concatenate(test_idx_l)
    rng.shuffle(train_idx)
    rng.shuffle(val_idx)
    rng.shuffle(test_idx)

    # 标准化（仅用训练统计量，避免信息泄漏）
    mean = x[train_idx].mean(axis=0)
    std = x[train_idx].std(axis=0) + 1e-8
    xs = (x - mean) / std

    # 漂移集：对一部分特征做仿射扰动并提高噪声，模拟部署环境变化
    drift_rng = make_rng(seed + 2027)
    xd = xs.copy()
    n_shift = max(1, int(0.25 * input_dim))
    shift_idx = drift_rng.choice(input_dim, size=n_shift, replace=False)
    xd[:, shift_idx] = xd[:, shift_idx] * (1.0 + 0.3 * drift_strength) + 0.2 * drift_strength
    xd = xd + drift_rng.normal(0, 0.12 * drift_strength, size=xd.shape)
    drift_logits = _teacher_logits(teacher, xd * std + mean)
    drift_logits = drift_logits - drift_logits.mean(axis=1, keepdims=True)
    y_drift = drift_logits.argmax(axis=1)

    # 难样本：仅从测试段中选取教师 logits 间隔最小的 25%（避免训练集泄漏）
    top2 = np.sort(logits, axis=1)[:, -2:]
    margin = top2[:, 1] - top2[:, 0]
    test_margin = margin[idx][test_idx]
    n_hard = max(32, int(0.25 * len(test_idx)))
    hard_local = np.argsort(test_margin)[:n_hard]
    hard_idx = test_idx[hard_local]

    train = Split(xs[train_idx], y[train_idx])
    val = Split(xs[val_idx], y[val_idx])
    test = Split(xs[test_idx], y[test_idx])
    drift = Split(xd[test_idx], y_drift[test_idx])
    hard = Split(xs[hard_idx], y[hard_idx])
    return Workload(
        name=f"synthetic-teacher-v1-seed{seed}",
        input_dim=input_dim,
        num_classes=num_classes,
        train=train,
        val=val,
        test=test,
        drift=drift,
        hard=hard,
        teacher_accuracy=float(1.0 - label_noise),
        meta={
            "generator": f"teacher_mlp_tanh_depth{teacher_depth}_{teacher_hidden}_balanced",
            "label_noise": label_noise,
            "feature_noise": feature_noise,
            "redundant_features": n_redundant,
            "noise_features": n_noise,
            "drift_strength": drift_strength,
            "standardized": True,
        },
        _scaler=(mean, std),
    )


def load_or_make(path: str | Path, seed: int = 7) -> Workload:
    p = Path(path)
    if p.exists():
        return Workload.load(p)
    wl = make_workload(seed=seed)
    wl.save(p)
    return wl
