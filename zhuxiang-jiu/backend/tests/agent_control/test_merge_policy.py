from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError, replace
import re

import pytest

from agent_control.emergency_stop import EmergencyStopService
from agent_control.merge_policy import MergePolicy, PullRequestSnapshot, evaluate


SHA = "a" * 40
REPOSITORY = "test/agent-control-smoke"


def passing_snapshot():
    return PullRequestSnapshot(
        repository=REPOSITORY,
        repository_id=99,
        number=12,
        run_id="run-1",
        task_id="task-1",
        revision=2,
        head_sha=SHA,
        base_ref="main",
        base_repository=REPOSITORY,
        state="open",
        merged=False,
        author="alice",
        approved_reviewers=("bob",),
        changes_requested_reviewers=(),
        unresolved_blocking_reviews=0,
        checks={"pytest": "success", "ruff": "success"},
        branch_protected=True,
        required_checks_from_github=("pytest", "ruff"),
        document_source_hash="doc-1",
        reviewed_source_hash="doc-1",
        review_blockers=(),
        changed_files=("src/example.py",),
        secret_scan="passed",
        quota_ok=True,
        audit_ok=True,
        service_account_valid=True,
        lease_valid=True,
        bound_run_id="run-1",
        bound_task_id="task-1",
        bound_revision=2,
        bound_head_sha=SHA,
        base_sha="c" * 40,
        bound_base_sha="c" * 40,
        requested_merge_method="squash",
    )


def enforced_policy(**changes):
    values = {
        "version": "v1",
        "repository": REPOSITORY,
        "mode": "enforced",
        "required_checks": ("pytest", "ruff"),
    }
    values.update(changes)
    return MergePolicy(**values)


def test_all_gates_pass_only_for_current_non_redline_snapshot():
    decision = evaluate(enforced_policy(), passing_snapshot())
    assert decision.eligible is True
    assert decision.blockers == ()


def test_policy_is_off_by_default():
    policy = MergePolicy("v1", REPOSITORY)
    decision = evaluate(policy, passing_snapshot())
    assert decision.eligible is False
    assert "policy_disabled" in decision.blockers


@pytest.mark.parametrize(
    ("change", "blocker"),
    [
        ({"repository": "other/repository"}, "repository_mismatch"),
        ({"base_repository": "other/repository"}, "repository_mismatch"),
        ({"base_ref": "develop"}, "invalid_base_or_state"),
        ({"state": "closed"}, "invalid_base_or_state"),
        ({"merged": True}, "invalid_base_or_state"),
        ({"repository_id": 0}, "invalid_pull_request"),
        ({"number": 0}, "invalid_pull_request"),
        ({"head_sha": "b" * 40}, "head_binding_mismatch"),
        ({"bound_head_sha": "b" * 40}, "head_binding_mismatch"),
        ({"head_sha": "a" * 39, "bound_head_sha": "a" * 39}, "invalid_head_sha"),
        ({"head_sha": "A" * 40, "bound_head_sha": "A" * 40}, "invalid_head_sha"),
        ({"head_sha": "g" * 40, "bound_head_sha": "g" * 40}, "invalid_head_sha"),
        ({"run_id": ""}, "invalid_run_binding"),
        ({"task_id": ""}, "invalid_run_binding"),
        ({"revision": 0}, "invalid_run_binding"),
        ({"bound_run_id": ""}, "invalid_run_binding"),
        ({"bound_task_id": ""}, "invalid_run_binding"),
        ({"bound_revision": 0}, "invalid_run_binding"),
        ({"bound_run_id": "run-2"}, "run_binding_mismatch"),
        ({"bound_task_id": "task-2"}, "run_binding_mismatch"),
        ({"bound_revision": 3}, "run_binding_mismatch"),
        ({"branch_protected": False}, "branch_not_protected"),
        ({"checks": {"pytest": "failure", "ruff": "success"}}, "required_checks_not_green"),
        ({"checks": {"ruff": "success"}}, "required_checks_not_green"),
        ({"required_checks_from_github": ("pytest", "ruff", "coverage")}, "required_checks_not_green"),
        ({"approved_reviewers": ()}, "independent_review_blocked"),
        ({"approved_reviewers": ("alice",)}, "independent_review_blocked"),
        ({"changes_requested_reviewers": ("carol",)}, "independent_review_blocked"),
        ({"unresolved_blocking_reviews": 1}, "independent_review_blocked"),
        ({"review_blockers": ("critical",)}, "document_review_stale"),
        ({"document_source_hash": "doc-2"}, "document_review_stale"),
        ({"reviewed_source_hash": "doc-2"}, "document_review_stale"),
        ({"secret_scan": "failed"}, "secret_scan_failed"),
        ({"secret_scan": True}, "secret_scan_failed"),
        ({"quota_ok": False}, "quota_ok_failed"),
        ({"audit_ok": False}, "audit_ok_failed"),
        ({"service_account_valid": False}, "service_account_valid_failed"),
        ({"lease_valid": False}, "lease_valid_failed"),
    ],
)
def test_every_hard_gate_fails_closed(change, blocker):
    decision = evaluate(enforced_policy(), replace(passing_snapshot(), **change))
    assert decision.eligible is False
    assert blocker in decision.blockers


