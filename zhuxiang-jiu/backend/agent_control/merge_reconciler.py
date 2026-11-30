import json
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

from .audit import AuditService, lock_audit_chain
from .github_client import GitHubFactsUnavailable, MergeState


_SHA = re.compile(r"[0-9a-f]{40}")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_GITHUB_UNAVAILABLE = "GitHub merge facts unavailable; reconciliation remains retryable"
_SYNC_BLOCKED = "Zhuchuang merge fact sync blocked; merged GitHub facts retained"


@dataclass(frozen=True)
class BlockedState:
    status: str
    reason: str
    merge_commit: str = ""


class ZhuchuangSyncError(RuntimeError):
    """A sanitized failure to synchronize an already verified merge."""


def _load_zhuchuang_sync_run():
    zhuchuang = Path(__file__).resolve().parents[2] / "agent-infra" / "zhuchuang"
    if not zhuchuang.is_dir():
        raise RuntimeError("Zhuchuang orchestrator is unavailable")
    directory = str(zhuchuang)
    if directory not in sys.path:
        sys.path.insert(0, directory)
    from orchestrator import sync_run

    return sync_run


def _valid_sha(value):
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _validate_sync_identity(run_id, pr_number, merge_commit):
    if (
        not isinstance(run_id, str)
        or _RUN_ID.fullmatch(run_id) is None
        or run_id in {".", ".."}
    ):
        raise ValueError("a safe exact run_id is required")
    if type(pr_number) is not int or pr_number < 1:
        raise ValueError("a positive pull request number is required")
    if not _valid_sha(merge_commit):
        raise ValueError("a full lowercase merge commit is required")


def sync_zhuchuang_merge(run_dir, run_id, pr_number, merge_commit, repository):
    """Synchronize only verified PR and merge facts through the existing entry point."""
    _validate_sync_identity(run_id, pr_number, merge_commit)
    if not isinstance(repository, str) or _REPOSITORY.fullmatch(repository) is None:
        raise ValueError("a trusted canonical repository is required")
    root = Path(run_dir).resolve()
    if not root.is_dir():
        raise ValueError("run_dir must be an existing controlled directory")
    payload = {
        "pull_requests": [{
            "number": pr_number,
            "url": f"https://github.com/{repository}/pull/{pr_number}",
            "state": "closed",
            "merged": True,
            "review": "approved",
            "ci": "passed",
        }],
        "merge": {
            "pull_request": pr_number,
            "commit": merge_commit,
            "authorized": True,
            "run_id": run_id,
            "scope": f"PR #{pr_number}",
        },
    }
    update_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=root,
            prefix=".agent-control-merge-", suffix=".json", delete=False,
        ) as update:
            update_path = Path(update.name).resolve()
            if update_path.parent != root:
                raise ValueError("temporary merge evidence escaped run_dir")
            json.dump(payload, update, ensure_ascii=False, sort_keys=True)
        return _load_zhuchuang_sync_run()(root, update_path)
    except Exception:
        raise ZhuchuangSyncError(
            "Zhuchuang merge fact synchronization failed; retry synchronization"
        ) from None
    finally:
        if update_path is not None:
            update_path.unlink(missing_ok=True)


