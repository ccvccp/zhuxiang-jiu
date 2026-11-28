from __future__ import annotations

import numpy as np

from selfevo.experiments.workload import make_workload


def test_workload_is_deterministic():
    a = make_workload(seed=7, n_total=1000)
    b = make_workload(seed=7, n_total=1000)
    assert np.array_equal(a.train.x, b.train.x)
    assert np.array_equal(a.train.y, b.train.y)
    assert np.array_equal(a.test.x, b.test.x)


def test_workload_split_sizes_and_balance():
    wl = make_workload(seed=7, n_total=1000)
    assert len(wl.train) + len(wl.val) + len(wl.test) == 1000
    counts = np.bincount(wl.train.y, minlength=5)
    assert counts.max() - counts.min() <= 10
    assert wl.train.x.shape[1] == wl.input_dim
    assert wl.drift.x.shape == wl.test.x.shape
    assert not np.isnan(wl.train.x).any()


def test_splits_do_not_overlap():
    wl = make_workload(seed=7, n_total=1000)
    train_rows = {tuple(np.round(row, 6)) for row in wl.train.x[:50]}
    test_rows = {tuple(np.round(row, 6)) for row in wl.test.x[:50]}
    assert not (train_rows & test_rows)
