"""模型进化 Agent(设计文档 §2.2 Model Evolution Agent)

职责(§2.2 原文四步工作流):
    ① 采样      从线上日志中提取高频、高价值的查询-文档对(CPU, 0 成本)
    ② 教师标注  调用包月套餐中的大模型对样本做高质量相关性打分或生成
                伪标签(阿里 API, 0 边际成本)
    ③ 学生训练  积累足够样本后触发 GPU 开机, 对本地 embedding 模型做
                LoRA 微调(GPU, 按需)
    ④ A/B 测试  新模型上线前自动切分流量对比效果, 达标后才全量替换
                (CPU + 双版本索引)
价值(§2.2 原文):让本地模型逐渐逼近甚至超越通用大模型在电商/短剧领域的
表现, 同时保持极低推理成本;闭环周期目标为「周级」(对比传统月度/季度的
人工迭代提速约 10x)。触发节奏由调度器负责, 本模块不含任何定时器, 只
提供可被独立调用的 run_cycle()。

四条护栏(违反任一条都不得上线新模型):
    §5 风险 4   训练集必须含足量通用数据作正则化(默认 5%), 且 A/B 指标
                除召回率外必须包含多样性指标 —— 只看召回率会让过拟合的
                模型把结果挤到少数热门簇上。两者必须「同时达标」。
    §5.1 规则 1 教师标注的采样阶段一律排除 is_synthetic 真值的记录。
    §5.1 规则 3 A/B 的验证集必须全部来自真实用户查询, 不得含合成数据。
    §3.4        新 model_version 的向量必须落到独立表(维度一致性铁律),
                故本 Agent 只回传版本号, 分表与检索路由由存储层负责。
    §5 风险 2   promote 只是「切默认版本」, 旧版本表保留不删, 支持一键
                回滚;reject 时丢弃候选并保留旧版本。

★ 副作用边界(全包纪律, 见 agents/__init__.py):
    本 Agent 只做「采样 + 编排 + 评估 + 埋点」, 绝不自己开机(不 import
    算力池、不调 acquire)、绝不自己调 LLM 打标、绝不自己写库切版本。
    五类落地动作一律经构造时注入的回调执行(teacher / general / train /
    promote / reject);未注入时只埋 result=noop 并打告警日志。回调抛异常
    一律自吞并埋 result=error —— 单步失败不中断整轮(Agent 挂掉只能靠
    vectordb_agent_runs_total 暴露, 见 core.metrics 对它的注释)。

★ 确定性纪律(全模块不引入任何随机源):
    采样排序按 (-freq, query), 抽样按等距切片, A/B 分桶按 zlib.crc32
    取模 —— 同一输入必得同一输出, 测试才可断言。
    ★ 刻意不用内置 hash(): PYTHONHASHSEED 让 str 哈希每进程随机, 同一
      query 会在重启后换桶, A/B 分流随之失去可比性(用户会在两个模型间
      反复横跳), 指标也就无法归因到模型差异。

★ 性能纪律(纯 Python, 无 numpy/scikit-learn):
    所有循环都有 env 硬上限兜底(样本数 / 批大小 / top_k / 验证条数),
    误配不至于把「周级」任务变成小时级卡顿。
    ★ 调度侧必须用 asyncio.to_thread 包住 run_cycle —— 本模块全是同步
      纯 CPU 计算 + 阻塞回调, 直接在事件循环里调会卡住整个后端进程。

fail-open:任何一侧数据缺失都退化为「不可判定」而非「通过」——
    哨兵 UNKNOWN(-1.0) 照写 Gauge(不写会让面板停在上一轮的旧值, 那比
    明确标记不可判定更危险), 且闸门口径下一律判为不通过;
    Grafana 面板须过滤 < 0 的点。
"""

from __future__ import annotations

import logging
import math
import os
import time
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from core.metrics import (vectordb_ab_diversity, vectordb_ab_recall,
                          vectordb_ab_traffic_total,
                          vectordb_agent_action_total,
                          vectordb_agent_runs_total, vectordb_evo_stage_total)

logger = logging.getLogger("vectordb")

# === 阈值 env 锚点(§2.2 四步 + §4 阶段三验收标准) ===
SAMPLE_ROWS_ENV = "VECTORDB_EVO_SAMPLE_ROWS"
SAMPLE_MIN_FREQ_ENV = "VECTORDB_EVO_SAMPLE_MIN_FREQ"
LABEL_BATCH_ENV = "VECTORDB_EVO_LABEL_BATCH"
LABEL_POSITIVE_ENV = "VECTORDB_EVO_LABEL_POSITIVE"
TRAIN_MIN_SAMPLES_ENV = "VECTORDB_EVO_TRAIN_MIN_SAMPLES"
GENERAL_RATIO_ENV = "VECTORDB_EVO_GENERAL_RATIO"
BASELINE_VERSION_ENV = "VECTORDB_EVO_BASELINE_VERSION"
AB_TRAFFIC_RATIO_ENV = "VECTORDB_AB_TRAFFIC_RATIO"
AB_MIN_SAMPLES_ENV = "VECTORDB_AB_MIN_SAMPLES"
AB_TOP_K_ENV = "VECTORDB_AB_TOP_K"
AB_RECALL_MIN_ENV = "VECTORDB_AB_RECALL_MIN"
AB_RECALL_GAIN_ENV = "VECTORDB_AB_RECALL_GAIN"
AB_DIVERSITY_MIN_ENV = "VECTORDB_AB_DIVERSITY_MIN"
AB_DIVERSITY_GAIN_ENV = "VECTORDB_AB_DIVERSITY_GAIN"

# === 默认值 ===
DEFAULT_SAMPLE_ROWS = 500        # 一轮最多送标 500 条(教师 API 有 QPS 上限)
DEFAULT_SAMPLE_MIN_FREQ = 2      # §2.2「高频」: 至少被访问 2 次才值得学
DEFAULT_LABEL_BATCH = 32         # 教师标注批大小
DEFAULT_LABEL_POSITIVE = 0.7     # 打分 >= 0.7 记正样本
DEFAULT_TRAIN_MIN_SAMPLES = 2000  # 正样本少于此数不触发微调(继续积累)
DEFAULT_GENERAL_RATIO = 0.05     # §5 风险 4: 通用数据占比下限 5%
DEFAULT_AB_TRAFFIC_RATIO = 0.10  # §4 验收标准 2: 10% 流量走候选模型
DEFAULT_AB_MIN_SAMPLES = 100     # 评估查询少于此数 -> 双指标不可判定
DEFAULT_AB_TOP_K = 10            # 多样性窗口(对齐 store.DEFAULT_TOP_K)
DEFAULT_AB_RECALL_MIN = 0.85     # 候选召回率绝对下限
DEFAULT_AB_RECALL_GAIN = 0.0     # 候选相对基线的召回率增益下限(0=持平即可)
DEFAULT_AB_DIVERSITY_MIN = 0.60  # §5 风险 4: 多样性绝对下限(硬指标)
DEFAULT_AB_DIVERSITY_GAIN = 0.0

