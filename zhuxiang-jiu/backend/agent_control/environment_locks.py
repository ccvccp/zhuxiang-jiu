"""Database-backed environment leases with globally monotonic fencing."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text


_STALE_MESSAGE = "environment lease is not current"


class StaleEnvironmentLease(RuntimeError):
    """A lease no longer authorizes any deployment action."""


@dataclass(frozen=True)
class EnvironmentLease:
    environment: str
    run_id: str
    attempt_id: object
    owner_id: str
    fencing_token: int


class EnvironmentLockService:
    def __init__(self, db, *, lease_seconds=60):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("environment lease lifetime must be between 1 and 3600 seconds")
        self.db = db
        self.lease_seconds = lease_seconds

    @staticmethod
    def _params(lease) -> dict:
        environment = lease.environment
        run_id = lease.run_id
        owner_id = lease.owner_id
        if not all(isinstance(value, str) for value in (environment, run_id, owner_id)):
            raise ValueError("environment lease identity must contain strings")
        attempt_id = lease.attempt_id
        if not isinstance(attempt_id, UUID):
            attempt_id = UUID(str(attempt_id))
        fencing_token = lease.fencing_token
        if type(fencing_token) is not int or not 1 <= fencing_token <= 9223372036854775807:
            raise ValueError("environment lease fencing token is invalid")
        return {
            "environment": environment,
            "run": run_id,
            "attempt": attempt_id,
            "owner": owner_id,
            "fence": fencing_token,
        }

    @staticmethod
    def _lease(row) -> EnvironmentLease:
        return EnvironmentLease(
            environment=row["environment"],
            run_id=row["run_id"],
            attempt_id=row["deployment_attempt_id"],
            owner_id=row["owner_id"],
            fencing_token=row["fencing_token"],
        )

    async def acquire(self, run_id, environment, owner_id, attempt_id):
        """Acquire inactive locks; exact reentry is read-only and never renews."""
        params = {
            "environment": environment,
            "run": run_id,
            "attempt": attempt_id,
            "owner": owner_id,
            "ttl": self.lease_seconds,
        }
        async with self.db.session() as session:
            row = (await session.execute(text("""
                WITH next_fence AS (
                  SELECT nextval('agent_fencing_seq') AS value
                )
                INSERT INTO environment_locks(
                  environment,run_id,deployment_attempt_id,fencing_token,
                  owner_id,expires_at,state
                )
                SELECT :environment,:run,:attempt,value,:owner,
                       now()+(:ttl * interval '1 second'),'held'
                FROM next_fence
                ON CONFLICT(environment) DO UPDATE SET
                  run_id=EXCLUDED.run_id,
                  deployment_attempt_id=EXCLUDED.deployment_attempt_id,
                  fencing_token=EXCLUDED.fencing_token,
                  owner_id=EXCLUDED.owner_id,
                  expires_at=EXCLUDED.expires_at,
                  state='held'
                WHERE environment_locks.state IN ('released','fenced')
                   OR environment_locks.expires_at<=now()
                RETURNING *
            """), params)).mappings().one_or_none()
            if row is None:
                # Reentry is limited to the complete original identity. The
                # persisted expiry is left untouched rather than silently renewed.
                row = (await session.execute(text("""
                    SELECT * FROM environment_locks
                    WHERE environment=:environment AND run_id=:run
                      AND deployment_attempt_id=:attempt AND owner_id=:owner
                      AND state='held' AND expires_at>now()
                """), params)).mappings().one_or_none()
            return self._lease(row) if row is not None else None

    async def renew(self, lease) -> bool:
        try:
            params = self._params(lease)
        except (AttributeError, TypeError, ValueError):
            return False
        params["ttl"] = self.lease_seconds
        async with self.db.session() as session:
            renewed = (await session.execute(text("""
                UPDATE environment_locks
                SET expires_at=now()+(:ttl * interval '1 second')
                WHERE environment=:environment AND run_id=:run
                  AND deployment_attempt_id=:attempt AND owner_id=:owner
                  AND fencing_token=:fence AND state='held'
                  AND expires_at>now()
                RETURNING 1
            """), params)).scalar_one_or_none()
            return renewed is not None

    async def release(self, lease) -> None:
        """Release only this exact live lease; repeated and stale calls are no-ops."""
        try:
            params = self._params(lease)
        except (AttributeError, TypeError, ValueError):
            return
        async with self.db.session() as session:
            await session.execute(text("""
                UPDATE environment_locks SET state='released'
                WHERE environment=:environment AND run_id=:run
                  AND deployment_attempt_id=:attempt AND owner_id=:owner
                  AND fencing_token=:fence AND state='held'
                  AND expires_at>now()
            """), params)

    async def assert_current(self, lease) -> None:
        try:
            params = self._params(lease)
        except (AttributeError, TypeError, ValueError):
            raise StaleEnvironmentLease(_STALE_MESSAGE) from None
        async with self.db.session() as session:
            current = (await session.execute(text("""
                SELECT 1 FROM environment_locks
                WHERE environment=:environment AND run_id=:run
                  AND deployment_attempt_id=:attempt AND owner_id=:owner
                  AND fencing_token=:fence AND state='held'
                  AND expires_at>now()
            """), params)).scalar_one_or_none()
        if current is None:
            raise StaleEnvironmentLease(_STALE_MESSAGE)

    async def expire_for_test(self, environment) -> None:
        """Expire a row in the disposable integration-test database."""
        async with self.db.session() as session:
            await session.execute(text("""
                UPDATE environment_locks
                SET expires_at=now()-interval '1 microsecond'
                WHERE environment=:environment
            """), {"environment": environment})
