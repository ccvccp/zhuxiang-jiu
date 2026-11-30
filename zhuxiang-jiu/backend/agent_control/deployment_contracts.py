"""Immutable, side-effect-free deployment plan value objects.

A step identifier names a future driver-registry entry.  These contracts never
interpret a step as a shell command and never execute one.
"""

import copy
import hashlib
import json
import re
from dataclasses import asdict, dataclass


_ENVIRONMENT = re.compile(r"[a-z][a-z0-9-]{1,62}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_STEP_ID = re.compile(r"[a-z][a-z0-9_.-]{1,100}")
_DRIVER = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_COMMAND_DRIVERS = {"shell", "subprocess", "exec", "bash", "sh", "cmd", "powershell"}
_SENSITIVE_KEYS = {
    "secret", "secret_key", "password", "passwd", "pwd", "passphrase",
    "token", "auth_token", "access_token", "refresh_token", "session_token",
    "api_key", "apikey", "credential", "credentials", "authorization", "auth",
    "cookie", "private_key", "access_key", "access_key_id", "secret_access_key",
    "session", "session_key", "connection_string", "dsn",
}
_SENSITIVE_KEY_SUFFIXES = (
    "_password", "_passwd", "_pwd", "_passphrase", "_secret", "_secret_key",
    "_token", "_credential", "_credentials", "_api_key", "_private_key",
    "_access_key", "_connection_string", "_authorization", "_cookie", "_session",
    "_dsn",
)
_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_KEY_SEPARATORS = re.compile(r"[^A-Za-z0-9]+")
_INLINE_KEY = r"(?:api[ \t]+key|[A-Za-z][A-Za-z0-9_.-]*)"
_INLINE_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<key>{_INLINE_KEY})(?P<separator>[ \t]*[=:][ \t]*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|.*?)"
    rf"(?=[ \t]*(?:[,;&]|\r\n|\n|$)|[ \t]+{_INLINE_KEY}[ \t]*[=:])",
    re.IGNORECASE,
)
_URL_CREDENTIAL = re.compile(r"://[^/\s:@]+:[^/\s@]+@")


def _canonical(value) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _validate_arguments(arguments) -> None:
    try:
        _canonical(arguments)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("deployment step arguments must be finite JSON data") from None


def _normalized_key(key: str) -> str:
    key = _ACRONYM_BOUNDARY.sub(r"\1_\2", key.strip())
    key = _CAMEL_BOUNDARY.sub(r"\1_\2", key)
    return _KEY_SEPARATORS.sub("_", key).strip("_").lower()


def _sensitive_key(key: str) -> bool:
    normalized = _normalized_key(key)
    return normalized in _SENSITIVE_KEYS or normalized.endswith(_SENSITIVE_KEY_SUFFIXES)


def _redact_inline_assignment(match: re.Match) -> str:
    if not _sensitive_key(match.group("key")):
        return match.group(0)
    value = match.group("value")
    replacement = "[REDACTED]"
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        replacement = value[0] + replacement + value[-1]
    return match.group("key") + match.group("separator") + replacement


def _redact_text(value: str) -> str:
    value = _INLINE_ASSIGNMENT.sub(_redact_inline_assignment, value)
    return _URL_CREDENTIAL.sub("://[REDACTED]@", value)


def redact_value(value):
    """Recursively redact sensitive mapping keys and inline credentials."""
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if _sensitive_key(str(key)) else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


@dataclass(frozen=True)
class DeploymentStep:
    step_id: str
    driver: str
    arguments: dict
    reversible: bool
    safe_point: bool = True

    def __post_init__(self):
        if not isinstance(self.step_id, str) or not _STEP_ID.fullmatch(self.step_id):
            raise ValueError("step_id must be a registered step key")
        if not isinstance(self.driver, str) or not _DRIVER.fullmatch(self.driver) \
                or self.driver in _COMMAND_DRIVERS:
            raise ValueError("step driver must be a non-command registry key")
        if not isinstance(self.arguments, dict):
            raise ValueError("deployment step arguments must be a mapping")
        _validate_arguments(self.arguments)
        if type(self.reversible) is not bool or type(self.safe_point) is not bool:
            raise ValueError("step reversibility and safe_point must be booleans")
        # Detach the approved value from caller-owned nested containers.  Any later
        # in-place mutation still changes plan_hash and therefore fails closed.
        object.__setattr__(self, "arguments", copy.deepcopy(self.arguments))


@dataclass(frozen=True)
class DeploymentPlan:
    run_id: str
    environment: str
    merge_commit: str
    steps: tuple[DeploymentStep, ...]
    health_checks: tuple[DeploymentStep, ...]
    rollback_steps: tuple[DeploymentStep, ...]
    irreversible_steps: tuple[DeploymentStep, ...]
    expected_revision: int

    def __post_init__(self):
        if not isinstance(self.run_id, str) or not self.run_id or len(self.run_id) > 128:
            raise ValueError("a valid run is required")
        if not isinstance(self.environment, str) or not _ENVIRONMENT.fullmatch(self.environment):
            raise ValueError("a valid environment is required")
        if not isinstance(self.merge_commit, str) or not _COMMIT.fullmatch(self.merge_commit):
            raise ValueError("deployment requires a full lowercase merge commit")
        for field in ("steps", "health_checks", "rollback_steps", "irreversible_steps"):
            value = getattr(self, field)
            if not isinstance(value, tuple) or any(
                not isinstance(step, DeploymentStep) for step in value
            ):
                raise ValueError("deployment plan sections must contain deployment steps")
        if not self.steps or not self.health_checks:
            raise ValueError("deployment requires steps and health checks")
        if any(step.reversible for step in self.irreversible_steps):
            raise ValueError("irreversible steps cannot be marked reversible")
        if type(self.expected_revision) is not int or self.expected_revision < 1:
            raise ValueError("expected revision must be a positive integer")


def normalized_plan(plan: DeploymentPlan) -> dict:
    """Return the complete canonical-data representation covered by plan_hash."""
    if not isinstance(plan, DeploymentPlan):
        raise ValueError("a deployment plan is required")
    return asdict(plan)


def canonical_plan_json(plan: DeploymentPlan) -> str:
    return _canonical(normalized_plan(plan))


def redacted_plan(plan: DeploymentPlan) -> dict:
    return redact_value(normalized_plan(plan))


def plan_hash(plan: DeploymentPlan) -> str:
    return hashlib.sha256(canonical_plan_json(plan).encode("utf-8")).hexdigest()
