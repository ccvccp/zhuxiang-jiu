"""向量库 Agent 层定时调度器(vectordb_agent_scheduler, 阶段二 + 阶段三)

缘由:
    设计文档 §4 阶段二验收标准 1 要求"Agent 在下一个定时周期内识别并
    输出告警日志(含 cluster_id)" —— 没有调度器, "定时周期"无所指。
    本模块把 core/vectordb/agents 的三个 Agent(数据质量 §2.1 + 资源
    编排 §2.3 + 模型进化 §2.2)接到全站统一的 lifespan 调度惯例上, 让
    告警日志与 /metrics 埋点按周期自动产出。
    阶段三 §2.2 的闭环周期目标是「周级」, 故 VECTORDB_AGENT_INTERVAL_SECONDS
    在生产侧应配成 7 天以内(默认 86400s 是日级下限, 不会拖慢闭环)。

范式(全站调度器平移, 未引入 LangGraph/AutoGen):
    - VECTORDB_AGENT_AUTO 默认 on; VECTORDB_AGENT_INTERVAL_SECONDS
      默认 86400s(下限 60s, 防误配成忙循环)
    - 启动即首轮(对齐 nexus74/pocket/attract72 等主流范式)。sleep-first
      会让首次额度告警滞后一整天, 与 VECTORDB_ORCH_TTL_SECONDS 的
      "额度告警最多滞后 1 小时"及 §5 风险1 的 80% 预警直接矛盾
    - fail-soft: 单轮异常只告警不退出循环(三个 Agent 的 run_cycle 本身
      已自吞异常, 这里是第二道保险)
    - 81号 HRM 批任务闸门经 services.hrm81_service.run_gated 接入
      (未登记 MODULE_REGISTRY 时闸门 fail-open 放行, 故无需台账变更)

★ 硬约束(纯代码, 不涉及远端开机):
    本模块**绝不** import core.compute.autodl_pool, 也不自行构造任何会
    发网络请求的回调。probe / gpu_probe / gpu_supply / augment /
    archive / retrain / teacher / general / train / retrieve /
    promote / reject 一律由调用方经 install_hooks() 显式注入;
    未注入时每轮是纯本地空扫(只读 store + 本地额度推算), 不开机、
    不出网、不切 model_version。
    ★ 进化 Agent 的 train 回调尤其危险: 它的职责是"请求 AutoDL 开机跑
      LoRA 微调", 一旦注入就会真实按量计费, 故本模块只提供接线点、
      绝不提供默认实现。

★ 单例注入纪律:
    get_orchestrator(**kwargs) 只在单例为 None 时吃 kwargs(与
    smart_router.get_router 同型), 对已存在实例传参静默失效。故本模块
    自持 _quality/_orch/_evo 缓存, **只在建实例那一刻注入一次** hooks。
    绝不"每轮 reset 再 get" —— 熔断计数与额度缓存都是实例级的,
    每轮重建会让 GPU 轨熔断态永远攒不满。
    install_hooks() 会连带清空实例(干净重建), 这是刻意代价:
    "旧熔断态 + 新探针"的半新半旧实例比干净重建更危险。

★ 进化 Agent 的采样量纪律:
    _run_sync_cycle() 对三个 Agent 一律不加参数直跑 run_cycle()。进化
    Agent 因此走 fetch_samples() 默认源(全局 store 全表), 样本上限由
    VECTORDB_EVO_SAMPLE_ROWS 与其内部 HARD_SAMPLE_CAP 双重兜底, 不会
    因线上数据增长而把一轮体检拖成小时级。

路由接管:
    本模块刻意**不**调 bind_router()。接管全局 SmartRouter 会让所有
    embed 热路径改走 Agent 的 observe(), 属于路由接线而非定时体检;
    等消费方落地时由接线层显式调 get_orchestrator().bind_router()。

接入方式(main.py lifespan):
    from services.vectordb_agent_scheduler import (
        start_scheduler as start_vectordb_agent,
        stop_scheduler as stop_vectordb_agent)
    start_vectordb_agent()
"""

import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any

from core.vectordb.agents.evolution_agent import (EvolutionReport,
                                                  ModelEvolutionAgent)
from core.vectordb.agents.orchestrator import (OrchestratorReport,
                                               ResourceOrchestrator,
                                               get_orchestrator,
                                               reset_orchestrator)
from core.vectordb.agents.quality_agent import (DataQualityAgent,
                                                QualityReport)

logger = logging.getLogger("vectordb_agent_scheduler")

DEFAULT_INTERVAL = 86400
MIN_INTERVAL = 60
MODULE_ID = "vectordb_agent"

# hook 键名与各 Agent __init__ 逐字对齐(拼错必须当场炸, 不能静默丢弃)
_QUALITY_HOOKS = ("rows", "augment", "archive", "retrain")
_ORCH_HOOKS = ("probe", "gpu_probe", "gpu_supply")
_EVOLUTION_HOOKS = ("samples", "teacher", "general", "train", "retrieve",
                    "promote", "reject", "baseline")
