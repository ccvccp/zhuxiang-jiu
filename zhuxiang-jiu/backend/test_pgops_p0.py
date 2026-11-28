"""PG 运维自治回路 · P0 测试(存储内核: 建表播种 / 幂等主键 / 台账不静默 / fail-closed)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_p0.py -q -o addopts=""

本文件钉死的是**契约**而不是实现细节 —— 每条断言都对应一条红线或一处
"看起来能跑其实错了"的静默失败形态。重点四处:

    ① `_exec_batch` 的 rowcount 语义: 必须 `>= 0` 判断而不是真值判断,
       否则 UPDATE 命中 0 行会被回落成 len(params)=1, 审批一个不存在的
       runbook 会返回 matched=True(红线②最坏形态)。
    ② `audit_stats` 的双时间窗: 主聚合按 audit_time, total 子查询按
       create_time ⇒ 未裁决行(audit_time='')恒不进 decided。
    ③ `policy_config` 的 fail-closed: 急停闸解析不出 ⇒ locked=True
       (不是 False), 任一旋钮缺失 ⇒ complete=False ⇒ L1/L2 打不开。
    ④ PG 写路径的守卫顺序: `write_pg` 先判 capability 再判表名,
       `sync_table` 反之; 且只有 write_pg 的跳过分支写台账。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100):
测试自己写脏了门禁就过不去, 这是刻意的。
"""
import hashlib
import json
import sqlite3
import sys
import types
from datetime import UTC, datetime

import pytest

import services.pgops_store_service as svc


