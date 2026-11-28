"""PG 运维自治回路 · Review 评审面(量化准入 + 档位评审报告)

蓝本对应关系
------------------------------------------------------------------
蓝本《将传统的 Postg...》在 L776-793 定义了 `autonomy_review`: 用 ops_audit 的历史
样本算出每个动作的"高置信度正确率 / 误报率 / 人工批准率", 达标就把它从 L0 提到 L1、
从 L1 提到 L2。本模块保留这个形状, 但把三处实现换掉, 每一处都对应蓝本的一个真实缺陷:

    ① 蓝本让 **Agent 自己算出结论、自己把档位写回去**。本模块的 `evaluate_action`
       **只产出建议(REC_UPGRADE)与一份人读报告, 不写任何持久状态**:
       不改 `ops_audit.human_decision`、不改 `ops_config`、更不改 rego 的
       `action_meta`。天花板(ceiling)的唯一真值是 OPA catalog, 改它必须有人手工编辑
       `policy/autonomy_shared.rego` 并重跑评审 —— 这正是蓝本 L783
       「档位升级必须人工审核验收」的落地形态。"Agent 不能自己给自己提权"不是一句
       口号, 而是本模块**没有那个写路径**。

    ② 蓝本的量化准入阈值散在 SQL 与 Python 两处, 且分母口径含糊("样本数"到底数
       什么没说)。本模块把阈值收进唯一的 `GATES` 表(见下), 分母口径直接复用
       `store.audit_stats` 已钉死的四个 SQL 聚合列 —— 本模块**不写一行 SQL**, 因此
       不存在"第二套口径"。`ops_audit.runbook_id UNIQUE` 是量化准入的前提: planner 的
       runbook_id 只精确到小时, 同一动作同一小时内重复规划只刷新一行, 于是样本数
       不可能被"刷出来"。

    ③ 蓝本对"样本不足"和"质量不达标"给同一个结论(不升档), 于是运维看不出该
       **等**还是该**降**。本模块把两者分开: 样本不足 ⇒ REC_HOLD(继续攒), 样本够了
       但正确率/误报率/批准率跌破 ⇒ REC_DOWNGRADE(建议降档)。这个区分不是措辞
       问题: 前者什么都不用做, 后者要有人去改 rego。

量化准入门槛(单一真值 = GATES)
------------------------------------------------------------------
    L0 -> L1 : 7 天窗口 / 至少 10 个样本 / 高置信度正确率 >= 85% / 误报率 <= 15%
               (人工批准率不设门槛: L0 行本来就还没进过审批队列)
    L1 -> L2 : 30 天窗口 / 至少 20 个样本 / 高置信度正确率 >= 92% / 误报率 <= 8%
               / 人工批准率 >= 90%
阈值刻意**不进 ops_config**: ops_config 的 8 个旋钮是运行期可调的策略参数(置信分
下限、窗口小时数、熔断次数), 而"升档门槛"一旦被运行期可改, 就等于开出一条
"把门槛调成 0 然后自动升档"的提权通道。改门槛必须改代码 + 过测试 + 人工评审。

两条不可逾越的硬闸(与 OPA 的 rego 各自独立, 三道互不依赖)
------------------------------------------------------------------
    · **black 永不升级**: `policy.is_blacklisted` 为真 ⇒ upgrade_allowed=False ⇒
      建议恒为 REC_BLOCKED, 无论历史样本多漂亮。drop_table / alter_role /
      delete_data 的正确率再高也不该自动执行 —— 它们的代价不是"错了重试一次",
      而是数据没了。
    · **L2 仅 low**: 目标档为 L2 时额外要求 `risk_level == "low"`。rego 的
      `allow_l2` 已经查过一次 risk=="low"(autonomy_shared.rego L317-318 的刻意冗余),
      这里是第三道: 即使有人把某个 high 动作的 allow_l2 误改成 true, 评审也不会
      建议升到 L2。
    · **不允许跳级**: 请求的 gate 必须满足 `ceiling ∈ {from, to}`。ceiling=L0 却
      请求 L1->L2 ⇒ 直接判 incorrect 拒审(那意味着有人想绕过 L0->L1 的 10 样本门槛)。

为什么 L0 也需要人工裁决过才有资格升 L1(最隐蔽的一条)
------------------------------------------------------------------
`store.audit_stats` 的三个比率分母**一律只含已裁决行**(`human_decision != pending`,
时间窗按 `audit_time` 即裁决时刻), 而 `high_conf_correct` 更严:
`confidence >= store.CONF_HIGH_MIN(85.0) AND is_false_alert=0 AND
human_decision='approved'` —— 只有"人点了批准"才算正确, 自动执行成功不算。
planner 给 L0 行的 dispatch 是 `suggest`(不执行、不通知), 于是纯 L0 历史永远停在
pending ⇒ `decided` 恒为 0 ⇒ `store._pct` 分母为 0 返回 **None** ⇒ 三项质量检查
全 False ⇒ 永远过不了 85%。**这是设计而非 BUG**: 升 L1 的前提是"有人真的在观测面
看过这些建议并逐条裁决过"(`store.decide_audit`)。没有人看过就说"这个动作的判断
很准", 是把噪声当信号。因此本模块**不写一行 SQL、不自算比率**: None 一律读成
"样本不足", 而不是读成 0%(会把"没人裁决过"渲染成"裁决后全错")。

fail-closed 落点(硬规则强制项③)
------------------------------------------------------------------
    catalog 不可用 / `audit_stats` 返回 ok=False(SQL 侧已自行留痕) ⇒ **unknown**
    (数据不完整, 不敢下结论); 动作未在 OPA 登记 / ceiling 与 risk 自相矛盾 /
    gate 非法 / 跳级申请 / 本模块自身抛异常 ⇒ **incorrect**(真故障)。
    两类一律不建议升档, 且恒有 `ok is (verdict != incorrect)`。
    刻意区分"闸门正常工作"与"策略被改坏": rego **有意**把 pg_backup_dump 标成
    risk=medium / ceiling=L1, 于是它天然过不了"L2 仅 low"这道闸 —— 那是闸门在
    干活(correct + blocked), 不是矛盾。只有 ceiling 已经给到 L2 而 risk 却不是
    low(或 risk=black 而 ceiling 高于 L0), 才判 incorrect。

红线对齐
------------------------------------------------------------------
    ① 原始二进制/敏感数据不进 Prompt、不出对外视图: 本模块不调用 LLM; 报告正文只含
      action_key、档位、计数与百分比, 不含 SQL 原文/DSN/绝对路径。通知经 notify 侧
      二次脱敏。
    ② 不允许静默失败: 降级三件套(degraded 列表 + logger + store.ledger); 取数失败
      绝不"当作 0 样本继续算" —— 那会把"数据库坏了"渲染成"这个动作还不够格"。
    ③ 关键字段任何路径非空: `evaluate_action` 返回 ACTION_RESULT_KEYS 恒定键集,
      `review_all` 返回 REVIEW_KEYS 恒定键集; 未知动作 action_key 回显 "none"
      (与 policy._norm_action_key 同口径), 无根因/无样本时计数为 0 而非 None。
    ⑩ 不外泄内部细节: 异常只回显 `exc.__class__.__name__` + 截断文本。
"""

