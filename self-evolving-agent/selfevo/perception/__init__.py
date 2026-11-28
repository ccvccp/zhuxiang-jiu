"""架构缺陷感知：运行时探针、指标体系、阈值规则与模式识别。"""

from selfevo.perception.defects import Defect, DEFECT_CATALOG, detect_by_thresholds, fuse
from selfevo.perception.engine import PerceptionEngine, PerceptionResult
from selfevo.perception.pattern import DefectPatternModel, profile_features
from selfevo.perception.profile import PerceptionConfig, ProfileReport, profile_model

__all__ = [
    "Defect",
    "DEFECT_CATALOG",
    "detect_by_thresholds",
    "fuse",
    "PerceptionEngine",
    "PerceptionResult",
    "DefectPatternModel",
    "profile_features",
    "PerceptionConfig",
    "ProfileReport",
    "profile_model",
]
