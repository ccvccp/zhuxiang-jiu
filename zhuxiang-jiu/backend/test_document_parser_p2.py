"""多模态文档解析 · P2 测试(Ensemble 编排层 + omni_gateway Stage-2 适配层)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_document_parser_p2.py -q -o log_cli=false

与 P0/P1 的分工(不重复覆盖):
    p0 = 解析内核(能力探测 / G1-G6 / fail-closed / OCR 编排)
    p1 = 存储与出口(omni_knowledge 镜像 / 台账 / PG 四态 / 9 个 GET 端点)
    p2 = 编排与契约(stage_plan 契约 / 五条 stage 的 verdict 台账 / 红线①载荷脱敏
         / 红线②降级前缀 / 红线③ocr_engine 非空 / gateway 8 键与 6 键逐键对齐
         / verify_contract 的 fail-closed / install-uninstall 可还原)

★ 夹具铁律(与 p1 同源): DOCPARSE_PG_DSN / DOCPARSE_PG_ENABLED 一律 delenv,
    绝不 setenv("off") —— 「显式关闭」优先于「DSN 是否存在」, 设成 off 会让
    「配了 DSN 但驱动缺失 → unavailable」这条分支永远走不到。
"""
import base64
import io
import json
import math
import struct
import time
import types
import wave

import pytest

import services.audio_preprocessor_service as aps
import services.document_ensemble_service as ens
import services.document_parser_service as dps
import services.document_store_service as store
import services.omni_gateway_docparse_adapter as adapter
import services.video_preprocessor_service as vps
import services.vision_encoder_service as ves


@pytest.fixture()
def docparse_home(tmp_path, monkeypatch):
    """DB 落 tmp_path, 清掉一切会改变判定分支的 env, 并显式建表"""
    monkeypatch.setenv("DOCPARSE_HOME", str(tmp_path))
    for key in (dps._ENV_MAX_PAGES, dps._ENV_OCR_LANG, dps._ENV_OCR_DPI,
                dps._ENV_TABLE_STRATEGY, dps._ENV_ENABLE_OCR, dps._ENV_HYBRID_OCR,
                dps._ENV_WINOCR_LANG, dps._ENV_ALLOW_ROOTS, dps._ENV_TESSERACT_CMD,
                store._ENV_PG_DSN, store._ENV_PG_ENABLED,
                vps._ENV_MAX_FRAMES, vps._ENV_STRIDE,
                vps._ENV_ENABLE_OCR, vps._ENV_OCR_LANG,
                ves._ENV_MODEL_PATH, ves._ENV_FEATURE_DIM, ves._ENV_MAX_SIDE,
                ves._ENV_MAX_IMAGES, ves._ENV_COLLECT_STATS,
                aps._ENV_MODEL, aps._ENV_LANGUAGE, aps._ENV_MAX_SEGMENTS,
                aps._ENV_MAX_BYTES, aps._ENV_MAX_DURATION, aps._ENV_DIARIZATION):
        monkeypatch.delenv(key, raising=False)
    store.init_db()
    yield tmp_path


# =================================================================== 夹具数据
def _pdf_bytes() -> bytes:
    """真造一份文字型 PDF(不 mock 解析器: mock 掉的解析等于没测)

    三个必须钉死的坑(踩过的都算):
      1. pymupdf 的 doc.tobytes() 第一个位置参是 PdfWriteOptions, 传 "pdf"
         会抛 TypeError: PdfWriteOptions_do_garbage_set —— 输出格式由
         doc 本身决定, 不需要也不能传。
      2. 必须塞够 5 行中文让字节数 > 1024: dps 对 <1024B 的输入直接判
         file_too_small, 那样"成功解析"的用例其实一个都没跑到解析内核。
      3. fontname 必须是内置 CJK 字体 china-s; 默认 helv 会把中文抽成 '·',
         于是 prompt 里根本没有"服务费"三个字, 断言就成了假绿/假红。
    """
    fitz = pytest.importorskip("pymupdf", reason="文字型 PDF 用例需要 pymupdf")
    lines = ["服务合同 ZX-2026-001", "甲方: 驻享科技有限公司", "乙方: 某某服务有限公司",
             "服务费金额: 128000 元", "签订日期: 2026-10-28"]
    doc = fitz.open()
    page = doc.new_page()
    for i, text in enumerate(lines):
        page.insert_text((72, 100 + i * 40), text, fontsize=12, fontname="china-s")
    raw = doc.tobytes()
    doc.close()
    assert raw.startswith(b"%PDF-") and len(raw) > 1024, "夹具 PDF 太小, 会被判 file_too_small"
    return raw


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _body_with_document(text: str = "这份合同的服务费是多少？") -> dict:
    return {
        "request_id": "req_p2_doc",
        "messages": [{"role": "user", "content": text}],
        "document": {"source_id": "contract_p2", "uri": "oss://docs/p2.pdf",
                     "bytes": _b64(_pdf_bytes())},
        "metadata": {"tenant_id": "tenant_p2"},
    }


def _blocks_mixed() -> list[dict]:
    """text(0.95) + table(0.88) + ocr_text(0.62) + ocr_text(0.41) + blank(0.0)"""
    return [
        dps.make_block(dps.BLOCK_TEXT, 1, "正文", dps.TEXT_CONFIDENCE),
        dps.make_block(dps.BLOCK_TABLE, 1, [["项目", "金额"]], dps.TABLE_CONFIDENCE,
                       row_count=1, col_count=2, content_html="<table><tr><td>项目</td></tr></table>"),
        dps.make_block(dps.BLOCK_OCR_TEXT, 2, "扫描件甲", 0.62),
        dps.make_block(dps.BLOCK_OCR_TEXT, 3, "扫描件乙", 0.41),
        dps.make_block(dps.BLOCK_BLANK, 4, "", 0.0),
    ]


def _meta(**over) -> dict:
    meta = {
        "parse_id": "dp_p2", "request_id": "req_p2", "tenant_id": "default",
        "source_id": "contract_p2", "source_uri": "oss://docs/p2.pdf",
        "success": True, "doc_parse": "TEXT_LAYER", "page_count": 2,
        "parsed_pages": 2, "truncated": False, "text_backend": "pymupdf",
        "table_backend": "pdfplumber", "ocr_engine": "", "ocr_pages": 0,
        "blank_pages": 0, "table_count": 1, "block_count": 2,
        "confidence_min": 0.88, "elapsed_ms": 300,
        "parsed_at": store.utcnow(), "errors": [], "degraded": [],
    }
    meta.update(over)
    return meta


def _gateway_stub(**over) -> types.ModuleType:
    """gateway 的契约桩: 符号齐全, 语义用哨兵函数占位(测的是契约不是实现)"""
    mod = types.ModuleType("fake_omni_gateway")

    async def parse_document(b64, max_pages=50, scene="generic"):
        return dict(adapter.EMPTY_PARSE)

    def build_prompt(query, evidence, doc_blocks):
        return "stub-prompt"

    def response_confidence(evidence, parsed):
        return 0.5

    def _parse_meta(parsed):
        return {k: None for k in adapter.META_KEYS}

    mod.parse_document = parse_document
    mod.build_prompt = build_prompt
    mod.response_confidence = response_confidence
    mod._parse_meta = _parse_meta
    mod._EMPTY_PARSE = dict(adapter.EMPTY_PARSE)
    mod._PARSE_FAILED = tuple(adapter.PARSE_FAILED)
    for name in adapter.REQUIRED_SYMBOLS:
        setattr(mod, name, (lambda *a, **k: None))
    for k, v in over.items():
        if v is _DELETE:
            delattr(mod, k)
        else:
            setattr(mod, k, v)
    return mod


class _Delete:
    pass


_DELETE = _Delete()


# =================================================================== Stage-1 router
def test_route_modalities_emits_blueprint_stage_plan_keys():
    """蓝本 stage_plan 的键必须齐且不多(上游若真接 Triton 可平移)"""
    plan = ens.route_modalities(_body_with_document())
    assert sorted(plan) == [
        "audio", "document", "enable_audio", "enable_document", "enable_image",
        "enable_retrieval", "enable_video", "images", "modalities", "query_text",
        "reasoning_strength", "request_id", "routed_at", "stream", "tenant_id",
        "tool_choice", "tools", "trace_id", "video",
    ]
    for key in ("enable_document", "enable_image", "enable_audio", "enable_video"):
        assert key in plan, f"stage_plan 缺键 {key}"
    assert plan["enable_document"] is True
    assert isinstance(plan["document"]["bytes"], (bytes, bytearray))
    assert plan["document"]["source_id"] == "contract_p2"
    assert plan["request_id"] == "req_p2_doc"
    assert plan["trace_id"]
    # modalities 是 sorted list(不是 set): 出网视图必须可 JSON 序列化
    assert plan["modalities"] == ["document", "text"]


def test_route_modalities_without_document_is_explicit_not_silent():
    """红线②: 无文档不是"什么都不返回", 而是显式 NO_DOCUMENT + ocr_engine=none"""
    plan = ens.route_modalities({"messages": [{"role": "user", "content": "你好"}]})
    assert plan["enable_document"] is False
    # document 键恒存在(空壳), 靠 bytes is None / max_pages 0 表达"没传"
    assert plan["document"] == {
        "source_id": "", "uri": "", "bytes": None, "bytes_origin": "", "origin": "",
        "scene": "generic", "max_pages": 0, "decode_error": "",
    }
    assert plan["modalities"] == ["text"]
    meta = ens.run_document_stage(plan)["meta"]
    assert meta["doc_parse"] == ens.NO_DOCUMENT
    assert meta["ocr_engine"] == "none"  # 红线③: 任何路径都不留空串
    assert meta["success"] is True
    assert meta["degraded"] == ["no_document_in_request"]  # 红线②: 降级原因可审计


def test_route_modalities_collects_openai_style_content_parts():
    """OpenAI 兼容客户端把文件塞进 messages[i].content[j], router 两条路都要收"""
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "看这张图"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 600}},
    ]}]}
    plan = ens.route_modalities(body)
    assert plan["enable_image"] is True
    assert plan["images"][0]["origin"] == "messages[0].content[1]"
    assert plan["query_text"] == "看这张图"


def test_route_modalities_bytes_field_survives_roundtrip():
    """bytes 允许 bytes / base64 str 两种形态, 解不开必须给出原因而不是空 bytes"""
    raw = b"%PDF-1.4 fake"
    ok, reason = ens._decode_b64(_b64(raw))
    assert ok == raw and reason == ""
    bad, reason2 = ens._decode_b64("abc")  # 长度非法 → binascii.Error
    assert bad is None and "base64" in reason2
    assert ens._decode_b64(12345) == (None, "document_bytes_not_str_or_bytes")


