"""Restore a custom backup into one explicit empty loopback scratch database."""

import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, UTC
from pathlib import Path

import asyncpg

from scripts.backup_agent_control import (
    BackupError,
    _libpq_url,
    _parse_url,
    _process_environment,
    _sha256,
)


SCRATCH_NAME = re.compile(r"^agent_control_(?:scratch|test_scratch)_[a-z0-9_]+$")


class RestoreSafetyError(RuntimeError):
    pass


@dataclass(frozen=True)
class DrillReport:
    status: str
    backup_path: str
    manifest_path: str
    report_path: str
    scratch_database: str
    alembic_version: str = ""
    row_counts: dict = field(default_factory=dict)
    audit_chain_verified: bool = False
    run_hash: str = ""
    artifact_hash: str = ""
    differences: tuple[str, ...] = ()
    audit_event_count: int = 0
    audit_hash: str = ""
    owner_hash: str = ""
    privilege_hash: str = ""
    role_membership_hash: str = ""
    default_acl_hash: str = ""


def _identity(parsed):
    return (parsed.host or "", parsed.port or 5432, parsed.database, parsed.username or "")


def _is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def validate_scratch_url(scratch_database_url, source_database_url):
    try:
        scratch = _parse_url(scratch_database_url)
        source = _parse_url(source_database_url)
    except BackupError as exc:
        raise RestoreSafetyError("invalid scratch or source database URL") from exc
    if not _is_loopback(scratch.host or ""):
        raise RestoreSafetyError("scratch database must use a non-production loopback host")
    if not SCRATCH_NAME.fullmatch(scratch.database or ""):
        raise RestoreSafetyError("scratch database name must be explicit and disposable")
    if _identity(scratch) == _identity(source):
        raise RestoreSafetyError("scratch host/port/database/user must differ from the source")
    return scratch, source


