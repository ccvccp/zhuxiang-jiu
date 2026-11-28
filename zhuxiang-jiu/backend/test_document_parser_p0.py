"""多模态文档解析 · P0 测试(解析内核: 能力探测 / 块构造 / 白名单 / G1-G6 / fail-closed)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_document_parser_p0.py -q -o log_cli=false

验收口径(铁规则①「以正确为标准」): 本文件与生产代码同受 ruff 判罚 ——
测试自己写脏了, 门禁就过不去。这是刻意的: 门禁不能只判生产代码而放过验证代码。

OCR 确定性口径
------------------------------------------------------------------
    本机 tesseract 二进制不在 PATH, 唯一真实可用引擎是 winsdk(zh-CN),
    但真跑 OCR 一次 ~0.6s 且识别文本随渲染抖动 => 断言不可复现。
    故 OCR 相关用例一律 monkeypatch dps.ocr_image 打桩, 只验**编排逻辑**
    (何时调、传什么、拿回什么、失败怎么记账); 「引擎是否真的可用」由
    test_capability_reports_truthfully 单独验诚实性, 不验识别质量。

夹具口径: pymupdf insert_text 默认 Base14 字体不含 CJK, 中文会渲染成
    `··`(实测踩过), 故所有中文文本必须显式 fontname="china-s"。
"""
import json
import os
import tempfile
from pathlib import Path

import pymupdf
import pytest

import services.document_parser_service as dps

DOC_TEXT = "合同编号 ZX-2026-001 金额 CNY 128,000.00"


def _outside_winini() -> Path:
    """白名单外的真实文件(路径穿越负向样本): %SystemRoot%\\win.ini

    不用 pytest 临时目录当负向样本: tmp_path 本身就在 tempfile.gettempdir() 内,
    而 tempdir 是 _allowed_roots() 的默认成员, 拿它断言"不可达"必然自相矛盾。
    """
    return Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "win.ini"


# =============================================================== 夹具: 造 PDF
def _pdf(*builders) -> bytes:
    """按页构造器序列造一份真 PDF(不是伪造字节, 保证走真实解析链)

    metadata 撑体积是必需的: 纯空白页文档的 pymupdf 输出不足 1024B, 会先撞
    parse_document 的 file_too_small 守卫而根本走不到页循环。metadata 不产生
    页文本, 因此不破坏 blank_page 判定。
    """
    doc = pymupdf.open()
    for build in builders:
        build(doc.new_page())
    doc.set_metadata({"title": "x" * 2000, "author": "docparse-p0"})
    data = doc.tobytes()
    doc.close()
    return data


def _text_page(text: str):
    def build(page) -> None:
        page.insert_text((72, 100), text, fontname="china-s", fontsize=14)
    return build


def _blank_page():
    def build(page) -> None:
        pass
    return build


def _png_bytes() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 240, 90))
    pix.clear_with(255)
    return pix.tobytes("png")


def _image_page():
    """扫描页: 无文字层但有嵌入图像 => img_count > 0, 必须进 OCR"""
    def build(page) -> None:
        page.insert_image(pymupdf.Rect(72, 120, 400, 250), stream=_png_bytes())
    return build


def _mixed_page(text: str):
    """G5 混合页: 文本层 + 图上文字(盖章扫描件形态)"""
    def build(page) -> None:
        page.insert_text((72, 100), text, fontname="china-s", fontsize=14)
        page.insert_image(pymupdf.Rect(72, 300, 400, 430), stream=_png_bytes())
    return build


