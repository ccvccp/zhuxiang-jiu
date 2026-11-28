"""PG 运维自治回路 · 落库与台账底座(pgops 全链路的唯一持久层)

职责边界
------------------------------------------------------------------
    sensor / analyst / planner / executor / review / notify 六个服务各自只负责
    「算」, 一律不碰存储; 本服务只负责「把算出来的行变成可查、可聚合、可追溯
    的行」。上层换实现不影响本层, 本层换后端(PG 可选写路径)不影响上层。

七张表(蓝本《将传统的 Postg...》ops_* 表的本地 sqlite 复刻)
------------------------------------------------------------------
    ops_metrics   Sensor 采集的指标时序(列名与蓝本 L187-194 对齐, tags JSONB → tags_json)
    ops_slow_sql  慢 SQL 快照(蓝本 L198-207), queryid 为主键的一半 ⇒ 同一快照幂等
    ops_knowledge Librarian 的知识库(蓝本 L212-219)。**embedding vector(1536) 换成
                  hash_embed 摘要列**: 本机无 pgvector 也无任何向量服务, 伪造 1536 维
                  随机数塞进索引比留空危害大得多(它会以"看起来有向量"的姿态参与近邻
                  检索)。改用 bugfix_embed_service.embed_text 的零 key 向量, 并把
                  backend tag 一并存下 —— 降级(hash)与真模型(flag)在数据里可区分。
    ops_report    日报/巡检报告(蓝本 L223-227), send_status 由 notify 侧回写
    ops_audit     人工审批台账(蓝本 L867-883)。**runbook_id UNIQUE** 是量化准入的
                  前提: L0→L1 要求 min_sample=10 个样本, 重复 runbook 会把样本数
                  灌水, 于是"挣来的档位"变成"刷出来的档位"。
    ops_config    运行期配置(蓝本 L2417-2423 只播种了 emergency_lock 一项)。本层
                  播种 8 个策略旋钮(见 _SEED_CONFIG), OPA 的 data.config.* 全部从
                  这里拉; 任一旋钮缺失/不可解析 ⇒ policy_config 记 degraded ⇒
                  配置判"不可信" ⇒ 全档压回 L0(fail-closed)。
    notify_log    **蓝本只引用(L2416/2477/2680/2795)却从未给 DDL** ⇒ 本层自行设计。
                  按用户裁定④: notify_log 是不可丢的审计真值, 转发 message_service
                  只是它的下游动作, 转发失败只降级、不影响台账落盘。

为什么 sqlite 是主库而不是 PG
------------------------------------------------------------------
    本机 backend 零 PG 驱动(psycopg/psycopg2 实测都没装), PG 也可能整体不可用 ——
    而"PG 不可用"恰恰是本回路最该记录的事件。若台账本身依赖 PG, 就会在最需要留痕
    的时刻失声。故 sqlite 为唯一真值, PG 只是**可选的第二写路径**(四态上报)。

主键策略(与幂等性直接相关)
------------------------------------------------------------------
    全部用 sha256 内容键(64 位 hex, 恰好等于 PG VARCHAR(64) 上限):
        ops_metrics.id   = sha256(collect_time|metric_name|source|tags_json)
        ops_slow_sql.id  = sha256(snap_time|queryid)
        ops_knowledge.id = sha256(category|title|content)
        ops_report.id    = sha256(report_time)
        ops_audit.audit_id     = sha256(runbook_id)
        notify_log.notify_id   = sha256(created_at|notify_type|channel|target|runbook_id)
    重跑一次采集/一次巡检不产生重复行 ⇒ ON CONFLICT DO UPDATE 天然幂等。
    用 sha256 而非 md5/sha1: 安全硬规则⑥禁止弱哈希, 内容键虽非安全用途, 但没必要
    为省几十字节留一条需要豁免说明的口子。

PG 写路径(fail-closed, 四态)
------------------------------------------------------------------
    DSN 只从 env PGOPS_PG_DSN 取, 代码里不写任何默认连接串(安全硬规则②)。
    驱动按 psycopg → psycopg2 顺序探测。状态机:
        PG_DISABLED     未配 DSN 或显式关闭(常态, 不是故障)
        PG_UNAVAILABLE  配了 DSN 但驱动缺失
        PG_OK           写入成功
        PG_ERROR        连接/写入报错
    任何非 OK 都只记 store_ledger, **绝不向上抛** —— 落库降级不得让运维请求失败。
    异常消息只取类名 + 截断文本, 不外泄 DSN(硬规则⑩)。

红线对齐
------------------------------------------------------------------
    ① 原始二进制/敏感数据不进 Prompt、不出对外视图: 慢 SQL 文本入库前经
       redact_query() 截断 + 字面量掩码, 通知正文经 notify 侧脱敏。
    ② 不允许静默失败: 一切降级都进 store_ledger(event=pg_skip/error), 观测面
       GET /api/pgops/ledger 可查。
    ③ 关键字段任何路径非空: 无内容的字符串列一律 NOT NULL DEFAULT '' 而非 NULL,
       无内容填 "none"(见 record_notify 的 content 兜底)。
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

DB_RELPATH = (".trae", "pgops.db")

_ENV_HOME = "PGOPS_HOME"
_ENV_PG_DSN = "PGOPS_PG_DSN"
_ENV_PG_ENABLED = "PGOPS_PG_ENABLED"

# ---------------------------------------------------------------- 事件与状态枚举
EVENT_METRIC = "metric"
EVENT_SLOW_SQL = "slow_sql"
EVENT_KNOWLEDGE = "knowledge"
EVENT_REPORT = "report"
EVENT_AUDIT = "audit"
EVENT_CONFIG = "config"
EVENT_NOTIFY = "notify"
EVENT_PG_WRITE = "pg_write"
EVENT_PG_SKIP = "pg_skip"
EVENT_EXECUTE = "execute"   # Executor 每次真实执行留痕; 熔断计数只认这一类
EVENT_ERROR = "error"
# Alertmanager 回调留痕(routes/pgops_routes.py 的 /api/alert/webhook 唯一使用方)。
# verdict 恒为 unknown: 收到一条告警既不是"正确"也不是"不正确", 伪造门禁语义会
# 同时污染 recent_fail_count 的熔断计数与 Review 的准确率分母。
EVENT_ALERT = "alert"

PG_DISABLED = "disabled"        # 未配 DSN 或显式关闭(常态, 不是故障)
PG_UNAVAILABLE = "unavailable"  # 配了 DSN 但驱动缺失/连不上
PG_OK = "ok"
PG_ERROR = "error"

# 人工审批的四种决定(ops_audit.human_decision)。pending 是初始态, 观测面按此
# 过滤"待审批队列"。approved_rejected 之外的值一律在入口白名单校验时挡掉。
DECISION_PENDING = "pending"
DECISION_APPROVED = "approved"
DECISION_REJECTED = "rejected"
DECISION_FALSE_ALERT = "false_alert"
DECISIONS = (DECISION_PENDING, DECISION_APPROVED,
             DECISION_REJECTED, DECISION_FALSE_ALERT)

# 通知投递状态机(notify_log.status)。台账先落 pending, 转发结果只回写不新增行。
NOTIFY_PENDING = "pending"
NOTIFY_FORWARDED = "forwarded"
NOTIFY_DEGRADED = "degraded"
NOTIFY_FAILED = "failed"
NOTIFY_STATUSES = (NOTIFY_PENDING, NOTIFY_FORWARDED, NOTIFY_DEGRADED, NOTIFY_FAILED)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_metrics(
  id TEXT PRIMARY KEY,
  collect_time TEXT NOT NULL,
  metric_name TEXT NOT NULL,
  metric_value REAL NOT NULL DEFAULT 0,
  tags_json TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL DEFAULT '',
  pg_synced INTEGER NOT NULL DEFAULT 0,
  pg_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ops_slow_sql(
  id TEXT PRIMARY KEY,
  snap_time TEXT NOT NULL,
  queryid TEXT NOT NULL,
  db_name TEXT NOT NULL DEFAULT '',
  query TEXT NOT NULL DEFAULT 'none',
  calls INTEGER NOT NULL DEFAULT 0,
  total_time REAL NOT NULL DEFAULT 0,
  mean_time REAL NOT NULL DEFAULT 0,
  rows INTEGER NOT NULL DEFAULT 0,
  shared_blks_hit INTEGER NOT NULL DEFAULT 0,
  shared_blks_read INTEGER NOT NULL DEFAULT 0,
  pg_synced INTEGER NOT NULL DEFAULT 0,
  pg_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ops_knowledge(
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT 'none',
  category TEXT NOT NULL DEFAULT 'general',
  embed_backend TEXT NOT NULL DEFAULT 'none',
  embed_dim INTEGER NOT NULL DEFAULT 0,
  embed_json TEXT NOT NULL DEFAULT '[]',
  degraded INTEGER NOT NULL DEFAULT 0,
  create_time TEXT NOT NULL,
  pg_synced INTEGER NOT NULL DEFAULT 0,
  pg_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ops_report(
  id TEXT PRIMARY KEY,
  report_time TEXT NOT NULL,
  report_markdown TEXT NOT NULL DEFAULT 'none',
  send_status TEXT NOT NULL DEFAULT 'pending',
  risk_summary_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  pg_synced INTEGER NOT NULL DEFAULT 0,
  pg_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ops_audit(
  audit_id TEXT PRIMARY KEY,
  runbook_id TEXT NOT NULL UNIQUE,
  action_key TEXT NOT NULL,
  action_name TEXT NOT NULL DEFAULT '',
  confidence REAL NOT NULL DEFAULT 0,
  risk_level TEXT NOT NULL DEFAULT 'low',
  autonomy_upper TEXT NOT NULL DEFAULT 'L0',
  human_decision TEXT NOT NULL DEFAULT 'pending',
  execute_result TEXT NOT NULL DEFAULT '',
  is_false_alert INTEGER NOT NULL DEFAULT 0,
  suggestion_text TEXT NOT NULL DEFAULT 'none',
  create_time TEXT NOT NULL,
  audit_time TEXT NOT NULL DEFAULT '',
  pg_synced INTEGER NOT NULL DEFAULT 0,
  pg_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ops_config(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL DEFAULT '',
  remark TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  updated_by TEXT NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS notify_log(
  notify_id TEXT PRIMARY KEY,
  notify_type TEXT NOT NULL,
  channel TEXT NOT NULL DEFAULT 'admin',
  target TEXT NOT NULL DEFAULT 'admin',
  title TEXT NOT NULL DEFAULT 'none',
  content TEXT NOT NULL DEFAULT 'none',
  status TEXT NOT NULL DEFAULT 'pending',
  runbook_id TEXT NOT NULL DEFAULT '',
  degraded_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  forwarded_at TEXT NOT NULL DEFAULT '',
  pg_synced INTEGER NOT NULL DEFAULT 0,
  pg_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS store_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT '',
  event TEXT NOT NULL,
  verdict TEXT NOT NULL DEFAULT 'unknown',
  ref_id TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_om_collect_time ON ops_metrics(collect_time);
CREATE INDEX IF NOT EXISTS idx_om_metric_name ON ops_metrics(metric_name);
CREATE INDEX IF NOT EXISTS idx_os_snap_time ON ops_slow_sql(snap_time);
CREATE INDEX IF NOT EXISTS idx_os_queryid ON ops_slow_sql(queryid);
CREATE INDEX IF NOT EXISTS idx_ok_category ON ops_knowledge(category);
CREATE INDEX IF NOT EXISTS idx_or_report_time ON ops_report(report_time);
CREATE INDEX IF NOT EXISTS idx_oa_action_key ON ops_audit(action_key);
CREATE INDEX IF NOT EXISTS idx_oa_audit_time ON ops_audit(audit_time);
CREATE INDEX IF NOT EXISTS idx_oa_decision ON ops_audit(human_decision);
CREATE INDEX IF NOT EXISTS idx_nl_created_at ON notify_log(created_at);
CREATE INDEX IF NOT EXISTS idx_nl_status ON notify_log(status);
CREATE INDEX IF NOT EXISTS idx_sl_event ON store_ledger(event);
"""

