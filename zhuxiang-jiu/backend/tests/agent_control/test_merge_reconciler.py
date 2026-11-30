import asyncio
import copy
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from agent_control.github_client import MergeState
from agent_control.merge_reconciler import (
    MergeReconciler,
    ZhuchuangSyncError,
    sync_zhuchuang_merge,
)
from agent_control.merge_service import MergeService
from test_merge_service import (
    BASE_SHA,
    HEAD_SHA,
    NUMBER,
    REPOSITORY,
    FakeGitHub,
    merge_context as merge_context,
)


pytestmark = pytest.mark.postgres
MERGE_COMMIT = "c" * 40
CANARY = "RECONCILER_SECRET_CANARY"


class ReconcileGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.merge_state = self.state(False, "", HEAD_SHA, "main")
        self.fetch_state_calls = []
        self.fetch_state_error = None

    @staticmethod
    def state(merged, merge_commit, head_sha, base_ref):
        return MergeState(merged, merge_commit, head_sha, base_ref)

    async def fetch_merge_state(self, repository, number):
        self.fetch_state_calls.append((repository, number))
        if self.fetch_state_error is not None:
            raise self.fetch_state_error
        return self.merge_state


@pytest.fixture
def fake_github():
    return ReconcileGitHub()


@pytest.fixture
async def reconcile_context(merge_context, fake_github):
    fake_github.merge_error = TimeoutError("controlled timeout")
    record = await MergeService(
        merge_context.db, fake_github, mode="enforced",
    ).decide_and_execute(merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA)
    assert record.operation_status == "reconciling"
    async with merge_context.db.session() as session:
        operation = (await session.execute(text(
            "SELECT * FROM merge_operations WHERE decision_id=:decision"
        ), {"decision": record.decision_id})).mappings().one()
        # Reconciliation must use immutable decision facts, not a currently enabled policy.
        await session.execute(text("UPDATE policies SET enabled=false"))
    fake_github.merge_error = None
    fake_github.merge_calls.clear()
    return SimpleNamespace(
        **vars(merge_context), operation_id=operation["id"], decision_id=record.decision_id,
    )


async def stored_operation(context):
    async with context.db.session() as session:
        return (await session.execute(text(
            "SELECT * FROM merge_operations WHERE id=:operation"
        ), {"operation": context.operation_id})).mappings().one()


async def stored_events(context, action):
    async with context.db.session() as session:
        audits = (await session.execute(text(
            "SELECT * FROM audit_events WHERE resource_id=:operation AND action=:action "
            "ORDER BY sequence"
        ), {"operation": str(context.operation_id), "action": action})).mappings().all()
        outbox = (await session.execute(text(
            "SELECT * FROM notification_outbox WHERE aggregate_id=:operation AND topic=:action "
            "ORDER BY created_at,event_id"
        ), {"operation": str(context.operation_id), "action": action})).mappings().all()
    return audits, outbox


def sync_result(run_id, number=NUMBER, commit=MERGE_COMMIT):
    return {
        "run_id": run_id,
        "development": {
            "merge_commit": commit,
            "pull_requests": [{
                "number": number,
                "url": f"https://github.com/{REPOSITORY}/pull/{number}",
                "state": "closed",
                "merged": True,
            }],
        },
        "authorization": {
            "merge": {"run_id": run_id, "scope": f"PR #{number}", "confirmed": True},
        },
        "lifecycle": {"stage": "awaiting_deployment", "status": "awaiting_confirmation"},
    }


async def test_timeout_with_remote_merge_records_real_commit_once(reconcile_context, fake_github):
    fake_github.merge_state = fake_github.state(True, MERGE_COMMIT, HEAD_SHA, "main")
    reconciler = MergeReconciler(reconcile_context.db, fake_github)

    first = await reconciler.reconcile(reconcile_context.operation_id)
    replay = await reconciler.reconcile(reconcile_context.operation_id)

    assert first.merge_commit == MERGE_COMMIT
    assert replay.merge_commit == first.merge_commit
    assert len(fake_github.fetch_state_calls) == 2  # every replay revalidates GitHub
    assert fake_github.merge_calls == []
    operation = await stored_operation(reconcile_context)
    assert operation["status"] == "merged"
    assert operation["merge_commit"] == MERGE_COMMIT
    assert operation["error_text"] == ""
    for action in ("merge.reconciled",):
        audits, outbox = await stored_events(reconcile_context, action)
        assert len(audits) == 1
        assert len(outbox) == 1


