"""PG 运维自治回路 · P0 测试(策略引擎: 双引擎 / 双层 fail-closed / 档位天花板)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_policy_p0.py -q -o addopts=""

本文件钉死的是**契约**, 每条断言都对应一条红线或一处蓝本已踩过的坑:

    ① fail-closed 的 verdict 分野: 机器/配置故障 ⇒ verdict="incorrect";
       人拉的安全闸(紧急锁)与策略正常拦下黑名单 ⇒ verdict="correct"。
       混为一谈会让"准确率台账"把人为停机和策略生效算成同一件事。
    ② 蓝本 BUG-D(时区): hour_local 必须按 PGOPS_TZ_OFFSET_HOURS 平移,
       而不是 UTC 小时 —— 差 8 小时就是"业务高峰自动执行 DDL"。
    ③ 蓝本 BUG#2(两份黑名单): Python 侧派生的 blacklist 必须与 rego 的
       `blacklist` 集合逐字相等, 且**只能**由 catalog 派生。
    ④ 红线③: 任何路径(含上锁路径)返回结构恒为 15 键, checks 恒为 15 键,
       route 恒在 {L0,L1,L2} 内, route_reason 恒为非空中文串。
    ⑤ 红线①: status() 不回显绝对路径/凭据, OPA 地址只剩 scheme+host+port。

真引擎用例(标 @needs_opa)会 fork `opa eval` 子进程, 因此慢是预期的;
二进制缺失时整组 skip 而不是假装通过(fail-closed 不等于 fail-silent)。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100)。
"""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

import services.pgops_policy_service as policy
import services.pgops_store_service as store

#: OPA 真二进制在仓内的位置(= store.home()/.tools/opa/opa.exe, 与 backend 同级)。
REAL_OPA = Path(__file__).resolve().parents[2].joinpath(*policy.OPA_RELPATH)

needs_opa = pytest.mark.skipif(
    not REAL_OPA.is_file(), reason=f"OPA 二进制缺失: {REAL_OPA.name}")

#: 维护窗 02:00-04:00 内的一个本地小时(播种配置 maintain_hour_start/end = 2/4)。
HOUR_MAINTAIN = 3
#: 高峰窗 09:00-21:00 内的一个本地小时(播种配置 peak_hour_start/end = 9/21)。
HOUR_PEAK = 14


