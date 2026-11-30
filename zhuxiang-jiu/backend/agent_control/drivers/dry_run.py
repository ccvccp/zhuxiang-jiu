"""In-memory dry-run driver; it never opens processes, sockets, or files."""

import hashlib
from dataclasses import dataclass

from .base import ExecutionContext, StepEvidence


@dataclass(frozen=True)
class RecordedCall:
    step: object
    context: ExecutionContext

    @property
    def step_id(self):
        return self.step.step_id

    @property
    def plan_hash(self):
        return self.context.plan_hash


class DryRunDriver:
    """Record calls and return deterministic evidence without external mutation."""

    def __init__(self, fail_health=False, fail_rollback=False):
        self.fail_health = fail_health
        self.fail_rollback = fail_rollback
        self.execute_calls = []
        self.health_calls = []
        self.rollback_calls = []

    @staticmethod
    def _record_call(calls, step, context):
        calls.append(RecordedCall(step, context))

    @staticmethod
    def _evidence(step, context, result):
        digest = hashlib.sha256(
            f"{context.plan_hash}:{step.step_id}:{result}".encode(),
        ).hexdigest()
        return StepEvidence(
            step.step_id,
            result,
            "dry-run only; no external mutation",
            digest,
        )

    def execute(self, step, context):
        context.raise_if_lease_lost()
        self._record_call(self.execute_calls, step, context)
        return self._evidence(step, context, "passed")

    def health(self, step, context):
        context.raise_if_lease_lost()
        self._record_call(self.health_calls, step, context)
        return self._evidence(step, context, "failed" if self.fail_health else "passed")

    def rollback(self, step, context):
        context.raise_if_lease_lost()
        self._record_call(self.rollback_calls, step, context)
        return self._evidence(step, context, "failed" if self.fail_rollback else "passed")
