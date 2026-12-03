"""PG 运维自治回路 · Planner 规划面(根因 → Runbook 七要素 → 档位 → 审批/通知分流)

蓝本对应关系
------------------------------------------------------------------
蓝本《将传统的 Postg...》的 Planner 层做三件事: 把 Analyst 的根因翻成一份可执行
Runbook、查一份 `DANGEROUS_ACTIONS` 黑名单决定要不要人审、把待审项推到钉钉。
本模块保留这个形状, 但三处实现全部换掉, 每一处都对应蓝本的一个真实缺陷:

    ① 蓝本 BUG#1 —— 熔断窗口的 SQL 写成 `ts >= now() - INTERVAL '%s minutes'`,
       占位符落在字符串字面量内部, psycopg2 不替换 ⇒ 窗口恒失效 ⇒ "连续失败熔断"
       形同虚设, L2 自动执行在连续报错时照样放行。
       本模块的修法不是"把 SQL 写对"(那已在 store.recent_fail_count 里改成参数绑定
       的时间串比较), 而是**结构上不给 Planner 写 SQL 的机会**: 计数一律取
       `store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES, ...)`,
       窗口只有 policy 一处真值。Planner 侧再抄一份窗口常量, 就是 BUG#1 的复发路径。

    ② 蓝本 BUG#2 —— 黑名单有两份: rego 策略里一份(action_meta), 钉钉回调侧另抄一份
       `DANGEROUS_ACTIONS`, 改一处忘一处 ⇒ 策略判 black 的动作仍可能走自动执行。
       本模块**不自带任何黑名单字面量**: `policy.is_blacklisted` / `policy.risk_of` /
       `policy.max_autonomy` 全部由 OPA catalog 派生(catalog 又派生自 rego 的
       action_meta)。Playbook 里写的 risk_level 只是"本模块认为它是几级", 与 OPA
       不一致时**以 OPA 为准并降级上报**(risk_mismatch), 而不是就地覆盖。

    ③ 蓝本的 Runbook 正文由 LLM 自由生成 ⇒ 同一根因两次生成的步骤可能不同, 而下游
       Executor 真会照着执行。本模块的 Runbook **全部来自 PLAYBOOK 数据表**:
       steps/rollback/verify/script 都是写死的行, LLM 一个字都不参与。Analyst 的
       root_cause 只提供"选哪一行"的索引(action_key)与证据文本。

Runbook 七要素(每一要素在任何路径下都非空, 红线③)
------------------------------------------------------------------
    ① trigger   触发条件: 指标 + 方向 + 阈值 + 连续周期(可复现的结构化串)
    ② cause     根因: 来自 Analyst 的确定性规则表, 不是自由文本
    ③ action    动作: action_key + action_name + 白名单脚本名(**不是 shell 串**)
    ④ risk      风险: risk_level(PLAYBOOK 声明, 与 OPA action_meta 交叉校验)
    ⑤ autonomy  档位: policy.evaluate 的 route(L0/L1/L2) + 请求档位 + 理由
    ⑥ steps     步骤: 有序的人类可读步骤(审批人看的就是这个)
    ⑦ guard     护栏: rollback(回滚方案) + verify(执行后的验证方式)
缺任一要素的 Runbook 不得进入审批队列 —— 审批人无法判断"这一步能不能撤", 而
"不可撤销的动作被批准执行"是本回路最贵的失败模式。故 PLAYBOOK 未登记的 action_key
一律产出 `skipped` 项 + unknown 台账, 绝不产出一份半截 Runbook。

档位分流(与 policy 的 route 一一对应, Planner 不自造档位语义)
------------------------------------------------------------------
    L0  仅建议: 落 audit(留样本), **不发通知、不生成工单**
    L1  待人审: 落 audit + notify("alert_pending"), dispatch="approve"
    L2  自动执行: 落 audit, dispatch="auto", **通知由 Executor 发**
为什么 L0 也要落 audit: review 的量化准入(L0→L1 需 7 天 10 个样本)只认
`store.audit_stats`, 而它的取数源就是 ops_audit。只记 L1/L2 的话, 一个动作在被批准
过一次之前永远凑不满样本 ⇒ 档位永远升不上去, 自治回路停在 L0 死锁。L0 的 audit 行
`human_decision` 恒为 pending, 不参与"已裁决准确率"的分母(audit_stats 用 decided 计数)。
为什么 L2 不由 Planner 发通知: `alert_auto` 的语义是"自动执行**完成**", Planner 手里
只有计划没有结果。提前发就是谎报 —— 执行失败时管理员会先收到一条"已完成"。

熔断与急停
------------------------------------------------------------------
`policy.evaluate` 内部已把 emergency_lock / 配置不可信 / OPA 不可达 / 熔断计数四道闸
串好, Planner 只读结果不自判。唯一额外动作: 当 checks 显示 `is_circuit_tripped` 为真
时发一条 `circuit_break`(critical) 通知 —— 熔断是"自动执行已被压制"的状态变更, 必须
让管理员知道, 否则他只会看到"L2 怎么不动了"。通知失败只降级(用户裁定④)。

红线对齐
------------------------------------------------------------------
    ① 敏感数据不进 Prompt/不出对外视图: 本模块不调用 LLM; Runbook 正文只含指标名、
      数值、阈值、脚本名与步骤文本, 不含 SQL 原文/DSN/绝对路径。通知正文经 notify 侧
      二次脱敏。
    ② 不允许静默失败: 降级三件套(degraded 列表 + logger + store.ledger); 被黑名单
      拦下、PLAYBOOK 未登记、档位被压低, 全部进 `skipped` 可见。
    ③ 关键字段任何路径非空: `run_plan()` 返回键集恒为 RESULT_KEYS; 无根因时
      action_key="none"、route="L0"、runbooks=[]。
    ⑩ 不外泄内部细节: 异常只回显 `exc.__class__.__name__` + 截断文本。
"""

