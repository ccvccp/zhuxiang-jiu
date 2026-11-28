#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 认知层编排 (P2-13): 假设池准入 → 排序(Novelty 保底) → 审批位① → 知识库落账。

产出 artifacts/p2_cognition_report.json 与 KB 记录(H-06 已验证项落账)。
用法: python scripts/p2_register_pool.py [--gpu-quota-hours 8] [--slots 6]
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

def _safe_resolve(p: Path) -> Path:
    # WinFsp/rclone 挂载卷上 Path.resolve() 会抛 WinError 0, 回退 absolute()
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


ROOT = _safe_resolve(Path(__file__).absolute()).parents[1]
sys.path.insert(0, str(ROOT))

from selfevo.cognition.hypotheses import ProductionHypothesis, admit  # noqa: E402
from selfevo.cognition.knowledge_base import KBRecord, KnowledgeBase  # noqa: E402
from selfevo.cognition.pool import POOL, pool_dicts  # noqa: E402
from selfevo.cognition.ranker import (  # noqa: E402
    approval_position_1,
    rank,
    select_with_novelty_quota,
)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gpu-quota-hours", type=float, default=8.0)
    ap.add_argument("--slots", type=int, default=6)
    # SQLite 主存必须落本地盘(WinFsp/rclone 卷上 sqlite 报 disk I/O error);
    # JSONL 镜像落工作区仓(版本可追溯) —— 双落位即双通道纪律
    ap.add_argument("--kb-db", default=r"E:\selfevo\knowledge_base.db")
    ap.add_argument("--kb-mirror", default="")
    args = ap.parse_args(argv)

    mirror = Path(args.kb_mirror) if args.kb_mirror else ROOT / "artifacts" / "knowledge_base.jsonl"
    Path(args.kb_db).parent.mkdir(parents=True, exist_ok=True)
    kb = KnowledgeBase(Path(args.kb_db), mirror_path=_safe_resolve(mirror))

    # 1) 准入闸门(否证条件 ∧ KB 去重 ∧ 阻塞项)
    admissions, admitted = [], []
    for obj in POOL:
        d = admit(obj, kb)
        admissions.append({"id": obj.id, "admitted": d.admitted, "reason": d.reason})
        if d.admitted:
            admitted.append(obj.to_dict())

    # 2) 排序 + Novelty 保底配额(在已准入集合上)
    ranked = rank(admitted, kb, detector_accuracy=None, feasibility=0.5)
    selected = select_with_novelty_quota(ranked, total_slots=args.slots)

    # 3) 审批位①(预算内自动放行三条件; blocked 项照跑决策留档)
    approvals = [approval_position_1(h, kb, gpu_quota_hours=args.gpu_quota_hours).to_dict()
                 for h in admitted]

    # 4) KB 落账: H-06 已在 P1-7 以回归夹具验证(口径如实: 夹具级, 非线上遥测)
    kb_written = []
    if not any(r["hypothesis_id"] == "H-06" for r in kb.all()):
        rid = kb.put(KBRecord(
            defect_id="D-ENV-BJ6000-ED25519-FALSEOK", hypothesis_id="H-06",
            change_id="CHG-P1-7-idle-filter", gate_verdict="pass", status="verified",
            direction="perception.idle_filter",
            realized_gain={"false_alarm_eliminated": 67},
            gpu_hours=0.0, human_minutes=10.0, failure_code="-",
            note="验证载体=回归夹具(67空闲样本+3真掉频); 未在在线遥测上复验, 属夹具级验证"))
        kb_written.append(rid)

    report = {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "pool_size": len(pool_dicts()),
        "admissions": admissions,
        "ranking": [r.to_dict() for r in ranked],
        "selected_with_quota": [r.hypothesis["id"] for r in selected],
        "novelty_bucket": [r.hypothesis["id"] for r in selected if r.quota_bucket == "novelty"],
        "approvals": approvals,
        "kb_rows_total": len(kb.all()),
        "kb_written_this_run": kb_written,
    }
    out = ROOT / "artifacts" / "p2_cognition_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    kb.close()

    print("pool=%d admitted=%d selected=%d(novelty=%d) kb_rows=%d -> %s" % (
        report["pool_size"], len(admitted), len(selected),
        len(report["novelty_bucket"]), report["kb_rows_total"], out))
    for a in admissions:
        print("  %-5s %-9s %s" % (a["id"], "ADMIT" if a["admitted"] else "REJECT", a["reason"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