import logging
import os
import time
from datetime import datetime

from services import pgops_notify_service as notify
from services import pgops_planner_service as planner
from services import pgops_policy_service as policy
from services import pgops_store_service as store

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- env 旋钮
_ENV_NOTIFY = "PGOPS_REVIEW_NOTIFY"        # off/false/0/no ⇒ 只出报告不发通知
_FALSEY = ("off", "false", "0", "no")

# ---------------------------------------------------------------- 台账与结论
SCOPE = "review"
EVENT_REVIEW = "review"            # 有行动价值的结论(升档/降档/矛盾)才写, 避免刷屏
EVENT_REVIEW_SKIP = "review_skip"  # 非法调用/取数失败被拦下

V_CORRECT = "correct"
V_INCORRECT = "incorrect"
V_UNKNOWN = "unknown"

L0 = policy.L0
L1 = policy.L1
L2 = policy.L2
RANK = policy.RANK

#: 两道门槛的名字。**用字符串常量而不是元组下标**: 报告与台账里出现的是
#: "L0->L1", 人一眼能读懂, 也不必记住 GATES 的排序。
GATE_L0_L1 = "L0->L1"
GATE_L1_L2 = "L1->L2"

# ---------------------------------------------------------------- 量化准入表
#: 升档门槛的**唯一真值**。每个字段都直接对上 `store.audit_stats` 的一个返回键,
#: 于是"门槛怎么算"与"数怎么取"不可能各说一套(蓝本把阈值抄进 SQL 的漂移教训)。
#:
#: `min_approve_rate` 在 L0->L1 是 0.0 而不是 None: 用 None 就得在每个比较点加
#: `if threshold is not None` 分支, 而"门槛为 0"与"不设门槛"在数值上等价
#: (approve_rate_pct >= 0.0 恒真), 少一个分支就少一处能写错的地方。
GATES: dict = {
    GATE_L0_L1: {
        "gate": GATE_L0_L1,
        "from": L0,
        "to": L1,
        "window_days": 7,
        "min_samples": 10,
        "min_high_conf_accuracy": 85.0,
        "max_false_alert_rate": 15.0,
        "min_approve_rate": 0.0,
        #: 批准率门槛为 0 时报告里该写"不适用"而不是">= 0.0%"—— 后者会让人
        #: 以为这条真的被检查过并且有意义。
        "approve_rate_applies": False,
    },
    GATE_L1_L2: {
        "gate": GATE_L1_L2,
        "from": L1,
        "to": L2,
        "window_days": 30,
        "min_samples": 20,
        "min_high_conf_accuracy": 92.0,
        "max_false_alert_rate": 8.0,
        "min_approve_rate": 90.0,
        "approve_rate_applies": True,
    },
}
GATE_ORDER = (GATE_L0_L1, GATE_L1_L2)

#: 现档 ⇒ 默认评审哪道门槛。L2 复用 L1->L2 的阈值做**复检**(retention): 已经
#: 站上 L2 的动作要用同一把尺子重新量一遍, 否则"升上去之后就再也不看"会让
#: 质量滑坡的动作一直自动执行下去。mode 由 `current_route == gate["to"]` 推出,
#: 不再单独维护一张 mode 表(两张表就会漂移)。
GATE_OF_ROUTE = {L0: GATE_L0_L1, L1: GATE_L1_L2, L2: GATE_L1_L2}

# ---------------------------------------------------------------- 评审结论词表
REC_UPGRADE = "upgrade"        # 量化准入全过 ⇒ 建议人工批准升档(改 rego 的 ceiling)
REC_HOLD = "hold"              # 样本不足 / 复检通过维持现档 / 取数降级不敢下结论
REC_DOWNGRADE = "downgrade"    # 样本够了但质量跌破 ⇒ 建议人工降档
REC_BLOCKED = "blocked"        # black / 未登记 / L2 非 low ⇒ 永不升档
RECOMMENDATIONS = (REC_UPGRADE, REC_HOLD, REC_DOWNGRADE, REC_BLOCKED)
#: 报告排序权重: 该动手的排最前, 什么都不用做的排最后。
_REC_PRIORITY = {REC_UPGRADE: 0, REC_DOWNGRADE: 1, REC_BLOCKED: 2, REC_HOLD: 3}

#: 评审模式。promotion = 现档低于目标档(真升档); retention = 现档已是目标档
#: (复检它配不配继续待在那)。两者用同一套阈值, 只是结论词不同。
MODE_PROMOTION = "promotion"
MODE_RETENTION = "retention"
#: 门槛没能解析出来时的哨兵(红线③: 任何路径 mode 都非空)。用 "none" 而不是空串,
#: 与 `policy.UNKNOWN_ACTION_KEY` / store 的 "无内容填 none" 同口径。
MODE_NONE = "none"
MODES = (MODE_PROMOTION, MODE_RETENTION, MODE_NONE)

MAX_TEXT = 400
MAX_REASON = 200
MAX_DETAIL = 240
MAX_REPORT = 20000
MAX_ROWS = 400                 # 评审覆盖的动作数上限(catalog 已被 policy 截到 200)
UNKNOWN = policy.UNKNOWN_ACTION_KEY

