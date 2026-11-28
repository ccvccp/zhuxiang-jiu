"""基线方法：静态模型、规则驱动、GA 架构搜索与人工专家设计。"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.agent.agent import AgentConfig, EvolveAgent
from selfevo.evolution.ga import GAConfig, run_ga
from selfevo.evolution.objective import ObjectiveConfig, utility_for_flops
from selfevo.evolution.rules import RuleLibrary
from selfevo.evolution.simulator import Simulator
from selfevo.experiments.workload import Workload
from selfevo.model.genome import Genome
from selfevo.model.zoo import expert_design, flawed_baseline
from selfevo.nn.metrics import classification_metrics
from selfevo.nn.model import MLP
from selfevo.perception.engine import PerceptionEngine
from selfevo.perception.pattern import DefectPatternModel
from selfevo.perception.profile import PerceptionConfig, profile_model
from selfevo.prediction.trend import EnsembleTrendModel
from selfevo.utils import make_rng


@dataclass
class MethodResult:
    method: str
    seed: int
    test_accuracy: float
    macro_f1: float
    ece: float
    drift_accuracy: float
    hard_accuracy: float
    val_accuracy: float
    test_utility: float
    val_utility: float
    params: int
    flops: int
    equiv_latency_ms: float
    seconds: float
    evaluations: int
    genome: dict[str, Any]
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _metrics_from_model(
    method: str,
    seed: int,
    model: MLP,
    genome: Genome,
    workload: Workload,
    *,
    val_accuracy: float,
    val_ece: float,
    seconds: float,
    evaluations: int,
    objective: ObjectiveConfig,
    extra: dict[str, Any] | None = None,
) -> MethodResult:
    test_probs = model.predict_proba(workload.test.x)
    metrics = classification_metrics(workload.test.y, test_probs, num_classes=model.num_classes)
    drift_probs = model.predict_proba(workload.drift.x)
    hard_probs = model.predict_proba(workload.hard.x)
    drift_acc = float((drift_probs.argmax(axis=1) == workload.drift.y).mean())
    hard_acc = float((hard_probs.argmax(axis=1) == workload.hard.y).mean())
    flops = model.flops_per_sample()
    return MethodResult(
        method=method,
        seed=seed,
        test_accuracy=float(metrics["accuracy"]),
        macro_f1=float(metrics["macro_f1"]),
        ece=float(metrics["ece"]),
        drift_accuracy=drift_acc,
        hard_accuracy=hard_acc,
        val_accuracy=float(val_accuracy),
        test_utility=utility_for_flops(float(metrics["accuracy"]), flops, model.param_count(), float(metrics["ece"]), objective),
        val_utility=utility_for_flops(float(val_accuracy), flops, model.param_count(), float(val_ece), objective),
        params=model.param_count(),
        flops=flops,
        equiv_latency_ms=float(0.25 * flops / 1e6),
        seconds=float(seconds),
        evaluations=evaluations,
        genome=genome.to_dict(),
        extra=extra or {},
    )


def run_static(
    workload: Workload, seed: int, config: PerceptionConfig, objective: ObjectiveConfig
) -> MethodResult:
    sim = Simulator(workload, config=config, seed=seed)
    genome = flawed_baseline()
    result = sim.run(genome, "full")
    assert result.model is not None
    return _metrics_from_model(
        "static", seed, result.model, genome, workload,
        val_accuracy=result.val_accuracy, val_ece=result.val_ece,
        seconds=result.seconds, evaluations=1, objective=objective,
    )


def run_expert(
    workload: Workload, seed: int, config: PerceptionConfig, objective: ObjectiveConfig
) -> MethodResult:
    sim = Simulator(workload, config=config, seed=seed)
    genome = expert_design()
    result = sim.run(genome, "full")
    assert result.model is not None
    return _metrics_from_model(
        "expert", seed, result.model, genome, workload,
        val_accuracy=result.val_accuracy, val_ece=result.val_ece,
        seconds=result.seconds, evaluations=1, objective=objective,
    )


def run_rule_only(
    workload: Workload, seed: int, config: PerceptionConfig, objective: ObjectiveConfig
) -> MethodResult:
    t0 = time.perf_counter()
    sim = Simulator(workload, config=config, seed=seed)
    base = flawed_baseline()
    base_result = sim.run(base, "full")
    assert base_result.model is not None
    engine = PerceptionEngine(config)
    perception = engine.perceive(
        base_result.model, base, workload, history=base_result.train_result, use_pattern=False
    )
    library = RuleLibrary(param_budget=config.param_budget, target_latency_ms=config.latency_budget_ms)
    actions = library.propose(perception.defects, base, workload.input_dim, workload.num_classes, max_actions=3)
    chosen = actions[0] if actions else None
    if chosen is None:
        result, genome = base_result, base
    else:
        genome = chosen.genome
        result = sim.run(genome, "full")
    assert result.model is not None
    return _metrics_from_model(
        "rule_only", seed, result.model, genome, workload,
        val_accuracy=result.val_accuracy, val_ece=result.val_ece,
        seconds=time.perf_counter() - t0, evaluations=sim.evaluations, objective=objective,
        extra={"action": chosen.label if chosen else None, "defects": [d.code for d in perception.defects]},
    )


def run_ga_only(
    workload: Workload, seed: int, config: PerceptionConfig, objective: ObjectiveConfig
) -> MethodResult:
    t0 = time.perf_counter()
    sim = Simulator(workload, config=config, seed=seed)
    rng = make_rng(seed + 5)
    from selfevo.model.genome import random_genome

    seeds = [flawed_baseline()] + [random_genome(rng, width_range=(32, 320)) for _ in range(5)]

    def fitness(genome: Genome) -> float:
        return sim.run(genome, "probe").val_accuracy

    ga = run_ga(
        seeds,
        fitness,
        input_dim=workload.input_dim,
        num_classes=workload.num_classes,
        config=GAConfig(population_size=12, generations=4, max_evaluations=60, seed=seed),
    )
    result = sim.run(ga.best, "full")
    assert result.model is not None
    return _metrics_from_model(
        "ga_only", seed, result.model, ga.best, workload,
        val_accuracy=result.val_accuracy, val_ece=result.val_ece,
        seconds=time.perf_counter() - t0, evaluations=sim.evaluations, objective=objective,
        extra={"ga_history": ga.history, "probe_evaluations": ga.evaluations},
    )


def run_agent_method(
    workload: Workload,
    seed: int,
    config: PerceptionConfig,
    objective: ObjectiveConfig,
    *,
    output_dir: str | Path,
    predictor: EnsembleTrendModel | None = None,
    pattern_model: DefectPatternModel | None = None,
    predictor_metrics: dict[str, Any] | None = None,
    pattern_metrics: dict[str, Any] | None = None,
    max_rounds: int = 2,
    enable_prediction: bool = True,
) -> tuple[MethodResult, Any]:
    t0 = time.perf_counter()
    agent = EvolveAgent(
        workload,
        AgentConfig(
            max_rounds=max_rounds,
            proxy_top_k=4,
            verify_top_k=2,
            seed=seed,
            verbose=False,
            output_dir=str(output_dir),
            enable_prediction=enable_prediction and predictor is not None,
            use_pattern=pattern_model is not None,
        ),
        perception_config=config,
        objective=objective,
        predictor=predictor,
        predictor_metrics=predictor_metrics,
        pattern_model=pattern_model,
        pattern_metrics=pattern_metrics,
    )
    run = agent.run()
    final = run.final
    result = MethodResult(
        method="agent",
        seed=seed,
        test_accuracy=float(final["test_accuracy"]),
        macro_f1=float(final["macro_f1"]),
        ece=float(final["ece"]),
        drift_accuracy=float(final["drift_accuracy"]),
        hard_accuracy=float(final["hard_accuracy"]),
        val_accuracy=float(final["val_accuracy"]),
        test_utility=float(final["test_utility"]),
        val_utility=float(final["val_utility"]),
        params=int(final["params"]),
        flops=int(final["flops"]),
        equiv_latency_ms=float(final["equiv_latency_ms"]),
        seconds=time.perf_counter() - t0,
        evaluations=int(run.cost["evaluations"]),
        genome=final["genome"],
        extra={
            "rounds": [
                {
                    "decision": r["decision"],
                    "reason": r["reason"],
                    "defects": [d["code"] for d in r["defects"]],
                    "selected": r["selected"]["label"],
                    "candidate_utility": r["candidate_utility"],
                    "incumbent_utility": r["incumbent_utility"],
                }
                for r in run.rounds
            ],
            "stop_reason": run.stop_reason,
        },
    )
    return result, run
