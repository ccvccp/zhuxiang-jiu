"""多模态文档解析 · audio_preprocessor(Ensemble Stage-5)

蓝本来源与落地形态
------------------------------------------------------------------
蓝本 models/audio_preprocessor/1/model.py 是**桩实现**(TODO: 接入 Whisper /
pyannote.audio), 且在 §1.4 缺口 G5 / §10.4 里程碑 P3 / §12.1 限制 L4 三处登记为
「未授权、未实现」。本服务把它补齐为**真探针 + 真 ASR 后端 + 诚实失败态**, 形态与
Stage-3 video_preprocessor / Stage-4 vision_encoder 逐段同构: 剥掉 Triton 外壳,
纯函数产出 segments + meta, 由 ensemble 的 run_audio_stage 消费, 与 doc_blocks /
video_frames / image_features 走同一条审计/降级/脱敏通道。

真实后端(与蓝本"占位实现"的关键差别)
------------------------------------------------------------------
    探针后端  stdlib `wave`(零第三方成本)。**本仓实测**: whisper / faster_whisper /
              pyannote / librosa / soundfile / scipy **全部缺失**, cv2 不解音频,
              shutil.which("ffmpeg"/"ffprobe") 均为 None ⇒ 本机不存在任何可用的
              音频解码/转写路径。stdlib wave 是唯一能拿到真值的一层: PCM WAV 的
              采样率 / 声道 / 位深 / 时长 / 帧数 / RMS / peak 全部可复现地算出。
    ASR 后端  faster_whisper(int8 CPU) 优先 → openai-whisper 兜底。两者都**只吃
              文件路径**, 故 bytes 入参需落系统临时目录(该目录本就在
              dps._allowed_roots 白名单内), finally 里 unlink。
    路径白名单 复用 dps.safe_read_path, 不新建 env: 安全硬规则⑧ 只应有一个允许根清单。

四处刻意不照搬蓝本 / 不照搬 Stage-3
------------------------------------------------------------------
    ① **闸门顺序与 video 刻意相反: probe 先, ASR 后**。video 的能力闸门(cv2 缺失)
       必须先于 tempfile 写盘, 否则白写; 音频的 probe 用 stdlib wave, 零第三方成本,
       先 probe 能在 ASR 后端缺失时**保住真值** —— 审计面看得见"音频确实到了、确实
       可读、采样率/时长/RMS 是多少, 但我不能转写它", 信息量远大于直接拒。
       这**不是伪造转写**: transcribed=False 时 segments 必为空(测试钉死)。
    ② **音频原始字节尽量不落盘**。只有确认存在可用 ASR 后端时才写 tempfile;
       本机(无 whisper)走 io.BytesIO 直接 probe, 用户音频一个字节都不进磁盘。
       这是隐私收益, 不是性能优化。
    ③ **不给转写编造置信度**。Whisper 只吐 avg_logprob / no_speech_prob, 两者都不是
       "这段转写正确"的可比概率; 硬映射会造出无法校准的数, 违背 dps.WINOCR_CONFIDENCE
       的既有裁定(宁给固定值也不伪造精度)—— 而固定值本身同样是伪造。故 confidence
       一律 0.0, 同时记 degraded=asr_confidence_uncalibrated, 让审计面明确知道
       "有文本、无置信取证"。segments_to_prompt 的阈值因此必须是 0.0(与 vps 的
       0.25 不同), 否则全部转写会被自己 invented 的阈值滤光。
    ④ **说话人分离只留接口位, 不实现**。pyannote.audio 的 Pipeline 需要 HF token
       下载受限权重(触安全硬规则②/④ 风险), 本机不可达, 且我无法验证其 API 形态
       —— 写一段跑不了的调用等于伪造能力。故 diarization_available 如实上报,
       请求开启而不可用时只记 degraded=no_diarization(**不算失败**), segment.speaker
       恒为空串, segments_to_prompt 也就不会打印任何说话人标签。

audio_parse 六态(与 vps.video_parse / ves.image_parse 同构, 但**不触发降级前缀**)
------------------------------------------------------------------
    NO_AUDIO             本次请求没带音频(不是失败)
    TRANSCRIBED          至少产出一条真转写段(必须有真 ASR 后端)
    FAILED_NO_SEGMENTS   ASR 跑通但零 segment(静音 / 全被判非语音)
    FAILED_DECODE        连 stdlib wave 都读不出(非 PCM WAV / 文件损坏)
    FAILED_NO_ASR        音频可读但无 ASR 后端 ⇒ 有真值无转写(本机默认档)
    AUDIO_ERROR          入参不合法(bytes 类型错 / 路径越界 / 体积超限)

为什么失败态不写 degrade_prefix: 沿用 Stage-3 的用户裁定「前缀与 confidence 专属
文档解析降级档」, 音频故障只经 stages[].ok=False 点亮 response.degraded, 并在
omni.audio 里原样透出档位。

fail-closed(安全硬规则强制项③): parse_audio 永不抛异常, 转不出文本就产显式失败态
而不是返回探针数值假装"这就是转写"; capability() 如实上报 asr_ready。
"""