# =================================================================== 红线①: 载荷脱敏
def test_find_payload_paths_flags_strict_and_loose_keys():
    obj = {
        "b64": "A" * 600,                     # 严格键: 无论长短都算载荷
        "data": "A" * 600,                    # 宽松键 + 形似 base64 → 算载荷
        "note": "短文本不算载荷",              # 宽松键但短 → 不误伤
        "rows": [{"data": "正常业务数据"}],     # 同上
        "blob": bytearray(b"\x00\x01"),        # bytes 家族
    }
    paths = ens.find_payload_paths(obj)
    assert "b64" in paths
    assert "data" in paths
    assert "blob" in paths
    assert "rows[0].data" not in paths
    assert "note" not in paths


def test_public_stage_plan_scrubs_every_payload():
    """出 stage 的视图必须零载荷, 但保留占位以便排障(区分"没传"与"传了被脱敏")"""
    plan = ens.route_modalities(_body_with_document())
    assert "document.bytes" in ens.find_payload_paths(plan)
    public = ens.public_stage_plan(plan)
    assert ens.find_payload_paths(public) == []
    dumped = json.dumps(public, ensure_ascii=False)
    assert "<redacted:" in dumped
    assert _b64(_pdf_bytes()) not in dumped


def test_scrub_payload_keeps_structure_and_depth_guard():
    scrubbed = ens.scrub_payload({"a": {"b": [{"bytes": b"xyz"}]}})
    assert scrubbed == {"a": {"b": [{"bytes": "<redacted:bytes:3>"}]}}
    deep = cur = {}
    for _ in range(ens._MAX_DEPTH + 4):
        cur["n"] = {}
        cur = cur["n"]
    cur["bytes"] = b"deep"
    assert any("__depth_exceeded__" in p for p in ens.find_payload_paths(deep))


# =================================================================== 置信度与降级
def test_ocr_conf_min_only_reads_ocr_blocks():
    """混用会把文字层的 0.95 掺进来, 扫描件"OCR 质量差"这个信号就被冲淡了"""
    blocks = _blocks_mixed()
    assert ens.ocr_conf_min(blocks) == 0.41
    assert ens.ocr_conf_min([b for b in blocks if b["type"] != dps.BLOCK_OCR_TEXT]) is None
    assert ens.ocr_conf_min([]) is None
    assert ens.ocr_conf_min(None) is None
    # confidence 缺失/None 的 OCR 块按 0.0 计而不是跳过: 脏块不能把"最低置信度"抬高
    assert ens.ocr_conf_min([{"type": dps.BLOCK_OCR_TEXT, "confidence": None}]) == 0.0
    assert ens.ocr_conf_min([{"type": dps.BLOCK_OCR_TEXT}]) == 0.0
    # 非 dict 元素被 isinstance 守卫跳过, 畸形输入不崩观测面
    assert ens.ocr_conf_min(["x", None, {"type": dps.BLOCK_OCR_TEXT, "confidence": 0.5}]) == 0.5
    # 字符串型脏 confidence 是 fail-closed 的: 构造与聚合两侧都直接抛, 绝不静默当 0
    with pytest.raises(ValueError):
        dps.make_block(dps.BLOCK_OCR_TEXT, 1, "x", "bad")
    with pytest.raises(ValueError):
        ens.ocr_conf_min([{"type": dps.BLOCK_OCR_TEXT, "confidence": "bad"}])
    # 恒定 4 位小数: 落库与置信度抑制判定共用同一口径
    assert ens.ocr_conf_min([dps.make_block(dps.BLOCK_OCR_TEXT, 1, "a", 0.6155555)]) == 0.6156


def test_response_confidence_three_tiers_match_gateway_formula():
    """逐档对齐 omni_gateway.response_confidence: base → doc_conf_min 抑制 → 失败封顶"""
    ev = [{"id": 1}, {"id": 2}, {"id": 3}]
    # 档一: 无 doc_conf_min → min(0.99, 0.5 + 0.1*len(ev))
    assert ens.response_confidence(ev, _meta(confidence_min=None)) == 0.8
    assert ens.response_confidence([], _meta(confidence_min=None)) == 0.5
    # 档二: 有 doc_conf_min → min(base, round(0.35 + 0.6*conf, 2))
    assert ens.response_confidence(ev, _meta(confidence_min=0.9)) == 0.8
    assert ens.response_confidence(ev, _meta(confidence_min=0.4)) == 0.59
    # 档三: 失败档封顶 0.2(红线②: 降级必须在数值上可见)
    for tier in ens.PARSE_FAILED:
        assert ens.response_confidence(ev, _meta(doc_parse=tier)) == 0.2
    # 空 doc_parse / NO_DOCUMENT 都不在 PARSE_FAILED 三档里 → 不封顶, 走档一 base
    assert ens.response_confidence(ev, {"doc_parse": ""}) == 0.8
    assert ens.response_confidence(ev, _meta(doc_parse=ens.NO_DOCUMENT)) == 0.8
    assert ens.response_confidence(None, _meta(confidence_min=None)) == 0.5


def test_degrade_prefix_only_on_failed_tier():
    assert ens.degrade_prefix(_meta()) == ""
    assert ens.degrade_prefix(_meta(doc_parse=ens.NO_DOCUMENT)) == ""
    for tier in ens.PARSE_FAILED:
        prefix = ens.degrade_prefix(_meta(doc_parse=tier))
        assert prefix.startswith("【本地降级模式】")
        assert tier in prefix


def test_doc_audit_never_leaves_ocr_engine_empty():
    """红线③: 无文档填 none, 有文档填真实引擎名, 任何路径都不留空串"""
    assert ens.doc_audit(_no_doc_meta(), [])["ocr_engine"] == "none"
    assert ens.doc_audit(_meta(ocr_engine=""), _blocks_mixed())["ocr_engine"] == "none"
    assert ens.doc_audit(_meta(doc_parse="OCR_APPLIED", ocr_engine="tesseract"),
                         _blocks_mixed())["ocr_engine"] == "tesseract"
    audit = ens.doc_audit(_meta(), _blocks_mixed())
    assert len(audit) == 18
    assert audit["doc_block_count"] == 5   # 实测: 键名是 doc_block_count, 不是 block_count
    assert audit["table_count"] == 1
    assert audit["confidence_min"] == 0.88  # 实测: 键名是 confidence_min, 不是 doc_conf_min
    assert audit["ocr_conf_min"] == 0.41
    assert audit["parse_error"] == ""
    assert audit["parse_id"] == "dp_p2"


def _no_doc_meta() -> dict:
    return ens._no_document_meta({"request_id": "r", "tenant_id": "t"})


# =================================================================== Stage-2/3/4
def test_compose_prompt_pins_blocks_to_prompt_signature():
    """钉死曾经的真实 bug: dps.blocks_to_prompt(blocks, doc_conf_min) 而非 (query, ev, blocks)"""
    prompt = ens.compose_prompt("问题", [{"content": "证据"}], _blocks_mixed(), doc_conf_min=0.5)
    # 实测: compose_prompt 返回一整个 str(不是行列表), 逐行钉死文档段的渲染签名
    assert isinstance(prompt, str)
    doc_lines = prompt.split("【文档内容】\n", 1)[1].split("\n\n", 1)[0].split("\n")
    assert doc_lines == [
        "[第1页·文本] 正文",
        "[第1页·表格 1x2] <table><tr><td>项目</td></tr></table>",
        "[第2页·OCR] 扫描件甲",
    ]
    assert "扫描件乙" not in prompt  # 0.41 < doc_conf_min 0.5 → 被滤掉
    assert "[ p] 证据" in prompt
    assert prompt.endswith("请基于以上证据回答；如证据不足请明确说明。")
    # 红线①: 文档段与整串里都不许出现二进制痕迹
    assert ens.find_payload_paths(doc_lines) == []
    assert ens.find_payload_paths(prompt) == []


def test_format_response_writes_degrade_prefix_into_answer():
    """红线②: 失败档不能只写日志, 必须让拿到 HTTP 200 的调用方也看见降级"""
    plan = ens.public_stage_plan({"request_id": "r1", "trace_id": "t1"})
    t0 = time.perf_counter()
    # format_response 的 stages 是必填关键字参: 它只负责把已完成的 stage 台账快照出去
    # format_response 被调用时已完成的是前 6 段(router/document/video/vision/audio/store),
    # 第 7 段(它自己)由 run_ensemble 事后追加 —— 故这里造 6 段而不是 7 段。
    stages = [ens._stage(name, True, "correct", t0) for name in ens.STAGES[:-1]]
    ok = ens.format_response(stage_plan=plan, blocks=[], meta=_meta(), stages=stages,
                             evidence=[], answer_text="答案是 42。", model="m")
    assert ok["choices"][0]["message"]["content"] == "答案是 42。"
    assert ok["degraded"] is False
    assert ok["omni"]["doc"]["doc_parse"] == "TEXT_LAYER"
    # 不传 video_* 时 omni.video 仍必须存在且为 NO_VIDEO 空档: 视图缺键会让下游
    # 拿 KeyError 而不是"这次没视频", 与 omni.doc 的 no_document 档同理。
    assert ok["omni"]["video"]["video_parse"] == "NO_VIDEO"
    assert ok["omni"]["video"]["video_frame_count"] == 0
    # image / audio 同理: 不传对应入参时必须是空档而不是缺键。
    assert ok["omni"]["image"]["image_parse"] == "NO_IMAGE"
    assert ok["omni"]["image"]["image_feature_count"] == 0
    assert ok["omni"]["audio"]["audio_parse"] == "NO_AUDIO"
    assert ok["omni"]["audio"]["segment_count_out"] == 0
    assert ok["omni"]["audio"]["asr_engine"] == "none"  # 红线③: 无后端也要非空

    bad = ens.format_response(
        stage_plan=plan, blocks=[],
        meta=_meta(doc_parse="PARSE_ERROR", errors=["pdf_parse_failed: boom"]),
        stages=stages, evidence=[], answer_text="", model="m")
    assert bad["choices"][0]["message"]["content"].startswith("【本地降级模式】")
    assert bad["confidence"] == 0.2
    assert bad["degraded"] is True
    # doc_audit 的键名是 parse_error(由 meta["error"] 或 "; ".join(errors) 拼出)
    assert bad["omni"]["doc"]["parse_error"] == "pdf_parse_failed: boom"
    assert [s["stage"] for s in bad["omni"]["stages"]] == list(ens.STAGES)[:-1]
    assert bad["omni"]["stages"] is not stages  # 必须是快照副本, 不许交活引用


