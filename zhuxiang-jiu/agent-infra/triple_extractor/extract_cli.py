"""三元组抽取 CLI: git log/文本 -> 候选审阅 -> 确认合并入库

用法:
    python agent-infra/triple_extractor/extract_cli.py --git 30          # 抽取候选(打印)
    python agent-infra/triple_extractor/extract_cli.py --text "修复..."  # 单条文本
    python agent-infra/triple_extractor/extract_cli.py --git 30 --out candidates.json
    python agent-infra/triple_extractor/extract_cli.py --merge candidates.json  # 人工确认后合并
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))

from knowledge_query import EvolutionKnowledgeBase  # noqa: E402
from triple_extractor import TripleExtractor, collect_git_log  # noqa: E402
from triple_extractor.extractor import TripleCandidate  # noqa: E402

EVOLUTION_LOG = HERE.parent / "evolution_log.json"
REPO = HERE.parents[2]


def gather(args) -> list[tuple[str, str, str]]:
    """-> [(text, timestamp, source_ref)]"""
    if args.text:
        return [(args.text, "", "cli:text")]
    entries = collect_git_log(REPO, limit=args.git)
    return [(e.text, e.date, f"git:{e.hash}") for e in entries]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="三元组抽取/合并 CLI")
    ap.add_argument("--git", type=int, default=0, help="抽取最近 N 条 git 提交")
    ap.add_argument("--text", default="", help="抽取单条文本")
    ap.add_argument("--out", default="", help="候选输出 JSON 文件(人工审阅)")
    ap.add_argument("--merge", default="", help="审阅后的候选 JSON 合并入库")
    args = ap.parse_args(argv)

    if args.merge:
        return do_merge(args.merge)

    items = gather(args)
    if not items:
        print("无输入(--git N 或 --text); 或 git log 为空")
        return 2
    ex = TripleExtractor()
    all_cands = []
    for text, ts, src in items:
        r = ex.extract(text, timestamp=ts, source_ref=src)
        all_cands.extend(r.candidates)
        if r.mode != "rules" and r.error:
            print(f"[{src}] {r.error}")
    print(f"\n候选 {len(all_cands)} 条(模式含 LLM 时新实体来自模型):")
    for c in all_cands:
        print(f"  {c.subject} -{c.predicate}-> {c.object} (conf={c.confidence}, src={c.source_ref})")
    if args.out:
        Path(args.out).write_text(
            json.dumps([c.model_dump() for c in all_cands],
                       ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n已写出: {args.out} — 人工删改后执行 --merge {args.out} 合并")
    return 0


def do_merge(candidates_file: str) -> int:
    cands = [TripleCandidate(**item) for item
             in json.loads(Path(candidates_file).read_text(encoding="utf-8"))]
    raw = json.loads(EVOLUTION_LOG.read_text(encoding="utf-8"))
    existing = {(t["subject"], t["predicate"], t["object"]) for t in raw["triples"]}
    added = 0
    for c in cands:
        key = (c.subject, c.predicate, c.object)
        if key in existing:
            continue
        raw["triples"].append({
            "subject": c.subject, "predicate": c.predicate, "object": c.object,
            "confidence": c.confidence, "timestamp": c.timestamp,
            "sourceRef": c.source_ref, "tags": ["auto"],
        })
        existing.add(key)
        added += 1
    EVOLUTION_LOG.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    # 合并后可加载性自检(坏数据当场暴露)
    EvolutionKnowledgeBase.load()
    print(f"合并 {added} 条(去重跳过 {len(cands) - added}), 知识库可加载")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