import array
import contextlib
import io
import logging
import math
import os
import shutil
import tempfile
import time
import uuid
import wave
from pathlib import Path
from typing import Any

import services.document_parser_service as dps

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- audio_parse 枚举
AUDIO_NO_INPUT = "NO_AUDIO"
AUDIO_TRANSCRIBED = "TRANSCRIBED"
AUDIO_FAILED_NO_SEGMENTS = "FAILED_NO_SEGMENTS"
AUDIO_FAILED_DECODE = "FAILED_DECODE"
AUDIO_FAILED_NO_ASR = "FAILED_NO_ASR"
AUDIO_PARSE_ERROR = "AUDIO_ERROR"
AUDIO_PARSE_STATES = (
    AUDIO_NO_INPUT, AUDIO_TRANSCRIBED, AUDIO_FAILED_NO_SEGMENTS,
    AUDIO_FAILED_DECODE, AUDIO_FAILED_NO_ASR, AUDIO_PARSE_ERROR,
)
# 失败态集合(与 vps.VIDEO_FAILED / ves.IMAGE_FAILED 同语义: 用于判定 success=False)
AUDIO_FAILED = (
    AUDIO_FAILED_NO_SEGMENTS, AUDIO_FAILED_DECODE,
    AUDIO_FAILED_NO_ASR, AUDIO_PARSE_ERROR,
)

# ---------------------------------------------------------------- 配置(env 可调)
_ENV_MODEL = "AUDIOPARSE_MODEL"
_ENV_LANGUAGE = "AUDIOPARSE_LANGUAGE"
_ENV_MAX_SEGMENTS = "AUDIOPARSE_MAX_SEGMENTS"
_ENV_MAX_BYTES = "AUDIOPARSE_MAX_BYTES"
_ENV_MAX_DURATION = "AUDIOPARSE_MAX_DURATION"
_ENV_DIARIZATION = "AUDIOPARSE_ENABLE_DIARIZATION"

# "base" 是 Whisper 家族里精度/耗时的常用折中档; 不做默认 "tiny" 是因为中文短语音
# 在 tiny 上的错字率足以让转写失去取证价值。接入方按机器改。
DEFAULT_MODEL = "base"
# 空串 = 交给 Whisper 自动检测语种。写死 "zh" 会把外语会议转成乱码中文。
DEFAULT_LANGUAGE = ""
DEFAULT_MAX_SEGMENTS = 200
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
# 600s: probe 只读前 10 分钟算 RMS, 防止一条 3 小时会议录音把内存吃满。
DEFAULT_MAX_DURATION = 600
DEFAULT_ENABLE_DIARIZATION = False

# 落盘后缀白名单。与 vps/ves._KNOWN_SUFFIXES 同理: 杜绝把外部字符串拼进文件名。
_KNOWN_SUFFIXES = frozenset({
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr",
})
_DEFAULT_SUFFIX = ".wav"


# ================================================================ 能力探测
def _numpy() -> Any:
    """numpy(缺失时 RMS 走 stdlib array 手工平方和)"""
    return dps._try_import("numpy")


def _asr_probe() -> str:
    """只探测 ASR 后端**可用性**, 不加载权重

    必须与 _run_asr 分开: probe 结果决定"要不要把音频字节写进临时文件"(见模块
    docstring ②), 若在 probe 阶段就 load 模型, 一台没装 whisper 的机器每次请求都要
    白付一次 import 失败成本, 且无法实现"无 ASR 就不落盘"的隐私收益。
    """
    if dps._try_import("faster_whisper") is not None:
        return "faster_whisper"
    if dps._try_import("whisper") is not None:
        return "whisper"
    return ""


