# -*- coding: utf-8 -*-
"""门禁裁决回写闭环 (P3-16, 方案 §九-16 / 误报治理手段③)。

闭环: 门禁/人工裁决 → ① FeedbackLedger(探针 TP/FP, 供排序器 P(success) 先验)
      → ② DefectEventStore(false_positive_history / 状态推进)
      → ③ 训练标签库 JSONL(缺陷有效性预测器的训练标签)
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from selfevo.perception.env_defects import DefectEventStore
from selfevo.perception.false_positive import FeedbackLedger


class GateFeedbackLoop:
    """把「门禁裁决 vs 后验真值」写回三层。verdict 语义:
       tp   门禁/假设判定的缺陷被证实(如门禁拒绝后复现确认)
       fp   判定的缺陷被证伪(门禁拒绝但后续确认是误报/增益不成立)
    """

    def __init__(self, defect_store: DefectEventStore, ledger: FeedbackLedger,
                 labels_path: Path):
        self.store = defect_store
        self.ledger = ledger
        self.labels_path = Path(labels_path)

    def record(self, defect_id: str, detector: str, verdict: str,
               note: str = "") -> dict:
        if verdict not in ("tp", "fp"):
            raise ValueError("verdict must be tp|fp")
        out: dict = {"defect_id": defect_id, "applied": []}
        # ① 探针台账(先验抑制数据源)
        self.ledger.record(detector, verdict)
        out["applied"].append("ledger")
        # ② 缺陷事件: fp 累加误报史; tp 且当前 open → promoted
        events = self.store.load()
        hit = None
        for ev in events:
            if ev.get("defect_id") == defect_id:
                hit = ev
                break
        if hit is not None:
            if verdict == "fp":
                hit["false_positive_history"] = int(hit.get("false_positive_history", 0)) + 1
                out["applied"].append("fp_history+1")
            elif hit.get("status") == "open":
                hit["status"] = "promoted"
                out["applied"].append("status->promoted")
            # WinFsp 卷 rename 残缺: 全量重写由 store._rewrite 的直写兜底覆盖
            self.store._rewrite(events)
        # ③ 训练标签库
        self.labels_path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"defect_id": defect_id, "detector": detector, "label": verdict,
               "note": note, "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "source": "gate_verdict"}
        with self.labels_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out["applied"].append("label")
        out["label"] = rec
        return out

    def detector_accuracy_snapshot(self) -> dict[str, float]:
        """各探针当前准确率快照, 供 ranker.score_one(detector_accuracy=...) 消费。"""
        return {det: self.ledger.accuracy(det) for det in self.ledger.records}
