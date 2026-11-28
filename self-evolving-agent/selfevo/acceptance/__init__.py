"""可执行验收门禁（Acceptance Gate）。"""

from selfevo.acceptance.config import AcceptanceConfig, DEFAULT_CONFIG_PATH, GateSpec, MetricDef
from selfevo.acceptance.engine import ChangeSpec, GateEngine, GateOutcome, MetricSeries, Verdict
from selfevo.acceptance.stats import PairedStats, bh_fdr, paired_stats
from selfevo.acceptance.thresholds import (
    ThresholdPolicy,
    build_policy,
    calibration_table,
    explain,
    overlay,
)

__all__ = [
    "AcceptanceConfig",
    "DEFAULT_CONFIG_PATH",
    "GateSpec",
    "MetricDef",
    "ChangeSpec",
    "GateEngine",
    "GateOutcome",
    "MetricSeries",
    "Verdict",
    "PairedStats",
    "paired_stats",
    "bh_fdr",
    "ThresholdPolicy",
    "build_policy",
    "calibration_table",
    "explain",
    "overlay",
]
