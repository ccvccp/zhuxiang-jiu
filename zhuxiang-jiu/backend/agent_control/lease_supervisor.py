"""Periodic renewal of task, notification, and environment ownership fences."""

import asyncio
import time
import contextlib


class LeaseSupervisor:
    def __init__(self, *, interval_seconds=15.0, on_lease_lost=None):
        if not isinstance(interval_seconds, (int, float)) or interval_seconds <= 0:
            raise ValueError("lease renewal interval must be positive")
        if on_lease_lost is not None and not callable(on_lease_lost):
            raise TypeError("lease-loss callback must be callable")
        self.interval_seconds = float(interval_seconds)
        self.on_lease_lost = on_lease_lost
        self._entries = []
        self._task = None
        self._stop = asyncio.Event()
        self.last_error = ""
        self.renewed_at = None

    def add(self, provider, lease):
        if not callable(getattr(provider, "renew", None)):
            raise TypeError("lease provider must expose an async renew method")
        self._entries.append((provider, lease))

    def _signal_lease_lost(self):
        if self.on_lease_lost is not None:
            # The durable last_error and post-thread ownership assertion remain
            # authoritative even if an optional cooperative callback fails.
            with contextlib.suppress(Exception):
                self.on_lease_lost()

    async def _renew_all(self):
        for provider, lease in tuple(self._entries):
            try:
                current = await provider.renew(lease)
                if current is False:
                    self.last_error = f"{type(provider).__name__} lease was lost"
                    self._signal_lease_lost()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Renewal failure is observable but must not kill other fences.
                self.last_error = f"{type(provider).__name__} lease renewal failed"
                self._signal_lease_lost()
        self.renewed_at = time.monotonic()

    async def _run(self):
        while not self._stop.is_set():
            await self._renew_all()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self.interval_seconds)

    async def start(self):
        if self._task is None or self._task.done():
            self._stop = asyncio.Event()
            self._task = asyncio.create_task(self._run())
        return self._task

    async def stop(self):
        if self._task is None:
            return
        self._stop.set()
        try:
            await self._task
        finally:
            self._task = None

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        await self.stop()
