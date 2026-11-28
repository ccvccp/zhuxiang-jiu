"""对照实验编排与统计汇总。"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.evolution.objective import ObjectiveConfig
from selfevo.experiments.baselines import (
    MethodResult,
    run_agent_method,
    run_expert,
    run_ga_only,
    run_rule_only,
    run_static,
)
from selfevo.experiments.workload import Workload, load_or_make
from selfevo.perception.pattern import DefectPatternModel
from selfevo.perception.profile import PerceptionConfig
from selfevo.prediction.trend import EnsembleTrendModel
from selfevo.utils import ensure_dir, mean, paired_t_test, std, write_json

METHODS = ["static", "rule_only", "ga_only", "expert", "agent"]


@dataclass
class ExperimentConfig:
    seeds: list[int] = field(default_factory=lambda: [1, 2, 3])
    methods: list[str] = field(default_factory=lambda: list(METHODS))
    output_dir: str = "artifacts/experiment"
    data_path: str = "artifacts/data/workload.npz"
    predictor_path: str = "artifacts/prediction/trend_model.json"
    pattern_path: str = "artifacts/perception/pattern_model.npz"
    max_rounds: int = 2
    quick: bool = False
    enable_prediction: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _load_models(cfg: ExperimentConfig) -> tuple[EnsembleTrendModel | None, DefectPatternModel | None, dict, dict]:
    predictor = None
    pattern = None
    pred_metrics: dict[str, Any] = {}
    pattern_metrics: dict[str, Any] = {}
    p = Path(cfg.predictor_path)
    if p.exists():
        predictor = EnsembleTrendModel.load(p)
        pred_metrics = predictor.metrics
    pp = Path(cfg.pattern_path)
    if pp.exists():
        pattern = DefectPatternModel.load(pp)
        pattern_metrics = pattern.meta.get("extra", {}).get("eval", {})
    return predictor, pattern, pred_metrics, pattern_metrics


def run_experiment(cfg: ExperimentConfig | None = None, *, verbose: bool = True) -> dict[str, Any]:
    cfg = cfg or ExperimentConfig()
    out = ensure_dir(cfg.output_dir)
    workload = load_or_make(cfg.data_path)
    perception = PerceptionConfig()
    objective = ObjectiveConfig(
        param_budget=perception.param_budget,
        flops_budget=perception.flops_budget,
        latency_budget_ms=perception.latency_budget_ms,
    )
    predictor, pattern, pred_metrics, pattern_metrics = _load_models(cfg)
    if verbose:
        print(f"workload: {workload.describe()}")
        print(f"predictor: {'loaded' if predictor else 'not found'} | pattern: {'loaded' if pattern else 'not found'}")
    runs: list[MethodResult] = []
    failures: list[dict[str, Any]] = []
    t_all = time.perf_counter()
    for seed in cfg.seeds:
        for method in cfg.methods:
            t0 = time.perf_counter()
            if verbose:
                print(f"[{seed}] running {method} ...", flush=True)
            try:
                if method == "static":
                    result = run_static(workload, seed, perception, objective)
                elif method == "expert":
                    result = run_expert(workload, seed, perception, objective)
                elif method == "rule_only":
                    result = run_rule_only(workload, seed, perception, objective)
                elif method == "ga_only":
                    result = run_ga_only(workload, seed, perception, objective)
                elif method == "agent":
                    result, run = run_agent_method(
                        workload,
                        seed,
                        perception,
                        objective,
                        output_dir=out / f"agent-seed{seed}",
                        predictor=predictor,
                        pattern_model=pattern,
                        predictor_metrics=pred_metrics,
                        pattern_metrics=pattern_metrics,
                        max_rounds=1 if cfg.quick else cfg.max_rounds,
                        enable_prediction=cfg.enable_prediction,
                    )
                else:
                    raise ValueError(f"未知方法 {method}")
                result.extra["wall_seconds"] = time.perf_counter() - t0
                runs.append(result)
                write_json(out / "runs" / f"{method}-seed{seed}.json", result.to_dict())
                if verbose:
                    print(
                        f"    acc={result.test_accuracy:.4f} util={result.test_utility:.4f} "
                        f"params={result.params} t={result.seconds:.1f}s",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001 - 实验级容错
                failures.append({"seed": seed, "method": method, "error": repr(exc)})
                if verbose:
                    print(f"    FAILED: {exc!r}", flush=True)
    aggregate = aggregate_results(runs)
    comparisons = compare_methods(runs)
    elapsed = time.perf_counter() - t_all
    payload = {
        "config": cfg.to_dict(),
        "workload": workload.describe(),
        "runs": [r.to_dict() for r in runs],
        "aggregate": aggregate,
        "comparisons": comparisons,
        "failures": failures,
        "elapsed_seconds": round(elapsed, 2),
        "predictor_metrics": pred_metrics,
        "pattern_metrics": pattern_metrics,
    }
    write_json(out / "results.json", payload)
    _write_csv(out / "results.csv", runs)
    if verbose:
        print(f"done in {elapsed:.1f}s -> {out / 'results.json'}")
        print(_summary_table(runs))
    return payload


def aggregate_results(runs: list[MethodResult]) -> dict[str, Any]:
    metrics = [
        "test_accuracy", "macro_f1", "test_utility", "val_accuracy",
        "params", "flops", "equiv_latency_ms", "ece", "drift_accuracy",
        "hard_accuracy", "seconds", "evaluations",
    ]
    by_method: dict[str, dict[str, Any]] = {}
    for method in sorted({r.method for r in runs}):
        subset = [r for r in runs if r.method == method]
        entry: dict[str, Any] = {"n": len(subset), "seeds": [r.seed for r in subset]}
        for metric in metrics:
            values = [float(getattr(r, metric)) for r in subset]
            entry[metric] = {"mean": mean(values), "std": std(values), "values": values}
        by_method[method] = entry
    return by_method


def compare_methods(runs: list[MethodResult]) -> dict[str, Any]:
    by_method: dict[str, dict[int, MethodResult]] = {}
    for r in runs:
        by_method.setdefault(r.method, {})[r.seed] = r
    comparisons: dict[str, Any] = {}
    if "agent" not in by_method:
        return comparisons
    for baseline in by_method:
        if baseline == "agent":
            continue
        common = sorted(set(by_method["agent"]) & set(by_method[baseline]))
        if len(common) < 2:
            continue
        a = [by_method["agent"][s].test_accuracy for s in common]
        b = [by_method[baseline][s].test_accuracy for s in common]
        ua = [by_method["agent"][s].test_utility for s in common]
        ub = [by_method[baseline][s].test_utility for s in common]
        comparisons[baseline] = {
            "seeds": common,
            "accuracy": paired_t_test(a, b).as_dict(),
            "utility": paired_t_test(ua, ub).as_dict(),
            "accuracy_delta_mean": float(np.mean(np.asarray(a) - np.asarray(b))),
            "utility_delta_mean": float(np.mean(np.asarray(ua) - np.asarray(ub))),
        }
    return comparisons


def _write_csv(path: Path, runs: list[MethodResult]) -> None:
    ensure_dir(path.parent)
    fields = [
        "method", "seed", "test_accuracy", "macro_f1", "ece", "drift_accuracy",
        "hard_accuracy", "val_accuracy", "test_utility", "val_utility", "params",
        "flops", "equiv_latency_ms", "seconds", "evaluations",
    ]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in runs:
            writer.writerow({k: getattr(r, k) for k in fields})


def _summary_table(runs: list[MethodResult]) -> str:
    lines = [f"{'method':10s} {'n':>3s} {'acc':>8s} {'util':>8s} {'params':>9s} {'eq_lat':>8s} {'sec':>7s}"]
    for method in sorted({r.method for r in runs}):
        subset = [r for r in runs if r.method == method]
        lines.append(
            f"{method:10s} {len(subset):3d} "
            f"{mean([r.test_accuracy for r in subset]):8.4f} "
            f"{mean([r.test_utility for r in subset]):8.4f} "
            f"{mean([r.params for r in subset]):9.0f} "
            f"{mean([r.equiv_latency_ms for r in subset]):8.4f} "
            f"{mean([r.seconds for r in subset]):7.1f}"
        )
    return "\n".join(lines)
