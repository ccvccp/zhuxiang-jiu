from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

import main
from agent_control.auth import _admin_routes
from agent_control.operations import ControlOperations
from agent_control.tasks import TaskService

pytestmark = pytest.mark.postgres

OWNER_ID = 9101
VIEWER_ID = 9102
OWNER_TOKEN = "main-app-owner-session-9101"
VIEWER_TOKEN = "main-app-viewer-session-9102"


async def _save_verified_session(user_id, username, token):
    now = datetime.utcnow()
    await _admin_routes._service.repo.save_session({
        "token": token,
        "userId": user_id,
        "username": username,
        "roleCodes": ["admin"],
        "createdAt": now.isoformat(),
        "lastActiveAt": now.isoformat(),
        "expiresAt": (now + timedelta(minutes=30)).isoformat(),
        "pendingTwoFactor": False,
        "mustChangePassword": False,
    })


async def test_main_app_uses_real_admin_sessions_and_database_rbac(db, run_id, monkeypatch):
    """Exercise main.app itself without replacing its authentication dependency."""
    monkeypatch.setenv("AUTH_MODE", "compat")
    monkeypatch.setenv("AUTH_COMPAT_TRUST_HEADERS", "1")
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE role_grants,reauth_tickets,quota_reservations,quota_accounts,
                     control_requests
        """))
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES
              (:owner,'system_owner',NULL,:owner,'main-app-owner-grant'),
              (:viewer,'viewer',1,:owner,'main-app-viewer-grant')
        """), {"owner": OWNER_ID, "viewer": VIEWER_ID})
    await _save_verified_session(OWNER_ID, "main-owner", OWNER_TOKEN)
    await _save_verified_session(VIEWER_ID, "main-viewer", VIEWER_TOKEN)

    task = await TaskService(db).upsert_revision(
        repository_id=1,
        issue_number=9101,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "main application integration"},
        created_by="main-app-test",
    )
    await TaskService(db).mark_ready(task.task_id)
    async with db.session() as session:
        version = (await session.execute(text(
            "SELECT state_version FROM tasks WHERE id=:id"
        ), {"id": task.task_id})).scalar_one()

    previous_operations = getattr(main.app.state, "agent_control_operations", None)
    main.app.state.agent_control_operations = ControlOperations(db)
    transport = httpx.ASGITransport(app=main.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://main-app.test") as client:
            assert "/api/agent-control/session" in main.app.openapi()["paths"]
            assert "/api/agent-control/tasks/{task_id}/pause" in main.app.openapi()["paths"]

            owner_session = await client.get(
                "/api/agent-control/session", headers={"X-Admin-Token": OWNER_TOKEN},
            )
            assert owner_session.status_code == 200, owner_session.text
            assert owner_session.json()["data"]["canOperate"] is True
            assert owner_session.json()["data"]["roles"] == ["system_owner"]

            payload = {
                "expectedVersion": version,
                "requestId": "main-app-owner-pause-0001",
                "reason": "主应用真实认证与数据库 RBAC 集成验证",
            }
            viewer_write = await client.post(
                f"/api/agent-control/tasks/{task.task_id}/pause",
                headers={"X-Admin-Token": VIEWER_TOKEN}, json=payload,
            )
            assert viewer_write.status_code == 403, viewer_write.text

            owner_write = await client.post(
                f"/api/agent-control/tasks/{task.task_id}/pause",
                headers={"X-Admin-Token": OWNER_TOKEN}, json=payload,
            )
            assert owner_write.status_code == 200, owner_write.text
            assert owner_write.json()["data"]["status"] == "blocked"

            missing = await client.get("/api/agent-control/session")
            legacy = await client.get(
                "/api/agent-control/session",
                headers={"X-Role": "admin", "X-Admin-Id": str(OWNER_ID)},
            )
            assert missing.status_code == 401, missing.text
            assert legacy.status_code == 401, legacy.text
    finally:
        main.app.state.agent_control_operations = previous_operations
        await _admin_routes._service.repo.delete_session(OWNER_TOKEN)
        await _admin_routes._service.repo.delete_session(VIEWER_TOKEN)

    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": task.task_id})).scalar_one() == "blocked"
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='task.pause' AND result='allowed'"
        ))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='task.pause' AND result='denied'"
        ))).scalar_one() == 1
