# -*- coding: utf-8 -*-
"""P4-19 阶段 A: sft_corpus.build_corpus 单元测试（质量闸与样本形态）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selfevo.cognition.sft_corpus import build_corpus, dpo_sample, sft_sample  # noqa: E402


def _pool():
    return [
        {"id": "H-03", "claim": "max-num-seqs 16→32 提升吞吐", "target": "4090D",
         "falsification": "衰减≥10% 或显存超红线"},
        {"id": "H-01", "claim": "开启前缀缓存降 TTFT≥10%", "target": "omni",
         "falsification": "CI 下界≤0 或 P99 劣化"},
        {"id": "H-09", "claim": "无否证条件的假设", "target": "x", "falsification": ""},
    ]


def _kb():
    return [
        {"defect_id": "D1", "hypothesis_id": "H-03", "change_id": "C1",
         "gate_verdict": "pass", "status": "verified", "direction": "d",
         "realized_gain": {"throughput_improved_pct": 68.7},
         "note": "agg 3600->6072 tok/s", "failure_code": "-"},
        {"defect_id": "D2", "hypothesis_id": "H-09", "change_id": "C2",
         "gate_verdict": "pass", "status": "verified", "direction": "d",
         "realized_gain": {"x": 5}, "note": "n", "failure_code": "-"},
        {"defect_id": "D3", "hypothesis_id": "H-01", "change_id": "C3",
         "gate_verdict": "fail", "status": "falsified", "direction": "d",
         "realized_gain": {}, "note": "TTFT P95 -0.1%, CI 含 0",
         "failure_code": "STAT_INSIGNIFICANT"},
    ]


def _events():
    return [{"defect_id": "D1", "title": "kernel_warmup 崩溃",
             "evidence": [{"fact": "import 即崩, 已打守卫补丁"}]},
            {"defect_id": "D3", "title": "prefix caching 关闭", "evidence": []}]


def _labels():
    return [{"defect_id": "D3", "label": "fp", "note": "实测否证"},
            {"defect_id": "D1", "label": "tp", "note": "实测确认"},
            {"defect_id": "D404", "label": "fp", "note": "无 KB 对应"}]


def test_positive_sft_and_quality_gates():
    samples, manifest = build_corpus(_kb(), _events(), _labels(), _pool())
    sft = [s for s in samples if s["source"] == "kb_tp"]
    assert len(sft) == 1
    s = sft[0]
    assert s["hypothesis_id"] == "H-03"
    text = s["messages"][0]["content"] + s["messages"][1]["content"]
    assert "否证条件" in text and "68.7" in text and "kernel_warmup" in text
    reasons = {e["reason"] for e in manifest["excluded"]}
    assert "NO_FALSIFICATION_SOURCE" in reasons      # H-09 被质量闸剔除


def test_fp_label_yields_dpo_pair():
    samples, manifest = build_corpus(_kb(), _events(), _labels(), _pool())
    dpo = [s for s in samples if s["source"] == "kb_fp_dpo"]
    assert len(dpo) == 1
    p = dpo[0]
    assert p["hypothesis_id"] == "H-01"
    assert "不宜直接采纳" in p["chosen"] and "STAT_INSIGNIFICANT" in p["chosen"]
    assert "无需额外验证" in p["rejected"]          # 负例=无实证乐观断言
    assert manifest["skipped_labels_without_kb"] == 1  # D404 无 KB 对应


def test_nonpositive_gain_excluded():
    kb = _kb() + [{"defect_id": "D5", "hypothesis_id": "H-03", "change_id": "C5",
                   "gate_verdict": "pass", "status": "verified", "direction": "d",
                   "realized_gain": {"bad": -3}, "note": "n", "failure_code": "-"}]
    _, manifest = build_corpus(kb, _events(), _labels(), _pool())
    assert any(e["reason"] == "NONPOSITIVE_GAIN" for e in manifest["excluded"])


def test_sample_helpers_shape():
    h = _pool()[0]
    kb = _kb()[0]
    s = sft_sample(kb, h, _events()[0])
    assert {m["role"] for m in s["messages"]} == {"user", "assistant"}
    d = dpo_sample(_kb()[2], _pool()[1], None)
    assert set(d) >= {"prompt", "chosen", "rejected", "source"}
