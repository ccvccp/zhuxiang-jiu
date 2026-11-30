import copy
import hashlib
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from docx import Document

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import orchestrator
from contracts import DOCX_NAME, load_json, source_hash
from orchestrator import update_chapters
from render_docx import render_document, validate_docx
from test_render_docx import _prepare_run


def _delivered_run(tmp_path):
    run_dir = tmp_path / "online-run"
    _prepare_run(run_dir)
    render_document(run_dir)
    return run_dir


def _valid_planning_update(run_dir, text="更新后的真实目标"):
    chapters = load_json(run_dir / "chapters.json")
    content = copy.deepcopy(chapters["planning"]["content"])
    content["scope"] = [*content["scope"], text]
    return {"planning": {"content": content}}


def test_chapter_edit_invalidates_old_word_and_rerenders_consistently(tmp_path, monkeypatch):
    run_dir = _delivered_run(tmp_path)
    chapters = load_json(run_dir / "chapters.json")
    manifest = load_json(run_dir / "manifest.json")
    old_revision = manifest["document"]["revision"]
    historical = run_dir / "revisions" / f"R{old_revision:04d}" / DOCX_NAME
    historical_bytes = historical.read_bytes()
    observed = []
    real_invalidate = orchestrator.invalidate_delivery
    real_save = orchestrator._save_review_and_render

    def checked_invalidate(*args, **kwargs):
        result = real_invalidate(*args, **kwargs)
        observed.append((result["document"]["status"], (run_dir / DOCX_NAME).exists()))
        return result

    def checked_save(*args, **kwargs):
        assert observed == [("stale", False)]
        return real_save(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "invalidate_delivery", checked_invalidate)
    monkeypatch.setattr(orchestrator, "_save_review_and_render", checked_save)
    updated = update_chapters(
        run_dir,
        manifest["document"]["revision"],
        source_hash(chapters),
        _valid_planning_update(run_dir),
    )

    saved_chapters = load_json(run_dir / "chapters.json")
    review = load_json(run_dir / "review.json")
    current_docx = run_dir / DOCX_NAME
    assert updated["document"]["source_hash"] == source_hash(saved_chapters)
    assert updated["document"]["revision"] == old_revision + 1
    assert updated["review"]["word_ready"] is True
    assert review["source_hash"] == source_hash(saved_chapters)
    assert current_docx.is_file() and validate_docx(current_docx) == []
    text = "\n".join(paragraph.text for paragraph in Document(current_docx).paragraphs)
    assert "更新后的真实目标" in text
    assert historical.read_bytes() == historical_bytes
    new_revision = run_dir / "revisions" / f"R{old_revision + 1:04d}" / DOCX_NAME
    assert new_revision.read_bytes() == current_docx.read_bytes()
    assert hashlib.sha256(historical_bytes).digest() != hashlib.sha256(new_revision.read_bytes()).digest()


def test_stale_revision_and_source_hash_are_rejected_inside_lock(tmp_path, monkeypatch):
    run_dir = _delivered_run(tmp_path)
    chapters = load_json(run_dir / "chapters.json")
    manifest = load_json(run_dir / "manifest.json")
    before = (run_dir / "chapters.json").read_bytes()
    lock_reads = []
    real_load = orchestrator.load_json

    def checked_load(path):
        value = real_load(path)
        if str(path).endswith(("manifest.json", "chapters.json", "evidence.json")):
            lock_reads.append(str(path).rsplit(os.sep, 1)[-1])
        return value

    monkeypatch.setattr(orchestrator, "load_json", checked_load)
    with pytest.raises(ValueError, match="revision"):
        update_chapters(run_dir, manifest["document"]["revision"] + 1, source_hash(chapters), {})
    with pytest.raises(ValueError, match="source hash"):
        update_chapters(run_dir, manifest["document"]["revision"], "0" * 64, _valid_planning_update(run_dir))
    assert lock_reads[:3] == ["manifest.json", "chapters.json", "evidence.json"]
    assert (run_dir / "chapters.json").read_bytes() == before