# 初始配置: 蓝本 L2423 只 INSERT 了 emergency_lock 一项, 其余阈值/时间窗散落在 rego
# 的字面量里。**本层把 8 个策略旋钮全部播种进 ops_config**, 理由不是"好看":
#   ① policy_config() 的 complete = not degraded, 而每个缺失键都会记一条
#      "{key}_missing=>default(N)"。只播种 1 项 ⇒ complete 恒为 False ⇒ 档位评审
#      永远拿不到"配置可信"的结论, L1/L2 打不开 —— 这是最隐蔽的一种 fail-closed 误伤。
#   ② rego 的 cfg_complete 只看 data.config 里字段在不在(Python 注入时总带 default),
#      于是 rego 说"完整"而 Python 说"不完整", 两套完整性判定漂移。播种后二者收敛。
#   ③ 旋钮必须对运维**可见可改**。只活在 Python 常量里的阈值, 等于"配置错了但看起来
#      在运行"(见 policy_config 的语义自检注释)。播种后 GET /api/pgops/config 直接看到。
# 播种用 ON CONFLICT DO NOTHING ⇒ 人工改过的值不会被重启覆盖。
# emergency_lock 必须是**布尔字符串**: policy 层解析成 bool 注入 data.config,
# 解析不出来即判配置不可信 ⇒ 全档压回 L0(见 autonomy_shared.rego 的 cfg_complete)。
_SEED_CONFIG = (
    ("emergency_lock", "false", "全局紧急锁 true/false: true 时任何档位都不得自动执行"),
    ("l1_confidence_min", "70", "L1(人工审批)最低置信分 0-100"),
    ("l2_confidence_min", "80", "L2(维护窗内自动执行)最低置信分 0-100"),
    ("peak_hour_start", "9", "业务高峰窗口起始小时(本地时间, 0-23)"),
    ("peak_hour_end", "21", "业务高峰窗口结束小时(本地时间, 1-24, 须 > start)"),
    ("maintain_hour_start", "2", "维护窗口起始小时(本地时间, 0-23)"),
    ("maintain_hour_end", "4", "维护窗口结束小时(本地时间, 1-24, 须 > start)"),
    ("max_consec_fail", "3", "同一 action_key 连续失败熔断阈值(正整数)"),
)


def utcnow() -> str:
    """tz-aware ISO8601(与 document_store_service.utcnow 同口径, 拒 naive)"""
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 连接与建表
def home() -> Path:
    """工作区根: env PGOPS_HOME 优先(测试隔离), 否则 repo_root(backend 上上级)"""
    env = os.environ.get(_ENV_HOME, "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3]


def db_path() -> Path:
    p = home()
    for part in DB_RELPATH:
        p = p / part
    return p


def connect() -> sqlite3.Connection:
    """每次新开短连接: 观测面端点跑在线程池不同 worker, sqlite3 默认
    check_same_thread=True 会直接抛错; 短连接 + 显式 commit 无状态残留。
    """
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> str:
    """建表(幂等) + 播种配置(幂等)。返回实际 DB 路径便于观测面回显。"""
    conn = connect()
    try:
        conn.executescript(_SCHEMA)
        for key, value, remark in _SEED_CONFIG:
            conn.execute(
                "INSERT INTO ops_config(key,value,remark,updated_at,updated_by)"
                " VALUES(?,?,?,?,?) ON CONFLICT(key) DO NOTHING",
                (key, value, remark, utcnow(), "system"))
        conn.commit()
    finally:
        conn.close()
    return str(db_path())


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------- 台账(永不抛)
_LEDGER_SQL = ("INSERT INTO store_ledger(ts,scope,event,verdict,ref_id,detail)"
               " VALUES(?,?,?,?,?,?)")


def _ledger_insert(params: tuple) -> None:
    conn = connect()
    try:
        conn.execute(_LEDGER_SQL, params)
        conn.commit()
    finally:
        conn.close()


def ledger(event: str, verdict: str = "unknown", scope: str = "",
           ref_id: str = "", detail: str = "") -> None:
    """流水: 一切降级都必须在此留痕(红线②不允许静默失败的存储侧落点)

    本函数**自身不得抛异常**: 它是各 record_* 的错误处理器, 若连它都抛, "永不抛
    异常"契约即破。document_store 冒烟实测踩过同一个坑: 表尚未建 → 写入失败 →
    转调 ledger 记账 → ledger 也 "no such table" → 真实失败原因被二次异常掩盖。
    故首次失败即补建表重试一次, 仍失败只写日志。
    """
    params = (utcnow(), scope, event, verdict, ref_id, detail[:2000])
    try:
        _ledger_insert(params)
    except Exception:
        try:
            init_db()
            _ledger_insert(params)
        except Exception as e:
            logger.warning("pgops_store ledger 写入失败(%s/%s): %s", event, scope, e)


# ---------------------------------------------------------------- 内容键与脱敏
def content_key(*parts: object) -> str:
    """确定性主键: 同一逻辑行 ⇒ 同一 id(sha256 hex 恰 64 字符), 重跑天然幂等"""
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _dumps(value: object, fallback: str) -> str:
    """安全 JSON 序列化: 传进来的不是 dict/list 或不可序列化时落 fallback,
    绝不抛异常(红线③: 关键字段任何路径非空, 坏数据也要有个可查的落点)。
    """
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception as e:
        logger.warning("pgops_store json 序列化失败, 落 %s: %s", fallback, e)
        return fallback


_LIT_NUM = re.compile(r"\b\d+(?:\.\d+)?\b")
_LIT_STR = re.compile(r"'(?:[^']|'')*'")
MAX_QUERY_LEN = 1200


def redact_query(sql: str) -> str:
    """慢 SQL 文本入库前的确定性脱敏 + 截断(红线①)

    pg_stat_statements 给的本就是 normalized query(参数已被 $1 占位), 但蓝本
    L200 直接把 query 原文入库, 而**某些视图/日志采集路径拿到的是带字面量的
    原始 SQL**(例如 pg_stat_activity.query), 里面可能夹着手机号、身份证、口令。
    故这里做两件事: ① 字符串字面量与纯数字一律替换成 ?(掩码优先于可读性);
    ② 截断到 MAX_QUERY_LEN, 避免一条几十 KB 的 INSERT 灌爆观测面响应。
    掩码后若为空串则填 "none"(红线③)。
    """
    text = "" if sql is None else str(sql)
    if not text.strip():
        return "none"
    masked = _LIT_STR.sub("?", text)
    masked = _LIT_NUM.sub("?", masked)
    masked = " ".join(masked.split())
    if len(masked) > MAX_QUERY_LEN:
        masked = masked[:MAX_QUERY_LEN] + "...[truncated]"
    return masked or "none"


# ---------------------------------------------------------------- 配置(ops_config)
# OPA data.config.* 的默认值。这些数字不是随手填的:
#   l1/l2_confidence_min = 70/80  蓝本 L1843-1844「L1 需 ≥70, L2 需 ≥80」,
#                                 与置信分档(≥85 高 / 60-84 中 / <60 低)配套;
#   maintain 2-4               用户裁定① 的维护窗口(本地时间口径);
#   peak 9-21                  业务高峰, 高峰期连 L2 的时间条件都不满足;
#   max_consec_fail = 3        连续失败 3 次即熔断(蓝本 L2111 的口径)。
# 注意 rego 侧另有一套「配置根本没注入」时的兜底默认(101 / 0 / [0,24) / [-1,-2)),
# 那一套比这里保守得多 —— 两层默认互不替代, 缺任何一层都会滑向"看起来能自动执行"。
DEFAULT_POLICY_CONFIG = {
    "emergency_lock": False,
    "l1_confidence_min": 70,
    "l2_confidence_min": 80,
    "peak_hour_start": 9,
    "peak_hour_end": 21,
    "maintain_hour_start": 2,
    "maintain_hour_end": 4,
    "max_consec_fail": 3,
}

_BOOL_TRUE = ("true", "1", "yes", "on", "t")
_BOOL_FALSE = ("false", "0", "no", "off", "f")
_INT_KEYS = ("l1_confidence_min", "l2_confidence_min", "peak_hour_start",
             "peak_hour_end", "maintain_hour_start", "maintain_hour_end",
             "max_consec_fail")


def get_config(key: str, default: str = "") -> str:
    """读单个配置项。表不存在/查不到一律返回 default, 不抛(排障期也要能读)。"""
    conn = connect()
    try:
        row = conn.execute(
            "SELECT value FROM ops_config WHERE key=?", (key,)).fetchone()
    except sqlite3.Error as e:
        logger.warning("pgops_store get_config(%s) 失败: %s", key, e)
        return default
    finally:
        conn.close()
    return default if row is None else str(row["value"])


def get_config_map() -> dict:
    """全量配置(观测面用)。value 一律字符串原样返回, 类型解析在 policy_config。"""
    conn = connect()
    try:
        rows = _rows(conn.execute(
            "SELECT key,value,remark,updated_at,updated_by FROM ops_config"
            " ORDER BY key"))
    except sqlite3.Error as e:
        logger.warning("pgops_store get_config_map 失败: %s", e)
        return {}
    finally:
        conn.close()
    return {r["key"]: r for r in rows}


def set_config(key: str, value: str, *, updated_by: str = "system",
               remark: str = "") -> dict:
    """写配置(幂等 upsert)。返回 {ok, key, value, error}

    这是本模块**唯一的写型配置入口**, 调用方只有两处: init_db 播种、以及经鉴权的
    管理员动作。key 必须是标识符形态(白名单校验), 否则拒绝 —— 配置键将来会出现在
    OPA 的 data.config.* 路径里, 放任任意字符串等于给策略树开后门。
    """
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key or ""):
        return {"ok": False, "key": key, "value": "",
                "error": "key_invalid: 只允许小写字母/数字/下划线且首字符为字母"}
    text = "" if value is None else str(value)
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO ops_config(key,value,remark,updated_at,updated_by)"
            " VALUES(?,?,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
            " remark=excluded.remark,updated_at=excluded.updated_at,"
            " updated_by=excluded.updated_by",
            (key, text, remark, utcnow(), updated_by or "system"))
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        ledger(EVENT_ERROR, "incorrect", scope="ops_config", ref_id=key,
               detail=f"set_config_failed: {e}")
        logger.error("pgops_store set_config(%s) 失败: %s", key, e)
        return {"ok": False, "key": key, "value": text, "error": str(e)[:200]}
    finally:
        conn.close()
    ledger(EVENT_CONFIG, "correct", scope="ops_config", ref_id=key,
           detail=f"set {key}={text} by={updated_by}")
    return {"ok": True, "key": key, "value": text, "error": ""}


