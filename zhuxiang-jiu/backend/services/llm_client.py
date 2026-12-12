"""LLM provider 客户端(P3.3: llm 轨统一接入点; P3.5: embedding 统一接入点)

设计对齐项目惯例(attract D-11 / knowledge D-14/D-18 的 llm 轨预留):
    - 纯标准库: urllib.request POST OpenAI 兼容 /chat/completions
      端点(智谱 GLM / DeepSeek / 通义等均兼容该协议), 不引入 SDK
    - 模块级单例 provider_client, 未配置 key 时整体不可用
    - 调用方降级: client 不吞异常语义, 返回 None 表示"本次不可用",
      由各调用方按既有惯例回退 rule 轨并打 *_llm_*_fallback_rule 日志

环境变量(对齐 AI_ 前缀动态读取惯例):
    LLM_API_KEY    必填, 缺失即 llm/embedding 轨关闭(默认 "")
    LLM_BASE_URL   OpenAI 兼容端点(默认智谱)
    LLM_MODEL      模型名(默认 glm-4-flash)
    LLM_TIMEOUT    请求超时秒(默认 15, 对齐 crawl_run)
    LLM_ENABLED    总开关, off 强制走 rule(默认 on)

P3.5 embedding 语义向量(检索升级):
    KNOWLEDGE_EMBEDDING  开关(默认 off, on 时检索走语义路径)
    EMBEDDING_MODEL      向量模型名(默认 embedding-3, 智谱)

多模态 LLM 视觉理解(图片 GLM-4V / 视频 GLM-4V-Plus):
    KNOWLEDGE_MEDIA_LLM  开关(默认 off, on 时媒体入库走视觉理解)
    VISION_MODEL         视觉模型名(默认 glm-4v-flash, 智谱)

抓取智能清洗(网页正文提炼):
    KNOWLEDGE_CRAWL_LLM  开关(默认 off, on 时 crawl/run 走 LLM 清洗)

语音转写 ASR(P3.6 视频抽帧+ASR):
    ASR_MODEL            转写模型名(默认 glm-asr-2512, 智谱;
                         单文件 ≤25MB/≤30s, 由调用方分段)

ASR 双 provider(P0 小竹 Fun-ASR 接入):
    ASR_PROVIDER         zhipu|aliyun(默认 zhipu; aliyun 且
                         配置 DASHSCOPE_API_KEY 才启用, 否则
                         自动回退智谱轨——key 未注入零风险上线)
    DASHSCOPE_API_KEY    阿里云百炼 API Key(百炼控制台开通)
    DASHSCOPE_ASR_MODEL  百炼模型名(默认 qwen-audio-3.0-asr-
                         flash, Fun-ASR 家族; DashScope 原生
                         multimodal-generation 端点 base64 直传
                         本地音频同步返回, 热词走调用方
                         hotwords 参数 → 即时热词 vocabulary)
    DASHSCOPE_BASE_URL   百炼端点(默认 https://dashscope.aliyuncs.com)
    ASR_HOTWORDS         静态热词种子(逗号分隔品牌词; 动态词
                         由小竹服务层注入产品名+误听修正词)
    语种: 百炼原生协议不指定 language=自动检测(方言友好——
    普通话/粤语/四川话/闽南话/吴语等, P2 方言模块基础)

检索重排 Rerank(P3.7):
    KNOWLEDGE_RERANK     开关(默认 off, on 时检索结果经重排模型精排)
    RERANK_MODEL         重排模型名(默认 rerank, 智谱;
                         候选 ≤128 条/单条 ≤4096 字符)

用法:
    from services.llm_client import provider_client
    text = provider_client.chat("system prompt", "user prompt")
    if text is None:  # 未配置/失败 → 调用方回退 rule
        ...
    vecs = provider_client.embed(["文本1", "文本2"])
    if vecs is None:  # 未配置/失败 → 调用方回退 2-gram
        ...
    text = provider_client.vision("描述这张图", "https://.../a.jpg")
    if text is None:  # 未配置/失败 → 调用方回退 rule(人工描述)
        ...
"""

import asyncio
import base64
import json
import logging
import os
import struct
import threading
import time
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "15"))

# 81号 HRM red 档: LLM 全局降频窗口(进程内, 重启清零可接受)
# fail-soft 语义: 节流窗口内 chat 返回 None → 调用方按既有惯例
# 回退 rule 轨/静态模板(growth80 文案降级静态、74号诊断降级摘要已实证)
_llm_throttle_until = 0.0


def set_llm_throttle(seconds: float) -> None:
    """81号 HRM red 档专用: 设置全局降频窗口(秒)"""
    global _llm_throttle_until
    _llm_throttle_until = time.time() + max(0.0, float(seconds))
    logger.info("llm_throttle_set seconds=%s(81号 HRM red)", seconds)


def llm_throttle_remaining() -> float:
    """当前节流剩余秒数(观测面)"""
    return max(0.0, _llm_throttle_until - time.time())


# 2026-11-24 上游限流(429 limit_requests)自适应退避:
# 真机实证 qwen-turbo 档触发百炼 RPM 限流后, 窗口内每次请求都
# 快速 429(实测 32~90ms 拒绝), 旧逻辑无退避持续重发——占用线程池
# 并在网络抖动叠加读超时时拉长语音轮。命中 429 后进程内冷却,
# 窗口内 chat 直接返回 None 走 rule 轨(与 HRM 降频同 fail-soft 语义);
# 冷却到期自然恢复, 无需重启。重启清零可接受(同既有 throttle 范式)。
_RATE_LIMIT_BACKOFF_SEC = 30.0
_rate_limit_until = 0.0


def _note_rate_limit() -> None:
    global _rate_limit_until
    _rate_limit_until = time.time() + _RATE_LIMIT_BACKOFF_SEC
    logger.warning(
        "llm_rate_limited(429): backoff %.0fs, fallback rule",
        _RATE_LIMIT_BACKOFF_SEC)


def rate_limit_remaining() -> float:
    """限流退避剩余秒数(观测面)"""
    return max(0.0, _rate_limit_until - time.time())

# ============================================================
# P2·H2 完善: 智谱 keep-alive 连接池(后端→智谱链路)
# ============================================================
# 背景: synthesize/synthesize_stream 每请求新建 TCP+TLS,
# 实测 conn_ms 21~103ms——TTS 热路径重复支付。threading.
# local 每池线程复用一条连接(HTTP/1.1 keep-alive, 响应全量
# 读完后可复用), 断连(keep-alive 超时/服务端关闭)由调用方
# 单次重建重试兜底。真 HTTP/2 需第三方 h2/httpx 库——违反
# 纯标准库红线, keep-alive 达成同一目标(消除重复握手)。
_TLS_POOL = threading.local()


def _keepalive_conn(scheme: str, host: str, port: int):
    """取本线程智谱连接(复用或新建)

    Returns: (conn, fresh)——fresh=True 表示本次新建
    (调用方据此计 conn_ms 握手耗时; 复用时该段为 0)
    """
    key = (scheme, host, port)
    if getattr(_TLS_POOL, "key", None) != key:
        _TLS_POOL.key = key
        _TLS_POOL.conn = None
    conn = getattr(_TLS_POOL, "conn", None)
    fresh = conn is None
    if fresh:
        import http.client as _hc
        if scheme == "https":
            # certifi 显式 CA(2026-10-24 双机实证): 乌兰察布出网被
            # CDN 调度到 8.160.x 节点, 证书链缺中间证书——默认
            # 上下文 CERTIFICATE_VERIFY_FAILED, cogtts 全 503;
            # certifi 包含完整链 4/4 恢复。缺失时退回默认上下文。
            kwargs = {"timeout": _TIMEOUT}
            try:
                import ssl as _ssl
                import certifi as _certifi
                kwargs["context"] = _ssl.create_default_context(
                    cafile=_certifi.where())
            except ImportError:
                pass
            conn = _hc.HTTPSConnection(host, port, **kwargs)
        else:
            conn = _hc.HTTPConnection(host, port, timeout=_TIMEOUT)
        _TLS_POOL.conn = conn
    return conn, fresh


def _drop_keepalive_conn() -> None:
    """丢弃本线程连接(断连后由下次 _keepalive_conn 重建)"""
    conn = getattr(_TLS_POOL, "conn", None)
    if conn is not None:
        import contextlib as _cl
        with _cl.suppress(Exception):
            conn.close()
        _TLS_POOL.conn = None


