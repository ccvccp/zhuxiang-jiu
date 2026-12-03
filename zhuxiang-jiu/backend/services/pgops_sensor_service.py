"""PG 运维自治回路 · Sensor 采集面(**只读**)

蓝本对应关系与 9 处修正
------------------------------------------------------------------
蓝本《将传统的 Postg...》L363-451 的 `class SensorAgent` 是本模块的借鉴源。它
把"采什么"想清楚了(pg_stat_statements / pg_statio / pg_locks / 主机性能), 但实现
上有 9 处会直接让自治回路**采到假数据或采不到数据**, 逐条修正如下:

    BUG-S1  `__init__` 里就建两条 PG 连接 ⇒ PG 一挂整个 SensorAgent 构造失败,
            连主机指标也采不到。而"PG 挂了"恰恰是本回路最该采到的事件。
            → 本模块主机侧与 PG 侧**完全解耦**: `collect_host()` 不碰 PG,
              `open_pg()` 惰性建连且失败只降级 PG 那半批。
    BUG-S2  缓存命中率查错表(最严重): 蓝本查 `pg_stat_user_tables` 的
            `shared_blks_hit`/`shared_blks_read` —— 这两列在该视图**不存在**
            (真列在 `pg_statio_user_tables`, 名为 heap_blks_* / idx_blks_*),
            且 `join pg_class c on t.relid=c.oid` 一列没用。真 PG 上直接报
            `column t.shared_blks_hit does not exist` ⇒ 蓝本这条核心指标从来没
            采到过, 而它又是 Analyst 判定的输入。
            → 改查 `pg_statio_user_tables`, 去掉无意义 join, heap+idx 合并算命中率。
    BUG-S3  `sum()` 在空表返回 NULL ⇒ `hit, rd = None, None`, `(hit+rd)>0` 在
            Py3 抛 `TypeError: '>' not supported between 'NoneType' and 'int'`。
            → SQL 侧 `COALESCE(...,0)`, Python 侧再过 `_f()/_i()` 容错取值。
    BUG-S4  慢 SQL 原文直接 INSERT, 零脱敏(违红线①)。
            → sensor 侧先过 `store.redact_query()`; 落库时 store 再脱敏一次
              (redact_query 幂等, 双重脱敏安全, 已在 store 侧证明)。
              **必须在 sensor 侧做**: 本模块返回体会进观测面 GET。
    BUG-S5  `print` 而非 logging, `run_collect` 无异常隔离 ⇒ 任一子采集失败
            整体崩且零留痕(违红线②)。
            → 每项独立 try + `store.ledger()` + logger.warning。
    BUG-S6  阈值 `> 200` 与 `LIMIT 20` 硬编码在 SQL 字面量里, 调参必须改代码。
            → env 可调, 且**走占位符传参**(安全硬规则⑤: 禁止 SQL 字符串拼接;
              若改成 f-string 拼阈值就是新增一条注入面)。
    BUG-S7  两套 PG 凭据(busy/ops)⇒ 两处泄漏面, 且 sensor 对 ops 库有写权限,
            与蓝本 L60 自己写的"Sensor Agent只读, 无任何修改权限"自相矛盾。
            → 本模块只有一个**只读** DSN(复用 `store._pg_dsn()`, 不新造第二套
              凭据来源), 落库全走 sqlite(store 是 pgops 唯一持久层)。
    BUG-S8  `total_time`/`mean_time` 是 PG≤12 旧列名, PG13+ 已改
            `total_exec_time`/`mean_exec_time`。蓝本自称跑 Windows Server 2025 +
            新版 PG ⇒ 这条 SQL 同样报列不存在。
            → `stmt_columns()` 用 `LIMIT 0` + `cursor.description` 探测实际列名,
              在两条**完整 SQL 常量**间二选一(不做列名插值, 免拼接)。
    BUG-S9  蓝本 `ops_slow_sql` 无幂等键 ⇒ 每天采 288 次即 288 份全量重复。
            → store 侧 `id=sha256(snap_time|queryid)`, 同一采集周期内重跑幂等。

只读如何落成**事实**而不是注释承诺
------------------------------------------------------------------
蓝本 L60 写了"Sensor Agent只读, 无任何修改权限", 但它的 `conn_ops` 明明白白在
INSERT。账号权限属部署侧, 代码侧再补一道: `autocommit=True` 后执行
`SET default_transaction_read_only = on` —— 即便 DSN 误配成读写账号, 本会话里的
任何写语句也会被 PG 当场拒掉。

为什么主机指标只采磁盘
------------------------------------------------------------------
本机实测 `psutil` 与 `wmi` 均未安装(蓝本靠 wmi 采 CPU/内存)。缺依赖时的两条路:
伪造 `0.0` 让链路"看起来在跑", 或诚实记 degraded。选后者 —— 伪造的 0 会以
"CPU 一切正常"的姿态参与 Analyst 判定, 比没有数据危害大得多(与 store 侧"不伪造
1536 维随机向量"同源)。磁盘用标准库 `shutil.disk_usage` 必采得到, 且蓝本 L741
的主链路样例("磁盘占用过高 → 清理日志")唯一必需的主机指标就是它。
CPU/内存仅在 psutil 存在时采, 缺失记 unknown 级 degraded(不算故障)。

verdict 三分(安全硬规则强制项③ fail-closed, 且绝不谎报 correct)
------------------------------------------------------------------
    incorrect  真实故障: PG_ERROR / 驱动缺失 / pg_stat_statements 不可用 /
               任一采集项抛异常 / 落库失败
    unknown    人为未启用: 未配 DSN(PG_DISABLED 是**常态不是故障**) —— 既没成功
               也没坏, 最诚实的说法是"不知道"。psutil 缺失属**软缺口**: 只把那条
               台账记成 verdict=unknown, 不改本次采集的整体结论(见 SOFT_GAPS)
    correct    该采的全采到了(软缺口不降级整体结论, 但仍进 degraded 列表可见)

红线对齐
------------------------------------------------------------------
    ① 敏感数据不出对外视图: 慢 SQL 文本在 sensor 侧即脱敏; status() 不回显 DSN、
      不回显绝对路径(只给盘符/目录名)。
    ② 不允许静默失败: 每个采集项独立 try, 降级一律 `store.ledger(EVENT_SKIP)`。
    ③ 关键字段任何路径非空: `run_collect()` 返回键集恒为 RESULT_KEYS 的 11 键,
      全降级路径同样满足。
    ⑩ 不外泄内部细节: PG 连接异常只回显 `exc.__class__.__name__`(psycopg 的
      OperationalError 文本里带 host/user), 完整信息进 logger。
"""