def _parse_bool(text: str) -> bool | None:
    low = (text or "").strip().lower()
    if low in _BOOL_TRUE:
        return True
    if low in _BOOL_FALSE:
        return False
    return None


def _parse_int(text: str) -> int | None:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def policy_config() -> dict:
    """组装注入 OPA data.config 的配置 + 逐字段来源与降级原因(fail-closed)

    返回:
        config    纯值字典, 直接当 OPA 的 data.config
        source    每个键的取值来源: db / default / coerced(库里值非法被兜底)
        degraded  降级原因列表(非空即说明"配置不可信", 观测面必须原样透出)
        locked    最终 emergency_lock 的布尔值

    为什么 emergency_lock 解析失败要判 True 而不是 False:
        这是全局急停闸。库里被人写成 "ture"(拼错)时, 判 False = 闸门静默失效,
        判 True = 全部动作压回 L0(人工审批), 后者只是不方便, 前者可能出事故。
        安全硬规则强制项③: 数据不完整时判"不正确"而不是"放行"。
    """
    raw = get_config_map()
    config: dict = {}
    source: dict = {}
    degraded: list[str] = []

    lock_text = str((raw.get("emergency_lock") or {}).get("value", ""))
    lock = _parse_bool(lock_text)
    if lock is None:
        lock = True
        source["emergency_lock"] = "coerced"
        degraded.append(f"emergency_lock_unparsable({lock_text or 'empty'})=>locked")
    else:
        source["emergency_lock"] = "db" if "emergency_lock" in raw else "default"
    config["emergency_lock"] = lock

    for key in _INT_KEYS:
        want = DEFAULT_POLICY_CONFIG[key]
        row = raw.get(key)
        if row is None:
            config[key] = want
            source[key] = "default"
            degraded.append(f"{key}_missing=>default({want})")
            continue
        got = _parse_int(row.get("value"))
        if got is None:
            config[key] = want
            source[key] = "coerced"
            degraded.append(f"{key}_unparsable({row.get('value')})=>default({want})")
        else:
            config[key] = got
            source[key] = "db"

    # 语义自检: 窗口区间写反(start >= end)会让 rego 的区间判定恒假 ⇒ L2 永远进不去。
    # 这不是"保守", 是"配置错了但看起来在运行", 必须显式记进 degraded 让人看见。
    for tag, start, end in (("peak", "peak_hour_start", "peak_hour_end"),
                            ("maintain", "maintain_hour_start", "maintain_hour_end")):
        if config[start] >= config[end]:
            degraded.append(f"{tag}_window_reversed({config[start]}>={config[end]})")
    for tag in ("l1_confidence_min", "l2_confidence_min"):
        if not 0 <= config[tag] <= 100:
            degraded.append(f"{tag}_out_of_range({config[tag]})")
    if config["max_consec_fail"] <= 0:
        degraded.append(f"max_consec_fail_non_positive({config['max_consec_fail']})")
    if config["l1_confidence_min"] > config["l2_confidence_min"]:
        degraded.append("confidence_min_l1_gt_l2")

    return {"config": config, "source": source, "degraded": degraded,
            "locked": bool(lock), "complete": not degraded}


# ---------------------------------------------------------------- 写入 API 公共底座
# 所有 record_* 共享同一套错误契约:
#   ① 整批一个事务 —— 半批成功会让"采集了几行"这个数变成猜的;
#   ② 失败只返回 {"ok": False, ...} 并写 store_ledger, **绝不向上抛** —— 存储层
#      故障不得让采集/分析/审批链路整体失败(蓝本风险管控第 2 条: 采集失败不影响
#      既有决策), 但降级必须留痕(红线②不允许静默失败);
#   ③ error 文本截断 300 字符, 防异常消息把 DSN/口令带进台账(红线①的存储侧落点)。
def _exec_batch(sql: str, params: list[tuple], *, scope: str,
                ref_ids: list[str] | None = None) -> dict:
    """批量 upsert 的统一执行器。返回 {"ok":bool,"rows":int,"ids":[...],"error":str}"""
    conn = connect()
    try:
        cur = conn.executemany(sql, params)
        conn.commit()
        # rowcount 对 DML 是准确的(含 0), 只有非 DML 才是 -1。
        # **绝不能写成 `if cur.rowcount`**: UPDATE 命中 0 行时 rowcount=0 是假值,
        # 会回落到 len(params)=1 ⇒ 调用方读到 rows=1 ⇒ decide_audit /
        # update_notify_status 的 matched 误判为 True —— "审批了一个不存在的
        # runbook" 会被当成成功, 红线②最坏的静默失败形态。
        n = cur.rowcount if cur.rowcount >= 0 else len(params)
    except Exception as e:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()
        detail = f"{e.__class__.__name__}: {e}"[:300]
        logger.error("pgops 写入失败 scope=%s rows=%d err=%s", scope, len(params), detail)
        ledger(EVENT_ERROR, verdict="incorrect", scope=scope, detail=detail)
        return {"ok": False, "rows": 0, "ids": [], "error": detail}
    finally:
        conn.close()
    ids = ref_ids or []
    ledger(scope, verdict="correct", scope=scope, detail=f"rows={n}")
    return {"ok": True, "rows": n, "ids": ids, "error": ""}


# ---------------------------------------------------------------- ops_metrics(蓝本 L1042-1075)
_METRICS_SQL = (
    "INSERT INTO ops_metrics(id,collect_time,metric_name,metric_value,tags_json,source,"
    "pg_synced,pg_error) VALUES(?,?,?,?,?,?,0,'') "
    "ON CONFLICT(id) DO UPDATE SET metric_value=excluded.metric_value,"
    "tags_json=excluded.tags_json,pg_synced=0,pg_error=''"
)


def record_metric(metric_name: str, metric_value: float, *, collect_time: str = "",
                  tags: dict | None = None, source: str = "") -> dict:
    """单指标落库。collect_time 缺省取 utcnow(); id 为内容键 ⇒ 同刻同名同标签同来源幂等。

    metric_value 不可解析为 float 时按红线③落 0.0 并写台账, 不返回错误 ——
    采集面偶发解析失败不该吞掉整批指标。
    """
    ts = collect_time or utcnow()
    tags_json = _dumps(tags or {}, "{}")
    try:
        val = float(metric_value)
    except (TypeError, ValueError):
        val = 0.0
        ledger(EVENT_METRIC, verdict="unknown", scope=EVENT_METRIC, ref_id=metric_name,
               detail=f"value_unparsable({metric_value!r:.120})=>0.0")
    rid = content_key(ts, metric_name, source, tags_json)
    return _exec_batch(_METRICS_SQL, [(rid, ts, metric_name, val, tags_json, source)],
                       scope=EVENT_METRIC, ref_ids=[rid])


def record_metrics(rows: list[dict]) -> dict:
    """批量指标落库。每行吃 metric_name/metric_value/collect_time/tags/source。

    metric_name 为空的行直接丢弃并记台账(红线③: 关键字段非空, 但采集面给的空名行
    不该让整批失败)。返回里的 skipped 是"看见了多少不合格输入"的证据。
    """
    if not rows:
        return {"ok": True, "rows": 0, "ids": [], "skipped": 0, "error": ""}
    params: list[tuple] = []
    ids: list[str] = []
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        name = str(row.get("metric_name") or "").strip()
        if not name:
            skipped += 1
            continue
        ts = str(row.get("collect_time") or "") or utcnow()
        source = str(row.get("source") or "")
        tags_json = _dumps(row.get("tags") or {}, "{}")
        try:
            val = float(row.get("metric_value", 0.0))
        except (TypeError, ValueError):
            val = 0.0
        rid = content_key(ts, name, source, tags_json)
        params.append((rid, ts, name, val, tags_json, source))
        ids.append(rid)
    if skipped:
        ledger(EVENT_METRIC, verdict="unknown", scope=EVENT_METRIC,
               detail=f"skipped_rows={skipped}")
    if not params:
        return {"ok": False, "rows": 0, "ids": [], "skipped": skipped,
                "error": "no_valid_rows"}
    out = _exec_batch(_METRICS_SQL, params, scope=EVENT_METRIC, ref_ids=ids)
    out["skipped"] = skipped
    return out


# ---------------------------------------------------------------- ops_slow_sql(蓝本 L1077-1112)
_SLOW_SQL = (
    "INSERT INTO ops_slow_sql(id,snap_time,queryid,db_name,query,calls,total_time,"
    "mean_time,rows,shared_blks_hit,shared_blks_read,pg_synced,pg_error) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,0,'') "
    "ON CONFLICT(id) DO UPDATE SET db_name=excluded.db_name,query=excluded.query,"
    "calls=excluded.calls,total_time=excluded.total_time,mean_time=excluded.mean_time,"
    "rows=excluded.rows,shared_blks_hit=excluded.shared_blks_hit,"
    "shared_blks_read=excluded.shared_blks_read,pg_synced=0,pg_error=''"
)


def _num(row: dict, key: str, cast=float) -> float | int:
    """pg_stat_statements 快照字段的容错取值: 缺失/畸形一律 0 而不是抛。"""
    try:
        return cast(row.get(key, 0) or 0)
    except (TypeError, ValueError):
        return 0


def record_slow_sql(rows: list[dict]) -> dict:
    """慢 SQL 快照落库(pg_stat_statements 行 → ops_slow_sql 行)。

    ★ query 必过 redact_query(): 蓝本 L155 与红线①都要求"原始敏感数据不进对外视图"。
      pg_stat_statements 默认已把字面量折成 $1/$2, 但 log_min_duration_statement 采集
      路径拿到的是**原始 SQL**, 里面可能带手机号/身份证/订单号。入库即脱敏, 不给下游
      (Analyst 的 Prompt、观测面 GET、报表 markdown) 任何绕过机会。
    ★ id = sha256(snap_time|queryid) ⇒ 同一次快照同一语句幂等, 重复采集只刷新计数。
    """
    if not rows:
        return {"ok": True, "rows": 0, "ids": [], "skipped": 0, "error": ""}
    params: list[tuple] = []
    ids: list[str] = []
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        queryid = str(row.get("queryid") or "").strip()
        if not queryid:
            skipped += 1
            continue
        ts = str(row.get("snap_time") or "") or utcnow()
        params.append((
            content_key(ts, queryid), ts, queryid,
            str(row.get("db_name") or ""),
            redact_query(row.get("query")),
            _num(row, "calls", int), _num(row, "total_time"), _num(row, "mean_time"),
            _num(row, "rows", int), _num(row, "shared_blks_hit", int),
            _num(row, "shared_blks_read", int),
        ))
        ids.append(params[-1][0])
    if skipped:
        ledger(EVENT_SLOW_SQL, verdict="unknown", scope=EVENT_SLOW_SQL,
               detail=f"skipped_rows={skipped}")
    if not params:
        return {"ok": False, "rows": 0, "ids": [], "skipped": skipped,
                "error": "no_valid_rows"}
    out = _exec_batch(_SLOW_SQL, params, scope=EVENT_SLOW_SQL, ref_ids=ids)
    out["skipped"] = skipped
    return out