#: 风险等级的**词表真值**是 `policy.RISKS`(与 rego `action_meta.risk` 同口径), 那里
#: 只有元组、没有具名常量。这里只取本模块要比较的两端做可读别名: "low" 是 L2 准入的
#: 唯一放行值, "black" 是 fail-closed 默认值(`_base`)与黑名单判定值。
#: 刻意**不去 policy 里新增常量** —— 那会为了一个调用方的可读性改动已冻结、三门禁
#: 全绿且被 65 条测试钉死的策略模块; 别名放在使用方, 真值仍只有一份。
RISK_LOW = "low"
RISK_BLACK = "black"

#: `evaluate_action()` 返回结构的固定键集(红线③: 任何路径都不缺键)。
ACTION_RESULT_KEYS = (
    "ok", "verdict", "action_key", "gate", "mode", "current_route", "target_route",
    "risk_level", "registered", "blacklisted", "upgrade_allowed", "recommended",
    "window_days", "checks", "metrics", "reasons", "degraded", "evaluated_at",
    "elapsed_ms",
)

#: `review_all()` / `run_review()` 的固定键集。
REVIEW_KEYS = (
    "ok", "verdict", "review_time", "elapsed_ms", "catalog_ok", "engine",
    "action_count", "rows", "counts", "upgrades", "downgrades", "blocked",
    "report_markdown", "degraded",
)
RUN_EXTRA_KEYS = ("report_id", "notify_enabled", "notify_id", "notify_status",
                  "notify_forward", "notify_error")

STATUS_KEYS = (
    "llm_used", "writes_route_state", "gates", "gate_count", "action_universe",
    "catalog_ok", "catalog_count", "engine", "mode", "config_locked", "lock_reason",
    "blacklist_count", "notify_enabled", "max_rows", "degraded", "checked_at",
    "elapsed_ms",
)

#: `checks` 的固定键集。**每个键都是 bool, 没有 None**: 取不到数一律读成 False
#: (fail-closed), 于是"某项检查没跑"与"某项检查没过"在报告里长得一样 —— 这是
#: 刻意的: 评审报告的读者只需要知道"够不够格升档", 而"不够格"的任何原因都不该
#: 被渲染成"通过"。
CHECK_KEYS = ("registered", "not_black", "risk_ok", "sample_ok", "accuracy_ok",
              "false_alert_ok", "approve_ok")

#: 回显进 `metrics` 的 `store.audit_stats` 键。**刻意排除** `ok` / `error` /
#: `by_action`: 前两者是取数自身的健康度(已在 verdict/degraded 里体现),
#: `by_action` 是全动作聚合列表(单动作评审时回显它是纯噪音, 而且它可达 200 行)。
_METRIC_KEYS = ("action_key", "autonomy_upper", "since", "window_days",
                "conf_high_min", "total", "decided", "pending", "approved",
                "rejected", "marked_false", "false_alert", "high_conf_total",
                "high_conf_correct", "conf_avg", "high_conf_accuracy",
                "false_alert_rate", "approve_rate")

REASON_KEY_REQUIRED = "action_key 为空, 无法评审(fail-closed 判不正确)"
REASON_GATE_UNKNOWN = "评审门槛非法(只接受 L0->L1 / L1->L2), fail-closed 判不正确"
REASON_GATE_SKIP = "跳级申请不予评审(现档不在该门槛的 from/to 之内), fail-closed 判不正确"
REASON_CATALOG_DOWN = "OPA 动作目录不可用, 无法判定风险与天花板, fail-closed 不建议升档"
REASON_STATS_DOWN = "量化准入取数失败(store.audit_stats 不可用), fail-closed 不建议升档"
REASON_UNREGISTERED = "动作未在 OPA catalog 登记, 永不升档(改 autonomy_shared.rego 才能解除)"
REASON_BLACK = "黑名单动作, 永不升档(正确率再高也不自动执行不可逆操作)"
REASON_L2_NOT_LOW = "目标档为 L2 但风险等级不是 low, 不予升档(L2 仅 low)"
REASON_CEILING_CONFLICT = "OPA 数据自相矛盾(risk={risk} 却给到 ceiling={cur}), 疑似 autonomy_shared.rego 被改坏"
REASON_SAMPLES = "样本不足: {got}/{need} 条(观察窗口 {days} 天), 继续攒样本"
REASON_ACCURACY = "高置信度正确率 {got}% 未达门槛 {need}%"
REASON_FALSE_ALERT = "误报率 {got}% 超出上限 {need}%"
REASON_APPROVE = "人工批准率 {got}% 未达门槛 {need}%"
REASON_PASS = "量化准入全部达标, 建议人工批准升档 {cur} -> {tgt}"
REASON_RETAIN = "复检通过, 维持现档 {cur}(样本 {n} 条, 正确率 {acc}%)"
REASON_QUALITY_DROP = "样本已足但质量跌破门槛, 建议人工降档 {cur} -> L0"
REASON_HOLD_L0 = "样本已足但质量未达标; 现档已是 L0, 无处可降, 维持并继续观察"

# ============================================================== 私有工具
def _num(value, default: float = 0.0) -> float:
    """尽力把任意值读成 float; 读不出来返回 default, **绝不抛**。

    为什么要吞异常: `audit_stats` 的三个比率分母为 0 时返回 **None**(不是 0.0),
    而报告要拿它做数值比较。把 None/字符串/布尔统统收进一个函数, 调用点就不必
    各写一遍 `is not None` 判断 —— 漏写一处就是 TypeError, 而 TypeError 发生在
    评审回路里会被读成"评审自己坏了"(incorrect), 掩盖真正的取数故障。
    """
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default: int = 0) -> int:
    """`_num` 的整数版(计数列用)。"""
    return int(_num(value, float(default)))


def _clip(value, limit: int = MAX_TEXT) -> str:
    """合并连续空白后截断。

    合并空白不是美化: action_key / reason 会进 markdown 表格与台账 detail,
    一个含换行的字符串能把整张表格撑破(渲染成两行), 于是报告不可读 —— 而
    "报告不可读"在评审回路里等价于"没有留痕"(红线②)。
    """
    return " ".join(str(value if value is not None else "").split())[:limit]


def _safe_err(exc: BaseException, limit: int = MAX_DETAIL) -> str:
    """异常只回显类名 + 截断文本(硬规则⑩: 不外泄内部路径/SQL/DSN)。"""
    return _clip(f"{exc.__class__.__name__}: {exc}", limit)


def _elapsed_ms(started: float) -> int:
    """单调时钟差值(毫秒)。用 monotonic 而非 time(): 后者受系统对时影响, 会出现负耗时。"""
    return int((time.monotonic() - started) * 1000)


