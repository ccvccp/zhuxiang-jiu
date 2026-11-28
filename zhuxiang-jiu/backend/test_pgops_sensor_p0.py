"""PG 运维自治回路 · P0 测试(Sensor 只读采集面)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_sensor_p0.py -q -o addopts=""

本文件钉死的是**契约**, 每条断言都对应一处蓝本 BUG 或一条红线:

    ① BUG-S2/S8 的 SQL 常量: 缓存命中率必须查 `pg_statio_user_tables`(蓝本查
       `pg_stat_user_tables` 的 shared_blks_* ⇒ 真 PG 上报列不存在), 慢 SQL 必须
       在 modern/legacy 两条**完整常量**间二选一(蓝本硬写 PG≤12 旧列名)。
    ② BUG-S3/S4: 空表 NULL 不得让 Python 抛 TypeError; 慢 SQL 原文出 sensor 前
       必须已脱敏(返回体会进观测面 GET, 所以脱敏不能只放在落库那一侧)。
    ③ 硬规则⑤: 阈值/LIMIT/state 一律走占位符, SQL 串里不得出现字面量值。
    ④ 硬规则⑩: 连接类异常只回显类名, DSN/口令/host 不得出现在返回体或 status()。
    ⑤ verdict 三分: PG_DISABLED ⇒ unknown(常态不是故障); 软缺口(psutil 未装)
       不降级整体结论但仍进 degraded 列表可见; 任何硬故障 ⇒ incorrect。
    ⑥ 不污染熔断计数: sensor 只写 collect/collect_skip, 绝不写 store.EVENT_EXECUTE
       (那是 `recent_fail_count()` 的唯一来源, 采集失败不该触发自动执行熔断)。

本机无 PG、无 psycopg、无 psutil ⇒ 全部用替身注入。替身只实现被测代码真正调用的
方法面, 不做"仿真数据库"——仿真得越像, 测试越容易跟着替身的错一起错。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100)。
"""
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import services.pgops_sensor_service as sensor
import services.pgops_store_service as store

FAKE_DSN = "postgresql://ops:s3cretPw@10.9.8.7:5432/opsdb"

#: `cursor.description` 的形状是「每列一个序列, 首元素为列名」(DB-API 2.0)。
_DESC_MODERN = ("queryid", "query", "calls", "total_exec_time", "mean_exec_time",
                "rows", "shared_blks_hit", "shared_blks_read", "datname")
_DESC_LEGACY = ("queryid", "query", "calls", "total_time", "mean_time",
                "rows", "shared_blks_hit", "shared_blks_read", "datname")
DESC_MODERN = tuple((c,) for c in _DESC_MODERN)
DESC_LEGACY = tuple((c,) for c in _DESC_LEGACY)

#: 慢 SQL 假行, 列序即 `_SQL_SLOW_*` 的 SELECT 顺序(定位取值 ⇒ 顺序就是契约)。
SLOW_ROW = (12345, "SELECT * FROM t WHERE a='secret'", 7, 1500.0, 250.5, 10, 3, 1,
            "opsdb")


# =============================================================== 替身
class FakeCursor:
    """按 SQL 关键字路由返回值的假 cursor, 并记录每次 execute 的 (sql, params)。

    关键字表必须**互不重叠**(见 PG_ROUTES / SLOW_ROUTES 的注释), 否则命中顺序
    会决定测试结果, 那就是在测字典而不是在测生产代码。
    """

    def __init__(self, routes=None, descriptions=None, raises=None):
        self.calls: list[tuple[str, tuple]] = []
        self.routes = dict(routes or {})
        self.descriptions = dict(descriptions or {})
        self.raises = dict(raises or {})
        self.description: tuple = ()
        self._last: object = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        for key, exc in self.raises.items():
            if key in sql:
                raise exc
        self.description = ()
        self._last = None
        for key, val in self.routes.items():
            if key in sql:
                self._last = val
                self.description = self.descriptions.get(key, ())
                return

    def fetchone(self):
        val = self._last
        if isinstance(val, list):
            return val[0] if val else None
        return val

    def fetchall(self):
        val = self._last
        if isinstance(val, list):
            return val
        return [] if val is None else [val]

    def close(self):
        pass


class FakeConn:
    def __init__(self, cur):
        self.cur = cur
        self.autocommit = False
        self.closed = False

    def cursor(self):
        return self.cur

    def close(self):
        self.closed = True


class FakePsutil:
    """只实现 `collect_host()` 真正调用的两个入口。"""

    def __init__(self, cpu=12.5, mem=63.0, cpu_raises=None):
        self._cpu = cpu
        self._mem = SimpleNamespace(percent=mem)
        self._cpu_raises = cpu_raises

    def cpu_percent(self, interval=None):
        if self._cpu_raises is not None:
            raise self._cpu_raises
        return self._cpu

    def virtual_memory(self):
        return self._mem


