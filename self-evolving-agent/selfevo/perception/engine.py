"""感知引擎：画像采集 → 阈值规则 → 模式识别 → 证据融合。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from selfevo.experiments.workload import Workload
from selfevo.model.genome import Genome
from selfevo.nn.model import MLP
from selfevo.nn.train import TrainResult
from selfevo.perception.defects import Defect, detect_by_thresholds, fuse
from selfevo.perception.pattern import DefectPatternModel
from selfevo.perception.profile import PerceptionConfig, ProfileReport, profile_model


@dataclass
class PerceptionResult:
    report: ProfileReport
    defects: list[Defect]
    health_score: float
    sources: dict[str, int] = field(default_factory=dict)

    @property
    def top_defect(self) -> Defect | None:
        return self.defects[0] if self.defects else None

    @property
    def is_healthy(self) -> bool:
        return self.health_score >= 0.75

    def codes(self) -> list[str]:
        return [d.code for d in self.defects]

    def to_dict(self) -> dict[str, Any]:
        return {
            "report": self.report.to_dict(),
            "defects": [d.to_dict() for d in self.defects],
            "health_score": self.health_score,
            "sources": self.sources,
        }

    def summary(self) -> str:
        if not self.defects:
            return "未检测到显著架构缺陷"
        parts = [f"{d.name}({d.severity:.2f}/{d.confidence:.2f})" for d in self.defects[:4]]
        return "；".join(parts)


class PerceptionEngine:
    """组合可解释阈值与数据驱动模式识别，输出统一缺陷报告。"""

    def __init__(
        self,
        config: PerceptionConfig | None = None,
        pattern_model: DefectPatternModel | None = None,
    ) -> None:
        self.config = config or PerceptionConfig()
        self.pattern_model = pattern_model

    def perceive(
        self,
        model: MLP,
        genome: Genome,
        workload: Workload,
        *,
        history: TrainResult | None = None,
        use_pattern: bool = True,
    ) -> PerceptionResult:
        report = profile_model(model, genome, workload, history=history, config=self.config)
        rule_defects = detect_by_thresholds(report, self.config)
        pattern_defects: list[Defect] = []
        if use_pattern and self.pattern_model is not None:
            pattern_defects = self.pattern_model.detect(report)
        defects = fuse(rule_defects, pattern_defects)
        max_score = max((d.score for d in defects), default=0.0)
        health = float(max(0.0, min(1.0, 1.0 - max_score)))
        return PerceptionResult(
            report=report,
            defects=defects,
            health_score=health,
            sources={
                "rule": len(rule_defects),
                "pattern": len(pattern_defects),
                "fused": len(defects),
            },
        )
