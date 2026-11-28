"""多模态文档解析 · video_preprocessor(Ensemble Stage-3)

蓝本来源与形态改造
------------------------------------------------------------------
蓝本只给了 audio_preprocessor / vision_encoder 的**桩实现**(TODO: 接入真实 ASR /
CLIP-ViT), 没有 video_preprocessor。本服务按 document_parser 的同构范式补齐:
剥掉 Triton 外壳(全仓零 Triton 资产), 纯函数产出 frames + meta, 由 ensemble 的
run_video_stage 消费, 与 doc_blocks 走同一条审计/降级/脱敏通道。

真实后端(与蓝本"占位实现"的关键差别)
------------------------------------------------------------------
    解码后端  cv2(OpenCV) VideoCapture + VideoWriter。**本仓实测**: cv2 5.0.0 可用,
              getBuildInformation() 含 FFMPEG, mp4v 写读往返 16 帧成立;
              而 av / imageio / imageio_ffmpeg / pymediainfo / moviepy **全部缺失**,
              shutil.which("ffmpeg"/"ffprobe") 均为 None ⇒ 系统级 ffmpeg 不可依赖,
              cv2 内建后端是唯一真实可用路径。
    OCR 后端  逐帧委托 dps.ocr_image(tesseract → winsdk → 显式失败), 不另起一条
              OCR 降级链 —— 两条链会给出两套 ocr_engine 口径, 审计面对不齐。
    路径白名单 复用 dps.safe_read_path(仓根 + 系统临时目录 + DOCPARSE_ALLOW_ROOTS),
              不新建 env: 安全硬规则⑧ 只应有一个允许根清单。

三处刻意不照搬 document_parser
------------------------------------------------------------------
    ① 不设 1024B 下限。dps 的 file_too_small 门槛来自 PDF 有固定文件头与最小
       交叉引用表; 视频容器没有等价的"最小合法体积", 一个 30 帧 64x48 的 mp4v
       短片完全可能低于该值。设下限只会把合法输入误判成 FAILED, 故解码成败一律
       以 cv2 的嗅探结果为准。
    ② 帧**不携带像素二进制**。红线① 要求原图不进 Prompt、不出对外视图; 与其靠
       scrub_payload 事后脱敏, 不如在类型上就不产出 —— PNG 编码只在送 OCR 的
       瞬时局部变量里存在, 出函数的 frame 只有 12 个标量字段。
    ③ VideoCapture 只吃文件路径不吃 bytes。故 bytes 入参会先落系统临时目录
       (该目录本就在 dps._allowed_roots 白名单内), finally 里 unlink, 不残留。

video_parse 六态(与 dps.doc_parse 同构, 但**不触发降级前缀**)
------------------------------------------------------------------
    NO_VIDEO             本次请求没带视频(不是失败)
    FRAMES_EXTRACTED     至少抽到 1 帧
    FAILED_NO_FRAMES     容器打得开但一帧都读不出
    FAILED_DECODE        cv2 打不开(损坏 / 编码不支持)
    FAILED_NO_DECODER    cv2 或 numpy 缺失, 本层无解码能力
    VIDEO_ERROR          入参不合法(bytes 与 path 都没有 / 路径越界)

为什么失败态不写 degrade_prefix: 用户裁定「前缀与 confidence 仍专属文档解析降级档
(FAILED_NO_TEXT/OCR_UNAVAILABLE/PARSE_ERROR), 避免把非文档故障混进文档语义」。
故视频失败只经 stages[].ok=False 点亮 response.degraded, 并在 omni.video 里原样
透出档位 —— 红线② 要的"调用方看得见"依然成立, 只是载体不是正文前缀。

fail-closed(安全硬规则强制项③): decode_video 永不抛异常, 解码不了就产显式失败态
而不是返回空 frames 假装"这视频没内容"; capability() 如实上报后端而不是谎报可用。
"""

