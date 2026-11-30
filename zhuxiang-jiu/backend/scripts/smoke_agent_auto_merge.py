"""Fail-closed CLI for an explicitly authorized isolated auto-merge smoke PR.

The current delivery exercises shadow mode only. Enforced mode is an external
acceptance step requiring a user-selected isolated repository and per-PR approval.
"""

import argparse
import asyncio
import json
import os
import re
from uuid import UUID

from sqlalchemy import text

from agent_control.claims import Lease
from agent_control.config import ControlSettings
from agent_control.db import Database
from agent_control.github_client import GitHubClient
from agent_control.merge_service import MergeService


_FORMAL_REPOSITORY = "ccvccp/zhuxiang-jiu"
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_STATUSES = {"shadow", "merged", "reconciling", "blocked", "failed"}


def _positive_integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _cli_positive_integer(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def parse_allowlist(value):
    """Normalize comma-separated entries without broadening repository identity."""
    if not isinstance(value, str):
        return ()
    return tuple(sorted({item.strip() for item in value.split(",") if item.strip()}))


def validate_smoke_target(repository, confirmation, allowlist, mode="enforced"):
    # This guard intentionally precedes every other check and is case-insensitive.
    if not isinstance(repository, str) or repository.casefold() == _FORMAL_REPOSITORY:
        raise ValueError("formal repository is forbidden regardless of allowlist or confirmation")
    if _REPOSITORY.fullmatch(repository) is None:
        raise ValueError("smoke repository must be OWNER/REPO")
    if mode not in {"shadow", "enforced"}:
        raise ValueError("mode must be shadow or enforced")
    normalized = parse_allowlist(",".join(allowlist))
    if normalized != (repository,):
        raise ValueError("smoke repository must be the only normalized allowlist entry")
    if mode == "enforced" and confirmation != "MERGE TEST PR IN " + repository:
        raise ValueError("confirmation does not match the exact test repository")


async def verify_repository_metadata(github, repository, expected_repository_id):
    """Use the existing client's read-only JSON path and fail closed on identity."""
    if not _positive_integer(expected_repository_id):
        raise ValueError("repository metadata expected ID must be a positive integer")
    metadata = await github._get_json(f"/repos/{repository}")
    if (
        not isinstance(metadata, dict)
        or metadata.get("full_name") != repository
        or not _positive_integer(metadata.get("id"))
        or metadata["id"] != expected_repository_id
    ):
        raise ValueError("repository metadata name or ID does not match the smoke target")


async def load_active_lease(db, repository_id, pull_request, lease_token):
    """Load public attempt facts from DB; the worker supplies its private token."""
    if not isinstance(lease_token, str) or not lease_token:
        raise ValueError("active worker lease credential is required")
    if not _positive_integer(repository_id) or not _positive_integer(pull_request):
        raise ValueError("bound active lease is unavailable")
    async with db.session() as session:
        row = (await session.execute(text("""
            SELECT a.id attempt_id,a.fencing_token,t.id task_id,r.id revision_id,
              r.revision,r.input_json,b.head_sha
            FROM pull_request_bindings b
            JOIN tasks t ON t.id=b.task_id
              AND t.repository_id=b.repository_id
              AND t.current_revision_id=b.revision_id
            JOIN task_revisions r ON r.id=b.revision_id AND r.task_id=t.id
            JOIN task_attempts a ON a.id=t.current_attempt_id
              AND a.task_id=t.id AND a.revision_id=b.revision_id
            WHERE b.repository_id=:repository_id AND b.pull_request=:pull_request
              AND a.status IN ('leased','running') AND a.lease_expires_at>now()
        """), {
            "repository_id": repository_id,
            "pull_request": pull_request,
        })).mappings().one_or_none()
    if row is None:
        raise ValueError("exactly bound active lease is unavailable")
    lease = Lease(
        attempt_id=row["attempt_id"],
        task_id=row["task_id"],
        revision_id=row["revision_id"],
        revision=row["revision"],
        fencing_token=row["fencing_token"],
        lease_token=lease_token,
        input_payload=row["input_json"],
    )
    # MergeService._load_local and _begin_operation still call ClaimService._own.
    # The token hash, current attempt/revision, fencing and expiry are verified there.
    return lease, row["head_sha"]


async def run_smoke(
    db, github, *, repository, expected_repository_id, pull_request, mode,
    confirmation, allowlist, lease_token,
):
    validate_smoke_target(repository, confirmation, allowlist, mode)
    await verify_repository_metadata(github, repository, expected_repository_id)
    lease, head_sha = await load_active_lease(
        db, expected_repository_id, pull_request, lease_token,
    )
    return await MergeService(db, github, mode=mode).decide_and_execute(
        lease, repository, pull_request, head_sha,
    )


def _decision_id(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _payload(repository, pull_request, decision_id, status, commit):
    safe_repository = (
        repository
        if isinstance(repository, str) and _REPOSITORY.fullmatch(repository)
        else ""
    )
    return {
        "repository": safe_repository,
        "pull_request": pull_request,
        "decision_id": _decision_id(decision_id),
        "status": status if status in _STATUSES else "failed",
        "commit": commit if isinstance(commit, str) and _COMMIT.fullmatch(commit) else "",
    }


def format_record(repository, pull_request, record):
    status = record.operation_status
    commit = record.merge_commit
    if status == "merged" and not (
        isinstance(commit, str) and _COMMIT.fullmatch(commit)
    ):
        status = "reconciling"
        commit = ""
    return _payload(repository, pull_request, record.decision_id, status, commit)


def format_error(repository, pull_request):
    return _payload(repository, pull_request, None, "blocked", "")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Run a bound isolated-repository auto-merge smoke decision.",
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--expected-repository-id", required=True, type=_cli_positive_integer)
    parser.add_argument("--pull-request", required=True, type=_cli_positive_integer)
    parser.add_argument("--mode", choices=("shadow", "enforced"), default="shadow")
    parser.add_argument("--confirmation", default="")
    return parser


async def _run_from_env(args, allowlist):
    settings = ControlSettings.from_env()
    db = Database(settings)
    try:
        token = os.environ.get("AGENT_GITHUB_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")
        async with GitHubClient(token=token) as github:
            return await run_smoke(
                db, github,
                repository=args.repository,
                expected_repository_id=args.expected_repository_id,
                pull_request=args.pull_request,
                mode=args.mode,
                confirmation=args.confirmation,
                allowlist=allowlist,
                lease_token=os.environ.get("AGENT_AUTO_MERGE_LEASE_TOKEN", ""),
            )
    finally:
        await db.dispose()


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        allowlist = parse_allowlist(os.environ.get("AGENT_AUTO_MERGE_REPOSITORIES", ""))
        validate_smoke_target(args.repository, args.confirmation, allowlist, args.mode)
        record = asyncio.run(_run_from_env(args, allowlist))
        payload = format_record(args.repository, args.pull_request, record)
        merged_commit_verified = (
            record.operation_status == "merged"
            and isinstance(record.merge_commit, str)
            and _COMMIT.fullmatch(record.merge_commit) is not None
        )
        exit_code = 0 if record.operation_status == "shadow" or merged_commit_verified else 1
    except Exception:
        # Never expose credentials, DSNs, API payloads, SQL or raw exception text.
        payload = format_error(args.repository, args.pull_request)
        exit_code = 2
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
