"""ding-notify 服务测试：鉴权、通知落库、紧急锁幂等、未配置webhook不谎报成功。"""
import pytest

import db
from config import CFG
from notify.server import create_app, deliver


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(CFG, "NOTIFY_API_TOKEN", "unit-token")
    monkeypatch.setattr(CFG, "DING_OFFICIAL_WEBHOOK", "")
    state = {"lock": "false", "executed": []}

    def fake_query(sql, params=None, **kw):
        if "ops_config" in sql:
            return [{"value": state["lock"], "updated_at": "2026-11-24", "updated_by": "tester"}]
        if "ops_emergency_lock" in sql:
            return [{"id": 1, "lock_enabled": False, "operator": "system",
                     "reason": None, "updated_at": "2026-11-24"}]
        if "notify_log" in sql:
            return [{"id": 1, "title": "t", "content": "c"}]
        return []

    def fake_execute(sql, params=None, returning=False, **kw):
        state["executed"].append((sql, params))
        if "ops_config" in sql and "INSERT" in sql:
            state["lock"] = params[0]
        return {"id": 1} if returning else 1

    monkeypatch.setattr(db, "query", fake_query)
    monkeypatch.setattr(db, "execute", fake_execute)
    app = create_app(async_send=False)
    app.config["TESTING"] = True
    return app.test_client(), state


H = {"X-Notify-Token": "unit-token"}


def test_missing_token_401(client):
    c, _ = client
    assert c.post("/api/notify", json={}).status_code == 401


def test_wrong_token_403(client):
    c, _ = client
    r = c.post("/api/notify", json={}, headers={"X-Notify-Token": "bad"})
    assert r.status_code == 403


def test_notify_invalid_type_400(client):
    c, _ = client
    r = c.post("/api/notify", json={"notify_type": "HACK", "title": "t", "content": "c"}, headers=H)
    assert r.status_code == 400


def test_notify_ok_pending(client):
    c, state = client
    r = c.post("/api/notify", json={"notify_type": "L0_ADVICE", "title": "t", "content": "c"}, headers=H)
    assert r.status_code == 200
    data = r.get_json()
    assert data["code"] == 0 and data["send_status"] == "pending"
    assert any("notify_log" in sql for sql, _ in state["executed"])


def test_lock_status(client):
    c, _ = client
    r = c.get("/api/lock/status", headers=H)
    assert r.get_json()["lock_enabled"] is False


def test_lock_enable_requires_operator(client):
    c, _ = client
    r = c.post("/api/lock/enable", json={}, headers=H)
    assert r.status_code == 400


def test_lock_enable_then_idempotent(client):
    c, state = client
    r1 = c.post("/api/lock/enable", json={"operator": "op", "reason": "演练"}, headers=H)
    d1 = r1.get_json()
    assert d1["code"] == 0 and d1["changed"] is True and d1["lock_enabled"] is True
    r2 = c.post("/api/lock/enable", json={"operator": "op"}, headers=H)
    d2 = r2.get_json()
    assert d2["changed"] is False  # 幂等：不重复通知
    # 历史与通知均落库
    assert any("ops_emergency_lock" in sql for sql, _ in state["executed"])
    assert any("notify_log" in sql for sql, _ in state["executed"])


def test_lock_disable_flow(client):
    c, state = client
    state["lock"] = "true"
    r = c.post("/api/lock/disable", json={"operator": "op"}, headers=H)
    assert r.get_json()["lock_enabled"] is False


def test_lock_log_endpoint(client):
    c, _ = client
    r = c.get("/api/emergency-lock/log", headers=H)
    assert r.get_json()["code"] == 0


def test_deliver_without_webhook_stays_pending(monkeypatch):
    monkeypatch.setattr(CFG, "DING_OFFICIAL_WEBHOOK", "")
    updates = []
    monkeypatch.setattr(db, "query", lambda *a, **k: [{"id": 9, "title": "t", "content": "c"}])
    monkeypatch.setattr(db, "execute", lambda sql, params=None, **k: updates.append((sql, params)) or 1)
    status = deliver(9)
    assert status == "pending"  # 绝不谎报 success
    assert updates and "pending" in updates[0][1][0]


def test_token_not_configured_fail_closed(monkeypatch):
    monkeypatch.setattr(CFG, "NOTIFY_API_TOKEN", "")
    app = create_app(async_send=False)
    c = app.test_client()
    r = c.get("/api/lock/status", headers={"X-Notify-Token": "anything"})
    assert r.status_code == 401