"""Read-only, fail-closed readiness evidence for Agent Control rollout."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, UTC
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url

from agent_control.audit import verify_chain
from agent_control.config import ControlSettings
from agent_control.db import Database
from scripts.verify_agent_backfill import verify_backfill
import contextlib


EXPECTED_ALEMBIC_HEAD = "20261129_10"
DEFAULT_OUTPUT_ROOT = Path(__file__).resolve().parents[2] / "output" / "zhuchuang"
MAX_BACKUP_EVIDENCE_AGE_SECONDS = 7 * 24 * 60 * 60
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


@dataclass(frozen=True)
class ReadinessReport:
    ready: bool
    blockers: tuple[str, ...]
    facts: dict = field(default_factory=dict, compare=False)


def _public_facts(facts):
    public = {}
    boolean_keys = (
        "database", "migration_head", "audit_chain", "required_ci", "backup_drill",
        "service_account", "scheduler_enabled", "production_enabled", "redis_available",
    )
    integer_keys = ("backfill_differences", "backfill_source_runs", "audit_event_count")
    for key in boolean_keys:
        if key in facts:
            value = facts[key]
            public[key] = value if type(value) is bool else None
    for key in integer_keys:
        if key in facts:
            value = facts[key]
            public[key] = value if type(value) is int and value >= 0 else None
    if "auto_merge_mode" in facts:
        value = facts["auto_merge_mode"]
        public["auto_merge_mode"] = value if value in {"off", "shadow", "enforced"} else "invalid"
    if "cache_mode" in facts:
        public["cache_mode"] = "redis" if facts["cache_mode"] == "redis" else "degraded"
    if "alembic_current" in facts:
        value = facts["alembic_current"]
        public["alembic_current"] = (
            value if isinstance(value, str) and re.fullmatch(r"[0-9A-Za-z_-]{1,64}", value)
            else "unknown"
        )
    return public


def evaluate_readiness(facts) -> ReadinessReport:
    """Evaluate fixed facts; every production-mandatory fact must be present."""
    blockers = []
    for key in ("database", "migration_head", "audit_chain"):
        if facts.get(key) is not True:
            blockers.append(key)
    audit_event_count = facts.get("audit_event_count")
    if type(audit_event_count) is not int or audit_event_count <= 0:
        blockers.append("audit_event_count")
    differences = facts.get("backfill_differences")
    if type(differences) is not int or differences != 0:
        blockers.append("backfill_differences")
    source_runs = facts.get("backfill_source_runs")
    if type(source_runs) is not int or source_runs <= 0:
        blockers.append("backfill_source_empty")
    for key in ("required_ci", "backup_drill"):
        if facts.get(key) is not True:
            blockers.append(key)
    if facts.get("service_account") is not True:
        blockers.append("service_account")
    if facts.get("scheduler_enabled") is not False:
        blockers.append("scheduler_enabled_unsafe")
    auto_merge_mode = facts.get("auto_merge_mode")
    if auto_merge_mode != "off":
        blockers.append("auto_merge_mode_unsafe")
    production_enabled = facts.get("production_enabled")
    if production_enabled is not False:
        blockers.append("production_enabled_unsafe")
    if production_enabled is True and auto_merge_mode == "off":
        blockers.append("production_requires_auditable_control_plane")
    return ReadinessReport(not blockers, tuple(blockers), _public_facts(facts))


def _environment_flag(environ, name):
    value = environ.get(name, "false").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def _public_all_checks_pass(repository, number):
    """Conservative public fallback: every check on the current PR head must pass."""
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        return False
    base_url = f"https://api.github.com/repos/{repository}"
    try:
        def get_json(url):
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "agent-control-readiness",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))

        pull_request = get_json(f"{base_url}/pulls/{number}")
        head_sha = pull_request.get("head", {}).get("sha", "")
        if re.fullmatch(r"[0-9a-f]{40}", head_sha) is None:
            return False
        document = get_json(f"{base_url}/commits/{head_sha}/check-runs?per_page=100")
        runs = document.get("check_runs")
        total_count = document.get("total_count")
        if not isinstance(runs, list) or not runs or total_count != len(runs):
            return False
        return all(
            run.get("status") == "completed"
            and run.get("conclusion") in {"success", "neutral", "skipped"}
            for run in runs
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def check_required_ci(environ=None) -> bool:
    """Prefer gh required checks; unauthenticated fallback requires all checks green."""
    environ = os.environ if environ is None else environ
    executable = shutil.which("gh")
    repository = environ.get("AGENT_CONTROL_CI_REPOSITORY", "ccvccp/zhuxiang-jiu")
    raw_prs = environ.get("AGENT_CONTROL_CI_PRS", "7")
    try:
        pull_requests = [int(item.strip()) for item in raw_prs.split(",") if item.strip()]
    except ValueError:
        return False
    if not pull_requests or any(number <= 0 for number in pull_requests):
        return False
    for number in pull_requests:
        completed = None
        if executable:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                completed = subprocess.run(
                    [executable, "pr", "checks", str(number), "--repo", repository, "--required"],
                    capture_output=True, text=True, check=False, timeout=45,
                )
        if completed is not None and completed.returncode == 0:
            continue
        if not _public_all_checks_pass(repository, number):
            return False
    return True


def check_redis(environ=None) -> bool:
    """Probe cache only. A false result never substitutes for database health."""
    environ = os.environ if environ is None else environ
    url = environ.get("REDIS_URL", "").strip()
    if not url:
        return False
    try:
        import redis
        client = redis.Redis.from_url(
            url, socket_connect_timeout=1, socket_timeout=1, health_check_interval=0,
        )
        try:
            return client.ping() is True
        finally:
            client.close()
    except Exception:
        return False


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _valid_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def backup_evidence_valid(report_path, database_url, now=None) -> bool:
    """Bind a passed drill to its current source, backup bytes and manifest."""
    if not report_path or not database_url:
        return False
    try:
        source = make_url(database_url)
        report_path = Path(report_path).resolve()
        document = json.loads(report_path.read_text(encoding="utf-8"))
        if document.get("status") != "passed" or document.get("differences") != []:
            return False
        if document.get("alembic_versions") != [EXPECTED_ALEMBIC_HEAD]:
            return False
        if document.get("audit_chain_valid") is not True:
            return False
        if type(document.get("audit_event_count")) is not int or document["audit_event_count"] <= 0:
            return False
        if document.get("scratch_retained") is not True:
            return False
        if not all(_valid_hash(document.get(key)) for key in (
            "backup_sha256", "audit_hash", "run_hash", "artifact_hash",
            "owner_hash", "privilege_hash", "role_membership_hash", "default_acl_hash",
        )):
            return False
        verified_at = datetime.fromisoformat(document["verified_at"].replace("Z", "+00:00"))
        current = now or datetime.now(UTC)
        if verified_at.tzinfo is None:
            return False
        age = (current - verified_at.astimezone(UTC)).total_seconds()
        if age < -300 or age > MAX_BACKUP_EVIDENCE_AGE_SECONDS:
            return False

        backup_name = document.get("backup_file", "")
        manifest_name = document.get("manifest_file", "")
        if Path(backup_name).name != backup_name or Path(manifest_name).name != manifest_name:
            return False
        backup_path = report_path.parent / backup_name
        manifest_path = report_path.parent / manifest_name
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not backup_path.is_file() or backup_path.stat().st_size == 0:
            return False
        if manifest.get("format") != "custom" or manifest.get("backup_file") != backup_name:
            return False
        if manifest.get("size_bytes") != backup_path.stat().st_size:
            return False
        if manifest.get("sha256") != document["backup_sha256"]:
            return False
        if _sha256(backup_path) != document["backup_sha256"]:
            return False
        expected_identity = (
            source.host or "", source.port or 5432, source.database, source.username or "",
        )
        actual_identity = (
            manifest.get("source_host"), manifest.get("source_port"),
            manifest.get("source_database"), manifest.get("source_user"),
        )
        return actual_identity == expected_identity
    except Exception:
        # Invalid URLs, evidence and filesystem races are all unknown facts.
        return False


_CONTROL_TABLES = (
    # Readiness itself must read migration metadata as part of the control plane.
    "alembic_version", "runs", "tasks", "task_revisions", "task_dependencies", "task_attempts",
    "schedules", "schedule_runs", "scheduler_leases", "artifacts", "audit_events",
    "notification_outbox", "role_grants", "reauth_tickets", "quota_accounts",
    "quota_reservations", "github_events", "notification_subscriptions",
    "notification_deliveries", "notification_inbox", "control_requests", "policies",
    "pull_request_bindings", "merge_decisions", "merge_operations", "emergency_stops",
    "deployment_plans", "deployment_approvals", "deployment_attempts",
    "environment_locks", "deployment_step_evidence", "backfill_run_index",
    "merge_gate_facts", "external_call_fences", "deployment_execution_requests",
)
_CONTROL_TABLES_SQL = ",".join(f"'{name}'" for name in _CONTROL_TABLES)


async def _service_account_valid(session, role_name):
    """Check recursive role power and explicit control-plane object scope."""
    role = (await session.execute(text("""
        SELECT rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication
        FROM pg_roles WHERE rolname=:role_name
    """), {"role_name": role_name})).mappings().one_or_none()
    if not role or any(role.values()):
        return False
    inherited_broad = (await session.execute(text("""
        SELECT pg_has_role(:role_name,'pg_read_all_data','USAGE')
            OR pg_has_role(:role_name,'pg_write_all_data','USAGE')
            OR pg_has_role(:role_name,'pg_monitor','USAGE')
    """), {"role_name": role_name})).scalar_one()
    audit_mutable = (await session.execute(text("""
        SELECT (
              has_table_privilege(:role_name,'audit_events','UPDATE')
              OR has_any_column_privilege(:role_name,'audit_events','UPDATE')
            )
            OR has_table_privilege(:role_name,'audit_events','DELETE')
            OR has_table_privilege(:role_name,'audit_events','TRUNCATE')
    """), {"role_name": role_name})).scalar_one()
    unexpected_object = (await session.execute(text(f"""
        SELECT EXISTS(
          SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema')
            AND (
              (
                c.relkind IN ('r','p','v','m','f')
                AND (n.nspname<>'public' OR c.relname NOT IN ({_CONTROL_TABLES_SQL}))
                AND (
                  (
                    has_table_privilege(:role_name,c.oid,'SELECT')
                    OR has_any_column_privilege(:role_name,c.oid,'SELECT')
                  ) OR (
                    has_table_privilege(:role_name,c.oid,'INSERT')
                    OR has_any_column_privilege(:role_name,c.oid,'INSERT')
                  ) OR (
                    has_table_privilege(:role_name,c.oid,'UPDATE')
                    OR has_any_column_privilege(:role_name,c.oid,'UPDATE')
                  )
                  OR has_table_privilege(:role_name,c.oid,'DELETE')
                  OR has_table_privilege(:role_name,c.oid,'TRUNCATE')
                  OR (
                    has_table_privilege(:role_name,c.oid,'REFERENCES')
                    OR has_any_column_privilege(:role_name,c.oid,'REFERENCES')
                  )
                  OR has_table_privilege(:role_name,c.oid,'TRIGGER')
                )
              ) OR (
                c.relkind='S'
                AND (
                  n.nspname<>'public'
                  OR c.relname NOT IN ('agent_fencing_seq','audit_events_sequence_seq')
                )
                AND (
                  has_sequence_privilege(:role_name,c.oid,'USAGE')
                  OR has_sequence_privilege(:role_name,c.oid,'SELECT')
                  OR has_sequence_privilege(:role_name,c.oid,'UPDATE')
                )
              )
            )
        )
    """), {"role_name": role_name})).scalar_one()
    return not inherited_broad and not audit_mutable and not unexpected_object


async def _database_facts(database):
    facts = {
        "database": False,
        "migration_head": False,
        "audit_chain": False,
        "service_account": False,
        "alembic_current": "unknown",
        "audit_event_count": 0,
    }
    try:
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
            facts["database"] = True
            versions = (await session.execute(text(
                "SELECT version_num FROM alembic_version ORDER BY version_num"
            ))).scalars().all()
            facts["alembic_current"] = ",".join(versions) if versions else "unknown"
            facts["migration_head"] = list(versions) == [EXPECTED_ALEMBIC_HEAD]
            audit_count = (await session.execute(text(
                "SELECT count(*) FROM audit_events"
            ))).scalar_one()
            facts["audit_event_count"] = audit_count
            facts["audit_chain"] = audit_count > 0 and await verify_chain(session)
            role_name = (await session.execute(text("SELECT current_user"))).scalar_one()
            facts["service_account"] = await _service_account_valid(session, role_name)
    except Exception:
        return facts
    return facts


async def readiness(
    output_root=None,
    backup_report=None,
    database_url=None,
    environ=None,
    database_factory=Database,
    backfill_verifier=verify_backfill,
    ci_checker=check_required_ci,
    redis_checker=check_redis,
) -> ReadinessReport:
    """Collect real probes without printing DSNs, tokens or backend error strings."""
    environ = dict(os.environ if environ is None else environ)
    database_url = environ.get("AGENT_CONTROL_DATABASE_URL", "") if database_url is None else database_url
    output_root = output_root or environ.get("AGENT_CONTROL_BACKFILL_OUTPUT_ROOT") or DEFAULT_OUTPUT_ROOT
    backup_report = backup_report or environ.get("AGENT_CONTROL_BACKUP_RESTORE_REPORT")

    facts = {
        "database": False,
        "migration_head": False,
        "audit_chain": False,
        "service_account": False,
        "alembic_current": "unknown",
        "audit_event_count": 0,
        "backfill_differences": None,
        "backfill_source_runs": 0,
        "required_ci": False,
        "backup_drill": False,
        "scheduler_enabled": _environment_flag(environ, "AGENT_SCHEDULER_ENABLED"),
        "auto_merge_mode": environ.get("AGENT_AUTO_MERGE_MODE", "off").strip().lower(),
        "production_enabled": _environment_flag(environ, "AGENT_PRODUCTION_EXECUTION_ENABLED"),
        "redis_available": False,
        "cache_mode": "degraded",
    }
    with contextlib.suppress(Exception):
        facts["required_ci"] = ci_checker(environ) is True
    try:
        facts["redis_available"] = redis_checker(environ) is True
        facts["cache_mode"] = "redis" if facts["redis_available"] else "degraded"
    except Exception:
        pass
    facts["backup_drill"] = backup_evidence_valid(backup_report, database_url)

    database = None
    if database_url:
        try:
            database = database_factory(ControlSettings(True, False, database_url))
            facts.update(await _database_facts(database))
        except Exception:
            pass
        finally:
            if database is not None:
                with contextlib.suppress(Exception):
                    await database.dispose()
        if facts["database"]:
            try:
                verification = await backfill_verifier(output_root, database_url)
                facts["backfill_source_runs"] = verification.source_runs
                facts["backfill_differences"] = len(verification.differences)
            except Exception:
                pass
    return evaluate_readiness(facts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root")
    parser.add_argument("--backup-report")
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(readiness(
            output_root=args.output_root, backup_report=args.backup_report,
        ))
    except Exception:
        print(json.dumps({
            "status": "blocked", "ready": False,
            "blockers": ["readiness_probe_failed"], "facts": {},
        }))
        return 2
    print(json.dumps({
        "status": "ready" if report.ready else "blocked", **asdict(report),
    }, ensure_ascii=False))
    return 0 if report.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
