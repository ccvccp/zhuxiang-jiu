"""Read-only historical run discovery with opt-in, conflict-safe DB indexing."""

import argparse
import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import make_url

from agent_control.config import ControlSettings
from agent_control.db import Database


STAGES = ("planning", "design", "deployment", "acceptance")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SHA1 = re.compile(r"^[0-9a-f]{40}$")


class HistoricalRunError(ValueError):
    pass


@dataclass(frozen=True)
class ArtifactFacts:
    artifact_type: str
    path: str
    sha256: str


@dataclass(frozen=True)
class RunFacts:
    run_id: str
    repository_id: int
    repository: str
    topic: str
    repo_commit: str
    document_revision: int
    merge_commit: str
    external_id: str
    manifest_sha256: str
    chapters_sha256: str
    review_sha256: str
    docx_path: str
    docx_sha256: str
    artifacts: tuple[ArtifactFacts, ...]


@dataclass(frozen=True)
class BackfillReport:
    scanned_runs: int = 0
    parsed_runs: int = 0
    succeeded: int = 0
    created_runs: int = 0
    existing_runs: int = 0
    artifacts: int = 0
    dry_run: bool = True
    errors: tuple[str, ...] = ()
    differences: tuple[str, ...] = ()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise HistoricalRunError("duplicate JSON key")
        result[key] = value
    return result


