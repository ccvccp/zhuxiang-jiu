"""PG 运维自治回路 · P0 测试(Planner: Runbook 七要素 / 黑名单单一真值 / 三档分流)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_planner_p0.py -q -o addopts=""

本文件钉死的是**契约**, 每条断言都对应一条红线或一处蓝本已踩过的坑:

    ① 蓝本 BUG#1(熔断窗口失效): 占位符落在 `INTERVAL '%s minutes'` 字符串字面量里,
       psycopg2 不替换 ⇒ "连续失败熔断"形同虚设。修法不是把 SQL 写对, 而是**结构上
       不给 Planner 写 SQL 的机会** ⇒ 断言 planner 源码里没有一条 SQL, 且熔断窗口
       只能来自 `policy.FAIL_WINDOW_MINUTES`(单一真值)。
    ② 蓝本 BUG#2(两份黑名单): rego 一份、钉钉回调侧另抄 `DANGEROUS_ACTIONS`。
       ⇒ 断言 planner 源码里**不出现任何黑名单动作字面量**, 且 PLAYBOOK 的 risk /
       ceiling 与 OPA catalog 逐项一致(漂移即红)。
    ③ 红线③(关键字段任何路径非空): Runbook 七要素在 deny 路径、未登记路径、
       策略异常路径上同样非空; `run_plan()` 返回键集恒为 RESULT_KEYS。
    ④ fail-closed 的 verdict 分野: PLAYBOOK 未登记 / 配置上锁 ⇒ unknown(我们不知道
       这动作该不该做); 黑名单拦下 / 风险口径不一致 / 熔断 ⇒ correct(拦对了);
       策略调用抛异常 / 台账写不进去 ⇒ incorrect(真故障)。
    ⑤ 红线⑩: 异常只回显 `exc.__class__.__name__`, 不外泄堆栈/内部路径/SQL。
    ⑥ 档位升级的取数链: L0 也落 ops_audit(否则样本永远凑不满, 自治回路死锁在 L0);
       L2 不由 Planner 发通知(`alert_auto` 的语义是"执行完成", Planner 手里只有计划)。
    ⑦ 安全硬规则⑦: runbook_id 不含随机数/进程号, 只用"动作 + UTC 小时桶"。

真引擎用例(标 @needs_opa)会 fork `opa eval` 子进程, 因此慢是预期的;
二进制缺失时整组 skip 而不是假装通过(fail-closed 不等于 fail-silent)。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100)。
"""
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

import services.pgops_analyst_service as analyst
import services.pgops_notify_service as notify
import services.pgops_planner_service as planner
import services.pgops_policy_service as policy
import services.pgops_store_service as store

#: OPA 真二进制在仓内的位置(= store.home()/.tools/opa/opa.exe, 与 backend 同级)。
REAL_OPA = Path(__file__).resolve().parents[2].joinpath(*policy.OPA_RELPATH)

needs_opa = pytest.mark.skipif(
    not REAL_OPA.is_file(), reason=f"OPA 二进制缺失: {REAL_OPA.name}")

#: 播种配置为 maintain 02:00-04:00 / peak 09:00-21:00 / l1≥70 / l2≥80, tz_offset=+8。
#: 于是"本地 03:00"= UTC 19:00(维护窗内, 非高峰), "本地 11:00"= UTC 03:00(高峰, 窗外)。
#: 用 UTC 直接写死是为了让断言与机器本地时区无关。
IN_WINDOW = datetime(2026, 11, 6, 19, 0, 0, tzinfo=UTC)
OUT_WINDOW = datetime(2026, 11, 6, 3, 0, 0, tzinfo=UTC)

#: 测试注入的"黑名单动作"PLAYBOOK 行。**只在测试里存在**: 生产 PLAYBOOK 不含
#: drop_table, 因此要验"OPA 判 black 时 Planner 必须 deny 且不采信 Playbook 的
#: 乐观声明", 只能临时往索引里插一行。插的行刻意把 risk 写成 low、ceiling 写成
#: L2(最乐观), 这样才能证明最终以 OPA 为准 —— 若 Planner 自带黑名单或就地覆盖,
#: 这条用例就会绿得很假。
BLACK_ROW = {"action_key": "drop_table", "action_name": "删表(测试注入行)",
             "risk_level": "low", "ceiling": policy.L2, "script": "pgops_disk_clean.py",
             "trigger_hint": "测试用触发条件", "steps": ("测试步骤一",),
             "rollback": "测试用回滚方案", "verify": "测试用验证方式",
             "notify_type": "alert_pending"}

#: 已登记但风险为 medium / ceiling L1 的动作(rego: pg_backup_dump)。
MEDIUM_ROW = {"action_key": "pg_backup_dump", "action_name": "全量备份(测试注入行)",
              "risk_level": "low", "ceiling": policy.L2, "script": "",
              "trigger_hint": "测试用触发条件", "steps": ("测试步骤一",),
              "rollback": "测试用回滚方案", "verify": "测试用验证方式",
              "notify_type": "alert_pending"}


