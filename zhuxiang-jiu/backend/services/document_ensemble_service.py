"""多模态文档解析 · Ensemble 编排层(七段: router → document → video → vision → audio → store → formatter)

蓝本形态与落地形态的对应关系
------------------------------------------------------------------
    蓝本(Triton Python Backend)              本仓(FastAPI 四层, 零 Triton)
    models/modality_router/1/model.py     →  route_modalities()
    models/document_parser/1/model.py     →  services/document_parser_service.py
    models/video_preprocessor/1/model.py  →  services/video_preprocessor_service.py
    models/vision_encoder/1/model.py      →  services/vision_encoder_service.py
    models/audio_preprocessor/1/model.py  →  services/audio_preprocessor_service.py
    models/response_formatter/1/model.py  →  format_response()
    config.pbtxt 里的 ensemble DAG        →  run_ensemble() 的顺序函数调用
    Triton 的 stage_plan 张量(TYPE_STRING)→  同一个 stage_plan dict(键名沿用蓝本)
    落库 omni_knowledge                   →  services/document_store_service.store_document
    观测面                                →  routes/document_parser_routes.py(9 个 GET)

为什么保留契约却换掉载体: 全仓无 Triton 资产(无 models/*/config.pbtxt), 也没有在跑的
GPU 推理服务。ensemble DAG 的收益(BLS 调度、显存复用、跨模型 batch)在这里为零, 代价
(多一跳 gRPC/HTTP、model repo 部署面、Python Backend 实例数调优)却是实打实的。故沿用
蓝本的 **stage_plan 键名与各 stage 的输入输出契约**, 让上游若真接了 Triton 也能平移,
但落地形态是进程内顺序调用 —— 这也正是 routes 里「解析只由受控路径触发」的第②条。

三条红线在本层的落点
------------------------------------------------------------------
    ① 原图不进 Prompt: image/audio/document 的二进制只活在 stage_plan 的载荷字段里,
       由 _STRICT_BYTE_KEYS / _LOOSE_BYTE_KEYS 看守。任何出 stage 的视图
       (public_stage_plan / response / stages[].detail)都先过 scrub_payload(),
       prompt 只由 dps.blocks_to_prompt 从**文本块**拼成, 二进制在类型上就进不去。
    ② 不允许静默失败: 每个 stage 记 ok / verdict / elapsed_ms / detail 进 stages[];
       解析降级档位在 response.omni.doc.doc_parse 原样透出; 失败档(FAILED_NO_TEXT /
       OCR_UNAVAILABLE / PARSE_ERROR)额外把 degrade_prefix 写进**回答正文**, 而不是
       只写日志 —— 调用方拿到 HTTP 200 也必须看见降级。
    ③ ocr_engine 非空可审计: 无文档时填 "none"(与 omni_gateway._parse_meta 同口径),
       有文档时由 dps 的真实引擎名填充, 任何路径都不留空串。

verdict 三值口径(与 document_store_service 台账同语义)
------------------------------------------------------------------
    correct    该 stage 的产出经校验自洽
    incorrect  该 stage 明确失败或产出不自洽
    unknown    无法校验(fail-closed: 校验不了就判 unknown, 绝不谎报 correct)
"""

import base64
import binascii
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import services.audio_preprocessor_service as aps
import services.document_parser_service as dps
import services.document_store_service as store
import services.video_preprocessor_service as vps
import services.vision_encoder_service as ves

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- stage 名
# 七段编号与 run_ensemble 里的 `# ---- Stage-N` 注释、各段函数所在的分节头一一对应。
# video 插在 document 之后、store 之前: 帧文本与文档块一样是"待落库的证据", 顺序
# 颠倒会让 store 看不到视频侧的产出。vision / audio 接在 video 之后 —— 三者互无数据
# 依赖(各自只读 stage_plan 的载荷字段), 排在 store 之前是为了让后续要把特征/转写落
# omni_knowledge 时, store 段能在同一次调用里看见全部模态的产出。
STAGE_ROUTER = "modality_router"
STAGE_DOCUMENT = "document_parser"
STAGE_VIDEO = "video_preprocessor"
STAGE_VISION = "vision_encoder"
STAGE_AUDIO = "audio_preprocessor"
STAGE_STORE = "knowledge_store"
STAGE_FORMATTER = "response_formatter"
STAGES = (
    STAGE_ROUTER, STAGE_DOCUMENT, STAGE_VIDEO, STAGE_VISION,
    STAGE_AUDIO, STAGE_STORE, STAGE_FORMATTER,
)

# ---------------------------------------------------------------- 枚举(与 gateway 对齐)
NO_DOCUMENT = "NO_DOCUMENT"
PARSE_FAILED = ("FAILED_NO_TEXT", "OCR_UNAVAILABLE", "PARSE_ERROR")

# omni_gateway.parse_document 的默认页上限(其注释: 100 页扫描报告实测 ~14min)。
# ensemble 不写死这个值: 调用方不传就用 dps 的 env 默认(200, 蓝本口径)。
GATEWAY_MAX_PAGES = 50

# 红线① 看守名单
_STRICT_BYTE_KEYS = frozenset({
    "bytes", "bytes_base64", "b64", "base64", "png_b64", "pdf_b64",
    "image_b64", "audio_b64", "video_b64",
})
_LOOSE_BYTE_KEYS = frozenset({"data", "raw", "payload"})
_BASE64_MIN_LEN = 512
_MAX_DEPTH = 16
# 脱敏占位符前缀。scrub_payload 与 find_payload_paths 共用同一常量, 避免两边
# 各自写死字面量后漂移 —— 漂移的后果是「已脱敏」被判成「泄漏」(见 _is_redacted)。
_REDACTED_PREFIX = "<redacted:"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _new_ids(body: dict) -> tuple[str, str]:
    """request_id 沿用 gateway 口径(req_+12hex), trace_id 用裸 uuid4"""
    rid = str(body.get("request_id") or "") or ("req_" + uuid.uuid4().hex[:12])
    return rid, str(uuid.uuid4())


# ================================================================ 红线①: 载荷脱敏
def _is_payload_value(value: Any) -> bool:
    """宽松键(data/raw/payload)下的值是否形似二进制载荷

    只认两种形态: bytes 家族, 或 >=512 字符且**只含 base64 字符集**的字符串。
    加长度与字符集双重门槛是为了不误伤正常业务字段 —— 响应里合法存在的
    "data": {...} / "data": [rows] 是 dict/list, 短文本也不会命中字符集判定。
    """
    if isinstance(value, (bytes, bytearray)):
        return True
    if isinstance(value, str) and len(value.strip()) >= _BASE64_MIN_LEN:
        return all(c.isalnum() or c in "+/=\r\n" for c in value.strip())
    return False


def _is_redacted(value: Any) -> bool:
    """已脱敏占位符判定: scrub_payload 的产物不得再被当成载荷

    为什么必须有这条: find_payload_paths 对 _STRICT_BYTE_KEYS 只看「值非空」, 而
    scrub_payload 刻意**保留占位符**(见其 docstring: 删键就分不清「没传文档」和
    「传了但被脱敏」)。两者相遇时, 一份已经脱敏干净的视图会被判成泄漏, 于是
    format_response 的红线① 自检把 response_formatter 记成 incorrect, 顶层
    verdict 跟着变 incorrect —— 真泄漏与假泄漏不可区分, 自检原语就失去信号价值。
    """
    return isinstance(value, str) and value.startswith(_REDACTED_PREFIX) and value.endswith(">")


def find_payload_paths(obj: Any, *, _path: str = "", _depth: int = 0) -> list[str]:
    """递归找出结构里所有二进制载荷位置(红线① 的自检原语, 测试也用它钉死)

    返回形如 ["document.bytes", "images[0].bytes_base64"] 的路径列表。
    出 stage 的视图必须为空; 非空即说明有原图/原始 PDF 泄漏到调用方可见面。
    """
    if _depth > _MAX_DEPTH:
        return [f"{_path}__depth_exceeded__"]
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k)
            sub = f"{_path}.{key}" if _path else key
            if isinstance(v, (bytes, bytearray)) or (
                key in _STRICT_BYTE_KEYS and v not in (None, "") and not _is_redacted(v)
            ) or (key in _LOOSE_BYTE_KEYS and _is_payload_value(v) and not _is_redacted(v)):
                hits.append(sub)
                continue
            hits.extend(find_payload_paths(v, _path=sub, _depth=_depth + 1))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            hits.extend(find_payload_paths(v, _path=f"{_path}[{i}]", _depth=_depth + 1))
    elif _is_payload_value(obj):
        hits.append(_path or "<root>")
    return hits


