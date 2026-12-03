"""PG 运维自治回路 · Analyst 分析面(确定性根因 + Librarian 知识召回)

蓝本对应关系
------------------------------------------------------------------
蓝本《将传统的 Postg...》的分析层是「把 Sensor 采到的指标丢给 LLM, 让模型输出
根因与建议动作」, 其主链路样例(L741)是"磁盘占用过高 → 清理日志"。本模块借鉴
的是**这条链路的形状**(指标 → 判定 → 结构化根因 → 建议动作 → 置信分 → 档位请求),
不借鉴它的**判定手段**。五处不可照搬:

    ① LLM 判定不可复现 ⇒ 同一份指标两次分析可能给出不同动作。本回路的下游是
       Executor(真会执行脚本), 判定不可复现等于把"是否自动执行"交给采样噪声。
       → 判定全部走**确定性规则表 RULES**(阈值/方向/动作/风险/档位上限都是数据),
         LLM 完全不进决策路径(`status()["llm_used"] is False` 可被测试钉死)。
    ② 蓝本的根因文本会带慢 SQL 原文进 Prompt(违红线①: 原始敏感数据不进 Prompt)。
       → 本模块 `evidence` 只由**指标名 + 数值 + 阈值 + 周期数**拼成, 不含任何
         SQL 文本、DSN、绝对路径。慢 SQL 只以 queryid 与耗时数字出现。
    ③ 蓝本用 pgvector 1536 维做知识召回。本机无 pgvector 也无任何向量服务,
       store 侧已改用 `bugfix_embed_service` 的零 key 向量替身; 本模块复用同一
       后端(单一真值), 并把 `degraded` 标记透传出来 —— 降级召回与真模型召回
       在返回体里可区分。
    ④ 蓝本单点越阈即告警 ⇒ 采集抖动(一次 IO 尖峰)就产出动作。
       → **误报抑制两道闸**: (a) 连续 `min_streak` 个采集周期都越阈才算确认;
         (b) 同一 action_key 近 `false_alert_days` 天内被人工标过 `is_false_alert`
         ⇒ 直接抑制。两道闸的落点都在返回体的 `suppressed` 里(可观测, 不静默)。
    ⑤ 蓝本的置信分是模型自报的一个数, 无来源、无档位含义。
       → 本模块置信分**逐项可追溯**: 规则基础分 + 连续周期加分 + 基线偏离加分
         - 无基线扣分, 每一笔加/扣分都在 `notes` 里写明原因; 分档阈值不自己造,
         直接读 `policy.build_config()` 的 l1/l2_confidence_min(单一真值来自
         ops_config, 与 OPA 看到的是同一份配置)。

知识召回**永不参与置信加分**(本模块最重要的一条设计决定)
------------------------------------------------------------------
Analyst 会把确认的根因写回 ops_knowledge(自学习), 而召回又是按相似度取知识。
若"召回到相似知识"能给置信分加分, 就形成自我强化回路: 自己写的知识给自己加分
⇒ 同一问题每轮巡检置信分单调上涨 ⇒ 本该停在 L0(只出建议)的动作被刷成 L2
(维护窗内自动执行)。这正是 review 模块量化准入要防的"挣来的档位变成刷出来的
档位"。故: 召回结果只作为**人工研判上下文**进返回体与日报, 不进 `_score()`。

verdict 三分(安全硬规则强制项③ fail-closed, 且绝不谎报 correct)
------------------------------------------------------------------
    incorrect  真实故障: 读时序/读审批台账抛异常、报告落库失败
    unknown    无从判定: 窗口内所有规则指标都没有样本(PG 未配 DSN 是常态)、
               或策略配置不可信/紧急锁导致档位请求一律压回 L0(config:locked)
    correct    该算的都算到了(软缺口不降级整体结论, 但仍进 degraded 列表可见)

红线对齐
------------------------------------------------------------------
    ① 敏感数据不进 Prompt/不出对外视图: 本模块不调用 LLM; evidence 与日报正文
      只含指标名与数值。
    ② 不允许静默失败: 降级三件套(degraded 列表 + logger.warning + store.ledger),
      抑制决策也全部进返回体的 `suppressed`。
    ③ 关键字段任何路径非空: `run_analyze()` 返回键集恒为 RESULT_KEYS 的 19 键,
      全降级路径同样满足; 无根因时 action_key="none"、confidence=0.0、ceiling="L0"。
    ⑩ 不外泄内部细节: 异常只回显 `exc.__class__.__name__` + 截断文本。
"""

import logging
import math
import os
import time
from datetime import UTC, datetime, timedelta

from services import bugfix_embed_service as embed
from services import pgops_policy_service as policy
from services import pgops_sensor_service as sensor
from services import pgops_store_service as store

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- env 旋钮
_ENV_WINDOW = "PGOPS_ANALYST_WINDOW_MINUTES"
_ENV_STREAK_HOURS = "PGOPS_ANALYST_STREAK_HOURS"
_ENV_MIN_STREAK = "PGOPS_ANALYST_MIN_STREAK"
_ENV_BASELINE_DAYS = "PGOPS_ANALYST_BASELINE_DAYS"
_ENV_FALSE_ALERT_DAYS = "PGOPS_ANALYST_FALSE_ALERT_DAYS"
_ENV_TOP_K = "PGOPS_ANALYST_TOP_K"

DEFAULT_WINDOW_MINUTES = 10
MAX_WINDOW_MINUTES = 1440
DEFAULT_STREAK_HOURS = 6
MAX_STREAK_HOURS = 168
DEFAULT_MIN_STREAK = 2
MAX_MIN_STREAK = 20
DEFAULT_BASELINE_DAYS = 7
MAX_BASELINE_DAYS = 90
DEFAULT_FALSE_ALERT_DAYS = 7
MAX_FALSE_ALERT_DAYS = 90
DEFAULT_TOP_K = 3
MAX_TOP_K = 20

#: 基线至少要有这么多样本才算"有基线"。1 个样本的均值就是它自己, 拿它当基线
#: 判偏离等于拿当前值跟自己比 ⇒ 偏离恒为 0, 是"看起来有基线"的假象。
MIN_BASELINE_SAMPLES = 3
#: 偏离基线多少个百分点才给置信加分。
BASELINE_DEV_PCT = 30.0
STREAK_BONUS = 5.0
STREAK_BONUS_MIN = 3
BASELINE_BONUS = 5.0
NO_BASELINE_PENALTY = 10.0
CONF_MIN = 0.0
CONF_MAX = 100.0

