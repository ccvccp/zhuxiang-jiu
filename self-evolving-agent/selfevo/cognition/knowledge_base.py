# -*- coding: utf-8 -*-
"""改进知识库 (P2-9, 方案 §4.3「改进知识库三件事」+ §九-9)。

留存粒度 = 四元组「缺陷 → 假设 → 变更 → 门禁结果」+ 实际兑现增益 + 算力成本 + 失败原因码,
**必须含失败记录**(蓝图: 失败也是知识, 只记成功会让先验系统性偏高)。

范式参照 zhuxiang-jiu bugfix_rules_service 的 SQLite 纪律: 事务写入 + JSONL 镜像留痕;
三件事的强制检索入口: 去重(dedup_check) / 先验(prior_gain) / 迁移(migration_templates)。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

VERIFIED = "verified"          # 门禁通过并兑现
FALSIFIED = "falsified"        # 被否证(含门禁拒绝)
INCONCLUSIVE = "inconclusive"  # 无结论/中断
FAILURE_CODES = ("-", "BUDGET_BREACH", "REDLINE_REGRESSION", "REPRO_FAIL",
                 "STAT_INSIGNIFICANT", "ENV_BROKEN", "HUMAN_ABORT")


@dataclass
class KBRecord:
    defect_id: str
    hypothesis_id: str
    change_id: str
    gate_verdict: str            # pass | fail | not_run
    status: str                  # verified | falsified | inconclusive
    direction: str               # 同方向聚合键, 如 "inference.prefix_caching"
    realized_gain: dict = field(default_factory=dict)   # {metric: 实测增益}
    gpu_hours: float = 0.0
    human_minutes: float = 0.0
    failure_code: str = "-"      # FALSIFIED/INCONCLUSIVE 必填非'-'
    note: str = ""
    created_at: str = ""

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.status in (FALSIFIED, INCONCLUSIVE) and self.failure_code == "-":
            raise ValueError("失败/无结论记录必须带 failure_code(蓝图: 失败原因码含失败)")
        if self.failure_code not in FAILURE_CODES:
            raise ValueError("未知 failure_code: %s" % self.failure_code)
        # 约定: realized_gain 一律记「改善幅度」(正数=更好; 下降型指标如 TTFT 取绝对改善量)。
        # 负值会让 prior_gain 后验均值反向污染排序分数, 入库即拒。
        for k, v in (self.realized_gain or {}).items():
            if not isinstance(v, (int, float)) or float(v) <= 0:
                raise ValueError("realized_gain.%s=%r 非法: 增益必须记改善幅度(正数)" % (k, v))


class KnowledgeBase:
    """SQLite 主存 + JSONL 镜像(原始留痕, 对齐双通道纪律)。"""

    def __init__(self, db_path: Path, mirror_path: Path | None = None):
        self.db_path = Path(db_path)
        self.mirror_path = Path(mirror_path) if mirror_path else None
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("""CREATE TABLE IF NOT EXISTS kb_records(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            defect_id TEXT NOT NULL, hypothesis_id TEXT NOT NULL, change_id TEXT NOT NULL,
            gate_verdict TEXT NOT NULL, status TEXT NOT NULL, direction TEXT NOT NULL,
            realized_gain_json TEXT NOT NULL DEFAULT '{}',
            gpu_hours REAL NOT NULL DEFAULT 0, human_minutes REAL NOT NULL DEFAULT 0,
            failure_code TEXT NOT NULL DEFAULT '-', note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL)""")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_kb_direction ON kb_records(direction)")
        self._conn.commit()

    # ---------------------------------------------------------------- 写
    def put(self, rec: KBRecord) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO kb_records(defect_id,hypothesis_id,change_id,gate_verdict,status,"
                "direction,realized_gain_json,gpu_hours,human_minutes,failure_code,note,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (rec.defect_id, rec.hypothesis_id, rec.change_id, rec.gate_verdict, rec.status,
                 rec.direction, json.dumps(rec.realized_gain, ensure_ascii=False),
                 rec.gpu_hours, rec.human_minutes, rec.failure_code, rec.note, rec.created_at))
            self._conn.commit()
            if self.mirror_path is not None:
                self.mirror_path.parent.mkdir(parents=True, exist_ok=True)
                with self.mirror_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
            return int(cur.lastrowid)

    # ---------------------------------------------------------------- 读
    def all(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT defect_id,hypothesis_id,change_id,gate_verdict,status,direction,"
            "realized_gain_json,gpu_hours,human_minutes,failure_code,note,created_at "
            "FROM kb_records ORDER BY id").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def query(self, direction: str) -> list[dict]:
        return [r for r in self.all() if r["direction"] == direction]

    @staticmethod
    def _row_to_dict(r) -> dict:
        return {"defect_id": r[0], "hypothesis_id": r[1], "change_id": r[2],
                "gate_verdict": r[3], "status": r[4], "direction": r[5],
                "realized_gain": json.loads(r[6]), "gpu_hours": r[7],
                "human_minutes": r[8], "failure_code": r[9], "note": r[10],
                "created_at": r[11]}

    # ---------------------------------------------------------------- 三件事
    def dedup_check(self, direction: str) -> dict:
        """去重: 同方向已被否证的记录数。≥1 时重提必须附差异声明(准入闸门消费)。"""
        falsified = [r for r in self.query(direction) if r["status"] == FALSIFIED]
        return {"direction": direction, "falsified_count": len(falsified),
                "requires_difference_statement": bool(falsified)}

    def prior_gain(self, direction: str, default: float = 0.03) -> dict:
        """先验: 同方向历史兑现增益后验均值; 无历史给保守默认并如实标注。

        新方向(全库无任何记录)按蓝图用「历史中位数的 0.6 倍」; 全库为空时用 default。
        """
        recs = self.all()
        if not recs:
            return {"e_gain": default, "n": 0, "basis": "empty_kb_default"}
        def _gains(rows):
            out = []
            for r in rows:
                for v in (r.get("realized_gain") or {}).values():
                    try:
                        out.append(float(v))
                    except (TypeError, ValueError):
                        pass
            return out
        same = _gains([r for r in recs if r["direction"] == direction])
        if same:
            return {"e_gain": round(sum(same) / len(same), 4), "n": len(same),
                    "basis": "same_direction_mean"}
        all_g = _gains(recs)
        if not all_g:
            return {"e_gain": default, "n": 0, "basis": "no_gain_values"}
        med = sorted(all_g)[len(all_g) // 2]
        return {"e_gain": round(med * 0.6, 4), "n": 0, "basis": "new_direction_conservative_0.6x_median"}

    def migration_templates(self, direction: str) -> list[dict]:
        """迁移: 同方向已验证记录作为候选模板(仅 verified)。"""
        return [r for r in self.query(direction) if r["status"] == VERIFIED]

    def has_redline_regression(self, direction: str) -> bool:
        """审批位①条件③: 同方向历史是否存在红线退化记录。"""
        return any(r["failure_code"] == "REDLINE_REGRESSION" for r in self.query(direction))

    def close(self) -> None:
        self._conn.close()