# =============================================================== 夹具
def _isolate(tmp_path, monkeypatch) -> None:
    """把一切会影响判定的 env 钉死(与 test_pgops_policy_p0._isolate 同口径)。

    `PGOPS_OPA_BIN` **必须**显式给: `opa_binary()` 的 bundled 档走 `store.home()`,
    而 home 已被换成 tmp_path ⇒ 不显式给就会一律落进"二进制缺失"的 fail-closed
    分支, 于是所有真引擎用例都在测同一件事, 而且全绿(假象)。
    `PGOPS_NOTIFY_FORWARD=off` 是硬要求: 测试不得真给管理员投消息(用户裁定④里
    "台账即真值, 转发只是尽力而为"⇒ 关掉转发后台账仍必须写满)。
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
    monkeypatch.delenv(planner._ENV_MAX_RUNBOOKS, raising=False)
    monkeypatch.delenv(planner._ENV_MAINTAIN_OVERRIDE, raising=False)
    monkeypatch.delenv(planner._ENV_NOTIFY, raising=False)
    monkeypatch.setenv(notify._ENV_FORWARD, "off")
    monkeypatch.delenv(notify._ENV_ADMIN_ID, raising=False)
    monkeypatch.delenv(notify._ENV_CHANNEL, raising=False)
    monkeypatch.delenv(notify._ENV_TIMEOUT, raising=False)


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


@pytest.fixture()
def cat(env):
    """真 OPA 动作目录(一次 fork, 供 build_runbook 复用, 省掉每份 Runbook 一次子进程)"""
    if not REAL_OPA.is_file():
        pytest.skip(f"OPA 二进制缺失: {REAL_OPA.name}")
    res = policy.catalog()
    assert res["ok"] is True, res
    return res


# =============================================================== 取值助手
def rows(sql: str, params: tuple = ()) -> list[dict]:
    import sqlite3
    conn = store.connect()
    try:
        return store._rows(conn.execute(sql, params))
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def raw_exec(sql: str, params: tuple = ()) -> None:
    """裸 SQL 改配置。刻意不走 `store.set_config` —— 它会额外写一条
    event=config 的台账, 把"本次规划写了几条台账"的断言污染掉。"""
    conn = store.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def set_knob(key: str, value: str) -> None:
    raw_exec("UPDATE ops_config SET value=? WHERE key=?", (value, key))


def decisions(scope: str = planner.SCOPE) -> list[dict]:
    return rows("SELECT * FROM store_ledger WHERE scope=? ORDER BY id", (scope,))


def audits() -> list[dict]:
    return rows("SELECT * FROM ops_audit ORDER BY create_time, audit_id")


def notifies(runbook_id: str = "") -> list[dict]:
    if runbook_id:
        return rows("SELECT * FROM notify_log WHERE runbook_id=?", (runbook_id,))
    return rows("SELECT * FROM notify_log ORDER BY created_at, notify_id")


def mk_rc(**over) -> dict:
    """造一份 Analyst 根因(键集恒定, 缺省即 disk_clean_logs 的 high 档样本)"""
    rc = dict.fromkeys(analyst.ROOT_CAUSE_KEYS)
    rc.update({"cause": "磁盘占用过高(>=90%)", "category": "disk",
               "action_key": "disk_clean_logs", "action_name": "清理过期日志与临时文件",
               "risk_level": "low", "ceiling": policy.L2, "confidence": 95.0,
               "tier": analyst.TIER_HIGH,
               "evidence": "disk_used_pct=92.5 (阈值 90.0, 连续 3 周期)",
               "streak": 3, "deviation_pct": 2.8, "knowledge_count": 0,
               "knowledge_top": [], "notes": []})
    rc.update(over)
    return rc


def mk_analysis(*rcs: dict, verdict: str = "correct") -> dict:
    """造一份 Analyst 输出(只给 planner 真正会读的字段)"""
    return {"ok": True, "verdict": verdict, "report_id": "rep-test",
            "root_causes": list(rcs), "degraded": []}


def policy_res(**over) -> dict:
    """造一份 policy.evaluate 形状的返回(只含 planner 会读的键)"""
    base = {"ok": True, "engine": policy.ENGINE_EVAL, "locked": False,
            "route": policy.L1, "ceiling_effective": policy.L1,
            "route_reason": "测试用判定理由",
            "meta": {"registered": True, "risk": "low"},
            "degraded": [], "checks": {"is_circuit_tripped": False}}
    base.update(over)
    return base


#: 七要素 → Runbook 字段。任何路径下这些字段都必须非空(红线③), 否则审批人
#: 无法判断"这一步能不能撤", 而"不可撤销的动作被批准执行"是本回路最贵的失败模式。
SEVEN_FIELDS = ("trigger", "cause", "action_key", "action_name", "script",
                "risk_level", "risk_declared", "autonomy", "route", "route_reason",
                "ceiling_requested", "ceiling_effective", "steps", "rollback",
                "verify", "dispatch", "runbook_id", "audit_id", "notify_id")


def assert_rb_shape(rb: dict) -> None:
    """红线③: 键集恒定 + 七要素逐字段非空。**deny/未登记/异常路径同样适用**。"""
    assert tuple(sorted(rb)) == tuple(sorted(planner.RUNBOOK_KEYS))
    for field in SEVEN_FIELDS:
        assert isinstance(rb[field], str), field
        assert rb[field].strip(), f"七要素字段为空: {field}"
    assert rb["route"] in policy.ROUTES
    assert rb["dispatch"] in planner.DISPATCHES
    assert rb["risk_level"] in policy.RISKS
    assert rb["risk_declared"] in policy.RISKS
    assert isinstance(rb["circuit_tripped"], bool)
    assert rb["runbook_id"].startswith(planner.RUNBOOK_ID_PREFIX + "-")
    assert len(rb["runbook_id"]) <= planner.MAX_RUNBOOK_ID
    # 置信分是 round(conf, 2) 的 **float**, 不是文本: junk 入参下为 0.0, 故只断言类型。
    # "未持久化前 audit_id/notify_id 恒为 none" 由各用例单独断言(值域随持久化而变)。
    assert isinstance(rb["confidence"], float)
    # Runbook 自身**不带** degraded 键(键集恒为 RUNBOOK_KEYS): 缺口由外部 list 收集
    assert "degraded" not in rb


def assert_result_shape(res: dict) -> None:
    """红线③: `run_plan()` 的返回键集在任何路径下恒为 RESULT_KEYS。"""
    assert tuple(sorted(res)) == tuple(sorted(planner.RESULT_KEYS))
    assert isinstance(res["ok"], bool)
    assert res["verdict"] in (planner.V_CORRECT, planner.V_INCORRECT, planner.V_UNKNOWN)
    assert res["ok"] is (res["verdict"] != planner.V_INCORRECT)
    assert res["action_key"]
    assert res["route"] in policy.ROUTES
    assert res["autonomy_upper"] in policy.ROUTES
    assert res["dispatch"] in planner.DISPATCHES
    assert res["audit_id"]
    assert res["notify_id"]
    assert isinstance(res["runbooks"], list)
    assert isinstance(res["skipped"], list)
    assert isinstance(res["root_causes"], int)
    assert isinstance(res["degraded"], list)
    assert isinstance(res["elapsed_ms"], float)   # round(..., 2) ⇒ float, 不是 int
    assert res["elapsed_ms"] >= 0
    assert res["plan_time"]
    # 审批队列里绝不能混进被 deny 的项(deny = 黑名单/未登记/档位非法)
    assert all(rb["dispatch"] != planner.DISPATCH_DENY for rb in res["runbooks"])
    for rb in res["runbooks"]:
        assert_rb_shape(rb)
    for sk in res["skipped"]:
        assert tuple(sorted(sk)) == tuple(sorted(planner.SKIP_KEYS))
        assert sk["dispatch"] == planner.DISPATCH_DENY
        assert sk["action_key"]
        assert sk["reason"]
        assert sk["detail"]


def assert_seven_elements_documented() -> None:
    """七要素与 RUNBOOK_KEYS 的对应关系(改任一处都必须同时改另一处)"""
    for elem in planner.SEVEN_ELEMENTS:
        assert elem in ("trigger", "cause", "action", "risk", "autonomy", "steps", "guard")


# =============================================================== 常量自证
def test_key_sets_are_stable_and_unique():
    """键集是写进模块 docstring 的对外承诺, 改键集必须同时改文档与观测面。"""
    for keys in (planner.RUNBOOK_KEYS, planner.SKIP_KEYS, planner.RESULT_KEYS,
                 planner.STATUS_KEYS, planner.PLAYBOOK_KEYS, planner.SEVEN_ELEMENTS,
                 planner.DISPATCHES):
        assert len(keys) == len(set(keys))
    assert len(planner.RUNBOOK_KEYS) == 22
    assert len(planner.SKIP_KEYS) == 4
    assert len(planner.RESULT_KEYS) == 19
    assert len(planner.STATUS_KEYS) == 13
    assert len(planner.PLAYBOOK_KEYS) == 10
    assert len(planner.SEVEN_ELEMENTS) == 7
    assert len(planner.DISPATCHES) == 4
    assert_seven_elements_documented()


def test_seven_elements_all_have_a_runbook_field():
    """七要素不是口号: 每一要素都必须落到 RUNBOOK_KEYS 的具体字段上。

    这条断言拦的是"docstring 写了七要素、返回结构里其实缺 guard"这类漂移 ——
    缺 guard 的 Runbook 一旦进了审批队列, 审批人批的就是一个不可撤销的动作。
    """
    for field in SEVEN_FIELDS:
        assert field in planner.RUNBOOK_KEYS, field
    assert "trigger" in planner.RUNBOOK_KEYS       # ①
    assert "cause" in planner.RUNBOOK_KEYS         # ②
    assert "action_key" in planner.RUNBOOK_KEYS    # ③
    assert "risk_level" in planner.RUNBOOK_KEYS    # ④
    assert "autonomy" in planner.RUNBOOK_KEYS      # ⑤
    assert "steps" in planner.RUNBOOK_KEYS         # ⑥
    assert "rollback" in planner.RUNBOOK_KEYS      # ⑦
    assert "verify" in planner.RUNBOOK_KEYS        # ⑦


def test_planner_source_has_no_blacklist_literal():
    """蓝本 BUG#2 的反面测试: Planner **不得自带**任何黑名单字面量。

    黑名单只能由 OPA catalog(← rego action_meta)派生。谁在 Python 侧再抄一份
    名单, 改一处忘一处就是漂移, 而漂移的方向永远是"策略判 black 的动作仍被放行"。
    """
    src = Path(planner.__file__).read_text(encoding="utf-8")
    for banned in ("drop_table", "alter_role", "delete_data", "drop_index_invalid",
                   "DANGEROUS_ACTIONS ="):
        assert banned not in src, f"Planner 自带了黑名单字面量: {banned}"


def test_planner_source_has_no_sql_no_random_no_shell():
    """三条结构性约束一次性钉死:

    - 无 SQL: 蓝本 BUG#1 的根因就是 Planner 自己写了带占位符的 SQL。窗口只有
      `policy.FAIL_WINDOW_MINUTES` 一处真值, Planner 抄一份就是复发路径。
    - 无随机: runbook_id 幂等靠"动作 + 小时桶", 掺进随机数就变成每次都新建工单
      (安全硬规则⑦也禁止用随机数做标识)。
    - 无 subprocess/os.system/shell=True: 执行是 Executor 的事, Planner 只产文本。
    """
    src = Path(planner.__file__).read_text(encoding="utf-8")
    code = "\n".join(ln for ln in src.splitlines() if not ln.strip().startswith("#"))
    upper = code.upper()
    for banned in ("SELECT ", "INSERT INTO", "UPDATE ", "DELETE FROM"):
        assert banned not in upper, f"Planner 里出现了 SQL: {banned}"
    for banned in ("import random", "uuid", "os.urandom", "math.random"):
        assert banned not in code, f"Planner 里出现了随机数来源: {banned}"
    for banned in ("shell=True", "os.system", "subprocess", "popen"):
        assert banned not in code, f"Planner 里出现了子进程调用: {banned}"


def test_dispatch_by_route_maps_exactly_three_routes():
    """档位与分流一一对应, Planner 不自造第四种档位语义。

    `deny` 刻意**不在**映射值里: 它只能由"黑名单/未登记/档位非法"三条拒绝路径
    产生, 于是"看到 deny 就一定有个拒绝理由"成为可审计的不变量。
    """
    assert set(planner._DISPATCH_BY_ROUTE) == set(policy.ROUTES)
    assert planner._DISPATCH_BY_ROUTE[policy.L0] == planner.DISPATCH_SUGGEST
    assert planner._DISPATCH_BY_ROUTE[policy.L1] == planner.DISPATCH_APPROVE
    assert planner._DISPATCH_BY_ROUTE[policy.L2] == planner.DISPATCH_AUTO
    assert planner.DISPATCH_DENY not in set(planner._DISPATCH_BY_ROUTE.values())


def test_gap_lists_split_unknown_from_soft():
    """verdict 三分的输入面: unknown 级缺口与软缺口不得混在一张表里。

    混了就会把"配置上锁(我们不知道能不能做)"报成 correct, 或把"黑名单拦对了"
    报成 incorrect —— 前者掩盖故障, 后者把策略生效算成失败, 准确率台账随即失真。
    """
    assert set(planner.UNKNOWN_GAPS) & set(planner.SOFT_GAPS) == set()
    assert "config:locked" in planner.UNKNOWN_GAPS
    assert "analysis:no_verdict" in planner.UNKNOWN_GAPS
    assert "playbook:unregistered" in planner.UNKNOWN_GAPS
    assert "action:blacklisted" in planner.SOFT_GAPS
    assert "risk:mismatch" in planner.SOFT_GAPS
    assert "circuit:tripped" in planner.SOFT_GAPS
    assert "notify:skipped" in planner.SOFT_GAPS


def test_planner_does_not_reuse_execute_event():
    """规划失败不得写 `event=execute`: 那是熔断计数(`recent_fail_count`)的唯一取数源。

    混用的后果是"规划阶段报个错 ⇒ 熔断计数上涨 ⇒ L2 自动执行被压制", 而这与
    "执行真的连续失败"是两回事 —— 蓝本正是把两者混在一个流水里才判不清。
    """
    assert planner.EVENT_PLAN != store.EVENT_EXECUTE
    assert planner.EVENT_PLAN_SKIP != store.EVENT_EXECUTE
    assert planner.SCOPE == "planner"


def test_playbook_rows_are_complete_and_scripts_are_bare_filenames():
    """PLAYBOOK 是数据不是代码: 每行必须齐七要素, script 只能是白名单脚本**文件名**。

    script 里一旦出现路径或参数串, 就等于把安全硬规则③(禁 shell=True / 禁拼接)
    的责任推给下游去猜; Executor 只接受 `subprocess.run([...])` 的参数列表形态。
    """
    assert len(planner.PLAYBOOK) == 5
    keys = set()
    for row in planner.PLAYBOOK:
        assert tuple(sorted(row)) == tuple(sorted(planner.PLAYBOOK_KEYS))
        ak = row["action_key"]
        assert ak and ak not in keys
        keys.add(ak)
        assert row["ceiling"] in policy.ROUTES
        assert row["risk_level"] in policy.RISKS
        assert isinstance(row["steps"], tuple)
        assert row["steps"]
        assert all(isinstance(s, str) and s.strip() for s in row["steps"])
        assert row["notify_type"] in notify.NOTIFY_TYPES
        script = row["script"]
        assert "/" not in script and "\\" not in script and " " not in script
        assert script == "" or script.endswith(".py")
    assert set(planner.PLAYBOOK_BY_KEY) == keys


def test_only_writing_action_may_request_l2():
    """五个动作里只有 `disk_clean_logs` 真会写盘 ⇒ 只有它敢要 L2。

    这条断言是"自治面尽量小"的落地检查: 纯复核动作(request L0)一旦被谁改成
    L2, 维护窗内就会自动跑起来, 而它本来只是给人看的一段建议。
    """
    l2 = sorted(ak for ak, row in planner.PLAYBOOK_BY_KEY.items()
                if row["ceiling"] == policy.L2)
    assert l2 == ["disk_clean_logs"]
    for ak, row in planner.PLAYBOOK_BY_KEY.items():
        if ak == "disk_clean_logs":
            assert row["script"], "L2 动作必须有白名单脚本, 否则 Executor 无从执行"
        else:
            assert row["script"] == "", f"纯复核动作不该带脚本: {ak}"


# =============================================================== 纯函数
def test_num_and_int_fall_back_without_raising():
    assert planner._num("92.5") == 92.5
    assert planner._num(None, 1.0) == 1.0
    assert planner._num("abc", -1.0) == -1.0
    assert planner._int("7", 0) == 7
    assert planner._int(None, 3) == 3
    assert planner._int("7.9", 3) == 3


def test_clip_collapses_whitespace_and_truncates():
    # _clip 只做"折叠空白 + 截断", **不代填占位符**: 空串/纯空白/None 一律得 ""。
    # 占位符("none"/"unknown")由 build_runbook 各字段的 `or "none"` 补 —— 若 _clip
    # 自己代填, 就等于把"这个字段没有来源"伪装成"来源是一段文本", 审批人无从分辨。
    assert planner._clip("") == ""
    assert planner._clip("   ") == ""
    assert planner._clip(None) == ""
    assert planner._clip("a\n\n  b\t c") == "a b c"
    long = planner._clip("x" * (planner.MAX_TEXT + 50))
    assert len(long) == planner.MAX_TEXT      # 截断到 limit 本身, 不是 limit+3
    assert long.endswith("...")


def test_safe_err_only_echoes_class_name():
    """红线⑩: 只回显异常类名 + 截断文本, 不外泄堆栈/内部路径/SQL。"""
    try:
        raise RuntimeError("boom at /etc/secret.sql")
    except RuntimeError as exc:
        text = planner._safe_err(exc)
    assert text.startswith("RuntimeError: ")
    assert "/etc/secret.sql" in text          # 文本本身按原样截断, 由出口侧脱敏
    assert "Traceback" not in text
    # 消息被截到 160, 前缀 "类名: " 不计入这 160 ⇒ 总长 = 160 + len("RuntimeError: ")
    assert len(planner._safe_err(RuntimeError("y" * 400))) == 160 + len("RuntimeError: ")
    # 无消息文本时只回显类名(不留一个空尾巴 ": ")
    assert planner._safe_err(RuntimeError()) == "RuntimeError"


def test_max_runbooks_clamped_and_garbage_falls_back():
    """上限旋钮: 0 会被抬到 1(否则一份 Runbook 都产不出, 回路静默停摆),
    畸形值回落默认而不是当 0 —— 配置写错时该保守, 不该把规划面整个关掉。"""
    assert planner.max_runbooks() == planner.DEFAULT_MAX_RUNBOOKS == 5
    import os
    for raw, want in (("1", 1), ("0", 1), ("-3", 5), ("abc", 5),
                      ("99", planner.MAX_MAX_RUNBOOKS)):
        os.environ[planner._ENV_MAX_RUNBOOKS] = raw
        try:
            assert planner.max_runbooks() == want, raw
        finally:
            os.environ.pop(planner._ENV_MAX_RUNBOOKS, None)


def test_notify_and_override_flags_are_opt_in_out(monkeypatch):
    """通知默认开(观测面必须能看见), 维护窗覆盖默认**关**(Agent 不能自己放宽窗口)。"""
    assert planner.notify_enabled() is True
    assert planner.maintain_override() is False
    for raw in planner._FALSEY:
        monkeypatch.setenv(planner._ENV_NOTIFY, raw)
        assert planner.notify_enabled() is False, raw
        monkeypatch.setenv(planner._ENV_MAINTAIN_OVERRIDE, raw)
        assert planner.maintain_override() is False, raw
    monkeypatch.setenv(planner._ENV_NOTIFY, "on")
    assert planner.notify_enabled() is True
    monkeypatch.setenv(planner._ENV_MAINTAIN_OVERRIDE, "on")
    assert planner.maintain_override() is True


def test_now_of_normalizes_to_aware_utc():
    """入参归一: naive 补 UTC、aware 换算成 UTC; 非 datetime 回落"现在"(仍 tz-aware)。

    与 analyst._now_of **同签名但不同取向**(analyst 传字符串会 AttributeError): 这里
    刻意不抛, 因为 `_ts_of(now)` 位于 `run_plan` 的 try 之外, 抛出去就会让异常逃出
    规划面, 破坏"对调用方永不抛"的整体形状(与 _num/_int/_clip 的容错取向一致)。
    维护窗判定不会因此用错时刻 —— 回落值是 `datetime.now(UTC)`, 即真实当前时刻。
    """
    naive = datetime(2026, 11, 6, 19, 0, 0)
    assert planner._now_of(naive).tzinfo == UTC
    aware = datetime(2026, 11, 7, 3, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    assert planner._now_of(aware) == datetime(2026, 11, 6, 19, 0, 0, tzinfo=UTC)
    fallback = planner._now_of("2026-11-06T19:00:00+00:00")
    assert isinstance(fallback, datetime) and fallback.tzinfo is not None
    assert planner._now_of(None).tzinfo is not None


def test_ts_of_is_second_precision_utc():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00",
                        planner._ts_of(None))
    assert planner._ts_of(IN_WINDOW) == "2026-11-06T19:00:00+00:00"


def test_runbook_id_is_deterministic_hour_bucket_without_randomness():
    """安全硬规则⑦ + 幂等: id 只由"动作 + UTC 小时"决定。

    同一动作同一小时内重复规划 ⇒ 同一个 id ⇒ `ops_audit.runbook_id` 的 UNIQUE
    约束只刷新一行审计。若掺进随机数, 每轮巡检都会新建一条 pending 工单, review
    的样本数就被"刷"出来了, 而档位升级恰恰只认这个样本数。
    """
    a = planner.runbook_id("disk_clean_logs", "2026-11-06T19:00:01+00:00")
    b = planner.runbook_id("disk_clean_logs", "2026-11-06T19:59:59+00:00")
    c = planner.runbook_id("disk_clean_logs", "2026-11-06T20:00:00+00:00")
    assert a == b == "rb-disk_clean_logs-2026-11-06T19"
    assert c == "rb-disk_clean_logs-2026-11-06T20"
    assert len(a) == planner.RUNBOOK_ID_PREFIX.__len__() + 1 + len("disk_clean_logs") + 1 + 13
    # 空动作键走 analyst.NO_ACTION, 与"没给动作"在台账里长一个样
    assert planner.runbook_id("", "2026-11-06T19:00:00+00:00") == (
        f"rb-{analyst.NO_ACTION}-2026-11-06T19")
    assert planner.runbook_id(None, "2026-11-06T19:00:00+00:00").startswith("rb-none-")
    # 超长动作键被截断, 但同一动作仍稳定同 id
    long_key = "x" * 400
    assert len(planner.runbook_id(long_key, "2026-11-06T19:00:00+00:00")) <= 120
    assert planner.runbook_id(long_key, "2026-11-06T19:00:00+00:00") == (
        planner.runbook_id(long_key, "2026-11-06T19:30:00+00:00"))


def test_playbook_lookup_returns_empty_dict_not_none():
    """查不到返回 `{}` 而不是 None: 下游一律 `.get()` 取值, None 会把"未登记"
    变成一次 AttributeError, 而 AttributeError 会被 `except Exception` 吞成
    "策略调用抛异常"—— 于是一个"PLAYBOOK 漏登记"的配置问题被误报成故障。"""
    assert planner.playbook_for("disk_clean_logs")["ceiling"] == policy.L2
    assert planner.playbook_for("no_such_action") == {}
    assert planner.playbook_for(None) == {}
    assert planner.known_action("disk_clean_logs") is True
    assert planner.known_action("no_such_action") is False


def test_ceiling_takes_the_more_conservative_side():
    """天花板取小: Analyst 的 ceiling 是"这条判定规则敢要到几档",
    Playbook 的 ceiling 是"这个动作本身最多能被授权到几档"。

    取大的那一版会让"一条高置信规则"把"只该给建议的复核动作"顶到 L2 自动执行。
    """
    row_l0, row_l2 = {"ceiling": policy.L0}, {"ceiling": policy.L2}
    assert planner._ceiling(policy.L2, row_l0) == policy.L0
    assert planner._ceiling(policy.L0, row_l2) == policy.L0
    assert planner._ceiling(policy.L1, row_l2) == policy.L1
    assert planner._ceiling(policy.L2, row_l2) == policy.L2
    # 一侧不可解析 ⇒ 取另一侧。这**不是** fail-closed 破口: 存活的那一侧本身已被
    # OPA action_meta.max_autonomy 约束(见 test_playbook_risk_and_ceiling_agree_with_opa),
    # 故结果永不越过 OPA 对该动作的授权; 且 policy.evaluate 还会再校一次 ceiling。
    assert planner._ceiling("L9", row_l2) == policy.L2
    assert planner._ceiling(policy.L2, {"ceiling": "turbo"}) == policy.L2
    # 两侧都不可解析 ⇒ L0(最保守), 绝不回落成"最高档"
    assert planner._ceiling(None, {}) == policy.L0
    assert planner._ceiling("", {"ceiling": None}) == policy.L0


def test_trigger_and_steps_text_never_empty():
    # 签名是 _trigger_text(rc: dict, row: dict): 证据来自根因, 触发提示来自 PLAYBOOK 行
    assert planner._trigger_text({"evidence": "ev"}, {"trigger_hint": "hint"}) == "hint | 证据: ev"
    assert planner._trigger_text({}, {"trigger_hint": "hint"}) == "hint"
    assert planner._trigger_text({"evidence": "ev"}, {}) == "| 证据: ev"   # 前导空白被折叠
    assert planner._trigger_text({}, {}) == "unknown"                     # 红线③: 绝不为空
    # 签名是 _steps_text(row: dict): 步骤只来自 PLAYBOOK, 编号按**存活**步骤重排
    assert planner._steps_text({"steps": ("a", "b")}) == "1. a 2. b"
    assert planner._steps_text({"steps": ("a", "", "b")}) == "1. a 2. b"  # 空步骤不留 "2. "
    assert planner._steps_text({"steps": ()}) == "无步骤(纯复核动作)"
    assert planner._steps_text({"steps": None}) == "无步骤(纯复核动作)"
    assert planner._steps_text({}) == "无步骤(纯复核动作)"


def test_verdict_three_way_split():
    """verdict 三分的判定表(与模块 docstring 的 fail-closed 表逐格对齐)"""
    assert planner._verdict([]) == planner.V_CORRECT
    assert planner._verdict(["notify:skipped"]) == planner.V_CORRECT
    assert planner._verdict(["action:blacklisted", "risk:mismatch"]) == planner.V_CORRECT
    assert planner._verdict(["config:locked"]) == planner.V_UNKNOWN
    assert planner._verdict(["analysis:no_verdict"]) == planner.V_UNKNOWN
    assert planner._verdict(["playbook:unregistered"]) == planner.V_UNKNOWN
    # unknown 压过 correct: 只要有一处"我们不知道", 整体就不敢报 correct
    assert planner._verdict(["notify:skipped", "config:locked"]) == planner.V_UNKNOWN
    # incorrect **不由 degraded 文本反推**: `_verdict` 只认 UNKNOWN_GAPS 前缀,
    # "这是真故障"必须由调用方在现场显式置 hard(配 `_note(verdict=V_INCORRECT)`
    # 或 `_degrade()`), 因为只有现场才知道失败的是策略调用还是台账写入。
    # 若让 `_verdict` 去猜串里有没有 "failed", 一次转发抖动就会把准确率台账打下去。
    assert planner._verdict([], hard=True) == planner.V_INCORRECT
    assert planner._verdict(["notify:skipped"], hard=True) == planner.V_INCORRECT
    # incorrect 压过一切: 真故障必须可见, 不能被软缺口或 unknown 稀释
    assert planner._verdict(["config:locked"], hard=True) == planner.V_INCORRECT
    assert planner._verdict(["notify:skipped", "policy:locked"],
                            hard=True) == planner.V_INCORRECT


def test_circuit_tripped_needs_three_gates():
    """熔断只在"真执行过且真连续失败"时为真(三重门)。

    rego 的 `default is_circuit_tripped := true` 是 fail-closed 的**保守默认**:
    配置读不到时宁可当已熔断。若 Planner 直接把这个布尔搬到通知里, 上锁/OPA 不可达
    的每一次规划都会给管理员发一条"连续失败触发熔断"的 P0 —— 而真实情况是根本没
    执行过。狼来了三次, 真熔断那条就没人看了。
    """
    assert planner._circuit_tripped("nope") is False
    assert planner._circuit_tripped(None) is False
    assert planner._circuit_tripped(policy_res(checks={"is_circuit_tripped": True},
                                               locked=True)) is False
    assert planner._circuit_tripped(policy_res(checks={"is_circuit_tripped": True},
                                               ok=False)) is False
    # 未被认可的引擎 ⇒ 这个"熔断"结论本身不可信, 宁可不发假警报
    for engine in (policy.ENGINE_NONE, policy.ENGINE_LOCKED):
        assert planner._circuit_tripped(
            policy_res(engine=engine, checks={"is_circuit_tripped": True})) is False, engine
    # eval(缺省)与 http 都是被认可的引擎 ⇒ 计数可信
    assert planner._circuit_tripped(
        policy_res(checks={"is_circuit_tripped": True})) is True
    assert planner._circuit_tripped(policy_res(
        engine=policy.ENGINE_HTTP, checks={"is_circuit_tripped": True})) is True
    # checks 缺键/畸形 ⇒ 保守判"未熔断"(这里保守的方向是**不发**假警报)
    assert planner._circuit_tripped(policy_res(checks={})) is False
    assert planner._circuit_tripped(policy_res(checks="junk")) is False
    assert planner._circuit_tripped(policy_res(checks=None)) is False


def test_reason_of_maps_denial_reasons():
    """拒绝理由 → 机读标签。观测面按标签聚合"这个月拦了谁、为什么拦"。"""
    # 入参是**整份 Runbook**(不是理由串): 理由只能从 rb["route_reason"] 取,
    # 这样 skipped 与 Runbook 永远不会因为两处各拼一次串而漂移。
    assert planner._reason_of({"route_reason": planner.REASON_NO_PLAYBOOK}) == "playbook_unregistered"
    assert planner._reason_of({"route_reason": planner.REASON_BLACKLISTED}) == "blacklisted"
    assert planner._reason_of(
        {"route_reason": planner.REASON_BLACKLIST_UNVERIFIED}) == "blacklist_unverified"
    assert planner._reason_of({"route_reason": planner.REASON_ROUTE_DENY}) == "route_denied"
    # 未知理由一律归到 route_denied: 闭合词表(SKIP_KEYS.reason)不允许漏一个新值出来
    assert planner._reason_of({"route_reason": "某种没见过的理由"}) == "route_denied"
    assert planner._reason_of({"route_reason": ""}) == "route_denied"
    assert planner._reason_of({}) == "route_denied"        # 缺键不抛


def test_skip_of_has_constant_keys_and_always_deny():
    rb = {"action_key": "disk_clean_logs", "route_reason": "L1 的理由"}
    sk = planner._skip_of(rb, "blacklisted", "细节")
    assert tuple(sorted(sk)) == tuple(sorted(planner.SKIP_KEYS))
    assert sk == {"action_key": "disk_clean_logs", "reason": "blacklisted",
                  "detail": "细节", "dispatch": planner.DISPATCH_DENY}
    # detail 缺失时回落 rb["route_reason"](审批人要看得见"为什么被拒"), 再缺则 "none"
    assert planner._skip_of(rb, "r")["detail"] == "L1 的理由"
    assert planner._skip_of({"action_key": "a", "route_reason": ""}, "r")["detail"] == "none"
    assert planner._skip_of({"action_key": ""}, "r", "d")["action_key"] == "none"
    # 超长 detail 截到 MAX_TEXT(含末尾省略号), 上限是**总长**不是"正文 + 3"
    long_sk = planner._skip_of({"action_key": "a"}, "r", "z" * 900)
    assert len(long_sk["detail"]) == planner.MAX_TEXT
    assert long_sk["detail"].endswith("...")


def test_degrade_appends_marker_and_never_raises(env):
    """降级三件套(红线②): 原地进 degraded 列表 + 写台账, 自身绝不抛。

    两者都**返回 None**(原地改列表), 因为"忘记接返回值"只会少一个标记,
    而"忘记把返回值 append 进去"会让一次真故障彻底静默 —— 原地写更难漏。
    """
    deg: list = []
    assert planner._degrade(deg, "notify", RuntimeError("转发失败")) is None
    # 落的是 "ref:detail" 复合串 ⇒ 消费端一律用前缀判定(与 SOFT_GAPS 同口径)
    assert deg == ["notify:RuntimeError: 转发失败"]
    rows_ = decisions()
    assert len(rows_) == 1
    assert rows_[0]["event"] == planner.EVENT_PLAN_SKIP
    assert rows_[0]["scope"] == planner.SCOPE
    assert rows_[0]["ref_id"] == "notify"
    assert rows_[0]["verdict"] == planner.V_INCORRECT      # 真故障, 不是"数据不完整"
    assert "转发失败" in rows_[0]["detail"]

    # detail 显式给 ⇒ 台账用它而不是异常串(措辞由调用方决定, 出口侧再脱敏)
    deg2: list = []
    planner._degrade(deg2, "audit:record", RuntimeError("boom"), detail="审计落库失败")
    assert deg2 == ["audit:record:审计落库失败"]
    assert decisions()[1]["detail"] == "审计落库失败"

    # _note 是非异常路径的同形降级, 缺省 verdict 为 unknown
    deg3: list = []
    assert planner._note(deg3, "config:locked", "上锁") is None
    assert deg3 == ["config:locked:上锁"]
    assert decisions()[2]["verdict"] == planner.V_UNKNOWN


# =============================================================== 词表一致性
@needs_opa
def test_every_playbook_action_is_registered_in_opa(cat):
    """★ 本回路最容易静默死锁的一处: PLAYBOOK 的动作必须在 rego 词表里登记。

    没登记 ⇒ `is_known_action` 恒 false ⇒ `risk_of` 恒 ("black", False) ⇒
    `is_blacklisted` 恒 True ⇒ 每一份 Runbook 都被判 deny ⇒ L0/L1/L2 三档
    自治**全部**走不动, 而且台账上一片"correct(拦对了)"—— 看起来一切正常。
    这条断言就是把那颗哑弹变成红灯。
    """
    missing = sorted(set(planner.PLAYBOOK_BY_KEY) - set(cat["actions"]))
    assert missing == [], f"PLAYBOOK 动作未在 autonomy_shared.rego 登记: {missing}"


@needs_opa
def test_playbook_risk_and_ceiling_agree_with_opa(cat):
    """蓝本 BUG#2 的正面版: 两处声明必须一致, 不一致时**以 OPA 为准**。

    这里断言"根本不该出现不一致", 于是任何一侧的单方面修改都会红 —— 比运行时
    降级(risk:mismatch)更早一步拦住漂移。
    """
    for ak, row in sorted(planner.PLAYBOOK_BY_KEY.items()):
        meta = cat["actions"][ak]
        assert meta["risk"] == row["risk_level"], ak
        assert meta["max_autonomy"] == row["ceiling"], ak
        assert meta["allow_l2"] is (row["ceiling"] == policy.L2), ak


def test_playbook_and_analyst_rules_share_one_vocabulary():
    """Analyst 的判定规则与 Planner 的动作表是同一份词表(双向包含)。

    只单向包含也会出事: RULES 多出一个动作 ⇒ Analyst 报得出根因但 Planner 产不出
    Runbook(全进 skipped); PLAYBOOK 多出一个动作 ⇒ 永远没人触发它, 而 review 的
    样本数永远是 0, 档位永远升不上去。
    """
    rule_keys = {str(r["action_key"]) for r in analyst.RULES}
    assert rule_keys == set(planner.PLAYBOOK_BY_KEY)
    for rule in analyst.RULES:
        row = planner.PLAYBOOK_BY_KEY[str(rule["action_key"])]
        assert rule["risk_level"] == row["risk_level"], rule["action_key"]
        assert rule["ceiling"] == row["ceiling"], rule["action_key"]
        assert rule["action_name"] == row["action_name"], rule["action_key"]


# =============================================================== build_runbook
def test_build_runbook_non_dict_input_is_safe(env, cat):
    """垃圾入参不得抛异常, 且仍返回**完整键集**(红线③: 全降级路径同样满足)。"""
    for junk in (None, "junk", 3, [], {}):
        rb = planner.build_runbook(junk, ts="2026-11-06T19:00:00+00:00",
                                   now=IN_WINDOW, cat=cat)
        assert_rb_shape(rb)
        assert rb["action_key"] == analyst.NO_ACTION
        assert rb["dispatch"] == planner.DISPATCH_DENY
        assert rb["route"] == policy.L0


def test_build_runbook_unregistered_action_never_yields_half_runbook(env, cat):
    """PLAYBOOK 未登记 ⇒ skipped + unknown 台账, **绝不产出一份半截 Runbook**。

    半截 Runbook 进审批队列的代价: 审批人看不到 steps/rollback, 只能凭动作名猜,
    而"猜错了但批准了"的动作会被 Executor 真执行。
    """
    deg: list = []
    rb = planner.build_runbook(mk_rc(action_key="drop_something_new",
                                     action_name="某个没登记的动作"),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW,
                               cat=cat, degraded=deg)
    assert_rb_shape(rb)
    assert rb["dispatch"] == planner.DISPATCH_DENY
    assert rb["route"] == policy.L0
    assert rb["route_reason"] == planner.REASON_NO_PLAYBOOK
    assert rb["risk_level"] == "black"
    # 降级项落的是 "ref:detail" 复合串, 故一律用前缀判定而不是精确成员判定
    assert any(d.startswith("playbook:unregistered") for d in deg)
    # 台账: unknown(我们不知道这个动作该不该做), 而不是 incorrect(不是故障)
    led = decisions()
    assert len(led) == 1
    assert led[0]["event"] == planner.EVENT_PLAN_SKIP
    assert led[0]["verdict"] == planner.V_UNKNOWN
    assert "未在 PLAYBOOK 登记" in led[0]["detail"]
    assert rb["action_key"] in led[0]["detail"]        # 运维凭这串去补 PLAYBOOK 行
    # 未持久化 ⇒ 没有审计 ID
    assert rb["audit_id"] == "none"
    assert rb["notify_id"] == "none"


@needs_opa
def test_build_runbook_blacklisted_action_denied_even_at_max_confidence(env, cat, monkeypatch):
    """OPA 判 black ⇒ 永不自动执行, 也**不进审批队列**, 置信分再高也没用。

    注入的 PLAYBOOK 行把 risk 写成 low、ceiling 写成 L2(最乐观), 于是这条断言
    同时证明: Planner 不自带黑名单、也不采信 Playbook 的乐观声明, 只认 OPA。
    """
    monkeypatch.setitem(planner.PLAYBOOK_BY_KEY, "drop_table", BLACK_ROW)
    deg: list = []
    rb = planner.build_runbook(mk_rc(action_key="drop_table", action_name="删表",
                                     confidence=100.0, ceiling=policy.L2),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW,
                               cat=cat, degraded=deg)
    assert_rb_shape(rb)
    assert rb["dispatch"] == planner.DISPATCH_DENY
    assert rb["route"] == policy.L0
    assert rb["risk_level"] == "black"
    assert rb["risk_declared"] == "low"          # 分歧保留为证据, 不被覆盖后抹掉
    assert rb["route_reason"] == planner.REASON_BLACKLISTED
    assert any(d.startswith("action:blacklisted") for d in deg)
    led = decisions()
    assert len(led) == 1
    assert led[0]["event"] == planner.EVENT_PLAN_SKIP
    assert led[0]["verdict"] == planner.V_CORRECT   # 拦对了不是故障


def test_build_runbook_unverified_catalog_denies_as_blacklist(env, monkeypatch):
    """OPA 动作目录不可用 ⇒ 未登记动作一律按黑名单处理(fail-closed)。

    与上一条的区别只在理由串: "拦对了"(blacklisted, correct) vs "验不了"
    (blacklist_unverified, unknown)。两种都 deny, 但台账必须分得清 ——
    后者意味着策略引擎本身出了问题, 是要修的东西。
    """
    monkeypatch.setitem(planner.PLAYBOOK_BY_KEY, "drop_table", BLACK_ROW)
    dead_cat = {"ok": False, "actions": {}, "count": 0, "engine": "locked"}
    rb = planner.build_runbook(mk_rc(action_key="drop_table", confidence=100.0),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW,
                               cat=dead_cat)
    assert_rb_shape(rb)
    assert rb["dispatch"] == planner.DISPATCH_DENY
    assert rb["risk_level"] == "black"
    assert rb["route_reason"] == planner.REASON_BLACKLIST_UNVERIFIED
    assert decisions()[0]["verdict"] == planner.V_UNKNOWN


@needs_opa
def test_build_runbook_risk_mismatch_prefers_opa_and_degrades(env, cat, monkeypatch):
    """风险等级口径不一致 ⇒ **以 OPA 为准** + 降级上报, 而不是就地覆盖。

    就地覆盖(采信 Playbook 的 low)等于让"改一行数据表"变成一条提权通道;
    只上报不改判(仍按 low 放行 L2)等于策略形同虚设。两头都不能要。
    """
    monkeypatch.setitem(planner.PLAYBOOK_BY_KEY, "pg_backup_dump", MEDIUM_ROW)
    deg: list = []
    rb = planner.build_runbook(mk_rc(action_key="pg_backup_dump", action_name="全量备份",
                                     confidence=95.0, ceiling=policy.L2),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW,
                               cat=cat, degraded=deg)
    assert_rb_shape(rb)
    assert rb["risk_level"] == "medium"          # OPA 赢
    assert rb["risk_declared"] == "low"          # PLAYBOOK 的声明留作证据
    assert any(d.startswith("risk:mismatch") for d in deg)
    assert rb["route"] != policy.L2              # rego 的 max_autonomy=L1 也赢了
    # 台账行的 verdict 是 unknown: risk:mismatch 属 SOFT_GAPS(不改整体结论),
    # 但"我们不知道 Playbook 和 OPA 谁对"这件事本身必须记成 unknown 而不是 correct。
    assert decisions()[0]["verdict"] == planner.V_UNKNOWN


@needs_opa
def test_build_runbook_three_routes_are_all_reachable(env, cat):
    """用户裁定①的链路证明: L0 / L1 / L2 三档都能真走到, 不是纸面档位。

    这是整个自治回路的验收核心 —— 任何一档走不通(例如 rego 词表漏登记),
    系统就退化成"只会写建议的报表", 而台账上依然一片 correct。
    """
    l2 = planner.build_runbook(mk_rc(confidence=95.0),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW, cat=cat)
    assert (l2["route"], l2["dispatch"]) == (policy.L2, planner.DISPATCH_AUTO)
    assert l2["autonomy"] == planner.AUTONOMY_LABELS[policy.L2]
    assert l2["circuit_tripped"] is False

    l1 = planner.build_runbook(mk_rc(confidence=95.0),
                               ts="2026-11-06T19:00:00+00:00", now=OUT_WINDOW, cat=cat)
    assert (l1["route"], l1["dispatch"]) == (policy.L1, planner.DISPATCH_APPROVE)
    assert l1["autonomy"] == planner.AUTONOMY_LABELS[policy.L1]

    l0 = planner.build_runbook(mk_rc(action_key="disk_usage_review",
                                     action_name="磁盘占用趋势复核",
                                     confidence=95.0, ceiling=policy.L0,
                                     cause="磁盘占用偏高(>=80%)"),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW, cat=cat)
    assert (l0["route"], l0["dispatch"]) == (policy.L0, planner.DISPATCH_SUGGEST)
    assert l0["autonomy"] == planner.AUTONOMY_LABELS[policy.L0]
    assert l0["script"] == "none"                # 纯复核动作没有脚本可执行


@needs_opa
def test_build_runbook_low_confidence_falls_to_l0(env, cat):
    """置信分不够 L1 门槛(70) ⇒ 压回 L0, 且 dispatch 是 suggest 而不是 deny。

    suggest 与 deny 的区别很重要: suggest 会落审计(凑 review 的样本), deny 不会。
    把"证据不足"报成 deny, 这个动作就永远攒不够升级样本。
    """
    rb = planner.build_runbook(mk_rc(confidence=30.0),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW, cat=cat)
    assert_rb_shape(rb)
    assert (rb["route"], rb["dispatch"]) == (policy.L0, planner.DISPATCH_SUGGEST)
    assert decisions() == []                     # 没拒绝、没降级 ⇒ 不写台账


def test_build_runbook_ceiling_is_min_of_analyst_and_playbook(env, cat):
    """Playbook 的 ceiling 压得住 Analyst 的乐观请求(反之亦然)。"""
    conservative = planner.build_runbook(
        mk_rc(action_key="disk_usage_review", action_name="磁盘占用趋势复核",
              ceiling=policy.L0, confidence=95.0),
        ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW, cat=cat)
    assert conservative["ceiling_requested"] == policy.L0
    assert conservative["ceiling_effective"] == policy.L0
    # Analyst 只敢要 L1 ⇒ 即使动作本身允许 L2, 也只请求到 L1
    timid = planner.build_runbook(mk_rc(ceiling=policy.L1, confidence=95.0),
                                  ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW, cat=cat)
    assert timid["ceiling_requested"] == policy.L1
    assert timid["route"] in (policy.L0, policy.L1)


def test_build_runbook_policy_exception_degrades_and_denies(env, cat, monkeypatch):
    """策略调用抛异常 ⇒ deny + 降级 + incorrect 台账, **异常不外逃**(永不抛契约)。"""
    def boom(*_a, **_k):
        raise RuntimeError("opa exploded at /opt/opa/policy.rego")

    monkeypatch.setattr(planner.policy, "evaluate", boom)
    deg: list = []
    rb = planner.build_runbook(mk_rc(), ts="2026-11-06T19:00:00+00:00",
                               now=IN_WINDOW, cat=cat, degraded=deg)
    assert_rb_shape(rb)
    assert rb["dispatch"] == planner.DISPATCH_DENY
    assert rb["route"] == policy.L0
    assert rb["route_reason"] == planner.REASON_ROUTE_DENY
    joined = " ".join(deg)
    assert "policy:evaluate:RuntimeError" in joined
    # 红线⑩: 完整信息进日志, 回显面只给"类名 + 截断文本"。
    assert "Traceback" not in joined
    assert all(len(d) <= 200 for d in deg)      # _clip(str(exc), 160) + ref 前缀
    # `_degrade` 只写**一条** scope=planner 的 plan_skip: 异常路径直接 return,
    # 不再走后面那条"未放行档位"的补记。多一条就是重复计数, 会污染准确率台账。
    led = decisions()
    assert len(led) == 1
    assert led[0]["event"] == planner.EVENT_PLAN_SKIP
    assert led[0]["scope"] == planner.SCOPE
    assert led[0]["verdict"] == planner.V_INCORRECT
    assert "RuntimeError" in led[0]["detail"]
    assert "Traceback" not in led[0]["detail"]
    assert len(led[0]["detail"]) <= 200


def test_build_runbook_illegal_route_falls_back_to_l0(env, cat, monkeypatch):
    """policy 回了个不在 {L0,L1,L2} 里的档位 ⇒ 回落 L0(不猜、不放行)。

    dispatch 跟着**归一化后**的档位走(`_DISPATCH_BY_ROUTE` 的键域恒为 ROUTES),
    于是 L0 ⇒ suggest: 只落审计、不进审批队列、不自动执行 —— 已是最保守出口。
    这里刻意**不**再叠一层 deny: deny 会把这份 Runbook 从 runbooks 挪进 skipped,
    而"档位非法"是策略侧要修的东西, 留在 runbooks 里才看得见 route_reason。
    """
    monkeypatch.setattr(planner.policy, "evaluate",
                        lambda *_a, **_k: policy_res(route="L9", ceiling_effective="L9"))
    rb = planner.build_runbook(mk_rc(), ts="2026-11-06T19:00:00+00:00",
                               now=IN_WINDOW, cat=cat)
    assert_rb_shape(rb)
    assert rb["route"] == policy.L0
    assert rb["ceiling_effective"] == policy.L0
    assert rb["dispatch"] == planner.DISPATCH_SUGGEST
    assert rb["autonomy"] == planner.AUTONOMY_LABELS[policy.L0]


def test_build_runbook_fail_window_comes_from_policy_only(env, cat, monkeypatch):
    """蓝本 BUG#1 的正面测试: 熔断窗口只有 `policy.FAIL_WINDOW_MINUTES` 一处真值。

    蓝本把窗口写进了 SQL 字符串字面量(`INTERVAL '%s minutes'`), 占位符不被替换
    ⇒ 窗口恒失效 ⇒ 连续失败熔断形同虚设, L2 在一直报错时照样放行。
    这里断言 Planner 调 `recent_fail_count` 时传的窗口就是 policy 的那个常量,
    且动作键也传了(按动作分别计数, 而不是全库一锅端)。
    """
    seen = {}

    def spy(*, window_minutes=0, action_key=""):
        seen["window"] = window_minutes
        seen["action"] = action_key
        return {"count": 0, "window_minutes": window_minutes, "action_key": action_key}

    monkeypatch.setattr(planner.store, "recent_fail_count", spy)
    planner.build_runbook(mk_rc(), ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW, cat=cat)
    assert seen["window"] == policy.FAIL_WINDOW_MINUTES == 30
    assert seen["action"] == "disk_clean_logs"


def test_build_runbook_unparseable_fail_count_still_denies_l2(env, cat, monkeypatch):
    """计数不可解析 ⇒ 以 -1 送 rego(fail-closed), 于是 L2 被挡在门外。

    与蓝本 BUG#1 相反的方向: 拿不到失败次数时, 保守的一侧是"当已熔断",
    而不是"当没有失败"。
    """
    monkeypatch.setattr(planner.store, "recent_fail_count", lambda **_k: {"count": None})
    rb = planner.build_runbook(mk_rc(confidence=95.0),
                               ts="2026-11-06T19:00:00+00:00", now=IN_WINDOW, cat=cat)
    assert_rb_shape(rb)
    assert rb["route"] != policy.L2


def test_build_runbook_maintain_override_is_off_by_default(env, cat, monkeypatch):
    """维护窗覆盖默认关: Agent 不能自己把"只有维护窗能自动执行"放宽成全天。"""
    rb = planner.build_runbook(mk_rc(confidence=95.0),
                               ts="2026-11-06T19:00:00+00:00", now=OUT_WINDOW, cat=cat)
    assert rb["route"] == policy.L1
    monkeypatch.setenv(planner._ENV_MAINTAIN_OVERRIDE, "on")
    rb2 = planner.build_runbook(mk_rc(confidence=95.0),
                                ts="2026-11-06T19:00:00+00:00", now=OUT_WINDOW, cat=cat)
    assert rb2["route"] == policy.L2


# =============================================================== run_plan
@needs_opa
def test_run_plan_happy_path_keys_and_verdict(env):
    """常态: 两根因(一个 L2 一个 L0) ⇒ 两份 Runbook、零降级、verdict=correct。"""
    analysis = mk_analysis(mk_rc(confidence=95.0),
                           mk_rc(action_key="disk_usage_review",
                                 action_name="磁盘占用趋势复核",
                                 cause="磁盘占用偏高(>=80%)",
                                 confidence=60.0, ceiling=policy.L0))
    res = planner.run_plan(analysis=analysis, persist=False, notify_on=False,
                           now=IN_WINDOW)
    assert_result_shape(res)
    assert res["ok"] is True
    assert res["verdict"] == planner.V_CORRECT
    assert res["root_causes"] == 2
    assert len(res["runbooks"]) == 2
    assert res["skipped"] == []
    assert res["degraded"] == []
    assert res["action_key"] == "disk_clean_logs"      # 取第一个根因的动作
    assert res["route"] == policy.L2
    assert res["autonomy_upper"] == policy.L2
    assert res["dispatch"] == planner.DISPATCH_AUTO
    assert res["engine"] == policy.ENGINE_EVAL
    assert res["mode"] == policy.MODE_EVAL
    assert [(rb["action_key"], rb["route"], rb["dispatch"]) for rb in res["runbooks"]] == [
        ("disk_clean_logs", policy.L2, planner.DISPATCH_AUTO),
        ("disk_usage_review", policy.L0, planner.DISPATCH_SUGGEST)]


@needs_opa
def test_run_plan_empty_root_causes_returns_none_and_l0(env):
    """红线③: 没有根因时 action_key="none"、route="L0"、dispatch="deny",
    但键集一个不少 —— 观测面读这些字段时不需要先判 None。"""
    res = planner.run_plan(analysis=mk_analysis(), persist=False,
                           notify_on=False, now=IN_WINDOW)
    assert_result_shape(res)
    assert res["ok"] is True
    assert res["verdict"] == planner.V_CORRECT
    assert res["action_key"] == analyst.NO_ACTION
    assert res["route"] == policy.L0
    assert res["dispatch"] == planner.DISPATCH_DENY
    assert res["runbooks"] == [] and res["skipped"] == []
    assert res["audit_id"] == "none" and res["notify_id"] == "none"


@needs_opa
def test_run_plan_l0_still_records_audit(env):
    """★ L0 也必须落 ops_audit, 否则档位永远升不上去。

    review 的量化准入(L0→L1 需 7 天 10 个样本)只认 `store.audit_stats`, 取数源
    就是 ops_audit。只记 L1/L2 的话, 一个动作在被批准过一次之前永远凑不满样本
    ⇒ 自治回路停在 L0 死锁。L0 行的 human_decision 恒为 pending, 不进"已裁决
    准确率"的分母(audit_stats 用 decided 计数)。
    """
    res = planner.run_plan(
        analysis=mk_analysis(mk_rc(action_key="disk_usage_review",
                                   action_name="磁盘占用趋势复核",
                                   cause="磁盘占用偏高(>=80%)",
                                   confidence=60.0, ceiling=policy.L0)),
        persist=True, notify_on=True, now=IN_WINDOW)
    assert_result_shape(res)
    assert res["dispatch"] == planner.DISPATCH_SUGGEST
    assert res["notify_id"] == "none"              # L0 不发通知
    assert notifies() == []
    rows_ = audits()
    assert len(rows_) == 1
    assert rows_[0]["autonomy_upper"] == policy.L0
    assert rows_[0]["human_decision"] == "pending"
    assert rows_[0]["action_key"] == "disk_usage_review"
    assert rows_[0]["runbook_id"] == res["runbooks"][0]["runbook_id"]
    assert res["audit_id"] == rows_[0]["audit_id"]


@needs_opa
def test_run_plan_l2_does_not_notify_from_planner(env):
    """L2 的通知由 Executor 发: `alert_auto` 的语义是"自动执行**完成**"。

    Planner 手里只有计划没有结果, 提前发就是谎报 —— 执行失败时管理员会先收到
    一条"已完成", 然后才是"失败", 于是他会以为系统恢复了。
    """
    res = planner.run_plan(analysis=mk_analysis(mk_rc(confidence=95.0)),
                           persist=True, notify_on=True, now=IN_WINDOW)
    assert_result_shape(res)
    assert res["dispatch"] == planner.DISPATCH_AUTO
    assert res["notify_id"] == "none"
    assert notifies(res["runbooks"][0]["runbook_id"]) == []
    assert notifies() == []
    assert len(audits()) == 1                      # 但审计必须落(Executor 要凭它续跑)


@needs_opa
def test_run_plan_l1_sends_pending_notify_with_markdown(env):
    """L1 = 待人审: 落审计 + 发 `alert_pending`, 正文就是审批人要看的七要素。"""
    res = planner.run_plan(analysis=mk_analysis(mk_rc(confidence=95.0)),
                           persist=True, notify_on=True, now=OUT_WINDOW)
    assert_result_shape(res)
    assert res["dispatch"] == planner.DISPATCH_APPROVE
    rb = res["runbooks"][0]
    assert res["notify_id"] == rb["notify_id"] != "none"
    rows_ = notifies(rb["runbook_id"])
    assert len(rows_) == 1
    assert rows_[0]["notify_type"] == "alert_pending"
    assert rows_[0]["title"].startswith("[L1 待审]")
    # 标题用**人话动作名**(审批人扫一眼要认得出这是什么动作); 机器键进正文
    assert rb["action_name"] in rows_[0]["title"]
    # 正文是可复核的 Runbook 全文(七要素齐全), 不是一句"出事了"
    for token in ("# Runbook", "disk_clean_logs", "触发条件", "根因", "风险",
                  "档位", "步骤", "回滚", "验证"):
        assert token in rows_[0]["content"], token
    assert len(audits()) == 1
    assert audits()[0]["autonomy_upper"] == policy.L1


@needs_opa
def test_run_plan_notify_off_only_ledgers(env, monkeypatch):
    """通知开关关掉 ⇒ 只落台账不外发, 且这是**软缺口**(verdict 仍 correct)。

    用户裁定④: notify_log/审计台账是不可丢的真值, 外发只是尽力而为。
    把"没发通知"报成 incorrect 会让准确率台账被一个运维开关污染。
    """
    monkeypatch.setenv(planner._ENV_NOTIFY, "off")
    assert planner.notify_enabled() is False
    res = planner.run_plan(analysis=mk_analysis(mk_rc(confidence=95.0)),
                           persist=True, notify_on=True, now=OUT_WINDOW)
    assert_result_shape(res)
    assert res["dispatch"] == planner.DISPATCH_APPROVE
    assert res["notify_id"] == "none"
    # degraded 里是 "notify:skipped:action=..." 复合串 ⇒ 前缀判定(与 SOFT_GAPS 同口径)
    assert any(d.startswith("notify:skipped") for d in res["degraded"]), res["degraded"]
    assert res["verdict"] == planner.V_CORRECT
    assert res["ok"] is True
    assert notifies() == []
    assert len(audits()) == 1                      # 台账即真值: 审计照落


@needs_opa
def test_run_plan_notify_forward_failure_does_not_change_verdict(env, monkeypatch):
    """用户裁定④的正面测试: 转发失败只降级, 台账已落 ⇒ 整体结论不受影响。

    `notify.notify()` 返回 ok=True 且 forward=degraded 就是"台账写成功、外发失败"。
    若这里把它算成 incorrect, 一次邮件网关抖动就会把当天的准确率打下去。
    """
    monkeypatch.setattr(planner.notify, "notify",
                        lambda *_a, **_k: {"ok": True, "notify_id": "nt-1",
                                           "forward": "degraded",
                                           "degraded_reason": "message_service 不可达"})
    res = planner.run_plan(analysis=mk_analysis(mk_rc(confidence=95.0)),
                           persist=True, notify_on=True, now=OUT_WINDOW)
    assert_result_shape(res)
    assert res["notify_id"] == "nt-1"
    assert res["verdict"] == planner.V_CORRECT
    assert res["ok"] is True
    assert not any(d.startswith("notify:failed") for d in res["degraded"])


@needs_opa
def test_run_plan_notify_ledger_failure_is_incorrect(env, monkeypatch):
    """但"台账都写不进去"是真故障(incorrect): 此时"通知"这件事本身不可信,
    必须让调用方知道, 而不是回一个看起来成功的空壳。"""
    monkeypatch.setattr(planner.notify, "notify",
                        lambda *_a, **_k: {"ok": False, "notify_id": "",
                                           "error": "sqlite 写不进去"})
    res = planner.run_plan(analysis=mk_analysis(mk_rc(confidence=95.0)),
                           persist=True, notify_on=True, now=OUT_WINDOW)
    assert_result_shape(res)
    assert res["notify_id"] == "none"
    assert any(d.startswith("notify:failed") for d in res["degraded"])
    assert res["verdict"] == planner.V_INCORRECT
    assert res["ok"] is False
    # 通知失败**不得**波及已落的审计(计划仍然有效, 只是没人被叫醒)
    assert len(audits()) == 1


@needs_opa
def test_run_plan_analysis_verdict_propagates(env):
    """Analyst 的结论必须透传: incorrect ⇒ 整体 incorrect(上游已判"这轮是错的"),
    unknown ⇒ 整体 unknown(不敢报 correct)。Planner 不得自行升格。"""
    bad = planner.run_plan(analysis=mk_analysis(mk_rc(), verdict="incorrect"),
                           persist=False, notify_on=False, now=IN_WINDOW)
    assert_result_shape(bad)
    assert bad["verdict"] == planner.V_INCORRECT
    assert bad["ok"] is False
    # 降级项是 "ref:detail" 复合串, 故一律前缀判定而不是精确成员判定
    assert any(d.startswith("analysis:incorrect") for d in bad["degraded"])

    unsure = planner.run_plan(analysis=mk_analysis(mk_rc(), verdict="unknown"),
                              persist=False, notify_on=False, now=IN_WINDOW)
    assert_result_shape(unsure)
    assert unsure["verdict"] == planner.V_UNKNOWN
    assert unsure["ok"] is True
    assert any(d.startswith("analysis:no_verdict") for d in unsure["degraded"])
    # 但 Runbook 照产(unknown 不代表"不要规划", 只代表"不敢说规划对了")
    assert len(unsure["runbooks"]) == 1


@needs_opa
def test_run_plan_missing_verdict_is_unknown_not_correct(env):
    """Analyst 输出里根本没有 verdict 字段 ⇒ unknown, 绝不默认 correct。

    默认 correct 会让"上游没给结论"和"上游判对了"在准确率台账里长一个样。
    """
    res = planner.run_plan(analysis={"ok": True, "root_causes": []},
                           persist=False, notify_on=False, now=IN_WINDOW)
    assert_result_shape(res)
    assert res["analysis_verdict"] == "none"     # 源码兜底 str(... or "none"), 不是空串
    assert res["verdict"] == planner.V_UNKNOWN
    assert res["ok"] is True                     # unknown ≠ incorrect, 不能谎报故障
    assert any(d.startswith("analysis:no_verdict") for d in res["degraded"])


@needs_opa
def test_run_plan_filters_garbage_root_causes(env):
    """根因列表里的非 dict 项一律过滤, **不得**让脏数据把规划面打崩。

    Analyst 的输出是内部契约, 但上游一旦降级就会给出半截结构; 规划面若在
    `rc["action_key"]` 上抛 KeyError, 整轮巡检连台账都写不出来 —— 那是红线②
    最坏的形态(静默失败: 既没结论也没痕迹)。故过滤 + 计数照实回显。
    """
    res = planner.run_plan(
        analysis={"ok": True, "verdict": "correct", "report_id": "rep-junk",
                  "root_causes": ["junk", 3, None, [], 12.5], "degraded": []},
        persist=False, notify_on=False, now=IN_WINDOW)
    assert_result_shape(res)
    # 过滤口径是 isinstance(c, dict): 非 dict 一律不计入 root_causes, 也不产 Runbook。
    # 空 dict 算合法结构(会被 PLAYBOOK 未登记闸拦成 skipped), 故不在本用例的脏样本里。
    assert res["root_causes"] == 0
    assert res["runbooks"] == []
    assert res["skipped"] == []
    assert res["action_key"] == analyst.NO_ACTION
    assert res["route"] == policy.L0
    assert res["dispatch"] == planner.DISPATCH_DENY
    # 无缺口 ⇒ correct: 脏数据被过滤是**正确行为**, 不该被记成降级
    assert res["verdict"] == planner.V_CORRECT
    assert res["degraded"] == []
    assert len(audits()) == 0
    assert len(notifies()) == 0
