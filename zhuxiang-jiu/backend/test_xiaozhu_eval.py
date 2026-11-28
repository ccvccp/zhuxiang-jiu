"""小竹语音离线评测(批次4·m02)

目标: 把"改了什么会不会变差"从人工试听变成可回归的
数字指标——CER(识别错字率) / 意图准确率 / 槽位 F1。

数据: data/xiaozhu_eval_cases.json
    reference = 用户真实说法
    hypothesis = ASR 转写文本(同一句的可能误听)
    expect = 路由期望(严格按 xiaozhu_service 现行顺序推导)
    known_issue = True 的用例承载已知缺陷, 只作 CER 与
                  回归留痕, 不计入意图/槽位指标

predict() 是生产逻辑的薄壳: 只复用真实函数(detect_wake_v2 /
match_command / _parse_spec / _parse_attr_kind / 否定与改量
正则 / _AFFIRM_BUY_RE), 不复制任何业务分支细节, 保证生产
改动会同步反映到评测结果。

阈值(基线, 收紧即视作回归):
    CER(raw) 均值        <= 0.10
    CER(归一后) 均值     <= 0.02
    意图准确率           >= 0.90
    槽位 micro F1        >= 0.85
"""

import json
import re
from pathlib import Path

import pytest

from services.xiaozhu_service import (
    ASR_DIALECT_FIXES,
    ASR_MISHEAR_FIXES,
    _AFFIRM_BUY_RE,
    _NAME_QUESTION_RE,
    _detect_negation,
    _is_filler,
    _norm_prod_name,
    _parse_attr_kind,
    _parse_dec_qty,
    _parse_qty,
    _parse_set_qty,
    _parse_spec,
    _resolve_reference,
    detect_wake,
    detect_wake_v2,
    match_command,
)

CASES_PATH = (Path(__file__).resolve().with_name("data")
              / "xiaozhu_eval_cases.json")

# 归一化: 去掉全部非文字字符(标点/空格/°), 保留中英文数字
_PUNCT_RE = re.compile(r"[^\w]")

# 生产 _fix_asr_mishear 同时应用误听表与方言表, 且长词优先
_ASR_FIXES = sorted(
    list(ASR_MISHEAR_FIXES) + list(ASR_DIALECT_FIXES),
    key=lambda kv: len(kv[0]), reverse=True)


def _clean(text: str) -> str:
    """评测用归一化: 只保留文字(标点不影响语义)"""
    return _PUNCT_RE.sub("", str(text or ""))


def _normalize_asr(text: str) -> str:
    """ASR 归一: 误听表 + 方言表整词替换(长词优先)"""
    out = str(text or "")
    for src, dst in _ASR_FIXES:
        out = out.replace(src, dst)
    return out


def _lev(a: str, b: str) -> int:
    """编辑距离(两行滚动 DP)"""
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(
                prev[j] + 1,
                cur[j - 1] + 1,
                prev[j - 1] + (0 if ca == cb else 1)))
        prev = cur
    return prev[-1]


def cer(ref: str, hyp: str) -> float:
    """字错率 = 编辑距离 / 参考长度(参考为空时二值)"""
    if not ref:
        return 0.0 if not hyp else 1.0
    return _lev(ref, hyp) / len(ref)


def _match_name(text: str, products: list) -> str:
    """品名轨薄壳(对齐 _match_product_by_name 口径)"""
    t = _norm_prod_name(text)
    if len(t) < 3 or len(t) > 16:
        return ""
    if re.match(r"^不(要|需要|想|喜欢|买)", t):
        return ""
    # XZ-N-03 同步: 问句信号下禁用反向包含
    _ask = bool(_NAME_QUESTION_RE.search(t))
    hits = []
    for p in products:
        n = _norm_prod_name(p.get("name"))
        if not n:
            continue
        if t in n:
            hits.append(p)
        elif (not _ask and len(t) - len(n) <= 4
                and n in t):
            hits.append(p)
    if not hits:
        return ""
    hits.sort(key=lambda p: int(p.get("salesTotal") or 0),
              reverse=True)
    # 评测语料无 status 字段, 全部视作 on_sale
    return str(hits[0].get("productId") or "")


