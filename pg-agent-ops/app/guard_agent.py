"""Guard Agent 守卫：心跳自检、通知服务探活、审计/通知留存清理（90天）。

- 采集断流（>3个采集周期无新指标）→ CIRCUIT_ALERT 通知；
- ding-notify 不可达 → 日志 + 通知兜底（client 直落库）；
- 留存清理每日一次：ops_audit / notify_log 超过 AUDIT_RETENTION_DAYS 删除并记录数量
  （月度归档文件由人工导出，见开发文档）。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

import requests

import db
from config import CFG
from notify import client as notify_client

log = logging.getLogger("pg_agent.guard")


def selfcheck() -> dict:
    status = {"ts": datetime.now(UTC).isoformat(), "sensor_ok": False,
              "notify_ok": False, "lock_enabled": None}
    try:
        rows = db.query(
            "SELECT EXTRACT(EPOCH FROM (NOW() - MAX(ts))) AS age FROM ops_metrics")
        age = rows[0]["age"] if rows else None
        status["sensor_ok"] = age is not None and age <= 3 * CFG.COLLECT_INTERVAL_SEC
        status["metrics_age_sec"] = float(age) if age is not None else None
        if not status["sensor_ok"]:
            notify_client.send("CIRCUIT_ALERT", "[守卫] 指标采集断流",
                               f"最近指标距今 {age} 秒，超过 {3 * CFG.COLLECT_INTERVAL_SEC} 秒阈值，"
                               "请检查 PgAgentOps 服务与数据库连通性")
    except Exception as e:
        log.error("守卫自检-采集面异常: %s", db.mask(e))
    try:
        resp = requests.get(CFG.NOTIFY_BASE_URL.rstrip("/") + "/healthz", timeout=5)
        status["notify_ok"] = resp.status_code == 200
    except Exception as e:
        log.error("守卫自检-通知服务不可达: %s", db.mask(e))
    try:
        status["lock_enabled"] = db.emergency_lock_enabled()
    except Exception as e:
        log.error("守卫自检-紧急锁读取异常: %s", db.mask(e))
    return status


def purge_retention() -> dict:
    days = str(int(CFG.AUDIT_RETENTION_DAYS))
    n_audit = db.execute(
        "DELETE FROM ops_audit WHERE audit_time < NOW() - (%s || ' days')::interval", (days,))
    n_notify = db.execute(
        "DELETE FROM notify_log WHERE created_at < NOW() - (%s || ' days')::interval", (days,))
    n_metrics = db.execute(
        "DELETE FROM ops_metrics WHERE ts < NOW() - (%s || ' days')::interval", (days,))
    n_slow = db.execute(
        "DELETE FROM ops_slow_sql WHERE captured_at < NOW() - (%s || ' days')::interval", (days,))
    result = {"audit": n_audit, "notify": n_notify, "metrics": n_metrics, "slow_sql": n_slow}
    log.info("留存清理(>%s天): %s", days, result)
    return result