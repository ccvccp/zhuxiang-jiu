"""多模态文档解析 · Ensemble 端到端示例(本机执行, 不进 HTTP 面)

对应 routes/document_parser_routes.py 里「解析只由两条受控路径触发」的第②条。
链路: 造样本 PDF/mp4 → modality_router → document_parser → video_preprocessor →
knowledge_store → response_formatter → 观测面读回, 全部走
services/document_ensemble_service.run_ensemble。

为什么是脚本而不是端点: 观测面 9 个端点**全为 GET**(由
test_routes_expose_no_write_endpoints 钉死), 解析是重活且要收文件字节,
不能挂在只读观测面上。真生产入口是 omni_gateway 的 Stage-2 适配层。

用法(cwd 必须是 backend):
    python scripts/document_ensemble_demo.py
    python scripts/document_ensemble_demo.py --json          # 机器可读
    python scripts/document_ensemble_demo.py --home D:\\tmp\\dp  # 固定落库目录
退出码: 0 = 四档用例的 doc_parse 与 video_parse 全部符合预期, 1 = 有用例不符(可直接当门禁跑)。
"""

import argparse
import base64
import contextlib
import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def make_sample_pdf(pages_text: list[str]) -> bytes:
    """造文字型 PDF(含一张表), 无 fitz 时回落最小手写 PDF 字节

    表格用真实制表符排版 + 画线, pdfplumber 的 lines 策略才认得出单元格;
    不画线的"表格"只是对齐文本, 会被当纯文本块 —— 这正是 G1 要区分的两件事。
    """
    fitz = None
    for name in ("pymupdf", "fitz"):
        try:
            fitz = importlib.import_module(name)
            break
        except Exception:
            continue
    if fitz is None:
        return _minimal_pdf(pages_text)
    doc = fitz.open()
    for text in pages_text:
        page = doc.new_page()
        # fontname 必须显式给 china-s: 默认 helv 是 Latin-1, 中文会落成 `··`,
        # 于是示例输出看着像"解析器吃掉了中文", 实为夹具自己没嵌 CJK 字体。
        page.insert_text((56, 72), text, fontname="china-s", fontsize=11)
        if text.startswith("TABLE"):
            _draw_table(page)
    # 不能写 tobytes("pdf"): pymupdf 2.x 的首个位置参数是 garbage:int, 传字符串
    # 直接 TypeError(PdfWriteOptions_do_garbage_set), 无参即默认 PDF 输出。
    raw = doc.tobytes()
    doc.close()
    return raw


def _draw_table(page) -> None:
    """2x3 带线表格(pdfplumber lines 策略可识别)"""
    x0, y0, cw, rh = 56, 200, 140, 28
    rows, cols = 3, 2
    cells = [["项目", "金额"], ["首付款", "30%"], ["尾款", "70%"]]
    for r in range(rows + 1):
        y = y0 + r * rh
        page.draw_line((x0, y), (x0 + cols * cw, y))
    for c in range(cols + 1):
        x = x0 + c * cw
        page.draw_line((x, y0), (x, y0 + rows * rh))
    for r, row in enumerate(cells):
        for c, val in enumerate(row):
            page.insert_text((x0 + c * cw + 6, y0 + r * rh + 18), val, fontname="china-s", fontsize=10)