def _diarization_probe() -> str:
    """说话人分离后端可用性(本机恒为空, 见模块 docstring ④)"""
    return "pyannote" if dps._try_import("pyannote.audio") is not None else ""


def capability() -> dict:
    """如实上报音频处理能力(fail-closed: 不谎报可用)

    asr_ready=False 时, 任何带音频的请求必出 FAILED_NO_ASR 而不是空 segments
    假装"这段音频没说话"。ffmpeg_cmd 恒为空是**本机真值**而非缺陷: Whisper 系
    依赖 ffmpeg 解非 WAV 容器, 报出来是为了让排障者知道"mp3 走不通"的根因。
    """
    asr = _asr_probe()
    asr_mod = dps._try_import(asr) if asr else None
    return {
        "success": True,
        "checked_at": dps._now(),
        # stdlib wave 恒可用; 不为"Python 被裁掉标准库"加防御(生产不可达)。
        "probe_backend": "wave",
        "asr_backend": asr,
        "asr_backend_version": str(getattr(asr_mod, "__version__", "")) if asr_mod else "",
        "diarization_backend": _diarization_probe(),
        "diarization_available": bool(_diarization_probe()),
        "asr_ready": bool(asr),
        "numpy_version": str(getattr(_numpy(), "__version__", "")) if _numpy() else "",
        "ffmpeg_cmd": shutil.which("ffmpeg") or "",
        "ffprobe_cmd": shutil.which("ffprobe") or "",
        "defaults": {
            "model": dps._env_str(_ENV_MODEL, DEFAULT_MODEL),
            "language": dps._env_str(_ENV_LANGUAGE, DEFAULT_LANGUAGE),
            "max_segments": dps._env_int(_ENV_MAX_SEGMENTS, DEFAULT_MAX_SEGMENTS, 1, 10000),
            "max_bytes": dps._env_int(_ENV_MAX_BYTES, DEFAULT_MAX_BYTES, 1024, 2 * 1024 * 1024 * 1024),
            "max_duration": dps._env_int(_ENV_MAX_DURATION, DEFAULT_MAX_DURATION, 0, 86400),
            "enable_diarization": dps._env_bool(_ENV_DIARIZATION, DEFAULT_ENABLE_DIARIZATION),
        },
        "degraded": [d for d in (
            "" if asr else "no_asr_backend",
            "" if _diarization_probe() else "no_diarization_backend",
            "" if (shutil.which("ffmpeg")) else "no_ffmpeg_cmd",
        ) if d],
    }


# ================================================================ meta / segment 构造
def empty_meta(*, tenant_id: str = "default", source_uri: str = "", source_id: str = "",
               audio_parse: str = AUDIO_NO_INPUT, success: bool = True,
               errors: list[str] | None = None, degraded: list[str] | None = None) -> dict:
    """25 键 meta 骨架(键序刻意对齐 vps.empty_meta / ves.empty_meta 便于并排比对)

    键序: 标识 → 后端 → 真值 → 计数 → 置信 → 错误 → 耗时 → 时间戳。
    红线③: asr_engine 恒非空 —— 没做转写时填 "none" 而不是空串(与 dps 的
    ocr_engine="none" / vps 的 ocr_engine="none" 同口径)。
    """
    return {
        "success": bool(success),
        "audio_id": str(uuid.uuid4()),
        "source_uri": source_uri,
        "source_id": source_id,
        "tenant_id": tenant_id or "default",
        "audio_parse": audio_parse,
        "asr_engine": "none",
        "asr_backend_version": "",
        "diarization_engine": "none",
        "probe_backend": "wave",
        "transcribed": False,
        "sample_rate": 0,
        "channels": 0,
        "sampwidth": 0,
        "duration_sec": 0.0,
        "frames_read": 0,
        "rms": None,
        "peak": None,
        "segment_count": 0,
        "confidence_min": None,
        "language": "",
        "errors": list(errors or []),
        "degraded": list(degraded or []),
        "elapsed_ms": 0,
        "parsed_at": dps._now(),
    }


