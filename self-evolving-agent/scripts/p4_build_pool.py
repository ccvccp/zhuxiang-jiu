#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P4-17 研究项目池构建 (真实数据): 缺陷库(rclone cat) + 三源组池 -> 本地+远端落盘。

用法: python scripts/p4_build_pool.py [--defects-json 路径]
缺陷库默认经 rclone cat 直读远端(遵守卷数据纪律: 不经挂载读改写)。
"""
from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys
from pathlib import Path


def _safe_resolve(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


ROOT = _safe_resolve(Path(__file__).absolute()).parents[1]
sys.path.insert(0, str(ROOT))

from selfevo.cognition.research_pool import build_pool  # noqa: E402

RC = r"C:\mnt\rclone\rclone.exe"
CFG = r"C:\Users\Administrator.IZX9903XDSBI7MZ\AppData\Roaming\rclone\rclone.conf"
REMOTE = "pc:/D:/网站架构设计/self-evolving-agent/artifacts/defect_events.jsonl"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--defects-json", default="")
    args = ap.parse_args(argv)

    if args.defects_json:
        events = [json.loads(l) for l in
                  Path(args.defects_json).read_text(encoding="utf-8").splitlines() if l.strip()]
    else:
        r = subprocess.run([RC, "--config", CFG, "cat", REMOTE], capture_output=True)
        events = [json.loads(l) for l in
                  r.stdout.decode("utf-8").splitlines() if l.strip()]
    print("defect events:", len(events))

    tasks, rejected = build_pool(events)
    pool = {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "size": len(tasks),
        "by_source": {},
        "total_gpu_hours": sum(t.gpu_hours for t in tasks),
        "human_gated": [t.id for t in tasks if t.human_gate],
        "rejected": rejected,
        "tasks": [t.to_dict() for t in tasks],
    }
    for t in tasks:
        pool["by_source"][t.source] = pool["by_source"].get(t.source, 0) + 1

    # 本地权威 + rcat 推远端(卷数据纪律)
    local = Path(r"E:\selfevo") / "research_pool.json"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(json.dumps(pool, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(local, "rb") as f:
        p = subprocess.run([RC, "--config", CFG, "rcat",
                            "pc:/D:/网站架构设计/self-evolving-agent/artifacts/research_pool.json"],
                           stdin=f, capture_output=True)
    print("pool=%d by_source=%s gpu_h=%.1f rejected=%d -> local+remote(rc=%d)" % (
        pool["size"], pool["by_source"], pool["total_gpu_hours"], len(rejected), p.returncode))
    for t in tasks:
        print("  %-6s %-14s %-4s %s" % (t.id, t.source,
                                        ("%.1fh" % t.gpu_hours) if t.gpu_hours else "-", t.title[:44]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
