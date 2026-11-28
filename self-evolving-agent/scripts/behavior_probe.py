#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""行为层探针 CLI (P1-5): 从既有轨迹源产出 behavior_report.json。

用法示例:
  python scripts/behavior_probe.py \
      --bugfix-db  <workspace>/.trae/shadow-learn.db \
      --channels-dir <workspace>/channels-bot \
      --out artifacts/behavior_report.json

不带参数时自动探测默认路径(ECS/P 盘工作区布局), 找不到的源静默跳过并在报告中留痕。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from selfevo.perception.behavior import (  # noqa: E402
    Trace,
    build_behavior_report,
    from_bugfix_sqlite,
    from_channels_bot_logs,
)


def _safe_resolve(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bugfix-db", default=str(_safe_resolve(ROOT.parents[0] / ".trae" / "shadow-learn.db")))
    ap.add_argument("--channels-dir", default=str(_safe_resolve(ROOT.parents[0] / "channels-bot")))
    ap.add_argument("--out", default=str(ROOT / "artifacts" / "behavior_report.json"))
    args = ap.parse_args(argv)

    traces: list[Trace] = []
    sources = []
    db = Path(args.bugfix_db)
    if db.exists():
        n0 = len(traces)
        traces.extend(from_bugfix_sqlite(db))
        sources.append(f"bugfix:{len(traces) - n0} <- {db}")
    else:
        sources.append(f"bugfix:missing({db})")
    cdir = Path(args.channels_dir)
    if cdir.is_dir():
        n0 = len(traces)
        traces.extend(from_channels_bot_logs(cdir))
        sources.append(f"channels_bot:{len(traces) - n0} <- {cdir}")
    else:
        sources.append(f"channels_bot:missing({cdir})")

    report = build_behavior_report(traces)
    report["sources"] = sources
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("traces=%d fails=%d clusters=%d -> %s" % (
        report["total_traces"], report["fail_traces"],
        len(report["failure_clusters"]), out))
    for s in sources:
        print("  " + s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
