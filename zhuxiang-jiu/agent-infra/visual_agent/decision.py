"""决策输出层——置信度计算 / 行动分级 / 契约构建(确定性, 可测)

分级阈值继承原方案 classifyAction:
    >=0.95 且影响 LOW 且有产物 -> AUTO(本站限定: 仅本地无害操作)
    >=0.80 -> SUGGEST; >=0.60 -> TICKET; 其余 -> HUMAN_REVIEW_ONLY
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from visual_agent.contracts import (
    HUMAN_REVIEW_THRESHOLD,
    VALID_SCENES,
    VisualAnalysisDecision,
    new_decision_id,
)

_SCENE_TYPE = {
    "web-dev": "CODE_FIX",
    "after-sales": "COMPLIANCE_REVIEW",
    "product-search": "PRODUCT_MATCH",
}


def clamp_confidence(x: float) -> float:
    return min(1.0, max(0.0, float(x)))


def classify_action(confidence: float, impact: str = "MEDIUM",
                    has_generated_code: bool = False) -> str:
    """行动分级(AUTO 仅限本地无害操作; 线上变更永远人工)"""
    if confidence >= 0.95 and impact == "LOW" and has_generated_code:
        return "AUTO"
    if confidence >= 0.80:
        return "SUGGEST"
    if confidence >= 0.60:
        return "TICKET"
    return "HUMAN_REVIEW_ONLY"


def priority_of(confidence: float, pii_hit: bool = False) -> str:
    if confidence > 0.90 or (pii_hit and confidence > 0.80):
        return "P0"
    if confidence > 0.70:
        return "P1"
    if confidence > 0.50:
        return "P2"
    return "P3"


def compute_confidence(perception: dict[str, Any],
                       cognition: dict[str, Any]) -> float:
    """确定性置信度模型(可解释可回归):

    base 0.30(有图)
      +0.10 OCR 出文本 / -0.10 OCR 失败
      +0.25 命中错误关键词
      +0.20 首个知识库关联实体, +0.05 每个额外(至多再+0.10)
      +0.15 命中 PII(敏感凭证场景强信号)
    上限 0.95(永不 1.0: 保留人工复核空间)
    """
    conf = 0.30
    if perception.get("ocr_ok") and cognition.get("ocr_chars", 0) > 0:
        conf += 0.10
    else:
        conf -= 0.10
    if cognition.get("error_keywords"):
        conf += 0.25
    n_ent = len(cognition.get("knowledge_hits") or [])
    if n_ent:
        conf += 0.20 + min(0.10, max(0, n_ent - 1) * 0.05)
    if cognition.get("pii_hits"):
        conf += 0.15
    return clamp_confidence(min(conf, 0.95))


def _decide_type(scene: str, cognition: dict[str, Any]) -> str:
    if cognition.get("severe_pii"):
        return "SECURITY_ALERT"  # 身份证等重级 PII 无视场景升级
    return _SCENE_TYPE[scene]


def _suggestions(cognition: dict[str, Any]) -> list[str]:
    out: list[str] = []
    hits = cognition.get("knowledge_hits") or []
    for hit in hits:
        if hit.get("best_fix"):
            out.append(
                f"{hit['entity']}: 历史已修复 -> {hit['best_fix']}"
                f"(衰减分 {hit['score']}, 核对该修复是否仍在线上)")
    if hits and not out:
        ent = ", ".join(h["entity"] for h in hits)
        out.append(f"关联实体 {ent} 无直接修复项, 用 knowledge_query.why() 展开因果链")
    if not hits:
        out.append("知识库无直接关联, 按 docs/进化检查清单.md A-F 组逐组排查")
    # 场景专属 SOP 引用由 scenes.py 适配器统一管理, 基础层不重复
    if cognition.get("pii_hits"):
        out.append(f"PII 已脱敏记录({len(cognition['pii_hits'])} 类), "
                   "生成对外材料前先走脱敏副本")
    return out[:5]


def build_decision(scene: str, perception: dict[str, Any],
                   cognition: dict[str, Any]) -> VisualAnalysisDecision:
    """感知+认知 -> 契约化决策(唯一出口)"""
    if scene not in VALID_SCENES:
        raise ValueError(f"scene 非法: {scene!r}")
    conf = compute_confidence(perception, cognition)
    pii_hit = bool(cognition.get("pii_hits"))
    dtype = _decide_type(scene, cognition)
    # AUTO 仅当本地无害且高置信; 默认 SUGGEST 起评
    level = classify_action(conf, impact="LOW",
                            has_generated_code=False)
    ocr_text = (perception.get("ocr_text") or "").strip()
    kws = [k["name"] for k in cognition.get("error_keywords") or []]
    summary = (f"[{scene}/{dtype}] "
               f"关键词 {len(kws)} 类{('(' + ','.join(kws) + ')') if kws else ''}; "
               f"知识库关联 {len(cognition.get('knowledge_hits') or [])} 实体; "
               f"PII {len(cognition.get('pii_hits') or [])} 类"
               f"{('(重级:' + ','.join(cognition['severe_pii']) + ')') if cognition.get('severe_pii') else ''}")
    decision = VisualAnalysisDecision(
        id=new_decision_id(),
        scene=scene,
        type=dtype,
        priority=priority_of(conf, pii_hit),
        evidence={
            "image_sha256": perception.get("image_sha256", ""),
            "phash": perception.get("phash", ""),
            "ocr_ok": bool(perception.get("ocr_ok")),
            "ocr_text_excerpt": ocr_text[:400],
            "error_keywords": cognition.get("error_keywords", []),
            "pii_hits": cognition.get("pii_hits", []),
            "money": cognition.get("money", []),
            "order_ids": cognition.get("order_ids", []),
            "product_ids": cognition.get("product_ids", []),
            "merchant_found": cognition.get("merchant_found", False),
            "knowledge_hits": [
                {k: h[k] for k in ("entity", "score", "best_fix")}
                for h in cognition.get("knowledge_hits") or []
            ],
            "kb_ok": cognition.get("kb_ok", False),
        },
        action={
            "level": level,
            "summary": summary,
            "suggestions": _suggestions(cognition),
        },
        confidence=round(conf, 4),
        requires_human_review=conf < HUMAN_REVIEW_THRESHOLD,
        created_at=datetime.now().isoformat(timespec="seconds"),
    )
    decision.validate()
    return decision
