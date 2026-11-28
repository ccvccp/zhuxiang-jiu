from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

from selfevo.experiments.workload import make_workload


@pytest.fixture(scope="session")
def workload():
    return make_workload(seed=7, n_total=4000)


@pytest.fixture(scope="session")
def small_workload():
    return make_workload(seed=11, n_total=2000)


@pytest.fixture()
def tmp_out():
    """工作区内的临时输出目录，避免系统临时目录的沙箱限制。"""
    path = Path("artifacts") / "test-output" / uuid.uuid4().hex
    path.mkdir(parents=True, exist_ok=True)
    yield path
    shutil.rmtree(path, ignore_errors=True)
