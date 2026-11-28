"""PG 运维自治回路 · P0 测试(Analyst 确定性根因 + Librarian 召回)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_analyst_p0.py -q -o addopts=""

本文件钉死的是**契约**, 每条断言对应蓝本的一处不可照搬或一条红线:

    ① 蓝本用 LLM 判根因 ⇒ 不可复现, 而下游 Executor 真会执行脚本。这里钉死
       `status()["llm_used"] is False`、规则表是数据(RULE_KEYS)、metric 名一律
       取自 sensor 常量(拼错在 import 期就炸, 不会静默采不到)。
    ② **知识召回永不参与置信加分**(本模块最重要的设计决定): analyst 会把根因写回
       ops_knowledge, 若"召回到相似知识"能加分就形成自我强化回路 ⇒ 同一问题每轮
       单调上涨, 本该停在 L0 的动作被刷成 L2 自动执行。test_recall_never_* 用
       "同样指标连跑两轮, confidence 不动而 knowledge_count 0→1" 把它钉死。
    ③ 误报抑制两道闸: (a) 连续周期不足 ⇒ `streak_insufficient:1/2`; (b) 人工标过
       is_false_alert ⇒ `false_alert:<audit_id 前 12 位>`, 且**闸 b 先于闸 a**。
       两者都进 `suppressed`(可观测, 不静默)。
    ④ fail-closed(安全硬规则强制项③): 窗口内一个样本都没有 ⇒ `metrics:no_data`
       ⇒ verdict=unknown, 绝不能用"没数据"冒充"没问题"。这条曾是真 BUG:
       `seen.add(metric)` 写在取样判定之前 ⇒ `if not seen` 恒不成立 ⇒ 空库被判
       correct(假安全信号)。test_empty_window_is_unknown_not_correct 是回归钉。
    ⑤ 硬规则⑩: evidence 与日报正文只含指标名+数值+阈值, 不含 SQL 文本、DSN、
       绝对路径; store 侧 `_query` 的 error 可能带 SQL 片段, 故取数失败一律改抛
       稳定短标记, 不透传。
    ⑥ 不污染熔断计数: analyst 只写 analyze/analyze_skip, 绝不写 store.EVENT_EXECUTE
       (那是 `recent_fail_count()` 的唯一来源, 分析失败不该触发自动执行熔断)。

本机无 PG、无 psycopg ⇒ 指标一律用 `store.record_metric` 直接造时序, 不替身数据库
(替身越像, 测试越容易跟着替身的错一起错)。所有期望值均来自实跑取证, 非推演。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100)。
"""
import re
from datetime import UTC, datetime, timedelta

import pytest

import services.pgops_analyst_service as analyst
import services.pgops_policy_service as policy
import services.pgops_sensor_service as sensor
import services.pgops_store_service as store

#: store.utcnow() 的口径: 秒精度 + 固定 `+00:00` ⇒ 定长, 字典序即时间序。
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

FAKE_DSN = "postgresql://ops:s3cretPw@10.9.8.7:5432/opsdb"