def scrub_payload(obj: Any, *, _depth: int = 0) -> Any:
    """深拷贝并把载荷替换成 "<redacted:bytes:N>" 占位(保留长度以便审计)

    为什么不直接删键: 删掉之后「上游到底传没传 PDF」在响应里就看不出来了,
    排障时无法区分「没传文档」和「传了但被脱敏」。留占位既不泄漏内容,
    又保住可观测性(安全硬规则强制项① 日志脱敏的同源思路)。
    """
    if _depth > _MAX_DEPTH:
        return "<redacted:depth_exceeded>"
    if isinstance(obj, (bytes, bytearray)):
        return f"{_REDACTED_PREFIX}bytes:{len(obj)}>"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = str(k)
            if key in _STRICT_BYTE_KEYS and v not in (None, "") and not _is_redacted(v):
                n = len(v) if isinstance(v, (bytes, bytearray, str)) else -1
                out[key] = f"{_REDACTED_PREFIX}{'bytes' if isinstance(v, (bytes, bytearray)) else 'b64'}:{n}>"
            elif key in _LOOSE_BYTE_KEYS and _is_payload_value(v) and not _is_redacted(v):
                out[key] = f"{_REDACTED_PREFIX}payload:{len(v)}>"
            else:
                out[key] = scrub_payload(v, _depth=_depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [scrub_payload(v, _depth=_depth + 1) for v in obj]
    if _is_payload_value(obj):
        return f"<redacted:bytes:{len(obj)}>"
    return obj


def public_stage_plan(stage_plan: dict) -> dict:
    """stage_plan 的对外视图: 结构完整、载荷脱敏(可安全进响应/台账/日志)"""
    return scrub_payload(stage_plan or {})


# ================================================================ Stage-1 modality_router
def _decode_b64(raw: Any) -> tuple[bytes | None, str]:
    """base64 → bytes。失败返回 (None, 原因), 绝不静默吞(红线②)"""
    if raw is None:
        return None, ""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw), ""
    if not isinstance(raw, str) or not raw.strip():
        return None, "document_bytes_not_str_or_bytes"
    try:
        return base64.b64decode(raw.strip(), validate=False), ""
    except (binascii.Error, ValueError) as e:
        return None, f"base64_decode_failed: {e.__class__.__name__}"