# === 硬上限(env 只能调小; 防误配把周级任务变成小时级卡顿) ===
HARD_SAMPLE_CAP = 10_000
HARD_MIN_FREQ_CAP = 1_000
HARD_LABEL_BATCH_CAP = 256
HARD_TRAIN_MIN_CAP = 1_000_000
HARD_GENERAL_RATIO_CAP = 0.5     # 通用数据超一半 -> 领域信号被稀释, 微调无意义
HARD_TRAFFIC_CAP = 0.5           # 候选流量超一半就不叫 A/B 了, 叫切换
HARD_AB_MIN_CAP = 100_000
HARD_TOP_K_CAP = 100

# === 哨兵 ===
UNKNOWN = -1.0        # "本轮不可判定";Gauge 面板须过滤 < 0
BUCKETS = 10_000      # crc32 分桶基数(粒度 0.01%, 足够表达常用分流比)
MAX_DETAIL_IDS = 50   # 日志/报告携带的 id 上限(防日志膨胀)

# === 流水线阶段(§2.2 四步, 对齐 vectordb_evo_stage_total 的 stage 词表) ===
STAGE_SAMPLE = "sample"
STAGE_LABEL = "teacher_label"
STAGE_TRAIN = "student_train"
STAGE_AB = "ab_test"
STAGES = (STAGE_SAMPLE, STAGE_LABEL, STAGE_TRAIN, STAGE_AB)

# === 处置动作(对齐 vectordb_agent_action_total 的 action 词表) ===
# ★ 只记终态决策: 四步的执行明细已由 vectordb_evo_stage_total 承载,
#   同一事件双记会让"动作数"与"阶段数"永远对不上账。
ACT_PROMOTE = "promote"     # 双指标达标, 全量替换到新 model_version
ACT_REJECT = "reject"       # 未达标, 丢弃候选并保留旧版本
ACT_SKIPPED = "skipped"     # 前置条件不满足或护栏拦截

RESULT_OK = "ok"            # 回调已执行且未抛
RESULT_NOOP = "noop"        # 未注入回调(Agent 只告警不落地)
RESULT_BLOCKED = "blocked"  # 护栏拦截(通用数据配比不足 / 双指标未达标 /
                            # 验证集混入合成数据)
RESULT_ERROR = "error"      # 回调抛异常(已自吞)
RESULT_EMPTY = "empty"      # 本轮无可处置对象

# === A/B 变体标签(对齐 vectordb_ab_* 的 variant 词表) ===
VARIANT_BASELINE = "baseline"    # 线上现役 model_version
VARIANT_CANDIDATE = "candidate"  # 本轮新微调出的候选版本

# === 教师标注标签 ===
LABEL_POSITIVE = "positive"
LABEL_NEGATIVE = "negative"

# === 拒绝原因词表(进 ABReport.reasons 与 reject 回调, 运维据此定位) ===
REASON_NO_METRICS = "no_variant_metrics"
REASON_UNDETERMINED = "undetermined"        # 实际带 baseline_/candidate_ 前缀
REASON_RECALL_MIN = "recall_below_min"
REASON_RECALL_GAIN = "recall_no_gain"
REASON_DIVERSITY_MIN = "diversity_below_min"
REASON_DIVERSITY_GAIN = "diversity_no_gain"
REASON_INSUFFICIENT = "insufficient_samples"
REASON_SYNTHETIC = "synthetic_in_validation"
REASON_NO_CANDIDATE = "no_candidate_version"

AGENT_NAME = "evolution"    # core.metrics 中 agent 标签的第三个取值

SamplesFn = Callable[[], "list[dict]"]
TeacherFn = Callable[[Sequence[str]], "list[float] | None"]
GeneralFn = Callable[[int], "list[dict] | None"]
TrainFn = Callable[[int, int], "str | None"]
RetrieveFn = Callable[[str, str], "list[dict]"]
PromoteFn = Callable[[str], None]
RejectFn = Callable[[str, Sequence[str]], None]
VersionFn = Callable[[], str]


# ---------------------------------------------------------------- 配置


@dataclass(frozen=True)
class EvolutionConfig:
    """一轮进化流水线的全部阈值与算力闸门(每轮从 env 重读, 便于热调与测试)"""

    sample_rows: int = DEFAULT_SAMPLE_ROWS
    sample_min_freq: int = DEFAULT_SAMPLE_MIN_FREQ
    label_batch: int = DEFAULT_LABEL_BATCH
    label_positive: float = DEFAULT_LABEL_POSITIVE
    train_min_samples: int = DEFAULT_TRAIN_MIN_SAMPLES
    general_ratio: float = DEFAULT_GENERAL_RATIO
    baseline_version: str = ""
    traffic_ratio: float = DEFAULT_AB_TRAFFIC_RATIO
    ab_min_samples: int = DEFAULT_AB_MIN_SAMPLES
    ab_top_k: int = DEFAULT_AB_TOP_K
    recall_min: float = DEFAULT_AB_RECALL_MIN
    recall_gain: float = DEFAULT_AB_RECALL_GAIN
    diversity_min: float = DEFAULT_AB_DIVERSITY_MIN
    diversity_gain: float = DEFAULT_AB_DIVERSITY_GAIN


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, "").strip() or default)
    except ValueError:
        logger.warning("vectordb_evo_bad_env %s=%r 非法, 回退 %s",
                       key, os.environ.get(key), default)
        return default


def _env_int(key: str, default: int) -> int:
    try:
        return int(float(os.environ.get(key, "").strip() or default))
    except ValueError:
        logger.warning("vectordb_evo_bad_env %s=%r 非法, 回退 %s",
                       key, os.environ.get(key), default)
        return default


def _ratio(value: float) -> float:
    """比例类阈值收敛到 [0, 1](误配 500% 不应让闸门永久沉默或永久拦截)"""
    return max(0.0, min(1.0, value))