class MergeReconciler:
    def __init__(self, db, github, *, runs_root=None, sync=None, audit=None):
        self.db = db
        self.github = github
        self.runs_root = Path(runs_root).resolve() if runs_root is not None else None
        self.sync = sync or sync_zhuchuang_merge
        self.audit = audit or AuditService()

    async def _load_operation(self, session, operation_id):
        return (await session.execute(text("""
            SELECT o.*,d.facts_json,
              b.repository_id,b.pull_request,b.run_id,b.task_id,b.revision_id,
              b.head_sha,b.base_sha,r.revision
            FROM merge_operations o
            JOIN merge_decisions d ON d.id=o.decision_id
            JOIN pull_request_bindings b ON b.id=d.binding_id
            JOIN task_revisions r ON r.id=b.revision_id
            WHERE o.id=:id FOR UPDATE OF o
        """), {"id": operation_id})).mappings().one_or_none()

    @staticmethod
    def _unchanged(operation, current):
        return current is not None and all(
            current[name] == operation[name]
            for name in ("decision_id", "requested_at", "status", "merge_commit")
        )

    async def _block_after_io(self, operation, reason):
        async with self.db.session() as session:
            current = await self._load_operation(session, operation["id"])
            if not self._unchanged(operation, current):
                return BlockedState(
                    "reconciling", "merge operation changed during external I/O",
                    "" if current is None else current["merge_commit"],
                )
            return await self._block(session, current, reason)

    async def reconcile(self, operation_id):
        # Lock only long enough to snapshot and validate local facts. Every remote
        # or filesystem call happens after this transaction has committed.
        async with self.db.session() as session:
            operation = await self._load_operation(session, operation_id)
            if operation is None:
                raise KeyError("merge operation not found")
            if operation["status"] == "blocked":
                return BlockedState(
                    "blocked", operation["error_text"] or "manual review required",
                    operation["merge_commit"],
                )
            if operation["status"] not in {"reconciling", "merged"}:
                raise ValueError("merge operation is not awaiting reconciliation")
            try:
                repository = self._repository(operation)
            except (KeyError, TypeError, ValueError):
                return await self._block(
                    session, operation,
                    "merge decision facts or pull request binding are inconsistent",
                )

        try:
            state = await self.github.fetch_merge_state(
                repository, operation["pull_request"],
            )
        except Exception as exc:
            if isinstance(exc, ValueError) and not isinstance(exc, GitHubFactsUnavailable):
                return await self._block_after_io(
                    operation, "GitHub returned inconsistent or unverifiable merge facts",
                )
            if operation["status"] == "reconciling":
                async with self.db.session() as session:
                    await session.execute(text("""
                        UPDATE merge_operations SET error_text=:reason
                        WHERE id=:id AND status='reconciling'
                    """), {"id": operation_id, "reason": _GITHUB_UNAVAILABLE})
            return BlockedState(
                "reconciling", _GITHUB_UNAVAILABLE, operation["merge_commit"],
            )

        if operation["status"] == "merged":
            if not self._matches_recorded_merge(state, operation):
                return await self._block_after_io(
                    operation, "recorded merge no longer matches GitHub facts",
                )
            await self._sync_zhuchuang_unlocked(operation)
            return MergeState(
                True, operation["merge_commit"], operation["head_sha"],
                self._expected_base(operation),
            )

        if getattr(state, "head_sha", None) != operation["head_sha"]:
            return await self._block_after_io(
                operation, "PR head changed while merge result was unknown",
            )
        if getattr(state, "base_ref", None) != self._expected_base(operation):
            return await self._block_after_io(
                operation, "PR base changed while merge result was unknown",
            )
        if getattr(state, "merged", None) is not True:
            return await self._block_after_io(
                operation, "PR remains unmerged; manual review required",
            )
        merge_commit = getattr(state, "merge_commit", None)
        if not _valid_sha(merge_commit):
            return await self._block_after_io(
                operation, "merged PR has no verifiable full merge commit",
            )

        async with self.db.session() as session:
            current = await self._load_operation(session, operation_id)
            if not self._unchanged(operation, current):
                return BlockedState(
                    "reconciling", "merge operation changed during external I/O",
                    "" if current is None else current["merge_commit"],
                )
            recorded = await self._record_merged(session, current, merge_commit)
            if recorded is not None:
                return recorded
            operation = current
        await self._sync_zhuchuang_unlocked(operation, merge_commit=merge_commit)
        return MergeState(
            True, merge_commit, operation["head_sha"], self._expected_base(operation),
        )

    @staticmethod
    def _repository(operation):
        facts = operation["facts_json"]
        if not isinstance(facts, dict):
            raise ValueError("decision facts are unavailable")
        snapshot = facts.get("snapshot")
        policy = facts.get("policy")
        if not isinstance(snapshot, dict) or not isinstance(policy, dict):
            raise ValueError("decision facts are incomplete")
        repository = snapshot.get("repository")
        if (
            not isinstance(repository, str)
            or _REPOSITORY.fullmatch(repository) is None
            or repository != policy.get("repository")
            or repository != snapshot.get("base_repository")
        ):
            raise ValueError("immutable repository identity is inconsistent")
        expected = {
            "repository_id": operation["repository_id"],
            "number": operation["pull_request"],
            "run_id": str(operation["run_id"]),
            "task_id": str(operation["task_id"]),
            "revision": operation["revision"],
            "head_sha": operation["head_sha"],
            "base_sha": operation["base_sha"],
            "bound_run_id": str(operation["run_id"]),
            "bound_task_id": str(operation["task_id"]),
            "bound_revision": operation["revision"],
            "bound_head_sha": operation["head_sha"],
            "bound_base_sha": operation["base_sha"],
        }
        for name, value in expected.items():
            if snapshot.get(name) != value:
                raise ValueError("decision facts do not match the persisted binding")
        if not isinstance(snapshot.get("base_ref"), str) or not snapshot["base_ref"]:
            raise ValueError("decision base ref is unavailable")
        return repository

    @staticmethod
    def _expected_base(operation):
        return operation["facts_json"]["snapshot"]["base_ref"]

    def _matches_recorded_merge(self, state, operation):
        return (
            getattr(state, "merged", None) is True
            and getattr(state, "merge_commit", None) == operation["merge_commit"]
            and _valid_sha(operation["merge_commit"])
            and getattr(state, "head_sha", None) == operation["head_sha"]
            and getattr(state, "base_ref", None) == self._expected_base(operation)
        )

    async def _append(self, session, operation, action, result, details, reason=""):
        await self.audit.append(
            session,
            actor="merge-reconciler",
            action=action,
            resource_type="merge_operation",
            resource_id=str(operation["id"]),
            request_id=str(operation["id"]),
            result=result,
            run_id=str(operation["run_id"]),
            task_id=str(operation["task_id"]),
            reason=reason,
            after=details,
            payload=details,
        )
        await self.audit.emit(
            session,
            topic=action,
            aggregate_id=str(operation["id"]),
            payload=details,
        )

    async def _block(self, session, operation, reason):
        changed = await session.execute(text("""
            UPDATE merge_operations
            SET status='blocked',error_text=:reason,completed_at=now()
            WHERE id=:id AND status IN ('reconciling','merged') RETURNING id
        """), {"id": operation["id"], "reason": reason})
        if changed.scalar_one_or_none() is not None:
            details = {
                "status": "blocked", "reason": reason,
                "merge_commit": operation["merge_commit"],
            }
            await self._append(
                session, operation, "merge.blocked", "blocked", details, reason,
            )
        return BlockedState("blocked", reason, operation["merge_commit"])

    async def _record_merged(self, session, operation, merge_commit):
        changed = await session.execute(text("""
            UPDATE merge_operations
            SET status='merged',merge_commit=:commit,error_text='',completed_at=now()
            WHERE id=:id AND status='reconciling' RETURNING id
        """), {"id": operation["id"], "commit": merge_commit})
        if changed.scalar_one_or_none() is not None:
            details = {"status": "merged", "merge_commit": merge_commit}
            await self._append(
                session, operation, "merge.reconciled", "merged", details,
            )
            return None

        current = (await session.execute(text(
            "SELECT status,merge_commit FROM merge_operations WHERE id=:id"
        ), {"id": operation["id"]})).mappings().one()
        if current["status"] == "merged" and current["merge_commit"] == merge_commit:
            return MergeState(
                True, merge_commit, operation["head_sha"], self._expected_base(operation),
            )
        return await self._block(
            session, operation,
            "recorded merge commit conflicts with the conditional reconciliation update",
        )

    def _run_dir(self, run_id):
        candidate = (self.runs_root / run_id).resolve()
        if candidate.parent != self.runs_root or candidate.name != run_id:
            raise ValueError("run_id must resolve directly below the configured runs root")
        return candidate

    @staticmethod
    def _verified_sync_result(result, run_id, number, commit, repository):
        if not isinstance(result, dict) or result.get("run_id") != run_id:
            raise ValueError("Zhuchuang returned a different run")
        development = result.get("development")
        authorization = result.get("authorization")
        if not isinstance(development, dict) or not isinstance(authorization, dict):
            raise ValueError("Zhuchuang merge facts are missing")
        if development.get("merge_commit") != commit:
            raise ValueError("Zhuchuang returned a different merge commit")
        records = development.get("pull_requests")
        if not isinstance(records, list) or not any(
            isinstance(record, dict)
            and record.get("number") == number
            and record.get("url") == f"https://github.com/{repository}/pull/{number}"
            and record.get("state") == "closed"
            and record.get("merged") is True
            for record in records
        ):
            raise ValueError("Zhuchuang did not record the merged pull request")
        if authorization.get("merge") != {
            "run_id": run_id, "scope": f"PR #{number}", "confirmed": True,
        }:
            raise ValueError("Zhuchuang merge authorization evidence is inconsistent")

    async def _has_sync_event(self, session, operation, action, number, commit):
        return (await session.execute(text("""
            SELECT event_id FROM audit_events
            WHERE resource_id=:operation AND action=:action
              AND payload_json->>'run_id'=:run
              AND payload_json->>'pr_number'=:number
              AND payload_json->>'merge_commit'=:commit
            LIMIT 1
        """), {
            "operation": str(operation["id"]), "action": action,
            "run": str(operation["run_id"]), "number": str(number),
            "commit": commit,
        })).scalar_one_or_none() is not None

    async def _claim_zhuchuang_sync(self, session, operation, number, commit):
        """Claim one process-independent filesystem synchronization attempt."""
        await lock_audit_chain(session)
        if await self._has_sync_event(
            session, operation, "merge.zhuchuang_synced", number, commit,
        ):
            return None
        fence_operation = f"{operation['id']}:{commit}"
        params = {"kind": "zhuchuang.merge.sync", "operation": fence_operation}
        active = (await session.execute(text("""
            SELECT id FROM external_call_fences
            WHERE kind=:kind AND operation_id=:operation AND invalidated_at IS NULL
            LIMIT 1
        """), params)).scalar_one_or_none()
        if active is not None:
            return None
        token = (await session.execute(text("""
            SELECT COALESCE(MAX(fencing_token),0)+1 FROM external_call_fences
            WHERE kind=:kind AND operation_id=:operation
        """), params)).scalar_one()
        return (await session.execute(text("""
            INSERT INTO external_call_fences(kind,operation_id,fencing_token)
            VALUES(:kind,:operation,:token) RETURNING id
        """), {**params, "token": token})).scalar_one()

    async def _sync_zhuchuang_unlocked(self, operation, *, merge_commit=""):
        if self.runs_root is None:
            return
        commit = merge_commit or operation["merge_commit"]
        run_id = str(operation["run_id"])
        number = operation["pull_request"]
        repository = self._repository(operation)
        details = {
            "status": "merged", "run_id": run_id, "pr_number": str(number),
            "merge_commit": commit,
        }
        async with self.db.session() as session:
            call_id = await self._claim_zhuchuang_sync(session, operation, number, commit)
            if call_id is None:
                return

        # The claim transaction is committed. No database session, transaction, or
        # operation row lock remains alive during filesystem synchronization.
        try:
            result = self.sync(self._run_dir(run_id), run_id, number, commit, repository)
            self._verified_sync_result(result, run_id, number, commit, repository)
        except Exception:
            async with self.db.session() as session:
                # A failed attempt is retryable; successful fences remain durable.
                await session.execute(text("""
                    UPDATE external_call_fences
                    SET invalidated_at=now(),invalidation_reason=:reason
                    WHERE id=:call AND invalidated_at IS NULL
                """), {"call": call_id, "reason": _SYNC_BLOCKED})
                current = await self._load_operation(session, operation["id"])
                if current is None or current["status"] != "merged":
                    return
                await session.execute(text("""
                    UPDATE merge_operations SET error_text=:reason
                    WHERE id=:id AND status='merged'
                """), {"id": operation["id"], "reason": _SYNC_BLOCKED})
                if not await self._has_sync_event(
                    session, current, "merge.zhuchuang_sync_blocked", number, commit,
                ):
                    await self._append(
                        session, current, "merge.zhuchuang_sync_blocked", "blocked",
                        {**details, "reason": _SYNC_BLOCKED}, _SYNC_BLOCKED,
                    )
            return

        async with self.db.session() as session:
            current = await self._load_operation(session, operation["id"])
            if current is None or current["status"] != "merged":
                return
            await session.execute(text("""
                UPDATE merge_operations SET error_text='' WHERE id=:id AND status='merged'
            """), {"id": operation["id"]})
            if not await self._has_sync_event(
                session, current, "merge.zhuchuang_synced", number, commit,
            ):
                await self._append(
                    session, current, "merge.zhuchuang_synced", "merged", details,
                )
