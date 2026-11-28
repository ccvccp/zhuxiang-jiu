# -*- coding: utf-8 -*-
"""优先级排序器与审批位① (P2-11, 方案 §4.3 排序公式 + §7.2 预算内自动放行)。

Score(h) = E[gain]·P(success) − λ·Cost − μ·Risk + β·Novelty
  E[gain]   知识库同方向后验均值; 新方向=全库中位数×0.6(保守先验)
  P(success) = 缺陷检出器准确率 × 可行性先验(探针侧 FeedbackLedger 供前者)
  Cost      GPU 小时归一(含小规模验证+全量复现两段预算)
  Novelty   保底探索: 每轮固定划出 15%-20% 配额给高 Novelty 假设

阶段参数: 早期 β 偏大(能力验证), 中后期 λ/μ 偏大(稳定收益) —— 用 preset 表达。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

EARLY = {"lambda": 0.05, "mu": 0.10, "beta": 0.20, "cost_scale_gpu_hours": 24.0}
MATURE = {"lambda": 0.20, "mu": 0.25, "beta": 0.05, "cost_scale_gpu_hours": 24.0}

NOVELTY_QUOTA_MIN = 0.15
NOVELTY_QUOTA_MAX = 0.20


@dataclass
class Ranked:
    hypothesis: dict            # ProductionHypothesis.to_dict()
    score: float
    e_gain: float
    p_success: float
    novelty: float
    quota_bucket: str           # "main" | "novelty"

    def to_dict(self) -> dict:
        return {**asdict(self), "hypothesis": self.hypothesis}


def score_one(h: dict, kb, detector_accuracy: float | None = None,
              feasibility: float = 0.5, preset: dict | None = None) -> Ranked:
    p = preset or EARLY
    prior = kb.prior_gain(h["direction"])
    e_gain = float(prior["e_gain"])
    p_success = (detector_accuracy if detector_accuracy is not None else 0.5) * feasibility
    cost_norm = float(h.get("cost_gpu_hours", 0.0)) / p["cost_scale_gpu_hours"]
    score = (e_gain * p_success
             - p["lambda"] * cost_norm
             - p["mu"] * float(h.get("risk", 0.0))
             + p["beta"] * float(h.get("novelty", 0.0)))
    return Ranked(hypothesis=h, score=round(score, 4), e_gain=e_gain,
                  p_success=round(p_success, 4), novelty=float(h.get("novelty", 0.0)),
                  quota_bucket="main")


def rank(hypotheses: list[dict], kb, detector_accuracy: float | None = None,
         feasibility: float = 0.5, preset: dict | None = None) -> list[Ranked]:
    out = [score_one(h, kb, detector_accuracy, feasibility, preset) for h in hypotheses]
    return sorted(out, key=lambda r: -r.score)


def select_with_novelty_quota(ranked: list[Ranked], total_slots: int,
                              quota_ratio: float = NOVELTY_QUOTA_MIN) -> list[Ranked]:
    """主配额按分数取前 (1-q)·slots; 剩余 slot 强制给未入选的最高 Novelty(保底探索)。"""
    if total_slots <= 0 or not ranked:
        return []
    quota_ratio = min(max(quota_ratio, NOVELTY_QUOTA_MIN), NOVELTY_QUOTA_MAX)
    novelty_slots = round(total_slots * quota_ratio)
    main_slots = total_slots - novelty_slots
    selected = ranked[:main_slots]
    rest = [r for r in ranked[main_slots:]]
    for r in sorted(rest, key=lambda r: -r.novelty)[:novelty_slots]:
        r.quota_bucket = "novelty"
        selected.append(r)
    return sorted(selected, key=lambda r: -r.score)


# ---------------------------------------------------------------- 审批位①
@dataclass
class ApprovalDecision:
    hypothesis_id: str
    auto_passed: bool
    reasons: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def approval_position_1(h: dict, kb, *, gpu_quota_hours: float,
                        auto_ratio: float = 0.25,
                        forbidden_surfaces: tuple[str, ...] = ("train_main_scripts",
                                                               "prod_online_config")) -> ApprovalDecision:
    """预算内自动放行三条件(§7.2, 全满足才自动):
      ① 预计 GPU 小时 ≤ 单轮配额×auto_ratio
      ② 作用面不触及禁止改动面(主干训练脚本/线上配置) 或显式标红 forbidden_surface
      ③ 知识库同方向无红线退化史
    其余(超配额/触禁止面/高Novelty高风险/同方向连否≥2仍重提)强制升级人工。
    """
    reasons: list[str] = []
    if float(h.get("cost_gpu_hours", 0.0)) > gpu_quota_hours * auto_ratio:
        reasons.append("OVER_QUOTA")
    if h.get("forbidden_surface") or h.get("target") in forbidden_surfaces:
        reasons.append("FORBIDDEN_SURFACE")
    if kb.has_redline_regression(h["direction"]):
        reasons.append("REDLINE_HISTORY")
    if float(h.get("novelty", 0.0)) >= 0.7 and float(h.get("risk", 0.0)) >= 0.5:
        reasons.append("HIGH_NOVELTY_HIGH_RISK_MANUAL")   # 探索性改动不进自动放行
    return ApprovalDecision(h["id"], not reasons, reasons)
