"""Planner Agent 规划：只产出标准化工单 JSON + 策略路由 + 审计留痕，自身不执行。

路由结果：
  L0 → 仅建议通知（生产初始全动作 L0 即此路径）；
  L1 → 审批工单通知，人工 approve/reject（本地 CLI 回调，见开发文档偏差说明）；
  L2 → 交 Executor 执行。
"""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

import db
from app import executor_agent, sensor_agent
from notify import client as notify_client
from policy import engine

log = logging.getLogger("pg_agent.planner")


def build_runbook(issue: dict) -> dict:
    return {
        "runbook_id": uuid.uuid4().hex,
        "action_key": issue["action_key"],
        "confidence": int(issue.get("confidence", 0)),
        "diagnosis": issue.get("diagnosis", ""),
        "suggestion": issue.get("suggestion", ""),
        "params": issue.get("params", {}),
        "evidence": issue.get("evidence", {}),
        "created_ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def plan_issue(issue: dict) -> dict:
    action_key = issue.get("action_key")
    if not action_key:
        return {"routed": False, "reason": "无候选动作，仅记录诊断"}
    registry = engine.load_registry()
    meta = registry["actions"].get(action_key)
    runbook = build_runbook(issue)
    from config import CFG
    decision = engine.evaluate(
        action_key=action_key,
        confidence=runbook["confidence"],
        ts=runbook["created_ts"],
        recent_fail_count=db.recent_fail_count(action_key, CFG.CIRCUIT_WINDOW_MIN),
        is_maintain_override=bool(issue.get("is_maintain_override")),
        resource_ok=sensor_agent.resource_ok(sensor_agent.latest_metrics()),
        emergency_lock=db.emergency_lock_enabled(),
        registry=registry,
        policy=engine.policy_from_cfg(CFG),
    )
    route = decision["route"]
    audit_id = db.audit_insert(
        action_key, (meta or {}).get("action_name", action_key),
        (meta or {}).get("risk", "black"), (meta or {}).get("max_autonomy", "L0"),
        runbook["confidence"], {**runbook, "route": route,
                                "route_reason": decision["route_reason"],
                                "checks": decision["checks"]}, route)
    runbook["route"] = route
    runbook["route_reason"] = decision["route_reason"]
    log.info("工单 audit#%s %s → %s (%s)", audit_id, action_key, route, decision["route_reason"])

    if route == "L0":
        notify_client.send(
            "L0_ADVICE", f"[L0建议] {issue.get('title', action_key)}",
            f"### {issue.get('title', action_key)}\n\n- 诊断：{issue.get('diagnosis', '')[:300]}\n"
            f"- 建议：{issue.get('suggestion', '')}\n- 路由：L0（{decision['route_reason']}）\n"
            f"- 工单：audit#{audit_id}（仅建议，不执行）",
            runbook_id=runbook["runbook_id"])
        return {"routed": True, "route": route, "audit_id": audit_id}
    if route == "L1":
        notify_client.send(
            "L1_TICKET", f"[L1待审批] {issue.get('title', action_key)}",
            f"### L1 审批工单 audit#{audit_id}\n\n- 动作：{action_key}\n"
            f"- 置信分：{runbook['confidence']}\n- 参数：{runbook['params']}\n"
            f"- 路由原因：{decision['route_reason']}\n\n"
            f"批准：`python main.py approve {audit_id} --operator <姓名>`\n"
            f"驳回：`python main.py reject {audit_id} --operator <姓名> --reason <原因>`",
            runbook_id=runbook["runbook_id"])
        return {"routed": True, "route": route, "audit_id": audit_id}
    # L2：交执行层
    result = executor_agent.execute_runbook(audit_id)
    return {"routed": True, "route": route, "audit_id": audit_id, "execute": result}


def plan_all(analysis: dict) -> list[dict]:
    return [plan_issue(i) for i in analysis.get("issues", [])]


def approve(audit_id: int, operator: str) -> dict:
    """人工批准 L1 工单并触发执行（审批回调本地 CLI 形态）。"""
    rows = db.query("SELECT route_result, human_decision, execute_result FROM ops_audit WHERE id=%s",
                    (audit_id,))
    if not rows:
        raise ValueError("工单不存在")
    a = rows[0]
    if a["route_result"] != "L1":
        raise ValueError(f"仅 L1 工单可审批，当前 route={a['route_result']}")
    if a["human_decision"] != "none":
        return {"code": 0, "message": f"已处理过({a['human_decision']})，幂等跳过"}
    db.audit_update(audit_id, human_decision="approve", tags={"approved_by": operator})
    log.info("L1工单 audit#%s 批准 operator=%s", audit_id, db.mask(operator))
    return executor_agent.execute_runbook(audit_id, approved_by=operator)


def reject(audit_id: int, operator: str, reason: str) -> dict:
    rows = db.query("SELECT route_result, human_decision FROM ops_audit WHERE id=%s", (audit_id,))
    if not rows:
        raise ValueError("工单不存在")
    if rows[0]["route_result"] != "L1":
        raise ValueError("仅 L1 工单可审批")
    if rows[0]["human_decision"] != "none":
        return {"code": 0, "message": "已处理过，幂等跳过"}
    db.audit_update(audit_id, human_decision="reject", reject_reason=reason,
                    execute_result="skip", tags={"rejected_by": operator})
    log.info("L1工单 audit#%s 驳回 operator=%s", audit_id, db.mask(operator))
    return {"code": 0, "message": "已驳回"}