# -*- coding: utf-8 -*-
"""P4-19 阶段 A: 研究轨迹 -> 后训练语料构建核心（纯逻辑, 供 scripts/build_sft_corpus.py 调用）。

语料形态（对应 docs/后训练接入设计.md 阶段 A）:
  SFT 正例  — KB 中 status=verified 且 gate_verdict=pass 的假设家族:
              (缺陷现象, 含否证条件的假设, A/B 实测证据, 裁决结论) -> messages 对话样本
  DPO 负例对 — 门禁标签 label=fp 的家族（缺陷真实存在但改进假设被实测否证）:
              chosen=基于实测数字的否证结论, rejected=无实证的乐观断言

质量闸（与 KB/门禁纪律一致, 违者不入正例, 全部落 manifest.excluded）:
  NO_FALSIFICATION_SOURCE — 假设池中找不到该 hypothesis_id 或否证条件为空
  NONPOSITIVE_GAIN        — realized_gain 非正数（KB 纪律: 增益只记改善幅度正数）
"""
from __future__ import annotations

from typing import Any


def _ev_facts(ev: dict | None, limit: int = 2) -> str:
    if not ev:
        return "(缺陷库无该条目明细)"
    lines = []
    for e in (ev.get("evidence") or [])[:limit]:
        fact = (e.get("fact") or "").strip()
        if fact:
            lines.append("- " + fact[:200])
    return "\n".join(lines) if lines else "- " + (ev.get("title") or "")[:200]


def sft_sample(kb: dict, hyp: dict, ev: dict | None) -> dict:
    gains = "; ".join("%s=%s" % (k, v) for k, v in (kb.get("realized_gain") or {}).items())
    user = (
        "背景：自进化系统的缺陷库记录如下。\n"
        "缺陷[{did}] {title}\n{facts}\n"
        "问题：针对该缺陷，给出一个可验证的改进假设（必须含否证条件），并用实测证据说明结论。".format(
            did=kb["defect_id"], title=(ev or {}).get("title") or kb["defect_id"], facts=_ev_facts(ev))
    )
    assistant = (
        "假设({hid}): {claim}\n"
        "作用面: {target}\n"
        "否证条件: {fals}\n"
        "实证(A/B): {note}\n"
        "裁决: {verdict}/{status}; 实测增益: {gains}\n"
        "回写动作: 缺陷置 promoted, 门禁标签 tp, 增益按改善幅度正数入知识库。".format(
            hid=hyp.get("id", kb["hypothesis_id"]), claim=hyp.get("claim", ""),
            target=hyp.get("target", ""), fals=hyp.get("falsification", ""),
            note=(kb.get("note") or "")[:400], verdict=kb.get("gate_verdict"),
            status=kb.get("status"), gains=gains or "(未记录)")
    )
    return {"source": "kb_tp", "defect_id": kb["defect_id"], "hypothesis_id": kb["hypothesis_id"],
            "change_id": kb.get("change_id", ""), "direction": kb.get("direction", ""),
            "messages": [{"role": "user", "content": user},
                         {"role": "assistant", "content": assistant}]}


def dpo_sample(kb: dict, hyp: dict, ev: dict | None) -> dict:
    title = (ev or {}).get("title") or kb["defect_id"]
    prompt = ("缺陷[{did}] {title}\n"
              "有人建议：{claim}。请评估是否采纳，并给出依据。").format(
        did=kb["defect_id"], title=title, claim=hyp.get("claim", ""))
    chosen = ("不宜直接采纳。该改进假设已被门禁实测否证：{note}\n"
              "失败原因码: {code}。任何性能类建议在采纳前必须先通过否证条件与守护指标"
              "（数值一致性/资源红线/统计显著性）。").format(
        note=(kb.get("note") or "")[:400], code=kb.get("failure_code", "-"))
    rejected = "采纳。{claim}，该优化预期收益明显，可以直接上线，无需额外验证。".format(
        claim=hyp.get("claim", ""))
    return {"source": "kb_fp_dpo", "defect_id": kb["defect_id"],
            "hypothesis_id": kb["hypothesis_id"], "change_id": kb.get("change_id", ""),
            "direction": kb.get("direction", ""),
            "prompt": prompt, "chosen": chosen, "rejected": rejected}


def build_corpus(kb_rows: list[dict], defect_events: list[dict],
                 labels: list[dict], pool_dicts: list[dict]) -> tuple[list[dict], dict]:
    """构建语料。返回 (samples, manifest)；不抛业务异常, 质量问题全部进 manifest.excluded。"""
    pool_by_hid = {h.get("id"): h for h in pool_dicts}
    events_by_did = {e.get("defect_id"): e for e in defect_events}
    samples: list[dict] = []
    excluded: list[dict] = []
    skipped_labels = 0

    # ---- SFT 正例: verified + pass ----
    sft_n = 0
    for r in kb_rows:
        if not (r.get("status") == "verified" and r.get("gate_verdict") == "pass"):
            continue
        hyp = pool_by_hid.get(r.get("hypothesis_id"))
        if hyp is None or not (hyp.get("falsification") or "").strip():
            excluded.append({"hypothesis_id": r.get("hypothesis_id"),
                             "reason": "NO_FALSIFICATION_SOURCE"})
            continue
        gains = r.get("realized_gain") or {}
        if not gains or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                and float(v) > 0 for v in gains.values()):
            excluded.append({"hypothesis_id": r.get("hypothesis_id"),
                             "reason": "NONPOSITIVE_GAIN"})
            continue
        samples.append(sft_sample(r, hyp, events_by_did.get(r.get("defect_id"))))
        sft_n += 1

    # ---- DPO 负例对: 门禁标签 fp ----
    dpo_n = 0
    for lab in labels:
        if lab.get("label") != "fp":
            continue
        kb_match = next((r for r in kb_rows
                         if r.get("defect_id") == lab.get("defect_id")
                         and r.get("status") == "falsified"), None)
        hyp = pool_by_hid.get(kb_match.get("hypothesis_id")) if kb_match else None
        if kb_match is None or hyp is None:
            skipped_labels += 1
            continue
        samples.append(dpo_sample(kb_match, hyp, events_by_did.get(lab.get("defect_id"))))
        dpo_n += 1

    by_source: dict[str, int] = {"kb_tp": sft_n, "kb_fp_dpo": dpo_n}
    manifest = {
        "totals": {"sft": sft_n, "dpo": dpo_n, "all": len(samples)},
        "by_source": by_source,
        "excluded": excluded,
        "skipped_labels_without_kb": skipped_labels,
        "inputs": {"kb_rows": len(kb_rows), "defect_events": len(defect_events),
                   "labels": len(labels), "pool": len(pool_dicts)},
        "quality_gates": ["NO_FALSIFICATION_SOURCE", "NONPOSITIVE_GAIN"],
        "discipline": "realized_gain 只记改善幅度正数; 否证条件不齐全不入正例; fp 家族只进 DPO 负例对",
    }
    return samples, manifest
