"""ding-notify 通知服务（独立 Flask，仅监听 127.0.0.1:8082）。

- 令牌鉴权：缺失 401 / 错误 403；服务未配置令牌时拒绝一切调用（fail-closed）；
- 通知先落库 pending，异步发送钉钉（加签 webhook），失败重试，最终 failed 如实记录；
- webhook 未配置 → 保持 pending，绝不谎报成功；
- 紧急锁 enable/disable 幂等：状态未变化不重复通知；
- 管理员控制台 /console（仅本机可达）。
运行：python -m notify.server
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import threading
import time
import urllib.parse
from pathlib import Path

import requests
from flask import Flask, jsonify, request

import db
from config import CFG

log = logging.getLogger("pg_agent.ding_notify")

VALID_TYPES = {"L2_SUCCESS", "L2_FAIL", "EMERGENCY_LOCK", "CIRCUIT_ALERT",
               "DAILY_REPORT", "L1_TICKET", "L0_ADVICE"}


def _ding_sign(secret: str, ts_ms: int) -> str:
    string_to_sign = f"{ts_ms}\n{secret}"
    digest = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"),
                      hashlib.sha256).digest()
    return urllib.parse.quote_plus(base64.b64encode(digest))


def _deliver_once(webhook: str, secret: str, title: str, content: str) -> None:
    url = webhook
    if secret:
        ts = int(time.time() * 1000)
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}timestamp={ts}&sign={_ding_sign(secret, ts)}"
    resp = requests.post(url, json={"msgtype": "markdown",
                                    "markdown": {"title": title, "text": content}},
                         timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get("errcode") != 0:
        raise RuntimeError(f"dingtalk errcode={data.get('errcode')} errmsg={data.get('errmsg')}")


def deliver(notify_id: int, max_retry: int | None = None) -> str:
    """异步发送线程主体：重试 max_retry 次，指数退避；结果如实落库。"""
    retries = max_retry if max_retry is not None else CFG.NOTIFY_MAX_RETRY
    rows = db.query("SELECT * FROM notify_log WHERE id = %s", (notify_id,))
    if not rows:
        return "failed"
    row = rows[0]
    if not CFG.DING_OFFICIAL_WEBHOOK:
        db.execute("UPDATE notify_log SET err_msg = %s WHERE id = %s",
                   ("DING_OFFICIAL_WEBHOOK 未配置，保持 pending 待人工处理", notify_id))
        return "pending"
    last_err = ""
    for attempt in range(max(1, retries)):
        try:
            _deliver_once(CFG.DING_OFFICIAL_WEBHOOK, CFG.DING_OFFICIAL_SECRET,
                          row["title"] or "PG运维通知", row["content"] or "")
            db.execute("UPDATE notify_log SET send_status='success', sent_at=NOW(), err_msg=NULL "
                       "WHERE id = %s", (notify_id,))
            return "success"
        except Exception as e:
            last_err = db.mask(str(e))[:500]
            log.warning("通知#%s 第%s次发送失败: %s", notify_id, attempt + 1, last_err)
            if attempt < retries - 1:
                time.sleep(min(2 ** attempt, 30))
    db.execute("UPDATE notify_log SET send_status='failed', err_msg=%s WHERE id = %s",
               (last_err, notify_id))
    return "failed"


def _enqueue(notify_type: str, title: str, content: str, runbook_id=None,
             target_group: str = "official", async_send: bool = True) -> int:
    row = db.execute(
        """INSERT INTO notify_log (notify_type, target_group, runbook_id, title, content, send_status)
           VALUES (%s,%s,%s,%s,%s,'pending') RETURNING id""",
        (notify_type, target_group, runbook_id, title, content), returning=True)
    nid = int(row["id"])
    if async_send:
        threading.Thread(target=deliver, args=(nid,), daemon=True).start()
    return nid


def create_app(async_send: bool = True) -> Flask:
    app = Flask(__name__)
    app.config["ASYNC_SEND"] = async_send

    @app.before_request
    def _auth():
        if not request.path.startswith("/api/"):
            return None
        if not CFG.NOTIFY_API_TOKEN:
            return jsonify(code=401, message="服务未配置 NOTIFY_API_TOKEN，拒绝一切调用(fail-closed)"), 401
        token = request.headers.get("X-Notify-Token") or ""
        auth = request.headers.get("Authorization") or ""
        if not token and auth.startswith("Bearer "):
            token = auth[7:]
        if not token:
            return jsonify(code=401, message="unauthorized: token missing"), 401
        if not hmac.compare_digest(token, CFG.NOTIFY_API_TOKEN):
            return jsonify(code=403, message="forbidden: token invalid"), 403
        return None

    @app.get("/healthz")
    def healthz():
        return jsonify(code=0, service="ding-notify", status="ok")

    @app.post("/api/notify")
    def api_notify():
        data = request.get_json(silent=True) or {}
        ntype = data.get("notify_type")
        title = (data.get("title") or "").strip()
        content = (data.get("content") or "").strip()
        if ntype not in VALID_TYPES:
            return jsonify(code=400, message=f"非法 notify_type: {ntype}"), 400
        if not title or not content:
            return jsonify(code=400, message="title/content 必填"), 400
        nid = _enqueue(ntype, title[:200], content, data.get("runbook_id"),
                       data.get("target_group") or "official",
                       async_send=app.config["ASYNC_SEND"])
        return jsonify(code=0, message="ok", id=nid, send_status="pending")

    @app.post("/api/notify/retry")
    def api_retry():
        data = request.get_json(silent=True) or {}
        nid = data.get("id")
        if not isinstance(nid, int):
            return jsonify(code=400, message="id 必填(int)"), 400
        rows = db.query("SELECT id FROM notify_log WHERE id = %s", (nid,))
        if not rows:
            return jsonify(code=404, message="notify_log 无此记录"), 404
        db.execute("UPDATE notify_log SET send_status='pending', err_msg=NULL WHERE id = %s", (nid,))
        if app.config["ASYNC_SEND"]:
            threading.Thread(target=deliver, args=(nid,), daemon=True).start()
        return jsonify(code=0, message="ok", id=nid, send_status="pending")

    @app.get("/api/lock/status")
    def lock_status():
        rows = db.query(
            "SELECT value, updated_at, updated_by FROM ops_config WHERE key='emergency_lock'")
        if not rows:
            return jsonify(code=0, lock_enabled=True,
                           note="配置缺失，按开启处理(fail-closed)")
        r = rows[0]
        return jsonify(code=0, lock_enabled=str(r["value"]).lower() == "true",
                       updated_at=str(r["updated_at"]), operator=r["updated_by"])

    def _set_lock(enabled: bool):
        data = request.get_json(silent=True) or {}
        operator = (data.get("operator") or "").strip()
        reason = (data.get("reason") or "").strip()
        if not operator:
            return jsonify(code=400, message="operator 必填（操作人留痕）"), 400
        rows = db.query("SELECT value FROM ops_config WHERE key='emergency_lock'")
        current = str(rows[0]["value"]).lower() == "true" if rows else True
        if rows and current == enabled:
            return jsonify(code=0, lock_enabled=enabled, changed=False,
                           message="状态未变化，幂等返回，不重复通知")
        db.execute(
            """INSERT INTO ops_config (key, value, remark, updated_by)
               VALUES ('emergency_lock', %s, '全局紧急锁', %s)
               ON CONFLICT (key) DO UPDATE
                 SET value = EXCLUDED.value, updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
            ("true" if enabled else "false", operator))
        db.execute(
            "INSERT INTO ops_emergency_lock (lock_enabled, operator, reason) VALUES (%s,%s,%s)",
            (enabled, operator, reason or None))
        state = "开启" if enabled else "关闭"
        nid = _enqueue(
            "EMERGENCY_LOCK", f"全局紧急锁已{state}",
            f"### 全局紧急锁已{state}\n\n- 操作人：{operator}\n- 原因：{reason or '未填写'}\n"
            + ("- **所有自治动作已强制降级 L0，仅建议不执行**" if enabled
               else "- 已恢复原自治等级策略"),
            async_send=app.config["ASYNC_SEND"])
        log.info("紧急锁%s operator=%s notify=%s", state, db.mask(operator), nid)
        return jsonify(code=0, lock_enabled=enabled, changed=True, notify_id=nid)

    @app.post("/api/lock/enable")
    def lock_enable():
        return _set_lock(True)

    @app.post("/api/lock/disable")
    def lock_disable():
        return _set_lock(False)

    @app.get("/api/emergency-lock/log")
    def lock_log():
        try:
            limit = min(int(request.args.get("limit", 50)), 200)
        except ValueError:
            limit = 50
        rows = db.query(
            "SELECT id, lock_enabled, operator, reason, updated_at "
            "FROM ops_emergency_lock ORDER BY id DESC LIMIT %s", (limit,))
        for r in rows:
            r["updated_at"] = str(r["updated_at"])
        return jsonify(code=0, logs=rows)

    @app.get("/console")
    def console():
        html = (Path(__file__).parent / "console.html").read_text(encoding="utf-8")
        # 控制台仅监听回环地址，令牌注入页面供 fetch 使用（§9.2）
        return html.replace("__NOTIFY_TOKEN__", CFG.NOTIFY_API_TOKEN)

    return app


def main():
    from logging.handlers import RotatingFileHandler
    handlers = [logging.StreamHandler()]
    try:
        log_dir = Path(CFG.PG_AGENT_HOME) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            log_dir / "notify.log", maxBytes=10 * 1024 * 1024,
            backupCount=5, encoding="utf-8"))
    except Exception:
        pass
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        handlers=handlers)
    if not CFG.NOTIFY_API_TOKEN:
        log.error("NOTIFY_API_TOKEN 未配置：服务将以 fail-closed 模式拒绝所有 API 调用")
    app = create_app()
    app.run(host=CFG.NOTIFY_LISTEN_HOST, port=CFG.NOTIFY_LISTEN_PORT, threaded=True)


if __name__ == "__main__":
    main()