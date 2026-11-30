import hashlib
import json
import os
import secrets
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from agent_control.audit import AuditService, lock_audit_chain
from agent_control.claims import ClaimService
from agent_control.operations import ControlOperations
from agent_control.quota import QuotaService, Usage
from agent_control.rbac import AuthorizationDenied, Principal
from agent_control.routes import register_agent_control_routes
from agent_control.tasks import TaskService

pytestmark = pytest.mark.postgres

OWNER = {"X-Admin-Token": "review-owner-session"}
REPOSITORY_VIEWER = {"X-Admin-Token": "review-repository-viewer"}
RUN_VIEWER = {"X-Admin-Token": "review-run-viewer"}


@pytest.fixture(autouse=True)
async def review_grants(db):
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE role_grants,reauth_tickets,quota_reservations,quota_accounts,
                     control_requests
        """))
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,run_id,granted_by,request_id)
            VALUES
              (1,'system_owner',NULL,'',1,'review-owner'),
              (2,'viewer',1,'',1,'review-repository-viewer'),
              (3,'viewer',1,:run,1,'review-run-viewer')
        """), {"run": "review-run-a"})


@pytest.fixture
def client(db, monkeypatch):
    principals = {
        "review-owner-session": Principal(1, "owner", "review-owner-session"),
        "review-repository-viewer": Principal(2, "repo-viewer", "review-repository-viewer"),
        "review-run-viewer": Principal(3, "run-viewer", "review-run-viewer"),
    }

    async def verified_session(token):
        if token in principals:
            return principals[token]
        raise AuthorizationDenied("a verified administrator session is required")

    monkeypatch.setattr("agent_control.routes.require_principal", verified_session)
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "true")
    monkeypatch.setenv(
        "AGENT_CONTROL_DATABASE_URL", os.environ["AGENT_CONTROL_TEST_DATABASE_URL"],
    )
    app = FastAPI()
    register_agent_control_routes(app)
    with TestClient(app) as test_client:
        yield test_client


async def _task(db, run_id, issue, payload=None):
    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1, issue_number=issue, task_type="develop", run_id=run_id,
        input_payload=payload or {"body": "review"}, created_by="review-test",
    )
    await service.mark_ready(view.task_id)
    return view


