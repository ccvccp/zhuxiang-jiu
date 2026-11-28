"""图形分析 Agent CLI

用法:
    python cli.py analyze <image> [--scene web-dev] [--out out.json] [--no-ocr]
    python cli.py analyze <image> --scene after-sales
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # agent-infra/

from visual_agent import analyze  # noqa: E402
from visual_agent import audit as audit_mod  # noqa: E402
from visual_agent import fingerprint as fingerprint_mod  # noqa: E402
from visual_agent.scenes import apply_scene  # noqa: E402


def _print_report(d) -> None:
    print("=" * 52)
    print("图形分析 Agent 决策报告")
    print("=" * 52)
    print(f"决策ID   : {d.id}")
    print(f"场景/类型: {d.scene} / {d.type}")
    print(f"优先级   : {d.priority}    行动级别: {d.action.get('level')}")
    print(f"置信度   : {d.confidence}    人工复核: {'是' if d.requires_human_review else '否'}")
    ev = d.evidence
    print(f"图像SHA256: {ev.get('image_sha256', '')[:16]}...  指纹: {ev.get('phash') or 'N/A'}")
    print(f"OCR      : {'成功' if ev.get('ocr_ok') else '失败/跳过'}"
          f"  知识库: {'在线' if ev.get('kb_ok') else '不可用'}")
    pol = ev.get("scene_policy") or {}
    if pol:
        print(f"场景策略 : 留存{pol.get('image_retention_days')}天/"
              f"{'可' if pol.get('allow_original_storage') else '不可'}留原图/"
              f"{'自动脱敏' if pol.get('auto_sanitize') else '不强制脱敏'}")
    kws = [k["name"] + "(" + k["sample"] + ")" for k in ev.get("error_keywords", [])]
    print(f"错误关键词: {', '.join(kws) if kws else '无'}")
    pii = [f"{p['type']} x{p['count']}({p['masked']})" for p in ev.get("pii_hits", [])]
    print(f"PII 检出 : {', '.join(pii) if pii else '无'}")
    for k in ("money", "order_ids", "product_ids"):
        v = ev.get(k) or []
        if v:
            print(f"{k:8s}: {v}")
    if ev.get("merchant_found"):
        print("收款/主体 : 命中已知主体标识")
    hits = ev.get("knowledge_hits", [])
    print("-" * 52)
    print(f"摘要     : {d.action.get('summary')}")
    if hits:
        print("知识库关联:")
        for h in hits:
            fix = f" -> 修复:{h['best_fix']}" if h.get("best_fix") else ""
            print(f"  - {h['entity']} (分 {h['score']}){fix}")
    print("建议:")
    for i, s in enumerate(d.action.get("suggestions", []), 1):
        print(f"  {i}. {s}")
    if d.action.get("sanitized_path"):
        print(f"脱敏副本 : {d.action['sanitized_path']}")
    elif d.action.get("sanitize_note"):
        print(f"脱敏副本 : {d.action['sanitize_note']}")
    print("=" * 52)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="竹香酒图形分析 Agent(P0-P2)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pa = sub.add_parser("analyze", help="分析单张截图")
    pa.add_argument("image", help="图像路径(png/jpg)")
    pa.add_argument("--scene", default="web-dev",
                    choices=["web-dev", "after-sales", "product-search"])
    pa.add_argument("--out", default=None, help="决策 JSON 输出路径")
    pa.add_argument("--no-ocr", action="store_true", help="跳过 OCR(仅指纹+哈希)")
    pa.add_argument("--no-audit", action="store_true",
                    help="跳过审计落盘(默认落 visual_decisions/)")

    ps_ = sub.add_parser("search", help="以图搜酒(P2): 查询图 vs 商品指纹库")
    ps_.add_argument("image", help="查询图像路径")
    ps_.add_argument("--db", default=None, help="指纹库 JSON(默认自动)")
    ps_.add_argument("--top-k", type=int, default=3)
    ps_.add_argument("--max-distance", type=int,
                     default=fingerprint_mod.MAX_DISTANCE)

    pb = sub.add_parser("build-db", help="重建商品指纹库(images/products)")
    pb.add_argument("--library", default=None, help="商品图目录(默认 images/products)")

    pp = sub.add_parser("patrol", help="商品图内容巡检(双端 sha256 vs 基准)")
    pp.add_argument("--library", default=None, help="基准图目录(默认 images/products)")
    pp.add_argument("--out", default=None, help="报告 JSON 输出路径")

    pq = sub.add_parser("qc", help="商品图质检(P0: DefectStandard 规则引擎)")
    pq.add_argument("image", nargs="?", default=None, help="待检图(与 --golden-rebuild 二选一)")
    pq.add_argument("--standard", default="product-image-v1")
    pq.add_argument("--golden-rebuild", action="store_true",
                    help="重建黄金样本基线(= build-db)")
    pq.add_argument("--no-audit", action="store_true")

    pc = sub.add_parser("complaint", help="客诉外观鉴定辅助(P1: 词典+区域建议+工单)")
    pc.add_argument("image", help="客诉照片路径")
    pc.add_argument("--out", default=None, help="决策 JSON 输出路径")
    pc.add_argument("--no-audit", action="store_true")

    pf = sub.add_parser("qc-confirm", help="人工定性回写(P1 反馈闭环)")
    pf.add_argument("decision_id", help="待确认决策ID(vad-...)")
    pf.add_argument("--verdict", required=True, choices=["成立", "不成立"])
    pf.add_argument("--note", default="", help="定性原因")

    paf = sub.add_parser("antifake", help="防伪核验(P2: 批次号契约+溯源)")
    paf.add_argument("--image", default=None, help="防伪标/喷码照片")
    paf.add_argument("--batch", default=None, help="直接给批次号文本")
    paf.add_argument("--no-audit", action="store_true")

    pdf = sub.add_parser("dict-feedback", help="词典反馈闭环(误报/漏报->建议->合入)")
    pdf_sub = pdf.add_subparsers(dest="fb_cmd", required=True)
    ps = pdf_sub.add_parser("submit", help="提交一条词典反馈")
    ps.add_argument("decision_id", help="关联决策ID(必须真实存在于审计)")
    ps.add_argument("--type", required=True, choices=["漏报", "误报", "错标"])
    ps.add_argument("--word", default="", help="反馈词(漏报/误报必填)")
    ps.add_argument("--note", default="")
    ps.add_argument("--target", default="qc-label",
                    choices=["qc-label", "complaint-defect", "complaint-info"])
    pr = pdf_sub.add_parser("suggest", help="扫描反馈池生成/查看更新建议")
    pa = pdf_sub.add_parser("apply", help="人工确认合入建议(改 YAML)")
    pa.add_argument("suggestion_id", help="建议ID(ds-xxx)")

    args = ap.parse_args(argv)

    if args.cmd == "search":
        db = fingerprint_mod.load_db(args.db)
        if db is None:
            print("指纹库不可用, 先执行: python cli.py build-db")
            return 2
        hits = fingerprint_mod.search(db, args.image, top_k=args.top_k,
                                      max_distance=args.max_distance)
        print(f"查询图: {args.image}")
        if not hits:
            print("无匹配(PIL 不可用或库为空)")
            return 2
        for i, h in enumerate(hits, 1):
            mark = "MATCH" if h["matched"] else "far"
            exact = " [sha256 精确]" if h.get("exact") else ""
            print(f"  {i}. [{mark}] {h['family']:6s} {h['file']} "
                  f"(汉明 {h['distance']}, 色距 {h.get('color_distance')}){exact}")
            if h.get("ambiguous"):
                print(f"     模板孪生不可分: {', '.join(h['twins'])}"
                      " —— 需结合图上文字区分")
        return 0 if hits[0]["matched"] else 1

    if args.cmd == "build-db":
        db = fingerprint_mod.build_db(args.library)
        print(f"指纹库已重建: {fingerprint_mod.DEFAULT_DB}")
        print(f"  条目 {len(db['entries'])}  库目录 {db['library']}")
        return 0

    if args.cmd == "patrol":
        from visual_agent import imgpatrol
        report = imgpatrol.run_patrol(args.library)
        print(imgpatrol.format_report(report))
        if args.out:
            import json as _json
            with open(args.out, "w", encoding="utf-8") as fp:
                _json.dump(report, fp, ensure_ascii=False, indent=2)
            print(f"JSON 已写入: {args.out}")
        return 0 if report["drift"] == 0 else 1

    if args.cmd == "qc":
        if args.golden_rebuild:
            db = fingerprint_mod.build_db()
            print(f"黄金样本基线已重建: {fingerprint_mod.DEFAULT_DB} "
                  f"(条目 {len(db['entries'])})")
            return 0
        if not args.image:
            print("用法: qc <image> 或 qc --golden-rebuild")
            return 2
        from visual_agent import qc as qc_mod
        d = qc_mod.run_qc(args.image, standard=args.standard)
        print("=" * 52)
        print(f"商品图质检 {d.evidence.get('standard')} "
              f"(参照 {d.evidence.get('reference_standard')})")
        print("=" * 52)
        for it in d.evidence.get("items", []):
            print(f"  [{it['result']:6s}] {it['id']:20s} {it['detail']}")
        print("-" * 52)
        print(f"{d.action.get('summary')}")
        for i, s in enumerate(d.action.get("suggestions", []), 1):
            print(f"  {i}. {s}")
        if not args.no_audit:
            print(f"审计已落盘: {audit_mod.record(d)}")
        return 0 if d.evidence.get("overall") == "PASS" else 1

    if args.cmd == "complaint":
        from visual_agent import complaint as complaint_mod
        d = complaint_mod.run_complaint(args.image)
        print("=" * 52)
        print(f"客诉外观鉴定辅助 {d.evidence.get('standard')}"
              f"(参照 {d.evidence.get('reference_standard')})")
        print("=" * 52)
        print(f"{d.action.get('summary')}")
        for dd in d.evidence.get("defects", []):
            print(f"  [词典] {dd['word']} -> {dd['category']}"
                  f"  框={dd['box']}")
        for rr in d.evidence.get("regions", []):
            print(f"  [区域] 建议关注 框={rr['box']}({rr['blocks']} 块)")
        for pp in d.evidence.get("pii_hits", []):
            print(f"  [PII ] {pp['type']}({pp['masked']})")
        print("-" * 52)
        print("工单草稿:")
        for k, v in d.action.get("ticket_fields", {}).items():
            print(f"  {k}: {v}")
        print("建议:")
        for i, s in enumerate(d.action.get("suggestions", []), 1):
            print(f"  {i}. {s}")
        ev_path = d.action.get("ticket_fields", {}).get("标注凭证图")
        if ev_path:
            print(f"标注凭证图: {ev_path}")
        path = audit_mod.record(d)
        print(f"审计已落盘: {path}")
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fp:
                json.dump(d.to_dict(), fp, ensure_ascii=False, indent=2)
            print(f"JSON 已写入: {args.out}")
        return 0

    if args.cmd == "qc-confirm":
        from visual_agent import complaint as complaint_mod
        try:
            raw = complaint_mod.confirm(args.decision_id, args.verdict,
                                        note=args.note)
        except (FileNotFoundError, ValueError) as e:
            print(f"确认失败: {e}")
            return 2
        print(f"已回写: {args.decision_id} -> {args.verdict}")
        if raw.get("kb_candidate"):
            print("已标记知识库候选(登记走 triple_extractor extract_cli)")
        return 0

    if args.cmd == "antifake":
        from visual_agent import antifake as antifake_mod
        if not args.image and not args.batch:
            print("用法: antifake --image <照片> 或 antifake --batch <批次号>")
            return 2
        try:
            d = antifake_mod.run_antifake(image=args.image,
                                          batch_id=args.batch)
        except (FileNotFoundError, ValueError) as e:
            print(f"核验失败: {e}")
            return 2
        v = d.evidence.get("verify") or {}
        print("=" * 52)
        print(f"防伪核验 {d.evidence.get('standard')}  "
              f"[{d.evidence.get('overall')}]")
        print("=" * 52)
        if d.evidence.get("batch_ids"):
            print(f"批次号  : {d.evidence['batch_ids'][0]}")
            print(f"前缀    : {v.get('prefix')}  出厂时间: "
                  f"{v.get('produced_at') or '-'}  "
                  f"校验码: {v.get('check_code')}")
            print(f"格式    : {'通过' if v.get('format_ok') else '不符'}   "
                  f"校验码: {'通过' if v.get('checksum_ok') else '不符'}")
            print(f"结论    : {v.get('verdict')}出厂信息({v.get('reason')})")
        else:
            print("未识别到批次号")
        cal = d.evidence.get("calibration") or {}
        print(f"纹理核验: {'启用' if cal.get('texture_ready') else '未启用'}"
              f"({cal.get('reason')})")
        print("-" * 52)
        print(f"对外话术: {d.action.get('public_statement')}")
        for i, s in enumerate(d.action.get("suggestions", []), 1):
            print(f"  {i}. {s}")
        if not args.no_audit:
            print(f"审计已落盘: {audit_mod.record(d)}")
        return 0 if d.evidence.get("overall") == "PASS" else 1

    if args.cmd == "dict-feedback":
        from visual_agent import dict_feedback as df
        if args.fb_cmd == "submit":
            try:
                fb = df.submit(args.decision_id, args.type, word=args.word,
                               note=args.note, target=args.target)
            except (ValueError, FileNotFoundError) as e:
                print(f"提交失败: {e}")
                return 2
            print(f"已入池: {fb['id']} ({fb['type']}/{fb['target']}"
                  f"/{fb['word'] or '-'})")
            return 0
        if args.fb_cmd == "suggest":
            rows = df.review()
            if not rows:
                print("反馈池为空")
                return 0
            print(f"{'目标':16s} {'类型':4s} {'词':10s} {'数':>3s}  建议/状态")
            for r in rows:
                print(f"{r['key'][0]:16s} {r['key'][1]:4s} "
                      f"{r['key'][2]:10s} {r['count']:3d}  "
                      f"{'触发' if r['reached'] else '未达'} "
                      f"{r['suggestion'] or ''}/{r['status']}")
            return 0
        if args.fb_cmd == "apply":
            try:
                sug = df.apply(args.suggestion_id)
            except (ValueError,) as e:
                print(f"合入失败: {e}")
                return 2
            print(f"建议 {sug['id']}({sug['action']}/{sug['word']}) -> "
                  f"{sug['status']}")
            if sug["status"] == "applied":
                print(f"已写入: {sug['applied_file']}")
                print("请执行 python -m pytest visual_agent -q 确认无回归")
            return 0

    d = analyze(args.image, scene=args.scene, run_ocr=not args.no_ocr)
    d = apply_scene(d, image_path=args.image)
    _print_report(d)
    if not args.no_audit:
        path = audit_mod.record(d)
        print(f"审计已落盘: {path}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fp:
            json.dump(d.to_dict(), fp, ensure_ascii=False, indent=2)
        print(f"JSON 已写入: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
