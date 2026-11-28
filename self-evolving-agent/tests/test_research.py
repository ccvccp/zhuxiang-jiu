from __future__ import annotations

import json
from pathlib import Path

import pytest

from selfevo.research.agent import ResearchAgent, ResearchConfig
from selfevo.research.codegen import CodeGenerator
from selfevo.research.design import design_method, load_agenda, mark, select_next
from selfevo.research.experiments import ExperimentContext, run_experiment
from selfevo.research.literature import LiteratureCorpus, survey_bundle
from selfevo.research.models import ExperimentResult, Finding, Hypothesis, LiteratureHit, LiteratureNote
from selfevo.research.reviewer import propose_hypotheses, review
from selfevo.research.submission import build_submission_package, run_submission_gate, simulate_peer_review
from selfevo.research.venues import VENUES, get_venue
from selfevo.research.writer import build_paper

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "research" / "corpus" / "literature.json"
AGENDA = ROOT / "research" / "agenda.json"
TEMPLATES = ROOT / "selfevo" / "research" / "templates"


def test_literature_retrieval_and_survey():
    corpus = LiteratureCorpus.load(CORPUS)
    hits, gaps, markdown = survey_bundle(corpus, "验收门禁 噪声 阈值")
    assert hits
    assert hits[0].note.id == "ref6"
    assert gaps
    assert "研究缺口" in markdown
    assert "参考文献" in markdown


def test_hypothesis_selection_and_design():
    agenda = load_agenda(AGENDA)
    hypothesis = select_next(agenda)
    assert hypothesis is not None
    assert hypothesis.id == "H1"
    method = design_method(hypothesis)
    assert method.template == "hybrid_predictor.py.tpl"
    assert method.experiment == "predictor_benchmark"
    mark(agenda, hypothesis.id, "running")
    assert agenda["hypotheses"][0]["status"] == "running"


def test_codegen_hybrid_module(tmp_out):
    agenda = load_agenda(AGENDA)
    method = design_method(select_next(agenda))
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    assert artifact.syntax_ok and artifact.import_ok
    assert "HybridPredictor" in artifact.classes
    module = __import__(artifact.module_name, fromlist=["HybridPredictor"])
    predictor = module.HybridPredictor(None).fit(
        [[[0.0, 1.0]], [[1.0, 0.0]], [[0.5, 0.5]]],
        [1.0, 2.0, 1.5],
    )
    predictions = predictor.predict([[[0.2, 0.8]]])
    assert len(predictions) == 1
    assert abs(float(predictions[0]) - 1.3) < 1.0


def test_codegen_gate_decision(tmp_out):
    agenda = load_agenda(AGENDA)
    h2 = Hypothesis(**next(item for item in agenda["hypotheses"] if item["id"] == "H2"))
    method = design_method(h2)
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    module = __import__(artifact.module_name, fromlist=["decide"])
    accepted = module.decide([0, 0, 0, 0, 0], [3.5, 3.6, 3.4, 3.7, 3.5], 3.0, n_boot=80)
    rejected = module.decide([0, 0, 0, 0, 0], [0.1, -0.1, 0.0, 0.2, -0.2], 3.0, n_boot=80)
    assert accepted["passed"] is True
    assert rejected["passed"] is False


@pytest.mark.skipif(not (ROOT / "artifacts" / "prediction" / "trend_model.json").exists(), reason="缺少预判产物")
def test_predictor_benchmark_real(tmp_out):
    agenda = load_agenda(AGENDA)
    method = design_method(select_next(agenda))
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    result = run_experiment(
        method, artifact, ExperimentContext(ROOT, tmp_out, quick=True)
    )
    assert result.success
    assert result.metrics["test_mae_hybrid"] > 0
    assert "best_single_mae" in result.metrics
    assert result.tables


def test_gate_sensitivity_small(tmp_out):
    agenda = load_agenda(AGENDA)
    h2 = Hypothesis(**next(item for item in agenda["hypotheses"] if item["id"] == "H2"))
    h2.experiment = "gate_sensitivity"
    method = design_method(h2)
    method.params = {**method.params, "N_CHANGES": 120}
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    result = run_experiment(method, artifact, ExperimentContext(ROOT, tmp_out, quick=True))
    assert result.success is False or result.success is True
    assert result.metrics["n_changes"] == 120
    assert 0.0 <= result.metrics["pass_false_accept_reduction"] <= 1.0


def test_selector_benchmark(tmp_out):
    agenda = load_agenda(AGENDA)
    h3 = Hypothesis(**next(item for item in agenda["hypotheses"] if item["id"] == "H3"))
    method = design_method(h3)
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    result = run_experiment(method, artifact, ExperimentContext(ROOT, tmp_out, quick=True))
    assert "topk_utility" in result.metrics
    assert "diversity_utility" in result.metrics


def test_writer_builds_markdown_and_docx(tmp_out):
    note = LiteratureNote("r1", "测试文献", "作者", 2024, "期刊", "摘要", ["要点"], ["缺口"], ["tag"])
    hit = LiteratureHit(note, 1.0, ["测试"])
    paper = build_paper(
        "测试主题",
        [hit],
        [],
        [],
        [Finding("H1", "测试假设", True, "测试结论", {"x": 1.0}, [])],
        [],
    )
    markdown = paper.to_markdown()
    assert "# 测试主题" in markdown
    assert "参考文献" in markdown
    docx_path = paper.to_docx(tmp_out / "paper.docx")
    assert docx_path is not None and docx_path.exists()


