from __future__ import annotations

from selfevo.model.genome import Genome
from selfevo.model.transplant import build_model
from selfevo.perception.defects import Defect, detect_by_thresholds, fuse
from selfevo.perception.profile import PerceptionConfig, profile_model
from selfevo.utils import make_rng


def test_profile_has_core_fields(workload):
    genome = Genome(widths=(32, 16), activation="relu", norm="layernorm", dropout=0.1)
    model = build_model(genome, workload.input_dim, workload.num_classes, seed=0)
    report = profile_model(model, genome, workload, latency_repeats=5)
    data = report.to_dict()
    for key in ("genome", "metrics", "layers", "gradients", "indicators", "timing"):
        assert key in data
    assert 0.0 <= report.accuracy <= 1.0
    assert report.params == genome.param_count(workload.input_dim, workload.num_classes)
    assert len(report.layers) == genome.depth
    assert "equiv_latency_ms" in report.indicators


def test_dead_units_are_detected(workload):
    genome = Genome(
        widths=(64, 64), activation="relu", norm="none", dropout=0.0, bias_init=-2.5
    )
    model = build_model(genome, workload.input_dim, workload.num_classes, seed=0)
    report = profile_model(model, genome, workload, config=PerceptionConfig(), latency_repeats=3)
    assert report.indicators["dead_ratio_max"] > 0.3
    defects = detect_by_thresholds(report)
    assert "dead_units" in {d.code for d in defects}
    assert report.indicators["redundancy_index"] >= 0.0


def test_defect_fusion_discounts_pattern_evidence():
    rule = Defect("overfitting", severity=0.4, confidence=0.9, source="rule")
    pattern = Defect("overfitting", severity=0.9, confidence=0.8, source="pattern")
    merged = rule.merge(pattern)
    assert abs(merged.severity - 0.9 * 0.75) < 1e-9
    assert merged.confidence > 0.9
    assert merged.source == "pattern+rule"


def test_fuse_prefers_higher_score():
    a = Defect("overfitting", 0.2, 0.9, source="rule")
    b = Defect("dead_units", 0.8, 0.9, source="rule")
    fused = fuse([a, b], [])
    assert [d.code for d in fused] == ["dead_units", "overfitting"]
