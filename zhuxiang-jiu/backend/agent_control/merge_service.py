import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, replace

import httpx
from sqlalchemy import text

from .audit import AuditService, lock_audit_chain
from .claims import ClaimService, StaleLease
from .emergency_stop import EmergencyStopService
from .external_fences import ExternalCallFence, InvalidatedExternalCall
from .merge_policy import Decision, MergePolicy, PullRequestSnapshot, evaluate


_SHA = re.compile(r"[0-9a-f]{40}")
_MERGE_METHODS = {"squash", "merge", "rebase"}
_LOCAL_FACT_NAMES = (
    "reviewed_source_hash",
    "review_blockers",
    "unresolved_blocking_reviews",
    "requested_merge_method",
    "quota_ok",
    "audit_ok",
    "service_account_valid",
    "lease_valid",
)
_GITHUB_405 = "GitHub rejected merge; reconcile current PR facts"


@dataclass(frozen=True)
class DecisionRecord:
    decision_id: object
    eligible: bool
    blockers: tuple[str, ...]
    mode: str
    operation_status: str
    merge_commit: str = ""


class LocalFactsUnavailable(ValueError):
    """A sanitized local-fact validation failure."""


class _StopUnavailable(RuntimeError):
    pass


class _InvalidMergeResult(ValueError):
    pass


def _canonical(value) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
    )