def _collect_message_parts(body: dict) -> tuple[set[str], list[str], dict]:
    """扫 messages: 收模态集合、拼 query_text、顺带捞出内嵌的文档/图片/音频载荷

    为什么也要扫 messages 而不只读 body["document"]: gateway 只认 body["document"],
    但 OpenAI 兼容客户端习惯把文件塞进 messages[i].content[j](type=document/file/
    image_url/input_audio)。router 两条路都收, 并用 origin 字段记明来源, 便于排障。
    """
    modalities: set[str] = set()
    query_parts: list[str] = []
    found: dict = {}
    for mi, msg in enumerate(body.get("messages") or []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            modalities.add("text")
            query_parts.append(content)
            continue
        for pi, part in enumerate(content or []):
            if not isinstance(part, dict):
                continue
            ptype = str(part.get("type") or "text")
            modalities.add(ptype)
            loc = f"messages[{mi}].content[{pi}]"
            if ptype == "text":
                query_parts.append(str(part.get("text") or ""))
            elif ptype in ("document", "file") and "document" not in found:
                found["document"] = {"part": part, "origin": loc}
            elif ptype in ("image", "image_url") and "images" not in found:
                found["images"] = [{"part": part, "origin": loc}]
            elif ptype in ("audio", "input_audio") and "audio" not in found:
                found["audio"] = {"part": part, "origin": loc}
            elif ptype == "video" and "video" not in found:
                found["video"] = {"part": part, "origin": loc}
    return modalities, query_parts, found


def _payload_of(part: dict) -> tuple[Any, str]:
    """从 message part 里取二进制: 兼容 bytes_base64 / b64 / data / 裸字符串"""
    for key in ("bytes_base64", "bytes", "b64", "base64", "data"):
        if part.get(key) not in (None, ""):
            return part[key], key
    # OpenAI 的 image_url 形态: {"type":"image_url","image_url":{"url":"data:...;base64,xxx"}}
    inner = part.get("image_url") or part.get("input_audio") or {}
    if isinstance(inner, dict):
        url = str(inner.get("url") or "")
        if "," in url and url.strip().lower().startswith("data:"):
            return url.split(",", 1)[1], "data_url"
    text = part.get("text")
    return (text, "text") if isinstance(text, str) and len(text) > _BASE64_MIN_LEN else (None, "")


def route_modalities(body: dict) -> dict:
    """Stage-1: 请求体 → stage_plan(蓝本键名 + gateway 键名的并集)

    输出契约(蓝本 models/modality_router 的 stage_plan):
        enable_document / document{source_id, uri, bytes, scene, max_pages}
        enable_image    / images[]
        enable_audio    / audio{uri, bytes}
        enable_video    / video{uri, bytes}
    并保留 gateway route_modalities 的 8 个键, 使适配层能直接把它喂回 gateway。
    """
    body = body if isinstance(body, dict) else {}
    modalities, query_parts, found = _collect_message_parts(body)
    request_id, trace_id = _new_ids(body)
    tenant_id = str((body.get("metadata") or {}).get("tenant_id") or body.get("tenant_id") or "default")

    # ---- 文档载荷: body["document"] 优先(gateway 口径), 其次 messages 内嵌
    doc_in = body.get("document") if isinstance(body.get("document"), dict) else None
    doc_origin = "body.document"
    if doc_in is None and "document" in found:
        doc_in = found["document"]["part"]
        doc_origin = found["document"]["origin"]
    doc_in = doc_in or {}

    raw_bytes = None
    bytes_key = ""
    for key in ("bytes_base64", "bytes", "b64", "base64"):
        if doc_in.get(key) not in (None, ""):
            raw_bytes, bytes_key = doc_in[key], key
            break
    if raw_bytes is None and doc_origin != "body.document" and found.get("document"):
        raw_bytes, bytes_key = _payload_of(found["document"]["part"])

    pdf_bytes, decode_err = _decode_b64(raw_bytes)
    uri = str(doc_in.get("uri") or doc_in.get("url") or "")
    source_id = str(doc_in.get("source_id") or doc_in.get("id") or "")
    try:
        max_pages = int(doc_in.get("max_pages") or 0)
    except (TypeError, ValueError):
        max_pages = 0

    enable_document = bool(pdf_bytes is not None or uri or decode_err)
    document = {
        "source_id": source_id,
        "uri": uri,
        "bytes": pdf_bytes,
        "bytes_origin": bytes_key,
        "origin": doc_origin if enable_document else "",
        "scene": str(doc_in.get("scene") or "generic"),
        "max_pages": max_pages,
        "decode_error": decode_err,
    }
    if enable_document:
        modalities.add("document")

    # ---- 图片 / 音频 / 视频: 本层只做载荷归集, 不编码不转写。视频的解码交给
    #      Stage-3 run_video_stage, 图片的特征交给 Stage-4 run_vision_stage,
    #      音频的探针与转写交给 Stage-5 run_audio_stage。
    images = list(body.get("images") or [])
    if not images and "images" in found:
        part = found["images"][0]["part"]
        raw, key = _payload_of(part)
        if raw is not None:
            images = [{"bytes": raw, "bytes_origin": key, "origin": found["images"][0]["origin"]}]
    audio_in = body.get("audio") if isinstance(body.get("audio"), dict) else None
    if audio_in is None and "audio" in found:
        part = found["audio"]["part"]
        raw, key = _payload_of(part)
        audio_in = {"bytes": raw, "bytes_origin": key,
                    "uri": str(part.get("uri") or ""), "origin": found["audio"][0]["origin"]}
    audio_in = audio_in or {}
    video_in = body.get("video") if isinstance(body.get("video"), dict) else {}

    for name, on in (("image", bool(images)), ("audio", bool(audio_in)), ("video", bool(video_in))):
        if on:
            modalities.add(name)

    return {
        # ---- gateway 契约键
        "modalities": sorted(modalities),
        "query_text": "\n".join(p for p in query_parts if p).strip(),
        "reasoning_strength": body.get("reasoning_strength", 50),
        "enable_retrieval": bool(body.get("enable_retrieval", True)),
        "stream": bool(body.get("stream", False)),
        "tools": body.get("tools") or [],
        "tool_choice": body.get("tool_choice", "auto"),
        "tenant_id": tenant_id,
        # ---- 蓝本 stage_plan 键
        "enable_document": enable_document,
        "document": document,
        "enable_image": bool(images),
        "images": images[:16],
        "enable_audio": bool(audio_in),
        "audio": audio_in,
        "enable_video": bool(video_in),
        "video": video_in,
        # ---- 编排自身审计
        "request_id": request_id,
        "trace_id": trace_id,
        "routed_at": _now_iso(),
    }


# ================================================================ Stage-2 document_parser
def _no_document_meta(stage_plan: dict) -> dict:
    """无文档时的 meta: 键集与 dps.parse_document 的 meta 同构, 便于下游一把消费

    红线③: ocr_engine 填 "none" 而不是空串; doc_parse 填 NO_DOCUMENT(gateway
    _EMPTY_PARSE 同值), 它不在 PARSE_FAILED 里 ⇒ 不触发降级前缀, 这是正确的:
    「这次请求本来就没带文档」不是失败。
    """
    return {
        "success": True, "parse_id": str(uuid.uuid4()),
        "source_uri": "", "source_id": "",
        "tenant_id": str(stage_plan.get("tenant_id") or "default"),
        "page_count": 0, "parsed_pages": 0, "truncated": False,
        "doc_parse": NO_DOCUMENT, "text_backend": "", "table_backend": "",
        "ocr_engine": "none", "ocr_pages": 0, "blank_pages": 0, "table_count": 0,
        "block_count": 0, "confidence_min": None,
        "errors": [], "degraded": ["no_document_in_request"],
        "elapsed_ms": 0, "parsed_at": _now_iso(),
    }


def _missing_bytes_result(stage_plan: dict, reason: str) -> dict:
    """enable_document=True 但拿不到二进制: 蓝本口径的 document_bytes_missing

    蓝本在此产一个 type=error 的块。本实现照做, 并把 doc_parse 定为 PARSE_ERROR
    ⇒ 触发 L4 显式降级前缀(红线②: 声明了要解析文档却没解析成, 必须让调用方看见)。
    """
    doc = stage_plan.get("document") or {}
    ctx = {"source_uri": str(doc.get("uri") or ""), "source_id": str(doc.get("source_id") or "")}
    meta = _no_document_meta(stage_plan)
    meta.update(success=False, doc_parse="PARSE_ERROR", ocr_engine="none",
                errors=[reason], degraded=["document_bytes_missing"],
                source_uri=ctx["source_uri"], source_id=ctx["source_id"])
    blocks = [dps.make_block(dps.BLOCK_ERROR, 0, reason, 0.0, **ctx)]
    return {"blocks": blocks, "meta": meta}


def run_document_stage(stage_plan: dict, *, max_pages: int | None = None,
                       enable_ocr: bool | None = None, hybrid_ocr: bool | None = None) -> dict:
    """Stage-2: stage_plan → {"blocks", "meta"}。永不抛异常(fail-closed)

    与蓝本 models/document_parser 的行为对齐点:
        - enable_document=False → 空 blocks(蓝本同样是 doc_blocks=[])
        - 声明了文档但 bytes 缺失 → 单个 error 块, content=document_bytes_missing
        - 其余 → 真实解析(文字型走结构化提取, 扫描页走 OCR, 表格单独出块)
    与蓝本的差异: 蓝本在此处吞掉 pdf 打开异常只回一个 pdf_parse_failed; 本实现
    把真实异常文本写进 error 块与 meta.errors, 不隐藏原因。

    document.scene 在本层**只作审计透出**(它随 stage_plan 进 public_stage_plan),
    不翻译给 dps.parse_document —— 后者不建模 scene。scene→hybrid_ocr 的强制档
    (extract/ocr/audit)是 gateway 契约的一部分, 只由 dps.parse_document_for_gateway
    施加; 本层要给调用方留纯粹的成本开关, 故 hybrid_ocr 只认显式入参与 env 默认。
    """
    doc = (stage_plan or {}).get("document") or {}
    if not (stage_plan or {}).get("enable_document"):
        return {"blocks": [], "meta": _no_document_meta(stage_plan or {})}

    pdf_bytes = doc.get("bytes")
    if pdf_bytes is None:
        reason = str(doc.get("decode_error") or "") or "document_bytes_missing"
        return _missing_bytes_result(stage_plan, reason)
    if isinstance(pdf_bytes, str):
        pdf_bytes, err = _decode_b64(pdf_bytes)
        if pdf_bytes is None:
            return _missing_bytes_result(stage_plan, err or "document_bytes_missing")

    pages = max_pages if max_pages is not None else (int(doc.get("max_pages") or 0) or None)
    return dps.parse_document(
        pdf_bytes=pdf_bytes,
        uri=str(doc.get("uri") or ""),
        source_id=str(doc.get("source_id") or ""),
        tenant_id=str(stage_plan.get("tenant_id") or "default"),
        max_pages=pages,
        enable_ocr=enable_ocr,
        hybrid_ocr=hybrid_ocr,
    )


# ================================================================ Stage-3 video_preprocessor
def _no_video_meta(stage_plan: dict) -> dict:
    """无视频时的 meta: 直接复用 vps.empty_meta, 键集与真实解码路径完全同构(22 键)

    与 _no_document_meta 的 degraded=["no_document_in_request"] 同构填
    "no_video_in_request": 「这次请求本来就没带视频」不是失败, 故 success=True、
    video_parse=NO_VIDEO(不在 vps.VIDEO_FAILED 里), Stage-3 记 correct。
    """
    return vps.empty_meta(
        tenant_id=str((stage_plan or {}).get("tenant_id") or "default"),
        degraded=["no_video_in_request"],
    )


def _missing_video_result(stage_plan: dict, reason: str) -> dict:
    """enable_video=True 但拿不到二进制: 与 _missing_bytes_result 同构的显式失败

    video_parse 定为 VIDEO_ERROR(在 vps.VIDEO_FAILED 里)⇒ success=False ⇒
    Stage-3 记 incorrect ⇒ response.degraded 被点亮(红线②)。但**不写降级前缀**:
    用户裁定前缀与 confidence 专属文档解析降级档, 视频故障不得混进文档语义。
    """
    video = stage_plan.get("video") or {}
    meta = _no_video_meta(stage_plan)
    meta.update(success=False, video_parse=vps.VIDEO_PARSE_ERROR,
                errors=[reason], degraded=["video_bytes_missing"],
                source_uri=str(video.get("uri") or ""),
                source_id=str(video.get("source_id") or ""))
    return {"frames": [], "meta": meta}


def run_video_stage(stage_plan: dict, *, max_frames: int | None = None,
                    stride: int | None = None, enable_ocr: bool | None = None) -> dict:
    """Stage-3: stage_plan → {"frames", "meta"}。永不抛异常(fail-closed)

    与 run_document_stage 逐档同构:
        enable_video=False     → 空 frames + NO_VIDEO meta(success=True)
        声明了视频但 bytes 缺失 → 显式 video_bytes_missing(success=False)
        其余                   → vps.decode_video 真实 cv2 解码, 可选逐帧 OCR
    帧记录只有 12 个标量字段, 不含像素二进制(红线①), 故产出可直接进响应与台账。
    """
    video = (stage_plan or {}).get("video") or {}
    if not (stage_plan or {}).get("enable_video"):
        return {"frames": [], "meta": _no_video_meta(stage_plan or {})}

    raw = video.get("bytes")
    if raw is None:
        reason = str(video.get("decode_error") or "") or "video_bytes_missing"
        return _missing_video_result(stage_plan, reason)
    if isinstance(raw, str):
        raw, err = _decode_b64(raw)
        if raw is None:
            # _decode_b64 的错因文案是文档口径(document_bytes_*), 视频侧必须改写,
            # 否则 omni.video.parse_error 会把视频故障报成文档故障 —— 审计串味。
            reason = (err or "video_bytes_missing").replace("document_bytes", "video_bytes")
            return _missing_video_result(stage_plan, reason)

    return vps.decode_video(
        video_bytes=raw,
        uri=str(video.get("uri") or ""),
        source_id=str(video.get("source_id") or ""),
        tenant_id=str(stage_plan.get("tenant_id") or "default"),
        max_frames=max_frames,
        stride=stride,
        enable_ocr=enable_ocr,
    )


# ================================================================ Stage-4 vision_encoder
def _no_image_meta(stage_plan: dict) -> dict:
    """无图片时的 meta: 复用 ves.empty_meta, 键集与真实编码路径完全同构(22 键)

    与 _no_video_meta 同构填 degraded=["no_image_in_request"]: 「这次请求本来就没带
    图片」不是失败, 故 success=True、image_parse=NO_IMAGE(不在 ves.IMAGE_FAILED 里),
    Stage-4 记 correct。
    """
    return ves.empty_meta(
        tenant_id=str((stage_plan or {}).get("tenant_id") or "default"),
        degraded=["no_image_in_request"],
    )


def _missing_image_result(stage_plan: dict, reason: str) -> dict:
    """enable_image=True 但一张图都拿不到: 与 _missing_video_result 同构的显式失败

    image_parse 定为 IMAGE_ERROR(在 ves.IMAGE_FAILED 里)⇒ success=False ⇒ Stage-4 记
    incorrect ⇒ response.degraded 被点亮(红线②)。同样**不写降级前缀**: 前缀与
    confidence 专属文档解析降级档, 视觉故障不得混进文档语义。
    """
    meta = _no_image_meta(stage_plan or {})
    meta.update(success=False, image_parse=ves.IMAGE_PARSE_ERROR,
                errors=[reason], degraded=["image_payload_missing"])
    return {"features": [], "meta": meta}


def run_vision_stage(stage_plan: dict, *, feature_dim: int | None = None,
                     max_side: int | None = None, max_images: int | None = None,
                     collect_stats: bool | None = None) -> dict:
    """Stage-4: stage_plan → {"features", "meta"}。永不抛异常(fail-closed)

    与 run_video_stage 逐档同构:
        enable_image=False      → 空 features + NO_IMAGE meta(success=True)
        声明了图片但列表为空     → 显式 image_payload_missing(success=False)
        其余                    → ves.encode_images 真解码 + 真推理后端
    两处刻意与 video 不同:
      ① **不在本层解 base64**。images 是 list, 逐项解码已由 ves.encode_images 内部
         完成; 这里再解一遍就是两份实现各自漂移的起点。
      ② **uri / source_id 不从 stage_plan 顶层取**。蓝本的 stage_plan 没有单数
         image 字段(只有 images 列表), 逐项 uri/source_id 由 ves 从每个 item 自身取,
         缺则回落空串 —— 造一个不存在的顶层字段去填它才是假审计。
    """
    plan = stage_plan or {}
    if not plan.get("enable_image"):
        return {"features": [], "meta": _no_image_meta(plan)}

    images = plan.get("images") or []
    if not images:
        return _missing_image_result(plan, "image_payload_missing")

    return ves.encode_images(
        images,
        tenant_id=str(plan.get("tenant_id") or "default"),
        feature_dim=feature_dim,
        max_side=max_side,
        max_images=max_images,
        collect_stats=collect_stats,
    )


# ================================================================ Stage-5 audio_preprocessor
def _no_audio_meta(stage_plan: dict) -> dict:
    """无音频时的 meta: 复用 aps.empty_meta(25 键), 与真实转写路径键集同构

    红线③: asr_engine 由 empty_meta 填 "none"(不是空串); audio_parse=NO_AUDIO 不在
    aps.AUDIO_FAILED 里 ⇒ success=True ⇒ Stage-5 记 correct。
    """
    return aps.empty_meta(
        tenant_id=str((stage_plan or {}).get("tenant_id") or "default"),
        degraded=["no_audio_in_request"],
    )


def _missing_audio_result(stage_plan: dict, reason: str) -> dict:
    """enable_audio=True 但拿不到二进制: 与 _missing_video_result 同构的显式失败"""
    audio = (stage_plan or {}).get("audio") or {}
    meta = _no_audio_meta(stage_plan or {})
    meta.update(success=False, audio_parse=aps.AUDIO_PARSE_ERROR,
                errors=[reason], degraded=["audio_bytes_missing"],
                source_uri=str(audio.get("uri") or ""),
                source_id=str(audio.get("source_id") or ""))
    return {"segments": [], "meta": meta}


def run_audio_stage(stage_plan: dict, *, model: str | None = None,
                    language: str | None = None, max_segments: int | None = None,
                    enable_diarization: bool | None = None) -> dict:
    """Stage-5: stage_plan → {"segments", "meta"}。永不抛异常(fail-closed)

    与 run_video_stage 逐档同构:
        enable_audio=False      → 空 segments + NO_AUDIO meta(success=True)
        声明了音频但 bytes 缺失  → 显式 audio_bytes_missing(success=False)
        其余                    → aps.parse_audio(stdlib wave 探针 + 真 ASR 后端)
    一处刻意与 video 不同: **base64 str 必须在本层解成 bytes**。aps.parse_audio 的类型
    闸门把 str 直接判为上游契约破损(其源码注释明写「base64 str 已由 run_audio_stage
    解成 bytes」), 不在这里解就会把一条合法的 base64 音频报成 AUDIO_ERROR ——
    故障归因指向了错误的一方。
    """
    plan = stage_plan or {}
    if not plan.get("enable_audio"):
        return {"segments": [], "meta": _no_audio_meta(plan)}

    audio = plan.get("audio") or {}
    raw = audio.get("bytes")
    path = audio.get("path")
    if raw is None and not path:
        reason = str(audio.get("decode_error") or "") or "audio_bytes_missing"
        return _missing_audio_result(plan, reason)
    if isinstance(raw, str):
        raw, err = _decode_b64(raw)
        if raw is None:
            # _decode_b64 的错因文案是文档口径(document_bytes_*), 音频侧必须改写,
            # 否则 omni.audio.parse_error 会把音频故障报成文档故障 —— 审计串味。
            reason = (err or "audio_bytes_missing").replace("document_bytes", "audio_bytes")
            return _missing_audio_result(plan, reason)

    return aps.parse_audio(
        audio_bytes=raw,
        path=path,
        uri=str(audio.get("uri") or ""),
        source_id=str(audio.get("source_id") or ""),
        tenant_id=str(plan.get("tenant_id") or "default"),
        model=model,
        language=language,
        max_segments=max_segments,
        enable_diarization=enable_diarization,
    )


# ================================================================ Stage-7 response_formatter
def ocr_conf_min(blocks: list[dict]) -> float | None:
    """OCR 块的最低置信度(gateway 的 ocr_conf_min 口径, dps.meta 里没有这个键)

    只对 type=ocr_text 的块取值: 文字层块的 0.95 是确定性提取的标称值, 混进来
    会把「扫描件识别质量差」这个信号冲淡, 而它正是 response_confidence 的依据。
    """
    vals = [float(b.get("confidence") or 0.0) for b in (blocks or [])
            if isinstance(b, dict) and b.get("type") == dps.BLOCK_OCR_TEXT]
    return round(min(vals), 4) if vals else None


def response_confidence(evidence: list | None, meta: dict) -> float:
    """回答置信度 = 证据条数 × 文档解析质量(gateway.response_confidence 同公式)

    为什么必须折算: 一份 conf_min=0.6 的 OCR 扫描件不该支撑 0.95 的回答置信度。
    解析失败档直接压到 <=0.2, 与 degrade_prefix 一起构成「不谎报」的两道闸。
    """
    base = min(0.99, 0.5 + 0.1 * len(evidence or []))
    conf_min = (meta or {}).get("confidence_min")
    if (meta or {}).get("block_count") and isinstance(conf_min, (int, float)):
        base = min(base, round(0.35 + 0.6 * float(conf_min), 2))
    if (meta or {}).get("doc_parse") in PARSE_FAILED:
        base = min(base, 0.2)
    return round(base, 2)


def degrade_prefix(meta: dict) -> str:
    """L4 显式降级前缀: 解析失败时写进回答正文, 让调用方在 200 响应里也看得见"""
    dp = str((meta or {}).get("doc_parse") or "")
    if dp in PARSE_FAILED:
        return f"【本地降级模式】文档解析失败({dp})，以下回答未采信文档原文。\n"
    return ""


def doc_audit(meta: dict, blocks: list[dict]) -> dict:
    """审计块: 对齐 gateway._parse_meta 的 6 键, 再补本层特有的质量指标

    红线③: doc_parse 与 ocr_engine 用 `or` 兜底成 NO_DOCUMENT / none, 绝不为空。
    """
    meta = meta or {}
    return {
        "doc_parse": str(meta.get("doc_parse") or NO_DOCUMENT),
        "ocr_engine": str(meta.get("ocr_engine") or "none"),
        "ocr_pages": int(meta.get("ocr_pages") or 0),
        "ocr_conf_min": ocr_conf_min(blocks),
        "parse_error": str(meta.get("error") or "; ".join(meta.get("errors") or []))[:300],
        "doc_block_count": len(blocks or []),
        # ---- 本层补充(蓝本六缺口 G1/G2/G6 的可观测落点)
        "parse_id": str(meta.get("parse_id") or ""),
        "page_count": int(meta.get("page_count") or 0),
        "parsed_pages": int(meta.get("parsed_pages") or 0),
        "truncated": bool(meta.get("truncated")),
        "table_count": int(meta.get("table_count") or 0),
        "blank_pages": int(meta.get("blank_pages") or 0),
        "confidence_min": meta.get("confidence_min"),
        "text_backend": str(meta.get("text_backend") or ""),
        "table_backend": str(meta.get("table_backend") or ""),
        "degraded": list(meta.get("degraded") or []),
        "errors": list(meta.get("errors") or []),
        "elapsed_ms": int(meta.get("elapsed_ms") or 0),
    }


def video_audit(meta: dict | None, frames: list[dict] | None) -> dict:
    """omni.video 视图(19 键): 与 doc_audit 同构, 让文档/视频两条审计可并排比对

    video_frame_count 与 frames_decoded 分开报: 前者是**实际交出去**的帧数
    (with_blocks=False 时上层可能裁剪), 后者是解码器抽到的帧数。两者不等即说明
    中间有人动了帧, 只报一个会把这种篡改/裁剪藏起来。
    """
    meta = meta or {}
    return {
        "video_parse": str(meta.get("video_parse") or vps.VIDEO_NO_INPUT),
        "decode_backend": str(meta.get("decode_backend") or "none"),
        "video_id": str(meta.get("video_id") or ""),
        "duration_sec": float(meta.get("duration_sec") or 0.0),
        "fps": float(meta.get("fps") or 0.0),
        "width": int(meta.get("width") or 0),
        "height": int(meta.get("height") or 0),
        "frame_count_total": int(meta.get("frame_count_total") or 0),
        "frames_scanned": int(meta.get("frames_scanned") or 0),
        "frames_decoded": int(meta.get("frames_decoded") or 0),
        "stride": int(meta.get("stride") or 0),
        "ocr_engine": str(meta.get("ocr_engine") or "none"),
        "ocr_frames": int(meta.get("ocr_frames") or 0),
        "confidence_min": meta.get("confidence_min"),
        "video_frame_count": len(frames or []),
        "parse_error": str(meta.get("error") or "; ".join(meta.get("errors") or []))[:300],
        "degraded": list(meta.get("degraded") or []),
        "errors": list(meta.get("errors") or []),
        "elapsed_ms": int(meta.get("elapsed_ms") or 0),
    }


def image_audit(meta: dict | None, features: list[dict] | None) -> dict:
    """omni.image 视图(16 键): 与 doc_audit / video_audit 同构, 三条审计可并排比对

    **不出完整向量**: 语义向量是图片内容的可逆近似, 把它整个塞进响应等于绕过
    红线①(原图不进 Prompt/响应)的精神。这里只报可复现的客观量 —— 张数、维度、
    最小模长。完整向量由 run_ensemble 的 out["image_features"] 交出(受 with_blocks
    控制), 不进 response。

    image_feature_count 与 images_encoded 分开报, 理由同 video_frame_count 与
    frames_decoded: 前者是实际交出去的条数(with_blocks=False 时上层会裁空),
    后者是编码器真产出的条数。两者不等即说明中间有人动了特征。
    """
    meta = meta or {}
    return {
        "image_parse": str(meta.get("image_parse") or ves.IMAGE_NO_INPUT),
        "pixel_backend": str(meta.get("pixel_backend") or "none"),
        "encode_backend": str(meta.get("encode_backend") or "none"),
        "model_ready": bool(meta.get("model_ready")),
        "image_id": str(meta.get("image_id") or ""),
        "images_total": int(meta.get("images_total") or 0),
        "images_decoded": int(meta.get("images_decoded") or 0),
        "images_encoded": int(meta.get("images_encoded") or 0),
        "feature_dim": int(meta.get("feature_dim") or 0),
        "feature_norm_min": meta.get("feature_norm_min"),
        "stats_collected": int(meta.get("stats_collected") or 0),
        "image_feature_count": len(features or []),
        # ves.empty_meta 只有 errors(复数), 没有 vps 那个单数 error 键, 故这里
        # 不照抄 video_audit 的 `meta.get("error") or ...` —— 读一个生产者从不写
        # 的键, 只会让后来者以为存在这条通路。
        "parse_error": "; ".join(meta.get("errors") or [])[:300],
        "degraded": list(meta.get("degraded") or []),
        "errors": list(meta.get("errors") or []),
        "elapsed_ms": int(meta.get("elapsed_ms") or 0),
    }


def audio_audit(meta: dict | None, segments: list[dict] | None) -> dict:
    """omni.audio 视图(20 键): 与 doc_audit / video_audit / image_audit 同构

    transcribed 与 segment_count 必须**同时**报: 本机无 whisper 时 parse_audio 走
    FAILED_NO_ASR —— probe 真值齐全(采样率/时长/RMS 都是实测)但转写为零。只报
    probe 数值会被读成"这段音频没人说话", 只报 segment_count 又看不出"到底读没
    读到音频"。这正是红线② 要消灭的静默失败, 故两个键一个都不省。

    红线③: asr_engine 恒非空, 无后端时是 "none"(aps.empty_meta 已填), 这里再兜
    一次 "none" 是为了 meta 缺键(如 Stage-5 崩溃后手搓)时也不留空串。
    """
    meta = meta or {}
    return {
        "audio_parse": str(meta.get("audio_parse") or aps.AUDIO_NO_INPUT),
        "probe_backend": str(meta.get("probe_backend") or "none"),
        "asr_engine": str(meta.get("asr_engine") or "none"),
        "diarization_engine": str(meta.get("diarization_engine") or "none"),
        "audio_id": str(meta.get("audio_id") or ""),
        "sample_rate": int(meta.get("sample_rate") or 0),
        "channels": int(meta.get("channels") or 0),
        "sampwidth": int(meta.get("sampwidth") or 0),
        "duration_sec": float(meta.get("duration_sec") or 0.0),
        "frames_read": int(meta.get("frames_read") or 0),
        "rms": meta.get("rms"),
        "peak": meta.get("peak"),
        "transcribed": bool(meta.get("transcribed")),
        "segment_count": int(meta.get("segment_count") or 0),
        "segment_count_out": len(segments or []),
        "confidence_min": meta.get("confidence_min"),
        "parse_error": "; ".join(meta.get("errors") or [])[:300],
        "degraded": list(meta.get("degraded") or []),
        "errors": list(meta.get("errors") or []),
        "elapsed_ms": int(meta.get("elapsed_ms") or 0),
    }


def compose_prompt(query_text: str, evidence: list | None, blocks: list[dict],
                   *, doc_conf_min: float = 0.25, video_frames: list[dict] | None = None,
                   video_meta: dict | None = None, video_conf_min: float = 0.25,
                   image_features: list[dict] | None = None, image_meta: dict | None = None,
                   audio_segments: list[dict] | None = None, audio_meta: dict | None = None,
                   audio_conf_min: float = 0.0) -> str:
    """拼 Prompt: 文档段走 dps.blocks_to_prompt, 骨架与 gateway.build_prompt 同构

    为什么不用 gateway.build_prompt 的原文: 它对每个块只截 `content[:400]` 且不
    区分类型 —— 表格块的 content 是 JSON 行数组, 截断后是残缺 JSON, LLM 读不出
    行列关系。dps.blocks_to_prompt 已经把表格渲染成 `[表格 NxM] <html>` 并按
    doc_conf_min 过滤低质量块, 这里只负责套上 evidence/问题两段外壳。

    红线①: 只有 text/table/ocr_text 三类块能进 Prompt(dps 内部已过滤), 原图
    字节在任何分支都拿不到入口。

    视频段同理: 进 Prompt 的只有 vps.make_frame 那 12 个标量字段里的 text, 帧的
    像素在 vps 出函数时就不存在。无文本帧但 frames_decoded>0 时仍打一行
    video_summary_line —— 否则"视频解开了却一帧文本都没有"会被读成"没传视频",
    正好是红线② 要消灭的静默失败。

    图片段: 进 Prompt 的只有 ves.features_to_prompt 渲染的客观统计(尺寸/模式/
    亮度/边缘密度)与"有真向量时补一句维度与模长", **向量数值本身永不进 Prompt**
    (ves 侧已钉死)。摘要行的触发条件用 images_decoded, 与视频段用 frames_decoded
    同理: "图解开了但无编码器权重"必须被读出来, 而不是静默成"没传图"。

    音频段: 进 Prompt 的只有 aps.make_segment 的 text 与时间戳, 音频字节在 aps
    出函数时就不存在(本机无 ASR 时甚至一个字节都不落盘)。摘要行的触发条件取
    duration_sec 或 segment_count 二者之一 —— 本机常态是 FAILED_NO_ASR: probe
    真值齐全、转写为零, 只按 segments 判会静默成"没传音频"。阈值默认 0.0 而非
    vps 的 0.25, 因为 aps 的 confidence 恒 0.0(无可校准真值, 不伪造), 沿用 0.25
    会把全部真转写滤光。
    """
    parts: list[str] = []
    doc_parts = dps.blocks_to_prompt(blocks or [], doc_conf_min)
    if doc_parts:
        parts.append("【文档内容】\n" + "\n".join(doc_parts))
    vid_parts = vps.frames_to_prompt(video_frames or [], video_conf_min)
    if vid_parts or (video_meta or {}).get("frames_decoded"):
        parts.append("【视频内容】\n" + vps.video_summary_line(video_meta or {})
                     + ("\n" + "\n".join(vid_parts) if vid_parts else ""))
    img_parts = ves.features_to_prompt(image_features or [], image_meta)
    if img_parts or (image_meta or {}).get("images_decoded"):
        parts.append("【图片内容】\n" + ves.image_summary_line(image_meta or {})
                     + ("\n" + "\n".join(img_parts) if img_parts else ""))
    aud_parts = aps.segments_to_prompt(audio_segments or [], audio_conf_min)
    aud_meta = audio_meta or {}
    if aud_parts or aud_meta.get("duration_sec") or aud_meta.get("segment_count"):
        parts.append("【音频内容】\n" + aps.audio_summary_line(aud_meta)
                     + ("\n" + "\n".join(aud_parts) if aud_parts else ""))
    if evidence:
        parts.append("【知识库检索】\n" + "\n".join(
            f"[{e.get('source_id', '')} p{e.get('page', '')}] {e.get('content', '')}"
            for e in evidence if isinstance(e, dict)))
    parts.append("【问题】" + (query_text or ""))
    parts.append("请基于以上证据回答；如证据不足请明确说明。")
    return "\n\n".join(parts)


def format_response(*, stage_plan: dict, blocks: list[dict], meta: dict,
                    stages: list[dict], store_result: dict | None = None,
                    evidence: list | None = None, answer_text: str = "",
                    model: str = "omni-1", usage: dict | None = None,
                    route: dict | None = None, prompt: str = "",
                    video_meta: dict | None = None,
                    video_frames: list[dict] | None = None,
                    image_meta: dict | None = None,
                    image_features: list[dict] | None = None,
                    audio_meta: dict | None = None,
                    audio_segments: list[dict] | None = None) -> dict:
    """Stage-7: 各 stage 产出 → OpenAI chat.completion 形状的响应 + omni 审计块

    本层**不调用任何 LLM**: answer_text 由调用方(gateway 的候选路由 / 示例脚本)给。
    理由是 ensemble 的职责边界止于「把文档变成可信的上下文与可审计的元数据」,
    生成侧的候选路由、超时、重试在 gateway 里已经有一套, 这里重造只会分叉。

    prompt 只从文本块拼(dps.blocks_to_prompt), 二进制在类型上进不来(红线①);
    返回体里的 stage_plan 视图已脱敏, find_payload_paths 结果恒为空(测试钉死)。

    omni 的四张审计视图(doc / video / image / audio)刻意同构: 排障时四个模态的
    档位、后端、耗时、错误可以并排比对。它们只报**可复现的客观量**, 语义向量
    与音频字节都不进 response —— 完整特征由 run_ensemble 的 out["image_features"]
    交出(受 with_blocks 控制), 与 doc_blocks 同一条通道。
    """
    stage_plan = stage_plan or {}
    meta = meta or {}
    blocks = blocks or []
    prefix = degrade_prefix(meta)
    answer = prefix + (answer_text or "")
    store_result = store_result or {}

    return {
        "id": str(stage_plan.get("request_id") or ""),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": answer},
            "finish_reason": "stop",
        }],
        "usage": usage or {},
        "route": route or {"base_url": "local-fallback", "model": ""},
        "confidence": response_confidence(evidence, meta),
        # stage 台账里有 ok=False 的段也算降级(用户裁定): 只看 response 的 HTTP
        # 客户端, 在 router 崩时原本会读到 degraded:false + confidence:0.5 +
        # 空正文, 形同谎报。但**只动这个布尔**: 正文【本地降级模式】前缀与
        # confidence 压到 0.2 仍专属文档解析失败档(FAILED_NO_TEXT /
        # OCR_UNAVAILABLE / PARSE_ERROR), 不把 router/store 故障混进文档语义。
        # 判据取 ok 而非 verdict: store_enabled=False 的干跑记 verdict=unknown
        # 但 ok=True(store_disabled_by_caller), 那是调用方的选择, 不是降级。
        "degraded": bool(prefix) or bool(store_result.get("error"))
        or any(not s.get("ok", True) for s in stages if isinstance(s, dict)),
        "omni": {
            "request_id": str(stage_plan.get("request_id") or ""),
            "trace_id": str(stage_plan.get("trace_id") or ""),
            "tenant_id": str(stage_plan.get("tenant_id") or "default"),
            "modalities": list(stage_plan.get("modalities") or []),
            "doc": doc_audit(meta, blocks),
            "video": video_audit(video_meta, video_frames),
            "image": image_audit(image_meta, image_features),
            "audio": audio_audit(audio_meta, audio_segments),
            "store": {
                "rows": int(store_result.get("rows") or 0),
                "mirrored": int(store_result.get("mirrored") or 0),
                "recorded": bool(store_result.get("recorded")),
                "pg_status": str((store_result.get("pg") or {}).get("status") or store.PG_DISABLED),
                "pg_written": int((store_result.get("pg") or {}).get("written") or 0),
                "error": str(store_result.get("error") or ""),
            },
            "prompt_chars": len(prompt or ""),
            "evidence_count": len(evidence or []),
            # 必须拷贝: 调用方(run_ensemble)在本函数返回**之后**才追加
            # response_formatter 自己的台账条目。若这里交出活引用, 响应体是否
            # 含最后一段(它自己)就取决于「后续有没有再 scrub_payload 深拷贝一次」
            # —— 别名带来的不确定性正是红线② 要消灭的东西。故这里刻意写成
            # 「前 N-1 段的快照」而非钉死段号: 段数从 5 扩到 7 时这行不用动。
            # 完整台账由 run_ensemble 的顶层 out["stages"] 负责透出。
            "stages": list(stages),
            "stage_plan": public_stage_plan(stage_plan),
            "formatted_at": _now_iso(),
        },
    }