def _table_page():
    """G1 表格页: 真实 stroke 线框(lines 策略靠几何, 不靠字符对齐)

    2 行 x 2 列: 外框 draw_rect + 中间竖线 + 中间横线, 单元格文字用 china-s。

    列宽必须按 china-s 的字宽预算(实测踩过): 该字体的 Latin 字形接近全宽,
    ~10.2pt/字符 @ fontsize=10, 故 "CNY 128,000.00"(14 字符)需 ~143pt。
    单元格比文字窄时, pdfplumber 只收 cell 矩形内的字符 => 溢出部分被静默裁掉
    (实测截成 "CNY 128,0")。所以第二列留 176pt, 并把字号降到 9 再留冗余。
    """
    def build(page) -> None:
        left, top, right, bottom = 72.0, 100.0, 440.0, 180.0
        mid_x, mid_y = (left + right) / 2, (top + bottom) / 2
        black = (0, 0, 0)
        page.draw_rect(pymupdf.Rect(left, top, right, bottom), color=black, width=1)
        page.draw_line(pymupdf.Point(mid_x, top), pymupdf.Point(mid_x, bottom), color=black, width=1)
        page.draw_line(pymupdf.Point(left, mid_y), pymupdf.Point(right, mid_y), color=black, width=1)
        cells = (((80, 125), "项目"), ((264, 125), "金额"),
                 ((80, 165), "服务费"), ((264, 165), "CNY 128,000.00"))
        for pos, value in cells:
            page.insert_text(pos, value, fontname="china-s", fontsize=9)
    return build


