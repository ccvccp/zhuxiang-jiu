import asyncio
import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from agent_control.audit import verify_chain
from agent_control.config import ControlSettings
from agent_control.db import Database


async def main() -> int:
    settings = ControlSettings.from_env()
    if not settings.enabled:
        print("agent control plane is disabled")
        return 2
    db = Database(settings)
    try:
        async with db.session() as session:
            await session.execute(text("SELECT 1"))
            valid = await verify_chain(session)
        print(f"database=ok audit_chain={'ok' if valid else 'tampered'}")
        return 0 if valid else 3
    finally:
        await db.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
