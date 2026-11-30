"""Default-off supervised worker loops.

No module-level worker is started. Task execution requires an explicit startup
adapter registry; the deployment consumer accepts only persisted dry-run requests.
"""

import asyncio

from sqlalchemy import text

from .claims import ClaimService
from .merge_reconciler import MergeReconciler
from .notifications import NotificationDispatcher


class _Loop:
    def __init__(self, interval_seconds=5):
        self.interval_seconds = interval_seconds
        self.accepting_new_claims = True

    async def run(self):
        while self.accepting_new_claims:
            await self.run_once()
            await asyncio.sleep(self.interval_seconds)


class TaskWorker(_Loop):
    def __init__(self, db, worker_id, capabilities, adapters=None, **kwargs):
        super().__init__(kwargs.get("interval_seconds", 5))
        self.db = db
        self.worker_id = worker_id
        self.capabilities = set(capabilities)
        self.adapters = adapters
        self.claims = ClaimService(db)

    async def run_once(self):
        # An absent registry is a closed execution boundary, not a mock executor.
        if self.adapters is None or not self.capabilities:
            return False
        lease = await self.claims.claim(self.worker_id, self.capabilities)
        if lease is None:
            return False
        adapter = self.adapters.get(lease.input_payload.get("task_type", "develop"))
        if adapter is None:
            await self.claims.fail(lease, "no startup adapter registered", False)
            return False
        await adapter.run(lease)
        return True


class NotificationWorker(_Loop):
    def __init__(self, db, senders, **kwargs):
        super().__init__(kwargs.get("interval_seconds", 5))
        self.dispatcher = NotificationDispatcher(db, senders)

    async def run_once(self):
        return await self.dispatcher.dispatch_batch()


class MergeReconciliationWorker(_Loop):
    def __init__(self, db, github, **kwargs):
        super().__init__(kwargs.get("interval_seconds", 10))
        self.db = db
        self.reconciler = MergeReconciler(db, github)

    async def run_once(self):
        async with self.db.session() as session:
            ids = (await session.execute(text("""
                SELECT id FROM merge_operations WHERE status='reconciling'
                ORDER BY requested_at LIMIT 20
            """))).scalars().all()
        for operation_id in ids:
            await self.reconciler.reconcile(operation_id)
        return len(ids)


class DryRunDeploymentConsumer(_Loop):
    def __init__(self, db, handler=None, **kwargs):
        super().__init__(kwargs.get("interval_seconds", 5))
        self.db = db
        self.handler = handler

    async def run_once(self):
        async with self.db.session() as session:
            request = (await session.execute(text("""
                UPDATE deployment_execution_requests SET status='running'
                WHERE id=(
                  SELECT id FROM deployment_execution_requests
                  WHERE status='pending' AND dry_run=true AND production=false
                  ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1
                ) RETURNING id,approval_id
            """))).mappings().one_or_none()
        if request is None:
            return False
        if self.handler is None:
            status, result = "blocked", {"reason": "dry-run driver registry unavailable"}
        else:
            # The handler is a startup-injected dry-run executor, never a shell.
            result = await self.handler(request["approval_id"], dry_run=True)
            status = "validated" if getattr(result, "status", "") == "validated" else "blocked"
            result = {"status": getattr(result, "status", "blocked")}
        async with self.db.session() as session:
            await session.execute(text("""
                UPDATE deployment_execution_requests
                SET status=:status,result_json=CAST(:result AS jsonb),completed_at=now()
                WHERE id=:id AND status='running'
            """), {
                "id": request["id"], "status": status,
                "result": __import__("json").dumps(result),
            })
        return True


async def main(
    *,
    settings_factory=None,
    database_factory=None,
    worker_dependencies_factory=None,
    task_worker_factory=None,
    stop_event=None,
):
    from types import SimpleNamespace

    from .config import ControlSettings
    from .db import Database
    from .lifespan import AgentControlLifecycle, _default_worker_dependencies

    settings = (settings_factory or ControlSettings.from_env)()
    stopped = stop_event or asyncio.Event()
    if not settings.worker_enabled:
        await stopped.wait()
        return

    # Compose and the main application share the same fail-closed composition root.
    app = SimpleNamespace(state=SimpleNamespace())
    lifecycle = AgentControlLifecycle(
        app,
        settings_factory=lambda: settings,
        database_factory=database_factory or Database,
        worker_dependencies_factory=(
            worker_dependencies_factory or _default_worker_dependencies
        ),
        task_worker_factory=task_worker_factory or TaskWorker,
        start_workers=True,
    )
    await lifecycle.start()
    try:
        await stopped.wait()
    finally:
        await lifecycle.stop()


if __name__ == "__main__":
    asyncio.run(main())
