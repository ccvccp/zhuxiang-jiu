"""数据质量评估 Agent(设计文档 §2.1 Data Quality Agent)

职责(§2.1 原文):持续评估向量库中数据的新鲜度、相关性和密度分布。
触发条件:每日定时 / 新增数据量达到阈值 —— 由调度器负责, 本模块
不含任何定时器, 只提供可被独立调用的 run_cycle()。

四类判定指标(§2.1 判定指标建议表; 默认阈值即表格原文数值):
    簇密度     聚类后各簇样本数        单簇 < 全集 0.5%      isolated_cluster
    数据新鲜度 now-created_at 的 P90   P90 > 90 天           stale_data
    访问热度   access_count 分布       尾部 20% 且
                                       last_accessed > 60 天 archive_candidate
    语义漂移   新旧批次质心余弦距离     > 0.15                drift
另加一条 §5.1 护栏:单簇合成数据占比 > 30% -> synthetic_over_cap,
并据此拒绝继续增强(防"合成数据自我强化闭环")。

★ 副作用边界(全包纪律, 见 agents/__init__.py):
    本 Agent 只做「评估 + 告警 + 埋点」, 绝不自己调 LLM 生成合成数据、
    绝不自己改库删库、绝不自己开机。三类进化动作(§2.1 ①②③)一律经
    构造时注入的回调落地(augment / archive / retrain);未注入时只埋
    result=noop 并打告警日志。回调抛异常一律自吞并埋 result=error ——
    单个动作失败不中断整轮(Agent 挂掉只能靠指标暴露, 见 core.metrics
    对 vectordb_agent_runs_total 的注释)。

★ 聚类双路径:
    主路径  按已落盘的 cluster_id 分组(O(n), 生产常态)
    回退    有界 k-means(仅当一条 cluster_id 都没有, 即冷启动首轮)
    两者都拿不到 -> cluster_source=none, 密度判定整体跳过并埋
    skipped/blocked;绝不在无聚类信息时凭簇大小硬报孤立簇。

★ 性能纪律(纯 Python, 无 numpy/scikit-learn):
    k-means 每轮赋值的代价是 n × k × dim 次乘加。500 行 × 8 簇 ×
    1024 维 ≈ 4.1M, 4 轮 ≈ 16M 次浮点运算 —— 已是秒级。故三道闸门
    缺一不可:
      ① scan_rows    统计口径的有界等距抽样(默认 1000)
      ② kmeans_rows  聚类专用抽样(默认 500, 比统计口径更紧)
      ③ kmeans_iters 迭代轮数(env 只能调小, 硬上限 KMEANS_MAX_ITERS)
    另外向量先单位化一次, 使每轮赋值退化为纯点积(免重复开方)。
    ★ 调度侧必须用 asyncio.to_thread 包住 run_cycle —— 本模块全是
      同步纯 CPU 计算, 直接在事件循环里调会卡住整个后端进程。

★ 分母纪律:
    新鲜度/热度用 scanned(抽样行数)作分母;簇密度用 clustered
    (实际被聚类的行数)作分母 —— 两者是不同总体。若一律用 scanned,
    当部分行缺 cluster_id 时所有簇占比都会被稀释, 触发成片假孤立簇。

fail-open:任何一侧数据缺失都退化为「不可判定」而非「有问题」——
    哨兵 UNKNOWN(-1.0) 照写 Gauge, Grafana 面板须过滤 < 0 的点。
"""

from __future__ import annotations

import logging
import math
import os
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from core.metrics import (vectordb_agent_action_total,
                          vectordb_agent_runs_total,
                          vectordb_cluster_min_ratio,
                          vectordb_drift_distance,
                          vectordb_quality_findings_total)
from core.vectordb.schema import cosine, utcnow

logger = logging.getLogger("vectordb")

# === 阈值 env 锚点(§2.1 判定指标建议表) ===
ISOLATED_RATIO_ENV = "VECTORDB_QUALITY_ISOLATED_RATIO"
STALE_DAYS_ENV = "VECTORDB_QUALITY_STALE_DAYS"
ARCHIVE_DAYS_ENV = "VECTORDB_QUALITY_ARCHIVE_DAYS"
ARCHIVE_TAIL_ENV = "VECTORDB_QUALITY_ARCHIVE_TAIL"
DRIFT_DISTANCE_ENV = "VECTORDB_QUALITY_DRIFT_DISTANCE"
SYNTHETIC_CAP_ENV = "VECTORDB_QUALITY_SYNTHETIC_CAP"
SCAN_ROWS_ENV = "VECTORDB_QUALITY_SCAN_ROWS"
CLUSTERS_ENV = "VECTORDB_QUALITY_CLUSTERS"
KMEANS_ENV = "VECTORDB_QUALITY_KMEANS"
KMEANS_ROWS_ENV = "VECTORDB_QUALITY_KMEANS_ROWS"
KMEANS_ITERS_ENV = "VECTORDB_QUALITY_KMEANS_ITERS"

