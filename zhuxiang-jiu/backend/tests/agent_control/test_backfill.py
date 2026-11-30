import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from scripts.backfill_agent_runs import backfill, main as backfill_main
from scripts.verify_agent_backfill import verify_backfill


pytestmark = pytest.mark.postgres
STAGES = ("planning", "design", "deployment", "acceptance")
SECRET = "BACKFILL_SECRET_CANARY"


def canonical_hash(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def tree_hashes(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file()
    }


def write_run(root, run_id="run-1", **overrides):
    run_dir = root / run_id
    run_dir.mkdir(parents=True)
    docx = run_dir / "document.docx"
    docx.write_bytes(b"historical-docx")
    chapters = {
        stage: {"stage": stage, "generation": "rule", "content": {}}
        for stage in STAGES
    }
    manifest = {
        "schema_version": "1.0",
        "run_id": run_id,
        "topic": "historical topic",
        "repository": "example/repository",
        "repository_id": 42,
        "repo_commit": "a" * 40,
        "generation": "rule",
        "document": {
            "revision": 3,
            "source_hash": canonical_hash(chapters),
            "evidence_hash": "b" * 64,
            "docx": str(docx),
        },
        "development": {"merge_commit": "c" * 40},
        "external_id": "issue:42",
    }
    manifest.update(overrides)
    review = {
        "schema_version": "1.0",
        "source_hash": canonical_hash(chapters),
        "evidence_hash": "b" * 64,
        "blockers": [],
        "warnings": [],
        "word_ready": True,
    }
    for name, payload in (
        ("manifest.json", manifest), ("chapters.json", chapters), ("review.json", review),
    ):
        (run_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    return run_dir


@pytest.fixture
def historical_run(tmp_path):
    return write_run(tmp_path / "output")


async def test_default_dry_run_never_connects_or_changes_files(historical_run, monkeypatch):
    monkeypatch.setenv("AGENT_CONTROL_DATABASE_URL", SECRET + "://invalid")
    before = tree_hashes(historical_run)
    report = await backfill(historical_run.parent)
    assert report.dry_run is True
    assert report.scanned_runs == 1
    assert report.created_runs == 0
    assert report.errors == ()
    assert tree_hashes(historical_run) == before


async def test_backfill_is_repeatable_concurrent_and_does_not_modify_files(db, historical_run):
    before = tree_hashes(historical_run)
    first = await backfill(historical_run.parent, dry_run=False)
    replay = await backfill(historical_run.parent, dry_run=False)
    concurrent = await asyncio.gather(*[
        backfill(historical_run.parent, dry_run=False) for _ in range(8)
    ])
    assert first.created_runs == 1
    assert first.artifacts == 4
    assert replay.created_runs == 0
    assert replay.existing_runs == 1
    assert replay.artifacts == 0
    assert all(item.created_runs == 0 and item.artifacts == 0 for item in concurrent)
    assert tree_hashes(historical_run) == before
    assert (await verify_backfill(historical_run.parent)).differences == ()
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM runs"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM artifacts"))).scalar_one() == 4
        rows = (await session.execute(text(
            "SELECT artifact_type,path,source FROM artifacts ORDER BY artifact_type"
        ))).mappings().all()
        assert all(row["source"] == "backfill" for row in rows)
        assert all(not Path(row["path"]).is_absolute() and ".." not in Path(row["path"]).parts for row in rows)
        index = (await session.execute(text(
            "SELECT repository,repo_commit,merge_commit,external_id FROM backfill_run_index"
        ))).mappings().one()
        assert dict(index) == {
            "repository": "example/repository", "repo_commit": "a" * 40,
            "merge_commit": "c" * 40, "external_id": "issue:42",
        }


async def test_existing_run_and_artifact_conflicts_are_not_overwritten(db, historical_run):
    docx_hash = hashlib.sha256((historical_run / "document.docx").read_bytes()).hexdigest()
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic,document_revision) "
            "VALUES('run-1',99,'live topic',9)"
        ))
        await session.execute(text(
            "INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source) "
            "VALUES('run-1',NULL,'docx','live/document.docx',:sha,'live')"
        ), {"sha": docx_hash})
    report = await backfill(historical_run.parent, dry_run=False)
    assert report.created_runs == 0
    assert report.differences
    async with db.session() as session:
        run = (await session.execute(text(
            "SELECT repository_id,topic,document_revision FROM runs WHERE run_id='run-1'"
        ))).mappings().one()
        assert dict(run) == {"repository_id": 99, "topic": "live topic", "document_revision": 9}
        artifact = (await session.execute(text(
            "SELECT path,source FROM artifacts WHERE run_id='run-1' AND artifact_type='docx' AND sha256=:sha"
        ), {"sha": docx_hash}))
        artifact = artifact.mappings().one()
        assert dict(artifact) == {"path": "live/document.docx", "source": "live"}
    assert any("repository_id" in item or "document_revision" in item for item in report.differences)


