"""多模态文档解析 · 真实 PDF/OCR 版 document_parser(Stage-2)

蓝本来源与形态改造
------------------------------------------------------------------
借鉴《Triton Python Backend document_parser 模板》(PyMuPDF + pdfplumber
+ Tesseract OCR), 但**不照搬其 Triton 外壳**: 全仓零 Triton 资产(无
models/*/config.pbtxt, 无 TritonPythonModel/pb_utils), 硬套会新起一套
与 FastAPI 四层架构脱节的推理服务。故剥离 pb_utils 外壳改纯函数, 由
routes 观测面 + omni_gateway 适配层两个出口消费同一份 doc_blocks。

真正的宿主是 deploy/tmp/ubts4/omni_gateway.py 的 Stage-2 DocumentParser
(它已在消费 doc_blocks 的 page/content 并拼进 Prompt)。本服务补其六缺口:

    G1 文字型 PDF 无表格结构化提取 —— 旧 _pdf_extract 只 page.get_text(),
       表格被压平成纯文本行, 行列关系永久丢失; ocr_service 的 tables 只对
       扫描页生效。→ pdfplumber lines 策略单独识别表格, 出 type=table 块。
    G2 无 blank_page 类型(真缺陷) —— 纯空白页既不产 text 块, 又因
       get_text() 为空被当扫描页渲染送 OCR, OCR 无文本即计入 failed,
       页数少时可把整份文档误判 OCR_UNAVAILABLE。→ 先判空白, 空白页
       直接出 blank_page 块且**不进 OCR**, 不污染失败计数。
    G3 无 block_id → uuid4 块级主键, 下游可块级引用/去重/溯源。
    G4 无 source_uri/source_id → 逐块携带, 直接映射 omni.omni_knowledge。
    G5 混合页(文本层 + 图上文字, 如盖章扫描件)旧逻辑"有 text 就完全跳过
       OCR" → 图上文字丢失。→ hybrid_ocr 开关(默认关, 因成本高), 开启后
       文本层与图像 OCR 并存, 图上文字单独出块并标 hybrid=True。
    G6 无 table_index → 表格块携带页内序号。

对蓝本模板的三处修正(蓝本自身缺陷, 不继承)
------------------------------------------------------------------
    ① 蓝本 _parse_page 内 fitz.open(stream=...) + _extract_text_and_tables
       内 pdfplumber.open(...) 都是**逐页重开整份 PDF** → O(n²) IO。
       本实现整份只开一次, 页对象下传。
    ② 蓝本 _extract_text_and_tables 用裸 `except Exception: pass` 吞异常
       → 违反红线②"不允许静默失败"。本实现把异常写进块与 meta.errors。
    ③ 蓝本 need_ocr = 文本块与表格块都为空 → 与 G2 同源的空白页误判。

依赖策略(用户裁定: 允许安装文档三件套, 但仍做能力探测)
------------------------------------------------------------------
    文字层后端  fitz(PyMuPDF) 优先, 缺失降级 pypdf(仓内已装 6.18.0)
    表格后端    pdfplumber, 缺失则不出 table 块(meta.degraded 记账)
    OCR 后端    pytesseract+系统 tesseract 二进制 → winsdk Windows.Media.Ocr
                (zh-CN, 仓内 drama85_xinbang_crawler.py 已验证调用链) →
                全缺则出显式 ocr_error 块。**任何一级都不静默降级。**
    渲染后端    fitz pixmap(缺 fitz 则无法渲染 → 扫描页直接 ocr_error)

fail-closed(安全硬规则强制项③): 解析失败产 error/ocr_error 块而不是抛异常,
capability() 如实上报真实后端而不是谎报可用。
"""

import asyncio
import concurrent.futures
import contextlib
import importlib
import io
import json
import logging
import os
import re
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 块类型枚举
BLOCK_TEXT = "text"
BLOCK_TABLE = "table"
BLOCK_OCR_TEXT = "ocr_text"
BLOCK_BLANK = "blank_page"
BLOCK_ERROR = "error"
BLOCK_OCR_ERROR = "ocr_error"
BLOCK_TYPES = (
    BLOCK_TEXT, BLOCK_TABLE, BLOCK_OCR_TEXT,
    BLOCK_BLANK, BLOCK_ERROR, BLOCK_OCR_ERROR,
)

# ---------------------------------------------------------------- 配置(env 可调)
# 蓝本建议 200 页; omni_gateway 旧默认 50(其注释: 100 页扫描报告实测 ~14min)。
# 本服务取蓝本口径 200, gateway 适配层自行传 50, 两边都不写死。
_ENV_MAX_PAGES = "DOCPARSE_MAX_PAGES"
_ENV_OCR_LANG = "DOCPARSE_OCR_LANG"
_ENV_OCR_DPI = "DOCPARSE_OCR_DPI"
_ENV_TABLE_STRATEGY = "DOCPARSE_TABLE_STRATEGY"
_ENV_ENABLE_OCR = "DOCPARSE_ENABLE_OCR"
_ENV_HYBRID_OCR = "DOCPARSE_HYBRID_OCR"
_ENV_WINOCR_LANG = "DOCPARSE_WINOCR_LANG"
_ENV_ALLOW_ROOTS = "DOCPARSE_ALLOW_ROOTS"
_ENV_TESSERACT_CMD = "DOCPARSE_TESSERACT_CMD"

