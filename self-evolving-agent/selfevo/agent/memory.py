"""进化账本：记录每一次感知、预判、设计和验证决策，支撑复盘与审计。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from selfevo.utils import ensure_dir, to_jsonable


@dataclass
class LedgerEntry:
    stage: str
    round_index: int
    payload: dict[str, Any]
    elapsed_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "round": self.round_index,
            "elapsed_s": round(self.elapsed_s, 4),
            "payload": to_jsonable(self.payload),
        }


@dataclass
class EvolutionLedger:
    run_id: str
    entries: list[LedgerEntry] = field(default_factory=list)

    def log(self, stage: str, round_index: int, payload: dict[str, Any], elapsed_s: float = 0.0) -> None:
        self.entries.append(LedgerEntry(stage, round_index, payload, elapsed_s))

    def to_dict(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "entries": [e.to_dict() for e in self.entries]}

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        ensure_dir(p.parent)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return p
