"""应用级指标采集(P4.2 监控加固, 纯标准库)

设计对齐项目原则(不引入 prometheus_client):
    - 线程安全计数器/直方图(单进程 uvicorn --workers 1 场景,
      多进程需 Prometheus Pushgateway, 当前架构不需要)
    - Prometheus 文本格式输出(exposition format)——
      /metrics 端点可直接被既有 Prometheus 栈抓取
    - 采集点: HTTP(QPS/延迟/错误率) + LLM(调用成功率/延迟/回退)
      + RAG 缓存(命中/未命中) + 向量库(双轨路由出口/向量化耗时
      /套餐额度余量与阈值预警) + Agent 层(运行轮次/质量发现/处置动作
      /最小簇占比与语义漂移距离) + 进化闭环(流水线四阶段/A/B 分流数
      /召回率与多样性双指标闸门)
    - 锁开销: 计数器用 threading.Lock 微秒级, 直方图桶固定预分配
    - 容器三类: Counter(累加) / Histogram(分桶) / Gauge(瞬时覆盖)

用法:
    from core.metrics import http_requests_total, metrics_text
    http_requests_total.inc(labels={"path": "/api/x", "code": 200})
    ...
    text = metrics_text()   # /metrics 端点返回
"""

import threading
import time
from collections import defaultdict

_lock = threading.Lock()


class Counter:
    """带标签维度的计数器(线程安全)"""

    def __init__(self, name: str, help_text: str,
                 label_names: tuple[str, ...] = ()):
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self._values: dict[tuple[str, ...], float] = defaultdict(float)

    def inc(self, labels: dict[str, str] | None = None,
            amount: float = 1) -> None:
        """计数 +amount(labels 按 label_names 顺序取值)"""
        if not amount:
            return
        key = tuple((labels or {}).get(n, "") for n in self.label_names)
        with _lock:
            self._values[key] += amount

    def snapshot(self) -> dict[tuple[str, ...], float]:
        with _lock:
            return dict(self._values)


class Histogram:
    """固定桶直方图(线程安全): 计数 + 桶累计 + 总和"""

    def __init__(self, name: str, help_text: str,
                 buckets: tuple[float, ...]):
        self.name = name
        self.help_text = help_text
        self.buckets = tuple(sorted(buckets)) + (float("inf"),)
        self._counts: dict[tuple[str, ...], list[int]] = defaultdict(
            lambda: [0] * len(self.buckets))
        self._sums: dict[tuple[str, ...], float] = defaultdict(float)

    def observe(self, value: float,
                labels: dict[str, str] | None = None) -> None:
        key = tuple(sorted((labels or {}).items()))
        with _lock:
            # 仅计入最紧桶(桶已升序): 渲染时再累计成 Prometheus 桶语义
            for i, bound in enumerate(self.buckets):
                if value <= bound:
                    self._counts[key][i] += 1
                    break
            self._sums[key] += value

    def snapshot(self):
        with _lock:
            return dict(self._counts), dict(self._sums)


class Gauge:
    """瞬时状态量(线程安全): 只覆盖不累加 —— 额度余量/在线实例数等"""

    def __init__(self, name: str, help_text: str,
                 label_names: tuple[str, ...] = ()):
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self._values: dict[tuple[str, ...], float] = {}

    def set(self, value: float,
            labels: dict[str, str] | None = None) -> None:
        """覆盖为 value(与 Counter.inc 不同: 不累加)"""
        key = tuple((labels or {}).get(n, "") for n in self.label_names)
        with _lock:
            self._values[key] = float(value)

    def snapshot(self) -> dict[tuple[str, ...], float]:
        with _lock:
            return dict(self._values)


# ============================================================
# 全局指标实例(模块级单例)
# ============================================================

# HTTP: 总请求数(按路径/状态码)
http_requests_total = Counter(
    "app_http_requests_total", "HTTP 请求总数",
    ("path", "code"))

# HTTP: 延迟直方图(秒)
http_request_duration = Histogram(
    "app_http_request_duration_seconds", "HTTP 请求延迟",
    (0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0))

# LLM: 调用总数(按方法: chat/vision/embed/transcribe/rerank 与结果)
llm_calls_total = Counter(
    "app_llm_calls_total", "LLM 调用总数(按方法与结果)",
    ("method", "result"))