def _wav_intact(data: bytes) -> bool:
    """WAV 完整性校验: RIFF 头 + 声明长度与实际一致

    故障注入实证(cut 毒, verify_tts_fault.py): cogtts 流被
    中途截断的 92KB 坏 WAV 仍过 len>500 校验被透传——坏数据
    只能靠前端 decodeAudioData 失败兜底(整句路径静默不播)。
    源头拦截: 截断流的 RIFF size 声明 > 实际长度, 直接判废。
    """
    if (not isinstance(data, bytes) or len(data) < 44
            or data[:4] != b"RIFF" or data[8:12] != b"WAVE"):
        return False
    try:
        riff_sz = struct.unpack("<I", data[4:8])[0]
    except struct.error:
        return False
    return riff_sz + 8 <= len(data)


def _tts_audio_intact(data: bytes, ctype: str) -> bool:
    """TTS 音频完整性判定(XZ-T-07: 解绑「只认 WAV」的模型替换锁死)

    WAV 走 _wav_intact 严格校验(RIFF 声明长度须与实际一致, 截断
    坏流直接判废); MP3(ID3 头 / 0xFF 帧同步)视为完整可播; 其余
    格式要求 Content-Type 声明为 audio/* 才放行。这样 cogtts 换到
    返回 mp3 的模型时不再全线 503。
    """
    if not isinstance(data, bytes) or len(data) <= 500:
        return False
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return _wav_intact(data)
    if data[:3] == b"ID3":
        return True
    if data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return True
    return ctype.startswith("audio/")


# XZ-T-01 TTS 文本归一化唯一入口(整句轨/流式轨/路由/预合成共用)
# 1) 货币符读法展开: ¥ 等符号 cogtts 直接回错误 JSON(08:20 实证
#    「¥398，」切片 bad_response → 播报缺块无声)
# 2) 200 字上限改为"句末标点回退 + 显式省略提示", 不再静默截断
# 输出恒 ≤200 字且幂等(已归一化文本再入不变)。V12 M3: 路由长文
# 改分句拼接完整播报, 路由侧传 max_chars=None 取消省略; 缓存键
# 同步改全文入哈希(tts_cache_key, 不再 200 截断)。
_TTS_TEXT_MAX = 200
_TTS_HEAD_MAX = 190          # 省略提示 10 字, 留足总长余量
_TTS_HEAD_MIN = 100          # 回退位置过前则改硬截(避免砍掉大半句)
_TTS_ELLIPSIS = "（内容较长，已省略）"
_TTS_SENT_END = "。！？；!?;"


def _expand_tts_currency(t: str) -> str:
    """货币符读法展开(¥/￥/＄ cogtts 无法直读)"""
    return (t.replace("¥", "元")
             .replace("＄", "美元")
             .replace("￥", "元"))


def normalize_tts_text(text: str,
                       max_chars: int | None = _TTS_TEXT_MAX) -> str:
    """TTS 文本归一化(超长显式省略 + 货币符展开)

    max_chars=None 取消截断(V12 M3: 路由长文由 voice_router
    分句拼接完整播报, 不再"内容较长已省略")。
    """
    t = _expand_tts_currency(str(text or "").strip())
    if not t:
        return ""
    if max_chars is not None and len(t) > max_chars:
        head = t[:_TTS_HEAD_MAX]
        cut = max(head.rfind(c) for c in _TTS_SENT_END)
        if cut >= _TTS_HEAD_MIN:
            head = head[:cut + 1]
        out = head + _TTS_ELLIPSIS
        logger.info("tts_truncated orig=%d kept=%d",
                    len(t), len(out))
        return out
    return t


# XZ-V12-M3: >60 字长文本分句合成再拼接(长句尾段漂移/截断
# 实证)——句末标点优先, 超长句次级逗号切, 贪心合并至 ≤60 字;
# 不变量 "".join(parts) == 原文(不丢字不改字, 缓存键同源)
_TTS_SPLIT_LIMIT = 60
_TTS_SPLIT_END = "。！？!?；;"
_TTS_SPLIT_SUB = "，,、"


def _split_tts_sentences(t: str,
                         limit: int = _TTS_SPLIT_LIMIT) -> list[str]:
    """长文本分句(每段 ≤limit 字, join 后与原文逐字一致)"""
    import re
    if len(t) <= limit:
        return [t]
    raw = [s for s in re.split(
        f"(?<=[{_TTS_SPLIT_END}])", t) if s]
    pieces: list[str] = []
    for s in raw:
        while len(s) > limit:
            cut = max(s.rfind(c, 0, limit) for c in _TTS_SPLIT_SUB)
            if cut < limit // 2:
                cut = limit - 1   # 无次级标点/切点过前 → 硬切
            pieces.append(s[:cut + 1])
            s = s[cut + 1:]
        if s:
            pieces.append(s)
    parts: list[str] = []
    buf = ""
    for p in pieces:
        if buf and len(buf) + len(p) > limit:
            parts.append(buf)
            buf = p
        else:
            buf += p
    if buf:
        parts.append(buf)
    return parts


def _concat_wav_parts(parts: list[bytes]) -> bytes | None:
    """拼接多段 WAV(声道/位宽/采样率一致才拼)

    任何异常/格式不一致 → None, 由调用方回退整句合成
    (fail-soft, 不打断降级链)。
    """
    import io
    import wave
    try:
        params = None
        frames = []
        for data in parts:
            with wave.open(io.BytesIO(data), "rb") as w:
                p = (w.getnchannels(), w.getsampwidth(),
                     w.getframerate())
                if params is None:
                    params = p
                elif p != params:
                    return None
                frames.append(w.readframes(w.getnframes()))
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setnchannels(params[0])
            w.setsampwidth(params[1])
            w.setframerate(params[2])
            w.writeframes(b"".join(frames))
        return out.getvalue()
    except Exception:
        return None


# 视觉理解超时秒(图片/视频理解显著慢于纯文本, 单独放宽)
_VISION_TIMEOUT = int(os.environ.get("LLM_VISION_TIMEOUT", "60"))

# embedding 批量请求单批上限(对齐知识库 rebuild 回填的分批粒度)
EMBED_BATCH_SIZE = 16


def llm_enabled() -> bool:
    """llm 轨总开关(LLM_ENABLED=off 或未配置 API key 时关闭)"""
    if os.environ.get("LLM_ENABLED", "on").strip().lower() == "off":
        return False
    return bool(os.environ.get("LLM_API_KEY", "").strip())


def embedding_enabled() -> bool:
    """embedding 语义检索开关(P3.5)

    KNOWLEDGE_EMBEDDING=on 且配置 API key 时开启;
    LLM_ENABLED=off 总开关关闭时同样关闭(llm/embedding 共用 key)。
    """
    if not llm_enabled():
        return False
    return os.environ.get(
        "KNOWLEDGE_EMBEDDING", "off").strip().lower() == "on"


def media_llm_enabled() -> bool:
    """多模态视觉理解开关(图片/视频入库 llm 轨)

    KNOWLEDGE_MEDIA_LLM=on 且配置 API key 时开启;
    LLM_ENABLED=off 总开关关闭时同样关闭。
    """
    if not llm_enabled():
        return False
    return os.environ.get(
        "KNOWLEDGE_MEDIA_LLM", "off").strip().lower() == "on"


def crawl_llm_enabled() -> bool:
    """抓取智能清洗开关(crawl/run llm 轨)

    KNOWLEDGE_CRAWL_LLM=on 且配置 API key 时开启;
    LLM_ENABLED=off 总开关关闭时同样关闭。
    """
    if not llm_enabled():
        return False
    return os.environ.get(
        "KNOWLEDGE_CRAWL_LLM", "off").strip().lower() == "on"


def rerank_enabled() -> bool:
    """检索重排开关(P3.7)

    KNOWLEDGE_RERANK=on 且配置 API key 时开启;
    LLM_ENABLED=off 总开关关闭时同样关闭。
    """
    if not llm_enabled():
        return False
    return os.environ.get(
        "KNOWLEDGE_RERANK", "off").strip().lower() == "on"


def asr_provider() -> str:
    """ASR provider 选择(P0 双 provider)

    ASR_PROVIDER=aliyun 且配置 DASHSCOPE_API_KEY 时走百炼
    Fun-ASR(qwen3-asr-flash)轨; 其余一切情况(默认/拼错/key
    缺失)均回退智谱——key 未注入即零风险上线。
    """
    if (os.environ.get("ASR_PROVIDER", "zhipu").strip().lower()
            == "aliyun"
            and os.environ.get("DASHSCOPE_API_KEY", "").strip()):
        return "aliyun"
    return "zhipu"


