# -*- coding: utf-8 -*-
"""第 71 章证据存储: 引用规范化 / 防路径穿越 / sha256 与原子写入。"""
from __future__ import annotations

import hashlib

import pytest

from hive.artifacts import ArtifactError, LocalArtifactStore, normalize_ref


@pytest.fixture
def store(tmp_path) -> LocalArtifactStore:
    return LocalArtifactStore(tmp_path)


def test_root_must_exist(tmp_path):
    with pytest.raises(ArtifactError):
        LocalArtifactStore(tmp_path / "missing")


def test_normalize_ref_accepts_plain_and_file_prefix():
    assert normalize_ref("reports/a.md") == "reports/a.md"
    assert normalize_ref("file:reports/a.md") == "reports/a.md"


def test_normalize_ref_rejects_other_schemes():
    for ref in ("branch:main", "patch:001.diff", "report:x.md", "http://x/y"):
        with pytest.raises(ArtifactError):
            normalize_ref(ref)


def test_normalize_ref_rejects_empty():
    for ref in ("", "   ", "file:", "file:   "):
        with pytest.raises(ArtifactError):
            normalize_ref(ref)


def test_write_read_roundtrip(store):
    meta = store.write("reports/a.md", "你好 hive".encode("utf-8"))
    assert meta["artifact"] == "file:reports/a.md"
    assert meta["hash"] == hashlib.sha256("你好 hive".encode("utf-8")).hexdigest()
    assert meta["size"] == len("你好 hive".encode("utf-8"))
    assert store.read("file:reports/a.md").decode("utf-8") == "你好 hive"
    assert store.exists("file:reports/a.md") is True


def test_sha256_matches_reference(store):
    data = b"abc" * 1000
    store.write("d.bin", data)
    assert store.sha256("d.bin") == hashlib.sha256(data).hexdigest()
    assert store.size("d.bin") == len(data)


def test_mtime_is_timezone_aware(store):
    store.write("t.txt", b"t")
    assert store.mtime("t.txt").tzinfo is not None


def test_to_ref_is_relative(store):
    path = store.root / "x" / "y.txt"
    assert store.to_ref(path) == "file:x/y.txt"


def test_traversal_is_blocked(store):
    with pytest.raises(ArtifactError):
        store.resolve("file:../outside.txt")
    # 越界按"不存在"处理, 不泄露根路径
    assert store.exists("file:../outside.txt") is False


def test_missing_file_raises(store):
    with pytest.raises(ArtifactError):
        store.sha256("file:nope.bin")
    assert store.exists("file:nope.bin") is False


def test_scan_lists_written_refs(store):
    store.write("reports/a.md", b"a")
    store.write("reports/b.md", b"b")
    store.write("other/c.txt", b"c")
    assert store.scan("reports") == ["file:reports/a.md", "file:reports/b.md"]
    assert len(store.scan()) == 3


def test_write_is_atomic_no_tmp_left(store):
    store.write("atomic.txt", b"first")
    store.write("atomic.txt", b"second")
    assert store.read("atomic.txt") == b"second"
    assert list(store.root.rglob("*.tmp")) == []