def config_from_env() -> EvolutionConfig:
    """按 env 组装本轮配置(所有取值都带硬边界, env 属系统边界输入)"""
    return EvolutionConfig(
        sample_rows=max(1, min(_env_int(SAMPLE_ROWS_ENV, DEFAULT_SAMPLE_ROWS),
                               HARD_SAMPLE_CAP)),
        sample_min_freq=max(1, min(_env_int(SAMPLE_MIN_FREQ_ENV,
                                            DEFAULT_SAMPLE_MIN_FREQ),
                                   HARD_MIN_FREQ_CAP)),
        label_batch=max(1, min(_env_int(LABEL_BATCH_ENV, DEFAULT_LABEL_BATCH),
                               HARD_LABEL_BATCH_CAP)),
        label_positive=_ratio(_env_float(LABEL_POSITIVE_ENV,
                                         DEFAULT_LABEL_POSITIVE)),
        train_min_samples=max(1, min(_env_int(TRAIN_MIN_SAMPLES_ENV,
                                              DEFAULT_TRAIN_MIN_SAMPLES),
                                     HARD_TRAIN_MIN_CAP)),
        general_ratio=min(_ratio(_env_float(GENERAL_RATIO_ENV,
                                            DEFAULT_GENERAL_RATIO)),
                          HARD_GENERAL_RATIO_CAP),
        baseline_version=os.environ.get(BASELINE_VERSION_ENV, "").strip(),
        traffic_ratio=min(_ratio(_env_float(AB_TRAFFIC_RATIO_ENV,
                                            DEFAULT_AB_TRAFFIC_RATIO)),
                          HARD_TRAFFIC_CAP),
        ab_min_samples=max(1, min(_env_int(AB_MIN_SAMPLES_ENV,
                                           DEFAULT_AB_MIN_SAMPLES),
                                  HARD_AB_MIN_CAP)),
        ab_top_k=max(1, min(_env_int(AB_TOP_K_ENV, DEFAULT_AB_TOP_K),
                            HARD_TOP_K_CAP)),
        recall_min=_ratio(_env_float(AB_RECALL_MIN_ENV, DEFAULT_AB_RECALL_MIN)),
        recall_gain=_ratio(_env_float(AB_RECALL_GAIN_ENV,
                                      DEFAULT_AB_RECALL_GAIN)),
        diversity_min=_ratio(_env_float(AB_DIVERSITY_MIN_ENV,
                                        DEFAULT_AB_DIVERSITY_MIN)),
        diversity_gain=_ratio(_env_float(AB_DIVERSITY_GAIN_ENV,
                                         DEFAULT_AB_DIVERSITY_GAIN)),
    )


# ---------------------------------------------------------------- 纯函数


def _clean_query(value: object) -> str:
    """查询文本归一(非字符串/空白 -> "" 表示该行不可用)"""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return value.strip()


