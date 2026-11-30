import asyncio
from types import SimpleNamespace

from agent_control.config import ControlSettings
from agent_control.lifespan import AgentControlLifecycle


class FakeDatabase:
    def __init__(self, events):
        self.events = events

    async def dispose(self):
        self.events.append("database_dispose")


class BlockingScheduler:
    def __init__(self, events):
        self.events = events

    async def acquire_leadership(self, now):
        self.events.append("leadership")
        return 1

    async def recover_expired(self, now):
        self.events.append("recover")

    async def run_once(self, now):
        self.events.append("new_claim")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.events.append("safe_point_exit")
            raise


def app_double():
    return SimpleNamespace(state=SimpleNamespace())


def enabled_settings():
    return ControlSettings(
        enabled=True,
        scheduler_enabled=True,
        database_url="postgresql+asyncpg://agent:secret@postgres-test/agent_control_test",
    )


async def test_lifespan_does_not_create_database_or_task_by_default():
    app = app_double()
    constructions = []

    def database_factory(settings):
        constructions.append(settings)
        raise AssertionError("disabled lifecycle must not construct a database")

    lifecycle = AgentControlLifecycle(
        app,
        settings_factory=lambda: ControlSettings(False, False, ""),
        database_factory=database_factory,
    )
    await lifecycle.start()
    assert lifecycle.scheduler_task is None
    assert app.state.agent_control_scheduler_task is None
    assert constructions == []
    await lifecycle.stop()


async def test_lifespan_starts_one_saved_cancellable_task_only_with_both_gates():
    app = app_double()
    events = []
    lifecycle = AgentControlLifecycle(
        app,
        settings_factory=enabled_settings,
        database_factory=lambda settings: FakeDatabase(events),
        scheduler_factory=lambda database, owner_id: BlockingScheduler(events),
    )
    await lifecycle.start()
    await asyncio.sleep(0)
    task = lifecycle.scheduler_task
    assert task is not None
    assert app.state.agent_control_scheduler_task is task
    assert lifecycle.accepting_new_claims is True

    await lifecycle.start()
    assert lifecycle.scheduler_task is task

    original_cancel = task.cancel

    def observed_cancel():
        events.append("stop_new_claims")
        assert lifecycle.accepting_new_claims is False
        original_cancel()

    task.cancel = observed_cancel
    await lifecycle.stop()
    assert task.cancelled()
    assert lifecycle.scheduler_task is None
    assert app.state.agent_control_scheduler_task is None
    assert events.index("stop_new_claims") < events.index("safe_point_exit")
    assert events[-2:] == ["safe_point_exit", "database_dispose"]


async def test_control_plane_disabled_overrides_scheduler_environment(monkeypatch):
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_SCHEDULER_ENABLED", "true")
    app = app_double()
    lifecycle = AgentControlLifecycle(
        app,
        database_factory=lambda settings: (_ for _ in ()).throw(
            AssertionError("database must not be constructed")
        ),
    )
    await lifecycle.start()
    assert lifecycle.scheduler_task is None
    await lifecycle.stop()


async def test_dispose_runs_even_when_scheduler_cancellation_reports_failure():
    app = app_double()
    events = []

    class FailedScheduler(BlockingScheduler):
        async def run_once(self, now):
            self.events.append("new_claim")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as err:
                self.events.append("safe_point_exit")
                raise RuntimeError("unsafe shutdown") from err

    lifecycle = AgentControlLifecycle(
        app,
        settings_factory=enabled_settings,
        database_factory=lambda settings: FakeDatabase(events),
        scheduler_factory=lambda database, owner_id: FailedScheduler(events),
    )
    await lifecycle.start()
    await asyncio.sleep(0)
    await lifecycle.stop()
    assert events[-1] == "database_dispose"
    assert lifecycle.scheduler_task is None


async def test_main_early_shutdown_without_startup_runs_remaining_cleanup(monkeypatch):
    import main
    from services import xx66_scheduler

    assert main._agent_control_lifecycle is None
    events = []
    monkeypatch.setattr(
        xx66_scheduler, "stop_schedulers", lambda: events.append("xx66_stopped"),
    )

    async def close_redis():
        events.append("redis_closed")

    monkeypatch.setattr(main, "close_redis_client", close_redis)
    await main._on_shutdown()
    assert events[0] == "xx66_stopped"
    assert events[-1] == "redis_closed"