@pytest.mark.parametrize("mode", ["off", "disabled", "", None])
def test_only_shadow_and_enforced_modes_can_be_eligible(mode):
    decision = evaluate(enforced_policy(mode=mode), passing_snapshot())
    assert decision.eligible is False
    assert "policy_disabled" in decision.blockers


def test_no_required_checks_is_not_a_pass():
    snapshot = replace(
        passing_snapshot(), required_checks_from_github=(), checks={},
    )
    decision = evaluate(enforced_policy(required_checks=()), snapshot)
    assert decision.eligible is False
    assert "required_checks_not_green" in decision.blockers


def test_invalid_policy_metadata_and_merge_method_fail_closed():
    for policy in (
        enforced_policy(version=""),
        enforced_policy(repository=""),
        enforced_policy(merge_method="fast-forward"),
    ):
        decision = evaluate(policy, passing_snapshot())
        assert decision.eligible is False
        assert "invalid_policy" in decision.blockers


@pytest.mark.parametrize(
    "path",
    [
        "auth/service.py",
        "src/auth/service.py",
        "backend/authentication.py",
        "auth.py",
        "payment/service.py",
        "src/payments/gateway.py",
        "backend/payment_gateway.py",
        "payment.py",
        "config/production.yaml",
        "backend/config/production.yaml",
        ".env.production",
        "backend/.env.production",
        "docker-compose.prod.yml",
        "backend/docker-compose.prod.yml",
        "migrations/versions/001_initial.py",
        "backend/migrations/versions/001_initial.py",
        "alembic/versions/001_initial.py",
        ".github/workflows/ci.yml",
        "scripts/deploy.sh",
        "deploy.sh",
        "deployment/release.py",
        "permissions/policy.json",
        "src/permission_policy.py",
        "agent_control/rbac.py",
        "agent_control/merge_policy.py",
        ".github/CODEOWNERS",
    ],
)
def test_redline_paths_cover_root_and_nested_directory_shapes(path):
    decision = evaluate(
        enforced_policy(), replace(passing_snapshot(), changed_files=(path,)),
    )
    assert decision.eligible is False
    assert "redline_path" in decision.blockers


def test_redline_matching_normalizes_windows_and_relative_paths():
    snapshot = replace(
        passing_snapshot(), changed_files=(r".\backend\migrations\versions\001.py",),
    )
    assert "redline_path" in evaluate(enforced_policy(), snapshot).blockers


def test_custom_redline_globs_are_honored():
    snapshot = replace(passing_snapshot(), changed_files=("docs/public.md",))
    policy = enforced_policy(redline_globs=("docs/**",))
    assert "redline_path" in evaluate(policy, snapshot).blockers


def test_decision_input_hash_is_stable_and_covers_all_facts():
    snapshot = passing_snapshot()
    first = evaluate(enforced_policy(), snapshot)
    reordered_checks = replace(
        snapshot, checks={"ruff": "success", "pytest": "success"},
    )
    assert re.fullmatch(r"[0-9a-f]{64}", first.input_hash)
    assert evaluate(enforced_policy(), snapshot).input_hash == first.input_hash
    assert evaluate(enforced_policy(), reordered_checks).input_hash == first.input_hash
    changed = replace(snapshot, quota_ok=False)
    assert evaluate(enforced_policy(), changed).input_hash != first.input_hash
    assert evaluate(enforced_policy(version="v2"), snapshot).input_hash != first.input_hash


def test_snapshot_and_decision_are_immutable():
    snapshot = passing_snapshot()
    decision = evaluate(enforced_policy(), snapshot)
    with pytest.raises(FrozenInstanceError):
        snapshot.head_sha = "b" * 40
    with pytest.raises(FrozenInstanceError):
        decision.eligible = False