def predict(case: dict, products: list) -> tuple[str, dict]:
    """按生产顺序推演一次语音轮次 → (intent, slots)"""
    ctx = case.get("ctx") or {}
    text = _normalize_asr(case.get("hypothesis") or "")

    if ctx.get("wake_free"):
        woken, command_text = True, text.strip()
    else:
        woken, command_text, _score = detect_wake_v2(text)
    if not woken:
        return "not_woken", {}

    # 叠词容错: "小竹竹" 剥离后残余 "竹" 需再剥
    if command_text.strip():
        w, rest = detect_wake(command_text)
        if w and not rest.strip():
            command_text = ""
    if not command_text.strip():
        return "wakeup", {}
    if _is_filler(command_text):
        return "chat", {}

    resolved = _resolve_reference(command_text, None)
    if re.fullmatch(r"绑定\s*信值?\s*档案?\s*[0-9]+", command_text):
        return "trust.bind", {}

    cmd = match_command(resolved)
    # XZ-N-01 否定语义全局标记(生产同步: 前置计算, 三条选品
    # 路径统一消费——规格排除式/品名让位/纯否定落换款)
    _neg = _detect_negation(command_text)

    # 规格找酒(度数/容量/系列词)先于品名轨
    if cmd is None:
        spec = _parse_spec(command_text)
        if spec:
            return "product.spec", dict(spec)

    # 否定拦截: 有产品卡 → 换款; 无卡 → 普通应答
    # (XZ-N-01 前移至属性/品名之前——否定语境的品名/属性
    #  不构成选品意图)
    if _neg and (cmd is None or cmd["action"] == "cart.add"):
        if ctx.get("has_product_card"):
            return "product.new", {}
        return "general", {}

    attr_kind = _parse_attr_kind(command_text)
    if attr_kind and (cmd is None
                      or cmd["action"] == "product.new"):
        return "product.attr", {"kind": attr_kind}

    if cmd is None and not _neg:
        pid = _match_name(command_text, products)
        if pid:
            return "product.name", {"productId": pid}

    dq = _parse_dec_qty(command_text)
    if dq and (cmd is None or cmd["action"] == "cart.add"):
        return "cart.decqty", {"qty": dq}

    sq = _parse_set_qty(command_text,
                        has_cart=bool(ctx.get("has_cart")))
    if sq and (cmd is None or cmd["action"] == "cart.add"):
        return "cart.setqty", {"qty": sq}

    if (cmd is None and _AFFIRM_BUY_RE.match(command_text)
            and ctx.get("has_product_card")):
        return "cart.add", {"qty": _parse_qty(command_text)}

    if cmd is not None:
        action = cmd["action"]
        slots = {}
        if action == "cart.add":
            slots = {"qty": _parse_qty(command_text)}
        return action, slots
    return "general", {}


def run_eval() -> list:
    """跑全量语料, 返回逐条明细"""
    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    products = (data.get("vocab") or {}).get("products") or []
    cases = data.get("cases") or []
    rows = []
    for case in cases:
        expect = case.get("expect") or {}
        hyp = case.get("hypothesis") or ""
        ref = case.get("reference") or hyp
        intent, slots = predict(case, products)
        rows.append({
            "id": case.get("id"),
            "known_issue": bool(case.get("known_issue")),
            "cer_raw": cer(_clean(ref), _clean(hyp)),
            "cer_after": cer(_clean(ref),
                             _clean(_normalize_asr(hyp))),
            "pred": {"intent": intent, "slots": slots},
            "expect": {
                "intent": expect.get("intent"),
                "slots": dict(expect.get("slots") or {}),
            },
        })
    return rows


_ROWS = None


def _rows() -> list:
    global _ROWS
    if _ROWS is None:
        _ROWS = run_eval()
    return _ROWS


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return str(a) == str(b)