@pytest.fixture()
def docparse_home(tmp_path, monkeypatch):
    """硬隔离: DB 落 tmp_path, 并清掉一切会改变判定分支的 env"""
    monkeypatch.setenv("DOCPARSE_HOME", str(tmp_path))
    for key in (dps._ENV_MAX_PAGES, dps._ENV_OCR_LANG, dps._ENV_OCR_DPI,
                dps._ENV_TABLE_STRATEGY, dps._ENV_ENABLE_OCR, dps._ENV_HYBRID_OCR,
                dps._ENV_WINOCR_LANG, dps._ENV_ALLOW_ROOTS, dps._ENV_TESSERACT_CMD,
                "DOCPARSE_PG_DSN", "DOCPARSE_PG_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    yield tmp_path


def _stub_ocr(monkeypatch, *, text="", engine="", conf=0.0, error=""):
    """打桩 ocr_image, 返回调用记录列表(供断言"调了几次、传了什么")"""
    calls: list[tuple[int, str]] = []

    def fake(img_bytes, lang=""):
        calls.append((len(img_bytes), lang))
        return {"text": text, "engine": engine, "confidence": conf, "error": error}

    monkeypatch.setattr(dps, "ocr_image", fake)
    return calls


# =============================================================== 能力探测
def test_capability_reports_truthfully(docparse_home):
    """fail-closed(安全硬规则强制项③): 不谎报可用, degraded 与真实后端自洽"""
    cap = dps.capability()
    assert cap["success"] is True
    assert cap["text_backend"] in ("pymupdf", "pypdf")
    assert cap["render_backend"] == ("pymupdf" if cap["text_backend"] == "pymupdf" else "")
    # 诚实性核心: ocr_ready 必须严格等于"引擎列表非空", 不许一边说没引擎一边说 ready
    assert cap["ocr_ready"] is bool(cap["ocr_engines"])
    assert cap["ocr_engines"] == [e for e in (
        "tesseract" if cap["tesseract_cmd"] else "",
        "winsdk" if cap["winocr_lang"] else "") if e]
    assert ("no_ocr_engine" in cap["degraded"]) is (not cap["ocr_ready"])
    assert ("no_table_backend" in cap["degraded"]) is (not cap["table_backend"])
    assert cap["defaults"]["max_pages"] == 200
    assert cap["defaults"]["ocr_dpi"] == 150
    assert cap["defaults"]["table_strategy"] == "lines"
    assert cap["defaults"]["enable_ocr"] is True
    assert cap["defaults"]["hybrid_ocr"] is False


def test_env_helpers_clamp_and_fall_back(docparse_home, monkeypatch):
    """env 越界不抛异常只夹取; 非法值回落默认(解析入口不被环境变量打死)"""
    monkeypatch.setenv(dps._ENV_MAX_PAGES, "999999")
    assert dps._env_int(dps._ENV_MAX_PAGES, 200, 1, 5000) == 5000
    monkeypatch.setenv(dps._ENV_MAX_PAGES, "-5")
    assert dps._env_int(dps._ENV_MAX_PAGES, 200, 1, 5000) == 1
    monkeypatch.setenv(dps._ENV_MAX_PAGES, "not-a-number")
    assert dps._env_int(dps._ENV_MAX_PAGES, 200, 1, 5000) == 200
    monkeypatch.setenv(dps._ENV_ENABLE_OCR, "off")
    assert dps._env_bool(dps._ENV_ENABLE_OCR, True) is False
    monkeypatch.setenv(dps._ENV_ENABLE_OCR, "   ")
    assert dps._env_bool(dps._ENV_ENABLE_OCR, True) is True
    monkeypatch.setenv(dps._ENV_OCR_LANG, "  eng  ")
    assert dps._env_str(dps._ENV_OCR_LANG, "chi_sim+eng") == "eng"


# =============================================================== 块构造(G3)
def test_make_block_carries_block_id_and_audit_fields():
    """G3 块级主键 + G4 逐块审计字段: 6 个必备字段恒存在"""
    blk = dps.make_block(dps.BLOCK_TEXT, 3, "正文", 0.95,
                         source_uri="oss://docs/a.pdf", source_id="contract_a")
    assert len(blk["block_id"]) == 36
    assert blk["type"] == "text"
    assert blk["page"] == 3
    assert blk["content"] == "正文"
    assert blk["confidence"] == 0.95
    assert blk["source_uri"] == "oss://docs/a.pdf"
    assert blk["source_id"] == "contract_a"
    # block_id 必须逐块唯一, 否则下游块级去重/溯源直接失效
    assert blk["block_id"] != dps.make_block(dps.BLOCK_TEXT, 3, "正文", 0.95)["block_id"]


def test_make_block_clamps_confidence_and_serializes_non_str():
    """置信度夹在 [0,1] 并 round4; 非字符串 content 走 json 而不是 str()"""
    assert dps.make_block(dps.BLOCK_TEXT, 1, "x", 1.7)["confidence"] == 1.0
    assert dps.make_block(dps.BLOCK_TEXT, 1, "x", -0.4)["confidence"] == 0.0
    assert dps.make_block(dps.BLOCK_TEXT, 1, "x", 0.123456789)["confidence"] == 0.1235
    blk = dps.make_block(dps.BLOCK_TABLE, 1, [["a", "b"]], 0.88, table_index=0)
    assert json.loads(blk["content"]) == [["a", "b"]]
    assert blk["table_index"] == 0


def test_make_block_rejects_unknown_type():
    """枚举外的块类型必须炸(而不是静默落库成脏数据)"""
    with pytest.raises(ValueError, match="unknown block_type"):
        dps.make_block("video", 1, "x", 0.5)
    assert set(dps.BLOCK_TYPES) == {"text", "table", "ocr_text", "blank_page", "error", "ocr_error"}


# =============================================================== 路径白名单
def test_safe_read_path_allows_temp_and_repo_root(docparse_home):
    target = docparse_home / "a.pdf"
    target.write_bytes(_pdf(_text_page(DOC_TEXT)))
    assert dps.safe_read_path(target) == target.resolve()
    mine = Path(dps.__file__).resolve()
    assert dps.safe_read_path(mine) == mine


def test_safe_read_path_blocks_traversal(docparse_home):
    """安全硬规则⑧: 白名单外路径 = 读取原语, 必须拒"""
    outside = _outside_winini()
    with pytest.raises(ValueError, match="path_outside_allow_roots"):
        dps.safe_read_path(outside)


def test_safe_read_path_reports_missing_file_inside_root(docparse_home):
    with pytest.raises(ValueError, match="path_not_found"):
        dps.safe_read_path(docparse_home / "nope.pdf")


def test_safe_read_path_honors_extra_allow_root(docparse_home, monkeypatch):
    """env 扩展白名单必须真的改变判定(不是只把路径加进列表就完事)"""
    target = _outside_winini()
    if not target.is_file():
        pytest.skip("win.ini 不存在, 无法验证白名单扩展")
    root = target.parent
    with pytest.raises(ValueError, match="path_outside_allow_roots"):
        dps.safe_read_path(target)
    monkeypatch.setenv(dps._ENV_ALLOW_ROOTS, f"{root}{os.pathsep}  {os.pathsep}")
    roots = dps._allowed_roots()
    assert root.resolve() in roots
    # 空白项必须被跳过: 否则 "" 会被 resolve 成 cwd, 意外放开整个工作目录
    assert roots[:2] == [dps._repo_root(), Path(tempfile.gettempdir()).resolve()]
    assert len(roots) == 3
    assert dps.safe_read_path(target) == target.resolve()


# =============================================================== 表格与文本工具
def test_table_to_html_structure_and_escaping():
    rows = [["项目", "金额"], ["服务费", "CNY <128,000> & \"税\""]]
    html = dps.table_to_html(rows)
    assert html.startswith("<table><thead><tr><th>项目</th><th>金额</th></tr></thead><tbody>")
    assert "<td>CNY &lt;128,000&gt; &amp; &quot;税&quot;</td>" in html
    assert html.endswith("</tbody></table>")
    # 单引号刻意不转义: 落库走占位符绑定, 不做 HTML 属性拼接, 转义只会脏数据
    assert dps.table_to_html([["a"], ["it's"]]).count("&#39;") == 0


def test_table_to_html_empty_returns_empty_string():
    assert dps.table_to_html([]) == ""


def test_normalize_ocr_text_strips_cjk_spaces_and_blank_lines():
    """winsdk 实测会在中文间插空格(`扫描 件 正文`), 归一后必须还原"""
    raw = "  扫描 件 正文 \n\n   \n第二行  \n"
    assert dps.normalize_ocr_text(raw) == "扫描件正文\n第二行"
    assert dps.normalize_ocr_text("") == ""
    # CJK↔Latin 边界不在 _CJK_SPACE 覆盖内(前后都要求 CJK), 保留原样不猜
    assert dps.normalize_ocr_text("合同 A 号") == "合同 A 号"


# =============================================================== fail-closed
def test_parse_document_rejects_missing_bytes(docparse_home):
    res = dps.parse_document(uri="oss://docs/x.pdf", source_id="s1")
    meta, blocks = res["meta"], res["blocks"]
    assert meta["success"] is False
    assert meta["doc_parse"] == "PARSE_ERROR"
    assert meta["errors"] == ["document_bytes_missing"]
    assert (len(blocks), blocks[0]["type"]) == (1, "error")
    assert blocks[0]["source_id"] == "s1"


def test_parse_document_rejects_too_small_file(docparse_home):
    """与 omni_gateway Stage-0 同口径: <1024B 不是合法 PDF"""
    res = dps.parse_document(pdf_bytes=b"%PDF-1.4 tiny")
    assert res["meta"]["success"] is False
    assert res["meta"]["doc_parse"] == "PARSE_ERROR"
    assert res["meta"]["errors"] == ["file_too_small: 13B"]


def test_parse_document_rejects_corrupt_pdf(docparse_home):
    """红线②: 解析失败产显式 error 块而不是抛异常(调用方拿到的是数据)"""
    res = dps.parse_document(pdf_bytes=b"%PDF-1.4 " + b"\x00" * 4096, source_id="bad")
    meta = res["meta"]
    assert meta["success"] is False
    assert meta["doc_parse"] == "PARSE_ERROR"
    assert meta["errors"] and meta["errors"][0] != "document_bytes_missing"
    assert res["blocks"][0]["type"] == "error"


def test_parse_document_rejects_path_outside_allow_roots(docparse_home):
    outside = _outside_winini()
    res = dps.parse_document(path=str(outside))
    assert res["meta"]["success"] is False
    assert res["meta"]["doc_parse"] == "PARSE_ERROR"
    assert res["meta"]["blocks_hint"] == "path_rejected"
    assert res["meta"]["errors"] == ["path_outside_allow_roots"]
    assert res["blocks"][0]["type"] == "error"


def test_parse_document_accepts_path_inside_allow_root(docparse_home):
    target = docparse_home / "ok.pdf"
    target.write_bytes(_pdf(_text_page(DOC_TEXT)))
    res = dps.parse_document(path=str(target), uri="file:///ok.pdf")
    assert res["meta"]["success"] is True
    assert res["meta"]["doc_parse"] == "TEXT_LAYER"
    assert res["meta"]["source_uri"] == "file:///ok.pdf"


# =============================================================== 文字型 PDF
def test_text_layer_pdf_structured_extraction(docparse_home):
    """G3/G4: 逐块携带 block_id + source_uri + source_id + tenant_id"""
    pdf = _pdf(_text_page(DOC_TEXT), _text_page("第二页 附件清单"))
    res = dps.parse_document(pdf_bytes=pdf, uri="oss://docs/a.pdf",
                             source_id="contract_a", tenant_id="t1")
    meta, blocks = res["meta"], res["blocks"]
    assert meta["success"] is True
    assert meta["doc_parse"] == "TEXT_LAYER"
    assert meta["text_backend"] == "pymupdf"
    assert (meta["page_count"], meta["parsed_pages"]) == (2, 2)
    assert meta["truncated"] is False
    assert meta["ocr_engine"] == ""          # 红线③: 没走 OCR 就不许写引擎名
    assert meta["confidence_min"] == dps.TEXT_CONFIDENCE
    assert meta["parse_id"] and len(meta["parse_id"]) == 36
    assert [b["type"] for b in blocks] == ["text", "text"]
    assert [b["page"] for b in blocks] == [1, 2]
    assert DOC_TEXT in blocks[0]["content"]
    for b in blocks:
        assert b["source_uri"] == "oss://docs/a.pdf"
        assert b["source_id"] == "contract_a"
        assert b["tenant_id"] == "t1"
        assert b["engine"] == "pymupdf"
        assert len(b["block_id"]) == 36
    assert len({b["block_id"] for b in blocks}) == 2


def test_max_pages_truncates_and_records(docparse_home):
    """大文件保护: 截断必须留痕(红线②), 不能悄悄只解析前 N 页"""
    pdf = _pdf(*[_text_page(f"第{i}页") for i in range(1, 4)])
    res = dps.parse_document(pdf_bytes=pdf, max_pages=2)
    meta = res["meta"]
    assert (meta["page_count"], meta["parsed_pages"]) == (3, 2)
    assert meta["truncated"] is True
    assert meta["errors"] == ["truncated: 3->2"]
    assert [b["page"] for b in res["blocks"]] == [1, 2]


def test_all_blank_pages_are_marked_not_failed_silently(docparse_home):
    """全空白文档: 不是失败, 但必须显式 FAILED_NO_TEXT + all_pages_blank"""
    res = dps.parse_document(pdf_bytes=_pdf(_blank_page(), _blank_page()))
    meta = res["meta"]
    assert meta["success"] is True
    assert meta["doc_parse"] == "FAILED_NO_TEXT"
    assert meta["blank_pages"] == 2
    assert meta["errors"] == ["all_pages_blank"]
    assert meta["confidence_min"] is None     # 空白块不参与置信度统计
    assert [b["type"] for b in res["blocks"]] == ["blank_page", "blank_page"]


# =============================================================== G2 空白页
def test_blank_page_never_sent_to_ocr(docparse_home, monkeypatch):
    """G2(缺陷级): 空白页旧逻辑被当扫描页送 OCR, 页数少时把整份误判成失败"""
    calls = _stub_ocr(monkeypatch, text="不该出现", engine="stub", conf=0.9)
    pdf = _pdf(_text_page(DOC_TEXT), _blank_page())
    res = dps.parse_document(pdf_bytes=pdf, enable_ocr=True)
    meta = res["meta"]
    assert calls == []                        # 空白页压根不进 OCR
    assert meta["blank_pages"] == 1
    assert meta["ocr_pages"] == 0
    assert meta["doc_parse"] == "TEXT_LAYER"  # 未被空白页污染成 OCR_*
    assert meta["success"] is True
    assert [b["type"] for b in res["blocks"]] == ["text", "blank_page"]


# =============================================================== G1/G6 表格
def test_table_page_produces_structured_table_block(docparse_home):
    """G1 表格结构化提取 + G6 页内序号: 行列关系不再被压平成纯文本"""
    pdf = _pdf(_table_page())
    res = dps.parse_document(pdf_bytes=pdf, table_strategy="lines")
    meta, blocks = res["meta"], res["blocks"]
    tables = [b for b in blocks if b["type"] == "table"]
    assert meta["table_backend"] == "pdfplumber"
    assert meta["table_count"] == len(tables) == 1
    tbl = tables[0]
    assert tbl["table_index"] == 0            # G6
    assert tbl["engine"] == "pdfplumber"
    assert tbl["confidence"] == dps.TABLE_CONFIDENCE
    assert tbl["col_count"] == 2
    assert tbl["row_count"] == len(json.loads(tbl["content"])) >= 2
    rows = json.loads(tbl["content"])
    flat = " ".join(" ".join(r) for r in rows)
    assert "项目" in flat and "金额" in flat
    # 蓝本缺陷对照: text 策略会把 "CNY 128,000.00" 截成 "128,000.", lines 不会
    assert "CNY 128,000.00" in flat
    assert "<table>" in tbl["content_html"] and "项目" in tbl["content_html"]


def test_table_strategy_text_rejects_single_column_pseudo_tables(docparse_home):
    """text 策略门槛 ≥2列 ≥2行: 三行正文不许被切成 3x1 伪表格"""
    pdf = _pdf(_text_page("第一行 说明"), _text_page("第二行 说明"))
    res = dps.parse_document(pdf_bytes=pdf, table_strategy="text")
    assert res["meta"]["table_count"] == 0
    assert [b["type"] for b in res["blocks"]] == ["text", "text"]


# =============================================================== OCR 编排
def test_scanned_page_goes_through_ocr(docparse_home, monkeypatch):
    """扫描页(无文字层 + 有嵌图)必须进 OCR, 且 ocr_engine 如实记账(红线③)"""
    calls = _stub_ocr(monkeypatch, text="扫描 件 正文", engine="stub-engine", conf=0.66)
    pdf = _pdf(_image_page())
    res = dps.parse_document(pdf_bytes=pdf, enable_ocr=True, ocr_dpi=200, ocr_lang="chi_sim")
    meta, blocks = res["meta"], res["blocks"]
    assert len(calls) == 1
    assert calls[0][0] > 0 and calls[0][1] == "chi_sim"
    assert meta["doc_parse"] == "OCR_APPLIED"
    assert meta["ocr_engine"] == "stub-engine"
    assert meta["ocr_pages"] == 1
    assert meta["success"] is True
    assert meta["confidence_min"] == 0.66
    assert [b["type"] for b in blocks] == ["ocr_text"]
    assert blocks[0]["content"] == "扫描 件 正文"   # 归一在 ocr_image 内, 桩不重复归一
    assert blocks[0]["ocr_engine"] == "stub-engine"
    assert blocks[0]["hybrid"] is False


def test_ocr_disabled_leaves_scanned_page_as_explicit_failure(docparse_home, monkeypatch):
    """enable_ocr=False 时不许偷偷出空文本, 必须落成 FAILED_NO_TEXT + success=False"""
    calls = _stub_ocr(monkeypatch, text="不该出现", engine="stub", conf=0.9)
    res = dps.parse_document(pdf_bytes=_pdf(_image_page()), enable_ocr=False)
    meta = res["meta"]
    assert calls == []
    assert meta["doc_parse"] == "FAILED_NO_TEXT"
    assert meta["success"] is False
    assert meta["ocr_engine"] == ""
    assert meta["block_count"] == 1
    assert res["blocks"][0]["type"] == "error"
    assert res["blocks"][0]["content"] == "no_blocks_produced"


def test_render_failure_maps_to_ocr_unavailable(docparse_home, monkeypatch):
    """OCR_UNAVAILABLE 的唯一触发路径: 渲染不出图(不是引擎没文本)"""
    ocr_calls = _stub_ocr(monkeypatch, text="不该出现", engine="stub", conf=0.9)
    monkeypatch.setattr(dps, "_render_page_png", lambda page, dpi: b"")
    res = dps.parse_document(pdf_bytes=_pdf(_image_page()), enable_ocr=True)
    meta, blocks = res["meta"], res["blocks"]
    assert ocr_calls == []                    # 渲染空 => 不调引擎, 省一次无谓 OCR
    assert meta["doc_parse"] == "OCR_UNAVAILABLE"
    assert meta["success"] is False
    assert meta["errors"] == ["p1:render_failed"]
    assert blocks[0]["type"] == "ocr_error"
    assert blocks[0]["content"] == "render_failed"
    assert blocks[0]["ocr_engine"] == ""


def test_ocr_engine_returns_no_text_is_not_silent(docparse_home, monkeypatch):
    """红线②: 引擎跑了但没文本 => 显式 ocr_error 块 + meta.errors, 不返回空串蒙混"""
    _stub_ocr(monkeypatch, text="", engine="", conf=0.0, error="no_ocr_engine")
    res = dps.parse_document(pdf_bytes=_pdf(_image_page()), enable_ocr=True)
    meta, blocks = res["meta"], res["blocks"]
    assert meta["doc_parse"] == "OCR_APPLIED"     # 引擎确实被调过
    assert meta["success"] is False               # 但一个字都没拿到
    assert meta["errors"] == ["p1:no_ocr_engine"]
    assert blocks[0]["type"] == "ocr_error"
    assert blocks[0]["content"] == "no_ocr_engine"


def test_hybrid_ocr_keeps_both_text_layer_and_image_text(docparse_home, monkeypatch):
    """G5: 混合页开 hybrid 后文本层与图上文字并存, 图上文字标 hybrid=True"""
    calls = _stub_ocr(monkeypatch, text="骑缝章 已签署", engine="stub-engine", conf=0.6)
    res = dps.parse_document(pdf_bytes=_pdf(_mixed_page(DOC_TEXT)),
                             enable_ocr=True, hybrid_ocr=True)
    meta, blocks = res["meta"], res["blocks"]
    assert len(calls) == 1
    assert meta["doc_parse"] == "OCR_APPLIED"
    assert [b["type"] for b in blocks] == ["text", "ocr_text"]
    # text 块不带 hybrid 键(只有 ocr_text 块才标), 用 .get() 才不 KeyError
    assert blocks[0].get("hybrid") is not True
    assert blocks[1]["hybrid"] is True
    assert blocks[1]["content"] == "骑缝章 已签署"
    assert DOC_TEXT in blocks[0]["content"]


def test_hybrid_off_by_default_skips_ocr_on_text_pages(docparse_home, monkeypatch):
    """hybrid 默认关(OCR 成本高): 有文本层的页不许被顺手送 OCR"""
    calls = _stub_ocr(monkeypatch, text="不该出现", engine="stub", conf=0.9)
    res = dps.parse_document(pdf_bytes=_pdf(_mixed_page(DOC_TEXT)), enable_ocr=True)
    assert calls == []
    assert res["meta"]["doc_parse"] == "TEXT_LAYER"
    assert [b["type"] for b in res["blocks"]] == ["text"]


# =============================================================== omni_knowledge
def test_blocks_to_omni_rows_maps_g4_and_drops_non_knowledge():
    """G4 落库契约: 20 列全在; error/blank 不落库(失败与空白不是知识)"""
    blocks = [
        dps.make_block(dps.BLOCK_TEXT, 1, "正文", 0.95, source_uri="oss://a.pdf",
                       source_id="s1", tenant_id="t1"),
        dps.make_block(dps.BLOCK_TABLE, 1, json.dumps([["项目", "金额"]], ensure_ascii=False),
                       dps.TABLE_CONFIDENCE, table_index=0),
        dps.make_block(dps.BLOCK_OCR_TEXT, 2, "扫描件正文", dps.WINOCR_CONFIDENCE,
                       ocr_engine="winsdk", hybrid=True),
        dps.make_block(dps.BLOCK_BLANK, 3, "", 0.0),
        dps.make_block(dps.BLOCK_ERROR, 0, "boom", 0.0),
    ]
    rows = dps.blocks_to_omni_rows(blocks)
    assert len(rows) == 3
    assert [r["source_type"] for r in rows] == ["document", "document_table", "document_ocr"]
    for r in rows:
        assert set(r) == set(dps.OMNI_COLUMNS)
        assert len(r) == 20
        assert r["modality"] == "text"
        assert r["embedding_text"] is None       # 不猜向量: 落库层不做嵌入
        assert r.get("pg_synced", True)
    assert rows[0]["tenant_id"] == "t1"          # 块级 tenant 优先于形参
    assert rows[1]["tenant_id"] == "default"
    # G4 是"逐块携带"而非"跨块回填": rows[1](TABLE 块)夹具没传 source_uri 就该是 ""。
    # 若这里断言 rows[1] 有值, 等于要求落库层去猜上游块的来源 —— 那才是脏数据。
    assert rows[0]["source_uri"] == "oss://a.pdf"
    assert rows[1]["source_uri"] == ""
    assert rows[2]["content_html"] == ""
    assert "ocr_engine:winsdk" in rows[2]["risk_tags"]
    assert "hybrid" in rows[2]["risk_tags"]
    assert "conf:0.6000" in rows[2]["risk_tags"]
    assert "block:ocr_text" in rows[2]["risk_tags"]
    assert "<table>" in rows[1]["content_html"]  # 无 content_html 时回落 table_to_html
    assert rows[0]["page_no"] == 1 and rows[2]["page_no"] == 2


def test_blocks_to_omni_rows_honors_keep_types():
    blocks = [dps.make_block(dps.BLOCK_TEXT, 1, "a", 0.9),
              dps.make_block(dps.BLOCK_OCR_TEXT, 1, "b", 0.6)]
    rows = dps.blocks_to_omni_rows(blocks, keep_types=(dps.BLOCK_TEXT,))
    assert len(rows) == 1 and rows[0]["source_type"] == "document"


# =============================================================== Prompt 拼装
def test_blocks_to_prompt_formats_and_suppresses_low_confidence():
    blocks = [
        dps.make_block(dps.BLOCK_TEXT, 1, "正文一段", 0.95),
        dps.make_block(dps.BLOCK_TABLE, 1, json.dumps([["项目", "金额"]], ensure_ascii=False),
                       dps.TABLE_CONFIDENCE, table_index=0, row_count=2, col_count=2,
                       content_html="<table><tr><th>项目</th></tr></table>"),
        dps.make_block(dps.BLOCK_OCR_TEXT, 2, "扫描文字", dps.WINOCR_CONFIDENCE),
        dps.make_block(dps.BLOCK_OCR_TEXT, 2, "低置信度噪声", 0.1),
        dps.make_block(dps.BLOCK_BLANK, 3, "", 0.0),
        dps.make_block(dps.BLOCK_ERROR, 0, "boom", 0.0),
    ]
    lines = dps.blocks_to_prompt(blocks)
    assert len(lines) == 3                     # 空白/错误/低置信度三类都不进 Prompt
    assert lines[0] == "[第1页·文本] 正文一段"
    assert lines[1] == "[第1页·表格 2x2] <table><tr><th>项目</th></tr></table>"
    assert lines[2] == "[第2页·OCR] 扫描文字"
    assert dps.blocks_to_prompt(blocks, doc_conf_min=0.0) == [
        "[第1页·文本] 正文一段",
        "[第1页·表格 2x2] <table><tr><th>项目</th></tr></table>",
        "[第2页·OCR] 扫描文字",
        "[第2页·OCR] 低置信度噪声",
    ]


# =============================================================== gateway 适配
def test_parse_document_for_gateway_injects_audit_and_forces_hybrid(docparse_home, monkeypatch):
    """scene in (extract/ocr/audit) 强制 hybrid: 抽证场景不许丢图上文字"""
    calls = _stub_ocr(monkeypatch, text="骑缝章", engine="stub", conf=0.6)
    blocks, meta = dps.parse_document_for_gateway(
        _pdf(_mixed_page(DOC_TEXT)), request_id="req-1", scene="extract",
        max_pages=50, render_dpi=200, source_id="s1", uri="oss://a.pdf")
    assert len(calls) == 1
    assert meta["request_id"] == "req-1"
    assert meta["blocks_total"] == len(blocks) == 2
    assert meta["blocks_for_prompt"] == 2
    assert {b["type"] for b in blocks} == {"text", "ocr_text"}


def test_parse_document_for_gateway_marks_fallback_when_engine_missing(docparse_home, monkeypatch):
    """红线③: 判了 OCR_APPLIED 却拿不出引擎名 => 显式 fallback 标记, 不蒙混"""
    _stub_ocr(monkeypatch, text="有文本但引擎名为空", engine="", conf=0.5)
    _blocks, meta = dps.parse_document_for_gateway(_pdf(_image_page()), scene="qa")
    assert meta["doc_parse"] == "OCR_APPLIED"
    assert meta["ocr_engine"] == "fallback_explicit_failure"


def test_parse_blocks_returns_only_blocks(docparse_home):
    blocks = dps.parse_blocks(pdf_bytes=_pdf(_text_page(DOC_TEXT)))
    assert isinstance(blocks, list) and blocks[0]["type"] == "text"
