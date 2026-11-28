"""进化趋势预测模型：LSTM + 注意力，与持续性/岭回归基线对比。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.model.genome import Genome
from selfevo.perception.profile import ProfileReport
from selfevo.prediction.features import (
    ACTION_DIM,
    STEP_DIM,
    WINDOW,
    action_vector,
    pad_history,
    state_from_profile,
    zero_action,
)
from selfevo.prediction.lstm import LSTMRegressor
from selfevo.prediction.trajectory import (
    generate_dataset,
    load_dataset,
    save_dataset,
)
from selfevo.utils import mae, r2_score, rmse


@dataclass
class PredictorMetrics:
    mae: float
    rmse: float
    r2: float
    persistence_mae: float
    ridge_mae: float
    improvement_over_persistence: float
    n: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EvolutionTrendModel:
    """序列到单值的回归器：输入最近 W 步“状态+动作”，预测下一步验证精度。"""

    def __init__(self, window: int = WINDOW, hidden: int = 24, seed: int = 0) -> None:
        self.window = window
        self.hidden = hidden
        self.seed = seed
        self.net: LSTMRegressor | None = None
        self.mean: np.ndarray | None = None
        self.std: np.ndarray | None = None
        self.meta: dict[str, Any] = {}
        self.metrics: dict[str, Any] = {}

    # ------------------------------------------------------------------ #
    def _normalize(self, X: np.ndarray) -> np.ndarray:
        assert self.mean is not None and self.std is not None
        return (X - self.mean[None, None, :]) / self.std[None, None, :]

    @staticmethod
    def _to_time_major(X: np.ndarray) -> np.ndarray:
        """(N, W, D) -> (W, N, D)。"""
        return np.transpose(X, (1, 0, 2))

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        epochs: int = 500,
        lr: float = 3e-3,
        l2: float = 1e-2,
        val_fraction: float = 0.2,
        groups: np.ndarray | None = None,
        seed: int | None = None,
    ) -> "EvolutionTrendModel":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        n = len(X)
        rng = np.random.default_rng(self.seed if seed is None else seed)
        if groups is not None and len(np.unique(groups)) > 1:
            uniq = np.unique(groups)
            rng.shuffle(uniq)
            n_val = max(1, int(round(val_fraction * len(uniq))))
            val_groups = set(uniq[:n_val].tolist())
            val_mask = np.array([int(g) in val_groups for g in groups])
        else:
            idx = rng.permutation(n)
            n_val = max(1, int(round(val_fraction * n)))
            val_mask = np.zeros(n, dtype=bool)
            val_mask[idx[:n_val]] = True
        train_mask = ~val_mask

        flat = X[train_mask].reshape(-1, X.shape[-1])
        self.mean = flat.mean(axis=0)
        self.std = flat.std(axis=0) + 1e-8
        Xn = self._normalize(X)
        y_delta = y - X[:, -1, 0]
        self.net = LSTMRegressor(
            X.shape[-1], self.hidden, seed=self.seed, output_bias=float(y_delta[train_mask].mean())
        )
        net = self.net
        Xtr, ytr = Xn[train_mask], y_delta[train_mask]
        Xva, yva = Xn[val_mask], y_delta[val_mask]
        best_loss = float("inf")
        best_params = {k: v.copy() for k, v in net.params.items()}
        m = {k: np.zeros_like(v) for k, v in net.params.items()}
        v = {k: np.zeros_like(v) for k, v in net.params.items()}
        b1, b2, eps = 0.9, 0.999, 1e-8
        patience = 0
        for t in range(1, epochs + 1):
            pred, cache = net.forward(self._to_time_major(Xtr))
            diff = pred - ytr
            grads = net.backward(cache, 2.0 * diff / len(ytr))
            total = np.sqrt(sum(float(np.sum(g * g)) for g in grads.values()))
            if total > 5.0:
                grads = {k: g * (5.0 / (total + 1e-12)) for k, g in grads.items()}
            for k in net.params:
                g = grads[k] + l2 * net.params[k]
                m[k] = b1 * m[k] + (1 - b1) * g
                v[k] = b2 * v[k] + (1 - b2) * g * g
                net.params[k] -= lr * (m[k] / (1 - b1**t)) / (np.sqrt(v[k] / (1 - b2**t)) + eps)
            if t % 20 == 0 or t == epochs:
                val_pred = net.predict(self._to_time_major(Xva))
                val_loss = float(np.mean((val_pred - yva) ** 2))
                if val_loss < best_loss - 1e-8:
                    best_loss = val_loss
                    best_params = {k: v.copy() for k, v in net.params.items()}
                    patience = 0
                else:
                    patience += 1
                    if patience >= 15:
                        break
        net.params = best_params
        return self

    # ------------------------------------------------------------------ #
    def predict_batch(self, X: np.ndarray) -> np.ndarray:
        assert self.net is not None
        X = np.asarray(X, dtype=np.float64)
        base = X[:, -1, 0]
        delta = self.net.predict(self._to_time_major(self._normalize(X)))
        delta = np.clip(delta, -0.15, 0.15)
        return np.clip(base + delta, 0.0, 1.0)

    def predict_next(
        self,
        history: list[np.ndarray],
        current_report: ProfileReport,
        candidate: Genome,
        *,
        input_dim: int,
        num_classes: int,
    ) -> float:
        """基于历史、当前状态与候选编辑，预测下一步验证精度。"""
        current_genome = Genome.from_dict(current_report.genome)
        state = state_from_profile(current_report)
        act = action_vector(current_genome, candidate, input_dim, num_classes)
        last = np.concatenate([state, act])
        seq = pad_history(list(history) + [last], self.window)
        pred = float(self.predict_batch(seq[None, :, :])[0])
        return float(np.clip(pred, 0.0, 1.0))

    def predict_delta(
        self,
        history: list[np.ndarray],
        current_report: ProfileReport,
        candidate: Genome,
        *,
        input_dim: int,
        num_classes: int,
    ) -> float:
        pred = self.predict_next(
            history,
            current_report,
            candidate,
            input_dim=input_dim,
            num_classes=num_classes,
        )
        base = float(current_report.history.get("best_val_acc") or current_report.accuracy)
        return pred - base

    # ------------------------------------------------------------------ #
    def evaluate(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        ridge_pred: np.ndarray | None = None,
    ) -> PredictorMetrics:
        pred = self.predict_batch(X)
        persistence = X[:, -1, 0]
        ridge_mae_value = mae(y, ridge_pred) if ridge_pred is not None else float("nan")
        return PredictorMetrics(
            mae=mae(y, pred),
            rmse=rmse(y, pred),
            r2=r2_score(y, pred),
            persistence_mae=mae(y, persistence),
            ridge_mae=ridge_mae_value,
            improvement_over_persistence=float(1.0 - mae(y, pred) / max(mae(y, persistence), 1e-9)),
            n=int(len(y)),
        )

    def save(self, path: str | Path, meta: dict[str, Any] | None = None) -> Path:
        assert self.net is not None and self.mean is not None and self.std is not None
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {f"net_{k}": v for k, v in self.net.params.items()}
        payload["feature_mean"] = self.mean
        payload["feature_std"] = self.std
        payload["__meta__"] = np.array(
            json.dumps(
                {
                    "window": self.window,
                    "hidden": self.hidden,
                    "seed": self.seed,
                    "meta": meta or {},
                    "metrics": self.metrics,
                },
                ensure_ascii=False,
            )
        )
        np.savez_compressed(p, **payload)
        return p

    @classmethod
    def load(cls, path: str | Path) -> "EvolutionTrendModel":
        with np.load(Path(path)) as d:
            meta = json.loads(str(d["__meta__"]))
            model = cls(meta["window"], meta["hidden"], meta.get("seed", 0))
            model.mean = d["feature_mean"].copy()
            model.std = d["feature_std"].copy()
            net = LSTMRegressor(STEP_DIM, model.hidden, seed=model.seed)
            net.params = {k[4:]: d[k].copy() for k in d.files if k.startswith("net_")}
            model.net = net
            model.meta = meta.get("meta", {})
            model.metrics = meta.get("metrics", {})
        return model


def _ridge_fit_predict(
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_test: np.ndarray,
    lam: float = 1e-2,
) -> np.ndarray:
    """把序列展平后的岭回归基线（闭式解），只在训练集上拟合。"""
    n_train = len(X_train)
    n_test = len(X_test)
    flat_train = X_train.reshape(n_train, -1)
    flat_test = X_test.reshape(n_test, -1)
    mu = flat_train.mean(axis=0)
    sd = flat_train.std(axis=0) + 1e-8
    Ztr = (flat_train - mu) / sd
    Zte = (flat_test - mu) / sd
    Ztr = np.concatenate([Ztr, np.ones((n_train, 1))], axis=1)
    Zte = np.concatenate([Zte, np.ones((n_test, 1))], axis=1)
    reg = lam * np.eye(Ztr.shape[1])
    reg[-1, -1] = 0.0
    w = np.linalg.solve(Ztr.T @ Ztr + reg, Ztr.T @ y_train)
    return Zte @ w


class EnsembleTrendModel:
    """多随机种子 LSTM 集成，降低单模型在小样本上的方差。"""

    def __init__(self, models: list[EvolutionTrendModel]) -> None:
        if not models:
            raise ValueError("集成至少需要一个模型")
        self.models = models
        self.window = models[0].window
        self.meta: dict[str, Any] = {}
        self.metrics: dict[str, Any] = {}

    def predict_batch(self, X: np.ndarray) -> np.ndarray:
        return np.mean([m.predict_batch(X) for m in self.models], axis=0)

    def predict_next(
        self,
        history: list[np.ndarray],
        current_report: ProfileReport,
        candidate: Genome,
        *,
        input_dim: int,
        num_classes: int,
    ) -> float:
        current_genome = Genome.from_dict(current_report.genome)
        state = state_from_profile(current_report)
        act = action_vector(current_genome, candidate, input_dim, num_classes)
        seq = pad_history(list(history) + [np.concatenate([state, act])], self.window)
        return float(np.clip(self.predict_batch(seq[None, :, :])[0], 0.0, 1.0))

    def predict_delta(
        self,
        history: list[np.ndarray],
        current_report: ProfileReport,
        candidate: Genome,
        *,
        input_dim: int,
        num_classes: int,
    ) -> float:
        pred = self.predict_next(
            history, current_report, candidate, input_dim=input_dim, num_classes=num_classes
        )
        base = float(current_report.history.get("best_val_acc") or current_report.accuracy)
        return pred - base

    def evaluate(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        ridge_pred: np.ndarray | None = None,
    ) -> PredictorMetrics:
        pred = self.predict_batch(X)
        persistence = X[:, -1, 0]
        ridge_mae_value = mae(y, ridge_pred) if ridge_pred is not None else float("nan")
        return PredictorMetrics(
            mae=mae(y, pred),
            rmse=rmse(y, pred),
            r2=r2_score(y, pred),
            persistence_mae=mae(y, persistence),
            ridge_mae=ridge_mae_value,
            improvement_over_persistence=float(1.0 - mae(y, pred) / max(mae(y, persistence), 1e-9)),
            n=int(len(y)),
        )

    def save(self, path: str | Path, meta: dict[str, Any] | None = None) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        for i, model in enumerate(self.models):
            model.save(p.parent / f"{p.stem}_{i}.npz")
        payload = {
            "n_models": len(self.models),
            "window": self.window,
            "meta": meta or {},
            "metrics": self.metrics,
        }
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    @classmethod
    def load(cls, path: str | Path) -> "EnsembleTrendModel":
        p = Path(path)
        meta = json.loads(p.read_text(encoding="utf-8"))
        models = [EvolutionTrendModel.load(p.parent / f"{p.stem}_{i}.npz") for i in range(meta["n_models"])]
        ensemble = cls(models)
        ensemble.meta = meta.get("meta", {})
        ensemble.metrics = meta.get("metrics", {})
        return ensemble


def train_trend_model(
    workload,
    out_dir: str | Path,
    *,
    dataset_path: str | Path | None = None,
    n_trajectories: int = 64,
    steps: int = 6,
    seed: int = 0,
    epochs: int = 500,
    n_models: int = 3,
    verbose: bool = False,
) -> dict[str, Any]:
    """采集（或加载）轨迹数据、训练集成趋势模型、在留出轨迹上评估并保存。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    data_path = Path(dataset_path) if dataset_path else out / "trajectories.npz"
    if data_path.exists():
        data = load_dataset(data_path)
    else:
        data = generate_dataset(
            workload,
            n_trajectories=n_trajectories,
            steps=steps,
            seed=seed,
            verbose=verbose,
        )
        save_dataset(data_path, data)
    X, y, groups = data["X"], data["y"], data["groups"]
    rng = np.random.default_rng(seed + 7)
    uniq = np.unique(groups)
    rng.shuffle(uniq)
    n_val = max(1, int(round(0.2 * len(uniq))))
    val_groups = set(uniq[:n_val].tolist())
    val_mask = np.array([int(g) in val_groups for g in groups])
    train_mask = ~val_mask

    models: list[EvolutionTrendModel] = []
    for i in range(n_models):
        m = EvolutionTrendModel(seed=seed + i)
        m.fit(
            X[train_mask],
            y[train_mask],
            epochs=epochs,
            groups=groups[train_mask],
            seed=seed + i,
        )
        models.append(m)
    model = EnsembleTrendModel(models)
    ridge_pred = _ridge_fit_predict(X[train_mask], y[train_mask], X[val_mask])
    test_metrics = model.evaluate(X[val_mask], y[val_mask], ridge_pred=ridge_pred)
    train_metrics = model.evaluate(X[train_mask], y[train_mask])
    model.metrics = {"test": test_metrics.to_dict(), "train": train_metrics.to_dict()}
    model.save(out / "trend_model.json", meta={"dataset": data["meta"], "n_models": n_models})
    from selfevo.prediction.explain import pca

    pca_result = pca(X[train_mask].reshape(-1, X.shape[-1]), n_components=5)
    (out / "pca.json").write_text(
        json.dumps(pca_result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "trend_metrics.json").write_text(
        json.dumps(
            {
                "test": test_metrics.to_dict(),
                "train": train_metrics.to_dict(),
                "dataset": data["meta"],
                "n_samples": int(len(y)),
                "n_train": int(train_mask.sum()),
                "n_test": int(val_mask.sum()),
                "n_models": n_models,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "model": model,
        "test_metrics": test_metrics,
        "train_metrics": train_metrics,
        "data": data,
        "pca": pca_result,
    }