# === 默认值 = §2.1 表格原文 ===
DEFAULT_ISOLATED_RATIO = 0.005   # 单簇 < 全集 0.5% -> 孤立簇
DEFAULT_STALE_DAYS = 90.0        # P90 > 90 天 -> 过时
DEFAULT_ARCHIVE_DAYS = 60.0      # last_accessed > 60 天
DEFAULT_ARCHIVE_TAIL = 0.20      # access_count 尾部 20%
DEFAULT_DRIFT_DISTANCE = 0.15    # 质心余弦距离 > 0.15 -> 提示重微调
DEFAULT_SYNTHETIC_CAP = 0.30     # §5.1 单簇合成占比硬上限 30%
DEFAULT_SCAN_ROWS = 1000
DEFAULT_CLUSTERS = 8
DEFAULT_KMEANS_ROWS = 500

# === 硬上限(env 只能调小; 防误配把日级任务变成小时级卡顿) ===
KMEANS_MAX_ITERS = 4
HARD_SCAN_CAP = 100_000
HARD_KMEANS_ROWS_CAP = 5_000
HARD_CLUSTERS_CAP = 64

# === 哨兵 ===
UNKNOWN = -1.0        # "本轮不可判定";Gauge 面板须过滤 < 0
MIN_DRIFT_ROWS = 8    # 少于此行数不做新旧批次切分(统计上无意义)
MAX_DETAIL_IDS = 50   # Finding / ClusterStat 携带的 id 上限(防日志膨胀)

# === 发现类型(对齐 core.metrics 中 kind 标签的注释词表) ===
KIND_ISOLATED = "isolated_cluster"
KIND_STALE = "stale_data"
KIND_ARCHIVE = "archive_candidate"
KIND_DRIFT = "drift"
KIND_SYNTHETIC_CAP = "synthetic_over_cap"

# === 处置动作(对齐 core.metrics 中 action / result 标签的注释词表) ===
ACT_AUGMENT = "augment"          # §2.1 ① 生成增强描述/合成数据
ACT_ARCHIVE = "archive"          # §2.1 ② 压缩或归档
ACT_RETRAIN = "retrain_hint"     # §2.1 ③ 提示重微调
ACT_SKIPPED = "skipped"          # 护栏拦截或前置条件不满足
RESULT_OK = "ok"                 # 回调已执行且未抛
RESULT_NOOP = "noop"             # 未注入回调(Agent 只告警不落地)
RESULT_BLOCKED = "blocked"       # §5.1 护栏拦截 / 聚类信息缺失
RESULT_ERROR = "error"           # 回调抛异常(已自吞)
RESULT_EMPTY = "empty"           # 本轮无可处置对象

# === 聚类来源 ===
CLUSTER_STORED = "stored"        # 按已落盘 cluster_id 分组
CLUSTER_KMEANS = "kmeans"        # 有界 k-means 回退
CLUSTER_NONE = "none"            # 密度判定不可用
KMEANS_PREFIX = "kmeans-"

AGENT_NAME = "quality"

RowsFn = Callable[[], "list[dict]"]
AugmentFn = Callable[[str, Sequence[str]], None]   # (cluster_id, 样本 id)
ArchiveFn = Callable[[Sequence[str]], None]        # (待归档 id)
RetrainFn = Callable[[float], None]                # (质心余弦距离)


# ---------------------------------------------------------------- 配置


@dataclass(frozen=True)
class QualityConfig:
    """一轮扫描的全部阈值与算力闸门(每轮从 env 重读, 便于热调与测试)"""

    isolated_ratio: float = DEFAULT_ISOLATED_RATIO
    stale_days: float = DEFAULT_STALE_DAYS
    archive_days: float = DEFAULT_ARCHIVE_DAYS
    archive_tail: float = DEFAULT_ARCHIVE_TAIL
    drift_distance: float = DEFAULT_DRIFT_DISTANCE
    synthetic_cap: float = DEFAULT_SYNTHETIC_CAP
    scan_rows: int = DEFAULT_SCAN_ROWS
    clusters: int = DEFAULT_CLUSTERS
    kmeans_enabled: bool = True
    kmeans_rows: int = DEFAULT_KMEANS_ROWS
    kmeans_iters: int = KMEANS_MAX_ITERS


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, "").strip() or default)
    except ValueError:
        logger.warning("vectordb_quality_bad_env %s=%r 非法, 回退 %s",
                       key, os.environ.get(key), default)
        return default


