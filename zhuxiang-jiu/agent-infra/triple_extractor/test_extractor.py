"""triple_extractor 测试: 规则引擎 / LLM mock(含坏输出降级) / 真实 git log 端到端"""
import json
import os
import sys
from pathlib import Path

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # agent-infra/

from triple_extractor.extractor import (  # noqa: E402
    TripleCandidate, TripleExtractor, dedupe,
)
from triple_extractor.git_source import collect_git_log  # noqa: E402
from knowledge_query import EvolutionKnowledgeBase  # noqa: E402

REPO = Path(HERE).parents[2]  # D:\网站架构设计


class TestRulesExtractor:
    def test_default_kb_load_no_crash(self):
        """回归: 不传 kb(默认加载)不得崩溃——ECS 联调实锤的 kb=None 缺陷"""
        ex = TripleExtractor()
        assert len(ex.kb._triples) >= 30

    ex = TripleExtractor(EvolutionKnowledgeBase.load())

    def test_extract_fix_with_entities(self):
        text = "修复 immutable_cache 导致的图片加载问题, 改用 chunk_rename_new_url 方案"
        cands = self.ex.extract_rules(text, timestamp="2026-10-19T20:00:00")
        assert cands, "应抽出候选"
        fix = [c for c in cands if c.predicate == "fixApplied"]
        assert fix and fix[0].subject in ("immutable_cache", "chunk_rename_new_url")
        assert all(c.confidence == 0.6 for c in cands)

    def test_alias_normalized(self):
        text = "批次号生成器存在缺陷, 已修复"
        cands = self.ex.extract_rules(text)
        assert any(c.subject == "batch_id_generator" for c in cands)

    def test_no_trigger_no_candidates(self):
        assert self.ex.extract_rules("日常提交: 文档润色") == []

    def test_predicate_enum_enforced(self):
        with pytest.raises(Exception):
            TripleCandidate(subject="aa", predicate="hacked", object="bb")

    def test_dedupe_keeps_best(self):
        c1 = TripleCandidate(subject="xx", predicate="fixApplied", object="yy",
                             confidence=0.6, timestamp="2026-10-19T10:00:00")
        c2 = TripleCandidate(subject="xx", predicate="fixApplied", object="yy",
                             confidence=0.9, timestamp="2026-10-19T11:00:00")
        assert [c.confidence for c in dedupe([c1, c2])] == [0.9]


class MockLLM:
    def __init__(self, payload: str) -> None:
        self.payload = payload

    def complete(self, system: str, user: str) -> str:
        return self.payload


class TestLLMMode:
    def test_llm_valid_output(self):
        good = json.dumps([{"subject": "spa_bundle", "predicate": "hasDefect",
                            "object": "emoji_only_hot_card", "confidence": 0.95}])
        ex = TripleExtractor(EvolutionKnowledgeBase.load(), llm=MockLLM(good))
        r = ex.extract("任意文本")
        assert r.ok and r.mode == "llm" and len(r.candidates) == 1
        assert r.candidates[0].confidence == 0.95

    def test_llm_code_fence_stripped(self):
        good = "```json\n[{\"subject\":\"spa_bundle\",\"predicate\":\"fixApplied\",\"object\":\"app_html_patch_injection\",\"confidence\":0.8}]\n```"
        ex = TripleExtractor(EvolutionKnowledgeBase.load(), llm=MockLLM(good))
        r = ex.extract("x")
        assert r.mode == "llm" and r.candidates[0].object == "app_html_patch_injection"

    def test_llm_bad_output_fallback_to_rules(self):
        ex = TripleExtractor(EvolutionKnowledgeBase.load(),
                             llm=MockLLM("今天天气不错"))
        r = ex.extract("修复 immutable_cache 缓存问题")
        assert r.ok and r.mode == "llm->rules" and "校验失败" in (r.error or "")
        assert any(c.predicate == "fixApplied" for c in r.candidates)

    def test_llm_bad_predicate_fallback(self):
        bad = json.dumps([{"subject": "spa_bundle", "predicate": "wrong",
                           "object": "x", "confidence": 0.5}])
        ex = TripleExtractor(EvolutionKnowledgeBase.load(), llm=MockLLM(bad))
        r = ex.extract("文本")
        assert r.mode == "llm->rules"

    def test_result_contract(self):
        good = "[]"
        ex = TripleExtractor(EvolutionKnowledgeBase.load(), llm=MockLLM(good))
        r = ex.extract("x")
        assert r.ok and r.candidates == []

    def test_llm_timeout_fallback(self):
        """回归: LLM 网络层超时/异常必须降级而非崩溃(ECS 联调实锤)"""
        class TimeoutLLM:
            def complete(self, system, user):
                raise TimeoutError("read timed out")
        ex = TripleExtractor(EvolutionKnowledgeBase.load(), llm=TimeoutLLM())
        r = ex.extract("修复 immutable_cache 缓存问题")
        assert r.ok and r.mode == "llm->rules" and "TimeoutError" in (r.error or "")
        assert any(c.predicate == "fixApplied" for c in r.candidates)


class TestGitSource:
    def test_collect_real_git_log(self):
        entries = collect_git_log(REPO, limit=10)
        assert len(entries) >= 5, "真实仓库应取到提交"
        assert all(e.hash and e.date and e.subject for e in entries)

    def test_failsoft_on_bad_repo(self, tmp_path):
        assert collect_git_log(tmp_path / "notexist") == []

    def test_end_to_end_git_to_candidates(self):
        """端到端: 真实 git log -> 规则抽取 -> 合法候选(不写库)

        # 规则引擎的能力边界(设计使然): 仅在"已知实体词典"命中时产出,
        # 新实体发现是 LLM 模式的职责——此处验证管线稳定性与合法性,
        # 并用"真实提交+注入已知实体文本"验证混合流。
        """
        kb = EvolutionKnowledgeBase.load()
        ex = TripleExtractor(kb)
        total = 0
        for entry in collect_git_log(REPO, limit=30):
            for c in ex.extract_rules(entry.text, timestamp=entry.date,
                                      source_ref=f"git:{entry.hash}"):
                total += 1
                assert 2 <= len(c.subject) <= 64 and c.predicate in {
                    "hasDefect", "rootCause", "fixApplied", "resolvedBy",
                    "deprecatedIn", "replacedBy", "introducedRule"}
        # 混合流: 真实提交文本 + 含已知实体的描述 -> 必产出
        mixed = collect_git_log(REPO, limit=1)[0].text + \
            "; 修复 immutable_cache 缓存问题"
        assert ex.extract_rules(mixed, timestamp=mixed and "2026-10-19T20:00:00")
        print(f"\n[端到端] 最近30条提交(规则模式, 已知实体命中) -> {total} 条候选")