def _stamp(now=None) -> str:
    """统一时间戳口径: 与 `store.utcnow()` 同格式(ISO, 秒精度, +00:00)。

    入参可以是 datetime(测试钉时刻用)或字符串; 缺省取当前 UTC。
    秒精度是刻意的 —— 与 store 侧 `isoformat(timespec="seconds")` 一致, 才能
    直接做字典序比较而不必先解析。
    """
    if now is None:
        return store.utcnow()
    if isinstance(now, datetime):
        return now.isoformat(timespec="seconds")
    return _clip(now)


def _degrade(degraded: list, ref: str, exc: BaseException | None = None, *,
             verdict: str = V_INCORRECT, detail: str = "") -> str:
    """降级三件套: 记进 degraded 列表 + 写日志 + 落 store_ledger(红线②)。

    返回可直接放进 degraded 的说明串, 于是调用点写成
    `note = _degrade(...)` 一行即可, 不会漏掉三件套里的任何一件。
    `store.ledger` 自身保证不抛(它内部已兜住首次失败并补 init_db 重试),
    所以这里不需要再包 try —— 那是为不可达场景加防御代码。
    """
    note = _safe_err(exc) if exc is not None else _clip(detail or "degraded")
    if note not in degraded:
        degraded.append(note)
    logger.warning("pgops review 降级 scope=%s verdict=%s detail=%s", ref, verdict, note)
    store.ledger(EVENT_REVIEW_SKIP, verdict=verdict, scope=SCOPE, ref_id=_clip(ref, 64),
                 detail=note)
    return note


# ============================================================== 门槛与动作全集
def notify_enabled() -> bool:
    """评审通知是否开启。`PGOPS_REVIEW_NOTIFY` ∈ _FALSEY ⇒ 只出报告不发通知。

    默认开启: 评审结论**有行动价值时**才发(见 run_review), 静默反而会让
    "该降档了没人知道" —— 那是红线②要消灭的静默失败。
    """
    return (os.environ.get(_ENV_NOTIFY) or "").strip().lower() not in _FALSEY


def gates() -> list[dict]:
    """量化准入表的浅拷贝列表(顺序 = GATE_ORDER)。

    为什么返回拷贝: `GATES` 是本模块的**唯一真值**, 一旦被 status() 的调用方
    (路由层序列化成 JSON 后)拿到引用并就地改动, 门槛就被运行期篡改了 —— 那正是
    "把门槛调成 0 然后自动升档"的提权通道, 与阈值不进 ops_config 的理由同源。
    """
    return [dict(GATES[name]) for name in GATE_ORDER]


def gate_of(current_route: str) -> str:
    """现档对应的默认门槛名; 未知档位回落 L0->L1(最保守的那道)。"""
    return GATE_OF_ROUTE.get(current_route, GATE_L0_L1)


def _resolve_gate(gate: str, ceiling: str) -> tuple[str, str]:
    """把请求的门槛名解析成合法门槛。返回 (gate_name, reason); reason 非空即拒审。

    三道判定, 顺序不可换:
      ① gate 为空 ⇒ 由 ceiling 推导(全量评审走这条, 调用方不必知道门槛名);
      ② gate 非空但不在 GATES ⇒ 门槛名非法。判 incorrect 而不是回落到默认值:
         "写错的门槛"与"没写门槛"必须可区分, 否则拼错的门槛会静默按 L0->L1 评。
      ③ ceiling 不在该门槛的 {from, to} 内 ⇒ 跳级申请, 拒审。
    """
    name = _clip(gate, 32)
    if not name:
        return gate_of(ceiling), ""
    meta = GATES.get(name)
    if not isinstance(meta, dict):
        return "", REASON_GATE_UNKNOWN
    if ceiling not in (meta["from"], meta["to"]):
        return "", REASON_GATE_SKIP
    return name, ""


def action_universe(cat=None) -> list[str]:
    """评审覆盖的动作全集 = OPA catalog 登记的动作 ∪ planner PLAYBOOK 的动作。

    并集而不是只取 catalog: PLAYBOOK 里若有动作**没**在 rego 登记, 那本身就是
    需要被评审发现的问题(它会以 registered=False ⇒ REC_BLOCKED 出现在报告里)。
    只取 catalog 的话, 这种漂移永远看不见。

    `cat` 由调用方传入以复用同一次 catalog 取数; 传 None 时内部走
    `policy.known_actions(None)`(quiet 路径, 不额外记 ledger)。
    """
    keys = set(policy.known_actions(cat))
    keys.update(planner.PLAYBOOK_BY_KEY)
    keys.discard("")
    return sorted(keys)[:MAX_ROWS]


# ============================================================== 单动作评审
def _base(action_key: str, *, started: float, now=None) -> dict:
    """构造 ACTION_RESULT_KEYS 全键的**fail-closed 默认结果**。

    每条早退路径都从它出发再改字段, 于是"某个分支忘了塞某个键"在结构上不可能
    发生(红线③)。默认值全部取最保守的一侧: verdict=incorrect、recommended=blocked、
    registered=False、blacklisted=True、risk_level=black、checks 全 False、
    upgrade_allowed=False。risk_level 默认 "black" 与 `policy.risk_of` 对未登记动作
    的返回值一致 —— 取不到风险等级时按最危险处理, 不是按最安全假设。
    """
    return {
        "ok": False,
        "verdict": V_INCORRECT,
        "action_key": _clip(action_key, 64) or UNKNOWN,
        "gate": UNKNOWN,
        "mode": MODE_NONE,
        "current_route": L0,
        "target_route": L0,
        "risk_level": RISK_BLACK,
        "registered": False,
        "blacklisted": True,
        "upgrade_allowed": False,
        "recommended": REC_BLOCKED,
        "window_days": 0,
        "checks": {k: False for k in CHECK_KEYS},
        "metrics": {},
        "reasons": [],
        "degraded": [],
        "evaluated_at": _stamp(now),
        "elapsed_ms": 0,
    }


def _fmt_pct(value) -> str:
    """比率的报告文案。**None 渲染成"无样本"而不是"0.00"**。

    这是本模块最重要的一处措辞: `store._pct` 在分母为 0 时返回 None, 语义是
    "这个动作在这个档位上还没有人裁决过", 不是"裁决后全错"。渲染成 0.00% 会把
    前者说成后者, 运维看到"正确率 0%"会去查故障, 而真相只是没人点过批准。
    """
    return "无样本" if value is None else f"{_num(value):.2f}"