def _env_int(key: str, default: int) -> int:
    try:
        return int(float(os.environ.get(key, "").strip() or default))
    except ValueError:
        logger.warning("vectordb_quality_bad_env %s=%r 非法, 回退 %s",
                       key, os.environ.get(key), default)
        return default


def _ratio(value: float) -> float:
    """比例类阈值收敛到 [0, 1](误配 5000% 不应让判定永久沉默)"""
    return max(0.0, min(1.0, value))


def config_from_env() -> QualityConfig:
    """按 env 组装本轮配置(所有取值都带硬边界, env 属系统边界输入)"""
    return QualityConfig(
        isolated_ratio=_ratio(_env_float(ISOLATED_RATIO_ENV,
                                         DEFAULT_ISOLATED_RATIO)),
        stale_days=max(0.0, _env_float(STALE_DAYS_ENV, DEFAULT_STALE_DAYS)),
        archive_days=max(0.0, _env_float(ARCHIVE_DAYS_ENV,
                                         DEFAULT_ARCHIVE_DAYS)),
        archive_tail=_ratio(_env_float(ARCHIVE_TAIL_ENV,
                                       DEFAULT_ARCHIVE_TAIL)),
        drift_distance=max(0.0, _env_float(DRIFT_DISTANCE_ENV,
                                           DEFAULT_DRIFT_DISTANCE)),
        synthetic_cap=_ratio(_env_float(SYNTHETIC_CAP_ENV,
                                        DEFAULT_SYNTHETIC_CAP)),
        scan_rows=max(1, min(_env_int(SCAN_ROWS_ENV, DEFAULT_SCAN_ROWS),
                             HARD_SCAN_CAP)),
        clusters=max(1, min(_env_int(CLUSTERS_ENV, DEFAULT_CLUSTERS),
                            HARD_CLUSTERS_CAP)),
        kmeans_enabled=os.environ.get(KMEANS_ENV, "on").strip().lower()
        != "off",
        kmeans_rows=max(2, min(_env_int(KMEANS_ROWS_ENV,
                                        DEFAULT_KMEANS_ROWS),
                               HARD_KMEANS_ROWS_CAP)),
        kmeans_iters=max(1, min(_env_int(KMEANS_ITERS_ENV,
                                         KMEANS_MAX_ITERS),
                                KMEANS_MAX_ITERS)),
    )


# ---------------------------------------------------------------- 纯函数


def _vec_of(row: dict) -> list[float]:
    """取行内向量并强制 float(脏数据 fail-open 成空向量, 交由维度过滤剔除)"""
    try:
        return [float(x) for x in (row.get("embedding") or [])]
    except (TypeError, ValueError):
        return []


def _as_utc(value) -> datetime | None:
    """datetime 归一到 UTC;非 datetime(Lance 偶发字符串) -> None"""
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _age_days(value, now: datetime) -> float | None:
    dt = _as_utc(value)
    if dt is None:
        return None
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _sample(rows: Sequence[dict], limit: int) -> list[dict]:
    """有界等距抽样(确定性: 不用随机源, 同输入必同输出)"""
    n = len(rows)
    if limit <= 0 or n <= limit:
        return list(rows)
    step = n / limit
    return [rows[int(i * step)] for i in range(limit)]


def _percentile(ascending: Sequence[float], q: float) -> float:
    """线性插值分位数(入参必须已升序);空序列 -> 0.0"""
    if not ascending:
        return 0.0
    if len(ascending) == 1:
        return float(ascending[0])
    pos = (len(ascending) - 1) * max(0.0, min(1.0, q))
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ascending[int(lo)])
    frac = pos - lo
    return float(ascending[int(lo)]) * (1.0 - frac) \
        + float(ascending[int(hi)]) * frac


def _unit(vec: Sequence[float]) -> list[float] | None:
    """单位化(零向量 -> None);预单位化后点积即余弦, 免每轮开方"""
    norm = math.sqrt(sum(x * x for x in vec))
    if not norm:
        return None
    return [x / norm for x in vec]


def _norm(vec: Sequence[float]) -> float:
    return math.sqrt(sum(x * x for x in vec))


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _centroid(vecs: Sequence[Sequence[float]]) -> list[float]:
    """算术质心;维度不一致或全空 -> [](不可判定, 由 _drift 兜住)"""
    real = [v for v in vecs if v]
    if not real:
        return []
    dim = len(real[0])
    if any(len(v) != dim for v in real):
        return []
    sums = [0.0] * dim
    for vec in real:
        for j, x in enumerate(vec):
            sums[j] += x
    n = float(len(real))
    return [s / n for s in sums]


