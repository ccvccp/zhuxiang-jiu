"""研究实验：混合预判、门禁阈值敏感性与多样性选择。

实验输出统一为 `ExperimentResult`，包含指标、表格、图表与耗时，供后续
分析与论文写作直接消费。所有实验都使用固定种子，可重复运行。
"""

from __future__ import annotations

import importlib.util
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.acceptance.stats import paired_stats
from selfevo.prediction.trajectory import load_dataset
from selfevo.prediction.trend import EnsembleTrendModel
from selfevo.research.models import CodeArtifact, ExperimentResult, MethodSpec
from selfevo.utils import mae, r2_score, rmse
from selfevo.viz.svg import Series, grouped_bar_chart


@dataclass
class ExperimentContext:
    project_root: Path
    out_dir: Path
    quick: bool = False
    figures_dir: Path | None = None

    def __post_init__(self) -> None:
        if self.figures_dir is None:
            self.figures_dir = Path(self.out_dir).parent / "figures"
        self.figures_dir = Path(self.figures_dir)
        self.figures_dir.mkdir(parents=True, exist_ok=True)

    @property
    def trajectory_path(self) -> Path:
        return self.project_root / "artifacts" / "prediction" / "trajectories.npz"

    @property
    def trend_model_path(self) -> Path:
        return self.project_root / "artifacts" / "prediction" / "trend_model.json"

    @property
    def secondary_trajectory_path(self) -> Path:
        return self.project_root / "artifacts" / "prediction_task2" / "trajectories.npz"

    @property
    def secondary_trend_model_path(self) -> Path:
        return self.project_root / "artifacts" / "prediction_task2" / "trend_model.json"


def run_experiment(
    method: MethodSpec, code: CodeArtifact, context: ExperimentContext
) -> ExperimentResult:
    t0 = time.perf_counter()
    try:
        if method.experiment == "predictor_benchmark":
            result = _predictor_benchmark(method, code, context)
        elif method.experiment == "ensemble_strategy_benchmark":
            result = _ensemble_strategy_benchmark(method, code, context)
        elif method.experiment == "ensemble_robustness":
            result = _ensemble_robustness(method, code, context)
        elif method.experiment == "external_replication":
            result = _external_replication(method, code, context)
        elif method.experiment == "gate_sensitivity":
            result = _gate_sensitivity(method, code, context)
        elif method.experiment == "selector_benchmark":
            result = _selector_benchmark(method, code, context)
        else:
            raise ValueError(f"未知实验: {method.experiment}")
        result.seconds = time.perf_counter() - t0
        return result
    except Exception as exc:  # noqa: BLE001
        return ExperimentResult(
            experiment=method.experiment,
            hypothesis_id=method.hypothesis_id,
            success=False,
            metrics={},
            seconds=time.perf_counter() - t0,
            error=f"{exc.__class__.__name__}: {exc}",
        )


# --------------------------------------------------------------------------- #
# 实验 1：混合预判
# --------------------------------------------------------------------------- #
def _load_module(artifact: CodeArtifact):
    spec = importlib.util.spec_from_file_location(artifact.module_name, artifact.path)
    if spec is None or spec.loader is None:
        raise ImportError("无法加载生成模块")
    module = importlib.util.module_from_spec(spec)
    sys.modules[artifact.module_name] = module
    spec.loader.exec_module(module)
    return module


