import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from agent_control.claims import ClaimService, StaleLease
from agent_control.github_client import GitHubClient
from agent_control.merge_policy import PullRequestSnapshot
from agent_control.merge_service import DecisionRecord
from agent_control.tasks import TaskService
from scripts.smoke_agent_auto_merge import (
    build_parser,
    format_error,
    format_record,
    load_active_lease,
    main,
    parse_allowlist,
    run_smoke,
    validate_smoke_target,
    verify_repository_metadata,
)


REPOSITORY = "test/smoke"
REPOSITORY_ID = 99
NUMBER = 12
HEAD_SHA = "a" * 40
BASE_SHA = "c" * 40
CANARY = "SMOKE_SECRET_CANARY"


def local_merge_facts():
    return {
        "reviewed_source_hash": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
        "review_blockers": [],
        "unresolved_blocking_reviews": 0,
        "requested_merge_method": "squash",
        "quota_ok": True,
        "audit_ok": True,
        "service_account_valid": True,
        "lease_valid": True,
    }


class FakeGitHub:
    def __init__(self, repository=REPOSITORY, repository_id=REPOSITORY_ID):
        self.metadata = {"full_name": repository, "id": repository_id}
        self.metadata_calls = []
        self.fetch_calls = []
        self.merge_calls = []

    async def _get_json(self, path):
        self.metadata_calls.append(path)
        return dict(self.metadata)

    async def fetch_snapshot(
        self, repository, number, binding, document, *, current_execution,
    ):
        self.fetch_calls.append((repository, number))
        return PullRequestSnapshot(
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
            unresolved_blocking_reviews=0,
            checks={"pytest": "success"},
            branch_protected=True,
            required_checks_from_github=("pytest",),
            document_source_hash=binding["document_source_hash"],
            reviewed_source_hash=document["reviewed_source_hash"],
            review_blockers=(),
            changed_files=("smoke/example.txt",),
            secret_scan="passed",
            quota_ok=True,
            audit_ok=True,
            service_account_valid=True,
            lease_valid=True,
            bound_run_id=binding["run_id"],
            bound_task_id=str(binding["task_id"]),
            bound_revision=binding["revision"],
            bound_head_sha=binding["head_sha"],
            bound_base_sha=binding["base_sha"],
            requested_merge_method=document["requested_merge_method"],
        )

    async def merge(self, *args):
        self.merge_calls.append(args)
        raise AssertionError("shadow smoke must never merge")


@pytest.fixture
async def smoke_context(db, run_id, monkeypatch):
    monkeypatch.setenv("AGENT_AUTO_MERGE_REPOSITORIES", REPOSITORY)
    async with db.session() as session:
        await session.execute(text(
            "TRUNCATE merge_operations,merge_decisions,merge_gate_facts,"
            "pull_request_bindings,policies,emergency_stops"
        ))
    tasks = TaskService(db)
    view = await tasks.upsert_revision(
        repository_id=REPOSITORY_ID,
        issue_number=NUMBER,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "controlled merge", "auto_merge": local_merge_facts()},
        created_by="smoke-test",
    )
    await tasks.mark_ready(view.task_id)
    lease = await ClaimService(db).claim("smoke-test-worker", {"develop"})
    assert lease is not None
    async with db.session() as session:
        binding_id = (await session.execute(text("""
            INSERT INTO pull_request_bindings(
              repository_id,pull_request,run_id,task_id,revision_id,head_sha,
              base_sha,document_source_hash
            ) VALUES(:repository_id,:number,:run,:task,:revision,:head,:base,'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd')
            RETURNING id
        """), {
            "repository_id": REPOSITORY_ID,
            "number": NUMBER,
            "run": run_id,
            "task": lease.task_id,
            "revision": lease.revision_id,
            "head": HEAD_SHA,
            "base": BASE_SHA,
        })).scalar_one()
        artifact_id = (await session.execute(text("""
            INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source)
            VALUES(:run,:attempt,'document','controlled.md','dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd','smoke-test')
            RETURNING id
        """), {"run": run_id, "attempt": lease.attempt_id})).scalar_one()
        await session.execute(text("""
            INSERT INTO merge_gate_facts(
              binding_id,source_artifact_id,reviewed_source_hash,review_blockers,
              unresolved_blocking_reviews,requested_merge_method,quota_ok,audit_ok,
              service_account_valid,lease_valid,recorded_by
            ) VALUES(
              :binding,:artifact,'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd','[]',0,'squash',true,true,true,true,'smoke-test'
            )
        """), {"binding": binding_id, "artifact": artifact_id})
        await session.execute(text("""
            INSERT INTO policies(policy_key,version,config_json,enabled,created_by)
            VALUES(:key,'v1',CAST(:config AS jsonb),true,'smoke-test')
        """), {
            "key": "auto-merge:" + REPOSITORY,
            "config": json.dumps({
                "allowed_base": "main",
                "merge_method": "squash",
                "required_checks": ["pytest"],
                "redline_globs": ["**/.github/workflows/**"],
            }),
        })
    return SimpleNamespace(db=db, lease=lease)