def test_missing_bytes_result_is_parse_error_not_empty_success():
    # 只给 source_id 会被判"没传文档"(NO_DOCUMENT); 必须同时给 uri 声明"确实有这份
    # 文档但字节没到", 才会打到 _missing_bytes_result → PARSE_ERROR + 一个 error 块
    plan = ens.route_modalities({"messages": [{"role": "user", "content": "解析"}],
                                 "document": {"source_id": "s", "uri": "oss://docs/x.pdf"}})
    res = ens.run_document_stage(plan)
    assert res["meta"]["doc_parse"] == "PARSE_ERROR"
    assert res["meta"]["success"] is False
    assert res["meta"]["ocr_engine"] == "none"
    assert res["meta"]["errors"] == ["document_bytes_missing"]
    assert res["meta"]["degraded"] == ["document_bytes_missing"]  # 红线②: 降级原因可审计
    assert [b["type"] for b in res["blocks"]] == [dps.BLOCK_ERROR]
    assert res["blocks"][0]["content"] == "document_bytes_missing"


def test_run_document_stage_disabled_returns_no_document():
    res = ens.run_document_stage({"enable_document": False, "request_id": "r", "tenant_id": "t"})
    assert res["meta"]["doc_parse"] == ens.NO_DOCUMENT
    assert res["blocks"] == []


# =================================================================== 端到端 run_ensemble
def test_run_ensemble_text_layer_end_to_end(docparse_home):
    assert docparse_home is not None
    out = ens.run_ensemble(_body_with_document(), evidence=[], answer_text="服务费 128000 元。")
    assert out["success"] is True
    assert out["verdict"] == "correct"
    assert out["request_id"] == "req_p2_doc"
    assert len(out["parse_id"]) == 36  # uuid4 字符串
    doc = out["response"]["omni"]["doc"]
    assert doc["doc_parse"] == "TEXT_LAYER"
    assert doc["ocr_engine"]  # 红线③
    assert doc["doc_block_count"] == 1   # 实测键名: doc_block_count(不是 block_count)
    assert doc["page_count"] == 1
    assert doc["confidence_min"] == 0.95
    assert out["response"]["degraded"] is False
    # evidence=[] → base=min(0.99,0.5)=0.5; 0.35+0.6*0.95=0.92 的封顶不生效
    assert out["response"]["confidence"] == 0.5
    # china-s 字体保证中文真被抽出来(默认 helv 会把中文抽成 '·'), 两个关键词都必须命中
    assert "服务费" in out["prompt"] and "ZX-2026-001" in out["prompt"]
    # 红线①: 对外视图与响应体都零载荷
    assert ens.find_payload_paths(out["stage_plan"]) == []
    assert ens.find_payload_paths(out["response"]) == []
    assert out["stage_plan"]["document"]["bytes"].startswith("<redacted:bytes:")
    # with_blocks 默认 True: 块会交回调用方, 但块里同样不许有载荷
    assert [(b["type"], b["page"], b["confidence"]) for b in out["doc_blocks"]] == [("text", 1, 0.95)]
    assert ens.find_payload_paths(out["doc_blocks"]) == []
    # 台账闭环: 观测面能读回这次解析
    assert out["observation"]["parse_id"] == out["parse_id"]
    assert out["observation"]["parse"]["doc_parse"] == doc["doc_parse"]
    assert out["observation"]["found"] is True
    assert [e["event"] for e in out["observation"]["events"]] == ["parse", "mirror"]
    # mirrored 是镜像行数(int 1), 不是 bool
    assert out["store"]["mirrored"] == 1
    assert out["store"]["success"] is True and out["store"]["recorded"] is True
    assert out["store"]["pg"]["status"] == store.PG_DISABLED


def test_run_ensemble_no_document_tier(docparse_home):
    assert docparse_home is not None
    out = ens.run_ensemble({"messages": [{"role": "user", "content": "你好"}]},
                           evidence=[], answer_text="你好。")
    assert out["response"]["omni"]["doc"]["doc_parse"] == ens.NO_DOCUMENT
    assert out["response"]["omni"]["doc"]["ocr_engine"] == "none"
    assert out["response"]["choices"][0]["message"]["content"] == "你好。"
    assert out["verdict"] == "correct"


def test_run_ensemble_bad_bytes_is_parse_error_not_crash(docparse_home):
    """红线②+③: 坏字节必须给出可审计的失败档, 而不是抛异常或返回"看起来正常"的空块"""
    assert docparse_home is not None
    body = {"messages": [{"role": "user", "content": "解析这份文件"}],
            "document": {"source_id": "broken", "bytes": _b64(b"not-a-pdf-at-all")}}
    out = ens.run_ensemble(body, evidence=[], answer_text="")
    doc = out["response"]["omni"]["doc"]
    assert doc["doc_parse"] == "PARSE_ERROR"
    assert doc["ocr_engine"] == "none"
    # 键名是 parse_error(不是 error); 16B 假字节先撞 dps 的 file_too_small 早退保护
    assert doc["parse_error"].startswith("file_too_small:")
    assert doc["errors"] == [doc["parse_error"]]
    assert out["success"] is False
    assert out["verdict"] == "incorrect"
    assert out["response"]["confidence"] == 0.2
    assert out["response"]["choices"][0]["message"]["content"].startswith("【本地降级模式】")
    assert any(s["verdict"] == "incorrect" for s in out["response"]["omni"]["stages"])
    assert [b["type"] for b in out["doc_blocks"]] == [dps.BLOCK_ERROR]
    assert ens.find_payload_paths(out["response"]) == []


def test_run_ensemble_router_crash_is_recorded_not_swallowed(docparse_home, monkeypatch):
    """stage 崩了也要留台账: 吞掉异常等于把"incorrect"谎报成"correct"

    桩只对"这一份 body"崩(对 {} 仍能正常返回)。断言 calls 只有一项 = 兜底
    **不再复用刚崩的函数**: 早先 except 分支写的是 route_modalities({}), 遇到
    与 body 无关的故障(模块级损坏/依赖缺失)会二次抛出并穿透 run_ensemble,
    违反它 docstring 承诺的「永不抛异常」。现改用 _fallback_stage_plan()
    (纯 stdlib, 零模块内依赖), 该缺口由下面 all_crash 那个测试直接钉死。
    """
    assert docparse_home is not None
    real_router = ens.route_modalities
    calls: list[dict] = []

    def boom(body):
        calls.append(body)
        if body == {"messages": []}:
            raise RuntimeError("router exploded")
        return real_router(body)

    monkeypatch.setattr(ens, "route_modalities", boom)
    out = ens.run_ensemble({"messages": []}, evidence=[])
    assert calls == [{"messages": []}]  # 兜底不回调 router(见 docstring)
    assert out["success"] is False
    assert out["verdict"] == "incorrect"
    crashed = out["response"]["omni"]["stages"][0]
    assert sorted(crashed) == ["at", "detail", "elapsed_ms", "ok", "stage", "verdict"]
    assert crashed["stage"] == ens.STAGE_ROUTER
    assert crashed["ok"] is False
    assert crashed["verdict"] == "incorrect"
    assert crashed["detail"] == "RuntimeError: router exploded"  # 异常原文进台账, 没被吞
    # 用户裁定④: router 崩 ⇒ response.degraded 必须为 True。只看 response 的
    # HTTP 客户端原本读到 degraded:false + confidence:0.5 + 空正文, 形同谎报。
    # 但**只动这个布尔**: 崩在 router 时 meta 退回 NO_DOCUMENT(不属 PARSE_FAILED)
    # → 正文仍无【本地降级模式】前缀、confidence 仍不压到 0.2, 因为前缀与压分
    # 专属文档解析失败档, 不能把 router 故障混进文档语义。
    assert out["response"]["degraded"] is True
    assert out["response"]["confidence"] == 0.5
    assert out["response"]["choices"][0]["message"]["content"] == ""
    # 红线②: 顶层台账仍是完整 4 段, router 崩了也不能只交出 3 段
    assert [s["stage"] for s in out["stages"]] == list(ens.STAGES)


def test_fallback_stage_plan_keys_match_router_output():
    """_fallback_stage_plan 的键集必须与 route_modalities({}) 逐键对齐

    这是 _fallback_stage_plan docstring 里「键集漂移由测试抓」的兑现点:
    上面那个测试断的是 router 的**输出**键集, 抓不到兜底自己的漂移。兜底若少
    一个键, 下游 stage_plan["request_id"] / public_stage_plan / 蓝本平移契约
    都会静默变形 —— 而它恰恰只在故障路径上被执行, 平时跑不到。
    """
    assert sorted(ens._fallback_stage_plan()) == sorted(ens.route_modalities({}))
    fb = ens._fallback_stage_plan()
    # 语义 = 「什么都没路由出来」: 不伪造一次解析
    assert fb["enable_document"] is False
    assert fb["document"]["bytes"] is None
    assert fb["modalities"] == []
    # 每次调用都要新的 request_id/trace_id(复用会让台账串号)
    assert ens._fallback_stage_plan()["request_id"] != fb["request_id"]
    assert fb["request_id"].startswith("req_")
    # routed_at 与 _now_iso() 同格式(秒级 + 时区偏移), 兜底不调模块内函数也能对齐
    assert len(fb["routed_at"]) == len(ens._now_iso())
    assert fb["routed_at"].endswith("+00:00")


def test_run_ensemble_never_raises_when_router_always_crashes(docparse_home, monkeypatch):
    """「永不抛异常」的直接证据: router 对**所有**输入都崩, run_ensemble 仍要返回

    这才是 run_ensemble docstring 那句承诺的可执行版本。早先兜底调
    route_modalities({}) 时本用例会二次抛出并穿透; 且二次抛出时 stage_plan
    尚未绑定, 紧接着的 stage_plan["request_id"] 还会 NameError —— 故障路径
    自己成了新故障源。
    """
    assert docparse_home is not None
    calls: list[dict] = []

    def always_boom(body):
        calls.append(body)
        raise RuntimeError("router dead for every input")

    monkeypatch.setattr(ens, "route_modalities", always_boom)
    out = ens.run_ensemble({"messages": [{"role": "user", "content": "hi"}]}, evidence=[])
    assert calls == [{"messages": [{"role": "user", "content": "hi"}]}]  # 只调一次, 不回调兜底
    assert out["success"] is False
    assert out["verdict"] == "incorrect"
    assert out["response"]["degraded"] is True  # 裁定④
    assert [s["stage"] for s in out["stages"]] == list(ens.STAGES)
    assert out["stages"][0]["detail"] == "RuntimeError: router dead for every input"
    # 兜底给了合法 id, 下游 stage 照常跑完(不是半途而废)
    assert out["request_id"].startswith("req_")
    assert out["meta"]["doc_parse"] == ens.NO_DOCUMENT
    assert out["response"]["omni"]["doc"]["ocr_engine"] == "none"  # 红线③
    assert ens.find_payload_paths(out["response"]) == []  # 红线①


