"""数据库访问：psycopg2 + 参数绑定（禁止 SQL 字符串拼接值）；日志脱敏。"""
from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager

import psycopg2
import psycopg2.extras

from config import CFG

log = logging.getLogger("pg_agent.db")

_MASK_PATTERNS = [
    (re.compile(r"(?i)(password|passwd|pass|secret|token|api_key|apikey)\s*[=:]\s*\S+"), r"\1=<MASKED>"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "<PHONE>"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?![\dXx])"), "<IDCARD>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<EMAIL>"),
]


def mask(text: str) -> str:
    """日志脱敏：密钥/手机号/身份证/邮箱掩码后才允许写日志。"""
    s = str(text)
    for pat, repl in _MASK_PATTERNS:
        s = pat.sub(repl, s)
    return s


def _conn_kwargs(busy: bool) -> dict:
    if busy:
        kw = dict(host=CFG.PG_BUSY_HOST, port=CFG.PG_BUSY_PORT, dbname=CFG.PG_BUSY_DB,
                  user=CFG.PG_BUSY_USER, password=CFG.PG_BUSY_PASS)
    else:
        kw = dict(host=CFG.PG_OPS_HOST, port=CFG.PG_OPS_PORT, dbname=CFG.PG_OPS_DB,
                  user=CFG.PG_OPS_USER, password=CFG.PG_OPS_PASS)
    kw["connect_timeout"] = 10
    return kw


@contextmanager
def get_conn(busy: bool = False, readonly: bool = False):
    conn = psycopg2.connect(**_conn_kwargs(busy))
    try:
        if readonly:
            conn.set_session(readonly=True, autocommit=False)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query(sql: str, params: tuple | list | None = None, busy: bool = False,
          readonly: bool = True, timeout_ms: int = 15000) -> list[dict]:
    """只读查询默认带语句超时，避免与业务争抢资源。"""
    with get_conn(busy=busy, readonly=readonly) as conn, \
            conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SET LOCAL statement_timeout = %s", (timeout_ms,))
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def execute(sql: str, params: tuple | list | None = None, returning: bool = False):
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        if returning:
            row = cur.fetchone()
            return dict(row) if row else None
        return cur.rowcount


def executemany(sql: str, rows: list[tuple]) -> int:
    if not rows:
        return 0
    with get_conn() as conn, conn.cursor() as cur:
        psycopg2.extras.execute_batch(cur, sql, rows)
        return len(rows)


def audit_insert(action_key: str, action_name: str, risk_level: str, autonomy_upper: str,
                 confidence: int | None, runbook: dict | None, route_result: str | None) -> int:
    row = execute(
        """INSERT INTO ops_audit
           (action_key, action_name, risk_level, autonomy_upper, confidence,
            runbook_content, route_result, human_decision, execute_result, is_false_alert)
           VALUES (%s,%s,%s,%s,%s,%s,%s,'none','skip',NULL) RETURNING id""",
        (action_key, action_name, risk_level, autonomy_upper, confidence,
         json.dumps(runbook, ensure_ascii=False, default=str) if runbook else None, route_result),
        returning=True,
    )
    return int(row["id"])


def audit_update(audit_id: int, **fields) -> None:
    allowed = {"human_decision", "reject_reason", "execute_result", "is_false_alert",
               "route_result", "tags"}
    sets, params = [], []
    for k, v in fields.items():
        if k not in allowed:
            raise ValueError(f"非法审计字段: {k}")
        sets.append(f"{k} = %s")
        params.append(json.dumps(v, ensure_ascii=False) if k == "tags" and isinstance(v, dict) else v)
    if not sets:
        return
    params.append(audit_id)
    execute(f"UPDATE ops_audit SET {', '.join(sets)} WHERE id = %s", tuple(params))


def recent_fail_count(action_key: str, window_min: int) -> int:
    rows = query(
        """SELECT COUNT(*) AS fail_cnt FROM ops_audit
           WHERE action_key = %s AND audit_time >= NOW() - (%s || ' minutes')::interval
             AND execute_result = 'fail'""",
        (action_key, str(int(window_min))), readonly=True,
    )
    return int(rows[0]["fail_cnt"]) if rows else 0


def emergency_lock_enabled() -> bool:
    """fail-closed：读不到配置视为锁开启（强制 L0）。"""
    try:
        rows = query("SELECT value FROM ops_config WHERE key = 'emergency_lock'")
        if not rows:
            return True
        return str(rows[0]["value"]).lower() == "true"
    except Exception as e:
        log.error("读取紧急锁失败，按开启处理(fail-closed): %s", mask(e))
        return True