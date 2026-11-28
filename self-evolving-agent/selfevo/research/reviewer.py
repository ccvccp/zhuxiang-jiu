"""论文/研究复审：启发式评分、弱点识别与下一轮议程建议。"""

from __future__ import annotations

from typing import Any, Sequence

import numpy as np

from selfevo.research.models import CodeArtifact, ExperimentResult, Finding, Hypothesis, Review
from selfevo.research.writer import PaperDraft


def _clip(value: float) -> float:
    return float(min(5.0, max(1.0, value)))


def review(
    paper: PaperDraft,
    findings: Sequence[Finding],
    results: Sequence[ExperimentResult],
    code_artifacts: Sequence[CodeArtifact],
    agenda: dict[str, Any],
    *,
    test_count: int = 0,
) -> Review:
    supported = sum(1 for f in findings if f.supported)
    rejected = sum(1 for f in findings if not f.supported)
    sections = len(paper.sections)
    words = len(paper.abstract.split()) + sum(len(p.split()) for s in paper.sections for p in s.paragraphs)
    imported = sum(1 for a in code_artifacts if a.import_ok)

    novelty = _clip(2.2 + 0.7 * supported + 0.12 * sections)
    evidence = _clip(2.2 + 0.6 * len(results) + 0.5 * supported + (0.3 if words > 600 else 0.0))
    rigor = _clip(2.2 + 0.5 * len(results) + 0.4 * imported + (0.5 if test_count >= 50 else 0.0))
    clarity = _clip(min(4.6, 2.8 + 0.2 * sections + (0.4 if len(paper.abstract) > 200 else 0.0)))
    reproducibility = _clip(
        2.4 + 0.5 * len(code_artifacts) + 0.5 * (imported == len(code_artifacts) and len(code_artifacts) > 0)
    )
    scores = {
        "novelty": round(novelty, 2),
        "evidence": round(evidence, 2),
        "rigor": round(rigor, 2),
        "clarity": round(clarity, 2),
        "reproducibility": round(reproducibility, 2),
    }
    overall = round(float(np.mean(list(scores.values()))), 2)
    # fail-closed 天花板（如实标注，不得为「跑通闭环」放宽）：
    # 1) clarity 上限硬编码 4.6 ⇒ 五维均值最高 (5+5+5+4.6+5)/5 = 4.92；
    # 2) accept 还要求 rejected == 0，即全部假设都被数据支持。
    # 因此 "accept" 在当前评审器下结构性不可达：自动流水线不会自宣录用，
    # 录用与否始终归人工/外部评审。放宽这两条属于刷分，禁止。
    if overall >= 4.0 and rejected == 0:
        decision = "accept"
    elif overall >= 3.0 or rejected > 0:
        decision = "revise"
    else:
        decision = "reject"

    strengths = []
    if supported:
        strengths.append(f"有 {supported} 个假设得到数据支持，并给出效应量与置信区间")
    if code_artifacts and imported == len(code_artifacts):
        strengths.append("生成代码全部通过语法与导入校验，可复现")
    if test_count >= 50:
        strengths.append(f"工程侧有 {test_count} 项测试兜底")
    if sections >= 6:
        strengths.append("论文结构完整，包含相关工作、方法、实验、讨论与有效性威胁")

    weaknesses = []
    if rejected:
        weaknesses.append(f"有 {rejected} 个假设未获支持，需要解释或修改实验设计")
    if len(results) < 3:
        weaknesses.append("研究轮次偏少，结论的稳健性有限")
    if any(r.experiment == "gate_sensitivity" for r in results):
        weaknesses.append("门禁研究基于模拟变更流，尚未接入真实评测分布")
    weaknesses.append("预判轨迹规模小（48 条），测试样本只有数十条")
    if any(
        f.hypothesis_id == "H1" and f.supported and not f.evidence.get("beats_best_single", True)
        for f in findings
    ):
        weaknesses.append("H1 虽优于 LSTM，但未超过最佳单模型岭回归，实用性证据不足")
    weaknesses.append("论文由规则化写作器生成，引用与表述仍需人工复核")

    pending = [h["id"] for h in agenda.get("hypotheses", []) if h.get("status") == "pending"]
    next_actions = []
    if pending:
        next_actions.append(f"继续执行待验证假设：{', '.join(pending)}")
    next_actions.append("用团队真实 σ/n 重跑门禁阈值敏感性，替换模拟假设")
    next_actions.append("把预判实验扩展到 ≥5 个种子与真实轨迹")
    if any(r.experiment == "gate_sensitivity" and not r.success for r in results):
        next_actions.append("重设 H2 的成功判据：把误接收下降与真接收损失按业务成本加权，而不是要求两者同时达标")
        next_actions.append("对 decode 的 3% 与 8% 分别做业务成本定价，避免一刀切提高 floor")
    next_actions.append("补充人工评审与外部基线，降低单一自动指标的风险")

    return Review(
        scores=scores,
        overall=overall,
        strengths=strengths,
        weaknesses=weaknesses,
        next_actions=next_actions,
        decision=decision,
        next_hypotheses=pending,
    )


