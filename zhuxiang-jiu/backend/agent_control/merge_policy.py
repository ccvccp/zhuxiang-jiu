import fnmatch
import hashlib
import json
import re
from dataclasses import asdict, dataclass


DEFAULT_REDLINE_GLOBS = (
    ".github/workflows/**",
    "**/.github/workflows/**",
    ".github/CODEOWNERS",
    "**/.github/CODEOWNERS",
    "CODEOWNERS",
    "**/.gitlab-ci.yml",
    "**/Jenkinsfile",
    "**/*auth*",
    "**/*payment*",
    "**/*billing*",
    "**/*checkout*",
    "**/*permission*",
    "**/*rbac*",
    "**/iam/**",
    "**/migrations/**",
    "**/alembic/versions/**",
    "**/db/migrate/**",
    "**/*deploy*",
    "**/deployment/**",
    "**/k8s/**",
    "**/helm/**",
    "**/production/**",
    "**/settings/production.*",
    "**/config/production/**",
    "**/config/production.*",
    "**/config/prod.*",
    "**/prod.config.*",
    "**/.env.production",
    "**/.env.production.*",
    "**/docker-compose*.yml",
    "**/docker-compose*.yaml",
    "agent_control/merge_policy.py",
    "**/agent_control/merge_policy.py",
)


@dataclass(frozen=True)
class MergePolicy:
    version: str
    repository: str
    mode: str = "off"
    allowed_base: str = "main"
    merge_method: str = "squash"
    required_checks: tuple[str, ...] = ()
    redline_globs: tuple[str, ...] = DEFAULT_REDLINE_GLOBS


@dataclass(frozen=True)
class PullRequestSnapshot:
    repository: str
    repository_id: int
    number: int
    run_id: str
    task_id: str
    revision: int
    head_sha: str
    base_ref: str
    base_repository: str
    state: str
    merged: bool
    author: str
    approved_reviewers: tuple[str, ...]
    changes_requested_reviewers: tuple[str, ...]
    unresolved_blocking_reviews: int
    checks: dict
    branch_protected: bool
    required_checks_from_github: tuple[str, ...]
    document_source_hash: str
    reviewed_source_hash: str
    review_blockers: tuple[str, ...]
    changed_files: tuple[str, ...]
    secret_scan: str
    quota_ok: bool
    audit_ok: bool
    service_account_valid: bool
    lease_valid: bool
    # The persisted PR binding must exactly match the current execution facts.
    bound_run_id: str
    bound_task_id: str
    bound_revision: int
    bound_head_sha: str
    base_sha: str
    bound_base_sha: str
    requested_merge_method: str


@dataclass(frozen=True)
class Decision:
    eligible: bool
    blockers: tuple[str, ...]
    input_hash: str