def _split_by_dim(rows: Sequence[dict]) -> tuple[list[dict], int]:
    """按众数维度归一(§3.4 维度一致性铁律的读侧兜底)

    向量库里理论上不该有混维行(建表即锁死), 但本 Agent 也接受调用方
    直接注入的 dict 列表, 故读侧再兜一道:只保留众数维度的行。
    """
    counts = Counter(len(_vec_of(r)) for r in rows)
    counts.pop(0, None)
    if not counts:
        return [], 0
    # 众数取最大计数, 计数相同取维度小者 —— 全确定性, 不依赖字典序
    dim = max(counts.items(), key=lambda kv: (kv[1], -kv[0]))[0]
    kept = [r for r in rows if len(_vec_of(r)) == dim]
    dropped = len(rows) - len(kept)
    if dropped:
        logger.warning("vectordb_quality_dim_outlier dropped=%s mode_dim=%s",
                       dropped, dim)
    return kept, dim


def _group_by_cluster_id(rows: Sequence[dict]) -> dict[str, list[dict]]:
    """主路径:按已落盘 cluster_id 分组(O(n), 无 cluster_id 的行被排除)"""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        cid = str(r.get("cluster_id") or "").strip()
        if cid:
            groups.setdefault(cid, []).append(r)
    return groups


def _kmeans(vecs: list[list[float]], k: int, iters: int) -> list[int]:
    """有界 k-means(纯 Python; 入参须已单位化, 故赋值退化为点积)

    确定性初始化:等距取 k 个样本作初始质心 —— 不引入随机源, 保证
    同一份数据每轮跑出同一套簇, 否则孤立簇告警会天天抖。
    空簇保留上一轮质心(不重新播种), 避免簇号漂移。
    """
    n = len(vecs)
    k = max(1, min(k, n))
    dim = len(vecs[0])
    centers = [list(vecs[int(i * n / k)]) for i in range(k)]
    assign = [0] * n
    for _ in range(max(1, iters)):
        changed = False
        for i, vec in enumerate(vecs):
            best, best_dot = 0, _dot(vec, centers[0])
            for ci in range(1, k):
                d = _dot(vec, centers[ci])
                if d > best_dot:
                    best, best_dot = ci, d
            if assign[i] != best:
                assign[i] = best
                changed = True
        if not changed:
            break
        sums = [[0.0] * dim for _ in range(k)]
        hits = [0] * k
        for i, vec in enumerate(vecs):
            slot = sums[assign[i]]
            hits[assign[i]] += 1
            for j, x in enumerate(vec):
                slot[j] += x
        for ci in range(k):
            if not hits[ci]:
                continue
            mean = [x / hits[ci] for x in sums[ci]]
            centers[ci] = _unit(mean) or centers[ci]
    return assign


def _kmeans_groups(rows: Sequence[dict], k: int, row_cap: int,
                   iters: int) -> dict[str, list[dict]]:
    """回退路径:对抽样子集跑有界 k-means, 产出 cluster_id -> 行"""
    sub = _sample(list(rows), row_cap)
    pairs = [(r, _unit(_vec_of(r))) for r in sub]
    pairs = [(r, u) for r, u in pairs if u is not None]
    if len(pairs) < 2:
        return {}
    vecs = [u for _, u in pairs]
    assign = _kmeans(vecs, min(k, len(vecs)), iters)
    groups: dict[str, list[dict]] = {}
    for (row, _), ci in zip(pairs, assign, strict=True):
        groups.setdefault(f"{KMEANS_PREFIX}{ci}", []).append(row)
    return groups


def _drift_distance(old: Sequence[float],
                    new: Sequence[float]) -> float:
    """质心余弦距离 = 1 - cosine(§2.1 语义漂移指标)

    ★ schema.cosine() 在维度不等时返回 0.0(fail-open), 直接套公式
      会得到 1.0 的假告警。故这里先显式校验维度与零向量, 不符一律
      退化为哨兵 UNKNOWN 并打专用锚点。
    """
    if not old or not new:
        return UNKNOWN
    if len(old) != len(new):
        logger.warning("vectordb_quality_drift_dim_mismatch %s!=%s",
                       len(old), len(new))
        return UNKNOWN
    if not _norm(old) or not _norm(new):
        logger.warning("vectordb_quality_drift_zero_centroid")
        return UNKNOWN
    return max(0.0, 1.0 - cosine(old, new))


