"""分析管线编排: 感知 -> 认知 -> 决策(同步, 可测; P0 不引异步队列)"""
from __future__ import annotations

from typing import Any

from knowledge_query import EvolutionKnowledgeBase
from visual_agent import perception as perception_mod
from visual_agent.cognition import CognitionEngine
from visual_agent.contracts import VALID_SCENES, VisualAnalysisDecision
from visual_agent.decision import build_decision


def analyze(image_path: str, scene: str = "web-dev",
            kb: EvolutionKnowledgeBase | None = None,
            ocr_script: str | None = None,
            run_ocr: bool = True) -> VisualAnalysisDecision:
    """单图 -> 契约化决策(kb=None 默认加载知识库, 失败 fail-soft)"""
    if scene not in VALID_SCENES:
        raise ValueError(f"scene 非法: {scene!r} (枚举 {VALID_SCENES})")
    perc: dict[str, Any] = perception_mod.perceive(
        image_path, ocr_script=ocr_script, run_ocr=run_ocr)
    engine = CognitionEngine(kb)  # kb=None -> 零参数默认路径(回归红线)
    cog = engine.analyze(perc.get("ocr_text") or "")
    return build_decision(scene, perc, cog)
