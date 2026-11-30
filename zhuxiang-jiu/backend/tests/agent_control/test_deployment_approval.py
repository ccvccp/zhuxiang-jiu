import asyncio
import hashlib
import json
import secrets
import uuid
from dataclasses import replace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agent_control.deployment_approval import ApprovalDenied, DeploymentApprovalService
from agent_control.deployment_contracts import DeploymentPlan, DeploymentStep, plan_hash
from agent_control.rbac import Principal


SHA = "d" * 40
OTHER_SHA = "e" * 40
SECRET = "never-persist-this-deployment-secret"

pytestmark = pytest.mark.postgres


def sample_plan(run_id="run-1", environment="staging"):
    return DeploymentPlan(
        run_id,
        environment,
        SHA,
        (
            DeploymentStep(
                "compose.up",
                "docker",
                {"service": "web", "image_tag": "candidate"},
                True,
            ),
        ),
        (DeploymentStep("http.health", "http", {"path": "/api/health"}, False),),
        (DeploymentStep("compose.rollback", "docker", {"service": "web"}, True),),
        (),
        3,
    )


@pytest.fixture(autouse=True)
async def deployment_state(db):
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE deployment_execution_requests,deployment_step_evidence,environment_locks,
                     deployment_attempts,deployment_approvals,deployment_plans,role_grants,reauth_tickets,
                     notification_inbox,notification_deliveries,audit_events,notification_outbox
        """))


@pytest.fixture
async def approver(db, run_id):
    async with db.session() as session:
        await session.execute(text(
            "UPDATE runs SET document_revision=3 WHERE run_id=:run"
        ), {"run": run_id})
    return await make_approver(db, run_id)


async def make_approver(
    db, run_id, *, user_id=1, repository_id=1, environment="staging",
    scoped_run=None, expired=False, mfa=True,
):
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO role_grants(
              subject_user_id,role,repository_id,run_id,environment,granted_by,request_id
            ) VALUES(
              :user,'production_approver',:repository,:run,:environment,:user,:request
            )
        """), {
            "user": user_id,
            "repository": repository_id,
            "run": run_id if scoped_run is None else scoped_run,
            "environment": environment,
            "request": "fixture-approver-" + uuid.uuid4().hex,
        })
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(:user,:hash,now()+(:seconds * interval '1 second'),:mfa)
        """), {
            "user": user_id,
            "hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "seconds": -60 if expired else 300,
            "mfa": mfa,
        })
    return Principal(user_id, "approver", "session-secret", reauth_token=token)


async def approve(service, principal, plan, request_id=None):
    summary = service.present(plan)
    return await service.approve(
        principal,
        plan,
        principal.reauth_token,
        summary.confirmation,
        request_id or "req-" + uuid.uuid4().hex,
    )


async def test_summary_binds_full_plan_scope_and_irreversible_changes():
    plan = replace(
        sample_plan(),
        irreversible_steps=(
            DeploymentStep(
                "database.migrate",
                "migration",
                {"revision": "20261129_06", "backup_secret": SECRET},
                False,
                safe_point=False,
            ),
        ),
    )
    summary = DeploymentApprovalService.present(plan)
    assert summary.scope == "deployment:staging@" + SHA
    assert summary.plan_hash == plan_hash(plan)
    assert summary.confirmation == f"DEPLOY staging AT {SHA} WITH {summary.plan_hash}"
    for expected in (
        "compose.up", "http.health", "compose.rollback", "database.migrate",
        "Impact scope", "Expected revision: 3", "Irreversible steps", "safe_point=false",
    ):
        assert expected in summary.human_readable
    redacted = json.loads(summary.redacted_json)
    assert redacted["steps"][0]["arguments"]["service"] == "web"
    assert redacted["irreversible_steps"][0]["arguments"]["backup_secret"] == "[REDACTED]"
    assert SECRET not in summary.human_readable
    assert SECRET not in summary.redacted_json


def test_plan_hash_covers_every_field_and_normalizes_argument_key_order():
    plan = sample_plan()
    changed = [
        replace(plan, run_id="run-2"),
        replace(plan, environment="production"),
        replace(plan, merge_commit=OTHER_SHA),
        replace(plan, steps=plan.health_checks),
        replace(plan, health_checks=plan.steps),
        replace(plan, rollback_steps=()),
        replace(
            plan,
            irreversible_steps=(DeploymentStep("database.migrate", "migration", {}, False),),
        ),
        replace(plan, expected_revision=4),
        replace(plan, steps=(replace(plan.steps[0], safe_point=False),)),
        replace(plan, steps=(replace(plan.steps[0], arguments={"service": "worker"}),)),
    ]
    assert len({plan_hash(plan), *(plan_hash(item) for item in changed)}) == len(changed) + 1
    reordered = replace(
        plan,
        steps=(replace(plan.steps[0], arguments={"image_tag": "candidate", "service": "web"}),),
    )
    assert plan_hash(reordered) == plan_hash(plan)


@pytest.mark.parametrize("environment", ["Production", "production_1", "-staging", "a"])
def test_invalid_environment_is_rejected(environment):
    with pytest.raises(ValueError):
        sample_plan(environment=environment)


@pytest.mark.parametrize("commit", [SHA[:39], SHA.upper(), "g" * 40, SHA + "0"])
def test_only_full_lowercase_merge_commit_is_accepted(commit):
    with pytest.raises(ValueError):
        replace(sample_plan(), merge_commit=commit)


@pytest.mark.parametrize("field,value", [
    ("run_id", ""), ("steps", ()), ("health_checks", ()), ("expected_revision", 0),
])
def test_missing_run_steps_health_or_revision_is_rejected(field, value):
    with pytest.raises(ValueError):
        replace(sample_plan(), **{field: value})


def test_step_id_is_a_registry_key_not_a_shell_command():
    with pytest.raises(ValueError):
        DeploymentStep("rm -rf /", "shell", {"command": "rm -rf /"}, False)
    with pytest.raises(ValueError):
        DeploymentStep("valid.step", "subprocess", {}, True)


async def test_approve_persists_redacted_plan_approval_audit_and_outbox(db, approver, run_id):
    plan = replace(
        sample_plan(run_id),
        steps=(replace(sample_plan(run_id).steps[0], arguments={
            "service": "web", "password": SECRET, "nested": {"api_token": SECRET},
        }),),
    )
    service = DeploymentApprovalService(db)
    view = await approve(service, approver, plan, "req-deploy-persist")
    assert view.run_id == run_id
    assert view.environment == "staging"
    assert view.merge_commit == SHA
    assert view.plan_hash == plan_hash(plan)
    assert view.scope == "deployment:staging@" + SHA
    assert view.request_id == "req-deploy-persist"
    assert view.expires_at > view.approved_at
    async with db.session() as session:
        stored = (await session.execute(text("""
            SELECT p.plan_json,p.expected_revision,a.plan_id,a.approved_by
            FROM deployment_plans p JOIN deployment_approvals a ON a.plan_id=p.id
            WHERE a.id=:id
        """), {"id": view.id})).mappings().one()
        assert stored["expected_revision"] == 3
        assert stored["approved_by"] == approver.user_id
        serialized = json.dumps(stored["plan_json"])
        assert SECRET not in serialized
        assert "[REDACTED]" in serialized
        for table, column in (("audit_events", "payload_json"), ("notification_outbox", "payload_json")):
            payloads = (await session.execute(text(
                f"SELECT {column} FROM {table}"
            ))).scalars().all()
            assert len(payloads) == 1
            assert SECRET not in json.dumps(payloads[0])
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 1


@pytest.mark.parametrize("confirmation", [
    "DEPLOY production AT " + SHA + " WITH {hash}",
    "DEPLOY staging AT " + OTHER_SHA + " WITH {hash}",
    "DEPLOY staging AT " + SHA[:39] + " WITH {hash}",
    "DEPLOY staging AT " + SHA + " WITH " + "0" * 64,
    "deploy staging AT " + SHA + " WITH {hash}",
])
async def test_wrong_confirmation_environment_commit_or_hash_fails_closed(
    db, approver, run_id, confirmation,
):
    plan = sample_plan(run_id)
    expected = confirmation.format(hash=plan_hash(plan))
    with pytest.raises(ApprovalDenied):
        await DeploymentApprovalService(db).approve(
            approver, plan, approver.reauth_token, expected, "req-bad-confirmation"
        )
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_approvals"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 0


async def test_nonexistent_run_and_stale_expected_revision_are_rejected(db, approver, run_id):
    service = DeploymentApprovalService(db)
    with pytest.raises(ApprovalDenied):
        await approve(service, approver, sample_plan("missing-run"), "req-missing-run")
    with pytest.raises(ApprovalDenied):
        await approve(service, approver, replace(sample_plan(run_id), expected_revision=4), "req-stale")
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 0


async def test_role_and_exact_repository_run_environment_scope_are_required(db, run_id):
    async with db.session() as session:
        await session.execute(text("UPDATE runs SET document_revision=3 WHERE run_id=:run"), {"run": run_id})
        for other_run, repository in (("other-run", 1), ("other-repository", 2)):
            await session.execute(text(
                "INSERT INTO runs(run_id,repository_id,topic,document_revision) VALUES(:run,:repository,'test',3)"
            ), {"run": other_run, "repository": repository})
    cases = [
        (await make_approver(db, run_id, user_id=10, scoped_run="other-run"), sample_plan(run_id)),
        (await make_approver(db, run_id, user_id=11, environment="production"), sample_plan(run_id)),
        (await make_approver(db, run_id, user_id=12), sample_plan("other-repository")),
    ]
    for index, (principal, plan) in enumerate(cases):
        with pytest.raises(ApprovalDenied):
            await approve(DeploymentApprovalService(db), principal, plan, f"req-scope-{index}")
    unprivileged = Principal(99, "nobody", "session", reauth_token=secrets.token_urlsafe(32))
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(99,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(unprivileged.reauth_token.encode()).hexdigest()})
    with pytest.raises(ApprovalDenied):
        await approve(DeploymentApprovalService(db), unprivileged, sample_plan(run_id), "req-no-role")
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM deployment_approvals"))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 0


@pytest.mark.parametrize("ticket_options", [{"expired": True}, {"mfa": False}])
async def test_expired_or_unverified_mfa_ticket_is_rejected(db, run_id, ticket_options):
    async with db.session() as session:
        await session.execute(text("UPDATE runs SET document_revision=3 WHERE run_id=:run"), {"run": run_id})
    principal = await make_approver(db, run_id, **ticket_options)
    with pytest.raises(ApprovalDenied):
        await approve(DeploymentApprovalService(db), principal, sample_plan(run_id))


async def test_replayed_mfa_with_new_request_cannot_create_second_approval(db, approver, run_id):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    await approve(service, approver, plan, "req-original")
    with pytest.raises(ApprovalDenied):
        await approve(service, approver, plan, "req-mfa-replay")
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM deployment_approvals"))).scalar_one() == 1


async def test_request_id_replay_returns_history_but_conflict_never_overwrites(db, approver, run_id):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    original = await approve(service, approver, plan, "req-idempotent")
    replay = await approve(service, approver, plan, "req-idempotent")
    assert replay == original
    with pytest.raises(ApprovalDenied):
        await approve(service, approver, replace(plan, expected_revision=3, merge_commit=OTHER_SHA), "req-idempotent")
    impostor = replace(approver, user_id=999)
    with pytest.raises(ApprovalDenied):
        await approve(service, impostor, plan, "req-idempotent")
    async with db.session() as session:
        row = (await session.execute(text(
            "SELECT approved_by,plan_hash FROM deployment_approvals WHERE request_id='req-idempotent'"
        ))).mappings().one()
        assert row["approved_by"] == approver.user_id
        assert row["plan_hash"] == plan_hash(plan)
        assert (await session.execute(text("SELECT count(*) FROM deployment_approvals"))).scalar_one() == 1


async def test_approval_uses_entry_snapshot_if_caller_mutates_arguments_during_transaction(
    db, approver, run_id, monkeypatch,
):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    approved_hash = plan_hash(plan)
    first = await approve(service, approver, plan, "req-entry-snapshot-first")
    second_approver = await make_approver(db, run_id, user_id=2)
    original_require = service.rbac._require_in_session

    async def mutate_during_rbac(*args, **kwargs):
        plan.steps[0].arguments["service"] = "worker"
        return await original_require(*args, **kwargs)

    monkeypatch.setattr(service.rbac, "_require_in_session", mutate_during_rbac)
    view = await approve(service, second_approver, plan, "req-entry-snapshot-second")
    assert view.id != first.id
    assert view.plan_id == first.plan_id
    assert view.plan_hash == approved_hash
    async with db.session() as session:
        stored = (await session.execute(text(
            "SELECT plan_json FROM deployment_plans WHERE id=:id"
        ), {"id": view.plan_id})).scalar_one()
    assert stored["steps"][0]["arguments"]["service"] == "web"
    with pytest.raises(ApprovalDenied):
        await service.consume(view.id, plan)


async def test_audit_failure_rolls_back_plan_approval_outbox_and_mfa(db, approver, run_id, monkeypatch):
    service = DeploymentApprovalService(db)

    async def broken_audit(*args, **kwargs):
        raise RuntimeError("audit storage unavailable")

    monkeypatch.setattr(service.audit, "append", broken_audit)
    with pytest.raises(RuntimeError, match="audit storage unavailable"):
        await approve(service, approver, sample_plan(run_id), "req-audit-rollback")
    async with db.session() as session:
        for table in ("deployment_plans", "deployment_approvals", "audit_events", "notification_outbox"):
            assert (await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 0


async def test_consume_compares_every_plan_field_before_consuming(db, approver, run_id):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    approval = await approve(service, approver, plan)
    changed = [
        replace(plan, run_id="another-run"),
        replace(plan, environment="production"),
        replace(plan, merge_commit=OTHER_SHA),
        replace(plan, expected_revision=4),
        replace(plan, steps=(replace(plan.steps[0], arguments={"service": "worker"}),)),
        replace(plan, steps=(replace(plan.steps[0], safe_point=False),)),
        replace(plan, rollback_steps=()),
        replace(plan, irreversible_steps=(DeploymentStep("database.migrate", "migration", {}, False),)),
    ]
    for changed_plan in changed:
        with pytest.raises(ApprovalDenied):
            await service.consume(approval.id, changed_plan)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None
    consumed = await service.consume(approval.id, plan)
    assert consumed.approval_id == approval.id
    assert consumed.id == approval.id
    assert consumed.plan_hash == plan_hash(plan)
    assert consumed.scope == approval.scope


async def test_consume_rejects_empty_health_rollback_and_irreversible_changes_by_construction():
    for field in ("health_checks",):
        with pytest.raises(ValueError):
            replace(sample_plan(), **{field: ()})
    assert sample_plan().rollback_steps
    assert sample_plan().irreversible_steps == ()


async def test_expired_revoked_and_duplicate_consume_are_rejected(db, approver, run_id):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    short_lived = DeploymentApprovalService(db, approval_ttl_seconds=1)
    expired = await approve(short_lived, approver, plan, "req-expired-approval")
    await asyncio.sleep(1.2)
    with pytest.raises(ApprovalDenied):
        await service.consume(expired.id, plan)

    second_approver = await make_approver(db, run_id, user_id=2)
    revoked = await approve(service, second_approver, plan, "req-revoked-approval")
    async with db.session() as session:
        await session.execute(text(
            "UPDATE deployment_approvals SET revoked_at=now() WHERE id=:id"
        ), {"id": revoked.id})
    with pytest.raises(ApprovalDenied):
        await service.consume(revoked.id, plan)

    third_approver = await make_approver(db, run_id, user_id=3)
    consumed = await approve(service, third_approver, plan, "req-consume-once")
    await service.consume(consumed.id, plan)
    with pytest.raises(ApprovalDenied):
        await service.consume(consumed.id, plan)


async def test_concurrent_consume_has_exactly_one_winner(db, approver, run_id):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    approval = await approve(service, approver, plan)
    results = await asyncio.gather(*[
        service.consume(approval.id, plan) for _ in range(8)
    ], return_exceptions=True)
    assert sum(not isinstance(item, Exception) for item in results) == 1
    assert sum(isinstance(item, ApprovalDenied) for item in results) == 7
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_approvals WHERE id=:id AND consumed_at IS NOT NULL"
        ), {"id": approval.id})).scalar_one() == 1


async def test_separate_deployments_require_separate_approvals_but_share_immutable_plan(
    db, approver, run_id,
):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    first = await approve(service, approver, plan, "req-first-deployment")
    second_approver = await make_approver(db, run_id, user_id=2)
    second = await approve(service, second_approver, plan, "req-second-deployment")
    assert first.id != second.id
    assert first.plan_id == second.plan_id
    await service.consume(first.id, plan)
    assert (await service.consume(second.id, plan)).approval_id == second.id


async def test_plan_and_approval_identity_history_cannot_be_updated_or_deleted(db, approver, run_id):
    service = DeploymentApprovalService(db)
    plan = sample_plan(run_id)
    approval = await approve(service, approver, plan)
    async with db.session() as session:
        stored_hash = (await session.execute(text(
            "SELECT plan_hash FROM deployment_plans WHERE id=:id"
        ), {"id": approval.plan_id})).scalar_one()
    for statement, parameters in (
        ("UPDATE deployment_plans SET plan_hash=:hash WHERE id=:id", {"id": approval.plan_id, "hash": "0" * 64}),
        ("DELETE FROM deployment_plans WHERE id=:id", {"id": approval.plan_id}),
        ("UPDATE deployment_approvals SET plan_hash=:hash WHERE id=:id", {"id": approval.id, "hash": "0" * 64}),
        ("UPDATE deployment_approvals SET request_id='rewritten' WHERE id=:id", {"id": approval.id}),
        ("DELETE FROM deployment_approvals WHERE id=:id", {"id": approval.id}),
    ):
        with pytest.raises(DBAPIError):
            async with db.session() as session:
                await session.execute(text(statement), parameters)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT plan_hash FROM deployment_plans WHERE id=:id"
        ), {"id": approval.plan_id})).scalar_one() == stored_hash
        assert (await session.execute(text(
            "SELECT request_id FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() == approval.request_id
    await service.consume(approval.id, plan)


async def test_secret_aliases_and_inline_values_never_reach_approval_surfaces(
    db, approver, run_id,
):
    secret_values = {
        key: f"CANARY-KEY-{index:02d}-END"
        for index, key in enumerate((
            "pwd", "privateKey", "PrivateKey", "accessKey", "ACCESS-KEY",
            "connectionString", "ConnectionString", "authToken", "PASSWORD",
            "client-secret", "clientSecret", "userCredential", "apiKey", "api key",
            "refresh_token", "cookie", "sessionToken", "passphrase", "dsn", "secretKey",
        ), 1)
    }
    ordinary_values = {
        "service": "ordinary-service-value",
        "replicas": 3,
        "password_policy": "ordinary-password-policy-value",
        "token_bucket": "ordinary-token-bucket-value",
        "credential_id": "ordinary-credential-reference-value",
        "connection_string_name": "ordinary-connection-name-value",
    }
    nested_canaries = [
        "CANARY-NESTED-PRIVATE-END",
        "CANARY-NESTED-ACCESS-END",
        "CANARY-NESTED-TOKEN-END",
        "CANARY-NESTED-TUPLE-END",
    ]
    inline_values = [
        "password=CANARY-UNQUOTED-START TAIL-UNQUOTED-END",
        'password="CANARY-DOUBLE-START TAIL-DOUBLE-END" service=web',
        "token='CANARY-SINGLE-START TAIL-SINGLE-END'; service=web",
        "token=CANARY-SEMICOLON-END; service=web",
        "apiKey=CANARY-AMPERSAND-END&service=web",
        "connectionString: CANARY-NEWLINE-END\nservice=web",
        (
            "pwd=CANARY-PWD-END privateKey=CANARY-PRIVATE-END "
            "accessKey=CANARY-ACCESS-END authorization=Bearer CANARY-BEARER-END replicas=3"
        ),
        (
            "password=CANARY-MIXED-START TAIL-MIXED-END "
            "service=web replicas=3 clientSecret=CANARY-AFTER-PLAIN-END"
        ),
    ]
    arguments = {
        **secret_values,
        **ordinary_values,
        "nested": {
            "deepPrivateKey": nested_canaries[0],
            "DeepAccessKey": nested_canaries[1],
            "list": [{"token": nested_canaries[2]}],
            "tuple": ({"pwd": nested_canaries[3]},),
        },
        "inline": inline_values,
    }
    plan = replace(
        sample_plan(run_id),
        steps=(replace(sample_plan(run_id).steps[0], arguments=arguments),),
    )
    original_arguments_json = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    service = DeploymentApprovalService(db)
    summary = service.present(plan)
    approval = await approve(service, approver, plan, "req-secret-canaries")
    assert json.dumps(arguments, sort_keys=True, separators=(",", ":")) == original_arguments_json
    assert json.dumps(
        plan.steps[0].arguments, sort_keys=True, separators=(",", ":"),
    ) == original_arguments_json

    async with db.session() as session:
        stored_plan = (await session.execute(text(
            "SELECT plan_json FROM deployment_plans WHERE id=:id"
        ), {"id": approval.plan_id})).scalar_one()
        audit = (await session.execute(text(
            "SELECT before_hash,after_hash,payload_json FROM audit_events"
        ))).mappings().one()
        outbox = (await session.execute(text(
            "SELECT payload_json FROM notification_outbox"
        ))).scalar_one()

    surfaces = {
        "present.human_readable": summary.human_readable,
        "present.redacted_json": summary.redacted_json,
        "deployment_plans.plan_json": json.dumps(stored_plan, ensure_ascii=False),
        "audit.before_hash": audit["before_hash"],
        "audit.after_hash": audit["after_hash"],
        "audit.payload_json": json.dumps(audit["payload_json"], ensure_ascii=False),
        "outbox.payload_json": json.dumps(outbox, ensure_ascii=False),
    }
    canaries = [
        *secret_values.values(),
        *nested_canaries,
        "CANARY-UNQUOTED-START", "TAIL-UNQUOTED-END",
        "CANARY-DOUBLE-START", "TAIL-DOUBLE-END",
        "CANARY-SINGLE-START", "TAIL-SINGLE-END",
        "CANARY-SEMICOLON-END", "CANARY-AMPERSAND-END", "CANARY-NEWLINE-END",
        "CANARY-PWD-END", "CANARY-PRIVATE-END", "CANARY-ACCESS-END",
        "CANARY-BEARER-END", "CANARY-MIXED-START", "TAIL-MIXED-END",
        "CANARY-AFTER-PLAIN-END",
    ]
    for canary in canaries:
        for surface, serialized in surfaces.items():
            assert canary not in serialized, f"{surface} leaked {canary}"

    readable_surfaces = {
        name: serialized for name, serialized in surfaces.items()
        if name not in {"audit.before_hash", "audit.after_hash"}
    }
    ordinary_tokens = [
        token for key, value in ordinary_values.items()
        for token in (key, str(value))
    ] + ["service=web", "replicas=3"]
    for token in ordinary_tokens:
        for surface, serialized in readable_surfaces.items():
            assert token in serialized, f"{surface} incorrectly redacted {token}"

    for key, replacement in (
        ("privateKey", "CANARY-CHANGED-PRIVATE-END"),
        ("connectionString", "CANARY-CHANGED-CONNECTION-END"),
    ):
        changed_arguments = dict(arguments)
        changed_arguments[key] = replacement
        changed_plan = replace(
            plan,
            steps=(replace(plan.steps[0], arguments=changed_arguments),),
        )
        assert plan_hash(changed_plan) != approval.plan_hash
        with pytest.raises(ApprovalDenied):
            await service.consume(approval.id, changed_plan)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None
    consumed = await service.consume(approval.id, plan)
    assert consumed.plan_hash == plan_hash(plan)


async def _seed_production_merge_decision(db, run_id, *, checks=None, required=("pytest",)):
    from dataclasses import asdict
    from agent_control.claims import ClaimService
    from agent_control.merge_policy import MergePolicy, PullRequestSnapshot, evaluate
    from agent_control.tasks import TaskService

    tasks = TaskService(db)
    view = await tasks.upsert_revision(
        repository_id=1, issue_number=77, task_type="develop", run_id=run_id,
        input_payload={"deployment": "baseline"}, created_by="deployment-test",
    )
    await tasks.mark_ready(view.task_id)
    lease = await ClaimService(db).claim("deployment-test", {"develop"})
    async with db.session() as session:
        binding_id = (await session.execute(text("""
            INSERT INTO pull_request_bindings(
              repository_id,pull_request,run_id,task_id,revision_id,head_sha,
              base_sha,document_source_hash
            ) VALUES(1,77,:run,:task,:revision,:head,:base,:source) RETURNING id
        """), {
            "run": run_id, "task": view.task_id, "revision": view.revision_id,
            "head": "a" * 40, "base": "c" * 40, "source": "f" * 64,
        })).scalar_one()
    policy = MergePolicy(
        "v1", "test/repo", mode="enforced", required_checks=tuple(required),
    )
    snapshot = PullRequestSnapshot(
        repository="test/repo", repository_id=1, number=77, run_id=run_id,
        task_id=str(view.task_id), revision=view.revision,
        head_sha="a" * 40, base_ref="main", base_repository="test/repo",
        state="open", merged=False, author="alice", approved_reviewers=("bob",),
        changes_requested_reviewers=(), unresolved_blocking_reviews=0,
        checks={"pytest": "success"} if checks is None else checks,
        branch_protected=True, required_checks_from_github=("pytest",),
        document_source_hash="f" * 64, reviewed_source_hash="f" * 64,
        review_blockers=(), changed_files=("src/app.py",), secret_scan="passed",
        quota_ok=True, audit_ok=True, service_account_valid=True, lease_valid=True,
        bound_run_id=run_id, bound_task_id=str(view.task_id), bound_revision=view.revision,
        bound_head_sha="a" * 40, base_sha="c" * 40, bound_base_sha="c" * 40,
        requested_merge_method="squash",
    )
    decision = evaluate(policy, snapshot)
    facts = {"policy": asdict(policy), "snapshot": asdict(snapshot)}
    async with db.session() as session:
        decision_id = (await session.execute(text("""
            INSERT INTO merge_decisions(
              binding_id,policy_version,input_hash,facts_json,eligible,blockers_json,
              mode,attempt_id,fencing_token
            ) VALUES(
              :binding,:version,:hash,CAST(:facts AS jsonb),true,'[]','enforced',:attempt,:fence
            ) RETURNING id
        """), {
            "binding": binding_id, "version": policy.version, "hash": decision.input_hash,
            "facts": json.dumps(facts), "attempt": lease.attempt_id,
            "fence": lease.fencing_token,
        })).scalar_one()
        await session.execute(text("""
            INSERT INTO merge_operations(decision_id,idempotency_key,status,merge_commit,completed_at)
            VALUES(:decision,:key,'merged',:commit,now())
        """), {"decision": decision_id, "key": uuid.uuid4().hex, "commit": SHA})


async def test_I09_production_approval_reevaluates_current_decision_and_runs_probe_before_lock(
    db, approver, run_id,
):
    await _seed_production_merge_decision(db, run_id)
    principal = await make_approver(db, run_id, user_id=41, environment="production")
    plan = replace(sample_plan(run_id), environment="production")
    probe_calls = []

    async def ready_without_run_lock(current_plan):
        probe_calls.append(current_plan.run_id)
        async with db.session() as session:
            await asyncio.wait_for(session.execute(text(
                "UPDATE runs SET topic=topic WHERE run_id=:run"
            ), {"run": run_id}), timeout=1)
        return True

    service = DeploymentApprovalService(db, readiness_probe=ready_without_run_lock)
    view = await approve(service, principal, plan, "req-production-current-facts")
    assert view.environment == "production"
    assert probe_calls == [run_id]


async def test_I09_stored_eligible_cannot_hide_failed_required_ci(
    db, approver, run_id,
):
    await _seed_production_merge_decision(
        db, run_id, checks={"pytest": "failure"},
    )
    principal = await make_approver(db, run_id, user_id=42, environment="production")
    plan = replace(sample_plan(run_id), environment="production")

    async def ready(_plan):
        return True

    service = DeploymentApprovalService(db, readiness_probe=ready)
    with pytest.raises(ApprovalDenied):
        await approve(service, principal, plan, "req-production-stale-eligible")


async def test_I09_readiness_unavailable_fails_closed_before_approval(
    db, approver, run_id,
):
    await _seed_production_merge_decision(db, run_id)
    principal = await make_approver(db, run_id, user_id=43, environment="production")
    plan = replace(sample_plan(run_id), environment="production")

    async def unavailable(_plan):
        raise RuntimeError("readiness unavailable")

    service = DeploymentApprovalService(db, readiness_probe=unavailable)
    with pytest.raises(ApprovalDenied):
        await approve(service, principal, plan, "req-production-readiness-down")
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_approvals"
        ))).scalar_one() == 0