# ---------------------------------------------------------------- ops_knowledge(蓝本 L2104-2168)
_KNOWLEDGE_SQL = (
    "INSERT INTO ops_knowledge(id,title,content,category,embed_backend,embed_dim,"
    "embed_json,degraded,create_time,pg_synced,pg_error) "
    "VALUES(?,?,?,?,?,?,?,?,?,0,'') "
    "ON CONFLICT(id) DO UPDATE SET content=excluded.content,category=excluded.category,"
    "embed_backend=excluded.embed_backend,embed_dim=excluded.embed_dim,"
    "embed_json=excluded.embed_json,degraded=excluded.degraded,pg_synced=0,pg_error=''"
)


def _embed(text: str) -> tuple[list[float], str, int]:
    """零 key 向量: 复用 bugfix_embed_service(flag-embedding 缺失时自动落 hash-md5-1024)。

    为什么不用 pgvector: backend 侧 psycopg/psycopg2 实测全未安装, pgvector 0.8.7 虽已
    编译进 D:\\PostgreSQL\\18, 但连不上就等于没有。hash_embed 是纯本地确定性散列, 无网络
    依赖, 且与 bugfix 知识回路同源 ⇒ 同一套相似度口径可以跨模块复用。
    返回 (vec, backend_tag, dim); 任何异常 ⇒ ([], "none", 0) 并写台账(降级可见, 红线②)。
    """
    try:
        from services import bugfix_embed_service as emb
    except Exception as e:
        ledger(EVENT_KNOWLEDGE, verdict="unknown", scope="embed_import",
               detail=f"{e.__class__.__name__}: {e}"[:300])
        return [], "none", 0
    try:
        vec, tag = emb.embed_text(text)
        return vec, tag, len(vec)
    except Exception as e:
        ledger(EVENT_KNOWLEDGE, verdict="unknown", scope="embed_calc",
               detail=f"{e.__class__.__name__}: {e}"[:300])
        return [], "none", 0


def upsert_knowledge(title: str, content: str, *, category: str = "general",
                     create_time: str = "") -> dict:
    """PG 运维知识入库(RAG 语料)。id = sha256(category|title|content) ⇒ 同文幂等。

    degraded 字段来自 bugfix_embed_service.is_degraded(backend_tag): hash 回落属"能跑但
    不是真语义向量", 必须显式标注, 让检索侧知道召回质量的下界(红线②)。
    """
    t = str(title or "").strip()
    c = str(content or "").strip()
    if not t or not c:
        ledger(EVENT_KNOWLEDGE, verdict="incorrect", scope=EVENT_KNOWLEDGE,
               detail="empty_title_or_content")
        return {"ok": False, "rows": 0, "ids": [], "error": "title_and_content_required"}
    cat = str(category or "general").strip() or "general"
    vec, tag, dim = _embed(f"{t}\n{c}")
    degraded = 1 if (not vec or tag == "none") else 0
    try:
        from services import bugfix_embed_service as emb
        degraded = 1 if emb.is_degraded(tag) else 0
    except Exception:
        pass
    rid = content_key(cat, t, c)
    ts = create_time or utcnow()
    return _exec_batch(
        _KNOWLEDGE_SQL,
        [(rid, t, c, cat, tag, dim, _dumps(vec, "[]"), degraded, ts)],
        scope=EVENT_KNOWLEDGE, ref_ids=[rid])


# ---------------------------------------------------------------- ops_report(蓝本 L2270-2340)
_REPORT_SQL = (
    "INSERT INTO ops_report(id,report_time,report_markdown,send_status,"
    "risk_summary_json,created_at,pg_synced,pg_error) VALUES(?,?,?,?,?,?,0,'') "
    "ON CONFLICT(id) DO UPDATE SET report_markdown=excluded.report_markdown,"
    "send_status=excluded.send_status,risk_summary_json=excluded.risk_summary_json,"
    "pg_synced=0,pg_error=''"
)


def record_report(report_markdown: str, *, risk_summary: dict | None = None,
                  report_time: str = "", send_status: str = NOTIFY_PENDING) -> dict:
    """运维报告落库。id = sha256(report_time) ⇒ 同一时刻的报告只留一份(重跑覆盖)。"""
    ts = report_time or utcnow()
    md = str(report_markdown or "").strip() or "none"
    rid = content_key(ts)
    status = send_status if send_status in NOTIFY_STATUSES else NOTIFY_PENDING
    return _exec_batch(
        _REPORT_SQL,
        [(rid, ts, md, status, _dumps(risk_summary or {}, "{}"), utcnow())],
        scope=EVENT_REPORT, ref_ids=[rid])


def mark_report_sent(report_id: str, status: str) -> dict:
    """回写报告发送状态。status 必须在 NOTIFY_STATUSES 白名单内, 否则判不正确。"""
    if status not in NOTIFY_STATUSES:
        return {"ok": False, "rows": 0, "ids": [],
                "error": f"status_invalid: {'/'.join(NOTIFY_STATUSES)}"}
    rid = str(report_id or "").strip()
    if not rid:
        return {"ok": False, "rows": 0, "ids": [], "error": "report_id_required"}
    return _exec_batch(
        "UPDATE ops_report SET send_status=? WHERE id=?", [(status, rid)],
        scope=EVENT_REPORT, ref_ids=[rid])


# ---------------------------------------------------------------- ops_audit(蓝本 L1596-1660 / L2380-2470)
_AUDIT_SQL = (
    "INSERT INTO ops_audit(audit_id,runbook_id,action_key,action_name,confidence,"
    "risk_level,autonomy_upper,human_decision,execute_result,is_false_alert,"
    "suggestion_text,create_time,audit_time,pg_synced,pg_error) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,'') "
    "ON CONFLICT(audit_id) DO UPDATE SET action_name=excluded.action_name,"
    "confidence=excluded.confidence,risk_level=excluded.risk_level,"
    "autonomy_upper=excluded.autonomy_upper,suggestion_text=excluded.suggestion_text,"
    "pg_synced=0,pg_error=''"
)


def record_audit(runbook_id: str, action_key: str, *, action_name: str = "",
                 confidence: float = 0.0, risk_level: str = "low",
                 autonomy_upper: str = "L0", suggestion_text: str = "",
                 create_time: str = "") -> dict:
    """Planner 产出的 Runbook → 审计行。**这是档位升级量化准入的唯一取数源**(蓝本 L931-945)。

    ★ 不写 human_decision/execute_result: 二者只能由 decide_audit 在人工审批或 Executor
      回写时更新。让"建议"与"裁决"分两次写入, 审计链上才分得清是谁在什么时候说了什么
      (蓝本 L783: 档位升级必须人工审核验收; Agent 不能自己给自己提权 ⇒ 代码结构上
      Agent 侧的 record_audit 就碰不到 human_decision 列)。
    ★ runbook_id 是 UNIQUE 索引, 同一 Runbook 重复记录只刷新建议内容, 不产生第二条审计。
    """
    rb = str(runbook_id or "").strip()
    ak = str(action_key or "").strip()
    if not rb or not ak:
        ledger(EVENT_AUDIT, verdict="incorrect", scope=EVENT_AUDIT,
               detail="runbook_id_or_action_key_empty")
        return {"ok": False, "rows": 0, "ids": [],
                "error": "runbook_id_and_action_key_required"}
    try:
        conf = float(confidence)
    except (TypeError, ValueError):
        conf = 0.0
    aid = content_key(rb)
    ts = create_time or utcnow()
    return _exec_batch(
        _AUDIT_SQL,
        [(aid, rb, ak, str(action_name or ""), conf, str(risk_level or "low"),
          str(autonomy_upper or "L0"), DECISION_PENDING, "", 0,
          str(suggestion_text or "").strip() or "none", ts, "")],
        scope=EVENT_AUDIT, ref_ids=[aid])


_DECIDE_SQL = (
    "UPDATE ops_audit SET human_decision=?,audit_time=?,is_false_alert=?,"
    "execute_result=?,pg_synced=0,pg_error='' WHERE audit_id=? OR runbook_id=?"
)


def decide_audit(identifier: str, human_decision: str, *, is_false_alert: bool = False,
                 execute_result: str = "") -> dict:
    """人工审批 / Executor 回写裁决。identifier 吃 audit_id 或 runbook_id 皆可。

    human_decision 必须在 DECISIONS 白名单内(approved/rejected/false_alert/pending),
    否则 fail-closed 返回不正确 —— 自由文本会让 review 的 GROUP BY 统计直接失真,
    而失真的高置信准确率会**把档位误升上去**, 这是本表最危险的失败模式。
    """
    ident = str(identifier or "").strip()
    dec = str(human_decision or "").strip()
    if not ident:
        return {"ok": False, "rows": 0, "ids": [], "error": "identifier_required"}
    if dec not in DECISIONS:
        return {"ok": False, "rows": 0, "ids": [],
                "error": f"decision_invalid: {'/'.join(DECISIONS)}"}
    # false_alert 与 is_false_alert 必须一致: 二者漂移会让 review 的误报率分母对不上。
    flag = 1 if (is_false_alert or dec == DECISION_FALSE_ALERT) else 0
    out = _exec_batch(
        _DECIDE_SQL,
        [(dec, utcnow(), flag, str(execute_result or ""), ident, ident)],
        scope=EVENT_AUDIT, ref_ids=[ident])
    if out.get("ok") and out.get("rows", 0) <= 0:
        # UPDATE 命中 0 行不是异常但是"裁决没落到任何审计行上", 必须留痕(红线②)。
        ledger(EVENT_AUDIT, verdict="unknown", scope="decide_no_match",
               ref_id=ident, detail=f"decision={dec}")
        out["matched"] = False
    else:
        out["matched"] = bool(out.get("ok"))
    return out


# ---------------------------------------------------------------- notify_log(自建, 替蓝本钉钉链路)
_NOTIFY_SQL = (
    "INSERT INTO notify_log(notify_id,notify_type,channel,target,title,content,status,"
    "runbook_id,degraded_reason,created_at,forwarded_at,pg_synced,pg_error) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,0,'') "
    "ON CONFLICT(notify_id) DO UPDATE SET title=excluded.title,content=excluded.content,"
    "runbook_id=excluded.runbook_id,pg_synced=0,pg_error=''"
)


def record_notify(notify_type: str, title: str, content: str, *, channel: str = "admin",
                  target: str = "admin", runbook_id: str = "",
                  created_at: str = "") -> dict:
    """管理员通知台账。**落盘即视为已送达审计真值**(用户裁定④)。

    为什么不复用 message_repository: 它 L194/199 明写 "Data will be lost on service
    restart"(Redis 缺失时落内存), 拿它当审计真值等于让"有没有通知过人"这件事随进程
    重启而消失 —— 而告警漏发恰恰是最需要事后追责的场景。故台账走 sqlite, 转发走
    message_service(异步, 失败只改 status=degraded/failed, 台账行永不丢)。
    status 初始一律 pending, 由 update_notify_status 在转发后回写。
    """
    nt = str(notify_type or "").strip()
    if not nt:
        ledger(EVENT_NOTIFY, verdict="incorrect", scope=EVENT_NOTIFY,
               detail="notify_type_empty")
        return {"ok": False, "rows": 0, "ids": [], "error": "notify_type_required"}
    ts = created_at or utcnow()
    chan = str(channel or "admin").strip() or "admin"
    tgt = str(target or "admin").strip() or "admin"
    rb = str(runbook_id or "")
    nid = content_key(ts, nt, chan, tgt, rb)
    return _exec_batch(
        _NOTIFY_SQL,
        [(nid, nt, chan, tgt, str(title or "").strip() or "none",
          str(content or "").strip() or "none", NOTIFY_PENDING, rb, "", ts, "")],
        scope=EVENT_NOTIFY, ref_ids=[nid])