def make_segment(*, index: int, start_sec: float, end_sec: float, text: str,
                 speaker: str = "", confidence: float = 0.0, language: str = "",
                 source_uri: str = "", source_id: str = "") -> dict:
    """10 键转写段记录。**不含任何音频字节**(红线① 在类型上就进不去, 同 make_frame)

    confidence 一律 round 4 位并夹在 [0,1](与 dps.make_block / vps.make_frame 同口径)。
    本层恒传 0.0 —— 理由见模块 docstring ③(Whisper 无可比置信度, 不伪造)。
    end_sec < start_sec 时纠正为 start_sec: 上游 ASR 偶发倒挂, 不纠正会让
    segments_to_prompt 打出 "[3.2s-1.1s]" 这种自相矛盾的时间戳。
    """
    s = round(max(0.0, float(start_sec)), 3)
    e = round(max(0.0, float(end_sec)), 3)
    return {
        "segment_id": str(uuid.uuid4()),
        "index": int(index),
        "start_sec": s,
        "end_sec": max(s, e),
        "text": text if isinstance(text, str) else str(text),
        "speaker": speaker or "",
        "confidence": round(max(0.0, min(1.0, float(confidence))), 4),
        "language": language or "",
        "source_uri": source_uri,
        "source_id": source_id,
    }


# ================================================================ 探针(stdlib wave)
def _probe_wav(src: Any, *, max_duration: int) -> tuple[dict, str]:
    """读 PCM WAV 头 + 前 max_duration 秒样本 → (真值 dict, error)

    src 可以是路径 str 或 file-like(io.BytesIO): wave.open 两者都吃。这使
    "无 ASR 后端时音频字节不落盘"成为可能(模块 docstring ②)。
    max_duration<=0 表示不设上限(readframes(-1) 读全部)—— 调用方需自负内存。
    """
    try:
        with wave.open(src, "rb") as wf:
            sr = int(wf.getframerate())
            ch = int(wf.getnchannels())
            sw = int(wf.getsampwidth())
            total = int(wf.getnframes())
            want = -1
            if max_duration > 0 and sr > 0:
                want = int(max_duration * sr)
                want = min(want, total) if total > 0 else want
            capped = bool(total > 0 and 0 <= want < total)
            raw = wf.readframes(want)
    except (wave.Error, EOFError, OSError) as e:
        # wave 只认 PCM WAV: mp3/m4a 一律落这里。**不当致命错误**——若 ASR 后端在,
        # 它能靠 ffmpeg 解压缩容器, 探针失败只记 degraded(见 parse_audio)。
        return {}, f"audio_decode_failed: {e.__class__.__name__}"

    frames_read = len(raw) // (sw * ch) if (sw > 0 and ch > 0) else 0
    dur = (total / sr) if (total > 0 and sr > 0) else (frames_read / sr if sr > 0 else 0.0)
    rms, peak, degraded = _levels(raw, sw)
    if capped:
        degraded.append("audio_capped")
    return {
        "sample_rate": sr, "channels": ch, "sampwidth": sw,
        "frame_count_total": total, "frames_read": frames_read,
        "duration_sec": round(dur, 3), "rms": rms, "peak": peak,
        "degraded": degraded,
    }, ""


def _levels(raw: bytes, sampwidth: int) -> tuple[float | None, float | None, list[str]]:
    """样本 → (RMS, peak, degraded)。归一化到 [0,1](除以该位深的满量程)

    numpy 优先(向量化); 缺失时回退 stdlib array + 手工平方和。两条路径的口径
    必须一致, 否则不同机器上的 rms 不可比 —— 这与 ves._stats 对 edge_density
    的处理同理(近似值必须显式标 degraded)。
    24-bit(sampwidth==3)两条路径都不支持: array 无 3 字节整型, numpy 侧要手工
    拼字节序。**不猜**, 直接记 rms_unsupported_sampwidth 让审计面看见。
    """
    if not raw:
        return None, None, ["audio_frames_empty"]
    scale = float(1 << (8 * sampwidth - 1)) if sampwidth > 0 else 0.0
    if scale <= 0:
        return None, None, ["rms_unsupported_sampwidth"]

    np = _numpy()
    if np is not None:
        vals = _np_samples(np, raw, sampwidth)
        if vals is None:
            return None, None, ["rms_unsupported_sampwidth"]
        f = vals.astype(np.float64)
        if f.size == 0:
            return None, None, ["audio_frames_empty"]
        return (round(float(np.sqrt(np.mean(f * f))) / scale, 6),
                round(float(np.max(np.abs(f))) / scale, 6), [])

    typecode = {1: "B", 2: "h", 4: "i"}.get(sampwidth, "")
    if not typecode:
        return None, None, ["rms_unsupported_sampwidth"]
    seq = array.array(typecode)
    try:
        seq.frombytes(raw[: len(raw) - (len(raw) % sampwidth)])
    except (ValueError, OverflowError):
        return None, None, ["rms_decode_failed"]
    items = [b - 128 for b in seq] if sampwidth == 1 else list(seq)
    if not items:
        return None, None, ["audio_frames_empty"]
    acc = 0.0
    peak = 0.0
    for v in items:
        fv = float(v)
        acc += fv * fv
        av = abs(fv)
        peak = av if av > peak else peak
    return round(math.sqrt(acc / len(items)) / scale, 6), round(peak / scale, 6), []


