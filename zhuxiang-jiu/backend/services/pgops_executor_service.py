"""PG 运维自治回路 · Executor 执行面(Runbook → 白名单脚本 → 执行结果回写)

蓝本对应关系
------------------------------------------------------------------
蓝本《将传统的 Postg...》的 Executor 层把 Planner 产出的动作直接拼进
`subprocess.run(cmd, shell=True)` / `os.system`, 脚本名与参数都来自 Runbook 文本。
本模块保留"照 Runbook 执行"的形状, 但四处实现全部换掉, 每处都对应一个真实缺陷:

    ① 蓝本用 `shell=True` 拼接 ⇒ Runbook 里的任何一段自由文本(证据串、根因描述)
      都会落进 shell 解析器。本模块**只用参数列表 + `shell=False`**(安全硬规则③),
      且传给子进程的参数是**闭合词表**: `--action`(来自 PLAYBOOK 的 action_key)、
      `--runbook-id`(本回路自己生成的 `rb-<action>-<UTC小时桶>`)、`--dry-run`。
      Analyst 的 evidence / cause / trigger 一律**不进 argv** —— 从结构上让注入
      无处落脚, 而不是靠转义函数"记得调用"。

    ② 蓝本执行前不复检档位: Planner 说 L2 就跑 L2, 而规划与执行之间可能已经拉了
      急停、已经出维护窗、已经连续失败触发熔断。本模块在真跑之前**重新调一次
      `policy.evaluate`**, 只认实时结果。窗口/黑名单/急停的判定仍然只有 policy
      一处真值(蓝本 BUG#1/#2 的复发防线), Executor 不自己抄阈值、不自己抄黑名单。

    ③ 蓝本每次执行都新起一遍, 重跑一次巡检就把同一个动作跑两次。本模块以
      `ops_audit.execute_result` 为断点: 已是终态(ok/failed/timeout/dry_run)即跳过,
      只补跑未完成的。`runbook_id` 是 UTC 小时桶 ⇒ 同一动作同一小时天然幂等。

    ④ 蓝本的 `CREATE INDEX CONCURRENTLY` 失败后残留的 INVALID 索引无人认领: 它仍占
      磁盘、仍拖慢写入, 而日报只报"建索引失败"。本模块把 INVALID 索引做成**显式
      检测项**并写进执行报告; 但**只报告不处置** —— 删索引不在 PLAYBOOK 里,
      闸①(七要素无来源)就会拒, 这正是"删索引永不自动执行"的落地方式: 不是靠
      Executor 自带一条黑名单(那就又是蓝本 BUG#2 的两份黑名单), 而是靠"没登记过
      的动作结构上产不出 Runbook"。

执行前的五道闸(顺序即审计顺序, 全部 fail-closed)
------------------------------------------------------------------
    闸① 形状   七要素齐全 + 键集恒为 planner.RUNBOOK_KEYS。半截 Runbook 不得执行。
    闸② 幂等   ops_audit.execute_result 已是终态 ⇒ 断点续跑跳过(不重跑)。
    闸③ 授权   dispatch=auto(L2) 直接可跑; dispatch=approve(L1) 必须 approved=True。
              suggest(L0)/deny 一律不跑 —— L0 的语义就是"只建议"。
    闸④ 复检   policy.evaluate 实时再过一遍(急停/熔断/维护窗/OPA 风险都在这一处)。
    闸⑤ 白名单 脚本名 resolve() 后必须仍在 scripts_root() 内且文件存在。
              安全硬规则⑧(禁路径穿越): 带任何路径分隔符的名字直接拒, 不猜意图;
              脚本缺失也拒 —— "PLAYBOOK 声明了但文件不在"是配置与代码不一致的
              真故障(incorrect), 不是"跳过就好"。

台账口径(与 store.recent_fail_count 的写入契约必须逐字一致)
------------------------------------------------------------------
    真跑了子进程 ⇒ ledger(EVENT_EXECUTE, verdict=?, scope=<action_key>,
                            ref_id=<runbook_id>, detail=?)
    闸门拦下没跑 ⇒ ledger(EVENT_SKIP, ...)  ← **刻意不用 EVENT_EXECUTE**
为什么分开: `recent_fail_count()` 只数 `event='execute' AND verdict='incorrect'`,
它是熔断计数的唯一来源。若把"被急停拦下"也记成 execute+incorrect, 拉一次急停
就会把熔断计数打满, 于是急停解除后 L2 被自己触发的假熔断继续压制 —— 安全闸
变成了永久闸。

verdict 分野(与 Planner 同口径)
------------------------------------------------------------------
    correct    脚本 0 退出 / 干跑成功 / 幂等跳过 / 闸门正确拦下(拦对了不是故障)
    incorrect  脚本非 0 退出 / 超时 / 脚本缺失 / 审计回写失败(真故障)
    unknown    Runbook 形状非法 / 未获批准 / 档位被压低 / PG 不可达导致 INVALID
              索引查不到(我们不知道, 不敢报 correct)

红线对齐
------------------------------------------------------------------
    ① 原始二进制/敏感数据不出对外视图: 子进程 stdout/stderr 截断到 MAX_OUTPUT 且
      经 notify.mask_text 脱敏后才进台账与通知正文; DSN 只从 env 取, 不落日志。
    ② 不允许静默失败: 每一道闸的拒绝都进 degraded + 台账 + (失败时)critical 通知。
    ③ 关键字段任何路径非空: `execute_runbook()` 返回键集恒为 RESULT_KEYS 的 18 键,
      拒绝路径同样满足; execute_result 恒在 EXEC_RESULTS 内。
    ⑩ 不外泄内部细节: 异常只回显 `exc.__class__.__name__` + 截断文本, 不回堆栈、
      不回脚本绝对路径(对外只给脚本名)。
"""

