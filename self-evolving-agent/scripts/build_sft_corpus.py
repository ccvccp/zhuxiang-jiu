#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P4-19 阶段 A: 研究轨迹 -> SFT/DPO 语料构建 (真实数据)。

输入(全部可本地路径覆盖, 缺省走远端 rclone / E: 本地库):
  --kb-db        KB sqlite 主库(E:\selfevo\knowledge_base.db)
  --kb-mirror    KB jsonl 远端镜像(artifacts/knowledge_base.jsonl)
  --defects-json 缺陷库 jsonl
  --labels-json  门禁标签 jsonl
输出(--out-dir, 建议指到本地盘):
  sft_corpus.jsonl / sft_manifest.json / knowledge_base.jsonl(合并补齐后的镜像, 供回推)

用法: python scripts/build_sft_corpus.py --out-dir %TEMP%
"""
from __future__ import annotations

import argparse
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

from selfevo.cognition.pool import pool_dicts  # noqa: E402
from selfevo.cognition.sft_corpus import build_corpus  # noqa: E402

RC = r"C:\mnt\rclone\rclone.exe"
CFG = r"C:\Users\Administrator.IZX9903XDSBI7MZ\AppData\Roaming\rclone\rclone.conf"
ART = "pc:/D:/网站架构设计/self-evolving-agent/artifacts/"


def _read_jsonl(path: str, remote_name: str = "") -> list[dict]:
    if path:
        return [json.loads(l) for l in
                Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    r = subprocess.run([RC, "--config", CFG, "cat", ART + remote_name], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("rclone cat 失败: %s rc=%d" % (remote_name, r.returncode))
    return [json.loads(l) for l in r.stdout.decode("utf-8").splitlines() if l.strip()]


def _load_kb(db_path: str, mirror_path: str) -> tuple[list[dict], dict]:
    """sqlite 主库优先, 远端镜像补齐; 返回 (合并行, 合并说明)。按 (hypothesis_id, change_id) 去重。"""
    mirror = _read_jsonl(mirror_path, "knowledge_base.jsonl") if not mirror_path or Path(mirror_path).is_file() \
        else (_read_jsonl("", "knowledge_base.jsonl") if not mirror_path else [])
    rows: list[dict] = list(mirror)
    merge = {"mirror_rows": len(mirror), "db_rows": 0, "added_from_db": 0,
             "overridden_by_db": 0}
    if db_path and Path(db_path).is_file():
        from selfevo.cognition.knowledge_base import KnowledgeBase
        kb = KnowledgeBase(Path(db_path))
        db_rows = kb.all()
        kb.close()
        merge["db_rows"] = len(db_rows)
        key = lambda r: (r.get("hypothesis_id"), r.get("change_id"))  # noqa: E731
        idx = {key(r): i for i, r in enumerate(rows)}
        for r in db_rows:
            k = key(r)
            if k in idx:
                rows[idx[k]] = r          # db 覆盖同键旧镜像
                merge["overridden_by_db"] += 1
            else:
                rows.append(r)
                merge["added_from_db"] += 1
    return rows, merge


def main(argv=None) -> int:
    import datetime as dt
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kb-db", default=r"E:\selfevo\knowledge_base.db")
    ap.add_argument("--kb-mirror", default="")
    ap.add_argument("--defects-json", default="")
    ap.add_argument("--labels-json", default="")
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args(argv)

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    kb_rows, merge = _load_kb(args.kb_db, args.kb_mirror)
    events = _read_jsonl(args.defects_json, "defect_events.jsonl")
    labels = _read_jsonl(args.labels_json, "gate_feedback_labels.jsonl")
    pool = pool_dicts()
    print("inputs: kb=%d(merge=%s) defects=%d labels=%d pool=%d"
          % (len(kb_rows), merge, len(events), len(labels), len(pool)))

    samples, manifest = build_corpus(kb_rows, events, labels, pool)
    manifest["generated_at"] = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    manifest["kb_merge"] = merge

    corpus_path = out / "sft_corpus.jsonl"
    corpus_path.write_text(
        "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in samples), encoding="utf-8")
    (out / "sft_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    # 合并后的 KB 镜像(供回推远端, 补齐 sqlite 与镜像的分叉)
    (out / "knowledge_base.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kb_rows), encoding="utf-8")

    print("corpus: %d samples (sft=%d dpo=%d) excluded=%d skipped_labels=%d"
          % (manifest["totals"]["all"], manifest["totals"]["sft"],
             manifest["totals"]["dpo"], len(manifest["excluded"]),
             manifest["skipped_labels_without_kb"]))
    print("outputs ->", corpus_path.parent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