# =============================================================== 夹具与助手
def _isolate(tmp_path, monkeypatch) -> None:
    """钉死一切会影响判定结果的 env(否则结论随机器/CI 环境漂移)。"""
    monkeypatch.setenv(store._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(store._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(store._ENV_PG_ENABLED, raising=False)
    for name in (analyst._ENV_WINDOW, analyst._ENV_STREAK_HOURS,
                 analyst._ENV_MIN_STREAK, analyst._ENV_BASELINE_DAYS,
                 analyst._ENV_FALSE_ALERT_DAYS, analyst._ENV_TOP_K):
        monkeypatch.delenv(name, raising=False)
    for name in (policy._ENV_OPA_BIN, policy._ENV_OPA_URL, policy._ENV_OPA_MODE,
                 policy._ENV_OPA_TIMEOUT, policy._ENV_TZ_OFFSET,
                 policy._ENV_POLICY_DIR):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离工作区 + 已建表(常态: 配置完整、emergency_lock=false ⇒ 不上锁)"""
    _isolate(tmp_path, monkeypatch)
    store.init_db()
    return tmp_path


def put(metric: str, value: float, *, minutes_ago: int = 5, days_ago: int = 0) -> None:
    """写一条指标时序。collect_time 必须与 store.utcnow() 同格式, 否则字典序比较失真。"""
    ts = (datetime.now(UTC) - timedelta(minutes=minutes_ago, days=days_ago))
    store.record_metric(metric, value, collect_time=ts.isoformat(timespec="seconds"),
                        source="test")


def seed_disk(*, history: bool = True) -> None:
    """磁盘 92% 连续两个采集周期 + 其余指标全在阈值内 ⇒ 恰好一条根因。

    12 分钟这个间隔不是随便挑的: `_series_buckets` 的桶宽 = window_minutes(10 分钟),
    两点必须落在**不同桶**里 streak 才会数到 2(放 6 分钟前就同桶了, streak 恒 1)。
    缓存命中率给 99(不是 0) —— 规则方向是 `<=90`, 与 sensor 空库记 100 的口径一致。
    """
    put(sensor.M_DISK_USED_PCT, 92.0, minutes_ago=5)
    put(sensor.M_DISK_USED_PCT, 92.0, minutes_ago=12)
    put(sensor.M_CACHE_HIT_RATE, 99.0, minutes_ago=5)
    put(sensor.M_LOCK_WAIT, 0.0, minutes_ago=5)
    put(sensor.M_ACTIVE_CONN, 12.0, minutes_ago=5)
    if history:
        for day in range(1, 6):
            put(sensor.M_DISK_USED_PCT, 60.0, minutes_ago=5, days_ago=day)


def events() -> set[str]:
    conn = store.connect()
    try:
        rows = store._rows(conn.execute("SELECT event FROM store_ledger"))
    finally:
        conn.close()
    return {r["event"] for r in rows}


def assert_shape(res: dict) -> None:
    """红线③: 键集恒定 + verdict 合法 + 子结构键集恒定。全降级路径同样满足。"""
    assert tuple(sorted(res)) == tuple(sorted(analyst.RESULT_KEYS))
    assert res["verdict"] in (analyst.V_CORRECT, analyst.V_INCORRECT, analyst.V_UNKNOWN)
    assert isinstance(res["ok"], bool)
    assert res["action_key"]
    assert res["tier"] in analyst.TIERS
    assert res["ceiling"] in (policy.L0, policy.L1, policy.L2)
    assert res["elapsed_ms"] >= 0
    assert res["samples"] >= 0
    assert isinstance(res["degraded"], list)
    for item in res["root_causes"]:
        assert tuple(sorted(item)) == tuple(sorted(analyst.ROOT_CAUSE_KEYS))
    for item in res["findings"]:
        assert tuple(sorted(item)) == tuple(sorted(analyst.FINDING_KEYS))
    for item in res["suppressed"]:
        assert tuple(sorted(item)) == tuple(sorted(analyst.SUPPRESS_KEYS))


# =============================================================== ① 判定不靠 LLM
def test_llm_is_not_in_the_decision_path(env):
    """蓝本把根因判定交给模型 ⇒ 同一份指标两次分析可能给出不同动作。

    本回路的下游是 Executor, 判定不可复现等于把"是否自动执行"交给采样噪声。
    """
    st = analyst.status()
    assert tuple(sorted(st)) == tuple(sorted(analyst.STATUS_KEYS))
    assert st["llm_used"] is False
    assert st["rules"] == 5
    assert st["config_locked"] is False
    assert st["lock_reason"] == ""
    assert analyst.NO_ACTION in st["actions"]
    assert st["l1_confidence_min"] == analyst.DEFAULT_L1_CONF_MIN
    assert st["l2_confidence_min"] == analyst.DEFAULT_L2_CONF_MIN


def test_rules_are_data_and_metric_names_come_from_sensor(env):
    """规则是数据不是代码: 加一条判定 = 加一行。metric 名必须是 sensor 的常量。"""
    for rule in analyst.RULES:
        assert tuple(sorted(rule)) == tuple(sorted(analyst.RULE_KEYS))
        assert rule["op"] in analyst.OPS
        assert rule["risk_level"] == "low"      # 只有 low 才可能被自动执行
        assert rule["ceiling"] in (policy.L0, policy.L1, policy.L2)
        assert 0.0 <= rule["base_confidence"] <= analyst.CONF_MAX
    known = {sensor.M_DISK_USED_PCT, sensor.M_CACHE_HIT_RATE,
             sensor.M_LOCK_WAIT, sensor.M_ACTIVE_CONN}
    assert {str(r["metric"]) for r in analyst.RULES} <= known
    # 只有清理日志这一条愿意请求 L2; 其余一律停在 L0(只出建议)
    assert [r["action_key"] for r in analyst.RULES
            if r["ceiling"] == policy.L2] == ["disk_clean_logs"]


def test_env_knobs_defaults_and_clamping(env):
    """旋钮不可解析一律回落默认(分析面不该因配置手滑而瘫), 越界一律钳到边界。"""
    assert analyst.window_minutes() == 10
    assert analyst.streak_hours() == 6
    assert analyst.min_streak() == 2
    assert analyst.baseline_days() == 7
    assert analyst.false_alert_days() == 7
    assert analyst.top_k() == 3
    assert analyst.SERIES_SCAN_LIMIT == store.MAX_LIMIT == 1000
    _isolate(env, pytest.MonkeyPatch())     # 无副作用: 只为了下面 setenv 干净
    import os
    os.environ[analyst._ENV_WINDOW] = "0"        # 0 → 下界 1(不是"不看窗口")
    os.environ[analyst._ENV_MIN_STREAK] = "999"  # 超上界 → 20
    os.environ[analyst._ENV_TOP_K] = "abc"       # 不可解析 → 默认
    try:
        assert analyst.window_minutes() == 1
        assert analyst.min_streak() == analyst.MAX_MIN_STREAK
        assert analyst.top_k() == analyst.DEFAULT_TOP_K
    finally:
        for name in (analyst._ENV_WINDOW, analyst._ENV_MIN_STREAK, analyst._ENV_TOP_K):
            os.environ.pop(name, None)


def test_time_helpers_emit_store_format(env):
    """可注入时钟只能由本模块给: store.utcnow() **无参**, 右端点恒为真 now。

    格式必须与 store 逐字一致(秒精度 + `+00:00`), 否则 `ts < since` 这种字典序
    比较会静默错 —— 那正是 `_series_buckets` 卡左端点的方式。
    """
    assert TS_RE.match(analyst._ts_of(None))
    assert analyst._ts_of(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05+00:00"
    assert TS_RE.match(analyst._since(None, minutes=10))
    assert analyst._since(None, minutes=10) < store.utcnow()
    # +1.0 是刻意留的余量: 右端点恒为真 now, 左端点贴死就会漏掉刚落的样本
    assert analyst._window_hours(None, 60) == 2.0
    # 注入过去时刻 ⇒ 窗口只能取宽(左端点精确、右端点=真 now), 方向是安全的
    assert analyst._window_hours(datetime(2020, 1, 1, tzinfo=UTC), 60) > 2.0


# =============================================================== ② 召回不加分
def test_recall_never_adds_confidence(env):
    """同样的指标连跑两轮: 第二轮知识库已有上一轮自己写的经验, 置信分必须纹丝不动。

    这条钉的是自我强化回路: 自己写的知识给自己加分 ⇒ 每轮单调上涨 ⇒ 本该停在
    L0(只出建议)的动作被刷成 L2(维护窗内自动执行)。review 的量化准入防的就是这个。
    """
    seed_disk()
    first = analyst.run_analyze()
    assert_shape(first)
    assert first["verdict"] == analyst.V_CORRECT
    assert first["confidence"] == 90.0          # base 85 + 基线偏离 5(streak 2 不加分)
    assert first["root_causes"][0]["knowledge_count"] == 0

    second = analyst.run_analyze()
    assert_shape(second)
    assert second["confidence"] == first["confidence"]
    assert second["root_causes"][0]["knowledge_count"] == 1
    assert second["root_causes"][0]["tier"] == first["root_causes"][0]["tier"]
    assert second["root_causes"][0]["ceiling"] == first["root_causes"][0]["ceiling"]


def test_confidence_notes_are_itemised(env):
    """置信分逐项可追溯: 每一笔加/扣分都在 notes 里写明原因(蓝本只有模型自报一个数)。"""
    seed_disk()
    res = analyst.run_analyze()
    rc = res["root_causes"][0]
    assert rc["cause"] == "磁盘占用过高(>=90%)"
    assert rc["action_key"] == "disk_clean_logs"
    assert rc["notes"][0] == "base:85.0"
    assert rc["notes"][1] == f"streak<{analyst.STREAK_BONUS_MIN}:+0(streak=2)"
    assert rc["notes"][2].startswith(f"baseline_dev>={analyst.BASELINE_DEV_PCT}%:+5.0(dev=")
    assert rc["streak"] == 2
    assert res["tier"] == analyst.TIER_HIGH
    assert res["risk_level"] == "low"
    assert res["ceiling"] == policy.L2


def test_no_baseline_penalises_and_clamps_ceiling(env):
    """只有 2 个样本 ⇒ 均值就是它自己, 拿它当基线判偏离等于拿当前值跟自己比。

    故 n<MIN_BASELINE_SAMPLES 判"无基线"并扣分; 且 medium 档最多请求 L1 ——
    即便规则自己愿意到 L2(证据不足时不得要最高权限)。
    """
    seed_disk(history=False)
    res = analyst.run_analyze()
    assert_shape(res)
    rc = res["root_causes"][0]
    assert rc["confidence"] == 75.0             # 85 - 10(无基线), streak 2 不加分
    assert rc["tier"] == analyst.TIER_MEDIUM
    assert rc["ceiling"] == policy.L1
    assert rc["notes"][2].startswith("no_baseline:-10.0(samples=2<")
    # `baseline:no_history` 只落在该根因自己的 notes 里, 不上升为 run 级 degraded:
    # 刚装机没有历史是新装机的常态, 不该让每轮巡检都挂一条缺口。
    assert res["verdict"] == analyst.V_CORRECT  # 软缺口不降级整体结论, 但可见


def test_deviation_needs_real_history(env):
    """偏离百分比只对 >0 的基线有意义; 基线为 0/缺失 ⇒ None(不是 0, 也不是 inf)。"""
    assert analyst.deviation_pct(92.0, 69.1429) == pytest.approx(33.06, abs=0.05)
    assert analyst.deviation_pct(92.0, 0.0) is None
    seed_disk()
    res = analyst.run_analyze()
    f = res["findings"][0]
    assert f["state"] == analyst.STATE_CONFIRMED
    assert f["baseline_samples"] == 7
    assert f["baseline_avg"] == pytest.approx(69.1429, abs=0.001)
    assert f["deviation_pct"] == pytest.approx(33.06, abs=0.05)


# =============================================================== ③ 两道抑制闸
def test_single_spike_is_suppressed_by_streak_gate(env):
    """蓝本单点越阈即告警 ⇒ 一次 IO 尖峰就产出动作。这里必须被闸 a 拦下。"""
    put(sensor.M_DISK_USED_PCT, 95.0, minutes_ago=3)
    res = analyst.run_analyze()
    assert_shape(res)
    assert res["root_causes"] == []
    assert res["report_id"] == ""               # 无根因 ⇒ 不落日报
    assert res["action_key"] == analyst.NO_ACTION
    assert res["confidence"] == analyst.CONF_MIN
    assert res["ceiling"] == policy.L0
    sup = res["suppressed"][0]
    assert sup["action_key"] == "disk_clean_logs"
    assert sup["value"] == 95.0
    assert sup["streak"] == 1
    assert sup["reason"] == f"streak_insufficient:1/{res['min_streak']}"
    # 有样本、只是没确认 ⇒ 不是故障也不是"不知道"
    assert res["verdict"] == analyst.V_CORRECT


def test_false_alert_gate_runs_before_streak_gate(env):
    """闸 b(人工标过误报)优先: 即便连续周期已够, 也不再产出同一个动作。

    人工研判是最高优先级的真值 —— 否则运维每标一次误报, 下一轮巡检又原样再来一遍。
    """
    seed_disk()
    got = store.record_audit("rb-false", "disk_clean_logs", action_name="清理过期日志与临时文件",
                             confidence=90.0, risk_level="low", autonomy_upper=policy.L2)
    assert got["ok"] is True
    audit_id = str(got["ids"][0])
    decided = store.decide_audit(audit_id, store.DECISION_FALSE_ALERT, is_false_alert=True)
    assert decided["ok"] is True

    res = analyst.run_analyze()
    assert_shape(res)
    assert res["root_causes"] == []
    assert res["report_id"] == ""
    sup = res["suppressed"][0]
    assert sup["streak"] == 2                   # 周期数够 ⇒ 拦下它的是闸 b 不是闸 a
    assert sup["reason"] == f"false_alert:{audit_id[:12]}"
    assert res["verdict"] == analyst.V_CORRECT


def test_winners_by_action_maps_root_cause_back_to_rule(env):
    """反查规则行: 同一指标命中多条规则时只保留最强的一条 ⇒ 一件事只出一条审批。

    磁盘 92% 同时命中 `>=90`(base 85) 与 `>=80`(base 60), 若不取最强就会产出两个
    根因、两条审批、两次通知, 而它们说的是同一件事。`_knowledge_body` 也靠这次反查
    拼出稳定正文(不含 SQL/DSN), 反查不到时必须给兜底行而不是 KeyError。
    """
    seed_disk()
    res = analyst.run_analyze()
    assert len(res["root_causes"]) == 1
    rc = res["root_causes"][0]
    rule = analyst.winners_by_action(res, rc)
    assert tuple(sorted(rule)) == tuple(sorted(analyst.RULE_KEYS))
    assert rule["metric"] == sensor.M_DISK_USED_PCT
    assert rule["op"] == analyst.OP_GE
    assert rule["threshold"] == 90.0            # 取最强的一条, 不是 >=80 那条
    assert rule["action_key"] == rc["action_key"] == "disk_clean_logs"

    miss = analyst.winners_by_action(res, {"action_key": "not_in_rules",
                                           "action_name": "未知动作",
                                           "risk_level": "low",
                                           "ceiling": policy.L0})
    assert miss["cause"] == "not_in_rules"
    assert miss["action_name"] == "未知动作"
    assert miss["ceiling"] == policy.L0
    # 兜底行的取值字段一律空串(不是 None/缺键), 下游拼正文才不会 TypeError
    assert (miss["metric"], miss["op"], miss["threshold"], miss["unit"]) == ("", "", "", "")


# =============================================================== ④ fail-closed
def test_empty_window_is_unknown_not_correct(env):
    """回归钉: 窗口内一个样本都没有 ⇒ unknown, 不许用"没数据"冒充"没问题"。

    修复前 `seen.add(metric)` 写在取样判定之前 ⇒ `if not seen` 恒不成立 ⇒
    `metrics:no_data` 是死代码, 空库被判 correct(假安全信号)。
    """
    res = analyst.run_analyze()
    assert_shape(res)
    assert res["metrics_seen"] == []
    assert res["findings"] == []
    assert res["root_causes"] == []
    assert res["report_id"] == ""
    assert res["action_key"] == analyst.NO_ACTION
    assert res["confidence"] == analyst.CONF_MIN
    assert res["ceiling"] == policy.L0
    assert f"metrics:no_data:window={res['window_minutes']}min rules=5" in res["degraded"]
    assert res["verdict"] == analyst.V_UNKNOWN


def test_partial_metrics_are_reported(env):
    """只采到磁盘 ⇒ 其余三项进 `metrics:partial`(软缺口: 不改整体结论但必须可见)。"""
    put(sensor.M_DISK_USED_PCT, 50.0, minutes_ago=3)
    res = analyst.run_analyze()
    assert_shape(res)
    assert res["metrics_seen"] == [sensor.M_DISK_USED_PCT]
    hit = [x for x in res["degraded"] if str(x).startswith("metrics:partial:")]
    assert len(hit) == 1
    for metric in (sensor.M_CACHE_HIT_RATE, sensor.M_LOCK_WAIT, sensor.M_ACTIVE_CONN):
        assert metric in hit[0]
    assert res["verdict"] == analyst.V_CORRECT


def test_emergency_lock_forces_l0_and_unknown(env):
    """紧急锁 ⇒ 档位请求一律压回 L0 且整体结论停在 unknown(即便根因证据充分)。"""
    seed_disk()
    assert store.set_config("emergency_lock", "true")["ok"] is True
    res = analyst.run_analyze()
    assert_shape(res)
    assert res["confidence"] == 90.0            # 证据没变, 变的是权限
    assert res["tier"] == analyst.TIER_HIGH
    assert res["ceiling"] == policy.L0
    assert res["root_causes"][0]["ceiling"] == policy.L0
    assert any(str(x).startswith("config:locked") for x in res["degraded"])
    assert res["verdict"] == analyst.V_UNKNOWN
    st = analyst.status()
    assert st["config_locked"] is True
    assert st["lock_reason"] == policy.LOCK_EMERGENCY


def test_untrusted_thresholds_lock_config_and_force_l0(env):
    """l1>l2 是**自相矛盾的配置**: policy 自判 `config_untrusted` ⇒ 上锁、档位压回 L0。

    不回落默认值继续跑 —— 阈值决定"能不能自动执行", 配置本身不可信时任何档位请求
    都不该被放行(fail-closed, 安全硬规则强制项③)。证据分照实算(90.0), 变的是权限。
    """
    seed_disk()
    assert store.set_config("l1_confidence_min", "95")["ok"] is True
    assert store.set_config("l2_confidence_min", "20")["ok"] is True
    res = analyst.run_analyze()
    assert_shape(res)
    assert res["confidence"] == 90.0            # 证据没变, 变的是权限
    assert res["tier"] == analyst.TIER_HIGH
    assert res["ceiling"] == policy.L0
    assert res["root_causes"][0]["ceiling"] == policy.L0
    assert any(str(x).startswith("config:locked") for x in res["degraded"])
    assert res["verdict"] == analyst.V_UNKNOWN
    st = analyst.status()
    assert st["config_locked"] is True
    # 锁因与"原样保留不可信值"都属 policy 的单一真值: 这里只钉住可观测性, 不复制文案
    assert st["lock_reason"]
    assert (st["l1_confidence_min"], st["l2_confidence_min"]) == (95.0, 20.0)


def test_read_failure_is_incorrect_and_never_leaks_sql(env, monkeypatch):
    """硬规则⑩: 取数失败只留稳定短标记。

    store._query 的 error 文本形如 `f"{类名}: {e}"[:300]`, 可能带 SQL 片段; 透传进
    degraded 就等于把它送进日报与观测面 GET。故生产代码改抛 RuntimeError 短标记。
    """
    seed_disk()

    def boom(*a, **k):
        return {"ok": False, "rows": [], "error": f"OperationalError: SELECT {FAKE_DSN}"}

    monkeypatch.setattr(store, "metric_series", boom)
    res = analyst.run_analyze()
    assert_shape(res)
    assert res["verdict"] == analyst.V_INCORRECT
    assert res["root_causes"] == []
    assert res["report_id"] == ""
    blob = " ".join(str(x) for x in res["degraded"])
    assert FAKE_DSN not in blob
    assert "SELECT" not in blob.upper().replace("METRICS:NO_DATA", "")
    assert store.EVENT_EXECUTE not in events()      # 分析失败不得触发执行熔断


# =============================================================== ⑤ 落库与留痕
def test_report_lands_and_ledger_has_no_execute_event(env):
    """有根因 ⇒ 日报落库(主键是 sha256 内容键, 从 `ids[0]` 取, **没有 report_id 键**)。"""
    seed_disk()
    res = analyst.run_analyze()
    assert HEX64_RE.match(res["report_id"])
    reports = store.list_reports(limit=10)
    assert reports["ok"] is True
    assert reports["count"] == 1
    assert reports["rows"][0]["id"] == res["report_id"]
    seen = events()
    assert {analyst.EVENT_ANALYZE, analyst.EVENT_SKIP, store.EVENT_REPORT,
            store.EVENT_KNOWLEDGE, store.EVENT_METRIC} <= seen
    assert store.EVENT_EXECUTE not in seen          # ⑥ 熔断计数只认 Executor 的真实执行
    assert analyst.EVENT_ANALYZE != store.EVENT_EXECUTE


def test_persist_false_writes_no_report(env):
    """试跑口子: persist=False 只算不落库(观测面/演练用它, 不能污染日报台账)。"""
    seed_disk()
    res = analyst.run_analyze(persist=False)
    assert_shape(res)
    assert res["root_causes"]
    assert res["report_id"] == ""
    assert store.list_reports(limit=10)["count"] == 0


def test_risk_summary_and_markdown_are_safe(env):
    """日报是对外视图: 不含 SQL 文本、DSN、绝对路径(红线①/⑩)。"""
    seed_disk()
    res = analyst.run_analyze()
    risk = analyst._risk_summary(res)
    assert tuple(sorted(risk)) == tuple(sorted(analyst.RISK_KEYS))
    assert risk["root_cause_count"] == 1
    assert risk["suppressed_count"] == 0
    assert risk["verdict"] == res["verdict"]

    md = analyst.to_markdown(res)
    assert md.startswith("# PG 运维巡检分析 ")
    assert res["analyze_time"] in md
    assert res["action_key"] in md
    assert str(env) not in md
    assert FAKE_DSN not in md
    assert "select " not in md.lower()
    assert "sqlite" not in md.lower()


def test_markdown_without_root_cause_is_still_readable(env):
    """无根因时也要给出人话结论 + 缺口清单, 不能只留个空壳标题(红线③)。"""
    md = analyst.to_markdown(analyst.run_analyze(persist=False))
    assert md.startswith("# PG 运维巡检分析 ")
    assert "本轮无确认根因(所有指标在阈值内, 或被误报抑制闸拦下)。" in md
    assert "metrics:no_data" in md


# =============================================================== Librarian
def test_recall_shapes_and_gaps(env):
    """召回返回体键集恒定; 三类缺口互斥可辨: 查询为空 / 库里没有 / 后端降级。"""
    empty = analyst.recall("磁盘占用过高(>=90%) host_disk_used_pct")
    assert tuple(sorted(empty)) == tuple(sorted(analyst.RECALL_KEYS))
    assert empty["items"] == []
    assert empty["count"] == 0
    assert empty["gap"] == "knowledge:empty"
    assert empty["backend"] == "hash-md5-1024"

    blank = analyst.recall("   ")
    assert blank["gap"] == "knowledge:query_empty"
    assert blank["items"] == []

    saved = analyst.learn("disk:disk_clean_logs", "清理过期日志与临时文件; 保留期 7 天",
                          category="disk")
    assert tuple(sorted(saved)) == tuple(sorted(analyst.LEARN_KEYS))
    assert saved["ok"] is True
    assert HEX64_RE.match(saved["knowledge_id"])
    assert saved["embed_dim"] == 1024             # 不是蓝本的 pgvector 1536

    # hash 后端按**词面重叠**算相似度: 查询要用知识正文的原词才召得回。
    got = analyst.recall("清理过期日志与临时文件 保留期 7 天 disk_clean_logs", category="disk")
    assert got["count"] == 1
    item = got["items"][0]
    assert tuple(sorted(item)) == tuple(sorted(analyst.KNOWLEDGE_ITEM_KEYS))
    assert item["title"] == "disk:disk_clean_logs"
    assert item["knowledge_id"] == saved["knowledge_id"]
    assert item["similarity"] >= analyst.KNOWLEDGE_SIM_MIN
    # hash 后端是**降级**召回: 命中照给, 但必须可区分(不许伪装成真模型)
    assert got["gap"] == "knowledge:embed_unavailable"

    # 词面零重叠 ⇒ 相似度落在 KNOWLEDGE_SIM_MIN 之下 ⇒ 召回 0 条。这不是 category
    # 过滤失效(库里就这一条、category 也对得上), 而是相似度下限在挡噪音。
    miss = analyst.recall("磁盘占用过高(>=90%) host_disk_used_pct", category="disk")
    assert miss["count"] == 0
    assert miss["items"] == []
    assert miss["gap"] == "knowledge:embed_unavailable"
    assert store.list_knowledge(limit=10)["count"] == 1


def test_learn_rejects_empty_input_loudly(env):
    """红线②: 输入非法不静默 —— ok=False + error + degraded=True + 台账留痕。

    台账由 `store.upsert_knowledge` 自己写(event=knowledge), analyst **不重复记**:
    同一次拒绝记两笔, 审计台账就会出现"一次输入两条痕迹"的假象。
    """
    got = analyst.learn("", "")
    assert tuple(sorted(got)) == tuple(sorted(analyst.LEARN_KEYS))
    assert got["ok"] is False
    assert got["knowledge_id"] == ""
    assert got["error"] == "title_and_content_required"
    assert got["degraded"] is True          # bool 标记(知识后端降级), 不是 ref 列表
    conn = store.connect()
    try:
        rows = store._rows(conn.execute("SELECT event, verdict, detail FROM store_ledger"))
    finally:
        conn.close()
    hits = [r for r in rows if r["detail"] == "empty_title_or_content"]
    assert len(hits) == 1                   # 一次拒绝 = 一笔痕迹, 不重不漏
    assert (hits[0]["event"], hits[0]["verdict"]) == (store.EVENT_KNOWLEDGE, analyst.V_INCORRECT)
    assert store.list_knowledge(limit=10)["count"] == 0


def test_recall_limit_is_clamped(env):
    """limit 钳到 [1, MAX_TOP_K]: 传 0 不是"不召回", 传 999 不是"一次吐全库"。

    回归钉: `_clamp_int(raw, default, lo, hi)` 是四参, 这里曾少传 default ⇒
    `TypeError: missing 1 required positional argument: 'hi'`, 任何显式 limit 的
    召回都直接崩(生产真 BUG)。
    """
    for i in range(4):
        analyst.learn(f"标题 {i}", f"磁盘 清理 日志 {i}", category="disk")
    query = "磁盘 清理 日志"
    low = analyst.recall(query, category="disk", limit=0)
    high = analyst.recall(query, category="disk", limit=999)
    assert low["count"] == 1                  # 0 → 下界 1
    assert high["count"] == 4                 # 999 → 上界 20, 4 条全给
    assert high["count"] <= analyst.MAX_TOP_K
    # 负数不是合法条数 ⇒ 回落 top_k()(与不传 limit 走同一条路径)
    assert analyst.recall(query, category="disk", limit=-1)["count"] \
        == analyst.recall(query, category="disk")["count"]
