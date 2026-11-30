import hashlib
import os
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from agent_control.claims import ClaimService, StaleLease
from agent_control.quota import QuotaService
from agent_control.rbac import AuthorizationDenied, Principal
from agent_control.routes import register_agent_control_routes
from agent_control.tasks import TaskService

pytestmark = pytest.mark.postgres

ADMIN_HEADERS = {"X-Admin-Token": "verified-admin-session"}


@pytest.fixture(autouse=True)
async def dashboard_state(db):
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE deployment_execution_requests,deployment_step_evidence,environment_locks,
                     deployment_attempts,deployment_approvals,deployment_plans,
                     policies,emergency_stops,notification_inbox,notification_deliveries,
                     notification_outbox,role_grants,reauth_tickets,quota_reservations,
                     quota_accounts,control_requests
        """))
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES(1,'system_owner',NULL,1,'dashboard-owner-fixture')
        """))
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES(2,'viewer',1,1,'dashboard-viewer-fixture')
        """))


@pytest.fixture
def authenticated_client(db, monkeypatch):
    async def verified_session(token):
        if token == "verified-admin-session":
            return Principal(1, "owner", token)
        if token == "verified-viewer-session":
            return Principal(2, "viewer", token)
        raise AuthorizationDenied("a verified administrator session is required")

    monkeypatch.setattr("agent_control.routes.require_principal", verified_session)
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "true")
    monkeypatch.setenv(
        "AGENT_CONTROL_DATABASE_URL", os.environ["AGENT_CONTROL_TEST_DATABASE_URL"],
    )
    app = FastAPI()
    # The application owns its engine on the TestClient portal's event loop.
    register_agent_control_routes(app)
    with TestClient(app) as client:
        yield client


async def _ready_task(db, run_id, issue=70):
    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1,
        issue_number=issue,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "dashboard"},
        created_by="dashboard-test",
    )
    await service.mark_ready(view.task_id)
    return view


async def _version(db, task_id):
    async with db.session() as session:
        return (await session.execute(text(
            "SELECT state_version FROM tasks WHERE id=:id"
        ), {"id": task_id})).scalar_one()


def _operation(version, request_id="dashboard-request-0001"):
    return {
        "expectedVersion": version,
        "requestId": request_id,
        "reason": "晨检：暂停以检查执行证据",
    }


def test_compat_role_header_never_authenticates_control_plane(authenticated_client):
    response = authenticated_client.get(
        "/api/agent-control/tasks",
        headers={"X-Role": "admin", "X-Admin-Id": "1"},
    )
    assert response.status_code == 401


def test_state_write_requires_request_id_and_expected_version(authenticated_client):
    response = authenticated_client.post(
        "/api/agent-control/tasks/task-1/pause",
        headers=ADMIN_HEADERS,
        json={"reason": "晨检"},
    )
    assert response.status_code == 422


@pytest.mark.parametrize("path", [
    "/api/agent-control/runs/run-1",
    "/api/agent-control/tasks",
    "/api/agent-control/tasks/task-1/attempts",
    "/api/agent-control/nodes",
    "/api/agent-control/schedules",
    "/api/agent-control/grants",
    "/api/agent-control/quotas",
    "/api/agent-control/notifications",
    "/api/agent-control/audit",
])
def test_every_read_requires_a_strict_administrator_session(authenticated_client, path):
    response = authenticated_client.get(path, headers={"X-Role": "admin", "X-Admin-Id": "1"})
    assert response.status_code == 401


async def test_pause_preserves_resumable_attempt_and_fences_old_worker_completion(
    db, run_id, authenticated_client,
):
    await _ready_task(db, run_id)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO quota_accounts(scope_type,scope_key,max_concurrency,max_tokens)
            VALUES('run',:run,1,100000)
        """), {"run": run_id})
    lease = await ClaimService(db).claim(
        "worker-old", {"develop"}, quota_hook=QuotaService(db),
    )
    assert lease is not None
    await ClaimService(db).heartbeat(lease)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source)
            VALUES(:run,:attempt,'patch','evidence.patch',:sha,'test')
        """), {"run": run_id, "attempt": lease.attempt_id, "sha": "c" * 64})
    version = await _version(db, lease.task_id)
    payload = _operation(version)

    first = authenticated_client.post(
        f"/api/agent-control/tasks/{lease.task_id}/pause",
        headers=ADMIN_HEADERS,
        json=payload,
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["status"] == "blocked"
    assert first.json()["data"]["version"] == version + 1

    replay = authenticated_client.post(
        f"/api/agent-control/tasks/{lease.task_id}/pause",
        headers=ADMIN_HEADERS,
        json=payload,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    with pytest.raises(StaleLease):
        await ClaimService(db).complete(lease, {"summary": "must not be accepted"})
    async with db.session() as session:
        task = (await session.execute(text("""
            SELECT status,state_version,current_attempt_id FROM tasks WHERE id=:id
        """), {"id": lease.task_id})).mappings().one()
        attempt = (await session.execute(text("""
            SELECT status,finished_at,lease_expires_at,result_json FROM task_attempts WHERE id=:id
        """), {"id": lease.attempt_id})).mappings().one()
        reservation = (await session.execute(text("""
            SELECT status FROM quota_reservations WHERE attempt_id=:id
        """), {"id": lease.attempt_id})).scalar_one()
        evidence = (await session.execute(text("""
            SELECT path,sha256 FROM artifacts WHERE attempt_id=:id
        """), {"id": lease.attempt_id})).mappings().one()
        audits = (await session.execute(text("""
            SELECT action,request_id,CAST(payload_json AS text) payload
            FROM audit_events WHERE action='task.pause'
        """))).mappings().all()
        outbox = (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic='task.pause'"
        ))).scalar_one()
    assert dict(task) == {
        "status": "blocked", "state_version": version + 1,
        "current_attempt_id": lease.attempt_id,
    }
    assert attempt["status"] == "paused"
    assert attempt["finished_at"] is None
    assert attempt["lease_expires_at"] is not None
    assert attempt["result_json"] == {}
    assert reservation == "reserved"
    assert dict(evidence) == {"path": "evidence.patch", "sha256": "c" * 64}
    assert len(audits) == 1 and audits[0]["request_id"] == payload["requestId"]
    assert "verified-admin-session" not in audits[0]["payload"]
    assert outbox == 1


async def test_cancel_active_attempt_is_idempotent_and_preserves_evidence(
    db, run_id, authenticated_client,
):
    view = await _ready_task(db, run_id, 71)
    lease = await ClaimService(db).claim("worker-cancel", {"develop"})
    assert lease is not None
    version = await _version(db, view.task_id)
    response = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/cancel",
        headers=ADMIN_HEADERS,
        json=_operation(version, "dashboard-cancel-0001"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "cancelled"
    with pytest.raises(StaleLease):
        await ClaimService(db).heartbeat(lease)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one() == "cancelled"
        assert (await session.execute(text(
            "SELECT current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() is None


async def test_version_conflict_and_viewer_denial_do_not_mutate_and_audit_only_denial(
    db, run_id, authenticated_client,
):
    view = await _ready_task(db, run_id, 72)
    version = await _version(db, view.task_id)
    stale = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/pause",
        headers=ADMIN_HEADERS,
        json=_operation(version - 1, "dashboard-stale-0001"),
    )
    assert stale.status_code == 409
    denied = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/pause",
        headers={"X-Admin-Token": "verified-viewer-session"},
        json=_operation(version, "dashboard-denied-0001"),
    )
    assert denied.status_code == 403
    assert await _version(db, view.task_id) == version
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='task.pause' AND result='allowed'"
        ))).scalar_one() == 0
        denied_audits = (await session.execute(text(
            "SELECT request_id FROM audit_events WHERE action='task.pause' AND result='denied'"
        ))).scalars().all()
        assert denied_audits == ["dashboard-denied-0001"]


async def test_same_request_id_cannot_be_reused_for_a_different_mutation(
    db, run_id, authenticated_client,
):
    view = await _ready_task(db, run_id, 73)
    version = await _version(db, view.task_id)
    request_id = "dashboard-shared-request"
    response = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/pause",
        headers=ADMIN_HEADERS,
        json=_operation(version, request_id),
    )
    assert response.status_code == 200
    conflict = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/resume",
        headers=ADMIN_HEADERS,
        json=_operation(version + 1, request_id),
    )
    assert conflict.status_code == 409
    assert await _version(db, view.task_id) == version + 1


async def test_resume_and_retry_only_allow_specified_source_states(
    db, run_id, authenticated_client,
):
    view = await _ready_task(db, run_id, 74)
    version = await _version(db, view.task_id)
    invalid = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/retry",
        headers=ADMIN_HEADERS,
        json=_operation(version, "dashboard-invalid-retry"),
    )
    assert invalid.status_code == 409
    paused = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/pause",
        headers=ADMIN_HEADERS,
        json=_operation(version, "dashboard-pause-resume"),
    )
    assert paused.status_code == 200
    resumed = authenticated_client.post(
        f"/api/agent-control/tasks/{view.task_id}/resume",
        headers=ADMIN_HEADERS,
        json=_operation(version + 1, "dashboard-resume-ready"),
    )
    assert resumed.status_code == 200
    assert resumed.json()["data"]["status"] == "ready"


async def test_read_views_expose_operational_data_without_secret_payloads(
    db, run_id, authenticated_client,
):
    view = await _ready_task(db, run_id, 75)
    lease = await ClaimService(db).claim("worker-read", {"develop"})
    assert lease is not None
    tasks = authenticated_client.get("/api/agent-control/tasks", headers=ADMIN_HEADERS)
    assert tasks.status_code == 200, tasks.text
    row = next(item for item in tasks.json()["data"] if item["id"] == str(view.task_id))
    assert row["runId"] == run_id
    assert row["version"] == row["stateVersion"]
    assert "lease_token_hash" not in row
    assert set(row["allowedActions"]) == {"pause", "cancel"}

    attempts = authenticated_client.get(
        f"/api/agent-control/tasks/{view.task_id}/attempts", headers=ADMIN_HEADERS,
    )
    assert attempts.status_code == 200
    attempt = attempts.json()["data"][0]
    assert attempt["id"] == str(lease.attempt_id)
    assert "lease_token_hash" not in attempt
    assert "leaseToken" not in attempt

    run = authenticated_client.get(f"/api/agent-control/runs/{run_id}", headers=ADMIN_HEADERS)
    assert run.status_code == 200
    assert run.json()["data"]["runId"] == run_id
    for path in ("nodes", "schedules", "grants", "quotas", "notifications", "audit"):
        response = authenticated_client.get(f"/api/agent-control/{path}", headers=ADMIN_HEADERS)
        assert response.status_code == 200, (path, response.text)
        assert isinstance(response.json()["data"], list)


async def test_grant_requires_mfa_version_and_database_idempotency(
    db, authenticated_client,
):
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(token.encode()).hexdigest()})
    payload = {
        "operation": "grant",
        "expectedVersion": 1,
        "requestId": "dashboard-grant-request",
        "reauthToken": token,
        "reason": "授予受限维护范围",
        "targetUserId": 9,
        "role": "operator",
        "scope": {"repository_id": 1, "run_id": "", "environment": ""},
    }
    first = authenticated_client.post(
        "/api/agent-control/grants", headers=ADMIN_HEADERS, json=payload,
    )
    assert first.status_code == 200, first.text
    replay = authenticated_client.post(
        "/api/agent-control/grants", headers=ADMIN_HEADERS, json=payload,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    notifications = authenticated_client.get(
        "/api/agent-control/notifications", headers=ADMIN_HEADERS,
    )
    assert notifications.status_code == 200
    assert "role.grant" in {row["topic"] for row in notifications.json()["data"]}
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM role_grants WHERE subject_user_id=9"
        ))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='role.grant'"
        ))).scalar_one() == 1


def test_no_success_override_audit_delete_or_shell_route(authenticated_client):
    deleted = authenticated_client.delete("/api/agent-control/audit", headers=ADMIN_HEADERS)
    assert deleted.status_code == 405
    for path in ("/api/agent-control/tasks/task-1/succeeded", "/api/agent-control/shell"):
        response = authenticated_client.post(path, headers=ADMIN_HEADERS, json={})
        assert response.status_code == 404


async def test_chapter_edit_requires_mfa_and_replays_database_result_without_file_rewrite(
    db, run_id, authenticated_client, monkeypatch, tmp_path,
):
    run_dir = tmp_path / run_id
    run_dir.mkdir(parents=True)
    before_hash = "d" * 64
    after_hash = "e" * 64
    async with db.session() as session:
        await session.execute(text(
            "UPDATE runs SET document_revision=2,state_version=1 WHERE run_id=:run"
        ), {"run": run_id})
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(token.encode()).hexdigest()})
    calls = []

    def updater(path, revision, source_hash, updates):
        calls.append((path, revision, source_hash, updates))
        return {
            "document": {"revision": 3, "source_hash": after_hash, "status": "delivered"},
            "review": {"word_ready": True, "blockers": []},
            "lifecycle": {"stage": "delivered"},
            "artifacts": {"docx": str(run_dir / "result.docx")},
        }

    monkeypatch.setattr("agent_control.chapters.update_chapters", updater)
    monkeypatch.setenv("AGENT_CONTROL_RUNS_ROOT", str(tmp_path))
    payload = {
        "expectedVersion": 2,
        "requestId": "dashboard-chapter-request",
        "reauthToken": token,
        "expectedSourceHash": before_hash,
        "updates": {"planning": {"content": {"scope": ["chapter-secret-never-audit"]}}},
    }
    first = authenticated_client.post(
        f"/api/agent-control/chapters/{run_id}", headers=ADMIN_HEADERS, json=payload,
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["result"] == "completed"
    assert first.json()["data"]["documentRevision"] == 3
    replay = authenticated_client.post(
        f"/api/agent-control/chapters/{run_id}", headers=ADMIN_HEADERS, json=payload,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert len(calls) == 1
    async with db.session() as session:
        audits = (await session.execute(text("""
            SELECT action,CAST(payload_json AS text) payload FROM audit_events
            WHERE action LIKE 'chapter.edit%' ORDER BY sequence
        """))).mappings().all()
        outbox = (await session.execute(text("""
            SELECT CAST(payload_json AS text) payload FROM notification_outbox
            WHERE topic LIKE 'chapter.edit%'
        """))).scalars().all()
    assert [row["action"] for row in audits] == [
        "chapter.edit.requested", "chapter.edit.completed",
    ]
    combined = "".join([row["payload"] for row in audits] + list(outbox))
    assert "chapter-secret-never-audit" not in combined
    assert token not in combined and "verified-admin-session" not in combined


def test_chapter_write_requires_reauth_token(authenticated_client):
    response = authenticated_client.post(
        "/api/agent-control/chapters/run-1",
        headers=ADMIN_HEADERS,
        json={
            "expectedVersion": 1,
            "requestId": "dashboard-chapter-validation",
            "expectedSourceHash": "a" * 64,
            "updates": {},
        },
    )
    assert response.status_code == 422



async def _mfa_token(db):
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(token.encode("utf-8")).hexdigest()})
    return token


def _protected_payload(request_id, token, version=1):
    return {
        "expectedVersion": version,
        "requestId": request_id,
        "reauthToken": token,
        "reason": "验证受保护操作的数据库持久化与一次性授权",
    }


async def test_protected_operation_api_e2e_persists_policy_quota_stop_and_retry(
    db, run_id, authenticated_client,
):
    policy = await _mfa_token(db)
    policy_response = authenticated_client.post(
        "/api/agent-control/policies", headers=ADMIN_HEADERS,
        json={
            **_protected_payload("api-policy-create-0001", policy),
            "policyKey": "api-e2e-merge-policy",
            "repositoryId": 1,
            "config": {"mode": "enforced", "requiredChecks": ["pytest"]},
            "enabled": True,
        },
    )
    assert policy_response.status_code == 200, policy_response.text
    assert policy_response.json()["data"]["version"] == 1
    assert policy_response.json()["data"]["enabled"] is True

    async with db.session() as session:
        quota_id = (await session.execute(text("""
            INSERT INTO quota_accounts(scope_type,scope_key,max_concurrency,max_tokens)
            VALUES('repository','1',1,1000) RETURNING id
        """))).scalar_one()
    quota = await _mfa_token(db)
    quota_response = authenticated_client.post(
        f"/api/agent-control/quotas/{quota_id}", headers=ADMIN_HEADERS,
        json={
            **_protected_payload("api-quota-adjust-0001", quota),
            "maxConcurrency": 3,
            "maxTokens": 9000,
        },
    )
    assert quota_response.status_code == 200, quota_response.text
    assert quota_response.json()["data"]["version"] == 2
    assert quota_response.json()["data"]["maxConcurrency"] == 3
    assert quota_response.json()["data"]["maxTokens"] == 9000

    stop = await _mfa_token(db)
    stop_response = authenticated_client.post(
        "/api/agent-control/emergency-stops", headers=ADMIN_HEADERS,
        json={
            **_protected_payload("api-global-stop-0001", stop),
            "operation": "stop", "scopeType": "global", "scopeKey": "",
        },
    )
    assert stop_response.status_code == 200, stop_response.text
    assert stop_response.json()["data"]["enabled"] is True
    assert stop_response.json()["data"]["version"] == 1

    revoke = await _mfa_token(db)
    revoke_response = authenticated_client.post(
        "/api/agent-control/emergency-stops", headers=ADMIN_HEADERS,
        json={
            **_protected_payload("api-global-revoke-0001", revoke),
            "operation": "revoke", "scopeType": "global", "scopeKey": "",
        },
    )
    assert revoke_response.status_code == 200, revoke_response.text
    assert revoke_response.json()["data"]["enabled"] is False
    assert revoke_response.json()["data"]["version"] == 2

    async with db.session() as session:
        event_id = (await session.execute(text("""
            INSERT INTO notification_outbox(topic,aggregate_id,payload_json,status)
            VALUES('api.e2e',:run,'{}','dead') RETURNING event_id
        """), {"run": run_id})).scalar_one()
        delivery_id = (await session.execute(text("""
            INSERT INTO notification_deliveries(
              event_id,channel,recipient,status,attempts,last_error
            ) VALUES(:event,'webhook','api-e2e-recipient','dead',4,'exhausted')
            RETURNING id
        """), {"event": event_id})).scalar_one()
    retry = await _mfa_token(db)
    retry_response = authenticated_client.post(
        f"/api/agent-control/notifications/{delivery_id}/retry", headers=ADMIN_HEADERS,
        json=_protected_payload("api-notification-retry-0001", retry),
    )
    assert retry_response.status_code == 200, retry_response.text
    assert retry_response.json()["data"] == {
        "deliveryId": str(delivery_id), "status": "pending",
        "version": 2, "deliveryFence": 1,
    }

    async with db.session() as session:
        policy_row = (await session.execute(text(
            "SELECT version,enabled FROM policies WHERE policy_key='api-e2e-merge-policy'"
        ))).mappings().one()
        quota_row = (await session.execute(text(
            "SELECT version,max_concurrency,max_tokens FROM quota_accounts WHERE id=:id"
        ), {"id": quota_id})).mappings().one()
        stop_row = (await session.execute(text(
            "SELECT version,enabled,revoked_by,revoke_request_id FROM emergency_stops "
            "WHERE scope_type='global' AND scope_key=''"
        ))).mappings().one()
        delivery_row = (await session.execute(text(
            "SELECT status,version,delivery_fence,attempts FROM notification_deliveries WHERE id=:id"
        ), {"id": delivery_id})).mappings().one()
        consumed = (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one()
    assert dict(policy_row) == {"version": "1", "enabled": True}
    assert dict(quota_row) == {"version": 2, "max_concurrency": 3, "max_tokens": 9000}
    assert stop_row["version"] == 2 and stop_row["enabled"] is False
    assert stop_row["revoked_by"] == 1
    assert stop_row["revoke_request_id"] == "api-global-revoke-0001"
    assert dict(delivery_row) == {
        "status": "pending", "version": 2, "delivery_fence": 1, "attempts": 0,
    }
    assert consumed == 5


async def test_deployment_api_e2e_reuses_summary_mfa_once_and_only_requests_dry_run(
    db, run_id, authenticated_client, monkeypatch,
):
    merge_commit = "d" * 40
    plan = {
        "runId": run_id,
        "environment": "staging",
        "mergeCommit": merge_commit,
        "steps": [{
            "step_id": "service.prepare", "driver": "dry-run",
            "arguments": {"service": "api"}, "reversible": True, "safe_point": True,
        }],
        "healthChecks": [{
            "step_id": "service.health", "driver": "dry-run",
            "arguments": {"path": "/api/health"}, "reversible": False, "safe_point": True,
        }],
        "rollbackSteps": [],
        "irreversibleSteps": [],
        "expectedRevision": 3,
    }
    async with db.session() as session:
        await session.execute(text(
            "UPDATE runs SET document_revision=3 WHERE run_id=:run"
        ), {"run": run_id})

    token = await _mfa_token(db)
    summary = authenticated_client.post(
        "/api/agent-control/deployments/summary", headers=ADMIN_HEADERS,
        json={"plan": plan, "reauthToken": token},
    )
    assert summary.status_code == 200, summary.text
    summary_data = summary.json()["data"]
    assert len(summary_data["planHash"]) == 64
    assert all(char in "0123456789abcdef" for char in summary_data["planHash"])
    assert summary_data["scope"] == f"deployment:staging@{merge_commit}"
    assert summary_data["confirmation"].endswith(summary_data["planHash"])
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM reauth_tickets WHERE token_hash=:hash"
        ), {"hash": hashlib.sha256(token.encode("utf-8")).hexdigest()})).scalar_one() is None

    approval = authenticated_client.post(
        "/api/agent-control/deployments/approve", headers=ADMIN_HEADERS,
        json={
            **_protected_payload("api-deployment-approve-0001", token, version=3),
            "plan": plan,
            "confirmation": summary_data["confirmation"],
        },
    )
    assert approval.status_code == 200, approval.text
    approval_data = approval.json()["data"]
    assert approval_data["planHash"] == summary_data["planHash"]
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_approvals WHERE request_id='api-deployment-approve-0001'"
        ))).scalar_one() == 1

    async def unexpected_execution(*args, **kwargs):
        raise AssertionError("API must not invoke a deployment driver")

    monkeypatch.setattr("agent_control.deployment_executor.DeploymentExecutor.execute", unexpected_execution)
    execution_token = await _mfa_token(db)
    execution = authenticated_client.post(
        "/api/agent-control/deployments/execute", headers=ADMIN_HEADERS,
        json={
            **_protected_payload("api-deployment-execute-0001", execution_token, version=3),
            "approvalId": approval_data["approvalId"],
            "planHash": summary_data["planHash"],
            "dryRun": True,
            "production": False,
        },
    )
    assert execution.status_code == 200, execution.text
    execution_data = execution.json()["data"]
    assert execution_data["status"] == "pending"
    assert execution_data["dryRun"] is True
    assert execution_data["production"] is False

    async with db.session() as session:
        request_row = (await session.execute(text(
            "SELECT status,dry_run,production FROM deployment_execution_requests WHERE id=:id"
        ), {"id": execution_data["executionRequestId"]})).mappings().one()
        assert dict(request_row) == {
            "status": "pending", "dry_run": True, "production": False,
        }
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_attempts"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval_data["approvalId"]})).scalar_one() is None
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 2