def _ridge_fit(X: np.ndarray, y: np.ndarray, lam: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    flat = np.asarray(X, dtype=np.float64).reshape(len(X), -1)
    target = np.asarray(y, dtype=np.float64)
    mean = flat.mean(axis=0)
    std = flat.std(axis=0) + 1e-8
    Z = (flat - mean) / std
    Z = np.concatenate([Z, np.ones((len(Z), 1))], axis=1)
    reg = lam * np.eye(Z.shape[1])
    reg[-1, -1] = 0.0
    coef = np.linalg.solve(Z.T @ Z + reg, Z.T @ target)
    return mean, std, coef


def _ridge_predict(params: tuple[np.ndarray, np.ndarray, np.ndarray], X: np.ndarray) -> np.ndarray:
    mean, std, coef = params
    flat = np.asarray(X, dtype=np.float64).reshape(len(X), -1)
    Z = (flat - mean) / std
    Z = np.concatenate([Z, np.ones((len(Z), 1))], axis=1)
    return Z @ coef


def _split_by_group(X: np.ndarray, y: np.ndarray, groups: np.ndarray, seed: int, val_fraction: float = 0.2):
    uniq = np.unique(groups)
    rng = np.random.default_rng(seed)
    rng.shuffle(uniq)
    n_val = max(1, int(round(val_fraction * len(uniq))))
    val_groups = set(uniq[:n_val].tolist())
    val_mask = np.array([int(g) in val_groups for g in groups])
    return X[~val_mask], y[~val_mask], X[val_mask], y[val_mask], groups[~val_mask]


def _predictor_benchmark(method: MethodSpec, code: CodeArtifact, context: ExperimentContext) -> ExperimentResult:
    if not context.trajectory_path.exists() or not context.trend_model_path.exists():
        raise FileNotFoundError("缺少轨迹或趋势模型；请先运行 train-predictor")
    data = load_dataset(context.trajectory_path)
    X, y, groups = data["X"], data["y"], data["groups"]
    X_train, y_train, X_test, y_test, groups_train = _split_by_group(X, y, groups, seed=7)

    model = EnsembleTrendModel.load(context.trend_model_path)
    lstm = model.predict_batch(X_test)
    persistence = X_test[:, -1, 0]
    ridge_params = _ridge_fit(X_train, y_train, 0.01)
    ridge = _ridge_predict(ridge_params, X_test)

    # 生成模块：混合预判
    module = _load_module(code)
    hybrid_cls = getattr(module, "HybridPredictor")
    # 内层验证选权重
    Xi_tr, yi_tr, Xi_va, yi_va, _ = _split_by_group(X_train, y_train, groups_train, seed=17, val_fraction=0.2)
    hybrid = hybrid_cls(model, ridge_lambda=0.01, weight=0.5).fit(Xi_tr, yi_tr)
    grid = [0.0, 0.25, 0.5, 0.75, 1.0]
    scores = []
    for weight in grid:
        hybrid.set_weight(weight)
        scores.append(mae(yi_va, hybrid.predict(Xi_va)))
    best_weight = float(grid[int(np.argmin(scores))])
    hybrid.fit(X_train, y_train).set_weight(best_weight)
    hybrid_pred = hybrid.predict(X_test)

    rows = []
    metric_values: dict[str, Any] = {}
    for name, pred in [("persistence", persistence), ("ridge", ridge), ("lstm", lstm), ("hybrid", hybrid_pred)]:
        values = {"mae": mae(y_test, pred), "rmse": rmse(y_test, pred), "r2": r2_score(y_test, pred)}
        metric_values[name] = values
        rows.append([name, f"{values['mae']:.4f}", f"{values['rmse']:.4f}", f"{values['r2']:.3f}"])

    err_lstm = np.abs(lstm - y_test)
    err_hybrid = np.abs(hybrid_pred - y_test)
    diff = err_lstm - err_hybrid
    stats = paired_stats(diff, seed=7)
    improvement = 1.0 - metric_values["hybrid"]["mae"] / max(metric_values["lstm"]["mae"], 1e-12)
    best_single_mae = min(metric_values[k]["mae"] for k in ("persistence", "ridge", "lstm"))

    chart = grouped_bar_chart(
        ["持续性", "岭回归", "LSTM", "混合"],
        [Series("MAE", [metric_values[k]["mae"] for k in ("persistence", "ridge", "lstm", "hybrid")])],
        title="预判模型留出 MAE（越低越好）",
        y_suffix="",
    )
    chart_path = context.out_dir / "predictor_mae.svg"
    chart_path.write_text(chart, encoding="utf-8")
    (context.out_dir / "predictor_benchmark.json").write_text(
        __import__("json").dumps(
            {
                "metrics": metric_values,
                "best_weight": best_weight,
                "improvement": improvement,
                "paired": stats.to_dict(),
                "n_test": int(len(y_test)),
                "grid_scores": dict(zip([str(g) for g in grid], [round(s, 6) for s in scores])),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    success = bool(
        metric_values["hybrid"]["mae"] < metric_values["lstm"]["mae"] and stats.ci_low_one_sided > 0.0
    )
    return ExperimentResult(
        experiment=method.experiment,
        hypothesis_id=method.hypothesis_id,
        success=success,
        metrics={
            "test_mae_lstm": metric_values["lstm"]["mae"],
            "test_mae_hybrid": metric_values["hybrid"]["mae"],
            "best_single_mae": best_single_mae,
            "beats_best_single": bool(metric_values["hybrid"]["mae"] < best_single_mae),
            "relative_improvement": improvement,
            "best_weight": best_weight,
            "ci_low": stats.ci_low_one_sided,
            "ci_high": stats.ci_high_one_sided,
            "n_test": int(len(y_test)),
        },
        tables=[
            {
                "caption": "表 1：留出轨迹上的预测误差",
                "headers": ["模型", "MAE", "RMSE", "R²"],
                "rows": rows,
            }
        ],
        artifacts=[str(chart_path), str(context.out_dir / "predictor_benchmark.json")],
        notes=[f"内层验证选择权重 {best_weight}；测试样本 {len(y_test)} 条"],
    )


# --------------------------------------------------------------------------- #
# 实验 1b：固定权重 vs 验证集选权
# --------------------------------------------------------------------------- #
def _ensemble_strategy_benchmark(
    method: MethodSpec, code: CodeArtifact, context: ExperimentContext
) -> ExperimentResult:
    if not context.trajectory_path.exists() or not context.trend_model_path.exists():
        raise FileNotFoundError("缺少轨迹或趋势模型；请先运行 train-predictor")
    data = load_dataset(context.trajectory_path)
    X, y, groups = data["X"], data["y"], data["groups"]
    X_train, y_train, X_test, y_test, groups_train = _split_by_group(X, y, groups, seed=7)
    model = EnsembleTrendModel.load(context.trend_model_path)
    lstm = model.predict_batch(X_test)
    ridge = _ridge_predict(_ridge_fit(X_train, y_train, 0.01), X_test)

    module = _load_module(code)
    hybrid_cls = getattr(module, "HybridPredictor")

    # 验证集选权
    Xi_tr, yi_tr, Xi_va, yi_va, _ = _split_by_group(
        X_train, y_train, groups_train, seed=17, val_fraction=0.2
    )
    selector = hybrid_cls(model, ridge_lambda=0.01, weight=0.5).fit(Xi_tr, yi_tr)
    grid = [0.0, 0.25, 0.5, 0.75, 1.0]
    scores = []
    for weight in grid:
        selector.set_weight(weight)
        scores.append(mae(yi_va, selector.predict(Xi_va)))
    best_weight = float(grid[int(np.argmin(scores))])
    selected_pred = selector.fit(X_train, y_train).set_weight(best_weight).predict(X_test)

    # 固定权重（预注册 0.1；同时报告 0.5）
    fixed_pred = hybrid_cls(model, ridge_lambda=0.01, weight=0.1).fit(X_train, y_train).predict(X_test)
    half_pred = hybrid_cls(model, ridge_lambda=0.01, weight=0.5).fit(X_train, y_train).predict(X_test)

    rows = []
    values = {}
    for name, pred in [
        ("ridge", ridge),
        ("lstm", lstm),
        (f"validation_selected({best_weight})", selected_pred),
        ("fixed_0.1", fixed_pred),
        ("fixed_0.5", half_pred),
    ]:
        values[name] = {"mae": mae(y_test, pred), "rmse": rmse(y_test, pred), "r2": r2_score(y_test, pred)}
        rows.append([name, f"{values[name]['mae']:.4f}", f"{values[name]['rmse']:.4f}", f"{values[name]['r2']:.3f}"])

    selected_mae = values[f"validation_selected({best_weight})"]["mae"]
    fixed_mae = values["fixed_0.1"]["mae"]
    ridge_mae = values["ridge"]["mae"]
    diff = np.abs(selected_pred - y_test) - np.abs(fixed_pred - y_test)
    stats = paired_stats(diff, seed=7)
    success = bool(fixed_mae <= selected_mae and fixed_mae <= ridge_mae * 1.01)

    chart = grouped_bar_chart(
        ["岭回归", "验证选权", "固定 0.1", "固定 0.5"],
        [
            Series(
                "MAE",
                [ridge_mae, selected_mae, fixed_mae, values["fixed_0.5"]["mae"]],
            )
        ],
        title="集成策略留出 MAE",
    )
    chart_path = context.out_dir / "ensemble_strategy.svg"
    chart_path.write_text(chart, encoding="utf-8")
    import json

    (context.out_dir / "ensemble_strategy.json").write_text(
        json.dumps(
            {
                "metrics": values,
                "best_weight": best_weight,
                "fixed_weight": 0.1,
                "paired": stats.to_dict(),
                "n_test": int(len(y_test)),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    return ExperimentResult(
        experiment=method.experiment,
        hypothesis_id=method.hypothesis_id,
        success=success,
        metrics={
            "fixed_mae": fixed_mae,
            "selected_mae": selected_mae,
            "ridge_mae": ridge_mae,
            "relative_to_ridge": fixed_mae / max(ridge_mae, 1e-12) - 1.0,
            "ci_low": stats.ci_low_one_sided,
            "best_weight": best_weight,
            "n_test": int(len(y_test)),
        },
        tables=[
            {
                "caption": "表 4：固定权重与验证集选权的对比",
                "headers": ["策略", "MAE", "RMSE", "R²"],
                "rows": rows,
            }
        ],
        artifacts=[str(chart_path), str(context.out_dir / "ensemble_strategy.json")],
        notes=[f"验证集选权 {best_weight}；固定权重 0.1；测试样本 {len(y_test)} 条"],
    )


# --------------------------------------------------------------------------- #
# 实验 1c：多划分稳健性
# --------------------------------------------------------------------------- #
def _ensemble_robustness(
    method: MethodSpec, code: CodeArtifact, context: ExperimentContext
) -> ExperimentResult:
    if not context.trajectory_path.exists() or not context.trend_model_path.exists():
        raise FileNotFoundError("缺少轨迹或趋势模型；请先运行 train-predictor")
    data = load_dataset(context.trajectory_path)
    X, y, groups = data["X"], data["y"], data["groups"]
    model = EnsembleTrendModel.load(context.trend_model_path)
    module = _load_module(code)
    hybrid_cls = getattr(module, "HybridPredictor")
    n_seeds = 5 if context.quick else 10

    rows = []
    per_seed = []
    for seed in range(1, n_seeds + 1):
        X_train, y_train, X_test, y_test, groups_train = _split_by_group(X, y, groups, seed=seed)
        ridge = _ridge_predict(_ridge_fit(X_train, y_train, 0.01), X_test)
        lstm = model.predict_batch(X_test)
        fixed = hybrid_cls(model, ridge_lambda=0.01, weight=0.1).fit(X_train, y_train).predict(X_test)

        Xi_tr, yi_tr, Xi_va, yi_va, _ = _split_by_group(
            X_train, y_train, groups_train, seed=seed + 100, val_fraction=0.2
        )
        selector = hybrid_cls(model, ridge_lambda=0.01, weight=0.5).fit(Xi_tr, yi_tr)
        grid = [0.0, 0.25, 0.5, 0.75, 1.0]
        scores = []
        for weight in grid:
            selector.set_weight(weight)
            scores.append(mae(yi_va, selector.predict(Xi_va)))
        best_weight = float(grid[int(np.argmin(scores))])
        selected = selector.fit(X_train, y_train).set_weight(best_weight).predict(X_test)

        per_seed.append(
            {
                "seed": seed,
                "ridge": mae(y_test, ridge),
                "lstm": mae(y_test, lstm),
                "fixed": mae(y_test, fixed),
                "selected": mae(y_test, selected),
                "best_weight": best_weight,
            }
        )

    arr_ridge = np.array([r["ridge"] for r in per_seed])
    arr_lstm = np.array([r["lstm"] for r in per_seed])
    arr_fixed = np.array([r["fixed"] for r in per_seed])
    arr_selected = np.array([r["selected"] for r in per_seed])

    stats_ridge = paired_stats(arr_ridge - arr_fixed, seed=7)
    stats_selected = paired_stats(arr_selected - arr_fixed, seed=7)
    fixed_mean = float(arr_fixed.mean())
    ridge_mean = float(arr_ridge.mean())
    selected_mean = float(arr_selected.mean())
    success = bool(fixed_mean < ridge_mean and fixed_mean <= selected_mean)

    rows.append(
        [
            "ridge",
            f"{ridge_mean:.4f}",
            f"{arr_ridge.std(ddof=1):.4f}",
        ]
    )
    rows.append(["lstm", f"{arr_lstm.mean():.4f}", f"{arr_lstm.std(ddof=1):.4f}"])
    rows.append(["fixed_0.1", f"{fixed_mean:.4f}", f"{arr_fixed.std(ddof=1):.4f}"])
    rows.append(["validation_selected", f"{selected_mean:.4f}", f"{arr_selected.std(ddof=1):.4f}"])

    chart = grouped_bar_chart(
        ["岭回归", "LSTM", "固定 0.1", "验证选权"],
        [Series("平均 MAE", [ridge_mean, float(arr_lstm.mean()), fixed_mean, selected_mean])],
        title=f"{n_seeds} 次轨迹划分的平均 MAE",
    )
    chart_path = context.out_dir / "ensemble_robustness.svg"
    chart_path.write_text(chart, encoding="utf-8")
    from selfevo.research.figures import bar_chart

    png_path = bar_chart(
        context.figures_dir / "h5_robustness.png",
        ["岭回归", "LSTM", "固定 0.1", "验证选权"],
        [{"name": "平均 MAE", "values": [ridge_mean, float(arr_lstm.mean()), fixed_mean, selected_mean]}],
        title=f"{n_seeds} 次轨迹划分：平均 MAE 与标准差",
        y_label="MAE（越低越好）",
        errors=[
            [
                float(arr_ridge.std(ddof=1)),
                float(arr_lstm.std(ddof=1)),
                float(arr_fixed.std(ddof=1)),
                float(arr_selected.std(ddof=1)),
            ]
        ],
    )
    import json

    (context.out_dir / "ensemble_robustness.json").write_text(
        json.dumps(
            {
                "per_seed": per_seed,
                "means": {
                    "ridge": ridge_mean,
                    "lstm": float(arr_lstm.mean()),
                    "fixed": fixed_mean,
                    "selected": selected_mean,
                },
                "std": {
                    "ridge": float(arr_ridge.std(ddof=1)),
                    "lstm": float(arr_lstm.std(ddof=1)),
                    "fixed": float(arr_fixed.std(ddof=1)),
                    "selected": float(arr_selected.std(ddof=1)),
                },
                "vs_ridge": stats_ridge.to_dict(),
                "vs_selected": stats_selected.to_dict(),
                "n_seeds": n_seeds,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    return ExperimentResult(
        experiment=method.experiment,
        hypothesis_id=method.hypothesis_id,
        success=success,
        metrics={
            "fixed_mean": fixed_mean,
            "ridge_mean": ridge_mean,
            "selected_mean": selected_mean,
            "fixed_std": float(arr_fixed.std(ddof=1)),
            "selected_std": float(arr_selected.std(ddof=1)),
            "ci_low_vs_ridge": stats_ridge.ci_low_one_sided,
            "ci_low_vs_selected": stats_selected.ci_low_one_sided,
            "better_than_ridge": bool(fixed_mean < ridge_mean),
            "better_than_selected": bool(fixed_mean <= selected_mean),
            "n_seeds": n_seeds,
        },
        tables=[
            {
                "caption": f"表 5：{n_seeds} 次轨迹划分的集成策略稳健性",
                "headers": ["策略", "平均 MAE", "标准差"],
                "rows": rows,
            }
        ],
        figures=[
            {
                "caption": f"图 1：{n_seeds} 次轨迹划分的平均 MAE（误差线为标准差）",
                "path": "figures/h5_robustness.png",
            }
        ],
        artifacts=[str(chart_path), str(png_path), str(context.out_dir / "ensemble_robustness.json")],
        notes=[f"{n_seeds} 次按轨迹分组划分；固定权重 0.1；配对检验以划分为单位"],
    )


# --------------------------------------------------------------------------- #
# 实验 1d：第二任务族外部复现
# --------------------------------------------------------------------------- #
def _external_replication(
    method: MethodSpec, code: CodeArtifact, context: ExperimentContext
) -> ExperimentResult:
    traj_path = context.secondary_trajectory_path
    model_path = context.secondary_trend_model_path
    if not traj_path.exists() or not model_path.exists():
        raise FileNotFoundError("缺少第二任务产物 artifacts/prediction_task2")
    data = load_dataset(traj_path)
    X, y, groups = data["X"], data["y"], data["groups"]
    model = EnsembleTrendModel.load(model_path)
    module = _load_module(code)
    hybrid_cls = getattr(module, "HybridPredictor")
    n_seeds = 5 if context.quick else 10

    per_seed = []
    for seed in range(1, n_seeds + 1):
        X_train, y_train, X_test, y_test, groups_train = _split_by_group(X, y, groups, seed=seed)
        ridge = _ridge_predict(_ridge_fit(X_train, y_train, 0.01), X_test)
        lstm = model.predict_batch(X_test)
        fixed = hybrid_cls(model, ridge_lambda=0.01, weight=0.1).fit(X_train, y_train).predict(X_test)
        Xi_tr, yi_tr, Xi_va, yi_va, _ = _split_by_group(
            X_train, y_train, groups_train, seed=seed + 100, val_fraction=0.2
        )
        selector = hybrid_cls(model, ridge_lambda=0.01, weight=0.5).fit(Xi_tr, yi_tr)
        grid = [0.0, 0.25, 0.5, 0.75, 1.0]
        scores = []
        for weight in grid:
            selector.set_weight(weight)
            scores.append(mae(yi_va, selector.predict(Xi_va)))
        best_weight = float(grid[int(np.argmin(scores))])
        selected = selector.fit(X_train, y_train).set_weight(best_weight).predict(X_test)
        per_seed.append(
            {
                "seed": seed,
                "ridge": mae(y_test, ridge),
                "lstm": mae(y_test, lstm),
                "fixed": mae(y_test, fixed),
                "selected": mae(y_test, selected),
                "best_weight": best_weight,
            }
        )

    arr_ridge = np.array([r["ridge"] for r in per_seed])
    arr_lstm = np.array([r["lstm"] for r in per_seed])
    arr_fixed = np.array([r["fixed"] for r in per_seed])
    arr_selected = np.array([r["selected"] for r in per_seed])
    stats_ridge = paired_stats(arr_ridge - arr_fixed, seed=7)
    stats_selected = paired_stats(arr_selected - arr_fixed, seed=7)
    fixed_mean = float(arr_fixed.mean())
    ridge_mean = float(arr_ridge.mean())
    selected_mean = float(arr_selected.mean())
    success = bool(fixed_mean < ridge_mean and fixed_mean <= selected_mean)

    rows = [
        ["ridge", f"{ridge_mean:.4f}", f"{arr_ridge.std(ddof=1):.4f}"],
        ["lstm", f"{float(arr_lstm.mean()):.4f}", f"{arr_lstm.std(ddof=1):.4f}"],
        ["fixed_0.1", f"{fixed_mean:.4f}", f"{arr_fixed.std(ddof=1):.4f}"],
        ["validation_selected", f"{selected_mean:.4f}", f"{arr_selected.std(ddof=1):.4f}"],
    ]

    from selfevo.research.figures import bar_chart

    png_path = bar_chart(
        context.figures_dir / "h6_external.png",
        ["岭回归", "LSTM", "固定 0.1", "验证选权"],
        [{"name": "平均 MAE", "values": [ridge_mean, float(arr_lstm.mean()), fixed_mean, selected_mean]}],
        title="第二任务族：10 次轨迹划分的平均 MAE",
        y_label="MAE（越低越好）",
        errors=[
            [
                float(arr_ridge.std(ddof=1)),
                float(arr_lstm.std(ddof=1)),
                float(arr_fixed.std(ddof=1)),
                float(arr_selected.std(ddof=1)),
            ]
        ],
    )
    import json

    (context.out_dir / "external_replication.json").write_text(
        json.dumps(
            {
                "dataset": "task2",
                "per_seed": per_seed,
                "means": {
                    "ridge": ridge_mean,
                    "lstm": float(arr_lstm.mean()),
                    "fixed": fixed_mean,
                    "selected": selected_mean,
                },
                "vs_ridge": stats_ridge.to_dict(),
                "vs_selected": stats_selected.to_dict(),
                "n_seeds": n_seeds,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    return ExperimentResult(
        experiment=method.experiment,
        hypothesis_id=method.hypothesis_id,
        success=success,
        metrics={
            "dataset": "task2",
            "fixed_mean": fixed_mean,
            "ridge_mean": ridge_mean,
            "selected_mean": selected_mean,
            "fixed_std": float(arr_fixed.std(ddof=1)),
            "selected_std": float(arr_selected.std(ddof=1)),
            "ci_low_vs_ridge": stats_ridge.ci_low_one_sided,
            "ci_low_vs_selected": stats_selected.ci_low_one_sided,
            "n_seeds": n_seeds,
        },
        tables=[
            {
                "caption": "表 6：第二任务族（4 类、28 维）的集成策略稳健性",
                "headers": ["策略", "平均 MAE", "标准差"],
                "rows": rows,
            }
        ],
        figures=[
            {
                "caption": "图 2：第二任务族的平均 MAE（误差线为标准差）",
                "path": "figures/h6_external.png",
            }
        ],
        artifacts=[str(png_path), str(context.out_dir / "external_replication.json")],
        notes=["task2: 4 类、28 维、教师深度 2、48 条轨迹 × 6 步；10 次按轨迹分组划分"],
    )


# --------------------------------------------------------------------------- #
# 实验 2：门禁阈值敏感性
# --------------------------------------------------------------------------- #
def _gate_sensitivity(method: MethodSpec, code: CodeArtifact, context: ExperimentContext) -> ExperimentResult:
    module = _load_module(code)
    decide = getattr(module, "decide")
    n_changes = int(method.params.get("N_CHANGES", 1200))
    if context.quick:
        n_changes = min(n_changes, 250)
    rng = np.random.default_rng(2026)
    n_runs = 5
    null_prob = 0.6

    policies = [
        {"id": "uniform_3", "decode": 3.0, "pass": 0.01, "label": "统一 3%/1pp"},
        {"id": "doc_8_15", "decode": 8.0, "pass": 0.015, "label": "表 6：8%/1.5pp"},
    ]
    regimes = [
        {"id": "low_noise", "decode_sigma": 0.8, "pass_sigma": 0.012, "label": "低噪声"},
        {"id": "high_noise", "decode_sigma": 3.0, "pass_sigma": 0.012, "label": "高噪声"},
    ]
    metrics = [
        {"id": "decode_pct", "direction": "higher_is_better", "scale": 100.0, "floor_key": "decode"},
        {"id": "pass_at_1", "direction": "higher_is_better", "scale": 1.0, "floor_key": "pass"},
    ]

    # 公共随机数：同一批 change 在策略间配对
    is_null = rng.random(n_changes) < null_prob
    decode_effect = np.where(is_null, 0.0, rng.uniform(2.0, 12.0, size=n_changes))
    pass_effect = np.where(is_null, 0.0, rng.uniform(0.005, 0.03, size=n_changes))
    base_acc = np.clip(rng.normal(0.85, 0.01, size=n_changes), 0.7, 0.95)

    rows = []
    summary: dict[str, Any] = {}
    for regime in regimes:
        decode_noise = rng.normal(0, regime["decode_sigma"], size=(n_changes, n_runs))
        pass_noise = rng.normal(0, regime["pass_sigma"], size=(n_changes, n_runs))
        for metric in metrics:
            if metric["id"] == "decode_pct":
                effects = decode_effect
                baseline = np.zeros_like(decode_noise)
                candidate = effects[:, None] + decode_noise
            else:
                effects = pass_effect
                baseline = np.repeat(base_acc[:, None], n_runs, axis=1)
                candidate = baseline + effects[:, None] + pass_noise
            for policy in policies:
                threshold = policy[metric["floor_key"]]
                accepted = np.zeros(n_changes, dtype=bool)
                for i in range(n_changes):
                    out = decide(
                        baseline[i],
                        candidate[i],
                        threshold,
                        direction=metric["direction"],
                        n_boot=80,
                    )
                    accepted[i] = bool(out["passed"])
                null = is_null
                true = ~is_null
                false_accept = float(accepted[null].mean()) if null.any() else 0.0
                true_accept = float(accepted[true].mean()) if true.any() else 0.0
                accepted_total = int(accepted.sum())
                precision = float((accepted & true).sum() / accepted_total) if accepted_total else 0.0
                mean_effect = float(effects[accepted & true].mean()) if (accepted & true).any() else 0.0
                key = f"{regime['id']}/{metric['id']}/{policy['id']}"
                summary[key] = {
                    "false_accept_rate": false_accept,
                    "true_accept_rate": true_accept,
                    "precision": precision,
                    "mean_accepted_effect": mean_effect,
                }
                rows.append(
                    [
                        regime["label"],
                        metric["id"],
                        policy["label"],
                        f"{false_accept:.4f}",
                        f"{true_accept:.4f}",
                        f"{precision:.3f}",
                        f"{mean_effect:.4f}",
                    ]
                )

    # 关键对比：doc 相对 uniform 的误接收下降与真接收损失
    comparisons = {}
    for regime in regimes:
        for metric in metrics:
            base = summary[f"{regime['id']}/{metric['id']}/uniform_3"]
            doc = summary[f"{regime['id']}/{metric['id']}/doc_8_15"]
            fa_reduction = 1.0 - doc["false_accept_rate"] / max(base["false_accept_rate"], 1e-9)
            ta_loss = base["true_accept_rate"] - doc["true_accept_rate"]
            comparisons[f"{regime['id']}/{metric['id']}"] = {
                "false_accept_reduction": fa_reduction,
                "true_accept_loss": ta_loss,
            }

    # 图：高噪声下两种策略的误接收/真接收
    high = "high_noise"
    chart = grouped_bar_chart(
        ["decode 误接收", "decode 真接收", "pass@1 误接收", "pass@1 真接收"],
        [
            Series(
                "统一 3%/1pp",
                [
                    summary[f"{high}/decode_pct/uniform_3"]["false_accept_rate"],
                    summary[f"{high}/decode_pct/uniform_3"]["true_accept_rate"],
                    summary[f"{high}/pass_at_1/uniform_3"]["false_accept_rate"],
                    summary[f"{high}/pass_at_1/uniform_3"]["true_accept_rate"],
                ],
            ),
            Series(
                "表 6：8%/1.5pp",
                [
                    summary[f"{high}/decode_pct/doc_8_15"]["false_accept_rate"],
                    summary[f"{high}/decode_pct/doc_8_15"]["true_accept_rate"],
                    summary[f"{high}/pass_at_1/doc_8_15"]["false_accept_rate"],
                    summary[f"{high}/pass_at_1/doc_8_15"]["true_accept_rate"],
                ],
            ),
        ],
        title="高噪声场景：阈值提高的误接收/真接收权衡",
    )
    chart_path = context.out_dir / "gate_sensitivity.svg"
    chart_path.write_text(chart, encoding="utf-8")
    import json

    (context.out_dir / "gate_sensitivity.json").write_text(
        json.dumps(
            {"summary": summary, "comparisons": comparisons, "n_changes": n_changes, "n_runs": n_runs},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    pass_cmp = comparisons[f"{high}/pass_at_1"]
    decode_cmp = comparisons[f"{high}/decode_pct"]
    success = bool(
        pass_cmp["false_accept_reduction"] >= 0.3
        and pass_cmp["true_accept_loss"] <= 0.15
        and decode_cmp["false_accept_reduction"] >= 0.3
        and decode_cmp["true_accept_loss"] <= 0.15
    )
    return ExperimentResult(
        experiment=method.experiment,
        hypothesis_id=method.hypothesis_id,
        success=success,
        metrics={
            "pass_false_accept_reduction": pass_cmp["false_accept_reduction"],
            "pass_true_accept_loss": pass_cmp["true_accept_loss"],
            "decode_false_accept_reduction": decode_cmp["false_accept_reduction"],
            "decode_true_accept_loss": decode_cmp["true_accept_loss"],
            "n_changes": n_changes,
            "n_runs": n_runs,
        },
        tables=[
            {
                "caption": "表 2：不同阈值策略的误接收与真接收",
                "headers": ["噪声", "指标", "策略", "误接收率", "真接收率", "精确率", "接收效应均值"],
                "rows": rows,
            }
        ],
        artifacts=[str(chart_path), str(context.out_dir / "gate_sensitivity.json")],
        notes=["零效应占比 60%；真效应：decode U(2,12)%，pass@1 U(0.5,3)pp；5 次配对重复"],
    )


# --------------------------------------------------------------------------- #
# 实验 3：多样性选择（下一轮）
# --------------------------------------------------------------------------- #
def _selector_benchmark(method: MethodSpec, code: CodeArtifact, context: ExperimentContext) -> ExperimentResult:
    module = _load_module(code)
    select = getattr(module, "select")
    topk = getattr(module, "select_topk")
    rng = np.random.default_rng(7)
    n_pools = 300
    if context.quick:
        n_pools = 100
    activations = ["relu", "tanh", "gelu", "sigmoid"]
    utility_top = []
    utility_div = []
    for _ in range(n_pools):
        candidates = []
        for i in range(8):
            act = activations[int(rng.integers(0, len(activations)))]
            act_bonus = {"relu": 0.0, "tanh": 0.015, "gelu": 0.01, "sigmoid": -0.01}[act]
            true_utility = 0.8 + act_bonus + rng.normal(0, 0.02)
            candidates.append(
                {
                    "id": i,
                    "activation": act,
                    "utility": true_utility + rng.normal(0, 0.03),
                    "true_utility": true_utility,
                }
            )
        utility_top.append(max(c["true_utility"] for c in topk(candidates, k=2)))
        utility_div.append(max(c["true_utility"] for c in select(candidates, k=2)))
    diff = np.asarray(utility_div) - np.asarray(utility_top)
    stats = paired_stats(diff, seed=7)
    chart = grouped_bar_chart(
        ["Top-k", "多样性"],
        [Series("选中方案真实效用", [float(np.mean(utility_top)), float(np.mean(utility_div))])],
        title="验证选择策略：选中方案的真实效用",
    )
    chart_path = context.out_dir / "selector_benchmark.svg"
    chart_path.write_text(chart, encoding="utf-8")
    import json

    (context.out_dir / "selector_benchmark.json").write_text(
        json.dumps(
            {
                "topk_mean": float(np.mean(utility_top)),
                "diversity_mean": float(np.mean(utility_div)),
                "delta": float(np.mean(diff)),
                "paired": stats.to_dict(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return ExperimentResult(
        experiment=method.experiment,
        hypothesis_id=method.hypothesis_id,
        success=bool(stats.mean > 0 and stats.ci_low_one_sided > 0),
        metrics={
            "topk_utility": float(np.mean(utility_top)),
            "diversity_utility": float(np.mean(utility_div)),
            "delta": float(np.mean(diff)),
            "ci_low": stats.ci_low_one_sided,
        },
        tables=[
            {
                "caption": "表 3：选择策略对比",
                "headers": ["策略", "选中方案真实效用"],
                "rows": [["Top-k", f"{np.mean(utility_top):.4f}"], ["多样性", f"{np.mean(utility_div):.4f}"]],
            }
        ],
        artifacts=[str(chart_path), str(context.out_dir / "selector_benchmark.json")],
    )
