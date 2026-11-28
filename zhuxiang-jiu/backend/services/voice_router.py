"""V12 M1/M4: 语音引擎 provider 抽象 + 三级降级路由

三引擎(表6-1 M1 / 决议D7):
    local   自建 voice-gateway(CosyVoice2 TTS + SenseVoice ASR,
            OpenAI 兼容 /v1/audio/speech, /v1/audio/transcriptions)
    aliyun  阿里云百炼 qwen-tts REST(纯 urllib, 不引 SDK)
    zhipu   智谱 cogtts(复用 llm_client.provider_client.synthesize)

fail-soft 契约: 各 provider 合成返回 WAV bytes|None、识别返回
str|None, 绝不抛异常打断降级链; 路由按 [主引擎]+其余(local→
aliyun→zhipu) 逐链取首个成功。M3: 全文按标点分句(≤60字/段)
整段渲染后拼接, 取消 200 字截断; M4: 三级降级[换音色→换引擎
→纯文本回执], 纯文本回执由上层承担(路由 503→前端静默降级)。
缓存键维度(M2)由 cache_dims() 提供——主引擎|模型版本 入键,
引擎/版本切换即天然失效。

环境变量(动态读取, 对齐项目惯例):
    VOICE_TTS_ENGINE       主引擎 local|aliyun|zhipu(默认 zhipu)
    VOICE_LOCAL_TTS_URL    自建 TTS base(如 http://127.0.0.1:9880)
    VOICE_LOCAL_TTS_MODEL  默认 cosyvoice2
    VOICE_LOCAL_ASR_URL    自建 ASR base
    VOICE_LOCAL_ASR_MODEL  默认 sensevoice
    VOICE_LOCAL_TIMEOUT    自建请求超时秒(默认 20)
    DASHSCOPE_API_KEY      百炼 key(与 ASR 双轨共用)
    DASHSCOPE_TTS_MODEL    默认 qwen-tts
    DASHSCOPE_TTS_VOICE    默认 Cherry
    DASHSCOPE_TTS_TIMEOUT  默认 30
"""

import json
import logging
import os
import urllib.request
import uuid

logger = logging.getLogger(__name__)

_ENGINES = ("local", "aliyun", "zhipu")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _post_json(url: str, payload: dict, headers: dict,
               timeout: float) -> dict | None:
    """POST JSON → 解析响应(fail-soft: 任何失败返回 None)"""
    try:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **headers},
            method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("voice_router_http_fail url=%s err=%s",
                       url, type(e).__name__)
        return None


def _is_wav(data: bytes | None) -> bool:
    return (isinstance(data, bytes) and len(data) > 44
            and data[:4] == b"RIFF" and data[8:12] == b"WAVE")


# ------------------------------------------------------------
# provider: TTS(契约 bytes|None)
# ------------------------------------------------------------