def _np_samples(np: Any, raw: bytes, sampwidth: int) -> Any:
    """bytes → 有符号整数 ndarray(8-bit 是无符号存储, 需减 128 才对称)"""
    dtype = {1: np.uint8, 2: np.int16, 4: np.int32}.get(sampwidth)
    if dtype is None:
        return None
    n = len(raw) - (len(raw) % sampwidth)
    if n <= 0:
        return None
    arr = np.frombuffer(raw[:n], dtype=dtype)
    return (arr.astype(np.int16) - 128) if sampwidth == 1 else arr


# ================================================================ ASR 后端
def _asr_faster_whisper(target: str, model: str, language: str, limit: int) -> tuple:
    """faster_whisper 路径 → (segments, engine, version, language); 不可用返回 None

    device="cpu" + compute_type="int8" 是刻意写死: 本机无 CUDA, 让库自己猜设备会在
    无 GPU 机器上抛异常; int8 是 CPU 上唯一能跑的量化档。异常不在此处兜 —— 由
    _run_asr 统一捕获, 以便失败后继续尝试下一个后端。
    """
    fw = dps._try_import("faster_whisper")
    if fw is None:
        return None
    m = fw.WhisperModel(model, device="cpu", compute_type="int8")
    segs, info = m.transcribe(target, language=(language or None))
    out: list[dict] = []
    for s in segs:
        out.append({
            "start_sec": float(getattr(s, "start", 0.0) or 0.0),
            "end_sec": float(getattr(s, "end", 0.0) or 0.0),
            "text": str(getattr(s, "text", "") or "").strip(),
        })
        if len(out) >= limit:
            break
    return out, "faster_whisper", str(getattr(fw, "__version__", "")), str(getattr(info, "language", "") or "")


def _asr_whisper(target: str, model: str, language: str, limit: int) -> tuple:
    """openai-whisper 兜底路径。其 segments 是 dict 而非对象, 取法必须区分"""
    w = dps._try_import("whisper")
    if w is None:
        return None
    m = w.load_model(model)
    res = m.transcribe(target, language=(language or None))
    out: list[dict] = []
    for s in list(res.get("segments") or [])[:limit]:
        if not isinstance(s, dict):
            continue
        out.append({
            "start_sec": float(s.get("start") or 0.0),
            "end_sec": float(s.get("end") or 0.0),
            "text": str(s.get("text") or "").strip(),
        })
    return out, "whisper", str(getattr(w, "__version__", "")), str(res.get("language") or "")


_ASR_CHAIN = (_asr_faster_whisper, _asr_whisper)


def _run_asr(target: str, *, model: str, language: str, limit: int) -> tuple:
    """按链尝试 ASR → (segments, engine, version, language, errors)

    逐级降级但**每级失败都记账**: 裸 except-pass 会让"装了 whisper 但权重下载失败"
    与"根本没装 whisper"在审计面长得一模一样(违反红线② 不允许静默失败)。
    装了 whisper 系后首次调用会由上游库自行拉权重 —— 这是上游行为, 本层不代管,
    也不设"允许下载"旋钮(本机两个库都不存在, 该路径生产不可达)。
    """
    errors: list[str] = []
    for runner in _ASR_CHAIN:
        try:
            res = runner(target, model, language, limit)
        except Exception as e:  # 第三方 ASR 的异常类型不稳定(权重缺失/OOM/C++ 层)
            name = getattr(runner, "__name__", "asr")
            logger.warning("audio_preprocessor: %s failed: %s", name, e.__class__.__name__)
            errors.append(f"{name}_crash: {e.__class__.__name__}"[:200])
            continue
        if res is not None:
            segs, engine, ver, lang = res
            return segs, engine, ver, lang, errors
    return [], "", "", "", errors


