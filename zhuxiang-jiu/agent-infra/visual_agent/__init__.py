"""图形分析 Agent(P0 基座)——感知/认知/决策三层, 见 docs/图形分析Agent重设计方案.md

重设计要点(对照原 TS 方案):
    - Python 纯标准库为主(PIL 可选 fail-soft), 与 agent-infra 同构
    - 认知层直接复用 knowledge_query(44+ 事故三元组), 不新建图谱
    - 决策契约化: VisualAnalysisDecision, 杜绝自由文本幻觉
    - 红线: 只建议不自动改线上; confidence<0.7 强制人工复核; 只存哈希不存原图
"""
from visual_agent.contracts import (
    HUMAN_REVIEW_THRESHOLD,
    VALID_ACTION_LEVELS,
    VALID_PRIORITIES,
    VALID_SCENES,
    VALID_TYPES,
    VisualAnalysisDecision,
)
from visual_agent.decision import (
    build_decision,
    classify_action,
    compute_confidence,
    priority_of,
)
from visual_agent.pipeline import analyze

__all__ = [
    "analyze", "VisualAnalysisDecision",
    "classify_action", "compute_confidence", "priority_of",
    "build_decision",
    "VALID_SCENES", "VALID_TYPES", "VALID_PRIORITIES", "VALID_ACTION_LEVELS",
    "HUMAN_REVIEW_THRESHOLD",
]