def _source_hash(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


async def test_complete_run_task_attempt_models_include_real_evidence_and_empty_runs(
    db, run_id, client,
):
    empty_run = "review-empty-run"
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic,document_revision) VALUES(:run,1,'empty',4)"
        ), {"run": empty_run})
    completed = await _task(db, run_id, 801, {
        "body": "completed",
        "pull_request": {"number": 91, "url": "https://github.com/example/repo/pull/91"},
    })
    lease = await ClaimService(db).claim("worker-evidence", {"develop"})
    assert lease is not None
    await ClaimService(db).complete(
        lease, {"summary": "real result"},
        artifacts=({"type": "docx", "path": "evidence/current.docx",
                    "sha256": "a" * 64, "source": "review-test"},),
    )
    dependent = await _task(db, run_id, 802)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO task_dependencies(task_id,prerequisite_task_id,required_status)
            VALUES(:task,:prerequisite,'succeeded')
        """), {"task": dependent.task_id, "prerequisite": completed.task_id})
        await session.execute(text(
            "UPDATE runs SET paused=true,lifecycle='blocked',document_revision=4 WHERE run_id=:run"
        ), {"run": run_id})

    runs_response = client.get("/api/agent-control/runs", headers=OWNER)
    assert runs_response.status_code == 200, runs_response.text
    runs = {row["runId"]: row for row in runs_response.json()["data"]}
    assert empty_run in runs
    assert runs[empty_run]["issues"] == []
    current = runs[run_id]
    assert current["issues"] == [801, 802]
    assert current["pullRequests"] == [
        {"number": 91, "url": "https://github.com/example/repo/pull/91"}
    ]
    assert current["currentDocument"]["revision"] == 4
    assert current["currentDocument"]["artifacts"][0]["path"] == "evidence/current.docx"
    assert "run_paused" in current["blockers"]
    assert "802:ready" in current["blockers"]

    tasks = client.get("/api/agent-control/tasks", headers=OWNER).json()["data"]
    by_id = {row["id"]: row for row in tasks}
    completed_row = by_id[str(completed.task_id)]
    assert completed_row["currentRevision"]["revision"] == 1
    assert completed_row["currentRevision"]["inputHash"]
    assert completed_row["artifacts"][0]["sha256"] == "a" * 64
    assert by_id[str(dependent.task_id)]["dependencies"] == [{
        "prerequisiteTaskId": str(completed.task_id), "requiredStatus": "succeeded",
        "prerequisiteStatus": "succeeded",
    }]

    attempts = client.get(
        f"/api/agent-control/tasks/{completed.task_id}/attempts", headers=OWNER,
    ).json()["data"]
    assert attempts[0]["result"] == {"summary": "real result"}
    assert attempts[0]["revision"]["revision"] == 1
    assert attempts[0]["artifacts"][0]["path"] == "evidence/current.docx"


async def test_cluster_schedule_and_quota_views_expose_real_operational_counters(
    db, run_id, client,
):
    await _task(db, run_id, 811)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO quota_accounts(
              scope_type,scope_key,max_concurrency,max_model_calls,max_tokens,
              max_runtime_seconds,max_github_calls
            ) VALUES('run',:run,3,100,200000,2000,200)
        """), {"run": run_id})
        await session.execute(text("""
            INSERT INTO scheduler_leases(lease_name,owner_id,fencing_token,expires_at)
            VALUES('primary','scheduler-a',44,now()+interval '20 seconds')
        """))
        await session.execute(text("""
            INSERT INTO schedules(
              schedule_key,task_template,cron,timezone,enabled,next_fire_at,misfire_policy
            ) VALUES(
              'review-schedule',CAST(:template AS jsonb),'*/5 * * * *','UTC',true,
              now()+interval '5 minutes','catch_up_once'
            )
        """), {"template": json.dumps({
            "repository_id": 1, "run_id": run_id, "issue_number": 812,
            "task_type": "develop", "input_payload": {"body": "scheduled"},
        })})
    lease = await ClaimService(db).claim(
        "worker-capable", {"develop"}, quota_hook=QuotaService(db),
    )
    assert lease is not None
    await ClaimService(db).heartbeat(lease)
    await _task(db, run_id, 813)
    async with db.session() as session:
        account_id = await session.execute(text(
            "SELECT id FROM quota_accounts WHERE scope_key=:run"
        ), {"run": run_id})
        account = account_id.scalar_one()
        await session.execute(text("""
            INSERT INTO quota_reservations(
              account_id,task_id,attempt_id,model_calls,tokens,runtime_seconds,github_calls,
              actual_json,status,settled_at
            ) VALUES(
              :account,:task,:attempt,7,700,70,7,CAST(:actual AS jsonb),'settled',now()
            )
        """), {
            "account": account, "task": lease.task_id, "attempt": lease.attempt_id,
            "actual": json.dumps({"model_calls": 7, "tokens": 700,
                                  "runtime_seconds": 70, "github_calls": 7}),
        })
        schedule_id = (await session.execute(text(
            "SELECT id FROM schedules WHERE schedule_key='review-schedule'"
        ))).scalar_one()
        await session.execute(text("""
            INSERT INTO schedule_runs(schedule_id,scheduled_for,actual_at,task_id,result)
            VALUES(:schedule,now()-interval '5 minutes',now(),:task,'claimed')
        """), {"schedule": schedule_id, "task": lease.task_id})

    nodes = client.get("/api/agent-control/nodes", headers=OWNER).json()["data"]
    worker = next(row for row in nodes if row["workerId"] == "worker-capable")
    assert worker["capabilities"] == ["develop"]
    assert worker["activeAttempts"] == 1
    assert "expiredAttempts" in worker and "recoveryState" in worker

    cluster_response = client.get("/api/agent-control/cluster", headers=OWNER)
    assert cluster_response.status_code == 200, cluster_response.text
    cluster = cluster_response.json()["data"]
    assert cluster["leader"]["ownerId"] == "scheduler-a"
    assert cluster["leader"]["fencingToken"] == 44
    assert cluster["backlog"]["ready"] == 1
    assert cluster["recovery"]["expiredAttempts"] == 0
    assert "reconciling" in cluster["recovery"]

    schedules = client.get("/api/agent-control/schedules", headers=OWNER).json()["data"]
    schedule = next(row for row in schedules if row["scheduleKey"] == "review-schedule")
    assert schedule["recentRuns"][0]["result"] == "claimed"
    assert schedule["recentRuns"][0]["taskId"] == str(lease.task_id)

    quotas = client.get("/api/agent-control/quotas", headers=OWNER).json()["data"]
    quota = next(row for row in quotas if row["scopeKey"] == run_id)
    assert quota["budget"] == {
        "concurrency": 3, "modelCalls": 100, "tokens": 200000,
        "runtimeSeconds": 2000, "githubCalls": 200,
    }
    assert quota["reserved"]["modelCalls"] == 10
    assert quota["reserved"]["tokens"] == 100000
    assert quota["actual"] == {
        "modelCalls": 7, "tokens": 700, "runtimeSeconds": 70, "githubCalls": 7,
    }