def test_blockers_are_sorted_deduplicated_and_do_not_echo_fact_values():
    secret = "CANARY_SECRET_MUST_NOT_BE_ECHOED"
    snapshot = replace(
        passing_snapshot(),
        repository="other/repository",
        base_repository="other/repository",
        review_blockers=(secret,),
        quota_ok=False,
    )
    decision = evaluate(enforced_policy(), snapshot)
    assert decision.blockers == tuple(sorted(set(decision.blockers)))
    assert secret not in repr(decision)


class _BrokenDatabase:
    @asynccontextmanager
    async def session(self):
        raise RuntimeError("database unavailable")
        yield


@pytest.mark.parametrize(
    ("repository_id", "environment"),
    [("", ""), ("99", ""), ("", "production"), ("99", "production")],
)
async def test_emergency_stop_database_failure_is_always_closed(
    repository_id, environment,
):
    service = EmergencyStopService(_BrokenDatabase())
    assert await service.is_stopped(repository_id, environment) is None


@pytest.mark.postgres
async def test_auto_merge_migration_creates_all_persistent_tables(db):
    from sqlalchemy import text

    async with db.session() as session:
        tables = (await session.execute(text("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema='public' AND table_name=ANY(:names)
        """), {"names": [
            "policies", "pull_request_bindings", "merge_decisions",
            "merge_operations", "emergency_stops",
        ]})).scalars().all()
    assert set(tables) == {
        "policies", "pull_request_bindings", "merge_decisions",
        "merge_operations", "emergency_stops",
    }


@pytest.mark.postgres
async def test_emergency_stop_uses_global_repository_and_environment_scopes(db):
    from sqlalchemy import text

    service = EmergencyStopService(db)
    async with db.session() as session:
        await session.execute(text("TRUNCATE emergency_stops"))
    assert await service.is_stopped("99", "production") is False

    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
            VALUES
              ('global','',false,'disabled global','owner'),
              ('repository','99',true,'repository incident','owner'),
              ('environment','staging',true,'staging incident','owner')
        """))
    assert await service.is_stopped("99", "production") is True
    assert await service.is_stopped("100", "production") is False
    assert await service.is_stopped("100", "staging") is True
    assert await service.is_stopped("100", "production") is False

    async with db.session() as session:
        await session.execute(text("""
            UPDATE emergency_stops SET enabled=true WHERE scope_type='global'
        """))
    assert await service.is_stopped("100", "production") is True
    async with db.session() as session:
        await session.execute(text("TRUNCATE emergency_stops"))


async def _insert_binding(db):
    from uuid import uuid4
    from sqlalchemy import text

    run_id = "merge-test-" + uuid4().hex
    task_id = uuid4()
    revision_id = uuid4()
    binding_id = uuid4()
    async with db.session() as session:
        await session.execute(text("TRUNCATE emergency_stops, policies"))
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic) VALUES(:run,99,'merge test')"
        ), {"run": run_id})
        await session.execute(text("""
            INSERT INTO tasks(id,run_id,repository_id,issue_number,task_type)
            VALUES(:task,:run,99,12,'develop')
        """), {"task": task_id, "run": run_id})
        await session.execute(text("""
            INSERT INTO task_revisions(
              id,task_id,revision,dedupe_key,input_json,input_hash,created_reason,created_by
            ) VALUES(
              :revision,:task,2,:dedupe,'{}',:hash,'test','owner'
            )
        """), {
            "revision": revision_id,
            "task": task_id,
            "dedupe": "merge-test-" + uuid4().hex,
            "hash": "d" * 64,
        })
        await session.execute(text("""
            INSERT INTO pull_request_bindings(
              id,repository_id,pull_request,run_id,task_id,revision_id,head_sha,
              base_sha,document_source_hash
            ) VALUES(
              :binding,99,12,:run,:task,:revision,:head,:base,'doc-1'
            )
        """), {
            "binding": binding_id,
            "run": run_id,
            "task": task_id,
            "revision": revision_id,
            "head": SHA,
            "base": BASE_SHA,
        })
    return binding_id