@pytest.mark.parametrize("bad_path", ["../outside.docx", "run-1/../../outside.docx"])
async def test_docx_path_traversal_is_rejected_without_writes(db, tmp_path, bad_path):
    root = tmp_path / "output"
    outside = tmp_path / "outside.docx"
    outside.write_bytes(b"outside")
    run_dir = root / "run-1"
    run_dir.mkdir(parents=True)
    historical = write_run(tmp_path / "fixture")
    manifest = json.loads((historical / "manifest.json").read_text(encoding="utf-8"))
    for name in ("manifest.json", "chapters.json", "review.json"):
        target = run_dir / name
        if name == "manifest.json":
            manifest["document"]["docx"] = bad_path
            target.write_text(json.dumps(manifest), encoding="utf-8")
        else:
            target.write_bytes((historical / name).read_bytes())
    before = outside.read_bytes()
    report = await backfill(root, dry_run=False)
    assert report.errors
    assert outside.read_bytes() == before
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM runs"))).scalar_one() == 0


async def test_run_id_mismatch_and_invalid_source_hash_are_reported(db, tmp_path):
    root = tmp_path / "output"
    run = write_run(root, run_id="run-1", run_id_override="ignored")
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    manifest["run_id"] = "different-run"
    (run / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    mismatch = await backfill(root, dry_run=False)
    assert mismatch.errors
    manifest["run_id"] = "run-1"
    (run / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    review = json.loads((run / "review.json").read_text(encoding="utf-8"))
    review["source_hash"] = "f" * 64
    (run / "review.json").write_text(json.dumps(review), encoding="utf-8")
    invalid_hash = await backfill(root, dry_run=False)
    assert invalid_hash.errors
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM runs"))).scalar_one() == 0


async def test_missing_facts_are_never_treated_as_matching(historical_run):
    manifest_path = historical_run / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["external_id"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    report = await backfill(historical_run.parent)
    verification = await verify_backfill(historical_run.parent)
    assert report.errors
    assert any("external_id" in item for item in report.errors)
    assert verification.differences
    assert any("external_id" in item for item in verification.differences)
    assert verification.safe_to_switch is False


@pytest.mark.parametrize(
    ("statement", "field"),
    [
        ("UPDATE runs SET repository_id=77 WHERE run_id='run-1'", "repository_id"),
        ("UPDATE runs SET document_revision=8 WHERE run_id='run-1'", "document_revision"),
        ("UPDATE backfill_run_index SET repo_commit=:value WHERE run_id='run-1'", "repo_commit"),
        ("UPDATE backfill_run_index SET merge_commit=:value WHERE run_id='run-1'", "merge_commit"),
        ("UPDATE backfill_run_index SET external_id='other' WHERE run_id='run-1'", "external_id"),
        ("UPDATE backfill_run_index SET docx_sha256=:value WHERE run_id='run-1'", "docx_sha256"),
    ],
)
async def test_verify_reports_repository_revision_merge_docx_and_external_differences(
    db, historical_run, statement, field,
):
    await backfill(historical_run.parent, dry_run=False)
    value = ("d" * 40) if field in {"repo_commit", "merge_commit"} else ("e" * 64)
    async with db.session() as session:
        await session.execute(text(statement), {"value": value})
    verification = await verify_backfill(historical_run.parent)
    assert verification.safe_to_switch is False
    assert any(field in item for item in verification.differences)


async def test_verify_reports_missing_and_extra_runs_and_artifacts(db, historical_run):
    await backfill(historical_run.parent, dry_run=False)
    async with db.session() as session:
        await session.execute(text("DELETE FROM artifacts WHERE artifact_type='review'"))
    missing_artifact = await verify_backfill(historical_run.parent)
    assert any("review" in item for item in missing_artifact.differences)
    async with db.session() as session:
        await session.execute(text("DELETE FROM artifacts WHERE run_id='run-1'"))
        await session.execute(text("DELETE FROM runs WHERE run_id='run-1'"))
    missing_run = await verify_backfill(historical_run.parent)
    assert missing_run.safe_to_switch is False
    assert any("run-1" in item for item in missing_run.differences)


async def test_error_is_sanitized_and_other_runs_continue(db, tmp_path):
    root = tmp_path / "output"
    good = write_run(root, "good-run")
    bad = write_run(root, "bad-run")
    (bad / "manifest.json").write_text('{"run_id":"bad-run", "secret":"' + SECRET + '"}', encoding="utf-8")
    report = await backfill(root, dry_run=False)
    assert report.created_runs == 1
    assert report.errors
    assert SECRET not in repr(report)
    assert tree_hashes(good)


def test_cli_write_requires_explicit_output_root(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_CONTROL_DATABASE_URL", SECRET)
    assert backfill_main(["--write"]) == 2
    output = capsys.readouterr().out
    assert SECRET not in output
    assert "output-root" in output


def test_linear_backfill_migration_is_declared():
    migration = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "20261129_07_agent_control_backfill.py"
    assert migration.is_file()
    namespace = {}
    exec(compile(migration.read_text(encoding="utf-8"), str(migration), "exec"), namespace)
    assert namespace["revision"] == "20261129_07"
    assert namespace["down_revision"] == "20261129_06"


async def test_scanned_parsed_and_succeeded_counts_are_distinct(db, tmp_path):
    root = tmp_path / "output"
    write_run(root, "good-run")
    bad = write_run(root, "bad-run")
    (bad / "manifest.json").write_text("{}", encoding="utf-8")

    dry_run = await backfill(root)
    assert dry_run.scanned_runs == 2
    assert dry_run.parsed_runs == 1
    assert dry_run.succeeded == 0
    assert dry_run.errors

    written = await backfill(root, dry_run=False)
    assert written.scanned_runs == 2
    assert written.parsed_runs == 1
    assert written.succeeded == 1
    assert written.created_runs == 1


async def test_verify_reports_extra_backfill_run_index_and_artifact(db, historical_run):
    await backfill(historical_run.parent, dry_run=False)
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic,document_revision) "
            "VALUES('extra-run',42,'extra',3)"
        ))
    extra_run = await verify_backfill(historical_run.parent)
    assert extra_run.safe_to_switch is False
    assert any("extra-run" in item and "extra run" in item for item in extra_run.differences)

    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO backfill_run_index(
              run_id,repository_id,repository,repo_commit,document_revision,
              merge_commit,external_id,manifest_sha256,chapters_sha256,review_sha256,
              docx_path,docx_sha256
            )
            SELECT 'extra-run',repository_id,repository,repo_commit,document_revision,
              merge_commit,external_id,manifest_sha256,chapters_sha256,review_sha256,
              docx_path,docx_sha256
            FROM backfill_run_index WHERE run_id='run-1'
        """))
    extra_index = await verify_backfill(historical_run.parent)
    assert extra_index.safe_to_switch is False
    assert any("extra-run" in item and "extra backfill index" in item for item in extra_index.differences)

    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source)
            SELECT 'extra-run',NULL,artifact_type,path,sha256,'backfill'
            FROM artifacts WHERE run_id='run-1' AND artifact_type='manifest'
        """))
    extra_artifact = await verify_backfill(historical_run.parent)
    assert extra_artifact.safe_to_switch is False
    assert any("extra-run" in item and "extra backfill artifact" in item for item in extra_artifact.differences)
    assert extra_artifact.indexed_artifacts == 5


async def test_verify_empty_source_and_empty_database_cannot_switch(db, tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    verification = await verify_backfill(root)
    assert verification.source_runs == 0
    assert verification.indexed_runs == 0
    assert verification.safe_to_switch is False
    assert any("source is empty" in item for item in verification.differences)


async def test_verify_empty_source_and_nonempty_database_cannot_switch(db, tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic,document_revision) "
            "VALUES('extra-run',42,'extra',3)"
        ))
    verification = await verify_backfill(root)
    assert verification.source_runs == 0
    assert verification.safe_to_switch is False
    assert any("source is empty" in item for item in verification.differences)
    assert any("extra-run" in item and "extra run" in item for item in verification.differences)