# ================================================================ 解析入口
def _suffix_for(uri: str) -> str:
    """从 uri 猜容器后缀, 不在白名单内一律 .wav(杜绝外部字符串进文件名)"""
    ext = Path(str(uri or "")).suffix.lower()
    return ext if ext in _KNOWN_SUFFIXES else _DEFAULT_SUFFIX


def parse_audio(*, audio_bytes: bytes | None = None, path: str | os.PathLike[str] | None = None,
                uri: str = "", source_id: str = "", tenant_id: str = "default",
                model: str | None = None, language: str | None = None,
                max_segments: int | None = None, max_bytes: int | None = None,
                max_duration: int | None = None, enable_diarization: bool | None = None) -> dict:
    """音频 → {"segments": [...], "meta": {...}}。永不抛异常(fail-closed)

    segments 只含 10 键标量记录(见 make_segment), 音频字节在函数内即读即弃。
    所有旋钮传 None 时依次回落到 env 默认。
    """
    t_start = time.perf_counter()
    src_uri = str(uri or "")
    meta = empty_meta(tenant_id=str(tenant_id or "default"), source_uri=src_uri,
                      source_id=str(source_id or ""))
    seg_limit = max_segments if max_segments is not None else dps._env_int(
        _ENV_MAX_SEGMENTS, DEFAULT_MAX_SEGMENTS, 1, 10000)
    cap_bytes = max_bytes if max_bytes is not None else dps._env_int(
        _ENV_MAX_BYTES, DEFAULT_MAX_BYTES, 1024, 2 * 1024 * 1024 * 1024)
    cap_dur = max_duration if max_duration is not None else dps._env_int(
        _ENV_MAX_DURATION, DEFAULT_MAX_DURATION, 0, 86400)
    mdl = model or dps._env_str(_ENV_MODEL, DEFAULT_MODEL)
    lang = language if language is not None else dps._env_str(_ENV_LANGUAGE, DEFAULT_LANGUAGE)
    want_diar = enable_diarization if enable_diarization is not None else dps._env_bool(
        _ENV_DIARIZATION, DEFAULT_ENABLE_DIARIZATION)

    def _done(segments: list[dict], audio_parse: str, *, success: bool,
              errors: list[str] | None = None, degraded: list[str] | None = None) -> dict:
        confs = [float(s.get("confidence") or 0.0) for s in segments
                 if str(s.get("text") or "").strip() and float(s.get("confidence") or 0.0) > 0.0]
        meta.update(
            success=success, audio_parse=audio_parse,
            transcribed=bool(segments),
            segment_count=len(segments),
            confidence_min=(round(min(confs), 4) if confs else None),
            errors=list(errors or [])[:20], degraded=list(degraded or []),
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            parsed_at=dps._now(),
        )
        return {"segments": segments, "meta": meta}

    # ---- ① 入参闸门: 没带音频不是失败(与 ves.encode_images 同口径, 也让 ensemble 的
    #         _no_audio_meta 与本函数对同一情形给出同一档位, 两条路径不打架)
    if audio_bytes is None and not path:
        return _done([], AUDIO_NO_INPUT, success=True, degraded=["no_audio_in_request"])
    # 类型闸门必须早于 tempfile 写入: base64 str 已由 run_audio_stage 解成 bytes,
    # 走到这里的 str / int / dict 都属上游契约破损。少了这道闸门, fh.write(int) 会抛
    # TypeError 穿透调用方 —— 违背"永不抛异常"承诺(安全硬规则强制项③)。
    if audio_bytes is not None and not isinstance(audio_bytes, (bytes, bytearray)):
        return _done([], AUDIO_PARSE_ERROR, success=False,
                     errors=["audio_bytes_not_str_or_bytes"], degraded=["no_audio_payload"])
    if audio_bytes is not None and len(audio_bytes) > cap_bytes:
        return _done([], AUDIO_PARSE_ERROR, success=False,
                     errors=[f"audio_bytes_too_large: {len(audio_bytes)}>{cap_bytes}"],
                     degraded=["audio_oversize"])

    asr_engine = _asr_probe()

    # ---- ② 定位音频源: bytes 只在**确有 ASR 后端**时才落盘(docstring ②)
    tmp_name = ""
    errors: list[str] = []
    degraded: list[str] = []
    try:
        if audio_bytes is not None:
            if asr_engine:
                fd, tmp_name = tempfile.mkstemp(suffix=_suffix_for(src_uri), prefix="audioparse_")
                with os.fdopen(fd, "wb") as fh:
                    fh.write(audio_bytes)
            probe_src: Any = tmp_name or io.BytesIO(bytes(audio_bytes))
        else:
            target = dps.safe_read_path(path)
            size = target.stat().st_size
            if size > cap_bytes:
                return _done([], AUDIO_PARSE_ERROR, success=False,
                             errors=[f"audio_file_too_large: {size}>{cap_bytes}"],
                             degraded=["audio_oversize"])
            probe_src = str(target)
            # tmp_name 刻意保持空串: 白名单内的用户文件不由本函数删除。
    except ValueError as e:
        return _done([], AUDIO_PARSE_ERROR, success=False, errors=[str(e)[:200]],
                     degraded=["audio_path_rejected"])
    except OSError as e:
        # mkstemp 成功而 write 失败时, 临时文件里可能已落了用户音频字节。此处直接
        # return 会绕过后面的 finally, 不清理就是隐私泄漏 —— 与 finally 同一理由。
        if tmp_name:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            tmp_name = ""
        return _done([], AUDIO_PARSE_ERROR, success=False,
                     errors=[f"audio_tempfile_failed: {e.__class__.__name__}"],
                     degraded=["audio_io_failed"])

    try:
        return _probe_and_transcribe(
            probe_src, meta, _done, asr_engine=asr_engine,
            errors=errors, degraded=degraded, model=mdl, language=lang,
            seg_limit=seg_limit, cap_dur=cap_dur, want_diar=want_diar,
        )
    finally:
        if tmp_name:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _probe_and_transcribe(probe_src: Any, meta: dict, _done: Any, *,
                          asr_engine: str, errors: list[str], degraded: list[str],
                          model: str, language: str, seg_limit: int, cap_dur: int,
                          want_diar: bool) -> dict:
    """probe 先、ASR 后(docstring ①): 探针保住真值, ASR 决定档位"""
    probe, probe_err = _probe_wav(probe_src, max_duration=cap_dur)
    if probe_err:
        errors.append(probe_err)
        degraded.append("probe_failed")
    if probe:
        meta.update(
            sample_rate=int(probe.get("sample_rate") or 0),
            channels=int(probe.get("channels") or 0),
            sampwidth=int(probe.get("sampwidth") or 0),
            duration_sec=float(probe.get("duration_sec") or 0.0),
            frames_read=int(probe.get("frames_read") or 0),
            rms=probe.get("rms"), peak=probe.get("peak"),
        )
        degraded.extend(d for d in (probe.get("degraded") or []) if d not in degraded)

    if want_diar and not _diarization_probe():
        # 说话人分离不可用**不算失败**(docstring ④): 会议记录没有 speaker 标签依然可用。
        degraded.append("no_diarization")

    # ---- ③ 无 ASR 后端: 探针读不出 ⇒ FAILED_DECODE; 读得出 ⇒ FAILED_NO_ASR
    #         两个档位的排障方向完全不同(前者查文件, 后者装依赖), 必须分开。
    if not asr_engine:
        state = AUDIO_FAILED_DECODE if probe_err else AUDIO_FAILED_NO_ASR
        # 不做 `errors or [...]` 短路: probe 失败与"无 ASR"是两件独立的事, 短路会让
        # 排障者只看见前者, 而根因其实是缺依赖。两条都记才是完整事实。
        errs = [*errors, "no_asr_backend: whisper_and_faster_whisper_missing"]
        deg = degraded + ["no_asr_backend"]
        meta.update(asr_engine="none")
        return _done([], state, success=False, errors=errs, degraded=deg)

    # ---- ④ 有 ASR 后端: 探针失败也不致命(压缩容器 wave 不认, ffmpeg 认)
    src_path = probe_src if isinstance(probe_src, str) else ""
    if not src_path:
        # BytesIO 路径能走到这里说明 asr_engine 非空 —— 但那时必已落 tempfile,
        # 故此分支只在调用方直接传 file-like 时可达, 属契约破损, 显式记错。
        return _done([], AUDIO_PARSE_ERROR, success=False,
                     errors=[*errors, "asr_requires_file_path"], degraded=degraded)

    segs, engine, ver, det_lang, asr_errors = _run_asr(
        src_path, model=model, language=language, limit=seg_limit)
    errors.extend(asr_errors)
    meta.update(
        asr_engine=engine or "none", asr_backend_version=ver,
        language=(det_lang or language or ""),
    )
    if not engine:
        return _done([], AUDIO_FAILED_NO_ASR, success=False,
                     errors=errors or ["no_asr_backend"], degraded=degraded + ["no_asr_backend"])

    src_uri = str(meta.get("source_uri") or "")
    src_id = str(meta.get("source_id") or "")
    out = [make_segment(index=i, start_sec=s["start_sec"], end_sec=s["end_sec"],
                        text=s["text"], speaker="", confidence=0.0,
                        language=meta["language"], source_uri=src_uri, source_id=src_id)
           for i, s in enumerate(segs) if s.get("text")]

    # Whisper 无可比置信度(docstring ③): 有文本但无取证, 必须让审计面看见。
    degraded.append("asr_confidence_uncalibrated")
    if not out:
        return _done([], AUDIO_FAILED_NO_SEGMENTS, success=False,
                     errors=errors or ["asr_no_segments"], degraded=degraded + ["no_segments"])
    if len(segs) >= seg_limit:
        degraded.append("segments_capped")
    return _done(out, AUDIO_TRANSCRIBED, success=True, errors=errors, degraded=degraded)