def _minimal_pdf(pages_text: list[str]) -> bytes:
    """无 fitz 时的兜底: 单页最小合法 PDF(内容为第一页文本)

    必须自己把体积顶过 1024B: dps.parse_document 的第一道保护是
    `len(pdf_bytes) < 1024 → file_too_small`, 而裸最小 PDF 只有 ~605B,
    会被判成坏文件而不是"无 fitz 环境的降级样本" —— 兜底反而变成假失败。
    用内容流里的 `%` 注释行补足: PDF 合法语法, 且不进文本层。
    """
    content = f"BT /F1 11 Tf 56 700 Td ({pages_text[0][:80]}) Tj ET".encode()
    while len(content) < 700:
        content += b"\n% docparse-demo minimal-pdf padding"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def make_sample_video(frames: int = 16, size: tuple[int, int] = (64, 48), fps: float = 8.0) -> bytes:
    """造真实可解码的 mp4 字节(cv2 VideoWriter mp4v 写读往返本机实测成立)

    cv2.VideoCapture 只吃文件路径不吃 bytes, 所以必须先落盘再读回字节 —— 这与
    vps.decode_video 内部对 bytes 入参的处理是同一条环境约束, 不是示例的取巧。
    无 cv2 时返回空字节: 期望档位随之退化为 FAILED_NO_DECODER(见 _video_expect),
    于是示例在缺库的机器上仍然诚实, 而不是恒报 FAIL 或谎报 PASS。
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return b""
    fd, path = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    try:
        w, h = size
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        if not writer.isOpened():
            return b""
        for i in range(frames):
            writer.write(np.full((h, w, 3), (i * 15) % 256, dtype=np.uint8))
        writer.release()
        return Path(path).read_bytes()
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _video_expect(has_bytes: bool) -> tuple[str, ...]:
    """视频档的期望档位: 有解码能力就必须真解出帧, 没有就必须是显式失败态

    为什么不能放宽成"任意档位都算过": 红线② 要的是诚实而不是恒成功, 把期望放宽
    等于亲手丢掉视频段的验收信号。为什么也不能只写 FRAMES_EXTRACTED: 那样示例在
    没装 cv2 的机器上恒红, 门禁就不再可用 —— 按 capability() 的真实上报分档。
    """
    import services.video_preprocessor_service as vps

    if not vps.capability().get("decode_backend"):
        return (vps.VIDEO_FAILED_NO_DECODER,)
    if not has_bytes:
        return (vps.VIDEO_FAILED_DECODE,)
    return (vps.VIDEO_FRAMES_OK,)


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def run_cases(*, store_enabled: bool) -> list[dict]:
    """四档用例: 正常文档 / 无文档 / 坏字节 / 真视频

    坏字节档必须给 PARSE_ERROR 而不是抛异常; 视频档在有解码能力的环境里必须真解出帧。
    """
    import services.document_ensemble_service as ens
    import services.video_preprocessor_service as vps

    pdf = make_sample_pdf(["TABLE 采购合同关键条款", "第二条 交付与验收：乙方应于合同生效后30日内交付。"])
    video = make_sample_video()
    no_video = (vps.VIDEO_NO_INPUT,)
    cases = [
        {
            "name": "document_text_layer",
            "body": {"messages": [{"role": "user", "content": "这份合同的尾款比例是多少？"}],
                     "document": {"source_id": "demo_contract", "uri": "oss://docs/demo.pdf",
                                  "bytes": b64(pdf)}, "stream": False},
            "expect_doc_parse": ("TEXT_LAYER", "OCR_APPLIED"),
            "expect_video_parse": no_video,
        },
        {
            "name": "no_document",
            "body": {"messages": [{"role": "user", "content": "你好"}]},
            "expect_doc_parse": (ens.NO_DOCUMENT,),
            "expect_video_parse": no_video,
        },
        {
            "name": "bad_bytes",
            "body": {"messages": [{"role": "user", "content": "解析这份文件"}],
                     "document": {"source_id": "demo_broken", "bytes": b64(b"not-a-pdf-at-all")}},
            "expect_doc_parse": ens.PARSE_FAILED,
            "expect_video_parse": no_video,
        },
        {
            "name": "video_frames",
            "body": {"messages": [{"role": "user", "content": "这段视频里出现了什么？"}],
                     "video": {"source_id": "demo_clip", "uri": "oss://videos/demo.mp4",
                               "bytes": b64(video)}, "stream": False},
            "expect_doc_parse": (ens.NO_DOCUMENT,),
            "expect_video_parse": _video_expect(bool(video)),
        },
    ]
    out = []
    for case in cases:
        res = ens.run_ensemble(case["body"], evidence=[], store_enabled=store_enabled,
                               answer_text="（示例回答：本 Ensemble 不调用 LLM）",
                               model="ensemble-demo")
        omni = (res.get("response") or {}).get("omni") or {}
        got = (res.get("meta") or {}).get("doc_parse") or omni.get("doc", {}).get("doc_parse", "")
        vgot = ((res.get("video_meta") or {}).get("video_parse")
                or omni.get("video", {}).get("video_parse", ""))
        res["_case"] = case["name"]
        res["_expect"] = list(case["expect_doc_parse"])
        res["_doc_parse_ok"] = got in case["expect_doc_parse"]
        res["_expect_video"] = list(case["expect_video_parse"])
        res["_video_parse_ok"] = vgot in case["expect_video_parse"]
        out.append(res)
    return out


def summarize(results: list[dict]) -> list[dict]:
    """压缩成可读摘要(原始 run_ensemble 结果含 blocks, 直接打印会刷屏)"""
    rows = []
    for r in results:
        resp = r.get("response") or {}
        omni = resp.get("omni") or {}
        rows.append({
            "case": r.get("_case"),
            "expect_doc_parse": r.get("_expect"),
            "doc_parse_ok": r.get("_doc_parse_ok"),
            "verdict": r.get("verdict"),
            "success": r.get("success"),
            "parse_id": r.get("parse_id"),
            "doc_parse": omni.get("doc", {}).get("doc_parse"),
            "ocr_engine": omni.get("doc", {}).get("ocr_engine"),
            # omni.doc 的真实键名是 doc_block_count(gateway _parse_meta 口径),
            # 写成 block_count 会恒取到 None, 示例看着像"一个块都没解析出来"。
            "block_count": omni.get("doc", {}).get("doc_block_count"),
            "table_count": omni.get("doc", {}).get("table_count"),
            "expect_video_parse": r.get("_expect_video"),
            "video_parse_ok": r.get("_video_parse_ok"),
            "video_parse": omni.get("video", {}).get("video_parse"),
            # omni.video 的帧数字段名是 video_frame_count(与 doc 的 doc_block_count
            # 同一种"前缀+计数"口径), 写成 frame_count 会恒取到 None。
            "video_frames": omni.get("video", {}).get("video_frame_count"),
            "decode_backend": omni.get("video", {}).get("decode_backend"),
            "confidence": resp.get("confidence"),
            "degraded": resp.get("degraded"),
            "store": {k: (r.get("store") or {}).get(k) for k in ("rows", "mirrored")},
            "pg_status": ((r.get("store") or {}).get("pg") or {}).get("status"),
            "observation": bool(r.get("observation")),
            "stages": [(s["stage"], s["verdict"]) for s in (omni.get("stages") or [])],
            "elapsed_ms": r.get("elapsed_ms"),
        })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="document_parser Ensemble 端到端示例")
    ap.add_argument("--home", default="", help="DOCPARSE_HOME(默认用临时目录, 不污染真库)")
    ap.add_argument("--no-store", action="store_true", help="跳过落库阶段")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = ap.parse_args()

    home = Path(args.home).resolve() if args.home else Path(
        tempfile.mkdtemp(prefix="docparse-demo-"))
    home.mkdir(parents=True, exist_ok=True)
    os.environ["DOCPARSE_HOME"] = str(home)

    import services.document_parser_service as dps
    import services.document_store_service as store
    import services.video_preprocessor_service as vps

    store.init_db()
    results = run_cases(store_enabled=not args.no_store)
    rows = summarize(results)
    # 两道期望都过才算 PASS: 只校 doc_parse 会让视频段的静默失败被示例掩盖,
    # 正是红线② (不允许静默失败) 要杜绝的形态。
    ok = all(r["doc_parse_ok"] and r["video_parse_ok"] for r in rows)

    if args.json:
        print(json.dumps({"ok": ok, "home": str(home), "db": str(store.db_path()),
                          "capability": dps.capability(),
                          "video_capability": vps.capability(), "cases": rows},
                         ensure_ascii=False, indent=2))
    else:
        print(f"[docparse-demo] home={home}")
        print(f"[docparse-demo] db={store.db_path()}")
        cap = dps.capability()
        print(f"[docparse-demo] text_backend={cap.get('text_backend')} "
              f"table_backend={cap.get('table_backend')} "
              f"ocr_engines={cap.get('ocr_engines')}")
        vcap = vps.capability()
        print(f"[docparse-demo] decode_backend={vcap.get('decode_backend')} "
              f"ffmpeg_builtin={vcap.get('ffmpeg_builtin')} "
              f"writer_backend={vcap.get('writer_backend')}")
        for r in rows:
            print(f"  - {r['case']:<20} doc_parse={r['doc_parse']:<15} "
                  f"ocr_engine={r['ocr_engine']:<10} blocks={r['block_count']} "
                  f"tables={r['table_count']} conf={r['confidence']} "
                  f"verdict={r['verdict']} ok={r['doc_parse_ok']}")
            print(f"      video_parse={r['video_parse']:<18} frames={r['video_frames']} "
                  f"decode_backend={r['decode_backend']} video_ok={r['video_parse_ok']}")
            print(f"      stages={r['stages']}")
        sample = next((r for r in results if r["_case"] == "document_text_layer"), None)
        if sample and sample.get("prompt"):
            print("[docparse-demo] prompt 前 400 字:")
            print(sample["prompt"][:400])
        print(f"[docparse-demo] RESULT={'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
