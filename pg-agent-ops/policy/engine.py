"""确定性策略引擎：1:1 实现 policy/rules.rego（契约 §8.2）语义。

判定优先级（§4.3，前序命中即终止）：
  紧急锁 > 未注册动作(fail-closed) > 黑名单 > 动作静态上限 > 置信分
  > 维护窗口/业务高峰 > 熔断 > 资源水位。

相对 rego 原文的两处显式加固（开发文档已记录偏差）：
  1. max_autonomy 作为硬上限：allow_l2=true 但上限 L1 的动作绝不路由 L2
     （rego 原文 action_support_l2 只看 allow_l2，存在越上限漏洞）。
  2. 新增资源水位判定项（§4.3 第七因子）：cpu/mem 超限把 L2 降级 L1。
时间窗口按 POLICY_UTC_OFFSET_HOURS（默认 +8 北京时间）换算小时，
输入 ts 统一 UTC ISO Z（§8.4），避免服务器时区漂移。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

ACTIONS_FILE = Path(__file__).resolve().parent / "actions.json"

DEFAULT_POLICY = {
    "l1_confidence_min": 70,
    "l2_confidence_min": 80,
    "peak_hour_start": 20,
    "peak_hour_end": 23,
    "maintain_hour_start": 2,
    "maintain_hour_end": 4,
    "max_consec_fail": 2,
    "utc_offset_hours": 8,
}


def load_registry(path: Path | None = None) -> dict:
    p = path or ACTIONS_FILE
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def policy_from_cfg(cfg) -> dict:
    return {
        "l1_confidence_min": cfg.L1_CONFIDENCE_MIN,
        "l2_confidence_min": cfg.L2_CONFIDENCE_MIN,
        "peak_hour_start": cfg.PEAK_HOUR_START,
        "peak_hour_end": cfg.PEAK_HOUR_END,
        "maintain_hour_start": cfg.MAINTAIN_HOUR_START,
        "maintain_hour_end": cfg.MAINTAIN_HOUR_END,
        "max_consec_fail": cfg.MAX_CONSEC_FAIL,
        "utc_offset_hours": cfg.POLICY_UTC_OFFSET_HOURS,
    }


def _local_hour(ts: str | None, offset_hours: int) -> int:
    if ts:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
    else:
        dt = datetime.now(UTC)
    return dt.astimezone(timezone(timedelta(hours=offset_hours))).hour


def evaluate(action_key: str, confidence: int, ts: str | None = None,
             recent_fail_count: int = 0, is_maintain_override: bool = False,
             resource_ok: bool = True, emergency_lock: bool = False,
             registry: dict | None = None, policy: dict | None = None) -> dict:
    """返回 {route, route_reason, meta, checks}。纯函数，不执行任何动作。"""
    reg = registry if registry is not None else load_registry()
    pol = {**DEFAULT_POLICY, **(policy or {})}
    actions = reg.get("actions", reg)

    hour = _local_hour(ts, pol["utc_offset_hours"])
    is_peak = pol["peak_hour_start"] <= hour < pol["peak_hour_end"]
    is_maintain = pol["maintain_hour_start"] <= hour < pol["maintain_hour_end"]
    time_ok = is_maintain or bool(is_maintain_override)
    tripped = recent_fail_count >= pol["max_consec_fail"]
    conf_ok_l2 = confidence >= pol["l2_confidence_min"]
    conf_ok_l1 = confidence >= pol["l1_confidence_min"]

    meta = actions.get(action_key)
    checks = {
        "emergency_lock": bool(emergency_lock),
        "is_peak_window": is_peak,
        "is_maintain_window": is_maintain,
        "is_circuit_tripped": tripped,
        "conf_ok_l2": conf_ok_l2,
        "conf_ok_l1": conf_ok_l1,
        "resource_ok": bool(resource_ok),
        "local_hour": hour,
    }

    def out(route: str, reason: str) -> dict:
        return {"route": route, "route_reason": reason, "meta": meta, "checks": checks}

    # 1. 全局紧急锁：最高优先级
    if emergency_lock:
        return out("L0", "全局紧急锁开启，强制 L0 仅建议")
    # 2. 未注册动作：fail-closed
    if meta is None:
        return out("L0", "动作未注册，禁止进入执行通道(fail-closed)")
    # 3. 黑名单
    if meta.get("risk") == "black":
        return out("L0", "黑名单高危动作，禁止执行")
    upper = meta.get("max_autonomy", "L0")
    # 4. 静态上限 L0：无论置信多高只建议
    if upper == "L0":
        return out("L0", "动作自治上限为 L0（未评审升档），仅建议不执行")
    # 5. L2 资格：上限 L2 且动作类型允许
    if upper == "L2" and meta.get("allow_l2") is True:
        if conf_ok_l2:
            if tripped:
                return out("L1", "近期连续执行失败，熔断降级 L1 人工审批")
            if is_peak:
                return out("L1", "业务高峰窗口，降级 L1 人工审批")
            if not time_ok:
                return out("L1", "可 L2 动作，但不在维护窗口，降级 L1 人工审批")
            if not resource_ok:
                return out("L1", "CPU/内存水位超限，重型动作降级 L1 人工审批")
            return out("L2", "全部校验通过：低风险、置信达标、维护窗口内、无熔断，L2 自动执行")
        if conf_ok_l1:
            return out("L1", "置信分介于 L1 与 L2 阈值之间，降级 L1 人工审批")
        return out("L0", "置信过低，仅作 L0 参考建议，不生成工单")
    # 6. 上限 L1（含 allow_l2 但尚未升到 L2 的动作）
    if upper in ("L1", "L2"):
        if conf_ok_l1:
            return out("L1", "动作上限 L1，置信达标，进入 L1 人工审批工单")
        return out("L0", "置信过低，仅作 L0 参考建议，不生成工单")
    return out("L0", "不满足任何自治条件，仅 L0 建议")