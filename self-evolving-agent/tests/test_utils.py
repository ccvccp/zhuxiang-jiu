from __future__ import annotations

import numpy as np

from selfevo.utils import (
    betainc,
    bootstrap_ci,
    effective_rank,
    paired_t_test,
    softmax,
    spearman_rho,
    t_cdf,
    to_jsonable,
)


def test_betainc_and_t_cdf():
    assert abs(betainc(1.0, 1.0, 0.5) - 0.5) < 1e-9
    assert abs(t_cdf(0.0, 10) - 0.5) < 1e-9
    assert t_cdf(2.0, 10) > 0.9


def test_paired_t_test_known_values():
    result = paired_t_test([1, 2, 3, 4, 5], [0, 0, 0, 0, 0])
    assert abs(result.t - 4.2426) < 1e-3
    assert abs(result.p - 0.0132) < 1e-3
    assert result.df == 4
    assert result.mean_diff == 3.0
    assert result.ci_low < 3.0 < result.ci_high


def test_bootstrap_and_spearman():
    mean, lo, hi = bootstrap_ci([1, 2, 3, 4, 5], n_boot=500, seed=1)
    assert lo <= mean <= hi
    assert abs(spearman_rho([1, 2, 3], [10, 20, 30]) - 1.0) < 1e-9


def test_effective_rank_and_softmax():
    assert abs(effective_rank(np.eye(5)) - 5.0) < 1e-6
    probs = softmax(np.array([[1.0, 2.0, 3.0]]))
    assert abs(float(probs.sum()) - 1.0) < 1e-9
    assert probs[0, 2] > probs[0, 1] > probs[0, 0]


def test_to_jsonable():
    payload = {"a": np.array([1, 2]), "b": np.float64(0.5), "c": np.int64(3)}
    out = to_jsonable(payload)
    assert out == {"a": [1, 2], "b": 0.5, "c": 3}