_NOTIFY_STATUS_SQL = (
    "UPDATE notify_log SET status=?,degraded_reason=?,forwarded_at=?,pg_synced=0,"
    "pg_error='' WHERE notify_id=?"
)


def update_notify_status(notify_id: str, status: str, *,
                         degraded_reason: str = "") -> dict:
    """转发结果回写。status ∈ NOTIFY_STATUSES(pending/forwarded/degraded/failed)。

    degraded_reason 非空时强制入台账文本 —— 红线②: 通知降级(转发失败但台账已成)
    必须"看得见", 不能只在日志里。
    """
    nid = str(notify_id or "").strip()
    if not nid:
        return {"ok": False, "rows": 0, "ids": [], "error": "notify_id_required"}
    if status not in NOTIFY_STATUSES:
        return {"ok": False, "rows": 0, "ids": [],
                "error": f"status_invalid: {'/'.join(NOTIFY_STATUSES)}"}
    reason = str(degraded_reason or "")[:300]
    if status in (NOTIFY_DEGRADED, NOTIFY_FAILED) and not reason:
        reason = f"{status}_without_reason"
    forwarded = utcnow() if status in (NOTIFY_FORWARDED, NOTIFY_DEGRADED, NOTIFY_FAILED) else ""
    out = _exec_batch(
        _NOTIFY_STATUS_SQL, [(status, reason, forwarded, nid)],
        scope=EVENT_NOTIFY, ref_ids=[nid])
    out["matched"] = bool(out.get("ok")) and out.get("rows", 0) > 0
    if out.get("ok") and not out["matched"]:
        ledger(EVENT_NOTIFY, verdict="unknown", scope="notify_no_match",
               ref_id=nid, detail=f"status={status}")
    return out


# ---------------------------------------------------------------- PG 可选写路径(四态)
# 为什么 sqlite 是主库而不是 PG(用户裁定③):
#   ① backend 侧 psycopg/psycopg2 实测全未安装, 拿"可能连得上的库"当主库等于把
#      整个自治回路的持久化押在一个未验证的依赖上;
#   ② 本模块要持久化的是**运维自身的观测与审计数据**, 与被观测的 PG 同生命周期是
#      反模式 —— PG 挂了(恰恰是最需要采集与告警的时刻)审计台账不能跟着一起挂;
#   ③ 蓝本自己的风险管控第 2 条要求"采集失败不影响既有决策"。
# 所以 PG 在这里只是"如果有, 就顺手镜像一份到集中库"的可选增强, 四态显式区分:
#   disabled    未配 DSN 或 PGOPS_PG_ENABLED=off —— 常态, 不是故障, 不该刷红字
#   unavailable 配了 DSN 但驱动缺失 —— 环境不满足, 需装包
#   ok          写成功
#   error       写失败 —— 唯一算故障的一态, sqlite 侧 pg_error 记下原因供观测面回显
def _pg_driver():
    """按 psycopg(v3) → psycopg2 顺序探测。返回 (module, name); 都没有 ⇒ (None, "")。

    导入期的非 ImportError 异常(例如 DLL 缺失)只 warning 不抛: 探测失败必须落到
    unavailable 这一态, 而不是把调用方的采集流程炸掉。
    """
    for name in ("psycopg", "psycopg2"):
        try:
            mod = __import__(name)
        except ImportError:
            continue
        except Exception as e:
            logger.warning("pgops PG 驱动 %s 导入异常: %s", name, e)
            continue
        return mod, name
    return None, ""


def _pg_dsn() -> str:
    """DSN 只从 env 取(安全硬规则禁止项②: 连接串含口令, 不得出现在源码)。

    PGOPS_PG_ENABLED 显式关闭优先于 DSN 是否存在 —— 排障时需要能在不改 env 文件
    的前提下临时停掉 PG 写入。
    """
    flag = os.environ.get(_ENV_PG_ENABLED, "").strip().lower()
    if flag in _BOOL_FALSE:
        return ""
    return os.environ.get(_ENV_PG_DSN, "").strip()


# sqlite 表 → (PG schema.table, 列映射)。列映射元素为 (PG列, sqlite键, 类型)。
# 类型 "json" 表示 PG 侧是 JSONB: psycopg(v3) 直接吃 dict, psycopg2 必须用
# extras.Json() 包一层, 否则会当成字符串写进 jsonb 列而报 invalid input syntax。
PG_TABLES: dict[str, dict] = {
    "ops_metrics": {
        "pg": "ops.ops_metrics",
        "cols": (("id", "id", ""), ("collect_time", "collect_time", ""),
                 ("metric_name", "metric_name", ""), ("metric_value", "metric_value", ""),
                 ("tags", "tags_json", "json"), ("source", "source", "")),
    },
    "ops_slow_sql": {
        "pg": "ops.ops_slow_sql",
        "cols": (("id", "id", ""), ("snap_time", "snap_time", ""),
                 ("queryid", "queryid", ""), ("db_name", "db_name", ""),
                 ("query", "query", ""), ("calls", "calls", ""),
                 ("total_time", "total_time", ""), ("mean_time", "mean_time", ""),
                 ("rows", "rows", ""), ("shared_blks_hit", "shared_blks_hit", ""),
                 ("shared_blks_read", "shared_blks_read", "")),
    },
    "ops_knowledge": {
        "pg": "ops.ops_knowledge",
        "cols": (("id", "id", ""), ("title", "title", ""), ("content", "content", ""),
                 ("category", "category", ""), ("embed_backend", "embed_backend", ""),
                 ("embed_dim", "embed_dim", ""), ("create_time", "create_time", "")),
    },
    "ops_report": {
        "pg": "ops.ops_report",
        "cols": (("id", "id", ""), ("report_time", "report_time", ""),
                 ("report_markdown", "report_markdown", ""),
                 ("send_status", "send_status", ""),
                 ("risk_summary", "risk_summary_json", "json"),
                 ("created_at", "created_at", "")),
    },
    "ops_audit": {
        "pg": "ops.ops_audit",
        "cols": (("audit_id", "audit_id", ""), ("runbook_id", "runbook_id", ""),
                 ("action_key", "action_key", ""), ("action_name", "action_name", ""),
                 ("confidence", "confidence", ""), ("risk_level", "risk_level", ""),
                 ("autonomy_upper", "autonomy_upper", ""),
                 ("human_decision", "human_decision", ""),
                 ("execute_result", "execute_result", ""),
                 ("is_false_alert", "is_false_alert", ""),
                 ("suggestion_text", "suggestion_text", ""),
                 ("create_time", "create_time", ""), ("audit_time", "audit_time", "")),
    },
    "notify_log": {
        "pg": "ops.notify_log",
        "cols": (("notify_id", "notify_id", ""), ("notify_type", "notify_type", ""),
                 ("channel", "channel", ""), ("target", "target", ""),
                 ("title", "title", ""), ("content", "content", ""),
                 ("status", "status", ""), ("runbook_id", "runbook_id", ""),
                 ("degraded_reason", "degraded_reason", ""),
                 ("created_at", "created_at", ""), ("forwarded_at", "forwarded_at", "")),
    },
}

# 主键列名(sqlite 侧) —— _mark_pg 回写要用, 各表不统一故单独登记
PK_COL = {"ops_metrics": "id", "ops_slow_sql": "id", "ops_knowledge": "id",
          "ops_report": "id", "ops_audit": "audit_id", "notify_log": "notify_id"}


def pg_capability() -> dict:
    """PG 写路径能力自述(观测面直接回显, 也是 write_pg 的前置判据)。

    与 document_store_service.pg_capability 同构, 多一个 tables 清单: 本模块有 6 张
    可镜像表, 调用方需要知道"哪张表能写、哪张表根本没登记映射"。
    """
    dsn = _pg_dsn()
    mod, name = _pg_driver()
    if not dsn:
        state = PG_DISABLED
        reason = "PGOPS_PG_DSN 未配置或 PGOPS_PG_ENABLED 关闭"
    elif mod is None:
        state = PG_UNAVAILABLE
        reason = "psycopg/psycopg2 均未安装"
    else:
        state = PG_OK
        reason = ""
    return {
        "dsn_configured": bool(dsn),
        "driver": name,
        "driver_available": mod is not None,
        "enabled": state != PG_DISABLED,
        "reason": reason,
        "state": state,
        "tables": {k: v["pg"] for k, v in PG_TABLES.items()},
        "writes_embeddings": False,   # embed_json 不进 PG(1024 维数组走 jsonb 无检索价值)
    }


def _pg_params(mod, driver: str, cols: tuple, row: dict) -> tuple:
    """sqlite 行 → PG 参数元组。json 列按驱动差异包装, 其余原样透传。"""
    extras = getattr(mod, "extras", None) if driver == "psycopg2" else None
    out = []
    for _pg_col, key, kind in cols:
        val = row.get(key)
        if kind == "json":
            obj = val
            if isinstance(obj, str):
                try:
                    obj = json.loads(obj or "null")
                except (ValueError, TypeError):
                    obj = None
            if extras is not None:
                out.append(extras.Json(obj))
            else:
                out.append(obj)
        else:
            out.append(val)
    return tuple(out)


def write_pg(table: str, rows: list[dict]) -> dict:
    """把已落 sqlite 的行镜像到 PG。非 ok 态直接跳过并写台账, **绝不抛异常**。

    整批一个事务: 半批写入会让 pg_synced 标记与实际 PG 内容对不上, 而"对不上"比
    "没写"更难排查。失败时整批 pg_synced 保持 0, 下次 sync_table 会重试。
    """
    cap = pg_capability()
    if cap["state"] != PG_OK:
        ledger(EVENT_PG_SKIP, verdict="unknown", scope=table,
               detail=f"{cap['state']}: {cap['reason']}")
        return {"ok": False, "state": cap["state"], "reason": cap["reason"], "rows": 0}
    spec = PG_TABLES.get(table)
    if spec is None:
        ledger(EVENT_PG_SKIP, verdict="incorrect", scope=table, detail="table_not_mapped")
        return {"ok": False, "state": PG_DISABLED, "reason": "table_not_mapped", "rows": 0}
    if not rows:
        return {"ok": True, "state": PG_OK, "reason": "", "rows": 0}

    mod, driver = _pg_driver()
    cols = spec["cols"]
    col_names = ",".join(c[0] for c in cols)
    placeholders = ",".join(["%s"] * len(cols))
    sql = (f"INSERT INTO {spec['pg']}({col_names}) VALUES({placeholders}) "
           f"ON CONFLICT DO NOTHING")
    pk = PK_COL[table]
    ids = [str(r.get(pk) or "") for r in rows]
    conn = None
    try:
        params = [_pg_params(mod, driver, cols, r) for r in rows]
        conn = mod.connect(_pg_dsn())
        with conn.cursor() as cur:
            cur.executemany(sql, params)
        conn.commit()
    except Exception as e:
        detail = f"{e.__class__.__name__}: {e}"[:300]
        logger.error("pgops PG 写入失败 table=%s rows=%d err=%s", table, len(rows), detail)
        if conn is not None:
            try:
                conn.rollback()
            except Exception as e2:
                logger.warning("pgops PG 回滚失败 table=%s: %s", table, e2)
        ledger(EVENT_PG_WRITE, verdict="incorrect", scope=table, detail=detail)
        _mark_pg(table, ids, 0, detail)
        return {"ok": False, "state": PG_ERROR, "reason": detail, "rows": 0}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as e3:
                logger.warning("pgops PG 关闭连接失败 table=%s: %s", table, e3)
    ledger(EVENT_PG_WRITE, verdict="correct", scope=table,
           detail=f"rows={len(rows)} driver={driver} table={spec['pg']}")
    _mark_pg(table, ids, 1, "")
    return {"ok": True, "state": PG_OK, "reason": "", "rows": len(rows)}