def _hash(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _blocked_decision(
    policy: MergePolicy,
    snapshot: PullRequestSnapshot,
    blockers,
    extra_facts: dict,
) -> Decision:
    evaluated = evaluate(policy, snapshot)
    material = {"policy": asdict(policy), "snapshot": asdict(snapshot), **extra_facts}
    return Decision(
        False,
        tuple(sorted(set(evaluated.blockers).union(blockers))),
        _hash(material),
    )


class MergeService:
    def __init__(self, db, github, mode="off", *, stops=None, audit=None):
        if mode not in {"off", "shadow", "enforced"}:
            raise ValueError("invalid auto merge mode")
        self.db = db
        self.github = github
        self.mode = mode
        self.stops = stops or EmergencyStopService(db)
        self.audit = audit or AuditService()
        self.fences = ExternalCallFence(db)

    async def decide_and_execute(self, lease, repository, number, expected_head_sha):
        if self.mode == "off":
            return DecisionRecord(None, False, ("policy_disabled",), self.mode, "blocked")
        self._require_allowlist(repository)
        policy = await self._current_policy(repository)
        binding, raw_document, current = await self._load_local(
            lease, number, expected_head_sha,
        )
        first = await self._fetch_decision(
            repository, number, binding, raw_document, current, policy, lease,
        )
        if isinstance(first, DecisionRecord):
            return first
        snapshot, decision, decision_id = first
        if not decision.eligible:
            return DecisionRecord(
                decision_id, False, decision.blockers, self.mode, "blocked",
            )

        stopped = await self._stopped(binding["repository_id"])
        if stopped is not False:
            return await self._persist_stop_block(
                binding, policy, snapshot, lease, stopped,
            )
        if self.mode == "shadow":
            return DecisionRecord(
                decision_id, True, (), self.mode, "shadow",
            )

        # Refresh both persisted local inputs and GitHub facts. No first-pass object,
        # including the policy or current execution, is reused as second-pass proof.
        second_policy = await self._current_policy(repository)
        try:
            second_binding, second_raw_document, second_current = await self._load_local(
                lease, number, expected_head_sha,
            )
        except StaleLease:
            return await self._persist_stale_lease(
                binding, policy, snapshot, lease,
            )
        second = await self._fetch_decision(
            repository, number, second_binding, second_raw_document, second_current,
            second_policy, lease,
        )
        if isinstance(second, DecisionRecord):
            return second
        refreshed, second_decision, second_id = second

        # Persist every second evaluation before comparing it with the first one.
        # The conflict target is insert-only, so equal hashes retain their first facts.
        if refreshed.head_sha != snapshot.head_sha or refreshed.head_sha != expected_head_sha:
            head_changed = True
        else:
            head_changed = False
        changes = set(second_decision.blockers)
        if second_decision.input_hash != decision.input_hash:
            changes.add("facts_changed")
        if head_changed:
            changes.update(("facts_changed", "head_changed"))
        if refreshed.base_sha != snapshot.base_sha:
            changes.update(("facts_changed", "base_changed"))
        if refreshed.base_ref != snapshot.base_ref:
            changes.update(("facts_changed", "base_ref_changed"))
        if changes:
            return DecisionRecord(
                second_id, False, tuple(sorted(changes)), self.mode, "blocked",
            )
        if not second_decision.eligible:
            return DecisionRecord(
                second_id, False, second_decision.blockers, self.mode, "blocked",
            )

        try:
            operation_id = await self._begin_operation(
                second_id, lease, second_binding["repository_id"],
                expected_input_hash=second_decision.input_hash,
                expected_policy_version=second_policy.version,
            )
        except StaleLease:
            return await self._persist_stale_lease(
                second_binding, second_policy, refreshed, lease,
            )
        except _StopUnavailable:
            return await self._persist_stop_block(
                second_binding, second_policy, refreshed, lease, None,
            )
        if operation_id is None:
            return await self._persist_stop_block(
                second_binding, second_policy, refreshed, lease, True,
            )

        try:
            call_id = await self.fences.accept(
                "github.merge", str(operation_id), lease.fencing_token,
            )
            merged = await self.github.merge(
                repository,
                number,
                expected_head_sha,
                second_policy.merge_method,
                str(operation_id),
            )
            self._validate_merge_result(merged, expected_head_sha)
            await self.fences.assert_current(
                call_id, str(operation_id), lease.fencing_token,
            )
        except (TimeoutError, httpx.TimeoutException):
            await self._finish_operation(
                operation_id, "reconciling", error_text="GitHub merge timeout",
            )
            return DecisionRecord(
                second_id, True, (), self.mode, "reconciling",
            )
        except InvalidatedExternalCall:
            await self._finish_operation(
                operation_id, "reconciling",
                error_text="external call fence changed; merge outcome requires reconciliation",
            )
            return DecisionRecord(
                second_id, True, (), self.mode, "reconciling",
            )
        except Exception as exc:
            rejected = isinstance(exc, ValueError) and str(exc) == _GITHUB_405
            target = "blocked" if rejected else "failed"
            blocker = "merge_rejected" if rejected else "merge_failed"
            await self._finish_operation(
                operation_id,
                target,
                error_text=(
                    "GitHub rejected merge; current facts require reconciliation"
                    if rejected else "GitHub merge did not return a verified success"
                ),
            )
            return DecisionRecord(
                second_id, False, (blocker,), self.mode, target,
            )

        try:
            await self._record_merged(
                operation_id, merged.merge_commit, call_id, lease.fencing_token,
            )
        except InvalidatedExternalCall:
            await self._finish_operation(
                operation_id, "reconciling",
                error_text="external call fence changed before merged commit; reconciliation required",
            )
            return DecisionRecord(second_id, True, (), self.mode, "reconciling")
        return DecisionRecord(
            second_id, True, (), self.mode, "merged", merged.merge_commit,
        )

    def _require_allowlist(self, repository):
        allowlist = {
            item.strip()
            for item in os.environ.get("AGENT_AUTO_MERGE_REPOSITORIES", "").split(",")
            if item.strip()
        }
        if self.mode == "enforced" and repository not in allowlist:
            raise ValueError("repository is not in the exact auto-merge allowlist")

    async def _load_local(self, lease, number, expected_head_sha):
        async with self.db.session() as session:
            task, _attempt = await ClaimService(self.db)._own(session, lease)
            row = (await session.execute(text("""
                SELECT b.*,r.revision
                FROM pull_request_bindings b
                JOIN task_revisions r ON r.id=b.revision_id
                WHERE b.task_id=:task AND b.revision_id=:revision
                  AND b.pull_request=:number AND b.head_sha=:head
                  AND b.repository_id=:repository_id
                FOR UPDATE OF b
            """), {
                "task": lease.task_id,
                "revision": lease.revision_id,
                "number": number,
                "head": expected_head_sha,
                "repository_id": task["repository_id"],
            })).mappings().one_or_none()
            if row is None:
                raise ValueError("PR is not bound to the current task revision and head")
            current_row = (await session.execute(text("""
                SELECT revision FROM task_revisions
                WHERE id=:revision AND task_id=:task
            """), {
                "revision": task["current_revision_id"], "task": task["id"],
            })).mappings().one()
            binding = {
                key: row[key]
                for key in (
                    "id", "repository_id", "pull_request", "run_id", "task_id",
                    "revision_id", "revision", "head_sha", "base_sha",
                    "document_source_hash",
                )
            }
            current = {
                "run_id": task["run_id"],
                "task_id": task["id"],
                "revision": current_row["revision"],
            }
            facts = (await session.execute(text("""
                SELECT id,reviewed_source_hash,review_blockers,unresolved_blocking_reviews,
                       requested_merge_method,quota_ok,audit_ok,service_account_valid,
                       lease_valid,head_sha
                FROM merge_gate_facts WHERE binding_id=:binding
                ORDER BY created_at DESC,id DESC LIMIT 1
                FOR UPDATE
            """), {"binding": binding["id"]})).mappings().first()
            # Model-produced task JSON is deliberately never consulted here. The
            # persisted booleans are only legacy hints; current probes replace them.
            raw_document = dict(facts) if facts is not None else None
            if facts is not None:
                trusted = await self._recompute_gate_facts(session, task, binding)
                if facts["head_sha"] not in (None, binding["head_sha"]):
                    trusted = {name: False for name in trusted}
                else:
                    await session.execute(text("""
                        UPDATE merge_gate_facts
                        SET quota_ok=:quota,audit_ok=:audit,service_account_valid=:service,
                            lease_valid=:lease,fact_source='database_probes',
                            head_sha=:head,observed_at=now()
                        WHERE id=:id
                    """), {
                        "id": facts["id"], "head": binding["head_sha"],
                        "quota": trusted["quota_ok"], "audit": trusted["audit_ok"],
                        "service": trusted["service_account_valid"],
                        "lease": trusted["lease_valid"],
                    })
                raw_document.update(trusted)
            return binding, raw_document, current

    @staticmethod
    async def _recompute_gate_facts(session, task, binding):
        from .audit import verify_chain
        from .quota import QuotaService
        from scripts.agent_control_readiness import _service_account_valid

        task_row = dict(task)
        task_row["task_id"] = task["id"]
        accounts = await QuotaService._lock_accounts(session, task_row)
        quota_ok = True
        for account in accounts:
            active = (await session.execute(text("""
                SELECT coalesce(sum(model_calls),0) model_calls,
                  coalesce(sum(tokens),0) tokens,
                  coalesce(sum(runtime_seconds),0) runtime_seconds,
                  coalesce(sum(github_calls),0) github_calls,
                  count(*) FILTER (WHERE status='reserved') concurrency
                FROM quota_reservations
                WHERE account_id=:account AND status IN ('reserved','settled')
            """), {"account": account["id"]})).mappings().one()
            for field in ("model_calls", "tokens", "runtime_seconds", "github_calls", "concurrency"):
                limit = account["max_" + field]
                if limit is not None and active[field] > limit:
                    quota_ok = False
        try:
            audit_ok = await verify_chain(session)
        except Exception:
            audit_ok = False
        try:
            service_ok = await _service_account_valid(session, "agent_control_service")
        except Exception:
            service_ok = False
        # ClaimService._own() has already locked and validated this exact lease in
        # this transaction; reaching this point is the only source of lease_valid.
        return {
            "quota_ok": quota_ok,
            "audit_ok": audit_ok,
            "service_account_valid": service_ok,
            "lease_valid": True,
        }

    async def record_gate_facts(
        self, lease, binding_id, *, source_artifact_id, reviewed_source_hash,
        review_blockers, unresolved_blocking_reviews, requested_merge_method,
        quota_ok, audit_ok, service_account_valid, lease_valid,
    ):
        if not isinstance(reviewed_source_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", reviewed_source_hash,
        ):
            raise ValueError("reviewed source must be a full lowercase SHA-256")
        async with self.db.session() as session:
            task, attempt = await ClaimService(self.db)._own(session, lease)
            artifact = (await session.execute(text("""
                SELECT a.id,b.head_sha FROM artifacts a
                JOIN pull_request_bindings b ON b.id=:binding
                WHERE a.id=:artifact AND a.attempt_id=:attempt
                  AND a.sha256=:reviewed AND b.document_source_hash=:reviewed
                  AND b.task_id=:task AND b.revision_id=:revision
                FOR UPDATE OF b
            """), {
                "artifact": source_artifact_id, "binding": binding_id,
                "attempt": lease.attempt_id, "reviewed": reviewed_source_hash,
                "task": lease.task_id, "revision": lease.revision_id,
            })).mappings().one_or_none()
            if artifact is None:
                raise ValueError("a matching delivered source artifact is required")
            trusted = await self._recompute_gate_facts(
                session, task, {"head_sha": artifact["head_sha"]},
            )
            document = self._document({
                "reviewed_source_hash": reviewed_source_hash,
                "review_blockers": review_blockers,
                "unresolved_blocking_reviews": unresolved_blocking_reviews,
                "requested_merge_method": requested_merge_method,
                **trusted,
            })
            return (await session.execute(text("""
                INSERT INTO merge_gate_facts(
                  binding_id,source_artifact_id,reviewed_source_hash,review_blockers,
                  unresolved_blocking_reviews,requested_merge_method,quota_ok,audit_ok,
                  service_account_valid,lease_valid,recorded_by,fact_source,head_sha,observed_at
                ) VALUES(
                  :binding,:artifact,:reviewed,CAST(:blockers AS jsonb),:unresolved,
                  :method,:quota,:audit,:service,:lease,:worker,'database_probes',
                  :head,now()
                ) RETURNING id
            """), {
                "binding": binding_id, "artifact": artifact["id"],
                "reviewed": reviewed_source_hash,
                "blockers": json.dumps(document["review_blockers"]),
                "unresolved": document["unresolved_blocking_reviews"],
                "method": document["requested_merge_method"],
                "quota": document["quota_ok"], "audit": document["audit_ok"],
                "service": document["service_account_valid"],
                "lease": document["lease_valid"], "worker": attempt["worker_id"],
                "head": artifact["head_sha"],
            })).scalar_one()

    @staticmethod
    def _document(raw_document):
        if not isinstance(raw_document, dict):
            raise LocalFactsUnavailable("local auto-merge facts are unavailable")
        if any(name not in raw_document for name in _LOCAL_FACT_NAMES):
            raise LocalFactsUnavailable("local auto-merge facts are incomplete")
        document = {name: raw_document[name] for name in _LOCAL_FACT_NAMES}
        if (not isinstance(document["reviewed_source_hash"], str)
                or not document["reviewed_source_hash"].strip()):
            raise LocalFactsUnavailable("local document review facts are invalid")
        blockers = document["review_blockers"]
        if (not isinstance(blockers, (tuple, list))
                or not all(isinstance(item, str) and item.strip() for item in blockers)):
            raise LocalFactsUnavailable("local review blockers are invalid")
        document["review_blockers"] = list(blockers)
        unresolved = document["unresolved_blocking_reviews"]
        if type(unresolved) is not int or unresolved < 0:
            raise LocalFactsUnavailable("local unresolved review count is invalid")
        if document["requested_merge_method"] not in _MERGE_METHODS:
            raise LocalFactsUnavailable("local merge method is invalid")
        for name in ("quota_ok", "audit_ok", "service_account_valid", "lease_valid"):
            if type(document[name]) is not bool:
                raise LocalFactsUnavailable("local boolean gate facts are invalid")
        return document

    async def _fetch_decision(
        self, repository, number, binding, raw_document, current, policy, lease,
    ):
        try:
            document = self._document(raw_document)
            snapshot = await self.github.fetch_snapshot(
                repository, number, binding, document, current_execution=current,
            )
            decision = evaluate(policy, snapshot)
        except LocalFactsUnavailable:
            return await self._persist_unavailable(
                binding, current, policy, lease, "local_facts_unavailable",
            )
        except Exception:
            # API payloads, transport errors and validation errors never become facts.
            return await self._persist_unavailable(
                binding, current, policy, lease, "facts_unavailable",
            )
        decision_id = await self._save_decision(
            binding, policy, snapshot, decision, lease,
        )
        return snapshot, decision, decision_id

    async def _current_policy(self, repository):
        self._require_allowlist(repository)
        async with self.db.session() as session:
            row = (await session.execute(text("""
                SELECT * FROM policies
                WHERE policy_key=:key AND enabled=true
                ORDER BY created_at DESC,id DESC LIMIT 1
            """), {"key": "auto-merge:" + repository})).mappings().one_or_none()
        if row is None:
            return MergePolicy("disabled", repository, mode="off")
        config = dict(row["config_json"])
        return MergePolicy(
            row["version"],
            repository,
            mode=self.mode,
            allowed_base=config["allowed_base"],
            merge_method=config["merge_method"],
            required_checks=tuple(config["required_checks"]),
            redline_globs=tuple(config["redline_globs"]),
        )

    async def _save_decision(self, binding, policy, snapshot, decision, lease):
        facts = {"policy": asdict(policy), "snapshot": asdict(snapshot)}
        return await self._persist_decision(
            binding, policy, decision, lease, facts,
        )

    async def _persist_decision(self, binding, policy, decision, lease, facts):
        values = {
            "binding": binding["id"],
            "policy": policy.version,
            "hash": decision.input_hash,
            "facts": _canonical(facts),
            "eligible": decision.eligible,
            "blockers": json.dumps(decision.blockers),
            "mode": self.mode,
            "attempt": lease.attempt_id,
            "fence": lease.fencing_token,
        }
        async with self.db.session() as session:
            inserted = await session.execute(text("""
                INSERT INTO merge_decisions(
                  binding_id,policy_version,input_hash,facts_json,eligible,
                  blockers_json,mode,attempt_id,fencing_token
                ) VALUES(
                  :binding,:policy,:hash,CAST(:facts AS jsonb),:eligible,
                  CAST(:blockers AS jsonb),:mode,:attempt,:fence
                )
                ON CONFLICT(binding_id,policy_version,input_hash) DO NOTHING
                RETURNING id
            """), values)
            decision_id = inserted.scalar_one_or_none()
            if decision_id is None:
                decision_id = (await session.execute(text("""
                    SELECT id FROM merge_decisions
                    WHERE binding_id=:binding AND policy_version=:policy
                      AND input_hash=:hash
                """), values)).scalar_one()
            return decision_id

    async def _persist_unavailable(
        self, binding, current, policy, lease, blocker,
    ):
        # Deliberately omit raw documents and exception messages: they may contain secrets.
        facts = {
            "policy": asdict(policy),
            "current_execution": {
                "run_id": str(current["run_id"]),
                "task_id": str(current["task_id"]),
                "revision": current["revision"],
            },
            "binding": {
                "repository_id": binding["repository_id"],
                "pull_request": binding["pull_request"],
                "bound_run_id": str(binding["run_id"]),
                "bound_task_id": str(binding["task_id"]),
                "bound_revision": binding["revision"],
                "bound_head_sha": binding["head_sha"],
                "bound_base_sha": binding["base_sha"],
            },
            "unavailable": blocker,
        }
        decision = Decision(False, (blocker,), _hash(facts))
        decision_id = await self._persist_decision(
            binding, policy, decision, lease, facts,
        )
        return DecisionRecord(
            decision_id, False, decision.blockers, self.mode, "blocked",
        )

    async def _stopped(self, repository_id):
        try:
            return await self.stops.is_stopped(str(repository_id))
        except Exception:
            return None

    async def _persist_stop_block(
        self, binding, policy, snapshot, lease, stopped,
    ):
        blocker = "emergency_stop" if stopped is True else "emergency_stop_unavailable"
        facts = {"final_gate": {"emergency_stop": blocker}}
        decision = _blocked_decision(policy, snapshot, (blocker,), facts)
        decision_id = await self._persist_decision(
            binding, policy, decision, lease,
            {"policy": asdict(policy), "snapshot": asdict(snapshot), **facts},
        )
        return DecisionRecord(
            decision_id, False, decision.blockers, self.mode, "blocked",
        )

    async def _persist_stale_lease(self, binding, policy, snapshot, lease):
        stale_snapshot = replace(snapshot, lease_valid=False)
        facts = {"final_gate": {"lease_valid": False}}
        decision = _blocked_decision(
            policy, stale_snapshot, ("lease_stale", "facts_changed"), facts,
        )
        decision_id = await self._persist_decision(
            binding, policy, decision, lease,
            {"policy": asdict(policy), "snapshot": asdict(stale_snapshot), **facts},
        )
        return DecisionRecord(
            decision_id, False, decision.blockers, self.mode, "blocked",
        )

    async def _begin_operation(
        self, decision_id, lease, repository_id, *, expected_input_hash,
        expected_policy_version,
    ):
        async with self.db.session() as session:
            await lock_audit_chain(session)
            decision = (await session.execute(text("""
                SELECT eligible,input_hash,policy_version FROM merge_decisions
                WHERE id=:decision AND mode='enforced' FOR UPDATE
            """), {"decision": decision_id})).mappings().one_or_none()
            if (decision is None or not decision["eligible"]
                    or decision["input_hash"] != expected_input_hash
                    or decision["policy_version"] != expected_policy_version):
                raise ValueError("merge decision is no longer eligible for execution")
            task, _attempt = await ClaimService(self.db)._own(session, lease)
            try:
                stopped = (await session.execute(text("""
                    SELECT 1 FROM emergency_stops
                    WHERE enabled=true AND (
                      scope_type='global'
                      OR (scope_type='repository' AND scope_key=:repository_id)
                    ) LIMIT 1
                """), {"repository_id": str(repository_id)})).scalar_one_or_none()
            except Exception:
                raise _StopUnavailable("emergency stop facts are unavailable") from None
            if stopped is not None:
                return None
            operation_id = (await session.execute(text("""
                INSERT INTO merge_operations(decision_id,idempotency_key,status)
                VALUES(:decision,gen_random_uuid()::text,'pending') RETURNING id
            """), {"decision": decision_id})).scalar_one()
            details = {
                "decision_id": str(decision_id),
                "input_hash": expected_input_hash,
                "fencing_token": lease.fencing_token,
            }
            await self.audit.append(
                session,
                actor="auto-merge",
                action="merge.requested",
                resource_type="merge_operation",
                resource_id=str(operation_id),
                run_id=str(task["run_id"]),
                task_id=str(lease.task_id),
                request_id=str(operation_id),
                result="pending",
                after={"status": "pending", **details},
                payload=details,
            )
            await self.audit.emit(
                session,
                topic="merge.requested",
                aggregate_id=str(operation_id),
                payload=details,
            )
            return operation_id

    @staticmethod
    def _validate_merge_result(merged, expected_head_sha):
        if (not getattr(merged, "merged", False)
                or not isinstance(getattr(merged, "merge_commit", None), str)
                or _SHA.fullmatch(merged.merge_commit) is None
                or getattr(merged, "head_sha", None) != expected_head_sha):
            raise _InvalidMergeResult("merge result could not be verified")

    async def _finish_operation(
        self, operation_id, target, *, error_text="", merge_commit="",
        call_id=None, fencing_token=None,
    ):
        fence_guard = ""
        if target == "merged":
            if call_id is None or type(fencing_token) is not int:
                raise InvalidatedExternalCall("merged write requires its external call fence")
            fence_guard = """
                  AND EXISTS(
                    SELECT 1 FROM external_call_fences f
                    WHERE f.id=:call AND f.operation_id=CAST(:id AS text)
                      AND f.fencing_token=:token AND f.invalidated_at IS NULL
                  )
            """
        async with self.db.session() as session:
            changed = await session.execute(text("""
                UPDATE merge_operations
                SET status=:target,error_text=:error,merge_commit=:commit,
                  completed_at=CASE WHEN :target='reconciling' THEN completed_at ELSE now() END
                WHERE id=:id AND status='pending'
            """ + fence_guard + " RETURNING id"), {
                "id": operation_id,
                "target": target,
                "error": error_text,
                "commit": merge_commit,
                "call": call_id,
                "token": fencing_token,
            })
            if changed.scalar_one_or_none() is None:
                if target == "merged":
                    raise InvalidatedExternalCall("external call fence is no longer current")
                raise ValueError("merge operation is no longer pending")
            action = "merge.completed" if target == "merged" else "merge." + target
            details = {"status": target}
            if merge_commit:
                details["merge_commit"] = merge_commit
            if error_text:
                details["error"] = error_text
            await self.audit.append(
                session,
                actor="auto-merge",
                action=action,
                resource_type="merge_operation",
                resource_id=str(operation_id),
                request_id=str(operation_id),
                result=target,
                after=details,
                payload=details,
            )
            await self.audit.emit(
                session,
                topic=action,
                aggregate_id=str(operation_id),
                payload=details,
            )

    async def _record_merged(self, operation_id, merge_commit, call_id, fencing_token):
        if not isinstance(merge_commit, str) or _SHA.fullmatch(merge_commit) is None:
            raise ValueError("a verified merge commit is required")
        await self._finish_operation(
            operation_id, "merged", merge_commit=merge_commit,
            call_id=call_id, fencing_token=fencing_token,
        )
