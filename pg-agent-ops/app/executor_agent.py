"""Executor Agent 执行：只执行策略路由 L2（或人工批准 L1）的工单。

- 参数白名单校验（类型/必填/枚举/正则/范围），越界拒绝；
- subprocess 参数列表调用 powershell -File（禁 shell=True）；
- 超时强杀；脚本输出末行单行 JSON 判定结果；失败由脚本内建回滚，Executor 复核并记录；
- 执行前二次核验紧急锁（双保险）；幂等：已 success 的工单不重复执行。
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path

import db
from config import BASE_DIR
from notify import client as notify_client
from policy import engine

log = logging.getLogger("pg_agent.executor")

RESULT_KEYS = {"success", "message", "rollback_triggered", "action_key", "timestamp"}


def validate_params(meta: dict, params: dict) -> list[str]:
    """返回错误列表；空列表 = 通过。未知参数一律拒绝（白名单）。"""
    schema = meta.get("params_schema", {})
    errors = []
    for k in params:
        if k not in schema:
            errors.append(f"未知参数: {k}")
    for name, rule in schema.items():
        required = rule.get("required", False)
        if name not in params or params[name] in (None, ""):
            if required:
                errors.append(f"缺少必填参数: {name}")
            continue
        v = params[name]
        t = rule.get("type")
        if t == "int":
            if not isinstance(v, int) or isinstance(v, bool):
                errors.append(f"{name} 必须为整数")
                continue
            if "min" in rule and v < rule["min"]:
                errors.append(f"{name} 低于下限 {rule['min']}")
            if "max" in rule and v > rule["max"]:
                errors.append(f"{name} 高于上限 {rule['max']}")
        elif t == "str":
            if not isinstance(v, str):
                errors.append(f"{name} 必须为字符串")
                continue
            if "enum" in rule and v not in rule["enum"]:
                errors.append(f"{name} 不在白名单 {rule['enum']}")
            if "pattern" in rule and not re.fullmatch(rule["pattern"], v):
                errors.append(f"{name} 不符合格式约束")
        else:
            errors.append(f"{name} 未知类型约束 {t}")
    return errors


def parse_result(stdout: str) -> dict:
    """解析脚本输出末行单行 JSON（§6.3）。缺键/非 JSON 一律判失败（fail-closed）。"""
    lines = [ln.strip() for ln in (stdout or "").strip().splitlines() if ln.strip()]
    if not lines:
        raise ValueError("脚本无输出")
    data = json.loads(lines[-1])
    if not isinstance(data, dict) or not RESULT_KEYS.issubset(data.keys()):
        raise ValueError(f"结果 JSON 缺少必需键: {RESULT_KEYS - set(data)}")
    if not isinstance(data["success"], bool):
        raise ValueError("success 必须为布尔")
    return data


def _script_path(rel: str | None) -> Path:
    if not rel:
        raise ValueError("动作未配置执行脚本")
    p = (BASE_DIR / rel).resolve()
    if not p.is_relative_to(BASE_DIR.resolve()):
        raise ValueError("脚本路径越界")
    if not p.exists():
        raise ValueError(f"脚本不存在: {rel}")
    return p


def run_action(meta: dict, params: dict, timeout_sec: int | None = None) -> dict:
    """调用 PS 动作脚本。返回结果 JSON；异常路径统一转为失败结果。"""
    script = _script_path(meta.get("exec_script"))
    args = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(script)]
    for k, v in sorted(params.items()):
        args += [f"-{k}", str(v)]
    timeout = timeout_sec or int(meta.get("timeout_sec", 300))
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"success": False, "message": f"执行超时(>{timeout}s)被强杀",
                "rollback_triggered": True, "action_key": meta.get("action_name", ""),
                "timestamp": ""}
    if proc.returncode != 0:
        return {"success": False,
                "message": f"脚本 rc={proc.returncode}: {db.mask(proc.stderr[:300])}",
                "rollback_triggered": True, "action_key": "", "timestamp": ""}
    try:
        return parse_result(proc.stdout)
    except (ValueError, json.JSONDecodeError) as e:
        return {"success": False, "message": f"结果解析失败(fail-closed): {e}",
                "rollback_triggered": True, "action_key": "", "timestamp": ""}


def execute_runbook(audit_id: int, approved_by: str | None = None) -> dict:
    """执行一张已路由的工单。L2 直接执行；L1 需 human_decision=approve。"""
    rows = db.query("SELECT * FROM ops_audit WHERE id = %s", (audit_id,))
    if not rows:
        raise ValueError(f"工单不存在: {audit_id}")
    audit = rows[0]
    if audit["execute_result"] == "success":
        return {"code": 0, "message": "工单已成功执行，幂等跳过", "idempotent": True}
    route = audit["route_result"]
    allowed = route == "L2" or (route == "L1" and audit["human_decision"] == "approve")
    if not allowed:
        raise ValueError(f"工单不可执行: route={route} decision={audit['human_decision']}")
    # 双保险：执行前再查紧急锁
    if db.emergency_lock_enabled():
        db.audit_update(audit_id, execute_result="skip", route_result="L0")
        return {"code": 1, "message": "紧急锁开启，执行取消并降级L0"}

    runbook = json.loads(audit["runbook_content"] or "{}")
    action_key = audit["action_key"]
    registry = engine.load_registry()
    meta = registry["actions"].get(action_key)
    if meta is None or meta.get("risk") == "black" or not meta.get("exec_script"):
        db.audit_update(audit_id, execute_result="fail")
        raise ValueError("动作未注册/黑名单/无脚本，拒绝执行")
    params = runbook.get("params", {})
    errors = validate_params(meta, params)
    if errors:
        db.audit_update(audit_id, execute_result="fail",
                        tags={"param_errors": errors})
        notify_client.send("L2_FAIL", f"[参数校验失败] {action_key}",
                           "；".join(errors), runbook_id=runbook.get("runbook_id"))
        return {"code": 1, "message": "参数校验失败", "errors": errors}

    log.info("执行动作 %s audit#%s params=%s", action_key, audit_id, db.mask(json.dumps(params)))
    result = run_action(meta, params)
    ok = bool(result.get("success"))
    db.audit_update(audit_id, execute_result="success" if ok else "fail",
                    tags={"result": result, "approved_by": approved_by} if approved_by
                    else {"result": result})
    ntype = "L2_SUCCESS" if ok else "L2_FAIL"
    title = f"[{'执行成功' if ok else '执行失败'}] {meta['action_name']}"
    content = (f"### {title}\n\n- 工单：audit#{audit_id}\n- 动作：{action_key}\n"
               f"- 结果：{db.mask(str(result.get('message', '')))[:300]}\n"
               f"- 回滚触发：{result.get('rollback_triggered')}")
    notify_client.send(ntype, title, content, runbook_id=runbook.get("runbook_id"))
    return {"code": 0 if ok else 1, "result": result, "audit_id": audit_id}