class FakeModule:
    """假 PG 驱动: `connect` 接受 connect_timeout(**kwargs), 可选抛异常。"""

    def __init__(self, conn=None, raises=None):
        self.conn = conn
        self.raises = raises
        self.kwargs: list[dict] = []

    def connect(self, dsn, **kwargs):
        self.kwargs.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return self.conn


class LegacyModule:
    """只吃 dsn 的老式驱动 ⇒ 触发 `open_pg()` 的 `except TypeError` 回退分支。"""

    def __init__(self, conn):
        self.conn = conn
        self.calls: list[str] = []

    def connect(self, dsn):
        self.calls.append(dsn)
        return self.conn


#: collect_pg 的三项。关键字互不重叠: "pg_statio_user_tables" / "pg_stat_activity"
#: 都不是彼此的子串, "pg_locks" 只出现在 `_SQL_LOCK_WAIT` 里。
PG_ROUTES = {
    "pg_statio_user_tables": (100, 10, 50, 0),
    "pg_stat_activity": (7,),
    "pg_locks": (2,),
}

#: snapshot_slow_sql 的两步。"LIMIT 0" 只出现在 `_SQL_PROBE_STMT`(探测), 两条慢
#: SQL 用的是 "LIMIT %s"; "d.datname" 只出现在慢 SQL, 探测语句里没有 ⇒ 不重叠。
SLOW_ROUTES = {"LIMIT 0": [], "d.datname": [SLOW_ROW]}


def make_pg(routes=None, descriptions=None, raises=None):
    cur = FakeCursor(routes, descriptions, raises)
    return FakeConn(cur), cur


