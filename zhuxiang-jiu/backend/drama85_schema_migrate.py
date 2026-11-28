"""85号·schema 版本化迁移(批次 B3)

schema.sql 原先只有「人工 mysql < 全量跑一遍」这一条路径: 没有版本号, 没有
「库当前处于哪一代结构」的事实源, 也无法回答「这份 SQL 文件被人改过没有」。
本模块补三件事:

1. 版本台账: schema_version 表(DDL 在 drama85_schema.sql 第 6 节 —— 单一真值源
   留在 SQL 文件里, 本模块只按表名索引取用, 不复制 DDL 文本);
2. --check 干跑: 只读, 报「当前版本 / 目标版本 / 待执行计划 / checksum 漂移」;
3. --apply 落库: 备份先于写入(安全硬规则强制项④), 再执行计划并登记版本。

退出码(fail-closed, 安全硬规则强制项③):
  0 = 已达标无漂移(check) / apply 成功且复核通过
  1 = 有待执行迁移或 checksum 漂移(check) / apply 后复核版本不符
  2 = MySQL 不可达 / schema.sql 缺失或缺第 6 节 / 备份做不出来

用法:
  python drama85_schema_migrate.py --check
  python drama85_schema_migrate.py --apply
  python drama85_schema_migrate.py --check --sql path/to/drama85_schema.sql
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

BASELINE_VERSION = 1        # v1 = schema.sql 里的 4 张业务表(drama/快照/明细/任务)
SCHEMA_VERSION = 2          # v2 = 引入 schema_version 版本台账本身(B3)
MIGRATIONS: tuple[tuple[int, str], ...] = (
    (2, "引入 schema_version 版本台账"),
)
# SHOW CREATE TABLE 只吃标识符不能参数绑定; 表名来自库自身元数据, 仍过白名单再拼
IDENT_RE = re.compile(r"[A-Za-z0-9_]+")
_DDL_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?", re.IGNORECASE)
# 版本登记: 占位符 + 参数绑定(安全硬规则禁止项⑤), 重跑同一版本只刷新 checksum/备份路径
_REGISTER_SQL = (
    "INSERT INTO schema_version (version, checksum, backup_path, note) "
    "VALUES (:version, :checksum, :backup_path, :note) "
    "ON DUPLICATE KEY UPDATE checksum = VALUES(checksum), "
    "backup_path = VALUES(backup_path), note = VALUES(note)"
)


# ---------- SQL 解析(纯函数, 离线可测) ----------

def parse_statements(sql_text: str) -> list[str]:
    """把 schema.sql 切成语句列表(跨行拼接, 保留引号内分号)。

    为什么要自己切: 开头两行的 CREATE DATABASE 与 drama 表的生成列都跨行且中间
    无分号, 按行裸切(db.py init_schema 的做法)会把一条语句劈成碎片; 而
    COMMENT '...' 里若出现分号(drama 表第 2/6 列的注释就有), 按 ';' 裸切又会
    误断 —— 必须做引号状态跟踪。
    """
    stmts: list[str] = []
    buf: list[str] = []
    in_quote = False
    for line in sql_text.splitlines():
        stripped = line.strip()
        if not in_quote and stripped.startswith("--"):
            buf.append("\n")
            continue                      # 整行注释(引号内的 -- 是字面量, 不跳过)
        i = 0
        while i < len(line):
            ch = line[i]
            if in_quote:
                buf.append(ch)
                if ch == "'":
                    # '' 是 SQL 单引号转义, 不出引号态(生成列里的 NULLIF(item_id, ''))
                    if i + 1 < len(line) and line[i + 1] == "'":
                        buf.append("'")
                        i += 1
                    else:
                        in_quote = False
            elif ch == "'":
                in_quote = True
                buf.append(ch)
            elif ch == ";":
                stmt = "".join(buf).strip()
                if stmt:
                    stmts.append(stmt)
                buf = []
            else:
                buf.append(ch)
            i += 1
        buf.append("\n")
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)                # 末条无分号收尾(不静默丢弃)
    return stmts


def is_schema_scoped(stmt: str) -> bool:
    """True = 该语句属于「库内结构」, 计入版本化迁移; False = 建库/切库, --check 排除。

    为什么要排除: CREATE DATABASE / USE 是连接层动作, 不是可版本化的结构对象,
    把它们算进「待执行」会让 --check 在库已存在时永久报漂移。
    """
    head = stmt.lstrip().upper()
    return not (head.startswith("CREATE DATABASE")
                or head.startswith("CREATE SCHEMA")
                or head.startswith("USE "))


def index_ddl(stmts: list[str]) -> dict[str, str]:
    """按表名索引 CREATE TABLE 语句(表名小写为键)。

    目的是让「v2 迁移要建的那张表」直接取 schema.sql 里的原文, 而不是在本模块
    复制一份 DDL —— 两份 DDL 迟早会各自演化, 版本台账就失去真值意义。
    """
    out: dict[str, str] = {}
    for s in stmts:
        m = _DDL_RE.search(s)
        if m:
            out[m.group(1).lower()] = s
    return out


def plan_apply(current: int | None, *, baseline_exists: bool = False) -> list[dict]:
    """纯函数: 由「台账里的版本号」与「基线表是否已存在」推出迁移计划。

    current=None 表示 schema_version 表不存在(或表在但空)。此时:
      baseline_exists=True  → 存量库(手工 mysql < schema.sql 建过), 只补登记 v1;
      baseline_exists=False → 空库, 需全量建表 + 登记 v1。
    返回动作列表, 每项 {version, action, note}; 已达标则返回 []。
    不连库、不写库 ⇒ --check 干跑与离线测试复用同一判定面。
    """
    if current is not None and current >= SCHEMA_VERSION:
        return []
    plan: list[dict] = []
    if current is None:
        plan.append({
            "version": BASELINE_VERSION,
            "action": "register_baseline" if baseline_exists else "create_baseline",
            "note": "存量库补登记 v1" if baseline_exists else "空库全量建基线表",
        })
    start = BASELINE_VERSION if current is None else current
    for ver, note in MIGRATIONS:
        if ver > start:
            plan.append({"version": ver, "action": "migrate", "note": note})
    return plan


# ---------- 库连接与现状读取 ----------

def load_sql(sql_path: Path) -> tuple[str, str]:
    """读 schema.sql 全文并算 sha256。

    完整性校验用 sha256 而非 md5/sha1(安全硬规则禁止项⑥: 弱哈希不得用于完整性校验)。
    """
    raw = sql_path.read_bytes()
    return raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()


def connect_or_exit():
    """探活 MySQL; 不可达即退出 2(fail-closed)。

    create_engine 是惰性的(首次 connect 才建连), 所以 db 模块可以安全 import,
    本机 MySQL 没起也不影响上面那批纯函数被测试; 这里用 SELECT 1 显式探活,
    避免把「连不上」误判成「库是空的」而走出 create_baseline 分支。
    只打印异常类型与截断消息 —— 连接串含密码, 绝不入日志(db.py 顶部纪律)。
    """
    from db import engine
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as e:
        print(f"SCHEMA_MYSQL_UNAVAILABLE {type(e).__name__}: {str(e)[:200]}")
        raise SystemExit(2) from None
    return engine


def read_state(conn) -> dict:
    """只读库内现状。

    返回 {'current': int|None, 'baseline_exists': bool, 'checksum': str|None}。
    current=None 表示台账里没有版本行(空库, 或手工建过表但从未版本化)。
    """
    has_ver = conn.execute(
        text("SHOW TABLES LIKE 'schema_version'")).first() is not None
    # 'drama' 是 4 张基线表的主表, 用它在场与否区分「空库」与「手工建过的存量库」
    baseline = conn.execute(
        text("SHOW TABLES LIKE 'drama'")).first() is not None
    current, checksum = None, None
    if has_ver:
        row = conn.execute(text(
            "SELECT version, checksum FROM schema_version "
            "ORDER BY version DESC LIMIT 1")).first()
        if row is not None:
            current, checksum = int(row[0]), row[1]
    return {"current": current, "baseline_exists": baseline, "checksum": checksum}


# ---------- 备份(安全硬规则强制项④: 备份先于写入) ----------

def resolve_backup_dir() -> Path:
    """默认 Temp/drama85_schema_backups; DRAMA85_SCHEMA_BACKUP_DIR 可覆盖。

    为什么默认落 Temp 而不是 backend/: backend 下没有 .gitignore, 结构快照(含全量
    DDL)落进仓库目录会被误提交。环境变量优先沿用 drama85_runlog 的既有范式。
    目录做不出来即退出 2 —— 备份写不出来就不许 apply, 否则「不正确则回滚」无从执行。
    """
    raw = os.environ.get("DRAMA85_SCHEMA_BACKUP_DIR")
    base = Path(raw) if raw else Path(tempfile.gettempdir()) / "drama85_schema_backups"
    d = base.resolve()                    # 防路径穿越: 一律以解析后的绝对路径落盘
    if d.is_file():
        print(f"备份路径指向已存在文件, 拒绝写入: {d}")
        raise SystemExit(2)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"备份目录不可写: {d} ({type(e).__name__})")
        raise SystemExit(2) from None
    return d


def snapshot_backup(engine, backup_dir: Path, checksum: str) -> Path:
    """apply 前把「现有结构 DDL + 台账现状」快照成 JSON, 返回备份文件路径。

    表名无法参数绑定(SHOW CREATE TABLE 只吃标识符), 故先过 IDENT_RE 白名单再拼进
    语句; 不合规表名跳过并如实记入 skipped_tables(快照尽力而为, 但不隐瞒缺口)。
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    payload: dict = {
        "created_at": stamp,
        "schema_checksum": checksum,
        "tables": {},
        "skipped_tables": [],
        "schema_version": [],
    }
    with engine.connect() as conn:
        tables = [r[0] for r in conn.execute(text("SHOW TABLES"))]
        for t in tables:
            if not IDENT_RE.fullmatch(str(t)):
                payload["skipped_tables"].append(t)
                continue
            row = conn.execute(text(f"SHOW CREATE TABLE `{t}`")).first()
            payload["tables"][t] = row[1] if row is not None else None
        if "schema_version" in tables:
            rows = conn.execute(text(
                "SELECT version, checksum, backup_path, note FROM schema_version "
                "ORDER BY version")).all()
            payload["schema_version"] = [
                {"version": r[0], "checksum": r[1],
                 "backup_path": r[2], "note": r[3]} for r in rows]
    path = backup_dir / f"schema_backup_{stamp}_{checksum[:12]}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


