"""遗传算法（GA）：面向架构基因组的锦标赛选择、交叉与变异搜索。"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

import numpy as np

from selfevo.model.genome import Genome, unique_genomes


@dataclass
class GAConfig:
    population_size: int = 16
    generations: int = 5
    elite: int = 2
    tournament: int = 3
    crossover_rate: float = 0.6
    mutation_rate: float = 0.9
    max_evaluations: int = 140
    max_params: int = 200_000
    seed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GAResult:
    best: Genome
    best_fitness: float
    history: list[dict[str, Any]] = field(default_factory=list)
    evaluated: dict[str, float] = field(default_factory=dict)
    population: list[Genome] = field(default_factory=list)

    @property
    def evaluations(self) -> int:
        return len(self.evaluated)


def _valid(genome: Genome, input_dim: int, num_classes: int, max_params: int) -> bool:
    return genome.param_count(input_dim, num_classes) <= max_params


def run_ga(
    seeds: list[Genome],
    fitness_fn: Callable[[Genome], float],
    *,
    input_dim: int,
    num_classes: int,
    config: GAConfig | None = None,
) -> GAResult:
    cfg = config or GAConfig()
    rng = np.random.default_rng(cfg.seed)
    cache: dict[str, float] = {}

    def evaluate(genome: Genome) -> float:
        if genome.uid in cache:
            return cache[genome.uid]
        if len(cache) >= cfg.max_evaluations:
            return -1e9
        value = float(fitness_fn(genome))
        cache[genome.uid] = value
        return value

    population: list[Genome] = []
    for genome in unique_genomes(seeds):
        if _valid(genome, input_dim, num_classes, cfg.max_params):
            population.append(genome)
    guard = 0
    while len(population) < cfg.population_size and guard < 500:
        guard += 1
        if population and rng.random() < 0.7:
            parent = population[int(rng.integers(0, len(population)))]
            child = parent.mutate(rng)
        else:
            from selfevo.model.genome import random_genome

            child = random_genome(rng, width_range=(32, 384))
        if _valid(child, input_dim, num_classes, cfg.max_params) and all(
            child.uid != p.uid for p in population
        ):
            population.append(child)
    population = population[: cfg.population_size]

    history: list[dict[str, Any]] = []
    best_genome = population[0]
    best_fitness = -1e9
    for gen in range(cfg.generations):
        scores = [evaluate(g) for g in population]
        order = np.argsort(scores)[::-1]
        population = [population[i] for i in order]
        scores = [scores[i] for i in order]
        if scores[0] > best_fitness:
            best_fitness = scores[0]
            best_genome = population[0]
        diversity = _diversity(population)
        history.append(
            {
                "generation": gen,
                "best_fitness": float(scores[0]),
                "mean_fitness": float(np.mean(scores)),
                "diversity": diversity,
                "evaluations": len(cache),
            }
        )
        if gen == cfg.generations - 1 or len(cache) >= cfg.max_evaluations:
            break

        next_pop = population[: cfg.elite]
        n_pool = max(2, int(0.6 * len(population)))
        while len(next_pop) < cfg.population_size and len(cache) < cfg.max_evaluations:
            p1 = _tournament(population, scores, n_pool, rng, cfg.tournament)
            p2 = _tournament(population, scores, n_pool, rng, cfg.tournament)
            if rng.random() < cfg.crossover_rate and p1.uid != p2.uid:
                child = Genome.crossover(p1, p2, rng)
            else:
                child = p1
            if rng.random() < cfg.mutation_rate:
                child = child.mutate(rng)
            if not _valid(child, input_dim, num_classes, cfg.max_params):
                continue
            if any(child.uid == p.uid for p in next_pop):
                child = child.mutate(rng)
            next_pop.append(child)
        population = next_pop[: cfg.population_size]

    return GAResult(
        best=best_genome,
        best_fitness=float(best_fitness),
        history=history,
        evaluated=cache,
        population=population,
    )


def _tournament(
    population: list[Genome],
    scores: list[float],
    pool_size: int,
    rng: np.random.Generator,
    k: int,
) -> Genome:
    pool = rng.integers(0, max(1, pool_size), size=k)
    best_idx = int(pool[np.argmax([scores[i] for i in pool])])
    return population[best_idx]


def _diversity(population: list[Genome]) -> float:
    if len(population) < 2:
        return 0.0
    values = []
    for i in range(len(population)):
        for j in range(i + 1, len(population)):
            values.append(population[i].distance(population[j]))
    return float(np.mean(values)) if values else 0.0


def genome_fitness_from_accuracy(
    simulator,
    fidelity: str = "probe",
) -> Callable[[Genome], float]:
    """基线用：以真实短训练验证精度作为 GA 适应度。"""
    def fitness(genome: Genome) -> float:
        result = simulator.run(genome, fidelity)
        return result.val_accuracy

    return fitness