async def test_open_unmerged_pr_after_timeout_never_blindly_retries(reconcile_context, fake_github):
    fake_github.merge_state = fake_github.state(False, "", HEAD_SHA, "main")

    result = await MergeReconciler(reconcile_context.db, fake_github).reconcile(
        reconcile_context.operation_id,
    )

    assert result.status == "blocked"
    assert result.merge_commit == ""
    assert fake_github.merge_calls == []
    assert (await stored_operation(reconcile_context))["status"] == "blocked"
    audits, outbox = await stored_events(reconcile_context, "merge.blocked")
    assert len(audits) == 1
    assert len(outbox) == 1


@pytest.mark.parametrize("commit", ["", "abc", "C" * 40, "g" * 40])
async def test_merged_remote_without_full_lower_hex_commit_is_blocked(
    reconcile_context, fake_github, commit,
):
    fake_github.merge_state = fake_github.state(True, commit, HEAD_SHA, "main")

    result = await MergeReconciler(reconcile_context.db, fake_github).reconcile(
        reconcile_context.operation_id,
    )

    assert result.status == "blocked"
    assert "commit" in result.reason
    operation = await stored_operation(reconcile_context)
    assert operation["status"] == "blocked"
    assert operation["merge_commit"] == ""
    assert await stored_events(reconcile_context, "merge.reconciled") == ([], [])
    assert fake_github.merge_calls == []


@pytest.mark.parametrize(
    "state",
    [
        MergeState(True, MERGE_COMMIT, "b" * 40, "main"),
        MergeState(True, MERGE_COMMIT, HEAD_SHA, "release"),
        MergeState(False, "", HEAD_SHA, "main"),
    ],
)
async def test_remote_head_base_or_merge_mismatch_requires_manual_review(
    reconcile_context, fake_github, state,
):
    fake_github.merge_state = state

    result = await MergeReconciler(reconcile_context.db, fake_github).reconcile(
        reconcile_context.operation_id,
    )

    assert result.status == "blocked"
    assert (await stored_operation(reconcile_context))["status"] == "blocked"
    assert (await stored_operation(reconcile_context))["merge_commit"] == ""
    assert await stored_events(reconcile_context, "merge.reconciled") == ([], [])
    assert fake_github.merge_calls == []


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("snapshot", "repository", "other/repo"),
        ("snapshot", "number", NUMBER + 1),
        ("snapshot", "repository_id", 100),
        ("snapshot", "bound_head_sha", "b" * 40),
        ("snapshot", "bound_base_sha", "d" * 40),
        ("snapshot", "bound_run_id", "other-run"),
        ("snapshot", "bound_task_id", "00000000-0000-0000-0000-000000000000"),
        ("snapshot", "bound_revision", 999),
    ],
)
async def test_corrupt_decision_or_binding_identity_is_blocked_before_github(
    reconcile_context, fake_github, section, field, value,
):
    async with reconcile_context.db.session() as session:
        facts = (await session.execute(text(
            "SELECT facts_json FROM merge_decisions WHERE id=:decision"
        ), {"decision": reconcile_context.decision_id})).scalar_one()
        facts = copy.deepcopy(facts)
        facts[section][field] = value
        await session.execute(text(
            "UPDATE merge_decisions SET facts_json=CAST(:facts AS jsonb) WHERE id=:decision"
        ), {"facts": json.dumps(facts), "decision": reconcile_context.decision_id})

    result = await MergeReconciler(reconcile_context.db, fake_github).reconcile(
        reconcile_context.operation_id,
    )

    assert result.status == "blocked"
    assert "binding" in result.reason or "decision" in result.reason
    assert fake_github.fetch_state_calls == []
    assert fake_github.merge_calls == []


async def test_repository_resolution_survives_disabled_and_deleted_policy(
    reconcile_context, fake_github,
):
    async with reconcile_context.db.session() as session:
        await session.execute(text("DELETE FROM policies"))
    fake_github.merge_state = fake_github.state(True, MERGE_COMMIT, HEAD_SHA, "main")

    result = await MergeReconciler(reconcile_context.db, fake_github).reconcile(
        reconcile_context.operation_id,
    )

    assert result.merged is True
    assert fake_github.fetch_state_calls == [(REPOSITORY, NUMBER)]