# ---------- 执行迁移 ----------

def apply_plan(engine, plan: list[dict], *, scoped: list[str], ddl: dict[str, str],
               checksum: str, backup_path: str) -> list[str]:
    """按顺序执行迁移计划并登记版本, 返回人读日志行。

    只跑 scoped 语句(库内结构): CREATE DATABASE / USE 属连接层动作, engine 已绑定
    drama85 库, 再跑 USE 无意义, 且会把「库不存在」这一真实故障掩盖成成功。
    全部 DDL 均 IF NOT EXISTS + 登记走 ON DUPLICATE KEY UPDATE ⇒ 整体幂等可重跑。
    """
    ver_ddl = ddl["schema_version"]       # 调用方已校验第 6 节在场
    log: list[str] = []
    with engine.begin() as conn:
        for step in plan:
            ver = step["version"]
            if step["action"] == "create_baseline":
                for s in scoped:
                    conn.execute(text(s))
                log.append(f"v{ver} create_baseline: 全量建表 {len(scoped)} 条")
            else:
                conn.execute(text(ver_ddl))
                log.append(f"v{ver} {step['action']}: 补建 schema_version 台账表")
            conn.execute(text(_REGISTER_SQL), {
                "version": ver, "checksum": checksum,
                "backup_path": backup_path, "note": step["note"],
            })
            log.append(f"v{ver} 已登记 checksum={checksum[:12]} "
                       f"backup={Path(backup_path).name}")
    return log