def _nonempty_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _positive_integer(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _valid_sha(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _unsupported_json_value(value):
    value_type = type(value)
    return {"unsupported_type": f"{value_type.__module__}.{value_type.__qualname__}"}


def _check_names(value):
    if not isinstance(value, (tuple, list, set, frozenset)):
        return None
    if not all(_nonempty_text(item) for item in value):
        return None
    return set(value)


def _normalized_path(path: str) -> str:
    normalized = path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return re.sub(r"/{2,}", "/", normalized).lower()


def _matches_redline(path, pattern) -> bool:
    if not isinstance(path, str) or not isinstance(pattern, str):
        return False
    normalized_path = _normalized_path(path)
    normalized_pattern = _normalized_path(pattern)
    candidates = {normalized_pattern}
    # A leading **/ also covers the same directory shape at repository root.
    while normalized_pattern.startswith("**/"):
        normalized_pattern = normalized_pattern[3:]
        candidates.add(normalized_pattern)
    return any(fnmatch.fnmatchcase(normalized_path, item) for item in candidates)


def evaluate(policy: MergePolicy, snapshot: PullRequestSnapshot) -> Decision:
    blockers = []
    if policy.mode not in {"shadow", "enforced"}:
        blockers.append("policy_disabled")
    if (
        not _nonempty_text(policy.version)
        or not _nonempty_text(policy.repository)
        or policy.merge_method not in {"squash", "merge", "rebase"}
    ):
        blockers.append("invalid_policy")
    if snapshot.repository != policy.repository or snapshot.base_repository != policy.repository:
        blockers.append("repository_mismatch")
    if not _positive_integer(snapshot.repository_id) or not _positive_integer(snapshot.number):
        blockers.append("invalid_pull_request")
    if snapshot.base_ref != policy.allowed_base or snapshot.state != "open" or snapshot.merged:
        blockers.append("invalid_base_or_state")
    if snapshot.requested_merge_method != policy.merge_method:
        blockers.append("merge_method_mismatch")

    head_valid = _valid_sha(snapshot.head_sha)
    bound_head_valid = _valid_sha(snapshot.bound_head_sha)
    if not head_valid or not bound_head_valid:
        blockers.append("invalid_head_sha")
    elif snapshot.head_sha != snapshot.bound_head_sha:
        blockers.append("head_binding_mismatch")

    base_valid = _valid_sha(snapshot.base_sha)
    bound_base_valid = _valid_sha(snapshot.bound_base_sha)
    if not base_valid or not bound_base_valid:
        blockers.append("invalid_base_sha")
    elif snapshot.base_sha != snapshot.bound_base_sha:
        blockers.append("base_binding_mismatch")

    current_binding_valid = (
        _nonempty_text(snapshot.run_id)
        and _nonempty_text(snapshot.task_id)
        and _positive_integer(snapshot.revision)
    )
    persisted_binding_valid = (
        _nonempty_text(snapshot.bound_run_id)
        and _nonempty_text(snapshot.bound_task_id)
        and _positive_integer(snapshot.bound_revision)
    )
    if not current_binding_valid or not persisted_binding_valid:
        blockers.append("invalid_run_binding")
    elif (
        snapshot.run_id != snapshot.bound_run_id
        or snapshot.task_id != snapshot.bound_task_id
        or snapshot.revision != snapshot.bound_revision
    ):
        blockers.append("run_binding_mismatch")

    if snapshot.branch_protected is not True:
        blockers.append("branch_not_protected")
    local_required = _check_names(policy.required_checks)
    github_required = _check_names(snapshot.required_checks_from_github)
    if local_required is None or github_required is None:
        blockers.append("required_checks_not_green")
        required = set()
    else:
        required = local_required.union(github_required)
    if (
        not required
        or not isinstance(snapshot.checks, dict)
        or any(snapshot.checks.get(name) != "success" for name in required)
    ):
        blockers.append("required_checks_not_green")

    approved = snapshot.approved_reviewers
    changes_requested = snapshot.changes_requested_reviewers
    reviewer_collections_valid = (
        isinstance(approved, (tuple, list))
        and isinstance(changes_requested, (tuple, list))
    )
    approved_valid = reviewer_collections_valid and all(
        isinstance(item, str) and bool(item.strip()) for item in approved
    )
    changes_requested_valid = reviewer_collections_valid and all(
        isinstance(item, str) and bool(item.strip()) for item in changes_requested
    )
    author = snapshot.author.strip() if isinstance(snapshot.author, str) else ""
    independent = (
        {item.strip() for item in approved} - {author}
        if approved_valid else set()
    )
    unresolved = snapshot.unresolved_blocking_reviews
    if (
        not author
        or not reviewer_collections_valid
        or not approved_valid
        or not changes_requested_valid
        or not independent
        or bool(changes_requested)
        or not isinstance(unresolved, int)
        or isinstance(unresolved, bool)
        or unresolved != 0
    ):
        blockers.append("independent_review_blocked")
    if (
        snapshot.review_blockers
        or not _nonempty_text(snapshot.document_source_hash)
        or not _nonempty_text(snapshot.reviewed_source_hash)
        or snapshot.document_source_hash != snapshot.reviewed_source_hash
    ):
        blockers.append("document_review_stale")
    if any(
        _matches_redline(path, pattern)
        for path in snapshot.changed_files
        for pattern in policy.redline_globs
    ):
        blockers.append("redline_path")
    for field in ("secret_scan", "quota_ok", "audit_ok", "service_account_valid", "lease_valid"):
        value = getattr(snapshot, field)
        expected = value == "passed" if field == "secret_scan" else value is True
        if not expected:
            blockers.append(field + "_failed")

    material = {"policy": asdict(policy), "snapshot": asdict(snapshot)}
    encoded = json.dumps(
        material,
        sort_keys=True,
        separators=(",", ":"),
        default=_unsupported_json_value,
    ).encode("utf-8")
    return Decision(
        not blockers,
        tuple(sorted(set(blockers))),
        hashlib.sha256(encoded).hexdigest(),
    )
