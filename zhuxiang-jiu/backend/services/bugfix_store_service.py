"""代码BUG及代码错误修复Agent · SQLite 影子学习底座(P0)

落库位置: <repo_root>/.trae/shadow-learn.db(设计蓝本文档指定路径),
可用 env BUGFIX_HOME 整体重定向(测试隔离用)。

为什么规则主档放 SQLite 而不是塞进 ProductVector:
    ProductVector 只有 13 个固定列, 没有承载 action/condition/priority/
    trigger_scenario 的自由字段。硬塞进 tags/cluster_id 会让语义漂移且不可查。
    因此职责切分: SQLite = 规则主档与全部审计流水(可 SQL 聚合、可回滚),
    向量库 = 只做语义去重与召回。两者以 rule_id 对齐。

三条铁规则在此层的落点:
    ① 以正确为标准  → accuracy_ledger(event='gate') 记门禁裁决, 未通过不得发布
    ② 不正确则回滚  → publish_batches.backup_path + event='rollback'
    ③ 记忆错误进化  → accuracy_ledger 全量留痕, accuracy() 聚合出正确率与错误记忆清单
"""
import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DB_RELPATH = (".trae", "shadow-learn.db")
RULES_RELPATH = (".trae", "rules")

# 规则分类枚举 —— 与设计蓝本文档提炼 Prompt 的输出契约严格一致, 不得增删
CATEGORIES = ("Security", "Performance", "Architecture", "Business_Logic", "Style")

