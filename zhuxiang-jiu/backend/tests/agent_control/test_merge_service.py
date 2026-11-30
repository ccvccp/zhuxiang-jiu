import copy
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from agent_control.audit import AuditService
from agent_control.claims import ClaimService
from agent_control.emergency_stop import EmergencyStopService
from agent_control.github_client import MergeState
from agent_control.merge_policy import MergePolicy, PullRequestSnapshot, evaluate
from agent_control.merge_service import MergeService
from agent_control.tasks import TaskService


pytestmark = pytest.mark.postgres

REPOSITORY = "test/repo"
NUMBER = 12
HEAD_SHA = "a" * 40
BASE_SHA = "c" * 40
MERGE_COMMIT = "d" * 40
CANARY = "MERGE_SECRET_CANARY"
SOURCE_HASH = "f" * 64


def local_merge_facts():
    # Explicit test facts, not production defaults. Every gate is intentionally present.
    return {
        "reviewed_source_hash": SOURCE_HASH,
        "review_blockers": [],
        "unresolved_blocking_reviews": 0,
        "requested_merge_method": "squash",
        "quota_ok": True,
        "audit_ok": True,
        "service_account_valid": True,
        "lease_valid": True,
    }


class FakeGitHub:
    def __init__(self):
        self.fetch_calls = []
        self.snapshots = []
        self.merge_calls = []
        self.second_changes = {}
        self.first_changes = {}
        self.merge_error = None
        self.merge_result = None
        self.after_fetch = None

    async def fetch_snapshot(
        self, repository, number, binding, document, *, current_execution,
    ):
        self.fetch_calls.append({
            "repository": repository,
            "number": number,
            "binding": copy.deepcopy(dict(binding)),
            "document": copy.deepcopy(dict(document)),
            "current_execution": copy.deepcopy(dict(current_execution)),
        })
        call_number = len(self.fetch_calls)
        snapshot = PullRequestSnapshot(
            repository=repository,
            repository_id=binding["repository_id"],
            number=number,
            run_id=current_execution["run_id"],
            task_id=str(current_execution["task_id"]),
            revision=current_execution["revision"],
            head_sha=binding["head_sha"],
            base_ref="main",
            base_sha=binding["base_sha"],
            base_repository=repository,
            state="open",
            merged=False,
            author="alice",
            approved_reviewers=("bob",),
            changes_requested_reviewers=(),
            unresolved_blocking_reviews=document["unresolved_blocking_reviews"],
            checks={"pytest": "success", "ruff": "success"},
            branch_protected=True,
            required_checks_from_github=("pytest", "ruff"),
            document_source_hash=binding["document_source_hash"],
            reviewed_source_hash=document["reviewed_source_hash"],
            review_blockers=tuple(document["review_blockers"]),
            changed_files=("src/example.py",),
            secret_scan="passed",
            quota_ok=document["quota_ok"],
            audit_ok=document["audit_ok"],
            service_account_valid=document["service_account_valid"],
            lease_valid=document["lease_valid"],
            bound_run_id=binding["run_id"],
            bound_task_id=str(binding["task_id"]),
            bound_revision=binding["revision"],
            bound_head_sha=binding["head_sha"],
            bound_base_sha=binding["base_sha"],
            requested_merge_method=document["requested_merge_method"],
        )
        changes = self.first_changes if call_number == 1 else self.second_changes
        snapshot = replace(snapshot, **changes)
        self.snapshots.append(snapshot)
        if self.after_fetch is not None:
            result = self.after_fetch(call_number)
            if hasattr(result, "__await__"):
                await result
        return snapshot

    async def merge(
        self, repository, number, expected_head_sha, merge_method, idempotency_key,
    ):
        self.merge_calls.append({
            "repository": repository,
            "number": number,
            "expected_head_sha": expected_head_sha,
            "merge_method": merge_method,
            "idempotency_key": idempotency_key,
        })
        if self.merge_error is not None:
            raise self.merge_error
        if self.merge_result is not None:
            return self.merge_result
        return MergeState(True, MERGE_COMMIT, expected_head_sha, "main")