# LLM: 调用延迟直方图(秒, 按方法)
llm_call_duration = Histogram(
    "app_llm_call_duration_seconds", "LLM 调用延迟",
    (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0))

# RAG: 检索缓存命中(按缓存层: embedding/result)
rag_cache_hits_total = Counter(
    "app_rag_cache_hits_total", "RAG 缓存命中数",
    ("layer", "hit"))

# 向量库: 双轨路由出口计数(设计文档 §4 阶段二验收 —— 额度降至阈值时
# 出口须从 ALI_API_FALLBACK 翻转为 FORCE_GPU, 且"有埋点可查")
vectordb_route_total = Counter(
    "app_vectordb_route_total", "向量库路由出口计数(按路由与原因)",
    ("route", "reason"))

# 向量库: 向量化耗时直方图(秒, 按实际执行的轨) —— §4 阶段一验收
# 标准 2 的"P95 延迟劣化 < 200ms"由此指标度量
vectordb_embed_duration = Histogram(
    "app_vectordb_embed_duration_seconds", "向量库向量化耗时",
    (0.05, 0.1, 0.2, 0.3, 0.5, 1.0, 2.5, 5.0, 10.0))

# 向量库: 阿里百炼套餐剩余额度比例(Gauge) —— §5 风险1"已用 80% 即预警
# 切 GPU"的可观测面。source 区分额度来源: probe=外部探针(套餐真值),
# local=本站 embed 批次月度推算(代理指标), disabled=未配置月度上限。
# 采集失败不写 gauge(留旧值), 由 quota_probe 侧日志与 unknown 语义兜底。
vectordb_quota_remaining = Gauge(
    "app_vectordb_quota_remaining_ratio", "向量库阿里套餐剩余额度比例",
    ("source",))

# 向量库: 额度阈值预警次数 —— 边沿触发(仅 level 翻转时 +1), 与
# vectordb_route_total{reason="quota_low"} 互补: 后者是每次路由决策计数,
# 本指标是状态翻转事件, 供 Grafana 告警规则免二次去抖
vectordb_quota_alert_total = Counter(
    "app_vectordb_quota_alert_total", "向量库额度阈值预警次数",
    ("source", "level"))

# 向量库 Agent 层: 运行轮次(设计文档 §4 阶段二验收标准 1 的"下一个定时
# 周期内"由此可查)。agent 区分 quality/orchestrator/evolution,
# result 区分 ok/error —— Agent 异常必须自吞并继续循环(不拖垮进程),
# 故失败只能靠本指标暴露, 不能靠进程存活判断。
vectordb_agent_runs_total = Counter(
    "app_vectordb_agent_runs_total", "向量库 Agent 运行轮次",
    ("agent", "result"))

# 向量库 Agent 层: 数据质量发现数(§2.1 三类判定)。kind 取
# isolated_cluster(单簇 < 全集 0.5%) / stale_data(P90 > 90 天)
# / archive_candidate(尾部 20% 且 60 天未访问) / drift(质心距离 > 0.15)
# / synthetic_over_cap(§5.1 单簇合成占比超 30% 硬上限)
vectordb_quality_findings_total = Counter(
    "app_vectordb_quality_findings_total", "向量库数据质量发现数",
    ("kind",))

# 向量库 Agent 层: 处置动作计数(§2.1 三条进化动作 + §5.1 护栏 + §2.3 调度)。
# quality_agent 的 action 取 augment(生成增强描述/合成数据) / archive(压缩
# 归档) / retrain_hint(提示重微调) / skipped(护栏拦截或前置条件不满足);
# orchestrator 的 action 取 observe(一次真实的额度 + GPU 探测) / supply(§5
# 风险1「逐步切换至 GPU」的开机请求) / breaker(GPU 轨熔断态迁移,
# result = 迁移后的态 open/closed);
# evolution_agent 的 action 只取终态决策 promote(双指标达标, 全量替换到新
# model_version) / reject(未达标, 丢弃候选并保留旧版本) / skipped(前置条件
# 不满足或护栏拦截) —— §2.2 四步的执行明细由 vectordb_evo_stage_total 承载,
# 同一事件双记会让"动作数"与"阶段数"永远对不上账;
# 新增 Agent 时在此登记词表, 否则注释与实现漂移。
# result=blocked 专记"护栏拦截"(quality: 合成占比超限拒绝增强;
# evolution: 通用数据配比不足拒绝训练 / 验证集混入合成数据拒绝判定)
vectordb_agent_action_total = Counter(
    "app_vectordb_agent_action_total", "向量库 Agent 处置动作计数",
    ("action", "result"))

