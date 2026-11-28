# -*- coding: utf-8 -*-
"""小规模验证沙箱 (P2-12, 方案 §4.4 沙箱约束 + §九-12)。

约束落地:
  - 固定种子集 + 固定评测子集, 且**评测子集必须与决策用全量集分离**(防过拟合虚高)
  - 1.5 倍预算熔断: 墙钟超 budget_seconds×1.5 强制中止并记 BUDGET_BREACH(防无界搜索)
  - 输出统一 RunManifest(配置快照/代码commit/种子/指标原始序列/失败日志)
算力熔断的「日动作数/冷却」复用哨兵常量(方案 §3.2 L4), 不另造。
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Callable

BREAKER_MULTIPLE = 1.5
# 哨兵既有熔断闸(gpu_sentinel GLOBAL_DEFAULTS), 沙箱对齐复用
SENTINEL_MAX_ACTIONS_PER_DAY = 8
SENTINEL_WAKE_GIVEUP_COOLDOWN_MIN = 120


@dataclass
class SandboxSpec:
    change_id: str
    seeds: list[int]
    eval_subset_ids: list[str]           # 沙箱固定评测子集
    decision_eval_ids: list[str]         # 决策用全量集(G1/G2 消费)
    budget_seconds: float
    config_snapshot: dict = field(default_factory=dict)
    code_commit: str = ""

    def validate(self) -> None:
        if not self.seeds:
            raise ValueError("沙箱必须固定种子集(空种子=不可复现)")
        overlap = set(self.eval_subset_ids) & set(self.decision_eval_ids)
        if overlap:
            raise ValueError("评测子集与决策集必须分离, 重叠: %s" % sorted(overlap)[:5])


@dataclass
class RunManifest:
    change_id: str
    ok: bool
    breaker_tripped: bool
    elapsed_seconds: float
    budget_seconds: float
    seeds: list[int]
    metrics: dict = field(default_factory=dict)
    failure_log: str = ""
    failure_code: str = "-"
    produced_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


def run_in_sandbox(spec: SandboxSpec, fn: Callable[[SandboxSpec], dict],
                   breaker_multiple: float = BREAKER_MULTIPLE) -> RunManifest:
    """执行 fn(spec) → dict 指标。墙钟熔断: 超 budget×multiple 强制失败。

    fn 应当短轮询可中断; 不可中断的长阻塞由本函数的墙钟判定在返回后仍如实记
    breaker_tripped(诚实口径: 熔断以事实耗时为准, 不伪造"及时中止")。
    """
    spec.validate()
    deadline = spec.budget_seconds * breaker_multiple
    t0 = time.monotonic()
    try:
        metrics = fn(spec)
        elapsed = time.monotonic() - t0
        tripped = elapsed > deadline
        return RunManifest(
            change_id=spec.change_id, ok=not tripped, breaker_tripped=tripped,
            elapsed_seconds=round(elapsed, 4), budget_seconds=spec.budget_seconds,
            seeds=list(spec.seeds), metrics=metrics or {},
            failure_code="BUDGET_BREACH" if tripped else "-",
            failure_log=("elapsed %.1fs > budget %.1fs×%.1f" %
                         (elapsed, spec.budget_seconds, breaker_multiple)) if tripped else "")
    except Exception as exc:  # 沙箱职责: 任何异常都结构化落 Manifest, 不向调用方裸抛
        elapsed = time.monotonic() - t0
        return RunManifest(
            change_id=spec.change_id, ok=False,
            breaker_tripped=elapsed > deadline,
            elapsed_seconds=round(elapsed, 4), budget_seconds=spec.budget_seconds,
            seeds=list(spec.seeds), failure_log=str(exc)[:500],
            failure_code="BUDGET_BREACH" if elapsed > deadline else "ENV_BROKEN")