#: 召回相似度低于此值视为"没找到"。hash_embed 带 1.0 偏置项 ⇒ 任意两段文本的
#: 余弦都 > 0, 不设下限就会把噪音当历史经验喂给日报。
KNOWLEDGE_SIM_MIN = 0.10
KNOWLEDGE_SCAN_LIMIT = 200
EVIDENCE_MAX = 300

# ---------------------------------------------------------------- 台账与结论
SCOPE = "analyst"
EVENT_ANALYZE = "analyze"
EVENT_SKIP = "analyze_skip"
# 刻意**不用** store.EVENT_EXECUTE: 那是 Executor 的真实执行留痕, 也是
# `recent_fail_count()` 熔断计数的唯一来源。分析失败不该触发自动执行熔断。

V_CORRECT = "correct"
V_INCORRECT = "incorrect"
V_UNKNOWN = "unknown"

#: unknown 级降级: 不是故障, 但足以让整体结论停在"不知道"。
UNKNOWN_GAPS = ("config:locked", "metrics:no_data")
#: 软缺口: 既不算故障也不改整体结论(与 sensor.SOFT_GAPS 同一语义)。
SOFT_GAPS = ("knowledge:empty", "knowledge:embed_unavailable",
             "baseline:no_history", "metrics:partial")

TIER_HIGH = "high"
TIER_MEDIUM = "medium"
TIER_LOW = "low"
TIERS = (TIER_HIGH, TIER_MEDIUM, TIER_LOW)

NO_ACTION = "none"

OP_GE = ">="
OP_LE = "<="
OPS = (OP_GE, OP_LE)

_RANK = {policy.L0: 0, policy.L1: 1, policy.L2: 2}
_RANK_NAME = {0: policy.L0, 1: policy.L1, 2: policy.L2}

# ---------------------------------------------------------------- 规则表
# 规则是**数据不是代码**: 加一条判定 = 加一行, 不改判定逻辑。metric 名一律引用
# sensor 的常量(单一真值), 拼错会在 import 期就 AttributeError 而不是静默采不到。
# ceiling 是本条规则**愿意请求的最高档位**(最终档位由 policy.evaluate 决定, 它
# 还会再过配置可信度/紧急锁/熔断/OPA 四道闸)。risk_level 描述动作本身的风险:
#   disk_clean_logs 判 low 的前提是它只走 Executor 白名单脚本、只删匹配保留期
#   的日志/临时文件、永不触碰数据目录 —— 前提一旦变化, 这行必须同步改。
RULE_KEYS = ("metric", "op", "threshold", "unit", "action_key", "action_name",
             "risk_level", "ceiling", "base_confidence", "category", "cause")

RULES = (
    {"metric": sensor.M_DISK_USED_PCT, "op": OP_GE, "threshold": 90.0, "unit": "%",
     "action_key": "disk_clean_logs", "action_name": "清理过期日志与临时文件",
     "risk_level": "low", "ceiling": policy.L2, "base_confidence": 85.0,
     "category": "disk", "cause": "磁盘占用过高(>=90%)"},
    {"metric": sensor.M_DISK_USED_PCT, "op": OP_GE, "threshold": 80.0, "unit": "%",
     "action_key": "disk_usage_review", "action_name": "磁盘占用趋势复核",
     "risk_level": "low", "ceiling": policy.L0, "base_confidence": 60.0,
     "category": "disk", "cause": "磁盘占用偏高(>=80%)"},
    # 缓存命中率: sensor 侧空库记 **100 而非 0**(见 sensor.collect_pg 注释), 本表
    # 的方向是 `<= 90` ⇒ 空库恒不命中, 不会把刚建好的空库判成缓存失效。
    {"metric": sensor.M_CACHE_HIT_RATE, "op": OP_LE, "threshold": 90.0, "unit": "%",
     "action_key": "cache_hit_review", "action_name": "缓存命中率与索引复核",
     "risk_level": "low", "ceiling": policy.L0, "base_confidence": 55.0,
     "category": "cache", "cause": "缓存命中率偏低(<=90%)"},
    {"metric": sensor.M_LOCK_WAIT, "op": OP_GE, "threshold": 10.0, "unit": "个",
     "action_key": "lock_wait_inspect", "action_name": "锁等待来源排查",
     "risk_level": "low", "ceiling": policy.L0, "base_confidence": 50.0,
     "category": "lock", "cause": "锁等待堆积(>=10)"},
    {"metric": sensor.M_ACTIVE_CONN, "op": OP_GE, "threshold": 100.0, "unit": "个",
     "action_key": "conn_pressure_review", "action_name": "连接压力与连接池复核",
     "risk_level": "low", "ceiling": policy.L0, "base_confidence": 50.0,
     "category": "conn", "cause": "活跃连接数偏高(>=100)"},
)

#: 同一指标可能命中多条规则(如磁盘 92% 同时命中 >=90 与 >=80)。**只保留最强的一条**
#: 否则会产出两个根因、两条审批、两次通知, 而它们说的是同一件事。
FINDING_KEYS = ("metric", "value", "unit", "op", "threshold", "streak",
                "required_streak", "state", "baseline_avg", "baseline_samples",
                "deviation_pct", "action_key")
ROOT_CAUSE_KEYS = ("cause", "category", "action_key", "action_name", "risk_level",
                   "ceiling", "confidence", "tier", "evidence", "streak",
                   "deviation_pct", "knowledge_count", "knowledge_top", "notes")
SUPPRESS_KEYS = ("metric", "action_key", "value", "streak", "reason")

#: `run_analyze()` 返回结构的键集(红线③: 任何路径恒定)。
RESULT_KEYS = ("ok", "verdict", "analyze_time", "elapsed_ms", "window_minutes",
               "min_streak", "metrics_seen", "samples", "findings", "suppressed",
               "root_causes", "action_key", "confidence", "tier", "risk_level",
               "ceiling", "report_id", "knowledge_backend", "degraded")

STATE_CONFIRMED = "confirmed"
STATE_WATCH = "watch"


