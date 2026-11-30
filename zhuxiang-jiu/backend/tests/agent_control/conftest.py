import ipaddress
import os
import uuid
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from agent_control.config import ControlSettings
from agent_control.db import Database


_TEST_DATABASE_NAME = "agent_control_test"


def _validate_test_database_url(url: str) -> None:
    error = ValueError(
        "AGENT_CONTROL_TEST_DATABASE_URL must use postgresql+asyncpg and target "
        "agent_control_test on a loopback host"
    )
    try:
        parsed = make_url(url)
    except ArgumentError as exc:
        raise error from exc
    host = parsed.host or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"
    if (parsed.drivername != "postgresql+asyncpg"
            or parsed.database != _TEST_DATABASE_NAME or not loopback):
        raise error


@pytest.fixture
async def db():
    url = os.environ.get("AGENT_CONTROL_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("set AGENT_CONTROL_TEST_DATABASE_URL to a disposable PostgreSQL database")
    _validate_test_database_url(url)
    settings = ControlSettings(True, False, url)
    database = Database(settings)
    try:
        async with database.session() as session:
            current_database = (await session.execute(
                text("SELECT current_database()")
            )).scalar_one()
            if current_database != _TEST_DATABASE_NAME:
                raise RuntimeError("refusing to clean a non-disposable agent control database")
            await session.execute(text("TRUNCATE audit_events, notification_outbox, artifacts, schedule_runs, schedules, scheduler_leases, task_attempts, task_dependencies, task_revisions, tasks, runs CASCADE"))
        yield database
    finally:
        await database.dispose()


@pytest.fixture
async def run_id(db):
    value = "test-" + uuid.uuid4().hex
    async with db.session() as session:
        await session.execute(text("INSERT INTO runs(run_id, repository_id, topic) VALUES (:v, 1, 'test')"), {"v": value})
    return value
