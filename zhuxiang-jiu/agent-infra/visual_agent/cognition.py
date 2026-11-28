"""认知推理层——OCR 文本 -> 工程语义 -> 知识库关联(本站独有优势)

核心思想(原方案 knowledge-linker): 视觉实体自动链接知识图谱三元组,
使截图分析携带历史因果上下文。本站 knowledge_query 已有 44+ 条事故
三元组, 直接复用, 不新建图谱。

PII 检测复用 backend/core/pii.py 的正则范式(模块保持独立不跨引 backend)。
"""
from __future__ import annotations

import re
from typing import Any

from knowledge_query import EvolutionKnowledgeBase

# ---------------- 视觉语义词典(P0: 规则版; P1 起接反馈闭环) ----------------

ERROR_PATTERNS: tuple[tuple[str, str], ...] = (
    ("nan_error", r"商品不存在|NaN"),
    ("stock_zero", r"仅剩\s*0|库存不足|售罄|缺货|无货"),
    ("undefined_error", r"undefined|is\s+not\s+defined|ReferenceError|totalQty"),
    ("type_error", r"TypeError|Cannot\s+read|null\s+pointer|空指针"),
    ("http_404", r"\b404\b|页面不存在|找不到页面"),
    ("http_5xx", r"\b50[023]\b|服务器错误|服务异常"),
    ("network_error", r"网络错误|网络异常|加载失败|超时|断网"),
    ("pay_fail", r"支付失败|付款失败|交易失败|扣款失败"),
    ("cache_stale", r"缓存|还是没解决|没有更新|旧版本"),
)

# OCR 文本 -> 规范实体ID(顺序即优先级, 全部命中均收集)
KEYWORD_ENTITY_MAP: tuple[tuple[str, str], ...] = (
    (r"商品不存在|NaN", "mock_product_notfound"),
    (r"仅剩\s*0|库存不足|售罄|缺货|无货", "zx45_missing_stock_key"),
    (r"库存|仅剩", "product_inventory"),
    (r"undefined|is\s+not\s+defined|ReferenceError|totalQty", "totalqty_undefined"),
    (r"缓存|还是没解决|没有更新", "immutable_cache"),
    (r"支付|结算|付款|下单", "checkout_flow"),
    (r"外链|图片加载失败|占位|裂图", "absolute_url_blocked"),
    (r"双端|海外|ECS|不一致", "single_side_fix_drift"),
)

# PII 模式(检测即脱敏入库, 明文永不落决策; 范式同 backend/core/pii.py)
# phone 带边界守卫: 防订单号 ZX1792408341209 内嵌数字段误判(真图实测教训)
PII_PATTERNS: tuple[tuple[str, str], ...] = (
    ("phone", r"(?<![0-9A-Za-z])1[3-9]\d{9}(?!\d)"),
    ("id_card", r"(?<![0-9A-Za-z])\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:[0-2]\d|3[01])\d{3}[\dXx](?![0-9])"),
    ("email", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+"),
    ("tracking_no", r"(?<![0-9A-Za-z])\b(?:SF|YT|JD|ZTO|STO|YD|773)\d{10,14}\b(?!\d)"),
)
_SEVERE_PII = ("id_card",)  # 触发 SECURITY_ALERT 的重级 PII

MONEY_RE = re.compile(r"[¥￥]\s*\d+(?:\.\d{1,2})?|\b\d+(?:\.\d{1,2})?\s*元\b")
ORDER_ID_RE = re.compile(r"\bZX\d{10,16}\b")
PRODUCT_ID_RE = re.compile(r"\bZX\d{2}-\d{4}L\d{2}\b")
MERCHANT_NAMES = ("泰安市元禾生物科技有限公司", "竹香", "竹奕", "4009025669")

_MAX_ENTITIES = 4          # 单图关联实体上限(防噪声)
_MAX_TRIPLES_PER_ENTITY = 3


def _mask(kind: str, value: str) -> str:
    """PII 出口脱敏(决策/日志中只存掩码)"""
    if kind == "phone":
        return value[:3] + "****" + value[7:]
    if kind == "id_card":
        return value[:4] + "**********" + value[-4:]
    if kind == "email":
        at = value.index("@")
        return value[0] + "***" + value[at:]
    return value[:3] + "****" + value[-3:]


class CognitionEngine:
    """文本 -> {错误信号, PII, 业务要素, 知识库关联}

    kb=None 时默认加载 evolution_log.json, 失败 fail-soft 为 None
    (回归教训: 核心默认路径必须零参数可用不崩溃)。
    """

    def __init__(self, kb: EvolutionKnowledgeBase | None = None):
        if kb is not None:
            self.kb = kb
            self.kb_ok = True
        else:
            try:
                self.kb = EvolutionKnowledgeBase.load()
                self.kb_ok = True
            except Exception:
                self.kb = None
                self.kb_ok = False

    def analyze(self, text: str) -> dict[str, Any]:
        text = (text or "").strip()
        flat = re.sub(r"\s+", " ", text)
        # WinRT OCR 中文常带字间空格("支 付 方 式"), CJK 模式需在去空格副本上匹配
        compact = re.sub(r"\s+", "", text)

        def _hit(pat: str):
            m = re.search(pat, flat, re.IGNORECASE)
            if m:
                return m
            return re.search(pat, compact, re.IGNORECASE)

        error_keywords = [
            {"name": name, "sample": m.group(0)}
            for name, pat in ERROR_PATTERNS
            if (m := _hit(pat))
        ]
        pii_hits, pii_types = [], set()
        for kind, pat in PII_PATTERNS:
            found = re.findall(pat, flat)
            if found:
                pii_types.add(kind)
                pii_hits.append({"type": kind, "count": len(found),
                                 "masked": _mask(kind, found[0])})

        entities: list[str] = []
        for pat, ent in KEYWORD_ENTITY_MAP:
            if _hit(pat) and ent not in entities:
                entities.append(ent)
        entities = entities[:_MAX_ENTITIES]

        knowledge_hits: list[dict[str, Any]] = []
        if self.kb is not None:
            for ent in entities:
                triples = self.kb.query(ent)[:_MAX_TRIPLES_PER_ENTITY]
                if not triples:
                    continue
                fix = next((t for t in triples if t.predicate == "fixApplied"), None)
                knowledge_hits.append({
                    "entity": ent,
                    "score": round(triples[0].score, 4),
                    "triples": [t.to_dict() for t in triples],
                    "best_fix": fix.object if fix else "",
                })

        return {
            "ocr_chars": len(flat),
            "error_keywords": error_keywords,
            "pii_hits": pii_hits,
            "severe_pii": sorted(pii_types & set(_SEVERE_PII)),
            "entities": entities,
            "knowledge_hits": knowledge_hits,
            "kb_ok": self.kb_ok,
            "money": MONEY_RE.findall(flat),
            "order_ids": ORDER_ID_RE.findall(flat),
            "product_ids": PRODUCT_ID_RE.findall(flat),
            "merchant_found": any(n in flat or n in compact for n in MERCHANT_NAMES),
        }
