"""Librarian 上限/top-k/分类约束 + 日志脱敏测试。"""
import pytest

import db
from app import librarian_agent as lib
from config import CFG
from db import mask


def test_invalid_category_rejected():
    with pytest.raises(ValueError):
        lib.add_knowledge("t", "not_a_category", "c")


def test_cap_rejects_new(monkeypatch):
    monkeypatch.setattr(db, "query", lambda *a, **k: [{"n": CFG.KNOWLEDGE_MAX_ROWS}])
    assert lib.add_knowledge("t", "fault_case", "c") is None


def test_search_top_k_clamped_to_4(monkeypatch):
    captured = {}

    def fake_query(sql, params=None, **kw):
        captured["params"] = params
        return []

    monkeypatch.setattr(db, "query", fake_query)
    monkeypatch.setattr(CFG, "OPENAI_API_KEY", "")
    lib.search("命中率", top_k=50)
    assert captured["params"][-1] == 4


def test_embed_disabled_returns_none(monkeypatch):
    monkeypatch.setattr(CFG, "OPENAI_API_KEY", "")
    assert lib.embed("text") is None


def test_mask_secrets():
    s = mask("password=SuperSecret123 token: abc123 api_key=sk-xxxx")
    assert "SuperSecret123" not in s and "abc123" not in s and "sk-xxxx" not in s


def test_mask_pii():
    s = mask("联系 13812345678 或 someone@example.com 身份证110101199001011234")
    assert "13812345678" not in s
    assert "someone@example.com" not in s
    assert "110101199001011234" not in s