@pytest.fixture
async def merge_context(db, run_id, monkeypatch):
    monkeypatch.setenv("AGENT_AUTO_MERGE_REPOSITORIES", REPOSITORY)
    async with db.session() as session:
        await session.execute(text(
            "TRUNCATE external_call_fences,merge_operations,merge_decisions,"
            "merge_gate_facts,pull_request_bindings,policies,emergency_stops"
        ))
    tasks = TaskService(db)
    view = await tasks.upsert_revision(
        repository_id=99,
        issue_number=NUMBER,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "controlled merge", "auto_merge": local_merge_facts()},
        created_by="merge-test",
    )
    await tasks.mark_ready(view.task_id)
    lease = await ClaimService(db).claim("merge-test-worker", {"develop"})
    assert lease is not None
    async with db.session() as session:
        binding_id = (await session.execute(text("""
            INSERT INTO pull_request_bindings(
              repository_id,pull_request,run_id,task_id,revision_id,head_sha,
              base_sha,document_source_hash
            ) VALUES(99,:number,:run,:task,:revision,:head,:base,:source)
            RETURNING id
        """), {
            "number": NUMBER,
            "run": run_id,
            "task": lease.task_id,
            "revision": lease.revision_id,
            "head": HEAD_SHA,
            "base": BASE_SHA,
            "source": SOURCE_HASH,
        })).scalar_one()
        artifact_id = (await session.execute(text("""
            INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source)
            VALUES(:run,:attempt,'document','controlled.md',:source,'merge-test')
            RETURNING id
        """), {
            "run": run_id, "attempt": lease.attempt_id, "source": SOURCE_HASH,
        })).scalar_one()
        await session.execute(text("""
            INSERT INTO merge_gate_facts(
              binding_id,source_artifact_id,reviewed_source_hash,review_blockers,
              unresolved_blocking_reviews,requested_merge_method,quota_ok,audit_ok,
              service_account_valid,lease_valid,recorded_by
            ) VALUES(
              :binding,:artifact,:source,'[]',0,'squash',true,true,true,true,'merge-test'
            )
        """), {
            "binding": binding_id, "artifact": artifact_id, "source": SOURCE_HASH,
        })
        await session.execute(text("""
            INSERT INTO policies(policy_key,version,config_json,enabled,created_by)
            VALUES(:key,'v1',CAST(:config AS jsonb),true,'merge-test')
        """), {
            "key": "auto-merge:" + REPOSITORY,
            "config": json.dumps({
                "allowed_base": "main",
                "merge_method": "squash",
                "required_checks": ["pytest", "ruff"],
                "redline_globs": ["**/.github/workflows/**"],
            }),
        })
    return SimpleNamespace(
        db=db, run_id=run_id, lease=lease, binding_id=binding_id, view=view,
    )


@pytest.fixture
def fake_github():
    return FakeGitHub()


async def stored_decisions(db):
    async with db.session() as session:
        return (await session.execute(text(
            "SELECT * FROM merge_decisions ORDER BY decided_at,id"
        ))).mappings().all()


async def stored_operations(db):
    async with db.session() as session:
        return (await session.execute(text(
            "SELECT * FROM merge_operations ORDER BY requested_at,id"
        ))).mappings().all()


async def test_shadow_persists_real_current_and_bound_facts_without_merge(
    merge_context, fake_github,
):
    record = await MergeService(merge_context.db, fake_github, mode="shadow").decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )

    assert record.eligible is True
    assert record.operation_status == "shadow"
    assert record.merge_commit == ""
    assert fake_github.merge_calls == []
    assert len(fake_github.fetch_calls) == 1
    call = fake_github.fetch_calls[0]
    assert call["current_execution"] == {
        "run_id": merge_context.run_id,
        "task_id": merge_context.lease.task_id,
        "revision": merge_context.lease.revision,
    }
    assert call["binding"]["run_id"] == merge_context.run_id
    assert call["binding"]["task_id"] == merge_context.lease.task_id
    assert call["binding"]["revision"] == merge_context.lease.revision
    assert call["document"] == local_merge_facts()
    rows = await stored_decisions(merge_context.db)
    assert len(rows) == 1
    assert rows[0]["id"] == record.decision_id
    assert rows[0]["eligible"] is True
    assert rows[0]["facts_json"]["snapshot"]["base_sha"] == BASE_SHA
    assert await stored_operations(merge_context.db) == []


