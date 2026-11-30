"""Default-off, supervised agent-control component lifecycle."""

import asyncio
import contextlib
import logging
import os
import socket
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import text

from .config import ControlSettings
from .db import Database
from .deployment_contracts import DeploymentPlan, DeploymentStep, plan_hash
from .deployment_executor import DeploymentExecutor, DriverRegistry, ExecutionDenied
from .drivers.dry_run import DryRunDriver
from .github_client import GitHubClient
from .notifications import InboxNotificationSender
from .scheduler import Scheduler
from .worker import (
    DryRunDeploymentConsumer,
    MergeReconciliationWorker,
    NotificationWorker,
    TaskWorker,
)


logger = logging.getLogger(__name__)


def _argument_schema(value):
    if isinstance(value, dict):
        return {key: _argument_schema(item) for key, item in value.items()}
    # Tuple/list schemas are not needed by the in-memory dry-run driver. Rejecting
    # them is safer than silently broadening a persisted approval's argument policy.
    if isinstance(value, (str, int, float, bool)) or value is None:
        return type(value)
    raise ExecutionDenied("dry-run plan contains an unsupported argument value")


def _restore_plan(row) -> DeploymentPlan:
    document = row["plan_json"]

    def steps(name):
        return tuple(DeploymentStep(**item) for item in document[name])

    plan = DeploymentPlan(
        run_id=document["run_id"],
        environment=document["environment"],
        merge_commit=document["merge_commit"],
        steps=steps("steps"),
        health_checks=steps("health_checks"),
        rollback_steps=steps("rollback_steps"),
        irreversible_steps=steps("irreversible_steps"),
        expected_revision=document["expected_revision"],
    )
    if (
        plan.run_id != row["run_id"]
        or plan.environment != row["environment"]
        or plan.merge_commit != row["merge_commit"]
        or plan.expected_revision != row["expected_revision"]
        or plan_hash(plan) != row["plan_hash"]
    ):
        raise ExecutionDenied("persisted dry-run plan binding is invalid")
    return plan


def _dry_run_handler(database):
    """Build the only built-in consumer: persisted approvals plus DryRunDriver."""

    async def execute(approval_id, *, dry_run=False):
        if dry_run is not True:
            raise ExecutionDenied("the built-in consumer accepts dry-run requests only")
        async with database.session() as session:
            row = (await session.execute(text("""
                SELECT p.run_id,p.environment,p.merge_commit,p.expected_revision,
                       p.plan_hash,p.plan_json
                FROM deployment_approvals a
                JOIN deployment_plans p ON p.id=a.plan_id
                WHERE a.id=:approval
            """), {"approval": approval_id})).mappings().one_or_none()
        if row is None:
            raise ExecutionDenied("dry-run approval or immutable plan is unavailable")
        plan = _restore_plan(row)
        all_steps = (
            plan.steps + plan.health_checks + plan.rollback_steps
            + plan.irreversible_steps
        )
        if any(step.driver != "dry-run" for step in all_steps):
            raise ExecutionDenied("dry-run consumer cannot substitute another driver")
        registry = DriverRegistry(
            {"dry-run": DryRunDriver()},
            allowed_steps={
                step.step_id: {
                    "driver": "dry-run",
                    "argument_schema": _argument_schema(step.arguments),
                }
                for step in all_steps
            },
        )
        return await DeploymentExecutor._execute_approved(
            approval_id, plan, registry, database, plan_hash(plan), True,
        )

    return execute


def _default_worker_dependencies(database, settings):
    github = None
    if settings.merge_reconciler_enabled:
        token = os.environ.get("AGENT_GITHUB_TOKEN", "").strip()
        if not token:
            raise RuntimeError("merge reconciler requires an explicit GitHub token")
        github = GitHubClient(token=token)
    return SimpleNamespace(
        capabilities=set(),
        task_adapters=None,
        notification_senders={"inbox": InboxNotificationSender(database)},
        merge_github=github,
        deployment_handler=(
            _dry_run_handler(database) if settings.deployment_consumer_enabled else None
        ),
    )


