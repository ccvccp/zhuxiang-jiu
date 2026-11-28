# -*- coding: utf-8 -*-
"""
表13 PG 兼容性补测编排器：#5 #6 #7 #9 #15
流程：V2 基线建库 → 种子 V2 数据 + 10+ 条 V2 裁决 → 升级前快照 → 执行 upgrade_v2_to_v3.sql
      → #5 历史数据字段完整 → #7 业务 SQL 结果集不变 → #9 scene 分组统计一致 → #6 V3 重算一致
      → 执行 rollback_v3_to_v2.sql → 结构还原 + 数据往返一致 → 重跑 ci_smoke_v3.ps1 → 清理
所有子进程 stdout/stderr/rc 落盘到 out/，结论汇总到 out/t13_pg_results.json
"""
import copy
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJ = Path(r"D:\网站架构设计\self-evolution-agent-v3")
ENG = PROJ / "engine" / "gate_engine_v2.py"
CFG = PROJ / "config" / "acceptance_gate_config_v2.yaml"
OVL = PROJ / "config" / "website_overlay_v3.yaml"
FIX = PROJ / "fixtures" / "ai_model"
DBINIT = HERE / "db_init"
OUT = HERE / "out"
shutil.rmtree(OUT, ignore_errors=True)  # 每轮清空，保证证据集来自同一次运行
OUT.mkdir(exist_ok=True)
CTR = "gatepg-store"
PJ = "gatepg"
COMPOSE = HERE / "compose.v2.yml"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
T0 = time.time()
RESULTS = {"started_at": datetime.now().isoformat(timespec="seconds"), "steps": []}


def log(msg):
    print(f"[{time.time() - T0:7.1f}s] {msg}", flush=True)


def run(args, timeout=600):
    r = subprocess.run(args, capture_output=True, timeout=timeout, env=ENV)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def save(name, rc, so, se):
    (OUT / f"{name}.stdout.txt").write_text(so, encoding="utf-8")
    (OUT / f"{name}.stderr.txt").write_text(se, encoding="utf-8")
    RESULTS["steps"].append({"step": name, "rc": rc, "stdout_lines": so.count("\n")})
    return rc