import logging
import os
import time
from datetime import UTC, datetime

from services import pgops_analyst_service as analyst
from services import pgops_notify_service as notify
from services import pgops_policy_service as policy
from services import pgops_store_service as store

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- env 旋钮
_ENV_MAX_RUNBOOKS = "PGOPS_PLANNER_MAX_RUNBOOKS"
_ENV_MAINTAIN_OVERRIDE = "PGOPS_PLANNER_MAINTAIN_OVERRIDE"
_ENV_NOTIFY = "PGOPS_PLANNER_NOTIFY"          # off/false/0/no ⇒ 只落台账不发通知

DEFAULT_MAX_RUNBOOKS = 5
MAX_MAX_RUNBOOKS = 20

#: Runbook 幂等桶。id 里只精确到小时 ⇒ 同一动作同一小时内重复规划**只刷新一行审计**,
#: 不会把 review 的样本数灌成"刷出来的档位"(ops_audit.runbook_id 是 UNIQUE)。
#: 小时粒度对量化准入足够: L0→L1 要 7 天 10 个样本, 巡检是按分钟跑的。
RUNBOOK_ID_PREFIX = "rb"
RUNBOOK_BUCKET_LEN = 13          # "2026-11-06T14" —— ISO 串前 13 位即 UTC 小时
MAX_RUNBOOK_ID = 120
MAX_TEXT = 400

# ---------------------------------------------------------------- 台账与结论
SCOPE = "planner"
EVENT_PLAN = "plan"
EVENT_PLAN_SKIP = "plan_skip"
# 刻意**不用** store.EVENT_EXECUTE: 那是 Executor 真实执行的留痕, 也是
# `recent_fail_count()` 熔断计数的唯一来源。规划失败不该触发自动执行熔断。

V_CORRECT = "correct"
V_INCORRECT = "incorrect"
V_UNKNOWN = "unknown"

#: unknown 级降级: 不是故障, 但足以让整体结论停在"不知道"。
UNKNOWN_GAPS = ("config:locked", "analysis:no_verdict", "playbook:unregistered")
#: 软缺口: 不改整体结论, 但必须可见。被拦下不是故障(拦对了), 但必须能查到拦了谁。
SOFT_GAPS = ("notify:skipped", "risk:mismatch", "circuit:tripped",
             "runbook:capped", "action:blacklisted")

#: 分流去向。与 policy.ROUTES 一一对应, 不自造第四种。
DISPATCH_SUGGEST = "suggest"      # L0: 只落审计, 等人自己看观测面
DISPATCH_APPROVE = "approve"      # L1: 已发待审通知, 等 decide_audit
DISPATCH_AUTO = "auto"            # L2: 交给 Executor 在维护窗内自动执行
DISPATCH_DENY = "deny"            # 黑名单/未登记/档位非法: 什么都不做
DISPATCHES = (DISPATCH_SUGGEST, DISPATCH_APPROVE, DISPATCH_AUTO, DISPATCH_DENY)

_DISPATCH_BY_ROUTE = {policy.L0: DISPATCH_SUGGEST,
                      policy.L1: DISPATCH_APPROVE,
                      policy.L2: DISPATCH_AUTO}

SEVEN_ELEMENTS = ("trigger", "cause", "action", "risk", "autonomy", "steps", "guard")

# ---------------------------------------------------------------- Playbook
# Playbook 是**数据不是代码**: 加一个动作 = 加一行, 不改分流逻辑。
#   script  只写白名单脚本的**文件名**(不含路径、不含参数串)。Executor 侧把它拼成
#           `subprocess.run([...])` 的参数列表; 这里若写成 shell 串, 就等于把
#           安全硬规则③(禁 shell=True / 禁拼接)的责任推给下游去猜。
#   ceiling 本动作**愿意请求的最高档位**。与 Analyst 的 rule.ceiling 同值, 但真值
#           只认这里一处: Analyst 的 ceiling 是"这条判定规则敢要到几档", Playbook
#           的 ceiling 是"这个动作本身最多能被授权到几档", 二者取小(见 _ceiling)。
#   risk    与 OPA action_meta 的 risk 交叉校验; 不一致 ⇒ 以 OPA 为准 + 降级上报。
PLAYBOOK_KEYS = ("action_key", "action_name", "risk_level", "ceiling", "script",
                 "trigger_hint", "steps", "rollback", "verify", "notify_type")

