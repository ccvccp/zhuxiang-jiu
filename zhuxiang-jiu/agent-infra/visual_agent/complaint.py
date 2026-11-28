"""客诉外观鉴定辅助(质检 P1)——词典主判 + 区域建议辅助 + 工单模板 + 反馈闭环

红线(继承质检 P0 + 原方案"AI 是助手不是裁判"):
    - 图像侧只输出"建议关注区域"粗框, 绝不输出定性结论(破损/漏);
    - 定性永远是人工: confirm() 把结论回写审计, 成立的进知识库候选;
    - 含 PII 的客诉照片必须先出脱敏副本才能入工单。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any

from visual_agent import perception as perception_mod
from visual_agent import qc as qc_mod
from visual_agent import security as security_mod
from visual_agent.contracts import VisualAnalysisDecision, new_decision_id

STANDARD = "complaint-appearance-v1"

# 缺陷词 -> 工单类目映射(工单要素模板用)
_CATEGORY = {
    "破损": "包装破损", "破了": "包装破损", "碎": "包装破损", "裂": "瓶身裂纹",
    "漏液": "漏液", "漏了": "漏液", "渗漏": "漏液", "洒": "漏液",
    "歪": "标签歪斜", "斜": "标签歪斜",
    "霉": "酒体异常", "异物": "酒体异常", "沉淀": "酒体异常", "变质": "酒体异常",
}
# 类目 -> 建议处置(建议, 非定性)
_DISPOSAL = {
    "包装破损": "建议补发/换货(核实物流责任)",
    "瓶身裂纹": "建议换货+追查运输环节",
    "漏液": "建议退款/补发(留证照片归档)",
    "标签歪斜": "品控反馈供应商(不影响饮用一般不赔付)",
    "酒体异常": "高风险类: 跳过 AI 直转人工核实(食品安全)",
}


def defect_keywords(words: list[dict],
                    defect_words: list[str]) -> list[dict]:
    """词级 OCR -> 缺陷词命中(带框; 相邻词拼接兜底)

    WinRT 中文常切成单字词("破/损"), 多字缺陷词必须靠相邻词窗口拼接
    命中(与 security 拼接同思路), 框取拼接词联合区域。
    """
    out = []
    last_covered = -1
    for i, wd in enumerate(words):
        if i <= last_covered:
            continue
        txt = (wd.get("text") or "").strip()
        compact = re.sub(r"\s+", "", txt)
        hit = next((dw for dw in defect_words
                    if dw in txt or dw in compact), None)
        span = [wd]
        if hit is None and txt:
            for size in range(2, 7):  # 拼接窗口 2..6 词
                if i + size > len(words):
                    break
                joined = "".join(
                    re.sub(r"\s+", "", w.get("text") or "")
                    for w in words[i:i + size])
                hit = next((dw for dw in defect_words if dw in joined), None)
                if hit:
                    span = words[i:i + size]
                    break
        if hit is None:
            continue
        xs = [w["x"] for w in span]
        ys = [w["y"] for w in span]
        x2 = [w["x"] + w["w"] for w in span]
        y2 = [w["y"] + w["h"] for w in span]
        out.append({"word": hit, "category": _CATEGORY.get(hit, "其他"),
                    "box": [round(min(xs), 1), round(min(ys), 1),
                            round(max(x2) - min(xs), 1),
                            round(max(y2) - min(ys), 1)]})
        last_covered = i + len(span) - 1
    return out


def region_proposal(image: str, rule: dict | None = None) -> list[dict]:
    """块统计异常 -> 建议关注粗框(不定性, 供人工看图)

    网格分块, 块均值偏离全图 > sigma*std 或块方差 > 中位方差*ratio
    判异常块, 4 邻接聚类成区域, 按块数取前 max_regions。
    """
    if perception_mod.Image is None:
        return []
    r = {"grid": 8, "brightness_sigma": 2.5, "variance_ratio": 3.0,
         "min_blocks": 2, "max_regions": 3, "brightness_floor": 25,
         "severe_delta": 100}
    r.update(rule or {})
    grid = int(r["grid"])
    try:
        with perception_mod.Image.open(image) as im:
            w0, h0 = im.size
            g = im.convert("L").resize((256, 256))
            px = list(g.getdata())
    except Exception:
        return []
    bw = 256 // grid
    blocks: list[tuple[int, int, float, float]] = []  # (gx, gy, mean, var)
    for gy in range(grid):
        for gx in range(grid):
            vals = [px[y * 256 + x]
                    for y in range(gy * bw, (gy + 1) * bw)
                    for x in range(gx * bw, (gx + 1) * bw)]
            m = sum(vals) / len(vals)
            v = sum((p - m) ** 2 for p in vals) / len(vals)
            blocks.append((gx, gy, m, v))
    # 稳健统计(教训: 普通均值/σ 会被暗斑自身抬高阈值反而漏检)
    means = sorted(b[2] for b in blocks)
    med = means[len(means) // 2]
    mad = sorted(abs(m - med) for m in means)
    mad_med = mad[len(mad) // 2]
    robust_sigma = mad_med * 1.4826
    thresh = max(float(r["brightness_floor"]),
                 float(r["brightness_sigma"]) * robust_sigma)
    vs = sorted(b[3] for b in blocks)
    med_v = vs[len(vs) // 2] or 1.0
    bad = {(b[0], b[1]) for b in blocks
           if abs(b[2] - med) > thresh
           or b[3] > med_v * r["variance_ratio"]}
    # 分层: 存在严重异常块(暗斑/破损级)时只用严重层,
    # 防文字块(轻度压暗)与暗斑连片导致区域框覆盖半图(真图实测教训)
    severe = {(b[0], b[1]) for b in blocks
              if abs(b[2] - med) > float(r["severe_delta"])}
    if severe:
        bad = severe
    # 4 邻接聚类
    seen: set = set()
    clusters: list[list[tuple[int, int]]] = []
    for cell in bad:
        if cell in seen:
            continue
        stack, comp = [cell], []
        seen.add(cell)
        while stack:
            cx, cy = stack.pop()
            comp.append((cx, cy))
            for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1),
                           (cx, cy - 1)):
                if (nx, ny) in bad and (nx, ny) not in seen:
                    seen.add((nx, ny))
                    stack.append((nx, ny))
        clusters.append(comp)
    clusters = [c for c in clusters if len(c) >= r["min_blocks"]]
    clusters.sort(key=len, reverse=True)
    out = []
    for comp in clusters[: int(r["max_regions"])]:
        xs = [c[0] for c in comp]
        ys = [c[1] for c in comp]
        x1, y1 = min(xs) * bw * w0 / 256, min(ys) * bw * h0 / 256
        x2 = (max(xs) + 1) * bw * w0 / 256
        y2 = (max(ys) + 1) * bw * h0 / 256
        out.append({"box": [round(x1, 1), round(y1, 1),
                            round(x2 - x1, 1), round(y2 - y1, 1)],
                    "blocks": len(comp)})
    return out


# ---------------- 标注凭证图(P1 增强: 原方案"AR 标注"确定性版) ----------------

_FONT_CANDIDATES = (r"C:\Windows\Fonts\msyh.ttc",
                    r"C:\Windows\Fonts\simhei.ttf",
                    r"C:\Windows\Fonts\simsun.ttc")


def _load_font(size: int):
    for p in _FONT_CANDIDATES:
        try:
            from PIL import ImageFont
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return None  # fail-soft: 无字体则只画框不写字


def annotate(decision: VisualAnalysisDecision, image_path: str,
             out_path: str | None = None) -> dict[str, Any]:
    """生成标注凭证图: 缺陷词框(红)+建议关注区域(橙)+页脚可追溯

    红线: 标注措辞只允许"疑似(词典命中)/建议关注", 绝不定性
    (原方案例句"此处密封环断裂"即定性, 本站降格为疑似措辞);
    底图优先用脱敏副本(工单对外附件不得含明文 PII)。
    """
    if perception_mod.Image is None:
        return {"evidence_path": "", "reason": "pil_unavailable",
                "labels": []}
    base = decision.action.get("sanitized_path") or ""
    if not (base and os.path.isfile(base)):
        base = image_path
    try:
        with perception_mod.Image.open(base) as im:
            im = im.convert("RGB")
    except Exception:
        return {"evidence_path": "", "reason": "base_open_fail", "labels": []}
    from PIL import ImageDraw
    draw = ImageDraw.Draw(im)
    size = max(14, im.height // 30)
    font = _load_font(size)
    labels: list[str] = []

    def _box(bx, color, text):
        x, y, w, h = bx
        x2, y2 = min(im.width - 1, x + w), min(im.height - 1, y + h)
        if x2 <= x or y2 <= y:   # 框在底图外(如底图换为更小副本)则跳过
            return
        draw.rectangle([x, y, x2, y2], outline=color, width=max(2, size // 8))
        ty = y - size - 4 if y - size - 4 >= 0 else y2 + 4
        tx = min(max(2, x), max(2, im.width - size * (len(text) + 2)))
        if font:
            draw.text((tx, ty), text, fill=color, font=font)
        labels.append(text)

    ev = decision.evidence
    for d in ev.get("defects", []):
        _box(d["box"], (220, 30, 30), f"疑似{d['category']}(词典命中)")
    for r in ev.get("regions", []):
        _box(r["box"], (235, 140, 20), "建议关注区域(待人工定性)")
    # 页脚可追溯条(无框可标时也生成: 凭证图必须可追溯)
    foot = (f"AI辅助标注 决策:{decision.id} "
            f"{decision.created_at} 措辞为疑似, 定性以人工为准")
    if font:
        bar_h = size + 10
        draw.rectangle([0, im.height - bar_h, im.width, im.height],
                       fill=(250, 250, 250))
        draw.text((6, im.height - bar_h + 4), foot[:60], fill=(60, 60, 60),
                  font=font)
    dst = out_path or os.path.splitext(os.path.abspath(image_path))[0] \
        + "_evidence.png"
    im.save(dst)
    return {"evidence_path": dst, "base": base, "labels": labels}


def run_complaint(image: str, ocr_script: str | None = None,
                  make_evidence: bool = True
                  ) -> VisualAnalysisDecision:
    """客诉照片 -> 鉴定辅助决策(词典主判 + 区域建议 + 工单草稿 + PII 防护)"""
    if not os.path.isfile(image):
        raise FileNotFoundError(image)
    std = qc_mod.load_standard(STANDARD)
    rule_kw = next(i["rule"] for i in std["items"]
                   if i["id"] == "complaint_keywords")
    rule_rp = next(i["rule"] for i in std["items"]
                   if i["id"] == "region_proposal")

    perc = perception_mod.perceive(image, run_ocr=False)
    words = perception_mod.ocr_words(image, ocr_script)
    flat = re.sub(r"\s+", " ", " ".join(w.get("text", "") for w in words))
    compact = re.sub(r"\s+", "", flat)

    defects = defect_keywords(words, rule_kw.get("defect_words", []))
    infos = [w for w in rule_kw.get("info_words", [])
             if w in flat or w in compact]
    regions = region_proposal(image, rule_rp)
    pii_res = security_mod.words_to_pii_regions(words)
    sanitized = ""
    if pii_res:  # 红线: 含 PII 立即出脱敏副本(工单对外附件必须用副本)
        s = security_mod.sanitize_image(image, ocr_script=ocr_script)
        sanitized = s.get("sanitized_path", "") if s.get("sanitized") else ""

    cats = sorted({d["category"] for d in defects})
    counts = {"PASS": 0, "REVIEW": 0, "REJECT": 0}
    counts["REVIEW"] = 1 if (defects or regions) else 0
    counts["REJECT"] = 1 if pii_res and not sanitized else 0
    overall = ("REJECT" if counts["REJECT"]
               else "REVIEW" if counts["REVIEW"] else "PASS")
    ticket = {
        "现象": "、".join(cats) if cats else "未命中缺陷词典(看图人工判)",
        "命中词": [d["word"] for d in defects],
        "信息词": infos,
        "建议关注区域": [r["box"] for r in regions],
        "建议处置": "；".join(_DISPOSAL[c] for c in cats if c in _DISPOSAL)
        or "人工看图定性",
        "图片SHA256": perc.get("image_sha256", ""),
        "对外附件": sanitized or ("需先脱敏" if pii_res else "原图可用"),
    }
    priority = "P0" if any(c == "酒体异常" for c in cats) else \
        {"REJECT": "P0", "REVIEW": "P1", "PASS": "P2"}[overall]
    sugs = []
    if cats:
        sugs.append(f"命中缺陷词典 {ticket['命中词']}(人工定性确认后成立)")
    if regions:
        sugs.append(f"建议关注区域 {len(regions)} 处(块统计异常, 仅辅助定位)")
    if pii_res:
        sugs.append(f"检出 PII {len(pii_res)} 处, 对外工单必须用脱敏副本"
                    + (f": {sanitized}" if sanitized else " (脱敏失败, 重试)"))
    if any(c == "酒体异常" for c in cats):
        sugs.append("高风险类(疑似酒体异常): 跳过 AI 直转人工(食品安全红线)")
    if not sugs:
        sugs.append("无词典命中且无异常区域: 人工看图复核后关单")
    sugs.append("人工定性后执行: qc-confirm <决策ID> --verdict 成立/不成立"
                " --note 原因(回写审计+知识库候选)")
    decision = VisualAnalysisDecision(
        id=new_decision_id(),
        scene="qc",
        type="QC_REVIEW",
        priority=priority,
        evidence={
            "image_sha256": perc.get("image_sha256", ""),
            "phash": perc.get("phash", ""),
            "standard": STANDARD,
            "standard_version": std.get("version"),
            "reference_standard": std.get("referenceStandard", ""),
            "overall": overall,
            "counts": counts,
            "defects": defects,
            "info_words": infos,
            "regions": regions,
            "pii_hits": [{"type": p["type"], "masked": p["masked"]}
                         for p in pii_res],
            "ocr_chars": len(flat),
        },
        action={
            "level": "HUMAN_REVIEW_ONLY",  # 客诉定性永远人工
            "summary": f"[qc/QC_REVIEW] {STANDARD}: 缺陷词 {len(defects)}, "
                       f"关注区域 {len(regions)}, PII {len(pii_res)} -> {overall}",
            "suggestions": sugs[:8],
            "ticket_fields": ticket,
        },
        confidence=0.9 if (defects or regions) else 0.6,
        requires_human_review=True,  # 红线: 客诉永远人工复核
        created_at=datetime.now().isoformat(timespec="seconds"),
    )
    decision.validate()
    if make_evidence:
        res = annotate(decision, image)
        decision.action["ticket_fields"]["标注凭证图"] = \
            res.get("evidence_path") or res.get("reason", "")
        decision.evidence["evidence_labels"] = res.get("labels", [])
        decision.validate()
    return decision


# ---------------- 反馈闭环(人工确认 -> 审计回写 + 知识库候选) ----------------

def confirm(decision_id: str, verdict: str, note: str = "",
            audit_dir: str | None = None) -> dict[str, Any]:
    """人工定性回写: 审计 JSON 追加 human_confirm; 成立 -> kb_candidate=True

    知识库登记仍走 triple_extractor 人工确认流程, 本函数只标记候选。
    """
    from visual_agent import audit as audit_mod
    d = os.path.abspath(audit_dir or audit_mod.DEFAULT_DIR)
    path = os.path.join(d, f"{decision_id}.json")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"审计记录不存在: {path}")
    with open(path, encoding="utf-8") as fp:
        raw = json.load(fp)
    if verdict not in ("成立", "不成立"):
        raise ValueError("verdict 必须为 成立/不成立")
    raw["human_confirm"] = {
        "verdict": verdict, "note": note,
        "confirmed_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds"),
    }
    if verdict == "成立":
        raw["kb_candidate"] = True
        raw["kb_hint"] = ("视觉缺陷已人工确认, 建议按 extract_cli 登记三元组"
                          "(subject=客诉缺陷类型, predicate=hasDefect)")
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(raw, fp, ensure_ascii=False, indent=2)
    return raw
