"""Fail-closed dual-read verification for historical runs and DB indexes."""

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy import text

from agent_control.config import ControlSettings
from agent_control.db import Database
from scripts.backfill_agent_runs import (
    HistoricalRunError,
    _database_url,
    discover_runs,
    load_run_facts,
)


@dataclass(frozen=True)
class VerificationReport:
    source_runs: int
    indexed_runs: int
    source_artifacts: int
    indexed_artifacts: int
    differences: tuple[str, ...]
    safe_to_switch: bool


async def verify_backfill(output_root, database_url=None) -> VerificationReport:
    root = Path(output_root)
    facts = []
    differences = []
    try:
        candidates = list(discover_runs(root))
    except HistoricalRunError as exc:
        return VerificationReport(0, 0, 0, 0, (str(exc),), False)
    for run_dir in candidates:
        try:
            facts.append(load_run_facts(run_dir, root))
        except HistoricalRunError as exc:
            differences.append(f"{run_dir.name}: {exc}")
        except (OSError, ValueError):
            differences.append(f"{run_dir.name}: source is invalid or has missing fields")
    try:
        database = Database(ControlSettings(True, False, _database_url(database_url)))
    except Exception:
        differences.append("database initialization failed")
        return VerificationReport(len(facts), 0, 0, 0, tuple(differences), False)
    try:
        async with database.session() as session:
            run_rows = (await session.execute(text(
                "SELECT run_id,repository_id,topic,document_revision FROM runs"
            ))).mappings().all()
            index_rows = (await session.execute(text(
                "SELECT * FROM backfill_run_index"
            ))).mappings().all()
            artifact_rows = (await session.execute(text(
                "SELECT run_id,artifact_type,path,sha256,source FROM artifacts "
                "WHERE attempt_id IS NULL AND source='backfill'"
            ))).mappings().all()
    except Exception:
        differences.append("database verification failed")
        return VerificationReport(len(facts), 0, 0, 0, tuple(differences), False)
    finally:
        await database.dispose()
    runs = {row["run_id"]: row for row in run_rows}
    indexes = {row["run_id"]: row for row in index_rows}
    artifacts = {}
    for row in artifact_rows:
        artifacts.setdefault(row["run_id"], []).append(row)
    source_run_ids = {item.run_id for item in facts}
    source_artifact_count = sum(len(item.artifacts) for item in facts)
    indexed_artifact_count = len(artifact_rows)
    if len(facts) != len(indexes):
        differences.append(f"run count differs: source={len(facts)} indexed={len(indexes)}")
    if source_artifact_count != indexed_artifact_count:
        differences.append(
            f"artifact count differs: source={source_artifact_count} indexed={indexed_artifact_count}"
        )
    for run_id in sorted(set(runs) - source_run_ids):
        differences.append(f"{run_id}: extra run")
    for run_id in sorted(set(indexes) - source_run_ids):
        differences.append(f"{run_id}: extra backfill index")
    expected_artifact_keys = {
        (item.run_id, artifact.artifact_type, artifact.sha256)
        for item in facts for artifact in item.artifacts
    }
    for row in artifact_rows:
        key = (row["run_id"], row["artifact_type"], row["sha256"])
        if key not in expected_artifact_keys:
            differences.append(
                f"{row['run_id']}:{row['artifact_type']} extra backfill artifact"
            )
    for expected in facts:
        run = runs.get(expected.run_id)
        index = indexes.get(expected.run_id)
        if run is None:
            differences.append(f"{expected.run_id}: missing run")
        if index is None:
            differences.append(f"{expected.run_id}: missing backfill index")
        if run is not None:
            for field, value in (
                ("repository_id", expected.repository_id), ("topic", expected.topic),
                ("document_revision", expected.document_revision),
            ):
                if run[field] != value:
                    differences.append(f"{expected.run_id}:{field} differs")
        if index is not None:
            for field in (
                "repository_id", "repository", "repo_commit", "document_revision",
                "merge_commit", "external_id", "manifest_sha256", "chapters_sha256",
                "review_sha256", "docx_path", "docx_sha256",
            ):
                if index[field] != getattr(expected, field):
                    differences.append(f"{expected.run_id}:{field} differs")
        stored_artifacts = artifacts.get(expected.run_id, [])
        for artifact in expected.artifacts:
            matches = [row for row in stored_artifacts if (
                row["artifact_type"] == artifact.artifact_type
                and row["sha256"] == artifact.sha256
            )]
            if not matches:
                differences.append(f"{expected.run_id}:{artifact.artifact_type} missing or SHA differs")
                continue
            if not any(
                row["path"] == artifact.path and row["source"] == "backfill"
                for row in matches
            ):
                differences.append(f"{expected.run_id}:{artifact.artifact_type} path or source differs")
    if not facts:
        differences.append("source is empty; at least one valid run is required")
    unique_differences = tuple(dict.fromkeys(differences))
    return VerificationReport(
        len(facts), len(indexes), source_artifact_count, indexed_artifact_count,
        unique_differences, bool(facts) and not unique_differences,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", required=True)
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(verify_backfill(args.output_root))
    except Exception:
        print(json.dumps({"status": "blocked", "error": "verification could not be started"}))
        return 2
    print(json.dumps({"status": "verified" if report.safe_to_switch else "blocked", **asdict(report)}, ensure_ascii=False))
    return 0 if report.safe_to_switch else 1


if __name__ == "__main__":
    raise SystemExit(main())