import contextlib
import logging
import math
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import services.document_parser_service as dps

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- video_parse 枚举
VIDEO_NO_INPUT = "NO_VIDEO"
VIDEO_FRAMES_OK = "FRAMES_EXTRACTED"
VIDEO_FAILED_NO_FRAMES = "FAILED_NO_FRAMES"
VIDEO_FAILED_DECODE = "FAILED_DECODE"
VIDEO_FAILED_NO_DECODER = "FAILED_NO_DECODER"
VIDEO_PARSE_ERROR = "VIDEO_ERROR"
VIDEO_PARSE_STATES = (
    VIDEO_NO_INPUT, VIDEO_FRAMES_OK, VIDEO_FAILED_NO_FRAMES,
    VIDEO_FAILED_DECODE, VIDEO_FAILED_NO_DECODER, VIDEO_PARSE_ERROR,
)
# 失败态集合(与 ens.PARSE_FAILED 同语义: 用于判定 success=False)
VIDEO_FAILED = (
    VIDEO_FAILED_NO_FRAMES, VIDEO_FAILED_DECODE,
    VIDEO_FAILED_NO_DECODER, VIDEO_PARSE_ERROR,
)

# ---------------------------------------------------------------- 配置(env 可调)
# 蓝本 document_parser 用 max_pages=200 防超大 PDF 阻塞; 视频侧的等价闸门是
# max_frames —— 抽帧数直接决定 OCR 调用次数, 是本层唯一的成本放大器。
_ENV_MAX_FRAMES = "VIDEOPARSE_MAX_FRAMES"
_ENV_STRIDE = "VIDEOPARSE_STRIDE"
_ENV_ENABLE_OCR = "VIDEOPARSE_ENABLE_OCR"
_ENV_OCR_LANG = "VIDEOPARSE_OCR_LANG"

# 默认抽 16 帧: 与 stage_plan 的 images[:16] 同量级, 也是主流 VLM 的单请求帧上限。
DEFAULT_MAX_FRAMES = 16
# stride=0 表示"按 max_frames 自动均分"; 显式给正整数则强制固定步长(便于复现)。
DEFAULT_STRIDE = 0
# OCR 默认关: 逐帧 OCR 在 winsdk 上单帧数百毫秒, 打开必须由调用方显式决定。
DEFAULT_ENABLE_OCR = False

# cv2 打不开 bytes 时的落盘后缀白名单。不在表内一律用 .mp4 —— 容器判定实际由
# cv2 嗅探内容完成, 后缀只是提示; 白名单的意义是杜绝把外部字符串拼进文件名。
_KNOWN_SUFFIXES = frozenset({
    ".mp4", ".m4v", ".mov", ".avi", ".mkv", ".webm", ".flv", ".wmv", ".mpg", ".mpeg",
})
_DEFAULT_SUFFIX = ".mp4"


# ================================================================ 能力探测
def _cv2_np() -> tuple[Any, Any]:
    """惰性取 (cv2, numpy); 任一缺失返回 (None, None)

    必须成对判定: cv2 的 VideoCapture.read() 返回 numpy.ndarray, 缺 numpy 时
    cv2 自身 import 就会失败, 但反过来 numpy 在而 cv2 不在同样无解码能力。
    分开判会给出"decode_backend=cv2 但一帧都读不出"的自相矛盾审计。
    """
    cv2 = dps._try_import("cv2")
    np = dps._try_import("numpy")
    if cv2 is None or np is None:
        return None, None
    return cv2, np


