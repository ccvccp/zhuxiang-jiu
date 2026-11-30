"""Transactional, per-deployment approval and one-time consumption."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from .audit import AuditService, lock_audit_chain
from .deployment_contracts import DeploymentPlan, canonical_plan_json, plan_hash, redact_value
from .rbac import AuthorizationDenied, Principal, RBACService


class ApprovalDenied(PermissionError):
    """A sanitized fail-closed authorization or plan-binding failure."""


@dataclass(frozen=True)
class ApprovalSummary:
    scope: str
    plan_hash: str
    confirmation: str
    human_readable: str
    redacted_json: str

    @property
    def summary(self) -> str:
        return self.human_readable

    @property
    def text(self) -> str:
        return self.human_readable

    @property
    def plan_json(self) -> str:
        return self.redacted_json


@dataclass(frozen=True)
class ApprovalView:
    id: UUID
    plan_id: UUID
    run_id: str
    environment: str
    merge_commit: str
    plan_hash: str
    scope: str
    approved_by: int
    request_id: str
    approved_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class ConsumedApproval:
    approval_id: UUID
    plan_id: UUID
    run_id: str
    environment: str
    merge_commit: str
    plan_hash: str
    scope: str
    consumed_at: datetime

    @property
    def id(self) -> UUID:
        return self.approval_id


def _step_lines(kind: str, steps) -> list[str]:
    lines = [kind + ":"]
    if not steps:
        lines.append("  (none)")
        return lines
    for index, step in enumerate(steps, 1):
        arguments = json.dumps(
            step["arguments"],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        lines.append(
            f"  {index}. {step['step_id']} (driver={step['driver']}, "
            f"reversible={str(step['reversible']).lower()}, "
            f"safe_point={str(step['safe_point']).lower()}, arguments={arguments})"
        )
    return lines


async def _default_production_readiness(plan):
    from scripts.agent_control_readiness import readiness

    report = await readiness()
    return report.ready is True


class DeploymentApprovalService:
    def __init__(self, db, *, audit=None, approval_ttl_seconds=300, readiness_probe=None):
        if type(approval_ttl_seconds) is not int or not 1 <= approval_ttl_seconds <= 3600:
            raise ValueError("approval lifetime must be between 1 and 3600 seconds")
        self.db = db
        self.audit = audit or AuditService()
        self.rbac = RBACService(db)
        self.approval_ttl_seconds = approval_ttl_seconds
        self.readiness_probe = readiness_probe or _default_production_readiness

    @staticmethod
    def present(plan: DeploymentPlan) -> ApprovalSummary:
        # Bind and render one immutable canonical snapshot. The digest always covers
        # the complete original plan; only the derived display/persistence copy is redacted.
        canonical = canonical_plan_json(plan)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        snapshot = json.loads(canonical)
        redacted = redact_value(snapshot)
        scope = f"deployment:{snapshot['environment']}@{snapshot['merge_commit']}"
        confirmation = (
            f"DEPLOY {snapshot['environment']} AT {snapshot['merge_commit']} WITH {digest}"
        )
        sections = [
            "Deployment approval",
            f"Run: {snapshot['run_id']}",
            f"Environment: {snapshot['environment']}",
            f"Merge commit: {snapshot['merge_commit']}",
            f"Expected revision: {snapshot['expected_revision']}",
            f"Impact scope: {scope}",
            f"Plan SHA-256: {digest}",
        ]
        for title, field in (
            ("Steps", "steps"),
            ("Health checks", "health_checks"),
            ("Rollback steps", "rollback_steps"),
            ("Irreversible steps", "irreversible_steps"),
        ):
            sections.extend(_step_lines(title, redacted[field]))
        sections.append(f"Confirmation: {confirmation}")
        redacted_json = json.dumps(
            redacted, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        return ApprovalSummary(
            scope, digest, confirmation, "\n".join(sections), redacted_json,
        )

    @staticmethod
    def _view(row) -> ApprovalView:
        return ApprovalView(
            id=row["id"], plan_id=row["plan_id"], run_id=row["run_id"],
            environment=row["environment"], merge_commit=row["merge_commit"],
            plan_hash=row["plan_hash"], scope=row["scope"],
            approved_by=row["approved_by"], request_id=row["request_id"],
            approved_at=row["approved_at"], expires_at=row["expires_at"],
        )

    @staticmethod
    def _current_merge_facts_valid(facts):
        from .merge_policy import MergePolicy, PullRequestSnapshot, evaluate

        try:
            policy = MergePolicy(**facts["policy"])
            snapshot = PullRequestSnapshot(**facts["snapshot"])
            decision = evaluate(policy, snapshot)
            required = set(policy.required_checks).union(
                snapshot.required_checks_from_github,
            )
            return (
                policy.mode == "enforced"
                and decision.eligible is True
                and bool(required)
                and all(snapshot.checks.get(name) == "success" for name in required)
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return False

    async def approve(
        self, principal, plan: DeploymentPlan, reauth_token, confirmation, request_id,
    ) -> ApprovalView:
        summary = self.present(plan)
        if not isinstance(principal, Principal) or principal.user_id <= 0:
            raise ApprovalDenied("deployment approval denied")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise ApprovalDenied("deployment approval denied")
        if not isinstance(confirmation, str) or confirmation != summary.confirmation:
            raise ApprovalDenied("deployment approval confirmation does not match")
        if plan.environment == "production":
            try:
                probe_result = self.readiness_probe(plan)
                if hasattr(probe_result, "__await__"):
                    probe_result = await probe_result
            except Exception:
                raise ApprovalDenied("production readiness is not verified") from None
            if probe_result is not True:
                raise ApprovalDenied("production readiness is not verified")

        # Production probing deliberately completes before any run row is locked.
        async with self.db.session() as session:
            # Serialize request-id insertion with audit-chain writes. This also makes
            # concurrent identical retries converge without overwriting history.
            await lock_audit_chain(session)
            existing = (await session.execute(text("""
                SELECT * FROM deployment_approvals WHERE request_id=:request_id
            """), {"request_id": request_id})).mappings().one_or_none()
            if existing is not None:
                expected = (
                    principal.user_id, plan.run_id, plan.environment, plan.merge_commit,
                    summary.plan_hash, summary.scope,
                )
                actual = (
                    existing["approved_by"], existing["run_id"], existing["environment"],
                    existing["merge_commit"], existing["plan_hash"], existing["scope"],
                )
                if actual != expected:
                    raise ApprovalDenied("request id is bound to different approval history")
                return self._view(existing)

            run = (await session.execute(text("""
                SELECT run_id,repository_id,document_revision FROM runs
                WHERE run_id=:run_id FOR UPDATE
            """), {"run_id": plan.run_id})).mappings().one_or_none()
            if run is None or run["document_revision"] != plan.expected_revision:
                raise ApprovalDenied("deployment run or expected revision does not match")
            stopped = (await session.execute(text("""
                SELECT 1 FROM emergency_stops
                WHERE enabled=true AND (
                  scope_type='global'
                  OR (scope_type='repository' AND scope_key=:repository)
                  OR (scope_type='environment' AND scope_key=:environment)
                ) LIMIT 1
            """), {
                "repository": str(run["repository_id"]), "environment": plan.environment,
            })).scalar_one_or_none()
            if stopped is not None:
                raise ApprovalDenied("deployment approval denied by emergency stop")
            if plan.environment == "production":
                merged_baseline = (await session.execute(text("""
                    SELECT d.facts_json FROM merge_operations o
                    JOIN merge_decisions d ON d.id=o.decision_id
                    JOIN pull_request_bindings b ON b.id=d.binding_id
                    WHERE b.run_id=:run AND o.status='merged'
                      AND o.merge_commit=:commit AND d.eligible=true
                    ORDER BY o.completed_at DESC,o.requested_at DESC
                    LIMIT 1
                """), {
                    "run": plan.run_id, "commit": plan.merge_commit,
                })).mappings().one_or_none()
                if merged_baseline is None or not self._current_merge_facts_valid(
                    merged_baseline["facts_json"],
                ):
                    raise ApprovalDenied("production merged baseline is not verified")

            try:
                # This consumes the valid ticket atomically in this same transaction.
                # Any later denial or storage failure rolls the consumption back.
                await self.rbac._require_in_session(
                    session,
                    principal,
                    "deployment.approve",
                    repository_id=run["repository_id"],
                    run_id=plan.run_id,
                    environment=plan.environment,
                    reauth_token=reauth_token,
                )
            except AuthorizationDenied:
                raise ApprovalDenied("deployment approval denied") from None

            # Reuse the entry summary snapshot; caller-owned argument dictionaries
            # may otherwise be mutated while this transaction awaits the database.
            stored_json = json.loads(summary.redacted_json)
            plan_id = (await session.execute(text("""
                INSERT INTO deployment_plans(
                  run_id,environment,merge_commit,plan_hash,plan_json,expected_revision
                ) VALUES(
                  :run_id,:environment,:merge_commit,:plan_hash,
                  CAST(:plan_json AS jsonb),:expected_revision
                )
                ON CONFLICT(plan_hash) DO NOTHING RETURNING id
            """), {
                "run_id": plan.run_id,
                "environment": plan.environment,
                "merge_commit": plan.merge_commit,
                "plan_hash": summary.plan_hash,
                "plan_json": summary.redacted_json,
                "expected_revision": plan.expected_revision,
            })).scalar_one_or_none()
            if plan_id is None:
                stored = (await session.execute(text("""
                    SELECT * FROM deployment_plans WHERE plan_hash=:plan_hash
                """), {"plan_hash": summary.plan_hash})).mappings().one()
                if (
                    stored["run_id"], stored["environment"], stored["merge_commit"],
                    stored["expected_revision"], stored["plan_json"],
                ) != (
                    plan.run_id, plan.environment, plan.merge_commit,
                    plan.expected_revision, stored_json,
                ):
                    raise ApprovalDenied("stored deployment plan binding does not match")
                plan_id = stored["id"]

            row = (await session.execute(text("""
                INSERT INTO deployment_approvals(
                  plan_id,run_id,environment,merge_commit,plan_hash,scope,
                  approved_by,request_id,expires_at
                ) VALUES(
                  :plan_id,:run_id,:environment,:merge_commit,:plan_hash,:scope,
                  :approved_by,:request_id,now()+(:ttl * interval '1 second')
                ) RETURNING *
            """), {
                "plan_id": plan_id,
                "run_id": plan.run_id,
                "environment": plan.environment,
                "merge_commit": plan.merge_commit,
                "plan_hash": summary.plan_hash,
                "scope": summary.scope,
                "approved_by": principal.user_id,
                "request_id": request_id,
                "ttl": self.approval_ttl_seconds,
            })).mappings().one()
            details = {
                "approval_id": str(row["id"]),
                "plan_id": str(plan_id),
                "request_id": request_id,
                "run_id": plan.run_id,
                "repository_id": run["repository_id"],
                "environment": plan.environment,
                "merge_commit": plan.merge_commit,
                "expected_revision": plan.expected_revision,
                "plan_hash": summary.plan_hash,
                "scope": summary.scope,
                "plan": stored_json,
                "approved_at": row["approved_at"].isoformat(),
                "expires_at": row["expires_at"].isoformat(),
            }
            await self.audit.append(
                session,
                actor=str(principal.user_id),
                action="deployment.approve",
                resource_type="deployment_approval",
                resource_id=str(row["id"]),
                request_id=request_id,
                result="allowed",
                run_id=plan.run_id,
                after=details,
                payload=details,
            )
            await self.audit.emit(
                session,
                topic="deployment.approve",
                aggregate_id=str(row["id"]),
                payload=details,
            )
            return self._view(row)

    async def consume(self, approval_id, plan: DeploymentPlan, *, session=None) -> ConsumedApproval:
        """Consume once, optionally inside the caller's atomic attempt transaction."""
        try:
            approval_uuid = UUID(str(approval_id))
        except (ValueError, TypeError, AttributeError):
            raise ApprovalDenied("deployment approval is not consumable") from None
        digest = plan_hash(plan)
        scope = f"deployment:{plan.environment}@{plan.merge_commit}"
        if session is None:
            async with self.db.session() as owned_session:
                return await self._consume_in_session(
                    owned_session, approval_uuid, plan, digest, scope,
                )
        return await self._consume_in_session(session, approval_uuid, plan, digest, scope)

    @staticmethod
    async def _consume_in_session(session, approval_uuid, plan, digest, scope) -> ConsumedApproval:
        row = (await session.execute(text("""
            UPDATE deployment_approvals AS a SET consumed_at=now()
            FROM deployment_plans AS p
            WHERE p.id=a.plan_id
              AND a.id=:approval_id
              AND a.run_id=:run_id AND p.run_id=:run_id
              AND a.environment=:environment AND p.environment=:environment
              AND a.merge_commit=:merge_commit AND p.merge_commit=:merge_commit
              AND a.plan_hash=:plan_hash AND p.plan_hash=:plan_hash
              AND p.expected_revision=:expected_revision
              AND a.scope=:scope
              AND a.consumed_at IS NULL
              AND a.revoked_at IS NULL
              AND a.expires_at>now()
            RETURNING a.id,a.plan_id,a.run_id,a.environment,a.merge_commit,
                      a.plan_hash,a.scope,a.consumed_at
        """), {
            "approval_id": approval_uuid,
            "run_id": plan.run_id,
            "environment": plan.environment,
            "merge_commit": plan.merge_commit,
            "plan_hash": digest,
            "expected_revision": plan.expected_revision,
            "scope": scope,
        })).mappings().one_or_none()
        if row is None:
            raise ApprovalDenied("deployment approval is expired, revoked, consumed, or mismatched")
        return ConsumedApproval(
            approval_id=row["id"], plan_id=row["plan_id"], run_id=row["run_id"],
            environment=row["environment"], merge_commit=row["merge_commit"],
            plan_hash=row["plan_hash"], scope=row["scope"],
            consumed_at=row["consumed_at"],
        )
