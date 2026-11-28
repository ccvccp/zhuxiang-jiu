"""多模态文档解析 · 落库与台账底座(document_parser Stage-2 的持久层)

职责边界
------------------------------------------------------------------
    document_parser_service  只负责「把 PDF 变成 doc_blocks」, 不碰任何存储;
    本服务                   只负责「把 doc_blocks 变成可查、可聚合、可追溯的行」。
    两者以 blocks/meta 字典为唯一契约, 解析层换后端不影响落库层。

三张表
------------------------------------------------------------------
    omni_knowledge  omni.omni_knowledge 的本地 sqlite 镜像(列名与 PG 严格对齐,
                    见 deploy/tmp/om01-pg.txt:18-39)。为什么需要镜像:
                    backend 侧零 PG 驱动(psycopg/psycopg2/asyncpg 实测全无),
                    真表只在 deploy/tmp/ubts4/omni_gateway.py 的进程里可达。
                    镜像让解析结果在本机即可 SQL 聚合与观测, 不被 PG 可用性绑架。
    parse_ledger    每次 parse 的 meta 全量留痕(24 键原样进 meta_json, 关键指标
                    另抽成列以便 GROUP BY)。没有它, "为什么这份合同没出表格块"
                    只能靠复现, 有了它就是 SELECT。
    store_ledger    落库动作流水(mirror/pg_write/pg_skip/error), fail-closed 的
                    证据链 —— 降级必须是「记下来」而不是「静默少写」。

主键策略(与 PG 幂等性直接相关, 是本层最重要的一个决定)
------------------------------------------------------------------
    blocks_to_omni_rows 给出的 id 是 block_id(uuid4), **每次解析都变**。若直接
    当主键写库, 同一份合同解析 10 次就在知识库里堆 10 份重复块, 召回被稀释、
    计数无意义。故本层改用确定性内容键:

        id = sha256(tenant|source_type|source_id|source_uri|page_no|content_text)

    64 位十六进制, 恰好等于 PG 的 VARCHAR(64) 上限, 跨次解析稳定 ⇒ 重复入库天然
    幂等(ON CONFLICT DO UPDATE)。原始 block_id 不丢, 单独存 block_id 列(G3 的
    块级溯源能力保留)。用 sha256 而非 md5/sha1: 安全硬规则⑥禁止弱哈希, 内容键
    虽非安全用途, 但没必要为省几十字节留一条需要豁免说明的口子。

    **不做 DELETE 式"整源替换"**: 覆盖式写入按安全硬规则强制项④需先备份, 而知识
    行的备份成本远高于收益。改用 upsert, 陈旧块留在库里但 content_key 可查,
    观测面能看见, 不是静默腐烂。

向量列为什么不落
------------------------------------------------------------------
    embedding_text/image/audio/video 一律不写(镜像里连列都不建, 只留
    embedding_status='pending')。本服务不猜向量: 伪造一个 1024 维随机数塞进
    hnsw 索引, 比留空危害大得多 —— 它会以"看起来有向量"的姿态参与近邻检索。
    回填是下游 embedding 服务的职责(与 omni_gateway 的 hash provider 同源)。

PG 写路径(fail-closed)
------------------------------------------------------------------
    DSN 只从 env DOCPARSE_PG_DSN 取, **代码里不写任何默认连接串**(安全硬规则②:
    连接串常含口令, 不进源码)。驱动按 psycopg → psycopg2 顺序探测。
    DSN 空 / 驱动缺 / 写入报错 ⇒ pg_status 记 disabled|unavailable|error 并进
    store_ledger, 本地镜像照常成功。落库降级不得让解析请求失败。
"""

import hashlib
import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DB_RELPATH = (".trae", "docparse.db")

# PG 侧真表(schema.table)与列序 —— 列序即 INSERT 参数序, 改动必须同步 _PG_COLS
PG_TABLE = "omni.omni_knowledge"
_PG_COLS = (
    "id", "tenant_id", "source_type", "source_id", "source_uri", "modality",
    "content_text", "content_html", "page_no", "timestamp_sec",
    "video_start_sec", "video_end_sec", "speaker_id", "risk_tags",
    "created_at", "updated_at",
)

_ENV_HOME = "DOCPARSE_HOME"
_ENV_PG_DSN = "DOCPARSE_PG_DSN"
_ENV_PG_ENABLED = "DOCPARSE_PG_ENABLED"