def test_observe_returns_empty_for_unknown_parse_id(docparse_home):
    """查不到也必须回完整 6 键骨架(found=False), 回 {} 会让调用方分不清"没数据"与"崩了\""""
    assert docparse_home is not None
    obs = ens.observe("dp_not_exists")
    assert sorted(obs) == ["events", "found", "knowledge_total", "parse", "parse_id", "stats"]
    assert obs["parse_id"] == "dp_not_exists"
    assert obs["parse"] is None
    assert obs["found"] is False
    assert obs["events"] == []
    assert obs["knowledge_total"] == 0
    assert obs["stats"]["total_parses"] == 0
    assert obs["stats"]["failure_count"] == 0
    # 空 parse_id 直接短路, stats 是空 dict(压根不查库)
    assert ens.observe("") == {
        "parse_id": "", "parse": None, "found": False, "stats": {},
        "knowledge_total": 0, "events": [],
    }


# =================================================================== 适配层: 契约核对
def test_adapter_constants_mirror_ensemble_and_gateway():
    assert adapter.PARSE_FAILED == ens.PARSE_FAILED
    assert adapter.NO_DOCUMENT == ens.NO_DOCUMENT
    assert adapter.PARSE_ERROR in adapter.PARSE_FAILED
    assert set(adapter.EMPTY_PARSE) == set(adapter.PARSED_KEYS)
    assert adapter.EMPTY_PARSE["doc_parse"] == adapter.NO_DOCUMENT
    assert adapter.EMPTY_PARSE["ocr_engine"] == "none"
    assert len(adapter.META_KEYS) == 6


def test_arity_counts_positional_only():
    def three(a, b=1, *, c=2):
        return None

    assert adapter._arity(three) == 2
    assert adapter._arity(lambda x: x) == 1
    assert adapter._arity("not-callable") == -1
    assert adapter._arity(adapter.parse_document) == 3


def test_verify_contract_correct_on_complete_stub():
    res = adapter.verify_contract(_gateway_stub())
    assert sorted(res) == ["checked", "detail", "drift", "missing", "module", "ok", "verdict"]
    assert res["ok"] is True, res["detail"]
    assert res["verdict"] == "correct"
    # checked 是"核对过的符号个数"(int), 不是符号名清单; REPLACED 与 REQUIRED 无交集
    assert res["checked"] == len(set(adapter.REPLACED_SYMBOLS) | set(adapter.REQUIRED_SYMBOLS)) == 10
    assert res["missing"] == []
    assert res["drift"] == []
    assert res["detail"] == ""
    assert res["module"] == "fake_omni_gateway"


@pytest.mark.parametrize("mutation,needle", [
    ({"_EMPTY_PARSE": _DELETE}, "_EMPTY_PARSE"),
    ({"_PARSE_FAILED": ("FAILED_NO_TEXT",)}, "_PARSE_FAILED"),
    ({"vector_search": _DELETE}, "vector_search"),
    ({"build_prompt": lambda q, e: ""}, "build_prompt"),
])
def test_verify_contract_is_fail_closed_on_drift(mutation, needle):
    """契约漂移一律 incorrect, 不许"看着差不多就放行"(安全硬规则强制项③)"""
    res = adapter.verify_contract(_gateway_stub(**mutation))
    assert res["ok"] is False
    assert res["verdict"] == "incorrect"
    # 问题清单拆成 missing / drift 两桶(没有 problems 这个键), 两桶都要扫
    problems = res["missing"] + res["drift"]
    assert any(needle in p for p in problems), problems
    assert res["detail"]


def test_verify_contract_rejects_sync_parse_document():
    def sync_parse(b64, max_pages=50, scene="generic"):
        return {}

    res = adapter.verify_contract(_gateway_stub(parse_document=sync_parse))
    assert res["ok"] is False
    assert res["verdict"] == "incorrect"
    assert res["drift"] == ["parse_document_not_async"]


def test_verify_contract_rejects_non_module():
    """契约核对工具自己不能崩: 崩了就没有任何信号, 比报 unknown 更危险"""
    # None 分支压根没进符号核对 → fail-closed 记 unknown(不是谎报 incorrect), 且无 module 键
    assert adapter.verify_contract(None) == {
        "ok": False, "verdict": "unknown", "checked": 0,
        "missing": [], "drift": [], "detail": "module_is_none",
    }
    # 空对象是"核对得动但全都对不上" → incorrect; unknown 只留给"核对本身没发生"
    empty = adapter.verify_contract(object())
    assert empty["verdict"] == "incorrect"
    assert empty["checked"] == 10
    assert empty["module"] == "?"
    assert empty["missing"] == [f"missing:{n}" for n in
                                list(adapter.REPLACED_SYMBOLS) + list(adapter.REQUIRED_SYMBOLS)]
    assert empty["drift"] == []


def test_install_refuses_when_contract_drifted():
    """注入前必须先核对: 漂移时 install 一个符号都不动(全有或全无)"""
    mod = _gateway_stub(_EMPTY_PARSE=_DELETE)
    res = adapter.install(mod)
    assert res["ok"] is False
    # install 自己没核对失败(核对是 verify_contract 干的) → 它记 unknown, 真因在 contract 里
    assert res["verdict"] == "unknown"
    assert res["detail"] == "contract_drift_refuse_install"
    assert res["installed"] == []
    assert res["skipped"] == []
    assert res["contract"]["verdict"] == "incorrect"
    assert res["contract"]["missing"] == ["missing:_EMPTY_PARSE"]
    assert not hasattr(mod, adapter.BACKUP_ATTR)
    assert not hasattr(mod, "_parse_meta_backup_marker")


def test_install_uninstall_roundtrip_restores_originals():
    mod = _gateway_stub()
    originals = {name: getattr(mod, name) for name in adapter.REPLACED_SYMBOLS}
    res = adapter.install(mod)
    assert res["ok"] is True
    assert sorted(res["installed"]) == sorted(adapter.REPLACED_SYMBOLS)
    for name in adapter.REPLACED_SYMBOLS:
        if name == "_PARSE_FAILED":
            # 实测: tuple(PARSE_FAILED) 对已经是 tuple 的输入返回同一对象, 不是副本
            assert getattr(mod, name) is adapter.PARSE_FAILED is originals[name]
        else:
            assert getattr(mod, name) is not originals[name]
    assert mod.parse_document is adapter.parse_document
    # _EMPTY_PARSE 注入的是 dict(EMPTY_PARSE) 副本: gateway 改自己的空壳不能污染 adapter
    assert mod._EMPTY_PARSE == adapter.EMPTY_PARSE
    assert mod._EMPTY_PARSE is not adapter.EMPTY_PARSE

    back = adapter.uninstall(mod)
    assert back["ok"] is True
    assert back["verdict"] == "correct"
    assert sorted(back["restored"]) == sorted(adapter.REPLACED_SYMBOLS)
    for name in adapter.REPLACED_SYMBOLS:
        assert getattr(mod, name) is originals[name]
    assert not hasattr(mod, adapter.BACKUP_ATTR)


def test_install_is_idempotent_and_uninstall_noop_without_backup():
    mod = _gateway_stub()
    assert adapter.install(mod)["ok"] is True
    second = adapter.install(mod)
    assert second["ok"] is True
    assert sorted(second["installed"]) == sorted(adapter.REPLACED_SYMBOLS)
    assert adapter.uninstall(mod)["ok"] is True
    # 备份已被第一次 uninstall 清掉 → 第二次是幂等 noop: ok=True 但 restored 为空
    noop = adapter.uninstall(mod)
    assert noop["ok"] is True
    assert noop["restored"] == []
    assert noop["verdict"] == "unknown"
    assert not hasattr(mod, adapter.BACKUP_ATTR)
    assert mod.parse_document is not adapter.parse_document


# =================================================================== 适配层: Stage-2 行为
async def test_adapter_parse_document_returns_exact_eight_keys(docparse_home):
    assert docparse_home is not None
    parsed = await adapter.parse_document(_b64(_pdf_bytes()), request_id="req_p2_adapter")
    assert set(parsed) == set(adapter.PARSED_KEYS)
    # 夹具是文字型 PDF, 走文字层而非 OCR; 这里不写 in ("TEXT_LAYER","OCR_APPLIED")
    # 是因为那样一旦解析内核悄悄退化成 OCR 兜底, 用例仍然绿 —— 精度不能降。
    assert parsed["doc_parse"] == "TEXT_LAYER"
    assert parsed["ocr_engine"]  # 红线③
    assert parsed["page_count"] == 1
    assert parsed["error"] == ""
    assert parsed["blocks"]
    assert ens.find_payload_paths(parsed["blocks"]) == []


async def test_adapter_parse_document_fail_closed_on_bad_input(docparse_home):
    """空串 / 非法 base64 / 非字符串 → 一律 PARSE_ERROR + error 非空 + 8 键齐 + blocks 空"""
    assert docparse_home is not None
    for bad in ("", "   ", "abc", None, 12345):
        parsed = await adapter.parse_document(bad)
        assert set(parsed) == set(adapter.PARSED_KEYS), bad
        assert parsed["doc_parse"] == adapter.PARSE_ERROR, bad
        assert parsed["error"], bad
        assert parsed["blocks"] == []
        assert parsed["ocr_engine"] == "none"
    assert (await adapter.parse_document("abc"))["error"].startswith("b64_decode_failed:")
    # 非字符串入参也不许抛(调用方拿到 500 就丢了 doc_parse 档位)
    assert (await adapter.parse_document(None))["doc_parse"] == adapter.PARSE_ERROR
    # 解得开 base64 但字节太小 → 真进了内核, dps 判 file_too_small, 此时会带一个 error 块
    tiny = await adapter.parse_document(_b64(b"not-a-pdf-at-all"))
    assert tiny["doc_parse"] == adapter.PARSE_ERROR
    assert tiny["error"].startswith("file_too_small:")
    assert tiny["error"] == tiny["blocks"][0]["content"]
    assert [b["type"] for b in tiny["blocks"]] == [dps.BLOCK_ERROR]
    assert tiny["ocr_engine"] == "none"


async def test_adapter_parse_document_ocr_conf_min_isolated(docparse_home, monkeypatch):
    """ocr_conf_min 只从 ocr_text 块取 min, doc_conf_min 用 meta.confidence_min"""
    assert docparse_home is not None

    def fake(raw, **kw):
        return _blocks_mixed(), _meta(confidence_min=0.41, doc_parse="OCR_APPLIED",
                                      ocr_engine="tesseract", ocr_pages=2)

    monkeypatch.setattr(adapter.dps, "parse_document_for_gateway", fake)
    parsed = await adapter.parse_document(_b64(b"%PDF-1.4 x"))
    assert parsed["ocr_conf_min"] == 0.41
    assert parsed["doc_conf_min"] == 0.41
    assert parsed["ocr_engine"] == "tesseract"
    assert parsed["ocr_pages"] == 2


