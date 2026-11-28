"""进化知识库查询引擎(三元组时序折叠 + 置信度时间衰减)

设计(源自 Agent 基建方案文档第二命题, 移植为项目主体 Python 实现):
    - 实体归一化: 别名表(entity_aliases)统一为规范实体ID
    - 时序折叠: 同一实体同一 predicate 仅保留最新一条(可选展开历史)
    - 置信度衰减: score = confidence * exp(-age_days / 90)
    - 查询入口: query_knowledge(entity=...) -> 按衰减分排序的事实列表

兼容契约:
    - 数据文件 evolution_log.json 与本模块同目录, 缺省自动加载
    - 纯标准库实现(无第三方依赖), 可被 backend/ 任意模块 import
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

# [进化 2026-10-19] 知识图谱三元组契约与方案文档对齐:
# predicate 枚举固定, 新增需同步文档
VALID_PREDICATES = frozenset({
    "hasDefect", "rootCause", "fixApplied", "resolvedBy",
    "deprecatedIn", "replacedBy", "introducedRule",
})

_HALF_DAY_MS = 0  # 预留


def _parse_ts(ts: str) -> datetime:
    """ISO8601 -> aware datetime(含 +08:00 偏移)"""
    return datetime.fromisoformat(ts)


@dataclass
class Triple:
    subject: str
    predicate: str
    object: str
    confidence: float
    timestamp: datetime
    source_ref: str = ""
    tags: tuple[str, ...] = ()

    @property
    def age_days(self) -> float:
        """距今天数(以真实当前时刻计)"""
        now = datetime.now(timezone.utc)
        return max(0.0, (now - self.timestamp).total_seconds() / 86400)

    @property
    def score(self) -> float:
        """置信度 × 时间衰减因子(90 天衰减基准, 半衰期约 62 天)"""
        return self.confidence * math.exp(-self.age_days / 90.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject, "predicate": self.predicate,
            "object": self.object, "confidence": self.confidence,
            "timestamp": self.timestamp.isoformat(),
            "sourceRef": self.source_ref, "tags": list(self.tags),
            "score": round(self.score, 4),
        }


class EvolutionKnowledgeBase:
    """进化知识库: 加载三元组 + 别名归一化 + 时序折叠查询"""

    def __init__(self, triples: Iterable[Triple],
                 aliases: dict[str, str] | None = None):
        self._triples = list(triples)
        self._aliases = {k.lower(): v for k, v in (aliases or {}).items()}

    # ---------- 加载 ----------
    @classmethod
    def load(cls, path: str | None = None) -> "EvolutionKnowledgeBase":
        path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "evolution_log.json")
        with open(path, encoding="utf-8") as fp:
            raw = json.load(fp)
        triples = [
            Triple(
                subject=t["subject"], predicate=t["predicate"], object=t["object"],
                confidence=float(t.get("confidence", 1.0)),
                timestamp=_parse_ts(t["timestamp"]),
                source_ref=t.get("sourceRef", ""),
                tags=tuple(t.get("tags", [])),
            )
            for t in raw.get("triples", [])
        ]
        return cls(triples, raw.get("entity_aliases"))

    # ---------- 归一化 ----------
    def normalize(self, name: str) -> str:
        """别名 -> 规范实体ID(小写匹配, 未命中返回原样小写)"""
        return self._aliases.get(name.strip().lower(), name.strip().lower())

    # ---------- 查询 ----------
    def query(self, entity: str, *, include_history: bool = False,
              max_age_days: int = 180, min_score: float = 0.0,
              predicate: str | None = None) -> list[Triple]:
        """按实体检索关联三元组

        - 时序折叠: 默认仅保留每 predicate 最新一条(因果链阅读视图)
        - include_history: 展开全部历史状态(审计视图)
        - max_age_days: 超龄过滤(180 天默认, 与归档策略一致)
        - min_score: 衰减分下限, 低权重知识仅在显式追问时召回
        """
        ent = self.normalize(entity)
        hits = [
            t for t in self._triples
            if (t.subject == ent or t.object == ent)
            and (predicate is None or t.predicate == predicate)
            and t.age_days <= max_age_days
            and t.score >= min_score
        ]
        if not include_history:
            latest: dict[str, Triple] = {}
            for t in sorted(hits, key=lambda x: x.timestamp, reverse=True):
                latest.setdefault(t.predicate, t)
            hits = list(latest.values())
        return sorted(hits, key=lambda t: t.score, reverse=True)

    def why(self, entity: str) -> list[dict[str, Any]]:
        """因果链推理: 缺陷 -> 根因/修复 的可读链(方案文档核心卖点)"""
        out = []
        for defect in self.query(entity, predicate="hasDefect"):
            chain = {"defect": defect.to_dict(), "root_causes": [],
                     "fixes": [], "rules": []}
            for rc in self.query(defect.object, predicate="rootCause"):
                chain["root_causes"].append(rc.to_dict())
            for fx in self.query(defect.object, predicate="fixApplied"):
                chain["fixes"].append(fx.to_dict())
            for rule in self.query(defect.object, predicate="introducedRule"):
                chain["rules"].append(rule.to_dict())
            out.append(chain)
        return out

    def stats(self) -> dict[str, Any]:
        preds: dict[str, int] = {}
        for t in self._triples:
            preds[t.predicate] = preds.get(t.predicate, 0) + 1
        return {"triples": len(self._triples), "predicates": preds,
                "aliases": len(self._aliases)}