def capability() -> dict:
    """如实上报视频解码能力(fail-closed: 不谎报可用)

    decode_ready=False 时, 任何带视频的请求必出 FAILED_NO_DECODER 而不是空 frames。
    ffmpeg_cmd 恒为空是**本机真值**而非缺陷: cv2 的内建 FFMPEG 后端不需要系统
    ffmpeg 二进制, 把它报成"缺 ffmpeg 所以不能解码"会误导排障方向。
    """
    cv2, np = _cv2_np()
    build = ""
    if cv2 is not None:
        with contextlib.suppress(Exception):
            build = str(cv2.getBuildInformation())
    ocr_cap = dps.capability()

    return {
        "success": True,
        "checked_at": dps._now(),
        "decode_backend": "opencv" if cv2 is not None else "",
        "decode_backend_version": str(getattr(cv2, "__version__", "")) if cv2 else "",
        "numpy_version": str(getattr(np, "__version__", "")) if np else "",
        "ffmpeg_builtin": "FFMPEG" in build.upper(),
        "ffmpeg_cmd": shutil.which("ffmpeg") or "",
        "ffprobe_cmd": shutil.which("ffprobe") or "",
        "writer_backend": "opencv" if cv2 is not None else "",
        "ocr_engine_source": "document_parser_service",
        "ocr_engines": list(ocr_cap.get("ocr_engines") or []),
        "ocr_ready": bool(ocr_cap.get("ocr_ready")),
        "decode_ready": cv2 is not None,
        "defaults": {
            "max_frames": dps._env_int(_ENV_MAX_FRAMES, DEFAULT_MAX_FRAMES, 1, 512),
            "stride": dps._env_int(_ENV_STRIDE, DEFAULT_STRIDE, 0, 10000),
            "enable_ocr": dps._env_bool(_ENV_ENABLE_OCR, DEFAULT_ENABLE_OCR),
            "ocr_lang": dps._env_str(_ENV_OCR_LANG, "chi_sim+eng"),
        },
        "degraded": [d for d in (
            "" if cv2 is not None else "no_decode_backend",
            "" if (ocr_cap.get("ocr_engines")) else "no_ocr_engine",
        ) if d],
    }


# ================================================================ meta / frame 构造
def empty_meta(*, tenant_id: str = "default", source_uri: str = "", source_id: str = "",
               video_parse: str = VIDEO_NO_INPUT, success: bool = True,
               errors: list[str] | None = None, degraded: list[str] | None = None) -> dict:
    """22 键 meta 骨架(与 dps.parse_document 的 21 键 meta 同构, 便于下游一把消费)

    键序刻意与 dps 对齐(标识 → 计数 → 后端 → 置信 → 错误 → 耗时 → 时间戳), 让
    "文档解析"与"视频解析"两条审计在同一个视图里可并排比对。
    红线③: ocr_engine 恒非空 —— 没做 OCR 时填 "none" 而不是空串。
    """
    return {
        "success": bool(success),
        "video_id": str(uuid.uuid4()),
        "source_uri": source_uri,
        "source_id": source_id,
        "tenant_id": tenant_id or "default",
        "video_parse": video_parse,
        "decode_backend": "opencv" if _cv2_np()[0] is not None else "",
        "frame_count_total": 0,
        "frames_scanned": 0,
        "frames_decoded": 0,
        "duration_sec": 0.0,
        "fps": 0.0,
        "width": 0,
        "height": 0,
        "stride": 0,
        "ocr_engine": "none",
        "ocr_frames": 0,
        "confidence_min": None,
        "errors": list(errors or []),
        "degraded": list(degraded or []),
        "elapsed_ms": 0,
        "parsed_at": dps._now(),
    }


def make_frame(*, index: int, sample_index: int, time_sec: float, width: int, height: int,
               text: str = "", confidence: float = 0.0, ocr_applied: bool = False,
               ocr_engine: str = "none", source_uri: str = "", source_id: str = "") -> dict:
    """12 键帧记录。**不含任何像素二进制**(红线① 在类型上就进不去)

    confidence 一律 round 4 位并夹在 [0,1](与 dps.make_block 同口径), 防止 winsdk
    的固定值或 tesseract 的词级均值越界后污染 omni.video.confidence_min。
    未做 OCR 的帧 confidence=0.0 是**诚实值**而非缺失: 它表达"这帧没有文本证据",
    frames_to_prompt 据此自然跳过, 不需要额外的 ocr_applied 分支。
    """
    return {
        "frame_id": str(uuid.uuid4()),
        "index": int(index),
        "sample_index": int(sample_index),
        "time_sec": round(max(0.0, float(time_sec)), 3),
        "width": int(width),
        "height": int(height),
        "ocr_applied": bool(ocr_applied),
        "ocr_engine": ocr_engine or "none",
        "text": text if isinstance(text, str) else str(text),
        "confidence": round(max(0.0, min(1.0, float(confidence))), 4),
        "source_uri": source_uri,
        "source_id": source_id,
    }


