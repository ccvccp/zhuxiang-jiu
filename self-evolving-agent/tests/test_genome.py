from __future__ import annotations

import numpy as np

from selfevo.evolution.rules import fit_param_budget
from selfevo.model.genome import Genome, random_genome
from selfevo.model.transplant import build_model, transplant_weights
from selfevo.model.zoo import flawed_baseline


def test_random_genome_is_valid():
    rng = np.random.default_rng(0)
    for _ in range(30):
        genome = random_genome(rng)
        assert 1 <= len(genome.widths) <= 5
        assert all(8 <= w <= 1024 for w in genome.widths)
        assert genome.activation in ("relu", "tanh", "gelu", "sigmoid", "leaky_relu", "linear")


def test_mutation_preserves_validity():
    rng = np.random.default_rng(1)
    genome = flawed_baseline()
    seen = set()
    for _ in range(60):
        genome = genome.mutate(rng)
        genome.__post_init__()  # 不抛异常即合法
        seen.add(genome.uid)
    assert len(seen) > 20


def test_crossover_preserves_validity():
    rng = np.random.default_rng(2)
    a = Genome(widths=(64, 32), activation="relu", norm="layernorm", dropout=0.1, lr=1e-3)
    b = Genome(widths=(128, 64, 32), activation="tanh", norm="none", dropout=0.2, lr=2e-3)
    for _ in range(20):
        child = Genome.crossover(a, b, rng)
        assert 1 <= len(child.widths) <= 5


def test_param_count_matches_model():
    genome = Genome(widths=(32, 24), activation="relu", norm="layernorm", dropout=0.0)
    model = build_model(genome, 8, 4, seed=0)
    assert model.param_count() == genome.param_count(8, 4)


def test_transplant_copies_overlap():
    old = build_model(Genome(widths=(32, 16)), 10, 3, seed=1)
    new = build_model(Genome(widths=(48, 24)), 10, 3, seed=2)
    before = new.params["W0"].copy()
    stats = transplant_weights(old, new)
    assert np.allclose(new.params["W0"][:10, :32], old.params["W0"])
    assert not np.allclose(new.params["W0"], before)
    assert 0.0 < stats["copied_fraction"] < 1.0


def test_fit_param_budget():
    genome = Genome(widths=(256, 256, 256), activation="relu", norm="none")
    fitted = fit_param_budget(genome, 20, 5, 50_000)
    assert fitted.param_count(20, 5) <= 50_000
    assert fitted.param_count(20, 5) < genome.param_count(20, 5)
