from sqlalchemy import text


class EmergencyStopService:
    def __init__(self, db):
        self.db = db

    async def is_stopped(self, repository_id="", environment="") -> bool | None:
        """Return a confirmed stop fact, or None when that fact is unavailable."""
        try:
            async with self.db.session() as session:
                stopped = (await session.execute(text("""
                    SELECT 1 FROM emergency_stops
                    WHERE enabled=true AND (
                      scope_type='global'
                      OR (scope_type='repository' AND scope_key=:repository_id)
                      OR (scope_type='environment' AND scope_key=:environment)
                    )
                    LIMIT 1
                """), {
                    "repository_id": str(repository_id),
                    "environment": str(environment),
                })).scalar_one_or_none()
                return stopped is not None
        except Exception:
            # Callers must distinguish an unreadable fact from a confirmed stop.
            return None
