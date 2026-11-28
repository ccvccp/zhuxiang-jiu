# -*- coding: utf-8 -*-
"""假设契约与准入闸门 (P2-10, 方案 §4.3)。

两条硬闸门(蓝图逐字):
  ★「否证条件缺失的假设一律不予入选——防止 Agent 生成不可证伪的空话。」
  ★ 同方向已被否证需给出差异点才允许重提(知识库去重强制检索)。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class ProductionHypothesis:
    """生产/基础设施侧假设(与 research.models.Hypothesis 的原型契约分栏, 不得混用)。"""
    id: str                       # H-01 ..
    defect_id: str                # 绑定 DefectEvent
    claim: str                    # 可验证的单句主张
    target: str                   # 作用面(如 omni_yaml/4090D max_num_seqs/探针逻辑)
    direction: str                # 知识库同方向聚合键
    expected_gain: dict           # {metric: 预期增益%, ci_note}
    cost_gpu_hours: float
    cost_human_minutes: float
    experiment_draft: str         # 实验编号草案/复现命令
    falsification: str            # 否证条件: 明确"什么结果说明我错了"
    novelty: float = 0.0          # 0-1
    risk: float = 0.0             # 0-1(爆炸半径)
    status: str = "pending"       # pending | admitted | blocked | validated | falsified
    block_reason: str = ""        # blocked 时必填(如 需开机授权)
    difference_statement: str = ""  # 同方向被否证后重提时的差异点
    forbidden_surface: bool = False  # 是否触及主干训练脚本/线上配置(审批位①条件②)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AdmitDecision:
    hypothesis_id: str
    admitted: bool
    reason: str
    kb_checks: dict = field(default_factory=dict)


def admit(h: ProductionHypothesis, kb) -> AdmitDecision:
    """准入闸门: 否证条件 ∧ 知识库去重 ∧ 阻塞项三查。"""
    if not (h.falsification or "").strip():
        return AdmitDecision(h.id, False, "NO_FALSIFICATION(否证条件缺失, 一律不予入选)")
    if not (h.claim or "").strip():
        return AdmitDecision(h.id, False, "NO_CLAIM")
    dedup = kb.dedup_check(h.direction)
    checks = {"dedup": dedup}
    if dedup["requires_difference_statement"] and not h.difference_statement.strip():
        return AdmitDecision(h.id, False,
                             "DUPLICATE_DIRECTION(同方向已被否证×%d, 重提必须附差异声明)"
                             % dedup["falsified_count"], checks)
    if h.status == "blocked" and not h.block_reason:
        return AdmitDecision(h.id, False, "BLOCKED_WITHOUT_REASON", checks)
    return AdmitDecision(h.id, True, "OK", checks)
