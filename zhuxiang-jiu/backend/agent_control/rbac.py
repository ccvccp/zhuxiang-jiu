import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text

from .audit import AuditService, lock_audit_chain


class AuthorizationDenied(PermissionError):
    pass


class RequestValidationError(ValueError):
    """The request is semantically invalid rather than in a resource conflict."""


@dataclass(frozen=True)
class Principal:
    user_id: int
    username: str
    session_token: str
    reauth_token: str = ""
    service_account: bool = False


ROLES = {
    "viewer", "operator", "maintainer", "production_approver",
    "system_admin", "system_owner", "service_account",
}

ACTION_ROLES = {
    "run.view": {"viewer", "operator", "maintainer", "system_admin", "system_owner"},
    "task.pause": {"operator", "maintainer", "system_admin", "system_owner"},
    "task.resume": {"operator", "maintainer", "system_admin", "system_owner"},
    "task.cancel": {"operator", "maintainer", "system_admin", "system_owner"},
    "task.retry": {"operator", "maintainer", "system_admin", "system_owner"},
    "role.grant": {"system_owner"},
    "role.revoke": {"system_owner"},
    "chapter.edit": {"maintainer", "system_owner"},
    "quota.adjust": {"system_admin", "system_owner"},
    "deployment.approve": {"production_approver", "system_owner"},
    "deployment.execute": {"production_approver", "system_owner"},
    "policy.edit": {"system_admin", "system_owner"},
    "emergency.stop": {"system_admin", "system_owner"},
    "notification.retry": {"operator", "maintainer", "system_admin", "system_owner"},
}

HIGH_RISK = {
    "role.grant", "role.revoke", "chapter.edit", "quota.adjust",
    "deployment.approve", "deployment.execute", "policy.edit",
    "emergency.stop", "notification.retry",
}