def local_tts(text: str, speed: float | None = None,
              voice: str | None = None) -> bytes | None:
    """自建 voice-gateway CosyVoice2(OpenAI 兼容 /v1/audio/speech)"""
    base = _env("VOICE_LOCAL_TTS_URL")
    if not base or not text:
        return None
    spd = min(2.0, max(0.5, float(speed))) if speed else 1.0
    payload = {
        "model": _env("VOICE_LOCAL_TTS_MODEL", "cosyvoice2"),
        "input": text,
        "voice": voice or "default",
        "response_format": "wav",
        "speed": spd,
    }
    try:
        req = urllib.request.Request(
            base.rstrip("/") + "/v1/audio/speech",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST")
        timeout = float(_env("VOICE_LOCAL_TIMEOUT", "20"))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        if _is_wav(data):
            return data
        logger.warning("voice_router_local_tts_bad_audio len=%d",
                       len(data or b""))
    except Exception as e:
        logger.warning("voice_router_local_tts_fail err=%s",
                       type(e).__name__)
    return None


def aliyun_tts(text: str, speed: float | None = None,
               voice: str | None = None) -> bytes | None:
    """百炼 qwen-tts REST(output.audio.url 二次下载; 不支持 speed)"""
    key = _env("DASHSCOPE_API_KEY")
    if not key or not text:
        return None
    base = _env("DASHSCOPE_BASE_URL",
                "https://dashscope.aliyuncs.com")
    payload = {
        "model": _env("DASHSCOPE_TTS_MODEL", "qwen-tts"),
        "input": {"text": text,
                  "voice": voice or _env("DASHSCOPE_TTS_VOICE",
                                         "Cherry")},
    }
    timeout = float(_env("DASHSCOPE_TTS_TIMEOUT", "30"))
    data = _post_json(
        base.rstrip("/")
        + "/api/v1/services/aigc/multimodal-generation/generation",
        payload, {"Authorization": "Bearer " + key}, timeout)
    if not isinstance(data, dict):
        return None
    try:
        url = data["output"]["audio"]["url"]
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            audio = resp.read()
        if _is_wav(audio):
            return audio
        logger.warning("voice_router_aliyun_tts_bad_audio")
    except Exception as e:
        logger.warning("voice_router_aliyun_tts_fail err=%s",
                       type(e).__name__)
    return None


def _zhipu_tts(text: str, speed: float | None = None,
               voice: str | None = None) -> bytes | None:
    """智谱 cogtts(复用既有 provider_client, 含嘟嘟清洗/完整性校验)"""
    if not _env("LLM_API_KEY"):
        return None
    try:
        from services.llm_client import provider_client
        return provider_client.synthesize(text, speed, voice)
    except Exception as e:
        logger.warning("voice_router_zhipu_tts_fail err=%s",
                       type(e).__name__)
        return None


# ------------------------------------------------------------
# provider: ASR(契约 str|None)
# ------------------------------------------------------------

def local_asr(audio_path: str) -> str | None:
    """自建 voice-gateway SenseVoice(OpenAI 兼容 transcriptions)"""
    base = _env("VOICE_LOCAL_ASR_URL")
    if not base:
        return None
    try:
        with open(audio_path, "rb") as f:
            audio = f.read()
        boundary = uuid.uuid4().hex
        model = _env("VOICE_LOCAL_ASR_MODEL", "sensevoice")
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="model"\r\n\r\n'
            f"{model}\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; '
            'filename="audio.wav"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + audio + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            base.rstrip("/") + "/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type":
                     "multipart/form-data; boundary=" + boundary},
            method="POST")
        timeout = float(_env("VOICE_LOCAL_TIMEOUT", "20"))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = str(data.get("text") or "").strip()
        return text or None
    except Exception as e:
        logger.warning("voice_router_local_asr_fail err=%s",
                       type(e).__name__)
        return None


# ------------------------------------------------------------
# 路由(M1/M4) + 缓存键维度(M2)
# ------------------------------------------------------------

def tts_engine() -> str:
    """主引擎(VOICE_TTS_ENGINE, 非法值回退 zhipu)"""
    eng = _env("VOICE_TTS_ENGINE", "zhipu").lower()
    return eng if eng in _ENGINES else "zhipu"


def _configured(engine: str) -> bool:
    if engine == "local":
        return bool(_env("VOICE_LOCAL_TTS_URL"))
    if engine == "aliyun":
        return bool(_env("DASHSCOPE_API_KEY"))
    return bool(_env("LLM_API_KEY"))


def engine_ver(engine: str) -> str:
    """引擎当前模型版本(入缓存键——换模型即天然失效)"""
    if engine == "local":
        return _env("VOICE_LOCAL_TTS_MODEL", "cosyvoice2")
    if engine == "aliyun":
        return _env("DASHSCOPE_TTS_MODEL", "qwen-tts")
    return _env("TTS_MODEL", "cogtts")


def tts_chain() -> list[str]:
    """降级链: [主引擎] + 其余按 local→aliyun→zhipu, 过滤未配置"""
    primary = tts_engine()
    order = [primary] + [e for e in _ENGINES if e != primary]
    return [e for e in order if _configured(e)]


def cache_dims() -> str:
    """M2: 缓存键追加维度(主引擎|模型版本)"""
    eng = tts_engine()
    return f"{eng}|{engine_ver(eng)}"


_TTS_DISPATCH = {
    "local": local_tts,
    "aliyun": aliyun_tts,
    "zhipu": _zhipu_tts,
}


_TTS_SEG_MAX = 60                  # M3 单段上限(表6-1 M3)
_TTS_SEG_PUNCT = "。！？；;，,—\n"   # 句读集(对齐 joyvoice 口径)


def _hard_cut(seg: str) -> list[str]:
    """无标点长段硬切(避免把 ASCII 数字/字母串切断)"""
    out = []
    while len(seg) > _TTS_SEG_MAX:
        cut = _TTS_SEG_MAX
        while (cut > 0 and cut < len(seg)
               and seg[cut - 1].isascii() and seg[cut - 1].isalnum()
               and seg[cut].isascii() and seg[cut].isalnum()):
            cut -= 1
        if cut == 0:
            cut = 1
        out.append(seg[:cut])
        seg = seg[cut:]
    out.append(seg)
    return out


