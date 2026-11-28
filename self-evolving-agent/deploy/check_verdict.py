#!/usr/bin/env python3
"""检查门禁裁决 JSON，供 CI 使用。

用法：
    python deploy/check_verdict.py verdict.json              # 检查最终 decision == promote
    python deploy/check_verdict.py verdict.json G2_full_offline  # 检查指定门禁为 pass

退出码：0 通过，1 不通过。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: check_verdict.py <verdict.json> [gate_id]", file=sys.stderr)
        return 2
    path = Path(sys.argv[1])
    if not path.exists():
        print(f"verdict not found: {path}", file=sys.stderr)
        return 2
    verdict = json.loads(path.read_text(encoding="utf-8"))
    gates = {item.get("gate"): item.get("status") for item in verdict.get("gates", [])}
    if len(sys.argv) >= 3:
        target = sys.argv[2]
        status = gates.get(target)
        print(f"{target}: {status}")
        return 0 if status == "pass" else 1
    decision = verdict.get("decision")
    print(f"decision: {decision}")
    return 0 if decision == "promote" else 1


if __name__ == "__main__":
    raise SystemExit(main())
