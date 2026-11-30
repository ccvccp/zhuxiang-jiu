import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from scripts.backup_agent_control import BackupError, backup
from scripts.restore_agent_control_drill import (
    RestoreSafetyError,
    compare_restore_snapshots,
    restore_drill,
    validate_scratch_url,
)


PASSWORD = "BACKUP_SECRET_CANARY"
SOURCE = f"postgresql+asyncpg://agent_control:{PASSWORD}@127.0.0.1:51964/agent_control_test"
SCRATCH = f"postgresql+asyncpg://agent_control:{PASSWORD}@127.0.0.1:51964/agent_control_scratch_case"


def successful_dump(calls, payload=b"custom-format-backup"):
    def run(command, **kwargs):
        calls.append((command, kwargs))
        output = Path(command[command.index("--file") + 1])
        output.write_bytes(payload)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
    return run


def read_manifest(result):
    return json.loads(Path(result.manifest_path).read_text(encoding="utf-8"))


def test_backup_uses_custom_format_and_never_puts_password_in_command_or_manifest(tmp_path):
    calls = []
    result = backup(tmp_path, database_url=SOURCE, runner=successful_dump(calls))
    command, kwargs = calls[0]
    assert command[0].endswith("pg_dump") or command[0] == "pg_dump"
    assert "--format=custom" in command
    assert PASSWORD not in " ".join(command)
    assert SOURCE not in " ".join(command)
    assert kwargs["env"]["PGPASSWORD"] == PASSWORD
    manifest = read_manifest(result)
    assert manifest["format"] == "custom"
    assert manifest["sha256"] == hashlib.sha256(Path(result.backup_path).read_bytes()).hexdigest()
    assert manifest["size_bytes"] == len(b"custom-format-backup")
    assert manifest["created_at"]
    encoded = json.dumps(manifest)
    assert PASSWORD not in encoded
    assert SOURCE not in encoded


def test_backup_failure_is_sanitized_and_does_not_create_success_manifest(tmp_path):
    def failed(command, **kwargs):
        output = Path(command[command.index("--file") + 1])
        output.write_bytes(b"partial")
        return subprocess.CompletedProcess(command, 1, stdout="", stderr=SOURCE + " " + PASSWORD)

    with pytest.raises(BackupError) as caught:
        backup(tmp_path, database_url=SOURCE, runner=failed)
    assert PASSWORD not in str(caught.value)
    assert SOURCE not in str(caught.value)
    assert list(tmp_path.glob("*.json")) == []


def make_backup(tmp_path):
    calls = []
    result = backup(tmp_path, database_url=SOURCE, runner=successful_dump(calls))
    return result


@pytest.mark.parametrize(
    "target",
    [
        SOURCE,
        SOURCE.replace("agent_control_test", "production"),
        SOURCE.replace("127.0.0.1", "192.0.2.10").replace("agent_control_test", "agent_control_scratch_case"),
        SOURCE.replace("agent_control_test", "scratch"),
        SOURCE.replace("agent_control_test", "agent_control_test"),
    ],
)
def test_restore_rejects_source_non_loopback_and_non_scratch_targets(target):
    with pytest.raises(RestoreSafetyError):
        validate_scratch_url(target, SOURCE)


def audit_snapshot():
    return {
        "alembic_versions": ["20261129_07"],
        "row_counts": {"runs": 2, "artifacts": 8, "audit_events": 2},
        "audit_chain_valid": True,
        "audit_event_count": 2,
        "audit_hash": "e" * 64,
        "run_hash": "a" * 64,
        "artifact_hash": "b" * 64,
        "owner_hash": "0" * 64,
        "privilege_hash": "1" * 64,
        "role_membership_hash": "2" * 64,
        "default_acl_hash": "3" * 64,
    }