def test_adapter_build_prompt_renders_table_as_html():
    """gateway 原版对表格块 content[:400] → 截断即残缺 JSON; 这里必须走 [第N页·表格 NxM]"""
    prompt = adapter.build_prompt("金额是多少", [], _blocks_mixed())
    assert "[第1页·表格 1x2]" in prompt
    assert "<table>" in prompt
    assert "[第1页·文本] 正文" in prompt
    assert "[第2页·OCR] 扫描件甲" in prompt
    # build_prompt 默认 doc_conf_min=0.25 → 0.41 的扫描件乙保留(与 0.5 那条用例形成对照)
    assert "[第3页·OCR] 扫描件乙" in prompt
    assert prompt.endswith("请基于以上证据回答；如证据不足请明确说明。")
    assert ens.find_payload_paths(prompt) == []


def test_adapter_parse_meta_exact_six_keys():
    meta = adapter._parse_meta(dict(adapter.EMPTY_PARSE))
    assert set(meta) == set(adapter.META_KEYS)
    assert meta["doc_parse"] == adapter.NO_DOCUMENT
    assert meta["ocr_engine"] == "none"
    assert meta["doc_block_count"] == 0
    assert meta["parse_error"] == ""


def test_adapter_confidence_and_prefix_match_ensemble():
    """适配层与 ensemble 必须同值: 否则同一份文档走两条路会得到两个置信度"""
    ev = [{"id": 1}, {"id": 2}]
    for parsed, meta in (
        ({"doc_parse": "TEXT_LAYER", "doc_conf_min": None}, _meta(confidence_min=None)),
        ({"doc_parse": "TEXT_LAYER", "doc_conf_min": 0.4}, _meta(confidence_min=0.4)),
        ({"doc_parse": "PARSE_ERROR", "doc_conf_min": None}, _meta(doc_parse="PARSE_ERROR")),
    ):
        assert adapter.response_confidence(ev, parsed) == ens.response_confidence(ev, meta)
    assert adapter.degrade_prefix({"doc_parse": "TEXT_LAYER"}) == ""
    # 空 doc_parse 是"没解析文档"而非"解析失败", 不能盖降级前缀(否则纯文本问答被误标降级)
    assert adapter.degrade_prefix({"doc_parse": ""}) == ""
    assert adapter.degrade_prefix({}) == ""
    assert adapter.degrade_prefix(adapter._parse_meta(dict(adapter.EMPTY_PARSE))) == ""
    # 红线②: PARSE_FAILED 的三档必须逐档带出档位名, 让 HTTP 200 的调用方看见降级
    for tier in adapter.PARSE_FAILED:
        prefix = adapter.degrade_prefix({"doc_parse": tier})
        assert prefix.startswith("【本地降级模式】") and tier in prefix


def test_adapter_capability_exposes_real_backend_names():
    cap = adapter.capability()
    assert sorted(cap) == [
        "adapter", "checked_at", "contract", "defaults", "degraded",
        "gateway_max_pages", "ocr_engines", "ocr_ready", "render_backend",
        "replaced_symbols", "required_symbols", "success", "table_backend",
        "tesseract_cmd", "text_backend", "text_backend_version", "winocr_lang",
    ]
    assert cap["success"] is True and cap["degraded"] == []
    assert cap["adapter"] == "omni_gateway_docparse_adapter"
    assert cap["replaced_symbols"] == list(adapter.REPLACED_SYMBOLS)
    assert cap["required_symbols"] == list(adapter.REQUIRED_SYMBOLS)
    assert cap["gateway_max_pages"] == 50
    # 后端名必须与解析内核同源, 不能是适配层自己编的字符串
    kernel = dps.capability()
    assert cap["text_backend"] == kernel["text_backend"]
    assert cap["text_backend_version"] == kernel["text_backend_version"]
    assert cap["table_backend"] == kernel["table_backend"] == "pdfplumber"
    assert cap["render_backend"] == kernel["render_backend"]
    assert cap["ocr_engines"] == list(kernel["ocr_engines"])
    assert cap["ocr_ready"] is kernel["ocr_ready"]
    assert cap["winocr_lang"] == kernel["winocr_lang"]
    assert cap["tesseract_cmd"] == kernel["tesseract_cmd"]
    assert cap["defaults"] == kernel["defaults"]
    assert sorted(cap["contract"]) == ["empty_parse", "meta_keys", "parse_failed", "parsed_keys"]
    assert cap["contract"]["meta_keys"] == list(adapter.META_KEYS)
    assert cap["contract"]["parsed_keys"] == list(adapter.PARSED_KEYS)
    assert cap["contract"]["parse_failed"] == list(adapter.PARSE_FAILED)
    assert cap["contract"]["empty_parse"] == dict(adapter.EMPTY_PARSE)
    assert isinstance(cap["ocr_engines"], list)
    assert isinstance(cap["text_backend"], str)
    assert json.dumps(cap, ensure_ascii=False)  # 必须可序列化(观测面直接返回它)


# ============================================================ 回归钉子(踩过的坑)
def test_scrub_payload_is_idempotent_and_keeps_placeholder_length():
    """红线①回归钉: scrub_payload 必须幂等, 且占位符里的长度恒为**原始**字节数

    为什么必须有这条: 一次响应链路上 scrub_payload 会被调用不止一次
    (public_stage_plan 内一次, 出网前整体脱敏再一次)。若第二次调用把上一次
    留下的占位符又当成载荷重新脱敏, "<redacted:bytes:15>" 就会被换成按占位符
    自身长度算的 "<redacted:b64:19>" —— 排障时看到的"原始长度"是假的, 而且每
    过一层变一次, 同一份请求在不同日志行里对不上号, 载荷泄漏审计也就失去基准。
    """
    raw = {"document": {"bytes": b"%PDF-1234567890"}, "n": [{"b64": "A" * 600}]}
    once = ens.scrub_payload(raw)
    assert once == {"document": {"bytes": "<redacted:bytes:15>"},
                    "n": [{"b64": "<redacted:b64:600>"}]}
    twice = ens.scrub_payload(once)
    assert twice == once  # 幂等
    assert ens.scrub_payload(ens.scrub_payload(twice)) == once
    dumped = json.dumps(twice, ensure_ascii=False)
    # 占位符没有劣化: 长度仍是原始字节数 15, 而不是占位符字符串自己的长度 19
    assert "<redacted:bytes:15>" in dumped
    assert "<redacted:b64:19>" not in dumped and "<redacted:bytes:19>" not in dumped
    assert ens.find_payload_paths(twice) == []
    # 脱敏不得改写入参: 调用方后续还要拿原始 body 去跑真正的解析
    assert raw["document"]["bytes"] == b"%PDF-1234567890"
    assert raw["n"][0]["b64"] == "A" * 600


def test_observe_after_success_has_no_error_key_and_two_ledger_events(docparse_home):
    """回归钉: observe() 不许把异常吞成"空观测"

    为什么必须有这条: observe() 曾经去读一个根本不存在的 store.ledger_events,
    AttributeError 被 except 一口吞掉, observation 里只剩 {"error": ...} 而
    events 恒为空列表 —— 台账看上去"跑通了", 实际上一条事件都没读回来, 等于
    把 fail-closed 反向做成了 fail-open。现在钉死: 成功跑完一次 run_ensemble 后,
    observation 必须是完整 6 键骨架、**不含 error 键**、found=True, 且 events
    恰好是 parse + mirror 两条; 再直接从观测面读一次必须同值。
    """
    assert docparse_home is not None
    out = ens.run_ensemble(_body_with_document(), evidence=[], answer_text="服务费 128000 元。")
    assert out["success"] is True and out["verdict"] == "correct"
    obs = out["observation"]
    assert sorted(obs) == ["events", "found", "knowledge_total", "parse", "parse_id", "stats"]
    assert "error" not in obs  # 被吞掉的 AttributeError 当初就是从这个键冒出来的
    assert obs["found"] is True
    assert obs["parse_id"] == out["parse_id"]
    assert [e["event"] for e in obs["events"]] == ["parse", "mirror"]
    assert obs["knowledge_total"] == 1
    assert sorted(obs["stats"]) == ["by_doc_parse", "by_ocr_engine", "failure_count",
                                    "failures", "total_parses", "totals"]
    assert obs["stats"]["total_parses"] == 1
    assert obs["stats"]["failure_count"] == 0 and obs["stats"]["failures"] == []
    assert obs["stats"]["by_doc_parse"] == {"TEXT_LAYER": 1}
    assert obs["stats"]["by_ocr_engine"] == {}  # 文字层不占 OCR 引擎, 不计入分桶
    totals = obs["stats"]["totals"]
    assert {k: totals[k] for k in ("pages", "parsed_pages", "ocr_pages", "blank_pages",
                                  "tables", "blocks", "truncated")} == {
        "pages": 1, "parsed_pages": 1, "ocr_pages": 0, "blank_pages": 0,
        "tables": 0, "blocks": 1, "truncated": 0}
    assert obs["parse"]["doc_parse"] == "TEXT_LAYER" and obs["parse"]["success"] is True
    assert obs["parse"]["parse_id"] == out["parse_id"]
    # 观测面独立读回必须与 run_ensemble 内联那一份逐键同值(不能只有一条路是对的)
    assert ens.observe(out["parse_id"]) == obs