# 向量库 Agent 层: 最小簇样本占比(Gauge) —— §2.1 簇密度指标的连续
# 可观测面(告警阈值 0.005), 供 Grafana 画"数据稀疏化"趋势曲线
vectordb_cluster_min_ratio = Gauge(
    "app_vectordb_cluster_min_ratio", "向量库最小簇样本占比", ())

# 向量库 Agent 层: 新旧批次 Embedding 质心余弦距离(Gauge) —— §2.1
# 语义漂移指标的连续可观测面(告警阈值 0.15), 超阈即提示重微调
vectordb_drift_distance = Gauge(
    "app_vectordb_drift_distance", "向量库语义漂移质心距离", ())

# 向量库进化闭环: 流水线各阶段执行计数(§2.2 四步工作流 + §4 阶段三)。
# stage 取 sample(从线上日志提取高频查询-文档对) / teacher_label(调包月
# 套餐大模型做相关性打分) / student_train(请求 AutoDL 跑 LoRA 微调) /
# ab_test(新模型上线前的分流对比); result 取 ok/noop(未注入回调)/
# blocked(护栏拦截)/error/empty。周级闭环的实际节奏由本指标反查。
vectordb_evo_stage_total = Counter(
    "app_vectordb_evo_stage_total", "向量库进化流水线阶段计数",
    ("stage", "result"))

# 向量库 A/B 框架: 分流到的查询数(§4 阶段三验收标准 2「按流量比例分流」)。
# variant 取 baseline(线上 model_version) / candidate(新微调版本),
# 两侧计数之比即实际分流比, 与 VECTORDB_AB_TRAFFIC_RATIO 的偏差过大
# 说明哈希分桶不均, 须查 split_traffic 而不是调阈值。
vectordb_ab_traffic_total = Counter(
    "app_vectordb_ab_traffic_total", "向量库 A/B 分流查询数",
    ("variant",))

# 向量库 A/B 框架: 双指标闸门(§4 阶段三验收标准 3 + §5 风险 4)。
# ★ 召回率与多样性必须"同时达标"才允许全量替换 —— 只看召回率会让
#   过拟合的模型把结果挤到少数热门簇上, 故多样性是硬指标不是参考项。
# variant 同上; 评估查询数不足 ab_min_samples 时照写哨兵 -1.0 而非跳过
# (跳过会让 Grafana 面板停在上一轮旧值), 面板侧须过滤 < 0 的点。
vectordb_ab_recall = Gauge(
    "app_vectordb_ab_recall", "向量库 A/B 召回率", ("variant",))
vectordb_ab_diversity = Gauge(
    "app_vectordb_ab_diversity", "向量库 A/B 结果多样性", ("variant",))

# LLM 日计数(内存, 按日聚合: {date: {method: {ok: n, error: n}}})
# 供 hub 治理看板用量成本视图读取; 持久化由 hub 层快照进 Redis
_llm_daily: dict[str, dict[str, dict[str, int]]] = defaultdict(dict)


def _bump_llm_daily(method: str, ok: bool) -> None:
    """LLM 调用日计数(本地日期键; 线程安全)"""
    date = time.strftime("%Y%m%d")
    with _lock:
        day = _llm_daily.setdefault(date, {})
        m = day.setdefault(method, {"ok": 0, "error": 0})
        m["ok" if ok else "error"] += 1


def llm_daily_counts() -> dict[str, dict[str, dict[str, int]]]:
    """读取 LLM 日计数快照(浅拷贝日期层, 供 hub 用量视图)"""
    with _lock:
        return {d: dict(methods) for d, methods in _llm_daily.items()}


def _fmt_labels(labels: tuple[str, ...], values: tuple[str, ...]) -> str:
    if not labels:
        return ""
    pairs = ",".join(f'{n}="{v}"'
                     for n, v in zip(labels, values, strict=False))
    return "{" + pairs + "}"