# 落库事件枚举(store_ledger.event) —— 观测面按此过滤, 不得随意增删语义
EVENT_PARSE = "parse"
EVENT_MIRROR = "mirror"
EVENT_PG_WRITE = "pg_write"
EVENT_PG_SKIP = "pg_skip"
EVENT_ERROR = "error"

# PG 写路径状态机
PG_DISABLED = "disabled"        # 未配 DSN 或显式关闭(常态, 不是故障)
PG_UNAVAILABLE = "unavailable"  # 配了 DSN 但驱动缺失/连不上
PG_OK = "ok"
PG_ERROR = "error"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS omni_knowledge(
  id TEXT PRIMARY KEY,
  block_id TEXT NOT NULL DEFAULT '',
  parse_id TEXT NOT NULL DEFAULT '',
  tenant_id TEXT NOT NULL DEFAULT 'default',
  source_type TEXT NOT NULL,
  source_id TEXT NOT NULL DEFAULT '',
  source_uri TEXT NOT NULL DEFAULT '',
  modality TEXT NOT NULL DEFAULT 'text',
  content_text TEXT NOT NULL DEFAULT '',
  content_html TEXT NOT NULL DEFAULT '',
  page_no INTEGER,
  timestamp_sec REAL,
  video_start_sec REAL,
  video_end_sec REAL,
  speaker_id TEXT,
  risk_tags_json TEXT NOT NULL DEFAULT '[]',
  embedding_status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  mirrored_at TEXT NOT NULL,
  pg_synced INTEGER NOT NULL DEFAULT 0,
  pg_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS parse_ledger(
  parse_id TEXT PRIMARY KEY,
  request_id TEXT NOT NULL DEFAULT '',
  tenant_id TEXT NOT NULL DEFAULT 'default',
  source_id TEXT NOT NULL DEFAULT '',
  source_uri TEXT NOT NULL DEFAULT '',
  success INTEGER NOT NULL DEFAULT 0,
  doc_parse TEXT NOT NULL DEFAULT '',
  page_count INTEGER NOT NULL DEFAULT 0,
  parsed_pages INTEGER NOT NULL DEFAULT 0,
  truncated INTEGER NOT NULL DEFAULT 0,
  text_backend TEXT NOT NULL DEFAULT '',
  table_backend TEXT NOT NULL DEFAULT '',
  ocr_engine TEXT NOT NULL DEFAULT '',
  ocr_pages INTEGER NOT NULL DEFAULT 0,
  blank_pages INTEGER NOT NULL DEFAULT 0,
  table_count INTEGER NOT NULL DEFAULT 0,
  block_count INTEGER NOT NULL DEFAULT 0,
  confidence_min REAL,
  elapsed_ms INTEGER NOT NULL DEFAULT 0,
  parsed_at TEXT NOT NULL DEFAULT '',
  rows_mirrored INTEGER NOT NULL DEFAULT 0,
  rows_pg INTEGER NOT NULL DEFAULT 0,
  pg_status TEXT NOT NULL DEFAULT 'disabled',
  errors_json TEXT NOT NULL DEFAULT '[]',
  degraded_json TEXT NOT NULL DEFAULT '[]',
  meta_json TEXT NOT NULL DEFAULT '{}',
  stored_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS store_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT '',
  event TEXT NOT NULL,
  verdict TEXT NOT NULL DEFAULT 'unknown',
  parse_id TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ok_tenant ON omni_knowledge(tenant_id);
CREATE INDEX IF NOT EXISTS idx_ok_source_type ON omni_knowledge(source_type);
CREATE INDEX IF NOT EXISTS idx_ok_modality ON omni_knowledge(modality);
CREATE INDEX IF NOT EXISTS idx_ok_created_at ON omni_knowledge(created_at);
CREATE INDEX IF NOT EXISTS idx_ok_parse_id ON omni_knowledge(parse_id);
CREATE INDEX IF NOT EXISTS idx_ok_source_id ON omni_knowledge(source_id);
CREATE INDEX IF NOT EXISTS idx_pl_doc_parse ON parse_ledger(doc_parse);
CREATE INDEX IF NOT EXISTS idx_sl_event ON store_ledger(event);
"""


def utcnow() -> str:
    """tz-aware ISO8601(与 bugfix_store_service.utcnow 同口径, 拒 naive)"""
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 连接与建表
def home() -> Path:
    """工作区根: env DOCPARSE_HOME 优先(测试隔离), 否则 repo_root(backend 上上级)"""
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
    """建表(幂等)。返回实际 DB 路径便于观测面回显。"""
    conn = connect()
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return str(db_path())


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


_LEDGER_SQL = ("INSERT INTO store_ledger(ts,scope,event,verdict,parse_id,detail)"
               " VALUES(?,?,?,?,?,?)")


def _ledger_insert(params: tuple) -> None:
    conn = connect()
    try:
        conn.execute(_LEDGER_SQL, params)
        conn.commit()
    finally:
        conn.close()


def ledger(event: str, verdict: str = "unknown", scope: str = "",
           parse_id: str = "", detail: str = "") -> None:
    """落库流水: 一切降级都必须在此留痕(红线②不允许静默失败的存储侧落点)

    本函数**自身不得抛异常**: 它是 store_document / mirror_rows 的错误处理器,
    若连它都抛, "永不抛异常"契约即破。冒烟实测踩过: DB 表尚未建时
    mirror_rows 失败 → 转调 ledger 记账 → ledger 也 "no such table" →
    异常穿透到调用方, 真实的落库失败原因被二次异常掩盖。
    故首次失败即补建表重试一次, 仍失败只写日志。
    """
    params = (utcnow(), scope, event, verdict, parse_id, detail[:2000])
    try:
        _ledger_insert(params)
    except Exception:
        try:
            init_db()
            _ledger_insert(params)
        except Exception as e:
            logger.warning("document_store ledger 写入失败(%s/%s): %s", event, scope, e)


# ---------------------------------------------------------------- 内容键
def content_key(row: dict) -> str:
    """确定性主键: 同租户同源同页同文 ⇒ 同 id(sha256 hex 恰 64 字符)

    content_text 参与散列 ⇒ 文档改版后新块是新行而不是覆盖旧行, 历史可追。
    """
    raw = "|".join(str(row.get(k, "") or "") for k in (
        "tenant_id", "source_type", "source_id", "source_uri", "page_no", "content_text"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_row(row: dict, *, parse_id: str = "") -> dict:
    """blocks_to_omni_rows 的输出 → 本层落库行(id 换内容键, 原 block_id 留档)

    不改入参(调用方还要拿原始 rows 去写 PG / 回显), 只产出新字典。
    """
    out = dict(row)
    block_id = str(out.get("id") or "")
    out["block_id"] = block_id
    out["id"] = content_key(out)
    out["parse_id"] = parse_id or out.get("parse_id", "")
    tags = out.get("risk_tags")
    if not isinstance(tags, str):
        out["risk_tags_json"] = json.dumps(tags or [], ensure_ascii=False)
    else:
        out["risk_tags_json"] = tags
    out.pop("risk_tags", None)
    # 向量列一律丢弃: 本服务不猜向量(见模块 docstring)
    for k in ("embedding_text", "embedding_image", "embedding_audio", "embedding_video"):
        out.pop(k, None)
    out["embedding_status"] = "pending"
    out["mirrored_at"] = utcnow()
    return out


# ---------------------------------------------------------------- 本地镜像写入
_MIRROR_SQL = (
    "INSERT INTO omni_knowledge(id,block_id,parse_id,tenant_id,source_type,source_id,"
    "source_uri,modality,content_text,content_html,page_no,timestamp_sec,video_start_sec,"
    "video_end_sec,speaker_id,risk_tags_json,embedding_status,created_at,updated_at,"
    "mirrored_at,pg_synced,pg_error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,'') "
    "ON CONFLICT(id) DO UPDATE SET block_id=excluded.block_id,parse_id=excluded.parse_id,"
    "content_text=excluded.content_text,content_html=excluded.content_html,"
    "risk_tags_json=excluded.risk_tags_json,updated_at=excluded.updated_at,"
    "mirrored_at=excluded.mirrored_at"
)


def _mirror_params(r: dict) -> tuple:
    return (r["id"], r.get("block_id", ""), r.get("parse_id", ""),
            r.get("tenant_id", "default"), r.get("source_type", "document"),
            r.get("source_id", ""), r.get("source_uri", ""), r.get("modality", "text"),
            r.get("content_text", ""), r.get("content_html", ""),
            r.get("page_no"), r.get("timestamp_sec"), r.get("video_start_sec"),
            r.get("video_end_sec"), r.get("speaker_id"),
            r.get("risk_tags_json", "[]"), r.get("embedding_status", "pending"),
            r.get("created_at") or utcnow(), r.get("updated_at") or utcnow(),
            r.get("mirrored_at") or utcnow())


def mirror_rows(rows: list[dict], *, parse_id: str = "") -> dict:
    """写本地镜像(幂等 upsert)。返回 {written, updated_total, error}

    整批一个事务: 半批成功半批失败会让 parse_ledger.rows_mirrored 与真实行数
    对不上, 观测面就成了说谎的口径。失败即整批回滚并记 error 事件。
    """
    norm = [normalize_row(r, parse_id=parse_id) for r in (rows or [])]
    if not norm:
        return {"written": 0, "total": knowledge_count(), "error": ""}
    conn = connect()
    try:
        conn.executemany(_MIRROR_SQL, [_mirror_params(r) for r in norm])
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        ledger(EVENT_ERROR, "incorrect", scope="mirror", parse_id=parse_id,
               detail=f"mirror_failed: {e}")
        logger.error("document_store mirror failed: %s", e)
        return {"written": 0, "total": knowledge_count(), "error": str(e)[:300]}
    finally:
        conn.close()
    ledger(EVENT_MIRROR, "correct", scope="mirror", parse_id=parse_id,
           detail=f"mirrored={len(norm)}")
    return {"written": len(norm), "total": knowledge_count(), "error": ""}


# ---------------------------------------------------------------- PG 写路径
def _pg_driver():
    """psycopg(3, omni_gateway 在用) 优先, 回落 psycopg2。都缺返回 (None, '')"""
    for name in ("psycopg", "psycopg2"):
        try:
            mod = __import__(name)
        except ImportError:
            continue
        except Exception as e:
            logger.warning("document_store: import %s failed: %s", name, e)
            continue
        return mod, name
    return None, ""


def _pg_dsn() -> str:
    """DSN 只来自 env(安全硬规则②: 连接串不进源码)。显式关闭优先于 DSN 存在。"""
    flag = os.environ.get(_ENV_PG_ENABLED, "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return ""
    return os.environ.get(_ENV_PG_DSN, "").strip()


def pg_capability() -> dict:
    """如实上报 PG 写路径可用性(fail-closed: 不谎报可写)"""
    dsn = _pg_dsn()
    driver, driver_name = _pg_driver()
    if not dsn:
        state, why = PG_DISABLED, f"{_ENV_PG_DSN}_not_set"
    elif driver is None:
        state, why = PG_UNAVAILABLE, "no_pg_driver"
    else:
        state, why = PG_OK, ""
    return {
        "enabled": bool(dsn),
        "driver": driver_name,
        "driver_available": driver is not None,
        "dsn_configured": bool(dsn),
        "state": state,
        "reason": why,
        "table": PG_TABLE,
        "columns": list(_PG_COLS),
        "writes_embeddings": False,
    }


def write_pg(rows: list[dict]) -> dict:
    """写 PG 真表(可选路径)。任何失败都只记账, 不向上抛

    为什么 upsert 而不是先 DELETE 整源: 见模块 docstring「不做 DELETE 式整源替换」。
    ON CONFLICT(id) 依赖内容键主键, 重复入库天然幂等。
    risk_tags 直接传 Python list —— psycopg3 与 psycopg2 都会适配成 TEXT[]。
    """
    cap = pg_capability()
    if cap["state"] != PG_OK:
        ledger(EVENT_PG_SKIP, "unknown", scope="pg", detail=f"{cap['state']}:{cap['reason']}")
        return {"ok": False, "written": 0, "status": cap["state"], "error": cap["reason"]}
    if not rows:
        return {"ok": True, "written": 0, "status": PG_OK, "error": ""}

    norm = [normalize_row(r) for r in rows]
    marks = ",".join(["%s"] * len(_PG_COLS))
    updates = ",".join(f"{c}=EXCLUDED.{c}" for c in _PG_COLS if c != "id")
    sql = (f"INSERT INTO {PG_TABLE}({','.join(_PG_COLS)}) VALUES({marks}) "
           f"ON CONFLICT (id) DO UPDATE SET {updates}")

    def _params(r: dict) -> tuple:
        return (r["id"], r.get("tenant_id", "default"), r.get("source_type", "document"),
                r.get("source_id", ""), r.get("source_uri", ""), r.get("modality", "text"),
                r.get("content_text", ""), r.get("content_html", ""), r.get("page_no"),
                r.get("timestamp_sec"), r.get("video_start_sec"), r.get("video_end_sec"),
                r.get("speaker_id"), json.loads(r.get("risk_tags_json") or "[]"),
                r.get("created_at") or utcnow(), r.get("updated_at") or utcnow())

    driver_mod, _ = _pg_driver()
    try:
        conn = driver_mod.connect(_pg_dsn())
        try:
            with conn.cursor() as cur:
                cur.executemany(sql, [_params(r) for r in norm])
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        # 不记 DSN/异常原文里的连接信息: 只取异常类名与截断消息(硬规则⑩)
        msg = f"{e.__class__.__name__}: {e}"[:300]
        ledger(EVENT_ERROR, "incorrect", scope="pg", detail=f"pg_write_failed: {msg}")
        logger.error("document_store pg write failed: %s", msg)
        _mark_pg_error(norm, msg)
        return {"ok": False, "written": 0, "status": PG_ERROR, "error": msg}

    ledger(EVENT_PG_WRITE, "correct", scope="pg", detail=f"pg_written={len(norm)}")
    _mark_pg_ok(norm)
    return {"ok": True, "written": len(norm), "status": PG_OK, "error": ""}


def _mark_pg(ids: list[str], synced: int, err: str) -> None:
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    conn = connect()
    try:
        conn.execute(f"UPDATE omni_knowledge SET pg_synced=?, pg_error=? WHERE id IN ({marks})",
                     [synced, err[:300], *ids])
        conn.commit()
    finally:
        conn.close()


def _mark_pg_ok(norm: list[dict]) -> None:
    _mark_pg([r["id"] for r in norm], 1, "")


def _mark_pg_error(norm: list[dict], err: str) -> None:
    _mark_pg([r["id"] for r in norm], 0, err)


# ---------------------------------------------------------------- 解析台账
def record_parse(meta: dict, *, rows_mirrored: int = 0, rows_pg: int = 0,
                 pg_status: str = PG_DISABLED, request_id: str = "") -> dict:
    """把一次 parse 的 meta 全量落台账。返回 {parse_id, recorded}

    关键指标抽成列(GROUP BY doc_parse / ocr_engine 直接用), meta 原样进
    meta_json 兜底 —— 解析层将来加字段时台账不改 schema 也不丢信息。
    """
    parse_id = str(meta.get("parse_id") or "")
    now = utcnow()
    row = (parse_id, request_id or str(meta.get("request_id") or ""),
           str(meta.get("tenant_id") or "default"), str(meta.get("source_id") or ""),
           str(meta.get("source_uri") or ""), int(bool(meta.get("success"))),
           str(meta.get("doc_parse") or ""), int(meta.get("page_count") or 0),
           int(meta.get("parsed_pages") or 0), int(bool(meta.get("truncated"))),
           str(meta.get("text_backend") or ""), str(meta.get("table_backend") or ""),
           str(meta.get("ocr_engine") or ""), int(meta.get("ocr_pages") or 0),
           int(meta.get("blank_pages") or 0), int(meta.get("table_count") or 0),
           int(meta.get("block_count") or 0), meta.get("confidence_min"),
           int(meta.get("elapsed_ms") or 0), str(meta.get("parsed_at") or now),
           int(rows_mirrored), int(rows_pg), pg_status,
           json.dumps(meta.get("errors") or [], ensure_ascii=False),
           json.dumps(meta.get("degraded") or [], ensure_ascii=False),
           json.dumps(meta, ensure_ascii=False, default=str), now)
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO parse_ledger(parse_id,request_id,tenant_id,source_id,source_uri,"
            "success,doc_parse,page_count,parsed_pages,truncated,text_backend,table_backend,"
            "ocr_engine,ocr_pages,blank_pages,table_count,block_count,confidence_min,"
            "elapsed_ms,parsed_at,rows_mirrored,rows_pg,pg_status,errors_json,degraded_json,"
            "meta_json,stored_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(parse_id) DO UPDATE SET rows_mirrored=excluded.rows_mirrored,"
            "rows_pg=excluded.rows_pg,pg_status=excluded.pg_status,stored_at=excluded.stored_at,"
            "meta_json=excluded.meta_json", row)
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        ledger(EVENT_ERROR, "incorrect", scope="parse_ledger", parse_id=parse_id,
               detail=f"record_parse_failed: {e}")
        logger.error("document_store record_parse failed: %s", e)
        return {"parse_id": parse_id, "recorded": False, "error": str(e)[:300]}
    finally:
        conn.close()
    verdict = "correct" if meta.get("success") else "incorrect"
    ledger(EVENT_PARSE, verdict, scope="parse", parse_id=parse_id,
           detail=f"doc_parse={meta.get('doc_parse')} blocks={meta.get('block_count')} "
                  f"mirrored={rows_mirrored} pg={rows_pg}/{pg_status}")
    return {"parse_id": parse_id, "recorded": True, "error": ""}


def store_document(blocks: list[dict], meta: dict, *, source_type: str = "document",
                   tenant_id: str = "default", write_pg_enabled: bool = True,
                   request_id: str = "", keep_types: tuple[str, ...] | None = None) -> dict:
    """一站式落库: blocks/meta → 镜像 + 台账 + 可选 PG。永不抛异常

    这是解析层的唯一落库入口(routes 与 ensemble 示例都调它), 保证三个动作的
    顺序与记账口径一致: 先镜像(本机必成), 再台账(留痕), PG 最后(可选降级)。
    """
    try:
        from services import document_parser_service as dps
    except ImportError:
        dps = None
    parse_id = str(meta.get("parse_id") or "")
    out = {"success": False, "parse_id": parse_id, "rows": 0, "mirrored": 0,
           "pg": {"ok": False, "written": 0, "status": PG_DISABLED, "error": ""},
           "recorded": False, "error": ""}
    if dps is None:
        out["error"] = "document_parser_service_unavailable"
        ledger(EVENT_ERROR, "incorrect", scope="store_document", parse_id=parse_id,
               detail=out["error"])
        return out

    # 建表放在这里而不是只在 register 装配期: store_document 也会被 ensemble
    # 示例 / 离线脚本直接调用, 那些路径不经过 FastAPI 装配, 缺表即整条链失败。
    try:
        init_db()
    except Exception as e:
        out["error"] = f"init_db_failed: {e.__class__.__name__}: {e}"[:300]
        ledger(EVENT_ERROR, "incorrect", scope="store_document", parse_id=parse_id,
               detail=out["error"])
        return out

    kwargs = {"source_type": source_type, "tenant_id": tenant_id}
    if keep_types is not None:
        kwargs["keep_types"] = keep_types
    try:
        rows = dps.blocks_to_omni_rows(blocks or [], **kwargs)
    except Exception as e:
        out["error"] = f"blocks_to_omni_rows_failed: {e.__class__.__name__}"
        ledger(EVENT_ERROR, "incorrect", scope="store_document", parse_id=parse_id,
               detail=f"{out['error']}: {e}"[:300])
        return out

    mir = mirror_rows(rows, parse_id=parse_id)
    out.update(rows=len(rows), mirrored=mir["written"], error=mir["error"])

    if write_pg_enabled and rows:
        pg = write_pg(rows)
        out["pg"] = pg
    else:
        cap = pg_capability()
        out["pg"] = {"ok": False, "written": 0,
                     "status": cap["state"] if write_pg_enabled else PG_DISABLED,
                     "error": "no_rows" if not rows else cap["reason"]}

    rec = record_parse(meta, rows_mirrored=mir["written"], rows_pg=out["pg"]["written"],
                       pg_status=out["pg"]["status"], request_id=request_id)
    out["recorded"] = bool(rec.get("recorded"))
    # 成功判据 = 镜像与台账都成(红线②: PG 降级不算失败, 镜像丢数据才算)
    out["success"] = bool(mir["written"] == len(rows) and out["recorded"] and not mir["error"])
    return out


# ---------------------------------------------------------------- 读取 API
def knowledge_count(tenant_id: str = "") -> int:
    sql = "SELECT COUNT(*) AS n FROM omni_knowledge"
    args: list = []
    if tenant_id:
        sql += " WHERE tenant_id=?"
        args.append(tenant_id)
    conn = connect()
    try:
        return int(conn.execute(sql, args).fetchone()["n"])
    finally:
        conn.close()


def list_knowledge(*, tenant_id: str = "", source_type: str = "", source_id: str = "",
                   parse_id: str = "", min_page: int | None = None,
                   limit: int = 100, offset: int = 0,
                   with_content: bool = True) -> list[dict]:
    """镜像查询(观测面用)。with_content=False 时截断正文, 避免整页文本灌爆响应"""
    sql = "SELECT * FROM omni_knowledge"
    cond, args = [], []
    for col, val in (("tenant_id", tenant_id), ("source_type", source_type),
                     ("source_id", source_id), ("parse_id", parse_id)):
        if val:
            cond.append(f"{col}=?")
            args.append(val)
    if min_page is not None:
        cond.append("page_no>=?")
        args.append(int(min_page))
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY created_at DESC, id LIMIT ? OFFSET ?"
    args += [int(limit), int(offset)]
    conn = connect()
    try:
        rows = _rows(conn.execute(sql, args))
    finally:
        conn.close()
    for r in rows:
        r["risk_tags"] = json.loads(r.pop("risk_tags_json", "[]") or "[]")
        r["pg_synced"] = bool(r.get("pg_synced"))
        if not with_content:
            for k in ("content_text", "content_html"):
                r[k] = (r.get(k) or "")[:120]
    return rows


def knowledge_counts(*, tenant_id: str = "") -> dict:
    """按 source_type 聚合 + 同步态 + 页分布(观测面主口径)"""
    where = " WHERE tenant_id=?" if tenant_id else ""
    args = [tenant_id] if tenant_id else []
    conn = connect()
    try:
        by_type = {r["source_type"]: r["n"] for r in conn.execute(
            f"SELECT source_type, COUNT(*) AS n FROM omni_knowledge{where}"
            " GROUP BY source_type ORDER BY n DESC", args)}
        by_mod = {r["modality"]: r["n"] for r in conn.execute(
            f"SELECT modality, COUNT(*) AS n FROM omni_knowledge{where}"
            " GROUP BY modality", args)}
        sync = _rows(conn.execute(
            f"SELECT pg_synced, COUNT(*) AS n FROM omni_knowledge{where} GROUP BY pg_synced", args))
        pages = _rows(conn.execute(
            "SELECT MIN(page_no) AS min_page, MAX(page_no) AS max_page,"
            " COUNT(DISTINCT page_no) AS distinct_pages FROM omni_knowledge"
            + (" WHERE tenant_id=?" if tenant_id else ""), args))
        sources = int(conn.execute(
            "SELECT COUNT(DISTINCT source_id) AS n FROM omni_knowledge"
            + (" WHERE tenant_id=? AND source_id<>''" if tenant_id else " WHERE source_id<>''"),
            args).fetchone()["n"])
    finally:
        conn.close()
    pg_synced = sum(r["n"] for r in sync if r["pg_synced"])
    return {
        "total": sum(by_type.values()),
        "by_source_type": by_type,
        "by_modality": by_mod,
        "distinct_sources": sources,
        "pg_synced": pg_synced,
        "pg_pending": sum(r["n"] for r in sync if not r["pg_synced"]),
        "pages": pages[0] if pages else {},
    }


def list_parses(*, doc_parse: str = "", success: int | None = None,
                tenant_id: str = "", limit: int = 50, with_meta: bool = False) -> list[dict]:
    sql = "SELECT * FROM parse_ledger"
    cond, args = [], []
    if doc_parse:
        cond.append("doc_parse=?")
        args.append(doc_parse)
    if success is not None:
        cond.append("success=?")
        args.append(int(success))
    if tenant_id:
        cond.append("tenant_id=?")
        args.append(tenant_id)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY stored_at DESC, parse_id LIMIT ?"
    args.append(int(limit))
    conn = connect()
    try:
        rows = _rows(conn.execute(sql, args))
    finally:
        conn.close()
    for r in rows:
        r["success"] = bool(r.get("success"))
        r["truncated"] = bool(r.get("truncated"))
        r["errors"] = json.loads(r.pop("errors_json", "[]") or "[]")
        r["degraded"] = json.loads(r.pop("degraded_json", "[]") or "[]")
        meta = r.pop("meta_json", "{}") or "{}"
        r["meta"] = json.loads(meta) if with_meta else {}
    return rows


def get_parse(parse_id: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM parse_ledger WHERE parse_id=?", (parse_id,)).fetchone()
        blocks = _rows(conn.execute(
            "SELECT id,block_id,source_type,page_no,pg_synced,created_at"
            " FROM omni_knowledge WHERE parse_id=? ORDER BY page_no, id", (parse_id,)))
    finally:
        conn.close()
    if row is None:
        return None
    out = dict(row)
    out["success"] = bool(out.get("success"))
    out["truncated"] = bool(out.get("truncated"))
    out["errors"] = json.loads(out.pop("errors_json", "[]") or "[]")
    out["degraded"] = json.loads(out.pop("degraded_json", "[]") or "[]")
    out["meta"] = json.loads(out.pop("meta_json", "{}") or "{}")
    out["knowledge_rows"] = blocks
    return out


def parse_stats() -> dict:
    """解析质量聚合: 五级降级分布 / OCR 引擎分布 / 表格产出 / 失败清单

    这是「文档解析到底靠不靠谱」的唯一 SQL 口径 —— doc_parse 分布能直接看出
    多少文档走了 OCR、多少彻底失败(FAILED_NO_TEXT/OCR_UNAVAILABLE/PARSE_ERROR)。
    """
    conn = connect()
    try:
        total = int(conn.execute("SELECT COUNT(*) AS n FROM parse_ledger").fetchone()["n"])
        by_state = {r["doc_parse"]: r["n"] for r in conn.execute(
            "SELECT doc_parse, COUNT(*) AS n FROM parse_ledger GROUP BY doc_parse ORDER BY n DESC")}
        by_ocr = {r["ocr_engine"]: r["n"] for r in conn.execute(
            "SELECT ocr_engine, COUNT(*) AS n FROM parse_ledger"
            " WHERE ocr_engine<>'' GROUP BY ocr_engine ORDER BY n DESC")}
        agg = _rows(conn.execute(
            "SELECT SUM(page_count) AS pages, SUM(parsed_pages) AS parsed_pages,"
            " SUM(ocr_pages) AS ocr_pages, SUM(blank_pages) AS blank_pages,"
            " SUM(table_count) AS tables, SUM(block_count) AS blocks,"
            " SUM(truncated) AS truncated, AVG(elapsed_ms) AS avg_ms,"
            " MAX(elapsed_ms) AS max_ms, MIN(confidence_min) AS conf_min FROM parse_ledger"))[0]
        failures = _rows(conn.execute(
            "SELECT parse_id,source_id,doc_parse,errors_json,stored_at FROM parse_ledger"
            " WHERE success=0 OR doc_parse IN"
            " ('FAILED_NO_TEXT','OCR_UNAVAILABLE','PARSE_ERROR')"
            " ORDER BY stored_at DESC LIMIT 100"))
    finally:
        conn.close()
    for f in failures:
        f["errors"] = json.loads(f.pop("errors_json", "[]") or "[]")
    return {
        "total_parses": total,
        "by_doc_parse": by_state,
        "by_ocr_engine": by_ocr,
        "totals": {k: (int(v) if v is not None and k not in ("avg_ms", "max_ms") else v)
                   for k, v in agg.items()},
        "failures": failures,
        "failure_count": len(failures),
    }


def list_ledger(*, event: str = "", parse_id: str = "", limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM store_ledger"
    cond, args = [], []
    if event:
        cond.append("event=?")
        args.append(event)
    if parse_id:
        cond.append("parse_id=?")
        args.append(parse_id)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    conn = connect()
    try:
        return _rows(conn.execute(sql, args))
    finally:
        conn.close()


def status() -> dict:
    """落库层总览(观测面 /api/docparse/store 的主口径)"""
    path = db_path()
    size = path.stat().st_size if path.exists() else 0
    conn = connect()
    try:
        tables = sorted(r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
    finally:
        conn.close()
    return {
        "success": True,
        "checked_at": utcnow(),
        "db_path": str(path),
        "db_exists": path.exists(),
        "db_bytes": size,
        "tables": tables,
        "knowledge": knowledge_counts(),
        "parses": parse_stats(),
        "pg": pg_capability(),
        "env": {"home": str(home()), "dsn_key": _ENV_PG_DSN, "home_key": _ENV_HOME},
    }
