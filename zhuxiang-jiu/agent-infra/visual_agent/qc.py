"""质检引擎(P0)——DefectStandard YAML 驱动的确定性规则(无模型, 零误判风险)

对照原方案 DefectClassifier/MetrologyCapture 的本站重设计:
    - 标准即数据: qc_standards/*.yaml, 改标准不改代码(GitOps)
    - 五规则: 尺寸/清晰度(纯 PIL Laplacian)/黄金样本指纹/文字可读/无 PII
    - 红线: 只输出"符合/不符合上架标准 + REVIEW 项", 无自动拒收权,
      上架决策人工终审; REJECT/REVIEW 一律 requires_human_review=True
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

from visual_agent import fingerprint as fingerprint_mod
from visual_agent import perception as perception_mod
from visual_agent.cognition import PII_PATTERNS, _mask
from visual_agent.contracts import VisualAnalysisDecision, new_decision_id

try:  # 与 constraint_assembler 同款 fail-soft 引入
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

_HERE = os.path.dirname(os.path.abspath(__file__))
STANDARDS_DIR = os.path.join(_HERE, "qc_standards")

# 处置建议(标准项 id -> 人读 SOP; 新增标准项建议同步)
_REMEDY = {
    "img_min_size": "重导出原图(>=400x400), 不得放大小图充数",
    "img_sharpness": "重拍/重导出(对焦+固定光源); 阈值经基线校准, REVIEW 人工判",
    "img_golden_match": "疑似错图/占位图: 核对商品与图对应关系, 对照指纹库确认",
    "img_label_readable": "主图文字不可读: 检查压缩参数/分辨率, 必要时重出图",
    "img_no_pii": "图内含 PII: 走 security 脱敏副本流程后重出图",
}


def load_standard(name: str = "product-image-v1") -> dict[str, Any]:
    path = name if (name.endswith((".yaml", ".yml"))
                    and os.path.isfile(name)) else \
        os.path.join(STANDARDS_DIR, f"{name}.yaml")
    if yaml is None:
        raise RuntimeError("需要 PyYAML: python -m pip install pyyaml")
    with open(path, encoding="utf-8") as fp:
        std = yaml.safe_load(fp) or {}
    if not std.get("items"):
        raise ValueError(f"标准文件缺 items: {path}")
    return std


# ---------------- 规则实现(每个返回 (result, detail)) ----------------

def _rule_min_size(image: str, rule: dict) -> tuple[str, str]:
    if perception_mod.Image is None:
        return "REVIEW", "PIL 不可用"
    with perception_mod.Image.open(image) as im:
        w, h = im.size
    ok = w >= rule.get("min_width", 0) and h >= rule.get("min_height", 0)
    return ("PASS" if ok else "REJECT"), f"{w}x{h}"


def sharpness_variance(image: str, size: int = 256) -> float | None:
    """Laplacian 方差(纯 PIL+Python, 无 numpy 依赖)

    统一到 size×size 灰度再算 4 邻域拉普拉斯方差, 跨分辨率可比。
    """
    if perception_mod.Image is None:
        return None
    try:
        with perception_mod.Image.open(image) as im:
            g = im.convert("L").resize((size, size))
            px = list(g.getdata())
    except Exception:
        return None
    lap = []
    for y in range(1, size - 1):
        base = y * size
        row = px[base:base + size]
        up = px[base - size:base - size + size]
        dn = px[base + size:base + size + size]
        lap.extend(4 * row[x] - up[x] - dn[x] - row[x - 1] - row[x + 1]
                   for x in range(1, size - 1))
    n = len(lap)
    if not n:
        return None
    mean = sum(lap) / n
    return sum((v - mean) ** 2 for v in lap) / n


def _rule_sharpness(image: str, rule: dict) -> tuple[str, str]:
    var = sharpness_variance(image)
    if var is None:
        return "REVIEW", "清晰度不可测(坏图/PIL 缺失)"
    ok = var >= rule.get("min_variance", 0)
    return ("PASS" if ok else "REVIEW"), f"laplacian_var={var:.0f}"


def _rule_golden_match(image: str, rule: dict) -> tuple[str, str]:
    db = fingerprint_mod.load_db()
    if db is None:
        return "REVIEW", "黄金样本库缺失(先 build-db)"
    hits = fingerprint_mod.search(db, image, top_k=1)
    if hits and hits[0].get("exact"):
        return "PASS", f"sha256 精确命中 {hits[0]['file']}"
    if hits and hits[0]["matched"]:
        if hits[0].get("ambiguous") and rule.get("allow_twin_group", True):
            return "PASS", (f"命中孪生组 {hits[0]['file']} + "
                            f"{len(hits[0]['twins'])} 张(组内全等)")
        return "PASS", f"结构命中 {hits[0]['file']}(汉明 {hits[0]['distance']})"
    if rule.get("reject_unmatched", True):
        near = hits[0]["distance"] if hits else "N/A"
        return "REJECT", f"未命中黄金样本(最近汉明 {near})"
    return "REVIEW", "未命中黄金样本"


def _rule_label_readable(image: str, rule: dict) -> tuple[str, str]:
    words = perception_mod.ocr_words(image)
    if not words:
        return "REVIEW", "OCR 无输出(文字层不可判)"
    texts = [w.get("text", "") for w in words]
    compact = re.sub(r"\s+", "", "".join(texts))
    kw = [k for k in rule.get("any_keyword", []) if k in compact]
    if len(texts) >= rule.get("min_words", 2) and kw:
        return "PASS", f"{len(texts)} 词, 关键词 {','.join(kw[:3])}"
    return "REVIEW", f"{len(texts)} 词, 关键词未命中({compact[:30]})"


def _rule_no_pii(image: str, rule: dict) -> tuple[str, str]:
    if rule.get("pii_allowed", False):
        return "PASS", "标准允许 PII"
    words = perception_mod.ocr_words(image)
    joined = re.sub(r"\s+", " ", " ".join(w.get("text", "") for w in words))
    hits = [(k, m.group(0)) for k, p in PII_PATTERNS
            if (m := re.search(p, joined))]
    if not hits:
        return "PASS", "无 PII"
    detail = ", ".join(f"{k}:{_mask(k, v)}" for k, v in hits)
    return "REJECT", f"检出 PII({detail})"


_RULES = {
    "img_min_size": _rule_min_size,
    "img_sharpness": _rule_sharpness,
    "img_golden_match": _rule_golden_match,
    "img_label_readable": _rule_label_readable,
    "img_no_pii": _rule_no_pii,
}


# ---------------- 主入口 ----------------

def run_qc(image: str, standard: str = "product-image-v1",
           ) -> VisualAnalysisDecision:
    """单图质检 -> QualityDecision(契约化; 决策只建议, 上架人工终审)"""
    if not os.path.isfile(image):
        raise FileNotFoundError(image)
    std = load_standard(standard)
    perc = perception_mod.perceive(image, run_ocr=False)

    items: list[dict[str, Any]] = []
    counts = {"PASS": 0, "REVIEW": 0, "REJECT": 0}
    for it in std["items"]:
        iid = it.get("id", "")
        fn = _RULES.get(iid)
        if fn is None:
            result, detail = "REVIEW", "未知标准项(标准驱动防呆)"
        else:
            result, detail = fn(image, it.get("rule") or {})
        counts[result] += 1
        items.append({"id": iid, "severity": it.get("severity", "review"),
                      "result": result, "detail": detail})

    overall = ("REJECT" if counts["REJECT"] else
               "REVIEW" if counts["REVIEW"] else "PASS")
    priority = {"REJECT": "P0", "REVIEW": "P1", "PASS": "P2"}[overall]
    conf = 0.95 if overall == "PASS" else 0.90
    summary = (f"[qc/QC_REVIEW] {std.get('standard')}: "
               f"PASS {counts['PASS']} / REVIEW {counts['REVIEW']} "
               f"/ REJECT {counts['REJECT']} -> {overall}")
    suggestions = ([f"符合上架标准({std.get('standard')}), 人工终审确认后上架"]
                   if overall == "PASS" else
                   [f"{it['id']}: {it['result']} {it['detail']} -> "
                    f"{_REMEDY.get(it['id'], '人工复核')}"
                    for it in items if it["result"] != "PASS"])
    decision = VisualAnalysisDecision(
        id=new_decision_id(),
        scene="qc",
        type="QC_REVIEW",
        priority=priority,
        evidence={
            "image_sha256": perc.get("image_sha256", ""),
            "phash": perc.get("phash", ""),
            "standard": std.get("standard"),
            "standard_version": std.get("version"),
            "reference_standard": std.get("referenceStandard", ""),
            "overall": overall,
            "counts": counts,
            "items": items,
        },
        action={
            "level": "SUGGEST" if overall == "PASS" else "HUMAN_REVIEW_ONLY",
            "summary": summary,
            "suggestions": suggestions,
        },
        confidence=conf,
        requires_human_review=overall != "PASS",
        created_at=datetime.now().isoformat(timespec="seconds"),
    )
    decision.validate()
    return decision