def test_restore_snapshot_comparison_requires_every_check():
    baseline = audit_snapshot()
    assert compare_restore_snapshots(baseline, baseline) == ()
    for key, value in (
        ("alembic_versions", ["20261129_06"]),
        ("row_counts", {"runs": 2, "artifacts": 7, "audit_events": 2}),
        ("audit_chain_valid", False),
        ("audit_event_count", 1),
        ("audit_hash", "f" * 64),
        ("run_hash", "c" * 64),
        ("artifact_hash", "d" * 64),
        ("owner_hash", "4" * 64),
        ("privilege_hash", "5" * 64),
        ("role_membership_hash", "6" * 64),
        ("default_acl_hash", "7" * 64),
    ):
        changed = dict(baseline)
        changed[key] = value
        differences = compare_restore_snapshots(baseline, changed)
        assert differences
        assert any(key in item for item in differences)


def test_restore_snapshot_comparison_rejects_empty_and_different_valid_chains():
    baseline = audit_snapshot()
    empty = audit_snapshot()
    empty["row_counts"] = {**empty["row_counts"], "audit_events": 0}
    empty["audit_event_count"] = 0
    empty["audit_hash"] = ""
    differences = compare_restore_snapshots(empty, empty)
    assert any("empty" in item for item in differences)

    different_valid_chain = audit_snapshot()
    different_valid_chain["audit_hash"] = "f" * 64
    assert different_valid_chain["row_counts"] == baseline["row_counts"]
    assert different_valid_chain["audit_chain_valid"] is True
    differences = compare_restore_snapshots(baseline, different_valid_chain)
    assert "audit_hash differs" in differences


class FakeConnection:
    def __init__(self, database, tables=(), objects=()):
        self.database = database
        self.tables = tables
        self.objects = objects
        self.closed = False
        self.statements = []

    async def fetchval(self, query, *args):
        if "current_database" in query:
            return self.database
        if "current_user" in query:
            return "restore_operator"
        raise AssertionError(query)

    async def execute(self, statement):
        self.statements.append(statement)

    async def fetch(self, query, *args):
        if "user_objects" in query:
            return self.objects or [
                {"object_type": "table", "object_name": name} for name in self.tables
            ]
        if "pg_tables" in query:
            return [{"tablename": name} for name in self.tables]
        raise AssertionError(query)

    async def close(self):
        self.closed = True


async def allow_source_identity(*args):
    return True


async def unused_verification(source, scratch):
    return {}, ("verification should not be reached",)


async def test_nonempty_scratch_is_rejected_before_pg_restore(tmp_path, monkeypatch):
    result = make_backup(tmp_path)
    calls = []

    async def connect(url):
        return FakeConnection("agent_control_scratch_case", ["existing_table"])

    monkeypatch.setattr("scripts.restore_agent_control_drill._connect", connect)
    monkeypatch.setattr("scripts.restore_agent_control_drill._source_identity_matches", allow_source_identity)
    with pytest.raises(RestoreSafetyError, match="empty"):
        await restore_drill(
            result.backup_path, SCRATCH, source_database_url=SOURCE,
            runner=successful_dump(calls),
        )
    assert calls == []