# ---------------------------------------------------------------- 取值容错
def _num(value: object, default: float = 0.0) -> float:
    """float 容错(与 sensor._f 同源语义): 缺失/NULL/畸形一律回落 default, 绝不抛。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clip(text: object, limit: int = EVIDENCE_MAX) -> str:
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
    logger.warning("pgops analyst %s 降级: %s", ref, text)
    store.ledger(EVENT_SKIP, verdict=verdict, scope=SCOPE, ref_id=ref, detail=text)


def _note(degraded: list, ref: str, detail: str, *, verdict: str = V_UNKNOWN) -> None:
    """非异常的降级(缺样本/空知识库/无基线): 同样三件套, 只是没有 exc。"""
    degraded.append(f"{ref}:{detail}")
    logger.info("pgops analyst %s: %s", ref, detail)
    store.ledger(EVENT_SKIP, verdict=verdict, scope=SCOPE, ref_id=ref, detail=detail)


def _clamp_int(raw: object, default: int, lo: int, hi: int) -> int:
    """env/入参整数钳制。不可解析回落默认 —— 分析面不该因配置手滑而瘫。"""
    val = _int(raw, -1)
    if val < 0:
        return default
    return min(max(val, lo), hi)


# ---------------------------------------------------------------- env 解析
def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    return _clamp_int(os.environ.get(name, "").strip() or None, default, lo, hi)


def window_minutes() -> int:
    """本轮分析看多长的窗口(分钟)。窗口太短 ⇒ 一次采集抖动就成了"趋势"。"""
    return _int_env(_ENV_WINDOW, DEFAULT_WINDOW_MINUTES, 1, MAX_WINDOW_MINUTES)


def streak_hours() -> int:
    """回看多长时间来数连续周期。必须 > 采集间隔的数倍, 否则 streak 恒为 1。"""
    return _int_env(_ENV_STREAK_HOURS, DEFAULT_STREAK_HOURS, 1, MAX_STREAK_HOURS)


def min_streak() -> int:
    """确认一个根因所需的连续越阈周期数(误报抑制闸 a)。1 = 关掉抑制。"""
    return _int_env(_ENV_MIN_STREAK, DEFAULT_MIN_STREAK, 1, MAX_MIN_STREAK)


def baseline_days() -> int:
    """基线回看天数。"""
    return _int_env(_ENV_BASELINE_DAYS, DEFAULT_BASELINE_DAYS, 1, MAX_BASELINE_DAYS)


def false_alert_days() -> int:
    """人工标记误报后的抑制天数(误报抑制闸 b)。"""
    return _int_env(_ENV_FALSE_ALERT_DAYS, DEFAULT_FALSE_ALERT_DAYS, 1, MAX_FALSE_ALERT_DAYS)


def top_k() -> int:
    """知识召回条数上限。"""
    return _int_env(_ENV_TOP_K, DEFAULT_TOP_K, 1, MAX_TOP_K)


# ---------------------------------------------------------------- 时序读取
#: 单次时序扫描上限。**取自 store.MAX_LIMIT 而不是自定一个更大的数**: store 侧
#: `_limit()` 会把超限值钳回 MAX_LIMIT, 自带 2000 只是"看起来取得多"。
SERIES_SCAN_LIMIT = store.MAX_LIMIT


def _now_of(now: datetime | None) -> datetime:
    """把可选的注入时刻归一成 tz-aware UTC。

    生产路径 now=None ⇒ 与 store.utcnow() 同一基准; 测试注入 now 只为让"连续两个
    采集周期"可复现。naive datetime 一律按 UTC 解释(而不是本地时区): 时间串全程
    带 +00:00 偏移做字典序比较, 混入本地时区会让同一份数据在不同机器上判定不同。
    """
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _ts_of(now: datetime | None) -> str:
    """与 store.utcnow() **同格式**的时间串(定长 + 同 +00:00 偏移)。

    不自己拼格式: store.utcnow() 用 isoformat(timespec="seconds"), 落库的
    collect_time / report_time 全是这个格式, 字典序即时间序。
    """
    if now is None:
        return store.utcnow()
    return _now_of(now).isoformat(timespec="seconds")


def _since(now: datetime | None, *, minutes: int) -> str:
    """窗口左端点(含)。与 _ts_of 同格式 ⇒ 可直接与 collect_time 字典序比较。

    不复用 store._since: 它只吃 hours/days 且右端点恒为 datetime.now(UTC), 无法注入
    now ⇒ 测试造不出可复现的时序。这里自己减 timedelta, 但**格式**沿用 store 的
    isoformat(timespec="seconds")(单一真值见 store._since 注释)。
    """
    return (_now_of(now) - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _window_hours(now: datetime | None, minutes: int) -> float:
    """把 (基准时刻, 分钟窗) 换算成 store.metric_series 的 window_hours。

    store 侧窗口的**右端点恒为 datetime.now(UTC)**, 本模块支持注入 now, 两者不一致时
    把偏移量并进窗口, 再由调用方用精确的 since 做左端点过滤。宁可多取再筛掉, 不可少取
    —— 少取会把"连续两个周期"读成"单点", 直接改变误报抑制的判定结论(红线②的反面:
    静默地少算)。
    """
    skew = abs((datetime.now(UTC) - _now_of(now)).total_seconds()) / 3600.0
    return round(minutes / 60.0 + skew + 1.0, 4)


def _series_buckets(metric: str, rule: dict, since: str, *,
                    window_hours: float) -> list[tuple[str, float]]:
    """把时序行按**采集周期**分桶并按规则方向聚合, 返回时间升序的 [(ts, value)]。

    为什么必须分桶: 同一采集周期里同一指标可能有多行(tags 不同, 例如多块盘各一行),
    直接取"最后一行"会让结论取决于 sqlite 的行序 —— 那是在测数据库而不是在测判定。
    聚合方向跟规则走: `>=` 取最坏(最大), `<=` 取最坏(最小)。
    ISO8601(UTC) 字符串的字典序即时间序, 故排序无需解析时间。
    """
    buckets: dict[str, float] = {}
    res = store.metric_series(metric, window_hours=window_hours, limit=SERIES_SCAN_LIMIT)
    if not res.get("ok"):
        # 读时序失败不是"没数据": 静默当成 no_data 会把"库坏了"伪装成"PG 未配 DSN"
        # 这一常态(红线②)。抛出去由 run_analyze 的 try/except 收成 hard=incorrect。
        # **不带 res["error"] 文本**: store 的 error 是 "{类名}: {异常}"[:300], 可能含
        # SQL 片段(红线⑩); 真细节 store 侧已进 store_ledger + logger.warning。
        raise RuntimeError("metric_series_not_ok")
    for row in res.get("rows") or []:
        ts = str(row.get("collect_time") or "")
        # store 侧左端点由 window_hours 从 now() 倒推, 与本模块注入的 now 未必重合;
        # 这里用精确的 since 再过一遍(多取的筛掉 —— 少取会把"连续两周期"读成单点)。
        if not ts or ts < since:
            continue
        val = _num(row.get("metric_value"))
        prev = buckets.get(ts)
        if prev is None:
            buckets[ts] = val
        elif rule["op"] == OP_GE:
            buckets[ts] = max(prev, val)
        else:
            buckets[ts] = min(prev, val)
    return [(ts, buckets[ts]) for ts in sorted(buckets)]


def latest_value(metric: str, rule: dict, *, window: int | None = None,
                 now: datetime | None = None) -> dict:
    """窗口内的当前值。返回 {value, samples, collect_time}; 无样本时 value=None。"""
    span = window_minutes() if window is None else _clamp_int(window, 1, MAX_WINDOW_MINUTES)
    since = _since(now, minutes=span)
    buckets = _series_buckets(metric, rule, since, window_hours=_window_hours(now, span))
    if not buckets:
        return {"value": None, "samples": 0, "collect_time": ""}
    ts, val = buckets[-1]
    return {"value": val, "samples": len(buckets), "collect_time": ts}


def streak(metric: str, rule: dict, *, hours: int | None = None,
           now: datetime | None = None) -> int:
    """从最近一个采集周期往回数, 连续越阈的周期数(误报抑制闸 a 的输入)。"""
    span = streak_hours() if hours is None else _clamp_int(hours, 1, MAX_STREAK_HOURS)
    since = _since(now, minutes=span * 60)
    buckets = _series_buckets(metric, rule, since,
                              window_hours=_window_hours(now, span * 60))
    count = 0
    for _, val in reversed(buckets):
        if not _rule_hit(rule, val):
            break
        count += 1
    return count


def _rule_hit(rule: dict, value: float) -> bool:
    if rule["op"] == OP_GE:
        return value >= rule["threshold"]
    return value <= rule["threshold"]


def baseline(metric: str, *, days: int | None = None,
             now: datetime | None = None) -> dict:
    """历史基线(均值 + 样本数)。返回 {known, n_samples, avg_value}。

    `known=False` 表示**没有可用基线**(样本 < MIN_BASELINE_SAMPLES): 此时不得把
    avg_value 当基线用, 也不得判"偏离", 否则就是拿一两个点编造趋势。
    """
    span = baseline_days() if days is None else _clamp_int(days, 1, MAX_BASELINE_DAYS)
    # metrics_stats 在 SQL 里 GROUP BY 聚合, 无法事后再按精确 since 过滤 ⇒ 只能用
    # _window_hours 把 now 偏移并进窗口(略宽)。宽一点的基线是可接受的; 窄了才会把
    # "有历史"读成"无历史", 触发 NO_BASELINE_PENALTY 之外还丢掉偏离证据。
    stats = store.metrics_stats(metric, window_hours=_window_hours(now, span * 24 * 60))
    if not stats.get("ok"):
        raise RuntimeError("metrics_stats_not_ok")
    rows = stats.get("rows") or []
    row = rows[0] if rows else {}
    n = _int(row.get("n"))
    return {"known": n >= MIN_BASELINE_SAMPLES, "n_samples": n,
            "avg_value": _num(row.get("v_avg"))}


def deviation_pct(value: float, avg: float) -> float | None:
    """相对基线偏离百分比。avg<=0 时返回 None(除零无意义, 不做"偏离 0%"的假结论)。"""
    if avg <= 0:
        return None
    return round((value - avg) / avg * 100.0, 2)


def false_alert_suppressed(action_key: str, *, days: int | None = None,
                           now: datetime | None = None) -> tuple[bool, str]:
    """误报抑制闸 b: 近 N 天内同一 action_key 被人工标过 is_false_alert ⇒ 抑制。

    读的是 ops_audit(人工审批台账), 也就是**人的判断**优先于规则表: 规则再自信,
    人说过"这是误报", 本模块就不再拿它去产出动作。返回 (是否抑制, 依据短串)。
    """
    span = false_alert_days() if days is None else _clamp_int(days, 1, MAX_FALSE_ALERT_DAYS)
    # 复用 _window_hours 把 now 偏移折进天数: 多看一天历史误报标记是**更保守**的方向
    # (更容易抑制), 少看才会把人说过"这是误报"的动作重新推给人。
    window_days = round(_window_hours(now, span * 24 * 60) / 24.0, 4)
    res = store.list_audit(action_key=action_key, window_days=window_days,
                           limit=KNOWLEDGE_SCAN_LIMIT)
    if not res.get("ok"):
        raise RuntimeError("list_audit_not_ok")
    for row in res.get("rows") or []:
        if _int(row.get("is_false_alert")) == 1:
            return True, f"false_alert:{str(row.get('audit_id') or '')[:12]}"
    return False, ""


# ---------------------------------------------------------------- 置信打分
#: 分档阈值的兜底值。**只在 ops_config 里读不到时用**(与 store._SEED_CONFIG 的
#: 播种值一致)。正常情况下走 `policy.build_config()`, 那里是单一真值。
DEFAULT_L1_CONF_MIN = 70.0
DEFAULT_L2_CONF_MIN = 80.0


def _clip_conf(value: float) -> float:
    return round(min(max(_num(value), CONF_MIN), CONF_MAX), 2)


def _score(rule: dict, streak_count: int, base: dict,
           dev_pct: float | None) -> tuple[float, list[str]]:
    """置信分 = 规则基础分 ± 证据修正, **每一笔都在 notes 里写明原因**。

    为什么无基线要**扣分**而不是"不加不减": 没有历史基线时, 本模块无法区分
    "这台机器一直跑在 91%" 与 "十分钟前刚从 40% 冲上 91%"。前者是稳态(出建议
    即可), 后者是正在发生的事故。分不清就该更保守 —— 扣分把它推离 L1/L2 阈值,
    让"数据不足"表现为"少自动执行", 而不是表现为"照常自动执行"。
    """
    conf = _num(rule.get("base_confidence"))
    notes = [f"base:{rule.get('base_confidence')}"]
    if streak_count >= STREAK_BONUS_MIN:
        conf += STREAK_BONUS
        notes.append(f"streak>={STREAK_BONUS_MIN}:+{STREAK_BONUS}(streak={streak_count})")
    else:
        notes.append(f"streak<{STREAK_BONUS_MIN}:+0(streak={streak_count})")
    if not base.get("known"):
        conf -= NO_BASELINE_PENALTY
        notes.append(f"no_baseline:-{NO_BASELINE_PENALTY}"
                     f"(samples={base.get('n_samples')}<{MIN_BASELINE_SAMPLES})")
    elif dev_pct is not None and abs(dev_pct) >= BASELINE_DEV_PCT:
        conf += BASELINE_BONUS
        notes.append(f"baseline_dev>={BASELINE_DEV_PCT}%:+{BASELINE_BONUS}(dev={dev_pct}%)")
    else:
        notes.append(f"baseline_dev<{BASELINE_DEV_PCT}%:+0(dev={dev_pct}%)")
    return _clip_conf(conf), notes


def tier(confidence: float, l1_min: float, l2_min: float) -> str:
    """置信分 → 档位**请求**(high/medium/low)。

    只是请求: 最终能不能自动执行由 `policy.evaluate()` 决定(它还要过配置可信度、
    紧急锁、熔断、OPA 四道闸)。阈值由调用方从 `policy.build_config()` 传入,
    本函数不自带默认值 —— 阈值只能有一个来源。
    """
    conf = _num(confidence)
    if conf >= _num(l2_min, DEFAULT_L2_CONF_MIN):
        return TIER_HIGH
    if conf >= _num(l1_min, DEFAULT_L1_CONF_MIN):
        return TIER_MEDIUM
    return TIER_LOW


def _request_ceiling(rule: dict, tier_name: str, *, cfg_locked: bool = False) -> str:
    """本条根因**愿意请求**的最高档位 = min(规则上限, 档位对应档)。

    cfg_locked 或低档 ⇒ 一律 L0(只出建议)。规则上限是硬顶: 即便置信分冲到 100,
    `disk_usage_review` 这种"复核类"动作也永远停在 L0 —— 没有可执行的白名单脚本,
    自动执行它等于让 Executor 去跑一个不存在的动作。
    """
    if cfg_locked or tier_name == TIER_LOW:
        return policy.L0
    want = 1 if tier_name == TIER_MEDIUM else 2
    return _RANK_NAME[min(_RANK.get(str(rule.get("ceiling") or policy.L0), 0), want)]


def _rule_strength(rule: dict) -> tuple[float, int]:
    """同一指标多规则命中时的"谁更强"排序键: 基础分优先, 再比档位上限。"""
    return (_num(rule.get("base_confidence")), _RANK.get(str(rule.get("ceiling")), 0))


# ---------------------------------------------------------------- Librarian
KNOWLEDGE_TITLE_MAX = 200
KNOWLEDGE_BODY_MAX = 2000
LEARN_KEYS = ("ok", "knowledge_id", "degraded", "error", "embed_backend", "embed_dim")
RECALL_KEYS = ("items", "count", "backend", "gap")
KNOWLEDGE_ITEM_KEYS = ("knowledge_id", "title", "category", "similarity")


def _cosine(a: list, b: list) -> float:
    """余弦相似度。维度不等/空向量/零范数一律返回 0.0(= 没找到), 绝不抛。

    返回 0 而不是"跳过并报警"的理由: hash_embed 换 dim 或知识行向量损坏时,
    召回结果变少是**正确的保守行为**; 把它升级成故障会让"知识库没建好"这件事
    看起来像"分析链路坏了", 掩盖真正需要人处理的信号。损坏行已由 store 侧
    `load_knowledge_vectors` 记 "vector_unparsable:<id>" 台账。
    """
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(_num(x) * _num(y) for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(_num(x) * _num(x) for x in a))
    nb = math.sqrt(sum(_num(y) * _num(y) for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def _embed_state() -> tuple[str, bool]:
    """(后端名, 是否降级)。嵌入面坏掉不该连带分析面 import/调用失败。

    用一次探针 embed_text 取 backend tag: `bugfix_embed_service` **没有** backend()
    函数, 后端名只能从 `embed_text()` 返回的二元组第二项拿; `is_degraded()` 也
    **必须传 tag**(它判的是 tag == HASH_BACKEND)。
    """
    try:
        _vec, tag = embed.embed_text("pgops analyst probe")
        return str(tag or ""), bool(embed.is_degraded(str(tag or "")))
    except Exception as e:                                     # pragma: no cover
        logger.warning("pgops analyst 嵌入后端探测降级: %s", e.__class__.__name__)
        return "", True


def recall(text: object, *, category: str | None = None, limit: int | None = None) -> dict:
    """按语义相似度召回历史处置知识(蓝本 Librarian 的本地零 key 复刻)。

    **返回体永不参与 `_score()`**(见模块 docstring「知识召回永不参与置信加分」)。
    任何失败都只体现在 `gap` 字段里, 由调用方决定是否记降级 —— 召回不是判定
    链路的一环, 它坏了不该让本轮分析变成 incorrect。
    """
    want = top_k() if limit is None else _clamp_int(limit, top_k(), 1, MAX_TOP_K)
    query = _clip(text, EVIDENCE_MAX)
    backend, emb_degraded = _embed_state()
    out: dict = {"items": [], "count": 0, "backend": backend, "gap": ""}
    if not query:
        out["gap"] = "knowledge:query_empty"
        return out
    try:
        vec, vec_backend = embed.embed_text(query)          # **二元组**
        vec_degraded = embed.is_degraded(str(vec_backend or ""))
    except Exception as e:
        out["gap"] = f"knowledge:embed_error:{e.__class__.__name__}"
        return out
    out["backend"] = str(vec_backend or backend)
    if not vec:
        out["gap"] = "knowledge:embed_empty"
        return out
    if vec_degraded or emb_degraded:
        out["gap"] = "knowledge:embed_unavailable"   # 软缺口: 继续召回, 但标记降级
    try:
        # category=None 会让 store 侧拼出 WHERE category=NULL(恒不真)⇒ 知识库"看起来空"。
        bank = store.load_knowledge_vectors(category=str(category or ""),
                                            limit=KNOWLEDGE_SCAN_LIMIT)
    except Exception as e:
        out["gap"] = f"knowledge:load_error:{e.__class__.__name__}"
        return out
    if not bank.get("ok"):
        out["gap"] = "knowledge:load_not_ok"
        return out
    items = bank.get("rows") or []          # **键是 rows 不是 items**
    if not items:
        out["gap"] = "knowledge:empty"
        return out
    scored: list[tuple[float, dict]] = []
    for item in items:
        sim = _cosine(vec, item.get("vector") or [])
        if sim >= KNOWLEDGE_SIM_MIN:
            scored.append((sim, item))
    scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("id") or "")))
    out["items"] = [{"knowledge_id": str(it.get("id") or ""),   # store 侧键是 "id"
                     "title": str(it.get("title") or ""),
                     "category": str(it.get("category") or ""),
                     "similarity": round(sim, 4)} for sim, it in scored[:want]]
    out["count"] = len(out["items"])
    return out


def _knowledge_body(rule: dict) -> str:
    """写回知识库的正文。**只由规则表拼成, 不含本轮实测值/置信分/streak**。

    这是刻意的: ops_knowledge.id = sha256(category|title|content), 若正文里带
    每轮都在变的数字, 同一个根因每轮巡检都会新增一行 ⇒ 知识库被自己的输出灌满,
    召回全是自我复制的条目。稳定正文 ⇒ upsert 幂等 ⇒ 一个根因永远只占一行。
    """
    return _clip(f"{rule.get('cause')} | 判定依据: {rule.get('metric')} {rule.get('op')} "
                 f"{rule.get('threshold')}{rule.get('unit')} | 建议动作: "
                 f"{rule.get('action_name')} ({rule.get('action_key')}) | "
                 f"风险等级: {rule.get('risk_level')} | 规则档位上限: {rule.get('ceiling')}",
                 KNOWLEDGE_BODY_MAX)


def learn(title: object, content: object, *, category: str = "general",
          now: datetime | None = None) -> dict:
    """把确认的根因写回 ops_knowledge(自学习闭环的写入端)。

    返回键集恒为 LEARN_KEYS。写失败**不抛**: 自学习是增益不是前提, 它坏了本轮
    分析结论依然成立, 只需降级可见。
    """
    out: dict = {"ok": False, "knowledge_id": "", "degraded": True, "error": "",
                 "embed_backend": "", "embed_dim": 0}
    try:
        got = store.upsert_knowledge(_clip(title, KNOWLEDGE_TITLE_MAX),
                                     _clip(content, KNOWLEDGE_BODY_MAX),
                                     category=str(category or "general"),
                                     create_time=_ts_of(now))
    except Exception as e:
        out["error"] = e.__class__.__name__
        store.ledger(EVENT_SKIP, verdict=V_INCORRECT, scope=SCOPE,
                     ref_id="knowledge_learn", detail=out["error"])
        logger.warning("pgops analyst 知识写回失败: %s", out["error"])
        return out
    # store 侧只返回 {"ok","rows","ids","error"} ⇒ LEARN_KEYS 的其余四键必须由本模块
    # 自己补全(否则 out 会带着初始的 degraded=True/embed_dim=0 谎报状态)。
    backend, emb_bad = _embed_state()
    out["ok"] = bool(got.get("ok"))
    out["error"] = _clip(got.get("error") or "", 120)
    out["knowledge_id"] = str((got.get("ids") or [""])[0])
    out["degraded"] = bool(emb_bad)
    out["embed_backend"] = backend
    out["embed_dim"] = _int(embed.EMBED_DIM)
    return out


# ---------------------------------------------------------------- 结论汇总
RISK_KEYS = ("action_key", "confidence", "tier", "risk_level", "ceiling",
             "root_cause_count", "suppressed_count", "verdict")

STATUS_KEYS = ("llm_used", "rules", "window_minutes", "streak_hours", "min_streak",
               "baseline_days", "false_alert_days", "top_k", "l1_confidence_min",
               "l2_confidence_min", "config_locked", "lock_reason", "config_degraded",
               "knowledge_backend", "knowledge_embed_degraded", "actions")


def _verdict(degraded: list, *, hard: bool = False) -> str:
    """三分结论。`hard=True`(读库/落库真异常)⇒ incorrect, 优先级最高。

    `knowledge:*` 一律是软缺口(召回不在判定链路上), 故这里只匹配 UNKNOWN_GAPS。
    """
    if hard:
        return V_INCORRECT
    for item in degraded:
        if any(str(item).startswith(gap) for gap in UNKNOWN_GAPS):
            return V_UNKNOWN
    return V_CORRECT


def _risk_summary(res: dict) -> dict:
    """ops_report.risk_summary_json 的内容: 只有标量, 无 SQL/路径/凭据(红线①)。"""
    return {"action_key": res.get("action_key") or NO_ACTION,
            "confidence": _num(res.get("confidence")),
            "tier": res.get("tier") or TIER_LOW,
            "risk_level": res.get("risk_level") or "low",
            "ceiling": res.get("ceiling") or policy.L0,
            "root_cause_count": len(res.get("root_causes") or []),
            "suppressed_count": len(res.get("suppressed") or []),
            "verdict": res.get("verdict") or V_UNKNOWN}


def to_markdown(res: dict) -> str:
    """巡检分析日报正文。**只含指标名与数值**(红线①): 无慢 SQL 原文、无 DSN、
    无绝对路径 —— 这份正文会进 ops_report 并被 notify 侧转发给管理员。
    """
    causes = res.get("root_causes") or []
    suppressed = res.get("suppressed") or []
    degraded = res.get("degraded") or []
    lines = [f"# PG 运维巡检分析 {res.get('analyze_time') or ''}",
             "",
             f"- 结论: {res.get('verdict') or V_UNKNOWN}"
             f" | 档位请求: {res.get('ceiling') or policy.L0}"
             f" | 建议动作: {res.get('action_key') or NO_ACTION}",
             f"- 置信: {res.get('confidence')} ({res.get('tier') or TIER_LOW})"
             f" | 风险等级: {res.get('risk_level') or 'low'}",
             f"- 窗口: {res.get('window_minutes')} 分钟"
             f" | 指标 {len(res.get('metrics_seen') or [])} 项"
             f" | 样本 {res.get('samples')} 条"
             f" | 连续周期门槛: {res.get('min_streak')}"]
    if not causes:
        lines += ["", "本轮无确认根因(所有指标在阈值内, 或被误报抑制闸拦下)。"]
    for idx, rc in enumerate(causes, 1):
        lines += ["", f"## {idx}. {rc.get('cause')}",
                  f"- 建议动作: {rc.get('action_name')} (`{rc.get('action_key')}`)",
                  f"- 置信: {rc.get('confidence')} ({rc.get('tier')})"
                  f" | 风险: {rc.get('risk_level')} | 档位上限: {rc.get('ceiling')}",
                  f"- 证据: {rc.get('evidence')}"]
        for note in rc.get("notes") or []:
            lines.append(f"  - {note}")
        tops = rc.get("knowledge_top") or []
        lines.append(f"- 历史处置知识: {rc.get('knowledge_count')} 条"
                     + (f"({'; '.join(tops)})" if tops else ""))
    if suppressed:
        lines += ["", "## 已抑制(未产出动作)"]
        lines += [f"- {s.get('metric')} → {s.get('action_key')}: {s.get('reason')}"
                  f" (value={s.get('value')}, streak={s.get('streak')})"
                  for s in suppressed]
    if degraded:
        lines += ["", "## 降级与缺口"] + [f"- {item}" for item in degraded]
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程
def run_analyze(*, persist: bool = True, now: datetime | None = None) -> dict:
    """跑一轮分析: 读时序 → 规则判定 → 误报抑制 → 打分分档 → (可选)落日报+写知识。

    返回键集**恒为 RESULT_KEYS 的 19 键**(红线③), 全降级路径同样满足。本函数
    对调用方**永不抛**: 读库/落库异常一律转成 `verdict=incorrect` + degraded 项
    + 台账, 因为"分析面炸了"本身必须是一条可观测记录, 而不是一个 500。
    """
    started = time.perf_counter()
    ts = _ts_of(now)   # store.utcnow() **无参**: 可注入时钟只能由本模块的时间助手给
    degraded: list[str] = []
    hard = False
    win = window_minutes()
    need = min_streak()
    res: dict = {
        "ok": False, "verdict": V_UNKNOWN, "analyze_time": ts, "elapsed_ms": 0,
        "window_minutes": win, "min_streak": need, "metrics_seen": [], "samples": 0,
        "findings": [], "suppressed": [], "root_causes": [], "action_key": NO_ACTION,
        "confidence": CONF_MIN, "tier": TIER_LOW, "risk_level": "low",
        "ceiling": policy.L0, "report_id": "", "knowledge_backend": "",
        "degraded": degraded,
    }
    l1_min, l2_min = DEFAULT_L1_CONF_MIN, DEFAULT_L2_CONF_MIN
    cfg_locked = False
    try:
        res["knowledge_backend"], _emb_bad = _embed_state()
        cfg, _cfg_deg, cfg_locked, lock_reason = policy.build_config()
        l1_min = _num(cfg.get("l1_confidence_min"), DEFAULT_L1_CONF_MIN)
        l2_min = _num(cfg.get("l2_confidence_min"), DEFAULT_L2_CONF_MIN)
        if cfg_locked:
            # 配置不可信/紧急锁 ⇒ 本轮所有根因的档位请求一律压回 L0(见
            # _request_ceiling)。这是 fail-closed: 不知道配置对不对时, 不自动执行。
            _note(degraded, "config:locked", _clip(lock_reason or "untrusted", 80))

        winners: dict[str, dict] = {}
        seen: set[str] = set()
        samples = 0
        for rule in RULES:
            metric = str(rule["metric"])
            try:
                cur = latest_value(metric, rule, now=now)
            except Exception as e:
                _degrade(degraded, f"series:{metric}", e)
                hard = True
                continue
            # `seen` 只收**真有样本**的指标。读成功但窗口内无样本(空库/采集未跑)
            # 不算"看到过": 否则下面的 `if not seen` 恒不成立, `metrics:no_data`
            # 成了死代码, 空库会被判成 correct —— 那是"没数据"伪装成"没问题"
            # 的假安全信号, 违 fail-closed(安全硬规则强制项③)。
            if cur.get("value") is None:
                continue
            seen.add(metric)
            samples += _int(cur.get("samples"))
            if not _rule_hit(rule, _num(cur.get("value"))):
                continue
            prev = winners.get(metric)
            if prev is None or _rule_strength(rule) > _rule_strength(prev["rule"]):
                winners[metric] = {"rule": rule, "cur": cur}

        missing = sorted({str(r["metric"]) for r in RULES} - seen)
        if not seen:
            _note(degraded, "metrics:no_data", f"window={win}min rules={len(RULES)}")
        elif missing:
            _note(degraded, "metrics:partial", ",".join(missing))

        findings: list[dict] = []
        suppressed: list[dict] = []
        root_causes: list[dict] = []
        noted: set[str] = set()
        for metric in sorted(winners):
            rule = winners[metric]["rule"]
            value = _num(winners[metric]["cur"].get("value"))
            try:
                st = streak(metric, rule, now=now)
                base = baseline(metric, now=now)
                fa_hit, fa_reason = false_alert_suppressed(str(rule["action_key"]), now=now)
            except Exception as e:
                _degrade(degraded, f"context:{metric}", e)
                hard = True
                continue
            dev = deviation_pct(value, _num(base.get("avg_value"))) if base.get("known") else None
            avg = _num(base.get("avg_value")) if base.get("known") else None
            findings.append({"metric": metric, "value": value, "unit": rule["unit"],
                             "op": rule["op"], "threshold": rule["threshold"],
                             "streak": st, "required_streak": need,
                             "state": STATE_CONFIRMED if st >= need else STATE_WATCH,
                             "baseline_avg": avg, "baseline_samples": _int(base.get("n_samples")),
                             "deviation_pct": dev, "action_key": rule["action_key"]})
            # 闸 b(人工误报标记)先于闸 a(连续周期): 人说过"这是误报", 就不该再拿
            # "它连续越阈了"当理由把动作重新推出去。
            if fa_hit:
                suppressed.append({"metric": metric, "action_key": rule["action_key"],
                                   "value": value, "streak": st, "reason": fa_reason})
                continue
            if st < need:
                suppressed.append({"metric": metric, "action_key": rule["action_key"],
                                   "value": value, "streak": st,
                                   "reason": f"streak_insufficient:{st}/{need}"})
                continue
            conf, notes = _score(rule, st, base, dev)
            tier_name = tier(conf, l1_min, l2_min)
            kn = recall(f"{rule['cause']} {metric}")
            gap = str(kn.get("gap") or "")
            if gap and gap not in noted:
                noted.add(gap)
                ref, _, detail = gap.partition(":")
                _note(degraded, ref, detail)
            root_causes.append({
                "cause": rule["cause"], "category": rule["category"],
                "action_key": rule["action_key"], "action_name": rule["action_name"],
                "risk_level": rule["risk_level"],
                "ceiling": _request_ceiling(rule, tier_name, cfg_locked=cfg_locked),
                "confidence": conf, "tier": tier_name,
                "evidence": _clip(f"{metric}={value}{rule['unit']} {rule['op']} "
                                  f"{rule['threshold']}{rule['unit']} streak={st} "
                                  f"baseline_avg={avg} deviation_pct={dev}"),
                "streak": st, "deviation_pct": dev, "knowledge_count": _int(kn.get("count")),
                "knowledge_top": [str(i.get("title") or "") for i in (kn.get("items") or [])],
                "notes": notes,
            })

        root_causes.sort(key=lambda rc: (-_num(rc["confidence"]), str(rc["action_key"])))
        res.update({"metrics_seen": sorted(seen), "samples": samples, "findings": findings,
                    "suppressed": suppressed, "root_causes": root_causes})
        if root_causes:
            top = root_causes[0]
            res.update({"action_key": top["action_key"], "confidence": top["confidence"],
                        "tier": top["tier"], "risk_level": top["risk_level"],
                        "ceiling": top["ceiling"]})
        res["verdict"] = _verdict(degraded, hard=hard)
        res["ok"] = res["verdict"] != V_INCORRECT

        if persist and root_causes:
            try:
                rep = store.record_report(to_markdown(res), risk_summary=_risk_summary(res),
                                          report_time=ts)
            except Exception as e:
                rep = {"ok": False, "error": e.__class__.__name__}
                _degrade(degraded, "report", e)
                hard = True
            if rep.get("ok"):
                # store 侧 _exec_batch 只回 {"ok","rows","ids","error"}: 报告主键在
                # ids[0](sha256 内容键), **没有 report_id 这个键**。
                res["report_id"] = str((rep.get("ids") or [""])[0])
                for rc in root_causes:
                    lr = learn(f"{rc['category']}:{rc['action_key']}",
                               _knowledge_body(winners_by_action(res, rc)),
                               category=str(rc["category"]), now=now)
                    if not lr.get("ok"):
                        _note(degraded, "knowledge:learn_failed",
                              _clip(lr.get("error") or "not_ok", 60))
            else:
                _note(degraded, "report:rejected", _clip(rep.get("error") or "not_ok", 80),
                      verdict=V_INCORRECT)
                hard = True
    except Exception as e:
        _degrade(degraded, "analyze", e)
        hard = True
    finally:
        res["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        res["verdict"] = _verdict(degraded, hard=hard)
        res["ok"] = res["verdict"] != V_INCORRECT
        store.ledger(EVENT_ANALYZE, verdict=res["verdict"], scope=SCOPE, ref_id=ts,
                     detail=_clip(f"causes={len(res['root_causes'])} "
                                  f"suppressed={len(res['suppressed'])} "
                                  f"findings={len(res['findings'])} "
                                  f"action={res['action_key']} conf={res['confidence']} "
                                  f"tier={res['tier']} ceiling={res['ceiling']} "
                                  f"degraded={len(degraded)}", 200))
    return res


def winners_by_action(res: dict, root_cause: dict) -> dict:
    """从 root_cause 反查它命中的规则行(供 `_knowledge_body` 拼稳定正文)。

    不把 rule 直接塞进 root_cause: ROOT_CAUSE_KEYS 是对外契约, 多一个键就等于让
    观测面多暴露一份规则表副本(而规则表的真值只有 RULES 一处)。
    """
    for rule in RULES:
        if rule["action_key"] == root_cause.get("action_key"):
            return rule
    return {"cause": root_cause.get("action_key"), "metric": "", "op": "",
            "threshold": "", "unit": "", "action_name": root_cause.get("action_name"),
            "action_key": root_cause.get("action_key"),
            "risk_level": root_cause.get("risk_level"),
            "ceiling": root_cause.get("ceiling")}


def status() -> dict:
    """观测面自述。`llm_used` 恒为 False —— LLM 不在判定链路上(模块 docstring ①)。"""
    cfg, cfg_degraded, cfg_locked, lock_reason = policy.build_config()
    backend, emb_bad = _embed_state()
    return {"llm_used": False, "rules": len(RULES),
            "window_minutes": window_minutes(), "streak_hours": streak_hours(),
            "min_streak": min_streak(), "baseline_days": baseline_days(),
            "false_alert_days": false_alert_days(), "top_k": top_k(),
            "l1_confidence_min": _num(cfg.get("l1_confidence_min"), DEFAULT_L1_CONF_MIN),
            "l2_confidence_min": _num(cfg.get("l2_confidence_min"), DEFAULT_L2_CONF_MIN),
            "config_locked": bool(cfg_locked), "lock_reason": str(lock_reason or ""),
            "config_degraded": [str(x) for x in (cfg_degraded or [])],
            "knowledge_backend": backend, "knowledge_embed_degraded": emb_bad,
            "actions": sorted({str(r["action_key"]) for r in RULES} | {NO_ACTION})}
