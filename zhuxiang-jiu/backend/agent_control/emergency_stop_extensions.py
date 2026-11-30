"""Persistent emergency-stop requests and fail-closed safe-point decisions."""

import re
from uuid import uuid4

from sqlalchemy import text

from .audit import AuditService, lock_audit_chain
from .environment_locks import StaleEnvironmentLease, _STALE_MESSAGE


_SCOPES = {"global", "repository", "environment"}
_EXECUTABLE_STATUSES = {"authorized", "running"}


class EmergencyStopExtensions:
    def __init__(self, db, *, audit=None):
        self.db = db
        self.audit = audit or AuditService()

    @staticmethod
    def _validate(scope, key, actor, reason):
        if not isinstance(scope, str) or scope not in _SCOPES:
            raise ValueError("invalid emergency stop scope")
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
            raise ValueError("invalid emergency stop actor")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
            raise ValueError("invalid emergency stop reason")
        if scope == "global":
            if key not in (None, ""):
                raise ValueError("global emergency stop key must be empty")
            return "", {}
        if not isinstance(key, (str, int)) or isinstance(key, bool):
            raise ValueError("invalid emergency stop key")
        normalized = str(key).strip()
        if scope == "repository":
            if not normalized.isdecimal() or int(normalized) <= 0:
                raise ValueError("invalid repository emergency stop key")
            return str(int(normalized)), {"repository_id": int(normalized)}
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", normalized):
            raise ValueError("invalid environment emergency stop key")
        return normalized, {"environment_key": normalized}

    async def request_stop(self, scope, key, actor, reason) -> None:
        """Persist a cooperative stop; never execute, terminate, or claim success."""
        normalized_key, scope_params = self._validate(scope, key, actor, reason)
        if scope == "repository":
            scope_condition = "r.repository_id=:repository_id"
        elif scope == "environment":
            scope_condition = "a.environment=:environment_key"
        else:
            scope_condition = "TRUE"

        async with self.db.session() as session:
            await lock_audit_chain(session)
            await session.execute(text("""
                INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
                VALUES(:scope,:key,true,:reason,:actor)
                ON CONFLICT(scope_type,scope_key) DO UPDATE SET
                  enabled=true,reason=EXCLUDED.reason,actor=EXCLUDED.actor,
                  created_at=now()
            """), {
                "scope": scope, "key": normalized_key,
                "reason": reason, "actor": actor,
            })
            # Lock candidate attempt rows, then transition precisely those IDs.
            # Terminal attempts and every out-of-scope attempt remain untouched.
            attempts = (await session.execute(text(f"""
                WITH selected AS (
                  SELECT a.id
                  FROM deployment_attempts AS a
                  JOIN runs AS r ON r.run_id=a.run_id
                  WHERE a.status IN ('authorized','running')
                    AND {scope_condition}
                  FOR UPDATE OF a
                ), updated AS (
                  UPDATE deployment_attempts AS a
                  SET status='awaiting_safe_stop'
                  FROM selected
                  WHERE a.id=selected.id
                    AND a.status IN ('authorized','running')
                  RETURNING a.id
                )
                SELECT id FROM updated ORDER BY id
            """), scope_params)).scalars().all()
            request_id = str(uuid4())
            details = {
                "request_id": request_id,
                "scope_type": scope,
                "scope_key": normalized_key,
                "deployment_attempt_ids": [str(attempt_id) for attempt_id in attempts],
                "requested_status": "awaiting_safe_stop",
            }
            # The free-form reason stays only in the dedicated stop record. Audit
            # and outbox contain structured identifiers, never copied prose/secrets.
            await self.audit.append(
                session,
                actor=actor,
                action="deployment.emergency_stop",
                resource_type="emergency_stop",
                resource_id=f"{scope}:{normalized_key}",
                request_id=request_id,
                result="allowed",
                after=details,
                payload=details,
            )
            await self.audit.emit(
                session,
                topic="deployment.emergency_stop",
                aggregate_id=f"{scope}:{normalized_key}",
                payload=details,
            )

    async def should_stop_at_safe_point(self, lease) -> bool:
        """Validate fencing and read all stop facts atomically; errors mean stop."""
        try:
            params = {
                "environment": lease.environment,
                "run": lease.run_id,
                "attempt": lease.attempt_id,
                "owner": lease.owner_id,
                "fence": lease.fencing_token,
            }
            async with self.db.session() as session:
                row = (await session.execute(text("""
                    SELECT a.status,
                      EXISTS(
                        SELECT 1 FROM emergency_stops AS s
                        WHERE s.enabled=true AND (
                          s.scope_type='global'
                          OR (s.scope_type='repository'
                              AND s.scope_key=CAST(r.repository_id AS text))
                          OR (s.scope_type='environment'
                              AND s.scope_key=l.environment)
                        )
                      ) AS stopped
                    FROM environment_locks AS l
                    JOIN runs AS r ON r.run_id=l.run_id
                    JOIN deployment_attempts AS a
                      ON a.id=l.deployment_attempt_id
                     AND a.run_id=l.run_id
                     AND a.environment=l.environment
                    WHERE l.environment=:environment AND l.run_id=:run
                      AND l.deployment_attempt_id=:attempt AND l.owner_id=:owner
                      AND l.fencing_token=:fence
                      AND l.state='held'
                      AND l.expires_at>now()
                """), params)).mappings().one_or_none()
            if row is None:
                raise StaleEnvironmentLease(_STALE_MESSAGE)
            return bool(row["stopped"]) or row["status"] not in _EXECUTABLE_STATUSES
        except StaleEnvironmentLease:
            raise
        except Exception:
            # An executor must never interpret an unreadable fence or stop fact as
            # permission to continue. The next safe point is therefore always stop.
            return True