async def test_enforced_success_records_verified_merge_commit_audit_and_outbox(
    merge_context, fake_github,
):
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is True
    assert record.operation_status == "merged"
    assert record.merge_commit == MERGE_COMMIT
    assert len(fake_github.fetch_calls) == 2
    assert len(fake_github.merge_calls) == 1
    call = fake_github.merge_calls[0]
    assert call["repository"] == REPOSITORY
    assert call["number"] == NUMBER
    assert call["expected_head_sha"] == HEAD_SHA
    assert call["merge_method"] == "squash"
    operations = await stored_operations(merge_context.db)
    assert len(operations) == 1
    assert operations[0]["status"] == "merged"
    assert operations[0]["merge_commit"] == MERGE_COMMIT
    assert operations[0]["idempotency_key"]
    assert call["idempotency_key"]
    async with merge_context.db.session() as session:
        actions = (await session.execute(text(
            "SELECT action FROM audit_events WHERE action LIKE 'merge.%' ORDER BY sequence"
        ))).scalars().all()
        topics = (await session.execute(text(
            "SELECT topic FROM notification_outbox WHERE topic LIKE 'merge.%' "
            "ORDER BY created_at,event_id"
        ))).scalars().all()
    assert actions == ["merge.requested", "merge.completed"]
    assert sorted(topics) == sorted(actions)


@pytest.mark.parametrize(
    ("changes", "expected_blocker"),
    [
        ({"head_sha": "b" * 40}, "head_changed"),
        ({"base_sha": "e" * 40}, "base_changed"),
        ({"base_ref": "release"}, "base_ref_changed"),
    ],
)
async def test_head_and_base_changes_invalidate_old_eligibility(
    merge_context, fake_github, changes, expected_blocker,
):
    fake_github.second_changes = changes
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert record.operation_status == "blocked"
    assert expected_blocker in record.blockers
    assert "facts_changed" in record.blockers
    assert fake_github.merge_calls == []
    rows = await stored_decisions(merge_context.db)
    assert len(rows) == 2
    assert rows[-1]["id"] == record.decision_id
    assert rows[-1]["input_hash"] != rows[0]["input_hash"]
    assert await stored_operations(merge_context.db) == []


@pytest.mark.parametrize(
    ("changes", "expected_blocker"),
    [
        ({"changes_requested_reviewers": ("carol",)}, "independent_review_blocked"),
        ({"checks": {"pytest": "failure", "ruff": "success"}}, "required_checks_not_green"),
        ({"reviewed_source_hash": "doc-2"}, "document_review_stale"),
        ({"quota_ok": False}, "quota_ok_failed"),
        ({"audit_ok": False}, "audit_ok_failed"),
        ({"service_account_valid": False}, "service_account_valid_failed"),
        ({"lease_valid": False}, "lease_valid_failed"),
    ],
)
async def test_every_second_evaluation_gate_change_is_persisted_and_blocks(
    merge_context, fake_github, changes, expected_blocker,
):
    fake_github.second_changes = changes
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert expected_blocker in record.blockers
    assert "facts_changed" in record.blockers
    assert fake_github.merge_calls == []
    rows = await stored_decisions(merge_context.db)
    assert len(rows) == 2
    assert rows[-1]["eligible"] is False
    assert expected_blocker in rows[-1]["blockers_json"]
    assert await stored_operations(merge_context.db) == []


async def test_even_a_still_eligible_input_hash_change_blocks_old_operation(
    merge_context, fake_github,
):
    fake_github.second_changes = {"approved_reviewers": ("bob", "carol")}
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert "facts_changed" in record.blockers
    assert fake_github.merge_calls == []
    rows = await stored_decisions(merge_context.db)
    assert [row["eligible"] for row in rows] == [True, True]
    assert rows[0]["input_hash"] != rows[1]["input_hash"]


async def test_emergency_stop_blocks_before_external_write(merge_context, fake_github):
    async with merge_context.db.session() as session:
        await session.execute(text("""
            INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
            VALUES('repository','99',true,'incident','owner')
        """))
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert record.operation_status == "blocked"
    assert "emergency_stop" in record.blockers
    assert fake_github.merge_calls == []
    rows = await stored_decisions(merge_context.db)
    assert "emergency_stop" in rows[-1]["blockers_json"]
    assert await stored_operations(merge_context.db) == []


