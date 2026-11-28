"""自主研究闭环的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from selfevo.utils import to_jsonable


@dataclass
class LiteratureNote:
    id: str
    title: str
    authors: str
    year: int
    venue: str
    abstract: str
    key_points: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def citation(self) -> str:
        return f"{self.authors}. {self.title}[{self.venue}]. {self.year}."


@dataclass
class LiteratureHit:
    note: LiteratureNote
    score: float
    matched_terms: list[str] = field(default_factory=list)


@dataclass
class Gap:
    id: str
    description: str
    evidence_ids: list[str]
    score: float = 0.0
    severity: float = 0.5


@dataclass
class Hypothesis:
    id: str
    title: str
    question: str
    priority: float
    status: str = "pending"  # pending | running | supported | rejected | inconclusive
    experiment: str = ""
    codegen: str = ""
    success_metric: str = ""
    expected_direction: str = "lower"
    evidence_gap: str = ""
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable({f: getattr(self, f) for f in self.__dataclass_fields__})


@dataclass
class MethodSpec:
    hypothesis_id: str
    variant_name: str
    description: str
    template: str
    params: dict[str, Any]
    experiment: str
    baseline: str
    success_criterion: str

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable({f: getattr(self, f) for f in self.__dataclass_fields__})


@dataclass
class CodeArtifact:
    path: str
    module_name: str
    template: str
    params: dict[str, Any]
    syntax_ok: bool
    import_ok: bool
    classes: list[str]
    sha256: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable({f: getattr(self, f) for f in self.__dataclass_fields__})


@dataclass
class ExperimentResult:
    experiment: str
    hypothesis_id: str
    success: bool
    metrics: dict[str, Any]
    tables: list[dict[str, Any]] = field(default_factory=list)
    figures: list[dict[str, str]] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable({f: getattr(self, f) for f in self.__dataclass_fields__})


@dataclass
class Finding:
    hypothesis_id: str
    title: str
    supported: bool
    summary: str
    evidence: dict[str, Any]
    caveats: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable({f: getattr(self, f) for f in self.__dataclass_fields__})


@dataclass
class Review:
    scores: dict[str, float]
    overall: float
    strengths: list[str]
    weaknesses: list[str]
    next_actions: list[str]
    # accept 结构性不可达（clarity 上限 4.6 + 要求 rejected==0），见 reviewer.review 的 fail-closed 说明
    decision: str  # revise | reject（accept 仅为类型上界，自动评审不会产出）
    next_hypotheses: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable({f: getattr(self, f) for f in self.__dataclass_fields__})


@dataclass
class CycleReport:
    index: int
    theme: str
    survey_markdown: str
    hypothesis: Hypothesis
    method: MethodSpec
    code: CodeArtifact
    experiment: ExperimentResult
    finding: Finding
    review: Review
    paper_markdown_path: str
    paper_docx_path: str | None
    seconds: float

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable({f: getattr(self, f) for f in self.__dataclass_fields__})
