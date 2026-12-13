"""Analyst 纯规则诊断测试：防抖、增量死锁、慢SQL立案、降级如实记录。"""
from app.analyst_agent import diagnose


def m(cache=99.9, cpu=10.0, mem=40.0, disk=30.0, dl=0):
    return {"cache_hit_pct": cache, "cpu_pct": cpu, "mem_pct": mem,
            "disk_pct": disk, "deadlocks": dl}


def test_no_issues_on_healthy():
    r = diagnose([m(), m(), m()], [])
    assert r["issues"] == []
    assert r["llm_used"] is False
    assert r["engine"] == "rules"


def test_cache_hit_needs_two_consecutive():
    r1 = diagnose([m(), m(), m(cache=90.0)], [])
    assert not any(i["title"] == "缓存命中率偏低" for i in r1["issues"])
    r2 = diagnose([m(), m(cache=90.0), m(cache=91.0)], [])
    hits = [i for i in r2["issues"] if i["title"] == "缓存命中率偏低"]
    assert hits and hits[0]["action_key"] == "vacuum_analyze"
    assert hits[0]["confidence"] >= 70


def test_cpu_high_consecutive():
    r = diagnose([m(cpu=90.0), m(cpu=92.0)], [])
    assert any(i["title"] == "CPU 持续高位" for i in r["issues"])


def test_deadlock_only_delta():
    r_same = diagnose([m(dl=5), m(dl=5)], [])
    assert not any("死锁" in i["title"] for i in r_same["issues"])
    r_delta = diagnose([m(dl=5), m(dl=7)], [])
    hits = [i for i in r_delta["issues"] if "死锁" in i["title"]]
    assert hits and hits[0]["evidence"]["deadlocks_delta"] == 2


def test_disk_high_suggests_clean_log():
    r = diagnose([m(disk=90.0), m(disk=91.0)], [])
    hits = [i for i in r["issues"] if i["action_key"] == "clean_pg_log"]
    assert hits


def test_slow_sql_generates_index_issue():
    slow = [{"queryid": 1, "query_text": "SELECT * FROM orders WHERE uid=$1",
             "mean_exec_ms": 2500.0, "calls": 100, "total_exec_ms": 250000.0}]
    r = diagnose([m()], slow)
    hits = [i for i in r["issues"] if i["action_key"] == "create_concurrent_index"]
    assert hits and hits[0]["confidence"] == 85
    assert hits[0]["params"] == {}  # 索引列名不臆造，留人工确认


def test_slow_sql_lower_confidence_under_2000ms():
    slow = [{"queryid": 2, "query_text": "SELECT 1", "mean_exec_ms": 800.0,
             "calls": 10, "total_exec_ms": 8000.0}]
    r = diagnose([], slow)
    assert r["issues"][0]["confidence"] == 72


def test_collect_once_decimal_serializable(monkeypatch):
    """回归：PG numeric 返回 Decimal，raw_json 序列化不得崩溃。"""
    from decimal import Decimal

    from app import sensor_agent
    captured = {}
    monkeypatch.setattr(sensor_agent, "collect_host_metrics", lambda: {"host": {"cpu_pct": 1.0}})
    monkeypatch.setattr(sensor_agent, "collect_db_metrics", lambda: {"db": {"cache_hit_pct": Decimal("99.96")}})

    def fake_execute(sql, params, returning=False):
        captured["raw_json"] = params[-1]
        return {"id": 1, "ts": "2026-11-24T00:00:00+00:00"}

    monkeypatch.setattr(sensor_agent.db, "execute", fake_execute)
    row = sensor_agent.collect_once()
    assert row["id"] == 1
    assert "99.96" in captured["raw_json"]