@pytest.mark.parametrize("updates,match", [
    ({}, "至少一个"),
    ({"review": {"content": {}}}, "只能修改"),
    ({"planning": {"generation": "external"}}, "content"),
    ({"planning": {"content": {}, "status": "completed"}}, "content"),
    ({"manifest": {"content": {}}}, "只能修改"),
    ({"acceptance": {"content": [], "evidence": []}}, "content"),
])
def test_unknown_or_forbidden_fields_are_rejected(tmp_path, updates, match):
    run_dir = _delivered_run(tmp_path)
    chapters = load_json(run_dir / "chapters.json")
    revision = load_json(run_dir / "manifest.json")["document"]["revision"]
    with pytest.raises(ValueError, match=match):
        update_chapters(run_dir, revision, source_hash(chapters), updates)


def test_complete_content_is_required_and_generation_is_preserved(tmp_path):
    run_dir = _delivered_run(tmp_path)
    chapters = load_json(run_dir / "chapters.json")
    revision = load_json(run_dir / "manifest.json")["document"]["revision"]
    with pytest.raises(ValueError, match="章节校验失败"):
        update_chapters(run_dir, revision, source_hash(chapters), {"planning": {"content": {"scope": ["不完整"]}}})
    updated = update_chapters(run_dir, revision, source_hash(chapters), _valid_planning_update(run_dir))
    assert updated["review"]["word_ready"] is True
    assert load_json(run_dir / "chapters.json")["planning"]["generation"] == chapters["planning"]["generation"]


def test_acceptance_passed_without_evidence_is_blocked_and_word_is_not_delivered(tmp_path):
    run_dir = _delivered_run(tmp_path)
    chapters = load_json(run_dir / "chapters.json")
    manifest = load_json(run_dir / "manifest.json")
    content = copy.deepcopy(chapters["acceptance"]["content"])
    content["conclusion"] = "passed"
    content["mode"] = "plan"
    content["evidence"] = []

    updated = update_chapters(
        run_dir,
        manifest["document"]["revision"],
        source_hash(chapters),
        {"acceptance": {"content": content}},
    )

    assert updated["review"]["word_ready"] is False
    assert any("验收结论与真实证据不一致" in blocker for blocker in updated["review"]["blockers"])
    assert updated["document"]["status"] == "stale"
    assert not (run_dir / DOCX_NAME).exists()
    assert (run_dir / "revisions" / "R0001" / DOCX_NAME).is_file()


def test_concurrent_same_base_revision_has_exactly_one_winner(tmp_path):
    run_dir = _delivered_run(tmp_path)
    chapters = load_json(run_dir / "chapters.json")
    manifest = load_json(run_dir / "manifest.json")
    revision = manifest["document"]["revision"]
    expected_hash = source_hash(chapters)

    def edit(marker):
        return update_chapters(run_dir, revision, expected_hash, _valid_planning_update(run_dir, marker))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(edit, marker) for marker in ("并发目标甲", "并发目标乙")]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result())
            except ValueError as exc:
                outcomes.append(exc)

    successes = [item for item in outcomes if isinstance(item, dict)]
    failures = [item for item in outcomes if isinstance(item, ValueError)]
    assert len(successes) == 1 and len(failures) == 1
    assert any(term in str(failures[0]) for term in ("revision", "source hash", "另一个生命周期写入者"))
    saved = load_json(run_dir / "chapters.json")
    markers = [marker for marker in ("并发目标甲", "并发目标乙") if marker in saved["planning"]["content"]["scope"]]
    assert len(markers) == 1
    assert load_json(run_dir / "manifest.json")["document"]["revision"] == revision + 1
    assert not (run_dir / ".lifecycle.lock").exists()


def test_noop_does_not_overwrite_revision_or_rerender(tmp_path):
    run_dir = _delivered_run(tmp_path)
    chapters = load_json(run_dir / "chapters.json")
    manifest = load_json(run_dir / "manifest.json")
    content = copy.deepcopy(chapters["planning"]["content"])
    original_docx = (run_dir / DOCX_NAME).read_bytes()
    updated = update_chapters(
        run_dir,
        manifest["document"]["revision"],
        source_hash(chapters),
        {"planning": {"content": content}},
    )
    assert updated == manifest
    assert (run_dir / DOCX_NAME).read_bytes() == original_docx
    assert not (run_dir / "revisions" / "R0002").exists()
