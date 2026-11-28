# -*- coding: utf-8 -*-
"""行为层探针测试 (P1-5): 适配器映射 / Wilson 区间 / 能力剖面 / 聚类 / 系统性判据。"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.perception.behavior import (
    DEFAULT_K_DOMAINS,
    DEFAULT_MIN_N,
    Trace,
    build_behavior_report,
    capability_profile,
    cluster_failures,
    from_bugfix_sqlite,
    from_channels_bot_logs,
    is_systematic,
    parse_channels_log,
    wilson_ci,
)

import pytest


# ---------------------------------------------------------------- bugfix 适配器
def _make_bugfix_db(tmp_path):
    db = tmp_path / "shadow-learn.db"
    conn = sqlite3.connect(str(db))
    conn.execute("""CREATE TABLE pending_learnings(
        id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT DEFAULT '', file_path TEXT,
        type TEXT, ai_code TEXT DEFAULT '', human_correction TEXT DEFAULT '',
        context TEXT DEFAULT '', status TEXT DEFAULT 'pending', error TEXT DEFAULT '',
        rule_id TEXT DEFAULT '', created_at TEXT, updated_at TEXT DEFAULT '')""")
    rows = [
        # (file_path, type, status, human, context, error, created_at)
        ("backend/routes/order_routes.py", "gate_fail", "done", "", "ruff E501 line too long", "", "2026-11-01"),
        ("backend/services/wallet_service.py", "gate_fail", "done", "", "pytest assert fail", "", "2026-11-02"),
        ("backend/routes/wallet_routes.py", "explicit_reject", "done", "", "", "user_rejected", "2026-11-03"),
        ("backend/services/order_service.py", "manual_edit", "done", "改用批量查询避免 N+1", "", "", "2026-11-04"),
        ("backend/repositories/store.py", "manual_edit", "invalid", "缩进调整", "", "", "2026-11-05"),
        ("backend/services/x.py", "manual_edit", "pending", "占位", "", "", "2026-11-06"),   # 跳过
    ]
    for r in rows:
        conn.execute("INSERT INTO pending_learnings(file_path,type,status,human_correction,context,error,created_at)"
                     " VALUES(?,?,?,?,?,?,?)", r)
    conn.commit()
    conn.close()
    return db


def test_from_bugfix_sqlite_mapping(tmp_path):
    traces = from_bugfix_sqlite(_make_bugfix_db(tmp_path))
    by_id = {t.trace_id: t for t in traces}
    assert len(traces) == 5                                    # pending 跳过
    assert by_id["bf-1"].outcome == "fail" and by_id["bf-1"].task_domain == "api"
    assert by_id["bf-2"].task_domain == "service"
    assert by_id["bf-3"].outcome == "fail"                     # explicit_reject
    assert by_id["bf-4"].outcome == "fail" and by_id["bf-4"].reason == "human_correction"
    assert by_id["bf-5"].outcome == "success"                  # 修正无意义 → AI 成立


# ---------------------------------------------------------------- channels-bot 适配器
def test_parse_channels_log(tmp_path):
    ok = tmp_path / "douyin_publish_run.log"
    ok.write_text("[07:00:01] chrome launched\n[07:00:30] PUBLISH_DONE id=42\n", encoding="utf-8")
    bad = tmp_path / "xhs_upload_run.log"
    bad.write_text("[08:00:00] opened url\n[08:00:12] ERROR guard: false\n", encoding="utf-8")
    quiet = tmp_path / "bili_probe_run.log"
    quiet.write_text("[09:00:00] chrome launched\n", encoding="utf-8")   # 无标记 → None

    t_ok = parse_channels_log(ok)
    assert t_ok.outcome == "success" and t_ok.task_domain == "douyin" and t_ok.difficulty == "platform"
    t_bad = parse_channels_log(bad)
    assert t_bad.outcome == "fail" and t_bad.task_domain == "xhs"
    assert "ERROR" in t_bad.reason
    assert parse_channels_log(quiet) is None
    assert from_channels_bot_logs(tmp_path, pattern="*_run.log").__len__() == 2


# ---------------------------------------------------------------- 统计
def test_wilson_ci_small_n():
    lo, hi = wilson_ci(0, 3)
    assert lo == 0.0 and hi < 1.0                              # 0/3 不冒充 0% 置信
    lo, hi = wilson_ci(10, 10)
    assert lo > 0.6 and hi == 1.0


def test_capability_profile_and_insufficient_flag():
    traces = [Trace(f"t{i}", "g", "api", "api", "success" if i < 3 else "fail", ts="2026-11-0%d" % (i + 1))
              for i in range(4)]
    traces += [Trace("s1", "g", "repo", "repo", "success", ts="2026-11-01")]   # n=1 → insufficient
    prof = capability_profile(traces)
    by = {(p["task_domain"]): p for p in prof}
    assert by["api"]["n"] == 4 and by["api"]["success_rate"] == 0.75
    assert len(by["api"]["wilson95"]) == 2
    assert by["repo"]["sufficient_sample"] is False
    assert by["api"]["sufficient_sample"] is False             # 4 < 5 同样不足


# ---------------------------------------------------------------- 系统性判据
def _members(n, domains, days):
    return [Trace(f"m{i}", "g", domains[i % len(domains)], "d", "fail",
                  ts=days[i % len(days)]) for i in range(n)]


def test_is_systematic_three_conditions():
    assert is_systematic(_members(10, ["api", "service"], ["2026-11-01", "2026-11-05"]))
    assert not is_systematic(_members(DEFAULT_MIN_N - 1, ["api", "service"], ["d1", "d2"]))   # 样本不足
    assert not is_systematic(_members(10, ["api"], ["d1", "d2"]))                             # 单域
    assert not is_systematic(_members(10, ["api", "svc"], ["2026-11-01"]))                    # 单日(时间不稳定)


# ---------------------------------------------------------------- 聚类
def test_cluster_failures_groups_by_pattern():
    fails = []
    for i in range(6):
        fails.append(Trace(f"a{i}", "g", "api" if i % 2 else "service", "d", "fail",
                           reason="超时 timeout gateway", text="请求超时 重试失败",
                           ts="2026-11-0%d" % (i % 2 + 1)))
    for i in range(5):
        fails.append(Trace(f"b{i}", "g", "repo", "d", "fail",
                           reason="权限 denied forbidden", text="403 越权拦截",
                           ts="2026-11-0%d" % (i % 2 + 1)))
    succ = [Trace("s%d" % i, "g", "api", "d", "success", ts="2026-11-01") for i in range(3)]
    clusters = cluster_failures(fails + succ, min_cluster_size=3)
    assert clusters, "应至少产出一个簇"
    non_noise = [c for c in clusters if c["cluster_id"] != -1]
    assert non_noise, "两类文本应聚出至少一个非噪声簇"
    big = max(non_noise, key=lambda c: c["size"])
    assert big["size"] >= 3
    assert big["domains"] and big["systematic"] is False       # 簇内跨日跨域与否由构造决定
    assert isinstance(big["top_terms"], list)


def test_cluster_failures_too_few():
    assert cluster_failures([Trace("x", "g", "api", "d", "fail", reason="r")]) == []


def test_build_behavior_report_shape():
    traces = _members(9, ["api", "service"], ["2026-11-01", "2026-11-02"])
    rep = build_behavior_report(traces)
    assert rep["total_traces"] == 9 and rep["fail_traces"] == 9
    assert rep["criteria"]["min_n"] == DEFAULT_MIN_N
    assert rep["criteria"]["k_domains"] == DEFAULT_K_DOMAINS
    assert "capability_profile" in rep and "failure_clusters" in rep