# ================================================================ 解码内部件
def _suffix_for(uri: str) -> str:
    """从 uri 猜容器后缀, 不在白名单内一律 .mp4(杜绝外部字符串进文件名)"""
    ext = Path(str(uri or "")).suffix.lower()
    return ext if ext in _KNOWN_SUFFIXES else _DEFAULT_SUFFIX


def _stride_of(total: int, max_frames: int, stride: int | None) -> int:
    """抽帧步长: 显式 stride 优先, 否则按总帧数均分到 max_frames

    total<=0(容器未报帧数, 流式/损坏索引常见)时返回 1 —— 宁可多扫也不能因为
    "不知道有多长"就跳帧, 否则前 max_frames 帧之外全部丢失且无从察觉。
    """
    if stride is not None and stride > 0:
        return int(stride)
    if total <= 0 or max_frames <= 0:
        return 1
    return max(1, math.ceil(total / max_frames))


def _scan(cv2: Any, cap: Any, *, max_frames: int, stride: int) -> tuple[list, int, bool]:
    """顺序读帧并按 stride 抽样; 返回 (保留帧, 已扫描帧数, 是否因上限提前停)

    为什么是"全序扫描 + 取模抽样"而不是 cap.set(CAP_PROP_POS_FRAMES) 跳帧:
    多数容器(尤其 H.264 长 GOP)的随机定位会退化成"从最近关键帧解到目标帧",
    既慢又可能返回与请求序号不符的帧。顺序读一次是唯一可复现的取帧方式。

    capped 的判定要多读一帧: 若刚好在最后一帧达到 max_frames, 再读会返回 False,
    此时不算"提前停" —— 少读这一次就会把完整扫描谎报成截断。
    """
    kept: list = []
    scanned = 0
    while True:
        ret, frame = cap.read()
        if not ret or frame is None:
            return kept, scanned, False
        idx = scanned
        scanned += 1
        if idx % stride:
            continue
        kept.append((idx, frame))
        if len(kept) >= max_frames:
            probe, _ = cap.read()
            return kept, scanned, bool(probe)


def _ocr_frame(cv2: Any, frame: Any, lang: str) -> tuple[str, float, str, str]:
    """单帧 → (文本, 置信度, 引擎, 错误)。编码失败也走显式错误, 不静默返回空串"""
    try:
        ok, buf = cv2.imencode(".png", frame)
    except Exception as e:
        return "", 0.0, "", f"frame_encode_crash: {e.__class__.__name__}"
    if not ok or buf is None:
        return "", 0.0, "", "frame_encode_failed"
    res = dps.ocr_image(buf.tobytes(), lang)
    return (str(res.get("text") or ""), float(res.get("confidence") or 0.0),
            str(res.get("engine") or ""), str(res.get("error") or ""))


