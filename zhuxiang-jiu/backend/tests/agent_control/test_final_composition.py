"""Final-review regressions for the composed, default-off execution plane."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import yaml

from agent_control.routes import router


ROOT = Path(__file__).resolve().parents[4]


async def test_C01_lifecycle_composes_supervised_default_off_workers():
    from agent_control.config import ControlSettings
    from agent_control.lifespan import AgentControlLifecycle

    settings = ControlSettings(
        enabled=True, scheduler_enabled=True,
        database_url="postgresql+asyncpg://agent:secret@127.0.0.1/agent_control_test",
        worker_enabled=True, notifications_enabled=True,
        merge_reconciler_enabled=True, deployment_consumer_enabled=True,
    )
    app = SimpleNamespace(state=SimpleNamespace())

    class Database:
        def __init__(self, _settings):
            pass

        async def dispose(self):
            pass

    lifecycle = AgentControlLifecycle(
        app, settings_factory=lambda: settings, database_factory=Database,
        start_workers=False,
    )
    await lifecycle.start()
    try:
        names = set(app.state.agent_control_health["components"])
        assert {"scheduler", "task_worker", "notifications", "merge_reconciler", "deployment_consumer"}.issubset(names)
        assert all(item["mode"] in {"off", "dry-run", "shadow"} for item in app.state.agent_control_health["components"].values())
    finally:
        await lifecycle.stop()


async def test_C01_failed_component_is_supervised_and_restarted():
    from agent_control.config import ControlSettings
    from agent_control.lifespan import AgentControlLifecycle

    settings = ControlSettings(True, True, "postgresql+asyncpg://agent:secret@127.0.0.1/agent_control_test")
    app = SimpleNamespace(state=SimpleNamespace())
    lifecycle = AgentControlLifecycle(app, settings_factory=lambda: settings, start_workers=False)
    starts = []

    async def component():
        starts.append(1)
        if len(starts) == 1:
            raise RuntimeError("controlled component failure")
        await asyncio.Event().wait()

    task = lifecycle._supervise("test_component", component, mode="off")
    lifecycle._component_tasks["test_component"] = task
    await asyncio.sleep(0.08)
    assert len(starts) >= 2
    assert app.state.agent_control_health["components"]["test_component"]["restarts"] >= 1
    lifecycle.accepting_new_claims = False
    await asyncio.gather(*lifecycle._component_tasks.values(), return_exceptions=True)


def test_I12_all_privileged_operation_routes_are_registered():
    paths = {route.path for route in router.routes}
    assert {
        "/api/agent-control/policies",
        "/api/agent-control/quotas/{quota_id}",
        "/api/agent-control/emergency-stops",
        "/api/agent-control/notifications/{delivery_id}/retry",
        "/api/agent-control/deployments/summary",
        "/api/agent-control/deployments/approve",
        "/api/agent-control/deployments/execute",
    }.issubset(paths)


def test_I13_adapter_registry_and_lease_github_input_are_available_and_immutable():
    from agent_control.adapters import AdapterRegistry, LeaseGitHubInput

    registry = AdapterRegistry({"github": object(), "deployment": object()})
    lease = SimpleNamespace(
        attempt_id=uuid4(), task_id=uuid4(), revision_id=uuid4(), revision=1,
        fencing_token=7, lease_token="must-not-leak",
        input_payload={"repository": "test/repo", "pull_request": 12, "head_sha": "a" * 40},
    )
    adapted = LeaseGitHubInput.from_lease(lease)
    assert adapted == {
        "repository": "test/repo", "pull_request": 12, "head_sha": "a" * 40,
        "attempt_id": lease.attempt_id, "task_id": lease.task_id,
        "revision_id": lease.revision_id, "revision": 1, "fencing_token": 7,
    }
    assert "must-not-leak" not in repr(adapted)
    assert registry.names == ("deployment", "github")


def test_I19_compose_has_default_off_healthy_application_and_worker_topology():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "backend" in services and "agent-worker" in services
    worker = services["agent-worker"]
    assert worker["environment"]["AGENT_CONTROL_ENABLED"] == "false"
    assert worker["environment"]["AGENT_WORKER_ENABLED"] == "false"
    assert worker["environment"]["AGENT_AUTO_MERGE_MODE"] == "off"
    assert worker["environment"]["AGENT_PRODUCTION_EXECUTION_ENABLED"] == "false"
    assert "healthcheck" in services["backend"] and "healthcheck" in worker


def test_I19_docker_image_contains_control_plane_and_migration_sources():
    dockerfile = (ROOT / "zhuxiang-jiu" / "backend" / "Dockerfile").read_text(encoding="utf-8")
    copy_lines = {
        " ".join(line.split())
        for line in dockerfile.splitlines()
        if line.startswith("COPY ")
    }
    assert {
        "COPY agent_control /app/agent_control",
        "COPY migrations /app/migrations",
        "COPY alembic.ini ./",
    }.issubset(copy_lines)


def test_M02_dashboard_exposes_every_safe_operation_control():
    html = (ROOT / "zhuxiang-jiu" / "agent-control-dashboard.html").read_text(encoding="utf-8")
    script = (ROOT / "zhuxiang-jiu" / "js" / "agent-control-dashboard.js").read_text(encoding="utf-8")
    for element_id in (
        "policyEditor", "quotaEditor", "emergencyStopEditor",
        "deploymentSummary", "deploymentApproval", "deploymentExecute",
    ):
        assert f'id="{element_id}"' in html
    assert "/notifications/" in script and "/retry" in script
    assert "reauthToken" in script
    assert "expectedVersion" in script