class RBACService:
    def __init__(self, db):
        self.db = db
        self.audit = AuditService()

    async def require(
        self, principal, action, *, repository_id, run_id="", environment="",
        reauth_token="",
    ) -> None:
        async with self.db.session() as session:
            await self._require_in_session(
                session, principal, action, repository_id=repository_id,
                run_id=run_id, environment=environment, reauth_token=reauth_token,
            )

    async def require_fresh_reauth(self, principal, reauth_token) -> None:
        """Verify a fresh ticket without consuming a later mutation's one-time grant."""
        if not isinstance(principal, Principal) or principal.user_id <= 0:
            raise AuthorizationDenied("a valid authenticated principal is required")
        if not reauth_token:
            raise AuthorizationDenied("fresh MFA reauthentication is required")
        token_hash = hashlib.sha256(reauth_token.encode("utf-8")).hexdigest()
        async with self.db.session() as session:
            ticket = (await session.execute(text("""
                SELECT 1 FROM reauth_tickets
                WHERE user_id=:user AND token_hash=:token_hash
                  AND consumed_at IS NULL AND expires_at>now() AND mfa_verified=true
            """), {
                "user": principal.user_id, "token_hash": token_hash,
            })).scalar_one_or_none()
        if ticket is None:
            raise AuthorizationDenied("fresh MFA reauthentication is required")

    async def _require_in_session(
        self, session, principal, action, *, repository_id, run_id="",
        environment="", reauth_token="",
    ) -> None:
        if not isinstance(principal, Principal) or principal.user_id <= 0:
            raise AuthorizationDenied("a valid authenticated principal is required")
        # Keep this denial before any ticket mutation, including for an owner row
        # accidentally granted to a service account.
        if principal.service_account and action in HIGH_RISK:
            raise AuthorizationDenied(
                "service accounts cannot perform high-risk interactive actions"
            )
        if action not in ACTION_ROLES:
            raise AuthorizationDenied("unknown action")
        if action in HIGH_RISK:
            if not reauth_token:
                raise AuthorizationDenied("fresh MFA reauthentication is required")
            token_hash = hashlib.sha256(reauth_token.encode("utf-8")).hexdigest()
            ticket = await session.execute(text("""
                UPDATE reauth_tickets SET consumed_at=now()
                WHERE user_id=:user AND token_hash=:token_hash
                  AND consumed_at IS NULL AND expires_at>now()
                  AND mfa_verified=true
                RETURNING id
            """), {"user": principal.user_id, "token_hash": token_hash})
            if ticket.scalar_one_or_none() is None:
                raise AuthorizationDenied("fresh MFA reauthentication is required")

        roles = (await session.execute(text("""
            SELECT role FROM role_grants
            WHERE subject_user_id=:user AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at>now())
              AND valid_from<=now()
              AND (repository_id=:repo
                   OR (role='system_owner' AND repository_id IS NULL))
              AND (run_id='' OR run_id=:run)
              AND (environment='' OR environment=:environment)
        """), {
            "user": principal.user_id,
            "repo": repository_id,
            "run": run_id,
            "environment": environment,
        })).scalars().all()
        if not ACTION_ROLES[action].intersection(roles):
            raise AuthorizationDenied("role or resource scope does not allow this action")

    @staticmethod
    def _scope(role: str, scope: Mapping) -> tuple[int | None, str, str]:
        if role not in ROLES:
            raise RequestValidationError("invalid role")
        if not isinstance(scope, Mapping):
            raise RequestValidationError("scope must be a mapping")
        if set(scope) - {"repository_id", "run_id", "environment"}:
            raise RequestValidationError("scope contains unknown fields")
        repository_id = scope.get("repository_id")
        if repository_id is not None and (
            type(repository_id) is not int or repository_id <= 0
        ):
            raise RequestValidationError("repository_id must be a positive integer")
        if repository_id is None and role != "system_owner":
            raise RequestValidationError("repository_id is required for non-owner roles")
        run_id = scope.get("run_id", "")
        environment = scope.get("environment", "")
        if not isinstance(run_id, str) or not isinstance(environment, str):
            raise RequestValidationError("run_id and environment must be strings")
        return repository_id, run_id, environment

    async def grant(
        self, owner, target_user_id, role, scope, reauth_token, request_id,
        reason="",
    ) -> UUID:
        async with self.db.session() as session:
            await lock_audit_chain(session)
            return await self.grant_in_session(
                session, owner, target_user_id, role, scope, reauth_token,
                request_id, reason=reason,
            )

    async def grant_in_session(
        self, session, owner, target_user_id, role, scope, reauth_token,
        request_id, *, reason="",
    ) -> UUID:
        if isinstance(owner, Principal) and owner.service_account:
            raise AuthorizationDenied(
                "service accounts cannot perform high-risk interactive actions"
            )
        repository_id, run_id, environment = self._scope(role, scope)
        if type(target_user_id) is not int or target_user_id <= 0:
            raise ValueError("target_user_id must be a positive integer")
        await self._require_in_session(
            session, owner, "role.grant", repository_id=repository_id,
            run_id=run_id, environment=environment, reauth_token=reauth_token,
        )
        grant_id = (await session.execute(text("""
            INSERT INTO role_grants(
              subject_user_id,role,repository_id,run_id,environment,
              granted_by,request_id
            )
            VALUES(
              :target,:role,:repository,:run,:environment,:granted_by,:request_id
            )
            RETURNING id
        """), {
            "target": target_user_id,
            "role": role,
            "repository": repository_id,
            "run": run_id,
            "environment": environment,
            "granted_by": owner.user_id,
            "request_id": request_id,
        })).scalar_one()
        details = {
            "grant_id": str(grant_id),
            "target_user_id": target_user_id,
            "role": role,
            "repository_id": repository_id,
            "run_id": run_id,
            "environment": environment,
            "request_id": request_id,
        }
        await self.audit.append(
            session,
            actor=str(owner.user_id),
            action="role.grant",
            resource_type="role_grant",
            resource_id=str(grant_id),
            request_id=request_id,
            result="allowed",
            run_id=run_id,
            reason=reason,
            after=details,
            payload=details,
        )
        await self.audit.emit(
            session,
            topic="role.grant",
            aggregate_id=str(grant_id),
            payload=details,
        )
        return grant_id

    async def revoke(
        self, owner, grant_id, reauth_token, request_id, *, expected_version=None,
        reason="",
    ) -> None:
        async with self.db.session() as session:
            await lock_audit_chain(session)
            await self.revoke_in_session(
                session, owner, grant_id, reauth_token, request_id,
                expected_version=expected_version, reason=reason,
            )

    async def revoke_in_session(
        self, session, owner, grant_id, reauth_token, request_id, *,
        expected_version=None, reason="",
    ) -> None:
        row = (await session.execute(text("""
            SELECT id,subject_user_id,role,repository_id,run_id,environment,version
            FROM role_grants
            WHERE id=:grant_id AND revoked_at IS NULL
            FOR UPDATE
        """), {"grant_id": grant_id})).mappings().one_or_none()
        if row is None:
            raise KeyError("active role grant not found")
        if expected_version is not None and row["version"] != expected_version:
            raise ValueError("role grant state version conflict")
        await self._require_in_session(
            session, owner, "role.revoke", repository_id=row["repository_id"],
            run_id=row["run_id"], environment=row["environment"],
            reauth_token=reauth_token,
        )
        await session.execute(text("""
            UPDATE role_grants SET revoked_at=now(),version=version+1
            WHERE id=:grant_id AND revoked_at IS NULL
        """), {"grant_id": grant_id})
        details = {
            "grant_id": str(row["id"]),
            "target_user_id": row["subject_user_id"],
            "role": row["role"],
            "repository_id": row["repository_id"],
            "run_id": row["run_id"],
            "environment": row["environment"],
            "request_id": request_id,
            "version": row["version"] + 1,
            "revoked": True,
        }
        await self.audit.append(
            session,
            actor=str(owner.user_id),
            action="role.revoke",
            resource_type="role_grant",
            resource_id=str(row["id"]),
            request_id=request_id,
            result="allowed",
            run_id=row["run_id"],
            reason=reason,
            after=details,
            payload=details,
        )
        await self.audit.emit(
            session,
            topic="role.revoke",
            aggregate_id=str(row["id"]),
            payload=details,
        )
