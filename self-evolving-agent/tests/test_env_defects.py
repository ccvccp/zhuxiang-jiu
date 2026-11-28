# -*- coding: utf-8 -*-
"""env_defects 模块测试 (P1-6): 契约完备性 / 评分公式 / 去重 / 密钥拒绝 / 导入闭环。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.perception.env_defects import (
    DEDUP_WINDOW_DAYS,
    DefectEvent,
    DefectEventStore,
    SEVERITY_WEIGHTS,
    build_events_from_env_patches,
    import_env_patches,
)

import pytest


def _sample_patches():
    return {
        "4090D": [
            "vllm 0.31.0 kernel_warmup.py:159 无守卫 import ... 已改 try/except 降级 no-op",
            "VLLM_USE_FLASHINFER_SAMPLER=0 必须随启动注入 ...",
        ],
        "BJ6000": ["a", "b", "c"],
        "role_baseline": "role=baseline 的实例被 tick() 探测+记账",
        "role_vs_tier": "tier-05 起 role 与 tier 解耦",
    }


def test_severity_formula_matches_weights():
    s = DefectEvent.compute_severity(impact=0.8, prevalence=0.9, confidence=0.95, fixability=0.8, risk=0.2)
    expected = (SEVERITY_WEIGHTS["impact"] * 0.8 + SEVERITY_WEIGHTS["prevalence"] * 0.9
                + SEVERITY_WEIGHTS["confidence"] * 0.95 + SEVERITY_WEIGHTS["fixability"] * 0.8
                - SEVERITY_WEIGHTS["risk"] * 0.2)
    assert s["score"] == pytest.approx(expected, abs=1e-4)
    assert s["score"] <= 1.0


def test_build_events_covers_five_groups(tmp_path):
    events = build_events_from_env_patches(_sample_patches())
    ids = [e.defect_id for e in events]
    assert "D-ENV-4090D-KERNELWARMUP" in ids
    assert "D-ENV-4090D-FLASHINFER" in ids
    assert "D-ENV-BJ6000-ED25519-FALSEOK" in ids
    assert "D-ENV-BJ6000-UNKNOWNSTATE" in ids
    assert "D-ENV-SEMANTIC-ROLE-TIER" in ids
    assert "D-ENV-SEMANTIC-BASELINE" in ids
    for e in events:
        d = e.to_dict()
        for field_name in ("defect_id", "layer", "detector", "title", "evidence",
                           "scope", "severity", "replay", "status", "evidence_basis"):
            assert field_name in d, field_name
        assert e.evidence_basis == "direct_observation_no_ci"   # 无 CI 不得谎称统计证据
        assert e.status in ("open", "promoted", "rejected", "archived")


def test_store_roundtrip_and_dedup(tmp_path):
    store = DefectEventStore(tmp_path / "defect_events.jsonl")
    events = build_events_from_env_patches(_sample_patches())
    for e in events:
        assert store.upsert(e) == "inserted"
    n0 = len(store.load())
    assert n0 == len(events)
    # 同 title+scope 再导 -> deduped, 计数累加, 不新增行
    again = build_events_from_env_patches(_sample_patches())
    for e in again:
        assert store.upsert(e) == "deduped"
    assert len(store.load()) == n0
    assert store.load()[0]["occurrences"] == 2
    # 修改 title 视为新事件
    ev = events[0]
    ev.title = ev.title + " (v2)"
    assert store.upsert(ev) == "inserted"
    assert len(store.load()) == n0 + 1


def test_store_rejects_secret_like_content(tmp_path):
    store = DefectEventStore(tmp_path / "defect_events.jsonl")
    ev = DefectEvent(defect_id="D-X", layer="structure", detector="t",
                     title="含口令样例", evidence=[_m("dsn", "host=x password=SECRET")])
    with pytest.raises(ValueError):
        store.upsert(ev)


def test_query_filters(tmp_path):
    store = DefectEventStore(tmp_path / "defect_events.jsonl")
    for e in build_events_from_env_patches(_sample_patches()):
        store.upsert(e)
    opens = store.query(status="open")
    archived = store.query(status="archived")
    assert all(e["status"] == "open" for e in opens)
    assert len(archived) == 2
    scores = [e["severity"]["score"] for e in store.query()]
    assert scores == sorted(scores, reverse=True)
    assert all(e["layer"] == "structure" for e in store.query(layer="structure"))


def test_import_from_real_config_shape(tmp_path):
    """用最小 sentinel_config 形状走完整导入闭环 (不依赖 D:\\ubts 真实文件)。"""
    cfg_path = tmp_path / "sentinel_config.json"
    cfg_path.write_text(json.dumps({"_env_patches": _sample_patches()}, ensure_ascii=False), encoding="utf-8")
    store = DefectEventStore(tmp_path / "defect_events.jsonl")
    stats = import_env_patches(cfg_path, store)
    assert stats["inserted"] == 6 and stats["deduped"] == 0
    stats2 = import_env_patches(cfg_path, store)
    assert stats2["inserted"] == 0 and stats2["deduped"] == 6


def test_dedup_window_constant():
    assert DEDUP_WINDOW_DAYS == 7


def _m(metric, fact):
    return {"metric": metric, "fact": fact, "ci95": None}