import importlib
import logging
import os
import shutil
import time
from functools import lru_cache
from pathlib import Path

from services import pgops_store_service as store

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- env 旋钮
_ENV_DISK_PATH = "PGOPS_SENSOR_DISK_PATH"
_ENV_SLOW_MEAN_MS = "PGOPS_SENSOR_SLOW_MEAN_MS"
_ENV_SLOW_LIMIT = "PGOPS_SENSOR_SLOW_LIMIT"
_ENV_PG_TIMEOUT = "PGOPS_SENSOR_PG_TIMEOUT"

#: 蓝本口径: `WHERE mean_time > 200 ... LIMIT 20`(L400-406), 只是搬进 env。
DEFAULT_SLOW_MEAN_MS = 200.0
DEFAULT_SLOW_LIMIT = 20
MAX_SLOW_LIMIT = 200
DEFAULT_PG_TIMEOUT = 10.0
MIN_PG_TIMEOUT = 1.0
MAX_PG_TIMEOUT = 60.0

# ---------------------------------------------------------------- 指标名与来源
M_DISK_USED_PCT = "host_disk_used_pct"
M_DISK_FREE_GB = "host_disk_free_gb"
M_CPU_USAGE = "host_cpu_usage"
M_MEM_USED_PCT = "host_mem_used_pct"
M_CACHE_HIT_RATE = "pg_cache_hit_rate"
M_ACTIVE_CONN = "pg_active_conn"
M_LOCK_WAIT = "pg_lock_wait_count"

