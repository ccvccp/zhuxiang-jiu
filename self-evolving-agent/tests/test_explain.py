from __future__ import annotations

import numpy as np

from selfevo.model.genome import Genome
from selfevo.model.transplant import build_model
from selfevo.perception.profile import profile_model
from selfevo.prediction.explain import explain_action, pca, permutation_shapley
from selfevo.prediction.features import STATE_DIM


def test_pca_recovers_dominant_direction():
    rng = np.random.default_rng(0)
    z = rng.normal(size=300)
    x = np.column_stack([z + rng.normal(0, 0.02, 300), 0.5 * z + rng.normal(0, 0.02, 300)])
    result = pca(x, n_components=2)
    assert result["explained_variance_ratio"][0] > 0.9
    assert abs(sum(result["explained_variance_ratio"]) - 1.0) < 1e-6


def test_shapley_exact_for_linear_function():
    w = np.array([1.0, -2.0, 0.5, 3.0])
    x = np.array([0.2, 0.4, -0.3, 0.1])
    phi = permutation_shapley(lambda v: float(w @ v), x, np.zeros_like(x), n_permutations=40, seed=0)
    assert np.allclose(phi, w * x, atol=1e-9)


def test_explain_action_matches_linear_predictor(workload):
    genome = Genome(widths=(16,), activation="relu", norm="none", dropout=0.0, lr=1e-3)
    model = build_model(genome, workload.input_dim, workload.num_classes, seed=0)
    report = profile_model(model, genome, workload, latency_repeats=3)

    class DummyPredictor:
        def predict_batch(self, X):
            return X[:, -1, 0] + 0.1 * X[:, -1, STATE_DIM + 3]

    candidate = genome.with_updates(lr=2e-3)
    result = explain_action(
        DummyPredictor(),
        [],
        report,
        candidate,
        input_dim=workload.input_dim,
        num_classes=workload.num_classes,
        n_permutations=24,
        seed=0,
    )
    assert abs(result["sum_shapley"] - result["delta"]) < 1e-6
    assert abs(result["shapley"][3] - 0.1 * result["action"][3]) < 1e-6
