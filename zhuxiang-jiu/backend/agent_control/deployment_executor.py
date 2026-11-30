"""Fail-closed execution of immutable, explicitly approved deployment plans."""

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, UTC
from types import MappingProxyType

from sqlalchemy import text

from .audit import AuditService
from .config import ControlSettings
from .db import Database
from .deployment_approval import ApprovalDenied, DeploymentApprovalService
from .deployment_contracts import DeploymentPlan, plan_hash, redact_value
from .drivers.base import ExecutionContext, StepEvidence
from .emergency_stop_extensions import EmergencyStopExtensions
from .environment_locks import EnvironmentLockService, StaleEnvironmentLease
from .lease_supervisor import LeaseSupervisor
import contextlib


_STEP_ID = re.compile(r"[a-z][a-z0-9_.-]{1,100}")
_DRIVER = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_ENVIRONMENT = re.compile(r"[a-z][a-z0-9-]{1,62}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_HASH = re.compile(r"[0-9a-f]{64}")
_COMMAND_NAMES = {
    "shell", "subprocess", "exec", "bash", "sh", "cmd", "powershell",
    "command", "script",
}
_EXECUTABLE_KEYS = {
    "command", "cmd", "script", "script_path", "shell", "executable",
    "executable_path", "binary", "binary_path", "program", "program_path",
    "entrypoint", "entrypoint_path",
}
_EXECUTABLE_SUFFIXES = (
    "_command", "_script", "_script_path", "_executable", "_executable_path",
    "_binary", "_binary_path", "_program", "_program_path",
)
_EXECUTABLE_FILE = re.compile(
    r"(?:^|[/\\])[^/\\]+\.(?:exe|bat|cmd|com|msi|sh|bash|ps1|py|jar)$",
    re.IGNORECASE,
)
_SUMMARY_LIMIT = 500


class ExecutionDenied(RuntimeError):
    """The requested plan is outside the static execution allowlist."""


class EvidenceConflict(RuntimeError):
    """An immutable evidence slot contains different history."""


class DriverRegistry(Mapping):
    """Startup snapshot of trusted drivers, step ids, and argument schemas."""

    def __init__(self, drivers, *, allowed_steps):
        if not isinstance(drivers, Mapping) or not isinstance(allowed_steps, Mapping):
            raise ExecutionDenied("driver registry must be explicitly constructed")
        snapshot = dict(drivers)
        for name, driver in snapshot.items():
            if not isinstance(name, str) or any(
                not callable(getattr(driver, method, None))
                for method in ("execute", "health", "rollback")
            ):
                raise ExecutionDenied("driver registry contains an invalid driver")
        policies = {}
        for step_id, specification in allowed_steps.items():
            if (
                not isinstance(step_id, str)
                or not _STEP_ID.fullmatch(step_id)
                or not isinstance(specification, Mapping)
                or specification.get("driver") not in snapshot
                or not isinstance(specification.get("argument_schema"), Mapping)
            ):
                raise ExecutionDenied("driver registry contains an invalid step policy")
            policies[step_id] = MappingProxyType({
                "driver": specification["driver"],
                "argument_schema": self._schema_snapshot(
                    specification["argument_schema"],
                ),
            })
        self._drivers = MappingProxyType(snapshot)
        self._allowed_steps = MappingProxyType(policies)

    @classmethod
    def _schema_snapshot(cls, schema):
        if isinstance(schema, Mapping):
            return MappingProxyType({
                key: cls._schema_snapshot(rule) for key, rule in schema.items()
            })
        if isinstance(schema, type) or (
            isinstance(schema, tuple)
            and schema
            and all(isinstance(item, type) for item in schema)
        ):
            return schema
        raise ExecutionDenied("driver registry contains an invalid argument schema")

    @property
    def allowed_steps(self):
        return self._allowed_steps

    def step_policy(self, step_id):
        return self._allowed_steps.get(step_id)

    def __getitem__(self, key):
        return self._drivers[key]

    def __iter__(self) -> Iterator:
        return iter(self._drivers)

    def __len__(self) -> int:
        return len(self._drivers)


@dataclass(frozen=True)
class DeploymentResult:
    status: str
    plan_hash: str


class _StopRequested(RuntimeError):
    pass


class _AuditUnavailable(RuntimeError):
    pass


class _EvidenceUnavailable(RuntimeError):
    pass


class _ActionFailed(RuntimeError):
    pass


class DeploymentExecutor:
    @staticmethod
    def _normalized_key(key) -> str:
        key = str(key).strip()
        key = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
        key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
        return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")

    @classmethod
    def _validate_argument_value(cls, value, parent_key="") -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                normalized = cls._normalized_key(key)
                if (
                    normalized in _EXECUTABLE_KEYS
                    or normalized in {"command_line", "commandline"}
                    or normalized.endswith(_EXECUTABLE_SUFFIXES)
                ):
                    raise ExecutionDenied("arbitrary commands and executable paths are not allowed")
                cls._validate_argument_value(item, normalized)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                cls._validate_argument_value(item, parent_key)
            return
        if (
            isinstance(value, str)
            and parent_key in {"path", "file", "filename"}
            and _EXECUTABLE_FILE.search(value)
        ):
            raise ExecutionDenied("arbitrary executable paths are not allowed")

    @classmethod
    def _validate_argument_schema(cls, arguments, schema) -> None:
        for key, value in arguments.items():
            if not isinstance(key, str) or key not in schema:
                raise ExecutionDenied("deployment argument is outside the startup schema")
            rule = schema[key]
            if isinstance(rule, Mapping):
                if not isinstance(value, dict):
                    raise ExecutionDenied("deployment argument does not match its schema")
                cls._validate_argument_schema(value, rule)
            elif not isinstance(value, rule):
                raise ExecutionDenied("deployment argument does not match its schema")

    @staticmethod
    def validate_step(step, registry) -> None:
        if not isinstance(registry, DriverRegistry):
            raise ExecutionDenied("a trusted startup driver registry is required")
        try:
            step_id = step.step_id
            driver = step.driver
            arguments = step.arguments
            reversible = step.reversible
            safe_point = step.safe_point
        except (AttributeError, TypeError):
            raise ExecutionDenied("invalid deployment step") from None
        if (
            not isinstance(step_id, str)
            or not _STEP_ID.fullmatch(step_id)
            or step_id in _COMMAND_NAMES
            or not isinstance(driver, str)
            or not _DRIVER.fullmatch(driver)
            or driver in _COMMAND_NAMES
            or driver not in registry
            or not isinstance(arguments, dict)
            or type(reversible) is not bool
            or type(safe_point) is not bool
        ):
            raise ExecutionDenied("step or driver is not registered")
        policy = registry.step_policy(step_id)
        if policy is None or policy["driver"] != driver:
            raise ExecutionDenied("step is outside the startup allowlist")
        try:
            json.dumps(arguments, allow_nan=False)
        except (TypeError, ValueError, OverflowError, RecursionError):
            raise ExecutionDenied("deployment arguments must be finite JSON data") from None
        DeploymentExecutor._validate_argument_value(arguments)
        DeploymentExecutor._validate_argument_schema(
            arguments, policy["argument_schema"],
        )

    @classmethod
    def _validate_plan(cls, plan, registry) -> None:
        if not isinstance(plan, DeploymentPlan):
            raise ExecutionDenied("a deployment plan is required")
        if (
            not isinstance(plan.run_id, str)
            or not plan.run_id
            or len(plan.run_id) > 128
            or not isinstance(plan.environment, str)
            or not _ENVIRONMENT.fullmatch(plan.environment)
            or not isinstance(plan.merge_commit, str)
            or not _COMMIT.fullmatch(plan.merge_commit)
            or type(plan.expected_revision) is not int
            or plan.expected_revision < 1
        ):
            raise ExecutionDenied("deployment plan identity is invalid")
        for field in ("steps", "health_checks", "rollback_steps", "irreversible_steps"):
            steps = getattr(plan, field)
            if not isinstance(steps, tuple):
                raise ExecutionDenied("deployment plan sections are invalid")
            for step in steps:
                cls.validate_step(step, registry)
        if not plan.steps or not plan.health_checks or any(
            step.reversible for step in plan.irreversible_steps
        ):
            raise ExecutionDenied("deployment plan sections are invalid")
        try:
            plan_hash(plan)
        except (TypeError, ValueError, OverflowError, RecursionError):
            raise ExecutionDenied("deployment plan cannot be canonicalized") from None

    @classmethod
    async def execute(cls, approval_id, plan, driver_registry) -> DeploymentResult:
        if not isinstance(driver_registry, DriverRegistry):
            raise ExecutionDenied("a trusted startup driver registry is required")
        registry = driver_registry
        # Detach the approved value before the first await. Frozen dataclasses alone
        # do not freeze nested argument dictionaries owned by the caller.
        try:
            plan = deepcopy(plan)
        except Exception:
            raise ExecutionDenied("deployment plan cannot be snapshotted") from None
        cls._validate_plan(plan, registry)
        production_enabled = os.environ.get(
            "AGENT_PRODUCTION_EXECUTION_ENABLED", "false",
        ).strip().lower() == "true"
        expected_driver = "production" if production_enabled else "dry-run"
        if set(registry) != {expected_driver}:
            raise ExecutionDenied("configured execution mode does not allow this registry")
        from .drivers.dry_run import DryRunDriver

        if production_enabled and isinstance(registry["production"], DryRunDriver):
            raise ExecutionDenied("dry-run driver cannot be used as production")
        if not production_enabled and not isinstance(registry["dry-run"], DryRunDriver):
            raise ExecutionDenied("dry-run registry requires a trusted DryRunDriver")
        digest = plan_hash(plan)
        db = Database(ControlSettings.from_env())
        try:
            return await cls._execute_approved(
                approval_id, plan, registry, db, digest, not production_enabled,
            )
        finally:
            await db.dispose()

    @staticmethod
    async def _audit(
        db, attempt, approval_id, plan, action, result, reason="", details=None,
    ) -> None:
        payload = redact_value({
            "attempt_id": str(attempt),
            "plan_hash": plan_hash(plan),
            **(details or {}),
        })
        async with db.session() as session:
            await AuditService().append(
                session,
                actor="deployment-executor",
                action=action,
                resource_type="deployment_attempt",
                resource_id=str(attempt),
                run_id=plan.run_id,
                request_id=str(approval_id),
                result=result,
                reason=reason,
                after=payload,
                payload=payload,
            )

    @staticmethod
    async def _new_attempt(db, approval_id, plan, digest):
        async with db.session() as session:
            consumed = await DeploymentApprovalService(db).consume(
                approval_id, plan, session=session,
            )
            fence = (await session.execute(text(
                "SELECT nextval('agent_fencing_seq')"
            ))).scalar_one()
            attempt = (await session.execute(text("""
                INSERT INTO deployment_attempts(
                  approval_id,run_id,environment,merge_commit,plan_hash,fencing_token,status
                ) VALUES(
                  :approval,:run,:environment,:commit,:hash,:fence,'authorized'
                ) RETURNING id
            """), {
                "approval": consumed.approval_id,
                "run": plan.run_id,
                "environment": plan.environment,
                "commit": plan.merge_commit,
                "hash": digest,
                "fence": fence,
            })).scalar_one()
            await session.execute(text("""
                UPDATE deployment_approvals SET consumed_by_attempt=:attempt
                WHERE id=:approval AND consumed_at IS NOT NULL
                  AND consumed_by_attempt IS NULL
            """), {"attempt": attempt, "approval": consumed.approval_id})
            payload = redact_value({
                "attempt_id": str(attempt), "approval_id": str(consumed.approval_id),
                "plan_hash": digest, "run_id": plan.run_id,
                "environment": plan.environment, "merge_commit": plan.merge_commit,
            })
            audit = AuditService()
            try:
                await audit.append(
                    session, actor="deployment-executor", action="deployment.authorized",
                    resource_type="deployment_attempt", resource_id=str(attempt),
                    run_id=plan.run_id, request_id=str(consumed.approval_id),
                    result="authorized", after=payload, payload=payload,
                )
                await audit.emit(
                    session, topic="deployment.authorized", aggregate_id=str(attempt),
                    payload=payload,
                )
            except Exception:
                # Preserve a readable fail-closed attempt without pretending that
                # authorization was audited or that an external step may start.
                await session.execute(text("""
                    UPDATE deployment_attempts
                    SET status='blocked',finished_at=now(),
                        evidence_json=CAST(:details AS jsonb)
                    WHERE id=:attempt AND status='authorized'
                """), {
                    "attempt": attempt,
                    "details": json.dumps({
                        "outcome": "blocked", "reason": "audit_unavailable",
                    }, separators=(",", ":")),
                })
            return attempt

    @staticmethod
    async def _progress(db, attempt, index, phase, step_id=None) -> None:
        details = {"phase": phase}
        if step_id is not None:
            details["step_id"] = step_id
        async with db.session() as session:
            updated = (await session.execute(text("""
                UPDATE deployment_attempts
                SET current_step_index=:index,
                    evidence_json=evidence_json||CAST(:details AS jsonb)
                WHERE id=:attempt AND status IN ('running','awaiting_safe_stop')
                RETURNING 1
            """), {
                "attempt": attempt,
                "index": index,
                "details": json.dumps(details, separators=(",", ":")),
            })).scalar_one_or_none()
            if updated is None:
                raise RuntimeError("deployment attempt is no longer executable")

    @staticmethod
    async def _mark_running(db, attempt, dry_run) -> None:
        mode = "dry-run" if dry_run else "production"
        async with db.session() as session:
            updated = (await session.execute(text("""
                UPDATE deployment_attempts
                SET status='running',
                    evidence_json=evidence_json||CAST(:details AS jsonb)
                WHERE id=:attempt AND status='authorized'
                RETURNING 1
            """), {
                "attempt": attempt,
                "details": json.dumps({"mode": mode, "production": not dry_run}),
            })).scalar_one_or_none()
            if updated is None:
                raise RuntimeError("deployment attempt cannot start")

    @staticmethod
    async def _mark_awaiting_stop(db, attempt) -> None:
        async with db.session() as session:
            await session.execute(text("""
                UPDATE deployment_attempts SET status='awaiting_safe_stop'
                WHERE id=:attempt AND status='running'
            """), {"attempt": attempt})

    @staticmethod
    async def _persist_terminal(
        session, attempt, persisted_status, outcome, dry_run, reason,
    ) -> None:
        details = {
            "mode": "dry-run" if dry_run else "production",
            "production": not dry_run,
            "outcome": outcome,
        }
        if reason:
            details["reason"] = reason
        rows = (await session.execute(text("""
            UPDATE deployment_attempts
            SET status=:status,finished_at=now(),
                evidence_json=evidence_json||CAST(:details AS jsonb)
            WHERE id=:attempt
              AND status IN ('authorized','running','awaiting_safe_stop')
            RETURNING id
        """), {
            "attempt": attempt,
            "status": persisted_status,
            "details": json.dumps(details, separators=(",", ":")),
        })).scalars().all()
        if len(rows) != 1:
            raise RuntimeError("deployment terminal state was not confirmed")

    @staticmethod
    async def _completion_audit(
        session, attempt, approval_id, plan, status, dry_run, reason,
    ) -> None:
        payload = redact_value({
            "attempt_id": str(attempt),
            "plan_hash": plan_hash(plan),
            "mode": "dry-run" if dry_run else "production",
        })
        await AuditService().append(
            session,
            actor="deployment-executor",
            action="deployment.completed",
            resource_type="deployment_attempt",
            resource_id=str(attempt),
            run_id=plan.run_id,
            request_id=str(approval_id),
            result=status,
            reason=reason,
            after=payload,
            payload=payload,
        )

    @classmethod
    async def _finish(
        cls, db, attempt, approval_id, plan, status, dry_run, reason="",
    ) -> DeploymentResult:
        # The existing CHECK has no dry-run terminal. A validated dry-run is stored
        # as blocked with explicit non-production evidence, never as succeeded.
        persisted_status = "blocked" if status == "validated" else status
        success_like = status in {"validated", "succeeded", "rolled_back"}
        try:
            async with db.session() as session:
                await cls._persist_terminal(
                    session, attempt, persisted_status, status, dry_run, reason,
                )
                try:
                    await cls._completion_audit(
                        session, attempt, approval_id, plan, status, dry_run, reason,
                    )
                except Exception:
                    raise _AuditUnavailable() from None
        except _AuditUnavailable:
            degraded_reason = reason if not success_like else "completion_audit_unavailable"
        except Exception:
            degraded_reason = reason if not success_like else "terminal_unavailable"
        else:
            return DeploymentResult(status, plan_hash(plan))

        degraded_status = "blocked" if success_like else status
        # The transaction above rolled back both the requested terminal and audit.
        # Save only a confirmed degraded outcome; never retain unverified success.
        try:
            async with db.session() as session:
                await cls._persist_terminal(
                    session, attempt, degraded_status, degraded_status,
                    dry_run, degraded_reason,
                )
        except Exception:
            pass
        return DeploymentResult(degraded_status, plan_hash(plan))

    @staticmethod
    def _failed_evidence(step, context) -> StepEvidence:
        result = "failed"
        return StepEvidence(
            step.step_id,
            result,
            "driver exception or invalid evidence; details suppressed",
            hashlib.sha256(
                f"{context.plan_hash}:{step.step_id}:{result}".encode(),
            ).hexdigest(),
        )

    @staticmethod
    def _checked_evidence(item, step) -> StepEvidence:
        if not isinstance(item, StepEvidence):
            raise ValueError("driver returned invalid evidence")
        if (
            item.step_id != step.step_id
            or item.result not in {"passed", "failed", "skipped"}
            or not isinstance(item.output_summary, str)
            or not isinstance(item.evidence_hash, str)
            or not _HASH.fullmatch(item.evidence_hash)
        ):
            raise ValueError("driver returned invalid evidence")
        summary = redact_value(item.output_summary)[:_SUMMARY_LIMIT]
        return StepEvidence(item.step_id, item.result, summary, item.evidence_hash)

    @staticmethod
    async def _record_evidence(
        db, attempt, step, kind, index, item: StepEvidence, started_at, lease,
    ) -> None:
        params = {
            "attempt": attempt,
            "index": index,
            "step": step.step_id,
            "kind": kind,
            "result": item.result,
            "started": started_at,
            "summary": item.output_summary,
            "hash": item.evidence_hash,
            "environment": lease.environment,
            "run": lease.run_id,
            "owner": lease.owner_id,
            "fence": lease.fencing_token,
        }
        async with db.session() as session:
            inserted = (await session.execute(text("""
                INSERT INTO deployment_step_evidence(
                  attempt_id,step_index,step_id,kind,result,started_at,finished_at,
                  output_summary,evidence_hash
                )
                SELECT :attempt,:index,:step,:kind,:result,:started,now(),:summary,:hash
                WHERE EXISTS(
                  SELECT 1 FROM environment_locks
                  WHERE environment=:environment AND run_id=:run
                    AND deployment_attempt_id=:attempt AND owner_id=:owner
                    AND fencing_token=:fence AND state='held' AND expires_at>now()
                )
                ON CONFLICT(attempt_id,step_index,kind) DO NOTHING
                RETURNING step_id,result,output_summary,evidence_hash
            """), params)).mappings().one_or_none()
            if inserted is None:
                current = (await session.execute(text("""
                    SELECT 1 FROM environment_locks
                    WHERE environment=:environment AND run_id=:run
                      AND deployment_attempt_id=:attempt AND owner_id=:owner
                      AND fencing_token=:fence AND state='held' AND expires_at>now()
                """), params)).scalar_one_or_none()
                if current is None:
                    raise StaleEnvironmentLease("environment lease is not current")
                inserted = (await session.execute(text("""
                    SELECT step_id,result,output_summary,evidence_hash
                    FROM deployment_step_evidence
                    WHERE attempt_id=:attempt AND step_index=:index AND kind=:kind
                """), params)).mappings().one_or_none()
                if inserted is None:
                    raise _EvidenceUnavailable("deployment evidence was not persisted")
        expected = {
            "step_id": step.step_id,
            "result": item.result,
            "output_summary": item.output_summary,
            "evidence_hash": item.evidence_hash,
        }
        if dict(inserted) != expected:
            raise EvidenceConflict("deployment evidence conflicts with immutable history")

    @classmethod
    async def _execute_approved(
        cls, approval_id, plan, registry, db, digest, dry_run,
    ) -> DeploymentResult:
        try:
            attempt = await cls._new_attempt(db, approval_id, plan, digest)
        except ApprovalDenied:
            return DeploymentResult("blocked", digest)
        except Exception:
            return DeploymentResult("blocked", digest)
        try:
            async with db.session() as session:
                initial_status = (await session.execute(text(
                    "SELECT status FROM deployment_attempts WHERE id=:attempt"
                ), {"attempt": attempt})).scalar_one()
        except Exception:
            return DeploymentResult("blocked", digest)
        if initial_status != "authorized":
            return DeploymentResult("blocked", digest)

        locks = EnvironmentLockService(db)
        stops = EmergencyStopExtensions(db)
        try:
            lease = await locks.acquire(
                plan.run_id, plan.environment, "deployment-executor", attempt,
            )
        except Exception:
            lease = None
        if lease is None:
            return await cls._finish(
                db, attempt, approval_id, plan, "blocked", dry_run, "environment_conflict",
            )

        context = ExecutionContext(
            plan.run_id,
            plan.environment,
            plan.merge_commit,
            digest,
            lease.fencing_token,
        )
        any_started = False
        pending_stop = False

        async def mark_stop():
            nonlocal pending_stop
            pending_stop = True
            await cls._mark_awaiting_stop(db, attempt)

        async def perform(step, kind, index):
            nonlocal any_started
            await locks.assert_current(lease)
            if await stops.should_stop_at_safe_point(lease):
                await mark_stop()
                if not any_started or step.safe_point:
                    raise _StopRequested()
            await cls._progress(db, attempt, index, kind + ".before", step.step_id)
            try:
                await cls._audit(
                    db, attempt, approval_id, plan, "deployment.step.before", "authorized",
                    details={"step_id": step.step_id, "kind": kind, "step_index": index},
                )
            except Exception:
                raise _AuditUnavailable() from None
            started_at = datetime.now(UTC)
            any_started = True
            driver = registry[step.driver]
            driver_failed = False
            supervisor = LeaseSupervisor()
            supervisor.on_lease_lost = context.lease_lost.set
            supervisor.add(locks, lease)
            await supervisor.start()
            try:
                try:
                    raw_item = await asyncio.to_thread(
                        getattr(driver, kind), deepcopy(step), context,
                    )
                    item = cls._checked_evidence(raw_item, step)
                except Exception:
                    item = cls._failed_evidence(step, context)
                    driver_failed = True
            finally:
                await supervisor.stop()
            if supervisor.last_error:
                raise StaleEnvironmentLease(supervisor.last_error)
            # A non-cancellable worker thread may have returned after ownership
            # changed. Its result must not become durable evidence for the old owner.
            await locks.assert_current(lease)
            context.raise_if_lease_lost()
            try:
                await cls._record_evidence(
                    db, attempt, step, kind, index, item, started_at, lease,
                )
            except (EvidenceConflict, StaleEnvironmentLease):
                raise
            except Exception:
                raise _EvidenceUnavailable() from None
            await cls._progress(db, attempt, index + 1, kind + ".after", step.step_id)
            try:
                await cls._audit(
                    db, attempt, approval_id, plan, "deployment.step.after", item.result,
                    details={
                        "step_id": step.step_id,
                        "kind": kind,
                        "step_index": index,
                        "evidence_hash": item.evidence_hash,
                    },
                )
            except Exception:
                raise _AuditUnavailable() from None
            # The atomic action is over and its evidence is durable before any stop.
            await locks.assert_current(lease)
            if await stops.should_stop_at_safe_point(lease):
                await mark_stop()
                if step.safe_point:
                    raise _StopRequested()
            if driver_failed and kind != "health":
                raise _ActionFailed()
            return item

        try:
            async with db.session() as session:
                await session.execute(text("""
                    UPDATE deployment_attempts SET fencing_token=:fence
                    WHERE id=:attempt AND status='authorized'
                """), {"attempt": attempt, "fence": lease.fencing_token})
            await cls._audit(
                db, attempt, approval_id, plan, "deployment.lock.acquired", "authorized",
                details={"fencing_token": lease.fencing_token},
            )
            await locks.assert_current(lease)
            if await stops.should_stop_at_safe_point(lease):
                raise _StopRequested()
            await cls._mark_running(db, attempt, dry_run)
            await cls._audit(
                db, attempt, approval_id, plan, "deployment.started", "running",
            )

            for index, step in enumerate(plan.steps + plan.irreversible_steps):
                item = await perform(step, "execute", index)
                if item.result != "passed":
                    raise _ActionFailed()

            unhealthy = False
            for index, step in enumerate(plan.health_checks):
                item = await perform(step, "health", index)
                if item.result != "passed":
                    unhealthy = True
                    break

            if unhealthy:
                if not plan.rollback_steps:
                    return await cls._finish(
                        db, attempt, approval_id, plan, "blocked", dry_run,
                        "rollback_not_authorized",
                    )
                for index, step in enumerate(reversed(plan.rollback_steps)):
                    if not step.reversible:
                        with contextlib.suppress(Exception):
                            await cls._audit(
                                db, attempt, approval_id, plan,
                                "deployment.rollback.blocked", "blocked",
                                "irreversible_rollback",
                                {"step_id": step.step_id, "step_index": index},
                            )
                        return await cls._finish(
                            db, attempt, approval_id, plan, "blocked", dry_run,
                            "irreversible_rollback",
                        )
                    item = await perform(step, "rollback", index)
                    if item.result != "passed":
                        raise _ActionFailed()
                await locks.assert_current(lease)
                if await stops.should_stop_at_safe_point(lease):
                    await mark_stop()
                    raise _StopRequested()
                return await cls._finish(
                    db, attempt, approval_id, plan, "rolled_back", dry_run,
                )

            await locks.assert_current(lease)
            if await stops.should_stop_at_safe_point(lease):
                await mark_stop()
                raise _StopRequested()
            return await cls._finish(
                db, attempt, approval_id, plan,
                "validated" if dry_run else "succeeded", dry_run,
            )
        except _StopRequested:
            return await cls._finish(
                db, attempt, approval_id, plan, "blocked", dry_run, "emergency_stop",
            )
        except StaleEnvironmentLease:
            return await cls._finish(
                db, attempt, approval_id, plan, "blocked", dry_run, "stale_fencing",
            )
        except EvidenceConflict:
            return await cls._finish(
                db, attempt, approval_id, plan, "blocked", dry_run, "evidence_conflict",
            )
        except _EvidenceUnavailable:
            return await cls._finish(
                db, attempt, approval_id, plan, "blocked", dry_run, "evidence_unavailable",
            )
        except _AuditUnavailable:
            return await cls._finish(
                db, attempt, approval_id, plan, "blocked", dry_run, "audit_unavailable",
            )
        except _ActionFailed:
            return await cls._finish(
                db, attempt, approval_id, plan, "failed", dry_run, "step_failed",
            )
        except Exception:
            return await cls._finish(
                db, attempt, approval_id, plan, "blocked", dry_run, "execution_unavailable",
            )
        finally:
            with contextlib.suppress(Exception):
                await locks.release(lease)