DISK_METRICS = (M_DISK_USED_PCT, M_DISK_FREE_GB)
PSUTIL_METRICS = (M_CPU_USAGE, M_MEM_USED_PCT)
PG_METRICS = (M_CACHE_HIT_RATE, M_ACTIVE_CONN, M_LOCK_WAIT)

#: 蓝本用 `"windows"` 作 source; 本仓跨平台 ⇒ 改 host。`"postgres"` 沿用蓝本。
SOURCE_HOST = "host"
SOURCE_PG = "postgres"

# ---------------------------------------------------------------- 台账事件
SCOPE = "sensor"
EVENT_COLLECT = "collect"
EVENT_SKIP = "collect_skip"
# 刻意**不用** store.EVENT_EXECUTE: 那一类是 Executor 的真实执行留痕, 也是
# `recent_fail_count()` 熔断计数的唯一来源。采集失败不该触发自动执行熔断。

V_CORRECT = "correct"
V_INCORRECT = "incorrect"
V_UNKNOWN = "unknown"

#: unknown 级降级(人为未装可选依赖), 不参与 verdict 的 incorrect 判定。
SOFT_GAPS = ("cpu_memory:psutil_not_installed",)

#: `run_collect()` 返回结构的键集(红线③: 任何路径恒定)。
RESULT_KEYS = ("ok", "verdict", "collect_time", "elapsed_ms", "pg_state",
               "host", "pg", "slow_sql", "metrics_rows", "slow_rows", "degraded")

# ---------------------------------------------------------------- SQL 常量
# 蓝本 BUG-S2: 它查的是 pg_stat_user_tables(无 shared_blks_* 列)。真列在
# pg_statio_user_tables, 且堆表与索引要一起算才是"实例缓存命中率"。
# COALESCE 是 BUG-S3 的解药: 空库时 SUM 返回 NULL, Py3 里 None > 0 直接 TypeError。
_SQL_CACHE_HIT = (
    "SELECT COALESCE(SUM(heap_blks_hit),0), COALESCE(SUM(heap_blks_read),0),"
    " COALESCE(SUM(idx_blks_hit),0), COALESCE(SUM(idx_blks_read),0)"
    " FROM pg_statio_user_tables")

# 活跃连接数。'active' 走占位符而不是写进字面量: 它是**值**, 安全硬规则⑤。
_SQL_ACTIVE_CONN = "SELECT count(*) FROM pg_stat_activity WHERE state = %s"
_SQL_LOCK_WAIT = "SELECT count(*) FROM pg_locks WHERE NOT granted"

# 两条完整常量二选一(BUG-S8), 列名不做任何插值。定位顺序即 snapshot_slow_sql
# 的解析顺序: 0 queryid / 1 query / 2 calls / 3 total / 4 mean / 5 rows /
# 6 blks_hit / 7 blks_read / 8 datname。
# 蓝本没取 dbid ⇒ 多库实例里根本分不清慢 SQL 属于哪个库, 这里补 LEFT JOIN。
_SQL_SLOW_LEGACY = (
    "SELECT s.queryid, s.query, s.calls, s.total_time, s.mean_time, s.rows,"
    " s.shared_blks_hit, s.shared_blks_read, d.datname"
    " FROM pg_stat_statements s"
    " LEFT JOIN pg_database d ON d.oid = s.dbid"
    " WHERE s.mean_time > %s"
    " ORDER BY s.total_time DESC"
    " LIMIT %s")

_SQL_SLOW_MODERN = (
    "SELECT s.queryid, s.query, s.calls, s.total_exec_time, s.mean_exec_time, s.rows,"
    " s.shared_blks_hit, s.shared_blks_read, d.datname"
    " FROM pg_stat_statements s"
    " LEFT JOIN pg_database d ON d.oid = s.dbid"
    " WHERE s.mean_exec_time > %s"
    " ORDER BY s.total_exec_time DESC"
    " LIMIT %s")

_SQL_PROBE_STMT = "SELECT * FROM pg_stat_statements LIMIT 0"
_SQL_READ_ONLY = "SET default_transaction_read_only = on"