def evaluate_action(action_key: str, *, gate: str = "", cat=None, now=None) -> dict:
    """评审单个动作: 量化准入 + 两道硬闸 ⇒ 一条建议(不写任何持久状态)。

    取数只走 `store.audit_stats`, 本函数**不写一行 SQL、不自算比率**; 门槛只读
    `GATES`。因此"怎么算"与"数从哪来"各只有一处真值。

    `cat` 由 `review_all` 传入以复用同一次 catalog 取数 —— catalog 刻意不缓存
    (见 policy.catalog), 全量评审若不传 cat, N 个动作就是 N 次 OPA 子进程。

    `autonomy_upper=current_route` 是刻意的: 样本集必须精确等于"在被评审的那个
    档位上做出的判断"。若不带上限, L1 的历史里会混进它还在 L0 时(仅建议、从不
    执行)的行, 于是"升 L2 的资格"是被它当 L0 时的表现挣来的 —— 那是拿低档位的
    宽松口径去为高档位的自动执行背书。
    """
    started = time.monotonic()
    ak = _clip(action_key, 64)
    res = _base(ak, started=started, now=now)

    if not ak:
        res["reasons"] = [_clip(REASON_KEY_REQUIRED, MAX_REASON)]
        _degrade(res["degraded"], UNKNOWN, verdict=V_INCORRECT, detail=REASON_KEY_REQUIRED)
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    # ---- ① 风险与天花板的唯一真值: OPA catalog
    catalog = cat if isinstance(cat, dict) else policy.catalog()
    catalog_ok = bool(catalog.get("ok")) if isinstance(catalog, dict) else False
    if not catalog_ok:
        # unknown 而不是 incorrect: catalog 不可用是**取数面**的故障(store/policy 侧
        # 已各自 ledger 过), 不是"这个动作不合格"。判 incorrect 会把 OPA 掉线
        # 渲染成一批动作集体出问题。
        res["verdict"] = V_UNKNOWN
        res["ok"] = True
        res["recommended"] = REC_HOLD
        res["reasons"] = [_clip(REASON_CATALOG_DOWN, MAX_REASON)]
        _degrade(res["degraded"], ak, verdict=V_UNKNOWN, detail=REASON_CATALOG_DOWN)
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    current_route = policy.max_autonomy(ak, catalog)
    risk, risk_known = policy.risk_of(ak, catalog)
    registered = risk_known and ak in set(policy.known_actions(catalog))
    blacklisted = risk == RISK_BLACK

    res["current_route"] = current_route
    res["risk_level"] = risk
    res["registered"] = registered
    res["blacklisted"] = blacklisted
    res["checks"]["registered"] = registered
    res["checks"]["not_black"] = not blacklisted

    # ---- ② 门槛解析(非法/跳级直接拒审)
    resolved, bad = _resolve_gate(gate, current_route)
    if bad:
        res["reasons"] = [_clip(bad, MAX_REASON)]
        _degrade(res["degraded"], ak, verdict=V_INCORRECT, detail=bad)
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    meta = GATES[resolved]
    target_route = meta["to"]
    res["gate"] = resolved
    res["mode"] = MODE_RETENTION if current_route == target_route else MODE_PROMOTION
    res["target_route"] = target_route
    res["window_days"] = _int(meta["window_days"])

    # ---- ③ 两道硬闸 + 自相矛盾判定
    # risk_ok: 目标档为 L2 时额外要求 risk=="low"(rego 的 allow_l2 已查过一次,
    # 这是第三道, 三者互不依赖)。
    risk_ok = target_route != L2 or risk == RISK_LOW
    res["checks"]["risk_ok"] = risk_ok
    # contradiction 区分"闸门正常工作"与"策略被改坏": rego 有意把 pg_backup_dump
    # 标成 medium/L1, 它天然过不了"L2 仅 low" ⇒ 那是 correct + blocked。
    # 只有 black 却拿到高于 L0 的 ceiling、或已站上 L2 而 risk 不是 low, 才说明
    # autonomy_shared.rego 与 action_meta 的语义被改坏了 ⇒ incorrect。
    contradiction = ((blacklisted and RANK[current_route] > RANK[L0])
                     or (RANK[current_route] >= RANK[L2] and risk != RISK_LOW))
    upgrade_allowed = registered and not blacklisted and risk_ok and not contradiction
    res["upgrade_allowed"] = upgrade_allowed

    if not upgrade_allowed:
        res["verdict"] = V_INCORRECT if contradiction else V_CORRECT
        res["ok"] = not contradiction
        res["recommended"] = REC_BLOCKED
        reasons = []
        if contradiction:
            reasons.append(_clip(REASON_CEILING_CONFLICT.format(
                risk=risk, cur=current_route), MAX_REASON))
        if not registered:
            reasons.append(_clip(REASON_UNREGISTERED, MAX_REASON))
        if blacklisted:
            reasons.append(_clip(REASON_BLACK, MAX_REASON))
        if not risk_ok and not contradiction:
            reasons.append(_clip(REASON_L2_NOT_LOW, MAX_REASON))
        res["reasons"] = reasons
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    # ---- ④ 量化准入取数。异常不许整体中断评审回路(硬规则③: 判 incorrect)。
    try:
        stats = store.audit_stats(window_days=float(meta["window_days"]), action_key=ak,
                                  autonomy_upper=current_route)
    except Exception as exc:
        res["verdict"] = V_INCORRECT
        res["recommended"] = REC_BLOCKED
        res["reasons"] = [_clip(REASON_STATS_DOWN, MAX_REASON)]
        _degrade(res["degraded"], ak, exc)
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    if not stats.get("ok"):
        # SQL 侧已自行 ledger(event=error), 这里记的是 review 侧"我拿不到数"。
        res["verdict"] = V_UNKNOWN
        res["ok"] = True
        res["recommended"] = REC_HOLD
        res["reasons"] = [_clip(REASON_STATS_DOWN, MAX_REASON)]
        _degrade(res["degraded"], ak, verdict=V_UNKNOWN, detail=REASON_STATS_DOWN)
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    res["metrics"] = {k: stats.get(k) for k in _METRIC_KEYS}

    # ---- ⑤ 四项质量检查。**None 一律读成 False**(样本不足), 绝不读成 0%。
    decided = _int(stats.get("decided"))
    accuracy = stats.get("high_conf_accuracy")
    false_rate = stats.get("false_alert_rate")
    approve = stats.get("approve_rate")
    sample_ok = decided >= _int(meta["min_samples"])
    accuracy_ok = accuracy is not None and _num(accuracy) >= _num(meta["min_high_conf_accuracy"])
    false_ok = false_rate is not None and _num(false_rate) <= _num(meta["max_false_alert_rate"])
    approve_ok = (not meta["approve_rate_applies"]
                  or (approve is not None and _num(approve) >= _num(meta["min_approve_rate"])))
    res["checks"]["sample_ok"] = sample_ok
    res["checks"]["accuracy_ok"] = accuracy_ok
    res["checks"]["false_alert_ok"] = false_ok
    res["checks"]["approve_ok"] = approve_ok
    res["verdict"] = V_CORRECT
    res["ok"] = True

    if not sample_ok:
        res["recommended"] = REC_HOLD
        res["reasons"] = [_clip(REASON_SAMPLES.format(
            got=decided, need=_int(meta["min_samples"]),
            days=_int(meta["window_days"])), MAX_REASON)]
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    quality_ok = accuracy_ok and false_ok and approve_ok
    if quality_ok:
        if res["mode"] == MODE_RETENTION:
            res["recommended"] = REC_HOLD
            res["reasons"] = [_clip(REASON_RETAIN.format(
                cur=current_route, n=decided, acc=_fmt_pct(accuracy)), MAX_REASON)]
        else:
            res["recommended"] = REC_UPGRADE
            res["reasons"] = [_clip(REASON_PASS.format(
                cur=current_route, tgt=target_route), MAX_REASON)]
        res["elapsed_ms"] = _elapsed_ms(started)
        return res

    # 样本够了但质量跌破 ⇒ 建议降档; 现档已是 L0 时无处可降, 维持并继续观察。
    reasons = []
    if RANK[current_route] > RANK[L0]:
        res["recommended"] = REC_DOWNGRADE
        reasons.append(_clip(REASON_QUALITY_DROP.format(cur=current_route), MAX_REASON))
    else:
        res["recommended"] = REC_HOLD
        reasons.append(_clip(REASON_HOLD_L0, MAX_REASON))
    if not accuracy_ok:
        reasons.append(_clip(REASON_ACCURACY.format(
            got=_fmt_pct(accuracy), need=_num(meta["min_high_conf_accuracy"])), MAX_REASON))
    if not false_ok:
        reasons.append(_clip(REASON_FALSE_ALERT.format(
            got=_fmt_pct(false_rate), need=_num(meta["max_false_alert_rate"])), MAX_REASON))
    if not approve_ok:
        reasons.append(_clip(REASON_APPROVE.format(
            got=_fmt_pct(approve), need=_num(meta["min_approve_rate"])), MAX_REASON))
    res["reasons"] = reasons
    res["elapsed_ms"] = _elapsed_ms(started)
    return res