@pytest.mark.parametrize(
    "state",
    [
        MergeState(False, "", HEAD_SHA, "main"),
        MergeState(True, "d" * 40, HEAD_SHA, "main"),
        MergeState(True, MERGE_COMMIT, "b" * 40, "main"),
        MergeState(True, MERGE_COMMIT, HEAD_SHA, "release"),
    ],
)
async def test_recorded_merge_replay_rechecks_remote_and_blocks_mismatch(
    reconcile_context, fake_github, state,
):
    fake_github.merge_state = fake_github.state(True, MERGE_COMMIT, HEAD_SHA, "main")
    reconciler = MergeReconciler(reconcile_context.db, fake_github)
    assert (await reconciler.reconcile(reconcile_context.operation_id)).merged is True
    fake_github.merge_state = state

    replay = await reconciler.reconcile(reconcile_context.operation_id)

    assert replay.status == "blocked"
    assert "recorded merge" in replay.reason
    operation = await stored_operation(reconcile_context)
    assert operation["status"] == "blocked"
    assert operation["merge_commit"] == MERGE_COMMIT  # never rewrite the observed commit
    audits, outbox = await stored_events(reconcile_context, "merge.blocked")
    assert len(audits) == 1
    assert len(outbox) == 1
    assert fake_github.merge_calls == []


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(CANARY),
        httpx.ReadTimeout(CANARY),
        RuntimeError("401 " + CANARY),
        RuntimeError("403 " + CANARY),
        RuntimeError("404 " + CANARY),
        RuntimeError("429 " + CANARY),
    ],
)
async def test_github_failures_remain_retryable_reconciling_and_sanitized(
    reconcile_context, fake_github, error,
):
    fake_github.fetch_state_error = error

    result = await MergeReconciler(reconcile_context.db, fake_github).reconcile(
        reconcile_context.operation_id,
    )

    assert result.status == "reconciling"
    assert CANARY not in result.reason
    operation = await stored_operation(reconcile_context)
    assert operation["status"] == "reconciling"
    assert operation["merge_commit"] == ""
    assert CANARY not in operation["error_text"]
    assert fake_github.merge_calls == []


@pytest.mark.parametrize("message", [
    "incomplete or invalid GitHub merge commit",
    "merged GitHub pull request has no verifiable merge commit",
])
async def test_github_client_invalid_merged_facts_are_manual_block_not_retry(
    reconcile_context, fake_github, message,
):
    # The real client raises ValueError before returning MergeState for these facts.
    fake_github.fetch_state_error = ValueError(message + " " + CANARY)

    result = await MergeReconciler(reconcile_context.db, fake_github).reconcile(
        reconcile_context.operation_id,
    )

    assert result.status == "blocked"
    assert CANARY not in result.reason
    operation = await stored_operation(reconcile_context)
    assert operation["status"] == "blocked"
    assert operation["merge_commit"] == ""
    assert CANARY not in operation["error_text"]
    assert fake_github.merge_calls == []


async def test_concurrent_replays_record_one_audit_outbox_and_zhuchuang_sync(
    reconcile_context, fake_github, tmp_path,
):
    run_dir = tmp_path / reconcile_context.run_id
    run_dir.mkdir()
    fake_github.merge_state = fake_github.state(True, MERGE_COMMIT, HEAD_SHA, "main")
    sync_calls = []

    def controlled_sync(directory, run_id, number, commit, _repository):
        sync_calls.append((directory, run_id, number, commit))
        return sync_result(run_id)

    reconciler = MergeReconciler(
        reconcile_context.db, fake_github, runs_root=tmp_path, sync=controlled_sync,
    )
    results = await asyncio.gather(*(
        reconciler.reconcile(reconcile_context.operation_id) for _ in range(12)
    ))

    assert {result.merge_commit for result in results} == {MERGE_COMMIT}
    assert sync_calls == [(run_dir, reconcile_context.run_id, NUMBER, MERGE_COMMIT)]
    for action in ("merge.reconciled", "merge.zhuchuang_synced"):
        audits, outbox = await stored_events(reconcile_context, action)
        assert len(audits) == 1
        assert len(outbox) == 1
    assert fake_github.merge_calls == []