def _doc_ids(value: object) -> tuple[str, ...]:
    """相关文档 id 去重保序;标量按单元素处理, 非序列 -> ()"""
    if value is None or value == "":
        return ()
    if isinstance(value, (str, bytes)):
        return (str(value),) if value else ()
    if not isinstance(value, Sequence):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if item is None or item == "":
            continue
        key = str(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return tuple(out)


def _as_freq(value: object) -> int:
    """频次归一为 >= 0 的 int(不可解析 -> 0, 该行随即被高频过滤淘汰)"""
    try:
        return max(0, int(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _score(value: object) -> float:
    """教师打分归一到 [0, 1];不可解析 / NaN / Inf -> UNKNOWN(-1.0)

    ★ 不可解析的打分绝不能当成"低分负样本"喂进训练集 —— 那是把教师的
      传输故障当成领域知识, 会直接把学生模型教坏。
    """
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return UNKNOWN
    if math.isnan(num) or math.isinf(num):
        return UNKNOWN
    return max(0.0, min(1.0, num))


def select_samples(rows: Sequence[dict],
                   cfg: EvolutionConfig) -> tuple[list[dict], int]:
    """§2.2 步骤①: 从线上日志挑出高频高价值的查询-文档对

    返回 (归一化样本列表, 因 §5.1 规则 1 被排除的合成记录数)。
    归一化行形如 {"query": str, "doc_ids": tuple[str, ...], "freq": int}。

    ★ §5.1 规则 1:is_synthetic 真值一律排除并计数 —— 合成数据进教师标注
      会形成「模型给自己出的题打分, 再拿这个分训练自己」的自我强化回路。
    去重按 query(保留 freq 最大者, 并列取先出现者);过滤 freq 低于阈值;
    最后按 (-freq, query) 排序取前 N —— 全程无随机源, 同输入必同输出。
    """
    excluded = 0
    best: dict[str, dict] = {}
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        if raw.get("is_synthetic"):
            excluded += 1
            continue
        query = _clean_query(raw.get("query") or raw.get("text"))
        if not query:
            continue
        freq = _as_freq(raw.get("freq"))
        if not freq:
            freq = _as_freq(raw.get("access_count"))
        if freq < cfg.sample_min_freq:
            continue
        prev = best.get(query)
        if prev is None or freq > prev["freq"]:
            best[query] = {"query": query,
                           "doc_ids": _doc_ids(raw.get("doc_ids")),
                           "freq": freq}
    ordered = sorted(best.values(), key=lambda r: (-r["freq"], r["query"]))
    return ordered[:max(0, cfg.sample_rows)], excluded


def split_traffic(query: str, ratio: float) -> bool:
    """A/B 分桶:True = 该查询走候选模型(§4 阶段三验收标准 2)

    crc32 取模, 跨进程/跨重启完全稳定。
    ★ 不用内置 hash():PYTHONHASHSEED 让 str 哈希每进程随机, 同一 query
      重启后就换桶, 分流失去可比性(用户会在两个模型间反复横跳)。
    """
    if ratio <= 0.0:
        return False
    if ratio >= 1.0:
        return True
    bucket = zlib.crc32(query.encode("utf-8")) % BUCKETS
    return bucket < int(round(ratio * BUCKETS))


def result_recall(hits: Sequence[dict], relevant: Sequence[str]) -> float:
    """单条查询的召回率 = |命中 ∩ 相关| / |相关|

    相关集为空 -> UNKNOWN(该查询无法判定召回, 不能记 0 也不能记 1)。
    """
    want = {str(x) for x in (relevant or ()) if x not in (None, "")}
    if not want:
        return UNKNOWN
    got = {str(r.get("id", "")) for r in (hits or ())
           if isinstance(r, dict) and r.get("id") not in (None, "")}
    return len(got & want) / len(want)


def _diversity_key(rec: dict) -> str:
    """一条命中的语义键:cluster_id 优先, 回落 category;都缺 -> ""

    ★ 刻意不回落到 id —— 那样每条命中都算独立键, 多样性恒为 1.0,
      §5 风险 4 的闸门会被元数据缺失静默绕过(而元数据缺失恰恰是
      最该拦下的情况)。
    """
    for field in ("cluster_id", "category"):
        value = rec.get(field)
        if value not in (None, ""):
            return str(value)
    return ""


def result_diversity(hits: Sequence[dict], top_k: int) -> float:
    """列表内多样性 = 去重语义键数 / 窗口条数(§5 风险 4 的硬指标)

    只看召回率会让过拟合模型把结果全挤到少数热门簇上, 故多样性与召回率
    必须同时达标。窗口内无任何语义键 -> UNKNOWN:fail-open 的方向是
    「不可判定」而不是「通过」(与 quality_agent 的 cluster_source=none
    同源)。
    """
    window = list(hits or ())[:max(1, top_k)]
    if not window:
        return UNKNOWN
    keyed = [_diversity_key(r) for r in window if isinstance(r, dict)]
    keyed = [k for k in keyed if k]
    if not keyed:
        return UNKNOWN
    return len(set(keyed)) / len(window)


def _mean(values: Sequence[float]) -> float:
    """忽略哨兵取均值;全为哨兵 -> UNKNOWN(不可判定, 不是 0)"""
    known = [v for v in values if v >= 0.0]
    if not known:
        return UNKNOWN
    return sum(known) / len(known)


def general_required(domain: int, ratio: float) -> int:
    """§5 风险 4:领域样本为 domain 时, 通用数据的最少条数

    解 G / (D + G) >= r 得 G >= D * r / (1 - r)。
    r >= 1 时无解(全是通用数据就没有领域信号, 微调无意义)—— 退化返回
    domain, 让调用方要么补足要么被护栏拦下, 而不是静默放行。
    """
    if domain <= 0 or ratio <= 0.0:
        return 0
    if ratio >= 1.0:
        return domain
    # [进化 2026-10-27] 浮点噪声护栏: 7*0.3/0.7 在 IEEE754 下算出
    # 3.0000000000000004, 19*0.05/0.95 算出 1.0000000000000002。裸 ceil
    # 会因此多要一条通用语料 —— 而 _train_stage 的纪律是"通用语料不够
    # 就 block", 多要的那一条足以把本可开训的一整轮误拦下来。先扣掉一个
    # 远小于业务粒度的容差再向上取整, 结果对真实非整数不受影响
    # (D*r/(1-r) 离整数最近也有 1/19 量级)。
    return math.ceil(domain * ratio / (1.0 - ratio) - 1e-9)


def gate_ab(cfg: EvolutionConfig, baseline: VariantMetrics | None,
            candidate: VariantMetrics | None) -> tuple[bool, tuple[str, ...]]:
    """双指标闸门(§4 阶段三验收标准 3 + §5 风险 4)

    四条硬条件全满足才 passed:
        ① 候选召回率 >= 绝对下限            ② 候选召回率 >= 基线 + 增益
        ③ 候选多样性 >= 绝对下限            ④ 候选多样性 >= 基线 + 增益
    ★ 不短路:任一不满足都进 reasons —— 运维需要一次看全"到底差在哪几项",
      而不是修一项再跑一整轮(闭环周期是周级, 试错很贵)。
    任一侧指标为哨兵(不可判定)时直接判不通过, 并给出带 variant 前缀的
    原因, 便于区分是基线查不出来还是候选查不出来。
    浮点相等安全:gain 默认 0.0 时 `x < x + 0.0` 为 False, 持平即通过。
    """
    if baseline is None or candidate is None:
        return False, (REASON_NO_METRICS,)
    reasons: list[str] = []
    for vm, name in ((baseline, VARIANT_BASELINE), (candidate, VARIANT_CANDIDATE)):
        if vm.recall < 0.0 or vm.diversity < 0.0:
            reasons.append(f"{name}_{REASON_UNDETERMINED}")
    if reasons:
        return False, tuple(reasons)
    if candidate.recall < cfg.recall_min:
        reasons.append(REASON_RECALL_MIN)
    if candidate.recall < baseline.recall + cfg.recall_gain:
        reasons.append(REASON_RECALL_GAIN)
    if candidate.diversity < cfg.diversity_min:
        reasons.append(REASON_DIVERSITY_MIN)
    if candidate.diversity < baseline.diversity + cfg.diversity_gain:
        reasons.append(REASON_DIVERSITY_GAIN)
    return (not reasons), tuple(reasons)


def _bump_stage(stage: str, result: str) -> str:
    """记一次流水线阶段执行, 返回 result(便于内联到 return 元组)"""
    vectordb_evo_stage_total.inc({"stage": stage, "result": result})
    return result


def _bump_action(action: str, result: str) -> tuple[str, str]:
    vectordb_agent_action_total.inc({"action": action, "result": result})
    return (action, result)


# ---------------------------------------------------------------- 结论


@dataclass(frozen=True)
class LabeledSample:
    """一条教师标注后的训练样本(§2.2 步骤②的产物)"""

    query: str
    doc_ids: tuple[str, ...]
    score: float          # 教师打分 [0, 1]
    label: str            # positive / negative
    freq: int = 1


@dataclass(frozen=True)
class VariantMetrics:
    """单个模型变体在真实验证集上的双指标(§4 阶段三验收标准 3)"""

    model_version: str
    evaluated: int = 0
    recall: float = UNKNOWN       # 评估条数不足 -> 哨兵(不可判定)
    diversity: float = UNKNOWN
    synthetic_queries: int = 0    # §5.1 规则 3: > 0 即验证集被污染


@dataclass(frozen=True)
class ABReport:
    """一次 A/B 配对评估的完整结论(纯数据, 可直接给 API / 测试断言)"""

    traffic_ratio: float = 0.0
    bucket_total: int = 0         # 通过 §5.1 规则 3 过滤后的真实验证条数
    bucket_candidate: int = 0     # 分到候选桶的条数(= 参与评估的条数)
    bucket_baseline: int = 0      # 仍由旧模型服务的条数
    evaluated: int = 0
    synthetic_excluded: int = 0
    baseline: VariantMetrics | None = None
    candidate: VariantMetrics | None = None
    passed: bool = False
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvolutionReport:
    """一轮进化闭环的完整结论(纯数据, 可直接给 API / 测试断言)"""

    total: int = 0                  # 日志源总条数
    sampled: int = 0                # 通过高频过滤 + 去合成后的采样条数
    synthetic_excluded: int = 0     # §5.1 规则 1 的排除计数
    labeled: int = 0
    positives: int = 0
    label_errors: int = 0
    general_required: int = 0       # §5 风险 4 应补的通用数据条数
    general_padded: int = 0         # 实到条数
    train_result: str = ""          # 步骤③的 stage result(apply 据此定 action)
    train_samples: int = 0
    candidate_version: str = ""
    baseline_version: str = ""
    ab: ABReport | None = None
    promoted_version: str = ""
    reasons: tuple[str, ...] = ()
    config: EvolutionConfig | None = None
    error: str = ""
    elapsed_seconds: float = 0.0


# ---------------------------------------------------------------- Agent


class ModelEvolutionAgent:
    """模型进化 Agent(§2.2)

    用法(纯流水线编排, 不落地任何副作用):
        agent = ModelEvolutionAgent()
        report = agent.run_cycle()

    用法(接上真实闭环 —— 由调度器/运维层注入, Agent 自己不接线):
        agent = ModelEvolutionAgent(
            samples=lambda: fetch_query_logs(since=last_run),
            teacher=lambda qs: qwen_max_relevance(qs),
            general=lambda n: load_general_corpus(n),
            train=lambda d, g: submit_lora_job(d, g),
            retrieve=lambda q, mv: search(q, model_version=mv),
            promote=lambda mv: switch_default_model_version(mv),
            reject=lambda mv, why: discard_candidate(mv, why))

    Args:
        samples:  §2.2 步骤① 线上日志回调 -> 查询-文档对字典列表, 每条形如
                  {"query": str, "doc_ids": [str], "freq": int,
                   "is_synthetic": bool}。默认懒取 get_store().all_rows()
                  并把每行映射为 text→query / id→doc_ids / access_count→freq
                  —— 这让闭环在尚无查询日志基建时也能自洽跑通;生产侧应
                  注入真实查询日志, 才有真正的「查询→点击文档」信号。
        teacher:  步骤② 教师标注回调 (一批 query) -> 相关性打分列表 [0, 1]。
                  返回 None 或长度与批不符时整批丢弃(错位打分会把不相关
                  的查询-文档对喂进训练集, 比不标更糟)。
        general:  步骤③ 通用正则化语料回调 (需要条数) -> 语料列表(§5 风险 4)
        train:    步骤③ 微调请求回调 (领域条数, 通用条数) -> 新 model_version。
                  ★ 开机与否由回调内部决定, 本 Agent 绝不碰算力池。
        retrieve: 步骤④ 检索回调 (query, model_version) -> 命中记录(相关度
                  降序), 每条至少含 id, 建议含 cluster_id / category 以供
                  多样性计算。
        promote:  双指标达标后的全量替换回调 (新 model_version)。只切默认
                  版本, 旧版本表保留以支持一键回滚(§5 风险 2)。
        reject:   未达标时的丢弃回调 (候选 model_version, 原因列表)
        baseline: 当前线上 model_version 回调(A/B 的旧版本侧)
        config:   固定配置(不传则每轮 config_from_env() 重读)
    """

    agent = AGENT_NAME

    def __init__(self, *, samples: SamplesFn | None = None,
                 teacher: TeacherFn | None = None,
                 general: GeneralFn | None = None,
                 train: TrainFn | None = None,
                 retrieve: RetrieveFn | None = None,
                 promote: PromoteFn | None = None,
                 reject: RejectFn | None = None,
                 baseline: VersionFn | None = None,
                 config: EvolutionConfig | None = None) -> None:
        self._samples = samples
        self._teacher = teacher
        self._general = general
        self._train = train
        self._retrieve = retrieve
        self._promote = promote
        self._reject = reject
        self._baseline = baseline
        self._config = config

    def resolve_config(self) -> EvolutionConfig:
        return self._config or config_from_env()

    def fetch_samples(self) -> list[dict]:
        """取本轮的日志源(默认走全局 store 单例, 懒 import 避免导入环)"""
        if self._samples is not None:
            return list(self._samples() or [])
        from core.vectordb.store import get_store

        out: list[dict] = []
        for row in get_store().all_rows():
            rid = row.get("id")
            out.append({
                "query": str(row.get("text") or ""),
                "doc_ids": (str(rid),) if rid else (),
                "freq": row.get("access_count", 0),
                "is_synthetic": bool(row.get("is_synthetic")),
            })
        return out

    def fetch_baseline(self, cfg: EvolutionConfig | None = None) -> str:
        """解析 A/B 的基线版本号

        优先级:注入回调 > env(VECTORDB_EVO_BASELINE_VERSION) > store 的
        当前 model_version > ""。空串表示无从对比, 闸门会判不可判定。
        """
        if self._baseline is not None:
            try:
                return str(self._baseline() or "").strip()
            except Exception as exc:
                logger.warning("vectordb_evo_baseline_error %s: %s",
                               type(exc).__name__, exc)
        cfg = cfg or self.resolve_config()
        if cfg.baseline_version:
            return cfg.baseline_version
        try:
            from core.vectordb.store import get_store

            return str(getattr(get_store(), "model_version", "") or "").strip()
        except Exception as exc:
            logger.warning("vectordb_evo_baseline_store_error %s: %s",
                           type(exc).__name__, exc)
            return ""

    # ---- §2.2 四步 ----

    def _sample_stage(self, source: Sequence[dict],
                      cfg: EvolutionConfig) -> tuple[list[dict], int, str]:
        """步骤①: 从线上日志提取高频高价值查询-文档对(CPU, 0 成本)"""
        rows = [r for r in (source or ()) if isinstance(r, dict)]
        if not rows:
            logger.info("vectordb_evo_sample_empty source=0 (无线上日志可采)")
            return [], 0, _bump_stage(STAGE_SAMPLE, RESULT_EMPTY)
        picked, excluded = select_samples(rows, cfg)
        if not picked:
            logger.info("vectordb_evo_sample_empty source=%s min_freq=%s "
                        "synthetic_excluded=%s (无高频真实查询, 本轮不学)",
                        len(rows), cfg.sample_min_freq, excluded)
            return [], excluded, _bump_stage(STAGE_SAMPLE, RESULT_EMPTY)
        logger.info("vectordb_evo_sample_done picked=%s source=%s "
                    "synthetic_excluded=%s min_freq=%s (§5.1 规则1: 合成"
                    "数据不进教师标注)", len(picked), len(rows), excluded,
                    cfg.sample_min_freq)
        return picked, excluded, _bump_stage(STAGE_SAMPLE, RESULT_OK)

    def _label_stage(self, samples: Sequence[dict],
                     cfg: EvolutionConfig) -> tuple[list[LabeledSample], int, str]:
        """步骤②: 调包月套餐大模型做相关性打分(阿里 API, 0 边际成本)"""
        if not samples:
            return [], 0, _bump_stage(STAGE_LABEL, RESULT_EMPTY)
        if self._teacher is None:
            logger.info("vectordb_evo_label_noop samples=%s (未注入教师回调, "
                        "只告警不落地)", len(samples))
            return [], 0, _bump_stage(STAGE_LABEL, RESULT_NOOP)
        labeled: list[LabeledSample] = []
        errors = 0
        for start in range(0, len(samples), cfg.label_batch):
            batch = list(samples[start:start + cfg.label_batch])
            index = start // cfg.label_batch
            try:
                scores = self._teacher([s["query"] for s in batch])
            except Exception as exc:      # 单批失败不中断整轮
                errors += 1
                logger.warning("vectordb_evo_label_batch_error batch=%s %s: %s",
                               index, type(exc).__name__, exc)
                continue
            if scores is None or len(scores) != len(batch):
                errors += 1
                logger.warning("vectordb_evo_label_batch_mismatch batch=%s "
                               "want=%s got=%s (整批丢弃: 错位打分会把不相关"
                               "的查询-文档对喂进训练集)", index, len(batch),
                               "None" if scores is None else len(scores))
                continue
            for item, raw in zip(batch, scores, strict=True):
                value = _score(raw)
                if value < 0.0:           # 不可解析 != 低分, 不能当负样本
                    errors += 1
                    continue
                labeled.append(LabeledSample(
                    query=item["query"], doc_ids=item["doc_ids"], score=value,
                    label=(LABEL_POSITIVE if value >= cfg.label_positive
                           else LABEL_NEGATIVE),
                    freq=item["freq"]))
        if not labeled:
            logger.warning("vectordb_evo_label_failed samples=%s errors=%s "
                           "(无一条可用标注, 本轮不训练)", len(samples), errors)
            return [], errors, _bump_stage(STAGE_LABEL, RESULT_ERROR)
        positives = sum(1 for s in labeled if s.label == LABEL_POSITIVE)
        logger.info("vectordb_evo_label_done labeled=%s positives=%s "
                    "threshold=%.2f errors=%s", len(labeled), positives,
                    cfg.label_positive, errors)
        return labeled, errors, _bump_stage(STAGE_LABEL, RESULT_OK)

    def _train_stage(self, positives: Sequence[LabeledSample],
                     cfg: EvolutionConfig) -> tuple[str, str, int, int]:
        """步骤③: 样本足够时请求 LoRA 微调(GPU, 按需)

        返回 (候选 model_version, stage result, 领域条数, 实到通用条数)。
        ★ 本模块绝不自己开机 —— 只把「要微调」这件事交给注入的 train 回调,
          回调内部才决定何时申请 GPU(见 agents/__init__.py 全包纪律)。
        """
        domain = len(positives)
        if domain < cfg.train_min_samples:
            logger.info("vectordb_evo_train_deferred positives=%s min=%s "
                        "(样本不足, 继续积累到下一轮)", domain,
                        cfg.train_min_samples)
            return "", _bump_stage(STAGE_TRAIN, RESULT_EMPTY), domain, 0
        if self._train is None:
            logger.info("vectordb_evo_train_noop positives=%s (未注入微调回调, "
                        "只告警不落地)", domain)
            return "", _bump_stage(STAGE_TRAIN, RESULT_NOOP), domain, 0
        required = general_required(domain, cfg.general_ratio)
        padded = 0
        if required:
            corpus: object = None
            if self._general is not None:
                try:
                    corpus = self._general(required)
                except Exception as exc:
                    logger.warning("vectordb_evo_general_error %s: %s",
                                   type(exc).__name__, exc)
            padded = len(corpus) if isinstance(corpus, Sequence) else 0
            if padded < required:
                logger.warning("vectordb_evo_train_blocked required=%s padded=%s "
                               "ratio=%.3f (§5 风险4: 通用数据不足正则化配额, "
                               "拒绝微调以防过拟合)", required, padded,
                               cfg.general_ratio)
                return ("", _bump_stage(STAGE_TRAIN, RESULT_BLOCKED),
                        domain, padded)
        else:
            logger.warning("vectordb_evo_general_disabled ratio=%.3f (§5 风险4 "
                           "的通用数据正则化被显式关闭, 过拟合风险仅由 A/B "
                           "双指标兜底)", cfg.general_ratio)
        try:
            version = self._train(domain, padded)
        except Exception as exc:
            logger.warning("vectordb_evo_train_error domain=%s %s: %s",
                           domain, type(exc).__name__, exc)
            return "", _bump_stage(STAGE_TRAIN, RESULT_ERROR), domain, padded
        version = str(version or "").strip()
        if not version:
            logger.warning("vectordb_evo_train_no_version domain=%s padded=%s "
                           "(微调未回传 model_version, 无法按 §3.4 分表入库, "
                           "候选作废)", domain, padded)
            return "", _bump_stage(STAGE_TRAIN, RESULT_ERROR), domain, padded
        logger.info("vectordb_evo_train_done version=%s domain=%s general=%s "
                    "(§3.4: 新版本向量须落独立表, 检索只查同版本)",
                    version, domain, padded)
        return version, _bump_stage(STAGE_TRAIN, RESULT_OK), domain, padded

    def _variant_metrics(self, queries: Sequence[dict], version: str,
                         cfg: EvolutionConfig) -> VariantMetrics:
        """在真实验证集上量一个变体的召回率与多样性"""
        if self._retrieve is None or not version:
            if not version:
                logger.info("vectordb_evo_variant_no_version (基线版本未知, "
                            "该侧不可判定)")
            else:
                logger.info("vectordb_evo_retrieve_noop version=%s (未注入检索"
                            "回调, 只告警不落地)", version)
            return VariantMetrics(model_version=version or "")
        recalls: list[float] = []
        diversities: list[float] = []
        for item in queries:
            query = item.get("query", "")
            if not query:
                continue
            try:
                hits = list(self._retrieve(query, version) or [])
            except Exception as exc:   # 单条失败只跳过, 不废掉整轮评估
                logger.warning("vectordb_evo_retrieve_error version=%s %s: %s",
                               version, type(exc).__name__, exc)
                continue
            recalls.append(result_recall(hits, item.get("doc_ids", ())))
            diversities.append(result_diversity(hits, cfg.ab_top_k))
        return VariantMetrics(model_version=version, evaluated=len(recalls),
                              recall=_mean(recalls),
                              diversity=_mean(diversities))

    def evaluate_ab(self, validation: Sequence[dict] | None, *,
                    baseline_version: str, candidate_version: str,
                    config: EvolutionConfig | None = None) -> ABReport:
        """步骤④: 按流量比例分流并做配对评估, 双指标达标才允许全量替换

        分桶后候选桶里的查询会同时用两个版本各查一遍 —— 同一 query 集的
        配对比较在统计上才可比, 这也正是 §2.2「对比效果」的含义;基线桶那
        部分仍由旧模型正常服务, 只计数不评估(验收标准 2 的分流本身)。
        """
        cfg = config or self.resolve_config()
        rows = [r for r in (validation or ()) if isinstance(r, dict)]
        synthetic = sum(1 for r in rows if r.get("is_synthetic"))
        real: list[dict] = []
        for row in rows:
            if row.get("is_synthetic"):     # §5.1 规则 3
                continue
            query = _clean_query(row.get("query") or row.get("text"))
            if not query:
                continue
            real.append({"query": query, "doc_ids": _doc_ids(row.get("doc_ids"))})
        if synthetic:
            logger.warning("vectordb_evo_ab_synthetic_excluded dropped=%s "
                           "(§5.1 规则3: A/B 验证集必须全部来自真实用户查询)",
                           synthetic)

        base = VariantMetrics(model_version=baseline_version or "")
        cand = VariantMetrics(model_version=candidate_version or "",
                              synthetic_queries=synthetic)
        if not real:
            reason = REASON_SYNTHETIC if synthetic else REASON_INSUFFICIENT
            result = RESULT_BLOCKED if synthetic else RESULT_EMPTY
            logger.warning("vectordb_evo_ab_empty reason=%s source=%s "
                           "(无真实验证查询, 不做上线决策)", reason, len(rows))
            self._write_ab_gauges(base, cand)
            _bump_stage(STAGE_AB, result)
            return ABReport(traffic_ratio=cfg.traffic_ratio, bucket_total=0,
                            evaluated=0, synthetic_excluded=synthetic,
                            baseline=base, candidate=cand, passed=False,
                            reasons=(reason,))

        cand_q = [r for r in real if split_traffic(r["query"], cfg.traffic_ratio)]
        base_n = len(real) - len(cand_q)
        # Counter.inc 对 amount=0 是 no-op, 无需额外判空
        vectordb_ab_traffic_total.inc({"variant": VARIANT_CANDIDATE}, len(cand_q))
        vectordb_ab_traffic_total.inc({"variant": VARIANT_BASELINE}, base_n)
        evaluated = len(cand_q)

        reasons: list[str] = []
        if evaluated < cfg.ab_min_samples:
            reasons.append(REASON_INSUFFICIENT)
            logger.info("vectordb_evo_ab_insufficient evaluated=%s min=%s "
                        "(双指标保持不可判定, 不做上线决策)", evaluated,
                        cfg.ab_min_samples)
        else:
            base = self._variant_metrics(cand_q, baseline_version, cfg)
            cand = replace(self._variant_metrics(cand_q, candidate_version, cfg),
                           synthetic_queries=synthetic)
        # Gauge 一律照写(含哨兵 -1): 不写会让面板停在上一轮的旧值,
        # 那比"明确标记不可判定"更危险。
        self._write_ab_gauges(base, cand)

        passed, gate_reasons = gate_ab(cfg, base, cand)
        if reasons:                       # 样本不足时不允许任何通过结论
            passed = False
        all_reasons = tuple(reasons) + gate_reasons
        if passed:
            result = RESULT_OK
        elif reasons:
            result = RESULT_EMPTY
        else:
            result = RESULT_BLOCKED       # §5 风险 4 的闸门拦下
        _bump_stage(STAGE_AB, result)
        logger.info("vectordb_evo_ab_done version=%s vs %s evaluated=%s/%s "
                    "ratio=%.3f recall=%.4f/%.4f diversity=%.4f/%.4f passed=%s "
                    "reasons=%s", candidate_version or "-",
                    baseline_version or "-", evaluated, len(real),
                    cfg.traffic_ratio, cand.recall, base.recall,
                    cand.diversity, base.diversity, passed,
                    ",".join(all_reasons) or "-")
        return ABReport(traffic_ratio=cfg.traffic_ratio, bucket_total=len(real),
                        bucket_candidate=evaluated, bucket_baseline=base_n,
                        evaluated=evaluated, synthetic_excluded=synthetic,
                        baseline=base, candidate=cand, passed=passed,
                        reasons=all_reasons)

    @staticmethod
    def _write_ab_gauges(base: VariantMetrics, cand: VariantMetrics) -> None:
        vectordb_ab_recall.set(base.recall, {"variant": VARIANT_BASELINE})
        vectordb_ab_diversity.set(base.diversity, {"variant": VARIANT_BASELINE})
        vectordb_ab_recall.set(cand.recall, {"variant": VARIANT_CANDIDATE})
        vectordb_ab_diversity.set(cand.diversity, {"variant": VARIANT_CANDIDATE})

    # ---- 整轮 ----

    def evaluate(self, source: Sequence[dict] | None = None, *,
                 validation: Sequence[dict] | None = None,
                 config: EvolutionConfig | None = None) -> EvolutionReport:
        """跑完 §2.2 四步, 只产出结论, 不落地任何副作用"""
        cfg = config or self.resolve_config()
        rows = list(source) if source is not None else self.fetch_samples()
        baseline_version = self.fetch_baseline(cfg)
        samples, excluded, _ = self._sample_stage(rows, cfg)
        labeled, label_errors, _ = self._label_stage(samples, cfg)
        positives = [s for s in labeled if s.label == LABEL_POSITIVE]
        candidate, train_result, domain, padded = self._train_stage(positives, cfg)
        required = general_required(len(positives), cfg.general_ratio)

        reasons: list[str] = []
        ab: ABReport | None = None
        if candidate:
            # 验证集默认复用日志源(它同样是真实查询), 调度侧应显式传入
            # 一批与训练集不重叠的真实查询 —— 用训练集自评会高估召回率。
            ab = self.evaluate_ab(rows if validation is None else validation,
                                  baseline_version=baseline_version,
                                  candidate_version=candidate, config=cfg)
            reasons.extend(ab.reasons)
        else:
            reasons.append(REASON_NO_CANDIDATE)
        return EvolutionReport(
            total=len(rows), sampled=len(samples), synthetic_excluded=excluded,
            labeled=len(labeled), positives=len(positives),
            label_errors=label_errors, general_required=required,
            general_padded=padded, train_result=train_result,
            train_samples=domain, candidate_version=candidate,
            baseline_version=baseline_version, ab=ab,
            reasons=tuple(reasons), config=cfg)

    def apply(self, report: EvolutionReport) -> list[tuple[str, str]]:
        """把评估结论转成终态决策;返回本轮 (action, result) 列表

        ★ Agent 自己不动手:promote/reject 一律走注入回调, 未注入时只埋
          result=noop 并打告警 —— 切默认 model_version 会触发 §3.4 分表与
          全量检索路由变更, 是重副作用操作, 绝不能由 Agent 自行发起。
        """
        fired: list[tuple[str, str]] = []
        if report.error:
            fired.append(_bump_action(ACT_SKIPPED, RESULT_ERROR))
            return fired
        if not report.candidate_version:
            # 步骤③没产出候选: 护栏拦下记 blocked, 回调缺失记 noop,
            # 回调抛错记 error, 其余(样本不足/无日志)记 empty。
            result = report.train_result if report.train_result in (
                RESULT_BLOCKED, RESULT_NOOP, RESULT_ERROR) else RESULT_EMPTY
            fired.append(_bump_action(ACT_SKIPPED, result))
            logger.info("vectordb_evo_no_action reason=%s train_result=%s "
                        "positives=%s", REASON_NO_CANDIDATE,
                        report.train_result or "-", report.positives)
            return fired
        ab = report.ab
        if ab is None:
            fired.append(_bump_action(ACT_SKIPPED, RESULT_EMPTY))
            return fired
        if ab.passed:
            fired.append(self._fire(
                self._promote, ACT_PROMOTE, report.candidate_version,
                f"vectordb_evo_promote version={report.candidate_version} "
                f"recall={ab.candidate.recall if ab.candidate else UNKNOWN:.4f} "
                f"diversity={ab.candidate.diversity if ab.candidate else UNKNOWN:.4f} "
                f"(双指标达标, 全量替换;旧版本 {report.baseline_version or '-'} "
                f"保留以支持一键回滚, §5 风险2)",
                "vectordb_evo_promote_error"))
        else:
            fired.append(self._fire(
                self._reject, ACT_REJECT,
                (report.candidate_version, ab.reasons[:MAX_DETAIL_IDS]),
                f"vectordb_evo_reject version={report.candidate_version} "
                f"reasons={','.join(ab.reasons) or '-'} (未达标, 丢弃候选并"
                f"保留旧版本 {report.baseline_version or '-'})",
                "vectordb_evo_reject_error"))
        return fired

    def _fire(self, fn: Callable | None, action: str, args: object,
              ok_msg: str, err_msg: str) -> tuple[str, str]:
        """执行一个注入回调(未注入 -> noop;抛异常 -> error 并自吞)"""
        if fn is None:
            logger.info("%s (未注入回调, 只告警不落地)", ok_msg)
            return _bump_action(action, RESULT_NOOP)
        try:
            if isinstance(args, tuple):
                fn(*args)
            else:
                fn(args)
        except Exception as exc:      # 单动作失败不中断整轮
            logger.warning("%s %s: %s", err_msg, type(exc).__name__, exc)
            return _bump_action(action, RESULT_ERROR)
        logger.info("%s", ok_msg)
        return _bump_action(action, RESULT_OK)

    def run_cycle(self, *, source: Sequence[dict] | None = None,
                  validation: Sequence[dict] | None = None) -> EvolutionReport:
        """跑完一轮:采样 -> 教师标注 -> 学生训练 -> A/B -> 决策。

        ★ 绝不抛异常 —— Agent 崩溃只能靠 vectordb_agent_runs_total 的
          result=error 暴露, 不能靠进程存活判断(调度循环因此可以无条件
          继续下一轮, 这是"周级闭环"能长期挂着跑的前提)。
        """
        started = time.perf_counter()
        actions: list[tuple[str, str]] = []
        try:
            rows = list(source) if source is not None else self.fetch_samples()
            report = self.evaluate(rows, validation=validation)
            actions = self.apply(report)
        except Exception as exc:  # Agent 必须自吞: 调度循环不可因单轮失败退出
            vectordb_agent_runs_total.inc({"agent": self.agent,
                                           "result": RESULT_ERROR})
            logger.warning("vectordb_evo_cycle_error %s: %s",
                           type(exc).__name__, exc)
            return EvolutionReport(error=f"{type(exc).__name__}: {exc}",
                                   elapsed_seconds=time.perf_counter() - started)
        vectordb_agent_runs_total.inc({"agent": self.agent, "result": RESULT_OK})
        # promoted_version 只认「回调真的执行成功」: noop(未注入回调)说明
        # 什么都没落地, 若也记成已上线, 验收标准 1 的"新 model_version 入库"
        # 就会被一个空跑的 Agent 假装满足。
        promoted = (report.candidate_version
                    if (ACT_PROMOTE, RESULT_OK) in actions else "")
        done = replace(report, promoted_version=promoted,
                       elapsed_seconds=time.perf_counter() - started)
        logger.info("vectordb_evo_cycle_done total=%s sampled=%s labeled=%s "
                    "positives=%s candidate=%s baseline=%s passed=%s "
                    "promoted=%s elapsed=%.3fs", done.total, done.sampled,
                    done.labeled, done.positives,
                    done.candidate_version or "-",
                    done.baseline_version or "-",
                    (done.ab.passed if done.ab else None),
                    done.promoted_version or "-", done.elapsed_seconds)
        return done


__all__ = [
    "ABReport", "ACT_PROMOTE", "ACT_REJECT", "ACT_SKIPPED", "AGENT_NAME",
    "EvolutionConfig", "EvolutionReport", "LabeledSample", "ModelEvolutionAgent",
    "REASON_DIVERSITY_GAIN", "REASON_DIVERSITY_MIN", "REASON_INSUFFICIENT",
    "REASON_NO_CANDIDATE", "REASON_NO_METRICS", "REASON_RECALL_GAIN",
    "REASON_RECALL_MIN", "REASON_SYNTHETIC", "REASON_UNDETERMINED",
    "RESULT_BLOCKED", "RESULT_EMPTY", "RESULT_ERROR", "RESULT_NOOP",
    "RESULT_OK", "STAGES", "STAGE_AB", "STAGE_LABEL", "STAGE_SAMPLE",
    "STAGE_TRAIN", "UNKNOWN", "VARIANT_BASELINE", "VARIANT_CANDIDATE",
    "VariantMetrics", "config_from_env", "gate_ab", "general_required",
    "result_diversity", "result_recall", "select_samples", "split_traffic",
]
