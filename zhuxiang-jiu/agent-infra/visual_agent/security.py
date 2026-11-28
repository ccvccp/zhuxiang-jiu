"""安全模块——PII 区域定位 + 马赛克脱敏副本(P1)

流程(原方案 client-sanitizer 的本站确定性版):
    词级 OCR(坐标) -> PII 正则命中词 -> 原图对应区域 PIL 马赛克 -> *_sanitized.png
红线: 决策/日志只存掩码文本与区域坐标; 原图不修改, 脱敏副本另存。
"""
from __future__ import annotations

import os
import re
from typing import Any

from visual_agent import perception as perception_mod
from visual_agent.cognition import PII_PATTERNS, _mask

try:  # PIL 必需(马赛克), 缺失时 fail-soft 返回状态不崩溃
    from PIL import Image  # type: ignore
except ImportError:  # pragma: no cover
    Image = None

_PAD = 3            # 区域外扩像素(防边缘漏字)
_MOSAIC_DIV = 10    # 马赛克粒度(缩小 10 倍再放大)
# Pillow>=9.1 用 Image.Resampling.NEAREST, 旧版用 Image.NEAREST
_NEAREST = getattr(getattr(Image, "Resampling", Image), "NEAREST", 0) if Image else 0


def _test(kind_pattern: str, value: str) -> str | None:
    kind, pat = kind_pattern
    m = re.search(pat, value)
    return kind if m else None


def words_to_pii_regions(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """词级 OCR 结果 -> PII 命中区域(单词命中 + 相邻词拼接命中)

    拼接窗口覆盖 OCR 把一个号码切成多词的情形("138" "12345678")。
    """
    regions: list[dict[str, Any]] = []
    taken: list[tuple[float, float, float, float]] = []

    def _covered(x, y, w, h) -> bool:
        return any(not (x + w < bx or bx + bw < x or y + h < by or by + bh < y)
                   for bx, by, bw, bh in taken)

    for i, wd in enumerate(words):
        if _covered(wd["x"], wd["y"], wd["w"], wd["h"]):
            continue
        txt = (wd.get("text") or "").strip()
        if not txt:
            continue
        hit = next((k for k, p in PII_PATTERNS if re.search(p, txt)), None)
        span_words = [wd]
        if hit is None and (any(c.isdigit() for c in txt) or "@" in txt):
            # 相邻词拼接(2~4 词): 号码常被空格切断
            # 仅当首词含数字/@才尝试, 防"联系电话"+"138..."把标签词卷进区域
            for size in (2, 3, 4):
                if i + size > len(words):
                    break
                joined = "".join((w.get("text") or "") for w in words[i:i + size])
                hit = next((k for k, p in PII_PATTERNS if re.search(p, joined)), None)
                if hit:
                    span_words = words[i:i + size]
                    break
        if hit is None:
            continue
        xs = [w["x"] for w in span_words]
        ys = [w["y"] for w in span_words]
        x2 = [w["x"] + w["w"] for w in span_words]
        y2 = [w["y"] + w["h"] for w in span_words]
        box = (min(xs), min(ys), max(x2) - min(xs), max(y2) - min(ys))
        taken.append(box)
        plain = "".join((w.get("text") or "") for w in span_words)
        regions.append({"type": hit, "masked": _mask(hit, plain),
                        "box": [round(v, 1) for v in box]})
    return regions


def _mosaic(im, box: tuple[float, float, float, float]):
    x, y, w, h = (max(0, int(box[0] - _PAD)), max(0, int(box[1] - _PAD)),
                  int(box[2] + 2 * _PAD), int(box[3] + 2 * _PAD))
    x2, y2 = min(im.width, x + w), min(im.height, y + h)
    if x2 <= x or y2 <= y:
        return
    crop = im.crop((x, y, x2, y2))
    small = crop.resize((max(1, crop.width // _MOSAIC_DIV),
                         max(1, crop.height // _MOSAIC_DIV)), _NEAREST)
    im.paste(small.resize((x2 - x, y2 - y), _NEAREST), (x, y))


def sanitize_image(image_path: str, out_path: str | None = None,
                   ocr_script: str | None = None) -> dict[str, Any]:
    """生成脱敏副本(fail-soft): 无 PII / OCR 失败 / PIL 缺失均不写文件"""
    src = os.path.abspath(image_path)
    out: dict[str, Any] = {"sanitized": False, "regions": [], "reason": ""}
    if not os.path.isfile(src):
        out["reason"] = "file_not_found"
        return out
    if Image is None:
        out["reason"] = "pil_unavailable"
        return out
    words = perception_mod.ocr_words(src, ocr_script)
    if not words:
        out["reason"] = "ocr_empty"
        return out
    regions = words_to_pii_regions(words)
    out["regions"] = regions
    if not regions:
        out["reason"] = "no_pii"
        return out
    dst = out_path or os.path.splitext(src)[0] + "_sanitized.png"
    with Image.open(src) as im:
        im = im.convert("RGB")
        for r in regions:
            _mosaic(im, tuple(r["box"]))
        im.save(dst)
    out.update({
        "sanitized": True,
        "sanitized_path": dst,
        "original_sha256": perception_mod.sha256_file(src),
        "sanitized_sha256": perception_mod.sha256_file(dst),
        "word_count": len(words),
    })
    return out