def _split_centroids(rows: Sequence[dict]) -> tuple[list[float], list[float]]:
    """按 created_at 中位数切分新旧批次(自包含, 不需外部基线状态)"""
    dated = []
    for r in rows:
        dt = _as_utc(r.get("created_at"))
        if dt is not None:
            dated.append((dt, _vec_of(r)))
    if len(dated) < MIN_DRIFT_ROWS:
        logger.info("vectordb_quality_drift_insufficient rows=%s min=%s",
                    len(dated), MIN_DRIFT_ROWS)
        return [], []
    dated.sort(key=lambda p: p[0])
    mid = len(dated) // 2
    return (_centroid([v for _, v in dated[:mid]]),
            _centroid([v for _, v in dated[mid:]]))


# ---------------------------------------------------------------- 结论


@dataclass(frozen=True)
class ClusterStat:
    """单个语义簇的密度与合成占比(§2.1 簇密度 + §5.1 护栏的输入)"""

    cluster_id: str
    size: int
    ratio: float                 # size / clustered(★ 不是 / scanned)
    synthetic: int
    synthetic_ratio: float
    ids: tuple[str, ...] = ()    # 截断到 MAX_DETAIL_IDS, 供增强取样


@dataclass(frozen=True)
class Finding:
    """一条质量发现(kind 对齐 vectordb_quality_findings_total 的标签词表)"""

    kind: str
    detail: dict
    ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class QualityReport:
    """一轮扫描的完整结论(纯数据, 可直接给 API / 测试断言)"""

    total: int = 0               # 数据源总行数
    scanned: int = 0             # 本轮实际参与统计的抽样行数
    clustered: int = 0           # 被聚类的行数(簇密度分母)
    cluster_source: str = CLUSTER_NONE
    clusters: tuple[ClusterStat, ...] = ()
    findings: tuple[Finding, ...] = ()
    min_cluster_ratio: float = UNKNOWN
    drift_distance: float = UNKNOWN
    stale_p90_days: float = 0.0
    archive_cut: float = 0.0     # access_count 的尾部分位切点
    archive_ids: tuple[str, ...] = ()
    synthetic_rows: int = 0
    synthetic_ratio: float = 0.0
    config: QualityConfig | None = None
    error: str = ""
    elapsed_seconds: float = 0.0


def _bump_action(action: str, result: str) -> tuple[str, str]:
    vectordb_agent_action_total.inc({"action": action, "result": result})
    return (action, result)


def _bump_finding(kind: str) -> None:
    vectordb_quality_findings_total.inc({"kind": kind})


# ---------------------------------------------------------------- Agent