# 规则状态机: candidate(候选区,不注入) → promoted(写入 auto-learned.md) → pruned/rolled_back
STATUS_CANDIDATE = "candidate"
STATUS_PROMOTED = "promoted"
STATUS_PRUNED = "pruned"
STATUS_ROLLED_BACK = "rolled_back"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL DEFAULT '',
  file_path TEXT NOT NULL,
  original_code TEXT NOT NULL DEFAULT '',
  context TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_learnings(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL DEFAULT '',
  file_path TEXT NOT NULL,
  type TEXT NOT NULL DEFAULT 'manual_edit',
  ai_code TEXT NOT NULL DEFAULT '',
  human_correction TEXT NOT NULL DEFAULT '',
  context TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  error TEXT NOT NULL DEFAULT '',
  rule_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rules(
  rule_id TEXT PRIMARY KEY,
  category TEXT NOT NULL DEFAULT 'Business_Logic',
  trigger_scenario TEXT NOT NULL DEFAULT '',
  bad_practice TEXT NOT NULL DEFAULT '',
  good_practice TEXT NOT NULL DEFAULT '',
  rule_statement TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0.5,
  priority INTEGER NOT NULL DEFAULT 5,
  action TEXT NOT NULL DEFAULT 'deny',
  condition_json TEXT NOT NULL DEFAULT '{}',
  depends_on_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'candidate',
  hit_count INTEGER NOT NULL DEFAULT 0,
  source_file TEXT NOT NULL DEFAULT '',
  source_type TEXT NOT NULL DEFAULT '',
  emb_backend TEXT NOT NULL DEFAULT '',
  is_synthetic INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_hit_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS publish_batches(
  batch_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  rule_count INTEGER NOT NULL DEFAULT 0,
  checksum TEXT NOT NULL DEFAULT '',
  backup_path TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'published',
  gate_ok INTEGER,
  note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS accuracy_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT '',
  event TEXT NOT NULL,
  verdict TEXT NOT NULL DEFAULT 'unknown',
  rule_id TEXT NOT NULL DEFAULT '',
  batch_id TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS arbiter_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  batch_id TEXT NOT NULL DEFAULT '',
  step TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_learnings(status);
CREATE INDEX IF NOT EXISTS idx_rules_status ON rules(status);
CREATE INDEX IF NOT EXISTS idx_ledger_event ON accuracy_ledger(event);
"""


def utcnow() -> str:
    """tz-aware ISO8601(与 core/vectordb/schema.utcnow 同口径, 拒 naive)"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def home() -> Path:
    """工作区根: env BUGFIX_HOME 优先, 否则 <repo_root>(backend 的上上级)"""
    env = os.environ.get("BUGFIX_HOME", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3]


def db_path() -> Path:
    p = home()
    for part in DB_RELPATH:
        p = p / part
    return p


def rules_dir() -> Path:
    p = home()
    for part in RULES_RELPATH:
        p = p / part
    return p


def connect() -> sqlite3.Connection:
    """每次调用新开连接(对齐蓝本 daemon 用法), 避免跨线程句柄复用

    FastAPI 端点可能跑在不同 worker 线程, sqlite3 默认 check_same_thread=True
    会直接抛错; 短连接 + 显式 commit 是最小可用且无状态残留的方案。
    """
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> str:
    """建表(幂等)。返回实际 DB 路径, 便于自检面回显"""
    conn = connect()
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return str(db_path())


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def decode_rule(row: dict) -> dict:
    """rules 表行 → 规则字典(condition/depends_on 反序列化, 布尔归一)"""
    out = dict(row)
    out["condition"] = json.loads(out.pop("condition_json", "{}") or "{}")
    out["depends_on"] = json.loads(out.pop("depends_on_json", "[]") or "[]")
    out["is_synthetic"] = bool(out.get("is_synthetic"))
    out["hit_count"] = int(out.get("hit_count") or 0)
    out["priority"] = int(out.get("priority") or 5)
    out["confidence"] = float(out.get("confidence") or 0.0)
    return out


# ---------------------------------------------------------------- 写入 API
def insert_snapshot(session_id: str, file_path: str, original_code: str,
                    context: str = "") -> int:
    now = utcnow()
    conn = connect()
    try:
        cur = conn.execute(
            "INSERT INTO ai_snapshots(session_id,file_path,original_code,context,created_at)"
            " VALUES(?,?,?,?,?)",
            (session_id, file_path, original_code, context, now))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def insert_pending(session_id: str, file_path: str, type_: str, ai_code: str,
                   human_correction: str, context: str = "") -> int:
    """全参数化写入 —— 蓝本 hook 把 $DIFF 直接拼进 SQL 字符串, 是注入面, 此处修正"""
    now = utcnow()
    conn = connect()
    try:
        cur = conn.execute(
            "INSERT INTO pending_learnings(session_id,file_path,type,ai_code,"
            "human_correction,context,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,'pending',?,?)",
            (session_id, file_path, type_, ai_code, human_correction, context, now, now))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def upsert_rule(rule: dict) -> None:
    """按 rule_id 全量覆盖写入(冲突即更新), 保证幂等重跑不产生重复档"""
    now = utcnow()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO rules(rule_id,category,trigger_scenario,bad_practice,good_practice,"
            "rule_statement,confidence,priority,action,condition_json,depends_on_json,status,"
            "hit_count,source_file,source_type,emb_backend,is_synthetic,created_at,updated_at,"
            "last_hit_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(rule_id) DO UPDATE SET category=excluded.category,"
            "trigger_scenario=excluded.trigger_scenario,bad_practice=excluded.bad_practice,"
            "good_practice=excluded.good_practice,rule_statement=excluded.rule_statement,"
            "confidence=excluded.confidence,priority=excluded.priority,action=excluded.action,"
            "condition_json=excluded.condition_json,depends_on_json=excluded.depends_on_json,"
            "status=excluded.status,emb_backend=excluded.emb_backend,"
            "is_synthetic=excluded.is_synthetic,updated_at=excluded.updated_at",
            (rule["rule_id"], rule.get("category", "Business_Logic"),
             rule.get("trigger_scenario", ""), rule.get("bad_practice", ""),
             rule.get("good_practice", ""), rule["rule_statement"],
             float(rule.get("confidence", 0.5)), int(rule.get("priority", 5)),
             rule.get("action", "deny"),
             json.dumps(rule.get("condition") or {}, ensure_ascii=False, sort_keys=True),
             json.dumps(rule.get("depends_on") or [], ensure_ascii=False),
             rule.get("status", STATUS_CANDIDATE), int(rule.get("hit_count", 0)),
             rule.get("source_file", ""), rule.get("source_type", ""),
             rule.get("emb_backend", ""), int(bool(rule.get("is_synthetic", True))),
             now, now, rule.get("last_hit_at", "")))
        conn.commit()
    finally:
        conn.close()


def ledger(event: str, verdict: str = "unknown", scope: str = "",
           rule_id: str = "", batch_id: str = "", detail: str = "") -> None:
    """准确率台账: 一切"对/错"判定都必须在此留痕, 否则进化无从度量"""
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO accuracy_ledger(ts,scope,event,verdict,rule_id,batch_id,detail)"
            " VALUES(?,?,?,?,?,?,?)",
            (utcnow(), scope, event, verdict, rule_id, batch_id, detail[:2000]))
        conn.commit()
    finally:
        conn.close()


def log_arbiter(batch_id: str, step: str, message: str) -> None:
    conn = connect()
    try:
        conn.execute("INSERT INTO arbiter_log(ts,batch_id,step,message) VALUES(?,?,?,?)",
                     (utcnow(), batch_id, step, message[:2000]))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 读取 API
def list_pending(status: str = "pending", limit: int = 50) -> list[dict]:
    conn = connect()
    try:
        if status:
            return _rows(conn.execute(
                "SELECT * FROM pending_learnings WHERE status=? ORDER BY id LIMIT ?",
                (status, int(limit))))
        return _rows(conn.execute(
            "SELECT * FROM pending_learnings ORDER BY id DESC LIMIT ?", (int(limit),)))
    finally:
        conn.close()


def pending_counts() -> dict:
    conn = connect()
    try:
        out = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM pending_learnings GROUP BY status")}
        out["total"] = sum(out.values())
        return out
    finally:
        conn.close()


def mark_pending(task_id: int, status: str, error: str = "", rule_id: str = "") -> None:
    conn = connect()
    try:
        conn.execute(
            "UPDATE pending_learnings SET status=?, error=?, rule_id=?, updated_at=? WHERE id=?",
            (status, error[:2000], rule_id, utcnow(), int(task_id)))
        conn.commit()
    finally:
        conn.close()


def get_rule(rule_id: str) -> dict | None:
    conn = connect()
    try:
        cur = conn.execute("SELECT * FROM rules WHERE rule_id=?", (rule_id,))
        row = cur.fetchone()
        return decode_rule(dict(row)) if row else None
    finally:
        conn.close()


def list_rules(status: str = "", category: str = "", limit: int = 500) -> list[dict]:
    sql = "SELECT * FROM rules"
    cond, args = [], []
    if status:
        cond.append("status=?")
        args.append(status)
    if category:
        cond.append("category=?")
        args.append(category)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY priority DESC, hit_count DESC, rule_id LIMIT ?"
    args.append(int(limit))
    conn = connect()
    try:
        return [decode_rule(r) for r in _rows(conn.execute(sql, args))]
    finally:
        conn.close()


def bump_hit(rule_id: str) -> int:
    """命中打点 +1, 返回新的 hit_count(晋升判定的唯一依据)"""
    conn = connect()
    try:
        conn.execute("UPDATE rules SET hit_count=hit_count+1, last_hit_at=?, updated_at=?"
                     " WHERE rule_id=?", (utcnow(), utcnow(), rule_id))
        conn.commit()
        cur = conn.execute("SELECT hit_count FROM rules WHERE rule_id=?", (rule_id,))
        row = cur.fetchone()
        return int(row["hit_count"]) if row else 0
    finally:
        conn.close()


def set_status(rule_ids: list[str], status: str) -> int:
    if not rule_ids:
        return 0
    marks = ",".join("?" * len(rule_ids))
    conn = connect()
    try:
        cur = conn.execute(f"UPDATE rules SET status=?, updated_at=? WHERE rule_id IN ({marks})",
                           [status, utcnow(), *rule_ids])
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


def insert_batch(batch: dict) -> None:
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO publish_batches(batch_id,created_at,rule_count,checksum,backup_path,"
            "status,gate_ok,note) VALUES(?,?,?,?,?,?,?,?)",
            (batch["batch_id"], utcnow(), int(batch.get("rule_count", 0)),
             batch.get("checksum", ""), batch.get("backup_path", ""),
             batch.get("status", "published"),
             None if batch.get("gate_ok") is None else int(bool(batch["gate_ok"])),
             batch.get("note", "")))
        conn.commit()
    finally:
        conn.close()


def list_batches(limit: int = 50) -> list[dict]:
    conn = connect()
    try:
        return _rows(conn.execute(
            # rowid DESC 是必需的次级排序键: created_at 只有秒级精度, 同一秒内
            # 连续两次发布会打平, 单靠 created_at DESC 时 SQLite 按扫描顺序(rowid 升)
            # 返回, 于是"最新批次"拿到的是较旧那条 —— 回滚会还原错的备份。
            "SELECT * FROM publish_batches ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (int(limit),)))
    finally:
        conn.close()


def latest_batch(status: str = "published") -> dict | None:
    conn = connect()
    try:
        cur = conn.execute(
            "SELECT * FROM publish_batches WHERE status=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (status,))
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_batch_status(batch_id: str, status: str, note: str = "") -> None:
    conn = connect()
    try:
        conn.execute("UPDATE publish_batches SET status=?, note=? WHERE batch_id=?",
                     (status, note[:2000], batch_id))
        conn.commit()
    finally:
        conn.close()


def list_ledger(event: str = "", limit: int = 200) -> list[dict]:
    conn = connect()
    try:
        if event:
            return _rows(conn.execute(
                "SELECT * FROM accuracy_ledger WHERE event=? ORDER BY id DESC LIMIT ?",
                (event, int(limit))))
        return _rows(conn.execute(
            "SELECT * FROM accuracy_ledger ORDER BY id DESC LIMIT ?", (int(limit),)))
    finally:
        conn.close()


def list_arbiter_log(batch_id: str = "", limit: int = 200) -> list[dict]:
    conn = connect()
    try:
        if batch_id:
            return _rows(conn.execute(
                "SELECT * FROM arbiter_log WHERE batch_id=? ORDER BY id DESC LIMIT ?",
                (batch_id, int(limit))))
        return _rows(conn.execute(
            "SELECT * FROM arbiter_log ORDER BY id DESC LIMIT ?", (int(limit),)))
    finally:
        conn.close()


def rule_stats() -> dict:
    conn = connect()
    try:
        by_status = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM rules GROUP BY status")}
        by_cat = {r["category"]: r["n"] for r in conn.execute(
            "SELECT category, COUNT(*) AS n FROM rules GROUP BY category")}
        agg = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(AVG(confidence),0) AS avg_conf,"
            " COALESCE(SUM(hit_count),0) AS hits FROM rules").fetchone()
        return {
            "total": int(agg["n"] or 0),
            "by_status": by_status,
            "by_category": by_cat,
            "avg_confidence": round(float(agg["avg_conf"] or 0.0), 4),
            "total_hits": int(agg["hits"] or 0),
        }
    finally:
        conn.close()