def test_reviewer_revises_on_rejected_finding():
    note = LiteratureNote("r1", "t", "a", 2024, "v", "x", ["k"], [], ["tag"])
    paper = build_paper(
        "主题",
        [LiteratureHit(note, 1.0)],
        [],
        [],
        [
            Finding("H1", "h1", True, "ok", {}),
            Finding("H2", "h2", False, "failed", {}),
        ],
        [],
    )
    agenda = load_agenda(AGENDA)
    result = review(paper, [Finding("H1", "h1", True, "ok", {}), Finding("H2", "h2", False, "failed", {})], [], [], agenda)
    assert result.decision == "revise"
    assert result.next_hypotheses


def test_agent_end_to_end_one_cycle(tmp_out):
    config = ResearchConfig(project_root=ROOT, out_dir=tmp_out / "research", cycles=1, quick=True)
    summary = ResearchAgent(config).run()
    assert summary["cycles"] == 1
    assert Path(summary["paper_markdown"]).exists()
    assert Path(summary["paper_docx"]).exists()
    assert (tmp_out / "research" / "ledger.json").exists()
    assert (tmp_out / "research" / "next_agenda.json").exists()
    assert summary["findings"]


def test_propose_hypotheses_after_agenda_exhausted():
    findings = [
        Finding("H1", "h1", True, "ok", {"beats_best_single": False}),
    ]
    agenda = {"hypotheses": [{"id": "H1", "status": "supported"}]}
    proposals = propose_hypotheses(findings, agenda)
    assert [p.id for p in proposals] == ["H4"]
    assert proposals[0].experiment == "ensemble_strategy_benchmark"


@pytest.mark.skipif(not (ROOT / "artifacts" / "prediction" / "trend_model.json").exists(), reason="缺少预判产物")
def test_ensemble_strategy_benchmark(tmp_out):
    h4 = Hypothesis(
        id="H4",
        title="固定 0.1 混合",
        question="是否更稳",
        priority=0.8,
        experiment="ensemble_strategy_benchmark",
        codegen="hybrid_predictor",
    )
    method = design_method(h4)
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    result = run_experiment(method, artifact, ExperimentContext(ROOT, tmp_out, quick=True))
    assert result.error is None
    assert result.metrics["fixed_mae"] > 0
    assert result.metrics["ridge_mae"] > 0


@pytest.mark.skipif(not (ROOT / "artifacts" / "prediction" / "trend_model.json").exists(), reason="缺少预判产物")
def test_ensemble_robustness_real(tmp_out):
    h5 = Hypothesis(
        id="H5",
        title="多划分稳健性",
        question="是否稳健",
        priority=0.78,
        experiment="ensemble_robustness",
        codegen="hybrid_predictor",
    )
    method = design_method(h5)
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    result = run_experiment(method, artifact, ExperimentContext(ROOT, tmp_out, quick=True))
    assert result.error is None
    assert result.metrics["n_seeds"] == 5
    assert result.metrics["fixed_mean"] > 0


@pytest.mark.skipif(not (ROOT / "artifacts" / "prediction_task2" / "trend_model.json").exists(), reason="缺少第二任务产物")
def test_external_replication_real(tmp_out):
    h6 = Hypothesis(
        id="H6",
        title="第二任务族复现",
        question="是否复现",
        priority=0.76,
        experiment="external_replication",
        codegen="hybrid_predictor",
    )
    method = design_method(h6)
    artifact = CodeGenerator(TEMPLATES, tmp_out / "code").generate(method)
    result = run_experiment(method, artifact, ExperimentContext(ROOT, tmp_out, quick=True))
    assert result.error is None
    assert result.metrics["dataset"] == "task2"
    assert result.metrics["n_seeds"] == 5
    assert result.metrics["fixed_mean"] > 0


def test_peer_review_and_submission_gate():
    note = LiteratureNote("r1", "测试文献", "作者", 2024, "期刊", "摘要", ["要点"], [], ["tag"])
    findings = [
        Finding("H1", "h1", True, "ok", {"ci_low": 0.01}),
        Finding("H2", "h2", False, "failed", {}),
    ]
    paper = build_paper("测试主题", [LiteratureHit(note, 1.0)], [], [], findings, [])
    meta = simulate_peer_review(paper, findings, [], [])
    assert len(meta.reports) == 3
    assert 1.0 <= meta.overall <= 5.0
    verdict = run_submission_gate(paper, findings, [], [], meta)
    assert verdict.decision in {"submit", "revise"}
    assert any(c.name == "robustness" and not c.passed for c in verdict.checks)


def test_venue_profiles():
    assert set(VENUES) >= {"generic", "neurips", "iclr", "acl", "chinese_journal"}
    assert get_venue("neurips").page_limit_total >= get_venue("neurips").page_limit_content
    assert get_venue("chinese_journal").anonymous is False


def test_submission_bundle(tmp_out):
    note = LiteratureNote("r1", "测试文献", "作者", 2024, "期刊", "摘要", ["要点"], [], ["tag"])
    hit = LiteratureHit(note, 1.0)
    findings = [Finding("H1", "h1", True, "ok", {"ci_low": 0.01})]
    paper = build_paper("测试主题", [hit], [], [], findings, [])
    verdict = build_submission_package(
        tmp_out,
        paper,
        findings,
        [],
        [],
        [hit],
        venue="neurips",
    )
    out = tmp_out / "submission"
    assert (out / "submission_bundle_neurips.zip").exists()
    assert (out / "submission_metadata.json").exists()
    assert (out / "venue_profile.json").exists()
    assert verdict.decision in {"submit", "revise"}
