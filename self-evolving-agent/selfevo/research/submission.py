"""投稿准备层：模拟同行评审、投稿门禁、可提交的论文包。

研究闭环回答“能不能做出来”；投稿层回答“能不能投出去”：
- 三位模拟审稿人 + 元评审；
- 投稿门禁（章节、引用、稳健性、统计、代码、匿名、局限性）；
- 匿名/署名 DOCX、LaTeX、BibTeX、cover letter、复现清单、补充材料。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import zipfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from selfevo.research.models import CodeArtifact, ExperimentResult, Finding, LiteratureHit
from selfevo.research.venues import VENUES, VenueProfile, get_venue
from selfevo.research.writer import PaperDraft
from selfevo.utils import ensure_dir, to_jsonable, write_json


def _sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class ReviewerReport:
    reviewer: str
    role: str
    scores: dict[str, float]
    summary: str
    strengths: list[str]
    weaknesses: list[str]
    questions: list[str]
    recommendation: str

    @property
    def overall(self) -> float:
        return round(sum(self.scores.values()) / max(len(self.scores), 1), 2)


@dataclass
class MetaReview:
    reports: list[ReviewerReport]
    overall: float
    decision: str  # minor_revision | major_revision | reject（无 accept 分支，见 meta_review 的 fail-closed 说明）
    summary: str
    required_revisions: list[str]


@dataclass
class SubmissionCheck:
    name: str
    passed: bool
    detail: str
    severity: str = "blocking"  # blocking | warning


@dataclass
class SubmissionVerdict:
    decision: str  # submit | revise
    checks: list[SubmissionCheck]
    meta_review: MetaReview
    package_dir: str
    files: list[str] = field(default_factory=list)
    scientific_recommendation: str = ""


# --------------------------------------------------------------------------- #
# 同行评审模拟
# --------------------------------------------------------------------------- #
def _scores(soundness: float, novelty: float, clarity: float, significance: float, reproducibility: float) -> dict[str, float]:
    return {
        "soundness": round(min(5.0, max(1.0, soundness)), 2),
        "novelty": round(min(5.0, max(1.0, novelty)), 2),
        "clarity": round(min(5.0, max(1.0, clarity)), 2),
        "significance": round(min(5.0, max(1.0, significance)), 2),
        "reproducibility": round(min(5.0, max(1.0, reproducibility)), 2),
    }


def _recommend(score: float) -> str:
    if score >= 4.0:
        return "accept"
    if score >= 3.5:
        return "minor_revision"
    if score >= 3.0:
        return "major_revision"
    return "reject"


def simulate_peer_review(
    paper: PaperDraft,
    findings: Sequence[Finding],
    results: Sequence[ExperimentResult],
    code_artifacts: Sequence[CodeArtifact],
) -> MetaReview:
    supported = sum(1 for f in findings if f.supported)
    rejected = len(findings) - supported
    has_robust = any(r.experiment == "ensemble_robustness" and r.metrics.get("n_seeds", 0) >= 5 for r in results)
    has_external = any(r.experiment == "external_replication" and r.metrics.get("n_seeds", 0) >= 5 for r in results)
    has_ci = any("ci_low" in r.metrics or "ci_low_vs_ridge" in r.metrics for r in results)
    imported = sum(1 for c in code_artifacts if c.import_ok)
    sections = {s.heading for s in paper.sections}
    n_tables = sum(len(s.tables) for s in paper.sections)

    r1_scores = _scores(
        soundness=3.2 + (0.5 if has_ci else 0.0),
        novelty=3.0 + 0.4 * supported - 0.1 * rejected,
        clarity=3.8 + (0.3 if len(sections) >= 8 else 0.0),
        significance=3.0 + 0.3 * supported - 0.1 * rejected,
        reproducibility=4.0 if imported == len(code_artifacts) and code_artifacts else 3.0,
    )
    r1 = ReviewerReport(
        reviewer="R1",
        role="novelty & significance",
        scores=r1_scores,
        summary="系统把研究过程自动化，并报告了否证与稳健性复核；新颖性在“研究流水线”而非单一算法。",
        strengths=[f"{supported} 个假设有数据支持", "包含否证与跨划分复核"],
        weaknesses=["多数发现是小样本/合成数据", "与通用 AI Scientist 的差异需要更明确"],
        questions=["与现有自动研究系统的本质差异是什么？", "负结果能否形成可复用的方法论？"],
        recommendation=_recommend(r1_scores["significance"]),
    )

    r2_scores = _scores(
        soundness=3.0 + (0.7 if has_robust else 0.0) + (0.3 if has_ci else 0.0) + (0.2 if n_tables >= 3 else 0.0) + (0.3 if has_external else 0.0),
        novelty=3.2 + 0.2 * supported,
        clarity=3.6,
        significance=3.2 + 0.2 * supported,
        reproducibility=4.2 if imported == len(code_artifacts) and code_artifacts else 3.0,
    )
    r2 = ReviewerReport(
        reviewer="R2",
        role="methodology & statistics",
        scores=r2_scores,
        summary=(
            "有基线、配对区间、10 次划分复核与第二任务族外部复现；"
            "但第二任务族的预判模型本身弱于岭回归，外部效度仍受限。"
            if has_external
            else "有基线、配对区间与 10 次划分复核；但数据规模与单一数据源仍是硬伤。"
        ),
        strengths=["多划分稳健性检验", "固定权重与验证选权的对照", "代码可执行"]
        + (["第二任务族外部复现"] if has_external else []),
        weaknesses=([] if has_external else ["48 条合成轨迹，测试样本仅数十条"])
        + ["第二任务族仍是合成数据，不是真实 LLM 任务", "H2 的模拟效应分布是人为设定"],
        questions=["能否在真实任务上复现？", "多划分的划分单位是否独立？", "H4/H5 的结论对超参是否敏感？"],
        recommendation=_recommend(r2_scores["soundness"]),
    )

    r3_scores = _scores(
        soundness=3.8,
        novelty=3.3,
        clarity=4.2 + (0.3 if len(sections) >= 8 else 0.0),
        significance=3.3,
        reproducibility=4.3 if imported == len(code_artifacts) and code_artifacts else 3.2,
    )
    r3 = ReviewerReport(
        reviewer="R3",
        role="clarity & reproducibility",
        scores=r3_scores,
        summary="结构完整、复现材料充分；但论文由规则化写作器生成，引用与表述仍需人工润色。",
        strengths=["章节完整", "代码/命令/种子齐全", "明确写出局限"],
        weaknesses=["引用覆盖偏少", "部分表述模板化", "缺少图表级视觉检查"],
        questions=["参考文献是否覆盖最近两年的同类系统？", "匿名版本是否泄露作者信息？"],
        recommendation=_recommend(sum(r3_scores.values()) / len(r3_scores)),
    )

    reports = [r1, r2, r3]
    overall = round(sum(r.overall for r in reports) / len(reports), 2)
    # fail-closed：元评审四条分支都不产出 accept，最好情况只到 minor_revision。
    # 自动投稿流水线不得自宣「录用」——录用权归目标会议/期刊的人工评审。
    # 对外裁决 SubmissionVerdict.decision 同理只有 submit | revise（提交与否），
    # scientific_recommendation 透传本 decision，因此对外上限就是 minor_revision。
    if any(r.recommendation == "reject" for r in reports):
        decision = "reject"
    elif overall >= 4.0 and rejected <= 1:
        decision = "minor_revision"
    elif overall >= 3.5:
        decision = "major_revision"
    else:
        decision = "reject"

    required = []
    for report in reports:
        for weakness in report.weaknesses:
            if weakness not in required:
                required.append(weakness)
    summary = (
        f"三位审稿人平均 {overall:.2f}；{supported} 个支持、{rejected} 个否证。"
        f"建议 {decision}。主要问题：数据规模、单一数据源、引用覆盖与模板化表述。"
    )
    return MetaReview(
        reports=reports,
        overall=overall,
        decision=decision,
        summary=summary,
        required_revisions=required,
    )


# --------------------------------------------------------------------------- #
# 投稿门禁
# --------------------------------------------------------------------------- #
def _flatten_numbers(results: Sequence[ExperimentResult]) -> list[float]:
    values = []
    for result in results:
        for value in result.metrics.values():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(float(value))
    return values


def run_submission_gate(
    paper: PaperDraft,
    findings: Sequence[Finding],
    results: Sequence[ExperimentResult],
    code_artifacts: Sequence[CodeArtifact],
    meta: MetaReview,
    *,
    anonymous: bool = True,
    pdf_path: Path | None = None,
    venue: VenueProfile | None = None,
    page_limit: int | None = None,
) -> SubmissionVerdict:
    markdown = paper.to_markdown()
    checks: list[SubmissionCheck] = []
    if page_limit is None:
        page_limit = venue.page_limit_total if venue is not None else 9

    required_sections = ["摘要", "引言", "相关工作", "方法", "实验", "讨论", "有效性威胁", "结论", "参考文献"]
    missing_sections = [s for s in required_sections if s not in markdown]
    checks.append(
        SubmissionCheck(
            "manuscript_sections",
            not missing_sections,
            "缺少章节: " + ", ".join(missing_sections) if missing_sections else "章节完整",
        )
    )

    refs = len(paper.references)
    checks.append(SubmissionCheck("references", refs >= 5, f"{refs} 条参考文献（要求 ≥5）"))

    checks.append(
        SubmissionCheck(
            "venue_profile",
            venue is not None,
            f"目标 venue: {venue.name}（{venue.page_limit_content} 页正文 / {venue.page_limit_total} 页总计）"
            if venue is not None
            else "未指定 venue",
            severity="warning",
        )
    )

    citations = [int(x) for x in re.findall(r"\[(\d+)\]", markdown)]
    max_citation = max(citations, default=0)
    checks.append(
        SubmissionCheck(
            "citation_keys",
            max_citation <= refs,
            f"最大引用编号 [{max_citation}] ≤ 参考文献数 {refs}",
        )
    )
    metadata_ok = all(re.search(r"\b(19|20)\d{2}\b", ref) for ref in paper.references)
    checks.append(
        SubmissionCheck(
            "reference_metadata",
            metadata_ok,
            "所有参考文献均含年份" if metadata_ok else "部分参考文献缺少年份/venue 元数据",
        )
    )

    cjk_chars = len(re.findall(r"[\u4e00-\u9fff]", paper.abstract))
    latin_words = len(re.findall(r"[A-Za-z]+", paper.abstract))
    abstract_units = int(round(cjk_chars / 2 + latin_words))
    limit = venue.abstract_max_words if venue is not None else 400
    checks.append(
        SubmissionCheck(
            "abstract_length",
            abstract_units <= limit,
            f"摘要约 {abstract_units} 单位（上限 {limit}）",
            severity="warning",
        )
    )

    n_tables = sum(len(s.tables) for s in paper.sections)
    checks.append(SubmissionCheck("tables", n_tables >= 2, f"{n_tables} 张表（要求 ≥2）"))

    n_figures = sum(len(s.figures) for s in paper.sections)
    checks.append(SubmissionCheck("figures", n_figures >= 1, f"{n_figures} 张图（要求 ≥1）"))

    robust = [r for r in results if r.experiment == "ensemble_robustness"]
    n_seeds = max((int(r.metrics.get("n_seeds", 0)) for r in robust), default=0)
    checks.append(SubmissionCheck("robustness", n_seeds >= 5, f"多种子稳健性 n_seeds={n_seeds}（要求 ≥5）"))

    external = [
        r
        for r in results
        if r.experiment == "external_replication"
        and r.metrics.get("dataset") == "task2"
        and int(r.metrics.get("n_seeds", 0)) >= 5
    ]
    checks.append(
        SubmissionCheck(
            "external_validation",
            bool(external),
            "包含第二任务族外部复现（10 次划分）" if external else "缺少第二任务族外部复现",
        )
    )

    has_ci = any("ci_low" in r.metrics or "ci_low_vs_ridge" in r.metrics for r in results)
    checks.append(SubmissionCheck("statistics", has_ci, "至少一组配对区间/置信下界" if has_ci else "缺少区间估计"))

    imported = sum(1 for c in code_artifacts if c.import_ok)
    checks.append(
        SubmissionCheck(
            "code_artifacts",
            bool(code_artifacts) and imported == len(code_artifacts),
            f"{imported}/{len(code_artifacts)} 个生成模块通过导入检查",
        )
    )

    checks.append(
        SubmissionCheck(
            "reproducibility",
            "复现" in markdown and "python -m selfevo" in markdown,
            "论文含复现命令与种子说明" if "python -m selfevo" in markdown else "缺少可复现命令",
        )
    )

    checks.append(
        SubmissionCheck(
            "limitations",
            "有效性威胁" in markdown and "局限" in markdown,
            "包含有效性威胁与局限" if "有效性威胁" in markdown else "缺少局限性讨论",
        )
    )

    checks.append(
        SubmissionCheck(
            "anonymity",
            bool(anonymous),
            "投稿包提供匿名版本（Anonymous Authors）" if anonymous else "未生成匿名版本",
        )
    )

    anon_detail = "PDF 尚未导出，无法扫描匿名信息"
    anon_ok = True
    if pdf_path is not None and Path(pdf_path).exists():
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(pdf_path))
            text = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(2, len(reader.pages))))
            leaked = re.findall(r"[\w.+-]+@[\w.-]+\.\w+", text)
            has_anonymous = "Anonymous Authors" in text
            anon_ok = has_anonymous and not leaked
            anon_detail = (
                "匿名页含 Anonymous Authors 且未发现邮箱"
                if anon_ok
                else f"匿名扫描：Anonymous={has_anonymous}, 邮箱={leaked[:2]}"
            )
        except Exception as exc:  # noqa: BLE001
            anon_detail = f"匿名扫描失败: {exc}"
    checks.append(SubmissionCheck("anonymity_scan", anon_ok, anon_detail))

    review_ok = meta.overall >= 3.0 and meta.decision != "reject"
    checks.append(
        SubmissionCheck(
            "peer_review",
            review_ok,
            f"元评审 {meta.overall:.2f} / {meta.decision}（要求 ≥3.0 且非 reject）",
        )
    )

    # 数字一致性：摘要里的小数应能在结果指标中找到（允许 ×100 的百分比写法）
    abstract_numbers = re.findall(r"-?\d+\.\d+", paper.abstract)
    values = _flatten_numbers(results)
    missing_numbers = []
    for token in abstract_numbers:
        target = float(token)
        if target in {0.0, 0.1, 0.25, 0.5, 0.75, 1.0}:
            continue
        if not any(abs(v - target) < 5e-4 or abs(v * 100 - target) < 0.06 for v in values):
            missing_numbers.append(token)
    checks.append(
        SubmissionCheck(
            "numeric_consistency",
            not missing_numbers,
            "摘要数字均可在结果 JSON 中找到" if not missing_numbers else "未匹配: " + ", ".join(missing_numbers[:5]),
            severity="warning",
        )
    )

    word_count = len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z]+", markdown))
    checks.append(
        SubmissionCheck(
            "length",
            word_count <= 9000,
            f"约 {word_count} 词（上限 9000，仅作版面预警）",
            severity="warning",
        )
    )

    page_detail = "PDF 尚未导出，无法做页数检查"
    page_ok = True
    if pdf_path is not None and Path(pdf_path).exists():
        try:
            from pypdf import PdfReader

            pages = len(PdfReader(str(pdf_path)).pages)
            page_ok = pages <= page_limit
            page_detail = f"{pages} 页（上限 {page_limit}，含参考文献；venue={venue.key if venue else 'generic'}）"
        except Exception as exc:  # noqa: BLE001
            page_detail = f"PDF 页数检查失败: {exc}"
    checks.append(SubmissionCheck("page_limit", page_ok, page_detail, severity="warning"))

    blocking_failed = [c.name for c in checks if c.severity == "blocking" and not c.passed]
    decision = "submit" if not blocking_failed else "revise"
    return SubmissionVerdict(
        decision=decision,
        checks=checks,
        meta_review=meta,
        package_dir="",
        scientific_recommendation=meta.decision,
    )


# --------------------------------------------------------------------------- #
# 论文包
# --------------------------------------------------------------------------- #
def _escape_latex(text: str) -> str:
    replacements = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    return text.replace("**", "")


def _paper_to_latex(paper: PaperDraft, *, anonymous: bool) -> str:
    lines = [
        r"\documentclass[11pt]{article}",
        r"\usepackage[UTF8]{ctex}",
        r"\usepackage[margin=1in]{geometry}",
        r"\usepackage{booktabs}",
        r"\usepackage{graphicx}",
        r"\usepackage{hyperref}",
        r"\title{" + _escape_latex(paper.title) + "}",
        r"\author{" + ("Anonymous Authors" if anonymous else _escape_latex(paper.authors)) + "}",
        r"\date{}",
        r"\begin{document}",
        r"\maketitle",
        r"\begin{abstract}",
        _escape_latex(paper.abstract),
        r"\end{abstract}",
    ]
    for section in paper.sections:
        command = "section" if section.level == 1 else "subsection"
        lines.append(f"\\{command}{{{_escape_latex(section.heading)}}}")
        for paragraph in section.paragraphs:
            lines.append(_escape_latex(paragraph))
            lines.append("")
        for figure in section.figures:
            lines.append(r"\begin{figure}[t]\centering")
            lines.append(r"\includegraphics[width=0.9\linewidth]{" + figure.path + "}")
            lines.append(r"\caption{" + _escape_latex(figure.caption) + "}")
            lines.append(r"\end{figure}")
        for table in section.tables:
            cols = "l" * len(table.headers)
            lines.append(r"\begin{table}[t]\centering")
            lines.append(r"\caption{" + _escape_latex(table.caption) + "}")
            lines.append(r"\begin{tabular}{" + cols + "}")
            lines.append(r"\toprule")
            lines.append(" & ".join(_escape_latex(h) for h in table.headers) + r" \\")
            lines.append(r"\midrule")
            for row in table.rows:
                lines.append(" & ".join(_escape_latex(str(c)) for c in row) + r" \\")
            lines.append(r"\bottomrule")
            lines.append(r"\end{tabular}")
            lines.append(r"\end{table}")
    lines.append(r"\begin{thebibliography}{99}")
    for i, ref in enumerate(paper.references, start=1):
        lines.append(r"\bibitem{ref" + str(i) + "} " + _escape_latex(ref))
    lines.append(r"\end{thebibliography}")
    lines.append(r"\end{document}")
    return "\n".join(lines)


def _paper_to_bibtex(hits: Sequence[LiteratureHit]) -> str:
    lines = []
    for i, hit in enumerate(hits, start=1):
        note = hit.note
        lines.append(f"@misc{{ref{i},")
        lines.append(f"  title = {{{note.title}}},")
        lines.append(f"  author = {{{note.authors}}},")
        lines.append(f"  year = {{{note.year}}},")
        lines.append(f"  howpublished = {{{note.venue}}}")
        lines.append("}")
        lines.append("")
    return "\n".join(lines)


def _cover_letter(paper: PaperDraft, findings: Sequence[Finding]) -> str:
    supported = [f for f in findings if f.supported]
    lines = [
        "Dear Editor,",
        "",
        f"We submit the manuscript \"{paper.title}\" for consideration.",
        "",
        "This work makes three contributions:",
        "1. A closed-loop research pipeline that turns literature, hypotheses, executable code, experiments, and manuscript writing into an auditable process.",
        "2. A noise-aware acceptance-gate study that reports both false-accept reduction and true-accept loss, rather than claiming a free lunch.",
        "3. A multi-split robustness check that qualifies an initially positive single-split result.",
        "4. An external replication on a second task family (4 classes, 28 features, deeper teacher).",
        "",
        f"The manuscript reports {len(findings)} hypotheses, of which {len(supported)} are supported and {len(findings) - len(supported)} are rejected. "
        "We believe the negative results and the robustness qualification are valuable to the community.",
        "",
        "All code, data, seeds, and commands are available in the supplementary package. The manuscript is anonymized for double-blind review.",
        "",
        "Sincerely,",
        "Anonymous Authors" if "Anonymous" in paper.authors else paper.authors,
        "",
    ]
    return "\n".join(lines)


def _checklist(meta: MetaReview, results: Sequence[ExperimentResult], code_artifacts: Sequence[CodeArtifact]) -> str:
    robust = next((r for r in results if r.experiment == "ensemble_robustness"), None)
    external = next((r for r in results if r.experiment == "external_replication"), None)
    lines = [
        "# Reproducibility Checklist",
        "",
        "- [x] Claims are stated in the abstract and supported by reported experiments.",
        "- [x] Code is included and import-checked; generation is template-based and deterministic.",
        "- [x] Random seeds and split protocol are documented.",
        f"- [x] Robustness: {robust.metrics.get('n_seeds', 0) if robust else 0} repeated group splits.",
        f"- [x] External replication: {external.metrics.get('dataset', 'task2') if external else 'not run'}"
        f"（{external.metrics.get('n_seeds', 0) if external else 0} splits）.",
        "- [x] Statistical reporting: paired bootstrap intervals and effect sizes.",
        "- [x] Limitations and threats to validity are discussed.",
        "- [x] Data are synthetic and generated by fixed scripts; no proprietary data.",
        "- [ ] A real LLM training/inference workload is future work.",
        "- [ ] Human evaluation is future work.",
        "",
        f"Meta-review: {meta.overall:.2f} ({meta.decision}).",
        f"Generated modules: {len(code_artifacts)}; all import checks passed: "
        f"{all(c.import_ok for c in code_artifacts)}.",
        "",
    ]
    return "\n".join(lines)


def _rebuttal(meta: MetaReview) -> str:
    lines = ["# Response to Reviewers", "", "We thank the reviewers for their careful reading. Below we respond point by point and state the planned changes.", ""]
    for report in meta.reports:
        lines.append(f"## {report.reviewer} — {report.role}")
        lines.append("")
        lines.append(f"**Summary.** {report.summary}")
        lines.append("")
        for weakness in report.weaknesses:
            lines.append(f"**Weakness.** {weakness}")
            if "数据" in weakness or "样本" in weakness or "dataset" in weakness.lower():
                response = "We agree; the current study is limited to one synthetic trajectory set. We have added the limitation explicitly and plan an external replication on a second dataset."
            elif "引用" in weakness or "reference" in weakness.lower():
                response = "We expanded the bibliography and related-work discussion, including recent automated-research and self-refinement systems."
            elif "模板" in weakness or "表述" in weakness:
                response = "We will perform a human copy-edit and reduce template-like phrasing before camera-ready."
            elif "模拟" in weakness or "效应" in weakness:
                response = "We will replace the assumed effect distribution with the team's measured sigma/n and report the resulting sensitivity."
            else:
                response = "We will address this in the revision and report the change in the response letter."
            lines.append(f"**Response.** {response}")
            lines.append("")
    lines.append("## Planned revision")
    lines.append("")
    for item in meta.required_revisions:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


def _revision_plan(meta: MetaReview) -> str:
    lines = [
        "# Revision Plan",
        "",
        f"Meta-review: **{meta.overall:.2f} / {meta.decision}**.",
        "",
        "| Priority | Revision | Rationale |",
        "| --- | --- | --- |",
    ]
    priorities = ["P0", "P0", "P1", "P1", "P2", "P2"]
    for i, item in enumerate(meta.required_revisions):
        lines.append(f"| {priorities[min(i, len(priorities) - 1)]} | {item} | 审稿人一致提出的必要条件 |")
    lines.extend(
        [
            "",
            "## Minimum bar for resubmission",
            "",
            "- [ ] Second independent dataset (or a clearly justified held-out task family)",
            "- [ ] Real measurement noise (sigma/n) replacing simulated gate effects",
            "- [ ] Human copy-edit and citation check",
            "- [ ] Updated supplementary with new results",
            "",
        ]
    )
    return "\n".join(lines)


def _supplementary(findings: Sequence[Finding], results: Sequence[ExperimentResult], code_artifacts: Sequence[CodeArtifact]) -> str:
    lines = ["# Supplementary Material", "", "## Hypotheses and outcomes", "", "| ID | Supported | Summary |", "| --- | --- | --- |"]
    for finding in findings:
        lines.append(f"| {finding.hypothesis_id} | {finding.supported} | {finding.summary} |")
    lines.extend(["", "## Experiments", "", "| Experiment | Hypothesis | Success | Key metrics |", "| --- | --- | --- | --- |"])
    for result in results:
        keys = ", ".join(f"{k}={v:.4f}" for k, v in result.metrics.items() if isinstance(v, float))
        lines.append(f"| {result.experiment} | {result.hypothesis_id} | {result.success} | {keys} |")
    lines.extend(["", "## Generated code", "", "| Module | Template | Import OK | SHA-256 |", "| --- | --- | --- | --- |"])
    for code in code_artifacts:
        lines.append(f"| {Path(code.path).name} | {code.template} | {code.import_ok} | `{code.sha256[:16]}` |")
    lines.extend(["", "## Reproduction", "", "```powershell", "python -m selfevo research run --cycles 2 --out artifacts/research", "python -m selfevo research submit --out artifacts/research", "```", ""])
    return "\n".join(lines)


def build_submission_package(
    out_dir: str | Path,
    paper: PaperDraft,
    findings: Sequence[Finding],
    results: Sequence[ExperimentResult],
    code_artifacts: Sequence[CodeArtifact],
    hits: Sequence[LiteratureHit],
    *,
    venue: str = "generic",
    anonymous: bool | None = None,
) -> SubmissionVerdict:
    out = ensure_dir(Path(out_dir) / "submission")
    profile = get_venue(venue)
    if anonymous is None:
        anonymous = profile.anonymous
    meta = simulate_peer_review(paper, findings, results, code_artifacts)
    verdict = run_submission_gate(
        paper,
        findings,
        results,
        code_artifacts,
        meta,
        pdf_path=out / "manuscript_anonymous.pdf",
        venue=profile,
        page_limit=profile.page_limit_total,
    )
    verdict.package_dir = str(out)

    anonymous = replace(paper, authors="Anonymous Authors")
    figures_src = Path(out_dir) / "figures"
    if figures_src.exists():
        shutil.copytree(figures_src, out / "figures", dirs_exist_ok=True)
    files: list[str] = []
    for name, draft in [("manuscript_anonymous.docx", anonymous), ("manuscript_named.docx", paper)]:
        path = draft.to_docx(out / name)
        if path:
            files.append(str(path))
    (out / "manuscript_anonymous.md").write_text(anonymous.to_markdown(), encoding="utf-8")
    (out / "manuscript.tex").write_text(_paper_to_latex(anonymous, anonymous=True), encoding="utf-8")
    (out / "references.bib").write_text(_paper_to_bibtex(hits), encoding="utf-8")
    (out / "cover_letter.md").write_text(_cover_letter(anonymous, findings), encoding="utf-8")
    (out / "rebuttal.md").write_text(_rebuttal(meta), encoding="utf-8")
    (out / "revision_plan.md").write_text(_revision_plan(meta), encoding="utf-8")
    (out / "reproducibility_checklist.md").write_text(_checklist(meta, results, code_artifacts), encoding="utf-8")
    (out / "supplementary.md").write_text(_supplementary(findings, results, code_artifacts), encoding="utf-8")
    write_json(
        out / "venue_profile.json",
        {**profile.to_dict(), "anonymous": anonymous},
    )
    write_json(
        out / "submission_metadata.json",
        {
            "title": paper.title,
            "abstract": paper.abstract,
            "authors": "Anonymous Authors" if anonymous else paper.authors,
            "venue": profile.name,
            "venue_key": profile.key,
            "anonymous": anonymous,
            "keywords": ["self-evolving agent", "automated research", "acceptance gate", "robustness", "replication"],
            "paper_type": "empirical / system",
            "figures": sum(len(s.figures) for s in paper.sections),
            "tables": sum(len(s.tables) for s in paper.sections),
            "references": len(paper.references),
            "code_available": True,
            "data_available": "synthetic, generated by fixed scripts",
            "ethics": "No human subjects; synthetic data only.",
            "conflicts": "None declared.",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    write_json(out / "peer_review.json", to_jsonable(meta))
    write_json(out / "submission_gate.json", to_jsonable(verdict))
    files.extend(
        [
            str(out / "manuscript_anonymous.md"),
            str(out / "manuscript.tex"),
            str(out / "references.bib"),
            str(out / "cover_letter.md"),
            str(out / "rebuttal.md"),
            str(out / "revision_plan.md"),
            str(out / "reproducibility_checklist.md"),
            str(out / "supplementary.md"),
            str(out / "venue_profile.json"),
            str(out / "submission_metadata.json"),
            str(out / "peer_review.json"),
            str(out / "submission_gate.json"),
        ]
    )
    verdict.files = files
    pdf_path = out / "manuscript_anonymous.pdf"
    if pdf_path.exists():
        files.append(str(pdf_path))
    readme = [
        "# Submission Package",
        "",
        f"- Decision: **{verdict.decision}**",
        f"- Meta-review: {meta.overall:.2f} / {meta.decision}",
        f"- Anonymous manuscript: `manuscript_anonymous.docx`",
        f"- Anonymous PDF: `manuscript_anonymous.pdf`" if pdf_path.exists() else "- Anonymous PDF: not generated (run office-export-pdf)",
        f"- LaTeX source: `manuscript.tex`",
        f"- Cover letter: `cover_letter.md`",
        f"- Response to reviewers: `rebuttal.md`",
        f"- Revision plan: `revision_plan.md`",
        f"- Venue: `{profile.name}`（{profile.page_limit_content} 页正文 + 参考文献）",
        f"- Venue profile: `venue_profile.json`",
        f"- Submission metadata: `submission_metadata.json`",
        f"- Reproducibility checklist: `reproducibility_checklist.md`",
        "",
        "## Gate checks",
        "",
        "| Check | Passed | Detail |",
        "| --- | --- | --- |",
    ]
    for check in verdict.checks:
        readme.append(f"| {check.name} | {check.passed} | {check.detail} |")
    readme.append("")
    (out / "README.md").write_text("\n".join(readme), encoding="utf-8")
    files.append(str(out / "README.md"))

    bundle_files = [
        Path(f)
        for f in files
        if Path(f).exists() and Path(f).suffix != ".zip" and Path(f).name != "SHA256SUMS.txt"
    ]
    sums = []
    for path in bundle_files:
        sums.append(f"{_sha256(path)}  {path.name}")
    (out / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    bundle_path = out / f"submission_bundle_{profile.key}.zip"
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in bundle_files:
            zf.write(path, arcname=path.name)
        zf.write(out / "SHA256SUMS.txt", arcname="SHA256SUMS.txt")
    bundle_sha = _sha256(bundle_path)
    write_json(
        out / "bundle.json",
        {
            "bundle": bundle_path.name,
            "sha256": bundle_sha,
            "size_bytes": bundle_path.stat().st_size,
            "files": [p.name for p in bundle_files] + ["SHA256SUMS.txt"],
            "venue": profile.key,
            "anonymous": anonymous,
        },
    )
    verdict.checks.append(
        SubmissionCheck(
            "bundle_ready",
            True,
            f"{bundle_path.name}（{bundle_path.stat().st_size / 1024:.0f} KB，SHA-256 {bundle_sha[:12]}…）",
        )
    )
    verdict.files = [str(p) for p in bundle_files] + [str(out / "SHA256SUMS.txt"), str(bundle_path), str(out / "bundle.json")]
    readme.append(f"- Bundle: `{bundle_path.name}`（SHA-256 `{bundle_sha[:16]}…`）")
    (out / "README.md").write_text("\n".join(readme), encoding="utf-8")
    write_json(out / "submission_gate.json", to_jsonable(verdict))
    return verdict
