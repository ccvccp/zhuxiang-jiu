"""Create an evidence-backed PostgreSQL custom-format backup without CLI secrets."""

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, UTC
from pathlib import Path
from urllib.parse import quote, urlencode

from sqlalchemy.engine import make_url


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupManifest:
    backup_path: str
    manifest_path: str
    sha256: str
    size_bytes: int
    format: str
    created_at: str


SECRET_QUERY_PARAMETERS = frozenset({"password", "sslpassword", "passfile", "sslkey"})


def _parse_url(database_url):
    try:
        parsed = make_url(database_url)
    except Exception as exc:
        raise BackupError("invalid database URL") from exc
    if parsed.drivername not in {"postgresql+asyncpg", "postgresql"} or not parsed.database:
        raise BackupError("database URL must be PostgreSQL and name a database")
    if any(str(key).lower() in SECRET_QUERY_PARAMETERS for key in parsed.query):
        raise BackupError("database URL contains a forbidden secret query parameter")
    return parsed


def _libpq_url(parsed):
    auth = ""
    if parsed.username:
        auth = quote(parsed.username, safe="") + "@"
    host = parsed.host or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    database = quote(parsed.database, safe="")
    query = urlencode(parsed.query) if parsed.query else ""
    return f"postgresql://{auth}{host}{port}/{database}" + (f"?{query}" if query else "")


def _process_environment(parsed):
    env = os.environ.copy()
    if parsed.password is not None:
        env["PGPASSWORD"] = parsed.password
    else:
        env.pop("PGPASSWORD", None)
    return env


def _source_evidence(parsed):
    return {
        "source_host": parsed.host or "", "source_port": parsed.port or 5432,
        "source_database": parsed.database, "source_user": parsed.username or "",
    }


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def backup(destination, database_url=None, runner=subprocess.run) -> BackupManifest:
    parsed = _parse_url(database_url or os.environ.get("AGENT_CONTROL_DATABASE_URL", ""))
    target = Path(destination)
    target.mkdir(parents=True, exist_ok=True)
    if not target.is_dir():
        raise BackupError("backup destination is not a directory")
    created_at = datetime.now(UTC).isoformat()
    filename = f"agent-control-{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid.uuid4().hex}.dump"
    output = target / filename
    command = [
        os.environ.get("AGENT_CONTROL_PG_DUMP", "pg_dump"),
        "--format=custom", "--file", str(output),
        "--dbname", _libpq_url(parsed),
    ]
    try:
        completed = runner(
            command, capture_output=True, text=True, check=False,
            env=_process_environment(parsed), timeout=600,
        )
    except FileNotFoundError as exc:
        raise BackupError("pg_dump unavailable; real backup BLOCKED") from exc
    except Exception as exc:
        raise BackupError("pg_dump could not be executed; real backup BLOCKED") from exc
    if completed.returncode != 0:
        if output.exists():
            output.unlink()
        raise BackupError("pg_dump failed; no successful backup manifest was created")
    if not output.is_file() or output.stat().st_size == 0:
        raise BackupError("pg_dump returned success without a nonempty backup")
    digest = _sha256(output)
    manifest_path = Path(str(output) + ".manifest.json")
    payload = {
        "backup_file": output.name, "sha256": digest, "size_bytes": output.stat().st_size,
        "format": "custom", "created_at": created_at, **_source_evidence(parsed),
    }
    with manifest_path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    with contextlib.suppress(OSError):
        os.chmod(manifest_path, 0o600)
    return BackupManifest(
        str(output), str(manifest_path), digest, output.stat().st_size, "custom", created_at,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", required=True)
    args = parser.parse_args(argv)
    try:
        result = backup(args.destination)
    except BackupError as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}))
        return 2
    print(json.dumps({"status": "completed", **asdict(result)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
