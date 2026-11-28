"""自主研究闭环：文献调研、方法设计、代码生成、实验分析、论文撰写与复审。"""

from selfevo.research.agent import ResearchAgent, ResearchConfig
from selfevo.research.literature import LiteratureCorpus, survey_bundle
from selfevo.research.submission import build_submission_package, run_submission_gate, simulate_peer_review
from selfevo.research.models import (
    CodeArtifact,
    CycleReport,
    ExperimentResult,
    Finding,
    Gap,
    Hypothesis,
    LiteratureHit,
    LiteratureNote,
    MethodSpec,
    Review,
)

__all__ = [
    "ResearchAgent",
    "ResearchConfig",
    "LiteratureCorpus",
    "survey_bundle",
    "LiteratureNote",
    "LiteratureHit",
    "Gap",
    "Hypothesis",
    "MethodSpec",
    "CodeArtifact",
    "ExperimentResult",
    "Finding",
    "Review",
    "CycleReport",
    "build_submission_package",
    "simulate_peer_review",
    "run_submission_gate",
]