def _load_backup(backup_path):
    backup_path = Path(backup_path).resolve()
    manifest_path = Path(str(backup_path) + ".manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RestoreSafetyError("backup manifest is missing or invalid") from exc
    if manifest.get("format") != "custom" or manifest.get("backup_file") != backup_path.name:
        raise RestoreSafetyError("backup format or identity is invalid")
    if not backup_path.is_file() or backup_path.stat().st_size != manifest.get("size_bytes"):
        raise RestoreSafetyError("backup size does not match its manifest")
    if _sha256(backup_path) != manifest.get("sha256"):
        raise RestoreSafetyError("backup SHA-256 does not match its manifest")
    return backup_path, manifest_path, manifest


async def _connect(database_url):
    parsed = _parse_url(database_url)
    return await asyncpg.connect(dsn=_libpq_url(parsed), password=parsed.password)


async def _assert_empty_scratch(connection, expected_database):
    current = await connection.fetchval("SELECT current_database()")
    if current != expected_database:
        raise RestoreSafetyError("connected database does not match the explicit scratch name")
    objects = await connection.fetch("""
        WITH user_objects(object_type,object_name) AS (
          SELECT c.relkind::text,n.nspname||'.'||c.relname
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema')
            AND n.nspname !~ '^pg_' AND c.relkind IN ('r','p','v','m','S','f','c')
          UNION ALL
          SELECT t.typtype::text,n.nspname||'.'||t.typname
          FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema')
            AND n.nspname !~ '^pg_' AND t.typrelid=0
            AND NOT EXISTS (
              SELECT 1 FROM pg_type e WHERE e.oid=t.typelem AND e.typarray=t.oid
            )
          UNION ALL
          SELECT p.prokind::text,n.nspname||'.'||p.proname
          FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'schema',nspname FROM pg_namespace
          WHERE nspname NOT IN ('pg_catalog','information_schema','public') AND nspname !~ '^pg_'
          UNION ALL
          SELECT 'extension',extname FROM pg_extension WHERE extname<>'plpgsql'
          UNION ALL
          SELECT 'collation',n.nspname||'.'||c.collname
          FROM pg_collation c JOIN pg_namespace n ON n.oid=c.collnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'operator',n.nspname||'.'||o.oprname
          FROM pg_operator o JOIN pg_namespace n ON n.oid=o.oprnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'opclass',n.nspname||'.'||o.opcname
          FROM pg_opclass o JOIN pg_namespace n ON n.oid=o.opcnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'opfamily',n.nspname||'.'||o.opfname
          FROM pg_opfamily o JOIN pg_namespace n ON n.oid=o.opfnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'conversion',n.nspname||'.'||c.conname
          FROM pg_conversion c JOIN pg_namespace n ON n.oid=c.connamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'text search config',n.nspname||'.'||c.cfgname
          FROM pg_ts_config c JOIN pg_namespace n ON n.oid=c.cfgnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'text search dictionary',n.nspname||'.'||d.dictname
          FROM pg_ts_dict d JOIN pg_namespace n ON n.oid=d.dictnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'text search parser',n.nspname||'.'||p.prsname
          FROM pg_ts_parser p JOIN pg_namespace n ON n.oid=p.prsnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'text search template',n.nspname||'.'||t.tmplname
          FROM pg_ts_template t JOIN pg_namespace n ON n.oid=t.tmplnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL
          SELECT 'extended statistics',n.nspname||'.'||s.stxname
          FROM pg_statistic_ext s JOIN pg_namespace n ON n.oid=s.stxnamespace
          WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_'
          UNION ALL SELECT 'cast',oid::text FROM pg_cast WHERE oid>=16384
          UNION ALL SELECT 'language',lanname FROM pg_language WHERE oid>=16384 AND lanname<>'plpgsql'
          UNION ALL SELECT 'foreign data wrapper',fdwname FROM pg_foreign_data_wrapper WHERE oid>=16384
          UNION ALL SELECT 'foreign server',srvname FROM pg_foreign_server WHERE oid>=16384
          UNION ALL SELECT 'user mapping',oid::text FROM pg_user_mapping WHERE oid>=16384
          UNION ALL SELECT 'publication',pubname FROM pg_publication WHERE oid>=16384
          UNION ALL SELECT 'subscription',subname FROM pg_subscription WHERE oid>=16384
          UNION ALL SELECT 'event trigger',evtname FROM pg_event_trigger WHERE oid>=16384
          UNION ALL SELECT 'default ACL',oid::text FROM pg_default_acl
          UNION ALL SELECT 'large object',oid::text FROM pg_largeobject_metadata
        )
        SELECT object_type,object_name FROM user_objects LIMIT 1
    """)
    if objects:
        raise RestoreSafetyError("scratch database must be completely empty of user objects")


async def _restore_runtime_privileges(connection):
    """Reapply least-privilege ACLs omitted by pg_restore --no-privileges."""
    await connection.fetchval("SELECT current_user")
    statements = (
        """GRANT USAGE ON SCHEMA public
          TO agent_control_app,agent_control_runtime,agent_control_recovery""",
        "GRANT SELECT ON ALL TABLES IN SCHEMA public TO agent_control_recovery",
        """GRANT SELECT,INSERT,UPDATE ON
          tasks,task_attempts,artifacts,scheduler_leases,schedule_runs,schedules,
          quota_accounts,quota_reservations,notification_outbox,
          notification_subscriptions,notification_deliveries,notification_inbox,
          pull_request_bindings,merge_gate_facts,merge_decisions,merge_operations,
          external_call_fences,environment_locks,deployment_attempts,
          deployment_step_evidence,deployment_execution_requests
        TO agent_control_runtime""",
        """GRANT SELECT ON runs,task_revisions,task_dependencies,policies,
          deployment_plans,deployment_approvals,emergency_stops,control_requests,
          role_grants,reauth_tickets,backfill_run_index TO agent_control_runtime""",
        """GRANT SELECT,INSERT,UPDATE ON policies,emergency_stops,control_requests
          TO agent_control_runtime""",
        "GRANT INSERT,UPDATE ON runs TO agent_control_runtime",
        "GRANT INSERT ON task_revisions,role_grants,reauth_tickets TO agent_control_runtime",
        "GRANT INSERT,UPDATE ON github_events TO agent_control_runtime",
        "GRANT INSERT ON deployment_plans,deployment_approvals TO agent_control_runtime",
        """GRANT SELECT,INSERT ON audit_events
          TO agent_control_app,agent_control_runtime,agent_control_recovery""",
        "GRANT SELECT,INSERT ON backfill_run_index TO agent_control_app",
        "GRANT SELECT,INSERT ON deployment_plans,deployment_approvals TO agent_control_app",
        "GRANT USAGE,SELECT ON SEQUENCE agent_fencing_seq TO agent_control_runtime",
        """GRANT USAGE,SELECT ON SEQUENCE audit_events_sequence_seq
          TO agent_control_app,agent_control_runtime""",
        """REVOKE UPDATE,DELETE ON audit_events
          FROM PUBLIC,agent_control_app,agent_control_runtime,agent_control_recovery""",
        """REVOKE UPDATE,DELETE ON deployment_plans
          FROM PUBLIC,agent_control_app,agent_control_runtime,agent_control_recovery""",
        """REVOKE UPDATE,DELETE ON deployment_approvals
          FROM PUBLIC,agent_control_app,agent_control_runtime,agent_control_recovery""",
        """GRANT UPDATE(consumed_at,consumed_by_attempt,revoked_at)
          ON deployment_approvals TO agent_control_app,agent_control_runtime""",
        "GRANT UPDATE(revoked_at,version) ON role_grants TO agent_control_runtime",
        "GRANT UPDATE(consumed_at) ON reauth_tickets TO agent_control_runtime",
    )
    for statement in statements:
        await connection.execute(statement)


async def _source_identity_matches(connection, manifest, source):
    row = await connection.fetchrow(
        "SELECT current_database() database,current_user username"
    )
    # Compare the explicitly connected endpoint to the manifest. The server's
    # internal port can differ when a disposable container publishes a host port.
    endpoint_matches = (
        (source.host or "") == manifest.get("source_host")
        and (source.port or 5432) == manifest.get("source_port")
        and source.database == manifest.get("source_database")
        and (source.username or "") == manifest.get("source_user")
    )
    return bool(row) and endpoint_matches and (
        row["database"] == manifest.get("source_database")
        and row["username"] == manifest.get("source_user")
    )


def _json_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (uuid.UUID,)):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _rows_hash(rows):
    canonical = json.dumps(
        [_json_value(dict(row)) for row in rows], ensure_ascii=False,
        sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _canonical(value):
    return json.dumps(value or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _audit_valid(rows):
    if not rows:
        return False
    previous = "0" * 64
    for row in rows:
        payload = row["payload_json"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        material = {
            key: row[key] for key in (
                "actor", "action", "resource_type", "resource_id", "request_id",
                "result", "run_id", "task_id", "reason", "before_hash",
                "after_hash", "previous_hash",
            )
        }
        material["payload"] = payload
        expected = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
        if row["previous_hash"] != previous or row["chain_hash"] != expected:
            return False
        previous = row["chain_hash"]
    return True


async def _security_snapshot(connection):
    owner_rows = await connection.fetch("""
        SELECT object_type,object_schema,object_name,object_identity,owner FROM (
          SELECT c.relkind::text object_type,n.nspname object_schema,c.relname object_name,
            '' object_identity,pg_get_userbyid(c.relowner) owner
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname='public'
          UNION ALL
          SELECT p.prokind::text,n.nspname,p.proname,
            pg_get_function_identity_arguments(p.oid),pg_get_userbyid(p.proowner)
          FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
          WHERE n.nspname='public'
        ) objects
        ORDER BY object_type,object_schema,object_name,object_identity,owner
    """)
    privilege_rows = await connection.fetch("""
        SELECT object_type,object_schema,object_name,object_identity,
          grantor,grantee,privilege_type,is_grantable FROM (
          SELECT 'table' object_type,table_schema object_schema,table_name object_name,
            '' object_identity,grantor,grantee,privilege_type,is_grantable
          FROM information_schema.role_table_grants WHERE table_schema='public'
          UNION ALL
          SELECT 'column',table_schema,table_name,column_name,
            grantor,grantee,privilege_type,is_grantable
          FROM information_schema.role_column_grants WHERE table_schema='public'
          UNION ALL
          SELECT 'routine',routine_schema,routine_name,specific_name,
            grantor,grantee,privilege_type,is_grantable
          FROM information_schema.role_routine_grants WHERE routine_schema='public'
          UNION ALL
          SELECT 'usage',object_schema,object_name,object_type,
            grantor,grantee,privilege_type,is_grantable
          FROM information_schema.role_usage_grants WHERE object_schema='public'
        ) privileges
        ORDER BY object_type,object_schema,object_name,object_identity,
          grantor,grantee,privilege_type,is_grantable
    """)
    membership_rows = await connection.fetch("""
        SELECT role.rolname role_name,member.rolname member_name,
          grantor.rolname grantor_name,m.admin_option
        FROM pg_auth_members m
        JOIN pg_roles role ON role.oid=m.roleid
        JOIN pg_roles member ON member.oid=m.member
        JOIN pg_roles grantor ON grantor.oid=m.grantor
        ORDER BY role_name,member_name,grantor_name,m.admin_option
    """)
    default_acl_rows = await connection.fetch("""
        SELECT n.nspname object_schema,d.defaclobjtype object_type,
          pg_get_userbyid(d.defaclrole) owner,
          pg_get_userbyid(a.grantor) grantor,pg_get_userbyid(a.grantee) grantee,
          a.privilege_type,a.is_grantable
        FROM pg_default_acl d
        LEFT JOIN pg_namespace n ON n.oid=d.defaclnamespace
        CROSS JOIN LATERAL aclexplode(d.defaclacl) a
        ORDER BY object_schema,object_type,owner,grantor,grantee,privilege_type,is_grantable
    """)
    return {
        "owner_hash": _rows_hash(owner_rows),
        "privilege_hash": _rows_hash(privilege_rows),
        "role_membership_hash": _rows_hash(membership_rows),
        "default_acl_hash": _rows_hash(default_acl_rows),
    }


async def _snapshot(connection):
    tables = [row["tablename"] for row in await connection.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
    )]
    row_counts = {}
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        row_counts[table] = await connection.fetchval(f"SELECT count(*) FROM {quoted}")
    if "alembic_version" in tables:
        versions = [row["version_num"] for row in await connection.fetch(
            "SELECT version_num FROM alembic_version ORDER BY version_num"
        )]
    else:
        versions = []
    if "audit_events" in tables:
        audit_rows = await connection.fetch("SELECT * FROM audit_events ORDER BY sequence")
        audit_valid = _audit_valid(audit_rows)
    else:
        audit_rows = []
        audit_valid = False
    run_rows = await connection.fetch("SELECT * FROM runs ORDER BY run_id") if "runs" in tables else []
    artifact_rows = await connection.fetch(
        "SELECT * FROM artifacts ORDER BY run_id,artifact_type,sha256,path,id"
    ) if "artifacts" in tables else []
    security = await _security_snapshot(connection)
    return {
        "alembic_versions": versions, "row_counts": row_counts,
        "audit_chain_valid": audit_valid, "audit_event_count": len(audit_rows),
        # SELECT * plus sequence ordering covers identity, content and both chain hashes.
        "audit_hash": _rows_hash(audit_rows) if audit_rows else "",
        "run_hash": _rows_hash(run_rows), "artifact_hash": _rows_hash(artifact_rows),
        **security,
    }


def compare_restore_snapshots(source, restored):
    differences = []
    for key in (
        "alembic_versions", "row_counts", "audit_event_count", "audit_hash",
        "run_hash", "artifact_hash", "owner_hash", "privilege_hash",
        "role_membership_hash", "default_acl_hash",
    ):
        if source.get(key) != restored.get(key):
            differences.append(f"{key} differs")
    if not source.get("alembic_versions"):
        differences.append("source alembic_versions missing")
    for label, snapshot in (("source", source), ("restored", restored)):
        if not snapshot.get("audit_event_count"):
            differences.append(f"{label} audit_events empty")
        if not snapshot.get("audit_chain_valid"):
            differences.append(f"{label} audit_chain_valid is false")
    return tuple(differences)


async def _verify_restoration(source, restored):
    source_snapshot = await _snapshot(source)
    restored_snapshot = await _snapshot(restored)
    return restored_snapshot, compare_restore_snapshots(source_snapshot, restored_snapshot)


def _write_report(backup_path, manifest_path, scratch, status, snapshot=None, differences=()):
    snapshot = snapshot or {}
    report_path = backup_path.with_name(
        f"{backup_path.name}.restore-drill-{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid.uuid4().hex}.json"
    )
    payload = {
        "status": status, "backup_file": backup_path.name,
        "backup_sha256": _sha256(backup_path), "manifest_file": manifest_path.name,
        "verified_at": datetime.now(UTC).isoformat(),
        "scratch": {
            "host": scratch.host or "", "port": scratch.port or 5432,
            "database": scratch.database, "user": scratch.username or "",
        },
        "alembic_versions": snapshot.get("alembic_versions", []),
        "row_counts": snapshot.get("row_counts", {}),
        "audit_chain_valid": snapshot.get("audit_chain_valid", False),
        "audit_event_count": snapshot.get("audit_event_count", 0),
        "audit_hash": snapshot.get("audit_hash", ""),
        "run_hash": snapshot.get("run_hash", ""),
        "artifact_hash": snapshot.get("artifact_hash", ""),
        "owner_hash": snapshot.get("owner_hash", ""),
        "privilege_hash": snapshot.get("privilege_hash", ""),
        "role_membership_hash": snapshot.get("role_membership_hash", ""),
        "default_acl_hash": snapshot.get("default_acl_hash", ""),
        "differences": list(differences), "scratch_retained": True,
    }
    with report_path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return DrillReport(
        status, str(backup_path), str(manifest_path), str(report_path), scratch.database,
        ",".join(snapshot.get("alembic_versions", [])), snapshot.get("row_counts", {}),
        snapshot.get("audit_chain_valid", False), snapshot.get("run_hash", ""),
        snapshot.get("artifact_hash", ""), tuple(differences),
        snapshot.get("audit_event_count", 0), snapshot.get("audit_hash", ""),
        snapshot.get("owner_hash", ""), snapshot.get("privilege_hash", ""),
        snapshot.get("role_membership_hash", ""), snapshot.get("default_acl_hash", ""),
    )


async def restore_drill(
    backup_path, scratch_database_url, source_database_url=None, runner=subprocess.run,
):
    backup_path, manifest_path, manifest = _load_backup(backup_path)
    source_url = source_database_url or os.environ.get("AGENT_CONTROL_DATABASE_URL", "")
    scratch, source = validate_scratch_url(scratch_database_url, source_url)
    connection = await _connect(scratch_database_url)
    try:
        await _assert_empty_scratch(connection, scratch.database)
    finally:
        await connection.close()
    source_connection = await _connect(source_url)
    try:
        if not await _source_identity_matches(source_connection, manifest, source):
            raise RestoreSafetyError("source identity differs from the backup manifest")
    finally:
        await source_connection.close()
    command = [
        os.environ.get("AGENT_CONTROL_PG_RESTORE", "pg_restore"),
        "--exit-on-error", "--single-transaction", "--format=custom",
        "--no-owner", "--no-privileges", "--dbname", _libpq_url(scratch), str(backup_path),
    ]
    try:
        completed = runner(
            command, capture_output=True, text=True, check=False,
            env=_process_environment(scratch), timeout=600,
        )
    except FileNotFoundError:
        return _write_report(
            backup_path, manifest_path, scratch, "blocked", differences=("pg_restore unavailable",),
        )
    except Exception:
        return _write_report(
            backup_path, manifest_path, scratch, "failed", differences=("pg_restore execution failed",),
        )
    if completed.returncode != 0:
        return _write_report(
            backup_path, manifest_path, scratch, "failed", differences=("pg_restore failed",),
        )
    source_connection = await _connect(source_url)
    restored_connection = await _connect(scratch_database_url)
    verification_url = scratch.set(
        username=source.username, password=source.password,
    ).render_as_string(hide_password=False)
    try:
        await _restore_runtime_privileges(restored_connection)
        await restored_connection.close()
        restored_connection = await _connect(verification_url)
        snapshot, differences = await _verify_restoration(source_connection, restored_connection)
    except Exception:
        snapshot, differences = {}, ("post-restore privilege restoration or verification failed",)
    finally:
        await restored_connection.close()
        await source_connection.close()
    status = "passed" if not differences else "failed"
    return _write_report(backup_path, manifest_path, scratch, status, snapshot, differences)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", required=True)
    parser.add_argument("--scratch-database-url", required=True)
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(restore_drill(args.backup, args.scratch_database_url))
    except RestoreSafetyError as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}))
        return 2
    print(json.dumps(asdict(report), ensure_ascii=False))
    return 0 if report.status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