def asr_ready() -> bool:
    """ASR 任一 provider 可用(供 hub 转写失败原因区分)"""
    return asr_provider() == "aliyun" or llm_enabled()


def current_asr_model() -> str:
    """当前生效的 ASR 模型名(随 provider 切换)"""
    if asr_provider() == "aliyun":
        return os.environ.get(
            "DASHSCOPE_ASR_MODEL", "qwen-audio-3.0-asr-flash")
    return os.environ.get("ASR_MODEL", "glm-asr-2512")


def detect_audio_format(data: bytes, fallback: str = "mp3") -> str:
    """按音频头探测真实容器格式(XZ-B-07)

    上游按 format 字段解码, 原先仅凭文件后缀判定——webm/裸 PCM/
    错误扩展名一律被标成 mp3, 上游解码失败或识别全空。此处按内容
    探测, 只映射有把握的 wav/mp3; 其余(webm/ogg/flac/裸 PCM)回退
    调用方给的兜底值并留痕, 不改变现有可用路径的行为。

    Returns: "wav" / "mp3" / fallback
    """
    head = data[:16] if data else b""
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:3] == b"ID3":
        return "mp3"
    # MPEG 帧同步: 首字节 0xFF + 次字节高 3 位全 1
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"
    logger.info("asr_audio_format_unknown head=%s fallback=%s",
                head[:4].hex(), fallback)
    return fallback


# XZ-A-02 热词权重分层(唯一入口: 整段轨/流式轨共用)
# 百炼即时热词 vocabulary 是 {词: 权重} 键值对(权重 1~50)。原先
# 两轨都以固定权重 5 注入, 品牌词/酒名/度数这类关键偏置词与普通
# 纠错词同权, 长词表还会互相稀释。此处按调用方给的顺序分层: 靠前
# 的核心词取高权重, 其余普通档; 调用方也可显式传 ("词", 权重)
# 元组覆盖。词表容量上限 120(对齐百炼 vocabulary 上限)。
_HOTWORD_TABLE_MAX = 120
_HOTWORD_CORE_N = 40
_HOTWORD_CORE_W = 20
_HOTWORD_BASE_W = 5
_HOTWORD_WEIGHT_MIN = 1
_HOTWORD_WEIGHT_MAX = 50


def hotword_vocabulary(hotwords) -> dict[str, int]:
    """热词 → 百炼即时热词 vocabulary(带权重分层)

    元素支持 "词" 或 ("词", 权重)。未带权重者按位置分层: 前
    _HOTWORD_CORE_N 个核心词取 _HOTWORD_CORE_W, 其余 _HOTWORD_BASE_W;
    权重夹在 1~50, 词表截断到 120 条; 同词重复取较大权重。
    """
    out: dict[str, int] = {}
    for idx, item in enumerate(list(hotwords or [])):
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            word = str(item[0]).strip()
            try:
                weight = int(item[1])
            except (TypeError, ValueError):
                weight = _HOTWORD_BASE_W
        else:
            word = str(item).strip()
            weight = (_HOTWORD_CORE_W if idx < _HOTWORD_CORE_N
                      else _HOTWORD_BASE_W)
        if not word:
            continue
        weight = max(weight, out.get(word, 0))
        weight = max(_HOTWORD_WEIGHT_MIN,
                     min(_HOTWORD_WEIGHT_MAX, weight))
        out[word] = weight
        if len(out) >= _HOTWORD_TABLE_MAX:
            break
    return out


def log_feature_status() -> None:
    """启动时输出各轨开关状态(P4.1 部署加固)

    一目了然: 哪些 LLM 轨生效、哪些回退 rule——容器化部署
    后环境变量遗漏/密钥未注入可即时发现, 不再静默降级。
    """
    key_set = bool(os.environ.get("LLM_API_KEY", "").strip())
    master = "on" if llm_enabled() else "off"
    logger.info("=" * 60)
    logger.info("LLM 功能开关状态(P4.1):")
    logger.info("  LLM_API_KEY       : %s",
                "已配置" if key_set else "未配置(llm 轨全部关闭)")
    logger.info("  LLM_ENABLED       : %s (总开关)", master)
    logger.info("  ASR provider      : %s (model=%s)",
                asr_provider(), current_asr_model())
    if key_set:
        tracks = [
            ("RAG llm 合成", "KNOWLEDGE_CHAT_LLM",
             os.environ.get("KNOWLEDGE_CHAT_LLM", "off")),
            ("Embedding 语义检索", "KNOWLEDGE_EMBEDDING",
             os.environ.get("KNOWLEDGE_EMBEDDING", "off")),
            ("多模态视觉理解", "KNOWLEDGE_MEDIA_LLM",
             os.environ.get("KNOWLEDGE_MEDIA_LLM", "off")),
            ("抓取智能清洗", "KNOWLEDGE_CRAWL_LLM",
             os.environ.get("KNOWLEDGE_CRAWL_LLM", "off")),
            ("Rerank 重排", "KNOWLEDGE_RERANK",
             os.environ.get("KNOWLEDGE_RERANK", "off")),
        ]
        for name, env, val in tracks:
            effective = "on" if val.strip().lower() == "on" and \
                master == "on" else "off(回退 rule)"
            logger.info("  %-18s: %s (%s=%s)", name, effective, env, val)
        logger.info("  模型: chat=%s vision=%s embed=%s asr=%s rerank=%s",
                     os.environ.get("LLM_MODEL", "glm-4-flash"),
                     os.environ.get("VISION_MODEL", "glm-4v-flash"),
                     os.environ.get("EMBEDDING_MODEL", "embedding-3"),
                     os.environ.get("ASR_MODEL", "glm-asr-2512"),
                     os.environ.get("RERANK_MODEL", "rerank"))
    logger.info("=" * 60)


