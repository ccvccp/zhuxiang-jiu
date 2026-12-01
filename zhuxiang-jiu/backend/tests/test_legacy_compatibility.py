import importlib

import pytest


@pytest.mark.parametrize(
    "module_name",
    [
        "routes.hive_routes",
        "routes.bugfix_routes",
        "routes.document_parser_routes",
        "routes.pgops_routes",
        "services.hive_client",
        "services.vectordb_agent_scheduler",
    ],
)
def test_legacy_modules_import(module_name):
    assert importlib.import_module(module_name)


import inspect
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace


def _method_paths(application):
    return [
        (method, route.path)
        for route in application.routes
        for method in getattr(route, "methods", set())
    ]


def test_legacy_routes_and_agent_control_coexist_without_duplicates():
    import main

    actual = _method_paths(main.app)
    expected = {("GET", "/api/ready"), ("GET", "/api/agent-control/session")}
    for module_name in (
        "routes.hive_routes",
        "routes.bugfix_routes",
        "routes.document_parser_routes",
        "routes.pgops_routes",
    ):
        expected.update(_method_paths(importlib.import_module(module_name).router))
    assert expected <= set(actual)
    assert len(actual) == len(set(actual))


async def test_readiness_returns_ready_with_healthy_database(monkeypatch):
    import db
    import main

    session = SimpleNamespace(execute=lambda statement: None)

    @contextmanager
    def healthy_session():
        yield session

    monkeypatch.setattr(db, "get_session", healthy_session)
    monkeypatch.setattr(main, "_get_lock_mode", lambda: "asyncio")
    response = await main.readiness_check()
    body = json.loads(response.body)
    assert response.status_code == 200
    assert body["success"] is True
    assert body["status"] == "ready"
    assert body["checks"] == {"db": "ok", "redis": "skipped(lockMode=asyncio)"}


async def test_readiness_returns_not_ready_when_database_fails(monkeypatch):
    import db
    import main

    def failed_session():
        raise RuntimeError("local-test-database-unavailable")

    monkeypatch.setattr(db, "get_session", failed_session)
    monkeypatch.setattr(main, "_get_lock_mode", lambda: "asyncio")
    response = await main.readiness_check()
    body = json.loads(response.body)
    assert response.status_code == 503
    assert body["success"] is False
    assert body["status"] == "not_ready"
    assert body["checks"]["db"] == "fail: RuntimeError"


async def test_strict_startup_still_rejects_missing_or_default_jwt_secret(monkeypatch):
    import main
    from core.auth import DEFAULT_JWT_SECRET

    for secret in (None, DEFAULT_JWT_SECRET):
        monkeypatch.setenv("AUTH_MODE", "strict")
        if secret is None:
            monkeypatch.delenv("JWT_SECRET", raising=False)
        else:
            monkeypatch.setenv("JWT_SECRET", secret)
        try:
            with pytest.raises(RuntimeError, match="JWT_SECRET"):
                await main._on_startup()
        finally:
            monkeypatch.setenv("AGENT_CONTROL_ENABLED", "false")
            monkeypatch.setenv("AGENT_SCHEDULER_ENABLED", "false")


def test_main_loads_dotenv_from_its_own_directory():
    code = r'''
import os
from unittest.mock import patch
with patch("dotenv.load_dotenv") as mocked:
    import main
expected = os.path.join(os.path.dirname(os.path.abspath(main.__file__)), ".env")
mocked.assert_called_once_with(expected)
'''
    import main

    backend = Path(main.__file__).resolve().parent
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=backend,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_vectordb_scheduler_wiring_preserves_agent_control_order():
    import main

    startup = inspect.getsource(main._on_startup)
    shutdown = inspect.getsource(main._on_shutdown)
    assert "start_scheduler as start_vectordb_agent" in startup
    assert "start_vectordb_agent()" in startup
    assert "AgentControlLifecycle(app)" in startup
    assert startup.index("start_vectordb_agent()") < startup.index("AgentControlLifecycle(app)")
    assert "stop_scheduler as stop_vectordb_agent" in shutdown
    assert "stop_vectordb_agent()" in shutdown
    assert shutdown.index("_agent_control_lifecycle.stop()") < shutdown.index("stop_vectordb_agent()")


async def test_vectordb_scheduler_off_is_a_noop(monkeypatch):
    from services import vectordb_agent_scheduler as scheduler

    monkeypatch.setenv("VECTORDB_AGENT_AUTO", "off")
    scheduler.stop_scheduler()
    assert scheduler.start_scheduler() is False
    assert scheduler.scheduler_running() is False
