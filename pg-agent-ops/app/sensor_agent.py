"""Sensor Agent 感知：主机指标（CIM，语言无关）+ PG 只读指标 + 慢SQL快照。

- 主机指标每 60s（主循环调度），只读不抢占业务资源；
- 慢SQL每 5min 从业务库 pg_stat_statements 取 mean>阈值 Top20；
- 全部落 ops_metrics / ops_slow_sql，失败如实记日志不伪造数据。
"""
from __future__ import annotations

import json
import logging
import subprocess

import db
from config import BASE_DIR, CFG

log = logging.getLogger("pg_agent.sensor")

HOST_METRICS_PS1 = BASE_DIR / "scripts" / "host_metrics.ps1"

_DB_METRICS_SQL = """
SELECT
  (SELECT ROUND(100.0 * SUM(blks_hit) / NULLIF(SUM(blks_hit + blks_read), 0), 2)
     FROM pg_stat_database)                          AS cache_hit_pct,
  (SELECT COUNT(*) FROM pg_stat_activity)            AS connections,
  (SELECT COUNT(*) FROM pg_stat_activity
    WHERE state = 'active' AND pid <> pg_backend_pid()) AS active_queries,
  (SELECT COALESCE(SUM(deadlocks), 0) FROM pg_stat_database)  AS deadlocks,
  (SELECT COALESCE(SUM(temp_files), 0) FROM pg_stat_database) AS temp_files
"""

_SLOW_SQL = """
SELECT s.queryid,
       d.datname  AS db_name,
       r.rolname  AS username,
       s.query    AS query_text,
       s.calls,
       s.mean_exec_time  AS mean_exec_ms,
       s.total_exec_time AS total_exec_ms,
       s.rows::float / NULLIF(s.calls, 0) AS rows_avg
FROM pg_stat_statements s
JOIN pg_database d ON d.oid = s.dbid
JOIN pg_roles r ON r.oid = s.userid
WHERE s.mean_exec_time > %s AND s.calls > 0
ORDER BY s.total_exec_time DESC
LIMIT 20
"""


def collect_host_metrics(timeout_sec: int = 30) -> dict:
    """PowerShell CIM 采集，输出单行 JSON。失败抛异常由调用方记录。"""
    proc = subprocess.run(
        # -ExecutionPolicy Bypass：服务以 LocalSystem 运行时默认 Restricted 会拒绝执行 .ps1
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(HOST_METRICS_PS1)],
        capture_output=True, text=True, timeout=timeout_sec,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"host_metrics.ps1 rc={proc.returncode}: {db.mask(proc.stderr[:300])}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def collect_db_metrics() -> dict:
    rows = db.query(_DB_METRICS_SQL, busy=True, readonly=True)
    return rows[0] if rows else {}


def collect_once() -> dict | None:
    """一次完整采集：主机 + PG 指标合并落库。返回落库行（失败返回 None）。"""
    host, pgm = {}, {}
    errors = []
    try:
        host = collect_host_metrics()
    except Exception as e:
        errors.append(f"host: {db.mask(e)}")
        log.error("主机指标采集失败: %s", db.mask(e))
    try:
        pgm = collect_db_metrics()
    except Exception as e:
        errors.append(f"pg: {db.mask(e)}")
        log.error("PG指标采集失败: %s", db.mask(e))
    if not host and not pgm:
        return None  # 双通道全失败：不落伪造行
    raw = {"host": host, "pg": pgm, "errors": errors}
    row = db.execute(
        """INSERT INTO ops_metrics
           (cpu_pct, mem_pct, disk_pct, connections, active_queries,
            cache_hit_pct, deadlocks, temp_files, raw_json)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id, ts""",
        (host.get("cpu_pct"), host.get("mem_pct"), host.get("disk_pct"),
         pgm.get("connections"), pgm.get("active_queries"),
         pgm.get("cache_hit_pct"), pgm.get("deadlocks"), pgm.get("temp_files"),
         json.dumps(raw, ensure_ascii=False, default=str)),
        returning=True,
    )
    return row


def collect_slow_sql() -> int:
    rows = db.query(_SLOW_SQL, (CFG.SLOW_SQL_MEAN_MS,), busy=True, readonly=True)
    if not rows:
        return 0
    return db.executemany(
        """INSERT INTO ops_slow_sql
           (queryid, db_name, username, query_text, calls,
            mean_exec_ms, total_exec_ms, rows_avg)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        [(r["queryid"], r["db_name"], r["username"], r["query_text"], r["calls"],
          r["mean_exec_ms"], r["total_exec_ms"], r["rows_avg"]) for r in rows],
    )


def latest_metrics() -> dict | None:
    rows = db.query("SELECT * FROM ops_metrics ORDER BY ts DESC LIMIT 1")
    return rows[0] if rows else None


def resource_ok(metrics: dict | None) -> bool:
    """§4.3 第七因子：cpu>上限 或 mem>上限 视为不宜重型动作。缺数据 fail-closed 返回 False。"""
    if not metrics:
        return False
    cpu, mem = metrics.get("cpu_pct"), metrics.get("mem_pct")
    if cpu is None or mem is None:
        return False
    return cpu <= CFG.CPU_HEAVY_LIMIT and mem <= CFG.MEM_HEAVY_LIMIT