async def test_stop_inside_final_transaction_blocks_without_unaudited_pending(
    merge_context, fake_github,
):
    async def stop_after_second_fetch(call_number):
        if call_number == 2:
            async with merge_context.db.session() as session:
                await session.execute(text("""
                    INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
                    VALUES('global','',true,'incident','owner')
                """))

    fake_github.after_fetch = stop_after_second_fetch
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert "emergency_stop" in record.blockers
    assert fake_github.merge_calls == []
    assert await stored_operations(merge_context.db) == []


async def test_second_claim_ownership_check_blocks_stale_lease_without_pending(
    merge_context, fake_github,
):
    async def expire_after_second_fetch(call_number):
        if call_number == 2:
            async with merge_context.db.session() as session:
                await session.execute(text(
                    "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' "
                    "WHERE id=:attempt"
                ), {"attempt": merge_context.lease.attempt_id})

    fake_github.after_fetch = expire_after_second_fetch
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert record.operation_status == "blocked"
    assert "lease_stale" in record.blockers
    assert fake_github.merge_calls == []
    assert await stored_operations(merge_context.db) == []
    rows = await stored_decisions(merge_context.db)
    assert "lease_stale" in rows[-1]["blockers_json"]


@pytest.mark.parametrize("failure_stage", ["append", "emit"])
async def test_audit_or_outbox_failure_rolls_back_pending_before_merge(
    merge_context, fake_github, monkeypatch, failure_stage,
):
    original_append = AuditService.append
    original_emit = AuditService.emit

    async def failing_append(self, session, **kwargs):
        if kwargs["action"] == "merge.requested":
            raise RuntimeError("audit unavailable " + CANARY)
        return await original_append(self, session, **kwargs)

    async def failing_emit(self, session, **kwargs):
        if kwargs["topic"] == "merge.requested":
            raise RuntimeError("outbox unavailable " + CANARY)
        return await original_emit(self, session, **kwargs)

    if failure_stage == "append":
        monkeypatch.setattr(AuditService, "append", failing_append)
    else:
        monkeypatch.setattr(AuditService, "emit", failing_emit)

    with pytest.raises(RuntimeError):
        await MergeService(
            merge_context.db, fake_github, mode="enforced",
        ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)
    assert fake_github.merge_calls == []
    assert await stored_operations(merge_context.db) == []
    async with merge_context.db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='merge.requested'"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic='merge.requested'"
        ))).scalar_one() == 0
    assert CANARY not in json.dumps([
        dict(row) for row in await stored_decisions(merge_context.db)
    ], default=str)


@pytest.mark.parametrize("mode", ["shadow", "enforced"])
async def test_stop_database_failure_never_returns_a_passing_shadow_or_enforced_result(
    merge_context, fake_github, monkeypatch, mode,
):
    async def unavailable(self, *args, **kwargs):
        raise RuntimeError("stop database unavailable " + CANARY)

    monkeypatch.setattr(EmergencyStopService, "is_stopped", unavailable)
    record = await MergeService(merge_context.db, fake_github, mode=mode).decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )

    assert record.eligible is False
    assert record.operation_status == "blocked"
    assert "emergency_stop_unavailable" in record.blockers
    assert fake_github.merge_calls == []
    rows = await stored_decisions(merge_context.db)
    assert "emergency_stop_unavailable" in rows[-1]["blockers_json"]
    assert CANARY not in json.dumps(rows[-1]["facts_json"])


async def test_off_mode_does_not_read_github_or_create_operation(merge_context, fake_github):
    record = await MergeService(merge_context.db, fake_github, mode="off").decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )
    assert record.decision_id is None
    assert record.eligible is False
    assert record.blockers == ("policy_disabled",)
    assert record.operation_status == "blocked"
    assert fake_github.fetch_calls == []
    assert fake_github.merge_calls == []


@pytest.mark.parametrize("allowlist", ["", "other/repo", "test/repo.evil", "test"])
async def test_enforced_requires_exact_repository_allowlist(
    merge_context, fake_github, monkeypatch, allowlist,
):
    monkeypatch.setenv("AGENT_AUTO_MERGE_REPOSITORIES", allowlist)
    with pytest.raises(ValueError, match="allowlist"):
        await MergeService(
            merge_context.db, fake_github, mode="enforced",
        ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)
    assert fake_github.fetch_calls == []
    assert fake_github.merge_calls == []


