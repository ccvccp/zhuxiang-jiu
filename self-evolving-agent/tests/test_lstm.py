from __future__ import annotations

import numpy as np

from selfevo.prediction.lstm import LSTMRegressor


def _loss(model, x, y):
    pred, _ = model.forward(x)
    return float(np.mean((pred - y) ** 2)), pred


def test_lstm_gradient_matches_numeric():
    rng = np.random.default_rng(0)
    model = LSTMRegressor(5, 6, seed=1)
    for key in model.params:
        model.params[key] = rng.normal(0, 0.2, size=model.params[key].shape)
    x = rng.normal(size=(3, 2, 5))
    y = np.array([0.7, 0.8])
    _, cache = model.forward(x)
    pred, _ = model.forward(x)
    grads = model.backward(cache, 2.0 * (pred - y) / len(y))
    eps = 1e-6
    worst = 0.0
    for key, param in model.params.items():
        flat = param.ravel()
        for idx in rng.choice(flat.size, size=min(3, flat.size), replace=False):
            old = flat[idx]
            flat[idx] = old + eps
            lp, _ = _loss(model, x, y)
            flat[idx] = old - eps
            lm, _ = _loss(model, x, y)
            flat[idx] = old
            numeric = (lp - lm) / (2 * eps)
            analytic = grads[key].ravel()[idx]
            worst = max(worst, abs(numeric - analytic) / max(1.0, abs(numeric), abs(analytic)))
    assert worst < 1e-6


def test_lstm_can_fit_sequence():
    rng = np.random.default_rng(1)
    model = LSTMRegressor(3, 8, seed=2)
    x = rng.normal(size=(4, 16, 3))
    y = 0.5 + 0.2 * np.tanh(x[-1, :, 0])
    losses = model.fit(x, y, epochs=150, lr=5e-3)
    assert losses[-1] < losses[0] * 0.5
