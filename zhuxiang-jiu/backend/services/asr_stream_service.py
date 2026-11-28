"""小竹流式语音识别服务(P1: 百炼实时识别 WS 代理)

链路: H5 PCM 帧 → WS(/api/xiaozhu/ws/asr) → 本服务 → 百炼
qwen-audio-3.0-asr-flash-streaming → 中间结果流式推回 H5
(micStatus 实时显示) → 说完 H5 携最终文本 POST /voice
(textTranscript 跳过重复转写) → 现有指令链(audioMeta/误听
修正/唤醒判定全保留)。

协议要点(容器实测 2026-09-22):
    - run-task → task-started(~0.5s) → result-generated 流式
      partial(边说边出/自纠错, is_sentence_end 恒为 None——
      最终文本=最后一次 partial) → finish-task → task-finished
    - 即时热词 parameters.vocabulary(权重键值对)与 P0 百炼
      轨同机制, 品牌词/产品名/误听修正词每连接注入
    - 音频二进制帧(16kHz 16bit 单声道 PCM, ≤16KB/帧)

V4.4 一段一连接(2026-09-24 深夜定案): V4 池化系列(复用/
轮换/探活)在百炼不透明掐线规则(同连接时而 4 task 时而 2
task 即 1007; 空闲单方断致 TCP 半开)面前无法收敛——连接
寿命不可依赖; 回归每段独立连接的确定性形态: arm 处理内
同步建连(跨境 1~2s, 客户端 armTimer 5s 容忍), 段尾即关,
零跨段状态(引用漂移/半开/寿命全不存在)。armed 预热
(浏览器→后端)收益保留——跨境握手只此一段延迟。

设计原则:
    - 纯 websockets 库(容器已装 17.1, 同库承载服务端)
    - fail-soft: 百炼侧任何异常 → error 事件通知 H5 回退
      整段上传轨(现有云端识别链完全保留)
    - 资源红线: 并发 task 上限(ASR_STREAM_MAX_CONN, 默认 10)
"""

import asyncio
import json
import logging
import os
import ssl
import time
import uuid

import websockets

from services.llm_client import hotword_vocabulary

logger = logging.getLogger("asr_stream_service")

# V4.5 握手凭证复用(扬弃 V4 连接复用): 模块级 SSLContext 复用
# → TLS 1.3 session ticket 缓存——每段仍是全新连接(隔离性),
# 但后续握手省 1 RTT(跨境 ~250ms)且降低「高频新建 TLS」限频
# 面(20:46 批 connect_failed 三连的应对)
_SSL_CTX = ssl.create_default_context()

# V5 段间预建连接(单 task 用完即弃): 段尾后台把 TLS 握手做完,
# arm 到达探活(1s)直用——跨境建连移出唤醒关键路径; 每连接
# 只跑一个 task 就拆(隔离性保留, 百炼掐线规则无从影响——
# 预建连接空闲死由探活兜底); 深夜时段跨境质量恶化实证
# (21:59 批 prearm_failed×6)——失败指数退避重试(3/6/9/12s)
_PRE = {"ws": None, "fails": 0}

# XZ-B-09 预建单例互斥: 段尾 close() 与失败退避重试会并发进入
# _prearm——无锁时两路都通过"ws is None"判定并各自握手, 后写者
# 覆盖前者, 先建的连接永不 close(上游侧挂空连接, 长期累积)。
_PRE_LOCK = asyncio.Lock()


async def _prearm() -> None:
    """段尾后台预建连接(armed 态; 失败退避重试兜底)"""
    async with _PRE_LOCK:
        if _PRE["ws"] is not None:
            return
        api_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
        if not api_key:
            return
        url = os.environ.get(
            "DASHSCOPE_WS_URL",
            "wss://dashscope.aliyuncs.com/api-ws/v1/inference/")
        try:
            _PRE["ws"] = await asyncio.wait_for(
                websockets.connect(url, additional_headers={
                    "Authorization": f"bearer {api_key}"},
                    ssl=_SSL_CTX),
                timeout=3)
            _PRE["fails"] = 0
        except Exception as exc:
            logger.info("stream_prearm_failed: %s", exc)
            _PRE["fails"] = min(_PRE.get("fails", 0) + 1, 4)

            async def _retry_later():
                await asyncio.sleep(3 * _PRE["fails"])
                if _PRE["ws"] is None:
                    await _prearm()
            asyncio.create_task(_retry_later())