async def test_repeated_identical_decisions_do_not_overwrite_immutable_facts(
    merge_context, fake_github,
):
    service = MergeService(merge_context.db, fake_github, mode="shadow")
    first = await service.decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )
    second = await service.decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )
    assert first.decision_id == second.decision_id
    rows = await stored_decisions(merge_context.db)
    assert len(rows) == 1
    original_facts = copy.deepcopy(rows[0]["facts_json"])

    snapshot = fake_github.snapshots[0]
    policy = await service._current_policy(REPOSITORY)
    decision = evaluate(policy, snapshot)
    changed_snapshot = replace(snapshot, changed_files=("different.py",))
    reused_id = await service._save_decision(
        fake_github.fetch_calls[0]["binding"], policy, changed_snapshot,
        decision, merge_context.lease,
    )
    assert reused_id == first.decision_id
    rows = await stored_decisions(merge_context.db)
    assert len(rows) == 1
    assert rows[0]["facts_json"] == original_facts


@pytest.mark.parametrize("error", [TimeoutError("timeout"), httpx.ReadTimeout("timeout")])
async def test_merge_timeout_enters_reconciling_without_retry(
    merge_context, fake_github, error,
):
    fake_github.merge_error = error
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.operation_status == "reconciling"
    assert record.merge_commit == ""
    assert len(fake_github.merge_calls) == 1
    operations = await stored_operations(merge_context.db)
    assert len(operations) == 1
    assert operations[0]["status"] == "reconciling"
    assert "timeout" in operations[0]["error_text"].lower()
    assert operations[0]["merge_commit"] == ""


@pytest.mark.parametrize(
    ("error", "target"),
    [
        (ValueError("GitHub rejected merge; reconcile current PR facts"), "blocked"),
        (ValueError("ordinary refusal " + CANARY), "failed"),
        (RuntimeError("transport failed " + CANARY), "failed"),
    ],
)
async def test_rejections_are_sanitized_and_never_retried(
    merge_context, fake_github, error, target,
):
    fake_github.merge_error = error
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert record.operation_status == target
    assert record.merge_commit == ""
    assert len(fake_github.merge_calls) == 1
    operations = await stored_operations(merge_context.db)
    assert len(operations) == 1
    assert operations[0]["status"] == target
    assert CANARY not in operations[0]["error_text"]
    assert operations[0]["merge_commit"] == ""


async def test_unverifiable_merge_commit_is_not_recorded_as_success(
    merge_context, fake_github,
):
    fake_github.merge_result = MergeState(True, "", HEAD_SHA, "main")
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert record.operation_status == "failed"
    operations = await stored_operations(merge_context.db)
    assert operations[0]["status"] == "failed"
    assert operations[0]["merge_commit"] == ""


async def test_missing_local_gate_facts_are_blocked_and_persisted_without_secrets(
    merge_context, fake_github,
):
    facts = local_merge_facts()
    del facts["quota_ok"]
    facts["review_blockers"] = [CANARY]
    async with merge_context.db.session() as session:
        await session.execute(text(
            "DELETE FROM merge_gate_facts WHERE binding_id=("
            "SELECT id FROM pull_request_bindings WHERE task_id=:task)"
        ), {"task": merge_context.lease.task_id})
        await session.execute(text(
            "UPDATE task_revisions SET input_json=CAST(:payload AS jsonb) WHERE id=:revision"
        ), {
            "payload": json.dumps({"body": "controlled merge", "auto_merge": facts}),
            "revision": merge_context.lease.revision_id,
        })
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert record.operation_status == "blocked"
    assert "local_facts_unavailable" in record.blockers
    assert fake_github.fetch_calls == []
    assert fake_github.merge_calls == []
    rows = await stored_decisions(merge_context.db)
    assert len(rows) == 1
    assert rows[0]["eligible"] is False
    assert "local_facts_unavailable" in rows[0]["blockers_json"]
    assert CANARY not in json.dumps(rows[0]["facts_json"])


async def test_disabled_persisted_policy_is_not_shadow_or_enforced_eligible(
    merge_context, fake_github,
):
    async with merge_context.db.session() as session:
        await session.execute(text("UPDATE policies SET enabled=false"))
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)

    assert record.eligible is False
    assert "policy_disabled" in record.blockers
    assert fake_github.merge_calls == []
    assert len(fake_github.fetch_calls) == 1
    rows = await stored_decisions(merge_context.db)
    assert rows[0]["eligible"] is False
    assert "policy_disabled" in rows[0]["blockers_json"]