# ================================================================ 解析入口
def decode_video(*, video_bytes: bytes | None = None, path: str | os.PathLike[str] | None = None,
                 uri: str = "", source_id: str = "", tenant_id: str = "default",
                 max_frames: int | None = None, stride: int | None = None,
                 enable_ocr: bool | None = None, ocr_lang: str | None = None) -> dict:
    """视频 → {"frames": [...], "meta": {...}}。永不抛异常(fail-closed)

    frames 只含 12 键标量记录(见 make_frame), 像素在函数内即编即弃。
    max_frames/stride/enable_ocr 传 None 时依次回落到 env 默认。
    """
    t_start = time.perf_counter()

    limit = max_frames if max_frames is not None else dps._env_int(
        _ENV_MAX_FRAMES, DEFAULT_MAX_FRAMES, 1, 512)
    step_env = stride if stride is not None else dps._env_int(_ENV_STRIDE, DEFAULT_STRIDE, 0, 10000)
    do_ocr = enable_ocr if enable_ocr is not None else dps._env_bool(_ENV_ENABLE_OCR, DEFAULT_ENABLE_OCR)
    lang = ocr_lang or dps._env_str(_ENV_OCR_LANG, "chi_sim+eng")
    src_uri = str(uri or "")
    meta = empty_meta(tenant_id=str(tenant_id or "default"), source_uri=src_uri,
                      source_id=str(source_id or ""))

    def _done(frames: list[dict], video_parse: str, *, success: bool,
              errors: list[str] | None = None, degraded: list[str] | None = None) -> dict:
        meta.update(
            success=success, video_parse=video_parse,
            frames_decoded=len(frames),
            errors=list(errors or []), degraded=list(degraded or []),
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            parsed_at=dps._now(),
        )
        return {"frames": frames, "meta": meta}

    # ---- ① 入参: bytes 与 path 至少要有一个(红线②: 显式失败而不是空 frames)
    if video_bytes is None and not path:
        return _done([], VIDEO_PARSE_ERROR, success=False,
                     errors=["video_bytes_missing"], degraded=["no_video_payload"])
    # 类型闸门必须早于 tempfile 写入: base64 str 已由 run_video_stage 解成 bytes,
    # 走到这里的 str / int / dict 都属上游契约破损。少了这道闸门, fh.write(int) 会抛
    # TypeError 穿透到调用方 —— 直接违背本函数"永不抛异常"的 fail-closed 承诺
    # (安全硬规则强制项③), 也使档位表里声明的这一档永远走不到。
    if video_bytes is not None and not isinstance(video_bytes, (bytes, bytearray)):
        return _done([], VIDEO_PARSE_ERROR, success=False,
                     errors=["video_bytes_not_str_or_bytes"], degraded=["no_video_payload"])

    # ---- ② 解码能力
    cv2, _np = _cv2_np()
    if cv2 is None:
        return _done([], VIDEO_FAILED_NO_DECODER, success=False,
                     errors=["no_decode_backend: cv2_or_numpy_missing"],
                     degraded=["no_decode_backend"])

    # ---- ③ bytes 落临时文件(VideoCapture 只吃路径); path 走白名单校验
    tmp_name = ""
    try:
        if video_bytes is not None:
            fd, tmp_name = tempfile.mkstemp(suffix=_suffix_for(src_uri), prefix="videoparse_")
            with os.fdopen(fd, "wb") as fh:
                fh.write(video_bytes)
            target = tmp_name
        else:
            target = str(dps.safe_read_path(path))
    except ValueError as e:
        return _done([], VIDEO_PARSE_ERROR, success=False, errors=[str(e)[:200]],
                     degraded=["video_path_rejected"])
    except OSError as e:
        return _done([], VIDEO_PARSE_ERROR, success=False,
                     errors=[f"video_tempfile_failed: {e.__class__.__name__}"],
                     degraded=["video_io_failed"])

    try:
        return _decode_file(cv2, target, meta, _done, limit=limit, stride_env=step_env,
                            do_ocr=do_ocr, lang=lang)
    except Exception as e:
        # 兜住 cv2 内部的非 Python 级异常(损坏容器可触发编解码器抛错)
        return _done([], VIDEO_FAILED_DECODE, success=False,
                     errors=[f"decode_crash: {e.__class__.__name__}: {e}"[:200]],
                     degraded=["decode_crash"])
    finally:
        if tmp_name:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _decode_file(cv2: Any, target: str, meta: dict, _done: Any, *,
                 limit: int, stride_env: int, do_ocr: bool, lang: str) -> dict:
    """打开 → 读属性 → 抽帧 → (可选)逐帧 OCR → 收口 meta"""
    cap = cv2.VideoCapture(target)
    if not cap.isOpened():
        cap.release()
        return _done([], VIDEO_FAILED_DECODE, success=False,
                     errors=[f"video_open_failed: {Path(target).name}"],
                     degraded=["decode_failed"])
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        stride = _stride_of(total, limit, stride_env if stride_env > 0 else None)

        kept, scanned, capped = _scan(cv2, cap, max_frames=limit, stride=stride)
    finally:
        cap.release()

    meta.update(
        frame_count_total=max(total, scanned), frames_scanned=scanned,
        duration_sec=round(total / fps, 3) if (total > 0 and fps > 0) else 0.0,
        fps=round(fps, 3), width=width, height=height, stride=stride,
    )

    frames: list[dict] = []
    ocr_errors: list[str] = []
    engines: set[str] = set()
    confs: list[float] = []
    src_uri = str(meta.get("source_uri") or "")
    src_id = str(meta.get("source_id") or "")

    for sample_index, (idx, img) in enumerate(kept):
        f_h, f_w = int(img.shape[0]), int(img.shape[1])
        if not width:
            width = f_w
        if not height:
            height = f_h
        text, conf, engine, err = ("", 0.0, "", "")
        if do_ocr:
            text, conf, engine, err = _ocr_frame(cv2, img, lang)
            if engine:
                engines.add(engine)
            if err:
                ocr_errors.append(f"frame{idx}: {err}")
            if text.strip():
                confs.append(conf)
        frames.append(make_frame(
            index=idx, sample_index=sample_index,
            time_sec=(idx / fps) if fps > 0 else 0.0,
            width=f_w, height=f_h, text=text.strip(), confidence=conf,
            ocr_applied=do_ocr, ocr_engine=engine or "none",
            source_uri=src_uri, source_id=src_id,
        ))

    if not frames:
        return _done([], VIDEO_FAILED_NO_FRAMES, success=False,
                     errors=["video_no_frames"], degraded=["no_frames_decoded"])

    degraded: list[str] = []
    if capped:
        degraded.append("frame_scan_capped")
    if total <= 0:
        degraded.append("frame_count_unknown")
    if do_ocr and not engines:
        degraded.append("ocr_engine_unavailable")

    # OCR 汇总回填 meta: engines/confs 若不落到 ocr_engine/ocr_frames/
    # confidence_min, 开了 OCR 也永远审计成 "none"/0/None —— 那等于红线③ 在
    # 视频侧失守。多引擎并存时取字典序首个, 与 dps 单页一引擎的口径一致。
    meta.update(
        width=width, height=height,
        ocr_engine=(sorted(engines)[0] if engines else "none"),
        ocr_frames=len(confs),
        confidence_min=(round(min(confs), 4) if confs else None),
    )
    return _done(frames, VIDEO_FRAMES_OK, success=True,
                 errors=ocr_errors[:20], degraded=degraded)