def metrics_text() -> str:
    """渲染全部指标为 Prometheus 文本格式(/metrics 端点用)

    单次快照渲染, 渲染期间不阻塞采集(计数照常累加)。
    """
    lines: list[str] = []

    # Counters
    for counter in (http_requests_total, llm_calls_total,
                    rag_cache_hits_total, vectordb_route_total,
                    vectordb_quota_alert_total, vectordb_agent_runs_total,
                    vectordb_quality_findings_total,
                    vectordb_agent_action_total,
                    vectordb_evo_stage_total, vectordb_ab_traffic_total):
        lines.append(f"# HELP {counter.name} {counter.help_text}")
        lines.append(f"# TYPE {counter.name} counter")
        for key, value in counter.snapshot().items():
            label_str = _fmt_labels(counter.label_names, key)
            lines.append(f"{counter.name}{label_str} {value}")

    # Gauges(瞬时量: 只覆盖不累加, 故无 _total 后缀)
    for gauge in (vectordb_quota_remaining, vectordb_cluster_min_ratio,
                  vectordb_drift_distance, vectordb_ab_recall,
                  vectordb_ab_diversity):
        lines.append(f"# HELP {gauge.name} {gauge.help_text}")
        lines.append(f"# TYPE {gauge.name} gauge")
        for key, value in gauge.snapshot().items():
            label_str = _fmt_labels(gauge.label_names, key)
            lines.append(f"{gauge.name}{label_str} {value}")

    # Histograms
    for hist in (http_request_duration, llm_call_duration,
                 vectordb_embed_duration):
        lines.append(f"# HELP {hist.name} {hist.help_text}")
        lines.append(f"# TYPE {hist.name} histogram")
        counts, sums = hist.snapshot()
        for key, buckets in counts.items():
            label_pairs = dict(key)
            label_base = ",".join(
                f'{k}="{v}"' for k, v in label_pairs.items())
            cum = 0
            for bound, cnt in zip(hist.buckets, buckets, strict=False):
                cum += cnt
                le = "+Inf" if bound == float("inf") else str(bound)
                label_str = ("{" + label_base + f',le="{le}"' + "}") \
                    if label_base else f'{{le="{le}"}}'
                lines.append(f"{hist.name}_bucket{label_str} {cum}")
            suffix = ("{" + label_base + "}") if label_base else ""
            lines.append(f"{hist.name}_sum{suffix} {sums.get(key, 0)}")
            lines.append(f"{hist.name}_count{suffix} {sum(buckets)}")

    return "\n".join(lines) + "\n"


# ============================================================
# 便捷埋点上下文(LLM 调用计时)
# ============================================================

class llm_timer:
    """LLM 调用计时上下文: with llm_timer("chat") as t: ...

    失败标记(批次4): 许多调用点用"返回 None/空串"表达降级失败,
    没有异常 → 原实现一律记 ok, 看板上失败率恒为 0(把真实故障
    藏了)。调用点判定失败后显式 t.fail(), 或直接传
    result="error"。
    """

    def __init__(self, method: str, result: str | None = None):
        self.method = method
        self.result = result
        self.failed = False

    def fail(self) -> None:
        """显式标记本次调用失败(不抛异常的错误路径)"""
        self.failed = True

    def __enter__(self):
        self.start = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb):
        duration = time.perf_counter() - self.start
        llm_call_duration.observe(duration, {"method": self.method})
        bad = bool(exc_type) or self.failed or self.result == "error"
        result = "error" if bad else "ok"
        llm_calls_total.inc({"method": self.method, "result": result})
        _bump_llm_daily(self.method, not bad)
        return False   # 不吞异常语义(由调用方处理)


def reset_metrics() -> None:
    """清空全部指标(仅测试用)"""
    with _lock:
        http_requests_total._values.clear()
        llm_calls_total._values.clear()
        rag_cache_hits_total._values.clear()
        vectordb_route_total._values.clear()
        vectordb_quota_alert_total._values.clear()
        vectordb_agent_runs_total._values.clear()
        vectordb_quality_findings_total._values.clear()
        vectordb_agent_action_total._values.clear()
        vectordb_evo_stage_total._values.clear()
        vectordb_ab_traffic_total._values.clear()
        http_request_duration._counts.clear()
        http_request_duration._sums.clear()
        llm_call_duration._counts.clear()
        llm_call_duration._sums.clear()
        vectordb_embed_duration._counts.clear()
        vectordb_embed_duration._sums.clear()
        vectordb_quota_remaining._values.clear()
        vectordb_cluster_min_ratio._values.clear()
        vectordb_drift_distance._values.clear()
        vectordb_ab_recall._values.clear()
        vectordb_ab_diversity._values.clear()
        _llm_daily.clear()