async def test_I05_record_gate_facts_recomputes_caller_booleans_from_trusted_state(
    merge_context, fake_github,
):
    service = MergeService(merge_context.db, fake_github, mode="shadow")
    async with merge_context.db.session() as session:
        artifact_id = (await session.execute(text(
            "SELECT source_artifact_id FROM merge_gate_facts WHERE binding_id=:binding"
        ), {"binding": merge_context.binding_id})).scalar_one()
        await session.execute(text(
            "DELETE FROM merge_gate_facts WHERE binding_id=:binding"
        ), {"binding": merge_context.binding_id})
    fact_id = await service.record_gate_facts(
        merge_context.lease,
        merge_context.binding_id,
        source_artifact_id=artifact_id,
        reviewed_source_hash=SOURCE_HASH,
        review_blockers=[],
        unresolved_blocking_reviews=0,
        requested_merge_method="squash",
        quota_ok=False,
        audit_ok=False,
        service_account_valid=False,
        lease_valid=False,
    )
    async with merge_context.db.session() as session:
        stored = (await session.execute(text("""
            SELECT quota_ok,audit_ok,service_account_valid,lease_valid,
                   fact_source,head_sha,observed_at
            FROM merge_gate_facts WHERE id=:id
        """), {"id": fact_id})).mappings().one()
    assert stored["observed_at"] is not None
    assert dict(stored) == {
        "quota_ok": True, "audit_ok": True,
        "service_account_valid": True, "lease_valid": True,
        "fact_source": "database_probes", "head_sha": HEAD_SHA,
        "observed_at": stored["observed_at"],
    }


async def test_I05_second_pass_observes_real_quota_exhaustion_not_stored_true(
    merge_context, fake_github,
):
    async def exhaust_after_first_fetch(call_number):
        if call_number != 1:
            return
        async with merge_context.db.session() as session:
            account_id = (await session.execute(text("""
                INSERT INTO quota_accounts(scope_type,scope_key,max_github_calls)
                VALUES('run',:run,0) RETURNING id
            """), {"run": merge_context.run_id})).scalar_one()
            await session.execute(text("""
                INSERT INTO quota_reservations(
                  account_id,task_id,attempt_id,model_calls,tokens,runtime_seconds,
                  github_calls,status
                ) VALUES(
                  :account,:task,:attempt,0,0,0,1,'settled'
                )
            """), {
                "account": account_id, "task": merge_context.lease.task_id,
                "attempt": merge_context.lease.attempt_id,
            })

    fake_github.after_fetch = exhaust_after_first_fetch
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)
    assert record.operation_status == "blocked"
    assert "quota_ok_failed" in record.blockers
    assert fake_github.merge_calls == []


async def test_I05_second_pass_observes_real_audit_tampering_not_stored_true(
    merge_context, fake_github,
):
    async def tamper_after_first_fetch(call_number):
        if call_number == 1:
            async with merge_context.db.session() as session:
                await session.execute(text(
                    "UPDATE audit_events SET chain_hash=:invalid WHERE sequence=("
                    "SELECT max(sequence) FROM audit_events)"
                ), {"invalid": "0" * 64})

    fake_github.after_fetch = tamper_after_first_fetch
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)
    assert record.operation_status == "blocked"
    assert "audit_ok_failed" in record.blockers
    assert fake_github.merge_calls == []


async def test_N01_fence_loss_after_assertion_cannot_write_merged(
    merge_context, fake_github, monkeypatch,
):
    service = MergeService(merge_context.db, fake_github, mode="enforced")
    original_assert = service.fences.assert_current

    async def invalidate_after_assert(call_id, operation_id, fencing_token=None):
        await original_assert(call_id, operation_id, fencing_token)
        await service.fences.invalidate(operation_id, "deterministic final-write race")
        return True

    monkeypatch.setattr(service.fences, "assert_current", invalidate_after_assert)
    record = await service.decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )
    assert record.operation_status == "reconciling"
    operations = await stored_operations(merge_context.db)
    assert len(operations) == 1
    assert operations[0]["status"] == "reconciling"
    assert operations[0]["merge_commit"] == ""
