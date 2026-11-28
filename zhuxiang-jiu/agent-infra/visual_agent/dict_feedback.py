"""词典反馈闭环引擎——误报/漏报/错标 -> 聚类触发 -> 更新建议 -> 人工确认合入

对照原方案 DictionaryEvolutionEngine 的本站重设计:
    - 反馈必须绑定真实决策(审计存在性校验, 禁凭空反馈);
    - 同类反馈 >= 阈值才触发建议(单条噪声不成建议);
    - 合入只改 qc_standards/*.yaml(标准即数据, git 管版本);
      cognition.py 代码词典不自动改——只出 patch 文本建议(红线);
    - YAML 合入用文本级精准插入(保住校准注释, PyYAML dump 会丢注释);
    - 全程状态机 pending -> applied/rejected, 可审计不盲写。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any

_HERE = os.path.dirname(os.path.abspath(__file__))
STORE_PATH = os.path.join(_HERE, "dict_feedback.json")
STANDARDS_DIR = os.path.join(_HERE, "qc_standards")

TRIGGER_THRESHOLD = 2          # 同类反馈达到数即触发建议
FEEDBACK_TYPES = ("漏报", "误报", "错标")

# 合入目标: (标准文件, YAML 键) —— 只允许白名单, 禁改代码词典
TARGETS = {
    "qc-label": ("product-image-v1.yaml", "any_keyword"),
    "complaint-defect": ("complaint-appearance-v1.yaml", "defect_words"),
    "complaint-info": ("complaint-appearance-v1.yaml", "info_words"),
}


# ---------------- 存储 ----------------

def _load_store() -> dict[str, Any]:
    try:
        with open(STORE_PATH, encoding="utf-8") as fp:
            st = json.load(fp)
        if isinstance(st, dict) and "feedbacks" in st:
            return st
    except (OSError, ValueError):
        pass
    return {"feedbacks": [], "suggestions": []}


def _save_store(st: dict[str, Any]) -> None:
    with open(STORE_PATH, "w", encoding="utf-8") as fp:
        json.dump(st, fp, ensure_ascii=False, indent=2)


# ---------------- 提交(入池) ----------------

def submit(decision_id: str, feedback_type: str, word: str = "",
           note: str = "", target: str = "qc-label",
           audit_dir: str | None = None) -> dict[str, Any]:
    """单条反馈入池; 决策必须在审计目录真实存在(禁凭空反馈)"""
    from visual_agent import audit as audit_mod
    if feedback_type not in FEEDBACK_TYPES:
        raise ValueError(f"feedback_type 必须为 {FEEDBACK_TYPES}")
    if target not in TARGETS:
        raise ValueError(f"target 必须为 {tuple(TARGETS)}")
    if feedback_type in ("漏报", "误报") and not word.strip():
        raise ValueError(f"{feedback_type} 反馈必须带 word")
    d = os.path.abspath(audit_dir or audit_mod.DEFAULT_DIR)
    if not os.path.isfile(os.path.join(d, f"{decision_id}.json")):
        raise FileNotFoundError(f"决策审计不存在: {decision_id}(先跑出真实决策)")
    st = _load_store()
    fb = {"id": f"fb-{len(st['feedbacks']) + 1:04d}",
          "decision_id": decision_id, "type": feedback_type,
          "word": word.strip(), "note": note, "target": target,
          "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    st["feedbacks"].append(fb)
    _save_store(st)
    return fb


# ---------------- 聚类 -> 更新建议 ----------------

def _cluster_key(fb: dict) -> tuple:
    return (fb["target"], fb["type"], fb["word"])


def review(audit_dir: str | None = None) -> list[dict[str, Any]]:
    """扫描反馈池: 聚类计数, 达阈值的生成/激活建议(幂等, 重复调用不重复建)"""
    st = _load_store()
    pools: dict[tuple, list[dict]] = {}
    for fb in st["feedbacks"]:
        pools.setdefault(_cluster_key(fb), []).append(fb)
    out = []
    for key, fbs in sorted(pools.items()):
        target, ftype, word = key
        count = len(fbs)
        reached = count >= TRIGGER_THRESHOLD
        sug = next((s for s in st["suggestions"]
                    if s["target"] == target and s["word"] == word
                    and s["type"] == ftype), None)
        if reached and sug is None:
            action = ("add_word" if ftype == "漏报" else
                      "remove_word" if ftype == "误报" else "manual_review")
            sug = {"id": f"ds-{len(st['suggestions']) + 1:03d}",
                   "target": target, "type": ftype, "word": word,
                   "action": action, "count": count,
                   "evidence": [f["decision_id"] for f in fbs],
                   "notes": [f["note"] for f in fbs if f["note"]],
                   "status": "pending",
                   "created_at": datetime.now(timezone.utc).isoformat(
                       timespec="seconds")}
            st["suggestions"].append(sug)
        elif sug is not None:
            sug["count"] = count
            sug["evidence"] = [f["decision_id"] for f in fbs]
        out.append({"key": list(key), "count": count,
                    "reached": reached,
                    "suggestion": sug["id"] if sug else None,
                    "status": sug["status"] if sug else "-"})
    _save_store(st)
    return out


def suggestions(status: str | None = None) -> list[dict]:
    st = _load_store()
    return [s for s in st["suggestions"]
            if status is None or s["status"] == status]


# ---------------- 合入(人工确认后) ----------------

def _yaml_word_present(path: str, key: str, word: str) -> bool:
    with open(path, encoding="utf-8") as fp:
        for line in fp:
            m = re.search(rf"{re.escape(key)}:\s*\[(.*)\]", line)
            if m and re.search(rf"(?:^|[\[, ])({re.escape(word)})(?=[\], ]|$)",
                               m.group(1)):
                return True
    return False


def _yaml_insert_word(path: str, key: str, word: str,
                      remove: bool = False) -> None:
    """文本级精准插入/移除(单行 flow list), 保住文件内校准注释

    键可能在行中段(YAML flow 嵌套: `rule: {any_keyword: [...]}`),
    前缀必须原样保留(真图实测教训: 行首锚定正则漏匹配)。
    """
    with open(path, encoding="utf-8") as fp:
        lines = fp.readlines()
    hit = False
    for i, line in enumerate(lines):
        m = re.search(
            rf"^(?P<pre>.*?)(?P<head>{re.escape(key)}:\s*\[)"
            rf"(?P<body>.*?)(?P<tail>\].*)$", line)
        if not m:
            continue
        items = [x.strip().strip("'\"")
                 for x in m.group("body").split(",") if x.strip()]
        if remove:
            new_items = [x for x in items if x != word]
            if len(new_items) == len(items):
                continue  # 词不在本行
        else:
            if word in items:
                continue  # 已存在
            new_items = items + [word]
        lines[i] = (m.group("pre") + m.group("head")
                    + ", ".join(new_items) + m.group("tail")
                    + ("\n" if line.endswith("\n") else ""))
        hit = True
        break
    if not hit:
        raise ValueError(f"{path} 中未找到可修改的 {key} 列表(或词已在目标态)")
    with open(path, "w", encoding="utf-8") as fp:
        fp.writelines(lines)


def apply(suggestion_id: str, standards_dir: str | None = None,
          force: bool = False) -> dict[str, Any]:
    """人工确认合入: pending 建议 -> 改 YAML -> applied(错标类只标 manual)"""
    st = _load_store()
    sug = next((s for s in st["suggestions"] if s["id"] == suggestion_id),
               None)
    if sug is None:
        raise ValueError(f"建议不存在: {suggestion_id}")
    if sug["status"] != "pending" and not force:
        raise ValueError(f"建议状态 {sug['status']}, 仅 pending 可合入")
    if sug["action"] == "manual_review":
        sug["status"] = "rejected"
        sug["result"] = "错标类不自动合入, 人工改 YAML/代码词典"
        _save_store(st)
        return sug
    fname, key = TARGETS[sug["target"]]
    path = os.path.join(standards_dir or STANDARDS_DIR, fname)
    _yaml_insert_word(path, key, sug["word"],
                      remove=sug["action"] == "remove_word")
    sug["status"] = "applied"
    sug["applied_at"] = datetime.now(timezone.utc).isoformat(
        timespec="seconds")
    sug["applied_file"] = path
    _save_store(st)
    return sug