# ============================================================== 报告渲染
def _fmt_cell(value) -> str:
    """表格单元格里的比率: None ⇒ "无样本"(不带百分号), 否则 "12.34%"。

    与 `_fmt_pct` 分开是刻意的: `_fmt_pct` 服务 REASON_* 模板(模板里已写死 `%`),
    这里服务 markdown 表格(需要自带 `%`)。合成一个函数就得靠参数切换后缀,
    而"渲染成 0.00%"与"渲染成无样本"的区别是本模块最不能搞错的一处措辞。
    """
    return "无样本" if value is None else f"{_num(value):.2f}%"


def render_action_row(row: dict) -> str:
    """把一条 `evaluate_action` 结果渲染成一行 markdown 表格。

    只放"够不够格"的最小信息集。`checks` 与 `reasons` **不进表格**: 七个布尔列
    加中文理由会把行宽撑到没法读, 而运维读报告的路径是"先看谁该动手, 再看为什么"
    —— 前者由本行给出, 后者由 render_report 的"需要人工动手"分节给出。
    """
    m = row["metrics"] or {}
    return (
        f"| {row['action_key']} | {row['gate']} | {row['mode']} "
        f"| {row['current_route']}→{row['target_route']} | {row['risk_level']} "
        f"| {_int(m.get('decided'))} | {_fmt_cell(m.get('high_conf_accuracy'))} "
        f"| {_fmt_cell(m.get('false_alert_rate'))} | {_fmt_cell(m.get('approve_rate'))} "
        f"| {row['recommended']} |"
    )