def _mark_pg(table: str, ids: list[str], synced: int, err: str) -> None:
    """回写 sqlite 侧 pg_synced/pg_error。失败只 warning —— 它只是标记, 不是数据。"""
    if not ids:
        return
    pk = PK_COL.get(table, "id")
    marks = ",".join(["?"] * len(ids))
    sql = f"UPDATE {table} SET pg_synced=?,pg_error=? WHERE {pk} IN ({marks})"
    conn = connect()
    try:
        conn.execute(sql, [synced, err[:300], *ids])
        conn.commit()
    except sqlite3.Error as e:
        logger.warning("pgops 回写 pg_synced 失败 table=%s: %s", table, e)
    finally:
        conn.close()


def sync_table(table: str, *, limit: int = 200) -> dict:
    """把尚未镜像成功的行推给 PG(断点续跑入口, 供观测面/定时任务调用)。

    只取 pg_synced=0 的行, 天然幂等: PG 侧 ON CONFLICT DO NOTHING + sqlite 侧标记,
    重复调用不会堆积重复数据也不会反复重写已成功行。
    """
    spec = PG_TABLES.get(table)
    if spec is None:
        return {"ok": False, "state": PG_DISABLED, "reason": "table_not_mapped", "rows": 0}
    cap = pg_capability()
    if cap["state"] != PG_OK:
        return {"ok": False, "state": cap["state"], "reason": cap["reason"], "rows": 0}
    cols = [c[1] for c in spec["cols"]]
    pk = PK_COL[table]
    if pk not in cols:
        cols = [pk, *cols]
    col_list = ",".join(cols)
    n = max(1, min(int(limit or 200), 2000))
    sql = f"SELECT {col_list} FROM {table} WHERE pg_synced=0 ORDER BY {pk} LIMIT ?"
    conn = connect()
    try:
        rows = _rows(conn.execute(sql, [n]))
    except sqlite3.Error as e:
        ledger(EVENT_PG_SKIP, verdict="incorrect", scope=table,
               detail=f"{e.__class__.__name__}: {e}"[:300])
        return {"ok": False, "state": PG_ERROR,
                "reason": f"{e.__class__.__name__}: {e}"[:300], "rows": 0}
    finally:
        conn.close()
    if not rows:
        return {"ok": True, "state": PG_OK, "reason": "nothing_pending", "rows": 0}
    return write_pg(table, rows)


# ---------------------------------------------------------------- 读取 API(观测面)
#
# 三条约束(与写入侧同源, 但读路径更容易被忽视):
#   ① 表名/列名只来自本模块常量, 调用方传进来的只能是**值**(一律走 ? 绑定)。
#      安全硬规则禁止项5 的落点: 观测面端点直接把 query 参数喂给这些函数,
#      任何标识符拼接都等于开了一个 SQL 注入口。
#   ② 查询失败不抛异常。观测面是排障入口, 它自己 500 就等于"故障时看不见故障";
#      统一返回 {"ok": False, "error": ...} 并记 store_ledger(红线②)。
#   ③ 比率类指标分母为 0 时返回 None 而不是 0/100 —— 无数据不得被当成结论,
#      否则 review 会把"零样本"读成"零误报"从而误升档位。
READ_TABLES = ("ops_metrics", "ops_slow_sql", "ops_knowledge", "ops_report",
               "ops_audit", "ops_config", "notify_log", "store_ledger")

# 置信分档(≥85 高 / 60-84 中 / <60 低)。audit_stats 的"高置信准确率"只统计
# ≥ CONF_HIGH_MIN 的条目, 与 pgops_review_service 的量化准入阈值同口径。
CONF_HIGH_MIN = 85.0
CONF_MID_MIN = 60.0

# 单次读取上限: 观测面不许一次拖全库(指标表 5 分钟一采, 一个月就是上万行)。
MAX_LIMIT = 1000


def _limit(n: object, default: int = 100) -> int:
    """LIMIT 归一化: 非数字/≤0 落 default, 上限 MAX_LIMIT。"""
    try:
        v = int(n)
    except (TypeError, ValueError):
        return default
    if v <= 0:
        return default
    return min(v, MAX_LIMIT)


def _since(*, hours: float = 0.0, days: float = 0.0) -> str:
    """窗口起点。与 utcnow() 同格式(定长、同 +00:00 偏移)⇒ 可直接字典序比较,
    不需要在 SQL 里做时间函数转换(sqlite 的 datetime() 认不得带偏移的 ISO 串)。
    """
    return (datetime.now(UTC) - timedelta(hours=hours, days=days)).isoformat(timespec="seconds")


def _loads(text: object, fallback: object) -> object:
    """JSON 容错反序列化: 坏数据返回 fallback, 不让一行脏数据毁掉整个列表查询。"""
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return fallback


def _like(keyword: str) -> str:
    """LIKE 参数转义: 用户传的 % _ 当字面量而不是通配符。

    不转义的话, 一个 "%" 就把带索引的过滤查询变成全表扫 + 全量返回,
    观测面自己成了压垮 backend 的那一下。配套 SQL 必须写 ESCAPE '\\'。
    """
    esc = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def _pct(num: object, den: object) -> float | None:
    """百分比; 分母 ≤0 ⇒ None(样本不足, 既不是 0% 也不是 100%)。"""
    try:
        n = float(num or 0)
        d = float(den or 0)
    except (TypeError, ValueError):
        return None
    if d <= 0:
        return None
    return round(n * 100.0 / d, 2)


def _query(sql: str, params: tuple = (), *, scope: str = "read") -> tuple[list[dict], str]:
    """统一只读执行器: 返回 (rows, error)。**任何**异常一律吞掉并记台账。

    不只捕 sqlite3.Error: connect() 建目录失败是 OSError, 参数类型不对是 TypeError ——
    观测面自身不能 500, 否则「降级不可见」正好发生在最需要看见降级的时候(红线②)。
    """
    conn = connect()
    try:
        return _rows(conn.execute(sql, params)), ""
    except Exception as e:
        detail = f"{e.__class__.__name__}: {e}"[:300]
        ledger(EVENT_ERROR, verdict="incorrect", scope=scope, detail=detail)
        logger.warning("pgops 只读查询失败 scope=%s: %s", scope, detail)
        return [], detail
    finally:
        conn.close()


def _read_result(rows: list[dict], err: str, **extra: object) -> dict:
    """读取类返回值的统一外壳: ok/rows/count/error + 调用方附加的上下文键。"""
    out: dict = {"ok": not err, "rows": rows, "count": len(rows), "error": err}
    out.update(extra)
    return out


def status() -> dict:
    """观测面总览: DB 路径 + 每表行数(读不到记 -1) + 待同步量 + PG 能力 + 策略配置。

    行数用 -1 而不是省略该键: 表读不到与表为空是两件事, 省略会让人以为"表是空的"。
    """
    counts: dict[str, int] = {}
    pending: dict[str, int] = {}
    err = ""
    for table in READ_TABLES:
        rows, e = _query(f"SELECT COUNT(*) AS n FROM {table}", scope=f"status:{table}")
        if e:
            err = err or e
            counts[table] = -1
        else:
            counts[table] = int(rows[0]["n"]) if rows else 0
    for table in PG_TABLES:
        rows, e = _query(f"SELECT COUNT(*) AS n FROM {table} WHERE pg_synced=0",
                         scope=f"status_pending:{table}")
        if e:
            err = err or e
            pending[table] = -1
        else:
            pending[table] = int(rows[0]["n"]) if rows else 0
    return {
        "ok": not err,
        "checked_at": utcnow(),
        "db_path": str(db_path()),
        "tables": counts,
        "pg_pending": pending,
        "pg": pg_capability(),
        "config": policy_config(),
        "error": err,
    }


# ---------------------------------------------------------------- 指标
def list_metrics(metric_name: str = "", *, source: str = "", limit: int = 100) -> dict:
    """按采集时间倒序取指标行(tags_json 已还原成 tags 字典)。"""
    sql = ("SELECT id,collect_time,metric_name,metric_value,tags_json,source,pg_synced "
           "FROM ops_metrics")
    where: list[str] = []
    params: list[object] = []
    if metric_name:
        where.append("metric_name=?")
        params.append(metric_name)
    if source:
        where.append("source=?")
        params.append(source)
    if where:
        sql = f"{sql} WHERE {' AND '.join(where)}"
    sql = f"{sql} ORDER BY collect_time DESC,id DESC LIMIT ?"
    params.append(_limit(limit))
    rows, err = _query(sql, tuple(params), scope="list_metrics")
    for r in rows:
        r["tags"] = _loads(r.pop("tags_json", ""), {})
    return _read_result(rows, err, metric_name=metric_name or "none")


def metric_series(metric_name: str, *, window_hours: float = 24.0,
                  limit: int = 500) -> dict:
    """单指标时间序列(正序) —— Analyst 画基线/判突刺的取数入口。"""
    since = _since(hours=window_hours)
    sql = ("SELECT collect_time,metric_value,source,tags_json FROM ops_metrics "
           "WHERE metric_name=? AND collect_time>=? ORDER BY collect_time ASC LIMIT ?")
    rows, err = _query(sql, (metric_name, since, _limit(limit, 500)), scope="metric_series")
    values = [float(r["metric_value"]) for r in rows]
    return _read_result(rows, err, metric_name=metric_name or "none", since=since,
                        window_hours=window_hours, points=len(values),
                        v_min=min(values) if values else None,
                        v_max=max(values) if values else None)


def metrics_stats(metric_name: str = "", *, window_hours: float = 24.0) -> dict:
    """窗口内按 metric_name 聚合 n/min/max/avg/sum/last。

    为什么在 SQL 里聚合而不是拉全量到 Python 算: 指标是高频表, 观测面每刷新一次
    就拉全量会把请求拖成秒级; GROUP BY 交给 sqlite 走 idx_om_metric_name。
    """
    since = _since(hours=window_hours)
    sql = ("SELECT metric_name,COUNT(*) AS n,MIN(metric_value) AS v_min,"
           "MAX(metric_value) AS v_max,AVG(metric_value) AS v_avg,"
           "SUM(metric_value) AS v_sum,MAX(collect_time) AS last_time "
           "FROM ops_metrics WHERE collect_time>=?")
    params: list[object] = [since]
    if metric_name:
        sql = f"{sql} AND metric_name=?"
        params.append(metric_name)
    sql = f"{sql} GROUP BY metric_name ORDER BY n DESC LIMIT ?"
    params.append(_limit(200, 200))
    rows, err = _query(sql, tuple(params), scope="metrics_stats")
    for r in rows:
        for k in ("v_min", "v_max", "v_avg", "v_sum"):
            r[k] = None if r[k] is None else round(float(r[k]), 4)
    return _read_result(rows, err, since=since, window_hours=window_hours)


