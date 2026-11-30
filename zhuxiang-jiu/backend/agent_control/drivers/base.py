"""Side-effect-free contracts for explicitly registered deployment drivers."""

import threading
from dataclasses import dataclass, field
from typing import Protocol

from ..deployment_contracts import DeploymentStep


class LeaseLost(RuntimeError):
    """A cooperative driver must stop before its next side effect."""


@dataclass(frozen=True)
class ExecutionContext:
    """Public authorization identity plus a thread-safe cooperative stop signal."""

    run_id: str
    environment: str
    merge_commit: str
    plan_hash: str
    fencing_token: int
    lease_lost: threading.Event = field(
        default_factory=threading.Event, compare=False, repr=False,
    )

    def raise_if_lease_lost(self):
        if self.lease_lost.is_set():
            raise LeaseLost("environment lease was lost; cooperative stop requested")


@dataclass(frozen=True)
class StepEvidence:
    step_id: str
    result: str
    output_summary: str
    evidence_hash: str


class DeploymentDriver(Protocol):
    def execute(self, step: DeploymentStep, context: ExecutionContext) -> StepEvidence: ...

    def health(self, step: DeploymentStep, context: ExecutionContext) -> StepEvidence: ...

    def rollback(self, step: DeploymentStep, context: ExecutionContext) -> StepEvidence: ...
