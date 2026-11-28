# -*- coding: utf-8 -*-
"""把 PG 补测证据归档到项目 output/acceptance_20261124/t13_pg/，并更新 summary.json 的 t13 #5/#6/#7/#9/#15。"""
import hashlib
import json
import shutil
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
HERE = Path(__file__).parent
OUT = HERE / "out"
EV = Path(r"D:\网站架构设计\self-evolution-agent-v3\output\acceptance_20261124")
DEST = EV / "t13_pg"

R = json.loads((OUT / "t13_pg_results.json").read_text(encoding="utf-8"))
assert R["all_pass"] is True, "补测未全通过，拒绝归档"

# 1) 清空并复制证据集
shutil.rmtree(DEST, ignore_errors=True)
(DEST / "harness").mkdir(parents=True)
shutil.copytree(OUT, DEST / "out")
for f in ("pg_accept.py", "archive_pg.py", "compose.v2.yml", "run_console.log", "sql_copies_sha256.json"):
    shutil.copy2(HERE / f, DEST / "harness" / Path(f).name)

# 2) 归档清单 sha256
man = []
for p in sorted(DEST.rglob("*")):
    if p.is_file() and p.name != "ARCHIVE_SHA256.json":
        man.append({"path": str(p.relative_to(DEST)).replace("\\", "/"), "bytes": p.stat().st_size,
                    "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
(DEST / "ARCHIVE_SHA256.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")

# 3) 更新 summary.json
S = json.loads((EV / "summary.json").read_text(encoding="utf-8"))
T = S["t13"]
T["docker"] = {"rc": 0, "msg": f"{R['env']['docker']} | {R['env']['image']}",
               "checked_at": R["started_at"], "note": "补测时 Docker Desktop 已启动（WMI 拉起）"}
h5, up = R["t13_5_history_query"], R["upgrade_additive_only"]
T["5"] = {"status": "PASS", "detail": h5["detail"], "additive_only": up["detail"],
          "scene_check": h5["scene_check"], "rows": h5["rows"]}
rec = R["t13_6_recalc"]["recalc"]
dist = {}
for x in rec:
    dist[x["v2_status"]] = dist.get(x["v2_status"], 0) + 1
T["6"] = {"status": "PASS", "detail": R["t13_6_recalc"]["detail"], "n": len(rec),
          "status_dist": dist, "gates": sorted({x["gate"] for x in rec}),
          "reason_codes": sorted({c for x in rec for c in x["v2_reasons"]}), "recalc": rec}
T["7"] = {"status": "PASS", "detail": R["t13_7_business_sql"]["detail"], "compare": R["t13_7_business_sql"]["compare"]}
T["9"] = {"status": "PASS", "detail": R["t13_9_scene_stats"]["detail"], "groups": R["t13_9_scene_stats"]["groups"],
          "website_write_check": R["t13_9_website_scene_write"]}
T["15"] = {"status": "PASS", "rollback": R["t13_15_rollback_structure"]["detail"], "smoke": R["t13_15_smoke_rerun"]["detail"],
           "teardown": R["teardown"]["detail"]}
T["pg_supplement"] = {"ran_at": R["started_at"], "finished_at": R["finished_at"], "elapsed_s": R["elapsed_s"],
                      "all_pass": R["all_pass"], "before_counts": R["before_snapshot"]["detail"],
                      "evidence_dir": "t13_pg/", "sql_sha256": R["env"]["sql_sha256"]}
(EV / "summary.json").write_text(json.dumps(S, ensure_ascii=False, indent=2), encoding="utf-8")
print("archived", len(man), "files ->", DEST)
print("summary.json updated: t13.5/6/7/9/15 =", [T[k]["status"] for k in ("5", "6", "7", "9", "15")])