# ---------------------------------------------------------------- 取值容错
def _at(vals: tuple, idx: int) -> object:
    """定位取值。蓝本靠 DictCursor 按列名取, 本模块**不依赖 cursor factory**
    (psycopg2/psycopg3 的 dict 行构造方式不同, 依赖它就等于把可测性交给驱动),
    因此 SQL 的列顺序就是契约, 越界一律 None。
    """
    try:
        return vals[idx]
    except (IndexError, TypeError):
        return None


def _f(vals: tuple, idx: int) -> float:
    """float 容错取值(BUG-S3): 缺失/NULL/畸形一律 0.0, 绝不抛。"""
    try:
        return float(_at(vals, idx) or 0)
    except (TypeError, ValueError):
        return 0.0


def _i(vals: tuple, idx: int) -> int:
    try:
        return int(_at(vals, idx) or 0)
    except (TypeError, ValueError):
        return 0


def _safe_err(exc: BaseException, *, with_msg: bool = True) -> str:
    """异常 → 可回显短串(安全硬规则⑩)。

    `with_msg=False` 用于**连接类**异常: psycopg 的 OperationalError 文本里带
    host/user/dbname, 而本模块返回体会直接进观测面 GET。完整信息走 logger。
    """
    name = exc.__class__.__name__
    if not with_msg:
        return name
    text = " ".join(str(exc).split())[:160]
    dsn = store._pg_dsn()
    if dsn and dsn in text:
        text = text.replace(dsn, "<dsn>")
    return f"{name}: {text}" if text else name


def _row(name: str, value: float, ts: str, source: str, tags: dict) -> dict:
    """`store.record_metrics()` 要求的行形状(必需键见其 docstring)。"""
    return {"metric_name": name, "metric_value": value, "collect_time": ts,
            "source": source, "tags": tags}


def _degrade(degraded: list, ref: str, exc: BaseException,
             *, verdict: str = V_INCORRECT, detail: str = "") -> None:
    """降级三件套: 进 degraded 列表 + 写日志 + 写台账(红线②不许静默)。"""
    text = detail or _safe_err(exc)
    degraded.append(f"{ref}:{text}")
    logger.warning("pgops sensor 采集项 %s 降级: %s", ref, text)
    store.ledger(EVENT_SKIP, verdict=verdict, scope=SCOPE, ref_id=ref, detail=text)


def _close(conn: object) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception as e:
        logger.warning("pgops sensor 关闭 PG 连接失败: %s", _safe_err(e))


@lru_cache(maxsize=1)
def _psutil() -> object | None:
    """可选依赖探测(缺失是**常态**: 本机实测未装)。缓存 ⇒ 每次采集不重复 import。

    测试注入假 psutil 时直接 monkeypatch 本函数即可。
    """
    try:
        return importlib.import_module("psutil")
    except ImportError:
        return None


# ---------------------------------------------------------------- env 解析
def pg_timeout() -> float:
    """PG 连接超时(秒), 钳制 [1,60]。不可解析回落默认 —— 采集面不该因配置手滑而瘫。"""
    raw = os.environ.get(_ENV_PG_TIMEOUT, "").strip()
    if not raw:
        return DEFAULT_PG_TIMEOUT
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_PG_TIMEOUT
    return min(max(val, MIN_PG_TIMEOUT), MAX_PG_TIMEOUT)


def slow_mean_ms() -> float:
    """慢 SQL 阈值(毫秒)。蓝本把 `> 200` 写死在 SQL 字面量里(BUG-S6)。"""
    raw = os.environ.get(_ENV_SLOW_MEAN_MS, "").strip()
    if not raw:
        return DEFAULT_SLOW_MEAN_MS
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_SLOW_MEAN_MS
    return val if val >= 0 else DEFAULT_SLOW_MEAN_MS


