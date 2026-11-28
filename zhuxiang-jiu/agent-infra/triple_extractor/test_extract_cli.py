"""extract_cli 测试: 抽取输出/合并去重/合并后可加载(临时库隔离)"""
import json
import os
import sys
from pathlib import Path

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import extract_cli  # noqa: E402
from knowledge_query import EvolutionKnowledgeBase  # noqa: E402


@pytest.fixture()
def isolated_log(tmp_path, monkeypatch):
    """临时知识库: 复制真实库, merge 操作只影响副本"""
    fake = tmp_path / "evolution_log.json"
    real = Path(HERE).parent / "evolution_log.json"
    fake.write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(extract_cli, "EVOLUTION_LOG", fake)
    return fake


class TestCLI:
    def test_text_extract_prints_candidates(self, capsys):
        rc = extract_cli.main(["--text", "修复 immutable_cache 导致图片被拦的问题"])
        out = capsys.readouterr().out
        assert rc == 0 and "候选" in out

    def test_no_input_returns_2(self):
        assert extract_cli.main([]) == 2

    def test_merge_dedup_and_reloadable(self, isolated_log, tmp_path):
        cand_file = tmp_path / "c.json"
        cand_file.write_text(json.dumps([
            {"subject": "cli_test_entity", "predicate": "fixApplied",
             "object": "cli_fix", "confidence": 0.8,
             "timestamp": "2026-10-19T21:00:00", "sourceRef": "test"},
            # 与库中已存在三元组重复(应被跳过)
            {"subject": "spa_bundle", "predicate": "introducedRule",
             "object": "selector_wildcard_rule", "confidence": 1.0,
             "timestamp": "2026-10-19T21:00:00", "sourceRef": "dup"},
        ], ensure_ascii=False), encoding="utf-8")
        rc = extract_cli.main(["--merge", str(cand_file)])
        assert rc == 0
        kb = EvolutionKnowledgeBase.load(str(isolated_log))
        assert any(t.subject == "cli_test_entity" for t in kb._triples)
        assert sum(1 for t in kb._triples
                   if (t.subject, t.predicate, t.object)
                   == ("spa_bundle", "introducedRule", "selector_wildcard_rule")) == 1