# 生效并发 task 数(资源红线——单 worker 事件循环内增减无竞争)
_ACTIVE = 0


def _max_conns() -> int:
    """流式并发连接上限(默认 10; 0=关闭流式轨)"""
    return int(os.environ.get("ASR_STREAM_MAX_CONN", "10"))


def active_conns() -> int:
    """当前活跃流式 task 数(观测)"""
    return _ACTIVE


_FLUSH_CHUNK = 3200          # flush 分块(100ms @16k16bit)
_PACING_MAX_RATE = 2.0       # 百炼收帧限速(倍实时; v63 教训:
                              # N 倍突发涌入时间轴崩识别全空——
                              # TCP 缓冲排空的面板直通路径同样
                              # 需节拍, 非仅 pending 回放)
_PACING_BUDGET_MS = 300.0    # 起步余量(允许 300ms 内瞬时发完)

# XZ-B-05 音频校验(H5 约定裸 PCM; 原先零校验直送上游):
#   ① 单帧上限(默认 64KB ≫ 正常 200ms=6.4KB, 只拦异常巨帧)
#   ② 整段时长上限(默认 60s——1 小时录音照收会把成本口子
#      开到无上限, 且 _pending 512KB 上限只在 ready 前生效)
#   ③ 首块编码探测: 命中容器/图片头 ⇒ 客户端发的是整段文件而
#      非 PCM, 上游必然识别全空(用户重试→重复计费), 段内置败
_FRAME_MAX_DEFAULT_KB = 64
_MAX_SECONDS_DEFAULT = 60.0
_BYTES_PER_MS = 32.0         # 16k 16bit mono
_CONTAINER_MAGIC = (
    b"\x1aE\xdf\xa3",        # WebM / Matroska(EBML)
    b"RIFF",                 # WAV
    b"OggS",                 # Ogg
    b"ID3",                  # MP3(ID3v2)
    b"fLaC",                 # FLAC
    b"\xff\xd8\xff",         # JPEG
    b"\x89PNG",              # PNG
    b"GIF8",                 # GIF
)


def _frame_max_bytes() -> int:
    """单帧字节上限(下限 3200B=100ms——防误配把正常帧拦掉)"""
    try:
        kb = int(os.environ.get("ASR_STREAM_MAX_FRAME_KB",
                                str(_FRAME_MAX_DEFAULT_KB)))
    except (TypeError, ValueError):
        kb = _FRAME_MAX_DEFAULT_KB
    return max(3200, kb * 1024)


def _max_audio_ms() -> float:
    """整段音频时长上限(毫秒; 下限 1s)"""
    try:
        sec = float(os.environ.get("ASR_STREAM_MAX_SECONDS",
                                   str(_MAX_SECONDS_DEFAULT)))
    except (TypeError, ValueError):
        sec = _MAX_SECONDS_DEFAULT
    return max(1.0, sec) * 1000.0


# XZ-B-09 轮次整体时长预算(秒; 下限 15s)
# 段内原先只有局部超时(等 task-started 5s / 等终态 8s)——上游
# 持续吐 partial 却迟迟不给 task-finished 时, 会话可无限拖住
# 连接与并发名额(ASR_STREAM_MAX_CONN 默认 10), 名额耗尽后全站
# 流式轨一起饿死。预算从建会话起算, 超时即段内置败回退整段轨。
_ROUND_BUDGET_DEFAULT_SEC = 120.0


def _round_budget_sec() -> float:
    """单轮整体时长预算(秒; 下限 15s 防误配把正常长句拦掉)"""
    try:
        sec = float(os.environ.get("ASR_STREAM_ROUND_BUDGET",
                                   str(_ROUND_BUDGET_DEFAULT_SEC)))
    except (TypeError, ValueError):
        sec = _ROUND_BUDGET_DEFAULT_SEC
    return max(15.0, sec)