# ---------- 两个子命令 ----------

def run_check(sql_path: Path) -> int:
    """--check 干跑: 全程只读, 一条写语句都不发。"""
    sql_text, checksum = load_sql(sql_path)
    stmts = parse_statements(sql_text)
    scoped = [s for s in stmts if is_schema_scoped(s)]
    print(f"schema_file={sql_path.name} stmts={len(stmts)} "
          f"scoped={len(scoped)} excluded={len(stmts) - len(scoped)}")
    print(f"checksum=sha256:{checksum[:16]}")
    engine = connect_or_exit()
    with engine.connect() as conn:
        state = read_state(conn)
    plan = plan_apply(state["current"], baseline_exists=state["baseline_exists"])
    cur = "none" if state["current"] is None else str(state["current"])
    print(f"current={cur} target={SCHEMA_VERSION} "
          f"baseline_exists={state['baseline_exists']}")
    if plan:
        for step in plan:
            print(f"pending: v{step['version']} {step['action']} {step['note']}")
        print(f"drift={len(plan)} RESULT=DRIFT")
        return 1
    recorded = state["checksum"]
    if recorded is not None and recorded != checksum:
        # 版本达标但 SQL 文件被人改过 ⇒ 结构可能已与台账不符, 同样算漂移
        print(f"checksum_drift recorded={recorded[:16]} now={checksum[:16]} "
              f"RESULT=DRIFT")
        return 1
    print(f"schema_version={state['current']} drift=none RESULT=OK")
    return 0