async def test_audit_filters_stable_cursor_and_read_only_export_share_scope(
    db, run_id, client,
):
    other_run = "review-other-repository-run"
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic) VALUES(:run,2,'other')"
        ), {"run": other_run})
    audit = AuditService()
    for _index, (action, request_id, result, target_run) in enumerate([
        ("task.pause", "audit-filter-a", "allowed", run_id),
        ("task.pause", "audit-filter-b", "allowed", run_id),
        ("task.cancel", "audit-filter-c", "failed", run_id),
        ("task.pause", "audit-filter-secret", "allowed", other_run),
    ]):
        async with db.session() as session:
            await lock_audit_chain(session)
            await audit.append(
                session, actor="reviewer", action=action, resource_type="run",
                resource_id=target_run, run_id=target_run, request_id=request_id,
                result=result, payload={"secret": "never-export-payload"},
            )

    first = client.get(
        "/api/agent-control/audit?action=task.pause&result=allowed"
        "&from=2000-01-01T00%3A00%3A00Z&to=2100-01-01T00%3A00%3A00Z&limit=1",
        headers=OWNER,
    )
    assert first.status_code == 200, first.text
    assert len(first.json()["data"]) == 1
    assert first.json()["meta"]["nextCursor"]
    cursor = first.json()["meta"]["nextCursor"]
    second = client.get(
        f"/api/agent-control/audit?action=task.pause&result=allowed&limit=1&cursor={cursor}",
        headers=OWNER,
    )
    assert second.status_code == 200, second.text
    assert first.json()["data"][0]["sequence"] > second.json()["data"][0]["sequence"]

    exact = client.get(
        "/api/agent-control/audit?requestId=audit-filter-c&result=failed", headers=OWNER,
    )
    assert [row["requestId"] for row in exact.json()["data"]] == ["audit-filter-c"]
    exported = client.get(
        "/api/agent-control/audit/export?action=task.pause&result=allowed", headers=OWNER,
    )
    assert exported.status_code == 200, exported.text
    assert "attachment" in exported.headers["content-disposition"]
    exported_rows = exported.json()["data"]
    assert {row["requestId"] for row in exported_rows} == {
        "audit-filter-a", "audit-filter-b", "audit-filter-secret",
    }
    assert "never-export-payload" not in exported.text
    viewer_export = client.get(
        "/api/agent-control/audit/export?action=task.pause", headers=REPOSITORY_VIEWER,
    )
    assert viewer_export.status_code == 200
    assert {row["requestId"] for row in viewer_export.json()["data"]} == {
        "audit-filter-a", "audit-filter-b",
    }


async def test_quota_scope_allows_valid_repository_and_run_without_cross_run_leaks(
    db, client,
):
    async with db.session() as session:
        for run, repository in (("review-run-a", 1), ("review-run-b", 1), ("review-run-c", 2)):
            await session.execute(text(
                "INSERT INTO runs(run_id,repository_id,topic) VALUES(:run,:repo,:run)"
            ), {"run": run, "repo": repository})
        await session.execute(text("""
            INSERT INTO quota_accounts(scope_type,scope_key,max_tokens) VALUES
              ('repository','1',1000),('repository','2',2000),
              ('run','review-run-a',100),('run','review-run-b',200),
              ('run','review-run-c',300)
        """))

    repository_rows = client.get(
        "/api/agent-control/quotas", headers=REPOSITORY_VIEWER,
    ).json()["data"]
    assert {(row["scopeType"], row["scopeKey"]) for row in repository_rows} == {
        ("repository", "1"), ("run", "review-run-a"), ("run", "review-run-b"),
    }
    run_rows = client.get("/api/agent-control/quotas", headers=RUN_VIEWER).json()["data"]
    assert [(row["scopeType"], row["scopeKey"]) for row in run_rows] == [
        ("run", "review-run-a")
    ]