# ---------------------------------------------------------------- 慢 SQL
def list_slow_sql(*, db_name: str = "", queryid: str = "", min_mean_time: float = 0.0,
                  limit: int = 50) -> dict:
    """慢 SQL 快照明细。query 列在写入时已过 redact_query, 这里可原样返回。"""
    sql = ("SELECT id,snap_time,queryid,db_name,query,calls,total_time,mean_time,rows,"
           "shared_blks_hit,shared_blks_read,pg_synced FROM ops_slow_sql")
    where: list[str] = []
    params: list[object] = []
    if db_name:
        where.append("db_name=?")
        params.append(db_name)
    if queryid:
        where.append("queryid=?")
        params.append(queryid)
    if min_mean_time > 0:
        where.append("mean_time>=?")
        params.append(float(min_mean_time))
    if where:
        sql = f"{sql} WHERE {' AND '.join(where)}"
    sql = f"{sql} ORDER BY mean_time DESC,total_time DESC LIMIT ?"
    params.append(_limit(limit, 50))
    rows, err = _query(sql, tuple(params), scope="list_slow_sql")
    return _read_result(rows, err)


def slow_sql_stats(*, window_hours: float = 24.0, limit: int = 20) -> dict:
    """窗口内按 queryid 聚合的 Top-N(累计耗时倒序) —— Analyst 定"该建哪个索引"的依据。

    同一 queryid 会有多份快照(pg_stat_statements 是累计值), 故 calls/total_time 取
    MAX(累计量单调递增), mean_time 同时给 AVG 与 MAX: 只看 MAX 会把一次偶发抖动
    当成常态, 只看 AVG 会抹平真实的长尾。
    """
    since = _since(hours=window_hours)
    sql = ("SELECT queryid,db_name,MAX(query) AS query,COUNT(*) AS snaps,"
           "MAX(calls) AS calls_max,MAX(total_time) AS total_time_max,"
           "AVG(mean_time) AS mean_time_avg,MAX(mean_time) AS mean_time_max,"
           "MAX(rows) AS rows_max,MAX(shared_blks_read) AS blks_read_max,"
           "MAX(snap_time) AS last_snap "
           "FROM ops_slow_sql WHERE snap_time>=? "
           "GROUP BY queryid,db_name ORDER BY total_time_max DESC LIMIT ?")
    rows, err = _query(sql, (since, _limit(limit, 20)), scope="slow_sql_stats")
    for r in rows:
        for k in ("mean_time_avg", "mean_time_max", "total_time_max"):
            r[k] = None if r[k] is None else round(float(r[k]), 4)
    return _read_result(rows, err, since=since, window_hours=window_hours)


# ---------------------------------------------------------------- 知识库
def list_knowledge(*, category: str = "", keyword: str = "", limit: int = 50) -> dict:
    """知识行列表。不返回 embed_json(1024 维浮点串, 列表页用它只会撑爆响应体)。"""
    sql = ("SELECT id,title,category,embed_backend,embed_dim,degraded,create_time,"
           "LENGTH(content) AS content_len,pg_synced FROM ops_knowledge")
    where: list[str] = []
    params: list[object] = []
    if category:
        where.append("category=?")
        params.append(category)
    if keyword:
        where.append("(title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\')")
        params.extend([_like(keyword), _like(keyword)])
    if where:
        sql = f"{sql} WHERE {' AND '.join(where)}"
    sql = f"{sql} ORDER BY create_time DESC,id DESC LIMIT ?"
    params.append(_limit(limit, 50))
    rows, err = _query(sql, tuple(params), scope="list_knowledge")
    return _read_result(rows, err, keyword=keyword or "none")


def get_knowledge(knowledge_id: str) -> dict:
    """单条知识全文(含向量), 供 Librarian 溯源展示。"""
    sql = ("SELECT id,title,content,category,embed_backend,embed_dim,embed_json,"
           "degraded,create_time,pg_synced,pg_error FROM ops_knowledge WHERE id=?")
    rows, err = _query(sql, (knowledge_id,), scope="get_knowledge")
    if not rows and not err:
        return {"ok": False, "row": None, "error": "knowledge_not_found"}
    row = rows[0] if rows else {}
    row["vector"] = _loads(row.pop("embed_json", ""), [])
    return {"ok": not err, "row": row, "error": err}


def load_knowledge_vectors(*, category: str = "", limit: int = 2000) -> dict:
    """一次取出 (id,title,category,vector) 供 Librarian 算余弦近邻。

    为什么单独一个函数而不是让调用方循环 get_knowledge: N 条知识就是 N 次开连接,
    sqlite 短连接模式下这会直接把 RAG 召回拖成秒级。这里一次查询取全。
    向量缺失/损坏的行**跳过并计数**, skipped 随结果返回 —— 召回集悄悄变小是
    最难查的一类故障(红线②: 降级必须看得见)。
    """
    sql = "SELECT id,title,category,embed_dim,embed_json,degraded FROM ops_knowledge"
    params: list[object] = []
    if category:
        sql = f"{sql} WHERE category=?"
        params.append(category)
    sql = f"{sql} ORDER BY create_time DESC LIMIT ?"
    params.append(_limit(limit, 2000))
    rows, err = _query(sql, tuple(params), scope="load_knowledge_vectors")
    out: list[dict] = []
    skipped = 0
    for r in rows:
        vec = _loads(r.get("embed_json", ""), [])
        if not isinstance(vec, list) or not vec:
            skipped += 1
            continue
        out.append({"id": r["id"], "title": r["title"], "category": r["category"],
                    "dim": int(r.get("embed_dim") or 0),
                    "degraded": int(r.get("degraded") or 0), "vector": vec})
    return _read_result(out, err, skipped=skipped, scanned=len(rows))


# ---------------------------------------------------------------- 报告
def list_reports(*, send_status: str = "", limit: int = 20) -> dict:
    """报告列表(不含 markdown 正文, 只给长度; 正文走 get_report)。"""
    sql = ("SELECT id,report_time,send_status,LENGTH(report_markdown) AS md_len,"
           "risk_summary_json,created_at,pg_synced FROM ops_report")
    params: list[object] = []
    if send_status:
        sql = f"{sql} WHERE send_status=?"
        params.append(send_status)
    sql = f"{sql} ORDER BY report_time DESC,id DESC LIMIT ?"
    params.append(_limit(limit, 20))
    rows, err = _query(sql, tuple(params), scope="list_reports")
    for r in rows:
        r["risk_summary"] = _loads(r.pop("risk_summary_json", ""), {})
    return _read_result(rows, err)


def get_report(report_id: str) -> dict:
    sql = ("SELECT id,report_time,report_markdown,send_status,risk_summary_json,"
           "created_at,pg_synced,pg_error FROM ops_report WHERE id=?")
    rows, err = _query(sql, (report_id,), scope="get_report")
    if not rows and not err:
        return {"ok": False, "row": None, "error": "report_not_found"}
    row = rows[0] if rows else {}
    row["risk_summary"] = _loads(row.pop("risk_summary_json", ""), {})
    return {"ok": not err, "row": row, "error": err}


# ---------------------------------------------------------------- 审计与量化准入
def list_audit(*, human_decision: str = "", action_key: str = "", risk_level: str = "",
               autonomy_upper: str = "", window_days: float = 0.0,
               limit: int = 100) -> dict:
    """审计条目列表。human_decision 传值时先过白名单, 挡掉拼错的过滤条件
    (拼错 ⇒ 查不到 ⇒ 看起来"没有待审批", 是最坏的一种静默失败)。
    """
    if human_decision and human_decision not in DECISIONS:
        # err 必须非空 ⇒ ok=False。传空串会让 _read_result 得出 ok=True + 0 行,
        # 调用方把"过滤条件拼错"读成"没有待审批", 且与写路径 decide_audit 的
        # decision_invalid(ok=False) 口径不一致(红线②)。
        return _read_result([], f"decision_invalid: {'/'.join(DECISIONS)}",
                            decision_invalid="/".join(DECISIONS))
    sql = ("SELECT audit_id,runbook_id,action_key,action_name,confidence,risk_level,"
           "autonomy_upper,human_decision,execute_result,is_false_alert,create_time,"
           "audit_time,pg_synced FROM ops_audit")
    where: list[str] = []
    params: list[object] = []
    if human_decision:
        where.append("human_decision=?")
        params.append(human_decision)
    if action_key:
        where.append("action_key=?")
        params.append(action_key)
    if risk_level:
        where.append("risk_level=?")
        params.append(risk_level)
    if autonomy_upper:
        where.append("autonomy_upper=?")
        params.append(autonomy_upper)
    if window_days > 0:
        where.append("create_time>=?")
        params.append(_since(days=window_days))
    if where:
        sql = f"{sql} WHERE {' AND '.join(where)}"
    sql = f"{sql} ORDER BY create_time DESC,audit_id DESC LIMIT ?"
    params.append(_limit(limit))
    rows, err = _query(sql, tuple(params), scope="list_audit")
    return _read_result(rows, err)


def get_audit(identifier: str) -> dict:
    """按 audit_id 或 runbook_id 取单条(含 suggestion_text 全文)。"""
    sql = "SELECT * FROM ops_audit WHERE audit_id=? OR runbook_id=? LIMIT 1"
    rows, err = _query(sql, (identifier, identifier), scope="get_audit")
    if not rows and not err:
        return {"ok": False, "row": None, "error": "audit_not_found"}
    return {"ok": not err, "row": rows[0] if rows else None, "error": err}


