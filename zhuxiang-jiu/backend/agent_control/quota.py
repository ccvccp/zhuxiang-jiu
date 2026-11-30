import json
from dataclasses import dataclass

from sqlalchemy import text


class QuotaExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class Usage:
    model_calls: int
    input_tokens: int
    output_tokens: int
    github_calls: int
    runtime_seconds: int

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in self.__dict__.values()):
            raise ValueError("usage counters must be non-negative integers")


class QuotaService:
    def __init__(self, db, reserve_model_calls=10, reserve_tokens=100000,
                 reserve_runtime=900, reserve_github=100):
        self.db = db
        self.defaults = {
            "model_calls": reserve_model_calls,
            "tokens": reserve_tokens,
            "runtime_seconds": reserve_runtime,
            "github_calls": reserve_github,
        }
        if any(type(value) is not int or value < 0
               for value in self.defaults.values()):
            raise ValueError("reservation counters must be non-negative integers")

    @staticmethod
    async def _lock_accounts(session, task_row):
        return (await session.execute(text("""
            SELECT * FROM quota_accounts
            WHERE (scope_type='run' AND scope_key=:run)
               OR (scope_type='repository' AND scope_key=:repository)
            ORDER BY scope_type,scope_key,id FOR UPDATE
        """), {
            "run": str(task_row["run_id"]),
            "repository": str(task_row["repository_id"]),
        })).mappings().all()

    async def reserve(self, session, task_row, account=None):
        """Reserve one matching account; before_attempt handles every account."""
        if account is None:
            accounts = await self._lock_accounts(session, task_row)
            if len(accounts) != 1:
                raise ValueError("single-account reserve requires exactly one matching account")
            account = accounts[0]
        active = (await session.execute(text("""
            SELECT coalesce(sum(model_calls),0) model_calls,
              coalesce(sum(tokens),0) tokens,
              coalesce(sum(runtime_seconds),0) runtime_seconds,
              coalesce(sum(github_calls),0) github_calls,
              count(*) FILTER (WHERE status='reserved') concurrency
            FROM quota_reservations
            WHERE account_id=:account AND status IN ('reserved','settled')
        """), {"account": account["id"]})).mappings().one()
        limit = account["max_concurrency"]
        if limit is not None and active["concurrency"] >= limit:
            raise QuotaExceeded("concurrency quota exhausted")
        for field in ("model_calls", "tokens", "runtime_seconds", "github_calls"):
            limit = account[f"max_{field}"]
            if limit is not None and active[field] + self.defaults[field] > limit:
                raise QuotaExceeded(f"{field} quota exhausted")
        return (await session.execute(text("""
            INSERT INTO quota_reservations(
              account_id,task_id,model_calls,tokens,runtime_seconds,github_calls
            ) VALUES(
              :account,:task,:model_calls,:tokens,:runtime_seconds,:github_calls
            ) RETURNING id
        """), {
            "account": account["id"],
            "task": task_row["task_id"],
            **self.defaults,
        })).scalar_one()

    async def before_attempt(self, session, task_row):
        accounts = await self._lock_accounts(session, task_row)
        reservation_ids = []
        for account in accounts:
            reservation_ids.append(await self.reserve(session, task_row, account))
        return reservation_ids

    async def settle_in_session(self, session, lease, actual: Usage | None):
        task_row = (await session.execute(text("""
            SELECT id task_id,run_id,repository_id FROM tasks WHERE id=:task
        """), {"task": lease.task_id})).mappings().one()
        await self._lock_accounts(session, task_row)
        rows = (await session.execute(text("""
            SELECT id,status FROM quota_reservations
            WHERE task_id=:task AND attempt_id=:attempt FOR UPDATE
        """), {"task": lease.task_id, "attempt": lease.attempt_id})).mappings().all()
        reserved = [row for row in rows if row["status"] == "reserved"]
        if not reserved:
            return 0
        if len(reserved) != len(rows):
            raise ValueError("quota settlement is partial or contains released reservations")
        if actual is None:
            raise ValueError("usage is required while quota reservations are reserved")
        values = {
            "model_calls": actual.model_calls,
            "tokens": actual.input_tokens + actual.output_tokens,
            "runtime_seconds": actual.runtime_seconds,
            "github_calls": actual.github_calls,
        }
        updated = await session.execute(text("""
            UPDATE quota_reservations
            SET status='settled',actual_json=CAST(:actual AS jsonb),settled_at=now(),
              model_calls=:model_calls,tokens=:tokens,
              runtime_seconds=:runtime_seconds,github_calls=:github_calls
            WHERE task_id=:task AND attempt_id=:attempt AND status='reserved'
        """), {
            "actual": json.dumps(values, sort_keys=True),
            **values,
            "task": lease.task_id,
            "attempt": lease.attempt_id,
        })
        if updated.rowcount != len(rows):
            raise ValueError("quota settlement count does not match attempt reservations")
        return updated.rowcount

    async def settle(self, lease, actual: Usage):
        from .audit import lock_audit_chain
        from .claims import ClaimService

        async with self.db.session() as session:
            await lock_audit_chain(session)
            await ClaimService(self.db)._own(session, lease)
            settled = await self.settle_in_session(session, lease, actual)
            if settled == 0:
                raise ValueError("quota settlement requires reserved attempt rows")

    async def release_attempt_in_session(self, session, task_id, attempt_id):
        """Release unsettled reservations for an administratively fenced attempt."""
        task_row = (await session.execute(text("""
            SELECT id task_id,run_id,repository_id FROM tasks WHERE id=:task
        """), {"task": task_id})).mappings().one()
        await self._lock_accounts(session, task_row)
        released = await session.execute(text("""
            UPDATE quota_reservations
            SET status='released',settled_at=now()
            WHERE task_id=:task AND attempt_id=:attempt AND status='reserved'
        """), {"task": task_id, "attempt": attempt_id})
        return released.rowcount

    async def run_usage(self, run_id):
        async with self.db.session() as session:
            row = (await session.execute(text("""
                WITH attempt_usage AS (
                  SELECT task_id,attempt_id,
                    sum(model_calls) FILTER (WHERE status='settled') model_calls,
                    sum(tokens) FILTER (WHERE status='settled') tokens,
                    sum(runtime_seconds) FILTER (WHERE status='settled') runtime_seconds,
                    sum(github_calls) FILTER (WHERE status='settled') github_calls,
                    sum(model_calls) FILTER (WHERE status='reserved') reserved_model_calls,
                    sum(tokens) FILTER (WHERE status='reserved') reserved_tokens,
                    sum(runtime_seconds) FILTER (WHERE status='reserved') reserved_runtime_seconds,
                    sum(github_calls) FILTER (WHERE status='reserved') reserved_github_calls,
                    count(*) FILTER (WHERE status='reserved')>0 active
                  FROM quota_reservations GROUP BY task_id,attempt_id
                )
                SELECT coalesce(sum(r.model_calls),0) model_calls,
                  coalesce(sum(r.tokens),0) tokens,
                  coalesce(sum(r.runtime_seconds),0) runtime_seconds,
                  coalesce(sum(r.github_calls),0) github_calls,
                  coalesce(sum(r.reserved_model_calls),0) reserved_model_calls,
                  coalesce(sum(r.reserved_tokens),0) reserved_tokens,
                  coalesce(sum(r.reserved_runtime_seconds),0) reserved_runtime_seconds,
                  coalesce(sum(r.reserved_github_calls),0) reserved_github_calls,
                  count(*) FILTER (WHERE r.active) concurrency
                FROM attempt_usage r JOIN tasks t ON t.id=r.task_id
                WHERE t.run_id=:scope OR CAST(t.id AS text)=:scope
            """), {"scope": str(run_id)})).mappings().one()
        return {key: int(value) for key, value in row.items()}

    async def release_expired(self):
        async with self.db.session() as session:
            released = await session.execute(text("""
                UPDATE quota_reservations q
                SET status='released',settled_at=now()
                FROM task_attempts a
                WHERE q.attempt_id=a.id AND q.status='reserved'
                  AND a.lease_expires_at<=now()
            """))
            return released.rowcount
