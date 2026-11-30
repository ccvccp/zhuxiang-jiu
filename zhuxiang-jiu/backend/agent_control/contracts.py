from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class ClaimHook(Protocol):
    async def before_attempt(self, session, task_row) -> None:
        ...


class TaskStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    LEASED = "leased"
    RUNNING = "running"
    RETRY_WAIT = "retry_wait"
    RECONCILING = "reconciling"
    BLOCKED = "blocked"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class RevisionView:
    task_id: UUID
    revision_id: UUID
    revision: int
    created: bool