@pytest.mark.parametrize("mutation", [
    {"role": "not-a-role"},
    {"scope": {"repository_id": 1, "unknown": "x"}},
    {"scope": {"repository_id": -1}},
    {"scope": {"repository_id": "1"}},
])
def test_invalid_grant_semantics_return_422_not_state_conflict(client, mutation):
    token = secrets.token_urlsafe(32)
    # The endpoint must reject malformed semantics before consuming a valid MFA ticket.
    payload = {
        "operation": "grant", "expectedVersion": 1,
        "requestId": "review-invalid-" + secrets.token_hex(8),
        "reauthToken": token, "reason": "语义校验", "targetUserId": 9,
        "role": "operator", "scope": {"repository_id": 1},
    }
    payload.update(mutation)
    response = client.post("/api/agent-control/grants", headers=OWNER, json=payload)
    assert response.status_code == 422, response.text


async def test_chapter_replay_recovers_after_post_file_pre_registration_crash(
    db, run_id, tmp_path,
):
    run_dir = tmp_path / run_id
    run_dir.mkdir()
    updates = {"planning": {"content": {"scope": ["verified recovery"]}}}
    chapters = {"planning": {"content": {"scope": ["after crash"]}}}
    (run_dir / "chapters.json").write_text(json.dumps(chapters), encoding="utf-8")
    after_hash = _source_hash(chapters)
    manifest = {
        "document": {"revision": 3, "source_hash": after_hash, "status": "delivered"},
        "review": {"word_ready": True, "blockers": []},
        "lifecycle": {"stage": "delivered"},
        "artifacts": {"docx": str(run_dir / "result.docx")},
    }
    calls = []

    def updater(path, revision, source_hash, requested_updates):
        calls.append((revision, source_hash))
        assert dict(updates) == requested_updates
        (run_dir / "chapters.json").write_text(json.dumps(updates), encoding="utf-8")
        actual_hash = _source_hash(updates)
        result = json.loads(json.dumps(manifest))
        result["document"]["source_hash"] = actual_hash
        (run_dir / "manifest.json").write_text(json.dumps(result), encoding="utf-8")
        return result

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
    principal = Principal(1, "owner", "review-owner-session", reauth_token=token)
    operations = ControlOperations(db, runs_root=str(tmp_path), chapter_updater=updater)
    original_complete = operations._complete_request
    crashed = False

    async def inject_crash(session, request_id, response):
        nonlocal crashed
        if response.get("state") == "completed" and not crashed:
            crashed = True
            raise RuntimeError("injected post-file pre-registration crash")
        await original_complete(session, request_id, response)

    operations._complete_request = inject_crash
    with pytest.raises(RuntimeError, match="injected"):
        await operations.edit_chapters(
            principal, run_id, 2, "b" * 64, updates, "review-crash-recovery", token,
        )
    assert len(calls) == 1
    recovery_token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(recovery_token.encode()).hexdigest()})
    recovered = await operations.edit_chapters(
        principal, run_id, 2, "b" * 64, updates, "review-crash-recovery", recovery_token,
    )
    assert recovered["result"] == "completed"
    assert recovered["afterSourceHash"] == _source_hash(updates)
    assert len(calls) == 1, "verified replay must not rewrite the chapter files"
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT document_revision FROM runs WHERE run_id=:run"
        ), {"run": run_id})).scalar_one() == 3
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='chapter.edit.completed'"
        ))).scalar_one() == 1


def test_reason_is_trimmed_and_required(client):
    response = client.post(
        "/api/agent-control/tasks/00000000-0000-0000-0000-000000000000/pause",
        headers=OWNER,
        json={"expectedVersion": 1, "requestId": "review-blank-reason", "reason": "   "},
    )
    assert response.status_code == 422