def step(name, ok, detail, **extra):
    RESULTS[name] = dict(ok=bool(ok), detail=detail, **extra)
    log(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")


def psql_file(name, path, csv=False, quiet=False, tuples=False):
    dst = f"/tmp/{name}.sql"
    rc, so, se = run(["docker", "cp", str(path), f"{CTR}:{dst}"])
    if rc != 0:
        raise RuntimeError(f"docker cp failed: {se}")
    args = ["docker", "exec", "-e", "PGCLIENTENCODING=UTF8", CTR, "psql", "-U", "gate", "-d", "gate",
            "-X", "-v", "ON_ERROR_STOP=1"]
    if quiet:
        args.append("-q")
    if tuples:
        args += ["-A", "-t"]
    if csv:
        args.append("--csv")
    args += ["-f", dst]
    rc, so, se = run(args)
    save(name, rc, so, se)
    return rc, so, se


def psql_sql(name, sql, csv=False, quiet=False, tuples=False):
    p = OUT / f"{name}.input.sql"
    p.write_text(sql, encoding="utf-8")
    return psql_file(name, p, csv=csv, quiet=quiet, tuples=tuples)


def scalar(sql, name):
    rc, so, se = psql_sql(name, sql, quiet=True, tuples=True)
    if rc != 0:
        raise RuntimeError(f"query failed {name}: {se}")
    return so.strip()


# ---------------------------------------------------------------- 0. 环境取证
rc, so, se = run(["docker", "version", "--format", "client={{.Client.Version}} server={{.Server.Version}} os={{.Server.Os}}/{{.Server.Arch}}"])
save("t13_pg_00_docker_version", rc, so, se)
dv = so.strip()
rc, dig, _ = run(["docker", "image", "inspect", "postgres:15-alpine", "--format", "{{index .RepoDigests 0}} {{.Id}}"])
image_id = dig.strip()
log(f"docker: {dv} | image: {image_id}")
RESULTS["env"] = {"docker": dv, "image": image_id,
                  "sql_sha256": json.loads((HERE / "sql_copies_sha256.json").read_text(encoding="utf-8-sig"))}

# ---------------------------------------------------------------- 1. V2 基线建库（重跑幂等：先清掉上一次残留）
run(["docker", "compose", "-p", PJ, "-f", str(COMPOSE), "down", "-v", "--remove-orphans"])
rc, so, se = run(["docker", "compose", "-p", PJ, "-f", str(COMPOSE), "up", "-d", "store"])
save("t13_pg_00_compose_up", rc, so, se)
if rc != 0:
    step("compose_up", False, se.strip()[-300:])
    (OUT / "t13_pg_results.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.exit(2)
healthy = False
for _ in range(60):
    rc, so, se = run(["docker", "inspect", "--format", "{{.State.Health.Status}}", CTR])
    if so.strip() == "healthy":
        healthy = True
        break
    time.sleep(2)
time.sleep(2)  # init 脚本完成后再稳定 2s
ver = scalar("select string_agg(version, ',' order by version) from gate.schema_version;", "t13_pg_01_schema_version_v2")
log(f"container healthy={healthy}; schema_version={ver}")
step("compose_up", healthy and ver == "2.0", f"healthy={healthy}, schema_version={ver}")

# ---------------------------------------------------------------- 2. 历史数据：7 个确定性派生 manifest + 3 个原始夹具
base = json.loads((FIX / "manifest_g2.json").read_text(encoding="utf-8"))
MAN_DIR = OUT / "manifests_hist"
MAN_DIR.mkdir(exist_ok=True)


def shift(m, key, d):
    b = m["metrics"][key]["baseline"]
    m["metrics"][key]["candidate"] = [round(x + d, 4) for x in b]


def scale(m, key, f):
    b = m["metrics"][key]["baseline"]
    m["metrics"][key]["candidate"] = [round(x * f, 4) for x in b]


def mk(idx, mut, note):
    m = copy.deepcopy(base)
    cs = m["change_spec"]
    cs["change_spec_id"] = f"CS-AI-2026-H{idx:02d}"
    cs["hypothesis_id"] = f"H-AI-2026-H{idx:02d}"
    cs["diff_uri"] = f"diff/infer_kernel_hist_{idx:02d}.patch"
    mut(m)
    p = MAN_DIR / f"manifest_hist_{idx:02d}.json"
    p.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"tag": f"hist_{idx:02d}", "path": p, "gate": "G2_full_offline", "note": note}


ORIG = {"fix_g1_pass": FIX / "manifest_g1_pass.json", "fix_g2": FIX / "manifest_g2.json", "fix_g2_breach": FIX / "manifest_g2_guardrail_breach.json"}
RUNS = [  # 10 条 G2_full_offline 历史裁决（2 原始夹具 + 8 确定性派生）
    {"tag": "fix_g2", "path": ORIG["fix_g2"], "gate": "G2_full_offline", "note": "原始夹具 G2"},
    {"tag": "fix_g2_breach", "path": ORIG["fix_g2_breach"], "gate": "G2_full_offline", "note": "原始夹具 显存越带"},
    mk(1, lambda m: (shift(m, "decode_pct", 8.0), shift(m, "ttft_pct", -8.0)), "decode +8 / ttft -8"),
    mk(2, lambda m: (shift(m, "decode_pct", 1.0), shift(m, "ttft_pct", -1.0)), "decode +1 / ttft -1（低于效应下限）"),
    mk(3, lambda m: shift(m, "pass_at_1", 0.003), "pass@1 +0.003（低于效应下限）"),
    mk(4, lambda m: scale(m, "memory_peak", 1.2), "显存峰值 ×1.2（门槛越带）"),
    mk(5, lambda m: scale(m, "error_rate", 1.5), "错误率 ×1.5（门槛越带）"),
    mk(6, lambda m: (shift(m, "decode_pct", 5.0), shift(m, "ttft_pct", -5.0), shift(m, "pass_at_1", 0.015)), "decode +5 / ttft -5 / pass@1 +0.015"),
    mk(7, lambda m: (m["change_spec"].__setitem__("change_type", "architecture"), shift(m, "decode_pct", 6.0), shift(m, "pass_at_1", 0.012)), "architecture 类型 decode +6"),
    mk(8, lambda m: (m["change_spec"].__setitem__("change_type", "hyperparam"), shift(m, "decode_pct", 4.0), shift(m, "ttft_pct", -4.0), shift(m, "pass_at_1", 0.011)), "hyperparam 类型 decode +4"),
]
# 额外 3 条 G1_proxy 裁决（原始夹具；G1 夹具不含 G2 所需指标，仅走 G1），使 gate 字段有分布
for tag in ("fix_g1_pass", "fix_g2", "fix_g2_breach"):
    RUNS.append({"tag": f"{tag}_G1", "path": ORIG[tag], "gate": "G1_proxy", "note": "原始夹具 G1_proxy"})
(OUT / "t13_pg_manifests_hist_index.json").write_text(
    json.dumps([{k: (str(v) if isinstance(v, Path) else v) for k, v in r.items()} for r in RUNS], ensure_ascii=False, indent=2), encoding="utf-8")


def engine(ver_dir, run_item, overlay):
    ver_dir.mkdir(exist_ok=True)
    outp = ver_dir / f"verdict_{run_item['tag']}.json"
    args = [sys.executable, str(ENG), "--config", str(CFG), "--manifest", str(run_item["path"]), "--gate", run_item["gate"], "--out", str(outp)]
    if overlay:
        args += ["--overlay", str(OVL)]
    rc, so, se = run(args)
    save(f"t13_pg_{'6_v3' if overlay else '2_v2'}_{run_item['tag']}", rc, so, se)
    v = json.loads(outp.read_text(encoding="utf-8"))
    return rc, v


V2 = {}
for r in RUNS:
    rc, v = engine(OUT / "v2", r, overlay=False)
    V2[r["tag"]] = v
    log(f"V2 {r['tag']:16s} {r['gate']:16s} status={v['status']:6s} rc={rc} reasons={v['reasons']}")
step("v2_verdicts_generated", len(V2) == 13 and all(v["status"] != "ERROR" for v in V2.values()),
     f"V2 引擎产出 {len(V2)} 条裁决，状态分布={ {s: sum(1 for v in V2.values() if v['status'] == s) for s in set(v['status'] for v in V2.values())} }")

# ---------------------------------------------------------------- 3. 种子 V2 数据（SQL 由裁决 JSON 生成）
def q(s):
    return "'" + str(s).replace("'", "''") + "'"


def dj(obj):
    return "$j$" + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "$j$::jsonb"


def arr(items):
    return "'{" + ",".join('"' + str(t).replace("\\", "\\\\").replace('"', '\\"') + '"' for t in items) + "}'"


DEFECTS = [  # (event_id, model_id, defect_type, severity, source)
    ("DE-AI-2026-001", "llm-72b-instruct", "推理延迟劣化", 0.8200, "offline_eval"),
    ("DE-AI-2026-002", "llm-72b-instruct", "显存峰值超限", 0.9100, "gpu_monitor"),
    ("DE-AI-2026-003", "llm-72b-instruct", "pass@1 回退", 0.7600, "offline_eval"),
    ("DE-AI-2026-004", "llm-72b-instruct", "输出越界率上升", 0.4500, "safety_scan"),
    ("DE-AI-2026-005", "llm-72b-instruct", "运行时错误率抬升", 0.6300, "sre_alert"),
    ("DE-AI-2026-006", "embed-v3-large", "吞吐下降", 0.5500, "load_test"),
    ("DE-AI-2026-007", "embed-v3-large", "首token延迟抖动", 0.4000, "apm_trace"),
    ("DE-AI-2026-008", "rerank-bge-m3", "pass@1 回退", 0.3300, "offline_eval"),
    ("DE-AI-2026-009", "rerank-bge-m3", "训练吞吐下降", 0.2700, "load_test"),
    ("DE-AI-2026-010", "llm-7b-chat", "输出越界率上升", 0.6100, "safety_scan"),
    ("DE-AI-2026-011", "llm-7b-chat", "推理延迟劣化", 0.5200, "offline_eval"),
    ("DE-AI-2026-012", "llm-7b-chat", "显存峰值超限", 0.3800, "gpu_monitor"),
    ("DE-AI-2026-013", "asr-whisper-v3", "首token延迟抖动", 0.2900, "apm_trace"),
    ("DE-AI-2026-014", "asr-whisper-v3", "运行时错误率抬升", 0.2100, "sre_alert"),
]
# 每条裁决对应一个 change_spec / hypothesis；原始夹具沿用 manifest 自带 id，派生件用 H01..H07
spec_order, _seen = [], set()  # 按 change_spec_id 对全部 RUNS 去重（含仅走 G1 的 fix_g1_pass）
for _r in RUNS:
    _csid = json.loads(Path(_r["path"]).read_text(encoding="utf-8"))["change_spec"]["change_spec_id"]
    if _csid not in _seen:
        _seen.add(_csid)
        spec_order.append(_r["tag"])
spec_by_cs = {}
lines = ["BEGIN;"]
for i, (eid, mid, dtype, sev, src) in enumerate(DEFECTS):
    ts = f"2026-11-{10 + i:02d}T{8 + i % 12:02d}:00:00+08:00"
    ev = dj({"source": src, "bench": "ai_model_bench_v2.0", "snapshot": "snap-ai-20261124-001", "note": "V2.0 时期历史缺陷"})
    lines.append(f"INSERT INTO gate.defect_event(event_id,model_id,defect_type,severity_score,evidence,detected_at) VALUES ({q(eid)},{q(mid)},{q(dtype)},{sev},{ev},{q(ts)}) ON CONFLICT (event_id) DO NOTHING;")
for i, tag in enumerate(spec_order):
    m = json.loads(next(r for r in RUNS if r["tag"] == tag)["path"].read_text(encoding="utf-8"))
    cs = m["change_spec"]
    de = DEFECTS[i % len(DEFECTS)][0]
    spec_by_cs[cs["change_spec_id"]] = tag
    lines.append(
        f"INSERT INTO gate.hypothesis(hypothesis_id,defect_event_id,change_type,direction,rationale,status,created_at) VALUES "
        f"({q(cs['hypothesis_id'])},{q(de)},{q(cs['change_type'])},'improve',{q('V2.0 历史假设：针对 ' + DEFECTS[i % len(DEFECTS)][2] + ' 的 ' + cs['change_type'] + ' 优化')},'verdicted','2026-11-21T09:00:00+08:00') ON CONFLICT (hypothesis_id) DO NOTHING;")
    lines.append(
        f"INSERT INTO gate.change_spec(change_spec_id,hypothesis_id,change_type,targets,diff_uri,experiment_plan,pass_criteria,rollback_target,created_at) VALUES "
        f"({q(cs['change_spec_id'])},{q(cs['hypothesis_id'])},{q(cs['change_type'])},{arr(cs['targets'])},{q(cs['diff_uri'])},{dj(cs['experiment_plan'])},{arr(cs['pass_criteria'])},{q(cs['rollback_target'])},'2026-11-21T09:30:00+08:00') ON CONFLICT (change_spec_id) DO NOTHING;")
for tag, v in V2.items():
    lines.append(
        f"INSERT INTO gate.gate_verdict(verdict_id,change_spec_id,gate,status,reasons,metrics,threshold_snapshot,config_hash,exit_code,created_at) VALUES "
        f"({q(v['verdict_id'])},{q(v['change_spec_id'])},{q(v['gate'])},{q(v['status'])},{dj(v['reasons'])},{dj(v['metrics'])},{dj(v['threshold_snapshot'])},{q(v['audit']['config_sha256'])},{int(v['exit_code'])},'2026-11-22T10:00:00+08:00') ON CONFLICT (verdict_id) DO NOTHING;")
    lines.append(
        f"INSERT INTO gate.audit_log(verdict_id,action,actor,payload_hash,created_at) VALUES ({q(v['verdict_id'])},'verdict_recorded','gate_engine_v2',{q(v['audit']['manifest_sha256'])},'2026-11-22T10:00:00+08:00');")
lines.append("COMMIT;")
seed = OUT / "t13_pg_seed_v2.sql"
seed.write_text("\n".join(lines) + "\n", encoding="utf-8")
rc, so, se = psql_file("t13_pg_03_seed_v2", seed, quiet=True)
step("seed_v2", rc == 0, f"种子 SQL rc={rc}; {se.strip()[-200:] if rc else 'ok'}")

# ---------------------------------------------------------------- 4. 业务 SQL 与结构快照（升级前）
BIZ = {
    "B1": "SELECT event_id, model_id, defect_type, severity_score, evidence, detected_at FROM gate.defect_event ORDER BY event_id;",
    "B2": "SELECT hypothesis_id, defect_event_id, change_type::text, direction, rationale, status, created_at FROM gate.hypothesis ORDER BY hypothesis_id;",
    "B3": "SELECT change_spec_id, hypothesis_id, change_type::text, targets, diff_uri, experiment_plan, pass_criteria, rollback_target, created_at FROM gate.change_spec ORDER BY change_spec_id;",
    "B4": "SELECT verdict_id, change_spec_id, gate, status, reasons, metrics, threshold_snapshot, config_hash, exit_code, created_at FROM gate.gate_verdict ORDER BY verdict_id;",
    "B5": "SELECT model_id, count(*) AS defects, round(avg(severity_score),4) AS avg_sev, max(severity_score) AS max_sev FROM gate.defect_event GROUP BY model_id ORDER BY model_id;",
    "B6": "SELECT h.change_type::text AS change_type, v.gate, v.status, count(*) AS n FROM gate.gate_verdict v JOIN gate.change_spec c ON c.change_spec_id = v.change_spec_id JOIN gate.hypothesis h ON h.hypothesis_id = c.hypothesis_id GROUP BY 1,2,3 ORDER BY 1,2,3;",
    "B7": "SELECT a.audit_id, a.verdict_id, a.action, a.actor, a.payload_hash, a.created_at FROM gate.audit_log a ORDER BY a.audit_id;",
}
COUNTS = "SELECT 'defect_event' t, count(*) FROM gate.defect_event UNION ALL SELECT 'hypothesis', count(*) FROM gate.hypothesis UNION ALL SELECT 'change_spec', count(*) FROM gate.change_spec UNION ALL SELECT 'gate_verdict', count(*) FROM gate.gate_verdict UNION ALL SELECT 'audit_log', count(*) FROM gate.audit_log UNION ALL SELECT 'threshold_overlay', count(*) FROM gate.threshold_overlay ORDER BY 1;"
SCHEMA = {
    "tables": "SELECT table_name FROM information_schema.tables WHERE table_schema='gate' ORDER BY 1;",
    "columns": "SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_schema='gate' ORDER BY table_name, ordinal_position;",
    "enum": "SELECT t.typname, e.enumlabel, e.enumsortorder FROM pg_type t JOIN pg_enum e ON e.enumtypid=t.oid JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname='gate' ORDER BY 1,3;",
    "indexes": "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname='gate' ORDER BY 2;",
    "constraints": "SELECT conrelid::regclass::text AS tbl, conname, pg_get_constraintdef(oid) AS def FROM pg_constraint WHERE connamespace='gate'::regnamespace ORDER BY 1,2;",
}


def snapshot(prefix):
    rc, so, se = psql_sql(f"t13_pg_{prefix}_counts", COUNTS, csv=True, quiet=True)
    counts = {row.split(",")[0]: int(row.split(",")[1]) for row in so.strip().splitlines()[1:]}
    biz = {}
    for k, s in BIZ.items():
        rc, so, se = psql_sql(f"t13_pg_{prefix}_{k}", s, csv=True, quiet=True)
        biz[k] = (rc, so)
    sch = {}
    for k, s in SCHEMA.items():
        rc, so, se = psql_sql(f"t13_pg_{prefix}_schema_{k}", s, csv=True, quiet=True)
        sch[k] = so
    return counts, biz, sch


before_counts, before_biz, before_schema = snapshot("4_before")
log(f"before counts={before_counts}")
step("before_snapshot", all(rc == 0 for rc, _ in before_biz.values()) and before_counts["gate_verdict"] == 13,
     f"升级前行数={before_counts}")

# ---------------------------------------------------------------- 5. 执行升级脚本
rc, so, se = psql_file("t13_pg_5_upgrade", DBINIT / "20-upgrade_v3.sql")
tags = [ln.strip() for ln in so.splitlines() if ln.strip()]
need = ["ALTER TYPE", "ALTER TABLE", "CREATE TABLE", "COMMENT", "INSERT 0 1", "COMMIT"]
missing = [n for n in need if not any(t.startswith(n) for t in tags)]
ver3 = scalar("select string_agg(version, ',' order by version) from gate.schema_version;", "t13_pg_5_schema_version_v3")
step("upgrade_script", rc == 0 and not missing and ver3 == "2.0,3.0",
     f"rc={rc} 命令标签={tags} 缺失={missing} schema_version={ver3}")

# ---------------------------------------------------------------- 6. #5 升级后查询历史缺陷与裁决：字段完整、无报错
scene_null = {}
for t in ("defect_event", "hypothesis", "change_spec", "gate_verdict", "threshold_overlay"):
    v = scalar(f"select count(*)||'|'||count(*) filter (where scene is null)||'|'||count(*) filter (where scene<>'ai_model') from gate.{t};", f"t13_pg_5_scene_check_{t}")
    scene_null[t] = v
log(f"scene check total|null|non-ai_model: {scene_null}")
after_counts, after_biz_v3, after_schema = snapshot("6_after")
Q5_D = "SELECT event_id, model_id, defect_type, severity_score, evidence->>'source' AS src, detected_at, scene, site_id, page_path, interface_path FROM gate.defect_event ORDER BY event_id;"
Q5_V = "SELECT verdict_id, change_spec_id, gate, status, exit_code, config_hash, reasons->0 AS r0, jsonb_typeof(metrics) AS mt, jsonb_typeof(threshold_snapshot) AS tt, scene FROM gate.gate_verdict ORDER BY verdict_id;"
Q5_STAR_D = "SELECT * FROM gate.defect_event ORDER BY event_id;"
Q5_STAR_V = "SELECT * FROM gate.gate_verdict ORDER BY verdict_id;"
rcD, soD, seD = psql_sql("t13_pg_5_defect_new_fields", Q5_D, csv=True, quiet=True)
rcV, soV, seV = psql_sql("t13_pg_5_verdict_new_fields", Q5_V, csv=True, quiet=True)
rcSD, soSD, seSD = psql_sql("t13_pg_5_defect_select_star", Q5_STAR_D, csv=True, quiet=True)
rcSV, soSV, seSV = psql_sql("t13_pg_5_verdict_select_star", Q5_STAR_V, csv=True, quiet=True)
hdrD = soD.splitlines()[0] if soD else ""
hdrV = soV.splitlines()[0] if soV else ""
hdrSD = soSD.splitlines()[0] if soSD else ""
hdrSV = soSV.splitlines()[0] if soSV else ""
rowsD = len(soD.strip().splitlines()) - 1
rowsV = len(soV.strip().splitlines()) - 1
nn = scalar("select (select count(*) from gate.defect_event where event_id is null or model_id is null or defect_type is null or severity_score is null or evidence is null or evidence='{}'::jsonb or detected_at is null) + (select count(*) from gate.hypothesis where hypothesis_id is null or defect_event_id is null or change_type is null or direction is null or rationale is null or status is null) + (select count(*) from gate.change_spec where change_spec_id is null or hypothesis_id is null or change_type is null or diff_uri is null or rollback_target is null) + (select count(*) from gate.gate_verdict where verdict_id is null or change_spec_id is null or gate is null or status is null or config_hash is null or exit_code is null or reasons is null or (status='REJECT' and reasons='[]'::jsonb) or metrics='{}'::jsonb or threshold_snapshot='{}'::jsonb);", "t13_pg_5_notnull_integrity")
ok5 = (all(x.split("|")[1] == "0" and x.split("|")[2] == "0" for x in scene_null.values())
       and rcD == rcV == rcSD == rcSV == 0 and nn == "0" and rowsD == before_counts["defect_event"] and rowsV == before_counts["gate_verdict"]
       and hdrD.split(",")[-4:] == ["scene", "site_id", "page_path", "interface_path"] and hdrV.endswith(",scene")
       and all(f",{c}" in hdrSD for c in ("scene", "site_id", "page_path", "interface_path")) and hdrSV.endswith(",scene"))
step("t13_5_history_query", ok5,
     f"5 表 scene 空/非 ai_model 计数全 0；显式新字段查询与 SELECT * 均 rc=0；行数 {rowsD}/{rowsV}；NOT NULL/内容完整性缺口={nn}；SELECT * 表头含新列",
     scene_check=scene_null, rows={"defect_event": rowsD, "gate_verdict": rowsV}, select_star_header_defect=hdrSD, select_star_header_verdict=hdrSV)

# 结构差异：只增不改
col_before = {tuple(r) for r in csv.reader(io.StringIO(before_schema["columns"])) if r}
col_after = {tuple(r) for r in csv.reader(io.StringIO(after_schema["columns"])) if r}
added_cols = sorted(col_after - col_before)
removed_cols = sorted(col_before - col_after)
exp_added = sorted([
    ("defect_event", "scene", "text", "NO", "'ai_model'::text"), ("defect_event", "site_id", "text", "YES", ""),
    ("defect_event", "page_path", "text", "YES", ""), ("defect_event", "interface_path", "text", "YES", ""),
    ("hypothesis", "scene", "text", "NO", "'ai_model'::text"), ("hypothesis", "optimization_domain", "text", "YES", ""),
    ("change_spec", "scene", "text", "NO", "'ai_model'::text"), ("gate_verdict", "scene", "text", "NO", "'ai_model'::text"),
    ("threshold_overlay", "scene", "text", "NO", "'ai_model'::text"),
])
enum_before = [l.split(",")[1] for l in before_schema["enum"].strip().splitlines()[1:]]
enum_after = [l.split(",")[1] for l in after_schema["enum"].strip().splitlines()[1:]]
tbl_before = before_schema["tables"].strip().splitlines()[1:]
tbl_after = after_schema["tables"].strip().splitlines()[1:]
added_cols_on_existing = sorted(c for c in added_cols if c[0] in tbl_before)
idx_b = before_schema["indexes"].splitlines()
idx_a = [l for l in after_schema["indexes"].splitlines() if not l.startswith("website_optimization_kb,")]
con_b = before_schema["constraints"].splitlines()
con_a = [l for l in after_schema["constraints"].splitlines() if not l.startswith("website_optimization_kb,")]
step("upgrade_additive_only", not removed_cols and added_cols_on_existing == exp_added and enum_before == enum_after[:len(enum_before)] and set(tbl_after) - set(tbl_before) == {"website_optimization_kb"}
     and idx_a == idx_b and con_a == con_b,
     f"原有表新增列={len(added_cols_on_existing)} 移除列={removed_cols} 枚举 {len(enum_before)}→{len(enum_after)} 新表={sorted(set(tbl_after) - set(tbl_before))}（其自有列/主键不计入比对） 原有索引/约束不变={idx_a == idx_b and con_a == con_b}",
     added_columns=added_cols_on_existing, enum_added=enum_after[len(enum_before):], new_table_columns=sorted(c[1] for c in added_cols if c[0] == "website_optimization_kb"))

# ---------------------------------------------------------------- 7. #7 原有业务 SQL 结果集不变
cmp7 = {}
for k in BIZ:
    rc_a, so_a = after_biz_v3[k]
    rc_b, so_b = before_biz[k]
    cmp7[k] = {"rc": rc_a, "identical": so_a == so_b, "rows": len(so_a.strip().splitlines()) - 1}
ok7 = all(v["rc"] == 0 and v["identical"] for v in cmp7.values()) and after_counts == before_counts
step("t13_7_business_sql", ok7, f"7 条原有业务 SQL 结果集 CSV 字节级一致：{ {k: v['identical'] for k, v in cmp7.items()} }; 行数一致={after_counts == before_counts}", compare=cmp7, counts_after=after_counts)

# ---------------------------------------------------------------- 8. #9 按 scene 分组统计与升级前一致
Q9 = "SELECT 'defect_event' AS tbl, scene, count(*) AS n FROM gate.defect_event GROUP BY scene UNION ALL SELECT 'hypothesis', scene, count(*) FROM gate.hypothesis GROUP BY scene UNION ALL SELECT 'change_spec', scene, count(*) FROM gate.change_spec GROUP BY scene UNION ALL SELECT 'gate_verdict', scene, count(*) FROM gate.gate_verdict GROUP BY scene UNION ALL SELECT 'threshold_overlay', scene, count(*) FROM gate.threshold_overlay GROUP BY scene ORDER BY 1,2;"
rc9, so9, se9 = psql_sql("t13_pg_9_scene_stats", Q9, csv=True, quiet=True)
grp = {}
for ln in so9.strip().splitlines()[1:]:
    t, s, n = ln.split(",")
    grp.setdefault(t, {})[s] = int(n)
ok9 = rc9 == 0 and all(grp.get(t, {}).get("ai_model", 0) == before_counts[t] for t in ("defect_event", "hypothesis", "change_spec", "gate_verdict", "threshold_overlay"))
step("t13_9_scene_stats", ok9, f"升级后按 scene 分组：{grp}；模型场景统计值=升级前总量", groups=grp)

# 附加：V3 新场景写入验证（新枚举值 + scene 列），验证统计按场景隔离
rcw, sow, sew = psql_sql("t13_pg_9_website_insert", """BEGIN;
INSERT INTO gate.defect_event(event_id,model_id,defect_type,severity_score,evidence,scene,site_id,page_path,interface_path) VALUES ('DE-WEB-2026-001','www.example.com','数据库慢查询',0.6600,'{"source":"apm"}','website','www.example.com','/api/orders','/api/orders') ON CONFLICT DO NOTHING;
INSERT INTO gate.hypothesis(hypothesis_id,defect_event_id,change_type,direction,rationale,scene,optimization_domain) VALUES ('H-WEB-2026-001','DE-WEB-2026-001','database_optimization','improve','慢查询加索引','website','database_optimization') ON CONFLICT DO NOTHING;
INSERT INTO gate.change_spec(change_spec_id,hypothesis_id,change_type,targets,diff_uri,rollback_target,scene) VALUES ('CS-WEB-2026-001','H-WEB-2026-001','database_optimization','{idx_orders_uid}','diff/web_001.patch','schema_v1','website') ON CONFLICT DO NOTHING;
INSERT INTO gate.gate_verdict(verdict_id,change_spec_id,gate,status,config_hash,exit_code,scene) VALUES ('V-WEB-TEST-0001','CS-WEB-2026-001','G2_full_offline','PASS','test',0,'website') ON CONFLICT DO NOTHING;
COMMIT;""", quiet=True)
rc9b, so9b, se9b = psql_sql("t13_pg_9_scene_stats_after_website", Q9, csv=True, quiet=True)
grp2 = {}
for ln in so9b.strip().splitlines()[1:]:
    t, s, n = ln.split(",")
    grp2.setdefault(t, {})[s] = int(n)
ok9b = rcw == 0 and all(grp2.get(t, {}).get("ai_model") == before_counts[t] for t in ("defect_event", "hypothesis", "change_spec", "gate_verdict")) and all(grp2[t].get("website") == 1 for t in ("defect_event", "hypothesis", "change_spec", "gate_verdict"))
step("t13_9_website_scene_write", ok9b, f"写入 1 条 website 场景记录后：{grp2}；ai_model 统计不变", groups=grp2)

# ---------------------------------------------------------------- 9. #6 V3.0 重算历史裁决
recalc = []
for r in RUNS:
    rc3, v3 = engine(OUT / "v3", r, overlay=True)
    v2 = V2[r["tag"]]
    same = (v2["status"], int(v2["exit_code"]), v2["reasons"]) == (v3["status"], int(v3["exit_code"]), v3["reasons"])
    recalc.append({"tag": r["tag"], "gate": r["gate"], "change_spec_id": json.loads(Path(r["path"]).read_text(encoding="utf-8"))["change_spec"]["change_spec_id"], "note": r["note"],
                   "v2_status": v2["status"], "v3_status": v3["status"], "v2_exit": int(v2["exit_code"]), "v3_exit": int(v3["exit_code"]),
                   "v2_reasons": v2["reasons"], "v3_reasons": v3["reasons"], "same": same, "v3_scene": v3.get("scene"), "v2_schema": v2.get("schema_version"), "v3_schema": v3.get("schema_version")})
    log(f"V3 {r['tag']:16s} {r['gate']:16s} status={v3['status']:6s} rc={rc3} same={same}")
ok6 = len(recalc) >= 10 and all(x["same"] for x in recalc)
step("t13_6_recalc", ok6, f"{sum(x['same'] for x in recalc)}/{len(recalc)} 条历史裁决 V3.0 重算 status/exit_code/reasons 与 V2.0 一致", recalc=recalc)
(OUT / "t13_pg_6_recalc.json").write_text(json.dumps(recalc, ensure_ascii=False, indent=2), encoding="utf-8")

# ---------------------------------------------------------------- 10. #15 回滚（先清掉附加写入的 website 测试行，使往返比对口径与升级前一致）
rcw2, sow2, sew2 = psql_sql("t13_pg_15_website_cleanup", """BEGIN;
DELETE FROM gate.gate_verdict WHERE verdict_id='V-WEB-TEST-0001';
DELETE FROM gate.change_spec WHERE change_spec_id='CS-WEB-2026-001';
DELETE FROM gate.hypothesis WHERE hypothesis_id='H-WEB-2026-001';
DELETE FROM gate.defect_event WHERE event_id='DE-WEB-2026-001';
COMMIT;""", quiet=True)
rc, so, se = psql_file("t13_pg_15_rollback", DBINIT / "30-rollback_v3_to_v2.sql")
tags_rb = [ln.strip() for ln in so.splitlines() if ln.strip()]
ver_rb = scalar("select string_agg(version, ',' order by version) from gate.schema_version;", "t13_pg_15_schema_version_rollback")
rb_counts, rb_biz, rb_schema = snapshot("15_rollback")
col_rb = {tuple(r) for r in csv.reader(io.StringIO(rb_schema["columns"])) if r}
tbl_rb = rb_schema["tables"].strip().splitlines()[1:]
enum_rb = [l.split(",")[1] for l in rb_schema["enum"].strip().splitlines()[1:]]
ok_rb = (rc == 0 and "COMMIT" in tags_rb and ver_rb == "2.0" and col_rb == col_before and "website_optimization_kb" not in tbl_rb and rb_counts == before_counts
         and all(rb_biz[k][1].splitlines()[1:] == before_biz[k][1].splitlines()[1:] for k in BIZ))
step("t13_15_rollback_structure", ok_rb,
     f"rc={rc} 标签={tags_rb} schema_version={ver_rb} 列集合=升级前：{col_rb == col_before} 新表已删：{'website_optimization_kb' not in tbl_rb} 行数={rb_counts == before_counts} 数据往返一致={all(rb_biz[k][1].splitlines()[1:] == before_biz[k][1].splitlines()[1:] for k in BIZ)} 枚举值保留={len(enum_rb)}（PG 枚举值不可删，脚本注释已声明）")

# 重跑 V2.0 冒烟（ci_smoke_v3.ps1 10 项）
smoke = PROJ / "deploy" / "ci_smoke_v3.ps1"
r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(smoke)], capture_output=True, timeout=900, env=ENV, cwd=str(PROJ / "deploy"))
so_s, se_s = r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
save("t13_pg_15_smoke_rerun", r.returncode, so_s, se_s)
ok_count = so_s.count("[OK]")
fail_count = so_s.count("[FAIL]")
passed_all = "全部冒烟测试通过" in so_s
step("t13_15_smoke_rerun", r.returncode == 0 and ok_count == 11 and fail_count == 0 and passed_all,
     f"ci_smoke_v3.ps1 rc={r.returncode} [OK]={ok_count}（步骤 0–10 共 11 步）[FAIL]={fail_count} 结束横幅={passed_all}")

