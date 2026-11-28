# -*- coding: utf-8 -*-
"""G4 分档灰度控制器 (P3-15, 方案 §4.5 G4 + §7.2 审批位②)。

规则(蓝图逐字): 分档 1% → 5% → 20% → 100%, 每档驻留 ≥24 小时, 任一红线越界即自动回滚;
人工只批准「首次进入 1%」与「进入 100%」两个节点 —— 审批位②**保持人工, 不可自动**。

纯状态机(时钟注入), 路由执行面(tier 流量配比)由回调承载; 审计轨迹全留痕。
"""
from __future__ import annotations

from dataclasses import dataclass, field

STAGES = (0.01, 0.05, 0.20, 1.00)
MIN_DWELL_HOURS = 24.0

# 红线指标口径(方案 §4.5): 吞吐/时延/显存/成本/成功率/稳定性
REDLINE_METRICS = ("throughput", "p99_latency", "peak_vram", "cost", "success_rate", "error_rate")


@dataclass
class CanaryState:
    change_id: str
    stage_index: int = -1               # -1 = 未进入灰度
    stage_entered_hours: float = 0.0    # 进入当前档的时刻(注入时钟, 小时数)
    rolled_back: bool = False
    rolled_back_reason: str = ""
    awaiting: str = ""                  # "" | enter_first_1p | enter_100p
    audit: list[str] = field(default_factory=list)
    approved_first_1p: bool = False
    approved_100p: bool = False

    @property
    def traffic_share(self) -> float:
        return 0.0 if self.stage_index < 0 else STAGES[self.stage_index]

    def _log(self, now_h: float, msg: str) -> None:
        self.audit.append("t=%.1fh %s" % (now_h, msg))


def _redline_breached(redlines: dict[str, float]) -> str | None:
    """红线一票否决; 只认已申报指标, 未申报不判(口径如实)。"""
    if "error_rate" in redlines and redlines["error_rate"] > 0.02:
        return "error_rate=%.4f>2%%" % redlines["error_rate"]
    if "success_rate" in redlines and redlines["success_rate"] < 0.98:
        return "success_rate=%.4f<98%%" % redlines["success_rate"]
    if "p99_latency" in redlines and redlines["p99_latency"] > 1.5:
        return "p99=%.2fs>1.5s" % redlines["p99_latency"]
    if "peak_vram" in redlines and redlines["peak_vram"] > 0.95:
        return "vram=%.0f%%>95%%" % (redlines["peak_vram"] * 100)
    if "cost" in redlines and redlines["cost"] > 1.2:
        return "cost_ratio=%.2f>1.2x" % redlines["cost"]
    if "throughput" in redlines and redlines["throughput"] < 0.9:
        return "throughput_ratio=%.2f<0.9x" % redlines["throughput"]
    return None


def advance(state: CanaryState, now_h: float, redlines: dict[str, float] | None = None) -> CanaryState:
    """推进一次: 红线检查 → 驻留判定 → 分档推进(两个人工闸位 fail-closed)。"""
    redlines = redlines or {}
    breach = _redline_breached(redlines)
    if breach and not state.rolled_back:
        state.rolled_back = True
        state.rolled_back_reason = breach
        state.stage_index = -1
        state.awaiting = ""
        state._log(now_h, "ROLLBACK: 红线越界 %s" % breach)
        return state

    if state.rolled_back:
        return state                                   # 回滚后为终态, 需人工重启新轮

    if state.stage_index < 0:
        if not state.approved_first_1p:
            state.awaiting = "enter_first_1p"
            state._log(now_h, "AWAITING 人工批准: 首次进入 1%")
            return state
        state.awaiting = ""
        state.stage_index = 0
        state.stage_entered_hours = now_h
        state._log(now_h, "ENTER stage 1%% (人工已批)")
        return state

    dwell = now_h - state.stage_entered_hours
    if dwell < MIN_DWELL_HOURS:
        return state                                   # 驻留不足, 原地不动

    if state.stage_index >= len(STAGES) - 1:
        state._log(now_h, "AT 100%% (灰度完成)")
        return state

    nxt = state.stage_index + 1
    if STAGES[nxt] >= 1.0 and not state.approved_100p:
        state.awaiting = "enter_100p"
        state._log(now_h, "AWAITING 人工批准: 进入 100%% (审批位②, 不可自动)")
        return state
    state.awaiting = ""
    state.stage_index = nxt
    state.stage_entered_hours = now_h
    state._log(now_h, "ENTER stage %d%%" % (STAGES[nxt] * 100))
    return state


def approve(state: CanaryState, which: str) -> CanaryState:
    """人工闸位①首进1% / ②进100% 的显式批准记录。"""
    if which == "enter_first_1p":
        state.approved_first_1p = True
        state._log(0.0, "HUMAN-APPROVED enter_first_1p")
    elif which == "enter_100p":
        state.approved_100p = True
        state._log(0.0, "HUMAN-APPROVED enter_100p")
    else:
        raise ValueError("未知审批位: %s" % which)
    return state