class AsrStreamSession:
    """单次流式识别会话(H5 一轮语音 ↔ 百炼一个 task ↔ 一条连接)

    V4.4: 连接生命周期=task 生命周期(段末 close 连接即拆)——
    段间零共享状态, 百炼掐线规则不透明也无从影响下一段。"""

    def __init__(self, send_json):
        """Args: send_json: async (dict) -> None 回推 H5 的发送器"""
        self._send_json = send_json
        self._ws = None
        self._reader = None
        self._task_id = ""
        self._last_text = ""
        self._final = None          # 最终文本(None=未完成)
        self._failed = ""
        self._started = asyncio.Event()
        self._done = asyncio.Event()
        # 发送节拍(2026-10-07 直通路径补丁): 百炼收帧 ≤2x 实时——
        # 面板重开窗期帧在 WS/TCP 缓冲排队, _seg_pump 排空时直通
        # send 仍会突发涌入(pending 不参与该路径), feed/flush 统一
        # 令牌桶节拍; _fed_ms=已发音频毫秒(16k16bit mono 32B/ms)
        self._fed_ms = 0.0
        self._feed_t0 = 0.0
        # ready 前音频缓冲(2026-10-06 唤醒迟缓修复): v2 协议
        # arm→建流→ready 约 1s 窗口内用户已开口——唤醒词短促,
        # 前部音频被丢 → ASR 无 partial → final 空转写(text=None)
        # → 唤醒多次才成功(22:35:12 arm→22:35:14 None 实证,
        # 24h 内 9/20 段空转写); started 后统一补投, 零客户端改动
        self._pending: list[bytes] = []
        # XZ-B-05 音频校验状态: 累计时长(ms) + 首块是否已探测
        self._total_ms = 0.0
        self._probed = False
        # XZ-B-09 轮次计时起点(建会话即起算; feed 预算判定与
        # finish 等待余量均以此为准)
        self._t0 = time.monotonic()

    @property
    def failed(self) -> str:
        return self._failed

    async def start(self, hotwords: list[str]) -> bool:
        """建百炼连(段内专用) + run-task, 失败立即换新连接重试一次

        V4.5: 跨境建连偶发抖动(20:46 批三连)——单次失败重试
        将失败率平方稀释; 总耗时 2×3s 由客户端 armTimer(8s)
        容忍, 正常路径不受影响。

        Returns: True=就绪可喂音频; False=不可用(调用方回退)
        """
        if await self._start_once(hotwords):
            return True
        logger.warning("stream_start_retry_once")
        await self.close()
        return await self._start_once(hotwords)

    async def _start_once(self, hotwords: list[str]) -> bool:
        global _ACTIVE
        api_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
        if not api_key:
            return False
        if _ACTIVE >= _max_conns():
            logger.warning("stream_max_conns task=%d", _ACTIVE)
            return False
        url = os.environ.get(
            "DASHSCOPE_WS_URL",
            "wss://dashscope.aliyuncs.com/api-ws/v1/inference/")
        params = {"format": "pcm", "sample_rate": 16000}
        # XZ-A-02: 与整段轨共用 hotword_vocabulary(权重分层/容量 120)
        vocabulary = hotword_vocabulary(hotwords)
        if vocabulary:
            params["vocabulary"] = vocabulary
        # V5: 取预建连接(段尾已握手)——探活 1s, 死/无则现建
        ws = _PRE["ws"]
        _PRE["ws"] = None
        if ws is not None:
            try:
                await asyncio.wait_for(ws.ping(), timeout=1)
            except AttributeError:
                pass   # mock 无 ping——直用
            except Exception:
                logger.info("stream_prearm_stale")
                import contextlib
                with contextlib.suppress(Exception):
                    await ws.close()
                ws = None
        if ws is None:
            try:
                ws = await asyncio.wait_for(
                    websockets.connect(url, additional_headers={
                        "Authorization": f"bearer {api_key}"},
                        ssl=_SSL_CTX),
                    timeout=3)
            except Exception as exc:
                logger.warning(
                    "stream_connect_failed(回退上传轨): %s", exc)
                return False
        self._ws = ws
        _ACTIVE += 1
        self._task_id = uuid.uuid4().hex
        try:
            await self._ws.send(json.dumps({
                "header": {"action": "run-task",
                           "task_id": self._task_id,
                           "streaming": "duplex"},
                "payload": {
                    "task_group": "audio", "task": "asr",
                    "function": "recognition",
                    "model": os.environ.get(
                        "DASHSCOPE_ASR_STREAM_MODEL",
                        "qwen-audio-3.0-asr-flash-streaming"),
                    "parameters": params,
                    "input": {}}}))
        except Exception as exc:
            logger.warning("stream_runtask_failed: %s", exc)
            await self.close()
            return False
        self._reader = asyncio.create_task(self._read_loop())
        try:
            await asyncio.wait_for(self._started.wait(), timeout=5)
        except TimeoutError:
            logger.warning("stream_task_start_timeout")
            await self.close()
            return False
        return True

    async def _read_loop(self) -> None:
        """百炼事件泵: partial 透传 H5, 终态置 _final/_failed"""
        try:
            async for msg in self._ws:
                m = json.loads(msg)
                ev = (m.get("header") or {}).get("event")
                if ev == "task-started":
                    # 先补投缓冲再开门(2026-10-06 矩阵实证回归修正):
                    # started.set() 先于 flush 时, feed 一见置位即直通
                    # send, 与 read_loop 内 flush 的 send 并发——
                    # websockets 并发 send 打崩连接(await None 异常,
                    # e2e_wake_matrix 三场景 3/3 复现)。while 网住
                    # 补投期间新缓冲的帧, 循环排空后置位, 零并发。
                    while self._pending:
                        await self._flush_pending()
                    self._started.set()
                elif ev == "result-generated":
                    payload = m.get("payload") or {}
                    sentence = (payload.get("output") or {}
                                ).get("sentence") or {}
                    txt = str(sentence.get("text") or "")
                    if txt:
                        self._last_text = txt
                        await self._send_json(
                            {"type": "partial", "text": txt})
                elif ev == "task-finished":
                    self._final = self._last_text
                    self._done.set()
                    return
                elif ev == "task-failed":
                    self._failed = str(
                        (m.get("header") or {}).get(
                            "error_message") or "task-failed")
                    self._done.set()
                    return
        except Exception as exc:
            if not self._done.is_set():
                self._failed = str(exc)
                self._done.set()

    async def _pacing_wait(self, chunk_bytes: int) -> None:
        """发送节拍(令牌桶): 已发音频时长不得超过 已历时间×倍率
        +起步余量——超速则小睡追平(单次 ≤1s 防长阻塞)"""
        import time as _time
        now = _time.monotonic()
        if self._feed_t0 == 0.0:
            self._feed_t0 = now
        budget_ms = ((now - self._feed_t0) * _PACING_MAX_RATE
                     * 1000.0) + _PACING_BUDGET_MS
        if self._fed_ms > budget_ms:
            debt_ms = self._fed_ms - budget_ms
            await asyncio.sleep(min(1.0, debt_ms
                                    / _PACING_MAX_RATE / 1000.0))
        self._fed_ms += chunk_bytes / 32.0   # 16k16bit mono → ms

    async def feed(self, pcm: bytes) -> None:
        """转发音频二进制帧(16k 16bit mono PCM, 段内专用连接)

        ready(task-started)前缓冲不丢(2026-10-06 唤醒迟缓修复,
        见 __init__ 注记); 2026-10-03 晚高峰回归加固: 发送失败
        (1007 断连/超时)时置 _failed 并拆除连接——原先只 warning
        吞掉, 段中死连接要拖到 finish 的 8s done 超时才暴露, H5
        回退整段轨的 error 事件晚到; 快速置败让 finish 立即走
        fallback。

        XZ-B-05: 送上游前先过 _audio_reject_reason(单帧上限/
        16bit 对齐/容器头探测/总时长上限), 命中即段内置败——
        原先任意二进制直送, 上游识别全空 → 用户重试 → 重复计费。
        """
        if self._ws is None:
            return
        if not pcm:
            return
        if self._done.is_set():
            return
        if time.monotonic() - self._t0 > _round_budget_sec():
            # XZ-B-09: 轮次整体超预算——即便还在出 partial 也不再
            # 续命, 段内置败交回整段上传轨, 并发名额可立即回收
            self._fail_audio("round_timeout")
            return
        reason = self._audio_reject_reason(pcm)
        if reason:
            self._fail_audio(reason)
            return
        if not self._started.is_set():
            # 缓冲保护: 超限丢最旧(段生命周期内常态 <64KB)
            self._pending.append(pcm)
            if sum(len(b) for b in self._pending) > 512 * 1024:
                self._pending.pop(0)
            return
        try:
            await self._pacing_wait(len(pcm))    # 直通路径同节拍
            await self._ws.send(pcm)
        except Exception as exc:
            logger.warning("stream_feed_failed: %s", exc)
            if not self._done.is_set():
                self._failed = str(exc)
                self._done.set()

    def _fail_audio(self, reason: str) -> None:
        """音频不合约定 → 段内置败(finish 立即走 fallback 整段轨)"""
        logger.warning("stream_audio_rejected: %s", reason)
        if not self._done.is_set():
            self._failed = reason
            self._done.set()

    def _audio_reject_reason(self, pcm: bytes) -> str:
        """音频帧校验: 返回空串=放行, 非空=拒绝原因

        顺序(先廉价后累计, 首块探测只做一次):
          ① 单帧上限(默认 64KB ≫ 正常 200ms=6.4KB)
          ② 16bit 对齐(奇数长度必为错位数据)
          ③ 首块容器/图片头(客户端发了整段文件而非裸 PCM)
          ④ 整段时长上限(默认 60s)
        """
        if len(pcm) > _frame_max_bytes():
            return f"frame_too_large:{len(pcm)}"
        if len(pcm) % 2:
            return f"not_16bit_aligned:{len(pcm)}"
        if not self._probed:
            self._probed = True
            if pcm.startswith(_CONTAINER_MAGIC):
                return "container_not_pcm"
        self._total_ms += len(pcm) / _BYTES_PER_MS
        if self._total_ms > _max_audio_ms():
            return f"audio_too_long:{int(self._total_ms)}ms"
        return ""

    async def _flush_pending(self) -> None:
        """task-started 后补投 ready 前缓冲的音频(唤醒词前部)

        v63 历史教训对齐(2026-10-07 实证回归): 客户端攒帧曾因
        「ready 后一次性涌入, 百炼收帧速率 N 倍实时, 时间轴崩识
        别全空」被回退(11:46 时间戳级实证)——本类 pending 一次性
        send 与其同型: 面板重开窗期(getUserMedia 1~3s)积压 1~3s
        音频, flush 突发 → 百炼崩 → final=None(07:35 实测 10/14
        段空)。改为分块限速回放: 100ms 块 + 50ms 间隔 ≈2x 实时
        (网络抖动天然量级, 远低于崩溃阈值), 积压 2s 约 1s 追平。
        """
        if not self._pending:
            return
        buf = b"".join(self._pending)
        self._pending = []
        for i in range(0, len(buf), _FLUSH_CHUNK):
            try:
                await self._pacing_wait(min(_FLUSH_CHUNK, len(buf) - i))
                await self._ws.send(buf[i:i + _FLUSH_CHUNK])
            except Exception as exc:
                logger.warning("stream_flush_failed: %s", exc)
                if not self._done.is_set():
                    self._failed = str(exc)
                    self._done.set()
                return

    async def finish(self, timeout: float = 8) -> str | None:
        """finish-task → 等终态, 返回最终文本(失败/空返回 None)

        XZ-B-09: 等待时长按剩余轮次预算收敛——取
        min(局部超时, 预算余量), 余量耗尽立即走超时路径,
        不再单靠 8s 局部值绕过整体预算。

        XZ-A-01: 超时/上游未回终态时回退最后一次 partial
        (_last_text)。原实现只认 task-finished 后的 _final,
        没等到就返回 None → H5 判定空转写并整段重传(双计费
        且体验倒退)。音频校验失败/上游显式失败(_failed)仍
        返回 None, 保留明确的"回退整段轨"语义。
        """
        if self._ws is None or not self._started.is_set():
            return None
        remaining = _round_budget_sec() - (time.monotonic() - self._t0)
        wait = max(0.0, min(float(timeout), remaining))
        finished = False
        try:
            await self._ws.send(json.dumps({
                "header": {"action": "finish-task",
                           "task_id": self._task_id,
                           "streaming": "duplex"},
                "payload": {"input": {}}}))
            await asyncio.wait_for(self._done.wait(), wait)
            finished = True
        except Exception as exc:
            logger.warning("stream_finish_failed: %s", exc)
        if self._failed:
            return None
        text = ((self._final or "").strip()
                or (self._last_text or "").strip())
        if text and not finished:
            logger.info("stream_finish_partial_fallback len=%d",
                        len(text))
        return text or None

    async def close(self) -> None:
        """释放资源(幂等; V4.4 连接=task 生命周期, 段末即拆)"""
        import contextlib

        global _ACTIVE
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
            self._reader = None
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None
            _ACTIVE = max(0, _ACTIVE - 1)
            # V5 段尾预建下一条(armed 态 TLS 提前握手,
            # 下一段 arm 探活直用)
            asyncio.create_task(_prearm())