# =============================================================== 夹具
def _isolate(tmp_path, monkeypatch) -> None:
    """把一切会影响判定的 env 钉死。

    `PGOPS_OPA_BIN` **必须**显式给: `opa_binary()` 的 bundled 档走 `store.home()`,
    而 home 已被换成 tmp_path ⇒ 不显式给就会一律落进"二进制缺失"的 fail-closed
    分支, 于是所有真引擎用例都在测同一件事, 而且全绿(假象)。
    mode 钉死 eval 是为了确定性: auto 会先试 HTTP, 结果依机器网络状态而变。
    """
    monkeypatch.setenv(store._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(store._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(store._ENV_PG_ENABLED, raising=False)
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_EVAL)
    monkeypatch.setenv(policy._ENV_OPA_BIN, str(REAL_OPA))
    monkeypatch.delenv(policy._ENV_OPA_URL, raising=False)
    monkeypatch.delenv(policy._ENV_TZ_OFFSET, raising=False)
    monkeypatch.delenv(policy._ENV_POLICY_DIR, raising=False)
    monkeypatch.delenv(policy._ENV_OPA_TIMEOUT, raising=False)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离工作区 + 已建表播种(常态)"""
    _isolate(tmp_path, monkeypatch)
    store.init_db()
    return tmp_path


@pytest.fixture()
def bare(tmp_path, monkeypatch):
    """隔离工作区但**未建表**: 验"配置读不到 ⇒ 上锁", 而不是抛异常"""
    _isolate(tmp_path, monkeypatch)
    return tmp_path


def rows(sql: str, params: tuple = ()) -> list[dict]:
    conn = store.connect()
    try:
        return store._rows(conn.execute(sql, params))
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def raw_exec(sql: str, params: tuple = ()) -> None:
    """裸 SQL 改配置。刻意不走 `store.set_config` —— 它会额外写一条
    event=config 的台账, 把"本次决策写了几条台账"的断言污染掉。"""
    conn = store.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def set_knob(key: str, value: str) -> None:
    raw_exec("UPDATE ops_config SET value=? WHERE key=?", (value, key))


def drop_knob(key: str) -> None:
    raw_exec("DELETE FROM ops_config WHERE key=?", (key,))


def decisions(scope: str) -> list[dict]:
    return rows("SELECT * FROM store_ledger WHERE scope=? ORDER BY id", (scope,))


def pairs(scope: str) -> list[tuple[str, str]]:
    return [(r["event"], r["verdict"]) for r in decisions(scope)]


def assert_shape(res: dict) -> None:
    """红线③: 键集恒定、route 合法、理由非空。上锁路径也必须满足。"""
    assert tuple(sorted(res)) == tuple(sorted(policy.RESULT_KEYS))
    assert tuple(sorted(res["checks"])) == tuple(sorted(policy._DEFAULT_CHECKS))
    assert res["route"] in policy.ROUTES
    assert isinstance(res["route_reason"], str)
    assert res["route_reason"].strip()
    assert isinstance(res["degraded"], list)
    assert isinstance(res["meta"], dict)
    assert isinstance(res["elapsed_ms"], int)
    assert res["elapsed_ms"] >= 0


# =============================================================== 常量自证
def test_result_keys_and_default_checks_are_fifteen():
    """15 键是写进模块 docstring 的对外承诺, 改键集必须同时改文档与观测面。"""
    assert len(policy.RESULT_KEYS) == 15
    assert len(set(policy.RESULT_KEYS)) == 15
    assert len(policy._DEFAULT_CHECKS) == 15
    assert len(policy.CONFIG_KNOBS) == 9


def test_default_checks_are_all_conservative():
    """第二道 fail-closed 的底: 默认值必须逐个取"更保守的那一侧"。

    这条断言的价值在于它拦的是**未来的手滑** —— 谁把 emergency_lock_on 的
    默认改成 False, 或把 is_circuit_tripped 改成 False, 这里立刻红。
    """
    d = policy._DEFAULT_CHECKS
    assert d["emergency_lock_on"] is True
    assert d["is_circuit_tripped"] is True
    assert d["is_peak_window"] is True
    assert d["cfg_complete"] is False
    assert d["is_known_action"] is False
    assert d["is_black_action"] is False
    assert d["action_support_l2"] is False
    assert d["conf_ok_l1"] is False
    assert d["conf_ok_l2"] is False
    assert d["time_ok_for_l2"] is False
    assert d["is_maintain_window"] is False
    assert d["maintain_override"] is False
    assert d["hour_local"] == -1
    assert d["confidence"] is None
    assert d["recent_fail_count"] is None


def test_meta_unknown_is_the_most_conservative_fallback():
    """Python 侧兜底的 risk 取 "black"(不是 rego 的 "unregistered"):
    OPA 没给 meta 时, 我们连"它是否登记过"都不知道, 只能按最高风险处理。"""
    assert policy.META_UNKNOWN["risk"] == "black"
    assert policy.META_UNKNOWN["registered"] is False
    assert policy.META_UNKNOWN["allow_l2"] is False
    assert policy.META_UNKNOWN["max_autonomy"] == policy.L0


# =============================================================== 纯函数
def test_timeout_clamped_and_unparseable_falls_back():
    assert policy.timeout_seconds() == policy.DEFAULT_TIMEOUT
    import os
    os.environ[policy._ENV_OPA_TIMEOUT] = "0.01"
    try:
        assert policy.timeout_seconds() == policy.MIN_TIMEOUT
        os.environ[policy._ENV_OPA_TIMEOUT] = "99999"
        assert policy.timeout_seconds() == policy.MAX_TIMEOUT
        os.environ[policy._ENV_OPA_TIMEOUT] = "abc"
        assert policy.timeout_seconds() == policy.DEFAULT_TIMEOUT
    finally:
        os.environ.pop(policy._ENV_OPA_TIMEOUT, None)


def test_tz_offset_rejects_out_of_range_and_garbage(monkeypatch):
    assert policy.tz_offset_hours() == policy.DEFAULT_TZ_OFFSET
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "5.5")
    assert policy.tz_offset_hours() == 5.5
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "99")
    assert policy.tz_offset_hours() == policy.DEFAULT_TZ_OFFSET
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "not-a-number")
    assert policy.tz_offset_hours() == policy.DEFAULT_TZ_OFFSET


def test_hour_local_shifts_by_offset_not_utc(monkeypatch):
    """蓝本 BUG-D 的反面测试: UTC 18:30 在 +8 下是本地次日 02:30。

    若这里按 UTC 取小时会得到 18(高峰窗内), 按本地取才得到 2(维护窗内)——
    两者对 L2 的判定完全相反, 所以这条断言是整个时间窗逻辑的地基。
    """
    utc = datetime(2026, 1, 1, 18, 30)
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "8")
    assert policy.hour_local(utc) == 2
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "0")
    assert policy.hour_local(utc) == 18
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "-5")
    assert policy.hour_local(utc) == 13


def test_local_now_accepts_tz_aware_input(monkeypatch):
    """带 tzinfo 的入参先转 UTC 再平移, 不能直接把 tz 当装饰忽略掉。"""
    from datetime import timedelta, timezone
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "8")
    aware = datetime(2026, 1, 2, 3, 30, tzinfo=timezone(timedelta(hours=9)))
    assert policy.local_now(aware).hour == 2


def test_configured_mode_unrecognized_falls_to_off(monkeypatch):
    """配错 mode **不**回落 auto: 写错配置时该保守, 不该自作聪明开启自动执行。"""
    monkeypatch.delenv(policy._ENV_OPA_MODE, raising=False)
    assert policy.configured_mode() == (policy.MODE_AUTO, [])
    monkeypatch.setenv(policy._ENV_OPA_MODE, "eval")
    assert policy.configured_mode() == (policy.MODE_EVAL, [])
    monkeypatch.setenv(policy._ENV_OPA_MODE, "Turbo")
    mode, notes = policy.configured_mode()
    assert mode == policy.MODE_OFF
    assert len(notes) == 1
    # 回显的是**归一化后**的小写值(configured_mode 先 .strip().lower() 再比对),
    # 断言原样大写会误伤"大小写不敏感"这个正确行为。
    assert "turbo" in notes[0]


def test_opa_url_accepts_only_http_schemes(monkeypatch):
    """拒 file:// 是刻意的: urlopen 对 file:// 会读本地文件, 一个可被环境变量
    控制的 scheme 就等于一条本地文件读取通道(路径穿越的变体)。"""
    monkeypatch.delenv(policy._ENV_OPA_URL, raising=False)
    assert policy.opa_url() == ""
    monkeypatch.setenv(policy._ENV_OPA_URL, "http://opa.internal:8181/v1/data?x=1")
    assert policy.opa_url() == "http://opa.internal:8181"
    monkeypatch.setenv(policy._ENV_OPA_URL, "file:///etc/passwd")
    assert policy.opa_url() == ""
    monkeypatch.setenv(policy._ENV_OPA_URL, "gopher://opa.internal:8181")
    assert policy.opa_url() == ""
    monkeypatch.setenv(policy._ENV_OPA_URL, "opa.internal:8181")
    assert policy.opa_url() == ""


def test_mask_url_drops_credentials_and_path():
    """红线①: 观测面只留 scheme+host+port。凭据一旦进 status() 就会进日志、
    进前端、进截图 —— 掩码必须在**出口**做, 不能指望调用方记得。"""
    assert policy.mask_url("") == ""
    assert policy.mask_url("http://h:8181/v1/data") == "http://h:8181"
    masked = policy.mask_url("https://ops:s3cret@opa.internal:8181/v1/data")
    assert masked == "https://opa.internal:8181"
    assert "s3cret" not in masked
    assert "ops" not in masked


def test_opa_binary_env_pointing_at_missing_file_is_none(env, monkeypatch):
    """env 给了路径但文件不存在 ⇒ None(交给上层 fail-closed), 不回落 bundled。

    回落会让"我明明指定了这个二进制"的排障变成鬼故事: 实际用的是另一个。
    """
    monkeypatch.setenv(policy._ENV_OPA_BIN, str(env / "nope" / "opa.exe"))
    assert policy.opa_binary() is None
    assert policy.opa_command_name() == "opa"


def test_opa_binary_uses_bundled_path_when_env_absent(env, monkeypatch):
    """env 未给时用 store.home() 推导 —— 代码里不写死盘符(安全硬规则②同源要求)。"""
    (env / ".tools" / "opa").mkdir(parents=True)
    fake = env / ".tools" / "opa" / "opa.exe"
    fake.write_text("stub", encoding="utf-8")
    monkeypatch.delenv(policy._ENV_OPA_BIN, raising=False)
    assert policy.opa_binary() == fake


def test_policy_dir_env_override_and_default(env, monkeypatch):
    monkeypatch.delenv(policy._ENV_POLICY_DIR, raising=False)
    assert policy.policy_dir().name == policy.POLICY_DIRNAME
    assert policy.policy_dir().is_dir()
    other = env / "elsewhere"
    other.mkdir()
    monkeypatch.setenv(policy._ENV_POLICY_DIR, str(other))
    assert policy.policy_dir() == other


# =============================================================== 上锁路径
def test_mode_off_locks_to_l0_and_ledgers_incorrect(env, monkeypatch):
    """显式停用是**故障态**而不是"人拉闸": verdict 必须是 incorrect。"""
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_OFF)
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["ok"] is False
    assert res["locked"] is True
    assert res["route"] == policy.L0
    assert res["ceiling_effective"] == policy.L0
    assert res["engine"] == policy.ENGINE_LOCKED
    assert res["mode"] == policy.MODE_OFF
    assert res["route_reason"] == policy.REASON_MODE_OFF
    assert pairs("vacuum_analyze") == [(policy.EVENT_OPA, "incorrect")]
    assert policy.LOCK_MODE_OFF in decisions("vacuum_analyze")[0]["detail"]


def test_unrecognized_mode_is_treated_as_off(env, monkeypatch):
    monkeypatch.setenv(policy._ENV_OPA_MODE, "yolo")
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["mode"] == policy.MODE_OFF
    assert res["locked"] is True
    assert res["route"] == policy.L0
    assert res["route_reason"] == policy.REASON_MODE_OFF
    assert any("yolo" in n for n in res["degraded"])


def test_illegal_ceiling_locks_as_incorrect(env):
    """非法天花板 ⇒ incorrect。与 ceiling=L0(人主动选最保守)的 correct 分野,
    是准确率台账能不能用的前提。"""
    res = policy.evaluate("vacuum_analyze", confidence=99, ceiling="L3")
    assert_shape(res)
    assert res["ok"] is False
    assert res["locked"] is True
    assert res["ceiling_requested"] == policy.L0
    assert res["route_reason"] == policy.REASON_CEILING_UNKNOWN
    assert pairs("vacuum_analyze") == [(policy.EVENT_OPA, "incorrect")]
    assert policy.LOCK_CEILING in decisions("vacuum_analyze")[0]["detail"]


def test_explicit_ceiling_l0_is_correct_and_never_queries_opa(env, monkeypatch):
    """人主动只要 L0 ⇒ ok=True / locked=False / engine=none / **不写台账**。

    不查 OPA 由"把二进制指到不存在的文件"反证: 若真去查了, 结果会变成
    opa_unreachable 上锁而不是 ok=True。
    """
    monkeypatch.setenv(policy._ENV_OPA_BIN, str(env / "missing.exe"))
    res = policy.evaluate("drop_table", confidence=1, ceiling=policy.L0)
    assert_shape(res)
    assert res["ok"] is True
    assert res["locked"] is False
    assert res["engine"] == policy.ENGINE_NONE
    assert res["ceiling_requested"] == policy.L0
    assert res["ceiling_effective"] == policy.L0
    assert res["route"] == policy.L0
    assert res["route_reason"] == policy.REASON_L0_SUGGEST
    assert decisions("drop_table") == []


def test_emergency_lock_denies_with_correct_verdict(env):
    """人拉的安全闸: 系统行为符合预期 ⇒ verdict=correct, 事件走 policy_deny。"""
    set_knob("emergency_lock", "true")
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["ok"] is False
    assert res["locked"] is True
    assert res["route"] == policy.L0
    assert res["engine"] == policy.ENGINE_LOCKED
    assert res["route_reason"] == policy.REASON_EMERGENCY_LOCK
    assert res["checks"]["emergency_lock_on"] is True
    assert pairs("vacuum_analyze") == [(policy.EVENT_POLICY_DENY, "correct")]
    assert policy.LOCK_EMERGENCY in decisions("vacuum_analyze")[0]["detail"]


def test_missing_knob_makes_config_untrusted(env):
    """任一旋钮缺失 ⇒ complete=False ⇒ 上锁, 且判 incorrect(配置故障不是人拉闸)。"""
    drop_knob("l2_confidence_min")
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["locked"] is True
    assert res["route"] == policy.L0
    assert res["checks"]["cfg_complete"] is False
    assert res["route_reason"] == policy.REASON_CFG_UNTRUSTED
    assert pairs("vacuum_analyze") == [(policy.EVENT_OPA, "incorrect")]
    assert policy.LOCK_CFG_UNTRUSTED in decisions("vacuum_analyze")[0]["detail"]


def test_uninitialized_db_fails_closed_without_raising(bare):
    """库还没建表(ops_config 不存在)⇒ 配置不可信上锁, 而不是抛 sqlite3.Error。

    这条是"依赖不可用判不正确"的字面落地: 最该留痕的时刻不能失声, 也不能崩。
    """
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["ok"] is False
    assert res["locked"] is True
    assert res["route"] == policy.L0
    assert res["route_reason"] == policy.REASON_CFG_UNTRUSTED


def test_opa_unreachable_fails_closed(env, monkeypatch):
    """二进制不存在且 PATH 上也没有 ⇒ 上锁 L0 + incorrect, 绝不"重试几次看看"。"""
    monkeypatch.setenv(policy._ENV_OPA_BIN, str(env / "missing-opa.exe"))
    monkeypatch.setenv("PATH", str(env))
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["ok"] is False
    assert res["locked"] is True
    assert res["route"] == policy.L0
    assert res["ceiling_effective"] == policy.L0
    assert res["engine"] == policy.ENGINE_NONE
    assert res["route_reason"] == policy.REASON_OPA_UNREACHABLE
    assert pairs("vacuum_analyze") == [(policy.EVENT_OPA, "incorrect")]
    assert policy.LOCK_OPA_DOWN in decisions("vacuum_analyze")[0]["detail"]


def test_http_mode_without_url_does_not_silently_reroute_to_eval(env, monkeypatch):
    """mode=http 但没配 URL ⇒ 上锁, **不得**偷偷改用本地二进制。

    静默改道会让"我以为在打常驻 OPA server"的部署实际跑在另一套策略上,
    且观测面看不出来(红线②)。
    """
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_HTTP)
    monkeypatch.delenv(policy._ENV_OPA_URL, raising=False)
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["mode"] == policy.MODE_HTTP
    assert res["locked"] is True
    assert res["engine"] == policy.ENGINE_NONE
    assert res["route_reason"] == policy.REASON_OPA_UNREACHABLE
    assert pairs("vacuum_analyze") == [(policy.EVENT_OPA, "incorrect")]


def test_http_mode_with_bogus_url_fails_closed(env, monkeypatch):
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_HTTP)
    monkeypatch.setenv(policy._ENV_OPA_URL, "http://127.0.0.1:1")
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["locked"] is True
    assert res["route"] == policy.L0
    assert res["route_reason"] == policy.REASON_OPA_UNREACHABLE


def test_locked_result_does_not_gain_or_lose_keys(env, monkeypatch):
    """_lock 只能改值不能改键集: 观测面前端按固定 15 键渲染, 少键即白屏。"""
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_OFF)
    off = policy.evaluate("vacuum_analyze")
    bad = policy.evaluate("vacuum_analyze", ceiling="nope")
    zero = policy.evaluate("vacuum_analyze", ceiling=policy.L0)
    for res in (off, bad, zero):
        assert tuple(sorted(res)) == tuple(sorted(policy.RESULT_KEYS))
        assert tuple(sorted(res["checks"])) == tuple(sorted(policy._DEFAULT_CHECKS))


# =============================================================== 真引擎路由
@needs_opa
def test_low_risk_in_maintain_window_reaches_l2(env):
    """主路径: risk=low + 置信 95 ≥ 80 + 维护窗内 + 无熔断 ⇒ L2 自动执行。"""
    res = policy.evaluate("vacuum_analyze", confidence=95, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["ok"] is True
    assert res["locked"] is False
    assert res["route"] == policy.L2
    assert res["engine"] == policy.ENGINE_EVAL
    assert res["ceiling_requested"] == policy.L2
    assert res["ceiling_effective"] == policy.L2
    assert res["degraded"] == []
    c = res["checks"]
    assert c["is_known_action"] is True
    assert c["is_black_action"] is False
    assert c["action_support_l2"] is True
    assert c["cfg_complete"] is True
    assert c["emergency_lock_on"] is False
    assert c["is_circuit_tripped"] is False
    assert c["is_maintain_window"] is True
    assert c["time_ok_for_l2"] is True
    assert c["conf_ok_l2"] is True
    assert c["hour_local"] == HOUR_MAINTAIN
    assert c["maintain_override"] is False
    assert res["meta"] == {"allow_l2": True, "max_autonomy": "L2",
                           "registered": True, "risk": "low"}
    assert pairs("vacuum_analyze") == [(policy.EVENT_POLICY, "correct")]


@needs_opa
def test_peak_window_downgrades_l2_to_l1(env):
    """同一动作同一置信分, 只改小时数: 高峰窗内不许自动执行。"""
    res = policy.evaluate("vacuum_analyze", confidence=95, hour=HOUR_PEAK)
    assert_shape(res)
    assert res["ok"] is True
    assert res["route"] == policy.L1
    assert res["checks"]["is_peak_window"] is True
    assert res["checks"]["is_maintain_window"] is False
    assert res["checks"]["time_ok_for_l2"] is False
    assert res["ceiling_effective"] == policy.L2


@needs_opa
def test_maintain_override_allows_l2_outside_window(env):
    """override 是应急逃生口, 但必须**回显**进 checks: 审计要能看出这次自动执行
    是拿人工放行换来的, 而不是窗口本来就开着。"""
    res = policy.evaluate("vacuum_analyze", confidence=95, hour=HOUR_PEAK,
                          is_maintain_override=True)
    assert_shape(res)
    assert res["route"] == policy.L2
    assert res["checks"]["maintain_override"] is True
    assert res["checks"]["is_maintain_window"] is False
    assert res["checks"]["time_ok_for_l2"] is True


@needs_opa
def test_blacklist_action_never_escalates_and_is_denied(env):
    """黑名单动作: 置信分再高、窗口再对也恒 L0, 且以 correct 记为"策略正常拦下"。"""
    res = policy.evaluate("drop_table", confidence=100, hour=HOUR_MAINTAIN,
                          is_maintain_override=True)
    assert_shape(res)
    assert res["route"] == policy.L0
    assert res["ok"] is True
    assert res["locked"] is False
    assert res["checks"]["is_black_action"] is True
    assert res["checks"]["is_known_action"] is True
    assert res["checks"]["action_support_l2"] is False
    assert res["meta"]["risk"] == "black"
    assert res["meta"]["max_autonomy"] == policy.L0
    assert pairs("drop_table") == [(policy.EVENT_POLICY_DENY, "correct")]


@needs_opa
def test_unregistered_action_is_denied_with_unregistered_meta(env):
    """未登记动作走 rego 的 meta_view(default), risk 是 "unregistered" 而不是
    Python 兜底的 "black" —— 两条路径取值不同, 混用会让排障看错方向。"""
    res = policy.evaluate("wipe_everything", confidence=100, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["route"] == policy.L0
    assert res["checks"]["is_known_action"] is False
    assert res["meta"]["registered"] is False
    assert res["meta"]["risk"] == "unregistered"
    assert pairs("wipe_everything") == [(policy.EVENT_POLICY_DENY, "correct")]


@needs_opa
def test_medium_risk_action_capped_at_l1(env):
    """allow_l2=false ⇒ 即使窗口与置信分都满足, 也进不了自动执行通道。"""
    res = policy.evaluate("pg_backup_dump", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["route"] == policy.L1
    assert res["checks"]["action_support_l2"] is False
    assert res["meta"] == {"allow_l2": False, "max_autonomy": "L1",
                           "registered": True, "risk": "medium"}


@needs_opa
def test_high_risk_action_capped_at_l1(env):
    """删索引(蓝本 BUG#6 的清理动作)risk=high ⇒ 永不自动执行, 最高 L1 人工审批。"""
    res = policy.evaluate("drop_index_invalid", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["route"] == policy.L1
    assert res["meta"]["risk"] == "high"
    assert res["meta"]["allow_l2"] is False


@needs_opa
def test_ceiling_l1_caps_route_even_when_l2_conditions_met(env):
    """天花板是"只能降不能升"的钳制: 查 l1 包就不可能回 L2。"""
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN,
                          ceiling=policy.L1)
    assert_shape(res)
    assert res["ceiling_requested"] == policy.L1
    assert res["ceiling_effective"] == policy.L1
    assert res["route"] == policy.L1
    assert res["engine"] == policy.ENGINE_EVAL


@needs_opa
def test_low_confidence_blocks_escalation(env):
    res = policy.evaluate("vacuum_analyze", confidence=10, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["route"] != policy.L2
    assert res["checks"]["conf_ok_l2"] is False
    assert res["checks"]["conf_ok_l1"] is False
    assert res["checks"]["confidence"] == 10


@needs_opa
def test_hour_defaults_to_tz_shifted_local_now(env, monkeypatch):
    """不传 hour 时用 local_now(): UTC 18:30 + 8 ⇒ 本地 2 点 ⇒ 落进维护窗。"""
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "8")
    res = policy.evaluate("vacuum_analyze", confidence=95,
                          now=datetime(2026, 1, 1, 18, 30))
    assert_shape(res)
    assert res["tz_offset_hours"] == 8.0
    assert res["hour_local"] == 2
    assert res["checks"]["hour_local"] == 2
    assert res["route"] == policy.L2


@needs_opa
def test_tz_offset_is_echoed_by_rego(env, monkeypatch):
    """tz 回显不一致会进 degraded: 注入的时区与 rego 实际用的必须同一个。"""
    monkeypatch.setenv(policy._ENV_TZ_OFFSET, "-3")
    res = policy.evaluate("vacuum_analyze", confidence=95, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["tz_offset_hours"] == -3.0
    assert not any("tz_offset_hours" in n for n in res["degraded"])


@needs_opa
def test_action_key_is_normalized_and_echoed(env):
    """前后空白与超长键在入口就被规整, rego 回显必须与规整后的值一致。"""
    res = policy.evaluate("  vacuum_analyze  ", confidence=95, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["action_key"] == "vacuum_analyze"
    assert res["route"] == policy.L2
    assert not any("action_key" in n for n in res["degraded"])


@needs_opa
def test_empty_action_key_becomes_none(env):
    """红线③: 空动作键回显 "none"(与 rego 的 echo_action_key 同口径), 不是空串。"""
    res = policy.evaluate("   ", confidence=95, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["action_key"] == policy.UNKNOWN_ACTION_KEY
    assert res["route"] == policy.L0
    assert res["checks"]["is_known_action"] is False


# =============================================================== 数值规整
@needs_opa
def test_unparseable_confidence_is_none_not_zero(env):
    """"没给置信分"必须与"给了 0 分"可区分: 前者是 None(依据缺失 ⇒ 降级),
    后者是 0.0(依据存在但很低)。压成 0 会让 degraded 为空, 于是台账谎报 correct。"""
    res = policy.evaluate("vacuum_analyze", confidence="很高", hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["checks"]["confidence"] is None
    assert res["degraded"]
    assert res["route"] != policy.L2


@needs_opa
def test_out_of_range_confidence_is_clamped_with_note(env):
    res = policy.evaluate("vacuum_analyze", confidence=500, hour=HOUR_MAINTAIN)
    assert res["checks"]["confidence"] == 100
    assert any("越界" in n for n in res["degraded"])
    low = policy.evaluate("clean_pg_log", confidence=-20, hour=HOUR_MAINTAIN)
    assert low["checks"]["confidence"] == 0
    assert any("越界" in n for n in low["degraded"])


@needs_opa
def test_explicit_negative_fail_count_trips_circuit(env):
    """-1 是"计数不可信"的哨兵值, rego 侧 `>= 0` 不成立 ⇒ 判已熔断。"""
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN,
                          recent_fail_count=-1)
    assert_shape(res)
    assert res["checks"]["recent_fail_count"] == -1
    assert res["checks"]["is_circuit_tripped"] is True
    # 熔断是决策链第 6 级: 关掉的是 **L2 自动通道**, 不是整条链路。
    # rego 的落点是降级 L1 人工审批(autonomy_dial_l2.rego L83-90)—— 比 L0
    # 严格性稍低但仍不自动执行, 且保留了"这活该有人看"的信号。
    assert res["route"] == policy.L1
    assert res["route"] != policy.L2
    assert "熔断" in res["route_reason"]


@needs_opa
def test_real_execute_failures_trip_circuit(env):
    """熔断计数来自真台账(3 条 execute/incorrect ⇒ 达到播种阈值 max_consec_fail=3)。

    这条同时反证蓝本 BUG#1: 那边统计 SQL 的 `INTERVAL '%s minutes'` 占位符失效
    ⇒ 计数恒 0 ⇒ 熔断形同虚设。这里若计数失效, route 会是 L2 而不是 L1。
    """
    for _ in range(3):
        store.ledger(store.EVENT_EXECUTE, "incorrect", "vacuum_analyze", "", "boom")
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["checks"]["recent_fail_count"] == 3
    assert res["checks"]["is_circuit_tripped"] is True
    assert res["route"] == policy.L1
    assert "熔断" in res["route_reason"]


@needs_opa
def test_circuit_count_is_scoped_per_action(env):
    """别的动作连挂三次不该熔断这个动作(否则一次全局故障会锁死整条自治面)。"""
    for _ in range(3):
        store.ledger(store.EVENT_EXECUTE, "incorrect", "clean_pg_log", "", "boom")
    res = policy.evaluate("vacuum_analyze", confidence=95, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["checks"]["recent_fail_count"] == 0
    assert res["checks"]["is_circuit_tripped"] is False
    assert res["route"] == policy.L2


@needs_opa
def test_fail_count_query_exception_degrades_loudly(env, monkeypatch):
    """查询抛异常 ⇒ 计数按 -1 送 rego(判已熔断)且进 degraded。
    绝不"查不到就当 0 次失败"—— 那正是熔断静默失效的形态。"""
    def boom(**kwargs):
        raise RuntimeError("db gone")

    monkeypatch.setattr(store, "recent_fail_count", boom)
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["checks"]["recent_fail_count"] == -1
    assert res["checks"]["is_circuit_tripped"] is True
    assert res["route"] == policy.L1
    assert any("熔断计数查询异常" in n for n in res["degraded"])


@needs_opa
def test_fail_count_untrustworthy_result_degrades(env, monkeypatch):
    """返回 ok=False(库不可用)同样按 -1 处理, 与抛异常同口径。"""
    monkeypatch.setattr(store, "recent_fail_count",
                        lambda **kw: {"ok": False, "count": 0, "error": "no table"})
    res = policy.evaluate("vacuum_analyze", confidence=99, hour=HOUR_MAINTAIN)
    assert res["checks"]["recent_fail_count"] == -1
    assert res["checks"]["is_circuit_tripped"] is True
    assert any("熔断计数不可信" in n for n in res["degraded"])


# =============================================================== 目录与派生视图
@needs_opa
def test_catalog_reads_fourteen_actions_from_rego(env):
    """14 = rego action_meta 的 9 个通用动作 + Planner PLAYBOOK 的 5 个。

    这个数必须与 `policy/autonomy_shared.rego` 的 action_meta 条目数逐字相等:
    PLAYBOOK 的动作若没进 rego, `is_known_action` 恒 false ⇒ risk_of 恒 black
    ⇒ 整条自治链路恒 deny。计数断言就是这条契约的看门狗。
    """
    cat = policy.catalog()
    assert cat["ok"] is True
    assert cat["count"] == 14
    assert cat["engine"] == policy.ENGINE_EVAL
    assert cat["degraded"] == []
    assert set(cat) == {"ok", "actions", "count", "engine", "degraded",
                        "elapsed_ms", "checked_at"}
    assert cat["actions"]["vacuum_analyze"] == {
        "allow_l2": True, "max_autonomy": "L2", "risk": "low"}


@needs_opa
def test_catalog_not_ok_when_engine_off(env, monkeypatch):
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_OFF)
    cat = policy.catalog()
    assert cat["ok"] is False
    assert cat["count"] == 0
    assert cat["actions"] == {}
    assert cat["engine"] == policy.ENGINE_NONE
    assert policy.REASON_MODE_OFF in cat["degraded"]
    assert pairs("catalog") == [(policy.EVENT_OPA, "incorrect")]


@needs_opa
def test_catalog_truncates_beyond_max(env, monkeypatch):
    """目录条目数设上限: 策略文件被塞进几百个动作时, 观测面不该被撑爆。"""
    monkeypatch.setattr(policy, "MAX_CATALOG_ACTIONS", 2)
    cat = policy.catalog()
    assert cat["ok"] is True
    assert cat["count"] == 2
    assert sorted(cat["actions"]) == ["alter_role", "cache_hit_review"]
    assert any("截断" in n for n in cat["degraded"])


@needs_opa
def test_derived_blacklist_equals_rego_blacklist(env):
    """蓝本 BUG#2 的修法: 两侧同源 ⇒ 交叉校验必须逐字相等。"""
    cat = policy.catalog()
    py_black = policy.blacklist(cat)
    rego_black, notes = policy._rego_blacklist(policy.MODE_EVAL)
    assert notes == []
    assert rego_black == py_black
    assert py_black == ["alter_role", "delete_data", "drop_table"]


@needs_opa
def test_rego_blacklist_unavailable_when_off(env):
    rego_black, notes = policy._rego_blacklist(policy.MODE_OFF)
    assert rego_black is None
    assert notes == [policy.REASON_MODE_OFF]


@needs_opa
def test_risk_and_autonomy_boundaries(env):
    cat = policy.catalog()
    assert policy.risk_of("vacuum_analyze", cat) == ("low", True)
    assert policy.risk_of("drop_index_invalid", cat) == ("high", True)
    assert policy.risk_of("drop_table", cat) == ("black", True)
    # 未登记 ⇒ ("black", False): Python 侧把未知动作当最高风险, 于是
    # is_blacklisted 对一切没在 rego 里登记过的动作都返回 True。
    assert policy.risk_of("not_registered", cat) == ("black", False)
    assert policy.is_blacklisted("not_registered", cat) is True
    assert policy.is_blacklisted("drop_table", cat) is True
    assert policy.is_blacklisted("vacuum_analyze", cat) is False
    assert policy.max_autonomy("vacuum_analyze", cat) == policy.L2
    assert policy.max_autonomy("pg_backup_dump", cat) == policy.L1
    assert policy.max_autonomy("drop_table", cat) == policy.L0
    assert policy.max_autonomy("not_registered", cat) == policy.L0


@needs_opa
def test_known_actions_sorted_and_stable(env):
    acts = policy.known_actions()
    assert acts == sorted(acts)
    assert len(acts) == 14
    assert acts == policy.known_actions()


@needs_opa
def test_derived_views_requery_when_given_bad_catalog(env):
    """传入非法 cat 时静默重查一次(quiet=True)而不是抛 KeyError:
    调用方拿着旧结果来问不该 500, 但也**不能**因此返回宽松值。"""
    assert policy.risk_of("drop_table", {"actions": "not-a-dict"}) == ("black", True)
    assert policy.max_autonomy("drop_table", {}) == policy.L0
    assert policy.is_blacklisted("vacuum_analyze", None) is False


# =============================================================== 台账信噪比
@needs_opa
def test_clean_l1_path_writes_no_ledger(env):
    """L1 且依据完整 ⇒ 不写台账。每次巡检都刷一条会让真故障被淹掉。"""
    res = policy.evaluate("pg_backup_dump", confidence=99, hour=HOUR_MAINTAIN)
    assert_shape(res)
    assert res["route"] == policy.L1
    assert res["degraded"] == []
    assert decisions("pg_backup_dump") == []


@needs_opa
def test_degraded_success_path_ledgers_unknown_not_correct(env, monkeypatch):
    """结论可用但依据不完整 ⇒ verdict=unknown。硬规则强制项③: 门禁无法验证时
    只记 unknown, 绝不谎报 correct。"""
    res = policy.evaluate("vacuum_analyze", confidence="很高", hour=HOUR_MAINTAIN)
    assert res["degraded"]
    assert pairs("vacuum_analyze") == [(policy.EVENT_POLICY, "unknown")]
    assert "降级" in decisions("vacuum_analyze")[0]["detail"]


@needs_opa
def test_at_most_one_ledger_row_per_evaluation(env):
    """成功侧至多一条: L2 分支与 policy_deny 分支互斥, 不会一次决策留两行。"""
    for key, conf, hour in (("vacuum_analyze", 95, HOUR_MAINTAIN),
                            ("drop_table", 100, HOUR_MAINTAIN),
                            ("pg_backup_dump", 99, HOUR_MAINTAIN)):
        policy.evaluate(key, confidence=conf, hour=hour)
        assert len(decisions(key)) <= 1


# =============================================================== 观测面
@needs_opa
def test_status_is_ok_with_real_engine(env):
    st = policy.status()
    assert st["ok"] is True
    assert st["engine_available"] is True
    assert st["mode"] == policy.MODE_EVAL
    assert st["opa_binary_found"] is True
    assert st["catalog_ok"] is True
    assert st["catalog_count"] == 14
    assert st["blacklist_consistent"] is True
    assert st["blacklist"] == ["alter_role", "delete_data", "drop_table"]
    assert st["locked"] is False
    assert st["lock_reason"] == policy.LOCK_NONE
    assert st["degraded"] == []
    assert st["config_degraded"] == []
    assert len(st["rego_files"]) == 3
    assert st["tz_offset_hours"] == policy.DEFAULT_TZ_OFFSET
    assert 0 <= st["hour_local"] < 24
    assert st["timeout_seconds"] == policy.DEFAULT_TIMEOUT
    assert set(st["config"]) == set(policy.CONFIG_KNOBS)
    assert st["config"]["emergency_lock"] is False


@needs_opa
def test_status_never_echoes_absolute_paths_or_credentials(env, monkeypatch):
    """红线①/硬规则⑩: 观测面只给文件名与目录名, 绝对路径进日志不进前端。"""
    monkeypatch.setenv(policy._ENV_OPA_URL, "https://ops:s3cret@opa.internal:8181/v1")
    st = policy.status()
    assert st["opa_binary_name"] == REAL_OPA.name
    assert st["policy_dir"] == policy.POLICY_DIRNAME
    assert st["opa_url_masked"] == "https://opa.internal:8181"
    flat = json.dumps(st, ensure_ascii=False).replace("\\\\", "\\")
    assert str(REAL_OPA.parent) not in flat
    assert str(env) not in flat
    assert "s3cret" not in flat


@needs_opa
def test_status_locked_when_emergency_lock_on(env):
    """紧急锁开着 ⇒ ok=False。那不是故障, 但确实"不能自动执行", 观测面按同一
    语义收口, 由 locked/lock_reason 区分成因。"""
    set_knob("emergency_lock", "true")
    st = policy.status()
    assert st["ok"] is False
    assert st["locked"] is True
    assert st["lock_reason"] == policy.LOCK_EMERGENCY
    assert st["config"]["emergency_lock"] is True


@needs_opa
def test_status_reports_no_engine_when_off(env, monkeypatch):
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_OFF)
    st = policy.status()
    assert st["mode"] == policy.MODE_OFF
    assert st["engine_available"] is False
    assert st["ok"] is False
    assert st["catalog_ok"] is False
    assert st["blacklist_consistent"] is False
    assert policy.REASON_MODE_OFF in st["degraded"]


@needs_opa
def test_status_flags_missing_binary_in_eval_mode(env, monkeypatch):
    monkeypatch.setenv(policy._ENV_OPA_BIN, str(env / "missing-opa.exe"))
    monkeypatch.setenv("PATH", str(env))
    st = policy.status()
    assert st["opa_binary_found"] is False
    assert st["opa_binary_name"] == "opa"
    assert st["engine_available"] is False
    assert st["ok"] is False
    assert any("OPA 二进制未找到" in n for n in st["degraded"])


@needs_opa
def test_status_flags_blacklist_inconsistency(env, monkeypatch):
    """只改一侧(派生逻辑)让两个黑名单不等 ⇒ ok=False。它抓的是"半改"。"""
    monkeypatch.setattr(policy, "blacklist", lambda cat=None: ["drop_table"])
    st = policy.status()
    assert st["blacklist_consistent"] is False
    assert st["ok"] is False
    assert any("黑名单交叉校验未通过" in n for n in st["degraded"])


@needs_opa
def test_status_flags_missing_policy_dir(env, monkeypatch):
    monkeypatch.setenv(policy._ENV_POLICY_DIR, str(env / "no-such-dir"))
    st = policy.status()
    assert st["ok"] is False
    assert st["rego_files"] == []
    assert st["catalog_ok"] is False
    assert any("策略目录不存在" in n for n in st["degraded"])


def test_build_config_seeds_all_nine_knobs(env):
    """播种的 8 个旋钮 + 本模块单点定义的 fail_window_minutes ⇒ 9 项齐全。

    fail_window_minutes 由本模块注入而不是存表: 分成两处定义就会重演蓝本
    BUG#2(两份黑名单改一处忘一处), 症状是"理由说 30 分钟, 实际统计 60 分钟"。
    """
    config, degraded, locked, lock_reason = policy.build_config()
    assert degraded == []
    assert locked is False
    assert lock_reason == policy.LOCK_NONE
    assert set(config) == set(policy.CONFIG_KNOBS)
    assert config["fail_window_minutes"] == policy.FAIL_WINDOW_MINUTES
    assert config["emergency_lock"] is False
    assert config["l1_confidence_min"] == 70
    assert config["l2_confidence_min"] == 80
    assert config["max_consec_fail"] == 3
    assert config["maintain_hour_start"] == 2
    assert config["maintain_hour_end"] == 4
    assert config["peak_hour_start"] == 9
    assert config["peak_hour_end"] == 21


def test_build_config_locks_on_emergency(env):
    set_knob("emergency_lock", "true")
    config, degraded, locked, lock_reason = policy.build_config()
    assert locked is True
    assert lock_reason == policy.LOCK_EMERGENCY
    assert config["emergency_lock"] is True


def test_build_config_untrusted_on_garbage_knob(env):
    """旋钮值不可解析 ⇒ 判不可信(而不是"用默认值继续跑"): 阈值静默回落
    等于把人工配置的意图悄悄改掉, 属红线②。"""
    set_knob("l2_confidence_min", "八十")
    config, degraded, locked, lock_reason = policy.build_config()
    assert locked is True
    assert lock_reason == policy.LOCK_CFG_UNTRUSTED
    assert degraded
    # 不可解析的旋钮**不会**被留成 None: store 侧回填默认值并把降级原因显式写进
    # degraded(source=coerced)。断言留 None 会误伤"值被兜底"这个正确行为 ——
    # 真正判"不可信"的是 complete=False ⇒ locked=True, 不是这个键本身。
    assert config["l2_confidence_min"] == 80
    assert any("l2_confidence_min" in d for d in degraded)