class LLMProviderClient:
    """OpenAI 兼容 /chat/completions 与 /embeddings 客户端(urllib, 纯标准库)"""

    async def chat_async(self, *args, **kwargs):
        """chat 的异步入口: 同步 urllib 请求移入工作线程, 不阻塞事件循环。"""
        return await asyncio.to_thread(self.chat, *args, **kwargs)

    def chat(self, system: str, user: str,
             temperature: float = 0.3,
             model: str = "",
             timeout: int = 0,
             profile: str = "") -> str | None:
        """单轮对话补全, 失败/未配置返回 None(调用方回退 rule)

        Args:
            model: 指定模型档位(空则用 LLM_MODEL 默认档)。
                36号智能推广模块传 LLM_MODEL_PROMO(glm-5.3 Agent 链)。
            timeout: 单次调用读超时秒数(0=全局 LLM_TIMEOUT)。
                长文生成链(如 glm-5.3 Agent 四步)可用专用超时
                (LLM_TIMEOUT_PROMO), 不影响用户侧快调用回退节奏。
            profile: 独立档位("xiaozhu"=小竹意图分类快速档,
                XIAOZHU_LLM_BASE_URL/MODEL/API_KEY; 空=全局档)。

        Returns:
            模型回复文本; 未配置 key、请求失败、响应异常均返回 None。
        """
        if not llm_enabled():
            return None
        if time.time() < _llm_throttle_until:
            logger.info("llm_chat_throttled(81号 HRM red 降频窗口)")
            return None
        # 429 退避窗口内不重发, 直接回退 rule 轨(省线程池/网络往返)
        if time.time() < _rate_limit_until:
            logger.info("llm_chat_skipped(429 backoff %ds left)",
                        round(_rate_limit_until - time.time()))
            return None
        from core.metrics import llm_timer
        with llm_timer("chat"):
            api_key = os.environ["LLM_API_KEY"].strip()
            base_url = os.environ.get(
                "LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"
            ).rstrip("/")
            model = (model or "").strip()
            # 小竹独立档(2026-10-04 延迟优化): profile="xiaozhu"
            # 时切快速模型(如 DashScope qwen-turbo
            # compatible-mode); 未配置回退全局档——模型分层路由
            # G2 推理强度分级: 显式 model 优先(profile 档让位
            # ——复杂问句由调用方传深度档 XIAOZHU_LLM_MODEL_DEEP);
            # 全局默认档填充后置(防提前填空压制 profile 档)
            if profile == "xiaozhu":
                xz_base = os.environ.get(
                    "XIAOZHU_LLM_BASE_URL", "").strip()
                if xz_base:
                    base_url = xz_base.rstrip("/")
                    model = (model
                             or os.environ.get(
                                 "XIAOZHU_LLM_MODEL",
                                 "").strip())
                    api_key = (os.environ.get(
                        "XIAOZHU_LLM_API_KEY", "").strip()
                        or api_key)
            model = (model
                     or os.environ.get("LLM_MODEL",
                                       "glm-4-flash"))
            payload = json.dumps({
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": temperature,
            }, ensure_ascii=False).encode("utf-8")
            request = urllib.request.Request(
                f"{base_url}/chat/completions", data=payload,
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {api_key}"},
                method="POST")
            try:
                with urllib.request.urlopen(
                        request,
                        timeout=timeout or _TIMEOUT) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                content = (body.get("choices") or [{}])[0].get(
                    "message", {}).get("content")
                if not content or not str(content).strip():
                    logger.warning("llm_chat_empty_response model=%s", model)
                    return None
                return str(content).strip()
            except urllib.error.HTTPError as exc:
                # 429 限流: 启退避窗口, 后续调用短时直接回退 rule
                if exc.code == 429:
                    _note_rate_limit()
                else:
                    logger.warning(
                        "llm_chat_failed(回退rule): %s", exc)
                return None
            except Exception as exc:
                logger.warning("llm_chat_failed(回退rule): %s", exc)
                return None

    def classify_dialog_intent(
            self, user_text: str,
            context_desc: str,
            command_actions: str = "",
            model: str = "") -> dict | None:
        """LLM 对话意图分类(智能应答轨——规则 miss 时兜底)

        输入: 用户话语 + 最近对话上下文描述(商品语境/反问)
        输出: {"intent", "qty", "reply"} 或 None(解析失败回退
        规则轨 general 兜底)。防幻觉红线: chat 类 reply 由
        system prompt 禁数字(价格/金额由系统卡片展示)。

        intent 集: affirm(要买/加购) | negate(不要) | next(换
        一款) | command:<action>(对应规则轨 action) | chat(导
        购闲聊) | unknown(听不懂)

        2026-10-04 延迟优化合并: command_actions 传入全量
        指令白名单(替代前置 _llm_match 独立 LLM 路由调用
        ——双串行减单次); 走 profile="xiaozhu" 快速档。

        G2 推理强度分级: model 传深度档(如 glm-4-plus,
        XIAOZHU_LLM_MODEL_DEEP——复杂问句用); 空串=快速档。
        """
        actions_line = (command_actions.strip()
                        or "product.new|order.query|"
                           "promo.query|trust.balance"
                           "|xiaozhu.help|zs.search")
        system = (
            "你是语音购物助手的意图分类器。根据对话上下文与用户"
            "话语, 只输出一个 JSON 对象, 不要任何其他文字:\n"
            '{"intent": "affirm|negate|next|setqty'
            '|command:<action>|chat|unknown", '
            '"qty": <1-9整数, 仅affirm/setqty时>, '
            '"reply": "<仅chat时: 导购回复, 30字内, 口语亲切, '
            '绝不提价格金额数字>"}\n'
            "分类规则:\n"
            "- affirm: 用户同意购买/加购(需要/要/买/来/加 N 件/"
            "就要这个/就它了)\n"
            "- negate: 拒绝当前推荐(不要/不喜欢/太贵了换换/算了"
            "这款)\n"
            "- next: 换下一款(换一款/还有吗/下一个/再看看)\n"
            "- setqty: 修正数量为指定总量(只要两件/一共三瓶/"
            "改为两件/两件就够了——设总数; '来两件/再要两件'"
            "是追加归 affirm)\n"
            "- command:<action>: 明确功能指令, action 从这些里选"
            f" {actions_line}\n"
            "- chat: 购物闲聊/咨询(问口感/度数/怎么喝/你是谁/"
            "你是真人吗/你叫什么)——reply 给出导购回应;\n"
            "  想结束对话(退出/再见/就到这/不用了谢谢)也归"
            " chat——reply 引导用户点左上角返回, 表示随时再唤\n"
            "- unknown: 无法理解\n"
            "注意: '太贵了'归 negate(拒绝这款); '怎么买'归 "
            "affirm; 身份类问题(你是谁/真人吗)一律归 chat。\n"
            "command 仅当话语明确对应那个功能才选——找不到"
            "匹配就归 chat 或 unknown, 绝不硬选最接近的。\n"
            "纯语气词(啊/嗯/哦)或听不清的话一律归 unknown。\n"
            "reply 铁律(导购人设):\n"
            "1. 称呼用「您」——禁用「亲」(不符合品牌人设);\n"
            "2. 商品信息(度数/香型/口感/原料/工艺)只能依据"
            "上下文提供的商品数据回答, 数据里没有的就诚实说"
            "『这个我帮您确认下』并引导看商品卡——绝不编造,"
            "绝不输出 XX 等占位符。\n"
            "3. 愉悦话术(悦声灵犀): 语气温暖亲切, 可适度俏皮"
            "但不说教; 上下文有用户情绪提示时按其引导回应——"
            "情绪低落先一句关怀再引导, 绝不冷冰冰。\n"
            "礼貌用语(谢谢/多谢/辛苦了/不用了谢谢)是结束语"
            "不是购买应答——一律归 chat, 客气回应即可。\n"
            "qty 只依据本轮话语: 明确说了数量才填(如'来两件'填"
            "2); 模糊表述(几个/多来点)填 2; 未提数量填 1——"
            "忽略上文出现过的数量。"
        )
        user = (str(context_desc or "").strip()
                + "\n用户说: " + str(user_text or "").strip())
        raw = self.chat(system, user, temperature=0.1,
                        profile="xiaozhu", model=model)
        if not raw:
            return None
        try:
            import re as _re
            m = _re.search(r"\{.*\}", raw, _re.S)
            data = json.loads(m.group(0)) if m else None
            if not isinstance(data, dict) \
                    or not data.get("intent"):
                return None
            qty = data.get("qty")
            return {
                "intent": str(data["intent"]).strip(),
                "qty": (int(qty) if str(qty).isdigit()
                        and 1 <= int(qty) <= 9 else 1),
                "reply": (str(data.get("reply") or "")
                          .strip()[:60] or None),
            }
        except Exception as exc:
            logger.warning("intent_classify_parse_fail: %s", exc)
            return None

    async def embed_async(self, *args, **kwargs):
        """embed 的异步入口: 同步 urllib 请求移入工作线程, 不阻塞事件循环。"""
        return await asyncio.to_thread(self.embed, *args, **kwargs)

    def embed(self, texts: list[str]) -> list[list[list[float]]] | None:
        """批量文本向量化(P3.5), 失败返回 None(调用方回退 2-gram)

        单批上限 EMBED_BATCH_SIZE, 超出自动分批串行请求;
        任一批失败整体返回 None(部分成功无意义, 全量回退)。

        Returns:
            与入参等长的向量列表(空串入参对应位置为 [] 占位);
            未配置 key、请求失败、响应异常、index/数量不匹配
            均返回 None; 入参全为空串时亦返回 None。
        """
        if not embedding_enabled() or not texts:
            return None
        from core.metrics import llm_timer
        api_key = os.environ["LLM_API_KEY"].strip()
        base_url = os.environ.get(
            "LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"
        ).rstrip("/")
        model = os.environ.get("EMBEDDING_MODEL", "embedding-3")
        # 预置等长占位: 空串入参对应位置保持 [], 非空位置由所属批次
        # 按 index 精确回填 —— 调用方按下标对齐永不拿到错位向量
        vectors: list[list[float]] = [[] for _ in texts]
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            window = texts[start:start + EMBED_BATCH_SIZE]
            slots = [i for i, t in enumerate(window) if t]
            batch = [window[i] for i in slots]
            if not batch:
                continue
            with llm_timer("embed"):
                payload = json.dumps({"model": model, "input": batch},
                                     ensure_ascii=False).encode("utf-8")
                request = urllib.request.Request(
                    f"{base_url}/embeddings", data=payload,
                    headers={"Content-Type": "application/json",
                             "Authorization": f"Bearer {api_key}"},
                    method="POST")
                try:
                    with urllib.request.urlopen(
                            request, timeout=_TIMEOUT) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    data = body.get("data") or []
                    # 带 index 则按 index 归位并严格校验集合(挡稀疏/
                    # 重复/越界); 不带 index 则按数组顺序对齐(单批保序)
                    if any(isinstance(d.get("index"), int) for d in data):
                        by_index = {d.get("index"): d.get("embedding")
                                    for d in data}
                        if set(by_index) != set(range(len(batch))):
                            logger.warning(
                                "llm_embed_index_mismatch model=%s "
                                "got=%d want=%d", model,
                                len(by_index), len(batch))
                            return None
                        batch_vecs = [by_index[i]
                                      for i in range(len(batch))]
                    else:
                        if len(data) != len(batch):
                            logger.warning(
                                "llm_embed_count_mismatch model=%s "
                                "got=%d want=%d", model,
                                len(data), len(batch))
                            return None
                        batch_vecs = [d.get("embedding") for d in data]
                    if any(not v for v in batch_vecs):
                        logger.warning(
                            "llm_embed_empty_vector model=%s", model)
                        return None
                    for pos, i in enumerate(slots):
                        vectors[start + i] = batch_vecs[pos]
                except Exception as exc:
                    logger.warning("llm_embed_failed(回退2-gram): %s", exc)
                    return None
        return vectors if any(vectors) else None

    async def vision_async(self, *args, **kwargs):
        """vision 的异步入口: 同步 urllib 请求移入工作线程, 不阻塞事件循环。"""
        return await asyncio.to_thread(self.vision, *args, **kwargs)

    def vision(self, prompt: str, url: str,
               media_type: str = "image",
               force: bool = False) -> str | None:
        """多模态视觉理解(图片 GLM-4V / 视频 GLM-4V-Plus)

        OpenAI 兼容 content 数组格式: text + image_url/video_url;
        失败/未配置返回 None(调用方回退 rule 轨人工描述)。

        Args:
            prompt: 视觉理解指令(如"客观描述图片内容")
            url: 媒体地址(http/https 公网可达)
            media_type: "image" | "video"
            force: True 时旁路 KNOWLEDGE_MEDIA_LLM 知识库开关,
                仅要求 LLM key 在(调用方自持独立开关——如小竹
                G3 商品图理解 XIAOZHU_VISION_MODE)

        Returns:
            模型回复文本; 未配置 key、URL 为空、请求失败、
            响应异常均返回 None。
        """
        gate = (llm_enabled() if force
                else media_llm_enabled())
        if not gate or not (url or "").strip():
            return None
        from core.metrics import llm_timer
        api_key = os.environ["LLM_API_KEY"].strip()
        base_url = os.environ.get(
            "LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"
        ).rstrip("/")
        model = os.environ.get("VISION_MODEL", "glm-4v-flash")
        media_key = "image_url" if media_type == "image" else "video_url"
        payload = json.dumps({
            "model": model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": media_key, media_key: {"url": url.strip()}},
                ],
            }],
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{base_url}/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
            method="POST")
        try:
            with llm_timer("vision"), urllib.request.urlopen(
                    request, timeout=_VISION_TIMEOUT) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = (body.get("choices") or [{}])[0].get(
                "message", {}).get("content")
            if not content or not str(content).strip():
                logger.warning("llm_vision_empty_response model=%s", model)
                return None
            return str(content).strip()
        except Exception as exc:
            logger.warning("llm_vision_failed(回退rule): %s", exc)
            return None

    def transcribe(self, audio_path: str,
                   hotwords: list[str] | None = None) -> str | None:
        """语音转文本(双 provider: 百炼 Fun-ASR / 智谱 GLM-ASR)

        ASR_PROVIDER=aliyun 且配置 DASHSCOPE_API_KEY 时走百炼
        qwen-audio-3.0-asr-flash(DashScope 原生协议, base64 直传,
        hotwords 经即时热词 vocabulary 注入); 其余情况及百炼失败
        时回退智谱 multipart 轨。

        Args:
            audio_path: 本地音频文件路径(wav/mp3)
            hotwords: 热词上下文(品牌词/产品名/误听修正词;
                仅百炼轨使用——智谱轨无此参数, 传了也忽略)

        Returns:
            转写文本; 未配置 key、文件读取失败、请求失败、
            响应异常、空转写均返回 None。
        """
        # XZ-V12-M1: 自建 ASR 轨(VOICE_ASR_ENGINE=local 且配置
        # VOICE_LOCAL_ASR_URL 时优先; 热词本地轨不支持——本地
        # 失败/未启用落既有双轨, 热词仍由百炼轨承载)
        if (os.environ.get("VOICE_ASR_ENGINE", "").strip().lower()
                == "local"
                and os.environ.get("VOICE_LOCAL_ASR_URL", "").strip()):
            from services.voice_router import local_asr
            text = local_asr(audio_path)
            if text:
                return text
            logger.warning("local_asr_unavailable(回退双provider轨)")
        if asr_provider() == "aliyun":
            text, reason = self._transcribe_aliyun_ex(
                audio_path, hotwords)
            if text:
                return text
            # XZ-B-06: 区分失败原因——"empty" 是上游已响应但无文本
            # (音频确实没人声, 已经计费一次), 跨家重试等于同一段音频
            # 两家各计一次; 仅网络/读取类失败才回退智谱保可用性。
            if reason == "empty":
                logger.warning(
                    "aliyun_asr_empty_no_fallback(不跨家重试, 避免双计费)")
                return None
            logger.warning(
                "aliyun_asr_unavailable reason=%s(回退zhipu轨)", reason)
        return self._transcribe_zhipu(audio_path)

    def _transcribe_aliyun_ex(self, audio_path: str,
                              hotwords: list[str] | None = None,
                              ) -> tuple[str | None, str]:
        """百炼 Fun-ASR 转写: base64 直传本地音频(DashScope 原生协议)

        端点 /multimodal-generation/generation 同步返回; 热词机制为
        即时热词 parameters.vocabulary(带权重键值对, 请求内联传入,
        官方"提升识别准确率"主推方式——无需云端词表注册, dashboard
        误听词增删下一轮即生效)。

        Returns: (text, reason)——reason 空串表示成功; read/empty_audio/
        oversize/http/empty 为失败原因(XZ-B-06: empty=上游已响应但无
        文本, 调用方不得跨家重试, 否则同一段音频双计费)。
        """
        import base64

        from core.metrics import llm_timer
        api_key = os.environ["DASHSCOPE_API_KEY"].strip()
        model = os.environ.get(
            "DASHSCOPE_ASR_MODEL", "qwen-audio-3.0-asr-flash")
        base_url = os.environ.get(
            "DASHSCOPE_BASE_URL",
            "https://dashscope.aliyuncs.com").rstrip("/")
        try:
            with open(audio_path, "rb") as f:
                audio = f.read()
        except OSError as exc:
            logger.warning("aliyun_asr_read_failed: %s", exc)
            return None, "read"
        if not audio:
            return None, "empty_audio"
        # base64 膨胀 4/3——原文件超 7MB 放弃(编码后逼近百炼
        # 10MB 上限; 调用方约束 2MB, 此为防御性兜底)
        if len(audio) > 7 * 1024 * 1024:
            logger.warning("aliyun_asr_oversize: %d bytes", len(audio))
            return None, "oversize"
        # XZ-B-07: 按音频头探测真实格式(后缀仅作兜底)
        fmt = detect_audio_format(
            audio, "wav" if audio_path.lower().endswith(".wav") else "mp3")
        data_uri = ("data:audio/" + fmt + ";base64,"
                    + base64.b64encode(audio).decode("ascii"))
        # XZ-A-02: 热词权重分层(核心词高权重/其余普通档, 容量 120)
        # ——整段轨与流式轨共用 hotword_vocabulary, 口径统一
        vocabulary = hotword_vocabulary(hotwords)
        params = {"format": fmt, "sample_rate": 16000}
        if vocabulary:
            params["vocabulary"] = vocabulary
        payload = json.dumps({
            "model": model,
            "input": {"messages": [{
                "role": "user",
                "content": [{"type": "input_audio",
                             "input_audio": {"data": data_uri}}]}]},
            "parameters": params,
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{base_url}/api/v1/services/aigc/multimodal-generation"
            "/generation", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
            method="POST")
        try:
            # ASR 专用短超时(2026-10-03 晚高峰回归修复):
            # 原用全局 _TIMEOUT——LLM_TIMEOUT 15→60(E2E 修复)把
            # aliyun 轨失败到降级智谱的窗口从 15s 拖到 60s, 跨境
            # 晚高峰劣化期用户等满 60s 无响应; ASR 属用户交互快
            # 调用, 超时独立于长文生成链(15s 内不成即降级)
            _asr_to = int(os.environ.get(
                "ASR_HTTP_TIMEOUT", "15"))
            with llm_timer("transcribe"), urllib.request.urlopen(
                    request, timeout=max(5, _asr_to)) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.warning("aliyun_asr_failed(回退zhipu): %s", exc)
            return None, "http"
        text = self._parse_aliyun_asr(body)
        if text:
            return text, ""
        logger.warning("aliyun_asr_empty_response model=%s", model)
        return None, "empty"

    @staticmethod
    def _parse_aliyun_asr(body: dict) -> str | None:
        """解析百炼原生转写响应(兼容 sentence 与 choices 两种结构)

        实测 qwen-audio-3.0-asr-flash 返回 output.output.sentence;
        multimodal 通用结构 output.choices[].message.content 兜底。
        """
        out = body.get("output") or {}
        inner = out.get("output") or {}
        sent = inner.get("sentence") or {}
        text = str(sent.get("text") or "").strip()
        if text:
            return text
        for choice in out.get("choices") or []:
            content = (choice.get("message") or {}).get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):
                joined = "".join(
                    str(p.get("text") or "") for p in content
                    if isinstance(p, dict)).strip()
                if joined:
                    return joined
        return None

    def _transcribe_zhipu(self, audio_path: str) -> str | None:
        """智谱 GLM-ASR 转写: multipart 上传本地音频文件

        纯标准库手工构造 multipart/form-data(不引入 requests);
        单文件限制 ≤25MB/≤30s 由调用方分段(对齐智谱约束);
        失败/未配置返回 None(调用方回退/跳过)。

        Args:
            audio_path: 本地音频文件路径(wav/mp3)

        Returns:
            转写文本; 未配置 key、文件读取失败、请求失败、
            响应异常、空转写均返回 None。
        """
        if not llm_enabled():
            return None
        import uuid
        from core.metrics import llm_timer
        model = os.environ.get("ASR_MODEL", "glm-asr-2512")
        api_key = os.environ["LLM_API_KEY"].strip()
        base_url = os.environ.get(
            "LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"
        ).rstrip("/")
        try:
            with open(audio_path, "rb") as f:
                audio = f.read()
        except OSError as exc:
            logger.warning("llm_asr_read_failed: %s", exc)
            return None
        if not audio:
            return None
        boundary = "zhuxiang" + uuid.uuid4().hex
        fields = [("model", model), ("stream", "false")]
        parts = []
        for name, value in fields:
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; "
                f'name="{name}"\r\n\r\n{value}\r\n'.encode())
        fname = os.path.basename(audio_path) or "audio.wav"
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="file"; filename="{fname}"\r\n'
             f"Content-Type: audio/wav\r\n\r\n").encode())
        parts.append(audio)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)
        request = urllib.request.Request(
            f"{base_url}/audio/transcriptions", data=body,
            headers={"Content-Type":
                     f"multipart/form-data; boundary={boundary}",
                     "Authorization": f"Bearer {api_key}"},
            method="POST")
        try:
            with llm_timer("transcribe"), urllib.request.urlopen(
                    request, timeout=_TIMEOUT) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.warning("llm_asr_failed(跳过): %s", exc)
            return None
        text = result.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        # 分段响应兼容: [{"text": ...}, ...]
        segments = result.get("segments") or []
        joined = "".join(str(s.get("text") or "")
                         for s in segments if isinstance(s, dict))
        if joined.strip():
            return joined.strip()
        logger.warning("llm_asr_empty_response model=%s", model)
        return None

    def rerank(self, query: str,
               documents: list[str]) -> list[tuple[int, float]] | None:
        """检索重排(P3.7): query 与候选文本的相关性打分排序

        返回 (原始下标, 相关性得分) 按得分降序; 候选超 128 条
        截断(智谱约束), 失败/未配置返回 None(调用方保持原序)。

        Returns:
            [(index, relevance_score), ...] 降序; 未配置 key、
            请求失败、响应异常、空结果均返回 None。
        """
        if not rerank_enabled() or not documents:
            return None
        from core.metrics import llm_timer
        api_key = os.environ["LLM_API_KEY"].strip()
        base_url = os.environ.get(
            "LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"
        ).rstrip("/")
        model = os.environ.get("RERANK_MODEL", "rerank")
        docs = [d[:4096] for d in documents[:128]]
        payload = json.dumps({"model": model, "query": query[:4096],
                              "documents": docs, "top_n": len(docs)},
                             ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{base_url}/rerank", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
            method="POST")
        try:
            with llm_timer("rerank"), urllib.request.urlopen(
                    request, timeout=_TIMEOUT) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.warning("llm_rerank_failed(保持原序): %s", exc)
            return None
        results = body.get("results") or []
        ranked = []
        for r in results:
            idx = r.get("index")
            score = r.get("relevance_score")
            if isinstance(idx, int) and 0 <= idx < len(docs) \
                    and isinstance(score, (int, float)):
                ranked.append((idx, float(score)))
        ranked.sort(key=lambda x: x[1], reverse=True)
        return ranked or None

    def synthesize(self, text: str, speed: float = None,
                   voice: str = None,
                   _retry: bool = True) -> bytes | None:
        """语音合成 TTS(智谱 cogtts, WAV 返回)

        微信 X5 无系统 TTS 引擎(speechSynthesis 入队无声)
        ——服务端合成兜底: 电脑走浏览器 TTS, 微信走本接口。
        失败/未配置返回 None(前端静默降级不播报)。
        v2 G: speed(0.5-2.0, spike 实证 cogtts 语速生效)
        /voice per-call 透传——None 走环境变量默认。
        """
        # XZ-T-01: 归一化(货币符展开 + 超长显式省略)统一走唯一入口
        # ——原 [:200] 静默截断会让播报"说到一半没了"且线上无感
        t = normalize_tts_text(text)
        if not t:
            return None
        if "LLM_API_KEY" not in os.environ:
            return None
        # XZ-V12-M3: >60 字分句合成拼接(长句尾段漂移实证);
        # 任一段失败/格式不一致 → 回退整句(fail-soft)。
        # normalize 已保证 ≤200 字, 此处不再二次 [:200] 截断
        if len(t) > _TTS_SPLIT_LIMIT:
            parts = _split_tts_sentences(t)
            if len(parts) > 1:
                chunks = [self.synthesize(p, speed, voice, _retry)
                          for p in parts]
                if all(chunks):
                    joined = _concat_wav_parts(chunks)
                    if joined is not None:
                        return joined
                logger.info("tts_split_fallback_whole len=%d parts=%d",
                            len(t), len(parts))
        from core.metrics import llm_timer
        api_key = os.environ["LLM_API_KEY"].strip()
        base_url = os.environ.get(
            "LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"
        ).rstrip("/")
        payload_dict = {
            "model": os.environ.get("TTS_MODEL", "cogtts"),
            "input": t,
            "voice": voice
            or os.environ.get("TTS_VOICE", "tongtong"),
            "response_format": "wav"}
        if speed is not None:
            payload_dict["speed"] = max(
                0.5, min(2.0, float(speed)))
        payload = json.dumps(
            payload_dict, ensure_ascii=False).encode("utf-8")
        # 78号P1.6·竹语埋点(《TTS 首声延迟埋点与优化清单》§三
        # tts_timing 裁剪映射): 本站 cogtts 为非流式 HTTP(非文档
        # 假设的 WS 流式)——ws_open→conn_ms(DNS+TCP+TLS 握手+
        # 冷启动); first_audio_chunk/vocoder_done 在非流式下不可
        # 拆, 合并入 acoustic_ms(服务端 TN/G2P+声学+声码器一锅);
        # dl_ms=响应体下载; client_play 由前端 [LAT] play 覆盖。
        # urllib 换 http.client 分段计时(行为等值: 超时/失败
        # 返回 None 语义不变)
        import time as _t
        from urllib.parse import urlparse as _up
        u = _up(base_url)
        _port = u.port or (443 if u.scheme == "https" else 80)
        data, ctype, status = None, "", 0
        try:
            # P2·H2: keep-alive 单次重建重试(断连兜底)
            for _attempt in (1, 2):
                conn, fresh = _keepalive_conn(
                    u.scheme, u.hostname, _port)
                _ph = {"req": _t.monotonic()}
                try:
                    with llm_timer("synthesize"):
                        if fresh:
                            conn.connect()
                            _ph["conn"] = _t.monotonic()
                        else:
                            _ph["conn"] = _ph["req"]  # 复用≈0
                        conn.request(
                            "POST", (u.path or "/api/paas/v4")
                            + "/audio/speech", body=payload,
                            headers={
                                "Content-Type": "application/json",
                                "Authorization":
                                    f"Bearer {api_key}"})
                        _ph["sent"] = _t.monotonic()
                        resp = conn.getresponse()
                        _ph["hdr"] = _t.monotonic()
                        status = resp.status   # XZ-T-04 状态码校验
                        data = resp.read()
                        _ph["body"] = _t.monotonic()
                        ctype = resp.getheader(
                            "Content-Type", "") or ""
                    break
                except Exception:
                    _drop_keepalive_conn()
                    if _attempt == 2:
                        raise
            logger.info(
                "voice78_tts_timing conn_ms=%d up_ms=%d "
                "acoustic_ms=%d dl_ms=%d total_ms=%d "
                "bytes=%d text=%.12s",
                round((_ph["conn"] - _ph["req"]) * 1000),
                round((_ph["sent"] - _ph["conn"]) * 1000),
                round((_ph["hdr"] - _ph["sent"]) * 1000),
                round((_ph["body"] - _ph["hdr"]) * 1000),
                round((_ph["body"] - _ph["req"]) * 1000),
                len(data) if data else 0, t)
            # XZ-T-04: 先判 HTTP 状态码(429/401 与内容错误可区分),
            # 网关以 audio/* 包裹的错误体不再被当正常音频播
            if status == 200 and _tts_audio_intact(data, ctype):
                # 2026-10-02 返回口统一清洗: cogtts 前导嘟嘟指纹剥除
                # (小竹 /tts 播报经 synthesize_mp3 同源受累——上游一处
                # 修复覆盖全部整句轨调用方; 不匹配零损伤)
                return _strip_beep_lead_wav(data)
            if status != 200:
                logger.warning("llm_tts_http_error status=%s "
                               "body=%.80s text=%.12s", status,
                               (data or b"")[:80], t)
            else:
                logger.warning("llm_tts_bad_response ct=%s len=%s "
                               "intact=%s body=%.80s text=%.12s",
                               ctype, len(data) if data else 0,
                               _tts_audio_intact(data or b"", ctype),
                               (data or b"")[:80], t)
            # 偶发切片拒绝(08:20 实证「需要吗？」伴随并发被拒)
            # ——退避一次重试, 仍败才放弃该切片
            if _retry:
                _drop_keepalive_conn()
                _t.sleep(0.3)
                return self.synthesize(text, speed, voice,
                                        _retry=False)
            # XZ-T-07: 指定/克隆音色失败 → 默认音色再降级一次
            # (不叠加换模型, 控计费); 仍失败才回 None 由路由 503
            if voice:
                logger.info("llm_tts_voice_fallback voice=%.24s "
                            "text=%.12s", voice, t)
                _drop_keepalive_conn()
                return self.synthesize(text, speed, None,
                                        _retry=False)
            return None
        except Exception as exc:
            logger.warning("llm_tts_failed(跳过播报): %s", exc)
            return None

    def synthesize_stream(self, text: str, speed: float = None,
                          voice: str = None):
        """流式 TTS 生成器(P1·竹语: yield SSE data 行)

        G3 spike 实证(spike_glm_tts_stream.py): cogtts 直接接受
        stream:true, chat 风格 SSE——音频在 choices[0].delta.
        content(base64 pcm), 首音频块 32~83ms, 真分块边合成边发
        (44 字 6 块)。本生成器透传智谱 data 行(规范化为
        "data: {json}\n\n"), 调用方(StreamingResponse)零加工;
        首块/完成打点 voice78_tts_stream_first / voice78_tts_
        timing stream=1(G3 first_chunk 段补进埋点体系)。
        失败: yield 单条 {"error": ...} 行(前端识别即回退整句)。

        ⚠ 前导嘟嘟(2026-10-02 实测留档): 流式 PCM 同样带 cogtts
        前导——形态与整句不同(0-0.35s 宽带脉冲×4-5 + 0.35-2.2s
        合成噪声, 真语音 ~2.2s 起; _tts_stream.wav 频谱实证);
        生产 XIAOZHU_TTS_STREAM 默认 off(播报走整句 /tts——已
        返回口清洗), 本轨暂不透——开启流式前须补首块缓冲清洗
        (能量检测: 末段长低能后的首个高能帧=语音起点)。
        """
        # XZ-T-08/T-01: 与整句轨同源归一化(¥→元 + 超长显式省略),
        # 消除流式轨"符号直接回错误 JSON → 播报缺块"的分叉
        t = normalize_tts_text(text)
        if not t:
            return
        if "LLM_API_KEY" not in os.environ:
            yield ('data: {"error": {"message": "tts 未配置"}}\n\n')
            return
        api_key = os.environ["LLM_API_KEY"].strip()
        base_url = os.environ.get(
            "LLM_BASE_URL",
            "https://open.bigmodel.cn/api/paas/v4").rstrip("/")
        payload_dict = {
            "model": os.environ.get("TTS_MODEL", "cogtts"),
            "input": t,
            "voice": voice
            or os.environ.get("TTS_VOICE", "tongtong"),
            "response_format": "pcm",
            "encode_format": "base64",
            "stream": True}
        if speed is not None:
            payload_dict["speed"] = max(
                0.5, min(2.0, float(speed)))
        payload = json.dumps(
            payload_dict, ensure_ascii=False).encode("utf-8")
        import time as _t
        from urllib.parse import urlparse as _up
        u = _up(base_url)
        _port = u.port or (443 if u.scheme == "https" else 80)
        t0 = _t.monotonic()
        first_ms = None
        conn = None
        read_done = False
        pcm_buf = bytearray()      # XZ-T-08 首块缓冲(前导清洗)
        lead_done = False
        try:
            for _attempt in (1, 2):
                conn, fresh = _keepalive_conn(
                    u.scheme, u.hostname, _port)
                try:
                    if fresh:
                        conn.connect()
                    conn.request(
                        "POST",
                        (u.path or "/api/paas/v4") + "/audio/speech",
                        body=payload,
                        headers={
                            "Content-Type": "application/json",
                            "Authorization":
                                f"Bearer {api_key}"})
                    break
                except Exception:
                    _drop_keepalive_conn()
                    if _attempt == 2:
                        raise
            resp = conn.getresponse()
            if resp.status != 200:
                body = resp.read()[:200].decode(
                    "utf-8", "ignore")
                yield ('data: {"error": {"message": '
                       f'"upstream {resp.status}: {body}"}}\n\n')
                return
            while True:
                line = resp.readline()
                if not line:
                    read_done = True  # EOF 正常读完可复用
                    break
                if not line.startswith(b"data:"):
                    continue
                s = line[5:].strip()
                if not s or s == b"[DONE]":
                    continue
                if first_ms is None and b'"content"' in s:
                    first_ms = round((_t.monotonic() - t0) * 1000)
                    logger.info(
                        "voice78_tts_stream_first first_chunk_ms=%d",
                        first_ms)
                if lead_done:
                    yield f"data: {s.decode('utf-8', 'ignore')}\n\n"
                    continue
                # XZ-T-08: 语音起点未定 → 累积 PCM 缓冲, 余元信息行
                # 原样透传(不干扰判定)。检出/超上限后一次性发出再透传。
                pcm = _sse_pcm_chunk(s)
                if pcm is None:
                    yield f"data: {s.decode('utf-8', 'ignore')}\n\n"
                    continue
                pcm_buf += pcm
                start = _find_speech_start(bytes(pcm_buf))
                if start >= 0:
                    lead_done = True
                    logger.info(
                        "voice78_tts_stream_lead_strip skip_bytes=%d "
                        "kept=%d", start, len(pcm_buf) - start)
                    yield _pcm_envelope(bytes(pcm_buf[start:]),
                                        _STREAM_PCM_SR)
                elif len(pcm_buf) >= _STREAM_CAP_FRAMES * _STREAM_FRAME:
                    lead_done = True
                    logger.info(
                        "voice78_tts_stream_lead_strip detect=none "
                        "kept=%d", len(pcm_buf))
                    yield _pcm_envelope(bytes(pcm_buf),
                                        _STREAM_PCM_SR)
            if not lead_done and pcm_buf:
                # 流提前结束: 已缓冲的音频不能丢(fail-safe 全量透传)
                logger.info(
                    "voice78_tts_stream_lead_strip eof_fallback kept=%d",
                    len(pcm_buf))
                yield _pcm_envelope(bytes(pcm_buf), _STREAM_PCM_SR)
            logger.info(
                "voice78_tts_timing stream=1 conn_ms=%d "
                "first_chunk_ms=%s total_ms=%d text=%.12s",
                0, first_ms,
                round((_t.monotonic() - t0) * 1000), t)
        except Exception as exc:
            _drop_keepalive_conn()  # 异常连接不可复用
            logger.warning("llm_tts_stream_failed(回退整句): %s",
                           exc)
            yield ('data: {"error": {"message": '
                   f'"stream: {exc}"}}\n\n')
        finally:
            # keep-alive 正确性红线: 前端 abort(StreamingResponse
            # 取消迭代)会关闭生成器——响应体未读完的半途连接
            # 不可复用(下一请求会读到残包), 弃用即丢弃
            if not read_done:
                _drop_keepalive_conn()

    def synthesize_mp3(self, text: str, speed: float = None,
                       voice: str = None) -> bytes | None:
        """语音合成 MP3(智谱 cogtts 仅支持 wav → lameenc 转码)

        小程序 InnerAudioContext 对 wav 兼容差(Android 无声)
        ——mp3 双端兼容(小程序原生 / H5 WebAudio decodeAudioData)。
        lameenc 未安装/转码失败 → 回退 wav(调用方按 wav 处理)。
        v2 G: speed/voice 透传(synthesize 同口径)。
        """
        wav = self.synthesize(text, speed=speed, voice=voice)
        if not wav:
            return None
        return _wav_to_mp3(wav) or wav