@pytest.mark.parametrize("repository", [
    "ccvccp/zhuxiang-jiu",
    "CCVCCP/ZHUXIANG-JIU",
])
def test_formal_repository_is_always_rejected(repository):
    confirmation = "MERGE TEST PR IN " + repository
    with pytest.raises(ValueError, match="formal repository"):
        validate_smoke_target(repository, confirmation, [repository])
    with pytest.raises(ValueError, match="formal repository"):
        validate_smoke_target(repository, confirmation, ["test/smoke"], mode="shadow")


def test_smoke_target_rejects_wrong_confirmation():
    with pytest.raises(ValueError, match="confirmation"):
        validate_smoke_target(REPOSITORY, "wrong", [REPOSITORY])


def test_smoke_shadow_needs_no_merge_confirmation():
    validate_smoke_target(REPOSITORY, "", [REPOSITORY], mode="shadow")


def test_allowlist_is_normalized_to_exact_singleton():
    assert parse_allowlist(" test/smoke, ,test/smoke,") == (REPOSITORY,)
    validate_smoke_target(REPOSITORY, "", parse_allowlist(" test/smoke, test/smoke"), "shadow")
    for allowlist in ((), ("other/repo",), (REPOSITORY, "other/repo")):
        with pytest.raises(ValueError, match="allowlist"):
            validate_smoke_target(REPOSITORY, "", allowlist, mode="shadow")


@pytest.mark.parametrize("mode", ["off", "", "ENFORCED"])
def test_smoke_mode_is_closed_set(mode):
    with pytest.raises(ValueError, match="mode"):
        validate_smoke_target(REPOSITORY, "", [REPOSITORY], mode=mode)


@pytest.mark.parametrize(
    ("metadata", "expected_id"),
    [
        ({"full_name": "other/repo", "id": REPOSITORY_ID}, REPOSITORY_ID),
        ({"full_name": REPOSITORY, "id": REPOSITORY_ID + 1}, REPOSITORY_ID),
        ({"full_name": REPOSITORY, "id": True}, REPOSITORY_ID),
        ({"full_name": REPOSITORY, "id": REPOSITORY_ID}, 0),
    ],
)
async def test_repository_metadata_identity_mismatch_is_rejected(metadata, expected_id):
    github = FakeGitHub()
    github.metadata = metadata
    with pytest.raises(ValueError, match="repository metadata"):
        await verify_repository_metadata(github, REPOSITORY, expected_id)


async def test_current_github_client_uses_read_only_repository_metadata_request():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"full_name": REPOSITORY, "id": REPOSITORY_ID})

    transport = httpx.MockTransport(handler)
    async with GitHubClient(
        base_url="https://github.invalid", token=CANARY, transport=transport,
    ) as github:
        await verify_repository_metadata(github, REPOSITORY, REPOSITORY_ID)
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/repos/test/smoke"


async def test_active_lease_and_binding_are_read_from_database(smoke_context):
    lease, head_sha = await load_active_lease(
        smoke_context.db, REPOSITORY_ID, NUMBER, smoke_context.lease.lease_token,
    )
    assert lease.attempt_id == smoke_context.lease.attempt_id
    assert lease.task_id == smoke_context.lease.task_id
    assert lease.revision_id == smoke_context.lease.revision_id
    assert lease.fencing_token == smoke_context.lease.fencing_token
    assert head_sha == HEAD_SHA


async def test_missing_lease_credential_is_rejected(smoke_context):
    with pytest.raises(ValueError, match="lease credential"):
        await load_active_lease(smoke_context.db, REPOSITORY_ID, NUMBER, "")


async def test_missing_exact_binding_is_rejected(smoke_context):
    with pytest.raises(ValueError, match="bound active lease"):
        await load_active_lease(
            smoke_context.db, REPOSITORY_ID + 1, NUMBER, smoke_context.lease.lease_token,
        )