async def test_zhuchuang_failure_preserves_merged_and_replay_recovers_without_duplicates(
    reconcile_context, fake_github, tmp_path,
):
    run_dir = tmp_path / reconcile_context.run_id
    run_dir.mkdir()
    fake_github.merge_state = fake_github.state(True, MERGE_COMMIT, HEAD_SHA, "main")
    attempts = []

    def failing_sync(directory, run_id, number, commit, _repository):
        attempts.append((directory, run_id, number, commit))
        raise RuntimeError("filesystem failed " + CANARY)

    reconciler = MergeReconciler(
        reconcile_context.db, fake_github, runs_root=tmp_path, sync=failing_sync,
    )
    first = await reconciler.reconcile(reconcile_context.operation_id)
    repeated_failure = await reconciler.reconcile(reconcile_context.operation_id)

    assert first.merged is True and repeated_failure.merged is True
    assert len(attempts) == 2  # failed synchronization is retryable
    operation = await stored_operation(reconcile_context)
    assert operation["status"] == "merged"
    assert operation["merge_commit"] == MERGE_COMMIT
    assert "sync" in operation["error_text"].lower()
    assert CANARY not in operation["error_text"]
    for action in ("merge.reconciled", "merge.zhuchuang_sync_blocked"):
        audits, outbox = await stored_events(reconcile_context, action)
        assert len(audits) == 1
        assert len(outbox) == 1
    assert await stored_events(reconcile_context, "merge.zhuchuang_synced") == ([], [])

    def recovered_sync(directory, run_id, number, commit, _repository):
        attempts.append((directory, run_id, number, commit))
        return sync_result(run_id)

    reconciler.sync = recovered_sync
    recovered = await reconciler.reconcile(reconcile_context.operation_id)
    replay = await reconciler.reconcile(reconcile_context.operation_id)

    assert recovered.merged is True and replay.merged is True
    assert len(attempts) == 3  # one successful retry; final replay is a no-op
    assert (await stored_operation(reconcile_context))["error_text"] == ""
    audits, outbox = await stored_events(reconcile_context, "merge.zhuchuang_synced")
    assert len(audits) == 1
    assert len(outbox) == 1
    audits, outbox = await stored_events(reconcile_context, "merge.zhuchuang_sync_blocked")
    assert len(audits) == 1
    assert len(outbox) == 1
    assert fake_github.merge_calls == []


async def test_unverified_sync_result_is_a_blocked_sync_not_success(
    reconcile_context, fake_github, tmp_path,
):
    (tmp_path / reconcile_context.run_id).mkdir()
    fake_github.merge_state = fake_github.state(True, MERGE_COMMIT, HEAD_SHA, "main")
    reconciler = MergeReconciler(
        reconcile_context.db, fake_github, runs_root=tmp_path,
        sync=lambda *args: {"run_id": "wrong-run"},
    )

    result = await reconciler.reconcile(reconcile_context.operation_id)

    assert result.merged is True
    assert (await stored_operation(reconcile_context))["status"] == "merged"
    assert "sync" in (await stored_operation(reconcile_context))["error_text"].lower()
    assert await stored_events(reconcile_context, "merge.zhuchuang_synced") == ([], [])
    audits, _ = await stored_events(reconcile_context, "merge.zhuchuang_sync_blocked")
    assert len(audits) == 1


def test_sync_zhuchuang_merge_writes_only_controlled_payload_and_cleans_temp(
    tmp_path, monkeypatch,
):
    run_dir = tmp_path / "run-1"
    run_dir.mkdir()
    captured = {}

    def fake_sync(directory, update_path):
        path = Path(update_path)
        assert Path(directory) == run_dir
        assert path.parent == run_dir
        assert path.is_file()
        captured["path"] = path
        captured["payload"] = json.loads(path.read_text(encoding="utf-8"))
        return sync_result("run-1")

    monkeypatch.setattr(
        "agent_control.merge_reconciler._load_zhuchuang_sync_run", lambda: fake_sync,
    )
    result = sync_zhuchuang_merge(run_dir, "run-1", NUMBER, MERGE_COMMIT, REPOSITORY)

    assert result["development"]["merge_commit"] == MERGE_COMMIT
    assert captured["payload"] == {
        "pull_requests": [{
            "number": NUMBER,
            "url": f"https://github.com/{REPOSITORY}/pull/{NUMBER}",
            "state": "closed",
            "merged": True,
            "review": "approved",
            "ci": "passed",
        }],
        "merge": {
            "pull_request": NUMBER,
            "commit": MERGE_COMMIT,
            "authorized": True,
            "run_id": "run-1",
            "scope": f"PR #{NUMBER}",
        },
    }
    assert "deployment" not in captured["payload"]
    assert not captured["path"].exists()
    assert list(run_dir.iterdir()) == []


