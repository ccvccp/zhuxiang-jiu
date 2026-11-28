# -*- coding: utf-8 -*-
"""执行沙箱测试 (P2-12): 子集分离 / 熔断 / 异常结构化。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.execution.sandbox import RunManifest, SandboxSpec, run_in_sandbox

import pytest


def _spec(**kw):
    d = dict(change_id="CHG-1", seeds=[7, 11], eval_subset_ids=["e1", "e2"],
             decision_eval_ids=["d1", "d2", "d3"], budget_seconds=10.0)
    d.update(kw)
    return SandboxSpec(**d)


def test_eval_subset_must_be_disjoint():
    with pytest.raises(ValueError, match="分离"):
        run_in_sandbox(_spec(eval_subset_ids=["d1", "e2"]), lambda s: {})


def test_empty_seeds_rejected():
    with pytest.raises(ValueError, match="种子"):
        run_in_sandbox(_spec(seeds=[]), lambda s: {})


def test_ok_run_manifest():
    m = run_in_sandbox(_spec(), lambda s: {"ttft_p95": 0.31})
    assert isinstance(m, RunManifest) and m.ok and m.breaker_tripped is False
    assert m.metrics == {"ttft_p95": 0.31} and m.seeds == [7, 11]
    assert m.failure_code == "-"


def test_budget_breaker_trips():
    def slow(s):
        time.sleep(1.2)
        return {"x": 1}
    m = run_in_sandbox(_spec(budget_seconds=0.5), slow, breaker_multiple=1.5)
    assert m.ok is False and m.breaker_tripped is True
    assert m.failure_code == "BUDGET_BREACH" and "budget" in m.failure_log


def test_exception_becomes_manifest_not_raise():
    def boom(s):
        raise RuntimeError("kernel oom")
    m = run_in_sandbox(_spec(), boom)
    assert m.ok is False and m.failure_code == "ENV_BROKEN"
    assert "kernel oom" in m.failure_log