HOOK_KEYS = _QUALITY_HOOKS + _ORCH_HOOKS + _EVOLUTION_HOOKS

_task: asyncio.Task | None = None
_last_cycle: dict = {}
_hooks: dict[str, Any] = {}
_quality: DataQualityAgent | None = None
_orch: ResourceOrchestrator | None = None
_evo: ModelEvolutionAgent | None = None


def scheduler_enabled() -> bool:
    """调度总开关(VECTORDB_AGENT_AUTO=off 关闭, 默认开启)"""
    return os.environ.get(
        "VECTORDB_AGENT_AUTO", "on").strip().lower() != "off"


def interval_seconds() -> int:
    """体检周期(秒), 默认日级; 下限 60 防误配成忙循环"""
    try:
        value = int(os.environ.get("VECTORDB_AGENT_INTERVAL_SECONDS",
                                   str(DEFAULT_INTERVAL)))
    except ValueError:
        return DEFAULT_INTERVAL
    return max(MIN_INTERVAL, value)


def install_hooks(**hooks: Any) -> None:
    """注入 Agent 回调, 下一轮体检生效(连带清空已构造实例)

    键名(见 HOOK_KEYS):
        rows / augment / archive / retrain  -> DataQualityAgent
        probe / gpu_probe / gpu_supply      -> ResourceOrchestrator
        samples / teacher / general / train / retrieve / promote /
        reject / baseline                   -> ModelEvolutionAgent
    """
    unknown = set(hooks) - set(HOOK_KEYS)
    if unknown:
        raise TypeError(f"未知 hook {sorted(unknown)}; 只认 {HOOK_KEYS}")
    _hooks.update(hooks)
    reset_agents()


def reset_agents() -> None:
    """清空 Agent 实例缓存(测试隔离 / install_hooks 后重建)"""
    global _quality, _orch, _evo
    _quality = None
    _orch = None
    _evo = None
    reset_orchestrator()


def get_quality_agent() -> DataQualityAgent:
    """取质量 Agent(首次调用时按已注入 hooks 构造)"""
    global _quality
    if _quality is None:
        _quality = DataQualityAgent(
            **{k: v for k, v in _hooks.items() if k in _QUALITY_HOOKS})
    return _quality


def get_resource_agent() -> ResourceOrchestrator:
    """取资源编排 Agent(经全局单例; hooks 只在构造那一刻注入)"""
    global _orch
    if _orch is None:
        _orch = get_orchestrator(
            **{k: v for k, v in _hooks.items() if k in _ORCH_HOOKS})
    return _orch


def get_evolution_agent() -> ModelEvolutionAgent:
    """取模型进化 Agent(§2.2; hooks 只在构造那一刻注入)

    ★ 不经全局单例(与 orchestrator 不同): 进化 Agent 无熔断态与额度缓存
      需要跨轮累积, 实例本身是可丢弃的; 阈值一律每轮从 env 重读
      (config_from_env), 故测试可直接 monkeypatch env 后立即生效。
    """
    global _evo
    if _evo is None:
        _evo = ModelEvolutionAgent(
            **{k: v for k, v in _hooks.items() if k in _EVOLUTION_HOOKS})
    return _evo


def _quality_summary(report: QualityReport) -> dict:
    """质量报告 -> 可 JSON 化摘要(ids 只留条数, 避免日志爆量)"""
    return {
        "total": report.total,
        "scanned": report.scanned,
        "clustered": report.clustered,
        "cluster_source": report.cluster_source,
        "findings": [f.kind for f in report.findings],
        "min_cluster_ratio": round(report.min_cluster_ratio, 6),
        "drift_distance": round(report.drift_distance, 6),
        "stale_p90_days": round(report.stale_p90_days, 3),
        "synthetic_ratio": round(report.synthetic_ratio, 6),
        "archive_ids": len(report.archive_ids),
        "error": report.error,
        "elapsed_seconds": round(report.elapsed_seconds, 3),
    }


def _orch_summary(report: OrchestratorReport) -> dict:
    """编排报告 -> 可 JSON 化摘要(actions 压成 action:result 串)"""
    return {
        "remaining_ratio": round(report.remaining_ratio, 6),
        "source": report.source,
        "level": report.level,
        "gpu_ready": report.gpu_ready,
        "gpu_load": round(report.gpu_load, 4),
        "gpu_probed": report.gpu_probed,
        "breaker": report.breaker,
        "gpu_fails": report.gpu_fails,
        "route": report.route,
        "reason": report.reason,
        "actions": [f"{a}:{r}" for a, r in report.actions],
        "error": report.error,
        "elapsed_seconds": round(report.elapsed_seconds, 3),
    }


