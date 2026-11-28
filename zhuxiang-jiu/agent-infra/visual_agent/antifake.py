"""防伪溯源核验(质检 P2)——批次号契约核验 + 溯源组装 + 门槛检测

设计(对照原方案"防伪溯源深度核验"的本站落地边界):
    - 数字核验: 批次号 {PREFIX}-YYYYMMDDHHMMSS-CHK3 经 zhu_xiang_batch_id
      公共 API 重算比对(唯一真相源, 禁第二套校验逻辑);
    - 视觉通道: 拍照 -> 词级 OCR -> 相邻词拼接提批次号 -> 数字核验;
    - 纹理级视觉防伪(微纹理/UV 暗记): 门槛制——固定光源+标定板照片未采集
      则不启用, 只提示(采集校准是 P2 前置条件, 原方案继承);
    - 法律红线: 对外只说"符合/不符合出厂信息格式与校验", 绝不输出
      "真/假"定性; 不符合走 SECURITY_ALERT 内部风控, 话术模板内置。
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

from schema_guarded_batch_id import safe_zhu_xiang_batch_id

from visual_agent import perception as perception_mod
from visual_agent.contracts import VisualAnalysisDecision, new_decision_id

BATCH_ID_RE = re.compile(
    r"\b([A-Z][A-Z0-9-]{0,9})-(\d{14})-([A-Z0-9]{3})\b")
# 宽松式: OCR 常把 '-' 读丢("ZX20261019093000VX9"), 回溯匹配后补连字符
BATCH_ID_LOOSE_RE = re.compile(
    r"\b([A-Z][A-Z0-9]{0,9}?)(\d{14})([A-Z0-9]{3})(?![0-9])")
# OCR 分隔符误读归一表(真图实测: '-' 被读成'一'/'·' 等多种形态)
_DASH_ALIASES = ("一", "—", "–", "~", "﹣", "·", "•", "・", "。", "，")
# OCR 数字混淆替换集(真图实测 0->9/3->9; 校验码作纠错码使用)
_CONFUSABLE = {"0": "9", "9": "04", "3": "9", "1": "7", "7": "1",
               "6": "5", "5": "6", "8": "0", "4": "9", "2": "7"}


def _normalize_dash(text: str) -> str:
    """把 '-' 的误读形态归一回 '-'(词内与跨词一致)"""
    for a in _DASH_ALIASES:
        if a != "-":
            text = text.replace(a, "-")
    return text

_CALIB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "antifake_calibration")

# 对外话术(法律红线: 永不说"假")
_PUBLIC_PASS = "核验通过：该批次号符合出厂信息格式与校验。"
_PUBLIC_FAIL = "核验未通过：批次号与出厂信息不符，需进一步核实，请保留商品与凭证。"


def verify_batch_id(batch_id: str) -> dict[str, Any]:
    """批次号数字核验: 格式 -> 时间合法窗(2020-2099) -> 校验码重算比对"""
    out: dict[str, Any] = {
        "batch_id": batch_id, "format_ok": False, "checksum_ok": False,
        "prefix": "", "produced_at": "", "check_code": "",
        "verdict": "不符合", "reason": "",
    }
    m = BATCH_ID_RE.match(batch_id or "")
    if not m:
        out["reason"] = "格式不符契约 {PREFIX}-YYYYMMDDHHMMSS-CHK3"
        return out
    prefix, ts, chk = m.groups()
    out.update({"format_ok": True, "prefix": prefix, "check_code": chk})
    try:
        dt = datetime.strptime(ts, "%Y%m%d%H%M%S")
    except ValueError:
        out["reason"] = f"时间段非法: {ts}"
        return out
    out["produced_at"] = dt.isoformat(timespec="seconds")
    # 唯一真相源: 用生成器公共 API(safe 版不抛出)重算, 不复制校验码逻辑
    res = safe_zhu_xiang_batch_id({"prefix": prefix, "timestamp": dt})
    if not res.ok:
        out["reason"] = f"业务时间超出合法窗(2020-2099): {res.error}"
        return out
    out["checksum_ok"] = (res.data == batch_id)
    if not out["checksum_ok"]:
        out["reason"] = "校验码与出厂派生不一致"
        return out
    out["verdict"] = "符合"
    out["reason"] = "格式/时间窗/校验码全部通过"
    return out


def extract_batch_ids(words: list[dict]) -> list[str]:
    """词级 OCR -> 批次号提取(相邻词拼接; 分隔符归一 + '-' 读丢宽松式)"""
    found: list[str] = []
    texts = [re.sub(r"\s+", "", w.get("text") or "") for w in words]
    for i in range(len(texts)):
        for size in range(1, 7):
            if i + size > len(texts):
                break
            joined = _normalize_dash("".join(texts[i:i + size]))
            for m in BATCH_ID_RE.finditer(joined):
                if m.group(0) not in found:
                    found.append(m.group(0))
            for m in BATCH_ID_LOOSE_RE.finditer(joined):
                bid = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                if bid not in found:
                    found.append(bid)
    return found


def correct_ocr_misread(batch_id: str, max_subs: int = 2) -> dict[str, Any]:
    """校验码当纠错码: 对时间戳/校验码段做混淆字符爆破(<=max_subs 位)

    仅限 OCR 通道调用(手输批次号不该纠错); 恢复成功也必须人工对照实物。
    """
    m = BATCH_ID_RE.match(batch_id)
    if not m:
        return {"corrected": False}
    prefix, ts, chk = m.groups()
    positions = [(ts_i, "ts") for ts_i in range(14)] + \
                [(chk_i, "chk") for chk_i in range(3)]
    cands: list[tuple[str, str]] = []  # (corrected_bid, changed_note)

    def _build(subs: list[tuple[int, str, str]]) -> str:
        ts_list, chk_list = list(ts), list(chk)
        for pos, seg, new in subs:
            if seg == "ts":
                ts_list[pos] = new
            else:
                chk_list[pos] = new
        return f"{prefix}-{''.join(ts_list)}-{''.join(chk_list)}"

    # 单位替换
    for pos, seg in positions:
        seg_str = ts if seg == "ts" else chk
        old = seg_str[pos]
        for new in _CONFUSABLE.get(old, ""):
            if new != old:
                cands.append((_build([(pos, seg, new)]),
                              f"{seg}[{pos}] {old}->{new}"))
    # 双位替换
    if max_subs >= 2:
        for i, (p1, s1) in enumerate(positions):
            str1 = ts if s1 == "ts" else chk
            for n1 in _CONFUSABLE.get(str1[p1], ""):
                for p2, s2 in positions[i + 1:]:
                    str2 = ts if s2 == "ts" else chk
                    for n2 in _CONFUSABLE.get(str2[p2], ""):
                        cands.append((_build([(p1, s1, n1), (p2, s2, n2)]),
                                      f"{s1}[{p1}]+{s2}[{p2}]"))
    for bid, note in cands:
        # 复用 fail-safe 核验(strptime 对 H=99 等非法时间直接抛, 不可裸调)
        if verify_batch_id(bid)["verdict"] == "符合":
            return {"corrected": True, "batch_id": bid, "changes": note}
    return {"corrected": False}


def calibration_status() -> dict[str, Any]:
    """纹理级视觉防伪门槛检测(固定光源+标定板照片未采集则不启用)"""
    ready = (os.path.isdir(_CALIB_DIR)
             and any(f.lower().endswith((".jpg", ".jpeg", ".png"))
                     for f in os.listdir(_CALIB_DIR))) \
        if os.path.isdir(_CALIB_DIR) else False
    return {
        "texture_ready": ready,
        "reason": "标定照片已采集" if ready else
                  "门槛未满足: 固定光源+标定板照片未采集"
                  f"(放入 {_CALIB_DIR} 后启用纹理级核验)",
    }


def run_antifake(image: str | None = None,
                 batch_id: str | None = None,
                 ocr_script: str | None = None) -> VisualAnalysisDecision:
    """防伪核验入口: 文本批次号或照片二选一 -> 契约化决策"""
    if not image and not batch_id:
        raise ValueError("image 与 batch_id 至少提供其一")
    sha, phash, ids = "", "", []
    if image is not None:
        if not os.path.isfile(image):
            raise FileNotFoundError(image)
        perc = perception_mod.perceive(image, run_ocr=False)
        sha, phash = perc.get("image_sha256", ""), perc.get("phash", "")
        words = perception_mod.ocr_words(image, ocr_script)
        ids = extract_batch_ids(words)
        if batch_id:
            ids.insert(0, batch_id)  # 显式指定优先
    else:
        ids = [batch_id]

    calib = calibration_status()
    if not ids:
        decision = VisualAnalysisDecision(
            id=new_decision_id(), scene="qc", type="QC_REVIEW",
            priority="P1",
            evidence={"image_sha256": sha, "phash": phash,
                      "standard": "antifake-v1", "overall": "REVIEW",
                      "batch_ids": [], "calibration": calib},
            action={"level": "HUMAN_REVIEW_ONLY",
                    "summary": "[qc/QC_REVIEW] antifake-v1: 未识别到批次号",
                    "suggestions": [
                        "照片未识别到批次号: 请对准瓶盖/瓶身喷码重拍(光照充足)",
                        _PUBLIC_FAIL[:5] + "…需先取得清晰批次号"]},
            confidence=0.6, requires_human_review=True,
            created_at=datetime.now().isoformat(timespec="seconds"))
        decision.validate()
        return decision

    # 候选择优: OCR 提取常产生脏前缀候选(同行装饰词被贪婪卷入),
    # 逐个核验取首个"符合"——校验码即确认码(真图实测教训)
    verify = None
    chosen = ids[0]
    for cand in ids[:5]:
        v = verify_batch_id(cand)
        if v["verdict"] == "符合":
            chosen, verify = cand, v
            break
        if verify is None and v["format_ok"]:
            verify, chosen = v, cand  # 记住首个格式合法者供纠错
    if verify is None:
        verify = verify_batch_id(chosen)
    ids.remove(chosen)
    ids.insert(0, chosen)
    ocr_fixed = None
    if (verify["verdict"] != "符合" and verify["format_ok"] and image):
        # OCR 通道专属: 校验码当纠错码, 混淆字符爆破恢复(恢复后仍须人工)
        fix = correct_ocr_misread(chosen)
        if fix.get("corrected"):
            fixed_verify = verify_batch_id(fix["batch_id"])
            if fixed_verify["verdict"] == "符合":
                ocr_fixed = {"from": chosen, "to": fix["batch_id"],
                             "changes": fix["changes"]}
                ids.insert(0, fix["batch_id"])
                verify = fixed_verify
    ok = verify["verdict"] == "符合"
    sugs = []
    if ok:
        sugs.append(f"溯源: 前缀 {verify['prefix']} / 出厂时间 "
                    f"{verify['produced_at']} / 校验码 {verify['check_code']}")
        sugs.append(f"对外话术: {_PUBLIC_PASS}")
        if ocr_fixed:
            sugs.append(f"OCR 误读已纠错恢复({ocr_fixed['changes']}): "
                        f"{ocr_fixed['from']} -> {ocr_fixed['to']}, "
                        "请人工对照实物喷码复核")
    else:
        sugs.append(f"内部风控: {verify['reason']}; 暂缓发货并复核同批次")
        sugs.append(f"对外话术(法律红线, 禁说'真/假'): {_PUBLIC_FAIL}")
    if len(ids) > 1:
        sugs.append(f"另识别到候选批次号 {ids[1:3]}, 已按首个核验")
    sugs.append(("纹理级核验: " + calib["reason"])
                if not calib["texture_ready"] else "纹理级核验已启用")
    decision = VisualAnalysisDecision(
        id=new_decision_id(), scene="qc",
        type="QC_REVIEW" if ok else "SECURITY_ALERT",
        priority="P2" if ok else "P0",
        evidence={"image_sha256": sha, "phash": phash,
                  "standard": "antifake-v1",
                  "overall": "PASS" if ok else "REJECT",
                  "batch_ids": ids, "verify": verify,
                  "ocr_corrected": ocr_fixed,
                  "calibration": calib},
        action={"level": "SUGGEST" if ok else "HUMAN_REVIEW_ONLY",
                "summary": f"[qc/{'QC_REVIEW' if ok else 'SECURITY_ALERT'}] "
                           f"antifake-v1: {ids[0]} -> {verify['verdict']}"
                           f"出厂信息({verify['reason']})",
                "suggestions": sugs[:8],
                "public_statement": _PUBLIC_PASS if ok else _PUBLIC_FAIL},
        confidence=0.95 if ok else 0.9,
        # 符合且原生通过=免复核; 纠错恢复/不符合都必须人工
        requires_human_review=(not ok) or (ocr_fixed is not None),
        created_at=datetime.now().isoformat(timespec="seconds"))
    decision.validate()
    return decision
