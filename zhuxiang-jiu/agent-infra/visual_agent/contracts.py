"""决策契约(原方案 types.py, 避免遮蔽标准库 types 改名 contracts.py)

所有图形分析结果必须符合本契约(schema-mirror: 手写校验, 不引第三方)。
契约字段对照原方案 VisualAnalysisDecision 并按本站场景精简:
    type: CODE_FIX | COMPLIANCE_REVIEW | PRODUCT_MATCH | SECURITY_ALERT
    priority: P0..P3; action.level: AUTO | SUGGEST | TICKET | HUMAN_REVIEW_ONLY
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

VALID_SCENES = ("web-dev", "after-sales", "product-search", "qc")
VALID_TYPES = ("CODE_FIX", "COMPLIANCE_REVIEW", "PRODUCT_MATCH",
               "SECURITY_ALERT", "QC_REVIEW")
VALID_PRIORITIES = ("P0", "P1", "P2", "P3")
VALID_ACTION_LEVELS = ("AUTO", "SUGGEST", "TICKET", "HUMAN_REVIEW_ONLY")

# 红线阈值: 低于此置信度强制人工复核(原方案保留项)
HUMAN_REVIEW_THRESHOLD = 0.7

_DECISION_ID_RE = re.compile(r"^vad-\d{12}-[0-9a-f]{4}$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def new_decision_id(now: datetime | None = None) -> str:
    """vad-YYYYMMDDHHMM-xxxx(可读时间前缀 + 短随机后缀防同分钟碰撞)"""
    import uuid

    now = now or datetime.now()
    return f"vad-{now.strftime('%Y%m%d%H%M')}-{uuid.uuid4().hex[:4]}"


@dataclass
class VisualAnalysisDecision:
    """单张图像分析的结构化决策(唯一合法输出形态, 禁止自由文本)"""

    id: str
    scene: str
    type: str
    priority: str
    evidence: dict[str, Any] = field(default_factory=dict)
    action: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    requires_human_review: bool = True
    created_at: str = field(
        default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    # ---------- 校验 ----------
    def validate(self) -> None:
        if not _DECISION_ID_RE.match(self.id):
            raise ValueError(f"决策ID格式非法: {self.id!r} (期望 vad-YYYYMMDDHHMM-xxxx)")
        if self.scene not in VALID_SCENES:
            raise ValueError(f"scene 非法: {self.scene!r} (枚举 {VALID_SCENES})")
        if self.type not in VALID_TYPES:
            raise ValueError(f"type 非法: {self.type!r} (枚举 {VALID_TYPES})")
        if self.priority not in VALID_PRIORITIES:
            raise ValueError(f"priority 非法: {self.priority!r}")
        level = self.action.get("level")
        if level not in VALID_ACTION_LEVELS:
            raise ValueError(f"action.level 非法: {level!r} (枚举 {VALID_ACTION_LEVELS})")
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError(f"confidence 越界: {self.confidence}")
        if self.requires_human_review != (self.confidence < HUMAN_REVIEW_THRESHOLD):
            # 红线一致性: 复核标志必须与阈值判定一致(高置信可显式要求复核, 低置信必须复核)
            if self.confidence < HUMAN_REVIEW_THRESHOLD and not self.requires_human_review:
                raise ValueError("confidence<0.7 却未标记人工复核(红线违约)")
        if not _ISO_RE.match(self.created_at):
            raise ValueError(f"created_at 非 ISO8601: {self.created_at!r}")
        if not isinstance(self.evidence, dict) or not isinstance(self.action, dict):
            raise ValueError("evidence/action 必须为 dict")

    # ---------- 序列化 ----------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "VisualAnalysisDecision":
        obj = cls(
            id=d["id"], scene=d["scene"], type=d["type"], priority=d["priority"],
            evidence=dict(d.get("evidence") or {}), action=dict(d.get("action") or {}),
            confidence=float(d.get("confidence", 0.0)),
            requires_human_review=bool(d.get("requires_human_review", True)),
            created_at=d.get("created_at", ""),
        )
        obj.validate()
        return obj