PLAYBOOK = (
    {"action_key": "disk_clean_logs", "action_name": "清理过期日志与临时文件",
     "risk_level": "low", "ceiling": policy.L2, "script": "pgops_disk_clean.py",
     "trigger_hint": "磁盘占用 >= 90% 且连续多个采集周期未回落",
     "steps": ("确认磁盘占用与保留期策略",
               "按保留期清理归档日志与临时文件(不触碰数据目录)",
               "复核清理后的磁盘占用"),
     "rollback": "清理动作只删匹配保留期的日志/临时文件, 不可逆; 回滚方式为从备份恢复被删归档",
     "verify": "再次采集 disk_used_pct, 应低于触发阈值且无 PG 启动/恢复报错",
     "notify_type": "alert_pending"},
    {"action_key": "disk_usage_review", "action_name": "磁盘占用趋势复核",
     "risk_level": "low", "ceiling": policy.L0, "script": "",
     "trigger_hint": "磁盘占用 >= 80%(未到清理阈值)",
     "steps": ("查看近 7 天 disk_used_pct 基线与偏离",
               "核对表/索引膨胀与日志保留期配置",
               "给出扩容或清理建议(不执行)"),
     "rollback": "纯复核动作, 无副作用, 无需回滚",
     "verify": "复核结论已记录进日报, 且未产生任何写操作",
     "notify_type": "report_daily"},
    {"action_key": "cache_hit_review", "action_name": "缓存命中率与索引复核",
     "risk_level": "low", "ceiling": policy.L0, "script": "",
     "trigger_hint": "缓存命中率 <= 90%",
     "steps": ("核对 shared_buffers / effective_cache_size 配置",
               "定位命中率最低的库与表",
               "给出索引或配置调整建议(不执行 DDL)"),
     "rollback": "纯复核动作, 无副作用, 无需回滚",
     "verify": "复核结论已记录进日报, 且未产生任何 DDL",
     "notify_type": "report_daily"},
    {"action_key": "lock_wait_inspect", "action_name": "锁等待来源排查",
     "risk_level": "low", "ceiling": policy.L0, "script": "",
     "trigger_hint": "锁等待数 >= 10",
     "steps": ("列出当前锁等待链与持锁会话",
               "区分长事务、空闲事务与 DDL 锁",
               "给出处置建议(是否终止会话由人工决定)"),
     "rollback": "纯排查动作, 无副作用; 终止会话属人工决定, 不在本 Runbook 内",
     "verify": "排查结论已记录进日报, 锁等待数趋势已被下一轮巡检跟踪",
     "notify_type": "report_daily"},
    {"action_key": "conn_pressure_review", "action_name": "连接压力与连接池复核",
     "risk_level": "low", "ceiling": policy.L0, "script": "",
     "trigger_hint": "活跃连接数 >= 100",
     "steps": ("核对 max_connections 与连接池上限",
               "定位连接来源应用与空闲连接占比",
               "给出连接池参数调整建议(不改配置)"),
     "rollback": "纯复核动作, 无副作用, 无需回滚",
     "verify": "复核结论已记录进日报, 连接数趋势已被下一轮巡检跟踪",
     "notify_type": "report_daily"},
)

#: PLAYBOOK 索引(action_key → 行)。构造期建一次: 未登记的 action_key 必须在
#: **规划时立刻可见**(skipped + 台账), 而不是等到 Executor 找不到脚本才报错。
PLAYBOOK_BY_KEY = {str(row["action_key"]): row for row in PLAYBOOK}

#: Runbook 的对外键集(红线③: 任何路径恒定, 全降级路径同样满足)。
RUNBOOK_KEYS = ("runbook_id", "trigger", "cause", "action_key", "action_name",
                "script", "risk_level", "risk_declared", "autonomy", "route",
                "route_reason", "ceiling_requested", "ceiling_effective", "steps",
                "rollback", "verify", "dispatch", "confidence", "evidence",
                "circuit_tripped", "audit_id", "notify_id")

#: 被拦下的项(黑名单/未登记/超上限)的键集。
SKIP_KEYS = ("action_key", "reason", "detail", "dispatch")

#: `run_plan()` 返回结构的键集。
RESULT_KEYS = ("ok", "verdict", "plan_time", "elapsed_ms", "analysis_verdict",
               "root_causes", "runbooks", "skipped", "action_key", "route",
               "autonomy_upper", "audit_id", "notify_id", "dispatch",
               "circuit_tripped", "emergency_lock", "engine", "mode", "degraded")

STATUS_KEYS = ("llm_used", "playbook_actions", "max_runbooks", "dispatches",
               "seven_elements", "notify_enabled", "maintain_override",
               "blacklist_source", "fail_window_minutes", "config_locked",
               "lock_reason", "engine", "mode")

_FALSEY = ("off", "false", "0", "no")