def slow_limit() -> int:
    """单次快照取前 N 条(蓝本口径 20)。上限 MAX_SLOW_LIMIT: 采集查询本身要限流
    (蓝本 L102 风险5), 放开到几万条就是拿业务库给运维工具陪葬。
    """
    raw = os.environ.get(_ENV_SLOW_LIMIT, "").strip()
    if not raw:
        return DEFAULT_SLOW_LIMIT
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_SLOW_LIMIT
    if val < 1:
        return DEFAULT_SLOW_LIMIT
    return min(val, MAX_SLOW_LIMIT)


def disk_path() -> Path:
    """磁盘采集锚点。env 优先, 否则 `store.home()`。

    安全硬规则⑧: env 是外部输入 ⇒ `resolve()` 归一 + 存在性校验, 不存在回落 home。
    这里只把它交给 `shutil.disk_usage` 取三个容量数字, 不读文件内容也不落盘,
    因此"回落"即足够(不存在写出预期根目录的可能)。
    """
    home = store.home()
    raw = os.environ.get(_ENV_DISK_PATH, "").strip()
    if not raw:
        return home
    try:
        cand = Path(raw).resolve()
    except OSError:
        return home
    return cand if cand.exists() else home


def _disk_label(path: Path) -> str:
    """观测面用的磁盘标识: 只给盘符或末级目录名, **不给绝对路径**(红线①)。"""
    return path.drive or path.name or "unknown"


# ---------------------------------------------------------------- 能力自述
def status() -> dict:
    """能力自述(观测面 GET 直接回显, 也是"能不能采"的前置判据)。

    红线①/硬规则⑩: 只回显"是否配了 DSN"与驱动名, 绝不回显 DSN 本身(含口令);
    磁盘只回显盘符/目录名。
    """
    cap = store.pg_capability()
    path = disk_path()
    has_psutil = _psutil() is not None
    return {
        "read_only": True,
        "writes_embeddings": False,
        "pg": {
            "state": cap["state"],
            "driver": cap["driver"],
            "driver_available": cap["driver_available"],
            "dsn_configured": cap["dsn_configured"],
            "reason": cap["reason"],
            "timeout_seconds": pg_timeout(),
        },
        "host": {
            "disk_anchor": _disk_label(path),
            "psutil_available": has_psutil,
            "metrics": DISK_METRICS + PSUTIL_METRICS if has_psutil else DISK_METRICS,
        },
        "slow_sql": {"min_mean_ms": slow_mean_ms(), "limit": slow_limit()},
        "metric_names": {"host": DISK_METRICS + PSUTIL_METRICS, "pg": PG_METRICS},
    }


# ---------------------------------------------------------------- 主机侧采集
def collect_host() -> dict:
    """主机指标。返回 {rows, collected, degraded, backend}; rows 可直接喂
    `store.record_metrics()`。**不碰 PG**(BUG-S1 的解耦要求)。

    磁盘失败记 incorrect(标准库都拿不到容量说明锚点真有问题); psutil 缺失记
    unknown(人为未装可选依赖, 不是故障)—— 二者的 verdict 分野见 `_verdict()`。
    """
    ts = store.utcnow()
    rows: list[dict] = []
    collected: list[str] = []
    degraded: list[str] = []
    path = disk_path()
    label = _disk_label(path)

    try:
        usage = shutil.disk_usage(str(path))
        total = float(usage.total or 0)
        pct = (float(usage.used) / total * 100.0) if total > 0 else 0.0
        free_gb = float(usage.free) / (1024 ** 3)
        rows.append(_row(M_DISK_USED_PCT, pct, ts, SOURCE_HOST, {"anchor": label}))
        rows.append(_row(M_DISK_FREE_GB, free_gb, ts, SOURCE_HOST, {"anchor": label}))
        collected.extend(DISK_METRICS)
    except OSError as e:
        _degrade(degraded, "disk", e)

    mod = _psutil()
    if mod is None:
        # 诚实报缺: 不伪造 0.0。伪造的"CPU 0%"会以正常姿态参与 Analyst 判定。
        _degrade(degraded, "cpu_memory", RuntimeError("psutil_not_installed"),
                 verdict=V_UNKNOWN,
                 detail="psutil_not_installed=>不采 CPU/内存(拒绝伪造 0.0)")
    else:
        try:
            cpu = mod.cpu_percent(interval=None)
            mem = mod.virtual_memory()
            rows.append(_row(M_CPU_USAGE, cpu, ts, SOURCE_HOST, {"type": "cpu"}))
            rows.append(_row(M_MEM_USED_PCT, mem.percent, ts, SOURCE_HOST,
                             {"type": "memory"}))
            collected.extend(PSUTIL_METRICS)
        except Exception as e:
            _degrade(degraded, "cpu_memory", e)

    return {"rows": rows, "collected": collected, "degraded": degraded,
            "backend": "shutil+psutil" if mod is not None else "shutil"}


