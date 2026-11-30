"""Durable acceptance fences for external calls with uncertain outcomes."""

from sqlalchemy import text


class InvalidatedExternalCall(RuntimeError):
    """The operation lost ownership before the external result was committed."""


class ExternalCallFence:
    def __init__(self, db):
        self.db = db

    async def accept(self, kind, operation_id, fencing_token):
        if not isinstance(kind, str) or not kind or not isinstance(operation_id, str) or not operation_id:
            raise ValueError("external call kind and operation are required")
        if type(fencing_token) is not int or fencing_token < 1:
            raise ValueError("a positive external fencing token is required")
        async with self.db.session() as session:
            return (await session.execute(text("""
                INSERT INTO external_call_fences(kind,operation_id,fencing_token)
                VALUES(:kind,:operation,:token)
                ON CONFLICT(kind,operation_id,fencing_token) DO NOTHING
                RETURNING id
            """), {
                "kind": kind, "operation": operation_id, "token": fencing_token,
            })).scalar_one_or_none() or (await session.execute(text("""
                SELECT id FROM external_call_fences
                WHERE kind=:kind AND operation_id=:operation AND fencing_token=:token
            """), {
                "kind": kind, "operation": operation_id, "token": fencing_token,
            })).scalar_one()

    async def is_current(self, call_id, operation_id, fencing_token):
        async with self.db.session() as session:
            return (await session.execute(text("""
                SELECT EXISTS(
                  SELECT 1 FROM external_call_fences
                  WHERE id=:call AND operation_id=:operation AND fencing_token=:token
                    AND invalidated_at IS NULL
                )
            """), {
                "call": call_id, "operation": operation_id, "token": fencing_token,
            })).scalar_one()

    async def assert_current(self, call_id, operation_id, fencing_token=None):
        async with self.db.session() as session:
            current = (await session.execute(text("""
                SELECT EXISTS(
                  SELECT 1 FROM external_call_fences
                  WHERE id=:call AND operation_id=:operation
                    AND (CAST(:token AS bigint) IS NULL OR fencing_token=:token)
                    AND invalidated_at IS NULL
                )
            """), {
                "call": call_id, "operation": operation_id, "token": fencing_token,
            })).scalar_one()
        if not current:
            raise InvalidatedExternalCall("external call fence is no longer current")
        return True

    async def invalidate(self, operation_id, reason=""):
        async with self.db.session() as session:
            result = await session.execute(text("""
                UPDATE external_call_fences
                SET invalidated_at=now(),invalidation_reason=:reason
                WHERE operation_id=:operation AND invalidated_at IS NULL
            """), {"operation": operation_id, "reason": str(reason)[:1000]})
            return result.rowcount

    async def renew(self, call):
        """Renewal hook for supervised callers; durable fences do not expire by time."""
        call_id = call["call_id"] if isinstance(call, dict) else call
        operation_id = call["operation_id"] if isinstance(call, dict) else None
        if operation_id is None:
            return False
        return await self.is_current(
            call_id, operation_id, call.get("fencing_token"),
        )