@pytest.mark.postgres
async def test_policies_default_off_and_decision_facts_are_versioned(db):
    import json
    from dataclasses import asdict
    from sqlalchemy import text

    binding_id = await _insert_binding(db)
    snapshot = passing_snapshot()
    decision = evaluate(enforced_policy(), snapshot)
    facts = json.loads(json.dumps({
        "policy": asdict(enforced_policy()), "snapshot": asdict(snapshot),
    }))
    other_facts = json.loads(json.dumps({
        **facts, "snapshot": asdict(replace(snapshot, quota_ok=False)),
    }))
    async with db.session() as session:
        policy_id = (await session.execute(text("""
            INSERT INTO policies(policy_key,version,config_json,created_by)
            VALUES('auto-merge:test/agent-control-smoke','v1','{}','owner')
            RETURNING id,enabled
        """))).mappings().one()
        assert policy_id["enabled"] is False
        for input_hash, payload in (
            (decision.input_hash, facts), ("e" * 64, other_facts),
        ):
            await session.execute(text("""
                INSERT INTO merge_decisions(
                  binding_id,policy_version,input_hash,facts_json,eligible,blockers_json,
                  mode,fencing_token
                ) VALUES(
                  :binding,'v1',:hash,CAST(:facts AS jsonb),:eligible,'[]','shadow',1
                )
            """), {
                "binding": binding_id,
                "hash": input_hash,
                "facts": json.dumps(payload),
                "eligible": input_hash == decision.input_hash,
            })
        await session.execute(text("""
            INSERT INTO merge_decisions(
              binding_id,policy_version,input_hash,facts_json,eligible,blockers_json,
              mode,fencing_token
            ) VALUES(
              :binding,'v1',:hash,CAST(:conflicting_facts AS jsonb),false,'[]','shadow',1
            )
            ON CONFLICT(binding_id,policy_version,input_hash) DO NOTHING
        """), {
            "binding": binding_id,
            "hash": decision.input_hash,
            "conflicting_facts": '{"overwritten":true}',
        })

    async with db.session() as session:
        rows = (await session.execute(text("""
            SELECT input_hash,facts_json FROM merge_decisions
            WHERE binding_id=:binding ORDER BY decided_at,id
        """), {"binding": binding_id})).mappings().all()
        assert len(rows) == 2
        stored = {row["input_hash"]: row["facts_json"] for row in rows}
        assert stored[decision.input_hash] == facts
        assert stored["e" * 64] == other_facts
        assert "overwritten" not in stored[decision.input_hash]
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox"
        ))).scalar_one() == 0


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("statement", "parameters"),
    [
        (
            """INSERT INTO pull_request_bindings(
                 repository_id,pull_request,run_id,task_id,revision_id,head_sha,
                 base_sha,document_source_hash
               ) SELECT repository_id,13,run_id,task_id,revision_id,:head,:base,'doc-1'
                 FROM pull_request_bindings WHERE id=:binding""",
            {"head": "A" * 40, "base": "c" * 40},
        ),
        (
            """INSERT INTO pull_request_bindings(
                 repository_id,pull_request,run_id,task_id,revision_id,head_sha,
                 base_sha,document_source_hash
               ) SELECT repository_id,13,run_id,task_id,revision_id,:head,:base,'doc-1'
                 FROM pull_request_bindings WHERE id=:binding""",
            {"head": SHA, "base": "C" * 40},
        ),
        (
            """INSERT INTO merge_operations(decision_id,idempotency_key,status)
               SELECT id,:key,'unknown' FROM merge_decisions WHERE binding_id=:binding""",
            {"key": "invalid-status"},
        ),
        (
            """INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
               VALUES('organization','99',true,'invalid','owner')""",
            {},
        ),
    ],
)
async def test_persistent_safety_constraints_reject_invalid_facts(
    db, statement, parameters,
):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    binding_id = await _insert_binding(db)
    if "merge_operations" in statement:
        async with db.session() as session:
            await session.execute(text("""
                INSERT INTO merge_decisions(
                  binding_id,policy_version,input_hash,facts_json,eligible,blockers_json,
                  mode,fencing_token
                ) VALUES(:binding,'v1',:hash,'{}',false,'[]','off',1)
            """), {"binding": binding_id, "hash": "f" * 64})
    with pytest.raises(IntegrityError):
        async with db.session() as session:
            await session.execute(text(statement), {
                **parameters, "binding": binding_id,
            })


@pytest.mark.parametrize(
    "path",
    [
        "billing/stripe.py",
        "src/checkout/service.py",
        "production/settings.py",
        "settings/production.py",
        "config/prod.py",
        "prod.config.js",
        "db/migrate/001_create_users.sql",
        "iam/policy.json",
        ".gitlab-ci.yml",
        "Jenkinsfile",
        "k8s/production/service.yaml",
        "helm/values.yaml",
    ],
)
def test_redlines_cover_common_ci_billing_production_and_iam_layouts(path):
    snapshot = replace(passing_snapshot(), changed_files=(path,))
    decision = evaluate(enforced_policy(), snapshot)
    assert decision.eligible is False
    assert "redline_path" in decision.blockers