class AgentControlLifecycle:
    def __init__(
        self,
        app,
        *,
        settings_factory=ControlSettings.from_env,
        database_factory=Database,
        scheduler_factory=Scheduler,
        worker_dependencies_factory=_default_worker_dependencies,
        task_worker_factory=TaskWorker,
        notification_worker_factory=NotificationWorker,
        merge_worker_factory=MergeReconciliationWorker,
        deployment_worker_factory=DryRunDeploymentConsumer,
        interval_seconds=30,
        start_workers=True,
    ):
        self.app = app
        self.settings_factory = settings_factory
        self.database_factory = database_factory
        self.scheduler_factory = scheduler_factory
        self.worker_dependencies_factory = worker_dependencies_factory
        self.task_worker_factory = task_worker_factory
        self.notification_worker_factory = notification_worker_factory
        self.merge_worker_factory = merge_worker_factory
        self.deployment_worker_factory = deployment_worker_factory
        self.interval_seconds = interval_seconds
        self.start_workers = start_workers
        self.database = None
        self.scheduler = None
        self.scheduler_task = None
        self.settings = None
        self.accepting_new_claims = False
        self._stop_event = None
        self._state_lock = asyncio.Lock()
        self._component_tasks = {}
        self._owned_resources = []
        self._started = False
        app.state.agent_control_scheduler_task = None
        app.state.agent_control_health = {"components": {}}

    def _register(self, name, mode, *, running=False):
        self.app.state.agent_control_health["components"][name] = {
            "mode": mode,
            "status": "running" if running else "registered",
            "restarts": 0,
            "last_error": "",
        }

    def _supervise(self, name, component, *, mode="off"):
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
        self.accepting_new_claims = True
        self._register(name, mode, running=True)

        async def supervised():
            health = self.app.state.agent_control_health["components"][name]
            supervised_task = asyncio.current_task()

            async def cancel_when_stopped():
                while self.accepting_new_claims:
                    await asyncio.sleep(0.005)
                supervised_task.cancel()

            stop_watcher = asyncio.create_task(
                cancel_when_stopped(), name=f"agent-control-{name}-stop-watcher",
            )
            try:
                while self.accepting_new_claims:
                    try:
                        await component()
                        if not self.accepting_new_claims:
                            break
                        raise RuntimeError("component exited unexpectedly")
                    except asyncio.CancelledError:
                        health["status"] = "stopped"
                        raise
                    except Exception as exc:
                        if not self.accepting_new_claims:
                            break
                        health["restarts"] += 1
                        health["status"] = "degraded"
                        health["last_error"] = type(exc).__name__
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(self._stop_event.wait(), 0.02)
                        if self.accepting_new_claims:
                            health["status"] = "running"
                health["status"] = "stopped"
            finally:
                stop_watcher.cancel()
                await asyncio.gather(stop_watcher, return_exceptions=True)

        return asyncio.create_task(supervised(), name=f"agent-control-{name}")

    async def start(self):
        async with self._state_lock:
            if self._started:
                return
            settings = self.settings_factory()
            enabled = settings.enabled and any((
                settings.scheduler_enabled,
                settings.worker_enabled,
                settings.notifications_enabled,
                settings.merge_reconciler_enabled,
                settings.deployment_consumer_enabled,
            ))
            if not enabled:
                return
            self.settings = settings
            self.database = self.database_factory(settings)
            owner_id = f"{socket.gethostname()}:{os.getpid()}"
            self._stop_event = asyncio.Event()
            self.accepting_new_claims = True
            try:
                if settings.scheduler_enabled:
                    self.scheduler = self.scheduler_factory(self.database, owner_id)
                    self._register("scheduler", "off", running=self.start_workers)
                if settings.worker_enabled:
                    self._register("task_worker", "off", running=self.start_workers)
                if settings.notifications_enabled:
                    self._register("notifications", "off", running=self.start_workers)
                if settings.merge_reconciler_enabled:
                    self._register("merge_reconciler", "off", running=self.start_workers)
                if settings.deployment_consumer_enabled:
                    self._register("deployment_consumer", "dry-run", running=self.start_workers)

                dependencies = None
                if self.start_workers and any((
                    settings.worker_enabled,
                    settings.notifications_enabled,
                    settings.merge_reconciler_enabled,
                    settings.deployment_consumer_enabled,
                )):
                    dependencies = self.worker_dependencies_factory(self.database, settings)
                    if hasattr(dependencies, "merge_github") and dependencies.merge_github is not None:
                        self._owned_resources.append(dependencies.merge_github)

                if self.start_workers:
                    if self.scheduler is not None:
                        self.scheduler_task = self._supervise("scheduler", self._run, mode="off")
                        self._component_tasks["scheduler"] = self.scheduler_task
                    if settings.worker_enabled:
                        adapters = getattr(dependencies, "task_adapters", None)
                        capabilities = getattr(dependencies, "capabilities", set())
                        if not adapters or not capabilities:
                            raise RuntimeError("task adapter registry and capabilities are required")
                        worker = self.task_worker_factory(
                            self.database, owner_id, capabilities, adapters,
                        )
                        self._component_tasks["task_worker"] = self._supervise(
                            "task_worker", worker.run, mode="off",
                        )
                    if settings.notifications_enabled:
                        senders = getattr(dependencies, "notification_senders", None)
                        if not senders:
                            raise RuntimeError("notification sender registry is required")
                        worker = self.notification_worker_factory(self.database, senders)
                        self._component_tasks["notifications"] = self._supervise(
                            "notifications", worker.run, mode="off",
                        )
                    if settings.merge_reconciler_enabled:
                        github = getattr(dependencies, "merge_github", None)
                        if github is None:
                            raise RuntimeError("merge reconciler GitHub client is required")
                        worker = self.merge_worker_factory(self.database, github)
                        self._component_tasks["merge_reconciler"] = self._supervise(
                            "merge_reconciler", worker.run, mode="off",
                        )
                    if settings.deployment_consumer_enabled:
                        handler = getattr(dependencies, "deployment_handler", None)
                        if not callable(handler):
                            raise RuntimeError("dry-run deployment handler is required")
                        worker = self.deployment_worker_factory(self.database, handler)
                        self._component_tasks["deployment_consumer"] = self._supervise(
                            "deployment_consumer", worker.run, mode="dry-run",
                        )
                self._started = True
            except Exception:
                self.accepting_new_claims = False
                self._started = False
                for task in self._component_tasks.values():
                    task.cancel()
                await asyncio.gather(*self._component_tasks.values(), return_exceptions=True)
                self._component_tasks.clear()
                await self._close_resources()
                await self.database.dispose()
                self.database = None
                self.scheduler = None
                self.scheduler_task = None
                raise
            self.app.state.agent_control_scheduler_task = self.scheduler_task

    async def _run(self):
        try:
            while self.accepting_new_claims:
                now = datetime.now(UTC)
                fence = await self.scheduler.acquire_leadership(now)
                if fence is not None and self.accepting_new_claims:
                    await self.scheduler.recover_expired(now)
                if fence is not None and self.accepting_new_claims:
                    await self.scheduler.run_once(now)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self.interval_seconds,
                    )
        finally:
            self.accepting_new_claims = False

    async def _close_resources(self):
        resources, self._owned_resources = self._owned_resources, []
        for resource in reversed(resources):
            close = getattr(resource, "aclose", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    await close()

    async def stop(self):
        async with self._state_lock:
            # Stop new claims before cancellation; database disposal is always last.
            self.accepting_new_claims = False
            self._started = False
            if self._stop_event is not None:
                self._stop_event.set()
            tasks = list(self._component_tasks.values())
            if self.scheduler_task is not None and self.scheduler_task not in tasks:
                tasks.append(self.scheduler_task)
            try:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception) and not isinstance(
                        result, asyncio.CancelledError,
                    ):
                        logger.error("Agent component stopped with a failure; disposal follows")
            finally:
                self.scheduler_task = None
                self.app.state.agent_control_scheduler_task = None
                self.scheduler = None
                self._stop_event = None
                self._component_tasks.clear()
                for health in self.app.state.agent_control_health["components"].values():
                    health["status"] = "stopped"
                await self._close_resources()
                if self.database is not None:
                    database = self.database
                    self.database = None
                    await database.dispose()
