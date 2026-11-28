"""审计落盘(P1)——决策可追溯(原方案 AuditLogger 本站版)

红线: 只落决策 JSON(含 image_sha256), 不复制原图;
高价值决策打 kb_candidate 标记, 走 triple_extractor 人工确认流程入库。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from visual_agent.contracts import VisualAnalysisDecision

RULE_VERSION = "visual-agent-p1"
DEFAULT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "visual_decisions")


def kb_candidate(decision: VisualAnalysisDecision) -> bool:
    """是否值得登记为知识库候选(仍需人工确认, 不盲写)"""
    return decision.type == "SECURITY_ALERT" or decision.confidence >= 0.9


def record(decision: VisualAnalysisDecision,
           audit_dir: str | None = None) -> str:
    """决策 JSON 落盘, 返回路径(目录自动创建)"""
    d = os.path.abspath(audit_dir or DEFAULT_DIR)
    os.makedirs(d, exist_ok=True)
    payload = decision.to_dict()
    payload["rule_version"] = RULE_VERSION
    payload["recorded_at"] = datetime.now(timezone.utc).isoformat(
        timespec="seconds")
    payload["kb_candidate"] = kb_candidate(decision)
    path = os.path.join(d, f"{decision.id}.json")
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    return path