def _evolution_summary(report: EvolutionReport) -> dict:
    """进化报告 -> 可 JSON 化摘要

    A/B 双指标照抄哨兵值(-1.0 = 不可判定)而不四舍五入成 0: 面板与运维
    必须能区分"真的 0 分"与"根本没评出来", 后者在闸门口径下一律不通过
    (§4 阶段三验收标准 3 + §5 风险 4)。
    """
    ab = report.ab
    return {
        "total": report.total,
        "sampled": report.sampled,
        "synthetic_excluded": report.synthetic_excluded,
        "labeled": report.labeled,
        "positives": report.positives,
        "label_errors": report.label_errors,
        "general_required": report.general_required,
        "general_padded": report.general_padded,
        "train_result": report.train_result,
        "candidate_version": report.candidate_version,
        "baseline_version": report.baseline_version,
        "promoted_version": report.promoted_version,
        "ab_traffic_ratio": round(ab.traffic_ratio, 4) if ab else None,
        "ab_evaluated": ab.evaluated if ab else None,
        "ab_passed": ab.passed if ab else None,
        "ab_recall": {
            "baseline": ab.baseline.recall if ab and ab.baseline else None,
            "candidate": ab.candidate.recall if ab and ab.candidate else None,
        },
        "ab_diversity": {
            "baseline": (ab.baseline.diversity
                         if ab and ab.baseline else None),
            "candidate": (ab.candidate.diversity
                          if ab and ab.candidate else None),
        },
        "reasons": list(report.reasons),
        "error": report.error,
        "elapsed_seconds": round(report.elapsed_seconds, 3),
    }


def _run_sync_cycle() -> dict:
    """同步跑三个 Agent 的一轮体检(在线程里执行, 勿堵事件循环)

    ★ 三个 run_cycle 都是同步阻塞实现(纯 CPU 计算 + 可能的阻塞回调),
      必须整体走 asyncio.to_thread —— 直接 await 会把教师标注的网络往返
      和 LoRA 微调请求压在事件循环上, 拖垮整个 FastAPI 进程。
    """
    quality = get_quality_agent().run_cycle()
    orch = get_resource_agent().run_cycle()
    evo = get_evolution_agent().run_cycle()
    return {
        "scanned_at": datetime.now(UTC).isoformat(),
        "quality": _quality_summary(quality),
        "orchestrator": _orch_summary(orch),
        "evolution": _evolution_summary(evo),
    }


async def run_agent_cycle() -> dict:
    """执行一轮 Agent 体检(可独立调用, 便于测试与手动触发)

    纯 CPU 的 k-means 扫描走 asyncio.to_thread: 赋值代价是
    行数 × 簇数 × 维度 次乘加, 直接 await 会堵住整个事件循环。
    """
    global _last_cycle
    summary = await asyncio.to_thread(_run_sync_cycle)
    _last_cycle = summary
    q = summary["quality"]
    o = summary["orchestrator"]
    e = summary["evolution"]
    logger.info(
        "vectordb_agent_cycle_done scanned=%s findings=%s q_err=%s "
        "remaining=%.4f source=%s level=%s breaker=%s route=%s "
        "actions=%s o_err=%s "
        "evo_sampled=%s positives=%s candidate=%s ab_passed=%s "
        "promoted=%s evo_reasons=%s e_err=%s elapsed=%.3fs",
        q["scanned"], q["findings"] or "-", q["error"] or "-",
        o["remaining_ratio"], o["source"], o["level"], o["breaker"],
        o["route"] or "-", ",".join(o["actions"]) or "-",
        o["error"] or "-",
        e["sampled"], e["positives"], e["candidate_version"] or "-",
        e["ab_passed"], e["promoted_version"] or "-",
        ",".join(e["reasons"]) or "-", e["error"] or "-",
        q["elapsed_seconds"] + o["elapsed_seconds"] + e["elapsed_seconds"])
    return summary


def last_cycle() -> dict:
    """最近一轮体检结果(内存缓存; 空 = 未跑过)"""
    return _last_cycle


async def _loop() -> None:
    """后台循环: 启动即首轮, 之后按 interval 周期体检"""
    interval = interval_seconds()
    logger.info("vectordb_agent_scheduler started interval=%ss", interval)
    while True:
        try:
            # 81号 HRM 批任务闸门(off/shadow 恒放行; 暂缓则跳过本轮)
            from services.hrm81_service import run_gated
            await run_gated(MODULE_ID, run_agent_cycle)
        except Exception as exc:  # 单轮异常不退出循环(Agent 已自吞, 双保险)
            logger.warning("向量库 Agent 体检异常(继续运行): %s", exc)
        await asyncio.sleep(interval)


def start_scheduler() -> bool:
    """启动后台体检循环(幂等; VECTORDB_AGENT_AUTO=off 返回 False)"""
    global _task
    if not scheduler_enabled():
        logger.info("vectordb_agent_scheduler disabled "
                    "(VECTORDB_AGENT_AUTO=off)")
        return False
    if _task is not None and not _task.done():
        return True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("vectordb_agent_scheduler 启动失败: 无运行中事件循环")
        return False
    _task = loop.create_task(_loop())
    return True


def stop_scheduler() -> None:
    """停止后台体检循环(shutdown / 测试清理用; 幂等)"""
    global _task
    if _task is not None:
        _task.cancel()
    _task = None


def scheduler_running() -> bool:
    """循环是否在运行(测试/监控用)"""
    return _task is not None and not _task.done()