# ---------------------------------------------------------------- PG 侧采集
def open_pg() -> tuple:
    """建**只读**会话。返回 `(conn, state, reason)`; conn 为 None 时 state 必非 ok。

    四态直接复用 `store.pg_capability()`, 不另造一套语义:
        PG_DISABLED    未配 DSN 或显式关闭 —— 常态, 不是故障
        PG_UNAVAILABLE 配了 DSN 但 psycopg/psycopg2 均缺失(本机现状)
        PG_OK          连上了且只读会话已生效
        PG_ERROR       连接/SET 报错 —— 唯一算真实故障的一态
    """
    cap = store.pg_capability()
    if cap["state"] != store.PG_OK:
        return None, cap["state"], cap["reason"]
    mod, driver = store._pg_driver()
    dsn = store._pg_dsn()
    conn = None
    try:
        try:
            conn = mod.connect(dsn, connect_timeout=int(pg_timeout()))
        except TypeError:
            conn = mod.connect(dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(_SQL_READ_ONLY)
    except Exception as e:
        # 回显只给类名(硬规则⑩), 完整信息进日志。
        logger.warning("pgops sensor PG 连接失败 driver=%s err=%s", driver, _safe_err(e))
        detail = _safe_err(e, with_msg=False)
        _close(conn)
        store.ledger(EVENT_SKIP, verdict=V_INCORRECT, scope=SCOPE,
                     ref_id="pg_connect", detail=detail)
        return None, store.PG_ERROR, detail
    return conn, store.PG_OK, f"driver={driver} read_only=on"


def _one(cur, sql: str, params: tuple = ()) -> tuple:
    """执行并取首行(tuple)。无行返回空 tuple ⇒ 上层 `_f/_i` 一律得 0。"""
    cur.execute(sql, params)
    row = cur.fetchone()
    return tuple(row) if row is not None else ()


def stmt_columns(cur) -> set:
    """探测 `pg_stat_statements` 的实际列名(BUG-S8 的解法)。

    用 `LIMIT 0` + `cursor.description` 而不是查 information_schema: 扩展视图在
    部分发行版/pgbouncer 前置下 information_schema 里查不到, 而 LIMIT 0 既不扫表
    也必然反映**当前连接真能看到的列**。探测失败返回空集 ⇒ 上层判"扩展不可用"。
    """
    try:
        cur.execute(_SQL_PROBE_STMT)
        desc = cur.description or ()
    except Exception as e:
        logger.warning("pgops sensor pg_stat_statements 列探测失败: %s", _safe_err(e))
        return set()
    return {str(c[0]) for c in desc}


def collect_pg(conn) -> dict:
    """采 PG 侧三项指标。返回 {rows, collected, degraded}。

    吃**已建好的连接**而不是内部建连: 这样测试可以注入假 conn(只需 `.cursor()`)
    覆盖列缺失/NULL/畸形值全部分支, 而不必为了跑单元测试去装一个 PG。
    state/reason 由 `open_pg()` 负责, 本函数不重复表达。
    """
    ts = store.utcnow()
    rows: list[dict] = []
    collected: list[str] = []
    degraded: list[str] = []

    # ① 缓存命中率(BUG-S2/S3 的正面写法)
    try:
        with conn.cursor() as cur:
            vals = _one(cur, _SQL_CACHE_HIT)
        hit = _f(vals, 0) + _f(vals, 2)
        read = _f(vals, 1) + _f(vals, 3)
        total = hit + read
        # 空库(total==0)记 100 而不是 0: "没有读盘"与"全部读盘"必须可区分,
        # 记 0 会让 Analyst 把刚建好的空库判成缓存失效。
        rate = (hit / total * 100.0) if total > 0 else 100.0
        rows.append(_row(M_CACHE_HIT_RATE, rate, ts, SOURCE_PG, {"scope": "heap+idx"}))
        collected.append(M_CACHE_HIT_RATE)
    except Exception as e:
        _degrade(degraded, M_CACHE_HIT_RATE, e)

    # ② 活跃连接数
    try:
        with conn.cursor() as cur:
            vals = _one(cur, _SQL_ACTIVE_CONN, ("active",))
        rows.append(_row(M_ACTIVE_CONN, _f(vals, 0), ts, SOURCE_PG, {}))
        collected.append(M_ACTIVE_CONN)
    except Exception as e:
        _degrade(degraded, M_ACTIVE_CONN, e)

    # ③ 锁等待数(蓝本 L739 动态熔断的输入之一: 执行中锁等待飙升 ⇒ 立刻终止)
    try:
        with conn.cursor() as cur:
            vals = _one(cur, _SQL_LOCK_WAIT)
        rows.append(_row(M_LOCK_WAIT, _f(vals, 0), ts, SOURCE_PG, {}))
        collected.append(M_LOCK_WAIT)
    except Exception as e:
        _degrade(degraded, M_LOCK_WAIT, e)

    return {"rows": rows, "collected": collected, "degraded": degraded}


def snapshot_slow_sql(conn, *, min_mean_ms: float | None = None,
                      limit: int | None = None) -> dict:
    """慢 SQL 快照。返回键集恒定: {ok, count, rows, degraded, stmt_variant,
    min_mean_ms, limit}。rows 里的 query **已脱敏**(BUG-S4), 可直接进返回体。

    阈值与 LIMIT 一律走占位符(硬规则⑤), 列名按探测结果在两条完整常量间二选一。
    """
    thr = slow_mean_ms() if min_mean_ms is None else min_mean_ms
    top = slow_limit() if limit is None else limit
    ts = store.utcnow()
    base = {"ok": False, "count": 0, "rows": [], "degraded": [],
            "stmt_variant": "", "min_mean_ms": thr, "limit": top}
    try:
        with conn.cursor() as cur:
            cols = stmt_columns(cur)
            if not cols:
                raise LookupError("pg_stat_statements 不可用(列探测失败或未启用扩展)")
            modern = "mean_exec_time" in cols
            cur.execute(_SQL_SLOW_MODERN if modern else _SQL_SLOW_LEGACY, (thr, top))
            fetched = cur.fetchall() or []
    except Exception as e:
        _degrade(base["degraded"], "slow_sql", e)
        return base

    rows: list[dict] = []
    for raw in fetched:
        vals = tuple(raw)
        # store 侧 queryid 是 TEXT(蓝本 PG 侧是 BIGINT)⇒ 必须 str(), 否则
        # record_slow_sql 的"非空校验"会把整数 0 之外的值也当空丢掉。
        queryid = str(_at(vals, 0) or "").strip()
        if not queryid:
            continue
        rows.append({
            "queryid": queryid,
            "snap_time": ts,
            "db_name": str(_at(vals, 8) or ""),
            "query": store.redact_query(str(_at(vals, 1) or "")),
            "calls": _i(vals, 2),
            "total_time": _f(vals, 3),
            "mean_time": _f(vals, 4),
            "rows": _i(vals, 5),
            "shared_blks_hit": _i(vals, 6),
            "shared_blks_read": _i(vals, 7),
        })
    base.update({"ok": True, "count": len(rows), "rows": rows,
                 "stmt_variant": "modern" if modern else "legacy"})
    return base


# ---------------------------------------------------------------- 顶层编排
def _verdict(pg_state: str, degraded: list) -> str:
    """verdict 三分(见模块 docstring)。`SOFT_GAPS` 里的项不算故障。"""
    hard = [d for d in degraded if not d.startswith(SOFT_GAPS)]
    if hard or pg_state in (store.PG_ERROR, store.PG_UNAVAILABLE):
        return V_INCORRECT
    if pg_state == store.PG_DISABLED:
        return V_UNKNOWN
    return V_CORRECT


def _persist(name: str, res: dict, degraded: list) -> None:
    """落库结果检查。sqlite 是本回路的唯一真值, 写失败必须留痕(红线②)。"""
    if res.get("ok"):
        return
    err = str(res.get("error") or "unknown")
    degraded.append(f"{name}_persist:{err}")
    logger.warning("pgops sensor 落库失败 %s: %s", name, err)
    store.ledger(EVENT_SKIP, verdict=V_INCORRECT, scope=SCOPE,
                 ref_id=f"{name}_persist", detail=err)


def run_collect(*, persist: bool = True) -> dict:
    """一次完整采集。返回键集恒为 `RESULT_KEYS`(红线③), 任何降级路径同样满足。

    `persist=False` 只采不落库(观测面"试采一次"与单元测试用)。
    主机侧与 PG 侧各自独立 try: 任一侧整体崩掉, 另一侧的结果仍然要能返回。
    """
    started = time.monotonic()
    ts = store.utcnow()
    degraded: list[str] = []

    host_out = {"rows": 0, "collected": [], "degraded": [], "backend": "none"}
    try:
        h = collect_host()
        host_out = {"rows": len(h["rows"]), "collected": h["collected"],
                    "degraded": h["degraded"], "backend": h["backend"]}
        degraded.extend(h["degraded"])
        if persist and h["rows"]:
            _persist("host", store.record_metrics(h["rows"]), degraded)
    except Exception as e:
        _degrade(degraded, "host", e)
        host_out["degraded"] = [d for d in degraded if d.startswith("host")]

    pg_out = {"rows": 0, "collected": [], "degraded": [],
              "state": store.PG_DISABLED, "reason": ""}
    slow_out = {"ok": False, "count": 0, "degraded": [], "stmt_variant": ""}
    conn, state, reason = open_pg()
    pg_out["state"] = state
    pg_out["reason"] = reason
    if conn is None:
        # PG_DISABLED 是常态 ⇒ 不写 degraded(否则本机每次采集都判 incorrect)。
        if state != store.PG_DISABLED:
            degraded.append(f"pg:{state}:{reason}")
    else:
        try:
            p = collect_pg(conn)
            pg_out["rows"] = len(p["rows"])
            pg_out["collected"] = p["collected"]
            pg_out["degraded"] = p["degraded"]
            degraded.extend(p["degraded"])
            if persist and p["rows"]:
                _persist("pg", store.record_metrics(p["rows"]), degraded)

            s = snapshot_slow_sql(conn)
            slow_out = {"ok": bool(s["ok"]), "count": s["count"],
                        "degraded": s["degraded"], "stmt_variant": s["stmt_variant"]}
            degraded.extend(s["degraded"])
            if persist and s["rows"]:
                _persist("slow_sql", store.record_slow_sql(s["rows"]), degraded)
        except Exception as e:
            _degrade(degraded, "pg", e)
        finally:
            _close(conn)

    verdict = _verdict(state, degraded)
    out = {
        "ok": verdict != V_INCORRECT,
        "verdict": verdict,
        "collect_time": ts,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "pg_state": state,
        "host": host_out,
        "pg": pg_out,
        "slow_sql": slow_out,
        "metrics_rows": host_out["rows"] + pg_out["rows"],
        "slow_rows": slow_out["count"],
        "degraded": degraded,
    }
    # 每次采集汇总一条台账。ref_id 用 collect_time ⇒ 与 ops_metrics 的幂等键同源,
    # 重跑同一周期不会在台账里留下两条无法对应的记录。
    store.ledger(EVENT_COLLECT, verdict=verdict, scope=SCOPE, ref_id=ts,
                 detail=(f"metrics={out['metrics_rows']} slow={out['slow_rows']}"
                         f" pg={state} degraded={len(degraded)}"))
    return out
