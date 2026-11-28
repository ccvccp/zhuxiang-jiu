from __future__ import annotations

import numpy as np

from selfevo.evolution.ga import GAConfig, run_ga
from selfevo.evolution.objective import ObjectiveConfig, utility, utility_for_flops
from selfevo.evolution.planner import Planner
from selfevo.evolution.pso import PSOConfig, run_pso
from selfevo.evolution.theory import analyze
from selfevo.model.genome import Genome, random_genome
from selfevo.model.transplant import build_model
from selfevo.model.zoo import flawed_baseline
from selfevo.perception.defects import detect_by_thresholds
from selfevo.perception.profile import PerceptionConfig, profile_model


def test_ga_improves_toy_fitness():
    rng = np.random.default_rng(0)
    seeds = [random_genome(rng, width_range=(32, 256)) for _ in range(6)]

    def fitness(genome: Genome) -> float:
        return -abs(genome.widths[0] - 96) / 100.0

    result = run_ga(
        seeds,
        fitness,
        input_dim=20,
        num_classes=5,
        config=GAConfig(population_size=10, generations=3, max_evaluations=60, seed=0),
    )
    assert result.best_fitness >= max(fitness(s) for s in seeds) - 1e-9
    assert len(result.history) >= 1
    assert result.evaluations > 0


def test_pso_returns_valid_genome():
    base = Genome(widths=(64, 32), activation="relu", norm="none", dropout=0.0, lr=1e-3)

    def fitness(genome: Genome) -> float:
        return -abs(sum(genome.widths) - 240) / 1000.0

    result = run_pso(
        base,
        fitness,
        input_dim=20,
        num_classes=5,
        config=PSOConfig(particles=6, iterations=3, seed=0),
    )
    assert 1 <= len(result.best.widths) <= 5
    assert np.isfinite(result.best_fitness)
    assert result.evaluations > 0


def test_theory_flags_over_budget():
    genome = flawed_baseline()
    report = analyze(genome, 20, 5, 7000, PerceptionConfig())
    assert report.params > 0
    assert report.flops > 0
    assert report.param_ratio > 1.0
    assert report.overfit_risk > 0.3
    assert report.risk_flags


def test_utility_prefers_accurate_cheap_model():
    cheap = utility_for_flops(0.88, 50_000, 20_000, 0.03)
    expensive = utility_for_flops(0.88, 300_000, 120_000, 0.03)
    assert cheap > expensive
    assert utility(0.9, 0.0, 1000, 0.0) > utility(0.8, 0.0, 1000, 0.0)


def test_planner_produces_valid_plans(workload):
    genome = Genome(widths=(96, 48), activation="relu", norm="none", dropout=0.0, lr=2e-3)
    model = build_model(genome, workload.input_dim, workload.num_classes, seed=0)
    report = profile_model(
        model, genome, workload, config=PerceptionConfig(), latency_repeats=3
    )
    defects = detect_by_thresholds(report)
    planner = Planner(perception_config=PerceptionConfig(), objective=ObjectiveConfig())
    plans, stats = planner.build(
        defects,
        report,
        input_dim=workload.input_dim,
        num_classes=workload.num_classes,
        n_train=len(workload.train),
        delta_fn=None,
        use_ga=True,
        use_pso=True,
        seed=0,
    )
    assert plans
    assert stats["plans_total"] >= len(plans)
    for plan in plans:
        assert plan.genome.param_count(workload.input_dim, workload.num_classes) <= 200_000
        assert np.isfinite(plan.score)
        assert plan.theory.params > 0
