"""agent-infra 单元测试: 进化知识库 + 约束组装引擎

运行: cd zhuxiang-jiu && python -m pytest agent-infra/test_agent_infra.py -v
     (独立于 backend conftest, 不依赖 FastAPI 环境)
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from knowledge_query import EvolutionKnowledgeBase, Triple, _parse_ts  # noqa: E402
from constraint_assembler import (  # noqa: E402
    Constraint, SceneAmbiguityError, assemble_constraints,
    build_system_prompt, evaluate_condition, load_constraints,
)


# ============================================================
# 进化知识库
# ============================================================

class TestKnowledgeBase:
    kb = EvolutionKnowledgeBase.load()

    def test_load_and_stats(self):
        st = self.kb.stats()
        assert st["triples"] >= 25, "今日事故三元组应足量"
        assert st["aliases"] >= 5
        assert "fixApplied" in st["predicates"]

    def test_alias_normalization(self):
        assert self.kb.normalize("批次号生成器") == "batch_id_generator"
        assert self.kb.normalize("ECS_Local_Redis") == "ecs_local_redis"
        assert self.kb.normalize("unknown_entity") == "unknown_entity"

    def test_query_by_entity(self):
        hits = self.kb.query("immutable_cache")
        assert hits, "immutable_cache 应有关联事实"
        assert all(t.subject == "immutable_cache" or t.object == "immutable_cache"
                   for t in hits)

    def test_temporal_folding_dedup(self):
        """时序折叠: 同 predicate 仅保留最新(历史条目按需展开)"""
        folded = self.kb.query("checkout_flow", predicate="hasDefect")
        assert len(folded) == 1  # hasDefect 折叠为最新一条
        history = self.kb.query("checkout_flow", predicate="hasDefect",
                                include_history=True)
        assert len(history) == 2  # 展开后两条缺陷(totalqty + mock notfound)

    def test_score_decay(self):
        """置信度衰减: 新事实分高于等置信度的旧事实"""
        fresh = Triple("a", "hasDefect", "b", 0.5,
                       datetime.now(timezone.utc) - timedelta(days=1))
        old = Triple("a", "hasDefect", "c", 0.5,
                     datetime.now(timezone.utc) - timedelta(days=200))
        assert fresh.score > old.score

    def test_why_causal_chain(self):
        """因果链: 缺陷 -> 根因/修复 可追溯(文档核心卖点)"""
        chains = self.kb.why("immutable_cache")
        assert chains, "immutable_cache 应有缺陷链"
        chain = chains[0]
        assert chain["defect"]["predicate"] == "hasDefect"
        assert chain["fixes"], "应有 fixApplied 记录"

    def test_real_case_batch_id(self):
        """真实案例: 批次号缺陷 -> 被替换(schema_guarded_generator)"""
        hits = self.kb.query("batch_id_generator", include_history=True)
        preds = {t.predicate for t in hits}
        assert {"hasDefect", "replacedBy"} <= preds

    def test_max_age_filter(self):
        recent = self.kb.query("checkout_flow", max_age_days=1)
        assert recent, "今日事故应在 1 天窗口内"


# ============================================================
# 约束组装引擎
# ============================================================

class TestConditionDSL:
    def test_scene_eq(self):
        assert evaluate_condition('scene == "TOOL"', "TOOL", set())
        assert not evaluate_condition('scene == "TOOL"', "API", set())

    def test_scene_in(self):
        ok = evaluate_condition('scene in ["TOOL", "API"]', "API", set())
        assert ok
        assert not evaluate_condition('scene in ["TOOL"]', "DEPLOY", set())

    def test_tags_includes(self):
        assert evaluate_condition('tags includes "deploy"', "DEPLOY", {"deploy"})
        assert not evaluate_condition('tags includes "deploy"', "DEPLOY", set())

    def test_unknown_condition_rejected(self):
        with pytest.raises(ValueError):
            evaluate_condition('os.system("rm")', "TOOL", set())


class TestAssembler:
    cons = load_constraints()

    def test_constraints_loaded(self):
        ids = {c.id for c in self.cons}
        assert {"purity", "deploy-discipline", "dual-end-sync",
                "evolution-aware"} <= ids
        assert len(self.cons) >= 10

    def test_tool_scene_pulls_purity_and_deps(self):
        resolved, _ = assemble_constraints(self.cons, "TOOL", set())
        ids = {c.id for c in resolved}
        assert "purity" in ids
        assert "error-handling" in ids  # purity.requires 被递归拉取
        assert "deploy-discipline" not in ids  # 场景隔离

    def test_deploy_scene_pulls_project_rules(self):
        resolved, _ = assemble_constraints(self.cons, "DEPLOY", {"deploy"})
        ids = {c.id for c in resolved}
        assert {"deploy-discipline", "dual-end-sync", "evolution-aware"} <= ids

    def test_priority_ordering(self):
        resolved, _ = assemble_constraints(self.cons, "DEPLOY", {"deploy"})
        priorities = [c.priority for c in resolved]
        assert priorities == sorted(priorities, reverse=True)

    def test_conflict_resolution(self):
        """冲突消解: 高优先级胜出, 低优先级记录丢弃原因"""
        w2 = Constraint("winner", "高优先", ['scene == "TOOL"'], 100, ["loser"], [], "W")
        l2 = Constraint("loser", "低优先", ['scene == "TOOL"'], 10, [], [], "L")
        resolved, dropped = assemble_constraints([w2, l2], "TOOL", set())
        assert [c.id for c in resolved] == ["winner"]
        assert "winner" in dropped["loser"]

    def test_missing_require_tolerated_at_assemble(self):
        """组装期容错: requires 引用缺失依赖时跳过该依赖, 不中断组装
        (存在性硬校验在 load_constraints 层)"""
        bad = [Constraint("x", "d", ['scene == "TOOL"'], 10, [], ["ghost"], "T")]
        resolved, _ = assemble_constraints(bad, "TOOL", set())
        assert [c.id for c in resolved] == ["x"]

    def test_load_rejects_bad_requires(self, tmp_path):
        """加载期硬校验: requires 引用不存在的约束当场报错"""
        import yaml as _y
        bad = tmp_path / "bad.yaml"
        bad.write_text(_y.safe_dump({
            "id": "x", "activates_when": ['scene == "TOOL"'],
            "priority": 10, "requires": ["ghost"], "template": "T",
        }), encoding="utf-8")
        with pytest.raises(ValueError, match="ghost"):
            load_constraints(str(tmp_path))

    def test_empty_activation_raises_ambiguity(self):
        with pytest.raises(SceneAmbiguityError) as ei:
            assemble_constraints(self.cons, "UNKNOWN_SCENE", set())
        assert "TOOL" in ei.value.candidates

    def test_build_system_prompt_renders(self):
        result = build_system_prompt("API", {"versioned"}, constraints=self.cons)
        assert "竹香酒项目" in result.prompt
        assert "api-contract" in result.prompt
        assert "schema-mirror" in result.prompt  # requires 链
        assert "通用底线约束" in result.prompt
        assert "evolution-aware" in result.activated

    def test_new_scene_zero_touch_extension(self):
        """新场景零侵入: 动态注入 MQ_PRODUCER 约束无需改引擎"""
        mq = Constraint("mq-producer", "至少一次投递",
                        ['scene == "MQ_PRODUCER"'], 90, [], ["error-handling"],
                        "必须实现发送确认; 消息体含幂等键; 失败入死信队列")
        resolved, _ = assemble_constraints(self.cons + [mq], "MQ_PRODUCER", set())
        ids = {c.id for c in resolved}
        assert "mq-producer" in ids and "error-handling" in ids