# cogtts 前导嘟嘟指纹(2026-10-02 三层实证: 频谱/分帧能量/对照实验;
# sv73 出片+小竹 /tts 播报同源缺陷——整句 synthesize 返回 wav 前
# 1.78s 为固定 beep 脉冲序列, 与文本/语速/开头词无关, 8 样本指纹
# 逐帧一致; 详见 sv73_render_service._strip_beep_lead 同款注释):
_BEEP_FP = (
    1252, 1264, 1264, 1264, 1264, 1264, 108, 0, 0, 0, 0, 0,
    0, 0, 878, 1264, 1264, 1264, 1264, 1264, 1264, 1264,
    1264, 1264, 1264, 1264, 1264, 1264, 1264, 1264, 1264,
    1264, 900, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 878,
    1264, 1264, 1264, 1264, 1264, 900, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 1252, 1264, 1264, 1264, 1264, 1264, 108,
)


def _strip_beep_lead_wav(wav_bytes: bytes) -> bytes:
    """剥除 cogtts 固定前导嘟嘟指纹段(synthesize 返回口统一清洗)

    整句轨全量行为(小竹 /api/xiaozhu/tts 播报经 synthesize_mp3
    →synthesize 同源受累; sv73 _tts_audio 亦同); 指纹不匹配(智谱
    改前导/正常音频)零损伤跳过; 89 帧指纹 mean_diff<120 命中即
    剥除前 1.78s+重写 RIFF/data 长度(病样本实测 57)。
    sv73_render_service._strip_beep_lead 为本函数同款下游幂等
    防御副本(上游已剥后指纹必然 miss)。
    """
    import array as _array
    import struct as _struct
    if len(wav_bytes) < 200 or wav_bytes[:4] != b"RIFF":
        return wav_bytes
    try:
        sr = _struct.unpack("<I", wav_bytes[24:28])[0]
        pos = 12
        data_off = data_sz = None
        while pos + 8 <= len(wav_bytes):
            cid = wav_bytes[pos:pos + 4]
            sz = _struct.unpack(
                "<I", wav_bytes[pos + 4:pos + 8])[0]
            if cid == b"data":
                data_off, data_sz = pos + 8, sz
                break
            pos += 8 + sz + (sz & 1)
        if data_off is None or sr <= 0:
            return wav_bytes
        frame = int(sr * 0.02)
        need = len(_BEEP_FP)
        raw = wav_bytes[data_off:
                        data_off + frame * (need + 2) * 2]
        samples = _array.array("h", raw)
        if len(samples) < frame * need:
            return wav_bytes
        rms = []
        for i in range(need + 2):
            chunk = samples[i * frame:(i + 1) * frame]
            acc = 0
            for s in chunk:
                acc += s * s
            rms.append((acc / len(chunk)) ** 0.5)
        mean_diff = sum(
            abs(a - b) for a, b in zip(rms, _BEEP_FP)) / need
        if mean_diff > 120:
            return wav_bytes     # 指纹不匹配: 零损伤跳过
        strip_bytes = int(1.78 * sr) * 2
        if data_sz <= strip_bytes:
            return wav_bytes
        new_data = wav_bytes[data_off + strip_bytes:
                             data_off + data_sz]
        out = bytearray(wav_bytes[:data_off])
        out[4:8] = _struct.pack(
            "<I", data_off + len(new_data) - 8)
        out[data_off - 4:data_off] = _struct.pack(
            "<I", len(new_data))
        out += new_data
        logger.info("tts_beep_lead_stripped bytes=%d "
                    "mean_diff=%.1f", strip_bytes, mean_diff)
        return bytes(out)
    except Exception as exc:      # noqa: BLE001
        logger.warning("tts_beep_strip_failed: %s", exc)
        return wav_bytes