@pytest.mark.parametrize(
    "reviewers",
    [
        ("",),
        ("   ",),
        "bob",
        {"bob": "not-a-reviewer-collection"},
        {"bob"},
        frozenset({"bob"}),
        b"bob",
        object(),
        ("bob", None),
        42,
        None,
    ],
)
def test_malformed_approved_reviewers_fail_closed_without_raising(reviewers):
    snapshot = replace(passing_snapshot(), approved_reviewers=reviewers)
    decision = evaluate(enforced_policy(), snapshot)
    assert decision.eligible is False
    assert "independent_review_blocked" in decision.blockers


@pytest.mark.parametrize("author", ["alice", " alice "])
def test_reviewer_identifiers_are_trimmed_before_self_review_comparison(author):
    snapshot = replace(
        passing_snapshot(), author=author, approved_reviewers=(" alice ",),
    )
    decision = evaluate(enforced_policy(), snapshot)
    assert decision.eligible is False
    assert "independent_review_blocked" in decision.blockers


def test_malformed_changes_requested_collection_fails_closed():
    snapshot = replace(passing_snapshot(), changes_requested_reviewers=None)
    decision = evaluate(enforced_policy(), snapshot)
    assert decision.eligible is False
    assert "independent_review_blocked" in decision.blockers


def test_multiple_nonempty_reviewers_are_trimmed_and_remain_valid():
    snapshot = replace(
        passing_snapshot(), approved_reviewers=(" bob ", "carol"),
    )
    decision = evaluate(enforced_policy(), snapshot)
    assert decision.eligible is True
    assert decision.blockers == ()


BASE_SHA = "c" * 40
OTHER_BASE_SHA = "d" * 40


def review_facts_snapshot(**changes):
    return replace(passing_snapshot(), **changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"base_sha": OTHER_BASE_SHA},
        {"bound_base_sha": OTHER_BASE_SHA},
    ],
)
def test_same_named_base_commit_change_blocks_and_changes_input_hash(changes):
    policy = enforced_policy()
    baseline = evaluate(policy, review_facts_snapshot())
    changed = evaluate(policy, review_facts_snapshot(**changes))
    assert changed.eligible is False
    assert "base_binding_mismatch" in changed.blockers
    assert changed.input_hash != baseline.input_hash


@pytest.mark.parametrize("base_sha", ["c" * 39, "C" * 40, "g" * 40, "", None])
def test_missing_or_malformed_base_sha_blocks_and_changes_input_hash(base_sha):
    policy = enforced_policy()
    baseline = evaluate(policy, review_facts_snapshot())
    changed = evaluate(
        policy,
        review_facts_snapshot(base_sha=base_sha, bound_base_sha=base_sha),
    )
    assert changed.eligible is False
    assert "invalid_base_sha" in changed.blockers
    assert changed.input_hash != baseline.input_hash


@pytest.mark.parametrize("requested", ["merge", "rebase", "", None])
def test_requested_merge_method_must_match_policy_and_changes_input_hash(requested):
    policy = enforced_policy(merge_method="squash")
    baseline = evaluate(policy, review_facts_snapshot())
    changed = evaluate(
        policy, review_facts_snapshot(requested_merge_method=requested),
    )
    assert changed.eligible is False
    assert "merge_method_mismatch" in changed.blockers
    assert changed.input_hash != baseline.input_hash


@pytest.mark.parametrize("method", ["squash", "merge", "rebase"])
def test_all_supported_merge_methods_pass_when_request_matches_policy(method):
    decision = evaluate(
        enforced_policy(merge_method=method),
        review_facts_snapshot(requested_merge_method=method),
    )
    assert decision.eligible is True
    assert decision.blockers == ()


@pytest.mark.postgres
async def test_pull_request_binding_persists_required_base_sha(db):
    from sqlalchemy import text

    async with db.session() as session:
        column = (await session.execute(text("""
            SELECT is_nullable,data_type FROM information_schema.columns
            WHERE table_schema='public' AND table_name='pull_request_bindings'
              AND column_name='base_sha'
        """))).mappings().one_or_none()
    assert column is not None
    assert column["is_nullable"] == "NO"
    assert column["data_type"] == "text"
