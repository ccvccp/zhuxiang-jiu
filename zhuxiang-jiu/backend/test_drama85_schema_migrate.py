"""85号·批次 B3 schema 版本化迁移测试(B4)

覆盖面:
  - parse_statements 引号状态机: 跨行拼接 / COMMENT 内分号 / '' 转义 / 末条无分号
  - is_schema_scoped: 建库切库不计入版本化
  - index_ddl: DDL 单一真值源仍在 schema.sql, 模块只按表名索引
  - plan_apply 纯函数五形态
  - resolve_backup_dir: 环境变量覆盖 / 默认落 Temp / 被占用即 fail-closed
  - read_state / snapshot_backup / apply_plan 走内存假 MySQL
  - run_check / run_apply 退出码契约(0/1/2)、只读性、幂等复跑
  - connect_or_exit 与 CLI 的 MySQL 不可达路径(subprocess 实测 EXIT=2 + 连接串不入日志)

本机 MySQL 未起, 除最后一个 subprocess 用例外全部离线可跑; 该用例刻意指向
不可达端口 127.0.0.1:1, 验的正是 fail-closed 而不是连通性。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

import drama85_schema_migrate as sm

BACKEND = Path(__file__).resolve().parent
SCHEMA_SQL = BACKEND / "drama85_schema.sql"
# 不带口令: 安全硬规则禁止项②不允许测试夹具里出现密码字面量;
# 端口 1 恒不可达, 足以驱动 fail-closed 分支
UNREACHABLE_URL = "mysql+pymysql://root@127.0.0.1:1/nodb"
_TBL_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?", re.IGNORECASE)


# ---------- 内存假 MySQL ----------

class _Rows:
    """execute() 的最小结果集: 覆盖生产代码用到的三种消费方式。

    read_state 取单行用 .first(); snapshot_backup 抓台账全行用 .all();
    而 snapshot_backup 数表名是 `[r[0] for r in conn.execute(...)]` —— 直接迭代
    Result 对象, 所以 __iter__ 不能省(SQLAlchemy 的 CursorResult 本就三者兼备)。
    """

    def __init__(self, rows):
        self._rows = list(rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _Ctx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *exc):
        return False


class _FakeEngine:
    def __init__(self, conn):
        self.conn = conn

    def connect(self):
        return _Ctx(self.conn)

    def begin(self):
        return _Ctx(self.conn)


class _FakeConn:
    """内存版 MySQL 替身, 只认生产代码发出的那几类语句。

    CREATE TABLE 会真把表名记进 _tables, INSERT 会真写进 _version —— 这样
    run_apply 的「执行后复核」与「幂等复跑」才测得到, 而不是恒读同一份现状。
    """

    def __init__(self, tables=(), versions=None):
        self.tables = list(tables)
        self.version = dict(versions or {})
        self.executed = []

    def execute(self, clause, params=None):
        sql = str(clause)
        self.executed.append((sql, params))
        up = sql.upper()
        if "SHOW TABLES LIKE" in up:
            want = sql.split("'")[1]
            return _Rows([(want,)] if want in self.tables else [])
        if up.lstrip().startswith("SHOW TABLES"):
            return _Rows([(t,) for t in self.tables])
        if "FROM SCHEMA_VERSION" in up:
            items = sorted(self.version.items(), key=lambda kv: kv[0],
                           reverse="DESC" in up)
            if "BACKUP_PATH" in up:
                return _Rows([(v, c, b, n) for v, (c, b, n) in items])
            return _Rows([(v, c) for v, (c, _b, _n) in items])
        if up.lstrip().startswith("SHOW CREATE TABLE"):
            name = sql.split("`")[1]
            return _Rows([(name, f"CREATE TABLE `{name}` (id INT)")])
        if up.lstrip().startswith("INSERT INTO SCHEMA_VERSION"):
            self.version[params["version"]] = (params["checksum"],
                                               params["backup_path"],
                                               params["note"])
            return _Rows([])
        m = _TBL_RE.search(sql)
        if m and m.group(1) not in self.tables:
            self.tables.append(m.group(1))
        return _Rows([])

    def writes(self):
        """执行过的写语句(用于钉死 --check 全程只读)。"""
        return [s for s, _ in self.executed
                if s.upper().lstrip().startswith(
                    ("INSERT", "CREATE", "ALTER", "DROP", "UPDATE", "DELETE"))]


def _real_stmts():
    sql_text, _ = sm.load_sql(SCHEMA_SQL)
    return sm.parse_statements(sql_text)


# ---------- parse_statements ----------

def test_parse_cross_line_statement_is_not_split():
    """CREATE DATABASE 跨两行且中间无分号 ⇒ 必须合成一条(db.py 裸切器在此劈碎)。"""
    sql = ("CREATE DATABASE IF NOT EXISTS demo\n"
           "  DEFAULT CHARSET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
           "USE demo;\n")
    stmts = sm.parse_statements(sql)
    assert len(stmts) == 2
    assert "DEFAULT CHARSET utf8mb4" in stmts[0]
    assert stmts[1] == "USE demo"


def test_parse_semicolon_inside_comment_does_not_split():
    sql = ("CREATE TABLE IF NOT EXISTS t (\n"
           "    a VARCHAR(64) COMMENT '平台内视频ID(如 sv_ 前缀); 同剧双入口归一根键',\n"
           "    b INT COMMENT '集数(契约 episodes; 无集号为0如实)'\n"
           ") ENGINE=InnoDB;\n")
    stmts = sm.parse_statements(sql)
    assert len(stmts) == 1
    assert stmts[0].count("COMMENT") == 2


def test_parse_empty_string_literal_stays_in_quote():
    """生成列里的 NULLIF(item_id, '') —— '' 是转义不是引号闭合。"""
    sql = ("CREATE TABLE t (\n"
           "  k VARCHAR(320) GENERATED ALWAYS AS\n"
           "      (COALESCE(NULLIF(item_id, ''), CONCAT(a, '|', b))) STORED\n"
           ");\n")
    stmts = sm.parse_statements(sql)
    assert len(stmts) == 1
    assert "NULLIF(item_id, '')" in stmts[0]


def test_parse_tail_without_semicolon_not_dropped():
    assert sm.parse_statements("CREATE TABLE t (a INT)") == ["CREATE TABLE t (a INT)"]


def test_parse_comment_only_file_yields_nothing():
    assert sm.parse_statements("-- 只有注释\n-- 第二行\n\n") == []


def test_parse_marker_inside_quote_is_literal():
    sql = "CREATE TABLE t (a VARCHAR(16) COMMENT 'x--y; z');\n"
    stmts = sm.parse_statements(sql)
    assert len(stmts) == 1
    assert "'x--y; z'" in stmts[0]


def test_real_schema_sql_statement_counts():
    """第 6 节追加后的真值: 7 条语句, 排除建库/切库 2 条, 库内结构 5 条。"""
    stmts = _real_stmts()
    scoped = [s for s in stmts if sm.is_schema_scoped(s)]
    assert len(stmts) == 7
    assert len(scoped) == 5
    assert len(stmts) - len(scoped) == 2
    assert stmts[0].upper().startswith("CREATE DATABASE")
    assert stmts[1].upper().startswith("USE ")


def test_real_schema_drama_statement_not_split_by_comment_semicolons():
    drama = [s for s in _real_stmts() if "CREATE TABLE IF NOT EXISTS drama " in s]
    assert len(drama) == 1
    body = drama[0]
    assert body.count("CREATE TABLE") == 1
    assert "同剧双入口归一根键" in body
    assert "videocollect 无集号为0如实" in body
    assert "NULLIF(item_id, '')" in body


# ---------- is_schema_scoped / index_ddl ----------

def test_is_schema_scoped_excludes_database_and_use():
    assert sm.is_schema_scoped("CREATE TABLE IF NOT EXISTS t (a INT)")
    assert sm.is_schema_scoped("create table t (a int)")
    assert not sm.is_schema_scoped(
        "CREATE DATABASE IF NOT EXISTS demo\n  DEFAULT CHARSET utf8mb4")
    assert not sm.is_schema_scoped("CREATE SCHEMA demo")
    assert not sm.is_schema_scoped("USE demo")
    assert not sm.is_schema_scoped("  use demo")


def test_index_ddl_keeps_sql_file_as_single_source_of_truth():
    scoped = [s for s in _real_stmts() if sm.is_schema_scoped(s)]
    ddl = sm.index_ddl(scoped)
    assert sorted(ddl) == ["crawl_job", "drama", "drama_rank_item",
                           "drama_rank_snapshot", "schema_version"]
    ledger = ddl["schema_version"]
    assert ledger.upper().startswith("CREATE TABLE IF NOT EXISTS SCHEMA_VERSION")
    assert "PRIMARY KEY (version)" in ledger
    assert "CHAR(64)" in ledger


# ---------- plan_apply ----------

@pytest.mark.parametrize("current,kwargs,expected", [
    (None, {}, [("create_baseline", 1), ("migrate", 2)]),
    (None, {"baseline_exists": True}, [("register_baseline", 1), ("migrate", 2)]),
    (1, {}, [("migrate", 2)]),
    (2, {}, []),
    (3, {}, []),
])
def test_plan_apply(current, kwargs, expected):
    plan = sm.plan_apply(current, **kwargs)
    assert [(p["action"], p["version"]) for p in plan] == expected
    assert all(p["note"] for p in plan)


# ---------- load_sql / 备份目录 ----------

def test_load_sql_checksum_is_sha256():
    sql_text, checksum = sm.load_sql(SCHEMA_SQL)
    raw = SCHEMA_SQL.read_bytes()
    assert len(checksum) == 64
    assert checksum == hashlib.sha256(raw).hexdigest()
    assert sql_text == raw.decode("utf-8")


def test_resolve_backup_dir_honors_env(tmp_path, monkeypatch):
    target = tmp_path / "bk"
    monkeypatch.setenv("DRAMA85_SCHEMA_BACKUP_DIR", str(target))
    assert sm.resolve_backup_dir() == target.resolve()
    assert target.is_dir()


def test_resolve_backup_dir_defaults_under_temp_not_repo(monkeypatch):
    monkeypatch.delenv("DRAMA85_SCHEMA_BACKUP_DIR", raising=False)
    d = sm.resolve_backup_dir()
    assert d.parent == Path(tempfile.gettempdir()).resolve()
    assert d.name == "drama85_schema_backups"


def test_resolve_backup_dir_rejects_occupied_path(tmp_path, monkeypatch, capsys):
    occupied = tmp_path / "occupied.txt"
    occupied.write_text("x", encoding="utf-8")
    monkeypatch.setenv("DRAMA85_SCHEMA_BACKUP_DIR", str(occupied))
    with pytest.raises(SystemExit) as ei:
        sm.resolve_backup_dir()
    assert ei.value.code == 2
    assert "拒绝写入" in capsys.readouterr().out


# ---------- read_state / snapshot_backup / apply_plan ----------

def test_read_state_shapes():
    assert sm.read_state(_FakeConn()) == {
        "current": None, "baseline_exists": False, "checksum": None}
    assert sm.read_state(_FakeConn(tables=["drama"])) == {
        "current": None, "baseline_exists": True, "checksum": None}
    st = sm.read_state(_FakeConn(
        tables=["drama", "schema_version"],
        versions={1: ("c" * 64, None, "基线"), 2: ("d" * 64, None, "台账")}))
    assert st == {"current": 2, "baseline_exists": True, "checksum": "d" * 64}
    # 台账表在但没有版本行 ⇒ current 仍是 None(不能把「表在」误读成「已版本化」)
    assert sm.read_state(_FakeConn(tables=["schema_version"]))["current"] is None


def test_snapshot_backup_records_skipped_tables(tmp_path):
    conn = _FakeConn(tables=["drama", "schema_version", "bad-name"],
                     versions={1: ("c" * 64, None, "基线")})
    path = sm.snapshot_backup(_FakeEngine(conn), tmp_path, "a" * 64)
    payload = json.loads(path.read_text(encoding="utf-8"))
    # 表名过不了白名单就如实记缺口, 不静默跳过(备份尽力而为但不隐瞒)
    assert payload["skipped_tables"] == ["bad-name"]
    assert "drama" in payload["tables"]
    assert payload["schema_checksum"] == "a" * 64
    assert payload["schema_version"] == [
        {"version": 1, "checksum": "c" * 64, "backup_path": None, "note": "基线"}]
    assert path.name == f"schema_backup_{payload['created_at']}_aaaaaaaaaaaa.json"


def test_apply_plan_binds_params_and_runs_ledger_ddl_only():
    conn = _FakeConn()
    sql_text, checksum = sm.load_sql(SCHEMA_SQL)
    scoped = [s for s in sm.parse_statements(sql_text) if sm.is_schema_scoped(s)]
    log = sm.apply_plan(_FakeEngine(conn),
                        [{"version": 2, "action": "migrate", "note": "只补台账表"}],
                        scoped=scoped, ddl=sm.index_ddl(scoped),
                        checksum=checksum, backup_path="X:/tmp/bk.json")
    assert log and log[0].startswith("v2 migrate")
    inserts = [(s, p) for s, p in conn.executed
               if s.upper().lstrip().startswith("INSERT")]
    assert len(inserts) == 1
    sql, params = inserts[0]
    assert params == {"version": 2, "checksum": checksum,
                      "backup_path": "X:/tmp/bk.json", "note": "只补台账表"}
    # 安全硬规则禁止项⑤: 值走绑定字典, SQL 文本里不得出现 checksum 字面量
    assert checksum not in sql
    assert ":version" in sql and ":checksum" in sql
    creates = [s for s, _ in conn.executed if s.upper().lstrip().startswith("CREATE")]
    assert len(creates) == 1 and "schema_version" in creates[0]


# ---------- run_check ----------

def test_run_check_reports_create_baseline_on_empty_db(monkeypatch, capsys):
    conn = _FakeConn()
    monkeypatch.setattr(sm, "connect_or_exit", lambda: _FakeEngine(conn))
    assert sm.run_check(SCHEMA_SQL) == 1
    out = capsys.readouterr().out
    assert "stmts=7 scoped=5 excluded=2" in out
    assert "current=none target=2 baseline_exists=False" in out
    assert "pending: v1 create_baseline" in out
    assert "pending: v2 migrate" in out
    assert "drift=2 RESULT=DRIFT" in out
    # --check 是干跑: 一条写语句都不许发
    assert conn.writes() == []


def test_run_check_reports_register_baseline_on_legacy_db(monkeypatch, capsys):
    conn = _FakeConn(tables=["drama"])
    monkeypatch.setattr(sm, "connect_or_exit", lambda: _FakeEngine(conn))
    assert sm.run_check(SCHEMA_SQL) == 1
    out = capsys.readouterr().out
    assert "pending: v1 register_baseline" in out
    assert "baseline_exists=True" in out
    assert conn.writes() == []


def test_run_check_ok_when_ledger_matches(monkeypatch, capsys):
    checksum = sm.load_sql(SCHEMA_SQL)[1]
    conn = _FakeConn(tables=["drama", "schema_version"],
                     versions={1: ("0" * 64, None, "基线"),
                               2: (checksum, None, "台账")})
    monkeypatch.setattr(sm, "connect_or_exit", lambda: _FakeEngine(conn))
    assert sm.run_check(SCHEMA_SQL) == 0
    out = capsys.readouterr().out
    assert "drift=none RESULT=OK" in out
    assert conn.writes() == []


def test_run_check_flags_checksum_drift(monkeypatch, capsys):
    """版本已达标但 SQL 文件被改过 ⇒ 结构可能与台账不符, 同样判漂移。"""
    conn = _FakeConn(tables=["drama", "schema_version"],
                     versions={2: ("f" * 64, None, "台账")})
    monkeypatch.setattr(sm, "connect_or_exit", lambda: _FakeEngine(conn))
    assert sm.run_check(SCHEMA_SQL) == 1
    out = capsys.readouterr().out
    assert "checksum_drift" in out and "RESULT=DRIFT" in out
    assert "f" * 16 in out
    assert conn.writes() == []


# ---------- run_apply ----------

def test_run_apply_rejects_sql_without_ledger_table(tmp_path, capsys):
    """缺第 6 节 ⇒ 退出 2, 且在连库之前就拦住(不把故障伪装成迁移成功)。"""
    bad = tmp_path / "no_section6.sql"
    bad.write_text("CREATE TABLE IF NOT EXISTS drama (id INT);\n", encoding="utf-8")
    assert sm.run_apply(bad) == 2
    assert "缺 schema_version 建表语句" in capsys.readouterr().out


def test_run_apply_creates_ledger_then_is_idempotent(tmp_path, monkeypatch, capsys):
    conn = _FakeConn()
    monkeypatch.setattr(sm, "connect_or_exit", lambda: _FakeEngine(conn))
    monkeypatch.setenv("DRAMA85_SCHEMA_BACKUP_DIR", str(tmp_path / "bk"))
    assert sm.run_apply(SCHEMA_SQL) == 0
    out = capsys.readouterr().out
    assert "RESULT=OK" in out and "applied=2" in out
    # 备份先于写入(安全硬规则强制项④), 且备份路径进了台账
    backups = sorted((tmp_path / "bk").glob("schema_backup_*.json"))
    assert len(backups) == 1
    payload = json.loads(backups[0].read_text(encoding="utf-8"))
    assert payload["schema_checksum"] == sm.load_sql(SCHEMA_SQL)[1]
    assert conn.version[2][1] == str(backups[0])
    assert sorted(conn.tables) == ["crawl_job", "drama", "drama_rank_item",
                                   "drama_rank_snapshot", "schema_version"]
    # 幂等复跑: 计划为空, 不再生成第二份备份
    assert sm.run_apply(SCHEMA_SQL) == 0
    assert "已达标" in capsys.readouterr().out
    assert len(list((tmp_path / "bk").glob("schema_backup_*.json"))) == 1
    # 台账已到 v2 且 checksum 一致 ⇒ --check 判绿
    assert sm.run_check(SCHEMA_SQL) == 0
    assert "drift=none RESULT=OK" in capsys.readouterr().out


# ---------- MySQL 不可达 fail-closed ----------

def test_connect_or_exit_fail_closed_without_leaking_url(monkeypatch, capsys):
    # 真 db 模块必须先取: 下面 monkeypatch 会把 sys.modules["db"] 换成替身,
    # 换完再 import 拿到的就是替身, 「连接串不外泄」这条断言也就失去参照物
    import db as real_db

    class _Boom:
        def connect(self):
            # 写实: pymysql/SQLAlchemy 的真实异常消息不含 DSN(URL 渲染时口令是 ***),
            # 夹具把整条含口令的连接串当异常消息是造假场景, 测不到生产的真实行为
            raise RuntimeError(
                "(2003, \"Can't connect to MySQL server (Connection refused)\")")

    fake_db = types.ModuleType("db")
    fake_db.engine = _Boom()
    monkeypatch.setitem(sys.modules, "db", fake_db)
    with pytest.raises(SystemExit) as ei:
        sm.connect_or_exit()
    assert ei.value.code == 2
    out = capsys.readouterr().out
    assert "SCHEMA_MYSQL_UNAVAILABLE" in out
    assert "RuntimeError" in out
    # 安全硬规则禁止项②/强制项①: 生产只打印异常类型 + 截断消息, 绝不打印 DB_URL。
    # 这里断言「连接串整体与库地址都不外泄」即守住脱敏意图; 不为「异常消息里被人
    # 塞了口令」这种生产不可达场景给 connect_or_exit 加防御代码
    assert real_db.DB_URL not in out
    assert "drama85?" not in out


def test_cli_check_unreachable_mysql_exits_2():
    env = dict(os.environ, DRAMA85_DB_URL=UNREACHABLE_URL,
               PYTHONPATH=str(BACKEND))
    proc = subprocess.run(
        [sys.executable, "drama85_schema_migrate.py", "--check"],
        cwd=BACKEND, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)
    assert proc.returncode == 2
    assert "SCHEMA_MYSQL_UNAVAILABLE" in proc.stdout
    assert "stmts=7 scoped=5 excluded=2" in proc.stdout
    assert "127.0.0.1:1/nodb" not in proc.stdout + proc.stderr


# ---------- main 参数面 ----------

def test_main_missing_sql_file_returns_2(tmp_path, capsys):
    assert sm.main(["--check", "--sql", str(tmp_path / "nope.sql")]) == 2
    assert "schema 文件不存在" in capsys.readouterr().out


def test_main_requires_exactly_one_subcommand():
    with pytest.raises(SystemExit) as ei:
        sm.main([])
    assert ei.value.code == 2
    with pytest.raises(SystemExit) as ei2:
        sm.main(["--check", "--apply"])
    assert ei2.value.code == 2
