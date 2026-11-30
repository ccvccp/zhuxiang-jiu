import asyncio
from types import SimpleNamespace

import pytest

from agent_control.config import ControlSettings
from agent_control.lifespan import AgentControlLifecycle


class FakeDatabase:
    def __init__(self, settings):
        self.settings = settings
        self.disposed = False

    async def dispose(self):
        self.disposed = True


class FakeWorker:
    def __init__(self, name, events, *args):
        self.name = name
        self.events = events
        self.args = args

    async def run(self):
        self.events.append((self.name, "claimed"))
        self.events.append((self.name, "persisted"))
        await asyncio.Event().wait()


def enabled_settings():
    return ControlSettings(
        enabled=True,
        scheduler_enabled=False,
        database_url="postgresql+asyncpg://agent:secret@127.0.0.1/agent_control_test",
        worker_enabled=True,
        notifications_enabled=True,
        merge_reconciler_enabled=True,
        deployment_consumer_enabled=True,
    )


async def test_C01_N03_start_workers_uses_explicit_real_dependencies_and_is_idempotent():
    events = []
    app = SimpleNamespace(state=SimpleNamespace())
    async def deployment_handler(approval_id, *, dry_run=False):
        return None

    dependencies = SimpleNamespace(
        capabilities={"develop"},
        task_adapters={"develop": object()},
        notification_senders={"inbox": object()},
        merge_github=object(),
        deployment_handler=deployment_handler,
    )
    workers = {}

    def task_factory(db, owner, capabilities, adapters):
        worker = FakeWorker("task", events, db, owner, capabilities, adapters)
        workers["task"] = worker
        return worker

    def notification_factory(db, senders):
        worker = FakeWorker("notification", events, db, senders)
        workers["notification"] = worker
        return worker

    def merge_factory(db, github):
        worker = FakeWorker("merge", events, db, github)
        workers["merge"] = worker
        return worker

    def deployment_factory(db, handler):
        worker = FakeWorker("deployment", events, db, handler)
        workers["deployment"] = worker
        return worker

    lifecycle = AgentControlLifecycle(
        app,
        settings_factory=enabled_settings,
        database_factory=FakeDatabase,
        worker_dependencies_factory=lambda db, settings: dependencies,
        task_worker_factory=task_factory,
        notification_worker_factory=notification_factory,
        merge_worker_factory=merge_factory,
        deployment_worker_factory=deployment_factory,
        start_workers=True,
    )
    await lifecycle.start()
    tasks = dict(lifecycle._component_tasks)
    await lifecycle.start()
    assert lifecycle._component_tasks == tasks
    await asyncio.sleep(0)
    assert {name for name, _action in events} == {"task", "notification", "merge", "deployment"}
    assert ("task", "persisted") in events
    assert workers["task"].args[2:] == (dependencies.capabilities, dependencies.task_adapters)
    assert workers["notification"].args[1] is dependencies.notification_senders
    assert workers["merge"].args[1] is dependencies.merge_github
    assert workers["deployment"].args[1] is dependencies.deployment_handler
    await lifecycle.stop()


async def test_C01_enabled_task_worker_without_adapters_fails_before_claims():
    app = SimpleNamespace(state=SimpleNamespace())
    lifecycle = AgentControlLifecycle(
        app,
        settings_factory=lambda: ControlSettings(
            True, False,
            "postgresql+asyncpg://agent:secret@127.0.0.1/agent_control_test",
            worker_enabled=True,
        ),
        database_factory=FakeDatabase,
        worker_dependencies_factory=lambda db, settings: SimpleNamespace(
            capabilities={"develop"}, task_adapters=None,
        ),
        start_workers=True,
    )
    with pytest.raises(RuntimeError, match="task adapter"):
        await lifecycle.start()
    assert lifecycle._component_tasks == {}
    assert lifecycle.accepting_new_claims is False



def test_C01_compose_worker_command_targets_the_standalone_entrypoint_under_test():
    from pathlib import Path
    import yaml

    root = Path(__file__).resolve().parents[4]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["services"]["agent-worker"]["command"] == [
        "python", "-m", "agent_control.worker",
    ]


async def test_C01_standalone_default_enabled_worker_fails_fast_without_real_adapters(
    monkeypatch,
):
    from agent_control import worker as worker_module
    import agent_control.db as database_module

    settings = ControlSettings(
        enabled=True,
        scheduler_enabled=False,
        database_url="postgresql+asyncpg://agent:secret@127.0.0.1/agent_control_test",
        worker_enabled=True,
    )
    monkeypatch.setattr(ControlSettings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr(database_module, "Database", FakeDatabase)
    with pytest.raises(RuntimeError, match="task adapter registry and capabilities"):
        await asyncio.wait_for(worker_module.main(), timeout=0.1)


async def test_C01_standalone_enabled_worker_receives_explicit_real_task_dependencies():
    from agent_control import worker as worker_module
    from agent_control.worker import TaskWorker

    class Adapter:
        async def run(self, lease):
            raise AssertionError("this composition test must not claim a task")

    adapter = Adapter()
    dependencies = SimpleNamespace(
        capabilities={"develop"},
        task_adapters={"develop": adapter},
    )
    settings = ControlSettings(
        enabled=True,
        scheduler_enabled=False,
        database_url="postgresql+asyncpg://agent:secret@127.0.0.1/agent_control_test",
        worker_enabled=True,
    )
    created = []

    def capture_worker(db, owner, capabilities, adapters):
        instance = TaskWorker(db, owner, capabilities, adapters)
        created.append(instance)
        return instance

    stopped = asyncio.Event()
    stopped.set()
    await worker_module.main(
        settings_factory=lambda: settings,
        database_factory=FakeDatabase,
        worker_dependencies_factory=lambda db, current: dependencies,
        task_worker_factory=capture_worker,
        stop_event=stopped,
    )

    assert len(created) == 1
    assert created[0].capabilities == {"develop"}
    assert created[0].adapters is dependencies.task_adapters
    assert created[0].adapters.get("develop") is adapter
    assert callable(created[0].adapters.get("develop").run)


async def test_C01_standalone_disabled_worker_never_constructs_database_or_dependencies():
    from agent_control import worker as worker_module

    settings = ControlSettings(
        enabled=False,
        scheduler_enabled=False,
        database_url="",
        worker_enabled=False,
    )
    calls = []

    def forbidden(*args):
        calls.append(args)
        raise AssertionError("disabled standalone worker must remain unstarted")

    stopped = asyncio.Event()
    stopped.set()
    await worker_module.main(
        settings_factory=lambda: settings,
        database_factory=forbidden,
        worker_dependencies_factory=forbidden,
        stop_event=stopped,
    )
    assert calls == []