class DataQualityAgent:
    """数据质量评估 Agent(§2.1)

    用法(纯评估, 不落地任何动作):
        agent = DataQualityAgent()
        report = agent.run_cycle()

    用法(接上真实进化动作 —— 由调度器/运维层注入, Agent 自己不接线):
        agent = DataQualityAgent(
            augment=lambda cid, ids: enqueue_gpu_synthesis(cid, ids),
            archive=lambda ids: enqueue_gpu_archive(ids),
            retrain=lambda d: notify_retrain(d))

    Args:
        rows:    数据源回调, 返回行字典列表。默认懒取 get_store().all_rows()
                 —— 注入它可让测试完全脱离存储后端。
        augment: §2.1 ① 孤立簇增强回调 (cluster_id, 样本 id 列表)
        archive: §2.1 ② 过时/冷数据归档回调 (id 列表)
        retrain: §2.1 ③ 语义漂移重微调提示回调 (质心余弦距离)
        config:  固定配置(不传则每轮 config_from_env() 重读)
    """

    agent = AGENT_NAME

    def __init__(self, *, rows: RowsFn | None = None,
                 augment: AugmentFn | None = None,
                 archive: ArchiveFn | None = None,
                 retrain: RetrainFn | None = None,
                 config: QualityConfig | None = None):
        self._rows = rows
        self._augment = augment
        self._archive = archive
        self._retrain = retrain
        self._config = config

    def resolve_config(self) -> QualityConfig:
        return self._config or config_from_env()

    def fetch_rows(self) -> list[dict]:
        """取本轮待评估的行(默认走全局 store 单例, 懒 import)"""
        if self._rows is None:
            from core.vectordb.store import get_store
            return list(get_store().all_rows())
        return list(self._rows() or [])

    # ---------------- 主入口 ----------------

    def run_cycle(self, *, rows: Sequence[dict] | None = None,
                  baseline: Sequence[float] | None = None) -> QualityReport:
        """跑完一轮:取数 -> 评估 -> 处置。

        ★ 绝不抛异常 —— Agent 崩溃只能靠 vectordb_agent_runs_total
          的 result=error 暴露, 不能靠进程存活判断(调度循环因此
          可以无条件继续下一轮)。

        Args:
            rows:     直接指定数据(测试/一次性体检用), 传了就不取 store
            baseline: 外部注入的旧批次质心;不传则按 created_at 中位数
                      自切新旧批次
        """
        started = time.perf_counter()
        try:
            source = list(rows) if rows is not None else self.fetch_rows()
            report = self.evaluate(source, baseline=baseline)
            self.apply(report)
        except Exception as exc:  # Agent 必须自吞: 调度循环不可因单轮失败退出
            vectordb_agent_runs_total.inc({"agent": self.agent,
                                           "result": RESULT_ERROR})
            logger.warning("vectordb_quality_cycle_error %s: %s",
                           type(exc).__name__, exc)
            return QualityReport(error=f"{type(exc).__name__}: {exc}",
                                 elapsed_seconds=time.perf_counter()
                                 - started)
        vectordb_agent_runs_total.inc({"agent": self.agent,
                                       "result": RESULT_OK})
        done = replace(report,
                       elapsed_seconds=time.perf_counter() - started)
        logger.info(
            "vectordb_quality_cycle_done total=%s scanned=%s clustered=%s "
            "source=%s clusters=%s findings=%s min_ratio=%.4f drift=%.4f "
            "stale_p90=%.1f archive=%s synthetic=%.4f elapsed=%.3fs",
            done.total, done.scanned, done.clustered, done.cluster_source,
            len(done.clusters), len(done.findings), done.min_cluster_ratio,
            done.drift_distance, done.stale_p90_days, len(done.archive_ids),
            done.synthetic_ratio, done.elapsed_seconds)
        return done

    # ---------------- 评估(纯函数, 无副作用动作) ----------------

    def evaluate(self, rows: Sequence[dict], *,
                 baseline: Sequence[float] | None = None) -> QualityReport:
        """只做判定与埋点, 不触发任何进化动作(动作在 apply 里)"""
        cfg = self.resolve_config()
        now = utcnow()
        total = len(rows)
        if not total:
            vectordb_cluster_min_ratio.set(UNKNOWN)
            vectordb_drift_distance.set(UNKNOWN)
            logger.info("vectordb_quality_empty_store")
            return QualityReport(config=cfg)

        sample = _sample(list(rows), cfg.scan_rows)
        scanned = len(sample)
        kept, dim = _split_by_dim(sample)

        clusters, clustered, source = self._cluster(kept, dim, cfg)
        p90 = self._freshness(sample, now)
        archive_ids, cut = self._heat(sample, now, cfg)
        drift = self._drift(kept, baseline)
        synthetic_rows = sum(1 for r in sample if r.get("is_synthetic"))

        findings = self._findings(cfg, clusters, clustered, p90,
                                  archive_ids, cut, drift, scanned)
        min_ratio = min((c.ratio for c in clusters), default=UNKNOWN)

        # Gauge 一律照写(含哨兵 -1):不写会让面板停留在上一轮的旧值,
        # 那比"明确标记不可判定"更危险。
        vectordb_cluster_min_ratio.set(min_ratio)
        vectordb_drift_distance.set(drift)

        return QualityReport(
            total=total, scanned=scanned, clustered=clustered,
            cluster_source=source, clusters=clusters,
            findings=tuple(findings), min_cluster_ratio=min_ratio,
            drift_distance=drift, stale_p90_days=p90, archive_cut=cut,
            archive_ids=archive_ids, synthetic_rows=synthetic_rows,
            synthetic_ratio=(synthetic_rows / scanned) if scanned else 0.0,
            config=cfg)

    # ---------------- 处置(§2.1 三条进化动作 + §5.1 护栏) ----------------

    def apply(self, report: QualityReport) -> list[tuple[str, str]]:
        """把评估结论转成处置动作;返回本轮 (action, result) 列表

        ★ Agent 自己不动手:未注入回调时只埋 result=noop 并打告警,
          绝不自己去调 LLM、改库或开机。
        """
        fired: list[tuple[str, str]] = []
        if report.error:
            fired.append(_bump_action(ACT_SKIPPED, RESULT_ERROR))
            return fired
        if not report.scanned:
            fired.append(_bump_action(ACT_SKIPPED, RESULT_EMPTY))
            logger.info("vectordb_quality_no_action reason=empty_store")
            return fired
        if report.cluster_source == CLUSTER_NONE:
            # 护栏:无聚类信息时密度判定整体不可用, 不能凭行数硬报孤立簇
            fired.append(_bump_action(ACT_SKIPPED, RESULT_BLOCKED))
            logger.warning("vectordb_quality_density_unavailable "
                           "(无 cluster_id 且 k-means 回退未启用)")
        fired.extend(self._augment_isolated(report))
        fired.extend(self._archive_cold(report))
        fired.extend(self._hint_retrain(report))
        return fired

    # ---------------- 内部 ----------------

    def _cluster(self, kept: Sequence[dict], dim: int,
                 cfg: QualityConfig) -> tuple[tuple[ClusterStat, ...],
                                              int, str]:
        """聚类双路径 -> (簇统计, 被聚类行数, 来源标记)"""
        groups = _group_by_cluster_id(kept)
        source = CLUSTER_STORED
        if not groups:
            if not cfg.kmeans_enabled or not dim:
                return (), 0, CLUSTER_NONE
            groups = _kmeans_groups(kept, cfg.clusters, cfg.kmeans_rows,
                                    cfg.kmeans_iters)
            source = CLUSTER_KMEANS
            if not groups:
                return (), 0, CLUSTER_NONE
        clustered = sum(len(m) for m in groups.values())
        stats = []
        for cid, members in sorted(groups.items()):
            size = len(members)
            syn = sum(1 for m in members if m.get("is_synthetic"))
            stats.append(ClusterStat(
                cluster_id=cid, size=size,
                ratio=(size / clustered) if clustered else 0.0,
                synthetic=syn,
                synthetic_ratio=(syn / size) if size else 0.0,
                ids=tuple(str(m.get("id", ""))
                          for m in members[:MAX_DETAIL_IDS])))
        return tuple(stats), clustered, source

    def _freshness(self, sample: Sequence[dict], now: datetime) -> float:
        """数据新鲜度 = created_at 年龄的 P90(无可用时间戳 -> 0.0)"""
        ages = sorted(a for a in
                      (_age_days(r.get("created_at"), now) for r in sample)
                      if a is not None)
        if not ages:
            logger.info("vectordb_quality_freshness_unavailable")
            return 0.0
        return _percentile(ages, 0.90)

    def _heat(self, sample: Sequence[dict], now: datetime,
              cfg: QualityConfig) -> tuple[tuple[str, ...], float]:
        """访问热度 = access_count 尾部 tail 分位 且 闲置超 archive_days"""
        counts = sorted(_as_int(r.get("access_count")) for r in sample)
        if not counts:
            return (), 0.0
        cut = _percentile(counts, cfg.archive_tail)
        ids: list[str] = []
        for r in sample:
            if _as_int(r.get("access_count")) > cut:
                continue
            idle = _age_days(r.get("last_accessed"), now)
            if idle is not None and idle > cfg.archive_days:
                ids.append(str(r.get("id", "")))
        return tuple(ids), cut

    def _drift(self, kept: Sequence[dict],
               baseline: Sequence[float] | None) -> float:
        """语义漂移 = 新旧批次质心余弦距离(§2.1 表末行)"""
        if not kept:
            return UNKNOWN
        if baseline is not None:
            old: Sequence[float] = list(baseline)
            new = _centroid([_vec_of(r) for r in kept])
        else:
            old, new = _split_centroids(kept)
        return _drift_distance(old, new)

    def _findings(self, cfg: QualityConfig,
                  clusters: Sequence[ClusterStat], clustered: int,
                  p90: float, archive_ids: Sequence[str], cut: float,
                  drift: float,
                  scanned: int) -> list[Finding]:
        """汇总本轮全部发现并逐条埋点 + 告警日志"""
        out: list[Finding] = []

        for cs in clusters:
            if cs.ratio < cfg.isolated_ratio:
                out.append(Finding(KIND_ISOLATED, {
                    "cluster_id": cs.cluster_id, "size": cs.size,
                    "clustered": clustered,
                    "ratio": round(cs.ratio, 6),
                    "threshold": cfg.isolated_ratio,
                    "sample_ids": cs.ids[:5]}, cs.ids))

        for cs in clusters:
            if cs.synthetic_ratio > cfg.synthetic_cap:
                out.append(Finding(KIND_SYNTHETIC_CAP, {
                    "cluster_id": cs.cluster_id, "size": cs.size,
                    "synthetic": cs.synthetic,
                    "synthetic_ratio": round(cs.synthetic_ratio, 6),
                    "cap": cfg.synthetic_cap}, cs.ids))

        if p90 > cfg.stale_days:
            out.append(Finding(KIND_STALE, {
                "p90_days": round(p90, 2),
                "threshold": cfg.stale_days, "scanned": scanned}))

        if archive_ids:
            out.append(Finding(KIND_ARCHIVE, {
                "count": len(archive_ids),
                "access_cut": round(cut, 4),
                "idle_days": cfg.archive_days,
                "ids": list(archive_ids[:MAX_DETAIL_IDS])},
                tuple(archive_ids)))

        if drift >= 0.0 and drift > cfg.drift_distance:
            out.append(Finding(KIND_DRIFT, {
                "distance": round(drift, 6),
                "threshold": cfg.drift_distance}))

        for f in out:
            _bump_finding(f.kind)
            # §4 阶段二验收标准 1:告警日志必须含 cluster_id(孤立簇场景)
            logger.warning("vectordb_quality_finding kind=%s detail=%s",
                           f.kind, f.detail)
        return out

    def _augment_isolated(self,
                          report: QualityReport) -> list[tuple[str, str]]:
        """§2.1 ① 孤立簇 -> 生成增强描述/合成数据;§5.1 超限则拒绝"""
        out: list[tuple[str, str]] = []
        cfg = report.config or config_from_env()
        cap = cfg.synthetic_cap
        blocked = set()
        for cs in report.clusters:
            if cs.synthetic_ratio <= cap:
                continue
            blocked.add(cs.cluster_id)
            out.append(_bump_action(ACT_AUGMENT, RESULT_BLOCKED))
            logger.warning("vectordb_quality_augment_blocked cluster=%s "
                           "synthetic_ratio=%.4f cap=%.2f (§5.1 护栏:停止"
                           "增强, 需人工介入)", cs.cluster_id,
                           cs.synthetic_ratio, cap)
        for cs in report.clusters:
            if cs.cluster_id in blocked:
                continue   # 已按护栏拒绝, 不重复计数
            if cs.ratio >= cfg.isolated_ratio:
                continue
            out.append(self._fire(
                self._augment, ACT_AUGMENT,
                f"vectordb_quality_augment cluster={cs.cluster_id} "
                f"size={cs.size} ratio={cs.ratio:.6f} ids={len(cs.ids)}",
                f"vectordb_quality_augment_error cluster={cs.cluster_id}",
                cs.cluster_id, cs.ids))
        return out

    def _archive_cold(self, report: QualityReport) -> list[tuple[str, str]]:
        """§2.1 ② 低访问频次 + 时间久远 -> 压缩或归档"""
        if not report.archive_ids:
            return []
        cfg = report.config or config_from_env()
        return [self._fire(
            self._archive, ACT_ARCHIVE,
            f"vectordb_quality_archive ids={len(report.archive_ids)} "
            f"access_cut={report.archive_cut:.4f} "
            f"idle_days={cfg.archive_days}",
            "vectordb_quality_archive_error",
            report.archive_ids)]

    def _hint_retrain(self, report: QualityReport) -> list[tuple[str, str]]:
        """§2.1 ③ 语义漂移超阈 -> 提示重微调(只提示, 不触发训练)"""
        cfg = report.config or config_from_env()
        drift = report.drift_distance
        if drift < 0.0 or drift <= cfg.drift_distance:
            return []   # 哨兵 -1 = 不可判定, 绝不据此提示重微调
        return [self._fire(
            self._retrain, ACT_RETRAIN,
            f"vectordb_quality_retrain_hint drift={drift:.6f} "
            f"threshold={cfg.drift_distance}",
            "vectordb_quality_retrain_error",
            drift)]

    def _fire(self, fn, action: str, ok_msg: str, err_msg: str,
              *args) -> tuple[str, str]:
        """执行一个注入回调(未注入 -> noop;抛异常 -> error 并自吞)"""
        if fn is None:
            logger.info("%s (未注入回调, 只告警不落地)", ok_msg)
            return _bump_action(action, RESULT_NOOP)
        try:
            fn(*args)
        except Exception as exc:  # 单动作失败不中断整轮
            logger.warning("%s %s: %s", err_msg, type(exc).__name__, exc)
            return _bump_action(action, RESULT_ERROR)
        logger.info("%s", ok_msg)
        return _bump_action(action, RESULT_OK)


__all__ = [
    "AGENT_NAME", "ACT_ARCHIVE", "ACT_AUGMENT", "ACT_RETRAIN", "ACT_SKIPPED",
    "CLUSTER_KMEANS", "CLUSTER_NONE", "CLUSTER_STORED", "ClusterStat",
    "DataQualityAgent", "Finding", "KIND_ARCHIVE", "KIND_DRIFT",
    "KIND_ISOLATED", "KIND_STALE", "KIND_SYNTHETIC_CAP", "QualityConfig",
    "QualityReport", "RESULT_BLOCKED", "RESULT_EMPTY", "RESULT_ERROR",
    "RESULT_NOOP", "RESULT_OK", "UNKNOWN", "config_from_env",
]