def audit_stats(*, window_days: float = 30.0, action_key: str = "",
                autonomy_upper: str = "") -> dict:
    """量化准入的唯一取数入口(pgops_review_service 判 L0→L1 / L1→L2 只认这里)。

    口径必须钉死在本函数而不是散在各调用方, 否则"准确率"会有多个定义,
    评审报告与观测面互相打脸 —— 而档位升级恰恰是靠这个数字决定的。

    分母一律只含**已裁决**条目(human_decision != pending): 未裁决的行无法判断
    Agent 建议对不对, 把它算进分母等于用"人还没看"稀释准确率。
        decided            已裁决条数(准确率类指标的分母)
        total              窗口内产生的全部条数(含 pending, 用于看积压)
        high_conf_total    decided 且 confidence ≥ CONF_HIGH_MIN
        high_conf_correct  其中 is_false_alert=0 且 decision=approved
        high_conf_accuracy high_conf_correct / high_conf_total × 100
        false_alert_rate   is_false_alert=1 / decided × 100
        approve_rate       decision=approved / decided × 100
    比率分母为 0 ⇒ None(见 _pct 的说明): review 必须把 None 读成"样本不足, 不升级"。

    时间窗按 audit_time(裁决时刻)而不是 create_time: 评审问的是"最近这段时间人的
    裁决质量如何", 用建议生成时刻会把跨窗口的老裁决算进来。
    """
    since = _since(days=window_days)
    conds = ["audit_time>=?", "human_decision!=?"]
    tail: list[object] = [since, DECISION_PENDING]
    if action_key:
        conds.append("action_key=?")
        tail.append(action_key)
    if autonomy_upper:
        conds.append("autonomy_upper=?")
        tail.append(autonomy_upper)
    where = " AND ".join(conds)
    # 注意绑定顺序: SELECT 里的 ? 先于 WHERE 里的 ? 出现在 SQL 文本中。
    sql = ("SELECT COUNT(*) AS decided,"
           "SUM(CASE WHEN human_decision='approved' THEN 1 ELSE 0 END) AS approved,"
           "SUM(CASE WHEN human_decision='rejected' THEN 1 ELSE 0 END) AS rejected,"
           "SUM(CASE WHEN human_decision='false_alert' THEN 1 ELSE 0 END) AS marked_false,"
           "SUM(CASE WHEN is_false_alert=1 THEN 1 ELSE 0 END) AS false_alert,"
           "SUM(CASE WHEN confidence>=? THEN 1 ELSE 0 END) AS high_conf_total,"
           "SUM(CASE WHEN confidence>=? AND is_false_alert=0"
           " AND human_decision='approved' THEN 1 ELSE 0 END) AS high_conf_correct,"
           "AVG(confidence) AS conf_avg "
           f"FROM ops_audit WHERE {where}")
    params: list[object] = [CONF_HIGH_MIN, CONF_HIGH_MIN, *tail]
    rows, err = _query(sql, tuple(params), scope="audit_stats")
    agg = rows[0] if rows else {}
    decided = int(agg.get("decided") or 0)
    false_alert = int(agg.get("false_alert") or 0)
    high_total = int(agg.get("high_conf_total") or 0)
    high_correct = int(agg.get("high_conf_correct") or 0)

    total_rows, terr = _query(
        f"SELECT COUNT(*) AS n FROM ops_audit WHERE create_time>=?{'' if not action_key else ' AND action_key=?'}",
        (since, action_key) if action_key else (since,), scope="audit_stats_total")
    err = err or terr

    by_rows, berr = _query(
        "SELECT action_key,risk_level,autonomy_upper,COUNT(*) AS n,"
        "SUM(CASE WHEN human_decision='approved' THEN 1 ELSE 0 END) AS approved,"
        "SUM(CASE WHEN is_false_alert=1 THEN 1 ELSE 0 END) AS false_alert,"
        "AVG(confidence) AS conf_avg FROM ops_audit WHERE create_time>=? "
        "GROUP BY action_key,risk_level,autonomy_upper ORDER BY n DESC LIMIT ?",
        (since, _limit(200, 200)), scope="audit_stats_by_action")
    err = err or berr
    for r in by_rows:
        r["conf_avg"] = None if r["conf_avg"] is None else round(float(r["conf_avg"]), 2)

    out = {
        "ok": not err,
        "error": err,
        "window_days": window_days,
        "since": since,
        "action_key": action_key or "none",
        "autonomy_upper": autonomy_upper or "none",
        "conf_high_min": CONF_HIGH_MIN,
        "total": int(total_rows[0]["n"]) if total_rows else -1,
        "decided": decided,
        "pending": max(0, (int(total_rows[0]["n"]) if total_rows else 0) - decided),
        "approved": int(agg.get("approved") or 0),
        "rejected": int(agg.get("rejected") or 0),
        "marked_false": int(agg.get("marked_false") or 0),
        "false_alert": false_alert,
        "high_conf_total": high_total,
        "high_conf_correct": high_correct,
        "conf_avg": None if agg.get("conf_avg") is None else round(float(agg["conf_avg"]), 2),
        "high_conf_accuracy": _pct(high_correct, high_total),
        "false_alert_rate": _pct(false_alert, decided),
        "approve_rate": _pct(agg.get("approved"), decided),
        "by_action": by_rows,
    }
    return out


# ---------------------------------------------------------------- 通知台账
def list_notify(*, status: str = "", notify_type: str = "", runbook_id: str = "",
                limit: int = 50) -> dict:
    """通知台账列表(审计真值)。status 传值时先过白名单, 理由同 list_audit。"""
    if status and status not in NOTIFY_STATUSES:
        # 理由同 list_audit: err 传空串 ⇒ ok=True + 0 行 = 静默失败。
        return _read_result([], f"status_invalid: {'/'.join(NOTIFY_STATUSES)}",
                            status_invalid="/".join(NOTIFY_STATUSES))
    sql = ("SELECT notify_id,notify_type,channel,target,title,status,runbook_id,"
           "degraded_reason,created_at,forwarded_at,pg_synced FROM notify_log")
    where: list[str] = []
    params: list[object] = []
    if status:
        where.append("status=?")
        params.append(status)
    if notify_type:
        where.append("notify_type=?")
        params.append(notify_type)
    if runbook_id:
        where.append("runbook_id=?")
        params.append(runbook_id)
    if where:
        sql = f"{sql} WHERE {' AND '.join(where)}"
    sql = f"{sql} ORDER BY created_at DESC,notify_id DESC LIMIT ?"
    params.append(_limit(limit, 50))
    rows, err = _query(sql, tuple(params), scope="list_notify")
    return _read_result(rows, err)


def notify_stats(*, window_days: float = 7.0) -> dict:
    """投递状态分布 + 降级原因 Top + 积压量。

    pending_backlog 走全表而非窗口: 积压是"现在还有多少条没转出去"的实时量,
    按窗口切会把三天前卡住的通知从视野里抹掉 —— 那正是最该被看见的一条。
    """
    since = _since(days=window_days)
    by_rows, err = _query(
        "SELECT status,COUNT(*) AS n,MIN(created_at) AS first_at,MAX(created_at) AS last_at "
        "FROM notify_log WHERE created_at>=? GROUP BY status ORDER BY n DESC",
        (since,), scope="notify_stats")
    reason_rows, rerr = _query(
        "SELECT degraded_reason,COUNT(*) AS n FROM notify_log "
        "WHERE created_at>=? AND degraded_reason!='' "
        "GROUP BY degraded_reason ORDER BY n DESC LIMIT 20",
        (since,), scope="notify_stats_reason")
    back_rows, berr = _query(
        "SELECT COUNT(*) AS n FROM notify_log WHERE status=?",
        (NOTIFY_PENDING,), scope="notify_stats_backlog")
    err = err or rerr or berr
    return {
        "ok": not err,
        "error": err,
        "since": since,
        "window_days": window_days,
        "by_status": by_rows,
        "degraded_reasons": reason_rows,
        "pending_backlog": int(back_rows[0]["n"]) if back_rows else -1,
    }


def pending_notify(*, limit: int = 20,
                   statuses: tuple[str, ...] = (NOTIFY_PENDING, NOTIFY_DEGRADED)) -> dict:
    """待补投的通知行(**含正文**), 供 notify 侧进程重启后补投 / 配置修好后重投。

    为什么不复用 list_notify: 它的 SELECT 刻意不含 content —— 观测面对所有查询方
    开放, 而告警正文可能带 SQL 片段与内部指标(红线①: 敏感数据不出对外视图)。
    补投是**模块内部**动作, 走这个专用读取口, 且状态白名单里永久排除 forwarded:
    已达的通知不得被重投(重复告警会把值班人的注意力耗光, 等于降低告警价值)。

    statuses 逐项过白名单, 出现非法值/空元组一律判不正确而不是静默忽略 ——
    静默忽略会让"补投了哪些状态"变成调用方猜的事(红线②)。
    占位符个数由 len(uniq) 决定, 值全部走 params(硬规则⑤)。
    """
    uniq = tuple(dict.fromkeys(str(s or "").strip() for s in statuses))
    bad = [s for s in uniq if s not in NOTIFY_STATUSES or s == NOTIFY_FORWARDED]
    if not uniq or bad:
        return _read_result([], f"status_invalid: {','.join(bad) or 'empty'}",
                            status_invalid="/".join(NOTIFY_STATUSES))
    marks = ",".join("?" * len(uniq))
    sql = ("SELECT notify_id,notify_type,channel,target,title,content,runbook_id,"
           "status,created_at FROM notify_log WHERE status IN (" + marks + ") "
           "ORDER BY created_at ASC,notify_id ASC LIMIT ?")
    rows, err = _query(sql, (*uniq, _limit(limit, 20)), scope="pending_notify")
    return _read_result(rows, err)


# ---------------------------------------------------------------- 配置与台账
def list_config() -> dict:
    """ops_config 全量(白名单键, 不含任何密钥; 密钥一律只走环境变量)。"""
    rows, err = _query("SELECT key,value,remark,updated_at,updated_by FROM ops_config "
                       "ORDER BY key", scope="list_config")
    return _read_result(rows, err)


def list_ledger(*, event: str = "", scope: str = "", ref_id: str = "",
                verdict: str = "", limit: int = 200) -> dict:
    """落库流水(倒序)。排障第一入口: 任何降级都在这里有一条 incorrect/unknown。"""
    sql = "SELECT id,ts,scope,event,verdict,ref_id,detail FROM store_ledger"
    where: list[str] = []
    params: list[object] = []
    for col, val in (("event", event), ("scope", scope),
                     ("ref_id", ref_id), ("verdict", verdict)):
        if val:
            where.append(f"{col}=?")
            params.append(val)
    if where:
        sql = f"{sql} WHERE {' AND '.join(where)}"
    sql = f"{sql} ORDER BY id DESC LIMIT ?"
    params.append(_limit(limit, 200))
    rows, err = _query(sql, tuple(params), scope="list_ledger")
    return _read_result(rows, err)


def recent_fail_count(*, window_minutes: int = 30, action_key: str = "") -> dict:
    """熔断计数: 窗口内 event='execute' 且 verdict='incorrect' 的台账条数。

    与 Executor 的写入契约(必须一致, 否则熔断永远是 0):
        ledger(EVENT_EXECUTE, verdict="incorrect", scope=<action_key>, ref_id=<runbook_id>)

    口径说明: 这是**窗口内失败次数**, 不是严格意义的"连续失败次数"。窗口计数
    ≥ 连续计数, 故它只会比"连续"更早触发熔断 —— 偏保守的一侧, 符合 fail-closed。

    查询失败时 count 返回 **-1 而不是 0**: 0 的含义是"最近没失败过, 可以放行 L2",
    那是拿"查不到"当"没问题"。调用方(pgops_policy_service)必须把负数当已熔断处理。
    """
    since = _since(hours=window_minutes / 60.0)
    sql = ("SELECT COUNT(*) AS n FROM store_ledger "
           "WHERE event=? AND verdict='incorrect' AND ts>=?")
    params: list[object] = [EVENT_EXECUTE, since]
    if action_key:
        sql = f"{sql} AND scope=?"
        params.append(action_key)
    rows, err = _query(sql, tuple(params), scope="recent_fail_count")
    if err:
        return {"ok": False, "count": -1, "since": since,
                "window_minutes": window_minutes, "action_key": action_key or "none",
                "error": err}
    return {"ok": True, "count": int(rows[0]["n"]) if rows else 0, "since": since,
            "window_minutes": window_minutes, "action_key": action_key or "none",
            "error": ""}