# XZ-T-08 流式前导清洗(24000Hz/16bit/mono 裸 PCM, 20ms 一帧)
# 整句轨靠 1.78s 固定指纹剥除; 流式形态不同(2026-10-02 实测:
# 0-0.35s 宽带脉冲×4-5 + 0.35-2.2s 合成噪声, 真语音 ~2.2s 起),
# 指纹不可复用 → 能量检测: 跳过脉冲区后以噪声段帧 RMS 中位数
# 为基线, 连续 100ms ≥3 倍基线视为语音起点。
# fail-safe: 未检出(或缓冲超上限)则整体透传, 错误只会"不打折"
# 而不是丢语音。
_STREAM_PCM_SR = 24000
_STREAM_FRAME = int(_STREAM_PCM_SR * 0.02) * 2   # 960B = 20ms
_STREAM_SKIP_FRAMES = 20        # 0.4s: 脉冲区不参与判定
_STREAM_HOLD_FRAMES = 5         # 连续 100ms 高能才算起点
_STREAM_CAP_FRAMES = 130        # 2.6s 缓冲上限(超限透传)


def _pcm_frame_rms(buf: bytes, off: int, size: int) -> float:
    """单帧(20ms)RMS 能量"""
    import array as _array
    chunk = _array.array("h", buf[off:off + size])
    if not chunk:
        return 0.0
    acc = 0
    for s in chunk:
        acc += s * s
    return (acc / len(chunk)) ** 0.5


