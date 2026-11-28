from __future__ import annotations

import numpy as np

from selfevo.model.genome import Genome
from selfevo.model.transplant import build_model
from selfevo.nn.metrics import cross_entropy_loss
from selfevo.nn.train import TrainConfig, train_model


def _loss(model, x, y):
    logits, _ = model.forward(x, train=False)
    loss, _ = cross_entropy_loss(logits, y, 0.0)
    return float(loss)


def test_mlp_gradient_matches_numeric():
    genome = Genome(widths=(8, 8), activation="tanh", norm="layernorm", dropout=0.0, lr=1e-3)
    model = build_model(genome, 5, 3, seed=0)
    rng = np.random.default_rng(1)
    x = rng.normal(size=(4, 5))
    y = rng.integers(0, 3, size=4)
    logits, cache = model.forward(x, train=False)
    _, dlogits = cross_entropy_loss(logits, y, 0.0)
    grads = model.backward(cache, dlogits)
    eps = 1e-6
    worst = 0.0
    for key, param in model.params.items():
        flat = param.ravel()
        for idx in rng.choice(flat.size, size=min(4, flat.size), replace=False):
            old = flat[idx]
            flat[idx] = old + eps
            lp = _loss(model, x, y)
            flat[idx] = old - eps
            lm = _loss(model, x, y)
            flat[idx] = old
            numeric = (lp - lm) / (2 * eps)
            analytic = float(grads[key].ravel()[idx])
            worst = max(worst, abs(numeric - analytic) / max(1.0, abs(numeric), abs(analytic)))
    assert worst < 1e-5


def test_training_reduces_loss():
    genome = Genome(widths=(16,), activation="relu", norm="none", dropout=0.0, lr=1e-2)
    model = build_model(genome, 5, 3, seed=2)
    rng = np.random.default_rng(2)
    x = rng.normal(size=(240, 5))
    y = (x[:, 0] + 0.5 * x[:, 1] > 0).astype(int) * 2
    y = np.clip(y + (x[:, 2] > 0), 0, 2)
    result = train_model(
        model, x, y, x, y, TrainConfig(epochs=25, batch_size=64, lr=1e-2, patience=99, seed=2)
    )
    assert result.history[-1].train_loss < result.history[0].train_loss
    assert result.history[-1].train_acc >= result.history[0].train_acc


def test_save_load_roundtrip(tmp_out):
    genome = Genome(widths=(12, 8), activation="gelu", norm="layernorm", dropout=0.1)
    model = build_model(genome, 6, 4, seed=3)
    path = model.save(tmp_out / "model.npz", meta={"hello": "world"})
    loaded = type(model).load(path)
    x = np.random.default_rng(0).normal(size=(20, 6))
    assert np.allclose(model.predict_proba(x), loaded.predict_proba(x))
    assert loaded.param_count() == model.param_count()


def test_structure_statistics():
    genome = Genome(widths=(32, 16), activation="relu", norm="layernorm", dropout=0.0)
    model = build_model(genome, 10, 5, seed=0)
    assert model.param_count() == genome.param_count(10, 5)
    assert model.flops_per_sample() == genome.flops(10, 5)
    assert model.param_nbytes() > 0