async def test_expired_active_lease_is_rejected_before_snapshot(smoke_context):
    async with smoke_context.db.session() as session:
        await session.execute(text(
            "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' "
            "WHERE id=:attempt"
        ), {"attempt": smoke_context.lease.attempt_id})
    github = FakeGitHub()
    with pytest.raises(ValueError, match="bound active lease"):
        await run_smoke(
            smoke_context.db, github,
            repository=REPOSITORY, expected_repository_id=REPOSITORY_ID,
            pull_request=NUMBER, mode="shadow", confirmation="",
            allowlist=(REPOSITORY,), lease_token=smoke_context.lease.lease_token,
        )
    assert github.metadata_calls == ["/repos/test/smoke"]
    assert github.fetch_calls == []
    assert github.merge_calls == []


async def test_wrong_lease_credential_still_fails_claim_ownership(smoke_context):
    github = FakeGitHub()
    with pytest.raises(StaleLease):
        await run_smoke(
            smoke_context.db, github,
            repository=REPOSITORY, expected_repository_id=REPOSITORY_ID,
            pull_request=NUMBER, mode="shadow", confirmation="",
            allowlist=(REPOSITORY,), lease_token=smoke_context.lease.lease_token + "wrong",
        )
    assert github.fetch_calls == []
    assert github.merge_calls == []


async def test_shadow_uses_merge_service_persists_decision_and_never_merges(smoke_context):
    github = FakeGitHub()
    record = await run_smoke(
        smoke_context.db, github,
        repository=REPOSITORY, expected_repository_id=REPOSITORY_ID,
        pull_request=NUMBER, mode="shadow", confirmation="",
        allowlist=(REPOSITORY,), lease_token=smoke_context.lease.lease_token,
    )
    assert record.operation_status == "shadow"
    assert record.eligible is True
    assert record.decision_id is not None
    assert github.metadata_calls == ["/repos/test/smoke"]
    assert github.fetch_calls == [(REPOSITORY, NUMBER)]
    assert github.merge_calls == []
    async with smoke_context.db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM merge_decisions WHERE id=:decision AND mode='shadow'"
        ), {"decision": record.decision_id})).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM merge_operations"
        ))).scalar_one() == 0


async def test_enforced_wrong_confirmation_stops_before_metadata_or_service(smoke_context):
    github = FakeGitHub()
    with pytest.raises(ValueError, match="confirmation"):
        await run_smoke(
            smoke_context.db, github,
            repository=REPOSITORY, expected_repository_id=REPOSITORY_ID,
            pull_request=NUMBER, mode="enforced", confirmation=CANARY,
            allowlist=(REPOSITORY,), lease_token=smoke_context.lease.lease_token,
        )
    assert github.metadata_calls == []
    assert github.fetch_calls == []
    assert github.merge_calls == []


def test_record_output_is_closed_and_sanitized():
    payload = format_record(REPOSITORY, NUMBER, DecisionRecord(
        uuid4(), False, ("required_checks_not_green", CANARY, "token=secret"),
        "shadow", "blocked", CANARY,
    ))
    encoded = json.dumps(payload)
    assert set(payload) == {
        "repository", "pull_request", "decision_id", "status", "commit",
    }
    assert payload["repository"] == REPOSITORY
    assert payload["pull_request"] == NUMBER
    assert payload["commit"] == ""
    assert CANARY not in encoded
    assert "token=secret" not in encoded
    assert "required_checks_not_green" not in encoded


def test_error_output_does_not_leak_exception_secrets():
    payload = format_error(REPOSITORY, NUMBER)
    encoded = json.dumps(payload)
    assert set(payload) == {
        "repository", "pull_request", "decision_id", "status", "commit",
    }
    assert payload["decision_id"] is None
    assert payload["status"] == "blocked"
    assert CANARY not in encoded


def test_error_output_does_not_echo_invalid_repository_secret():
    payload = format_error(CANARY + "://invalid", NUMBER)
    assert payload["repository"] == ""
    assert CANARY not in json.dumps(payload)