def run_apply(sql_path: Path) -> int:
    """--apply: 备份 → 执行计划 → 登记版本 → 复核。"""
    sql_text, checksum = load_sql(sql_path)
    stmts = parse_statements(sql_text)
    scoped = [s for s in stmts if is_schema_scoped(s)]
    ddl = index_ddl(scoped)
    if "schema_version" not in ddl:
        print("schema.sql 缺 schema_version 建表语句(第 6 节), 拒绝执行")
        return 2
    engine = connect_or_exit()
    with engine.connect() as conn:
        state = read_state(conn)
    plan = plan_apply(state["current"], baseline_exists=state["baseline_exists"])
    if not plan:
        print(f"schema_version={state['current']} 已达标, 无待执行迁移")
        return 0
    backup_path = snapshot_backup(engine, resolve_backup_dir(), checksum)
    print(f"backup={backup_path}")
    for line in apply_plan(engine, plan, scoped=scoped, ddl=ddl,
                           checksum=checksum, backup_path=str(backup_path)):
        print(line)
    with engine.connect() as conn:
        after = read_state(conn)
    ok = after["current"] == SCHEMA_VERSION
    print(f"schema_version={after['current']} applied={len(plan)} "
          f"RESULT={'OK' if ok else 'FAIL'}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="85号·schema 版本化迁移(--check 干跑 / --apply 落库)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true",
                   help="干跑: 只报版本与漂移, 不写库")
    g.add_argument("--apply", action="store_true",
                   help="落库: 备份 → 执行计划 → 登记版本")
    ap.add_argument("--sql", default=None,
                    help="schema.sql 路径(缺省取本文件同目录)")
    args = ap.parse_args(argv)

    sql_path = (Path(args.sql).resolve() if args.sql
                else Path(__file__).resolve().parent / "drama85_schema.sql")
    if not sql_path.is_file():
        print(f"schema 文件不存在: {sql_path}")
        return 2
    return run_check(sql_path) if args.check else run_apply(sql_path)


if __name__ == "__main__":
    raise SystemExit(main())
