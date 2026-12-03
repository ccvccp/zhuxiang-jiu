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


from fastapi import HTTPException, Request


def _request_with_body(body: bytes, headers: dict[str, str]) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/local-callback-test",
        "raw_path": b"/local-callback-test",
        "query_string": b"",
        "headers": [
            (key.lower().encode("latin-1"), value.encode("latin-1"))
            for key, value in headers.items()
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@pytest.mark.parametrize(
    ("path", "method", "expected"),
    [
        ("/api/alert/webhook", "POST", True),
        ("/api/alert/webhook", "GET", False),
        ("/api/alert/webhook", "PUT", False),
        ("/api/hive/callback/review", "POST", True),
        ("/api/hive/callback/task", "POST", True),
        ("/api/hive/callback/review", "GET", False),
        ("/api/hive/callback/other", "POST", False),
        ("/api/hive/review", "POST", False),
        ("/api/hive/task", "POST", False),
        ("/api/hive/summarize", "POST", False),
        ("/api/hive/health", "GET", False),
        ("/api/agent-control/session", "GET", False),
    ],
)
def test_callback_exemptions_are_exact_and_method_scoped(path, method, expected):
    from core.auth_middleware import is_public_path

    assert is_public_path(path, method) is expected


async def test_hive_callback_accepts_valid_hmac_and_records_ack(monkeypatch):
    from routes import hive_routes
    from services import hive_client

    secret = "local-unit-test-hive-secret-not-for-production"
    timestamp = "1700000000"
    body = b'{"task_id":"legacy-hive-1"}'
    signature = hive_client.sign(secret, body, timestamp)
    monkeypatch.setenv("HIVE_SHARED_SECRET", secret)
    monkeypatch.delenv("HIVE_SITE_SECRET", raising=False)
    monkeypatch.setattr(hive_client.time, "time", lambda: 1700000000)
    hive_routes._callback_log.clear()

    response = await hive_routes.hive_callback(
        "review",
        _request_with_body(body, {"X-Hive-Ts": timestamp, "X-Hive-Sign": signature}),
    )
    payload = json.loads(response.body)
    assert response.status_code == 200
    assert payload == {
        "success": True,
        "data": {"ack": "ok", "kind": "review", "task_id": "legacy-hive-1"},
    }
    assert len(hive_routes._callback_log) == 1


async def test_hive_callback_rejects_bad_hmac_without_recording(monkeypatch):
    from routes import hive_routes
    from services import hive_client

    monkeypatch.setenv("HIVE_SHARED_SECRET", "local-unit-test-hive-secret-not-for-production")
    monkeypatch.delenv("HIVE_SITE_SECRET", raising=False)
    monkeypatch.setattr(hive_client.time, "time", lambda: 1700000000)
    hive_routes._callback_log.clear()
    response = await hive_routes.hive_callback(
        "task",
        _request_with_body(
            b'{"task_id":"forged-hive-1"}',
            {"X-Hive-Ts": "1700000000", "X-Hive-Sign": "0" * 64},
        ),
    )
    payload = json.loads(response.body)
    assert response.status_code == 401
    assert payload["success"] is False
    assert payload["error"] == "E_SIGNATURE"
    assert hive_routes._callback_log == {}


async def test_alert_callback_accepts_only_independent_bearer_token(monkeypatch):
    from routes import pgops_routes

    calls = []
    monkeypatch.setenv("PGOPS_ALERT_TOKEN", "local-unit-test-alert-token-not-for-production")
    monkeypatch.setattr(
        pgops_routes.store,
        "ledger",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    result = await pgops_routes.alert_webhook(_request_with_body(
        b'{"status":"firing","receiver":"local-test","alerts":[]}',
        {"Authorization": "Bearer local-unit-test-alert-token-not-for-production"},
    ))
    assert result == {
        "ok": True,
        "received": 0,
        "recorded": 0,
        "event": pgops_routes.store.EVENT_ALERT,
    }
    assert len(calls) == 1


@pytest.mark.parametrize("authorization", ["", "Bearer wrong-local-token"])
async def test_alert_callback_rejects_missing_or_bad_token(monkeypatch, authorization):
    from routes import pgops_routes

    monkeypatch.setenv("PGOPS_ALERT_TOKEN", "local-unit-test-alert-token-not-for-production")
    with pytest.raises(HTTPException) as caught:
        await pgops_routes.alert_webhook(_request_with_body(
            b'{"alerts":[]}', {"Authorization": authorization},
        ))
    assert caught.value.status_code == 403


async def test_alert_callback_fails_closed_when_token_is_not_configured(monkeypatch):
    from routes import pgops_routes

    monkeypatch.delenv("PGOPS_ALERT_TOKEN", raising=False)
    with pytest.raises(HTTPException) as caught:
        await pgops_routes.alert_webhook(_request_with_body(
            b'{"alerts":[]}',
            {"Authorization": "Bearer local-unit-test-alert-token-not-for-production"},
        ))
    assert caught.value.status_code == 403
