import pytest

import agent_control.db as db_module
from agent_control.config import ControlSettings
from agent_control.db import Database


CONTROL_ENV_VARS = (
    "AGENT_CONTROL_ENABLED",
    "AGENT_SCHEDULER_ENABLED",
    "AGENT_CONTROL_DATABASE_URL",
    "AGENT_CONTROL_LEASE_SECONDS",
)


@pytest.fixture(autouse=True)
def clear_control_environment(monkeypatch):
    for name in CONTROL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_control_plane_is_disabled_without_a_database(monkeypatch):
    monkeypatch.delenv("AGENT_CONTROL_ENABLED", raising=False)
    monkeypatch.delenv("AGENT_CONTROL_DATABASE_URL", raising=False)
    settings = ControlSettings.from_env()
    assert settings.enabled is False
    assert settings.scheduler_enabled is False
    assert settings.database_url == ""


def test_enabled_control_plane_requires_postgresql_and_disables_scheduler_by_default(monkeypatch):
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "true")
    monkeypatch.delenv("AGENT_CONTROL_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="AGENT_CONTROL_DATABASE_URL"):
        ControlSettings.from_env()
    monkeypatch.setenv(
        "AGENT_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://agent:secret@postgres-test/agent_control_test",
    )
    settings = ControlSettings.from_env()
    assert settings.enabled is True
    assert settings.scheduler_enabled is False
    assert settings.lease_seconds == 60


def test_control_plane_explicit_overrides(monkeypatch):
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "YES")
    monkeypatch.setenv("AGENT_SCHEDULER_ENABLED", "on")
    monkeypatch.setenv(
        "AGENT_CONTROL_DATABASE_URL",
        "  postgresql+asyncpg://agent:secret@postgres-test/agent_control_test  ",
    )
    monkeypatch.setenv("AGENT_CONTROL_LEASE_SECONDS", "120")

    settings = ControlSettings.from_env()

    assert settings.enabled is True
    assert settings.scheduler_enabled is True
    assert settings.database_url == (
        "postgresql+asyncpg://agent:secret@postgres-test/agent_control_test"
    )
    assert settings.lease_seconds == 120


class FakeEngine:
    def __init__(self):
        self.dispose_calls = 0

    async def dispose(self):
        self.dispose_calls += 1


class FakeSession:
    def __init__(self):
        self.enter_calls = 0
        self.exit_calls = 0
        self.commit_calls = 0
        self.rollback_calls = 0

    async def __aenter__(self):
        self.enter_calls += 1
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        self.exit_calls += 1

    async def commit(self):
        self.commit_calls += 1

    async def rollback(self):
        self.rollback_calls += 1


def install_fake_database_dependencies(monkeypatch):
    engine = FakeEngine()
    session = FakeSession()
    engine_calls = []
    sessionmaker_calls = []

    def create_engine(url, **kwargs):
        engine_calls.append((url, kwargs))
        return engine

    def sessionmaker(bind, **kwargs):
        sessionmaker_calls.append((bind, kwargs))
        return lambda: session

    monkeypatch.setattr(db_module, "create_async_engine", create_engine)
    monkeypatch.setattr(db_module, "async_sessionmaker", sessionmaker)
    return engine, session, engine_calls, sessionmaker_calls


def enabled_settings():
    return ControlSettings(
        enabled=True,
        scheduler_enabled=False,
        database_url="postgresql+asyncpg://agent:secret@postgres-test/agent_control_test",
    )


def test_disabled_database_is_rejected_before_engine_creation(monkeypatch):
    engine, session, engine_calls, sessionmaker_calls = install_fake_database_dependencies(
        monkeypatch
    )

    with pytest.raises(RuntimeError, match="agent control plane is disabled"):
        Database(ControlSettings(enabled=False, scheduler_enabled=False, database_url=""))

    assert engine_calls == []
    assert sessionmaker_calls == []
    assert engine.dispose_calls == 0
    assert session.enter_calls == 0


async def test_database_session_commits_on_success(monkeypatch):
    engine, session, engine_calls, sessionmaker_calls = install_fake_database_dependencies(
        monkeypatch
    )
    settings = enabled_settings()
    database = Database(settings)

    async with database.session() as active_session:
        assert active_session is session
        assert session.enter_calls == 1
        assert session.commit_calls == 0

    assert engine_calls == [(settings.database_url, {"pool_pre_ping": True})]
    assert sessionmaker_calls == [(engine, {"expire_on_commit": False})]
    assert session.exit_calls == 1
    assert session.commit_calls == 1
    assert session.rollback_calls == 0


async def test_database_session_rolls_back_and_rethrows_on_error(monkeypatch):
    _, session, _, _ = install_fake_database_dependencies(monkeypatch)
    database = Database(enabled_settings())
    error = RuntimeError("session failed")

    with pytest.raises(RuntimeError, match="session failed") as exc_info:
        async with database.session():
            raise error

    assert exc_info.value is error
    assert session.enter_calls == 1
    assert session.exit_calls == 1
    assert session.commit_calls == 0
    assert session.rollback_calls == 1


async def test_database_dispose_delegates_to_engine(monkeypatch):
    engine, session, _, _ = install_fake_database_dependencies(monkeypatch)
    database = Database(enabled_settings())

    assert engine.dispose_calls == 0
    await database.dispose()

    assert engine.dispose_calls == 1
    assert session.enter_calls == 0
