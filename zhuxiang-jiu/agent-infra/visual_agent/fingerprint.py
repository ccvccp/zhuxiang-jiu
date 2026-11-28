"""以图搜酒——dHash 指纹库(P2)

设计(对照原方案"以图搜酒/真伪鉴别"的本站轻量版):
    - 指纹库: 商品图 sha256 + dHash 双指纹, JSON 落盘可审计
    - 搜索: 查询图 dHash 与库内逐一汉明距离, 距离<=阈值判匹配
    - 家族: 文件名前缀(zx42-classic-front.jpg -> ZX42)即商品族
商品仅 13 款/18 图, 暴力比对 <1ms, 无需向量库(原方案重设计决策)。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from visual_agent import perception as perception_mod

DB_VERSION = 1
_HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(_HERE, "product_fingerprints.json")
_REPO = os.path.dirname(os.path.dirname(_HERE))  # zhuxiang-jiu/
DEFAULT_LIBRARY = os.path.join(_REPO, "images", "products")

MAX_DISTANCE = 12  # 64bit dHash 匹配阈值(经验: 同图重编码<=8, 异图>20)


def family_of(filename: str) -> str:
    """zx42-classic-front.jpg -> ZX42(族前缀, 截到首个 '-' 前)"""
    stem = os.path.splitext(os.path.basename(filename))[0]
    return stem.split("-", 1)[0].upper() or "UNKNOWN"


def local_tree(image_dir: str | None = None) -> dict[str, str]:
    """目录 -> {文件名: sha256}(巡检基线/建库共用的底层结构)"""
    d = os.path.abspath(image_dir or DEFAULT_LIBRARY)
    out: dict[str, str] = {}
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        p = os.path.join(d, name)
        if os.path.isfile(p) and name.lower().endswith(
                (".jpg", ".jpeg", ".png", ".webp")):
            try:
                out[name] = perception_mod.sha256_file(p)
            except OSError:
                continue
    return out


def build_db(image_dir: str | None = None,
             out_path: str | None = None) -> dict[str, Any]:
    """扫描商品图目录建指纹库(sha256 + dHash + 颜色直方图), 落盘返回"""
    d = os.path.abspath(image_dir or DEFAULT_LIBRARY)
    db: dict[str, Any] = {"version": 2, "library": d,
                          "built_at": _now(), "entries": []}
    for name, sha in sorted(local_tree(d).items()):
        p = os.path.join(d, name)
        db["entries"].append({
            "file": name, "family": family_of(name), "sha256": sha,
            "phash": perception_mod.dhash(p),
            "chist": perception_mod.color_hist(p),
        })
    path = out_path or DEFAULT_DB
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(db, fp, ensure_ascii=False, indent=2)
    return db


def _now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def load_db(path: str | None = None) -> dict[str, Any] | None:
    """fail-soft: 库不存在/损坏返回 None(搜索降级为不可用, 不崩溃)"""
    p = path or DEFAULT_DB
    try:
        with open(p, encoding="utf-8") as fp:
            db = json.load(fp)
        if isinstance(db, dict) and db.get("entries"):
            return db
    except (OSError, ValueError):
        pass
    return None


def search(db: dict[str, Any], query_image: str, top_k: int = 3,
           max_distance: int = MAX_DISTANCE,
           twin_color: float = 0.02) -> list[dict[str, Any]]:
    """查询图 -> 排名匹配(三级判定, 真图实测教训固化)

    1. sha256 精确命中 -> exact
    2. dHash 距离<=阈值 -> 结构匹配(附颜色距离第二判据)
    3. 同模板孪生(phash 全等且颜色距离<=twin_color) -> ambiguous 候选组,
       诚实标注不可分辨, 不硬判单 ID(红线: 低置信不硬判)
    """
    # 1) 精确层
    try:
        qsha = perception_mod.sha256_file(query_image)
    except OSError:
        qsha = ""
    if qsha:
        for e in db.get("entries", []):
            if e.get("sha256") == qsha:
                return [{**{k: e[k] for k in ("file", "family", "sha256")},
                         "distance": 0, "color_distance": 0.0,
                         "matched": True, "exact": True,
                         "ambiguous": False, "twins": []}]
    # 2) 结构层
    qh = perception_mod.dhash(query_image)
    if not qh:
        return []
    qc = perception_mod.color_hist(query_image)
    ranked = []
    for e in db.get("entries", []):
        dist = perception_mod.hamming_distance(qh, e.get("phash", ""))
        if dist is None:
            continue
        ranked.append({"file": e["file"], "family": e["family"],
                       "sha256": e["sha256"], "distance": dist,
                       "color_distance": perception_mod.color_distance(
                           qc, e.get("chist")),
                       "matched": dist <= max_distance,
                       "exact": False, "ambiguous": False, "twins": []})
    ranked.sort(key=lambda r: (r["distance"], r["color_distance"] or 1.0))
    ranked = ranked[:top_k]
    # 3) 孪生消歧: 仅对第一名标注
    top = ranked[0] if ranked else None
    if top and top["matched"]:
        top_ph = next((e.get("phash") for e in db["entries"]
                       if e["file"] == top["file"]), "")
        twins = [e["file"] for e in db["entries"]
                 if e["file"] != top["file"] and e.get("phash") == top_ph
                 and (perception_mod.color_distance(qc, e.get("chist"))
                      or 1.0) <= twin_color]
        if twins:
            top["ambiguous"] = True
            top["twins"] = twins
    return ranked


def match_default(query_image: str) -> dict[str, Any] | None:
    """默认库快捷入口(供 scenes 适配器调用, 库缺失返回 None)"""
    db = load_db()
    if db is None:
        return None
    hits = search(db, query_image, top_k=1)
    return hits[0] if hits and hits[0]["matched"] else None


def diff_trees(baseline: dict[str, str],
               remote: dict[str, str]) -> dict[str, Any]:
    """基线 vs 线上: 丢失/被改/多余(内容级校验, 计数校验查不出)"""
    missing = sorted(set(baseline) - set(remote))
    extra = sorted(set(remote) - set(baseline))
    changed = sorted(
        n for n in set(baseline) & set(remote) if baseline[n] != remote[n])
    return {"missing": missing, "changed": changed, "extra": extra,
            "drift": len(missing) + len(changed)}
