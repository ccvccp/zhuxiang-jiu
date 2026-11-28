"""资源调度与熔断 Agent(设计文档 §2.3 Resource Orchestrator Agent)

职责(§2.3 原文):在用户体验、成本和套餐额度之间寻找最优解。
落地面就两件:
    ① 把 quota_probe 的 probe 回调真正接线, 产出决策树第 1 步的输入 ——
       §4 阶段二交付物「路由策略能根据额度动态调整」的接线点
    ② GPU 轨熔断, 防"GPU 挂了还每请求都先撞一次 GPU 再降级"拖垮 P95
       (§4 阶段一验收标准 2 要求劣化 < 200ms)

★ 硬约束(全包纪律, 见 agents/__init__.py; 阶段一"纯代码, 不涉及远端开机"):
    本模块绝不 import core.compute.autodl_pool, 绝不调用 acquire() ——
    那会真实开机并产生按量计费。GPU 就绪度由注入的 gpu_probe 只读探测;
    开机请求由注入的 gpu_supply 回调落地, 未注入时只埋 result=noop 并告警。
    回调抛异常一律自吞并埋 result=error。

★ 只有 GPU 侧熔断, 刻意不做 ALI 侧熔断:
    ALI 轨是决策树的终极兜底(第 4 步), 把它熔断成 FORCE_GPU 会在 GPU 也
    不可用时造成双轨全瘫 —— 比慢一点糟得多。反过来"ALI 连败就优先 GPU"
    也无需额外机制: gpu.ready 时决策树第 3 步本来就排在 ALI 之前。
    ALI 双轨全败由 smart_router 自己打 vectordb_embed_all_tracks_failed。

★ 熔断态只有 closed / open 两档, 不做 half-open:
    半开态在这里没有行为差异 —— GPU 就绪度由 gpu_probe 每轮判定, 冷却期
    满即恢复并清零计数, 不需要额外的"试探请求"。

★ observe() 会被每次 embed 调用(它是 SmartRouter 的 state), 故:
    - probe / gpu_probe 必须是轻量只读探测, 不得是慢网络调用
    - 重探测交给 run_cycle()(调度器周期性预热), observe 内的 TTL 刷新
      只是兜底; VECTORDB_ORCH_TTL_SECONDS 上限 TTL_MAX_SECONDS, 保证
      额度告警最多滞后 1 小时(§5 风险1)
    - 熔断覆写每轮生效, 不受 TTL 影响(否则冷却期内还会继续撞 GPU)

fail-open 纪律(与 smart_router / quota_probe 一致):
    额度无法判定 -> unknown=True, 不请求开机(监控抖动不得导致烧钱)
    GPU 探测缺失 -> GpuState() 默认 ready=False/load=1.0(满载), 绝不会被
                    决策树第 3 步误判为"空闲可用"

用法(调度器侧; core 层不含任何定时器):
    orch = get_orchestrator(probe=ali_quota_probe,
                            gpu_probe=lambda: probe_autodl_gpu(),
                            gpu_supply=lambda level: pool.acquire())
    orch.bind_router()          # 接管全局 SmartRouter 的 state
    report = orch.run_cycle()   # 周期体检
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from core.metrics import vectordb_agent_action_total, vectordb_agent_runs_total
from core.vectordb.quota_probe import (LEVEL_CRITICAL, LEVEL_OK, LEVEL_WARN,
                                       SOURCE_DISABLED, ProbeFn, QuotaReading,
                                       read_quota)
from core.vectordb.smart_router import (GPU_ROUTES, EmbedFn, GpuState,
                                        QueryProfile, RouteDecision,
                                        RouterState, SmartRouter, get_router,
                                        reset_router)

logger = logging.getLogger("vectordb")

# === 可调参数 env 锚点(见 backend/.env.example VECTORDB_ORCH_* 段) ===
TTL_ENV = "VECTORDB_ORCH_TTL_SECONDS"
BREAKER_FAILS_ENV = "VECTORDB_ORCH_BREAKER_FAILS"
BREAKER_COOLDOWN_ENV = "VECTORDB_ORCH_BREAKER_COOLDOWN_SECONDS"

DEFAULT_TTL_SECONDS = 60.0        # observe 的探测结果缓存时长
DEFAULT_BREAKER_FAILS = 3         # GPU 轨连败几次即熔断
DEFAULT_BREAKER_COOLDOWN = 300.0  # 熔断冷却期(秒)

TTL_MAX_SECONDS = 3600.0          # 额度告警最多滞后 1 小时(§5 风险1)
BREAKER_FAILS_MAX = 100           # 防误配成天文数字导致熔断永不生效

AGENT_NAME = "orchestrator"

# vectordb_agent_action_total 的 action 标签词表(observe/supply/breaker)
ACT_OBSERVE = "observe"           # 一次真实的额度 + GPU 探测
ACT_SUPPLY = "supply"             # §5 风险1「逐步切换至 GPU」的开机请求
ACT_BREAKER = "breaker"           # 熔断态迁移(result = 迁移后的态)

# result 标签词表(与 quality_agent 同口径, 刻意不跨模块 import 私有常量)
RESULT_OK = "ok"                  # 探测成功且额度可判定
RESULT_UNKNOWN = "unknown"        # 额度无法判定(fail-open, 不开机)
RESULT_NOOP = "noop"              # 未注入回调(只告警不落地)
RESULT_ERROR = "error"            # 回调/探测抛异常(已自吞)
RESULT_EMPTY = "empty"            # 本轮无需处置(GPU 已就绪)

BREAKER_CLOSED = "closed"
BREAKER_OPEN = "open"

# 触发 GPU 供给请求的额度级别(level=ok 时刻意不计数, 免淹没真信号)
SUPPLY_LEVELS = (LEVEL_WARN, LEVEL_CRITICAL)

# 探针签名: 返回 GpuState; None = 本次采不到(约定信号, 同 quota_probe)
GpuProbeFn = Callable[[], "GpuState | None"]
# 供给回调签名: 入参为额度级别("warn"/"critical"), 由调用方决定是否开机
GpuSupplyFn = Callable[[str], None]


def _env_float(key: str, default: float) -> float:
    """读 float 型 env(空/非法 -> 默认值并告警, 不抛异常)

    与 smart_router._env_float / quota_probe._env_num 同纪律; 刻意不跨
    模块复用私有函数, 以保持各模块依赖面最小(AST 白名单闸门要求)。
    """
    raw = (os.environ.get(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("vectordb_orch_bad_env %s=%r(用默认 %s)",
                       key, raw, default)
        return default


def _env_int(key: str, default: int) -> int:
    """读 int 型 env(空/非法 -> 默认值并告警, 不抛异常)"""
    raw = (os.environ.get(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("vectordb_orch_bad_env %s=%r(用默认 %s)",
                       key, raw, default)
        return default


@dataclass(frozen=True)
class OrchestratorConfig:
    """一轮决策所用的可调参数(config_from_env 每轮重读, 改 env 即生效)"""

    ttl_seconds: float = DEFAULT_TTL_SECONDS
    breaker_fails: int = DEFAULT_BREAKER_FAILS
    breaker_cooldown: float = DEFAULT_BREAKER_COOLDOWN


def config_from_env() -> OrchestratorConfig:
    """从 env 读配置并夹到安全区间(误配不得导致忙循环或熔断失效)"""
    return OrchestratorConfig(
        ttl_seconds=min(max(_env_float(TTL_ENV, DEFAULT_TTL_SECONDS), 0.0),
                        TTL_MAX_SECONDS),
        breaker_fails=min(max(_env_int(BREAKER_FAILS_ENV,
                                      DEFAULT_BREAKER_FAILS), 1),
                          BREAKER_FAILS_MAX),
        breaker_cooldown=max(_env_float(BREAKER_COOLDOWN_ENV,
                                        DEFAULT_BREAKER_COOLDOWN), 0.0),
    )


@dataclass(frozen=True)
class OrchestratorReport:
    """一轮体检的完整结论(纯数据, 可直接给 API / 测试断言)"""

    remaining_ratio: float = 1.0   # 剩余额度 0~1
    source: str = SOURCE_DISABLED  # probe / local / unknown / disabled
    level: str = LEVEL_OK          # ok / warn / critical
    unknown: bool = False
    used: int = -1                 # 本地口径本月已用批次(probe 源为 -1)
    total: int = -1
    gpu_ready: bool = False        # ★ 熔断覆写后的有效值, 不是探针原值
    gpu_load: float = 1.0
    gpu_probed: bool = False       # gpu_probe 是否接线(区分"没接"与"接了说不可用")
    breaker: str = BREAKER_CLOSED
    gpu_fails: int = 0
    route: str = ""                # 本轮路由自检出口
    reason: str = ""
    actions: tuple[tuple[str, str], ...] = ()
    error: str = ""
    elapsed_seconds: float = 0.0


def _bump_action(action: str, result: str) -> tuple[str, str]:
    vectordb_agent_action_total.inc({"action": action, "result": result})
    return (action, result)


# ---------------------------------------------------------------- Agent


class ResourceOrchestrator:
    """资源调度与熔断 Agent(§2.3)

    Args:
        probe:      阿里套餐真值探针(签名见 quota_probe.ProbeFn), 返回
                    剩余比例 0~1 或 None; 未注入则退化为本地批次推算
        gpu_probe:  GPU 就绪度只读探测; 未注入则 GPU 恒视为不可用
        gpu_supply: 开机请求回调(入参 = 额度级别); 未注入则只告警不落地
        config:     固定配置(不传则每轮 config_from_env() 重读)
    """

    agent = AGENT_NAME

    def __init__(self, *, probe: ProbeFn | None = None,
                 gpu_probe: GpuProbeFn | None = None,
                 gpu_supply: GpuSupplyFn | None = None,
                 config: OrchestratorConfig | None = None):
        self._probe = probe
        self._gpu_probe = gpu_probe
        self._gpu_supply = gpu_supply
        self._config = config
        self._lock = threading.Lock()
        self._reading = QuotaReading()
        self._gpu = GpuState()
        self._cached_at = -1.0     # monotonic; -1 = 从未采集(首轮必刷)
        self._gpu_fails = 0
        self._breaker = BREAKER_CLOSED
        self._opened_at = 0.0

    def resolve_config(self) -> OrchestratorConfig:
        return self._config or config_from_env()

    # ---------------- 状态产出(给 SmartRouter 当 state) ----------------

    def observe(self) -> RouterState:
        """产出 smart_router.decide_route 的 current_state

        ★ 每次 embed 都会调到这里, 故探测结果按 TTL 缓存; 熔断覆写
          每轮生效, 不吃缓存。刷新时才埋 observe 计数(否则该计数
          ≈ embed 次数, 失去信息量)。
        """
        cfg = self.resolve_config()
        now = time.monotonic()
        with self._lock:
            if (now - self._cached_at) >= cfg.ttl_seconds:
                _bump_action(ACT_OBSERVE, self._refresh_locked(now))
            gpu = self._effective_gpu_locked(now, cfg)
            return RouterState(quota=self._reading.to_state(), gpu=gpu)

    def _refresh_locked(self, now: float, *,
                        month: str | None = None) -> str:
        """真实探测一次额度 + GPU(须在持锁下调用), 返回 result 标签"""
        try:
            self._reading = read_quota(self._probe, month=month)
        except Exception as exc:  # 额度采集崩了也不能拖垮检索链路
            logger.warning("vectordb_orch_quota_error %s: %s",
                           type(exc).__name__, exc)
            return RESULT_ERROR
        self._gpu = self._probe_gpu_locked()
        self._cached_at = now
        return RESULT_UNKNOWN if self._reading.unknown else RESULT_OK

    def _probe_gpu_locked(self) -> GpuState:
        """探 GPU 就绪度; 未注入/返回 None/类型不符/抛异常 -> 默认值

        默认 GpuState(ready=False, load=1.0) 即"满载不可用" —— 探测数据
        缺失时绝不会被决策树第 3 步误判为空闲(smart_router 同款纪律)。
        """
        if self._gpu_probe is None:
            return GpuState()
        try:
            state = self._gpu_probe()
        except Exception as exc:  # 探测器故障按"GPU 不可用"处理, 不冒泡
            logger.warning("vectordb_orch_gpu_probe_error %s: %s",
                           type(exc).__name__, exc)
            return GpuState()
        if state is None:
            return GpuState()
        if not isinstance(state, GpuState):
            logger.warning("vectordb_orch_gpu_probe_bad_type %s(按不可用处理)",
                           type(state).__name__)
            return GpuState()
        return state

    def _effective_gpu_locked(self, now: float, cfg: OrchestratorConfig,
                              actions: list[tuple[str, str]] | None = None,
                              ) -> GpuState:
        """按熔断态覆写探测结果(须在持锁下调用)"""
        if self._breaker == BREAKER_OPEN:
            if (now - self._opened_at) < cfg.breaker_cooldown:
                return GpuState()   # 冷却中: 屏蔽 GPU 轨, 全走 ALI 兜底
            self._breaker = BREAKER_CLOSED
            self._gpu_fails = 0
            self._note(actions, ACT_BREAKER, BREAKER_CLOSED)
            logger.info("vectordb_orch_breaker_close(冷却 %.0fs 已满, "
                        "恢复 GPU 轨)", cfg.breaker_cooldown)
        return self._gpu

    # ---------------- 熔断 ----------------

    def record_result(self, route: str, ok: bool) -> str:
        """上报一次轨道执行结果, 返回当前熔断态(由 SmartRouter 调用方回填)

        ★ 只统计 GPU 轨(理由见模块 docstring)。ok=True 立即闭合熔断 ——
          比等冷却期更快恢复零边际成本的本地轨。
        """
        with self._lock:
            if route not in GPU_ROUTES:
                return self._breaker
            if ok:
                self._gpu_fails = 0
                if self._breaker == BREAKER_OPEN:
                    self._breaker = BREAKER_CLOSED
                    _bump_action(ACT_BREAKER, BREAKER_CLOSED)
                    logger.info("vectordb_orch_breaker_close(GPU 轨恢复)")
                return self._breaker

            if self._breaker == BREAKER_OPEN:
                return self._breaker    # 已熔断: 冷却期内不重复告警
            self._gpu_fails += 1
            cfg = self.resolve_config()
            if self._gpu_fails < cfg.breaker_fails:
                return self._breaker
            self._breaker = BREAKER_OPEN
            self._opened_at = time.monotonic()
            _bump_action(ACT_BREAKER, BREAKER_OPEN)
            logger.warning("vectordb_orch_breaker_open gpu_fails=%s "
                           "cooldown=%ss(屏蔽 GPU 轨, 全部走 ALI 兜底)",
                           self._gpu_fails, cfg.breaker_cooldown)
            return self._breaker

    # ---------------- 供给决策(§5 风险1「逐步切换至 GPU」) ----------------

    def _supply(self, report: OrchestratorReport) -> list[tuple[str, str]]:
        """额度告急且 GPU 未就绪时请求开机; 不自己开机(硬约束)

        须在释放锁之后调用 —— gpu_supply 可能是慢网络调用(真实开机),
        持锁执行会把所有 embed 一起卡住。
        """
        if report.level not in SUPPLY_LEVELS:
            return []                 # level=ok 不计数, 免淹没真信号
        if report.gpu_ready:
            logger.info("vectordb_orch_supply_unneeded level=%s(GPU 已就绪)",
                        report.level)
            return [_bump_action(ACT_SUPPLY, RESULT_EMPTY)]
        if self._gpu_supply is None:
            logger.warning("vectordb_orch_supply_noop level=%s remaining=%.4f"
                           "(未注入 gpu_supply 回调, 只告警不开机)",
                           report.level, report.remaining_ratio)
            return [_bump_action(ACT_SUPPLY, RESULT_NOOP)]
        try:
            self._gpu_supply(report.level)
        except Exception as exc:  # 开机失败不能让本轮 Agent 挂掉
            logger.warning("vectordb_orch_supply_error %s: %s",
                           type(exc).__name__, exc)
            return [_bump_action(ACT_SUPPLY, RESULT_ERROR)]
        logger.info("vectordb_orch_supply_ok level=%s remaining=%.4f",
                    report.level, report.remaining_ratio)
        return [_bump_action(ACT_SUPPLY, RESULT_OK)]

    # ---------------- 决策自检 / 接线 ----------------

    def decide(self, query: QueryProfile | None = None) -> RouteDecision:
        """一次路由自检(埋 vectordb_route_total 一次; 不碰全局单例)

        §4 阶段二验收标准 2 的抓手: 额度降到阈值以下时, 出口应从
        ALI_API_FALLBACK 翻转为 FORCE_GPU。
        """
        return SmartRouter(state=self.observe).decide(query)

    def bind_router(self, *, ali_embed: EmbedFn | None = None,
                    gpu_embed: EmbedFn | None = None) -> SmartRouter:
        """接管全局路由单例的 state(smart_router docstring 末段预留的缝)

        ★ 必须重建单例: get_router() 只在首次构造时吃 kwargs, 对已存在
          的单例传 state= 会被静默忽略 —— 那正是"以为接上了其实没接"
          的坑。需要自定义 embedder 的调用方经本方法两个参数传入
          (重建后旧单例上的注入不会保留)。
        """
        reset_router()
        return get_router(state=self.observe, ali_embed=ali_embed,
                          gpu_embed=gpu_embed)

    # ---------------- 周期入口 ----------------

    def run_cycle(self, *, month: str | None = None) -> OrchestratorReport:
        """跑完一轮: 强制刷新探测 -> 供给决策 -> 路由自检

        ★ 绝不抛异常 —— Agent 崩溃只能靠 vectordb_agent_runs_total 的
          result=error 暴露, 不能靠进程存活判断(调度循环因此可以无条件
          继续下一轮)。

        Args:
            month: "YYYYMM" 覆盖额度统计月份(单测与跨月回溯用)
        """
        started = time.perf_counter()
        actions: list[tuple[str, str]] = []
        try:
            cfg = self.resolve_config()
            with self._lock:
                actions.append(
                    _bump_action(ACT_OBSERVE,
                                 self._refresh_locked(time.monotonic(),
                                                      month=month)))
                gpu = self._effective_gpu_locked(time.monotonic(), cfg,
                                                 actions)
                reading = self._reading
                base = OrchestratorReport(
                    remaining_ratio=reading.remaining_ratio,
                    source=reading.source, level=reading.level,
                    unknown=reading.unknown, used=reading.used,
                    total=reading.total,
                    gpu_ready=gpu.ready, gpu_load=gpu.load,
                    gpu_probed=self._gpu_probe is not None,
                    breaker=self._breaker, gpu_fails=self._gpu_fails)
            actions.extend(self._supply(base))
            decided = self.decide()      # 锁外调用(observe 会重新取锁)
            done = replace(base, route=decided.route, reason=decided.reason,
                           actions=tuple(actions),
                           elapsed_seconds=time.perf_counter() - started)
        except Exception as exc:  # Agent 必须自吞: 调度循环不可因单轮失败退出
            vectordb_agent_runs_total.inc({"agent": self.agent,
                                           "result": RESULT_ERROR})
            logger.warning("vectordb_orch_cycle_error %s: %s",
                           type(exc).__name__, exc)
            return OrchestratorReport(
                actions=tuple(actions),
                error=f"{type(exc).__name__}: {exc}",
                elapsed_seconds=time.perf_counter() - started)
        vectordb_agent_runs_total.inc({"agent": self.agent,
                                       "result": RESULT_OK})
        logger.info(
            "vectordb_orch_cycle_done route=%s reason=%s remaining=%.4f "
            "source=%s level=%s gpu_ready=%s gpu_load=%.2f gpu_probed=%s "
            "breaker=%s gpu_fails=%s actions=%s elapsed=%.3fs",
            done.route, done.reason, done.remaining_ratio, done.source,
            done.level, done.gpu_ready, done.gpu_load, done.gpu_probed,
            done.breaker, done.gpu_fails, len(done.actions),
            done.elapsed_seconds)
        return done

    def reset(self) -> None:
        """清空缓存与熔断态(测试隔离用; 指标容器由 reset_metrics 负责)"""
        with self._lock:
            self._reading = QuotaReading()
            self._gpu = GpuState()
            self._cached_at = -1.0
            self._gpu_fails = 0
            self._breaker = BREAKER_CLOSED
            self._opened_at = 0.0

    @staticmethod
    def _note(actions: list[tuple[str, str]] | None, action: str,
              result: str) -> None:
        """埋点 + 可选收集进本轮报告(observe 的缓存刷新路径无报告可收集)"""
        pair = _bump_action(action, result)
        if actions is not None:
            actions.append(pair)


# ---------------------------------------------------------------
# 模块级单例(懒加载; 对齐 store.get_store / smart_router.get_router 惯例)
# ---------------------------------------------------------------
_orchestrator: ResourceOrchestrator | None = None


def get_orchestrator(**kwargs) -> ResourceOrchestrator:
    """取全局编排单例(首次调用时构造; kwargs 见 __init__)

    ★ 熔断计数与额度缓存都是实例级的, 多实例会让熔断态分裂 ——
      生产路径一律走本单例。
    """
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = ResourceOrchestrator(**kwargs)
    return _orchestrator


def reset_orchestrator() -> None:
    """清空单例(测试隔离用)

    连带 reset_router(): 已绑定的 SmartRouter 持有旧实例的 observe,
    不清会留下"看起来接上了其实指向旧 Agent"的幽灵。
    """
    global _orchestrator
    _orchestrator = None
    reset_router()


__all__ = [
    "ACT_BREAKER", "ACT_OBSERVE", "ACT_SUPPLY", "AGENT_NAME",
    "BREAKER_CLOSED", "BREAKER_OPEN", "OrchestratorConfig",
    "OrchestratorReport", "RESULT_EMPTY", "RESULT_ERROR", "RESULT_NOOP",
    "RESULT_OK", "RESULT_UNKNOWN", "ResourceOrchestrator", "SUPPLY_LEVELS",
    "config_from_env", "get_orchestrator", "reset_orchestrator",
]