import json
import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from services import pgops_notify_service as notify
from services import pgops_planner_service as planner
from services import pgops_policy_service as policy
from services import pgops_store_service as store

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- env 旋钮
_ENV_SCRIPTS_DIR = "PGOPS_EXECUTOR_SCRIPTS_DIR"
_ENV_TIMEOUT = "PGOPS_EXECUTOR_TIMEOUT_SECONDS"
_ENV_NOTIFY = "PGOPS_EXECUTOR_NOTIFY"       # off/false/0/no ⇒ 只落台账不发通知
_ENV_DRY_RUN = "PGOPS_EXECUTOR_DRY_RUN"     # on ⇒ 强制干跑(默认值, 可被入参覆盖)
_ENV_PG_CHECK = "PGOPS_EXECUTOR_PG_CHECK"   # off ⇒ 跳过 INVALID 索引探测(离线常态)

#: 蓝本把脚本超时写成 30 秒, 而磁盘清理在大日志目录上跑不完就被杀, 留下半清理状态
#: 且台账记的是"失败"⇒ 下一轮重试又从半清理状态开始。900 秒是给"清理 + 复核"留的
#: 完整余量; 上限 3600 防止把巡检线程永久占住。
DEFAULT_TIMEOUT = 900.0
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 3600.0

MAX_OUTPUT = 2000
MAX_DETAIL = 400

# ---------------------------------------------------------------- 台账与结论
SCOPE = "executor"
#: 真跑了子进程才用这个事件: 它是 `store.recent_fail_count()` 熔断计数的唯一来源。
EVENT_EXEC = store.EVENT_EXECUTE
#: 闸门拦下(压根没跑)用这个事件, 与安全闸解耦(见模块 docstring 的台账口径)。
EVENT_SKIP = "execute_skip"

V_CORRECT = "correct"
V_INCORRECT = "incorrect"
V_UNKNOWN = "unknown"

# ---------------------------------------------------------------- 执行结果词表
R_OK = "ok"
R_FAILED = "failed"
R_TIMEOUT = "timeout"
R_DRY_RUN = "dry_run"
R_SKIPPED = "skipped"
EXEC_RESULTS = (R_OK, R_FAILED, R_TIMEOUT, R_DRY_RUN, R_SKIPPED)

#: 断点续跑的"已跑过"集合。`skipped` 刻意**不在**其中: 被闸门拦下不等于跑过,
#: 下一轮(急停解除/进维护窗/人工批准后)必须还能跑。
EXEC_TERMINAL = (R_OK, R_FAILED, R_TIMEOUT, R_DRY_RUN)

# ---------------------------------------------------------------- 拒绝理由(闭合词表)
DENY_SHAPE = "runbook_shape_invalid"
DENY_DONE = "already_executed"
DENY_DISPATCH = "dispatch_not_executable"
DENY_APPROVAL = "approval_missing"
DENY_LOCK = "emergency_lock"
DENY_CIRCUIT = "circuit_tripped"
DENY_ROUTE = "route_downgraded"
DENY_RISK = "risk_not_executable"
DENY_SCRIPT = "script_unavailable"
DENY_NOT_PERSISTED = "audit_row_missing"
DENY_REASONS = (DENY_SHAPE, DENY_DONE, DENY_DISPATCH, DENY_APPROVAL, DENY_LOCK,
                DENY_CIRCUIT, DENY_ROUTE, DENY_RISK, DENY_SCRIPT, DENY_NOT_PERSISTED)

#: 脚本白名单解析的失败码(安全硬规则⑧: 任一命中即拒, 不回落"就近找同名文件")
SCRIPT_EMPTY = "script_empty"
SCRIPT_NOT_BASENAME = "script_not_basename"
SCRIPT_NOT_PYTHON = "script_not_python"
SCRIPT_UNRESOLVABLE = "script_unresolvable"
SCRIPT_OUTSIDE_ROOT = "script_outside_root"
SCRIPT_MISSING = "script_missing"

#: `execute_runbook()` 的对外键集(红线③: 任何路径恒定, 全拒绝路径同样满足)
RESULT_KEYS = ("ok", "verdict", "exec_time", "elapsed_ms", "runbook_id", "audit_id",
               "action_key", "action_name", "dispatch", "route", "execute_result",
               "returncode", "dry_run", "reason", "detail", "notify_id",
               "invalid_indexes", "degraded")

#: 七要素里"缺了就不得执行"的最小必填子集。审批人靠 steps/rollback/verify 判断
#: 可撤销性, Executor 靠 script/action_key 决定跑什么 —— 缺任一项就没有执行依据。
REQUIRED_FIELDS = ("runbook_id", "action_key", "action_name", "script", "route",
                   "dispatch", "steps", "rollback", "verify", "risk_level")

_INVALID_INDEX_SQL = (
    "SELECT n.nspname AS schema_name, c.relname AS index_name, "
    "t.relname AS table_name "
    "FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_class t ON t.oid = i.indrelid "
    "WHERE i.indisvalid = false "
    "ORDER BY n.nspname, c.relname"
)


# ================================================================ 基础工具
def _off(name: str) -> bool:
    """开关型 env 的解析: off/false/0/no ⇒ True(与 planner._notify_off 同口径)。

    解析不出来一律当"关"处理 —— 通知与 PG 探测都是**副作用**, 配置写错时偏向
    不产生副作用的一侧(fail-closed)。
    """
    return str(os.environ.get(name, "")).strip().lower() in {"off", "false", "0", "no"}