def _read_json(path: Path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise HistoricalRunError(f"invalid {path.name}") from exc
    if not isinstance(value, dict):
        raise HistoricalRunError(f"{path.name} must be an object")
    return value


def _required(mapping, key, kind, label):
    if key not in mapping:
        raise HistoricalRunError(f"missing {label}")
    value = mapping[key]
    if kind is int and (type(value) is not int):
        raise HistoricalRunError(f"invalid {label}")
    if kind is not int and not isinstance(value, kind):
        raise HistoricalRunError(f"invalid {label}")
    return value


def _safe_docx(run_dir: Path, output_root: Path, raw: str) -> Path | None:
    if not raw:
        return None
    # Accept old absolute paths and paths recorded from a repository cwd, but
    # always re-anchor the tail below this exact run directory before reading.
    normalized = raw.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if run_dir.name in parts:
        index = len(parts) - 1 - parts[::-1].index(run_dir.name)
        tail = parts[index + 1:]
        if not tail:
            raise HistoricalRunError("invalid document.docx")
        candidate = run_dir.joinpath(*tail)
    else:
        candidate = run_dir / Path(raw)
    resolved = candidate.resolve()
    try:
        relative = resolved.relative_to(run_dir)
        relative_to_root = resolved.relative_to(output_root)
    except ValueError as exc:
        raise HistoricalRunError("document.docx escapes the run directory") from exc
    if not resolved.is_file() or resolved.is_symlink():
        raise HistoricalRunError("document.docx is not a regular in-run file")
    if any(part in {"", ".", ".."} for part in relative.parts):
        raise HistoricalRunError("invalid document.docx")
    # Resolve the root as well so a symlink cannot bypass the containment check.
    if output_root not in resolved.parents or relative_to_root.parts[0] != run_dir.name:
        raise HistoricalRunError("document.docx escapes output root")
    return resolved


def load_run_facts(run_dir: Path, output_root: Path) -> RunFacts:
    output_root = output_root.resolve()
    run_dir = run_dir.resolve()
    if run_dir.parent != output_root or run_dir.is_symlink():
        raise HistoricalRunError("run directory escapes output root")
    manifest_path = run_dir / "manifest.json"
    chapters_path = run_dir / "chapters.json"
    review_path = run_dir / "review.json"
    manifest = _read_json(manifest_path)
    chapters = _read_json(chapters_path)
    review = _read_json(review_path)
    run_id = _required(manifest, "run_id", str, "manifest.run_id")
    if not run_id or run_dir.name != run_id:
        raise HistoricalRunError("run id mismatch")
    topic = _required(manifest, "topic", str, "manifest.topic")
    repository = _required(manifest, "repository", str, "manifest.repository")
    repository_id = _required(manifest, "repository_id", int, "manifest.repository_id")
    repo_commit = _required(manifest, "repo_commit", str, "manifest.repo_commit")
    if not topic or not repository or repository_id < 1 or not SHA1.fullmatch(repo_commit):
        raise HistoricalRunError("invalid repository or topic facts")
    document = _required(manifest, "document", dict, "manifest.document")
    development = _required(manifest, "development", dict, "manifest.development")
    revision = _required(document, "revision", int, "manifest.document.revision")
    merge_commit = _required(development, "merge_commit", str, "manifest.development.merge_commit")
    external_id = _required(manifest, "external_id", str, "manifest.external_id")
    if revision < 0 or not (merge_commit == "" or SHA1.fullmatch(merge_commit)):
        raise HistoricalRunError("invalid revision or merge commit")
    for stage in STAGES:
        chapter = _required(chapters, stage, dict, f"chapters.{stage}")
        if chapter.get("stage") != stage:
            raise HistoricalRunError(f"invalid chapters.{stage}.stage")
    source_hash = _required(review, "source_hash", str, "review.source_hash")
    evidence_hash = _required(review, "evidence_hash", str, "review.evidence_hash")
    _required(review, "blockers", list, "review.blockers")
    _required(review, "word_ready", bool, "review.word_ready")
    document_source = _required(document, "source_hash", str, "manifest.document.source_hash")
    document_evidence = _required(document, "evidence_hash", str, "manifest.document.evidence_hash")
    if not SHA256.fullmatch(source_hash) or not SHA256.fullmatch(evidence_hash):
        raise HistoricalRunError("invalid review SHA-256")
    if source_hash != canonical_hash(chapters) or document_source != source_hash:
        raise HistoricalRunError("chapters source SHA-256 mismatch")
    if document_evidence != evidence_hash or not SHA256.fullmatch(document_evidence):
        raise HistoricalRunError("evidence SHA-256 mismatch")
    raw_docx = _required(document, "docx", str, "manifest.document.docx")
    docx = _safe_docx(run_dir, output_root, raw_docx)
    docx_path = docx.relative_to(output_root).as_posix() if docx else ""
    docx_sha256 = file_sha256(docx) if docx else ""
    artifacts = [
        ArtifactFacts(name.removesuffix(".json"), f"{run_id}/{name}", file_sha256(run_dir / name))
        for name in ("manifest.json", "chapters.json", "review.json")
    ]
    if docx:
        artifacts.append(ArtifactFacts("docx", docx_path, docx_sha256))
    return RunFacts(
        run_id, repository_id, repository, topic, repo_commit, revision,
        merge_commit, external_id, file_sha256(manifest_path),
        file_sha256(chapters_path), file_sha256(review_path),
        docx_path, docx_sha256, tuple(artifacts),
    )


def discover_runs(output_root: Path):
    root = output_root.resolve()
    if not root.is_dir():
        raise HistoricalRunError("output root is not a directory")
    for candidate in sorted(root.iterdir(), key=lambda item: item.name):
        if candidate.is_dir():
            yield candidate


def _database_url(explicit=None):
    url = explicit or os.environ.get("AGENT_CONTROL_DATABASE_URL", "")
    parsed = make_url(url)
    if parsed.drivername != "postgresql+asyncpg":
        raise ValueError("database URL must use postgresql+asyncpg")
    return url


def _index_values(facts: RunFacts):
    return {
        "run_id": facts.run_id, "repository_id": facts.repository_id,
        "repository": facts.repository, "repo_commit": facts.repo_commit,
        "document_revision": facts.document_revision,
        "merge_commit": facts.merge_commit, "external_id": facts.external_id,
        "manifest_sha256": facts.manifest_sha256,
        "chapters_sha256": facts.chapters_sha256,
        "review_sha256": facts.review_sha256, "docx_path": facts.docx_path,
        "docx_sha256": facts.docx_sha256,
    }


async def _write_run(database: Database, facts: RunFacts):
    created = existing = artifacts_created = 0
    differences = []
    async with database.session() as session:
        # This lock is required: UNIQUE(attempt_id,...) does not deduplicate NULLs.
        await session.execute(text(
            "SELECT pg_advisory_xact_lock(20261129,hashtext(:run_id))"
        ), {"run_id": facts.run_id})
        inserted = (await session.execute(text("""
            INSERT INTO runs(run_id,repository_id,topic,document_revision)
            VALUES(:run_id,:repository_id,:topic,:document_revision)
            ON CONFLICT(run_id) DO NOTHING RETURNING run_id
        """), {
            "run_id": facts.run_id, "repository_id": facts.repository_id,
            "topic": facts.topic, "document_revision": facts.document_revision,
        })).scalar_one_or_none()
        if inserted:
            created = 1
        else:
            existing = 1
            current = (await session.execute(text(
                "SELECT repository_id,topic,document_revision FROM runs WHERE run_id=:run_id"
            ), {"run_id": facts.run_id})).mappings().one()
            for field, expected in (
                ("repository_id", facts.repository_id), ("topic", facts.topic),
                ("document_revision", facts.document_revision),
            ):
                if current[field] != expected:
                    differences.append(f"{facts.run_id}:{field} conflict")
        index_inserted = (await session.execute(text("""
            INSERT INTO backfill_run_index(
              run_id,repository_id,repository,repo_commit,document_revision,
              merge_commit,external_id,manifest_sha256,chapters_sha256,review_sha256,
              docx_path,docx_sha256
            ) VALUES(
              :run_id,:repository_id,:repository,:repo_commit,:document_revision,
              :merge_commit,:external_id,:manifest_sha256,:chapters_sha256,:review_sha256,
              :docx_path,:docx_sha256
            ) ON CONFLICT(run_id) DO NOTHING RETURNING run_id
        """), _index_values(facts))).scalar_one_or_none()
        if not index_inserted:
            stored = (await session.execute(text(
                "SELECT * FROM backfill_run_index WHERE run_id=:run_id"
            ), {"run_id": facts.run_id})).mappings().one()
            for field, expected in _index_values(facts).items():
                if stored[field] != expected:
                    differences.append(f"{facts.run_id}:{field} conflict")
        for artifact in facts.artifacts:
            values = {
                "run_id": facts.run_id, "artifact_type": artifact.artifact_type,
                "path": artifact.path, "sha256": artifact.sha256,
            }
            current = (await session.execute(text("""
                SELECT path,source FROM artifacts
                WHERE run_id=:run_id AND attempt_id IS NULL
                  AND artifact_type=:artifact_type AND sha256=:sha256
            """), values)).mappings().first()
            if current is not None:
                if current["path"] != artifact.path or current["source"] != "backfill":
                    differences.append(f"{facts.run_id}:{artifact.artifact_type} conflict")
                continue
            inserted_artifact = (await session.execute(text("""
                INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source)
                VALUES(:run_id,NULL,:artifact_type,:path,:sha256,'backfill')
                ON CONFLICT DO NOTHING RETURNING id
            """), values)).scalar_one_or_none()
            if inserted_artifact is not None:
                artifacts_created += 1
    return created, existing, artifacts_created, tuple(differences)


async def backfill(output_root, dry_run=True, database_url=None) -> BackfillReport:
    root = Path(output_root)
    facts_by_run = []
    errors = []
    try:
        candidates = list(discover_runs(root))
    except HistoricalRunError as exc:
        return BackfillReport(dry_run=dry_run, errors=(str(exc),))
    scanned = len(candidates)
    for run_dir in candidates:
        try:
            facts_by_run.append(load_run_facts(run_dir, root))
        except HistoricalRunError as exc:
            errors.append(f"{run_dir.name}: {exc}")
        except (OSError, ValueError):
            errors.append(f"{run_dir.name}: invalid historical run")
    parsed = len(facts_by_run)
    if dry_run:
        return BackfillReport(
            scanned_runs=scanned, parsed_runs=parsed, dry_run=True, errors=tuple(errors),
        )
    if not facts_by_run:
        return BackfillReport(
            scanned_runs=scanned, parsed_runs=parsed, dry_run=False, errors=tuple(errors),
        )
    try:
        database = Database(ControlSettings(True, False, _database_url(database_url)))
    except Exception:
        return BackfillReport(
            scanned_runs=scanned, parsed_runs=parsed, dry_run=False,
            errors=tuple(errors + ["database initialization failed"]),
        )
    created = existing = artifacts = succeeded = 0
    differences = []
    try:
        for facts in facts_by_run:
            try:
                result = await _write_run(database, facts)
            except Exception:
                errors.append(f"{facts.run_id}: database write failed")
                continue
            succeeded += 1
            created += result[0]
            existing += result[1]
            artifacts += result[2]
            differences.extend(result[3])
    finally:
        await database.dispose()
    return BackfillReport(
        scanned_runs=scanned, parsed_runs=parsed, succeeded=succeeded,
        created_runs=created, existing_runs=existing, artifacts=artifacts,
        dry_run=False, errors=tuple(errors), differences=tuple(differences),
    )


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root")
    parser.add_argument("--write", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.output_root:
        print(json.dumps({"status": "blocked", "error": "explicit --output-root is required"}))
        return 2
    try:
        report = asyncio.run(backfill(args.output_root, dry_run=not args.write))
    except Exception:
        print(json.dumps({"status": "blocked", "error": "backfill could not be started"}))
        return 2
    payload = {
        "status": "dry_run" if report.dry_run else "completed",
        "scanned_runs": report.scanned_runs, "parsed_runs": report.parsed_runs,
        "succeeded": report.succeeded, "created_runs": report.created_runs,
        "existing_runs": report.existing_runs, "artifacts": report.artifacts,
        "errors": report.errors, "differences": report.differences,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 1 if report.errors or report.differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