def _split_tts_segments(text: str) -> list[str]:
    """M3 分句: 标点切 + 60 字上限 + 贪心合并(段间句读保留,
    段文含尾标点——合成韵律自然)"""
    t = str(text or "").strip()
    if not t:
        return []
    if len(t) <= _TTS_SEG_MAX:
        return [t]
    pieces, cur = [], ""
    for ch in t:
        cur += ch
        if ch in _TTS_SEG_PUNCT:
            pieces.append(cur)
            cur = ""
    if cur.strip():
        pieces.append(cur)
    segs = []
    for p in pieces:
        p = p.strip()
        if not p:
            continue
        if len(p) > _TTS_SEG_MAX:
            segs.extend(_hard_cut(p))
        elif segs and len(segs[-1]) + len(p) <= _TTS_SEG_MAX:
            segs[-1] += p
        else:
            segs.append(p)
    return segs or [t]


def _parse_wav(data: bytes) -> tuple[bytes, bytes] | None:
    """解析 RIFF/WAVE → (fmt 块内容, data 块内容); 失败 None"""
    if not _is_wav(data) or len(data) < 44:
        return None
    pos, fmt, pcm = 12, b"", b""
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        csize = int.from_bytes(data[pos + 4:pos + 8], "little")
        body = data[pos + 8:pos + 8 + csize]
        if len(body) < csize:
            return None
        if cid == b"fmt " and not fmt:
            fmt = body
        elif cid == b"data":
            pcm += body
        pos += 8 + csize + (csize & 1)
    if not fmt or not pcm:
        return None
    return fmt, pcm


def _concat_wav(segs: list[bytes]) -> bytes | None:
    """M3 多段 WAV 拼接(格式不一致即 None→本引擎降级)"""
    if not segs:
        return None
    fmt, pcm = b"", b""
    for s in segs:
        parsed = _parse_wav(s)
        if parsed is None:
            return None
        f, d = parsed
        if not fmt:
            fmt = f
        elif f != fmt:
            return None
        pcm += d
    head = (b"RIFF" + ((4 + 8 + len(fmt) + (len(fmt) & 1)
                       + 8 + len(pcm)).to_bytes(4, "little"))
            + b"WAVE" + b"fmt "
            + len(fmt).to_bytes(4, "little") + fmt)
    if len(fmt) & 1:
        head += b"\x00"
    return head + b"data" + len(pcm).to_bytes(4, "little") + pcm


def _voice_variants(voice: str | None) -> list[str | None]:
    """M4 一级降级: 指定音色失败 → 引擎默认音色重试"""
    return [voice, None] if voice else [None]


def _engine_render(engine: str, segs: list[str],
                   speed: float | None,
                   voice: str | None) -> bytes | None:
    """单引擎渲染全部段(换音色两级), 任一段失败本引擎出局"""
    render = _TTS_DISPATCH[engine]
    for v in _voice_variants(voice):
        parts = []
        for seg in segs:
            audio = render(seg, speed, v)
            if not audio:
                parts = []
                break
            parts.append(audio)
        if len(parts) == 1:
            return parts[0]
        if parts:
            merged = _concat_wav(parts)
            if merged:
                return merged
            # 拼接失败(采样率/格式不一致)属引擎级问题, 不再换音色
            return None
    return None


def synthesize(text: str, speed: float | None = None,
               voice: str | None = None) -> bytes | None:
    """M3/M4 合成: 全文分句(≤60字/段)整段渲染后拼接, 三级降级
    [换音色→换引擎], 全链失败返回 None(上层 503→纯文本回执)"""
    if not text:
        return None
    segs = _split_tts_segments(text)
    for eng in tts_chain():
        audio = _engine_render(eng, segs, speed, voice)
        if audio:
            logger.info("voice_router_tts engine=%s segs=%d len=%d",
                        eng, len(segs), len(audio))
            return audio
        logger.warning("voice_router_tts_fallback engine=%s", eng)
    return None


def synthesize_mp3(text: str, speed: float | None = None,
                   voice: str | None = None) -> bytes | None:
    """MP3 口径与 provider_client.synthesize_mp3 一致(转换失败回退 wav)"""
    wav = synthesize(text, speed, voice)
    if not wav:
        return None
    from services.llm_client import _wav_to_mp3
    return _wav_to_mp3(wav) or wav


def normalize_tts_text(text: str) -> str:
    """路由口径归一化(M3): 货币展开 + 不截断——长文由本模块
    分句拼接完整播报(与 llm_client 归一化同源, 仅取消省略)"""
    from services.llm_client import normalize_tts_text as _norm
    return _norm(text, max_chars=None)