def render_report(res: dict) -> str:
    """把 `review_all` 的结果渲染成人读报告(markdown)。

    两个刻意的取舍:
      · **门槛表进报告正文**。阈值不进 ops_config(否则等于开出"把门槛调成 0 然后
        自动升档"的通道), 于是它只活在代码里 —— 报告是唯一让运维看见"这次是按
        哪把尺子量的"的地方。看不见尺子的评审结论无法被复核。
      · **截断从尾部砍**。rows 已按 (_REC_PRIORITY, action_key) 排序, 因此超出
        MAX_REPORT 时先被砍掉的是 hold(什么都不用做), 该动手的 upgrade/downgrade
        恒在最前面。反过来排就会把唯一有行动价值的部分截掉。
    """
    lines = [
        "# PG 运维自治档位评审报告",
        "",
        f"- 评审时间: {res['review_time']}",
        f"- 综合结论: {res['verdict']} (ok={res['ok']})",
        f"- 策略引擎: {res['engine']} / catalog_ok={res['catalog_ok']}",
        f"- 覆盖动作: {res['action_count']} 个 / 耗时 {res['elapsed_ms']} ms",
        "",
        "## 量化准入表(单一真值 = review.GATES, 运行期不可改)",
        "",
        "| 门槛 | 窗口 | 最少样本 | 高置信正确率 | 误报率上限 | 人工批准率 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for g in gates():
        approve = ("不适用" if not g["approve_rate_applies"]
                   else f"≥ {_num(g['min_approve_rate']):.2f}%")
        lines.append(
            f"| {g['gate']} | {_int(g['window_days'])} 天 | {_int(g['min_samples'])} "
            f"| ≥ {_num(g['min_high_conf_accuracy']):.2f}% "
            f"| ≤ {_num(g['max_false_alert_rate']):.2f}% | {approve} |"
        )

    counts = res["counts"]
    lines += [
        "",
        "## 结论分布",
        "",
        f"- 建议升档 upgrade: {len(res['upgrades'])} 个",
        f"- 建议降档 downgrade: {len(res['downgrades'])} 个",
        f"- 永不升档 blocked: {len(res['blocked'])} 个",
        f"- 维持/继续攒样本 hold: {counts[REC_HOLD]} 个",
        "",
        "> 本模块**只出建议, 不写回任何档位状态**。升/降档都要人工编辑 "
        "`policy/autonomy_shared.rego` 的 ceiling 后重跑评审。",
    ]

    actionable = [r for r in res["rows"]
                  if r["recommended"] in (REC_UPGRADE, REC_DOWNGRADE)]
    if actionable:
        lines += ["", "## 需要人工动手的动作", ""]
        for row in actionable:
            why = "; ".join(row["reasons"]) or UNKNOWN
            lines.append(f"- **{row['action_key']}** [{row['recommended']}] "
                         f"{row['current_route']}→{row['target_route']} "
                         f"(risk={row['risk_level']}, 窗口 {row['window_days']} 天): {why}")

    lines += [
        "",
        "## 全量明细",
        "",
        "| 动作 | 门槛 | 模式 | 档位 | 风险 | 样本 | 正确率 | 误报率 | 批准率 | 建议 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    lines += [render_action_row(row) for row in res["rows"]]

    if res["degraded"]:
        lines += ["", "## 降级项(不允许静默失败, 均已落 store_ledger)", ""]
        lines += [f"- {note}" for note in res["degraded"][:20]]
        if len(res["degraded"]) > 20:
            lines.append(f"- ...(另有 {len(res['degraded']) - 20} 项)")

    md = "\n".join(lines)
    if len(md) <= MAX_REPORT:
        return md
    suffix = f"\n...(报告超上限 {MAX_REPORT} 字符, 已截断)"
    return md[: max(0, MAX_REPORT - len(suffix))] + suffix


# ============================================================== 全量评审
def review_all(*, cat=None, now=None) -> dict:
    """评审动作全集, 返回 REVIEW_KEYS 固定 14 键。

    两处刻意取舍:
      · **catalog 只取一次并逐个传下去**。`policy.catalog()` 在 eval 引擎下是一次
        `opa eval` 子进程; 全量评审覆盖上百个动作时若让每个 `evaluate_action` 自己
        取, 就是上百次子进程 —— 慢到没人愿意跑, 而"跑不动的评审"等于没评审。
        连坏 catalog 也照传: `policy._actions_of` 复用只看 actions 是不是 dict、
        不看 ok, 于是 catalog 掉线时也不会为了取动作名再打一次 OPA。
      · **engine 直接取 catalog 回显**, 不调 `policy.status()` 反推。status() 内部
        还会再查一次 catalog(又一次子进程 + 又一遍 ledger), 而 `_catalog` 已经如实
        回显了本次用的是 http / eval / none / locked, 反推纯属重复劳动。

    汇总 verdict 取**最坏值**(incorrect > unknown > correct): 只要有一个动作被判
    自相矛盾, 整轮评审就不能报 correct —— 那意味着 rego 或 ops_config 已经被改坏,
    必须有人看。
    """
    started = time.monotonic()
    ts = _stamp(now)
    degraded: list = []

    catalog = cat if isinstance(cat, dict) else policy.catalog()
    catalog_ok = bool(isinstance(catalog, dict) and catalog.get("ok"))
    if not catalog_ok:
        # verdict 必须是 unknown: `evaluate_action` 对每个动作判的就是 unknown
        # (catalog 掉线是取数面故障, 不是"这批动作集体不合格"), 汇总若写
        # incorrect 会与逐行结论自相矛盾。
        _degrade(degraded, SCOPE, verdict=V_UNKNOWN, detail=REASON_CATALOG_DOWN)

    rows = [evaluate_action(ak, cat=catalog, now=now) for ak in action_universe(catalog)]
    # 排序键第二元素是 action_key: 同一建议内部按字典序 ⇒ 报告可复现(同样的数据
    # 两次评审得到逐字节相同的 markdown, ops_report 可 diff)。
    rows.sort(key=lambda r: (_REC_PRIORITY[r["recommended"]], r["action_key"]))

    counts = {name: 0 for name in RECOMMENDATIONS}
    upgrades: list = []
    downgrades: list = []
    blocked: list = []
    verdicts = set()
    for row in rows:
        # 这里用 counts[rec] 而不是 counts.get(rec, 0)+1: evaluate_action 只会赋
        # RECOMMENDATIONS 里的四个值, .get 兜的是不可达路径。
        counts[row["recommended"]] += 1
        verdicts.add(row["verdict"])
        if row["recommended"] == REC_UPGRADE:
            upgrades.append(row["action_key"])
        elif row["recommended"] == REC_DOWNGRADE:
            downgrades.append(row["action_key"])
        elif row["recommended"] == REC_BLOCKED:
            blocked.append(row["action_key"])
        for note in row["degraded"]:
            if note not in degraded:
                degraded.append(note)

    verdict = V_CORRECT
    if V_UNKNOWN in verdicts:
        verdict = V_UNKNOWN
    if V_INCORRECT in verdicts:
        verdict = V_INCORRECT

    engine = str(catalog.get("engine") or "") if isinstance(catalog, dict) else ""
    res = {
        "ok": verdict != V_INCORRECT,
        "verdict": verdict,
        "review_time": ts,
        "elapsed_ms": _elapsed_ms(started),
        "catalog_ok": catalog_ok,
        "engine": engine or policy.ENGINE_NONE,
        "action_count": len(rows),
        "rows": rows,
        "counts": counts,
        "upgrades": upgrades,
        "downgrades": downgrades,
        "blocked": blocked,
        "report_markdown": "",
        "degraded": degraded,
    }
    # 渲染必须在 elapsed_ms 之后: render_report 把耗时写进报告头, 且它刻意不读
    # res["report_markdown"](那一刻还是空串)。
    res["report_markdown"] = render_report(res)
    return res


def run_review(*, persist: bool = True, cat=None, now=None) -> dict:
    """评审 + 落台账 + 有行动价值时通知。返回 REVIEW_KEYS + RUN_EXTRA_KEYS 共 20 键。

    四处裁定:
      · **不调 `store.mark_report_sent`**。全仓只有 notify 内部两处回写 send_status
        (异步转发成功 / 转发降级), 连 `notify.notify_report` 自己都不调它。这里再调
        一次就会与 notify 侧的异步回写打架, 且"报告到底发出去没有"出现两个真相源。
        把 report_id 交给 notify, 终态由它一家回写。
      · **通知失败不改 verdict**(裁定④: 台账即真值)。评审结论是对档位质量的判断,
        投递通道挂了不该把"质量合格"改写成"不正确" —— 那会让运维误以为策略被改坏。
        失败只降级 + 落 ledger, 补投由 `notify.retry_backlog()` 兜。
      · **只有 actionable 才通知**。`blocked` 不算 actionable: 黑名单动作恒为
        blocked, 若算进来则每轮评审都发一条"有动作被拦"的告警 ⇒ 狼来了, 真正该
        动手的 upgrade/downgrade 反被噪音淹没。verdict=incorrect 单独算 actionable
        (那是"策略自相矛盾/取数炸了", 必须有人看)。
      · 落盘与通知的降级项**追加在 render_report 之后** ⇒ 不进已持久化的报告正文。
        这不违反红线②: `_degrade` 已同时写 logger 与 store_ledger, 留痕不缺。

    `persist=False` 只出结论不落 ops_report(供测试与观测面预览用)。
    """
    started = time.monotonic()
    res = review_all(cat=cat, now=now)
    ts = res["review_time"]
    res.update({
        "report_id": "",
        "notify_enabled": notify_enabled(),
        "notify_id": "",
        "notify_status": "",
        "notify_forward": "",
        "notify_error": "",
    })

    actionable = bool(res["upgrades"] or res["downgrades"]) or res["verdict"] == V_INCORRECT

    if persist:
        saved = store.record_report(
            res["report_markdown"],
            risk_summary={"verdict": res["verdict"], "engine": res["engine"],
                          "catalog_ok": res["catalog_ok"], "counts": res["counts"],
                          "upgrades": res["upgrades"], "downgrades": res["downgrades"],
                          "blocked_count": len(res["blocked"]),
                          "degraded_count": len(res["degraded"])},
            report_time=ts)
        if saved.get("ok"):
            res["report_id"] = _clip(next(iter(saved.get("ids") or []), ""), 64)
        else:
            _degrade(res["degraded"], SCOPE,
                     detail=f"report_persist_failed: {_clip(saved.get('error'), MAX_DETAIL)}")

    if actionable and res["notify_enabled"]:
        title = (f"自治档位评审 {ts[:10]}: 建议升档 {len(res['upgrades'])} 个, "
                 f"建议降档 {len(res['downgrades'])} 个")
        out = notify.notify("autonomy_review", title, res["report_markdown"],
                            report_id=res["report_id"], created_at=ts)
        res["notify_id"] = _clip(out.get("notify_id"), 64)
        res["notify_status"] = _clip(out.get("status"), 32)
        res["notify_forward"] = _clip(out.get("forward"), 32)
        res["notify_error"] = _clip(out.get("error"), MAX_REASON)
        if not out.get("ok"):
            _degrade(res["degraded"], res["notify_id"] or SCOPE,
                     detail=f"notify_failed: {res['notify_error'] or UNKNOWN}")

    detail = (f"verdict={res['verdict']} actions={res['action_count']} "
              f"upgrade={len(res['upgrades'])} downgrade={len(res['downgrades'])} "
              f"blocked={len(res['blocked'])} actionable={actionable}")
    store.ledger(EVENT_REVIEW if actionable else EVENT_REVIEW_SKIP,
                 verdict=res["verdict"], scope="review_all",
                 ref_id=res["report_id"] or UNKNOWN, detail=_clip(detail, MAX_DETAIL))

    res["elapsed_ms"] = _elapsed_ms(started)
    return res


# ============================================================== 观测面自检
def status() -> dict:
    """只读自检快照(STATUS_KEYS 固定 17 键), 供 GET 观测面序列化。

    两个钉死的 False 是本模块最重要的对外承诺:
      · `llm_used=False` —— 评审是纯确定性计算(门槛比较 + 计数), 没有 LLM 参与,
        于是"同样的数据必然得到同样的结论", 报告可被复核。
      · `writes_route_state=False` —— 本模块**没有任何写回档位的路径**: 不改
        ops_audit.human_decision、不改 ops_config、不改 rego 的 action_meta。
        "Agent 不能自己给自己提权"在这里不靠自觉, 而是结构上没有那个写路径。

    `policy.status()` 只调一次(它内部已查过 catalog); 动作全集走
    `action_universe(None)` 的 quiet 路径, 不额外记降级。engine 是**能力探测**
    (配了 URL ⇒ http, 找到二进制 ⇒ eval)而非"上一次实际用了哪个", 与
    `planner.status()` 同口径; 实际引擎看 review_all 的回显。
    **不回显任何绝对路径**(硬规则⑩)。
    """
    started = time.monotonic()
    pstat = policy.status()
    universe = action_universe(None)

    if _clip(pstat.get("opa_url_masked")):
        engine = policy.ENGINE_HTTP
    elif pstat.get("opa_binary_found"):
        engine = policy.ENGINE_EVAL
    else:
        engine = policy.ENGINE_NONE

    degraded: list = []
    for note in pstat.get("degraded") or []:
        text = _clip(note, MAX_REASON)
        if text and text not in degraded:
            degraded.append(text)

    return {
        "llm_used": False,
        "writes_route_state": False,
        "gates": gates(),
        "gate_count": len(GATES),
        "action_universe": universe,
        "catalog_ok": bool(pstat.get("catalog_ok")),
        "catalog_count": _int(pstat.get("catalog_count")),
        "engine": engine,
        "mode": _clip(pstat.get("mode"), 16),
        "config_locked": bool(pstat.get("locked")),
        "lock_reason": _clip(pstat.get("lock_reason")),
        "blacklist_count": len(pstat.get("blacklist") or []),
        "notify_enabled": notify_enabled(),
        "max_rows": MAX_ROWS,
        "degraded": degraded,
        "checked_at": store.utcnow(),
        "elapsed_ms": _elapsed_ms(started),
    }
