"""自主研究 Agent：文献调研 → 方法设计 → 代码生成 → 实验分析 → 论文撰写 → 复审迭代。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from selfevo.research.analysis import analyze
from selfevo.research.codegen import CodeGenerator
from selfevo.research.design import design_method, load_agenda, mark, save_agenda, select_next
from selfevo.research.experiments import ExperimentContext, run_experiment
from selfevo.research.literature import LiteratureCorpus, survey_bundle
from selfevo.research.models import CodeArtifact, CycleReport, ExperimentResult, Finding
from selfevo.research.reviewer import propose_hypotheses, review
from selfevo.research.writer import build_paper
from selfevo.utils import ensure_dir, to_jsonable, write_json


def _count_tests(project_root: Path) -> int:
    count = 0
    for path in (project_root / "tests").glob("test_*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("def test_"):
                count += 1
    return count


@dataclass
class ResearchConfig:
    project_root: Path = field(default_factory=lambda: Path("."))
    out_dir: Path = field(default_factory=lambda: Path("artifacts/research"))
    cycles: int = 2
    quick: bool = False
    resume: bool = True
    theme: str | None = None

    def __post_init__(self) -> None:
        self.project_root = Path(self.project_root).resolve()
        self.out_dir = Path(self.out_dir)

    @property
    def corpus_path(self) -> Path:
        return self.project_root / "research" / "corpus" / "literature.json"

    @property
    def agenda_path(self) -> Path:
        return self.project_root / "research" / "agenda.json"

    @property
    def templates_dir(self) -> Path:
        return self.project_root / "selfevo" / "research" / "templates"


class ResearchAgent:
    def __init__(self, config: ResearchConfig | None = None) -> None:
        self.config = config or ResearchConfig()
        self.corpus = LiteratureCorpus.load(self.config.corpus_path)
        self.out_dir = ensure_dir(self.config.out_dir)
        resume_path = self.out_dir / "next_agenda.json"
        if self.config.resume and resume_path.exists():
            self.agenda = load_agenda(resume_path)
        else:
            self.agenda = load_agenda(self.config.agenda_path)
        self.theme = self.config.theme or self.agenda.get("theme", "自进化 Agent")
        self.ledger: list[dict[str, Any]] = []
        self.findings: list[Finding] = []
        self.results: list[ExperimentResult] = []
        self.code_artifacts: list[CodeArtifact] = []
        self.cycles: list[dict[str, Any]] = []
        if self.config.resume:
            self._load_history()

    def _load_history(self) -> None:
        """恢复已有轮次的 finding/experiment/code，保证续跑论文包含全部研究。"""
        for cycle_dir in sorted(self.out_dir.glob("cycle-*")):
            try:
                if (cycle_dir / "finding.json").exists():
                    self.findings.append(Finding(**json.loads((cycle_dir / "finding.json").read_text(encoding="utf-8"))))
                if (cycle_dir / "experiment.json").exists():
                    self.results.append(
                        ExperimentResult(**json.loads((cycle_dir / "experiment.json").read_text(encoding="utf-8")))
                    )
                if (cycle_dir / "code.json").exists():
                    self.code_artifacts.append(
                        CodeArtifact(**json.loads((cycle_dir / "code.json").read_text(encoding="utf-8")))
                    )
            except Exception:
                continue

    def _survey_focus(self) -> str | None:
        """用已累积的研究结论构造本轮检索焦点。

        首轮（含 resume 后没有历史结论）返回 None，检索式与历史行为逐字一致；
        之后每轮把已得结论并入检索式，使文献调研随研究进展真正重新检索，而不是
        每轮产出字节相同的综述。
        """
        if not self.findings:
            return None
        return " ".join(f"{f.hypothesis_id} {f.title}" for f in self.findings)

    # ------------------------------------------------------------------ #
    def run(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        cycle_reports: list[CycleReport] = []
        existing = [p for p in self.out_dir.glob("cycle-*") if p.is_dir()]
        start_index = 1
        if existing:
            indices = []
            for path in existing:
                try:
                    indices.append(int(path.name.split("-")[1]))
                except (IndexError, ValueError):
                    continue
            start_index = max(indices, default=0) + 1
        for index in range(start_index, start_index + self.config.cycles):
            cycle_dir = ensure_dir(self.out_dir / f"cycle-{index:02d}")
            cycle_start = time.perf_counter()
            self._log("cycle_start", index, {"theme": self.theme})

            focus = self._survey_focus()
            hits, gaps, survey_md = survey_bundle(self.corpus, self.theme, focus)
            (cycle_dir / "survey.md").write_text(survey_md, encoding="utf-8")
            self._log(
                "survey",
                index,
                {"focus": focus, "hits": [h.note.id for h in hits], "gaps": [g.id for g in gaps]},
            )

            hypothesis = select_next(self.agenda)
            agenda_exhausted = hypothesis is None
            if agenda_exhausted:
                proposals = propose_hypotheses(self.findings, self.agenda)
                if proposals:
                    self.agenda.setdefault("hypotheses", []).extend(p.to_dict() for p in proposals)
                    save_agenda(self.agenda, cycle_dir / "agenda_extended.json")
                    self._log(
                        "agenda_extend",
                        index,
                        {"new_hypotheses": [p.id for p in proposals], "reason": "议程耗尽后自动生成"},
                    )
                    hypothesis = select_next(self.agenda)
            if hypothesis is None:
                # 迭代终止边界（如实标注）：propose_hypotheses 只在 H1/H4/H5 的结论
                # 满足硬编码条件时补 H4/H5/H6；三者跑完后返回 []，闭环硬停止。
                # 这是「少人工干预」的真实天花板：继续迭代必须由人工扩充
                # research/agenda.json，Agent 不会凭空造一个跑不了或重复的选题。
                self._log(
                    "stop",
                    index,
                    {
                        "reason": "议程耗尽且研判层无可执行新方向，需人工扩充 research/agenda.json",
                        "agenda_exhausted": agenda_exhausted,
                        "known_hypotheses": [h.get("id") for h in self.agenda.get("hypotheses", [])],
                    },
                )
                break
            mark(self.agenda, hypothesis.id, "running")
            method = design_method(hypothesis)
            write_json(cycle_dir / "method.json", method.to_dict())
            self._log("design", index, {"hypothesis": hypothesis.id, "template": method.template})

            try:
                code = CodeGenerator(self.config.templates_dir, cycle_dir / "code").generate(method)
                write_json(cycle_dir / "code.json", code.to_dict())
                self._log("codegen", index, {"module": code.module_name, "import_ok": code.import_ok})
                result = run_experiment(
                    method,
                    code,
                    ExperimentContext(self.config.project_root, cycle_dir, quick=self.config.quick),
                )
            except Exception as exc:  # noqa: BLE001
                code = CodeArtifact(
                    path="",
                    module_name="",
                    template=method.template,
                    params=dict(method.params),
                    syntax_ok=False,
                    import_ok=False,
                    classes=[],
                    sha256="",
                    error=f"{exc.__class__.__name__}: {exc}",
                )
                result = ExperimentResult(
                    experiment=method.experiment,
                    hypothesis_id=hypothesis.id,
                    success=False,
                    metrics={},
                    error=f"{exc.__class__.__name__}: {exc}",
                )
                self._log("experiment_error", index, {"error": result.error})
            write_json(cycle_dir / "experiment.json", result.to_dict())

            finding = analyze(hypothesis, result)
            write_json(cycle_dir / "finding.json", finding.to_dict())
            status = "supported" if finding.supported else ("inconclusive" if result.error else "rejected")
            mark(self.agenda, hypothesis.id, status)
            self._log("analysis", index, {"finding": finding.hypothesis_id, "supported": finding.supported, "status": status})

            self.results.append(result)
            self.findings.append(finding)
            self.code_artifacts.append(code)
            save_agenda(self.agenda, cycle_dir / "agenda_after_cycle.json")

            paper = build_paper(self.theme, hits, gaps, self.results, self.findings, self.code_artifacts, base_dir=self.out_dir)
            paper_md = cycle_dir / "paper.md"
            paper_md.write_text(
                paper.to_markdown().replace("](figures/", "](../figures/"), encoding="utf-8"
            )
            paper_docx = paper.to_docx(cycle_dir / "paper.docx")
            review_result = review(
                paper,
                self.findings,
                self.results,
                self.code_artifacts,
                self.agenda,
                test_count=_count_tests(self.config.project_root),
            )
            write_json(cycle_dir / "review.json", review_result.to_dict())
            self._log("review", index, {"overall": review_result.overall, "decision": review_result.decision})

            report = CycleReport(
                index=index,
                theme=self.theme,
                survey_markdown=survey_md,
                hypothesis=hypothesis,
                method=method,
                code=code,
                experiment=result,
                finding=finding,
                review=review_result,
                paper_markdown_path=str(paper_md),
                paper_docx_path=str(paper_docx) if paper_docx else None,
                seconds=time.perf_counter() - cycle_start,
            )
            cycle_reports.append(report)
            self.cycles.append(report.to_dict())
            write_json(cycle_dir / "cycle.json", report.to_dict())

        # 最终论文与议程
        hits, gaps, _ = survey_bundle(self.corpus, self.theme)
        final_paper = build_paper(self.theme, hits, gaps, self.results, self.findings, self.code_artifacts, base_dir=self.out_dir)
        final_md = self.out_dir / "paper.md"
        final_md.write_text(final_paper.to_markdown(), encoding="utf-8")
        final_docx = final_paper.to_docx(self.out_dir / "paper.docx")
        final_review = review(
            final_paper,
            self.findings,
            self.results,
            self.code_artifacts,
            self.agenda,
            test_count=_count_tests(self.config.project_root),
        )
        write_json(self.out_dir / "review.json", final_review.to_dict())
        save_agenda(self.agenda, self.out_dir / "next_agenda.json")
        write_json(self.out_dir / "ledger.json", self.ledger)
        report_md = self._render_report(final_md, final_docx, final_review)
        (self.out_dir / "report.md").write_text(report_md, encoding="utf-8")
        summary = {
            "theme": self.theme,
            "cycles": len(cycle_reports),
            "findings": [f.to_dict() for f in self.findings],
            "review": final_review.to_dict(),
            "paper_markdown": str(final_md),
            "paper_docx": str(final_docx) if final_docx else None,
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
        }
        write_json(self.out_dir / "summary.json", summary)
        return summary

    # ------------------------------------------------------------------ #
    def prepare_submission(self, venue: str = "generic", anonymous: bool | None = None) -> dict[str, Any]:
        """基于已有轮次构建投稿包：模拟评审 + 投稿门禁 + 匿名稿件 + 上传 bundle。"""
        from selfevo.research.submission import build_submission_package

        hits, gaps, _ = survey_bundle(self.corpus, self.theme)
        paper = build_paper(self.theme, hits, gaps, self.results, self.findings, self.code_artifacts, base_dir=self.out_dir)
        (self.out_dir / "paper.md").write_text(paper.to_markdown(), encoding="utf-8")
        paper.to_docx(self.out_dir / "paper.docx")
        verdict = build_submission_package(
            self.out_dir,
            paper,
            self.findings,
            self.results,
            self.code_artifacts,
            hits,
            venue=venue,
            anonymous=anonymous,
        )
        summary = {
            "decision": verdict.decision,
            "scientific_recommendation": verdict.scientific_recommendation,
            "meta_review": verdict.meta_review,
            "checks": verdict.checks,
            "package_dir": verdict.package_dir,
            "files": verdict.files,
            "venue": venue,
            "bundle": next((f for f in verdict.files if f.endswith(".zip")), None),
        }
        write_json(self.out_dir / "submission_summary.json", to_jsonable(summary))
        return summary

    # ------------------------------------------------------------------ #
    def _log(self, stage: str, cycle: int, payload: dict[str, Any]) -> None:
        self.ledger.append(
            {"stage": stage, "cycle": cycle, "payload": to_jsonable(payload), "elapsed": round(time.time(), 3)}
        )

    def _render_report(self, paper_md: Path, paper_docx: Path | None, review_result) -> str:
        lines = [f"# 自主研究闭环报告：{self.theme}", ""]
        lines.append(f"共完成 {len(self.cycles)} 轮，生成论文草稿 `{paper_md.name}`。")
        if paper_docx:
            lines.append(f"DOCX：`{paper_docx.name}`。")
        lines.append("")
        lines.append("## 假设与结论")
        lines.append("")
        lines.append("| 假设 | 结论 | 摘要 |")
        lines.append("| --- | --- | --- |")
        for finding in self.findings:
            lines.append(
                f"| {finding.hypothesis_id} | {'支持' if finding.supported else '未支持'} | {finding.summary} |"
            )
        lines.append("")
        lines.append("## 复审评分")
        lines.append("")
        for key, value in review_result.scores.items():
            lines.append(f"- {key}: {value}")
        lines.append(f"- overall: {review_result.overall}（{review_result.decision}）")
        lines.append("")
        lines.append("## 下一步")
        lines.append("")
        for action in review_result.next_actions:
            lines.append(f"- {action}")
        lines.append("")
        lines.append("## 每轮产物")
        lines.append("")
        for cycle in self.cycles:
            lines.append(
                f"- 第 {cycle['index']} 轮：`cycle-{cycle['index']:02d}/`，"
                f"{cycle['hypothesis']['id']} {cycle['hypothesis']['title']}，"
                f"代码 `{Path(cycle['code']['path']).name}`，耗时 {cycle['seconds']:.1f}s"
            )
        lines.append("")
        return "\n".join(lines)