@pytest.mark.parametrize(
    "object_type",
    [
        "partition", "view", "materialized view", "sequence", "function",
        "procedure", "type", "domain", "enum", "composite", "custom schema", "extension",
    ],
)
async def test_every_user_object_type_is_rejected_before_pg_restore(
    tmp_path, monkeypatch, object_type,
):
    result = make_backup(tmp_path)
    calls = []

    async def connect(url):
        return FakeConnection(
            "agent_control_scratch_case",
            objects=[{"object_type": object_type, "object_name": "public.unexpected"}],
        )

    def restore(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("scripts.restore_agent_control_drill._connect", connect)
    monkeypatch.setattr("scripts.restore_agent_control_drill._source_identity_matches", allow_source_identity)
    monkeypatch.setattr("scripts.restore_agent_control_drill._verify_restoration", unused_verification)
    with pytest.raises(RestoreSafetyError, match="empty"):
        await restore_drill(
            result.backup_path, SCRATCH, source_database_url=SOURCE, runner=restore,
        )
    assert calls == []


@pytest.mark.parametrize("key", ["password", "sslpassword", "passfile", "sslkey"])
def test_backup_rejects_secret_query_parameters_without_leaking(tmp_path, key):
    calls = []
    with pytest.raises(BackupError) as caught:
        backup(
            tmp_path, database_url=SOURCE + f"?{key}={PASSWORD}",
            runner=successful_dump(calls),
        )
    assert calls == []
    assert PASSWORD not in str(caught.value)
    assert list(tmp_path.iterdir()) == []


def test_backup_retains_nonsecret_query_without_exposing_userinfo_password(tmp_path):
    calls = []
    result = backup(
        tmp_path, database_url=SOURCE + "?sslmode=require&connect_timeout=5",
        runner=successful_dump(calls),
    )
    command, kwargs = calls[0]
    dsn = command[command.index("--dbname") + 1]
    assert "sslmode=require" in dsn
    assert "connect_timeout=5" in dsn
    assert PASSWORD not in " ".join(command)
    assert kwargs["env"]["PGPASSWORD"] == PASSWORD
    assert PASSWORD not in Path(result.manifest_path).read_text(encoding="utf-8")


@pytest.mark.parametrize("location", ["scratch", "source"])
async def test_restore_rejects_secret_query_parameters_without_report_or_argv(
    tmp_path, monkeypatch, location,
):
    result = make_backup(tmp_path)
    calls = []
    scratch_url = SCRATCH + ("?sslpassword=" + PASSWORD if location == "scratch" else "")
    source_url = SOURCE + ("?password=" + PASSWORD if location == "source" else "")

    async def connect(url):
        return FakeConnection("agent_control_scratch_case")

    def restore(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("scripts.restore_agent_control_drill._connect", connect)
    monkeypatch.setattr("scripts.restore_agent_control_drill._source_identity_matches", allow_source_identity)
    monkeypatch.setattr("scripts.restore_agent_control_drill._verify_restoration", unused_verification)
    with pytest.raises(RestoreSafetyError) as caught:
        await restore_drill(
            result.backup_path, scratch_url, source_database_url=source_url, runner=restore,
        )
    assert calls == []
    assert PASSWORD not in str(caught.value)
    assert list(tmp_path.glob("*.restore-drill-*.json")) == []


async def test_restore_success_retains_evidence_and_never_uses_destructive_flags(tmp_path, monkeypatch):
    result = make_backup(tmp_path)
    calls = []
    connections = []

    async def connect(url):
        connection = FakeConnection("agent_control_scratch_case")
        connections.append(connection)
        return connection

    async def verification(source, scratch):
        return audit_snapshot(), ()

    def restore(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("scripts.restore_agent_control_drill._connect", connect)
    monkeypatch.setattr("scripts.restore_agent_control_drill._source_identity_matches", allow_source_identity)
    monkeypatch.setattr("scripts.restore_agent_control_drill._verify_restoration", verification)
    scratch_url = SCRATCH + "?sslmode=require&connect_timeout=5"
    report = await restore_drill(
        result.backup_path, scratch_url, source_database_url=SOURCE, runner=restore,
    )
    command, kwargs = calls[0]
    dsn = command[command.index("--dbname") + 1]
    assert report.status == "passed"
    assert Path(report.report_path).is_file()
    assert "--exit-on-error" in command
    assert "--single-transaction" in command
    assert not any(flag in command for flag in ("--clean", "--create", "--if-exists"))
    assert "sslmode=require" in dsn
    assert "connect_timeout=5" in dsn
    assert PASSWORD not in " ".join(command)
    assert kwargs["env"]["PGPASSWORD"] == PASSWORD
    assert PASSWORD not in Path(report.report_path).read_text(encoding="utf-8")
    assert SOURCE not in Path(report.report_path).read_text(encoding="utf-8")


async def test_restore_verification_failure_is_not_reported_as_success(tmp_path, monkeypatch):
    result = make_backup(tmp_path)

    async def connect(url):
        return FakeConnection("agent_control_scratch_case")

    async def source_identity(*args):
        return True

    async def verification(source, scratch):
        return {
            "alembic_versions": ["20261129_06"],
            "row_counts": {"runs": 0},
            "audit_chain_valid": False,
            "run_hash": "c" * 64,
            "artifact_hash": "d" * 64,
        }, ("alembic_versions differs", "audit_chain_valid differs")

    monkeypatch.setattr("scripts.restore_agent_control_drill._connect", connect)
    monkeypatch.setattr("scripts.restore_agent_control_drill._source_identity_matches", source_identity)
    monkeypatch.setattr("scripts.restore_agent_control_drill._verify_restoration", verification)
    report = await restore_drill(
        result.backup_path, SCRATCH, source_database_url=SOURCE,
        runner=lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    assert report.status == "failed"
    assert report.differences
    saved = json.loads(Path(report.report_path).read_text(encoding="utf-8"))
    assert saved["status"] == "failed"


async def test_tampered_backup_is_rejected_before_connecting(tmp_path):
    result = make_backup(tmp_path)
    original_size = Path(result.backup_path).stat().st_size
    Path(result.backup_path).write_bytes(b"x" * original_size)
    with pytest.raises(RestoreSafetyError, match="SHA-256"):
        await restore_drill(result.backup_path, SCRATCH, source_database_url=SOURCE)


async def test_source_identity_supports_explicit_loopback_port_forwarding():
    from scripts.backup_agent_control import _parse_url
    from scripts.restore_agent_control_drill import _source_identity_matches

    class ForwardedConnection:
        async def fetchrow(self, query):
            return {
                "database": "agent_control_test", "username": "agent_control",
                "host": "127.0.0.1", "port": 5432,
            }

    manifest = {
        "source_host": "127.0.0.1", "source_port": 51964,
        "source_database": "agent_control_test", "source_user": "agent_control",
    }
    assert await _source_identity_matches(
        ForwardedConnection(), manifest, _parse_url(SOURCE),
    )


async def test_restore_verifies_scratch_with_source_identity(tmp_path, monkeypatch):
    from scripts.backup_agent_control import _parse_url

    result = make_backup(tmp_path)
    connected_urls = []
    restore_calls = []

    async def connect(url):
        connected_urls.append(url)
        return FakeConnection("agent_control_scratch_case")

    async def verification(source, scratch):
        return audit_snapshot(), ()

    def restore(command, **kwargs):
        restore_calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("scripts.restore_agent_control_drill._connect", connect)
    monkeypatch.setattr("scripts.restore_agent_control_drill._source_identity_matches", allow_source_identity)
    monkeypatch.setattr("scripts.restore_agent_control_drill._verify_restoration", verification)
    scratch_url = SCRATCH.replace(
        "agent_control:", "restore_admin:"
    ).replace(PASSWORD, "RESTORE_ADMIN_SECRET") + "?sslmode=disable"
    report = await restore_drill(
        result.backup_path, scratch_url, source_database_url=SOURCE, runner=restore,
    )

    verification_url = _parse_url(connected_urls[-1])
    scratch = _parse_url(scratch_url)
    assert verification_url.username == "agent_control"
    assert verification_url.password == PASSWORD
    assert verification_url.host == scratch.host
    assert verification_url.port == scratch.port
    assert verification_url.database == scratch.database
    assert verification_url.query == scratch.query
    restore_dsn = restore_calls[0][0][restore_calls[0][0].index("--dbname") + 1]
    assert "restore_admin@" in restore_dsn
    assert report.status == "passed"
