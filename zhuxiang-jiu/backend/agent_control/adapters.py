"""Immutable startup adapter registry and least-privilege worker inputs."""

from types import MappingProxyType


class AdapterRegistry:
    def __init__(self, adapters):
        self._adapters = MappingProxyType(dict(adapters))

    @property
    def names(self):
        return tuple(sorted(self._adapters))

    def get(self, name):
        return self._adapters.get(name)

    def __getitem__(self, name):
        return self._adapters[name]


class LeaseGitHubInput:
    """Serialize only reviewed fields; never expose lease tokens or task JSON."""

    @staticmethod
    def from_lease(lease):
        payload = lease.input_payload
        if not isinstance(payload, dict):
            raise ValueError("lease GitHub input must be a mapping")
        required = {"repository", "pull_request", "head_sha"}
        if not required.issubset(payload):
            raise ValueError("lease GitHub input is incomplete")
        return {
            "repository": payload["repository"],
            "pull_request": payload["pull_request"],
            "head_sha": payload["head_sha"],
            "attempt_id": lease.attempt_id,
            "task_id": lease.task_id,
            "revision_id": lease.revision_id,
            "revision": lease.revision,
            "fencing_token": lease.fencing_token,
        }
