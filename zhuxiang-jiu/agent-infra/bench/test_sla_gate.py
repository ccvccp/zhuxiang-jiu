"""SLA 门禁单元测试: 绝对门禁/回归拦截/基线读写逻辑(小规模采样)"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import sla_gate  # noqa: E402


class TestAbsoluteSLA:
    def test_pass_when_l1_fast(self):
        r = {"cold": {"p50": 30, "p95": 40},
             "warm_l1": {"p50": 0.3, "p95": 0.5},
             "sig_unchanged_l2": {"p50": 30, "p95": 35}}
        assert sla_gate.check_absolute(r) == []

    def test_fail_when_l1_slower_than_20pct(self):
        r = {"cold": {"p50": 30, "p95": 40},
             "warm_l1": {"p50": 10, "p95": 12},          # 10 >= 30*0.2
             "sig_unchanged_l2": {"p50": 30, "p95": 35}}
        errs = sla_gate.check_absolute(r)
        assert len(errs) == 1 and "L1_p50" in errs[0]

    def test_fail_when_l2_slower_than_cold(self):
        r = {"cold": {"p50": 30, "p95": 40},
             "warm_l1": {"p50": 0.3, "p95": 0.5},
             "sig_unchanged_l2": {"p50": 34, "p95": 40}}  # 34 > 33
        errs = sla_gate.check_absolute(r)
        assert len(errs) == 1 and "L2_p50" in errs[0]


class TestRegressionGate:
    def test_pass_within_tolerance(self):
        cur = {"cold": {"p50": 30, "p95": 40},
               "warm_l1": {"p50": 0.3, "p95": 0.5},
               "sig_unchanged_l2": {"p50": 30, "p95": 35}}
        base = {"cold": {"p50": 25, "p95": 35},            # 劣化 20% < 30%
                "warm_l1": {"p50": 0.25, "p95": 0.4},
                "sig_unchanged_l2": {"p50": 28, "p95": 30}}
        assert sla_gate.check_regression(cur, base) == []

    def test_fail_on_30pct_regression(self):
        cur = {"cold": {"p50": 40, "p95": 50},
               "warm_l1": {"p50": 0.3, "p95": 0.5},
               "sig_unchanged_l2": {"p50": 30, "p95": 35}}
        base = {"cold": {"p50": 30, "p95": 35},            # 40 > 30*1.3
                "warm_l1": {"p50": 0.3, "p95": 0.5},
                "sig_unchanged_l2": {"p50": 30, "p95": 35}}
        errs = sla_gate.check_regression(cur, base)
        assert any("cold.p50" in e for e in errs)

    def test_missing_baseline_metric_ignored(self):
        cur = {"cold": {"p50": 30, "p95": 40},
               "warm_l1": {"p50": 0.3, "p95": 0.5},
               "sig_unchanged_l2": {"p50": 30, "p95": 35}}
        assert sla_gate.check_regression(cur, {}) == []


class TestPctl:
    def test_p50_p95(self):
        vals = [1, 2, 3, 4, 5, 6, 7, 8, 9, 100]
        assert sla_gate.pctl(vals, 0.5) == 5 or sla_gate.pctl(vals, 0.5) == 6
        assert sla_gate.pctl(vals, 0.95) == 100


class TestGateEndToEnd:
    def test_small_run_produces_report_and_pass(self, tmp_path, monkeypatch):
        """小规模端到端: 真实跑通并 PASS(基线写到临时路径)"""
        monkeypatch.setattr(sla_gate, "BASELINE", tmp_path / "baseline.json")
        rc = sla_gate.main(["--iterations", "5", "--update"])
        assert rc == 0
        data = json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))
        assert set(data) == set(sla_gate.SCENES)
        # 二次运行(带基线)也应 PASS
        assert sla_gate.main(["--iterations", "5"]) == 0