def test_top_level_stage_ledger_keeps_all_seven_stages(docparse_home):
    """红线②回归钉: 顶层 stages 恒为完整 7 段, omni.stages 恒为前 6 段的快照

    为什么必须有这条: format_response 曾经把 stages 这个 list 的**活引用**直接
    塞进响应体, 而 run_ensemble 是在 format_response 返回**之后**才追加第 7 段
    (response_formatter) 的台账。于是"响应里能不能看到第 7 段"取决于后续有没有
    再触发一次 scrub_payload 深拷贝 —— 同一段代码在两条路径上给出两种响应形状,
    正是红线② 要消灭的不确定性。现在钉死两者的段数、顺序、以及互不别名。

    video / vision / audio 三段陆续插进 DAG 后段数 4→7, 但"omni.stages 是
    format_response 被调用那一刻的快照"这条口径不变 —— 变的只是快照里多了几段。
    若哪天有人把某个模态段挪到 store 之后, 这里会因为顺序不符而立刻红。
    """
    assert docparse_home is not None
    out = ens.run_ensemble(_body_with_document(), evidence=[], answer_text="服务费 128000 元。")
    assert [s["stage"] for s in out["stages"]] == [
        "modality_router", "document_parser", "video_preprocessor",
        "vision_encoder", "audio_preprocessor",
        "knowledge_store", "response_formatter",
    ]
    assert [s["stage"] for s in out["stages"]] == list(ens.STAGES)
    assert [s["verdict"] for s in out["stages"]] == ["correct"] * 7
    assert all(s["ok"] is True for s in out["stages"])
    omni_stages = out["response"]["omni"]["stages"]
    assert len(omni_stages) == 6  # format_response 只拿得到前 6 段, 这是设计口径
    assert [s["stage"] for s in omni_stages] == list(ens.STAGES)[:-1]
    assert omni_stages is not out["stages"]  # 快照副本, 不是活引用
    # 再脱敏一次也不会让段数变化: 响应形状与"有没有再深拷贝一次"无关
    rescrubbed = ens.scrub_payload(out["response"])
    assert [s["stage"] for s in rescrubbed["omni"]["stages"]] == list(ens.STAGES)[:-1]
    assert ens.find_payload_paths(out["response"]) == []  # 红线①: 出网视图零载荷
    # 无视频/图片/音频请求下 Stage-3/4/5 也必须是 correct(与 no_document 同构的
    # "本模态无输入"), 否则任何不带这些模态的调用都会被顶层 success=False 误报成
    # 整条流水线失败 —— 绝大多数线上请求都是纯文本+文档。
    vid = next(s for s in out["stages"] if s["stage"] == "video_preprocessor")
    assert vid["ok"] is True and vid["verdict"] == "correct"
    assert "video_parse=NO_VIDEO" in vid["detail"]
    vis = next(s for s in out["stages"] if s["stage"] == ens.STAGE_VISION)
    assert vis["ok"] is True and vis["verdict"] == "correct"
    assert "image_parse=NO_IMAGE" in vis["detail"]
    aud = next(s for s in out["stages"] if s["stage"] == ens.STAGE_AUDIO)
    assert aud["ok"] is True and aud["verdict"] == "correct"
    assert "audio_parse=NO_AUDIO" in aud["detail"]


# =================================================================== Stage-3 video_preprocessor
def _video_bytes(tmp_path) -> bytes:
    """真造一段 16 帧 64x48 的 mp4v 短片(不 mock 解码器: mock 掉的解码等于没测)

    为什么必须落文件再读回: cv2.VideoCapture 只吃路径不吃 bytes, 而 vps.decode_video
    内部正是"bytes → tempfile → VideoCapture"。这里直接写文件再 read_bytes, 得到的
    就是调用方真实会传进来的那串二进制(本机实测 1690B)。vps 刻意不设 1024B 体积
    下限(见其 docstring"三处刻意不照搬"①), 故短片低于 dps 门槛也能正常解码。
    """
    cv2 = pytest.importorskip("cv2", reason="视频档用例需要 OpenCV")
    np = pytest.importorskip("numpy", reason="视频档用例需要 numpy")
    path = tmp_path / "sample_video.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 8.0, (64, 48))
    assert writer.isOpened(), "cv2 VideoWriter 打不开, 本机没有可用的 mp4v 编码器"
    for i in range(16):
        writer.write(np.full((48, 64, 3), (i * 15) % 256, dtype=np.uint8))
    writer.release()
    raw = path.read_bytes()
    assert raw, "写出的视频是空的"
    return raw


def _body_with_video(tmp_path, text: str = "视频里有什么？") -> dict:
    return {
        "request_id": "req_p2_video",
        "messages": [{"role": "user", "content": text}],
        "video": {"source_id": "clip_p2", "uri": "oss://videos/p2.mp4",
                  "bytes": _b64(_video_bytes(tmp_path))},
        "metadata": {"tenant_id": "tenant_p2"},
    }


def _frames_with_text() -> list[dict]:
    """三帧: 高置信文本 / 低置信文本 / 空文本 —— 覆盖 frames_to_prompt 三条分支"""
    return [
        vps.make_frame(index=0, sample_index=0, time_sec=0.0, width=64, height=48,
                       text="合同封面", confidence=0.91, ocr_applied=True,
                       ocr_engine="winsdk", source_uri="oss://v.mp4", source_id="s1"),
        vps.make_frame(index=1, sample_index=1, time_sec=0.5, width=64, height=48,
                       text="模糊字幕", confidence=0.10, ocr_applied=True,
                       ocr_engine="winsdk"),
        vps.make_frame(index=2, sample_index=2, time_sec=1.0, width=64, height=48),
    ]


def test_video_stage_without_video_is_correct_not_failure():
    """红线②/③: 「本次没带视频」必须是 correct + NO_VIDEO, 不是失败也不是空 dict"""
    plan = ens.route_modalities({"messages": [{"role": "user", "content": "你好"}]})
    assert plan["enable_video"] is False
    assert plan["video"] == {}   # 与 document 的 8 键空壳不同构: 视频侧无解析参数
    result = ens.run_video_stage(plan)
    assert result["frames"] == []
    meta = result["meta"]
    assert sorted(meta) == [
        "confidence_min", "decode_backend", "degraded", "duration_sec", "elapsed_ms",
        "errors", "fps", "frame_count_total", "frames_decoded", "frames_scanned",
        "height", "ocr_engine", "ocr_frames", "parsed_at", "source_id", "source_uri",
        "stride", "success", "tenant_id", "video_id", "video_parse", "width",
    ]
    assert meta["video_parse"] == vps.VIDEO_NO_INPUT == "NO_VIDEO"
    assert meta["success"] is True
    assert meta["degraded"] == ["no_video_in_request"]
    assert meta["errors"] == []
    assert meta["ocr_engine"] == "none"        # 红线③: 任何路径都不留空串
    assert meta["confidence_min"] is None      # 没做 OCR ⇒ 不编一个置信度
    assert vps.VIDEO_NO_INPUT not in vps.VIDEO_FAILED


def test_video_stage_declared_but_bytes_missing_is_explicit_failure():
    """声明了视频却拿不到二进制 → 显式 VIDEO_ERROR, 审计字段照实透传"""
    plan = {"enable_video": True, "tenant_id": "t1",
            "video": {"uri": "oss://v.mp4", "source_id": "s1"}}
    result = ens.run_video_stage(plan)
    meta = result["meta"]
    assert result["frames"] == []
    assert meta["success"] is False
    assert meta["video_parse"] == "VIDEO_ERROR"
    assert meta["errors"] == ["video_bytes_missing"]
    assert meta["degraded"] == ["video_bytes_missing"]
    assert (meta["source_uri"], meta["source_id"], meta["tenant_id"]) == (
        "oss://v.mp4", "s1", "t1")
    assert meta["video_parse"] in vps.VIDEO_FAILED  # ⇒ incorrect ⇒ degraded 点亮


def test_video_stage_bad_bytes_type_fails_closed_instead_of_raising():
    """fail-closed 回归钉: 非法 bytes 类型必须产显式失败态, 而不是抛 TypeError

    这条是真实缺陷的回归钉。原先 vps.decode_video 的类型闸门只写
    `isinstance(video_bytes, str)`, int/dict 会一路落到 tempfile 的 fh.write()
    上抛 TypeError —— 直接违背该函数"永不抛异常"的承诺(安全硬规则强制项③),
    也让它自己 docstring 档位表里声明的这一档永远走不到。现改为
    "非 None 且非 bytes 家族即拒", 断言值取自修复后的实测真值。
    """
    result = ens.run_video_stage({"enable_video": True, "video": {"bytes": 12345}})
    meta = result["meta"]
    assert result["frames"] == []
    assert meta["success"] is False
    assert meta["video_parse"] == "VIDEO_ERROR"
    assert meta["errors"] == ["video_bytes_not_str_or_bytes"]
    assert meta["degraded"] == ["no_video_payload"]
    for bad in (12345, {"a": 1}, ["x"]):     # 直接打内核也一样: 都不许抛
        inner = vps.decode_video(video_bytes=bad)
        assert inner["frames"] == []
        assert inner["meta"]["errors"] == ["video_bytes_not_str_or_bytes"]


def test_video_stride_and_suffix_helpers():
    """抽帧步长与落盘后缀是两个纯函数, 单独钉死(真视频用例挂了才分得清是谁的锅)"""
    assert vps._stride_of(100, 16, None) == 7      # ceil(100/16)
    assert vps._stride_of(100, 16, 5) == 5         # 显式步长优先
    assert vps._stride_of(0, 16, None) == 1        # 容器没报帧数 ⇒ 宁多扫不漏帧
    assert vps._stride_of(10, 0, None) == 1
    assert vps._suffix_for("oss://a/b.MOV") == ".mov"
    assert vps._suffix_for("oss://a/b.exe") == ".mp4"  # 白名单外一律 .mp4
    assert vps._suffix_for("") == ".mp4"


def test_video_stage_decodes_real_mp4_and_reports_every_counter(tmp_path):
    """真解码: 16 帧 64x48@8fps 全部计数逐键对齐(值取自本机实测, 不是推断)"""
    plan = ens.route_modalities(_body_with_video(tmp_path))
    assert plan["enable_video"] is True
    assert plan["modalities"] == ["text", "video"]
    assert sorted(plan["video"]) == ["bytes", "source_id", "uri"]  # body 原样透传
    result = ens.run_video_stage(plan)
    frames, meta = result["frames"], result["meta"]
    assert meta["success"] is True and meta["errors"] == [] and meta["degraded"] == []
    assert meta["video_parse"] == "FRAMES_EXTRACTED"
    assert meta["decode_backend"] == "opencv"
    assert (meta["frame_count_total"], meta["frames_scanned"],
            meta["frames_decoded"]) == (16, 16, 16)
    assert (meta["duration_sec"], meta["fps"]) == (2.0, 8.0)
    assert (meta["width"], meta["height"], meta["stride"]) == (64, 48, 1)
    assert meta["ocr_engine"] == "none" and meta["ocr_frames"] == 0
    assert meta["confidence_min"] is None    # 没做 OCR ⇒ 没有置信度可报, 不许编一个
    assert meta["source_id"] == "clip_p2"
    assert meta["source_uri"] == "oss://videos/p2.mp4"
    assert meta["tenant_id"] == "tenant_p2"
    assert len(frames) == 16
    assert sorted(frames[0]) == [
        "confidence", "frame_id", "height", "index", "ocr_applied", "ocr_engine",
        "sample_index", "source_id", "source_uri", "text", "time_sec", "width",
    ]
    assert frames[0]["index"] == 0 and frames[0]["sample_index"] == 0
    assert frames[0]["time_sec"] == 0.0
    assert frames[0]["ocr_applied"] is False and frames[0]["ocr_engine"] == "none"
    assert frames[0]["text"] == "" and frames[0]["confidence"] == 0.0
    assert [f["index"] for f in frames] == list(range(16))   # stride=1 ⇒ 全序保留
    assert ens.find_payload_paths(frames) == []              # 红线①: 帧在类型上无像素