# ---------------------------------------------------------------- 取值容错
def _num(value: object, default: float = 0.0) -> float:
    """float 容错(与 analyst._num 同源语义): 缺失/NULL/畸形回落 default, 绝不抛。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clip(text: object, limit: int = MAX_TEXT) -> str:
    """合并空白 + 截断。Runbook 正文会进通知与审计, 不定长就等于把上游的自由文本
    原样搬进审计表(而审计表是量化准入的取数源, 灌进去的垃圾会一直留着)。"""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


def _safe_err(exc: BaseException) -> str:
    """异常 → 可回显短串(安全硬规则⑩): 只给类名 + 截断文本, 完整信息进日志。"""
    name = exc.__class__.__name__
    text = _clip(str(exc), 160)
    return f"{name}: {text}" if text else name


def _degrade(degraded: list, ref: str, exc: BaseException,
             *, verdict: str = V_INCORRECT, detail: str = "") -> None:
    """降级三件套: 进 degraded 列表 + 写日志 + 写台账(红线②不许静默)。"""
    text = detail or _safe_err(exc)
    degraded.append(f"{ref}:{text}")
    logger.warning("pgops planner %s 降级: %s", ref, text)
    store.ledger(EVENT_PLAN_SKIP, verdict=verdict, scope=SCOPE, ref_id=ref, detail=text)


def _note(degraded: list, ref: str, detail: str, *, verdict: str = V_UNKNOWN) -> None:
    """非异常的降级(未登记动作/风险不一致/熔断/超上限): 同样三件套, 只是没有 exc。"""
    degraded.append(f"{ref}:{detail}")
    logger.info("pgops planner %s: %s", ref, detail)
    store.ledger(EVENT_PLAN_SKIP, verdict=verdict, scope=SCOPE, ref_id=ref, detail=detail)


def _clamp_int(raw: object, default: int, lo: int, hi: int) -> int:
    val = _int(raw, -1)
    if val < 0:
        return default
    return min(max(val, lo), hi)


def _flag_env(name: str, default: bool = False) -> bool:
    """布尔 env: 只有显式写 off/false/0/no 才关(与 notify.forward_enabled 同语义)。"""
    raw = str(os.environ.get(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw not in _FALSEY


def max_runbooks() -> int:
    """单轮最多产出多少份 Runbook。上限不是为了性能: 一次巡检若产出几十份待审工单,
    审批人会开始批量点"同意"(审批疲劳), 那比不审批更危险。"""
    return _clamp_int(os.environ.get(_ENV_MAX_RUNBOOKS, "").strip() or None,
                      DEFAULT_MAX_RUNBOOKS, 1, MAX_MAX_RUNBOOKS)


def notify_enabled() -> bool:
    """规划面是否发通知。关掉只影响 notify 调用, **不影响 audit 落盘**(台账即真值)。"""
    return _flag_env(_ENV_NOTIFY, default=True)


def maintain_override() -> bool:
    """是否向 policy 声明"人工已授权维护窗动作"。默认 False —— 提权必须由人显式打开,
    Agent 不能自己给自己开这个开关(蓝本 L783 的档位纪律)。"""
    return _flag_env(_ENV_MAINTAIN_OVERRIDE, default=False)


# ---------------------------------------------------------------- 时间与标识
def _now_of(now: datetime | None) -> datetime:
    """只吃 `datetime | None`(与 analyst._now_of 同签名): 传字符串会在 tzinfo 判断处
    直接 AttributeError, 而不是被静默当成"现在"。"""
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=UTC)
    return datetime.now(UTC)


def _ts_of(now: datetime | None) -> str:
    """与 store.utcnow() 同格式(秒精度 + `+00:00`), 保证跨模块时间串可字典序比较。"""
    if now is None:
        return store.utcnow()
    return _now_of(now).astimezone(UTC).replace(microsecond=0).isoformat()


def runbook_id(action_key: object, ts: str) -> str:
    """幂等 Runbook 标识: `rb-<action_key>-<UTC 小时>`。

    ★ 只精确到小时(见 RUNBOOK_BUCKET_LEN 注释): 精确到秒的话, 每分钟跑一次巡检就会
      每分钟新增一行审计, review 的"10 个样本"半小时就凑满 —— 那不是挣来的档位。
    ★ 不含随机数/进程号: 同一小时内重跑必须拿到同一个 id, 才能命中
      ops_audit 的 ON CONFLICT 幂等分支(安全硬规则⑦也禁止用随机数做标识)。
    """
    ak = _clip(action_key, 60) or analyst.NO_ACTION
    bucket = str(ts or "")[:RUNBOOK_BUCKET_LEN]
    return _clip(f"{RUNBOOK_ID_PREFIX}-{ak}-{bucket}", MAX_RUNBOOK_ID)


# ---------------------------------------------------------------- Playbook 查询
def playbook_for(action_key: object) -> dict:
    """取 Playbook 行。**未登记返回空 dict 而不是 None**: 调用方一律用 `.get()` 取值,
    少一次 None 判断就少一条 KeyError 路径(红线③)。"""
    return PLAYBOOK_BY_KEY.get(str(action_key or "").strip(), {})


def known_action(action_key: object) -> bool:
    return str(action_key or "").strip() in PLAYBOOK_BY_KEY


def _ceiling(want: object, row: dict) -> str:
    """请求档位 = min(Analyst 规则愿意要的, Playbook 动作本身能被授权到的)。

    两者取小是 fail-closed 的方向: 任一侧保守, 结果就保守。非法值一律回落 L0。
    """
    rank = policy.RANK
    candidates = [rank.get(str(want or "").strip()), rank.get(str(row.get("ceiling") or "").strip())]
    vals = [c for c in candidates if isinstance(c, int)]
    if not vals:
        return policy.L0
    return policy.ROUTES[min(vals)] if min(vals) in rank.values() else policy.L0


def _trigger_text(rc: dict, row: dict) -> str:
    """要素①: 结构化触发条件。只用**数值与指标名**(红线①), 不带上游自由文本。"""
    ev = _clip(rc.get("evidence"), 160)
    hint = _clip(row.get("trigger_hint"), 120)
    return _clip(f"{hint} | 证据: {ev}" if ev else hint, MAX_TEXT) or "unknown"


def _steps_text(row: dict) -> str:
    """要素⑥: 有序步骤拍平成 `1. … 2. …`。审批人看的是这一段, 故必须非空。"""
    items = [_clip(s, 120) for s in (row.get("steps") or ()) if _clip(s, 120)]
    if not items:
        return "无步骤(纯复核动作)"
    return _clip(" ".join(f"{i}. {s}" for i, s in enumerate(items, 1)), MAX_TEXT)


# ---------------------------------------------------------------- 拒绝理由常量
# 写成模块级常量而不是就地拼串: 观测面按 `_SKIP_REASON_BY_PREFIX` 的前缀把理由
# 映射成稳定机器标签, 若理由串在多处各写一遍(蓝本 BUG#2 的漂移形态), 映射就会失配
# 并静默回落到 "route_denied" —— 那正是"静默失败"的入口。
REASON_NO_PLAYBOOK = "PLAYBOOK 未登记此动作: 七要素无来源, 不产出 Runbook(fail-closed)"
REASON_BLACKLISTED = "OPA 动作目录判为黑名单/最高风险: 永不自动执行, 也不进审批队列"
REASON_BLACKLIST_UNVERIFIED = "OPA 动作目录不可用, 未登记动作一律按黑名单处理(fail-closed)"
REASON_ROUTE_DENY = "策略引擎未放行任何执行档位"

#: 档位 → 人话标签(要素⑤ autonomy 的展示面)。审批人看的是这一句, 不是 "L1"。
AUTONOMY_LABELS = {policy.L0: "仅建议(不生成工单、不执行)",
                   policy.L1: "待人工审批后执行",
                   policy.L2: "维护窗内自动执行"}

#: route_reason → skipped.reason 的稳定机器标签(观测面按标签聚合, 不解析中文)。
_SKIP_REASON_BY_PREFIX = (
    (REASON_NO_PLAYBOOK, "playbook_unregistered"),
    (REASON_BLACKLISTED, "blacklisted"),
    (REASON_BLACKLIST_UNVERIFIED, "blacklist_unverified"),
    (REASON_ROUTE_DENY, "route_denied"),
)


# ---------------------------------------------------------------- 结论与熔断判定
def _verdict(degraded: list, *, hard: bool = False) -> str:
    """三分结论(安全硬规则强制项③)。

    hard ⇒ incorrect(真实故障: 审计/通知台账写不进去、规划本身抛异常);
    有 unknown 级缺口 ⇒ unknown(数据不完整或人为未启用, 绝不谎报 correct);
    否则 correct。软缺口(SOFT_GAPS)不改结论, 但已在 degraded 里可见。
    """
    if hard:
        return V_INCORRECT
    for item in degraded or ():
        if str(item).startswith(UNKNOWN_GAPS):
            return V_UNKNOWN
    return V_CORRECT


def _circuit_tripped(res: object) -> bool:
    """从 `policy.evaluate` 结果里读"熔断是否真的触发了"。

    ★ 三重门是本函数存在的唯一理由: `policy._DEFAULT_CHECKS["is_circuit_tripped"]`
      的初值就是 **True**(fail-closed 的默认值), 而「请求档位=L0 的短路路径」与所有
      上锁路径都**不会**用 rego 回传的 checks 去覆盖它。直接读
      `checks["is_circuit_tripped"]` 的话, 每一次 L0 规划都会发一条 `circuit_break`
      (critical)通知 —— 误报的告警比没有告警更贵, 因为它教会管理员忽略 critical。
      故只有"确实问过 OPA 且 OPA 正常回话"时, 这个布尔值才有语义。
    """
    if not isinstance(res, dict):
        return False
    if res.get("locked") or not res.get("ok"):
        return False
    if str(res.get("engine") or "") not in (policy.ENGINE_HTTP, policy.ENGINE_EVAL):
        return False
    checks = res.get("checks")
    return bool(isinstance(checks, dict) and checks.get("is_circuit_tripped"))


# ---------------------------------------------------------------- Runbook 构造
def build_runbook(rc: object, *, ts: str = "", degraded: list | None = None,
                  now: datetime | None = None, cat: dict | None = None) -> dict:
    """一条根因 → 一份 Runbook(七要素齐备)。**永不抛、永不缺键**(红线③)。

    `cat` 是调用方传进来的 OPA 动作目录快照: 同一轮规划里所有根因共用一次 catalog
    查询, 避免 N 条根因打 N 次子进程。缺省 None 时 `policy.is_blacklisted` 会自己去
    取(单次调用场景够用)。
    """
    gaps = degraded if isinstance(degraded, list) else []
    src = rc if isinstance(rc, dict) else {}
    ak = str(src.get("action_key") or "").strip() or analyst.NO_ACTION
    row = playbook_for(ak)
    stamp = ts or _ts_of(now)
    conf = _num(src.get("confidence"))

    # 基座先铺满 22 个键: 任何一条提前 return 的路径都自带完整键集(红线③)。
    # risk_level 初值是 "black" —— 在与 OPA 交叉校验之前, 一律按最高风险对待。
    rb = dict.fromkeys(RUNBOOK_KEYS, "")
    rb.update({
        "runbook_id": runbook_id(ak, stamp),
        "action_key": ak,
        "action_name": _clip(row.get("action_name") or src.get("action_name"), 120) or ak,
        "script": _clip(row.get("script"), 120) or "none",
        "trigger": _trigger_text(src, row),
        "cause": _clip(src.get("cause"), 200) or "unknown",
        "steps": _steps_text(row),
        "rollback": _clip(row.get("rollback"), MAX_TEXT) or "none",
        "verify": _clip(row.get("verify"), MAX_TEXT) or "none",
        "risk_level": "black",
        "risk_declared": "black",
        "evidence": _clip(src.get("evidence"), 200) or "none",
        "confidence": round(conf, 2),
        "route": policy.L0,
        "ceiling_requested": policy.L0,
        "ceiling_effective": policy.L0,
        "autonomy": AUTONOMY_LABELS[policy.L0],
        "route_reason": REASON_ROUTE_DENY,
        "dispatch": DISPATCH_DENY,
        "circuit_tripped": False,
        "audit_id": "none",
        "notify_id": "none",
    })

    # 闸①: PLAYBOOK 未登记 ⇒ 七要素无来源, 绝不产出半截 Runbook 进审批队列。
    if not row:
        rb["route_reason"] = REASON_NO_PLAYBOOK
        _note(gaps, "playbook:unregistered", f"action={ak} 未在 PLAYBOOK 登记")
        return rb

    declared = _clip(row.get("risk_level"), 20) or "low"
    rb["risk_declared"] = declared
    rb["risk_level"] = declared

    # 闸②: 黑名单。真值只来自 OPA catalog, 本模块不持有任何黑名单字面量。
    #   catalog 可用 ⇒ verdict=correct(拦对了, 是确定结论);
    #   catalog 不可用 ⇒ verdict=unknown(无从证实, 但仍按黑名单处理 = fail-closed)。
    if policy.is_blacklisted(ak, cat):
        cat_ok = bool(isinstance(cat, dict) and cat.get("ok") and cat.get("actions"))
        rb["risk_level"] = policy.risk_of(ak, cat)[0]
        rb["route_reason"] = REASON_BLACKLISTED if cat_ok else REASON_BLACKLIST_UNVERIFIED
        rb["dispatch"] = DISPATCH_DENY
        _note(gaps, "action:blacklisted",
              f"action={ak} risk={rb['risk_level']} catalog_ok={cat_ok}",
              verdict=V_CORRECT if cat_ok else V_UNKNOWN)
        return rb

    # 闸③: 档位。请求档位 = min(Analyst 敢要的, Playbook 允许被授权到的)。
    ceiling_req = _ceiling(src.get("ceiling"), row)
    rb["ceiling_requested"] = ceiling_req
    try:
        # 熔断窗口只有 policy 一处真值(蓝本 BUG#1 的修法), 本模块不写任何 SQL。
        fails = store.recent_fail_count(window_minutes=policy.FAIL_WINDOW_MINUTES, action_key=ak)
        res = policy.evaluate(ak, confidence=conf, ceiling=ceiling_req,
                              recent_fail_count=fails.get("count"),
                              is_maintain_override=maintain_override(), now=now)
    except Exception as exc:      # 宽兜底是契约: 对调用方永不抛, 一律转降级
        _degrade(gaps, "policy:evaluate", exc)
        return rb                    # route=L0 / dispatch=deny 已在基座里

    for item in (res.get("degraded") or ()):
        text = str(item)
        if text and text not in gaps:
            gaps.append(text)

    # 交叉校验 Playbook 声明的风险与 OPA action_meta 的风险。不一致时**以 OPA 为准**
    # 并把两侧都留在 Runbook 里(risk_level / risk_declared), 不就地覆盖 —— 覆盖掉
    # 声明值就等于销毁"两份真值曾经不一致"的证据(蓝本 BUG#2 的复发路径)。
    meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
    opa_risk = str(meta.get("risk") or "").strip()
    if meta.get("registered") and opa_risk in policy.RISKS and opa_risk != declared:
        rb["risk_level"] = opa_risk
        _note(gaps, "risk:mismatch",
              f"action={ak} playbook={declared} opa={opa_risk}, 以 OPA action_meta 为准")

    route = str(res.get("route") or policy.L0)
    if route not in policy.ROUTES:
        route = policy.L0            # 未知档位一律回落最保守档(硬规则强制项③)
    ce = str(res.get("ceiling_effective") or policy.L0)
    rb["route"] = route
    rb["ceiling_effective"] = ce if ce in policy.ROUTES else policy.L0
    rb["route_reason"] = _clip(res.get("route_reason"), MAX_TEXT) or REASON_ROUTE_DENY
    rb["dispatch"] = _DISPATCH_BY_ROUTE.get(route, DISPATCH_DENY)
    rb["autonomy"] = AUTONOMY_LABELS.get(route, AUTONOMY_LABELS[policy.L0])
    rb["circuit_tripped"] = _circuit_tripped(res)
    return rb


def _reason_of(rb: dict) -> str:
    """route_reason(人话) → skipped.reason(机器标签)。未命中回落 route_denied。"""
    text = str(rb.get("route_reason") or "")
    for prefix, label in _SKIP_REASON_BY_PREFIX:
        if text.startswith(prefix):
            return label
    return "route_denied"


def _skip_of(rb: dict, reason: str, detail: str = "") -> dict:
    """被拦下的项 → SKIP_KEYS 四键结构(键集恒定, 红线③)。"""
    out = dict.fromkeys(SKIP_KEYS, "")
    out.update({"action_key": str(rb.get("action_key") or analyst.NO_ACTION),
                "reason": reason,
                "detail": _clip(detail or rb.get("route_reason"), MAX_TEXT) or "none",
                "dispatch": DISPATCH_DENY})
    return out


def to_markdown(rb: dict) -> str:
    """Runbook → 审计正文(`store.record_audit(suggestion_text=…)`)。

    只含标量与步骤文本: 不含 SQL 原文、DSN、绝对路径(红线①)。审批人靠这一段
    判断"这一步能不能撤", 故七要素逐项列出, 缺项也显式写成 none/unknown。
    """
    src = rb if isinstance(rb, dict) else {}
    lines = [
        f"# Runbook {src.get('runbook_id') or 'none'}",
        f"- 触发条件: {src.get('trigger') or 'unknown'}",
        f"- 根因: {src.get('cause') or 'unknown'}",
        f"- 动作: {src.get('action_key') or analyst.NO_ACTION} / {src.get('action_name') or 'none'}",
        f"- 执行脚本: {src.get('script') or 'none'}",
        f"- 风险: {src.get('risk_level') or 'black'}(Playbook 声明 {src.get('risk_declared') or 'black'})",
        f"- 档位: {src.get('route') or policy.L0} · {src.get('autonomy') or AUTONOMY_LABELS[policy.L0]}",
        f"- 请求档位: {src.get('ceiling_requested') or policy.L0}"
        f" → 生效 {src.get('ceiling_effective') or policy.L0}",
        f"- 判定理由: {src.get('route_reason') or REASON_ROUTE_DENY}",
        f"- 置信分: {_num(src.get('confidence')):.1f}",
        f"- 证据: {src.get('evidence') or 'none'}",
        f"- 步骤: {src.get('steps') or 'none'}",
        f"- 回滚: {src.get('rollback') or 'none'}",
        f"- 验证: {src.get('verify') or 'none'}",
        f"- 分流: {src.get('dispatch') or DISPATCH_DENY}",
        f"- 熔断中: {'是' if src.get('circuit_tripped') else '否'}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程
def run_plan(*, analysis: dict | None = None, persist: bool = True,
             notify_on: bool = True, now: datetime | None = None) -> dict:
    """跑一轮规划: (可选)分析 → 逐条根因建 Runbook → 落审计 → 按档位分流通知。

    返回键集**恒为 RESULT_KEYS 的 19 键**; 对调用方**永不抛**(异常只降级 + 落
    incorrect 台账, 让 run_plan 的调用方拿到一个可判读的结果而不是一个 traceback)。

    `analysis` 可显式传入(测试与 review 复用同一次分析结果, 避免重复采集);
    缺省则内部调 `analyst.run_analyze`。
    """
    started = time.monotonic()
    ts = _ts_of(now)
    degraded: list = []
    runbooks: list = []
    skipped: list = []
    hard = False
    out: dict = {
        "ok": False, "verdict": V_UNKNOWN, "plan_time": ts, "elapsed_ms": 0.0,
        "analysis_verdict": "none", "root_causes": 0, "runbooks": runbooks,
        "skipped": skipped, "action_key": analyst.NO_ACTION, "route": policy.L0,
        "autonomy_upper": policy.L0, "audit_id": "none", "notify_id": "none",
        "dispatch": DISPATCH_DENY, "circuit_tripped": False, "emergency_lock": False,
        "engine": policy.ENGINE_NONE, "mode": policy.MODE_AUTO, "degraded": degraded,
    }
    try:
        mode, mode_notes = policy.configured_mode()
        out["mode"] = mode
        for text in mode_notes:
            degraded.append(f"policy:mode:{text}")

        _cfg, cfg_deg, cfg_locked, lock_reason = policy.build_config()
        for text in cfg_deg:
            if str(text) not in degraded:
                degraded.append(f"config:{text}")
        out["emergency_lock"] = bool(cfg_locked and lock_reason == policy.LOCK_EMERGENCY)
        if cfg_locked:
            _note(degraded, "config:locked",
                  f"策略配置不可信({lock_reason or 'unknown'}), 档位一律压回 L0")
            # 锁定期**不去打 OPA**: policy 自己的纪律是"反复打不可达的引擎只会放大
            # 故障面"。但传 None 会让 `_actions_of` 自己去 `_catalog(quiet=True)`
            # 起子进程, 故显式给一份"不可用"的空目录 ⇒ 未证实动作一律按黑名单拒发。
            cat = {"ok": False, "actions": {}, "count": 0, "engine": policy.ENGINE_LOCKED,
                   "degraded": [f"config locked: {lock_reason or policy.LOCK_NONE}"],
                   "elapsed_ms": 0.0, "checked_at": ts}
        else:
            cat = policy.catalog()
            for text in (cat.get("degraded") or ()):
                if f"catalog:{text}" not in degraded:
                    degraded.append(f"catalog:{text}")
        out["engine"] = str(cat.get("engine") or policy.ENGINE_NONE)

        ana = analysis if isinstance(analysis, dict) else analyst.run_analyze(persist=persist, now=now)
        out["analysis_verdict"] = str(ana.get("verdict") or "none")
        for text in (ana.get("degraded") or ()):
            if str(text) not in degraded:
                degraded.append(str(text))
        # 上游结论必须传播: analyst 说 incorrect 时规划面不能谎报 correct;
        # analyst 说 unknown/none(数据不完整)时规划面同源收口为 unknown。
        if out["analysis_verdict"] == V_INCORRECT:
            _note(degraded, "analysis:incorrect", "上游 Analyst 判为 incorrect(真实故障)",
                  verdict=V_INCORRECT)
            hard = True
        elif out["analysis_verdict"] != V_CORRECT:
            _note(degraded, "analysis:no_verdict",
                  f"上游分析结论={out['analysis_verdict']}, 规划面同源收口为 unknown")

        raw = ana.get("root_causes")
        causes = [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []
        out["root_causes"] = len(causes)
        cap = max_runbooks()
        for src in causes:
            # ★ 上限只约束"要人审/要执行"的 Runbook; 被拒发的项**不受上限约束**。
            #   否则 cap 就成了一条"把拒绝藏起来"的通道(红线②: 不允许静默失败)。
            if len(runbooks) >= cap:
                _note(degraded, "runbook:capped",
                      f"根因 {len(causes)} 条, 单轮上限 {cap}, 其余(按置信分排序)不产出")
                break
            rb = build_runbook(src, ts=ts, degraded=degraded, now=now, cat=cat)
            if rb["dispatch"] == DISPATCH_DENY:
                skipped.append(_skip_of(rb, _reason_of(rb)))
                continue
            runbooks.append(rb)
            if persist:
                rec = store.record_audit(str(rb["runbook_id"]), str(rb["action_key"]),
                                         action_name=str(rb["action_name"]),
                                         confidence=_num(rb["confidence"]),
                                         risk_level=str(rb["risk_level"]),
                                         autonomy_upper=str(rb["route"]),
                                         suggestion_text=to_markdown(rb),
                                         create_time=ts)
                ids = rec.get("ids") if isinstance(rec, dict) else None
                if isinstance(rec, dict) and rec.get("ok") and ids:
                    rb["audit_id"] = str(ids[0])
                else:
                    # 审计台账写不进去 = review 的量化准入将永远看不到这个样本,
                    # 属真实故障而非"数据不完整", 故置 hard。
                    _note(degraded, "audit:record",
                          f"审计落库失败 action={rb['action_key']} "
                          f"error={(rec or {}).get('error') or 'unknown'}",
                          verdict=V_INCORRECT)
                    hard = True
            # L1 才发待审通知: L0 不发是**设计**(只落审计等观测面), 不是降级,
            # 故不刷 unknown 台账; L2 的通知由 Executor 在执行完成后发。
            want_notify = rb["dispatch"] == DISPATCH_APPROVE
            if want_notify and not (notify_enabled() and notify_on):
                _note(degraded, "notify:skipped",
                      f"action={rb['action_key']} 通知开关关闭, 仅落审计台账")
            elif want_notify:
                ntype = str(playbook_for(rb["action_key"]).get("notify_type") or "").strip()
                if ntype not in notify.NOTIFY_TYPES:
                    ntype = "alert_pending"
                note = notify.notify(ntype, f"[L1 待审] {rb['action_name']}",
                                     to_markdown(rb), runbook_id=str(rb["runbook_id"]))
                if note.get("ok"):
                    rb["notify_id"] = str(note.get("notify_id") or "none")
                else:
                    _note(degraded, "notify:failed",
                          f"待审通知未落台账 error={note.get('error') or 'unknown'}",
                          verdict=V_INCORRECT)
                    hard = True

        if runbooks:
            top = runbooks[0]          # analyst 已按置信分降序, 故 [0] 是最高优先项
            out["action_key"] = str(top["action_key"])
            out["route"] = str(top["route"])
            out["autonomy_upper"] = str(top["route"])
            out["dispatch"] = str(top["dispatch"])
            out["audit_id"] = str(top["audit_id"])
            out["notify_id"] = str(top["notify_id"])
        out["circuit_tripped"] = any(bool(rb["circuit_tripped"]) for rb in runbooks)
        if out["circuit_tripped"]:
            _note(degraded, "circuit:tripped",
                  f"连续失败熔断已触发(窗口 {policy.FAIL_WINDOW_MINUTES} 分钟), "
                  f"L2 自动执行被压制", verdict=V_CORRECT)
            if notify_enabled() and notify_on:
                # 熔断是"自动执行已被压制"的状态变更, 必须让管理员知道,
                # 否则他只会看到"L2 怎么不动了"。通知失败由 notify 侧自己降级。
                notify.notify("circuit_break", "[熔断] 自动执行已被压制",
                              f"近 {policy.FAIL_WINDOW_MINUTES} 分钟内执行失败次数达阈值, "
                              f"L2 自动执行已压制为 L0/L1。涉及动作: {out['action_key']}",
                              runbook_id=str(runbooks[0]["runbook_id"]) if runbooks else "")
    except Exception as exc:
        _degrade(degraded, "plan", exc)
        hard = True
    finally:
        out["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 2)
        out["verdict"] = _verdict(degraded, hard=hard)
        out["ok"] = out["verdict"] != V_INCORRECT
        store.ledger(EVENT_PLAN, verdict=out["verdict"], scope=SCOPE, ref_id=ts,
                     detail=_clip(f"causes={out['root_causes']} runbooks={len(runbooks)} "
                                  f"skipped={len(skipped)} action={out['action_key']} "
                                  f"route={out['route']} dispatch={out['dispatch']} "
                                  f"circuit={out['circuit_tripped']} "
                                  f"degraded={len(degraded)}", 200))
    return out


def status() -> dict:
    """只读自检(STATUS_KEYS 13 键恒定, 红线③)。**不回显绝对路径**(安全硬规则⑩)。

    `engine` 的推导顺序与 policy.status() 同源: 有掩码 URL ⇒ http, 否则找到二进制
    ⇒ eval, 否则 none。刻意不回显 opa_binary_path/policy_dir 的绝对路径, 只给引擎
    形态 —— 观测面暴露内部路径等于给攻击者画地图。
    """
    out = dict.fromkeys(STATUS_KEYS, "")
    ps: dict = {}
    try:
        got = policy.status()
        ps = got if isinstance(got, dict) else {}
    except Exception as exc:
        # 自检本身也可能失败(policy 打子进程); 失败要留痕, 不能返回一个
        # 看起来正常的空壳(红线②)。
        store.ledger(EVENT_PLAN_SKIP, verdict=V_INCORRECT, scope=SCOPE,
                     ref_id="status", detail=_safe_err(exc))
        logger.warning("pgops planner status 取策略自检失败: %s", _safe_err(exc))
    if ps.get("opa_url_masked"):
        engine = policy.ENGINE_HTTP
    elif ps.get("opa_binary_found"):
        engine = policy.ENGINE_EVAL
    else:
        engine = policy.ENGINE_NONE
    out.update({
        "llm_used": False,                       # 可被测试钉死: Runbook 全来自数据表
        "playbook_actions": len(PLAYBOOK),
        "max_runbooks": max_runbooks(),
        "dispatches": list(DISPATCHES),
        "seven_elements": list(SEVEN_ELEMENTS),
        "notify_enabled": notify_enabled(),
        "maintain_override": maintain_override(),
        "blacklist_source": "opa_catalog",       # 本模块不持有黑名单字面量
        "fail_window_minutes": policy.FAIL_WINDOW_MINUTES,
        "config_locked": bool(ps.get("locked")),
        "lock_reason": _clip(ps.get("lock_reason"), 120) or policy.LOCK_NONE,
        "engine": engine,
        "mode": str(ps.get("mode") or policy.MODE_OFF),
    })
    return out