# ================================================================ 出口: Prompt
def video_summary_line(meta: dict) -> str:
    """视频整体信息行。帧本身没有"标题", 元数据就是可进 Prompt 的唯一结构化事实"""
    m = meta or {}
    dur = float(m.get("duration_sec") or 0.0)
    fps = float(m.get("fps") or 0.0)
    return (f"[视频·{m.get('video_parse') or VIDEO_NO_INPUT}] "
            f"{int(m.get('width') or 0)}x{int(m.get('height') or 0)}, "
            f"{dur:.1f}s@{fps:.1f}fps, 总帧 {int(m.get('frame_count_total') or 0)}, "
            f"抽帧 {int(m.get('frames_decoded') or 0)}(步长 {int(m.get('stride') or 0)})")


def frames_to_prompt(frames: list[dict], video_conf_min: float = 0.25) -> list[str]:
    """帧 → Prompt 行。与 dps.blocks_to_prompt 同构: 低于阈值的帧不进 Prompt

    只输出 OCR 出文字的帧 —— 无文字的帧进 Prompt 只是噪声, 且它的 confidence
    本就是 0.0(未取证), 阈值判定天然把它挡掉。
    """
    parts: list[str] = []
    for f in frames or []:
        if not isinstance(f, dict):
            continue
        text = str(f.get("text") or "").strip()
        if not text:
            continue
        if float(f.get("confidence") or 0.0) < video_conf_min:
            continue
        ts = float(f.get("time_sec") or 0.0)
        parts.append(f"[第{int(f.get('index') or 0)}帧·{ts:.1f}s·"
                     f"{f.get('ocr_engine') or 'none'}] {text}")
    return parts