def propose_hypotheses(
    findings: Sequence[Finding],
    agenda: dict[str, Any],
) -> list[Hypothesis]:
    """议程耗尽时，从已完成的否证/保留意见中生成可执行的新假设。

    只生成有对应实验实现与模板的假设，避免“提出一个跑不了的选题”。
    """
    existing = {h.get("id") for h in agenda.get("hypotheses", [])}
    if any(h.get("status") == "pending" for h in agenda.get("hypotheses", [])):
        return []
    proposals: list[Hypothesis] = []
    h1 = next((f for f in findings if f.hypothesis_id == "H1"), None)
    h4 = next((f for f in findings if f.hypothesis_id == "H4"), None)
    h5 = next((f for f in findings if f.hypothesis_id == "H5"), None)
    if (
        h1 is not None
        and h1.supported
        and not h1.evidence.get("beats_best_single", True)
        and "H4" not in existing
    ):
        proposals.append(
            Hypothesis(
                id="H4",
                title="固定岭回归为主的混合权重比验证集选权更稳",
                question=(
                    "固定 LSTM 权重 0.1（岭回归 0.9）是否在留出集上不劣于验证集选权，"
                    "并接近最佳单模型岭回归？"
                ),
                priority=0.8,
                status="pending",
                experiment="ensemble_strategy_benchmark",
                codegen="hybrid_predictor",
                success_metric="mae",
                expected_direction="lower",
                evidence_gap="H1 的验证集选权在内层过拟合，测试 MAE 反超岭回归",
                rationale="小权重固定混合可降低权重选择方差；若收益仍不敌岭回归，应直接采用岭回归。",
            )
        )
    if h4 is not None and h4.supported and "H5" not in existing:
        proposals.append(
            Hypothesis(
                id="H5",
                title="固定 0.1 混合的优势在多种子划分下稳健",
                question=(
                    "在 10 次按轨迹分组的重复划分下，固定 0.1 混合的 MAE 是否仍低于岭回归，"
                    "且不劣于验证集选权？"
                ),
                priority=0.78,
                status="pending",
                experiment="ensemble_robustness",
                codegen="hybrid_predictor",
                success_metric="mae",
                expected_direction="lower",
                evidence_gap="H4 只在一个 60 条样本的留出集上成立，缺少多划分稳健性检验",
                rationale="投稿级结论需要跨划分的均值、方差与配对检验；单次划分可能是偶然。",
            )
        )
    if h5 is not None and "H6" not in existing:
        proposals.append(
            Hypothesis(
                id="H6",
                title="固定 0.1 的优势在第二任务族复现",
                question=(
                    "在第二个任务族（4 类、28 维、深度 2 教师）的 10 次轨迹划分上，"
                    "固定 0.1 混合是否仍优于岭回归并接近验证选权？"
                ),
                priority=0.76,
                status="pending",
                experiment="external_replication",
                codegen="hybrid_predictor",
                success_metric="mae",
                expected_direction="lower",
                evidence_gap="H4/H5 都来自同一批 48 条合成轨迹，缺少第二个任务族的外部效度",
                rationale="外部复现是投稿级实证研究的最低要求；不复现也是有价值的结果。",
            )
        )
    return proposals