# ================================================================ 出口: Prompt
def audio_summary_line(meta: dict) -> str:
    """音频整体信息行。与 vps.video_summary_line 同构: 元数据即可进 Prompt 的事实"""
    m = meta or {}
    dur = float(m.get("duration_sec") or 0.0)
    return (f"[音频·{m.get('audio_parse') or AUDIO_NO_INPUT}] "
            f"{int(m.get('sample_rate') or 0)}Hz/{int(m.get('channels') or 0)}ch/"
            f"{int(m.get('sampwidth') or 0) * 8}bit, {dur:.1f}s, "
            f"转写 {int(m.get('segment_count') or 0)} 段({m.get('asr_engine') or 'none'})")


def segments_to_prompt(segments: list[dict], audio_conf_min: float = 0.0) -> list[str]:
    """转写段 → Prompt 行。与 vps.frames_to_prompt / dps.blocks_to_prompt 同构

    阈值默认 0.0 而**不是** vps 的 0.25: 本层 confidence 恒为 0.0(docstring ③),
    沿用 0.25 会把全部真转写滤光 —— 那是"发明了阈值再被自己的阈值坑"的静默失败。
    空文本段不进 Prompt(无取证价值, 只占 token)。
    """
    parts: list[str] = []
    for s in segments or []:
        if not isinstance(s, dict):
            continue
        text = str(s.get("text") or "").strip()
        if not text or float(s.get("confidence") or 0.0) < audio_conf_min:
            continue
        who = f"·{s['speaker']}" if s.get("speaker") else ""
        parts.append(f"[音频段{int(s.get('index') or 0)}·"
                     f"{float(s.get('start_sec') or 0.0):.1f}-{float(s.get('end_sec') or 0.0):.1f}s{who}] {text}")
    return parts


__all__ = [
    "AUDIO_NO_INPUT", "AUDIO_TRANSCRIBED", "AUDIO_FAILED_NO_SEGMENTS",
    "AUDIO_FAILED_DECODE", "AUDIO_FAILED_NO_ASR", "AUDIO_PARSE_ERROR",
    "AUDIO_PARSE_STATES", "AUDIO_FAILED",
    "DEFAULT_MODEL", "DEFAULT_MAX_SEGMENTS", "DEFAULT_MAX_BYTES", "DEFAULT_MAX_DURATION",
    "capability", "empty_meta", "make_segment", "parse_audio",
    "audio_summary_line", "segments_to_prompt",
]