def _find_speech_start(pcm: bytes) -> int:
    """定位语音起点字节偏移; 未检出返回 -1(调用方全量透传)"""
    frame = _STREAM_FRAME
    n = len(pcm) // frame
    if n < _STREAM_SKIP_FRAMES + _STREAM_HOLD_FRAMES:
        return -1
    rms = [_pcm_frame_rms(pcm, i * frame, frame) for i in range(n)]
    base_win = rms[_STREAM_SKIP_FRAMES:]
    base = sorted(base_win)[len(base_win) // 2]
    if base <= 0:
        return -1
    th = max(base * 3.0, 300.0)
    run = 0
    for i in range(_STREAM_SKIP_FRAMES, n):
        if rms[i] >= th:
            run += 1
            if run >= _STREAM_HOLD_FRAMES:
                return (i - _STREAM_HOLD_FRAMES + 1) * frame
        else:
            run = 0
    return -1


def _sse_pcm_chunk(s: bytes) -> bytes | None:
    """从 SSE data 行取 choices[0].delta.content 并 base64 解码"""
    try:
        obj = json.loads(s)
        choice = (obj.get("choices") or [{}])[0] or {}
        content = (choice.get("delta") or {}).get("content")
        if not content:
            return None
        return base64.b64decode(content)
    except Exception:             # noqa: BLE001
        return None


def _pcm_envelope(pcm: bytes, sr: int) -> str:
    """按前端契约构造 SSE 信封(choices[0].delta.content + 采样率)"""
    obj = {"choices": [{"delta": {
        "content": base64.b64encode(pcm).decode()}}],
        "return_sample_rate": sr}
    return "data: " + json.dumps(obj) + "\n\n"


def _wav_to_mp3(wav_bytes: bytes) -> bytes | None:
    """WAV(16-bit PCM) → MP3(lameenc 64kbps)

    cogtts wav 为标准 PCM 头; 非 16-bit/解析失败返回 None。
    """
    import io
    import wave
    try:
        import lameenc
    except ImportError:
        return None
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            nch = w.getnchannels()
            rate = w.getframerate()
            width = w.getsampwidth()
            frames = w.readframes(w.getnframes())
        if width != 2 or nch not in (1, 2) or not frames:
            return None
        enc = lameenc.Encoder()
        enc.set_channels(nch)
        enc.set_in_sample_rate(rate)
        enc.set_bit_rate(64)
        enc.set_quality(2)
        mp3 = enc.encode(bytes(frames)) + enc.flush()
        return bytes(mp3) if len(mp3) > 500 else None
    except Exception as exc:
        logger.warning("wav_to_mp3_failed: %s", exc)
        return None


provider_client = LLMProviderClient()