# ---------------------------------------------------------------- 11. 清理
rc, so, se = run(["docker", "compose", "-p", PJ, "-f", str(COMPOSE), "down", "-v"])
save("t13_pg_99_compose_down", rc, so, se)
rc2, so2, se2 = run(["docker", "ps", "-a", "--filter", f"name={CTR}", "--format", "{{.Names}}"])
rc3, so3, se3 = run(["docker", "volume", "ls", "--filter", f"label=com.docker.compose.project={PJ}", "--format", "{{.Name}}"])
step("teardown", rc == 0 and not so2.strip() and not so3.strip(), f"down -v rc={rc}; 残留容器={so2.strip()!r} 残留卷={so3.strip()!r}")

RESULTS["finished_at"] = datetime.now().isoformat(timespec="seconds")
RESULTS["elapsed_s"] = round(time.time() - T0, 1)
core = ["t13_5_history_query", "t13_7_business_sql", "t13_9_scene_stats", "t13_6_recalc", "t13_15_rollback_structure", "t13_15_smoke_rerun"]
RESULTS["core_pass"] = {k: RESULTS[k]["ok"] for k in core}
RESULTS["all_pass"] = all(RESULTS[k]["ok"] for k in core) and all(RESULTS[k]["ok"] for k in ("compose_up", "v2_verdicts_generated", "seed_v2", "before_snapshot", "upgrade_script", "upgrade_additive_only", "t13_9_website_scene_write", "teardown"))
(OUT / "t13_pg_results.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
log(f"ALL_PASS={RESULTS['all_pass']} core={RESULTS['core_pass']} elapsed={RESULTS['elapsed_s']}s")
sys.exit(0 if RESULTS["all_pass"] else 1)
