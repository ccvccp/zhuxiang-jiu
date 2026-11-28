# -*- coding: utf-8 -*-
"""研究项目池测试 (P4-17): 规模/三源覆盖/禁入过滤/验收契约/缺陷动态映射/幂等。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.cognition.research_pool import (
    BANNED_KEYWORDS,
    ResearchTask,
    admit_task,
    build_pool,
    from_capability_gaps,
    from_defects,
    from_external_intel,
)

import pytest


def _events():
    return [
        {"defect_id": "D-ENV-4090D-KERNELWARMUP", "status": "open"},
        {"defect_id": "D-ENV-4090D-FLASHINFER", "status": "open"},
        {"defect_id": "D-ENV-BJ6000-ED25519-FALSEOK", "status": "promoted"},
        {"defect_id": "D-ENV-BJ6000-UNKNOWNSTATE", "status": "open"},
        {"defect_id": "D-ENV-SEMANTIC-ROLE-TIER", "status": "archived"},
        {"defect_id": "D-ENV-SEMANTIC-BASELINE", "status": "archived"},
        {"defect_id": "D-ENV-NEW-FAMILY-X", "status": "open"},      # 模板未覆盖 → 通用模板
    ]


def test_pool_size_in_20_40_and_sources_covered():
    tasks, rejected = build_pool(_events())
    assert 20 <= len(tasks) <= 40, "方案要求 20-40 项, 当前 %d" % len(tasks)
    sources = {t.source for t in tasks}
    assert sources == {"defect_driven", "profile_driven", "external_intel"}
    assert not rejected


def test_every_task_has_id_acceptance_quota():
    tasks, _ = build_pool(_events())
    ids = [t.id for t in tasks]
    assert len(ids) == len(set(ids)) and all(i.startswith("R-") for i in ids)
    for t in tasks:
        assert t.acceptance and all(a.strip() for a in t.acceptance), t.id
        assert t.gpu_hours >= 0
        assert t.motivation.strip() and t.origin.strip()


def test_banned_direction_rejected():
    bad = ResearchTask(id="R-X", source="external_intel", origin="x",
                       title="自建冷链前置仓调度硬件研究", motivation="物理重资产",
                       acceptance=["报告"])
    ok, reason = admit_task(bad)
    assert ok is False and "BANNED_DIRECTION" in reason
    ok2, reason2 = admit_task(ResearchTask(
        id="R-Y", source="profile_driven", origin="x", title="PSI 探针",
        motivation="分布漂移", acceptance=["实现+测试"]))
    assert ok2 is True


def test_no_acceptance_rejected_and_dedup():
    noacc = ResearchTask(id="R-Z", source="profile_driven", origin="x",
                         title="无验收任务", motivation="x", acceptance=[])
    assert admit_task(noacc)[1] == "NO_ACCEPTANCE(验收标准缺失或为空)"
    dup = ResearchTask(id="R-W", source="profile_driven", origin="x",
                       title="PSI 探针", motivation="x", acceptance=["a"])
    assert admit_task(dup, existing_titles={"PSI 探针"})[1] == "DUPLICATE_TITLE"


def test_defect_driven_dynamic_mapping():
    events = _events()
    tasks = from_defects(events)
    titles = " || ".join(t.title for t in tasks)
    # 模板命中 + 未知 open 家族走通用模板 + H-01/H-02 就绪包
    assert "kernel_warmup" in titles
    assert "D-ENV-NEW-FAMILY-X" in titles                       # 通用模板回填 defect_id
    assert any(t.origin == "H-01" for t in tasks)
    assert any(t.origin == "H-02" for t in tasks)
    # archived 语义知识不生成根因任务
    assert "D-ENV-SEMANTIC-BASELINE" not in titles


def test_human_gate_on_paper_facing_task():
    tasks = from_external_intel()
    ai_sci = [t for t in tasks if "AI Scientist" in t.title]
    assert ai_sci and ai_sci[0].human_gate is True               # 论文面向 → 人工复核位
    assert all(not t.human_gate for t in from_capability_gaps())  # 工程类不设人工闸


def test_build_pool_idempotent_shape():
    t1, r1 = build_pool(_events())
    t2, r2 = build_pool(_events())
    assert [x.id for x in t1] == [x.id for x in t2]
    assert [x.title for x in t1] == [x.title for x in t2]


def test_banned_keywords_constant_exists():
    assert "冷链" in BANNED_KEYWORDS and "前置仓" in BANNED_KEYWORDS