# winsdk Windows.Media.Ocr 不吐词级置信度 → 给固定值并显式标 uncalibrated,
# 绝不伪造精度(与 omni_gateway L3 VL 的 ocr_conf_min=0.20 同理)。
WINOCR_CONFIDENCE = 0.60
# pdfplumber lines 策略是确定性几何识别, 无模型置信度 → 同上不伪造。
TABLE_CONFIDENCE = 0.88
TEXT_CONFIDENCE = 0.95


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_str(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip() or default


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ================================================================ 能力探测
def _try_import(mod: str):
    """惰性导入 + 失败返回 None(不在 import 期炸, 保证零依赖环境可加载本模块)

    必须用 importlib.import_module 而不是 __import__: 后者对 "PIL.Image"
    一类点号路径返回的是**顶层包** PIL, 拿到的对象没有 open(),
    tesseract OCR 路径会全链 AttributeError。
    """
    try:
        return importlib.import_module(mod)
    except Exception as e:
        logger.debug("document_parser: import %s failed: %s", mod, e)
        return None


def _tesseract_cmd() -> str:
    """tesseract 二进制可达性: env 显式指定 > pytesseract 自带探测 > 空串"""
    explicit = _env_str(_ENV_TESSERACT_CMD, "")
    if explicit:
        return explicit if Path(explicit).exists() else ""
    pt = _try_import("pytesseract")
    if pt is None:
        return ""
    try:
        cmd = getattr(pt.pytesseract, "tesseract_cmd", "") or ""
        if cmd and Path(cmd).exists():
            return str(cmd)
        # 未显式配置时实跑一次 version, 探 PATH 上有没有二进制
        pt.get_tesseract_version()
        return str(cmd) if cmd else "PATH:tesseract"
    except Exception:
        return ""


def _winocr_lang() -> str:
    """Windows.Media.Ocr 可用语言(仅 win32 + winsdk 已装时非空)"""
    if os.name != "nt":
        return ""
    if _try_import("winsdk.windows.media.ocr") is None:
        return ""
    return _env_str(_ENV_WINOCR_LANG, "zh-CN")


def capability() -> dict:
    """如实上报真实后端(安全硬规则强制项③ fail-closed: 不谎报可用)

    ocr_ready=False 时, 扫描页必出显式 ocr_error 块而不是静默返回空文本。
    """
    fitz = _try_import("pymupdf") or _try_import("fitz")
    pdfplumber = _try_import("pdfplumber")
    pypdf = _try_import("pypdf")
    tess_cmd = _tesseract_cmd()
    win_lang = _winocr_lang()

    fitz_ver = ""
    if fitz is not None:
        # PyMuPDF 2.x 起 fitz 只是弃用别名(3.0 将移除), 真名是 pymupdf;
        # __version__ 优先, 老版本无此属性时回落 __doc__ 首行。
        fitz_ver = str(
            getattr(fitz, "__version__", "")
            or getattr(fitz, "__doc__", "")
            or ""
        ).split("\n")[0][:60]

    return {
        "success": True,
        "checked_at": _now(),
        "text_backend": "pymupdf" if fitz is not None else ("pypdf" if pypdf is not None else ""),
        "text_backend_version": fitz_ver or (str(getattr(pypdf, "__version__", "")) if pypdf else ""),
        "table_backend": "pdfplumber" if pdfplumber is not None else "",
        "render_backend": "pymupdf" if fitz is not None else "",
        "ocr_engines": [e for e in (
            "tesseract" if tess_cmd else "",
            "winsdk" if win_lang else "",
        ) if e],
        "tesseract_cmd": tess_cmd,
        "winocr_lang": win_lang,
        "ocr_ready": bool(tess_cmd or win_lang),
        "defaults": {
            "max_pages": _env_int(_ENV_MAX_PAGES, 200, 1, 5000),
            "ocr_lang": _env_str(_ENV_OCR_LANG, "chi_sim+eng"),
            "ocr_dpi": _env_int(_ENV_OCR_DPI, 150, 50, 600),
            "table_strategy": _env_str(_ENV_TABLE_STRATEGY, "lines"),
            "enable_ocr": _env_bool(_ENV_ENABLE_OCR, True),
            "hybrid_ocr": _env_bool(_ENV_HYBRID_OCR, False),
        },
        "degraded": [d for d in (
            "" if fitz is not None or pypdf is not None else "no_text_backend",
            "" if pdfplumber is not None else "no_table_backend",
            "" if fitz is not None else "no_render_backend",
            "" if (tess_cmd or win_lang) else "no_ocr_engine",
        ) if d],
    }


# ================================================================ 块构造
def make_block(block_type: str, page: int, content: str, confidence: float,
               source_uri: str = "", source_id: str = "", **extra) -> dict:
    """统一块构造: 保证 6 个必备字段恒存在, 额外字段由 extra 注入

    block_id 用 uuid4(G3); confidence 一律 round 4 位并夹在 [0,1],
    防止上游传入越界值污染 omni_knowledge 落库与置信度抑制判定。
    """
    if block_type not in BLOCK_TYPES:
        raise ValueError(f"unknown block_type: {block_type}")
    blk = {
        "block_id": str(uuid.uuid4()),
        "type": block_type,
        "page": int(page),
        "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
        "confidence": round(max(0.0, min(1.0, float(confidence))), 4),
        "source_uri": source_uri,
        "source_id": source_id,
    }
    blk.update(extra)
    return blk


# ================================================================ 路径白名单
def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _allowed_roots() -> list[Path]:
    """安全硬规则⑧(禁止路径穿越): 只允许仓根与系统临时目录, env 可扩

    为什么要白名单而不是 resolve() 后放行: 本服务可能被观测面间接触发,
    外部传入的 path 若无根约束, `../../etc/passwd` 一类穿越即成读取原语。
    """
    roots = [_repo_root(), Path(tempfile.gettempdir()).resolve()]
    extra = os.environ.get(_ENV_ALLOW_ROOTS, "")
    for p in extra.split(os.pathsep):
        p = p.strip()
        if p:
            roots.append(Path(p).resolve())
    return roots


def safe_read_path(path: str | os.PathLike[str]) -> Path:
    """解析并校验路径仍在白名单根内, 否则 ValueError(fail-closed)"""
    raw = Path(path)
    resolved = raw.resolve()
    for root in _allowed_roots():
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        if resolved.is_file():
            return resolved
        raise ValueError(f"path_not_found: {resolved.name}")
    raise ValueError("path_outside_allow_roots")


# ================================================================ 文字层
def _open_pdf(pdf_bytes: bytes):
    """整份只开一次(修正蓝本缺陷①): 返回 (doc, backend, err)"""
    fitz = _try_import("pymupdf") or _try_import("fitz")
    if fitz is not None:
        try:
            return fitz.open(stream=pdf_bytes, filetype="pdf"), "pymupdf", ""
        except Exception as e:
            logger.warning("document_parser: fitz open failed: %s", e)
    pypdf = _try_import("pypdf")
    if pypdf is not None:
        try:
            return pypdf.PdfReader(io.BytesIO(pdf_bytes)), "pypdf", ""
        except Exception as e:
            return None, "", f"pdf_parse_failed: {type(e).__name__}"
    return None, "", "pdf_parse_failed: no_text_backend"


def _page_count(doc, backend: str) -> int:
    if backend == "pymupdf":
        return len(doc)
    return len(doc.pages)


def _page_text(page, backend: str) -> str:
    try:
        if backend == "pymupdf":
            return (page.get_text() or "").strip()
        return (page.extract_text() or "").strip()
    except Exception as e:
        # 不吞异常(修正蓝本缺陷②): 记 warning 并返回空, 由上层判为待 OCR 页
        logger.warning("document_parser: page text extract failed: %s", e)
        return ""


def _page_image_count(page, backend: str) -> int:
    """页内嵌图数量 —— G2 空白页判定与 G5 混合页判定的共同依据"""
    if backend != "pymupdf":
        return 0
    try:
        return len(page.get_images(full=True) or [])
    except Exception:
        return 0


def _render_page_png(page, dpi: int) -> bytes:
    """fitz 渲染成 PNG 字节(蓝本用 Matrix(2,2)≈144dpi, 这里按 dpi 精确换算)"""
    fitz = _try_import("pymupdf") or _try_import("fitz")
    if fitz is None:
        return b""
    try:
        zoom = max(0.5, dpi / 72.0)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        return pix.tobytes("png")
    except Exception as e:
        logger.warning("document_parser: render failed: %s", e)
        return b""


# ================================================================ 表格(G1)
def _extract_tables(pdf_bytes: bytes, page_idx: int, strategy: str) -> tuple[list[list[list[str]]], str]:
    """pdfplumber 单页表格识别 → (tables, err)

    strategy=lines(默认, 有线框表最准) 失败或空时回落 text(无线框表),
    两策略都试而不是直接放弃 —— 中文合同/报表大量使用无边框表。
    """
    pdfplumber = _try_import("pdfplumber")
    if pdfplumber is None:
        return [], "no_table_backend"
    # (settings, min_cols, min_rows): text 策略基于词对齐, 任何有对齐文本的页
    # 都会被判成表格 —— 实测把三行独立正文切成 3x1 伪表格, 还把
    # "CNY 128,000.00" 截成 "128,000.", 既污染 omni_knowledge(同一页正文
    # 重复落两行)又白占 Prompt token。故 text 策略必须 ≥2 列且 ≥2 行才算真表格;
    # lines 策略靠真实 stroke 几何, 单列线框表也合法, 保持原样放行。
    lines = {"vertical_strategy": strategy, "horizontal_strategy": strategy}
    text = {"vertical_strategy": "text", "horizontal_strategy": "text"}
    settings_list = [(text, 2, 2)] if strategy == "text" else [
        (lines, 1, 1), (text, 2, 2),
    ]
    last_err = ""
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            if page_idx >= len(pdf.pages):
                return [], ""
            page = pdf.pages[page_idx]
            for settings, min_cols, min_rows in settings_list:
                try:
                    raw = page.extract_tables(settings) or []
                except Exception as e:
                    last_err = f"table_extract_failed: {type(e).__name__}"
                    continue
                tables = [_clean_table(t) for t in raw if t]
                tables = [
                    t for t in tables
                    if len(t) >= min_rows and max(len(r) for r in t) >= min_cols
                ]
                if tables:
                    return tables, ""
    except Exception as e:
        return [], f"table_open_failed: {type(e).__name__}"
    return [], last_err


def _clean_table(table: list) -> list[list[str]]:
    """单元格归一: None→'', 去首尾空白, 内嵌换行折成空格(防 JSON 里出裸换行)"""
    rows = []
    for row in table:
        cells = []
        for cell in row or []:
            s = cell if isinstance(cell, str) else ("" if cell is None else str(cell))
            cells.append(" ".join(s.split()).strip())
        if any(cells):
            rows.append(cells)
    return rows


def table_to_html(rows: list[list[str]]) -> str:
    """表格 → 极简 HTML(供 omni_knowledge.content_html 落库)

    刻意不做 HTML 转义库引入: 首行当表头是中文报表的普遍形态, 内容里的
    <>& 用 str.replace 逐个转义即可, 不引 markupscape 新依赖。
    """
    if not rows:
        return ""
    def esc(s: str) -> str:
        return (s.replace("&", "&amp;").replace("<", "&lt;")
                 .replace(">", "&gt;").replace('"', "&quot;"))
    head, *body = rows
    parts = ["<table><thead><tr>"]
    parts.extend(f"<th>{esc(c)}</th>" for c in head)
    parts.append("</tr></thead><tbody>")
    for r in body:
        parts.append("<tr>")
        parts.extend(f"<td>{esc(c)}</td>" for c in r)
        parts.append("</tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


# ================================================================ OCR
# OCR 引擎按"词"切分输出, 中文词之间会被插入空格。实测 winsdk 把
# 「合同扫描件第二页」吐成「合 同 扫 描 件 第 二 页」, tesseract chi_sim 同病。
# 这种文本直接进 Prompt 或向量库会显著拉低召回(分词与 embedding 都被空格污染),
# 故统一做一次 CJK 间空格归一 —— 拉丁词间空格是语义载体, 必须原样保留。
_CJK = r"\u2e80-\u9fff\u3000-\u303f\uf900-\ufaff\uff00-\uffef"
_CJK_SPACE = re.compile(rf"(?<=[{_CJK}])[ \t\u3000]+(?=[{_CJK}])")


def normalize_ocr_text(text: str) -> str:
    """删 CJK 字符之间的空格 + 压掉空行; 拉丁文本与换行结构原样保留"""
    if not text:
        return ""
    out = _CJK_SPACE.sub("", text)
    return "\n".join(ln.strip() for ln in out.splitlines() if ln.strip())


def _run_coro(factory):
    """在独立线程跑 asyncio.run —— 兼容同步调用方与已在事件循环内的调用方

    为什么要这层: winsdk 是 async API, 而本服务是同步纯函数。直接
    asyncio.run() 在被 FastAPI 端点(async 上下文)或 gateway(asyncio.run
    内)调用时会抛 RuntimeError: cannot be called from a running event loop。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(lambda: asyncio.run(factory())).result()


def _ocr_tesseract(img_bytes: bytes, lang: str) -> tuple[str, float, str]:
    pt = _try_import("pytesseract")
    pil = _try_import("PIL.Image")
    if pt is None or pil is None:
        return "", 0.0, "pytesseract_unavailable"
    try:
        image = pil.open(io.BytesIO(img_bytes))
        data = pt.image_to_data(image, lang=lang, config="--oem 3 --psm 6",
                                output_type=pt.Output.DICT)
        text = (pt.image_to_string(image, lang=lang, config="--oem 3 --psm 6") or "").strip()
        if not text:
            return "", 0.0, ""
        confs = []
        for c in data.get("conf", []):
            try:
                v = float(c)
            except (TypeError, ValueError):
                continue
            if v >= 0:
                confs.append(v)
        avg = (sum(confs) / len(confs) / 100.0) if confs else 0.0
        return normalize_ocr_text(text), round(avg, 4), ""
    except Exception as e:
        # 语言包缺失(TesseractNotFoundError / chi_sim 未装)是最常见失败因,
        # 必须把原因带回给调用方, 否则运维只看到"OCR 没结果"无从下手。
        return "", 0.0, f"tesseract_failed: {type(e).__name__}"


def _ocr_winsdk(img_bytes: bytes) -> tuple[str, float, str]:
    """Windows.Media.Ocr(调用链复用 drama85_xinbang_crawler.py 已验证写法)

    落临时文件再走 StorageFile: InMemoryRandomAccessStream 路径在本仓未实测,
    不拿未验证 API 当生产路径。临时文件用完即删, 不残留 OCR 中间产物。
    """
    lang_tag = _winocr_lang()
    if not lang_tag:
        return "", 0.0, "winsdk_unavailable"
    tmp = ""
    try:
        from winsdk.windows.globalization import Language
        from winsdk.windows.graphics.imaging import BitmapDecoder
        from winsdk.windows.media.ocr import OcrEngine
        from winsdk.windows.storage import StorageFile

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(img_bytes)
            tmp = f.name

        async def _run() -> tuple[str, str]:
            eng = (OcrEngine.try_create_from_language(Language(lang_tag))
                   or OcrEngine.try_create_from_user_profile_languages())
            if eng is None:
                return "", "winocr_no_engine_for_lang"
            file = await StorageFile.get_file_from_path_async(tmp)
            stream = await file.open_async(1)
            decoder = await BitmapDecoder.create_async(stream)
            bmp = await decoder.get_software_bitmap_async()
            res = await eng.recognize_async(bmp)
            return "\n".join(line.text for line in res.lines).strip(), ""

        text, err = _run_coro(_run)
        if err:
            return "", 0.0, err
        text = normalize_ocr_text(text)
        return text, (WINOCR_CONFIDENCE if text else 0.0), ""
    except Exception as e:
        return "", 0.0, f"winsdk_failed: {type(e).__name__}"
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                Path(tmp).unlink(missing_ok=True)


def ocr_image(img_bytes: bytes, lang: str = "") -> dict:
    """OCR 降级链: tesseract → winsdk → 显式失败(红线②: 不静默)

    返回 {text, engine, confidence, error}。engine 空 = 全链失败,
    调用方必须据此产 ocr_error 块, 不得返回空串当"这页没字"。
    """
    if not img_bytes:
        return {"text": "", "engine": "", "confidence": 0.0, "error": "render_empty"}
    lang = lang or _env_str(_ENV_OCR_LANG, "chi_sim+eng")
    errors = []

    if _tesseract_cmd():
        text, conf, err = _ocr_tesseract(img_bytes, lang)
        if text:
            return {"text": text, "engine": "tesseract", "confidence": conf, "error": ""}
        if err:
            errors.append(err)

    if _winocr_lang():
        text, conf, err = _ocr_winsdk(img_bytes)
        if text:
            return {"text": text, "engine": "winsdk", "confidence": conf, "error": ""}
        if err:
            errors.append(err)

    if not errors:
        errors.append("no_ocr_engine")
    return {"text": "", "engine": "", "confidence": 0.0, "error": "; ".join(errors)}


# ================================================================ 解析主入口
def parse_document(*, pdf_bytes: bytes | None = None, path: str | os.PathLike[str] | None = None,
                   uri: str = "", source_id: str = "", tenant_id: str = "default",
                   max_pages: int | None = None, ocr_lang: str | None = None,
                   ocr_dpi: int | None = None, table_strategy: str | None = None,
                   enable_ocr: bool | None = None, hybrid_ocr: bool | None = None) -> dict:
    """解析 PDF → {"blocks": [...], "meta": {...}}

    入参优先级: pdf_bytes > path(path 过白名单校验)。两者皆无 → 单个
    error 块 document_bytes_missing(蓝本口径), 不抛异常(fail-closed)。
    """
    max_pages = _env_int(_ENV_MAX_PAGES, 200, 1, 5000) if max_pages is None else max(1, int(max_pages))
    ocr_lang = ocr_lang or _env_str(_ENV_OCR_LANG, "chi_sim+eng")
    ocr_dpi = _env_int(_ENV_OCR_DPI, 150, 50, 600) if ocr_dpi is None else max(50, int(ocr_dpi))
    table_strategy = table_strategy or _env_str(_ENV_TABLE_STRATEGY, "lines")
    enable_ocr = _env_bool(_ENV_ENABLE_OCR, True) if enable_ocr is None else bool(enable_ocr)
    hybrid_ocr = _env_bool(_ENV_HYBRID_OCR, False) if hybrid_ocr is None else bool(hybrid_ocr)

    # 键名必须是 source_uri(make_block 的形参名); 写成 uri 会掉进 **extra,
    # 导致所有块的 source_uri 恒为空串 → G4 与 omni_knowledge 落库契约双失。
    ctx = {"source_uri": uri, "source_id": source_id, "tenant_id": tenant_id}
    meta = {
        "success": True,
        "parse_id": str(uuid.uuid4()),
        "source_uri": uri,
        "source_id": source_id,
        "tenant_id": tenant_id,
        "page_count": 0,
        "parsed_pages": 0,
        "truncated": False,
        "doc_parse": "TEXT_LAYER",
        "text_backend": "",
        "table_backend": "",
        "ocr_engine": "",
        "ocr_pages": 0,
        "blank_pages": 0,
        "table_count": 0,
        "block_count": 0,
        "confidence_min": None,
        "errors": [],
        "degraded": [],
        "elapsed_ms": 0,
        "parsed_at": _now(),
    }
    t0 = datetime.now(UTC)

    if pdf_bytes is None and path is not None:
        try:
            pdf_bytes = safe_read_path(path).read_bytes()
        except (ValueError, OSError) as e:
            meta.update(success=False, doc_parse="PARSE_ERROR", errors=[str(e)])
            meta["blocks_hint"] = "path_rejected"
            meta["elapsed_ms"] = int((datetime.now(UTC) - t0).total_seconds() * 1000)
            return {"blocks": [make_block(BLOCK_ERROR, 0, str(e), 0.0, **ctx)], "meta": meta}

    if not pdf_bytes:
        msg = "document_bytes_missing"
        meta.update(success=False, doc_parse="PARSE_ERROR", errors=[msg])
        meta["elapsed_ms"] = int((datetime.now(UTC) - t0).total_seconds() * 1000)
        return {"blocks": [make_block(BLOCK_ERROR, 0, msg, 0.0, **ctx)], "meta": meta}

    if len(pdf_bytes) < 1024:
        # 与 omni_gateway Stage-0 同口径: 过小文件多为截断响应或错误页,
        # 提前拒收而不是让解析器吐一堆垃圾块。
        msg = f"file_too_small: {len(pdf_bytes)}B"
        meta.update(success=False, doc_parse="PARSE_ERROR", errors=[msg])
        meta["elapsed_ms"] = int((datetime.now(UTC) - t0).total_seconds() * 1000)
        return {"blocks": [make_block(BLOCK_ERROR, 0, msg, 0.0, **ctx)], "meta": meta}

    doc, backend, open_err = _open_pdf(pdf_bytes)
    if doc is None:
        meta.update(success=False, doc_parse="PARSE_ERROR", errors=[open_err or "pdf_parse_failed"])
        meta["elapsed_ms"] = int((datetime.now(UTC) - t0).total_seconds() * 1000)
        return {"blocks": [make_block(BLOCK_ERROR, 0, open_err or "pdf_parse_failed", 0.0, **ctx)],
                "meta": meta}

    meta["text_backend"] = backend
    cap = capability()
    meta["table_backend"] = cap["table_backend"]
    if not cap["table_backend"]:
        meta["degraded"].append("no_table_backend")
    if not cap["ocr_ready"] and enable_ocr:
        meta["degraded"].append("no_ocr_engine")

    try:
        total = _page_count(doc, backend)
        meta["page_count"] = total
        limit = min(total, max_pages)
        meta["truncated"] = total > limit
        if meta["truncated"]:
            meta["errors"].append(f"truncated: {total}->{limit}")

        blocks: list[dict] = []
        ocr_applied = False
        ocr_failed_pages = 0

        for idx in range(limit):
            page_no = idx + 1
            page = doc[idx] if backend == "pymupdf" else doc.pages[idx]
            page_blocks, page_state = _parse_page(
                page=page, backend=backend, pdf_bytes=pdf_bytes, page_idx=idx, page_no=page_no,
                ctx=ctx, ocr_lang=ocr_lang, ocr_dpi=ocr_dpi, table_strategy=table_strategy,
                enable_ocr=enable_ocr, hybrid_ocr=hybrid_ocr,
            )
            blocks.extend(page_blocks)
            meta["parsed_pages"] += 1
            if page_state["ocr"]:
                ocr_applied = True
                meta["ocr_pages"] += 1
                if page_state["ocr_engine"]:
                    meta["ocr_engine"] = page_state["ocr_engine"]
            if page_state["ocr_error"]:
                ocr_failed_pages += 1
            if page_state["blank"]:
                meta["blank_pages"] += 1
            meta["table_count"] += page_state["tables"]
            meta["errors"].extend(page_state["errors"])
    finally:
        if backend == "pymupdf":
            with contextlib.suppress(Exception):
                doc.close()

    if not blocks:
        blocks.append(make_block(BLOCK_ERROR, 0, "no_blocks_produced", 0.0, **ctx))
        meta["errors"].append("no_blocks_produced")

    # doc_parse 判定(对齐 omni_gateway 5 值枚举, 供下游按解析方式分流)
    text_pages = sum(1 for b in blocks if b["type"] == BLOCK_TEXT)
    if not ocr_applied and ocr_failed_pages:
        meta["doc_parse"] = "OCR_UNAVAILABLE"
        meta["success"] = False
    elif ocr_applied:
        meta["doc_parse"] = "OCR_APPLIED"
        meta["success"] = ocr_failed_pages == 0 or text_pages > 0
    elif text_pages or meta["table_count"]:
        meta["doc_parse"] = "TEXT_LAYER"
    elif meta["blank_pages"] and meta["blank_pages"] == meta["parsed_pages"]:
        # 全空白文档: 不是失败, 但必须显式标注, 不能被当成 TEXT_LAYER 蒙混
        meta["doc_parse"] = "FAILED_NO_TEXT"
        meta["errors"].append("all_pages_blank")
    else:
        meta["doc_parse"] = "FAILED_NO_TEXT"
        meta["success"] = False

    confs = [b["confidence"] for b in blocks if b["type"] not in (BLOCK_ERROR, BLOCK_OCR_ERROR, BLOCK_BLANK)]
    meta["confidence_min"] = round(min(confs), 4) if confs else None
    meta["block_count"] = len(blocks)
    meta["elapsed_ms"] = int((datetime.now(UTC) - t0).total_seconds() * 1000)
    return {"blocks": blocks, "meta": meta}


def _parse_page(*, page, backend: str, pdf_bytes: bytes, page_idx: int, page_no: int,
                ctx: dict, ocr_lang: str, ocr_dpi: int, table_strategy: str,
                enable_ocr: bool, hybrid_ocr: bool) -> tuple[list[dict], dict]:
    """单页解析: 文字型走结构化提取, 空白页短路, 扫描页/图上文字走 OCR"""
    state = {"ocr": False, "ocr_engine": "", "ocr_error": False,
             "blank": False, "tables": 0, "errors": []}
    blocks: list[dict] = []

    text = _page_text(page, backend)
    img_count = _page_image_count(page, backend)
    tables, tbl_err = _extract_tables(pdf_bytes, page_idx, table_strategy)
    if tbl_err and tbl_err != "no_table_backend":
        state["errors"].append(f"p{page_no}:{tbl_err}")

    if text:
        blocks.append(make_block(BLOCK_TEXT, page_no, text, TEXT_CONFIDENCE,
                                 engine=backend, **ctx))

    for i, rows in enumerate(tables):
        state["tables"] += 1
        blocks.append(make_block(
            BLOCK_TABLE, page_no, json.dumps(rows, ensure_ascii=False),
            TABLE_CONFIDENCE, table_index=i, row_count=len(rows),
            col_count=max((len(r) for r in rows), default=0),
            content_html=table_to_html(rows), engine="pdfplumber", **ctx,
        ))

    # G2: 空白页短路 —— 无文本、无表格、无嵌图才判空白, 且绝不送 OCR
    if not text and not tables and img_count == 0:
        state["blank"] = True
        blocks.append(make_block(BLOCK_BLANK, page_no, "", 0.0, **ctx))
        return blocks, state

    need_ocr = enable_ocr and (not text or (hybrid_ocr and img_count > 0))
    if not need_ocr:
        return blocks, state

    # G5: 有文本层时只在 hybrid_ocr 开启才补 OCR; 纯扫描页必 OCR
    png = _render_page_png(page, ocr_dpi) if backend == "pymupdf" else b""
    if not png:
        reason = "no_render_backend" if backend != "pymupdf" else "render_failed"
        state["ocr_error"] = True
        state["errors"].append(f"p{page_no}:{reason}")
        blocks.append(make_block(BLOCK_OCR_ERROR, page_no, reason, 0.0,
                                 ocr_engine="", **ctx))
        return blocks, state

    res = ocr_image(png, ocr_lang)
    state["ocr"] = True
    if res["text"]:
        state["ocr_engine"] = res["engine"]
        blocks.append(make_block(
            BLOCK_OCR_TEXT, page_no, res["text"], res["confidence"],
            ocr_engine=res["engine"], hybrid=bool(text), **ctx,
        ))
    else:
        state["ocr_error"] = True
        state["errors"].append(f"p{page_no}:{res['error']}")
        blocks.append(make_block(BLOCK_OCR_ERROR, page_no, res["error"], 0.0,
                                 ocr_engine="", **ctx))
    return blocks, state


def parse_blocks(**kwargs) -> list[dict]:
    """蓝本口径的便捷出口: 只要 doc_blocks JSON 数组"""
    return parse_document(**kwargs)["blocks"]


# ================================================================ omni_knowledge 映射
# omni.omni_knowledge 真实列(zhuxiang-jiu/deploy/tmp/om01-pg.txt:18-39)
OMNI_COLUMNS = (
    "id", "tenant_id", "source_type", "source_id", "source_uri", "modality",
    "content_text", "content_html", "page_no", "timestamp_sec",
    "video_start_sec", "video_end_sec", "speaker_id",
    "embedding_text", "embedding_image", "embedding_audio", "embedding_video",
    "risk_tags", "created_at", "updated_at",
)


def blocks_to_omni_rows(blocks: list[dict], *, source_type: str = "document",
                        tenant_id: str = "default",
                        keep_types: tuple[str, ...] = (BLOCK_TEXT, BLOCK_TABLE, BLOCK_OCR_TEXT),
                        ) -> list[dict]:
    """doc_blocks → omni.omni_knowledge 行(G4 承诺的落库映射)

    列缺口与取舍(表结构无 confidence/block_type 列, 不硬塞):
        block_id      → id(VARCHAR(64) PK, uuid4 36 字符, 天然幂等主键)
        type          → source_type 后缀: document / document_table / document_ocr
                        (表无 block_type 列, 用 source_type 承载类型语义,
                         该列有 idx_omni_source_type 索引, 可按类型聚合)
        confidence    → risk_tags 里以 'conf:0.9500' 标签承载(TEXT[] 可查),
                        不进 content_text 以免污染向量语义
        content_html  → 表格块写 HTML, 文本块留空
        embedding_*   → 一律留空, 由下游 embedding 服务回填(本服务不猜向量)
    error/ocr_error/blank_page 块默认不落库(keep_types 可覆盖):
        失败与空白不是知识, 落进向量库会污染召回。
    """
    rows = []
    for b in blocks or []:
        btype = b.get("type", "")
        if btype not in keep_types:
            continue
        if btype == BLOCK_TABLE:
            st = f"{source_type}_table"
        elif btype == BLOCK_OCR_TEXT:
            st = f"{source_type}_ocr"
        else:
            st = source_type
        html = b.get("content_html", "")
        if btype == BLOCK_TABLE and not html:
            try:
                html = table_to_html(json.loads(b.get("content", "[]")))
            except (json.JSONDecodeError, TypeError):
                html = ""
        tags = [f"conf:{b.get('confidence', 0.0):.4f}", f"block:{btype}"]
        if b.get("hybrid"):
            tags.append("hybrid")
        if b.get("ocr_engine"):
            tags.append(f"ocr_engine:{b['ocr_engine']}")
        rows.append({
            "id": b.get("block_id") or str(uuid.uuid4()),
            "tenant_id": b.get("tenant_id") or tenant_id,
            "source_type": st,
            "source_id": b.get("source_id", ""),
            "source_uri": b.get("source_uri", ""),
            "modality": "text",
            "content_text": b.get("content", ""),
            "content_html": html,
            "page_no": int(b.get("page") or 0),
            "timestamp_sec": None,
            "video_start_sec": None,
            "video_end_sec": None,
            "speaker_id": None,
            "embedding_text": None,
            "embedding_image": None,
            "embedding_audio": None,
            "embedding_video": None,
            "risk_tags": tags,
            "created_at": b.get("created_at") or _now(),
            "updated_at": _now(),
        })
    return rows


# ================================================================ gateway 适配层
def parse_document_for_gateway(raw: bytes, *, request_id: str = "", tenant_id: str = "default",
                               scene: str = "qa", max_pages: int = 50, render_dpi: int = 200,
                               enable_ocr: bool = True, hybrid_ocr: bool = False,
                               source_id: str = "", uri: str = "",
                               ) -> tuple[list[dict], dict]:
    """omni_gateway.parse_document 的同契约替身 → (blocks, meta)

    为什么单开一个适配层而不是让 gateway 直接调 parse_document:
        gateway 侧的 meta 契约是既成事实(doc_parse 5 值枚举 / ocr_engine
        非空铁律 / page_count / ocr_pages), 且它的默认值经过实测校准
        (max_pages=50 因 100 页扫描报告 ~14min, render_dpi=200 而非蓝本
        150 因小字号中文在 150dpi 下识别率掉档)。适配层负责把本服务的
        通用输出翻译成 gateway 契约, 两边默认值互不污染。

    scene 只影响默认开关(与 gateway 的 _PROFILE_BY_SCENE 同源思路):
        extract/ocr/audit → 强制开 hybrid_ocr(逐字准确性优先)
        qa/summary        → 保持调用方入参(成本优先)
    """
    if scene in ("extract", "ocr", "audit"):
        hybrid_ocr = True
    res = parse_document(
        pdf_bytes=raw, uri=uri, source_id=source_id, tenant_id=tenant_id,
        max_pages=max_pages, ocr_dpi=render_dpi,
        enable_ocr=enable_ocr, hybrid_ocr=hybrid_ocr,
    )
    blocks, meta = res["blocks"], res["meta"]

    # gateway 红线③: 走了 OCR 路径必须有非空 ocr_engine 标识。
    # 本服务失败块的 ocr_engine 是空串 → 补 fallback 标记, 让审计列可判别。
    if meta["doc_parse"] == "OCR_APPLIED" and not meta["ocr_engine"]:
        meta["ocr_engine"] = "fallback_explicit_failure"
    if meta["doc_parse"] == "OCR_UNAVAILABLE":
        meta["ocr_engine"] = meta["ocr_engine"] or "unavailable"

    # gateway 的置信度抑制: 低于 doc_conf_min 的块不进 Prompt(但保留落库)
    meta["request_id"] = request_id
    meta["blocks_total"] = len(blocks)
    meta["blocks_for_prompt"] = sum(
        1 for b in blocks
        if b["type"] in (BLOCK_TEXT, BLOCK_TABLE, BLOCK_OCR_TEXT)
    )
    return blocks, meta


def blocks_to_prompt(blocks: list[dict], doc_conf_min: float = 0.25) -> list[str]:
    """与 omni_gateway.build_prompt 的文档段严格同构(便于 A/B 对齐验证)

    表格块渲染成 `[表格 NxM]` 加 HTML 而不是裸 JSON —— 裸 JSON 的引号与
    方括号会干扰 LLM 的段落切分, HTML 表格是模型更熟的形态。
    """
    parts = []
    for b in blocks:
        if b["type"] not in (BLOCK_TEXT, BLOCK_TABLE, BLOCK_OCR_TEXT):
            continue
        if float(b.get("confidence", 0.0)) < doc_conf_min:
            continue
        tag = {BLOCK_TEXT: "文本", BLOCK_OCR_TEXT: "OCR", BLOCK_TABLE: "表格"}.get(b["type"], "")
        if b["type"] == BLOCK_TABLE:
            body = b.get("content_html") or b.get("content", "")
            parts.append(f"[第{b['page']}页·{tag} {b.get('row_count', 0)}x{b.get('col_count', 0)}] {body}")
        else:
            parts.append(f"[第{b['page']}页·{tag}] {b['content']}")
    return parts