# ================================================================ 端到端编排
def _stage(name: str, ok: bool, verdict: str, t0: float, detail: str = "") -> dict:
    return {"stage": name, "ok": bool(ok), "verdict": verdict,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "detail": detail[:400], "at": _now_iso()}


def observe(parse_id: str) -> dict:
    """观测面读回(与 9 个 GET 端点同一 SQL 口径, 但不走 HTTP)

    为什么需要它: routes 刻意不提供 POST /parse(匿名可达的 OCR 放大器), 于是
    「解析完留下了什么」只能从存储侧读回。ensemble 跑完直接调本函数即可自证
    闭环, 不必为了看一眼结果而起 uvicorn。
    """
    out = {"parse_id": parse_id, "parse": None, "found": False, "stats": {},
           "knowledge_total": 0, "events": []}
    if not parse_id:
        return out
    try:
        row = store.get_parse(parse_id)
        out["parse"] = row
        out["found"] = row is not None
        out["stats"] = store.parse_stats()
        out["knowledge_total"] = store.knowledge_count()
        out["events"] = store.list_ledger(parse_id=parse_id, limit=20)
    except Exception as e:
        out["error"] = f"{e.__class__.__name__}: {e}"[:200]
        logger.warning("ensemble observe 读回失败 parse_id=%s: %s", parse_id, e)
    return out


