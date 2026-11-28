"""85号·采集运行台账(CrawlRun, 批次 B1)

为什么需要这一层: crawl_job 表只存「最后一次」状态(status/last_run_at/error_msg),
连续失败次数原先记在 drama85_scheduler.FAIL_STREAK 这个进程内 dict 里 ——
进程重启即清零, 告警阈值形同虚设。本模块把每次运行落成一行不可变台账,
连续失败数由 DB 尾序推得, 重启不失忆。

落点纪律:
  - 独立 SQLite 文件, 不挂 models.Base、不用 db.engine(后者绑死 MySQL,
    且台账要在 MySQL 不可达时仍可写 —— 正是最需要记录的时刻);
  - 写失败即抛 RunLogUnavailable, 绝不静默(台账是审计真值, 静默丢失=审计面失明);
  - SQL 一律占位符 + 参数绑定; 错误串只含异常类型名与截断消息, 不外泄堆栈/路径。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

__all__ = ["ALARM_CODES", "FAIL_STREAK_ALARM", "SHARE_POOL_SOURCES",
           "STATUS_VALUES", "RunLogUnavailable", "check", "fail_streak",
           "main", "recent", "record", "runlog_path", "sources"]

STATUS_VALUES = ("success", "failed", "skipped")

# 连续失败数的扫描窗口: 取尾序 50 行足以覆盖「连续 ≥ ALARM_THRESHOLD」判定,
# 又避免把整表拉进内存(台账按次追加, 长期可达数千行)
_STREAK_SCAN = 50

# ---------- B2 巡检阈值(单一真值源: drama85_scheduler.ALARM_THRESHOLD 复用此处) ----------

FAIL_STREAK_ALARM = 2      # 连续失败 ≥ 此值即告警
STALE_HOURS = 26           # 尾行距今超过此小时数视为断流(日更周期 24h + 2h 抖动容忍)
LINK_MIN_TOTAL = 10        # linked+unlinked 样本下限: 低于此数比率无统计意义, 不判
LINK_MIN_RATIO = 0.5       # 关联率下限
# 共享池双端点: persist_once() 一次覆盖两行, 当日无成功行 = 快照断供
SHARE_POOL_SOURCES = ("share_pool_8510", "share_pool_8511")
# 六类告警码(顺序即输出排序优先级)
ALARM_CODES = ("FAIL_STREAK", "PARSE_ZERO", "LINK_LOW", "STALE",
               "SCHEMA_DRIFT", "SNAP_MISS")

_SCHEMA_SCRIPT = "drama85_schema_migrate.py"
_SCHEMA_TIMEOUT = 180      # 探测子进程超时(秒): 内部要连 MySQL, 挂住时必须能收场

_DDL = """
CREATE TABLE IF NOT EXISTS crawl_run (
    run_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    url         TEXT,
    status      TEXT NOT NULL,
    started_at  TEXT,
    finished_at TEXT NOT NULL,
    items       INTEGER,
    snap_new    INTEGER,
    snap_dup    INTEGER,
    linked      INTEGER,
    unlinked    INTEGER,
    error_code  TEXT,
    detail      TEXT,
    period      TEXT
)
""".strip()

_DDL_INDEX = ("CREATE INDEX IF NOT EXISTS idx_crawl_run_source "
              "ON crawl_run (source, run_id)")

# 列名/表名是模块常量(非外部输入), 值一律 ? 绑定 ⇒ 拼串只拼常量片段
_SELECT_COLS = ("run_id, source, url, status, started_at, finished_at, items, "
                "snap_new, snap_dup, linked, unlinked, error_code, detail, period")
_SQL_RECENT_ALL = ("SELECT " + _SELECT_COLS +
                   " FROM crawl_run ORDER BY run_id DESC LIMIT ?")
_SQL_RECENT_SRC = ("SELECT " + _SELECT_COLS +
                   " FROM crawl_run WHERE source = ? ORDER BY run_id DESC LIMIT ?")
_SQL_SOURCES = "SELECT DISTINCT source FROM crawl_run ORDER BY source"
_SQL_INSERT = ("INSERT INTO crawl_run (source, url, status, started_at, finished_at, "
               "items, snap_new, snap_dup, linked, unlinked, error_code, detail, period) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")

_ALLOWED_SUFFIXES = frozenset({".sqlite3", ".db"})


class RunLogUnavailable(RuntimeError):
    """台账库不可用(打不开/写不进/表缺失)。消息只含异常类型名与截断文本。"""

    code = "RUNLOG_UNAVAILABLE"


def runlog_path() -> Path:
    """台账库路径: 环境变量 DRAMA85_RUNLOG_DB 优先, 否则 backend 同目录默认文件。

    外部可控 ⇒ resolve 后必须校验: 拒指向目录(直接 OSError)、拒非
    .sqlite3/.db 后缀(防借环境变量覆盖任意文件, 安全硬规则⑧)。
    """
    raw = os.environ.get("DRAMA85_RUNLOG_DB") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "drama85_runlog.sqlite3")
    p = Path(raw).expanduser().resolve()
    if p.is_dir():
        raise RunLogUnavailable(f"台账路径是目录: {p.name}")
    if p.suffix.lower() not in _ALLOWED_SUFFIXES:
        raise RunLogUnavailable(
            f"台账路径后缀不在白名单: {p.suffix or p.name}")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RunLogUnavailable(
            f"{type(e).__name__}: {str(e)[:200]}") from None
    return p


def _connect() -> sqlite3.Connection:
    """开台账库并确保 DDL 就位。任何失败一律 RunLogUnavailable, 绝不静默放行。

    不动 PRAGMA foreign_keys(安全硬规则⑨); from None 抑制 traceback 链,
    防内部路径/堆栈经异常外泄(安全硬规则⑩)。
    """
    try:
        conn = sqlite3.connect(str(runlog_path()), timeout=10)
        conn.execute(_DDL)
        conn.execute(_DDL_INDEX)
        conn.commit()
    except (sqlite3.Error, OSError) as e:
        raise RunLogUnavailable(
            f"{type(e).__name__}: {str(e)[:200]}") from None
    return conn


def _int_or_none(v) -> int | None:
    """数值列归一: 非法值留 None 而不是崩(台账宁缺勿假, 不造数)。"""
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def record(source: str, url: str | None, status: str, *,
           counts: dict | None = None, error_code: str | None = None,
           detail: str | None = None, period: str | None = None,
           started_at: str | None = None) -> int:
    """追加一行运行台账, 返回 run_id。

    counts 取 items/snap_new/snap_dup/linked/unlinked 五项, 缺项留 None。
    """
    if status not in STATUS_VALUES:
        allowed = "/".join(STATUS_VALUES)
        raise ValueError(f"非法 status={status!r}, 只允许 {allowed}")
    now = datetime.now().isoformat(timespec="seconds")
    c = counts or {}
    row = (str(source), url, status, started_at or now, now,
           _int_or_none(c.get("items")), _int_or_none(c.get("snap_new")),
           _int_or_none(c.get("snap_dup")), _int_or_none(c.get("linked")),
           _int_or_none(c.get("unlinked")), error_code, detail, period)
    conn = _connect()
    try:
        cur = conn.execute(_SQL_INSERT, row)
        conn.commit()
        return int(cur.lastrowid or 0)
    except sqlite3.Error as e:
        raise RunLogUnavailable(
            f"{type(e).__name__}: {str(e)[:200]}") from None
    finally:
        # with sqlite3.connect() 只 commit/rollback 不关闭连接, 必须显式 close
        conn.close()


def recent(source: str | None = None, limit: int = 50) -> list[dict]:
    """尾序台账(新→旧), limit 夹取 1..1000。B2 的三类运行告警都由这一查询面推出。"""
    n = max(1, min(_int_or_none(limit) or 50, 1000))
    sql = _SQL_RECENT_SRC if source else _SQL_RECENT_ALL
    params = (source, n) if source else (n,)
    conn = _connect()
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error as e:
        raise RunLogUnavailable(
            f"{type(e).__name__}: {str(e)[:200]}") from None
    finally:
        conn.close()
    return [dict(r) for r in rows]


def sources() -> list[str]:
    """台账里出现过的全部 source(去重, 字典序)。"""
    conn = _connect()
    try:
        rows = conn.execute(_SQL_SOURCES).fetchall()
    except sqlite3.Error as e:
        raise RunLogUnavailable(
            f"{type(e).__name__}: {str(e)[:200]}") from None
    finally:
        conn.close()
    return [r[0] for r in rows]


def fail_streak(source: str) -> int:
    """某源尾序连续失败次数(遇非 failed 即停)。

    取代 drama85_scheduler 的进程内 FAIL_STREAK dict: 重启不失忆。
    """
    n = 0
    for row in recent(source=source, limit=_STREAK_SCAN):
        if row["status"] != "failed":
            break
        n += 1
    return n


# ---------- B2 巡检: 六类告警(全程只读) ----------

def _alarm(code: str, source: str, detail: str) -> dict:
    return {"code": code, "source": source, "detail": detail}


def _hours_since(iso: str) -> float:
    """台账时间戳距现在的小时数。

    finished_at 一律由 record() 用 datetime.now().isoformat() 写入, 形态固定 ⇒
    不做解析容错(不为生产不可达场景加防御代码)。
    """
    return (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 3600


def _probe_schema() -> dict | None:
    """子进程跑 drama85_schema_migrate.py --check 探结构漂移, 无漂移返回 None。

    同解释器 + 参数列表 + 不走 shell(安全硬规则禁止项③); 脚本路径由本文件同目录
    推出、不吃外部输入 ⇒ 无路径穿越面(禁止项⑧)。
    退出码判定: 0 = 无漂移; 1 = 确有漂移; 2/超时/起不来 = 不可判定 ——
    后者同样告警(安全硬规则强制项③: 校验依赖不可用时判不健康, 绝不静默放行),
    但 detail 如实写明是「不可判定」而非「确有漂移」, 不谎报结论。
    """
    script = Path(__file__).resolve().parent / _SCHEMA_SCRIPT
    if not script.is_file():
        return _alarm("SCHEMA_DRIFT", "schema",
                      f"{_SCHEMA_SCRIPT} 缺失, 无法判定")
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--check"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_SCHEMA_TIMEOUT, cwd=str(script.parent))
    except (OSError, subprocess.SubprocessError) as e:
        return _alarm("SCHEMA_DRIFT", "schema",
                      f"探测起不来, 无法判定: {type(e).__name__}")
    if proc.returncode == 0:
        return None
    reason = "结构漂移" if proc.returncode == 1 else "MySQL 不可达, 无法判定"
    detail = f"exit={proc.returncode} {reason}"
    tail = (proc.stdout or "").strip().splitlines()
    if tail:
        detail += f" | {tail[-1][:160]}"
    return _alarm("SCHEMA_DRIFT", "schema", detail)


def _source_alarms(source: str, rows: list[dict], today: str) -> list[dict]:
    """单源五类告警(第六类 SCHEMA_DRIFT 与源无关, 由 check() 统一探)。

    rows 是该源尾序台账(新→旧)。除 SNAP_MISS 外均「无行不报」——
    没跑过就没有事实可判, 凭空报警是噪音; 而 SNAP_MISS 判的是「今日应有而无」,
    空台账恰好构成事实, 照报。
    计数列缺项由 record() 落 None, 一律显式跳过: None 是「没这项数据」,
    不是 0, 混判会把契约源(无 items 概念)误报成 PARSE_ZERO。
    """
    out: list[dict] = []
    streak = 0
    for r in rows:
        if r["status"] != "failed":
            break
        streak += 1
    if streak >= FAIL_STREAK_ALARM:
        out.append(_alarm("FAIL_STREAK", source,
                          f"连续失败 {streak} 次(阈值 {FAIL_STREAK_ALARM})"))
    if rows:
        hours = _hours_since(rows[0]["finished_at"])
        if hours > STALE_HOURS:
            out.append(_alarm("STALE", source,
                              f"最后一次运行距今 {hours:.1f}h(阈值 {STALE_HOURS}h)"))
    ok = next((r for r in rows if r["status"] == "success"), None)
    if ok is not None:
        if _int_or_none(ok["items"]) == 0:
            out.append(_alarm(
                "PARSE_ZERO", source,
                f"最近一次成功(run_id={ok['run_id']})解析出 0 条, 疑选择器失效"))
        linked = _int_or_none(ok["linked"])
        unlinked = _int_or_none(ok["unlinked"])
        if linked is not None and unlinked is not None:
            total = linked + unlinked
            if total >= LINK_MIN_TOTAL and linked / total < LINK_MIN_RATIO:
                out.append(_alarm(
                    "LINK_LOW", source,
                    f"关联率 {linked}/{total} 低于 {LINK_MIN_RATIO}"))
    if source in SHARE_POOL_SOURCES and not any(
            r["status"] == "success" and r["finished_at"].startswith(today)
            for r in rows):
        out.append(_alarm("SNAP_MISS", source, f"{today} 无成功快照行"))
    return out


def check(*, limit: int = 200, schema: bool = True) -> tuple[list[dict], int]:
    """全量巡检, 返回 (告警行, 退出码)。只读, 不写台账、不改库。

    退出码: 0 = 无告警; 1 = 有告警(含「不可判定」)。
    台账库本身打不开 ⇒ 抛 RunLogUnavailable, 由调用方决定退出码(CLI 归 2)。
    巡检源集合 = 台账里出现过的全部源 ∪ 共享池双端点(后者即使从未跑过也要判
    SNAP_MISS, 否则新装机器首日巡检会假绿)。
    """
    today = date.today().isoformat()
    rows: list[dict] = []
    for src in sorted(set(sources()) | set(SHARE_POOL_SOURCES)):
        rows.extend(_source_alarms(src, recent(source=src, limit=limit), today))
    if schema:
        drift = _probe_schema()
        if drift is not None:
            rows.append(drift)
    rows.sort(key=lambda r: (ALARM_CODES.index(r["code"]), r["source"]))
    return rows, (1 if rows else 0)


def main(argv: list[str] | None = None) -> int:
    """巡检 CLI。退出码 0 = 全绿, 1 = 有告警, 2 = 台账库不可用。"""
    ap = argparse.ArgumentParser(
        prog="drama85_runlog.py", description="85号·采集运行台账巡检(批次 B2)")
    ap.add_argument("--no-schema", action="store_true",
                    help="跳过 schema 结构漂移探测(本机无 MySQL 时用)")
    ap.add_argument("--limit", type=int, default=200,
                    help="每源回溯的台账行数(默认 200)")
    ap.add_argument("--json", action="store_true", help="告警以 JSON 数组输出")
    args = ap.parse_args(argv)
    try:
        rows, code = check(limit=args.limit, schema=not args.no_schema)
    except RunLogUnavailable as e:
        print(f"RUNLOG_UNAVAILABLE {e}")
        return 2
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        for r in rows:
            print(f"ALARM {r['code']} source={r['source']} {r['detail']}")
    print(f"alarms={len(rows)} RESULT={'ALARM' if rows else 'OK'}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
