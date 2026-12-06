"""通知客户端：Agent → ding-notify HTTP。服务不可达时直接落库 pending（不谎报成功）。"""
from __future__ import annotations

import logging

import requests

import db
from config import CFG

log = logging.getLogger("pg_agent.notify_client")

VALID_TYPES = {"L2_SUCCESS", "L2_FAIL", "EMERGENCY_LOCK", "CIRCUIT_ALERT",
               "DAILY_REPORT", "L1_TICKET", "L0_ADVICE"}


def send(notify_type: str, title: str, content: str, runbook_id: str | None = None,
         target_group: str = "official") -> dict:
    if notify_type not in VALID_TYPES:
        raise ValueError(f"非法通知类型: {notify_type}")
    payload = {"notify_type": notify_type, "title": title, "content": content,
               "runbook_id": runbook_id, "target_group": target_group}
    try:
        resp = requests.post(
            CFG.NOTIFY_BASE_URL.rstrip("/") + "/api/notify",
            json=payload, headers={"X-Notify-Token": CFG.NOTIFY_API_TOKEN}, timeout=10)
        data = resp.json()
        if resp.status_code == 200 and data.get("code") == 0:
            return data
        log.error("通知服务拒绝: http=%s body=%s", resp.status_code, db.mask(str(data))[:200])
    except Exception as e:
        log.error("通知服务不可达，直落库pending: %s", db.mask(e))
    # 兜底：服务不可达/拒绝 → 本地直写 notify_log pending，人工可重发
    row = db.execute(
        """INSERT INTO notify_log (notify_type, target_group, runbook_id, title, content,
                                   send_status, err_msg)
           VALUES (%s,%s,%s,%s,%s,'pending','notify service unreachable, fallback insert')
           RETURNING id""",
        (notify_type, target_group, runbook_id, title, content), returning=True)
    return {"code": 0, "id": row["id"], "send_status": "pending", "fallback": True}