# =============================================================== 夹具
@pytest.fixture()
def home(tmp_path, monkeypatch):
    """硬隔离: DB 落 tmp_path, 并清掉一切会改变 PG 四态判定的 env"""
    monkeypatch.setenv(svc._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(svc._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(svc._ENV_PG_ENABLED, raising=False)
    svc.init_db()
    return tmp_path


@pytest.fixture()
def bare(tmp_path, monkeypatch):
    """未建表的空工作区: 验"表不存在时不抛异常"的降级路径"""
    monkeypatch.setenv(svc._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(svc._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(svc._ENV_PG_ENABLED, raising=False)
    return tmp_path


def one(sql: str, params: tuple = ()) -> dict:
    """直读一行(绕开只读 API, 断言落库真值而不是断言 API 回显)"""
    conn = svc.connect()
    try:
        rows = svc._rows(conn.execute(sql, params))
    finally:
        conn.close()
    return rows[0] if rows else {}


def raw_exec(sql: str, params: tuple = ()) -> None:
    conn = svc.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def ledger_where(**kv: str) -> list[dict]:
    """按列等值查台账(键只来自本模块常量 ⇒ 不构成 SQL 拼接注入面)"""
    conn = svc.connect()
    try:
        if not kv:
            return svc._rows(conn.execute("SELECT * FROM store_ledger ORDER BY id"))
        keys = list(kv)
        where = " AND ".join(f"{k}=?" for k in keys)
        return svc._rows(conn.execute(
            f"SELECT * FROM store_ledger WHERE {where} ORDER BY id",
            tuple(kv[k] for k in keys)))
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def count(sql: str, params: tuple = ()) -> int:
    return int(one(f"SELECT COUNT(*) AS n FROM ({sql})", params).get("n", 0))


# =============================================================== 时间与路径
def test_utcnow_is_tz_aware_second_precision():
    """与 document_store_service 同口径: tz-aware + 秒精度(拒 naive)。

    秒精度是个**约束**不是缺陷: 所有窗口过滤都靠定长 ISO 串字典序比较,
    一旦混入亚秒位, 长度不齐会让 '2026-11-05T10:00:00.5+00:00' 与
    '2026-11-05T10:00:00+00:00' 的比较结果偏离直觉。
    """
    text = svc.utcnow()
    assert text.endswith("+00:00")
    assert len(text) == 25
    parsed = datetime.fromisoformat(text)
    assert parsed.tzinfo is not None
    assert parsed.microsecond == 0


def test_home_prefers_env_and_db_path_is_pinned(home):
    assert svc.home() == home
    assert svc.db_path() == home / ".trae" / "pgops.db"
    assert svc.db_path().is_file()


def test_home_falls_back_to_repo_root(monkeypatch):
    """无 PGOPS_HOME 时落 repo_root(backend 的上上级) —— 生产路径, 只验形状"""
    monkeypatch.delenv(svc._ENV_HOME, raising=False)
    from pathlib import Path
    root = Path(svc.__file__).resolve().parents[3]
    assert svc.home() == root
    assert svc.db_path() == root / ".trae" / "pgops.db"


def test_init_db_creates_all_read_tables_and_seeds_eight_knobs(home):
    assert svc.init_db() == str(svc.db_path())   # 幂等: 二次调用不报错
    tables = {r["name"] for r in svc._rows(svc.connect().execute(
        "SELECT name FROM sqlite_master WHERE type='table'"))}
    assert set(svc.READ_TABLES) <= tables
    cfg = svc.get_config_map()
    assert set(cfg) == {k for k, _, _ in svc._SEED_CONFIG}
    assert len(cfg) == 8
    # 逐值钉死: 这 8 个数字直接进 OPA data.config, 改了等于改策略
    want = {"emergency_lock": "false", "l1_confidence_min": "70",
            "l2_confidence_min": "80", "peak_hour_start": "9", "peak_hour_end": "21",
            "maintain_hour_start": "2", "maintain_hour_end": "4", "max_consec_fail": "3"}
    assert {k: v["value"] for k, v in cfg.items()} == want
    assert all(v["updated_by"] == "system" for v in cfg.values())
    assert all(v["remark"] for v in cfg.values())


def test_seed_does_not_overwrite_manual_value(home):
    """ON CONFLICT DO NOTHING 的意义: 人工调过的旋钮不被重启悄悄改回去"""
    assert svc.set_config("emergency_lock", "true", updated_by="ops")["ok"] is True
    svc.init_db()
    row = svc.get_config_map()["emergency_lock"]
    assert row["value"] == "true"
    assert row["updated_by"] == "ops"


# =============================================================== 台账(红线②)
def test_ledger_never_raises_and_self_heals_missing_table(bare):
    """表不存在时 ledger 补建表重试一次而不是抛异常。

    这条是整个 fail-closed 体系的地基: 台账若能在最需要留痕的时刻自己炸掉,
    「不允许静默失败」就成了一句注释。
    """
    assert not (bare / ".trae" / "pgops.db").exists()
    svc.ledger(svc.EVENT_ERROR, "incorrect", scope="s", ref_id="r", detail="d")
    rows = ledger_where(event="error")
    assert len(rows) == 1
    assert (rows[0]["scope"], rows[0]["verdict"], rows[0]["ref_id"]) == ("s", "incorrect", "r")
    assert rows[0]["detail"] == "d"


def test_ledger_truncates_detail_to_2000(bare):
    """detail 截断防的是异常堆栈把台账撑爆(硬规则⑩的存储侧落点)"""
    svc.ledger("x", detail="y" * 3000)
    assert len(ledger_where(event="x")[0]["detail"]) == 2000


# =============================================================== 内容键与脱敏
def test_content_key_is_deterministic_sha256_of_pipe_joined_parts():
    key = svc.content_key("a", "b")
    assert len(key) == 64                                  # PG VARCHAR(64) 上限
    assert key == hashlib.sha256(b"a|b").hexdigest()
    assert svc.content_key("a", "b") == key                # 确定性 ⇒ 重跑幂等
    assert svc.content_key("a", 1) == svc.content_key("a", "1")


def test_content_key_treats_none_as_empty_string():
    """None 与 "" 同键是幂等的**代价**, 必须钉死而不是留作惊讶"""
    assert svc.content_key(None, "x") == svc.content_key("", "x")


def test_redact_query_masks_literals_string_before_number():
    """先串后数: 串里的数字不得被二次掩码, 否则同一 SQL 两次脱敏结果不同"""
    assert svc.redact_query("select 1 from t where a=12.5") == "select ? from t where a=?"
    assert svc.redact_query("select 'x9' from t where n=9") == "select ? from t where n=?"
    assert svc.redact_query("select 'it''s' from t") == "select ? from t"


def test_redact_query_falls_back_to_none_for_empty(home):
    """红线③: 关键列不留空串。空 query 落 'none' 而不是 ''"""
    assert svc.redact_query("") == "none"
    assert svc.redact_query(None) == "none"
    assert svc.redact_query("   \n\t ") == "none"


def test_redact_query_collapses_whitespace_and_truncates():
    assert svc.redact_query("select   a\n from\tt") == "select a from t"
    long_text = svc.redact_query("x" * 2000)
    assert long_text.endswith("...[truncated]")
    assert len(long_text) == svc.MAX_QUERY_LEN + len("...[truncated]")


def test_dumps_keeps_unicode_and_falls_back_on_cycle():
    assert svc._dumps({"k": "中文"}, "{}") == '{"k": "中文"}'
    cyclic: dict = {}
    cyclic["self"] = cyclic
    assert svc._dumps(cyclic, "[]") == "[]"                # 循环引用不炸调用方
    assert "2026-01-01" in svc._dumps({"d": datetime(2026, 1, 1, tzinfo=UTC)}, "{}")


# =============================================================== 纯函数工具
def test_pct_returns_none_when_denominator_not_positive():
    """分母 ≤0 ⇒ None(既不是 0% 也不是 100%)。

    review 侧必须把 None 读成「样本不足, 不升级」; 拿 0 会误判成"准确率为零
    不许升级"(结论歪打正着), 拿 100 会直接放行 L2 —— 后者是事故。
    """
    assert svc._pct(1, 3) == 33.33
    assert svc._pct(1, 2) == 50.0
    assert svc._pct(0, 0) is None
    assert svc._pct(5, 0) is None
    assert svc._pct("a", "b") is None
    assert svc._pct(None, 4) == 0.0


def test_limit_clamps_to_default_and_max():
    assert svc._limit("x") == 100
    assert svc._limit(0) == 100
    assert svc._limit(-3) == 100
    assert svc._limit(99999) == svc.MAX_LIMIT
    assert svc._limit(50, default=7) == 50
    assert svc._limit(None, default=7) == 7


def test_since_is_second_precision_and_comparable_by_lexicographic_order():
    """窗口起点必须与 utcnow() 同格式(定长 + 同偏移)才能在 SQL 里字典序比较 ——
    sqlite 的 datetime() 认不得带偏移的 ISO 串, 在 SQL 里做时间转换必然静默失效。
    """
    text = svc._since(hours=1)
    assert len(text) == 25
    assert text.endswith("+00:00")
    delta = datetime.now(UTC) - datetime.fromisoformat(text)
    assert 3500 < delta.total_seconds() < 3700
    assert svc._since(days=1) < text


def test_loads_swallows_bad_json_and_non_string():
    """一行脏数据不得毁掉整个列表查询(观测面自己的可用性)"""
    assert svc._loads("", {}) == {}
    assert svc._loads("{bad", []) == []
    assert svc._loads(None, 0) == 0
    assert svc._loads(123, "f") == "f"
    assert svc._loads('{"a": 1}', {}) == {"a": 1}


def test_like_escapes_wildcards_as_literals():
    """不转义的话一个 '%' 就把带索引的过滤查询变成全表扫 + 全量返回"""
    assert svc._like("x") == "%x%"
    assert svc._like("%a_") == "%\\%a\\_%"
    assert svc._like("a\\b") == "%a\\\\b%"


def test_query_returns_rows_and_swallows_errors(home):
    assert svc._query("SELECT 1 AS n") == ([{"n": 1}], "")
    before = count("SELECT 1 FROM store_ledger")
    rows, err = svc._query("SELECT * FROM nope")
    assert rows == []
    assert "no such table" in err
    # 红线②: 只读查询失败也必须留痕, 否则"降级不可见"正好发生在最该看见的时候
    assert count("SELECT 1 FROM store_ledger") == before + 1


def test_read_result_shell_reports_ok_count_and_extra(home):
    out = svc._read_result([{"a": 1}], "", total=5)
    assert (out["ok"], out["count"], out["error"], out["total"]) == (True, 1, "", 5)
    bad = svc._read_result([], "boom")
    assert bad["ok"] is False
    assert bad["error"] == "boom"


# =============================================================== 配置读写
def test_get_config_degrades_to_default_when_table_missing(bare):
    """观测/策略路径不得因为"表还没建"而抛 —— 抛了就变成启动顺序耦合"""
    assert svc.get_config("emergency_lock", "fallback") == "fallback"
    assert svc.get_config_map() == {}


def test_set_config_rejects_non_identifier_key(home):
    """配置键将来会出现在 OPA 的 data.config.* 路径里, 放任任意字符串
    等于给策略树开后门(安全硬规则⑤⑧的同源风险)。"""
    for bad in ("Bad Key", "1abc", "A", "a" * 65, "drop_table; --", "", None):
        out = svc.set_config(bad, "v")
        assert out["ok"] is False, bad
        assert out["error"].startswith("key_invalid"), bad
        assert out["value"] == ""
    assert one("SELECT COUNT(*) AS n FROM ops_config")["n"] == 8   # 一个都没写进去


def test_set_config_accepts_64_char_key_and_none_value(home):
    out = svc.set_config("a" * 64, None, updated_by="ops", remark="r")
    assert out["ok"] is True
    assert out["value"] == ""                      # None → ""(红线③: 不留 NULL)
    row = one("SELECT value,remark,updated_by FROM ops_config WHERE key=?", ("a" * 64,))
    assert (row["value"], row["remark"], row["updated_by"]) == ("", "r", "ops")


def test_set_config_upserts_and_leaves_ledger_trail(home):
    """成功也要留痕: 旋钮变更是"谁在什么时候把闸门打开的"的唯一证据"""
    assert svc.set_config("l1_confidence_min", "75")["ok"] is True
    assert svc.set_config("l1_confidence_min", "88", updated_by="ops")["ok"] is True
    assert one("SELECT COUNT(*) AS n FROM ops_config")["n"] == 8      # upsert 不新增行
    assert svc.get_config("l1_confidence_min", "") == "88"
    rows = ledger_where(event=svc.EVENT_CONFIG, scope="ops_config")
    assert len(rows) == 2
    assert all(r["verdict"] == "correct" for r in rows)
    assert "by=ops" in rows[-1]["detail"]


# =============================================================== 策略配置(fail-closed)
def test_policy_config_is_complete_and_unlocked_on_seed(home):
    """播种 8 项的全部意义就在这一条: complete=True ⇒ L1/L2 才可能打开"""
    out = svc.policy_config()
    assert out["config"] == svc.DEFAULT_POLICY_CONFIG
    assert out["degraded"] == []
    assert out["complete"] is True
    assert out["locked"] is False
    assert set(out["source"]) == set(svc.DEFAULT_POLICY_CONFIG)
    assert set(out["source"].values()) == {"db"}


def test_policy_config_unparsable_emergency_lock_locks_everything(home):
    """全局急停闸解析不出 ⇒ locked=True 而不是 False。

    库里被写成 'ture'(拼错)时判 False = 闸门静默失效, 判 True = 全部动作压回
    L0, 后者只是不方便, 前者是事故。
    """
    svc.set_config("emergency_lock", "ture")
    out = svc.policy_config()
    assert out["locked"] is True
    assert out["config"]["emergency_lock"] is True
    assert out["complete"] is False
    assert out["source"]["emergency_lock"] == "coerced"
    assert "emergency_lock_unparsable(ture)=>locked" in out["degraded"]


def test_policy_config_reports_true_lock_and_parses_all_bool_spellings(home):
    for text in ("true", "1", "yes", "on", "t", "TRUE"):
        svc.set_config("emergency_lock", text)
        assert svc.policy_config()["locked"] is True, text
    for text in ("false", "0", "no", "off", "f"):
        svc.set_config("emergency_lock", text)
        assert svc.policy_config()["locked"] is False, text


def test_policy_config_missing_knob_is_incomplete(home):
    """只播种 1 项时 complete 恒 False ⇒ L1/L2 永远打不开, 这是最隐蔽的
    fail-closed 误伤; 反向也必须成立: 少一项就得报出来, 而不是拿默认值蒙混。"""
    raw_exec("DELETE FROM ops_config WHERE key=?", ("l2_confidence_min",))
    out = svc.policy_config()
    assert out["complete"] is False
    assert out["source"]["l2_confidence_min"] == "default"
    assert out["config"]["l2_confidence_min"] == 80
    assert "l2_confidence_min_missing=>default(80)" in out["degraded"]


def test_policy_config_unparsable_int_is_coerced_to_default(home):
    svc.set_config("l1_confidence_min", "abc")
    out = svc.policy_config()
    assert out["source"]["l1_confidence_min"] == "coerced"
    assert out["config"]["l1_confidence_min"] == 70
    assert "l1_confidence_min_unparsable(abc)=>default(70)" in out["degraded"]


def test_policy_config_flags_reversed_windows_and_out_of_range(home):
    """区间写反(start>=end)会让 rego 的区间判定恒假 ⇒ L2 永远进不去,
    而这看起来完全像"配置正常但就是不自动执行"。必须在注入前就叫出来。"""
    svc.set_config("maintain_hour_start", "5")
    assert "maintain_window_reversed(5>=4)" in svc.policy_config()["degraded"]

    svc.set_config("l2_confidence_min", "200")
    assert "l2_confidence_min_out_of_range(200)" in svc.policy_config()["degraded"]

    svc.set_config("max_consec_fail", "0")
    assert "max_consec_fail_non_positive(0)" in svc.policy_config()["degraded"]

    svc.set_config("l1_confidence_min", "90")
    svc.set_config("l2_confidence_min", "80")
    assert "confidence_min_l1_gt_l2" in svc.policy_config()["degraded"]


# =============================================================== 写入层: 指标
def test_record_metric_coerces_unparsable_value_to_zero_and_records_unknown(home):
    """红线③: 脏值落 0.0 + 台账 unknown, **不返回错误** —— 采集不因一行脏数据失败"""
    out = svc.record_metric("cpu_usage", "abc", source="sensor")
    assert out["ok"] is True
    assert out["rows"] == 1
    row = one("SELECT * FROM ops_metrics WHERE id=?", (out["ids"][0],))
    assert row["metric_value"] == 0.0
    assert row["source"] == "sensor"
    assert (row["pg_synced"], row["pg_error"]) == (0, "")
    led = ledger_where(event=svc.EVENT_METRIC, verdict="unknown")
    assert len(led) == 1
    assert led[0]["ref_id"] == "cpu_usage"
    assert led[0]["detail"] == "value_unparsable('abc')=>0.0"


def test_record_metric_parses_numeric_string_and_stays_silent(home):
    out = svc.record_metric("mem", "3.5")
    assert one("SELECT metric_value FROM ops_metrics WHERE id=?",
               (out["ids"][0],))["metric_value"] == 3.5
    assert ledger_where(event=svc.EVENT_METRIC, verdict="unknown") == []
    assert len(ledger_where(event=svc.EVENT_METRIC, verdict="correct")) == 1


def test_record_metric_id_is_content_key_and_rerun_overwrites(home):
    ts = svc.utcnow()
    a = svc.record_metric("qps", 1, collect_time=ts, tags={"db": "zx"}, source="s")
    b = svc.record_metric("qps", 2, collect_time=ts, tags={"db": "zx"}, source="s")
    assert a["ids"][0] == b["ids"][0] == svc.content_key(ts, "qps", "s", '{"db": "zx"}')
    assert count("SELECT id FROM ops_metrics") == 1
    got = one("SELECT metric_value FROM ops_metrics WHERE id=?", (a["ids"][0],))
    assert got["metric_value"] == 2.0


def test_record_metrics_reports_empty_batch_without_touching_ledger(home):
    before = count("SELECT id FROM store_ledger")
    assert svc.record_metrics([]) == {
        "ok": True, "rows": 0, "ids": [], "skipped": 0, "error": ""}
    assert count("SELECT id FROM store_ledger") == before


def test_record_metrics_skips_invalid_rows_and_fails_when_none_survive(home):
    out = svc.record_metrics([{}, {"metric_name": "  "}, "notadict", 42])
    assert out["ok"] is False
    assert out["error"] == "no_valid_rows"
    assert (out["skipped"], out["rows"]) == (4, 0)
    assert count("SELECT id FROM ops_metrics") == 0
    led = ledger_where(event=svc.EVENT_METRIC, verdict="unknown")
    assert len(led) == 1
    assert led[0]["detail"] == "skipped_rows=4"


def test_record_metrics_coerces_bad_value_silently_unlike_record_metric(home):
    """★ 钉死一处刻意的不对称: 批量路径的脏值也落 0.0, 但**不写 unknown 台账**。

    单条 record_metric 写台账, 批量不写 —— 一次采集可能几百行, 逐行留痕会把
    store_ledger 撑成比数据本身还大的表。代价是"批量里的脏值不可追溯", 这个
    代价必须显式钉在测试里, 而不是留给下一个读代码的人当惊讶。
    """
    out = svc.record_metrics([{"metric_name": "m", "metric_value": "bad"}])
    assert (out["ok"], out["rows"], out["skipped"]) == (True, 1, 0)
    assert one("SELECT metric_value FROM ops_metrics WHERE id=?",
               (out["ids"][0],))["metric_value"] == 0.0
    assert [r["detail"] for r in ledger_where(event=svc.EVENT_METRIC)] == ["rows=1"]


# =============================================================== 写入层: 慢SQL
def test_record_slow_sql_redacts_query_and_casts_numeric_columns(home):
    row = {"queryid": "-123", "snap_time": "2026-11-05T00:00:00+00:00",
           "db_name": "zx", "query": "SELECT * FROM t WHERE id=42 AND n='x9'",
           "calls": "3", "total_time": "1.5", "mean_time": 0.5, "rows": "10",
           "shared_blks_hit": None, "shared_blks_read": "7"}
    out = svc.record_slow_sql([row])
    assert (out["ok"], out["rows"]) == (True, 1)
    got = one("SELECT * FROM ops_slow_sql WHERE id=?", (out["ids"][0],))
    assert got["id"] == svc.content_key("2026-11-05T00:00:00+00:00", "-123")
    # 红线①: 字面量入库前必须掩码, 否则敏感值顺着观测面出对外视图
    assert got["query"] == "SELECT * FROM t WHERE id=? AND n=?"
    assert (got["calls"], got["rows"], got["shared_blks_read"]) == (3, 10, 7)
    assert got["shared_blks_hit"] == 0          # None ⇒ 0, 不留 NULL(红线③)
    assert (got["total_time"], got["mean_time"]) == (1.5, 0.5)


def test_record_slow_sql_skips_rows_without_queryid(home):
    assert svc.record_slow_sql([])["ok"] is True
    out = svc.record_slow_sql([{"db_name": "zx"}, {"queryid": "  "}, "x"])
    assert out["ok"] is False
    assert out["error"] == "no_valid_rows"
    assert out["skipped"] == 3
    led = ledger_where(event=svc.EVENT_SLOW_SQL, verdict="unknown")
    assert led[0]["detail"] == "skipped_rows=3"


def test_record_slow_sql_is_idempotent_per_snapshot(home):
    ts = svc.utcnow()
    a = svc.record_slow_sql([{"queryid": "q1", "snap_time": ts, "calls": 1}])
    b = svc.record_slow_sql([{"queryid": "q1", "snap_time": ts, "calls": 9}])
    assert a["ids"][0] == b["ids"][0]
    assert count("SELECT id FROM ops_slow_sql") == 1
    assert one("SELECT calls FROM ops_slow_sql")["calls"] == 9
    # 不同快照时刻 ⇒ 新行(时序要留痕, 不是覆盖)
    c = svc.record_slow_sql([{"queryid": "q1", "snap_time": ts + "Z", "calls": 2}])
    assert c["ids"][0] != a["ids"][0]
    assert count("SELECT id FROM ops_slow_sql") == 2


# =============================================================== 写入层: 知识库
def test_upsert_knowledge_requires_both_title_and_content(home):
    for title, content in (("", "c"), ("t", ""), ("  ", "c"), (None, "c"), ("t", None)):
        out = svc.upsert_knowledge(title, content)
        assert out["ok"] is False, (title, content)
        assert out["error"] == "title_and_content_required"
        assert (out["rows"], out["ids"]) == (0, [])
    assert count("SELECT id FROM ops_knowledge") == 0
    # 红线②: 拒绝也留痕, 且 verdict 是 incorrect(判定明确)而不是 unknown
    led = ledger_where(event=svc.EVENT_KNOWLEDGE, verdict="incorrect")
    assert len(led) == 5
    assert {r["detail"] for r in led} == {"empty_title_or_content"}


def test_upsert_knowledge_stores_vector_dim_and_degraded_flag(home):
    from services import bugfix_embed_service as emb

    out = svc.upsert_knowledge("索引膨胀", "pg_repack 在线重整", category="runbook")
    assert (out["ok"], out["rows"]) == (True, 1)
    got = one("SELECT * FROM ops_knowledge WHERE id=?", (out["ids"][0],))
    vec = json.loads(got["embed_json"])
    assert got["embed_dim"] == len(vec) > 0
    # 降级(hash 向量)与真模型向量必须在数据里可区分: 伪造的向量会以
    # "看起来能检索"的姿态参与近邻查询, 比留空危害大
    assert got["embed_backend"] != "none"
    assert got["degraded"] == int(emb.is_degraded(got["embed_backend"]))
    assert got["category"] == "runbook"
    assert got["id"] == svc.content_key("runbook", "索引膨胀", "pg_repack 在线重整")


def test_upsert_knowledge_defaults_category_to_general(home):
    out = svc.upsert_knowledge("T", "C")
    got = one("SELECT category FROM ops_knowledge WHERE id=?", (out["ids"][0],))
    assert got["category"] == "general"
    assert out["ids"][0] == svc.content_key("general", "T", "C")
    # 空白 category 也回落 general ⇒ 与不传同键(幂等口径一致)
    assert svc.upsert_knowledge("T", "C", category="   ")["ids"][0] == out["ids"][0]
    assert count("SELECT id FROM ops_knowledge") == 1


def test_upsert_knowledge_key_includes_content_so_edits_append_not_overwrite(home):
    """id = sha256(category|title|content) ⇒ **改内容产生新行, 不是覆盖旧行**。

    连带后果: `_KNOWLEDGE_SQL` 里的 `DO UPDATE SET content=excluded.content`
    对"内容变更"永远打不中(内容变 ⇒ 键变 ⇒ 不是冲突), 真正会走到 DO UPDATE
    的只有同键重报(刷 embed 相关列)。所以知识库是**按内容追加**的:
    同一 (category,title) 会积累历史版本。这是刻意的 —— 静默覆盖旧 runbook
    会让"某次误改把正确处置方案改坏了"无从追溯, 而 Librarian 检索到的
    是哪一版也无法事后复现。
    """
    a = svc.upsert_knowledge("T", "C", category="general")
    b = svc.upsert_knowledge("T", "C", category="faq")
    assert a["ids"][0] != b["ids"][0]
    assert count("SELECT id FROM ops_knowledge") == 2
    c = svc.upsert_knowledge("T", "C2", category="faq")
    assert c["ids"][0] != b["ids"][0]
    assert count("SELECT id FROM ops_knowledge") == 3
    # 旧版仍在且内容未被篡改(留痕)
    assert one("SELECT content FROM ops_knowledge WHERE id=?",
               (b["ids"][0],))["content"] == "C"
    # 同键重报才是真幂等
    assert svc.upsert_knowledge("T", "C2", category="faq")["ids"][0] == c["ids"][0]
    assert count("SELECT id FROM ops_knowledge") == 3


# =============================================================== 写入层: 报告
def test_record_report_id_is_time_keyed_and_rerun_overwrites(home):
    ts = "2026-11-05T00:00:00+00:00"
    out = svc.record_report("", report_time=ts)
    assert (out["ok"], out["rows"]) == (True, 1)
    assert out["ids"][0] == svc.content_key(ts)
    got = one("SELECT * FROM ops_report WHERE id=?", (out["ids"][0],))
    # 红线③: 无正文落 "none" 而不是空串; created_at 非空
    assert (got["report_markdown"], got["send_status"]) == ("none", "pending")
    assert (got["risk_summary_json"], got["created_at"] != "") == ("{}", True)
    again = svc.record_report("# 日报", report_time=ts, send_status="forwarded",
                              risk_summary={"high": 1})
    assert again["ids"][0] == out["ids"][0]
    assert count("SELECT id FROM ops_report") == 1
    got = one("SELECT report_markdown,send_status,risk_summary_json FROM ops_report")
    assert got["report_markdown"] == "# 日报"
    assert got["send_status"] == "forwarded"
    assert json.loads(got["risk_summary_json"]) == {"high": 1}


def test_record_report_swallows_unknown_send_status(home):
    """非法状态压回 pending 而不是报错: 报告已经生成, 不能因状态串写坏就丢掉"""
    out = svc.record_report("x", report_time="t1", send_status="bogus")
    assert out["ok"] is True
    assert one("SELECT send_status FROM ops_report WHERE id=?",
               (out["ids"][0],))["send_status"] == "pending"


def test_mark_report_sent_validates_status_before_id(home):
    """★ 校验顺序: status 白名单**先于** report_id 非空 —— 与 update_notify_status
    恰好相反(那边 id 先)。两处顺序不一致本身无害, 但调用方按 error 码分支,
    必须钉死, 否则将来有人"统一风格"就会静默改坏错误码契约。
    """
    out = svc.mark_report_sent("", "bogus")
    assert out["ok"] is False
    assert out["error"] == "status_invalid: pending/forwarded/degraded/failed"
    assert svc.mark_report_sent("", "forwarded")["error"] == "report_id_required"
    # 入口拒绝不算降级也不算错误 ⇒ 不留台账
    assert count("SELECT id FROM store_ledger") == 0


def test_mark_report_sent_reports_real_rowcount_and_keeps_pg_flag(home):
    svc.record_report("x", report_time="t1")
    rid = svc.content_key("t1")
    raw_exec("UPDATE ops_report SET pg_synced=1 WHERE id=?", (rid,))
    out = svc.mark_report_sent(rid, "forwarded")
    assert (out["ok"], out["rows"]) == (True, 1)
    assert "matched" not in out          # 报告侧不判 matched, 与 audit/notify 不同
    row = one("SELECT send_status,pg_synced FROM ops_report WHERE id=?", (rid,))
    # UPDATE 不含 pg_synced ⇒ 已镜像标记不被"改发送状态"抹掉(与裁决侧相反)
    assert (row["send_status"], row["pg_synced"]) == ("forwarded", 1)
    ghost = svc.mark_report_sent("no-such-id", "failed")
    # 红线①: 命中 0 行必须回 rows=0, 不得回落成 len(params)=1
    assert (ghost["ok"], ghost["rows"]) == (True, 0)


# =================================================== 写入层: 审计(档位准入唯一取数源)
def test_record_audit_requires_runbook_and_action_key(home):
    for rb, ak in (("", "k"), ("r", ""), ("  ", "  "), (None, "k"), ("r", None)):
        out = svc.record_audit(rb, ak)
        assert out["ok"] is False, (rb, ak)
        assert out["error"] == "runbook_id_and_action_key_required"
        assert (out["rows"], out["ids"]) == (0, [])
    assert count("SELECT audit_id FROM ops_audit") == 0
    led = ledger_where(event=svc.EVENT_AUDIT, verdict="incorrect")
    assert len(led) == 5
    assert {r["detail"] for r in led} == {"runbook_id_or_action_key_empty"}


def test_record_audit_initial_state_is_pending_and_unexecuted(home):
    """建议与裁决分两次写: Agent 侧的 record_audit 碰不到 human_decision 列"""
    out = svc.record_audit("rb1", "vacuum_full", action_name="全量 VACUUM",
                           confidence=91.5, risk_level="high", autonomy_upper="L1",
                           suggestion_text="  建议夜间执行  ")
    row = one("SELECT * FROM ops_audit WHERE audit_id=?", (out["ids"][0],))
    assert row["audit_id"] == svc.content_key("rb1")
    assert row["runbook_id"] == "rb1"
    assert (row["human_decision"], row["execute_result"], row["audit_time"]) == ("pending", "", "")
    assert (row["is_false_alert"], row["suggestion_text"]) == (0, "建议夜间执行")
    assert (row["confidence"], row["risk_level"], row["autonomy_upper"]) == (91.5, "high", "L1")
    assert (row["pg_synced"], row["pg_error"]) == (0, "")


def test_record_audit_defaults_and_unparsable_confidence(home):
    out = svc.record_audit("rb2", "k", confidence="abc")
    row = one("SELECT * FROM ops_audit WHERE audit_id=?", (out["ids"][0],))
    assert row["confidence"] == 0.0
    assert (row["risk_level"], row["autonomy_upper"]) == ("low", "L0")
    assert (row["suggestion_text"], row["action_name"]) == ("none", "")
    # 与 record_metric 刻意不同: 置信分脏值**不写 unknown 台账** —— 0.0 会自然
    # 落进 review 的"低置信"档, 不参与高置信准确率分子分母, 留痕价值低。
    assert ledger_where(event=svc.EVENT_AUDIT, verdict="unknown") == []


def test_record_audit_rerun_refreshes_suggestion_but_not_decision(home):
    """★ 本模块最关键的一条: Agent 重报**不得**覆盖人工裁决。

    _AUDIT_SQL 的 DO UPDATE 列表刻意不含 human_decision/execute_result/audit_time。
    若含, 一次 Planner 重跑就能把"已驳回"洗回"待审批" —— 蓝本 L783「Agent 不能
    自己给自己提权」会在存储层被绕过, 而且量化准入的样本被同一份建议反复刷。
    """
    svc.record_audit("rb3", "reindex", confidence=70.0)
    aid = svc.content_key("rb3")
    assert svc.decide_audit(aid, "rejected", execute_result="人工驳回")["matched"] is True
    before = one("SELECT audit_time FROM ops_audit WHERE audit_id=?", (aid,))["audit_time"]
    again = svc.record_audit("rb3", "reindex", action_name="改名", confidence=95.0,
                             risk_level="low", autonomy_upper="L2", suggestion_text="新建议")
    assert again["ids"][0] == aid
    assert count("SELECT audit_id FROM ops_audit") == 1
    row = one("SELECT * FROM ops_audit WHERE audit_id=?", (aid,))
    assert (row["action_name"], row["confidence"], row["autonomy_upper"]) == ("改名", 95.0, "L2")
    assert row["suggestion_text"] == "新建议"
    # 裁决侧纹丝不动
    assert (row["human_decision"], row["execute_result"]) == ("rejected", "人工驳回")
    assert row["audit_time"] == before
    assert row["is_false_alert"] == 0


def test_decide_audit_validates_identifier_before_decision(home):
    assert svc.decide_audit("", "approved")["error"] == "identifier_required"
    bad = svc.decide_audit("x", "maybe")
    assert bad["ok"] is False
    assert bad["error"] == "decision_invalid: pending/approved/rejected/false_alert"
    assert count("SELECT audit_id FROM ops_audit") == 0
    assert count("SELECT id FROM store_ledger") == 0


def test_decide_audit_matches_by_runbook_id_or_audit_id(home):
    svc.record_audit("rb4", "k")
    aid = svc.content_key("rb4")
    assert svc.decide_audit("rb4", "approved")["matched"] is True
    assert one("SELECT human_decision FROM ops_audit")["human_decision"] == "approved"
    # 两条路命中同一行 ⇒ 不得产生第二条审计
    assert svc.decide_audit(aid, "rejected")["matched"] is True
    assert one("SELECT human_decision FROM ops_audit")["human_decision"] == "rejected"
    assert count("SELECT audit_id FROM ops_audit") == 1


def test_decide_audit_ghost_identifier_reports_matched_false(home):
    """红线②最坏形态的正面防守: 裁决落到 0 行不得被读成成功"""
    out = svc.decide_audit("no-such-runbook", "approved")
    assert (out["ok"], out["rows"], out["matched"]) == (True, 0, False)
    led = ledger_where(event=svc.EVENT_AUDIT, verdict="unknown", scope="decide_no_match")
    assert len(led) == 1
    assert (led[0]["ref_id"], led[0]["detail"]) == ("no-such-runbook", "decision=approved")


def test_decide_audit_false_alert_flag_converges_from_either_path(home):
    for rb in ("rb5", "rb6", "rb7"):
        svc.record_audit(rb, "k")
    svc.decide_audit("rb5", "false_alert")
    svc.decide_audit("rb6", "rejected", is_false_alert=True)
    svc.decide_audit("rb7", "rejected")

    def flag(rb: str) -> dict:
        return one("SELECT is_false_alert,human_decision FROM ops_audit"
                   " WHERE runbook_id=?", (rb,))

    # 误报有两条入口(显式 flag / decision=false_alert), 二者必须收敛到 flag=1
    assert flag("rb5") == {"is_false_alert": 1, "human_decision": "false_alert"}
    assert flag("rb6") == {"is_false_alert": 1, "human_decision": "rejected"}
    # 反向: 普通驳回不得被算成误报, 否则 review 的误报率分母被灌水
    assert flag("rb7") == {"is_false_alert": 0, "human_decision": "rejected"}


def test_decide_audit_resets_pg_synced_and_stamps_audit_time(home):
    svc.record_audit("rb8", "k")
    raw_exec("UPDATE ops_audit SET pg_synced=1 WHERE runbook_id=?", ("rb8",))
    assert svc.decide_audit("rb8", "approved", execute_result="ok 1.2s")["matched"] is True
    row = one("SELECT execute_result,pg_synced,pg_error,audit_time FROM ops_audit"
              " WHERE runbook_id=?", ("rb8",))
    assert row["execute_result"] == "ok 1.2s"
    # 与 mark_report_sent 相反: 裁决改了实质内容 ⇒ 必须重新镜像, pg_synced 归 0
    assert (row["pg_synced"], row["pg_error"]) == (0, "")
    assert len(row["audit_time"]) == 25      # utcnow() 秒精度定长串


# =============================================================== 写入层: 通知台账
def test_record_notify_requires_type_and_defaults_admin_channel(home):
    for nt in ("", "   ", None):
        out = svc.record_notify(nt, "t", "c")
        assert out["ok"] is False, nt
        assert out["error"] == "notify_type_required"
        assert (out["rows"], out["ids"]) == (0, [])
    led = ledger_where(event=svc.EVENT_NOTIFY, verdict="incorrect")
    assert len(led) == 3
    assert {r["detail"] for r in led} == {"notify_type_empty"}
    assert count("SELECT notify_id FROM notify_log") == 0

    ts = "2026-11-05T01:00:00+00:00"
    out = svc.record_notify("alert", "", "", channel="", target="  ", created_at=ts)
    row = one("SELECT * FROM notify_log WHERE notify_id=?", (out["ids"][0],))
    assert row["notify_id"] == svc.content_key(ts, "alert", "admin", "admin", "")
    # 红线③: 标题/正文空 ⇒ "none"; channel/target 空或纯空白 ⇒ "admin"
    assert (row["channel"], row["target"]) == ("admin", "admin")
    assert (row["title"], row["content"]) == ("none", "none")
    assert (row["status"], row["degraded_reason"], row["forwarded_at"]) == ("pending", "", "")
    assert (row["pg_synced"], row["pg_error"]) == (0, "")


def test_notify_id_includes_runbook_so_same_type_can_repeat(home):
    ts = "2026-11-05T02:00:00+00:00"
    a = svc.record_notify("alert", "t", "c", created_at=ts, runbook_id="rb1")
    b = svc.record_notify("alert", "t", "c", created_at=ts, runbook_id="rb2")
    assert a["ids"][0] != b["ids"][0]
    assert count("SELECT notify_id FROM notify_log") == 2
    c = svc.record_notify("alert", "t2", "c2", created_at=ts, runbook_id="rb1")
    assert c["ids"][0] == a["ids"][0]
    assert count("SELECT notify_id FROM notify_log") == 2
    assert one("SELECT title,content FROM notify_log WHERE notify_id=?",
               (a["ids"][0],))["title"] == "t2"


def test_record_notify_rerun_does_not_revert_forwarded_status(home):
    """★ status 不在 DO UPDATE 列表: 已转发的通知被 Agent 重报时不得退回 pending。

    退回 pending 会让观测面的"未转发队列"重复出现同一条告警 ⇒ 管理员二次转发
    ⇒ 告警重复轰炸; 更糟的是"到底通没通知到人"这个审计结论被悄悄改写,
    而用户裁定④要求 notify_log 是不可丢的审计真值。
    """
    ts = "2026-11-05T03:00:00+00:00"
    nid = svc.record_notify("alert", "t", "c", created_at=ts)["ids"][0]
    assert svc.update_notify_status(nid, "forwarded")["matched"] is True
    svc.record_notify("alert", "t", "c-new", created_at=ts)
    row = one("SELECT status,content,forwarded_at FROM notify_log WHERE notify_id=?", (nid,))
    assert (row["status"], row["content"]) == ("forwarded", "c-new")
    assert row["forwarded_at"] != ""


def test_update_notify_status_validates_id_before_status(home):
    """与 mark_report_sent 的顺序**相反**: 这里 id 先, status 后"""
    assert svc.update_notify_status("", "bogus")["error"] == "notify_id_required"
    assert svc.update_notify_status("", "forwarded")["error"] == "notify_id_required"
    out = svc.update_notify_status("x", "bogus")
    assert out["error"] == "status_invalid: pending/forwarded/degraded/failed"
    assert count("SELECT notify_id FROM notify_log") == 0
    assert count("SELECT id FROM store_ledger") == 0


def test_update_notify_status_fills_reason_and_truncates(home):
    ts = "2026-11-05T04:00:00+00:00"
    nid = svc.record_notify("alert", "t", "c", created_at=ts)["ids"][0]
    # 红线②: 降级必须有原因, 调用方没给就自动补可见占位, 不留空串
    assert svc.update_notify_status(nid, "degraded")["matched"] is True
    assert one("SELECT degraded_reason FROM notify_log WHERE notify_id=?",
               (nid,))["degraded_reason"] == "degraded_without_reason"
    assert svc.update_notify_status(nid, "failed", degraded_reason="x" * 400)["matched"] is True
    row = one("SELECT status,degraded_reason,forwarded_at FROM notify_log"
              " WHERE notify_id=?", (nid,))
    assert row["status"] == "failed"
    assert len(row["degraded_reason"]) == 300      # 截断, 与 ledger detail 同口径
    assert row["forwarded_at"] != ""


def test_update_notify_status_pending_clears_forwarded_at(home):
    ts = "2026-11-05T05:00:00+00:00"
    nid = svc.record_notify("alert", "t", "c", created_at=ts)["ids"][0]
    svc.update_notify_status(nid, "forwarded")
    assert svc.update_notify_status(nid, "pending")["matched"] is True
    row = one("SELECT status,forwarded_at FROM notify_log WHERE notify_id=?", (nid,))
    # 回 pending ⇒ forwarded_at 必须清空, 否则"未转发队列"与时间戳自相矛盾
    assert (row["status"], row["forwarded_at"]) == ("pending", "")


def test_update_notify_status_ghost_reports_matched_false_and_leaves_trail(home):
    out = svc.update_notify_status("ghost", "forwarded")
    assert (out["ok"], out["rows"], out["matched"]) == (True, 0, False)
    led = ledger_where(event=svc.EVENT_NOTIFY, verdict="unknown", scope="notify_no_match")
    assert len(led) == 1
    assert (led[0]["ref_id"], led[0]["detail"]) == ("ghost", "status=forwarded")


def test_update_notify_status_resets_pg_synced(home):
    ts = "2026-11-05T06:00:00+00:00"
    nid = svc.record_notify("alert", "t", "c", created_at=ts)["ids"][0]
    raw_exec("UPDATE notify_log SET pg_synced=1 WHERE notify_id=?", (nid,))
    svc.update_notify_status(nid, "forwarded")
    row = one("SELECT pg_synced,pg_error FROM notify_log WHERE notify_id=?", (nid,))
    assert (row["pg_synced"], row["pg_error"]) == (0, "")


# ===================================================== Batch E: PG 可选写路径(四态)
#
# 四态是契约不是实现细节: disabled(常态,不刷红) / unavailable(缺驱动) / ok / error
# (唯一算故障的一态)。ok 与 error 两态在真 PG 上跑不了(本机零驱动、PG 可整体不可用),
# 只能用 sys.modules 注入假驱动钉死 —— 而恰恰是这两态最容易写错:
# 「配了 DSN 却写不进去」必须留痕、必须回滚、必须绝不向上抛。
# 假 DSN 不带任何凭据(安全硬规则②: 测试夹具里也不得出现口令)。
_FAKE_DSN = "postgresql://127.0.0.1:5432/opsdb"


def _fake_pg(monkeypatch, *, name="psycopg", fail_exec=False, fail_connect=False,
             msg="boom", dsn=_FAKE_DSN):
    """注入一个记录型假驱动并把 DSN 配好, 返回调用录像 dict"""
    rec: dict = {"sql": [], "params": [], "dsn": [], "commit": 0,
                 "rollback": 0, "close": 0}

    class _Cur:
        def __enter__(self_inner):
            return self_inner

        def __exit__(self_inner, *exc):
            return False

        def executemany(self_inner, sql, params):
            rec["sql"].append(sql)
            rec["params"].extend(params)
            if fail_exec:
                raise RuntimeError(msg)

    class _Conn:
        def cursor(self_inner):
            return _Cur()

        def commit(self_inner):
            rec["commit"] += 1

        def rollback(self_inner):
            rec["rollback"] += 1

        def close(self_inner):
            rec["close"] += 1

    def _connect(value):
        rec["dsn"].append(value)
        if fail_connect:
            raise RuntimeError(msg)
        return _Conn()

    mod = types.SimpleNamespace(connect=_connect)
    monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setenv(svc._ENV_PG_DSN, dsn)
    monkeypatch.delenv(svc._ENV_PG_ENABLED, raising=False)
    return rec


def _halt_drivers(monkeypatch):
    """把两个驱动都置成 sys.modules[name]=None ⇒ import 必 ImportError(确定性)。

    不用 delitem: 那样在装了驱动的环境里会重新 import 成功, 测试就变成环境相关的了。
    """
    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.setitem(sys.modules, "psycopg2", None)


def test_pg_capability_disabled_is_the_default_state(home):
    cap = svc.pg_capability()
    assert cap["state"] == svc.PG_DISABLED
    assert (cap["dsn_configured"], cap["enabled"], cap["driver_available"]) == (
        False, False, False)
    assert "PGOPS_PG_DSN" in cap["reason"]
    # tables 只登记 6 张可镜像表, 且一律带 ops. schema 前缀(蓝本 L180 的 schema)
    assert set(cap["tables"]) == set(svc.PG_TABLES)
    assert all(v.startswith("ops.") for v in cap["tables"].values())
    assert cap["writes_embeddings"] is False


def test_pg_capability_enabled_flag_beats_dsn_presence(home, monkeypatch):
    """显式关闭优先于 DSN 是否存在: 排障时要能不改 env 文件就停掉 PG 写入"""
    monkeypatch.setenv(svc._ENV_PG_DSN, _FAKE_DSN)
    for off in ("off", "false", "0", "no"):
        monkeypatch.setenv(svc._ENV_PG_ENABLED, off)
        assert svc.pg_capability()["state"] == svc.PG_DISABLED
        assert svc._pg_dsn() == ""
    monkeypatch.setenv(svc._ENV_PG_ENABLED, "on")
    assert svc._pg_dsn() == _FAKE_DSN


def test_pg_dsn_only_from_env_and_is_stripped(home, monkeypatch):
    """DSN 只从 env 取(硬规则②), 且 strip —— env 文件里的尾随空格是常见事故源"""
    assert svc._pg_dsn() == ""
    monkeypatch.setenv(svc._ENV_PG_DSN, f"  {_FAKE_DSN}  ")
    assert svc._pg_dsn() == _FAKE_DSN
    monkeypatch.setenv(svc._ENV_PG_DSN, "   ")
    assert svc._pg_dsn() == ""


def test_pg_capability_unavailable_when_both_drivers_halted(home, monkeypatch):
    monkeypatch.setenv(svc._ENV_PG_DSN, _FAKE_DSN)
    _halt_drivers(monkeypatch)
    cap = svc.pg_capability()
    assert (cap["state"], cap["driver"], cap["driver_available"]) == (
        svc.PG_UNAVAILABLE, "", False)
    # enabled=True 而 driver_available=False: "想写"与"能写"必须分开上报,
    # 否则观测面会把"缺驱动"显示成"未启用", 排障方向直接跑偏
    assert cap["enabled"] is True
    assert "psycopg" in cap["reason"]


def test_pg_driver_probe_prefers_psycopg_v3(monkeypatch):
    """v3 优先: v3 的 jsonb 直接吃 dict, v2 必须 extras.Json() 包(见 _pg_params)"""
    _halt_drivers(monkeypatch)
    assert svc._pg_driver() == (None, "")
    v2 = types.SimpleNamespace(tag="v2")
    monkeypatch.setitem(sys.modules, "psycopg2", v2)
    assert svc._pg_driver() == (v2, "psycopg2")
    v3 = types.SimpleNamespace(tag="v3")
    monkeypatch.setitem(sys.modules, "psycopg", v3)
    assert svc._pg_driver() == (v3, "psycopg")


def test_write_pg_disabled_skips_and_ledgers_without_touching_rows(home):
    rid = svc.record_metric("cpu", 1.0, collect_time="2026-11-05T01:00:00+00:00")["ids"][0]
    out = svc.write_pg("ops_metrics", [{"id": rid}])
    assert out == {"ok": False, "state": svc.PG_DISABLED,
                   "reason": svc.pg_capability()["reason"], "rows": 0}
    # 红线②: 跳过也是事件, 但 verdict=unknown(环境不满足, 不是"判错")
    led = ledger_where(event=svc.EVENT_PG_SKIP, verdict="unknown", scope="ops_metrics")
    assert len(led) == 1
    assert led[0]["detail"].startswith("disabled:")
    row = one("SELECT pg_synced,pg_error FROM ops_metrics WHERE id=?", (rid,))
    assert (row["pg_synced"], row["pg_error"]) == (0, "")


def test_write_pg_guard_order_is_capability_before_table_name(home):
    """契约④前半: 表名没登记 + PG 关着 ⇒ 报的是 disabled 而不是 table_not_mapped。

    顺序反了会让观测面在"PG 根本没启用"时刷出一片 table_not_mapped 红字,
    把真问题(未配 DSN)淹掉。
    """
    out = svc.write_pg("ghost_table", [{"id": "x"}])
    assert (out["ok"], out["state"], out["rows"]) == (False, svc.PG_DISABLED, 0)
    led = ledger_where(event=svc.EVENT_PG_SKIP, scope="ghost_table")
    assert len(led) == 1
    assert led[0]["detail"].startswith("disabled:")
    assert "table_not_mapped" not in led[0]["detail"]


def test_sync_table_guard_order_is_table_name_before_capability(home):
    """契约④后半: sync_table 反过来先判表名, 且它的跳过分支**不写台账**。

    不写台账是对的: sync_table 是观测面/定时任务反复调的入口, 每次都记一条
    会把 store_ledger 灌满噪音; 真正的镜像动作在 write_pg 里, 台账也在那里记。
    """
    out = svc.sync_table("ghost_table")
    assert out == {"ok": False, "state": svc.PG_DISABLED,
                   "reason": "table_not_mapped", "rows": 0}
    assert ledger_where(event=svc.EVENT_PG_SKIP) == []
    # 已登记表 + PG 关着 ⇒ 同样不落台账(write_pg 才会落)
    off = svc.sync_table("ops_metrics")
    assert (off["ok"], off["state"], off["rows"]) == (False, svc.PG_DISABLED, 0)
    assert ledger_where(event=svc.EVENT_PG_SKIP) == []


def test_pg_tables_mapping_is_structurally_consistent_with_sqlite(home):
    """映射表 typo 只能在运行到那一行时才炸, 故用 PRAGMA 反查一次性钉死。"""
    assert set(svc.PG_TABLES) == set(svc.PK_COL)
    # 可镜像表 = 读取白名单 - {ops_config, store_ledger}: 后两者是本地治理面
    assert set(svc.READ_TABLES) - set(svc.PG_TABLES) == {"ops_config", "store_ledger"}
    mapped: set[str] = set()
    conn = svc.connect()
    try:
        for table, spec in svc.PG_TABLES.items():
            # 表名只来自本模块常量 PG_TABLES, 不含外部输入(硬规则5 不构成拼接面)
            info = svc._rows(conn.execute(f"PRAGMA table_info({table})"))
            cols = {r["name"]: r for r in info}
            assert spec["pg"] == f"ops.{table}"
            for pg_col, key, kind in spec["cols"]:
                assert key in cols, f"{table}.{key} 在 sqlite 侧不存在"
                assert isinstance(pg_col, str) and pg_col
                assert kind in ("", "json")
                mapped.add(key)
            pk = svc.PK_COL[table]
            assert cols[pk]["pk"] == 1
            assert pk in mapped
    finally:
        conn.close()
    # embed_json 不进 PG: 1024 维数组塞 jsonb 无检索价值, 只会让镜像行膨胀
    assert "embed_json" not in mapped
    assert svc.pg_capability()["writes_embeddings"] is False


def rows_of(table: str) -> list[dict]:
    """整表读回(表名只来自本模块常量, 测试内部用)"""
    conn = svc.connect()
    try:
        return svc._rows(conn.execute(f"SELECT * FROM {table} ORDER BY 1"))
    finally:
        conn.close()


_METRIC_PG_SQL = ("INSERT INTO ops.ops_metrics(id,collect_time,metric_name,"
                  "metric_value,tags,source) VALUES(%s,%s,%s,%s,%s,%s) "
                  "ON CONFLICT DO NOTHING")


def test_write_pg_ok_mirrors_batch_in_one_transaction_and_marks_synced(home, monkeypatch):
    rec = _fake_pg(monkeypatch)
    svc.record_metric("cpu", 0.5, collect_time="2026-11-05T01:00:00+00:00",
                      tags={"host": "a"}, source="sensor")
    svc.record_metric("mem", 0.7, collect_time="2026-11-05T01:00:00+00:00",
                      tags={"host": "b"}, source="sensor")
    out = svc.write_pg("ops_metrics", rows_of("ops_metrics"))
    assert out == {"ok": True, "state": svc.PG_OK, "reason": "", "rows": 2}
    # PG 侧方言必须是 %s(sqlite 侧才是 ?) —— 混用是最常见的移植错
    assert rec["sql"] == [_METRIC_PG_SQL]
    assert rec["dsn"] == [_FAKE_DSN]
    assert (rec["commit"], rec["rollback"], rec["close"]) == (1, 0, 1)
    # executemany 一批 = 2 行 × 6 列(id + 5 个映射列), 不是 12 个散装参数
    assert len(rec["params"]) == 2
    assert all(len(p) == 6 for p in rec["params"])
    # jsonb 列在 v3 下直接吃 dict(字符串写进 jsonb 会报 invalid input syntax)
    assert all(isinstance(p[4], dict) for p in rec["params"])
    assert sorted(p[4]["host"] for p in rec["params"]) == ["a", "b"]
    assert all(r["pg_synced"] == 1 and r["pg_error"] == "" for r in rows_of("ops_metrics"))
    led = ledger_where(event=svc.EVENT_PG_WRITE, verdict="correct", scope="ops_metrics")
    assert len(led) == 1
    assert led[0]["detail"] == "rows=2 driver=psycopg table=ops.ops_metrics"


def test_write_pg_empty_rows_short_circuits_before_connecting(home, monkeypatch):
    rec = _fake_pg(monkeypatch)
    out = svc.write_pg("ops_metrics", [])
    assert out == {"ok": True, "state": svc.PG_OK, "reason": "", "rows": 0}
    assert rec["dsn"] == []                              # 空批不该开连接
    assert ledger_where(event=svc.EVENT_PG_WRITE) == []


def test_write_pg_unmapped_table_is_rejected_after_capability_check(home, monkeypatch):
    rec = _fake_pg(monkeypatch)
    out = svc.write_pg("ghost_table", [{"id": "x"}])
    assert out == {"ok": False, "state": svc.PG_DISABLED,
                   "reason": "table_not_mapped", "rows": 0}
    assert rec["dsn"] == []
    led = ledger_where(event=svc.EVENT_PG_SKIP, verdict="incorrect", scope="ghost_table")
    assert len(led) == 1 and led[0]["detail"] == "table_not_mapped"


def test_write_pg_error_rolls_back_marks_whole_batch_and_never_raises(home, monkeypatch):
    """整批一个事务: 失败时**所有** id 的 pg_synced 保持 0 且都带上原因。

    半批成功会让"标记"与"PG 里的实际内容"对不上, 而对不上比没写更难排查。
    """
    rec = _fake_pg(monkeypatch, fail_exec=True, msg="connection refused dbname=opsdb")
    for i in range(3):
        svc.record_metric(f"m{i}", float(i), collect_time="2026-11-05T01:00:00+00:00")
    out = svc.write_pg("ops_metrics", rows_of("ops_metrics"))
    assert (out["ok"], out["state"], out["rows"]) == (False, svc.PG_ERROR, 0)
    assert out["reason"].startswith("RuntimeError: connection refused")
    # 硬规则⑩: 对外只给类名+截断文本, 代码自己绝不把 DSN 拼进 reason
    assert svc._pg_dsn() not in out["reason"]
    assert (rec["commit"], rec["rollback"], rec["close"]) == (0, 1, 1)
    rows = rows_of("ops_metrics")
    assert len(rows) == 3
    assert all(r["pg_synced"] == 0 and r["pg_error"] == out["reason"] for r in rows)
    led = ledger_where(event=svc.EVENT_PG_WRITE, verdict="incorrect", scope="ops_metrics")
    assert len(led) == 1 and led[0]["detail"] == out["reason"]


def test_write_pg_connect_failure_skips_rollback_but_still_marks_and_ledgers(
        home, monkeypatch):
    """connect 就炸 ⇒ conn 还是 None, 不得对 None 调 rollback(会 AttributeError
    把"降级"升级成"崩溃", 而这条路径正是 PG 整体不可用时每次都走的路径)"""
    rec = _fake_pg(monkeypatch, fail_connect=True, msg="pg is down")
    svc.record_metric("cpu", 1.0, collect_time="2026-11-05T01:00:00+00:00")
    out = svc.write_pg("ops_metrics", rows_of("ops_metrics"))
    assert (out["ok"], out["state"]) == (False, svc.PG_ERROR)
    assert out["reason"] == "RuntimeError: pg is down"
    assert (rec["rollback"], rec["close"], rec["commit"]) == (0, 0, 0)
    assert one("SELECT pg_error FROM ops_metrics")["pg_error"] == out["reason"]
    assert len(ledger_where(event=svc.EVENT_PG_WRITE, verdict="incorrect")) == 1


def test_write_pg_error_detail_is_truncated_to_300(home, monkeypatch):
    _fake_pg(monkeypatch, fail_exec=True, msg="x" * 500)
    svc.record_metric("cpu", 1.0, collect_time="2026-11-05T01:00:00+00:00")
    out = svc.write_pg("ops_metrics", rows_of("ops_metrics"))
    assert len(out["reason"]) == 300
    row = one("SELECT pg_synced,pg_error FROM ops_metrics")
    assert (row["pg_synced"], len(row["pg_error"])) == (0, 300)


def test_pg_params_wraps_json_only_for_psycopg2():
    """驱动差异集中在这一处: v3 吃 dict, v2 必须 extras.Json() 包一层"""
    class _Json:
        def __init__(self, obj):
            self.obj = obj

    cols = (("tags", "tags_json", "json"), ("id", "id", ""))
    row = {"tags_json": '{"a": 1}', "id": "x"}
    v2 = types.SimpleNamespace(extras=types.SimpleNamespace(Json=_Json))
    packed = svc._pg_params(v2, "psycopg2", cols, row)
    assert isinstance(packed[0], _Json) and packed[0].obj == {"a": 1}
    assert packed[1] == "x"
    v3 = types.SimpleNamespace(extras=None)
    assert svc._pg_params(v3, "psycopg", cols, row) == ({"a": 1}, "x")


def test_pg_params_json_column_tolerates_dict_none_and_bad_json():
    cols = (("tags", "tags_json", "json"),)
    v3 = types.SimpleNamespace(extras=None)
    assert svc._pg_params(v3, "psycopg", cols, {"tags_json": {"k": 1}}) == ({"k": 1},)
    assert svc._pg_params(v3, "psycopg", cols, {"tags_json": None}) == (None,)
    assert svc._pg_params(v3, "psycopg", cols, {"tags_json": ""}) == (None,)
    # 脏 JSON 落 None 而不是抛: 一行坏数据不该毁掉整批镜像
    assert svc._pg_params(v3, "psycopg", cols, {"tags_json": "{bad"}) == (None,)
    assert svc._pg_params(v3, "psycopg", cols, {}) == (None,)


def test_sync_table_nothing_pending_does_not_open_a_connection(home, monkeypatch):
    rec = _fake_pg(monkeypatch)
    out = svc.sync_table("ops_metrics")
    assert out == {"ok": True, "state": svc.PG_OK, "reason": "nothing_pending", "rows": 0}
    assert rec["dsn"] == []
    assert ledger_where(event=svc.EVENT_PG_WRITE) == []


def test_sync_table_pushes_only_unsynced_rows_and_converges(home, monkeypatch):
    rec = _fake_pg(monkeypatch)
    for i in range(3):
        svc.record_metric(f"m{i}", float(i), collect_time="2026-11-05T01:00:00+00:00")
    keep = rows_of("ops_metrics")[0]["id"]
    raw_exec("UPDATE ops_metrics SET pg_synced=1 WHERE id=?", (keep,))
    out = svc.sync_table("ops_metrics")
    assert (out["ok"], out["rows"]) == (True, 2)         # 已成功的那行不重推
    assert len(rec["params"]) == 2
    assert keep not in [p[0] for p in rec["params"]]     # 已镜像的行不进批
    assert all(r["pg_synced"] == 1 for r in rows_of("ops_metrics"))
    # 再调一次 ⇒ 收敛到 nothing_pending, 不产生第二批写入(幂等)
    assert svc.sync_table("ops_metrics")["reason"] == "nothing_pending"
    assert rec["sql"] == [_METRIC_PG_SQL]


def test_sync_table_limit_falsy_falls_back_to_default_and_negative_clamps_to_1(
        home, monkeypatch):
    """`n = max(1, min(int(limit or 200), 2000))` 的两段语义必须分开钉死。

    0 与 None 是**假值** ⇒ 走 `or 200` 的默认分支(不是被 clamp 成 1)。
    把 0 读成"只推一行"是直觉错: 调用方传 limit=0 的意图是"用默认", 不是"别推"。
    """
    _fake_pg(monkeypatch)
    for i in range(3):
        svc.record_metric(f"m{i}", float(i), collect_time="2026-11-05T01:00:00+00:00")

    def reset() -> None:
        raw_exec("UPDATE ops_metrics SET pg_synced=0")

    assert svc.sync_table("ops_metrics", limit=0)["rows"] == 3     # 假值 ⇒ 默认 200
    reset()
    assert svc.sync_table("ops_metrics", limit=None)["rows"] == 3
    reset()
    assert svc.sync_table("ops_metrics", limit=-5)["rows"] == 1    # 负数 ⇒ 下界 1
    assert svc.sync_table("ops_metrics", limit=2)["rows"] == 2     # 剩下 2 行, 正值原样
    assert svc.sync_table("ops_metrics")["reason"] == "nothing_pending"


def test_sync_table_sqlite_error_ledgers_and_reports_error_state(bare, monkeypatch):
    """表都没建 + PG 可用 ⇒ sqlite 侧读失败, 必须落台账且报 error(不是静默 0 行)"""
    _fake_pg(monkeypatch)
    out = svc.sync_table("ops_metrics")
    assert (out["ok"], out["state"], out["rows"]) == (False, svc.PG_ERROR, 0)
    assert "OperationalError" in out["reason"]
    led = ledger_where(event=svc.EVENT_PG_SKIP, verdict="incorrect", scope="ops_metrics")
    assert len(led) == 1 and "OperationalError" in led[0]["detail"]


def test_mark_pg_no_op_on_empty_ids_and_swallows_unknown_table(home):
    svc.record_metric("cpu", 1.0, collect_time="2026-11-05T01:00:00+00:00")
    svc._mark_pg("ops_metrics", [], 1, "e")               # 空 ids 直接返回
    assert one("SELECT pg_synced FROM ops_metrics")["pg_synced"] == 0
    svc._mark_pg("ghost_table", ["a"], 1, "e")            # 表不存在只 warning
    assert ledger_where(event=svc.EVENT_PG_WRITE) == []   # 标记失败不是数据事件


def test_mark_pg_truncates_error_and_only_touches_given_ids(home):
    a = svc.record_metric("cpu", 1.0, collect_time="2026-11-05T01:00:00+00:00")["ids"][0]
    b = svc.record_metric("mem", 2.0, collect_time="2026-11-05T01:00:00+00:00")["ids"][0]
    svc._mark_pg("ops_metrics", [a], 0, "y" * 400)
    row_a = one("SELECT pg_synced,pg_error FROM ops_metrics WHERE id=?", (a,))
    row_b = one("SELECT pg_synced,pg_error FROM ops_metrics WHERE id=?", (b,))
    assert (row_a["pg_synced"], len(row_a["pg_error"])) == (0, 300)
    assert (row_b["pg_synced"], row_b["pg_error"]) == (0, "")


# ====================================================== Batch F: 审批台账写入与裁决
# 窗口起点一律用 _since() 相对生成, 不硬编码日期: 硬编码的"未来/过去"会随
# 机器时钟漂移, 让用例在某一天开始静默变成空集(空集也能通过一堆 == 0 的断言)。


def _in_window() -> str:
    return svc._since(days=1)


def _out_window() -> str:
    return svc._since(days=40)


def test_record_audit_defaults_are_non_null_and_key_is_sha256_of_runbook(home):
    """红线③: 关键列任何路径非空。无内容填 'none' 而不是 ''。"""
    out = svc.record_audit("rb-d", "reindex", risk_level="", autonomy_upper="",
                           suggestion_text="   \n ")
    assert out["ok"] is True and out["rows"] == 1
    aid = out["ids"][0]
    assert aid == svc.content_key("rb-d")        # 主键 = sha256(runbook_id), 幂等前提
    row = one("SELECT * FROM ops_audit WHERE audit_id=?", (aid,))
    assert (row["risk_level"], row["autonomy_upper"]) == ("low", "L0")
    assert row["suggestion_text"] == "none"
    assert row["human_decision"] == svc.DECISION_PENDING
    assert row["audit_time"] == ""               # 未裁决行没有裁决时刻(双时间窗的根)
    assert row["is_false_alert"] == 0
    assert row["execute_result"] == ""


def test_record_audit_bad_confidence_falls_back_to_zero(home):
    """置信分是档位准入的分子, 解析不出必须落 0(最低档), 不能落 None 让 AVG 少算一行"""
    out = svc.record_audit("rb-c", "x", confidence="abc")
    assert out["ok"] is True
    row = one("SELECT confidence FROM ops_audit WHERE audit_id=?", (out["ids"][0],))
    assert row["confidence"] == 0.0


def test_record_audit_empty_keys_refuse_and_ledger_incorrect(home):
    """红线②: 拒收必须留痕。静默 return 一个 ok=False 等于没发生。"""
    out = svc.record_audit("", "vacuum")
    assert out["ok"] is False and out["rows"] == 0 and out["ids"] == []
    assert out["error"] == "runbook_id_and_action_key_required"
    assert svc.record_audit("rb", "")["error"] == out["error"]
    led = ledger_where(event=svc.EVENT_AUDIT, verdict="incorrect", scope=svc.EVENT_AUDIT)
    assert len(led) == 2
    assert all(r["detail"] == "runbook_id_or_action_key_empty" for r in led)
    assert count("SELECT 1 FROM ops_audit") == 0


def test_record_audit_replay_never_washes_a_human_decision(home):
    """_AUDIT_SQL 的 DO UPDATE 不含 human_decision/audit_time ⇒ Agent 重跑不得洗掉裁决。

    这是量化准入的命门: 若重跑能把 rejected 洗回 pending, 一个刷得勤的 Agent
    就能把"被人工否掉的建议"重新变成"待审批样本", 档位评审的分子分母同时失真。
    """
    svc.record_audit("rb-k", "vacuum", confidence=60.0, suggestion_text="first")
    svc.decide_audit("rb-k", svc.DECISION_REJECTED)
    stamped = one("SELECT audit_time FROM ops_audit WHERE runbook_id='rb-k'")["audit_time"]
    out = svc.record_audit("rb-k", "vacuum", confidence=95.0,
                           action_name="新名字", suggestion_text="second")
    assert out["ok"] is True and out["rows"] == 1
    assert count("SELECT 1 FROM ops_audit") == 1          # runbook_id UNIQUE ⇒ 不新增行
    row = one("SELECT * FROM ops_audit WHERE runbook_id='rb-k'")
    assert row["human_decision"] == svc.DECISION_REJECTED
    assert row["audit_time"] == stamped                   # 裁决时刻原样保留
    assert (row["confidence"], row["action_name"]) == (95.0, "新名字")
    assert row["suggestion_text"] == "second"             # 算出来的字段照更新
    assert row["pg_synced"] == 0                          # 改动后必须重新镜像


def test_decide_audit_accepts_either_identifier_and_stamps_flag(home):
    svc.record_audit("rb-x", "kill_idle", confidence=70.0)
    aid = svc.content_key("rb-x")
    out = svc.decide_audit(aid, svc.DECISION_FALSE_ALERT, execute_result="skipped")
    assert (out["ok"], out["matched"], out["rows"]) == (True, True, 1)
    row = one("SELECT * FROM ops_audit WHERE runbook_id='rb-x'")
    assert row["human_decision"] == svc.DECISION_FALSE_ALERT
    assert row["is_false_alert"] == 1          # 决定与标志不得漂移(误报率的分子)
    assert row["audit_time"] != ""
    assert row["execute_result"] == "skipped"
    assert row["pg_synced"] == 0
    # 同一个 runbook 用另一种标识符再裁一次(幂等改写, 不新增行)
    assert svc.decide_audit("rb-x", svc.DECISION_APPROVED)["matched"] is True
    assert count("SELECT 1 FROM ops_audit") == 1
    assert one("SELECT is_false_alert FROM ops_audit")["is_false_alert"] == 0


def test_decide_audit_false_alert_kwarg_is_ored_with_decision(home):
    """`flag = 1 if (is_false_alert or dec == FALSE_ALERT) else 0` —— 显式旗标能单独置位"""
    svc.record_audit("rb-y", "reindex")
    svc.decide_audit("rb-y", svc.DECISION_APPROVED, is_false_alert=True)
    row = one("SELECT human_decision,is_false_alert FROM ops_audit WHERE runbook_id='rb-y'")
    assert (row["human_decision"], row["is_false_alert"]) == (svc.DECISION_APPROVED, 1)


def test_decide_audit_no_match_ledgers_unknown_not_correct(home):
    """docstring ①: rowcount 必须 `>= 0` 判断。审批一个不存在的 runbook
    若回落成 matched=True, 就是红线②的最坏形态 —— 人说"我批过了", 库里没这行。
    """
    out = svc.decide_audit("ghost", svc.DECISION_APPROVED)
    assert out["ok"] is True                   # SQL 没错, 只是没命中
    assert out["matched"] is False
    led = ledger_where(event=svc.EVENT_AUDIT, verdict="unknown", scope="decide_no_match")
    assert len(led) == 1
    assert led[0]["ref_id"] == "ghost"
    assert "approved" in led[0]["detail"]


def test_decide_audit_rejects_unknown_decision_and_empty_identifier(home):
    svc.record_audit("rb-z", "vacuum")
    bad = svc.decide_audit("rb-z", "maybe")
    # 白名单挡在最前 ⇒ 连 matched 键都不产生(那是"命中与否"的语义, 此处无从谈起)
    assert bad["ok"] is False and bad["rows"] == 0 and bad["ids"] == []
    assert "matched" not in bad
    assert bad["error"].startswith("decision_invalid:")
    assert set(bad["error"].split(": ")[1].split("/")) == set(svc.DECISIONS)
    assert svc.decide_audit("", svc.DECISION_APPROVED)["error"] == "identifier_required"
    # 白名单挡在写入之前 ⇒ 库里仍是 pending, 不是被写了个脏值再回滚
    assert one("SELECT human_decision FROM ops_audit")["human_decision"] == svc.DECISION_PENDING
    assert ledger_where(scope="decide_no_match") == []


# ====================================================== Batch F: audit_stats 双时间窗
def test_audit_stats_empty_window_returns_none_ratios_not_zero(home):
    """分母 0 ⇒ None。review 侧必须读成"样本不足, 不升级"。

    拿 0 会误判成"准确率为零"(结论歪打正着), 拿 100 会直接放行 L2 —— 后者是事故。
    """
    out = svc.audit_stats(window_days=30)
    assert out["ok"] is True and out["error"] == ""
    assert (out["total"], out["decided"], out["pending"]) == (0, 0, 0)
    assert out["high_conf_accuracy"] is None
    assert out["false_alert_rate"] is None
    assert out["approve_rate"] is None
    assert out["conf_avg"] is None
    assert out["by_action"] == []
    assert (out["action_key"], out["autonomy_upper"]) == ("none", "none")
    assert out["conf_high_min"] == 85.0
    assert out["window_days"] == 30


def test_audit_stats_decided_follows_audit_time_not_create_time(home):
    """docstring ②: 主聚合按 audit_time, total/by_action 按 create_time。

    未裁决行 audit_time='' ⇒ 恒不进 decided。若两段都用 create_time,
    pending 行会混进准确率分母, 于是"还没人看过"被算成"看过了"。
    """
    ts = _in_window()
    for i, rb in enumerate(("rb-a", "rb-b", "rb-c")):
        svc.record_audit(rb, "vacuum_full", confidence=90.0 + i, create_time=ts)
    svc.decide_audit("rb-a", svc.DECISION_APPROVED)
    svc.decide_audit("rb-b", svc.DECISION_FALSE_ALERT)

    out = svc.audit_stats(window_days=30, action_key="vacuum_full")
    assert out["ok"] is True
    assert (out["total"], out["decided"], out["pending"]) == (3, 2, 1)
    assert (out["approved"], out["rejected"], out["marked_false"]) == (1, 0, 1)
    assert (out["high_conf_total"], out["high_conf_correct"]) == (2, 1)
    assert out["high_conf_accuracy"] == 50.0      # 1/2, 分母是"已裁决的高置信"
    assert out["false_alert_rate"] == 50.0        # 1/2, 分母是 decided 不是 total
    assert out["approve_rate"] == 50.0
    # conf_avg 只覆盖已裁决的 90/91 ⇒ 90.5; 若误纳 pending 的 92 会变 91.0
    assert out["conf_avg"] == 90.5
    assert out["action_key"] == "vacuum_full"
    assert {r["action_key"] for r in out["by_action"]} == {"vacuum_full"}
    assert {"risk_level", "autonomy_upper", "n"} <= set(out["by_action"][0])
    assert out["by_action"][0]["n"] == 3          # by_action 走 create_time ⇒ 含 pending


def test_audit_stats_excludes_rows_outside_create_time_window(home):
    """双时间窗的**交叉**形态: 老建议 + 新裁决。

    rb-old 的 create_time 在 40 天前(出 30 天窗), 但 decide_audit 把 audit_time
    盖成"现在"⇒ 主聚合(按 audit_time)收它, total 子查询(按 create_time)不收它。
    于是 decided(2) > total(1), pending 被 max(0, ...) 夹成 0 而不是 -1。
    这正是"评审问的是最近这段人的裁决质量"的口径: 陈年建议只要刚被人裁过,
    就该计入准确率样本; 但它不算本窗口新产生的积压。
    """
    svc.record_audit("rb-old", "vacuum", create_time=_out_window())
    svc.decide_audit("rb-old", svc.DECISION_APPROVED)
    svc.record_audit("rb-new", "vacuum", create_time=_in_window())
    svc.decide_audit("rb-new", svc.DECISION_APPROVED)

    out = svc.audit_stats(window_days=30)
    assert (out["total"], out["decided"], out["pending"]) == (1, 2, 0)
    assert out["approve_rate"] == 100.0                 # 分母是 decided=2
    wide = svc.audit_stats(window_days=90)
    assert (wide["total"], wide["decided"]) == (2, 2)


def test_audit_stats_filters_by_action_and_autonomy_upper(home):
    svc.record_audit("rb-1", "vacuum", autonomy_upper="L1", create_time=_in_window())
    svc.record_audit("rb-2", "reindex", autonomy_upper="L2", create_time=_in_window())
    for rb in ("rb-1", "rb-2"):
        svc.decide_audit(rb, svc.DECISION_APPROVED)

    assert svc.audit_stats(action_key="vacuum")["decided"] == 1
    assert svc.audit_stats(action_key="nope")["decided"] == 0
    assert svc.audit_stats(autonomy_upper="L2")["decided"] == 1
    both = svc.audit_stats(action_key="vacuum", autonomy_upper="L2")
    # 已知不对称(生产码事实, 不是缺陷也不是本次要改的): total 子查询只追加
    # action_key 过滤, **不吃 autonomy_upper** ⇒ 档位不匹配的 rb-1 仍进 total。
    # 后果: 按档位切片时 pending 会虚高。review 侧只认 decided/high_conf_* 判档,
    # 不拿这个 pending 做准入, 故不构成误升; 但观测面读数的人必须知道这一点。
    assert (both["total"], both["decided"], both["pending"]) == (1, 0, 1)
    assert both["autonomy_upper"] == "L2"


def test_audit_stats_param_binding_order_keeps_confidence_numeric(home):
    """`params = [CONF_HIGH_MIN, CONF_HIGH_MIN, *tail]` —— SELECT 的 ? 先于 WHERE 的 ?。

    错位不会报错, 只会把 `confidence>=?` 变成与 ISO 时间串比较: sqlite 里数值恒
    小于文本 ⇒ high_conf_total 静默变 0 ⇒ 高置信准确率变 None ⇒ 档位永远升不上去。
    """
    ts = _in_window()
    svc.record_audit("rb-lo", "vacuum", confidence=84.9, create_time=ts)
    svc.record_audit("rb-hi", "vacuum", confidence=85.0, create_time=ts)
    for rb in ("rb-lo", "rb-hi"):
        svc.decide_audit(rb, svc.DECISION_APPROVED)

    out = svc.audit_stats(action_key="vacuum")
    assert (out["decided"], out["high_conf_total"]) == (2, 1)   # 只有 85.0 算高置信
    assert out["high_conf_correct"] == 1
    assert out["high_conf_accuracy"] == 100.0
    assert 84.9 <= out["conf_avg"] <= 85.0


# ====================================================== Batch F: 熔断计数
def test_recent_fail_count_only_counts_execute_incorrect(home):
    """Executor 写入契约: ledger(EVENT_EXECUTE, 'incorrect', scope=<action_key>)。

    只认这一类是刻意的: 落库降级(pg_skip)、配置写坏(config)都记 incorrect,
    若一并计入, 一次 PG 断连就会把执行熔断器打开 —— 那不是执行失败。
    """
    svc.ledger(svc.EVENT_EXECUTE, "incorrect", scope="vacuum_full", ref_id="rb-1")
    svc.ledger(svc.EVENT_EXECUTE, "incorrect", scope="vacuum_full", ref_id="rb-2")
    svc.ledger(svc.EVENT_EXECUTE, "correct", scope="vacuum_full", ref_id="rb-3")
    svc.ledger(svc.EVENT_CONFIG, "incorrect", scope="vacuum_full", ref_id="rb-4")
    svc.ledger(svc.EVENT_PG_SKIP, "incorrect", scope="vacuum_full", ref_id="rb-5")
    svc.ledger(svc.EVENT_EXECUTE, "incorrect", scope="reindex", ref_id="rb-6")

    out = svc.recent_fail_count(window_minutes=30)
    assert (out["ok"], out["count"]) == (True, 3)
    assert out["action_key"] == "none"
    scoped = svc.recent_fail_count(window_minutes=30, action_key="vacuum_full")
    assert (scoped["count"], scoped["action_key"]) == (2, "vacuum_full")
    assert svc.recent_fail_count(action_key="ghost")["count"] == 0
    assert svc.recent_fail_count(window_minutes=0.0001)["count"] >= 0


def test_recent_fail_count_reports_minus_one_when_ledger_unreadable(bare):
    """读不到台账 ⇒ count=-1 而不是 0。

    0 的意思是"最近没失败过, 可以继续自动执行"; -1 的意思是"我不知道"。
    熔断器把 -1 读成 0 就等于在盲飞 —— fail-closed 在这里必须是 -1。
    """
    out = svc.recent_fail_count()
    assert out["ok"] is False
    assert out["count"] == -1
    assert "no such table" in out["error"]
    assert out["action_key"] == "none"


# ====================================================== Batch F: 通知台账聚合
def test_notify_stats_groups_by_status_and_drops_empty_degraded_reason(home):
    # runbook_id 必须逐条不同: 它参与 notify_id 的内容键
    # (ts|notify_type|channel|target|runbook_id), 同一秒内三条同型通知会撞成一行
    # 走 ON CONFLICT DO UPDATE ⇒ 只剩最后一次的状态, 分布断言必假。
    ids = [svc.record_notify("daily_report", f"t{i}", "body",
                             runbook_id=f"rb-{i}")["ids"][0] for i in range(3)]
    assert len(set(ids)) == 3
    svc.update_notify_status(ids[0], svc.NOTIFY_FORWARDED)
    svc.update_notify_status(ids[1], svc.NOTIFY_DEGRADED,
                             degraded_reason="message_service 502")

    out = svc.notify_stats(window_days=7)
    assert out["ok"] is True and out["error"] == ""
    by = {r["status"]: r for r in out["by_status"]}
    assert set(by) == {svc.NOTIFY_PENDING, svc.NOTIFY_FORWARDED, svc.NOTIFY_DEGRADED}
    assert all(r["n"] == 1 for r in out["by_status"])
    assert by[svc.NOTIFY_DEGRADED]["first_at"] != ""
    # degraded_reason 过滤空串: pending/forwarded 行的 '' 不得冒出来充数
    assert [r["degraded_reason"] for r in out["degraded_reasons"]] == ["message_service 502"]
    assert out["pending_backlog"] == 1
    assert out["window_days"] == 7


def test_notify_stats_pending_backlog_ignores_the_window(home):
    """积压走全表: 40 天前卡住的通知不得被 7 天窗口从视野里抹掉。

    那恰恰是最该被看见的一条 —— 窗口内一切正常,  backlog 却躺着陈年死信。
    """
    svc.record_notify("alert", "old", "body", created_at=_out_window())
    svc.record_notify("alert", "new", "body", created_at=_in_window())
    out = svc.notify_stats(window_days=7)
    assert out["pending_backlog"] == 2                  # 全表: 新旧都算积压
    assert sum(r["n"] for r in out["by_status"]) == 1   # 窗口内只有新的一条


def test_notify_stats_first_failed_query_triggers_ledger_self_heal(bare):
    """表不存在时: 三条查询里**只有第一条**能观察到"表读不到", 后两条读到新建空表。

    顺序是硬事实, 不是巧合: by_status 失败 → _query 记台账 → ledger() 写
    store_ledger 也失败 → 自愈分支调 init_db() **建齐全部表**(不是只建
    store_ledger) → 于是 degraded_reasons / pending_backlog 查的是一张刚建出来的
    空 notify_log, 成功返回 0 行。

    钉住它的价值: pending_backlog 这里读到的是 0 而不是 -1, 但 ok=False 且
    error 仍带 "no such table" ⇒ 观测面不会把这次降级渲染成"积压为零、一切正常"。
    若哪天有人把自愈范围收窄成"只建 store_ledger", 这条会立刻变红(后两条也会 -1)。
    """
    out = svc.notify_stats()
    assert out["ok"] is False
    assert "no such table" in out["error"]
    assert out["by_status"] == [] and out["degraded_reasons"] == []
    assert out["pending_backlog"] == 0                  # 自愈后的空表, 不是 -1
    assert svc.init_db() == str(svc.db_path())          # 表确实已被补建出来


def test_list_notify_rejects_unknown_status_instead_of_returning_empty(home):
    """非法 status 传空 err 会变成 ok=True + 0 行 = 静默失败(观测面自己骗人)"""
    svc.record_notify("alert", "t", "b")
    bad = svc.list_notify(status="sent")
    assert bad["ok"] is False
    assert bad["error"].startswith("status_invalid:")
    assert bad["rows"] == []
    good = svc.list_notify(status=svc.NOTIFY_PENDING)
    assert (good["ok"], good["count"]) == (True, 1)
    assert svc.list_notify(notify_type="alert")["count"] == 1
    assert svc.list_notify(notify_type="ghost")["count"] == 0
    assert svc.list_notify(limit=0)["count"] == 1       # 假值 ⇒ 默认 50


# ====================================================== Batch F: status 与配置/台账列表
def test_status_reports_counts_pending_and_nested_blocks(home):
    svc.record_metric("cpu", 1.0, collect_time=svc.utcnow())
    svc.record_notify("alert", "t", "b")
    out = svc.status()
    assert (out["ok"], out["error"]) == (True, "")
    assert out["db_path"] == str(svc.db_path())
    assert set(out["tables"]) == set(svc.READ_TABLES)
    assert out["tables"]["ops_metrics"] == 1
    assert out["tables"]["notify_log"] == 1
    assert out["pg_pending"]["ops_metrics"] == 1        # 落库了但还没镜像到 PG
    assert out["pg_pending"]["notify_log"] == 1
    assert out["pg"]["state"] == svc.PG_DISABLED        # 未配 DSN 是常态, 不是故障
    assert out["config"]["complete"] is True            # 8 个旋钮都播种了
    assert out["config"]["locked"] is False
    assert out["checked_at"].endswith("+00:00")


def test_status_marks_first_unreadable_table_minus_one_then_self_heals(bare):
    """"表读不到"与"表为空"必须在观测面上可区分: 前者 -1 + ok=False, 后者 0 + ok=True。

    都记 0 的话, 一次磁盘故障会渲染成"库里干干净净"。

    但 -1 只会出现在**第一张**读不到的表上(READ_TABLES[0] = ops_metrics):
    status() 的失败查询会走 _query → ledger → 自愈 init_db() 建齐全部表,
    于是循环里余下的表都跑在补建出来的库上, 不再报错。ok=False + error 里的
    "no such table" 是这次降级唯一的持续证据。

    ops_config / store_ledger 是两个例外, 而且两个例外都是证据而不是噪声:
    ops_config 读到 8 行(自愈顺带把策略旋钮播种了), store_ledger 读到 1 行
    (那正是"ops_metrics 读不到"这件事自己留下的台账)。观测面因此能同时看到
    "哪张表坏了""配置有没有被补齐""这次坏被记下来了"。
    """
    out = svc.status()
    assert out["ok"] is False
    assert "no such table" in out["error"]
    assert out["tables"] == {
        "ops_metrics": -1,        # READ_TABLES 的首个 ⇒ 撞上缺表
        "ops_slow_sql": 0, "ops_knowledge": 0, "ops_report": 0,
        "ops_audit": 0, "notify_log": 0,
        "ops_config": 8,          # 自愈顺带播种的 8 个旋钮
        "store_ledger": 1,        # 失败自己留的那一条痕
    }
    assert all(v == 0 for v in out["pg_pending"].values())   # 自愈之后才跑的循环
    assert out["pg"]["state"] == svc.PG_DISABLED


def test_list_config_is_sorted_and_carries_remark(home):
    rows = svc.list_config()["rows"]
    keys = [r["key"] for r in rows]
    assert keys == sorted(keys) and len(keys) == 8
    assert set(rows[0]) == {"key", "value", "remark", "updated_at", "updated_by"}
    assert all(r["remark"] for r in rows)               # 旋钮必须自带人话说明
    assert not any(k for k in keys if "key" in k or "secret" in k or "token" in k)


def test_list_ledger_orders_desc_and_filters_by_four_columns(home):
    svc.ledger("a", "correct", scope="s1", ref_id="r1", detail="d1")
    svc.ledger("b", "incorrect", scope="s2", ref_id="r2", detail="d2")
    out = svc.list_ledger()
    ids = [r["id"] for r in out["rows"]]
    assert ids == sorted(ids, reverse=True)             # ORDER BY id DESC: 最新在前
    assert set(out["rows"][0]) == {"id", "ts", "scope", "event", "verdict",
                                   "ref_id", "detail"}
    assert svc.list_ledger(event="a")["count"] == 1
    assert svc.list_ledger(scope="s1")["count"] == 1
    assert svc.list_ledger(ref_id="r2")["count"] == 1
    assert svc.list_ledger(verdict="incorrect")["count"] == 1
    assert svc.list_ledger(event="a", verdict="incorrect")["count"] == 0   # 四条件是 AND
    assert svc.list_ledger(limit=1)["count"] == 1
    assert svc.list_ledger(limit=0)["count"] == 2       # 假值 ⇒ 默认 200, 不是"不给"


def test_list_ledger_on_missing_table_degrades_without_raising(bare):
    """台账自己读不到时也不许抛异常(排障入口必须比被排障的对象更结实)。

    末两行钉的是自愈的**副作用**: 这次失败会把整套 schema 连同 8 个策略旋钮
    一起补建出来。副作用是好事(下一次查询就能用了), 但它意味着"表不存在"
    这个状态在同一个进程里只能被观察到一次 —— 后续 list_config 必然 ok=True。
    """
    out = svc.list_ledger()
    assert out["ok"] is False and out["rows"] == [] and out["count"] == 0
    assert "no such table" in out["error"]
    healed = svc.list_config()
    assert healed["ok"] is True and healed["count"] == 8   # 自愈已播种全部旋钮