def test_video_garbage_bytes_reports_failed_decode_not_empty_frames():
    """损坏/非视频字节 → FAILED_DECODE + 可读错因, 而不是"这视频没内容"

    errors[0] 只能用 startswith 断言: 里面带的是 vps 落盘用的 tempfile 随机名
    (videoparse_xxxxxxxx.mp4), 每次运行都不同, 写全等断言必挂。
    """
    result = vps.decode_video(video_bytes=b"%PDF-1.4 not a video at all" * 40)
    meta = result["meta"]
    assert result["frames"] == []
    assert meta["success"] is False
    assert meta["video_parse"] == "FAILED_DECODE"
    assert len(meta["errors"]) == 1
    assert meta["errors"][0].startswith("video_open_failed: videoparse_")
    assert meta["degraded"] == ["decode_failed"]
    assert meta["frames_decoded"] == 0


def test_video_audit_and_summary_line_are_stable_contracts(tmp_path):
    """omni.video 的 19 键与摘要行文案是对外契约, 改一个字符都要在这里红一次"""
    plan = ens.route_modalities(_body_with_video(tmp_path))
    result = ens.run_video_stage(plan)
    audit = ens.video_audit(result["meta"], result["frames"])
    assert list(audit) == [
        "video_parse", "decode_backend", "video_id", "duration_sec", "fps", "width",
        "height", "frame_count_total", "frames_scanned", "frames_decoded", "stride",
        "ocr_engine", "ocr_frames", "confidence_min", "video_frame_count",
        "parse_error", "degraded", "errors", "elapsed_ms",
    ]
    assert audit["video_frame_count"] == 16 == audit["frames_decoded"]
    assert audit["parse_error"] == ""
    # 两个计数分开报: video_frame_count 是**实际交出去**的帧数, frames_decoded 是
    # 解析阶段的账。合一会让"解开了但被调用方丢弃"这种事故在审计里消失。
    assert ens.video_audit(result["meta"], [])["video_frame_count"] == 0
    assert ens.video_audit(result["meta"], [])["frames_decoded"] == 16
    assert vps.video_summary_line(result["meta"]) == (
        "[视频·FRAMES_EXTRACTED] 64x48, 2.0s@8.0fps, 总帧 16, 抽帧 16(步长 1)")
    assert vps.video_summary_line({}).startswith("[视频·NO_VIDEO] 0x0, 0.0s@0.0fps")


def test_frames_to_prompt_filters_low_confidence_and_empty_text():
    """进 Prompt 的只有帧文本, 低置信/空文本帧要被丢掉(红线① 的另一半)"""
    assert vps.frames_to_prompt(_frames_with_text()) == ["[第0帧·0.0s·winsdk] 合同封面"]
    assert vps.frames_to_prompt(_frames_with_text(), 0.05) == [
        "[第0帧·0.0s·winsdk] 合同封面", "[第1帧·0.5s·winsdk] 模糊字幕"]
    assert vps.frames_to_prompt([]) == []
    assert vps.frames_to_prompt([{"text": "不是帧记录"}, "垃圾"]) == []


def test_compose_prompt_video_section_two_branches():
    """视频段两档: 有帧文本 → 摘要行 + 帧行; 无帧文本但解开了 → 只留摘要行

    第二档是红线② 的直接落点: 少了这一行, "视频解开了却一帧文本都没有" 会被
    读成 "没传视频", 正是静默失败。
    """
    summary = "[视频·FRAMES_EXTRACTED] 64x48, 0.5s@2.0fps, 总帧 1, 抽帧 1(步长 1)"
    meta = vps.empty_meta(video_parse="FRAMES_EXTRACTED", success=True)
    meta.update(frames_decoded=1, frame_count_total=1, width=64, height=48,
                duration_sec=0.5, fps=2.0, stride=1)
    with_text = ens.compose_prompt("问题", [], [], video_frames=_frames_with_text(),
                                   video_meta=meta)
    assert ("【视频内容】\n" + summary + "\n[第0帧·0.0s·winsdk] 合同封面") in with_text
    no_text = ens.compose_prompt("问题", [], [], video_frames=[], video_meta=meta)
    assert ("【视频内容】\n" + summary) in no_text
    assert "第0帧" not in no_text
    absent = ens.compose_prompt("问题", [], [], video_frames=[],
                                video_meta=vps.empty_meta())
    assert "【视频内容】" not in absent     # 既没帧也没解码 ⇒ 整段不出现
    assert "【问题】问题" in absent


def test_video_capability_reports_real_backends(monkeypatch):
    """capability 必须如实上报(fail-closed: 不谎报可用), 15 键是观测面契约"""
    for key in (vps._ENV_MAX_FRAMES, vps._ENV_STRIDE,
                vps._ENV_ENABLE_OCR, vps._ENV_OCR_LANG):
        monkeypatch.delenv(key, raising=False)   # 环境不许悄悄改 defaults
    cap = vps.capability()
    assert sorted(cap) == [
        "checked_at", "decode_backend", "decode_backend_version", "decode_ready",
        "defaults", "degraded", "ffmpeg_builtin", "ffmpeg_cmd", "ffprobe_cmd",
        "numpy_version", "ocr_engine_source", "ocr_engines", "ocr_ready",
        "success", "writer_backend",
    ]
    assert cap["success"] is True
    assert cap["ocr_engine_source"] == "document_parser_service"  # 不另起 OCR 降级链
    assert sorted(cap["defaults"]) == ["enable_ocr", "max_frames", "ocr_lang", "stride"]
    assert cap["defaults"] == {"max_frames": 16, "stride": 0,
                               "enable_ocr": False, "ocr_lang": "chi_sim+eng"}
    # 本机真值: cv2 内建 FFMPEG 可用, 但系统级 ffmpeg/ffprobe 二进制不在 PATH。
    # 故 ffmpeg_cmd 恒为空不是缺陷, 把它谎报成"不可用"才会误导排障。
    if cap["decode_backend"]:
        assert cap["decode_backend"] == "opencv" and cap["decode_ready"] is True
        assert cap["writer_backend"] == "opencv"


def test_run_ensemble_with_video_keeps_ledger_and_red_lines(tmp_path, docparse_home):
    """全链路带视频: 7 段台账 / omni.video / 红线①②③ 一起验(端到端验收门)"""
    assert docparse_home is not None
    out = ens.run_ensemble(_body_with_video(tmp_path), evidence=[],
                           answer_text="视频里没有台词。")
    assert [s["stage"] for s in out["stages"]] == list(ens.STAGES)
    assert [s["verdict"] for s in out["stages"]] == ["correct"] * 7
    assert all(s["ok"] is True for s in out["stages"])
    assert out["success"] is True and out["verdict"] == "correct"
    assert out["stage_plan"]["modalities"] == ["text", "video"]
    assert out["doc_blocks"] == []                     # 本次没带文档
    assert out["meta"]["doc_parse"] == "NO_DOCUMENT"
    assert len(out["video_frames"]) == 16
    assert out["video_meta"]["video_parse"] == "FRAMES_EXTRACTED"
    vid_stage = next(s for s in out["stages"] if s["stage"] == ens.STAGE_VIDEO)
    assert vid_stage["detail"] == (
        "video_parse=FRAMES_EXTRACTED; frames=16; ocr_engine=none; backend=opencv")
    omni = out["response"]["omni"]
    assert sorted(omni) == [
        "audio", "doc", "evidence_count", "formatted_at", "image", "modalities",
        "prompt_chars", "request_id", "stage_plan", "stages", "store", "tenant_id",
        "trace_id", "video",
    ]
    assert omni["video"]["video_parse"] == "FRAMES_EXTRACTED"
    assert omni["video"]["video_frame_count"] == 16
    assert omni["video"]["decode_backend"] == "opencv"
    assert len(omni["stages"]) == 6                    # format_response 只见前 6 段
    assert out["response"]["degraded"] is False        # 红线②: 全绿不得误报降级
    # 红线②: 视频故障只点亮 degraded, 不写文档降级前缀(用户裁定④)
    bad = ens.run_ensemble({"messages": [{"role": "user", "content": "看视频"}],
                            "video": {"uri": "oss://v.mp4"}},
                           evidence=[], answer_text="无法解析。")
    assert bad["success"] is False
    assert bad["response"]["degraded"] is True
    content = bad["response"]["choices"][0]["message"]["content"]
    assert not content.startswith("【本地降级模式】")
    assert bad["response"]["omni"]["video"]["video_parse"] == "VIDEO_ERROR"
    assert bad["response"]["omni"]["doc"]["doc_parse"] == "NO_DOCUMENT"  # 不串味
    bad_vid = next(s for s in bad["stages"] if s["stage"] == ens.STAGE_VIDEO)
    assert bad_vid["ok"] is False and bad_vid["verdict"] == "incorrect"
    # 红线①: 出网视图与帧记录都零载荷
    assert ens.find_payload_paths(out["response"]) == []
    assert ens.find_payload_paths(out["video_frames"]) == []
    assert ens.find_payload_paths(out["stage_plan"]) == []


# ============================================ Stage-4 vision / Stage-5 audio 端到端
def _png_bytes() -> bytes:
    """真造一张 PNG(不 mock 像素后端: mock 掉的解码等于没测)

    刻意选 64x48 纯色 RGB(200,30,30): 纯色让 channel_std 与 edge_density 恒为 0,
    channel_mean 就是 200/255, 30/255, 30/255 —— stats 的每个数字都可复算。预处理链
    一旦悄悄改了归一化口径或通道顺序(最典型: cv2 的 BGR 与 PIL 的 RGB 混用), 端到端
    断言立刻变红, 而不是让一张语义不明的图静默通过。
    """
    image = pytest.importorskip("PIL.Image", reason="真 PNG 夹具需要 Pillow")
    buf = io.BytesIO()
    image.new("RGB", (64, 48), (200, 30, 30)).save(buf, format="PNG")
    raw = buf.getvalue()
    assert raw.startswith(b"\x89PNG"), "夹具不是合法 PNG"
    return raw