def notify_enabled() -> bool:
    return not _off(_ENV_NOTIFY)


def dry_run_default() -> bool:
    """缺省是否干跑。**未显式配置时干跑**: 第一次接线、脚本尚未验证的阶段,
    "跑一遍看看"的代价远低于"真删了一批日志"。要真跑必须显式 `=off`。"""
    return not _off(_ENV_DRY_RUN)


def scripts_root() -> Path:
    """白名单脚本根目录。默认 backend/scripts(与本文件同级上一层)。

    env 覆盖是给测试与部署留的口子: 测试要把根指到 tmp_path 才能验路径穿越,
    否则一律落进"脚本缺失"分支, 于是所有用例都在测同一件事(且全绿, 假象)。
    """
    raw = os.environ.get(_ENV_SCRIPTS_DIR, "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[1] / "scripts"


def timeout_seconds() -> float:
    raw = os.environ.get(_ENV_TIMEOUT, "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        val = float(raw)
    except ValueError:
        logger.warning("pgops_executor 超时配置不可解析, 回落 %ss", DEFAULT_TIMEOUT)
        store.ledger(EVENT_SKIP, verdict="unknown", scope="timeout_invalid",
                     detail=f"raw={raw[:60]} fallback={DEFAULT_TIMEOUT}")
        return DEFAULT_TIMEOUT
    # 夹逼而非报错: 超时值写错不该让执行面整体停摆, 但也不能让 0 秒超时把每次
    # 执行都记成 timeout(那会把熔断计数打满)。
    return min(MAX_TIMEOUT, max(MIN_TIMEOUT, val))


def _clip(text: object, limit: int = MAX_DETAIL) -> str:
    """截断到 limit **本身**(含末尾省略号), 不是 limit+3。"""
    s = str("" if text is None else text)
    return s if len(s) <= limit else s[:max(0, limit - 3)] + "..."


def _safe(text: object, limit: int = MAX_OUTPUT) -> str:
    """脱敏 + 截断。子进程输出可能含 DSN/路径/账号, 进台账前必须过掩码(硬规则①)。"""
    return _clip(notify.mask_text(text), limit) or "none"


def _ts_of(now: datetime | None) -> str:
    dt = now if isinstance(now, datetime) else datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _num(value: object) -> float:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


# ================================================================ 闸⑤ 脚本白名单
def script_path(name: object) -> tuple[Path, str]:
    """把 PLAYBOOK 里的脚本名解析成白名单内的绝对路径。

    返回 `(path, error)`; error 非空即拒。安全硬规则⑧(禁路径穿越)的落地:
    脚本名虽来自仓内数据表, 仍**按外部输入对待** —— 只接受纯 basename、只接受
    `.py`、resolve() 后父目录必须恰为 scripts_root()。任一条不满足即拒, 且不回落
    到"在别处找找同名文件": 回落就是给穿越留后门。
    """
    raw = str(name or "").strip()
    if not raw or raw == "none":
        return Path(), SCRIPT_EMPTY
    if raw != Path(raw).name:
        # 带任何分隔符(../、绝对路径、Windows 盘符)⇒ 一律拒, 不猜意图
        return Path(), SCRIPT_NOT_BASENAME
    if not raw.endswith(".py"):
        return Path(), SCRIPT_NOT_PYTHON
    root = scripts_root()
    try:
        root_r = root.resolve()
        cand = (root / raw).resolve()
    except OSError as e:
        logger.warning("pgops_executor 脚本路径解析失败(%s): %s", e.__class__.__name__, e)
        return Path(), SCRIPT_UNRESOLVABLE
    if cand.parent != root_r:
        return Path(), SCRIPT_OUTSIDE_ROOT
    if not cand.is_file():
        return Path(), SCRIPT_MISSING
    return cand, ""


# ================================================================ 闸① 形状
def shape_error(rb: object) -> str:
    """七要素/键集校验。返回 "" 表示可执行, 否则返回成因(闭合词表外的描述串)。"""
    if not isinstance(rb, dict):
        return "runbook_not_dict"
    missing = [k for k in planner.RUNBOOK_KEYS if k not in rb]
    if missing:
        return f"keys_missing={','.join(missing[:6])}"
    for field in REQUIRED_FIELDS:
        val = rb.get(field)
        if isinstance(val, str):
            if not val.strip():
                return f"field_empty={field}"
        elif not val:                       # steps 是 tuple/list
            return f"field_empty={field}"
    if str(rb.get("route")) not in policy.ROUTES:
        return f"route_unknown={str(rb.get('route'))[:20]}"
    if str(rb.get("dispatch")) not in planner.DISPATCHES:
        return f"dispatch_unknown={str(rb.get('dispatch'))[:20]}"
    return ""


# ================================================================ 闸④ 复检
def recheck(rb: dict, *, now: datetime | None = None) -> dict:
    """执行前实时复检档位。**只认 policy 的结果, 不自判**。

    为什么必须复检而不是复用 Runbook 里的 route: 规划与执行之间可能已经过了维护窗、
    已经拉了急停、已经因为别的动作连续失败而触发熔断。Runbook 里的 route 是"规划
    那一刻"的结论, 拿它去执行就是用过期授权做事。
    """
    out = {"ok": False, "route": policy.L0, "reason": DENY_ROUTE, "detail": "",
           "risk": "", "registered": False, "locked": False, "emergency_lock": False,
           "circuit_tripped": False, "engine": policy.ENGINE_NONE, "degraded": []}
    key = str(rb.get("action_key") or "")
    try:
        res = policy.evaluate(key, confidence=rb.get("confidence"),
                              ceiling=str(rb.get("ceiling_effective") or policy.L0),
                              now=now)
    except Exception as e:                  # 复检不得抛: 抛出去就等于放行(fail-closed)
        logger.warning("pgops_executor 复检异常(%s): %s", e.__class__.__name__, e)
        out["reason"] = DENY_ROUTE
        out["detail"] = f"policy_evaluate:{e.__class__.__name__}"
        out["degraded"].append(f"policy:evaluate:{e.__class__.__name__}")
        return out
    checks = res.get("checks") if isinstance(res.get("checks"), dict) else {}
    meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
    out["route"] = str(res.get("route") or policy.L0)
    out["engine"] = str(res.get("engine") or policy.ENGINE_NONE)
    out["locked"] = bool(res.get("locked"))
    out["emergency_lock"] = bool(checks.get("emergency_lock_on"))
    out["registered"] = bool(meta.get("registered"))
    out["risk"] = str(meta.get("risk") or "")
    out["degraded"] = [str(x) for x in (res.get("degraded") or ())]
    out["detail"] = _clip(res.get("route_reason") or "none")
    # 熔断可信度与 Planner 同口径: 只有被认可的引擎给出的计数才信。
    out["circuit_tripped"] = planner._circuit_tripped(res)
    out["ok"] = True
    return out


# ================================================================ 执行
def _argv(path: Path, rb: dict, *, dry_run: bool) -> list[str]:
    """构造子进程参数列表。**只放闭合词表里的值**(安全硬规则③)。

    `--action` 取自 PLAYBOOK 的 action_key(登记过的才走到这里), `--runbook-id` 是
    本回路自己按 `rb-<action>-<UTC小时桶>` 生成的。Analyst 的 evidence/cause/trigger
    与通知正文**一律不进 argv** —— 它们是自由文本, 一旦进 argv 就等于把注入面交给
    上游的数据质量。脚本要更多上下文应当自己查台账(按 runbook-id 索引)。
    """
    argv = [sys.executable, str(path),
            "--action", str(rb.get("action_key") or "none"),
            "--runbook-id", str(rb.get("runbook_id") or "none")]
    if dry_run:
        argv.append("--dry-run")
    return argv


def _parse_payload(stdout: str) -> tuple[dict, str]:
    """解析脚本 stdout 的最后一行 JSON 摘要。

    用 `json.loads` 而不是 `eval`/`literal_eval` 兜底: 硬规则①禁止用求值解析外部
    输入, 而子进程输出就是外部输入。解析不出来返回 ({}, 成因), **绝不抛** ——
    "脚本没按约定输出" 是执行结果的一部分, 不是一个让执行面崩掉的异常。
    """
    text = str(stdout or "").strip()
    if not text:
        return {}, "stdout_empty"
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj, ""
    return {}, "stdout_not_json"


def run_script(path: Path, rb: dict, *, dry_run: bool,
               timeout: float = DEFAULT_TIMEOUT) -> dict:
    """真跑一次白名单脚本。返回 dict 永不抛。

    `shell=False` 显式写出: 它是安全硬规则③的底线, 不该依赖"默认值恰好安全"。
    一旦有人为了少写两行把它改成 shell=True, diff 里就会明晃晃出现这一行的删除。
    """
    out = {"ok": False, "result": R_FAILED, "returncode": -1, "detail": "",
           "payload": {}, "elapsed_ms": 0.0}
    argv = _argv(path, rb, dry_run=dry_run)
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, shell=False, cwd=str(store.home()),
                              encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
        out["result"] = R_TIMEOUT
        # 超时的处置是"杀进程 + 记 timeout", 不是"重试": 重试一个跑不完的清理动作
        # 只会让磁盘更满。回滚方案在 Runbook 的 rollback 字段里, 由人决定。
        out["detail"] = f"timeout>{timeout:.0f}s"
        return out
    except OSError as e:
        out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
        out["result"] = R_FAILED
        out["detail"] = f"spawn:{e.__class__.__name__}"
        return out
    out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
    out["returncode"] = int(proc.returncode)
    payload, perr = _parse_payload(proc.stdout)
    out["payload"] = payload
    if perr:
        out["degraded"] = perr
    if proc.returncode == 0:
        out["ok"] = True
        out["result"] = R_DRY_RUN if dry_run else R_OK
        # 摘要优先取脚本自报的 summary, 其次 stderr 尾行, 最后回落到退出码
        out["detail"] = _safe(payload.get("summary") or proc.stderr.strip()
                              or f"exit=0 {perr}".strip())
    else:
        out["result"] = R_FAILED
        out["detail"] = _safe(f"exit={proc.returncode} {proc.stderr.strip() or perr}")
    return out


# ================================================================ INVALID 索引探测
def pg_readonly(query: str, params: tuple = ()) -> tuple[list[dict], str]:
    """只读查一次 PG。返回 (rows, error)。

    DSN 只从 env `PGOPS_PG_DSN` 取, 代码里不写任何默认连接串(硬规则②)。驱动缺失
    / 未配 DSN / 查询报错一律返回 error 而**不抛**: PG 不可用是本回路最该记录的
    事件, 不是让执行面崩掉的理由。异常消息只取类名, 不外泄 DSN(硬规则⑩)。
    """
    dsn = os.environ.get(store._ENV_PG_DSN, "").strip()
    if _off(store._ENV_PG_ENABLED) or not dsn:
        return [], store.PG_DISABLED
    mod = None
    for name in ("psycopg", "psycopg2"):
        try:
            mod = __import__(name)
            break
        except ImportError:
            continue
    if mod is None:
        return [], store.PG_UNAVAILABLE
    try:
        conn = mod.connect(dsn)
        try:
            cur = conn.cursor()
            cur.execute(query, params)          # 占位符 + 参数绑定, 禁拼接(硬规则⑤)
            cols = [d[0] for d in (cur.description or ())]
            rows = [dict(zip(cols, r, strict=False)) for r in (cur.fetchall() or ())]
        finally:
            conn.close()
    except Exception as e:                      # 驱动异常面太宽, 只记类名不外泄(硬规则⑩)
        logger.warning("pgops_executor PG 只读查询失败(%s)", e.__class__.__name__)
        return [], store.PG_ERROR
    return rows, ""


def invalid_indexes() -> dict:
    """探测 `CREATE INDEX CONCURRENTLY` 失败残留的 INVALID 索引。

    口径与 `store.recent_fail_count` 一致: **查不到时 count=-1 而不是 0**。0 的含义
    是"没有残留", 那是拿"PG 连不上"当"库很干净"; -1 让调用方必须显式处理"不知道"。

    本函数**只报告不处置**: 删索引不在 PLAYBOOK 里 ⇒ 闸①就产不出 Runbook ⇒
    结构上不可能被自动执行(见模块 docstring ④)。
    """
    out = {"ok": False, "count": -1, "rows": [], "state": "", "error": ""}
    if _off(_ENV_PG_CHECK):
        out["state"] = "disabled"
        out["error"] = "pg_check_disabled"
        return out
    rows, err = pg_readonly(_INVALID_INDEX_SQL)
    if err:
        out["state"] = err
        out["error"] = err
        return out
    out.update({"ok": True, "count": len(rows), "state": store.PG_OK,
                "rows": [{k: str(v) for k, v in r.items()} for r in rows]})
    return out


# ================================================================ 台账与回写
def _ledger(result: str, verdict: str, rb: dict, detail: str, *,
            executed: bool) -> None:
    """留痕。**executed 决定事件类型**(见模块 docstring 的台账口径)。"""
    event = EVENT_EXEC if executed else EVENT_SKIP
    scope = str(rb.get("action_key") or "none")
    ref = str(rb.get("runbook_id") or "none")
    store.ledger(event, verdict=verdict, scope=scope, ref_id=ref,
                 detail=_clip(f"{result}:{detail}"))


def _prior_decision(identifier: str) -> tuple[dict | None, str]:
    """读回审计行的当前人工决定。

    返回 (row, error)。**Executor 不得篡改人工审批记录**: `decide_audit` 的 SQL 会
    无条件覆盖 human_decision 列, 故必须先读回原值再原样传回 —— 人工批过的项即使
    执行失败, 台账上仍是 approved(批了 ≠ 跑成了, 两者是不同列的不同事实)。
    """
    got = store.get_audit(identifier)
    if not isinstance(got, dict) or not got.get("ok"):
        return None, str((got or {}).get("error") or "get_audit_failed")
    row = got.get("row")
    return (row if isinstance(row, dict) else None), ""


def _decision_of(row: dict | None, *, allowed: bool) -> str:
    prior = str((row or {}).get("human_decision") or "").strip()
    if prior in (store.DECISION_APPROVED, store.DECISION_REJECTED,
                 store.DECISION_FALSE_ALERT):
        return prior                      # 已有终态人工决定 ⇒ 原样保留
    return store.DECISION_APPROVED if allowed else store.DECISION_REJECTED


def _writeback(identifier: str, rb: dict, result: str, *, allowed: bool,
               degraded: list) -> tuple[str, bool]:
    """把执行结果写回 ops_audit.execute_result(唯一回写通道是 decide_audit)。

    为什么必须走 `decide_audit` 而不是自己 UPDATE: `record_audit` 结构上碰不到
    human_decision / execute_result 两列, 这是"Agent 侧不得自我提权"的设计。
    Executor 绕过它直接写 SQL, 就等于把这道结构防线拆了。
    """
    row, err = _prior_decision(identifier)
    if err:
        degraded.append(f"audit:read:{err}")
    decision = _decision_of(row, allowed=allowed)
    rec = store.decide_audit(identifier, decision, execute_result=result)
    if isinstance(rec, dict) and rec.get("ok") and rec.get("matched") is not False:
        aid = str((row or {}).get("audit_id") or rec.get("audit_id") or "none")
        return aid, True
    detail = str((rec or {}).get("error") or "unknown")
    # 回写失败 = review 的量化准入看不到这次执行, 属真实故障(不是"数据不完整")
    degraded.append(f"audit:writeback:{detail}")
    return str((row or {}).get("audit_id") or "none"), False


# ================================================================ 通知
def _notify_of(rb: dict, result: str, detail: str, *, notify_on: bool,
               degraded: list, verdict: str) -> str:
    """执行完成后的通知。**这是 `alert_auto` 的唯一合法发出点**。

    Planner 手里只有计划没有结果, 提前发就是谎报(执行失败时管理员会先收到一条
    "已完成")。故 L2 的"自动执行完成"通知只能由本函数在执行结束后发。
    """
    if not notify_enabled() or not notify_on:
        degraded.append(f"notify:skipped:action={rb.get('action_key')} 通知开关关闭")
        return "none"
    if result in (R_OK, R_DRY_RUN):
        ntype = "alert_auto"
        label = "[L2 自动执行完成]" if result == R_OK else "[L2 干跑完成]"
        title = f"{label} {rb.get('action_name')}"
    elif result in (R_FAILED, R_TIMEOUT):
        ntype = "execute_failed"
        title = f"[执行失败] {rb.get('action_name')}"
    else:
        # skipped: 闸门拦下不是故障, 也不该给管理员发"已完成"; 观测面可查台账。
        return "none"
    body = "\n".join((
        f"# 执行报告 · {rb.get('action_name')}",
        f"- 动作: {rb.get('action_key')}",
        f"- Runbook: {rb.get('runbook_id')}",
        f"- 档位: {rb.get('route')}(复检后)",
        f"- 结果: {result}",
        f"- 结论: {verdict}",
        f"- 详情: {detail}",
        "- 回滚方案: " + str(rb.get("rollback") or "none"),
        "- 验证方式: " + str(rb.get("verify") or "none"),
    ))
    note = notify.notify(ntype, title, body, runbook_id=str(rb.get("runbook_id") or ""))
    if note.get("ok"):
        return str(note.get("notify_id") or "none")
    degraded.append(f"notify:failed:{note.get('error') or 'unknown'}")
    return "none"


# ================================================================ 主入口
def _verdict(result: str, reason: str, *, hard: bool) -> str:
    """三分结论。incorrect 只由 hard 在现场置位(与 Planner 同口径):
    只有现场才知道失败的是脚本、是审计回写, 还是策略复检本身。"""
    if hard:
        return V_INCORRECT
    if result in (R_OK, R_DRY_RUN, R_FAILED, R_TIMEOUT):
        return V_CORRECT if result in (R_OK, R_DRY_RUN) else V_INCORRECT
    if reason in (DENY_DISPATCH, DENY_LOCK, DENY_CIRCUIT, DENY_RISK, DENY_DONE):
        return V_CORRECT          # 闸门拦对了, 不是故障
    return V_UNKNOWN              # 形状非法/未批准/档位被压低/脚本缺失 ⇒ 不敢报 correct


def execute_runbook(rb: dict, *, approved: bool = False, persist: bool = True,
                    notify_on: bool = True, dry_run: bool | None = None,
                    now: datetime | None = None,
                    timeout: float | None = None) -> dict:
    """执行一份 Runbook。返回键集**恒为 RESULT_KEYS 的 18 键**, 对调用方永不抛。

    `approved` 只对 dispatch=approve(L1) 有意义: 它必须由**审批端点**在鉴权后传入,
    Executor 自己不接受"从 Runbook 里读批准状态"—— 那等于让被执行的文档给自己授权。
    `dry_run` 缺省取 env(未配置即干跑)。
    """
    started = time.monotonic()
    ts = _ts_of(now)
    degraded: list = []
    run_id = str((rb or {}).get("runbook_id") or "none") if isinstance(rb, dict) else "none"
    out: dict = {
        "ok": False, "verdict": V_UNKNOWN, "exec_time": ts, "elapsed_ms": 0.0,
        "runbook_id": run_id, "audit_id": "none",
        "action_key": str((rb or {}).get("action_key") or "none") if isinstance(rb, dict) else "none",
        "action_name": str((rb or {}).get("action_name") or "none") if isinstance(rb, dict) else "none",
        "dispatch": str((rb or {}).get("dispatch") or planner.DISPATCH_DENY) if isinstance(rb, dict) else planner.DISPATCH_DENY,
        "route": policy.L0, "execute_result": R_SKIPPED, "returncode": -1,
        "dry_run": bool(dry_run_default() if dry_run is None else dry_run),
        "reason": "none", "detail": "none", "notify_id": "none",
        "invalid_indexes": -1, "degraded": degraded,
    }
    hard = False
    try:
        # ---- 闸① 形状
        shape = shape_error(rb)
        if shape:
            out["reason"], out["detail"] = DENY_SHAPE, _clip(shape)
            degraded.append(f"shape:{shape}")
            _ledger(R_SKIPPED, V_UNKNOWN, rb if isinstance(rb, dict) else {},
                    out["detail"], executed=False)
            return _settle(out, started, V_UNKNOWN)

        # ---- 闸② 幂等(断点续跑)
        prior_row: dict | None = None
        if persist:
            prior_row, perr = _prior_decision(run_id)
            if perr == "audit_not_found":
                # 审计行不在 ⇒ 没有可回写的落点, 跑了也留不下痕(红线②)。
                # 这不是"数据不完整", 是执行前置条件不成立 ⇒ 拒。
                out["reason"], out["detail"] = DENY_NOT_PERSISTED, _clip(perr)
                degraded.append(f"audit:{perr}")
                _ledger(R_SKIPPED, V_UNKNOWN, rb, out["detail"], executed=False)
                return _settle(out, started, V_UNKNOWN)
            if prior_row is not None:
                out["audit_id"] = str(prior_row.get("audit_id") or "none")
                done = str(prior_row.get("execute_result") or "").strip()
                if done in EXEC_TERMINAL:
                    out["reason"] = DENY_DONE
                    out["detail"] = _clip(f"已有终态结果={done}, 断点续跑跳过")
                    out["execute_result"] = done
                    degraded.append(f"idempotent:{done}")
                    _ledger(R_SKIPPED, V_CORRECT, rb, out["detail"], executed=False)
                    return _settle(out, started, V_CORRECT)

        # ---- 闸③ 授权
        disp = str(rb["dispatch"])
        if disp == planner.DISPATCH_AUTO:
            pass                            # L2: 维护窗内自动执行, 无需人工批准
        elif disp == planner.DISPATCH_APPROVE:
            if not approved:
                out["reason"] = DENY_APPROVAL
                out["detail"] = "L1 动作未获人工批准, 不得自动执行"
                degraded.append("approval:missing")
                _ledger(R_SKIPPED, V_UNKNOWN, rb, out["detail"], executed=False)
                return _settle(out, started, V_UNKNOWN)
        else:
            # suggest(L0)/deny: L0 的语义就是"只建议", 拿它去执行等于自行提权
            out["reason"] = DENY_DISPATCH
            out["detail"] = f"dispatch={disp} 不可执行(仅 auto/approve 可跑)"
            _ledger(R_SKIPPED, V_CORRECT, rb, out["detail"], executed=False)
            return _settle(out, started, V_CORRECT)

        # ---- 闸④ 复检
        rc = recheck(rb, now=now)
        out["route"] = rc["route"]
        for text in rc["degraded"]:
            if text not in degraded:
                degraded.append(f"policy:{text}")
        if not rc["ok"]:
            out["reason"], out["detail"] = DENY_ROUTE, rc["detail"] or "policy_recheck_failed"
            degraded.append(f"recheck:{out['detail']}")
            hard = True                     # 复检本身炸了 = 真故障
            _ledger(R_SKIPPED, V_INCORRECT, rb, out["detail"], executed=False)
            return _settle(out, started, V_INCORRECT)
        if rc["emergency_lock"]:
            out["reason"], out["detail"] = DENY_LOCK, rc["detail"] or "急停闸已拉下"
            _ledger(R_SKIPPED, V_CORRECT, rb, out["detail"], executed=False)
            return _settle(out, started, V_CORRECT)
        if rc["circuit_tripped"]:
            out["reason"] = DENY_CIRCUIT
            out["detail"] = _clip(f"窗口 {policy.FAIL_WINDOW_MINUTES} 分钟内失败次数已达阈值")
            _ledger(R_SKIPPED, V_CORRECT, rb, out["detail"], executed=False)
            return _settle(out, started, V_CORRECT)
        # 黑名单单一真值来自 OPA: Executor 只读 meta.risk, 不自带任何动作字面量
        if rc["risk"] == "black" or not rc["registered"]:
            out["reason"] = DENY_RISK
            out["detail"] = _clip(f"OPA 判定 risk={rc['risk'] or 'none'} "
                                  f"registered={rc['registered']}")
            _ledger(R_SKIPPED, V_CORRECT, rb, out["detail"], executed=False)
            return _settle(out, started, V_CORRECT)
        if rc["route"] != policy.L2 and disp == planner.DISPATCH_AUTO:
            # 规划时是 L2, 复检后掉档(出维护窗/配置不可信/被压低)⇒ 授权已过期
            out["reason"] = DENY_ROUTE
            out["detail"] = _clip(f"复检后档位={rc['route']}, 原 dispatch=auto 的授权已失效")
            degraded.append(f"route:downgraded:{rc['route']}")
            _ledger(R_SKIPPED, V_CORRECT, rb, out["detail"], executed=False)
            return _settle(out, started, V_CORRECT)

        # ---- 闸⑤ 白名单脚本
        path, serr = script_path(rb["script"])
        if serr:
            out["reason"] = DENY_SCRIPT
            # 对外只给脚本名, 不给绝对路径(硬规则⑩)
            out["detail"] = _clip(f"{serr}:script={str(rb['script'])[:60]}")
            # 脚本缺失是配置与代码不一致的真故障(PLAYBOOK 声明了却跑不了),
            # 且它会连续复现 ⇒ 让它进熔断计数, 别每轮都白试一次。
            hard = serr == SCRIPT_MISSING
            degraded.append(f"script:{serr}")
            _ledger(R_SKIPPED, V_INCORRECT if hard else V_UNKNOWN, rb,
                    out["detail"], executed=True)
            return _settle(out, started, V_INCORRECT if hard else V_UNKNOWN)

        # ---- 真跑
        limit = float(timeout) if isinstance(timeout, (int, float)) else timeout_seconds()
        res = run_script(path, rb, dry_run=out["dry_run"], timeout=limit)
        out["returncode"] = int(res["returncode"])
        out["execute_result"] = str(res["result"])
        out["detail"] = _safe(res["detail"])
        if res.get("degraded"):
            degraded.append(f"script:{res['degraded']}")
        # 超时与非零退出都是现场真故障(hard ⇒ incorrect ⇒ 进熔断计数);
        # dry_run / skipped 不算故障, 由 _verdict 另判。
        if res["result"] in (R_TIMEOUT, R_FAILED):
            hard = True

        # ---- INVALID 索引探测(只报告不处置)
        inv = invalid_indexes()
        out["invalid_indexes"] = int(inv["count"])
        if not inv["ok"]:
            # PG 查不到 ⇒ 不知道有没有残留, 记 unknown 缺口但不改变执行结论:
            # 清理动作本身可能已经成功, 不能因为"复核项查不到"就把它记成失败。
            degraded.append(f"pg:invalid_index:{inv['state'] or inv['error'] or 'unknown'}")
        elif inv["count"] > 0:
            names = ", ".join(f"{r.get('schema_name')}.{r.get('index_name')}"
                              for r in inv["rows"][:5])
            degraded.append(f"index:invalid:{inv['count']}({names})")

        # ---- 回写 + 留痕
        if persist:
            aid, ok_wb = _writeback(run_id, rb, out["execute_result"],
                                    allowed=True, degraded=degraded)
            out["audit_id"] = aid
            if not ok_wb:
                hard = True
        verdict = _verdict(out["execute_result"], out["reason"], hard=hard)
        _ledger(out["execute_result"], verdict, rb, out["detail"], executed=True)
        out["notify_id"] = _notify_of(rb, out["execute_result"], out["detail"],
                                      notify_on=notify_on, degraded=degraded,
                                      verdict=verdict)
        out["ok"] = verdict != V_INCORRECT
        out["verdict"] = verdict
        out["reason"] = "none" if verdict != V_UNKNOWN else out["reason"]
        return _settle(out, started, verdict)
    except Exception as e:                  # 对调用方永不抛, 但必须落 incorrect 台账
        logger.warning("pgops_executor 执行异常(%s): %s", e.__class__.__name__, e)
        degraded.append(f"executor:{e.__class__.__name__}")
        out["execute_result"] = R_FAILED
        out["detail"] = _clip(e.__class__.__name__)
        _ledger(R_FAILED, V_INCORRECT, rb if isinstance(rb, dict) else {},
                out["detail"], executed=True)
        return _settle(out, started, V_INCORRECT)


def _settle(out: dict, started: float, verdict: str) -> dict:
    out["verdict"] = verdict
    out["ok"] = verdict != V_INCORRECT
    out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
    return out


def execute_plan(plan: dict, *, approved: bool = False, persist: bool = True,
                 notify_on: bool = True, dry_run: bool | None = None,
                 now: datetime | None = None) -> dict:
    """批量执行一份 Planner 结果里的可执行项。

    只挑 `dispatch=auto` 的项, 以及(当 approved=True 时)`dispatch=approve` 的项。
    **不改变 Planner 的排序**: 它已按置信分降序, 高优先项先跑。单轮上限复用
    planner.max_runbooks(), 避免在 Planner 之外再定义一个"最多跑几个"的第二真值。
    """
    started = time.monotonic()
    ts = _ts_of(now)
    degraded: list = []
    results: list = []
    out = {"ok": False, "verdict": V_UNKNOWN, "exec_time": ts, "elapsed_ms": 0.0,
           "candidates": 0, "executed": 0, "skipped": 0, "results": results,
           "action_key": "none", "execute_result": R_SKIPPED,
           "degraded": degraded}
    if not isinstance(plan, dict):
        degraded.append("plan:not_dict")
        out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
        return out
    for text in (plan.get("degraded") or ()):
        if str(text) not in degraded:
            degraded.append(str(text))
    raw = plan.get("runbooks")
    rbs = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    cap = planner.max_runbooks()
    picked: list = []
    for rb in rbs:
        disp = str(rb.get("dispatch"))
        if disp == planner.DISPATCH_AUTO or (disp == planner.DISPATCH_APPROVE and approved):
            picked.append(rb)
    out["candidates"] = len(picked)
    if len(picked) > cap:
        degraded.append(f"executor:capped:{len(picked)}>{cap}")
        picked = picked[:cap]
    worst = V_CORRECT
    for rb in picked:
        one = execute_runbook(rb, approved=approved, persist=persist,
                              notify_on=notify_on, dry_run=dry_run, now=now)
        results.append(one)
        for text in (one.get("degraded") or ()):
            if text not in degraded:
                degraded.append(text)
        v = str(one.get("verdict"))
        if v == V_INCORRECT or one.get("execute_result") in (R_OK, R_DRY_RUN, R_FAILED, R_TIMEOUT):
            out["executed"] += 1
        else:
            out["skipped"] += 1
        # incorrect 压过一切, unknown 压过 correct(与 Planner._verdict 同口径)
        if v == V_INCORRECT:
            worst = V_INCORRECT
        elif v == V_UNKNOWN and worst != V_INCORRECT:
            worst = V_UNKNOWN
    if results:
        out["action_key"] = str(results[0].get("action_key") or "none")
        out["execute_result"] = str(results[0].get("execute_result") or R_SKIPPED)
    out["verdict"] = worst if results else V_CORRECT
    out["ok"] = out["verdict"] != V_INCORRECT
    out["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
    return out


def run_execute(plan: dict | None = None, *, persist: bool = True,
                notify_on: bool = True, dry_run: bool | None = None,
                now: datetime | None = None) -> dict:
    """跑一轮执行: plan 缺省时内部调 `planner.run_plan`。

    与 Planner/Analyst 的入口同形(便于 routes 与 demo 用同一套装配), 且**永不抛**。
    """
    src = plan if isinstance(plan, dict) else planner.run_plan(
        {}, persist=persist, notify_on=False, now=now)
    return execute_plan(src, persist=persist, notify_on=notify_on,
                        dry_run=dry_run, now=now)


def status() -> dict:
    """观测面自检(只读)。"""
    root = scripts_root()
    registered = sorted({str(r.get("script") or "").strip()
                         for r in planner.PLAYBOOK} - {"", "none"})
    resolved, missing = [], []
    for name in registered:
        _p, err = script_path(name)
        (missing if err else resolved).append(f"{name}:{err}" if err else name)
    fails = store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES)
    return {"ok": True, "scope": SCOPE, "scripts_root_exists": root.is_dir(),
            "scripts_registered": len(registered), "scripts_resolved": len(resolved),
            "scripts_missing": missing, "resolved": resolved,
            "timeout_seconds": timeout_seconds(), "dry_run_default": dry_run_default(),
            "notify_enabled": notify_enabled(),
            "fail_window_minutes": policy.FAIL_WINDOW_MINUTES,
            "recent_fail_count": int(fails.get("count", -1)),
            "fail_count_ok": bool(fails.get("ok")),
            "playbook_actions": len(planner.PLAYBOOK)}