def test_cli_parser_has_complete_contract():
    args = build_parser().parse_args([
        "--repository", REPOSITORY,
        "--expected-repository-id", str(REPOSITORY_ID),
        "--pull-request", str(NUMBER),
        "--mode", "enforced",
        "--confirmation", "MERGE TEST PR IN " + REPOSITORY,
    ])
    assert args.repository == REPOSITORY
    assert args.expected_repository_id == REPOSITORY_ID
    assert args.pull_request == NUMBER
    assert args.mode == "enforced"
    assert args.confirmation == "MERGE TEST PR IN " + REPOSITORY
    defaults = build_parser().parse_args([
        "--repository", REPOSITORY,
        "--expected-repository-id", str(REPOSITORY_ID),
        "--pull-request", str(NUMBER),
    ])
    assert defaults.mode == "shadow"
    assert defaults.confirmation == ""


def test_cli_main_emits_only_sanitized_json(monkeypatch, capsys):
    decision_id = uuid4()

    async def fake_run(args, allowlist):
        assert allowlist == (REPOSITORY,)
        return DecisionRecord(decision_id, True, (), "shadow", "shadow")

    monkeypatch.setenv("AGENT_AUTO_MERGE_REPOSITORIES", REPOSITORY)
    monkeypatch.setattr("scripts.smoke_agent_auto_merge._run_from_env", fake_run)
    result = main([
        "--repository", REPOSITORY,
        "--expected-repository-id", str(REPOSITORY_ID),
        "--pull-request", str(NUMBER),
    ])
    assert result == 0
    assert json.loads(capsys.readouterr().out) == {
        "repository": REPOSITORY,
        "pull_request": NUMBER,
        "decision_id": str(decision_id),
        "status": "shadow",
        "commit": "",
    }


@pytest.mark.parametrize(
    ("merge_commit", "expected_code", "expected_status"),
    [
        ("d" * 40, 0, "merged"),
        ("", 1, "reconciling"),
        ("NOT-A-VALID-COMMIT-" + CANARY, 1, "reconciling"),
    ],
    ids=("valid", "missing", "invalid"),
)
def test_cli_merged_requires_verified_commit(
    monkeypatch, capsys, merge_commit, expected_code, expected_status,
):
    decision_id = uuid4()

    async def fake_run(args, allowlist):
        return DecisionRecord(
            decision_id, True, (), "enforced", "merged", merge_commit,
        )

    monkeypatch.setenv("AGENT_AUTO_MERGE_REPOSITORIES", REPOSITORY)
    monkeypatch.setattr("scripts.smoke_agent_auto_merge._run_from_env", fake_run)
    result = main([
        "--repository", REPOSITORY,
        "--expected-repository-id", str(REPOSITORY_ID),
        "--pull-request", str(NUMBER),
        "--mode", "enforced",
        "--confirmation", "MERGE TEST PR IN " + REPOSITORY,
    ])
    assert result == expected_code
    output = capsys.readouterr().out
    assert CANARY not in output
    assert json.loads(output) == {
        "repository": REPOSITORY,
        "pull_request": NUMBER,
        "decision_id": str(decision_id),
        "status": expected_status,
        "commit": merge_commit if expected_code == 0 else "",
    }


def test_cli_main_sanitizes_unexpected_failure(monkeypatch, capsys):
    async def fake_run(args, allowlist):
        raise RuntimeError(CANARY)

    monkeypatch.setenv("AGENT_AUTO_MERGE_REPOSITORIES", REPOSITORY)
    monkeypatch.setenv("AGENT_CONTROL_DATABASE_URL", CANARY)
    monkeypatch.setattr("scripts.smoke_agent_auto_merge._run_from_env", fake_run)
    result = main([
        "--repository", REPOSITORY,
        "--expected-repository-id", str(REPOSITORY_ID),
        "--pull-request", str(NUMBER),
    ])
    assert result == 2
    output = capsys.readouterr().out
    assert CANARY not in output
    assert json.loads(output) == format_error(REPOSITORY, NUMBER)


def test_cli_formal_repository_never_reaches_runtime(monkeypatch, capsys):
    async def forbidden(args, allowlist):
        raise AssertionError("formal repository reached runtime")

    monkeypatch.setenv("AGENT_AUTO_MERGE_REPOSITORIES", "ccvccp/zhuxiang-jiu")
    monkeypatch.setattr("scripts.smoke_agent_auto_merge._run_from_env", forbidden)
    result = main([
        "--repository", "ccvccp/zhuxiang-jiu",
        "--expected-repository-id", "1",
        "--pull-request", "7",
        "--mode", "enforced",
        "--confirmation", "MERGE TEST PR IN ccvccp/zhuxiang-jiu",
    ])
    assert result == 2
    assert json.loads(capsys.readouterr().out) == format_error(
        "ccvccp/zhuxiang-jiu", 7,
    )