def test_sync_zhuchuang_failure_is_sanitized_and_cleans_temp(tmp_path, monkeypatch):
    run_dir = tmp_path / "run-1"
    run_dir.mkdir()

    def failing_sync(directory, update_path):
        assert Path(update_path).is_file()
        raise RuntimeError("secret details " + CANARY)

    monkeypatch.setattr(
        "agent_control.merge_reconciler._load_zhuchuang_sync_run", lambda: failing_sync,
    )
    with pytest.raises(ZhuchuangSyncError) as caught:
        sync_zhuchuang_merge(run_dir, "run-1", NUMBER, MERGE_COMMIT, REPOSITORY)

    assert CANARY not in str(caught.value)
    assert list(run_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("run_id", "number", "commit"),
    [("", NUMBER, MERGE_COMMIT), ("run-1", 0, MERGE_COMMIT), ("run-1", True, MERGE_COMMIT),
     ("run-1", NUMBER, "abc"), ("../run-1", NUMBER, MERGE_COMMIT)],
)
def test_sync_zhuchuang_rejects_invalid_controlled_facts_before_call(
    tmp_path, monkeypatch, run_id, number, commit,
):
    called = False

    def fake_sync(*args):
        nonlocal called
        called = True

    monkeypatch.setattr(
        "agent_control.merge_reconciler._load_zhuchuang_sync_run", lambda: fake_sync,
    )
    with pytest.raises(ValueError):
        sync_zhuchuang_merge(tmp_path, run_id, number, commit, REPOSITORY)
    assert called is False


def test_real_zhuchuang_sync_success_replay_never_deploys_or_passes_acceptance(
    tmp_path, monkeypatch,
):
    zhuchuang = Path(__file__).resolve().parents[3] / "agent-infra" / "zhuchuang"
    monkeypatch.syspath_prepend(str(zhuchuang))
    from contracts import atomic_write_json, make_manifest
    from fallback import build_chapters
    from lifecycle import ensure_lifecycle

    # Exercise the real sync_run contract without requiring its optional Word renderer.
    render_boundary = ModuleType("render_docx")
    render_boundary._render_document_unlocked = lambda *args, **kwargs: None
    render_boundary.write_markdown = lambda *args, **kwargs: None

    def invalidate_delivery(directory, manifest, status="not_delivered", error=""):
        manifest["document"]["status"] = "stale"
        manifest["delivery"] = {
            "status": status, "docx": "", "source_hash": "",
            "evidence_hash": "", "error": error,
        }
        atomic_write_json(Path(directory) / "manifest.json", manifest)

    render_boundary.invalidate_delivery = invalidate_delivery
    monkeypatch.setitem(sys.modules, "render_docx", render_boundary)
    import orchestrator

    run_id = "controlled-merge-run"
    run_dir = tmp_path / run_id
    run_dir.mkdir()
    manifest = ensure_lifecycle(make_manifest(
        "统一智能 Agent", "a" * 40, False, "rule", "", run_id, "now",
    ))
    chapters = build_chapters("统一智能 Agent", "", [])
    atomic_write_json(run_dir / "manifest.json", manifest)
    atomic_write_json(run_dir / "chapters.json", chapters)
    atomic_write_json(run_dir / "evidence.json", [])

    def save_without_rendering(directory, synced, updated, evidence):
        atomic_write_json(Path(directory) / "manifest.json", synced)
        atomic_write_json(Path(directory) / "chapters.json", updated)
        return synced

    monkeypatch.setattr(orchestrator, "_save_review_and_render", save_without_rendering)
    repository = "ccvccp/zhuxiang-jiu"
    first = sync_zhuchuang_merge(run_dir, run_id, NUMBER, MERGE_COMMIT, repository)
    first_revision = first["document"]["revision"]
    replay = sync_zhuchuang_merge(run_dir, run_id, NUMBER, MERGE_COMMIT, repository)

    for synced in (first, replay):
        assert synced["development"]["merge_commit"] == MERGE_COMMIT
        assert synced["development"]["pull_requests"] == [{
            "number": NUMBER,
            "url": f"https://github.com/{repository}/pull/{NUMBER}",
            "state": "closed",
            "merged": True,
            "review": "approved",
            "ci": "passed",
        }]
        assert synced["lifecycle"]["stage"] == "awaiting_deployment"
        assert synced["lifecycle"]["awaiting"] == "deployment"
        assert synced["lifecycle"]["status"] == "awaiting_confirmation"
        assert not synced["authorization"]["deployment"]
        assert synced["development"]["commits"] == [MERGE_COMMIT]
        assert synced.get("deployment", {}).get("records", []) == []
        assert json.loads((run_dir / "chapters.json").read_text(encoding="utf-8"))[
            "acceptance"
        ]["content"]["conclusion"] == "pending"
    assert replay["document"]["revision"] == first_revision
    assert not list(run_dir.glob(".agent-control-merge-*.json"))