def _wav_bytes() -> bytes:
    """真造一段 WAV(stdlib wave, 零第三方依赖)

    为什么只能用 stdlib: 本机实测 soundfile / librosa / scipy 全缺, 而
    audio_preprocessor_service 的探针唯一零依赖解码路径就是 wave —— 用第三方造夹具
    会得到「夹具造得出、服务读不了」的假绿(测的是夹具的能力, 不是生产链路)。
    1.0s / 16kHz / mono / 16bit 的 440Hz 正弦、振幅 12000, 样本由 math.sin 生成 ⇒
    rms / peak 是确定值, 可以在端到端断言里钉死到小数点后 6 位。
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / 16000)))
            for i in range(16000)))
    raw = buf.getvalue()
    assert len(raw) == 44 + 16000 * 2, "夹具 WAV 长度漂移(44B 头 + 32000B 样本)"
    return raw


def _body_with_image_audio(text: str = "这张图和这段音频说了什么？") -> dict:
    return {
        "request_id": "req_p2_mm",
        "messages": [{"role": "user", "content": text}],
        "images": [{"source_id": "img_p2", "uri": "oss://images/p2.png",
                    "bytes": _b64(_png_bytes())}],
        "audio": {"source_id": "aud_p2", "uri": "oss://audio/p2.wav",
                  "bytes": _b64(_wav_bytes())},
        "metadata": {"tenant_id": "tenant_p2"},
    }


def test_run_vision_stage_missing_payload_is_explicit_failure():
    """红线②: enable_image=True 但 images 为空 ⇒ 显式失败态, 不是静默空产出

    这条分支端到端跑不到(router 只在真有载荷时才置 enable_image), 但它是
    「上游契约破损」的唯一可见面: 若在这里返回空 features + success=True,
    调用方会以为「图片没内容」而不是「图片没送到」。
    """
    res = ens.run_vision_stage({"enable_image": True, "images": [], "tenant_id": "tenant_p2"})
    meta = res["meta"]
    assert res["features"] == []
    assert meta["success"] is False
    assert meta["image_parse"] == ves.IMAGE_PARSE_ERROR
    assert meta["errors"] == ["image_payload_missing"]
    assert meta["degraded"] == ["image_payload_missing"]


def test_run_audio_stage_decodes_b64_and_rewrites_document_worded_errors(docparse_home):
    """Stage-5 刻意与 Stage-3 不同: base64 str 必须在本层解成 bytes

    aps.parse_audio 的类型闸门把 str 直接判为上游契约破损, 所以解码只能发生在这一层。
    而 _decode_b64 的错因文案是**文档口径**(document_bytes_*), 必须改写成音频口径,
    否则 omni.audio.parse_error 会把音频故障报成文档故障 —— 审计串味。
    """
    assert docparse_home is not None
    plan = {"enable_audio": True, "tenant_id": "tenant_p2",
            "audio": {"bytes": 12345, "uri": "oss://audio/p2.wav", "source_id": "aud_p2"}}
    meta = ens.run_audio_stage(plan)["meta"]
    assert meta["success"] is False
    assert meta["audio_parse"] == aps.AUDIO_PARSE_ERROR
    assert meta["errors"] == ["audio_bytes_not_str_or_bytes"]
    # int 载荷**绕过**了 ensemble 的 _missing_audio_result(raw is None 才走那条),
    # 直接由 aps 的类型闸门定性 ⇒ degraded 标签取自 aps(no_audio_payload),
    # 不是 ensemble 的 audio_bytes_missing。两个标签各有归属, 不能混写。
    assert meta["degraded"] == ["no_audio_payload"]
    assert meta["source_uri"] == "oss://audio/p2.wav"
    assert meta["source_id"] == "aud_p2"
    bad = ens.run_audio_stage({"enable_audio": True, "audio": {"bytes": "abc"}})["meta"]
    assert len(bad["errors"]) == 1
    assert "base64_decode_failed" in bad["errors"][0]
    assert "document_bytes" not in bad["errors"][0]   # 不得把音频故障报成文档故障
    # 合法 base64 必须被解开并交给 aps(探针真值: 本档 FAILED_NO_ASR, 探针齐、转写零)
    ok = ens.run_audio_stage({"enable_audio": True, "audio": {"bytes": _b64(_wav_bytes())}})
    assert ok["segments"] == []
    assert ok["meta"]["audio_parse"] == aps.AUDIO_FAILED_NO_ASR
    assert ok["meta"]["probe_backend"] == "wave"
    assert ok["meta"]["sample_rate"] == 16000


def test_run_ensemble_with_image_and_audio_keeps_ledger_and_red_lines(docparse_home):
    """全链路带图 + 音: 7 段台账 / omni.image / omni.audio / 红线①②③ 一起验

    本机真值(实跑探针取得, 不是期望值): 视觉侧无编码器权重(torch / transformers /
    safetensors / huggingface_hub 全缺)⇒ image_parse=FAILED_NO_WEIGHTS; 音频侧无 ASR
    后端(whisper / faster_whisper 全缺)⇒ audio_parse=FAILED_NO_ASR。两段都 success=False,
    于是顶层 verdict=incorrect、response.degraded=True —— 这正是红线②要的:
    「后端不在」必须看得见, 绝不能返回 200 + 空产出假装解析成功。
    """
    assert docparse_home is not None
    out = ens.run_ensemble(_body_with_image_audio(), evidence=[], answer_text="无法解析。")
    assert [s["stage"] for s in out["stages"]] == list(ens.STAGES)
    assert [s["verdict"] for s in out["stages"]] == [
        "correct", "correct", "correct", "incorrect", "incorrect", "correct", "correct",
    ]
    vis = next(s for s in out["stages"] if s["stage"] == ens.STAGE_VISION)
    aud = next(s for s in out["stages"] if s["stage"] == ens.STAGE_AUDIO)
    assert vis["ok"] is False and vis["verdict"] == "incorrect"
    assert vis["detail"] == (
        "image_parse=FAILED_NO_WEIGHTS; features=1; "
        "pixel_backend=opencv; encode_backend=none")
    assert aud["ok"] is False and aud["verdict"] == "incorrect"
    assert aud["detail"] == (
        "audio_parse=FAILED_NO_ASR; segments=0; asr_engine=none; probe_backend=wave")

    assert out["success"] is False and out["verdict"] == "incorrect"
    # meta 是**文档侧**的 meta: 本次没带 document, 故它 success=True + NO_DOCUMENT。
    # 顶层 success 取的是「各模态是否都自洽」, 两者不同源不是矛盾, 是刻意分层。
    assert out["meta"]["doc_parse"] == "NO_DOCUMENT" and out["meta"]["success"] is True

    omni = out["response"]["omni"]
    assert omni["modalities"] == ["audio", "image", "text"]
    assert omni["doc"]["doc_parse"] == "NO_DOCUMENT"      # 不串味: 图/音故障不污染文档档
    # --- omni.image: 观测面 16 键契约
    assert sorted(omni["image"]) == [
        "degraded", "elapsed_ms", "encode_backend", "errors", "feature_dim",
        "feature_norm_min", "image_feature_count", "image_id", "image_parse",
        "images_decoded", "images_encoded", "images_total", "model_ready",
        "parse_error", "pixel_backend", "stats_collected",
    ]
    img = omni["image"]
    assert img["image_parse"] == "FAILED_NO_WEIGHTS"
    assert img["pixel_backend"] == "opencv"      # 预处理真跑了
    assert img["encode_backend"] == "none"       # 但编码器不在(红线③: 无则填 none)
    assert img["model_ready"] is False
    assert (img["images_total"], img["images_decoded"], img["images_encoded"]) == (1, 1, 0)
    assert img["image_feature_count"] == 1       # 无权重也产 1 条带 stats 的诚实记录
    assert img["feature_dim"] == 0 and img["feature_norm_min"] is None
    assert img["stats_collected"] == 1
    assert img["degraded"] == ["no_encoder_weights"] and img["errors"] == []
    assert img["parse_error"] == ""
    # --- omni.audio: 观测面 20 键契约
    assert sorted(omni["audio"]) == [
        "asr_engine", "audio_id", "audio_parse", "channels", "confidence_min",
        "degraded", "diarization_engine", "duration_sec", "elapsed_ms", "errors",
        "frames_read", "parse_error", "peak", "probe_backend", "rms",
        "sample_rate", "sampwidth", "segment_count", "segment_count_out",
        "transcribed",
    ]
    au = omni["audio"]
    assert au["audio_parse"] == "FAILED_NO_ASR"
    assert au["probe_backend"] == "wave"         # stdlib 探针真跑通
    assert au["asr_engine"] == "none" and au["diarization_engine"] == "none"  # 红线③
    assert (au["sample_rate"], au["channels"], au["sampwidth"]) == (16000, 1, 2)
    assert au["duration_sec"] == 1.0 and au["frames_read"] == 16000
    # 440Hz 正弦 + 振幅 12000 的确定值: 探针读的是真样本, 不是伪造的元数据
    assert au["rms"] == 0.258937 and au["peak"] == 0.366211
    assert au["transcribed"] is False
    assert (au["segment_count"], au["segment_count_out"]) == (0, 0)
    assert au["degraded"] == ["no_asr_backend"]
    assert au["errors"] == ["no_asr_backend: whisper_and_faster_whisper_missing"]
    assert au["parse_error"] == "no_asr_backend: whisper_and_faster_whisper_missing"

    # --- 红线②: 图/音故障只点亮 degraded, 不写文档降级前缀(用户裁定④)
    assert out["response"]["degraded"] is True
    content = out["response"]["choices"][0]["message"]["content"]
    assert content == "无法解析。"
    assert not content.startswith("【本地降级模式】")

    # --- prompt: 两段都在, 且只报事实、不编造画面/台词内容
    prompt = out["prompt"]
    assert "【图片内容】" in prompt and "【音频内容】" in prompt
    assert "语义向量 未产出(no_encoder_weights)" in prompt   # 不伪造 embedding
    assert "FAILED_NO_ASR" in prompt and "转写 0 段" in prompt  # 不谎报已转写
    assert "亮度 0.3399" in prompt and "边缘密度 0.0" in prompt  # stats 是可复算客观量

    # --- 模态产物: 特征记录 13 键、零载荷; 音频零段
    assert len(out["image_features"]) == 1 and out["audio_segments"] == []
    feat = out["image_features"][0]
    assert sorted(feat) == [
        "bytes_len", "encoded", "feature_dim", "height", "image_id", "index",
        "mode", "source_id", "source_uri", "stats", "vector", "vector_norm", "width",
    ]
    assert feat["encoded"] is False and feat["vector"] == [] and feat["vector_norm"] is None
    assert (feat["width"], feat["height"], feat["mode"]) == (64, 48, "RGB")
    assert feat["source_id"] == "img_p2" and feat["source_uri"] == "oss://images/p2.png"
    assert feat["bytes_len"] == len(_png_bytes())
    assert feat["stats"]["channel_mean"] == [0.7843, 0.1176, 0.1176]
    assert feat["stats"]["channel_std"] == [0.0, 0.0, 0.0]

    # --- 红线①: 出网视图 / 特征记录 / 音频段 / stage_plan 全部零载荷, prompt 不含原图
    assert ens.find_payload_paths(out["response"]) == []
    assert ens.find_payload_paths(out["image_features"]) == []
    assert ens.find_payload_paths(out["audio_segments"]) == []
    assert ens.find_payload_paths(out["stage_plan"]) == []
    assert _b64(_png_bytes()) not in prompt and _b64(_wav_bytes()) not in prompt