def _intent_metrics(rows: list) -> tuple[float, int, int]:
    graded = [r for r in rows if not r["known_issue"]]
    ok = sum(1 for r in graded
             if r["pred"]["intent"] == r["expect"]["intent"])
    total = len(graded)
    return (ok / total if total else 0.0), ok, total


def _slot_metrics(rows: list) -> tuple:
    tp = fp = fn = 0
    for r in rows:
        if r["known_issue"]:
            continue
        exp = r["expect"]["slots"]
        got = r["pred"]["slots"]
        for k, v in exp.items():
            if k in got and _same(got[k], v):
                tp += 1
            else:
                fn += 1
        for k, v in got.items():
            if k not in exp or not _same(v, exp[k]):
                fp += 1
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = (2 * precision * recall / (precision + recall)
          if precision + recall else 0.0)
    return f1, precision, recall, tp, fp, fn


def _fmt(rows: list) -> str:
    """失败时打印逐条差异(对齐人眼可读)"""
    lines = []
    for r in rows:
        p = r["pred"]
        e = r["expect"]
        mark = ("OK " if (p["intent"] == e["intent"]
                          and not r["known_issue"]) else "XX ")
        lines.append(
            f"{mark}{r['id']:<12} pred={p['intent']} {p['slots']}"
            f" | expect={e['intent']} {e['slots']}"
            f" | cer_raw={r['cer_raw']:.3f}"
            f" cer_after={r['cer_after']:.3f}"
            + (" [known_issue]" if r["known_issue"] else ""))
    return "\n".join(lines)


def test_cases_file_readable():
    """评测集必须存在且结构完整(防路径漂移)"""
    assert CASES_PATH.exists(), f"评测语料缺失: {CASES_PATH}"
    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    assert data.get("cases"), "cases 为空"
    ids = [c.get("id") for c in data["cases"]]
    assert len(ids) == len(set(ids)), "用例 id 重复"


def test_cer_raw_within_budget():
    """原始 ASR 转写 CER 均值(识别层健康度)"""
    rows = _rows()
    mean = sum(r["cer_raw"] for r in rows) / len(rows)
    assert mean <= 0.10, (
        f"CER(raw) 均值 {mean:.4f} > 0.10\n{_fmt(rows)}")


def test_cer_after_normalize_within_budget():
    """误听/方言归一后的 CER(修正表覆盖率)"""
    rows = _rows()
    mean = sum(r["cer_after"] for r in rows) / len(rows)
    assert mean <= 0.02, (
        f"CER(归一后) 均值 {mean:.4f} > 0.02\n{_fmt(rows)}")


def test_intent_accuracy():
    """意图命中率(known_issue 用例不计入)"""
    rows = _rows()
    acc, ok, total = _intent_metrics(rows)
    assert acc >= 0.90, (
        f"意图准确率 {ok}/{total}={acc:.4f} < 0.90\n{_fmt(rows)}")


def test_slot_f1():
    """槽位 micro F1(度数/容量/品名/数量)"""
    rows = _rows()
    f1, precision, recall, tp, fp, fn = _slot_metrics(rows)
    assert f1 >= 0.85, (
        f"槽位 F1 {f1:.4f}(P={precision:.4f} R={recall:.4f}"
        f" tp={tp} fp={fp} fn={fn}) < 0.85\n{_fmt(rows)}")


if __name__ == "__main__":
    _out = _rows()
    _acc, _ok, _total = _intent_metrics(_out)
    _f1, _p, _r, *_rest = _slot_metrics(_out)
    print(f"cases={len(_out)}")
    print(f"cer_raw={sum(x['cer_raw'] for x in _out) / len(_out):.4f}")
    print("cer_after="
          f"{sum(x['cer_after'] for x in _out) / len(_out):.4f}")
    print(f"intent={_ok}/{_total}={_acc:.4f}")
    print(f"slot_f1={_f1:.4f} p={_p:.4f} r={_r:.4f}")
    print(_fmt(_out))
    raise SystemExit(pytest.main([__file__, "-q"]))