# =============================================================== 夹具
def _isolate(tmp_path, monkeypatch) -> None:
    """把一切会影响采集结果的 env 钉死(否则结果随机器/CI 环境漂移)。"""
    monkeypatch.setenv(store._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(store._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(store._ENV_PG_ENABLED, raising=False)
    monkeypatch.delenv(sensor._ENV_DISK_PATH, raising=False)
    monkeypatch.delenv(sensor._ENV_SLOW_MEAN_MS, raising=False)
    monkeypatch.delenv(sensor._ENV_SLOW_LIMIT, raising=False)
    monkeypatch.delenv(sensor._ENV_PG_TIMEOUT, raising=False)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离工作区 + 已建表(常态)"""
    _isolate(tmp_path, monkeypatch)
    store.init_db()
    return tmp_path


@pytest.fixture()
def quiet(monkeypatch):
    """钉死 psutil 缺失: `_psutil()` 带 lru_cache, 整体替换函数即可绕过缓存。"""
    monkeypatch.setattr(sensor, "_psutil", lambda: None)


def rows(sql: str, params: tuple = ()) -> list[dict]:
    conn = store.connect()
    try:
        return store._rows(conn.execute(sql, params))
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def pairs(scope: str) -> list[tuple[str, str]]:
    return [(r["event"], r["verdict"]) for r in
            rows("SELECT * FROM store_ledger WHERE scope=? ORDER BY id", (scope,))]


def events() -> set[str]:
    return {r["event"] for r in rows("SELECT * FROM store_ledger")}


def assert_shape(res: dict) -> None:
    """红线③: 键集恒定、verdict/pg_state 合法、计数非负。全降级路径同样满足。"""
    assert tuple(sorted(res)) == tuple(sorted(sensor.RESULT_KEYS))
    assert res["verdict"] in (sensor.V_CORRECT, sensor.V_INCORRECT, sensor.V_UNKNOWN)
    assert isinstance(res["ok"], bool)
    assert res["pg_state"] in (store.PG_OK, store.PG_DISABLED,
                               store.PG_UNAVAILABLE, store.PG_ERROR)
    assert isinstance(res["host"], dict)
    assert isinstance(res["pg"], dict)
    assert isinstance(res["slow_sql"], dict)
    assert isinstance(res["degraded"], list)
    assert res["metrics_rows"] >= 0
    assert res["slow_rows"] >= 0
    assert res["elapsed_ms"] >= 0


# =============================================================== ① SQL 常量
def test_result_keys_are_eleven():
    """11 键是写进 docstring 的对外承诺, 改键集必须同时改文档与观测面。"""
    assert len(sensor.RESULT_KEYS) == 11
    assert len(set(sensor.RESULT_KEYS)) == 11


def test_cache_hit_sql_fixes_blueprint_bug_s2():
    """蓝本查 `pg_stat_user_tables.shared_blks_*` —— 该视图无此列, 真 PG 直接报错。

    这条断言拦的是**回归**: 谁把表名改回去, 或把 COALESCE 删掉(BUG-S3 复活),
    都会在这里红。COALESCE 不是洁癖, 空库时 SUM 返回 NULL, Py3 里 `None > 0`
    直接 TypeError ⇒ 整个采集项崩。
    """
    sql = sensor._SQL_CACHE_HIT
    assert "pg_statio_user_tables" in sql
    assert "pg_stat_user_tables" not in sql
    assert sql.count("COALESCE") == 4
    for col in ("heap_blks_hit", "heap_blks_read", "idx_blks_hit", "idx_blks_read"):
        assert col in sql


def test_slow_sql_variants_fix_blueprint_bug_s8():
    """PG13 起 `total_time`/`mean_time` 改名 `*_exec_time`, 两条常量各覆盖一代。

    列名**不做插值**(免拼接), 所以必须是两条完整 SQL; 且两条的 SELECT 列序必须
    逐位一致 —— `snapshot_slow_sql` 靠位置解析, 顺序漂移就是静默错值。
    """
    modern, legacy = sensor._SQL_SLOW_MODERN, sensor._SQL_SLOW_LEGACY
    assert "mean_exec_time" in modern
    assert "mean_exec_time" not in legacy
    assert "mean_time" in legacy
    for sql in (modern, legacy):
        head = sql.split(" FROM ")[0]
        assert len(head.split(",")) == 9
        assert sql.count("%s") == 2          # 阈值 + LIMIT, 都走占位符
        assert "LIMIT %s" in sql
        assert "LEFT JOIN pg_database" in sql  # 蓝本没取 dbid ⇒ 分不清属于哪个库
        assert "pg_stat_statements" in sql


def test_active_conn_uses_placeholder_not_literal():
    """硬规则⑤: `state = 'active'` 里的 'active' 是**值**, 必须走参数绑定。"""
    assert sensor._SQL_ACTIVE_CONN.count("%s") == 1
    assert "'active'" not in sensor._SQL_ACTIVE_CONN
    assert sensor._SQL_PROBE_STMT.endswith("LIMIT 0")
    assert "%s" not in sensor._SQL_PROBE_STMT


# =============================================================== ② 容错取值
def test_tolerant_getters_never_raise():
    """BUG-S3 的 Python 侧兜底: 缺失/NULL/畸形一律 0, 绝不抛。"""
    assert sensor._at((1, 2), 5) is None
    assert sensor._at(None, 0) is None
    assert sensor._f((None,), 0) == 0.0
    assert sensor._f(("abc",), 0) == 0.0
    assert sensor._f((), 3) == 0.0
    assert sensor._f(("1.5",), 0) == 1.5
    assert sensor._i((None,), 0) == 0
    assert sensor._i(("x",), 0) == 0
    assert sensor._i((7.9,), 0) == 7
    assert sensor._i((), 9) == 0


def test_safe_err_masks_dsn_and_can_drop_message(env, monkeypatch):
    """硬规则⑩: 连接异常只回显类名; 带消息时也要把 DSN 整串换掉。"""
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    exc = RuntimeError(f"cannot connect to {FAKE_DSN} now")
    masked = sensor._safe_err(exc)
    assert masked.startswith("RuntimeError: ")
    assert "<dsn>" in masked
    assert "s3cretPw" not in masked
    assert sensor._safe_err(exc, with_msg=False) == "RuntimeError"


# =============================================================== env 旋钮
def test_env_knobs_clamp_and_fallback(env, monkeypatch):
    """旋钮不可解析即回落默认, 越界即钳制 —— 采集面不该因配置手滑而瘫。"""
    monkeypatch.setenv(sensor._ENV_PG_TIMEOUT, "0.01")
    assert sensor.pg_timeout() == sensor.MIN_PG_TIMEOUT
    monkeypatch.setenv(sensor._ENV_PG_TIMEOUT, "99999")
    assert sensor.pg_timeout() == sensor.MAX_PG_TIMEOUT
    monkeypatch.setenv(sensor._ENV_PG_TIMEOUT, "abc")
    assert sensor.pg_timeout() == sensor.DEFAULT_PG_TIMEOUT

    monkeypatch.setenv(sensor._ENV_SLOW_MEAN_MS, "350.5")
    assert sensor.slow_mean_ms() == 350.5
    monkeypatch.setenv(sensor._ENV_SLOW_MEAN_MS, "-1")
    assert sensor.slow_mean_ms() == sensor.DEFAULT_SLOW_MEAN_MS

    monkeypatch.setenv(sensor._ENV_SLOW_LIMIT, "0")
    assert sensor.slow_limit() == sensor.DEFAULT_SLOW_LIMIT
    monkeypatch.setenv(sensor._ENV_SLOW_LIMIT, "99999")
    assert sensor.slow_limit() == sensor.MAX_SLOW_LIMIT
    monkeypatch.setenv(sensor._ENV_SLOW_LIMIT, "x")
    assert sensor.slow_limit() == sensor.DEFAULT_SLOW_LIMIT


def test_disk_path_falls_back_to_home(env, monkeypatch):
    """硬规则⑧: env 给的路径必须 resolve + exists 校验, 不存在回落 home。"""
    assert sensor.disk_path() == store.home()
    monkeypatch.setenv(sensor._ENV_DISK_PATH, str(env / "nope-not-here"))
    assert sensor.disk_path() == store.home()
    monkeypatch.setenv(sensor._ENV_DISK_PATH, str(env))
    assert sensor.disk_path() == Path(str(env)).resolve()


def test_disk_label_hides_absolute_path():
    """红线①: status() 只给盘符或末级目录名, 不给绝对路径(会泄漏部署结构)。"""
    assert sensor._disk_label(Path("C:/some/secret/dir")) == "C:"
    assert sensor._disk_label(Path("relative")) == "relative"
    assert sensor._disk_label(Path("")) == "unknown"


# =============================================================== ⑤ verdict
def test_verdict_three_way_split():
    """软缺口(psutil 未装)不降级整体结论; PG_DISABLED 是常态 ⇒ unknown 不是故障。

    这条是 fail-closed 的分寸感: 判太严 ⇒ 本机每次采集都报 incorrect, 准确率台账
    被噪音灌满; 判太松 ⇒ 真故障被吞。三分法就是这两者之间的唯一正确落点。
    """
    v = sensor._verdict
    soft = list(sensor.SOFT_GAPS)
    assert v(store.PG_OK, []) == sensor.V_CORRECT
    assert v(store.PG_OK, soft) == sensor.V_CORRECT
    assert v(store.PG_DISABLED, []) == sensor.V_UNKNOWN
    assert v(store.PG_DISABLED, soft) == sensor.V_UNKNOWN
    assert v(store.PG_ERROR, []) == sensor.V_INCORRECT
    assert v(store.PG_UNAVAILABLE, soft) == sensor.V_INCORRECT
    assert v(store.PG_OK, ["disk:OSError: boom"]) == sensor.V_INCORRECT


# =============================================================== 主机侧
def test_collect_host_without_psutil_records_soft_gap(env, quiet):
    """诚实报缺: 不采 CPU/内存, 记 unknown 级 degraded, **绝不伪造 0.0**。"""
    out = sensor.collect_host()
    assert out["backend"] == "shutil"
    assert out["collected"] == list(sensor.DISK_METRICS)
    assert len(out["rows"]) == 2
    assert len(out["degraded"]) == 1
    assert out["degraded"][0].startswith(sensor.SOFT_GAPS[0])
    assert ("collect_skip", "unknown") in pairs(sensor.SCOPE)

    by_name = {r["metric_name"]: r for r in out["rows"]}
    pct = by_name[sensor.M_DISK_USED_PCT]
    assert 0.0 <= pct["metric_value"] <= 100.0
    assert pct["source"] == sensor.SOURCE_HOST
    assert by_name[sensor.M_DISK_FREE_GB]["metric_value"] > 0.0
    assert "anchor" in pct["tags"]


def test_collect_host_with_psutil_collects_four(env, monkeypatch):
    monkeypatch.setattr(sensor, "_psutil", lambda: FakePsutil())
    out = sensor.collect_host()
    assert out["backend"] == "shutil+psutil"
    assert out["degraded"] == []
    assert out["collected"] == list(sensor.DISK_METRICS + sensor.PSUTIL_METRICS)
    assert len(out["rows"]) == 4
    by_name = {r["metric_name"]: r for r in out["rows"]}
    assert by_name[sensor.M_CPU_USAGE]["metric_value"] == pytest.approx(12.5)
    assert by_name[sensor.M_MEM_USED_PCT]["metric_value"] == pytest.approx(63.0)
    assert by_name[sensor.M_CPU_USAGE]["tags"] == {"type": "cpu"}


def test_collect_host_disk_failure_is_incorrect(env, quiet, monkeypatch):
    """磁盘采不到是**硬故障**(它是蓝本主链路"清理日志"的唯一必需主机指标)。"""
    def boom(_path):
        raise OSError("disk probe failed")

    monkeypatch.setattr(sensor.shutil, "disk_usage", boom)
    out = sensor.collect_host()
    assert out["rows"] == []
    # quiet 夹具下 psutil 软缺口也在 degraded 里, 所以按软缺口过滤后再数硬故障 ——
    # 直接断 len(degraded)==1 会把"软缺口存在"这件事误当成硬故障计数。
    hard = [d for d in out["degraded"] if not d.startswith(sensor.SOFT_GAPS)]
    assert len(hard) == 1
    assert hard[0].startswith("disk:")
    assert ("collect_skip", "incorrect") in pairs(sensor.SCOPE)
    # 这条测试真正要钉的: 磁盘采不到 ⇒ 整体结论必须是 incorrect(不是被软缺口稀释)
    assert sensor._verdict(store.PG_OK, out["degraded"]) == sensor.V_INCORRECT


def test_collect_host_psutil_crash_is_hard_gap(env, monkeypatch):
    """psutil **存在但抛错** ≠ psutil 未装: 前者是故障(incorrect), 后者是软缺口。"""
    monkeypatch.setattr(sensor, "_psutil",
                        lambda: FakePsutil(cpu_raises=RuntimeError("wmi down")))
    out = sensor.collect_host()
    hard = [d for d in out["degraded"] if not d.startswith(sensor.SOFT_GAPS)]
    assert len(hard) == 1
    assert hard[0].startswith("cpu_memory:")
    assert sensor._verdict(store.PG_OK, out["degraded"]) == sensor.V_INCORRECT
    assert ("collect_skip", "incorrect") in pairs(sensor.SCOPE)


# =============================================================== open_pg
def test_open_pg_disabled_when_no_dsn(env):
    """未配 DSN 是常态 ⇒ PG_DISABLED, 且不写 degraded(否则本机每次都判 incorrect)。"""
    conn, state, reason = sensor.open_pg()
    assert conn is None
    assert state == store.PG_DISABLED
    assert reason.strip()


def test_open_pg_unavailable_when_driver_missing(env, monkeypatch):
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    monkeypatch.setattr(store, "_pg_driver", lambda: (None, ""))
    conn, state, _reason = sensor.open_pg()
    assert conn is None
    assert state == store.PG_UNAVAILABLE


def test_open_pg_error_hides_credentials(env, monkeypatch):
    """硬规则⑩: psycopg 的 OperationalError 文本里带 host/user/口令。"""
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    mod = FakeModule(raises=RuntimeError(
        'connection to "postgresql://ops:s3cretPw@10.9.8.7:5432/opsdb" refused'))
    monkeypatch.setattr(store, "_pg_driver", lambda: (mod, "psycopg"))
    conn, state, reason = sensor.open_pg()
    assert conn is None
    assert state == store.PG_ERROR
    assert reason == "RuntimeError"      # 只给类名
    assert "s3cretPw" not in reason
    assert "10.9.8.7" not in reason
    assert ("collect_skip", "incorrect") in pairs(sensor.SCOPE)


def test_open_pg_ok_sets_read_only_session(env, monkeypatch):
    """蓝本 L60 承诺"Sensor 只读", 但它的 conn_ops 在 INSERT ⇒ 代码侧补一道。"""
    conn, cur = make_pg()
    mod = FakeModule(conn=conn)
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    monkeypatch.setattr(store, "_pg_driver", lambda: (mod, "psycopg"))
    got, state, reason = sensor.open_pg()
    assert got is conn
    assert state == store.PG_OK
    assert conn.autocommit is True
    assert cur.calls[0][0] == sensor._SQL_READ_ONLY
    assert "read_only=on" in reason
    assert mod.kwargs[0]["connect_timeout"] == int(sensor.pg_timeout())


def test_open_pg_falls_back_for_legacy_driver(env, monkeypatch):
    """老式驱动的 connect 只吃 dsn ⇒ TypeError 回退, 不能因此判 PG_ERROR。"""
    conn, _cur = make_pg()
    mod = LegacyModule(conn)
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    monkeypatch.setattr(store, "_pg_driver", lambda: (mod, "psycopg2"))
    got, state, _reason = sensor.open_pg()
    assert got is conn
    assert state == store.PG_OK
    assert mod.calls == [FAKE_DSN]


# =============================================================== collect_pg
def test_collect_pg_computes_hit_rate(env, quiet):
    """heap+idx 合并算命中率: (100+50)/(100+10+50+0) = 93.75%。"""
    conn, cur = make_pg(PG_ROUTES)
    out = sensor.collect_pg(conn)
    assert out["degraded"] == []
    assert out["collected"] == list(sensor.PG_METRICS)
    by_name = {r["metric_name"]: r["metric_value"] for r in out["rows"]}
    assert by_name[sensor.M_CACHE_HIT_RATE] == pytest.approx(93.75)
    assert by_name[sensor.M_ACTIVE_CONN] == pytest.approx(7.0)
    assert by_name[sensor.M_LOCK_WAIT] == pytest.approx(2.0)

    active = [c for c in cur.calls if "pg_stat_activity" in c[0]]
    assert active[0][1] == ("active",)     # 值走参数, 不进 SQL 字面量
    assert all(r["source"] == sensor.SOURCE_PG for r in out["rows"])


@pytest.mark.parametrize("vals", [(0, 0, 0, 0), (None, None, None, None), ()])
def test_collect_pg_empty_db_reports_100_not_zero(env, quiet, vals):
    """空库记 100 而不是 0: "没有读盘"与"全部读盘"必须可区分。

    记 0 会让 Analyst 把刚建好的空库判成缓存失效 ⇒ 误报 ⇒ 触发无谓的自治动作。
    同时这一条也钉死 BUG-S3: 全 NULL / 空元组都不得抛 TypeError。
    """
    conn, _cur = make_pg({**PG_ROUTES, "pg_statio_user_tables": vals})
    out = sensor.collect_pg(conn)
    by_name = {r["metric_name"]: r["metric_value"] for r in out["rows"]}
    assert by_name[sensor.M_CACHE_HIT_RATE] == pytest.approx(100.0)
    assert out["degraded"] == []


def test_collect_pg_isolates_single_failure(env, quiet):
    """BUG-S5: 一项崩不得带崩其余两项, 且必须留痕(红线②)。"""
    conn, _cur = make_pg(PG_ROUTES, raises={"pg_locks": RuntimeError("lock view gone")})
    out = sensor.collect_pg(conn)
    assert len(out["rows"]) == 2
    assert sensor.M_LOCK_WAIT not in out["collected"]
    assert len(out["degraded"]) == 1
    # ref 用**指标名**而不是表名: 观测面按指标名对齐, 表名是实现细节
    assert out["degraded"][0].startswith(sensor.M_LOCK_WAIT + ":")
    assert ("collect_skip", "incorrect") in pairs(sensor.SCOPE)


# =============================================================== 慢 SQL
def test_snapshot_slow_sql_modern_variant(env, quiet):
    conn, cur = make_pg(SLOW_ROUTES, {"LIMIT 0": DESC_MODERN})
    out = sensor.snapshot_slow_sql(conn, min_mean_ms=250.0, limit=5)
    assert out["ok"] is True
    assert out["stmt_variant"] == "modern"
    assert out["count"] == 1
    assert out["min_mean_ms"] == 250.0
    assert out["limit"] == 5

    slow = [c for c in cur.calls if "d.datname" in c[0]]
    assert slow[0][0] == sensor._SQL_SLOW_MODERN    # 逐字相等, 无列名插值
    assert slow[0][1] == (250.0, 5)                 # 阈值/LIMIT 走占位符
    assert "250" not in slow[0][0]


def test_snapshot_slow_sql_legacy_variant(env, quiet):
    """PG≤12 走旧列名; 探测结果决定选哪条, 而不是靠"先试一条再报错"。"""
    conn, cur = make_pg(SLOW_ROUTES, {"LIMIT 0": DESC_LEGACY})
    out = sensor.snapshot_slow_sql(conn, min_mean_ms=100.0, limit=3)
    assert out["stmt_variant"] == "legacy"
    slow = [c for c in cur.calls if "d.datname" in c[0]]
    assert slow[0][0] == sensor._SQL_SLOW_LEGACY


def test_snapshot_slow_sql_redacts_query(env, quiet):
    """BUG-S4 + 红线①: 出 sensor 前就必须已脱敏(返回体会进观测面 GET)。

    store 落库时会再脱敏一次, 但那一侧拦不住"已经返回给 HTTP 客户端"的原文。
    """
    conn, _cur = make_pg(SLOW_ROUTES, {"LIMIT 0": DESC_MODERN})
    out = sensor.snapshot_slow_sql(conn, min_mean_ms=1.0, limit=5)
    row = out["rows"][0]
    assert "secret" not in row["query"]
    assert "?" in row["query"]
    assert row["queryid"] == "12345"       # PG 侧 queryid 是数值, 落库列是 TEXT
    assert isinstance(row["queryid"], str)
    assert row["db_name"] == "opsdb"
    assert row["calls"] == 7
    assert row["mean_time"] == pytest.approx(250.5)
    assert row["snap_time"] == store.utcnow()


@pytest.mark.parametrize("desc,raises", [
    ((), None),                                        # 扩展未启用: 探测无列
    (DESC_MODERN, RuntimeError("no such extension")),  # 探测直接报错
])
def test_snapshot_slow_sql_probe_failure_degrades(env, quiet, desc, raises):
    """pg_stat_statements 不可用 ⇒ 判 incorrect(采不到 ≠ 没有慢 SQL)。

    这里最坏的写法是静默返回 ok=True/count=0 —— 那等于宣称"数据库没有慢查询",
    是红线②最典型的静默失败形态。
    """
    conn, _cur = make_pg({"LIMIT 0": [], "d.datname": [SLOW_ROW]},
                         {"LIMIT 0": desc} if raises else None,
                         raises=None)
    conn.cur.descriptions = {"LIMIT 0": desc}
    conn.cur.raises = {"LIMIT 0": raises} if raises else {}
    out = sensor.snapshot_slow_sql(conn, min_mean_ms=1.0, limit=5)
    assert out["ok"] is False
    assert out["count"] == 0
    assert out["rows"] == []
    assert out["stmt_variant"] == ""
    assert len(out["degraded"]) == 1
    assert out["degraded"][0].startswith("slow_sql:")
    assert ("collect_skip", "incorrect") in pairs(sensor.SCOPE)


def test_snapshot_slow_sql_skips_rows_without_queryid(env, quiet):
    """无 queryid 的行无法幂等去重(store 侧 id=sha256(snap_time|queryid))⇒ 丢弃。"""
    dirty = [(None, "SELECT 1", 1, 1.0, 1.0, 1, 1, 1, "db"),
             ("", "SELECT 2", 1, 1.0, 1.0, 1, 1, 1, "db"),
             SLOW_ROW]
    conn, _cur = make_pg({"LIMIT 0": [], "d.datname": dirty},
                         {"LIMIT 0": DESC_MODERN})
    out = sensor.snapshot_slow_sql(conn, min_mean_ms=1.0, limit=5)
    assert out["ok"] is True
    assert out["count"] == 1
    assert out["rows"][0]["queryid"] == "12345"


def test_snapshot_slow_sql_short_tuple_does_not_raise(env, quiet):
    """红线③: 驱动只回一列时, 缺位取默认值而不是抛 IndexError。"""
    conn, _cur = make_pg({"LIMIT 0": [], "d.datname": [(999,)]},
                         {"LIMIT 0": DESC_MODERN})
    out = sensor.snapshot_slow_sql(conn, min_mean_ms=1.0, limit=5)
    assert out["ok"] is True
    assert out["count"] == 1
    row = out["rows"][0]
    assert row["queryid"] == "999"
    assert row["query"] == "none"        # store.redact_query 的空值兜底
    assert row["db_name"] == ""
    assert row["calls"] == 0
    assert row["total_time"] == pytest.approx(0.0)


# =============================================================== run_collect
def test_run_collect_local_baseline(env, quiet):
    """本机基线(无 DSN + 无 psutil): unknown, 且 ok=True —— 常态不该报警。"""
    res = sensor.run_collect()
    assert_shape(res)
    assert res["pg_state"] == store.PG_DISABLED
    assert res["verdict"] == sensor.V_UNKNOWN
    assert res["ok"] is True
    assert res["metrics_rows"] == 2
    assert res["slow_rows"] == 0
    assert len(res["degraded"]) == 1
    assert res["degraded"][0].startswith(sensor.SOFT_GAPS[0])
    # PG_DISABLED 不写 degraded: 它不是故障
    assert not any(d.startswith("pg:") for d in res["degraded"])
    assert ("collect", "unknown") in pairs(sensor.SCOPE)


def test_run_collect_driver_missing_is_incorrect(env, quiet, monkeypatch):
    """配了 DSN 但没装驱动 ⇒ 这是真缺口(想采采不到), 必须 incorrect。"""
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    monkeypatch.setattr(store, "_pg_driver", lambda: (None, ""))
    res = sensor.run_collect()
    assert_shape(res)
    assert res["pg_state"] == store.PG_UNAVAILABLE
    assert res["verdict"] == sensor.V_INCORRECT
    assert res["ok"] is False
    assert any(d.startswith(f"pg:{store.PG_UNAVAILABLE}") for d in res["degraded"])
    assert ("collect", "incorrect") in pairs(sensor.SCOPE)


def test_run_collect_full_chain(env, monkeypatch):
    """假驱动全链路: 5 行指标(2 磁盘 + 3 PG) + 1 行慢 SQL, 连接必须被关闭。

    verdict=correct 而非 unknown: 软缺口(psutil 未装)不降级整体结论, 但它仍在
    degraded 列表里可见 —— "correct"的语义是"本次采集在其能力范围内全部成功",
    不是"什么都采到了"。这与 fail-closed 不冲突: 红线是**绝不谎报**, 而这里
    缺口是显式列出的。
    """
    conn, _cur = make_pg({**PG_ROUTES, **SLOW_ROUTES}, {"LIMIT 0": DESC_MODERN})
    made: list[FakeConn] = []

    def fake_connect(dsn, **kwargs):
        made.append(conn)
        return conn

    monkeypatch.setattr(sensor, "_psutil", lambda: None)
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    monkeypatch.setattr(store, "_pg_driver",
                        lambda: (SimpleNamespace(connect=fake_connect), "psycopg"))
    res = sensor.run_collect()
    assert_shape(res)
    assert res["pg_state"] == store.PG_OK
    assert res["verdict"] == sensor.V_CORRECT
    assert res["metrics_rows"] == 5
    assert res["slow_rows"] == 1
    assert res["slow_sql"]["stmt_variant"] == "modern"
    assert made and made[0].closed is True       # finally 里必须关连接
    assert all(d.startswith(sensor.SOFT_GAPS[0]) for d in res["degraded"])

    stored = rows("SELECT * FROM ops_slow_sql")
    assert len(stored) == 1
    assert "secret" not in stored[0]["query"]     # 双重脱敏后仍无原文
    assert stored[0]["db_name"] == "opsdb"
    assert len(rows("SELECT * FROM ops_metrics")) == 5


def test_run_collect_idempotent(env, quiet, monkeypatch):
    """同一采集时刻重跑不得产生重复行(store 侧内容键 + ON CONFLICT DO UPDATE)。"""
    monkeypatch.setattr(store, "utcnow", lambda: "2026-11-05T00:00:00+00:00")
    first = sensor.run_collect()
    second = sensor.run_collect()
    assert first["collect_time"] == second["collect_time"] == "2026-11-05T00:00:00+00:00"
    assert len(rows("SELECT * FROM ops_metrics")) == 2


def test_run_collect_persist_false_writes_nothing(env, quiet):
    res = sensor.run_collect(persist=False)
    assert res["metrics_rows"] == 2
    assert rows("SELECT * FROM ops_metrics") == []
    assert ("collect", res["verdict"]) in pairs(sensor.SCOPE)


def test_run_collect_host_crash_keeps_shape(env, quiet, monkeypatch):
    """BUG-S5 的回归钉: 主机侧整体崩 ⇒ 返回结构仍恒定, PG 那半批继续跑。"""
    def boom():
        raise RuntimeError("host collector exploded")

    monkeypatch.setattr(sensor, "collect_host", boom)
    res = sensor.run_collect()
    assert_shape(res)
    assert res["verdict"] == sensor.V_INCORRECT
    assert res["ok"] is False
    assert any(d.startswith("host:") for d in res["degraded"])
    assert res["host"]["backend"] == "none"
    assert res["host"]["rows"] == 0


def test_ledger_never_uses_execute_event(env, quiet):
    """⑥ 不污染熔断计数: sensor 的事件集里绝不允许出现 store.EVENT_EXECUTE。

    `recent_fail_count()` 只数 execute 类事件。若采集失败也算进去, 一次 PG 重启
    就能把 Executor 的自动执行权限熔断掉 —— 那是"监控把被监控对象搞瘫"。
    """
    sensor.run_collect()
    got = events()
    assert store.EVENT_EXECUTE not in got
    assert store.EVENT_ERROR not in got
    assert sensor.EVENT_COLLECT in got


# =============================================================== status()
def test_status_leaks_no_credentials(env, quiet, monkeypatch):
    """红线①: status() 会进观测面 GET, 不得回显 DSN/口令/host/绝对路径。

    必须挂 quiet 夹具: `host.metrics` 与 `psutil_available` 都随 `_psutil()` 的
    真实探测结果而变(本机实测装了 psutil 7.2.2)。不钉死就等于把断言交给环境 ——
    换一台机器就红, 而且红的原因与被测契约无关。
    """
    monkeypatch.setenv(store._ENV_PG_DSN, FAKE_DSN)
    st = sensor.status()
    blob = json.dumps(st, ensure_ascii=False)
    assert "s3cretPw" not in blob
    assert "10.9.8.7" not in blob
    assert FAKE_DSN not in blob
    assert str(store.home()) not in blob

    assert st["read_only"] is True
    assert st["writes_embeddings"] is False
    assert st["pg"]["dsn_configured"] is True
    assert st["pg"]["timeout_seconds"] == sensor.DEFAULT_PG_TIMEOUT
    home = store.home()
    assert st["host"]["disk_anchor"] == (home.drive or home.name)
    assert st["host"]["psutil_available"] is False
    assert st["host"]["metrics"] == sensor.DISK_METRICS
    assert st["slow_sql"] == {"min_mean_ms": sensor.DEFAULT_SLOW_MEAN_MS,
                              "limit": sensor.DEFAULT_SLOW_LIMIT}
    assert st["metric_names"]["pg"] == sensor.PG_METRICS


def test_status_host_metrics_track_psutil_presence(env, monkeypatch):
    """psutil 在/不在 ⇒ status() 的 host 面必须跟着变, 且**只**变这两处。

    `metric_names["host"]` 恒为全集(它是"本模块认识哪些指标"的声明, 不是"这次
    能采到哪些"), 若它也随探测结果漂, 观测面就会把能力清单和环境状态混为一谈。
    """
    monkeypatch.setattr(sensor, "_psutil", lambda: FakePsutil())
    st = sensor.status()
    assert st["host"]["psutil_available"] is True
    assert st["host"]["metrics"] == sensor.DISK_METRICS + sensor.PSUTIL_METRICS
    assert st["metric_names"]["host"] == sensor.DISK_METRICS + sensor.PSUTIL_METRICS