def _fallback_stage_plan() -> dict:
    """Stage-1 崩溃时的本地最小 stage_plan(键集与 route_modalities({}) 逐键对齐)

    为什么必须自带一份而不能再调 route_modalities({}): 兜底若复用刚崩的那个
    函数, 遇到与 body 无关的故障(模块级损坏 / 依赖缺失)会**二次抛出**并穿透
    run_ensemble, 而 run_ensemble 的 docstring 承诺的是「永不抛异常」; 且二次
    抛出时 stage_plan 未绑定, 后续 stage_plan["request_id"] 还会 NameError。
    故这里只用 stdlib(uuid/datetime), 零模块内依赖, 结构上不可能再崩。

    语义 = 「什么都没路由出来」: enable_* 全 False、载荷全空, 于是下游 Stage-2
    落 NO_DOCUMENT, 而不是伪造一次解析。键集漂移由 test_document_parser_p2 的
    _fallback_stage_plan 键断言抓(与 router 输出对齐)。
    """
    return {
        "modalities": [], "query_text": "", "reasoning_strength": 50,
        "enable_retrieval": True, "stream": False, "tools": [], "tool_choice": "auto",
        "tenant_id": "default", "enable_document": False,
        "document": {"source_id": "", "uri": "", "bytes": None, "bytes_origin": "",
                     "origin": "", "scene": "generic", "max_pages": 0, "decode_error": ""},
        "enable_image": False, "images": [], "enable_audio": False, "audio": {},
        "enable_video": False, "video": {},
        "request_id": "req_" + uuid.uuid4().hex[:12],
        "trace_id": str(uuid.uuid4()),
        "routed_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def run_ensemble(body: dict, *, evidence: list | None = None, answer_text: str = "",
                 source_type: str = "document", tenant_id: str = "",
                 store_enabled: bool = True, write_pg_enabled: bool = True,
                 max_pages: int | None = None, enable_ocr: bool | None = None,
                 hybrid_ocr: bool | None = None, model: str = "omni-1",
                 with_blocks: bool = True, observe_after: bool = True,
                 max_frames: int | None = None,
                 enable_video_ocr: bool | None = None,
                 feature_dim: int | None = None, max_side: int | None = None,
                 max_images: int | None = None, collect_stats: bool | None = None,
                 audio_model: str | None = None, audio_language: str | None = None,
                 max_segments: int | None = None,
                 enable_diarization: bool | None = None) -> dict:
    """Ensemble 端到端: router → parser → video → vision → audio → store → formatter

    永不抛异常(与 store_document 同契约): 任何 stage 崩了都记进 stages[] 并
    给出 incorrect/unknown verdict, 让调用方看见而不是收到一个 500。

    参数取舍:
        evidence       检索结果由调用方传入(本层不做向量检索, 见 gateway 的 vector_search)
        answer_text    生成结果同上; 空串时响应正文只剩降级前缀(如有)
        store_enabled  关掉可跑「只解析不落库」的干跑, 此时 store stage 记 unknown
        write_pg_enabled 默认 True: 未配 DSN 时落 PG_DISABLED(常态非故障), 正好把
                       四态机的真实落点跑出来, 而不是靠打桩假装成功
        with_blocks    False 可显著缩小响应(只要审计与 prompt, 不要逐块内容),
                       同时裁掉 doc_blocks / video_frames / image_features /
                       audio_segments 四类可能很大的载荷
        max_frames     视频抽帧上限; None 走 vps 的 env 默认(16)
        enable_video_ocr 逐帧 OCR 开关。与文档的 enable_ocr 刻意分开: 抽帧数通常
                       远多于页数, 打开的成本高一个量级, 必须由调用方显式决定
        feature_dim    视觉特征维度声明; None 走 ves 的 env 默认(0=未指定)。
                       本仓无 omni_llm_trtllm, 维度只能由接入方给定(蓝本 §10.4)
        max_side / max_images / collect_stats 视觉侧上限与统计开关, 均 None 走 env 默认
        audio_model / audio_language / max_segments / enable_diarization 音频侧旋钮,
                       均 None 走 aps 的 env 默认。音频的 model 刻意命名为 audio_model
                       而不是 model: 后者的既有语义是 **LLM 模型名**, 两者混用会让
                       "我指定了 model" 这句话在响应里不可判定
    """
    t_all = time.perf_counter()
    stages: list[dict] = []
    body = body if isinstance(body, dict) else {}

    # ---- Stage-1 router
    t0 = time.perf_counter()
    try:
        stage_plan = route_modalities(body)
        stages.append(_stage(STAGE_ROUTER, True, "correct", t0,
                             f"modalities={','.join(stage_plan['modalities']) or 'none'}; "
                             f"enable_document={stage_plan['enable_document']}"))
    except Exception as e:
        # 不能再调 route_modalities({}): 兜底复用刚崩的函数, 遇到与 body 无关的
        # 故障(模块级损坏 / 依赖缺失)会二次抛出并穿透本函数, 违反上面 docstring
        # 承诺的「永不抛异常」; 且二次抛出时 stage_plan 未绑定, 紧接着的
        # stage_plan["request_id"] 还会 NameError。
        stage_plan = _fallback_stage_plan()
        stages.append(_stage(STAGE_ROUTER, False, "incorrect", t0,
                             f"{e.__class__.__name__}: {e}"))

    if tenant_id:
        stage_plan["tenant_id"] = str(tenant_id)
    request_id = stage_plan["request_id"]
    parse_id = ""
    blocks: list[dict] = []
    meta = _no_document_meta(stage_plan)
    frames: list[dict] = []
    vmeta = _no_video_meta(stage_plan)
    features: list[dict] = []
    imeta = _no_image_meta(stage_plan)
    segments: list[dict] = []
    ameta = _no_audio_meta(stage_plan)
    store_result: dict = {}
    prompt = ""

    # ---- Stage-2 document_parser
    t0 = time.perf_counter()
    try:
        parsed = run_document_stage(stage_plan, max_pages=max_pages,
                                    enable_ocr=enable_ocr, hybrid_ocr=hybrid_ocr)
        blocks = list(parsed.get("blocks") or [])
        meta = dict(parsed.get("meta") or {})
        parse_id = str(meta.get("parse_id") or "")
        ok = bool(meta.get("success"))
        verdict = "correct" if ok else "incorrect"
        stages.append(_stage(STAGE_DOCUMENT, ok, verdict, t0,
                             f"doc_parse={meta.get('doc_parse')}; blocks={len(blocks)}; "
                             f"ocr_engine={meta.get('ocr_engine') or 'none'}; "
                             f"tables={meta.get('table_count') or 0}; "
                             f"blank={meta.get('blank_pages') or 0}"))
    except Exception as e:
        stages.append(_stage(STAGE_DOCUMENT, False, "incorrect", t0, f"{e.__class__.__name__}: {e}"))
        meta = _no_document_meta(stage_plan)
        meta.update(success=False, doc_parse="PARSE_ERROR", errors=[f"stage_crash: {e}"[:200]])
        parse_id = str(meta.get("parse_id") or "")

    # ---- Stage-3 video_preprocessor
    t0 = time.perf_counter()
    try:
        vparsed = run_video_stage(stage_plan, max_frames=max_frames, enable_ocr=enable_video_ocr)
        frames = list(vparsed.get("frames") or [])
        vmeta = dict(vparsed.get("meta") or {})
        ok = bool(vmeta.get("success"))
        stages.append(_stage(STAGE_VIDEO, ok, "correct" if ok else "incorrect", t0,
                             f"video_parse={vmeta.get('video_parse')}; frames={len(frames)}; "
                             f"ocr_engine={vmeta.get('ocr_engine') or 'none'}; "
                             f"backend={vmeta.get('decode_backend') or 'none'}"))
    except Exception as e:
        # run_video_stage 自身承诺永不抛; 这里再兜一层是因为 vps 的模块级导入
        # 失败或 meta 键缺失同样会让本函数穿透 —— 与 Stage-2 的兜底同一理由。
        stages.append(_stage(STAGE_VIDEO, False, "incorrect", t0, f"{e.__class__.__name__}: {e}"))
        vmeta = _no_video_meta(stage_plan)
        vmeta.update(success=False, video_parse=vps.VIDEO_PARSE_ERROR,
                     errors=[f"stage_crash: {e}"[:200]])

    # ---- Stage-4 vision_encoder
    t0 = time.perf_counter()
    try:
        vencoded = run_vision_stage(stage_plan, feature_dim=feature_dim, max_side=max_side,
                                    max_images=max_images, collect_stats=collect_stats)
        features = list(vencoded.get("features") or [])
        imeta = dict(vencoded.get("meta") or {})
        ok = bool(imeta.get("success"))
        stages.append(_stage(STAGE_VISION, ok, "correct" if ok else "incorrect", t0,
                             f"image_parse={imeta.get('image_parse')}; features={len(features)}; "
                             f"pixel_backend={imeta.get('pixel_backend') or 'none'}; "
                             f"encode_backend={imeta.get('encode_backend') or 'none'}"))
    except Exception as e:
        # run_vision_stage 自身承诺永不抛; 这里再兜一层是因为 ves 的模块级导入
        # 失败或 meta 键缺失同样会让本函数穿透 —— 与 Stage-2/3 的兜底同一理由。
        stages.append(_stage(STAGE_VISION, False, "incorrect", t0, f"{e.__class__.__name__}: {e}"))
        imeta = _no_image_meta(stage_plan)
        imeta.update(success=False, image_parse=ves.IMAGE_PARSE_ERROR,
                     errors=[f"stage_crash: {e}"[:200]])

    # ---- Stage-5 audio_preprocessor
    t0 = time.perf_counter()
    try:
        aparsed = run_audio_stage(stage_plan, model=audio_model, language=audio_language,
                                  max_segments=max_segments, enable_diarization=enable_diarization)
        segments = list(aparsed.get("segments") or [])
        ameta = dict(aparsed.get("meta") or {})
        ok = bool(ameta.get("success"))
        # detail 里 asr_engine 与 transcribed 必须同时出现: 本机常态是
        # FAILED_NO_ASR(探针真值齐全、转写为零), 只报 engine=none 会被读成
        # "音频没到", 只报 transcribed=False 又看不出到底有没有后端。
        stages.append(_stage(STAGE_AUDIO, ok, "correct" if ok else "incorrect", t0,
                             f"audio_parse={ameta.get('audio_parse')}; segments={len(segments)}; "
                             f"asr_engine={ameta.get('asr_engine') or 'none'}; "
                             f"probe_backend={ameta.get('probe_backend') or 'none'}"))
    except Exception as e:
        stages.append(_stage(STAGE_AUDIO, False, "incorrect", t0, f"{e.__class__.__name__}: {e}"))
        ameta = _no_audio_meta(stage_plan)
        ameta.update(success=False, audio_parse=aps.AUDIO_PARSE_ERROR,
                     errors=[f"stage_crash: {e}"[:200]])

    # ---- Stage-6 knowledge_store(本地镜像 + 台账 + 可选 PG)
    t0 = time.perf_counter()
    if not store_enabled:
        stages.append(_stage(STAGE_STORE, True, "unknown", t0, "store_disabled_by_caller"))
    else:
        try:
            store_result = store.store_document(
                blocks, meta, source_type=source_type,
                tenant_id=str(stage_plan.get("tenant_id") or "default"),
                write_pg_enabled=write_pg_enabled, request_id=request_id)
            ok = bool(store_result.get("success"))
            pg_status = str((store_result.get("pg") or {}).get("status") or "")
            stages.append(_stage(STAGE_STORE, ok, "correct" if ok else "incorrect", t0,
                                 f"mirrored={store_result.get('mirrored')}/"
                                 f"{store_result.get('rows')}; pg={pg_status}; "
                                 f"err={store_result.get('error') or '-'}"))
        except Exception as e:
            stages.append(_stage(STAGE_STORE, False, "incorrect", t0, f"{e.__class__.__name__}: {e}"))
            store_result = {"success": False, "error": f"store_crash: {e}"[:200]}

    # ---- Stage-7 response_formatter
    t0 = time.perf_counter()
    try:
        prompt = compose_prompt(stage_plan.get("query_text") or "", evidence, blocks,
                                video_frames=frames, video_meta=vmeta,
                                image_features=features, image_meta=imeta,
                                audio_segments=segments, audio_meta=ameta)
        response = format_response(
            stage_plan=stage_plan, blocks=blocks, meta=meta, stages=stages,
            store_result=store_result, evidence=evidence, answer_text=answer_text,
            model=model, prompt=prompt, video_meta=vmeta, video_frames=frames,
            image_meta=imeta, image_features=features,
            audio_meta=ameta, audio_segments=segments)
        # 红线① 出 stage 前自检: 响应里若还挂着二进制载荷, 就地脱敏并记账
        leaks = find_payload_paths(response)
        if leaks:
            response = scrub_payload(response)
            stages.append(_stage(STAGE_FORMATTER, False, "incorrect", t0,
                                 f"payload_leaked={','.join(leaks[:5])}"))
        else:
            stages.append(_stage(STAGE_FORMATTER, True, "correct", t0,
                                 f"chars={len(response['choices'][0]['message']['content'])}; "
                                 f"prompt_chars={len(prompt)}; "
                                 f"confidence={response['confidence']}"))
    except Exception as e:
        stages.append(_stage(STAGE_FORMATTER, False, "incorrect", t0, f"{e.__class__.__name__}: {e}"))
        response = {"id": request_id, "object": "chat.completion", "model": model,
                    "choices": [], "confidence": 0.0, "degraded": True,
                    "omni": {"request_id": request_id, "doc": doc_audit(meta, blocks),
                             "video": video_audit(vmeta, frames),
                             "image": image_audit(imeta, features),
                             "audio": audio_audit(ameta, segments),
                             "store": {}, "stages": stages, "error": str(e)[:200]}}

    out = {
        "success": all(s["ok"] for s in stages),
        "request_id": request_id,
        "trace_id": stage_plan.get("trace_id", ""),
        "parse_id": parse_id,
        "verdict": "correct" if all(s["verdict"] == "correct" for s in stages) else (
            "incorrect" if any(s["verdict"] == "incorrect" for s in stages) else "unknown"),
        # 完整台账只能由编排层透出(红线②): formatter 无法在自己的响应里审计
        # 自己 —— format_response 被调用时, response_formatter 这一条还没记进
        # stages[]。故 response.omni.stages 恒为前 6 段的快照, 第 7 段(含它自己
        # 是否触发红线① 就地脱敏)只有这里的活引用看得见。
        "stages": stages,
        "stage_plan": public_stage_plan(stage_plan),
        "prompt": prompt,
        "doc_blocks": blocks if with_blocks else [],
        "video_frames": frames if with_blocks else [],
        "video_meta": vmeta,
        # 四类模态产物走同一条通道、受同一个开关管辖: with_blocks=False 时全部裁空。
        # 视觉向量是 list[float], 不落在 find_payload_paths 的判定面上(它只认 bytes
        # 家族与 >=512 字符的 base64 串), 但体积与 doc_blocks 同量级 —— 若不一起受
        # with_blocks 管辖, "只要审计不要内容"的调用方仍会被塞进几十 KB 的浮点数组。
        "image_features": features if with_blocks else [],
        "image_meta": imeta,
        "audio_segments": segments if with_blocks else [],
        "audio_meta": ameta,
        "meta": meta,
        "store": store_result,
        "response": response,
        "elapsed_ms": int((time.perf_counter() - t_all) * 1000),
    }
    if observe_after and parse_id:
        out["observation"] = observe(parse_id)
    return out
