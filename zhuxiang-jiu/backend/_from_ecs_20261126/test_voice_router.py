"""V12 语音升级回归(M1 路由 / M2 缓存键 / M3 分句拼接 / M4 换音色降级)

纯离线: 不发任何网络请求(provider 门控/降级链用 monkeypatch)。
运行: cwd=backend, python -m pytest test_voice_router.py -q
"""
import io
import wave

import pytest

from services import voice_router as vr
from services.joyvoice_service import tts_cache_key
from services.llm_client import (
    _concat_wav_parts,
    _split_tts_sentences,
    normalize_tts_text,
    provider_client,
)

_ENV_KEYS = (
    "VOICE_TTS_ENGINE", "VOICE_LOCAL_TTS_URL", "VOICE_LOCAL_ASR_URL",
    "VOICE_LOCAL_TTS_MODEL", "VOICE_LOCAL_ASR_MODEL", "VOICE_ASR_ENGINE",
    "DASHSCOPE_API_KEY", "DASHSCOPE_TTS_MODEL", "DASHSCOPE_TTS_VOICE",
    "LLM_API_KEY", "TTS_MODEL", "ASR_PROVIDER",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


def _configure_all(monkeypatch):
    monkeypatch.setenv("VOICE_LOCAL_TTS_URL", "http://127.0.0.1:8301")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
    monkeypatch.setenv("LLM_API_KEY", "test-key")


def _wav(nframes: int, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * nframes)
    return buf.getvalue()


# ---------------- M1: 主引擎选择与降级链 ----------------

def test_default_engine_zhipu(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "k")
    assert vr.tts_engine() == "zhipu"
    assert vr.tts_chain() == ["zhipu"]


def test_invalid_engine_falls_back_zhipu(monkeypatch):
    monkeypatch.setenv("VOICE_TTS_ENGINE", "bogus")
    monkeypatch.setenv("LLM_API_KEY", "k")
    assert vr.tts_engine() == "zhipu"


def test_chain_local_primary(monkeypatch):
    _configure_all(monkeypatch)
    monkeypatch.setenv("VOICE_TTS_ENGINE", "local")
    assert vr.tts_chain() == ["local", "aliyun", "zhipu"]


def test_chain_aliyun_primary(monkeypatch):
    _configure_all(monkeypatch)
    monkeypatch.setenv("VOICE_TTS_ENGINE", "aliyun")
    assert vr.tts_chain() == ["aliyun", "local", "zhipu"]


def test_chain_filters_unconfigured(monkeypatch):
    monkeypatch.setenv("VOICE_TTS_ENGINE", "local")
    monkeypatch.setenv("LLM_API_KEY", "k")
    assert vr.tts_chain() == ["zhipu"]


def test_chain_no_duplicate(monkeypatch):
    _configure_all(monkeypatch)
    chain = vr.tts_chain()
    assert chain == ["zhipu", "local", "aliyun"]
    assert len(chain) == len(set(chain))


def test_providers_unconfigured_fail_soft():
    assert vr.local_tts("你好") is None
    assert vr.aliyun_tts("你好") is None
    assert vr._zhipu_tts("你好") is None
    assert vr.local_asr("no_such_file.wav") is None


def test_synthesize_empty_text():
    assert vr.synthesize("") is None


def test_synthesize_fallback_to_last(monkeypatch):
    _configure_all(monkeypatch)
    monkeypatch.setenv("VOICE_TTS_ENGINE", "local")
    fake = _wav(100)
    calls = []
    monkeypatch.setitem(vr._TTS_DISPATCH, "local",
                        lambda t, s, v: calls.append("local"))
    monkeypatch.setitem(vr._TTS_DISPATCH, "aliyun",
                        lambda t, s, v: calls.append("aliyun"))
    monkeypatch.setitem(vr._TTS_DISPATCH, "zhipu",
                        lambda t, s, v: fake)
    assert vr.synthesize("你好") == fake
    assert calls == ["local", "aliyun"]


def test_synthesize_first_success_stops(monkeypatch):
    _configure_all(monkeypatch)
    monkeypatch.setenv("VOICE_TTS_ENGINE", "local")
    fake = _wav(100)

    def _never(t, s, v):
        raise AssertionError("降级链不应继续")

    monkeypatch.setitem(vr._TTS_DISPATCH, "local",
                        lambda t, s, v: fake)
    monkeypatch.setitem(vr._TTS_DISPATCH, "aliyun", _never)
    monkeypatch.setitem(vr._TTS_DISPATCH, "zhipu", _never)
    assert vr.synthesize("你好") == fake


def test_synthesize_all_fail_none(monkeypatch):
    _configure_all(monkeypatch)
    for eng in ("local", "aliyun", "zhipu"):
        monkeypatch.setitem(vr._TTS_DISPATCH, eng,
                            lambda t, s, v: None)
    assert vr.synthesize("你好") is None


# ---------------- M1: ASR 本地轨接线 ----------------

def test_transcribe_local_track(monkeypatch):
    monkeypatch.setenv("VOICE_ASR_ENGINE", "local")
    monkeypatch.setenv("VOICE_LOCAL_ASR_URL", "http://127.0.0.1:8302")
    monkeypatch.setattr(vr, "local_asr", lambda p: "本地转写")
    assert provider_client.transcribe("any.wav") == "本地转写"


def test_transcribe_local_fail_falls_back(monkeypatch):
    monkeypatch.setenv("VOICE_ASR_ENGINE", "local")
    monkeypatch.setenv("VOICE_LOCAL_ASR_URL", "http://127.0.0.1:8302")
    monkeypatch.setattr(vr, "local_asr", lambda p: None)
    monkeypatch.setattr(provider_client, "_transcribe_zhipu",
                        lambda p: "云端兜底")
    assert provider_client.transcribe("any.wav") == "云端兜底"


# ---------------- M2: 缓存键引擎维度 ----------------

def test_cache_dims_follows_env(monkeypatch):
    assert vr.cache_dims() == "zhipu|cogtts"
    monkeypatch.setenv("TTS_MODEL", "cogtts-x")
    assert vr.cache_dims() == "zhipu|cogtts-x"
    monkeypatch.setenv("VOICE_TTS_ENGINE", "aliyun")
    assert vr.cache_dims() == "aliyun|qwen-tts"


def test_cache_key_engine_isolation(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "k")
    k1 = tts_cache_key("你好", "tongtong", 1.0)
    assert k1.startswith("xiaozhu:tts:mp3:")
    assert tts_cache_key("你好", "tongtong", 1.0) == k1
    monkeypatch.setenv("VOICE_TTS_ENGINE", "aliyun")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "k")
    k2 = tts_cache_key("你好", "tongtong", 1.0)
    assert k2 != k1


def test_cache_key_full_text(monkeypatch):
    """M2: 全文入哈希(不再 [:200] 截断)——不同全文必不同键"""
    monkeypatch.setenv("LLM_API_KEY", "k")
    t = "字" * 300
    k_full = tts_cache_key(t, "tongtong", 1.0)
    assert k_full == tts_cache_key(t, "tongtong", 1.0)
    assert k_full != tts_cache_key(t[:200], "tongtong", 1.0)


# ---------------- M3: 分句与 WAV 拼接 ----------------

def test_split_short_text_single_part():
    assert _split_tts_sentences("你好。") == ["你好。"]


def test_split_join_invariant_and_limit():
    t = "这是一段测试文本，用来验证分句逻辑。" * 8
    parts = _split_tts_sentences(t)
    assert len(parts) > 1
    assert all(len(p) <= 60 for p in parts)
    assert "".join(parts) == t


def test_split_no_punct_hard_cut():
    t = "字" * 150
    parts = _split_tts_sentences(t)
    assert all(len(p) <= 60 for p in parts)
    assert "".join(parts) == t


def test_split_secondary_comma():
    t = "啊，" * 40 + "。"
    parts = _split_tts_sentences(t)
    assert all(len(p) <= 60 for p in parts)
    assert "".join(parts) == t


def test_concat_wav_ok():
    joined = _concat_wav_parts([_wav(100), _wav(200)])
    assert joined is not None
    with wave.open(io.BytesIO(joined), "rb") as w:
        assert w.getnframes() == 300
        assert w.getframerate() == 16000


def test_concat_wav_format_mismatch_none():
    assert _concat_wav_parts([_wav(100), _wav(100, rate=24000)]) is None


def test_concat_wav_garbage_none():
    assert _concat_wav_parts([b"not-a-wav"]) is None


def test_normalize_idempotent_and_cap():
    out = normalize_tts_text("好" * 300)
    assert len(out) <= 200
    assert out.endswith("（内容较长，已省略）")
    assert normalize_tts_text(out) == out
    assert normalize_tts_text("¥398") == "元398"


def test_router_normalize_no_truncate():
    """路由口径(voice_router.normalize_tts_text)不截断, 货币展开保留"""
    assert vr.normalize_tts_text("好" * 300) == "好" * 300
    assert vr.normalize_tts_text("¥398") == "元398"


# ---------------- M3/M4: synthesize 分段拼接与换音色降级 ----------------

def test_voice_variants():
    assert vr._voice_variants("tongtong") == ["tongtong", None]
    assert vr._voice_variants(None) == [None]


def test_synthesize_voice_retry_to_default(monkeypatch):
    """M4 一级降级: 指定音色失败 → 引擎默认音色重试(不换引擎)"""
    _configure_all(monkeypatch)
    monkeypatch.setenv("VOICE_TTS_ENGINE", "local")
    fake = _wav(100)
    calls = []

    def _render(t, s, v):
        calls.append(v)
        return fake if v is None else None

    monkeypatch.setitem(vr._TTS_DISPATCH, "local", _render)
    out = vr.synthesize("你好", voice="tongtong")
    assert out == fake
    assert calls == ["tongtong", None]


def test_synthesize_multi_segment_concat(monkeypatch):
    """M3: >60 字全文分句渲染后拼接(帧数 = 各段之和)"""
    _configure_all(monkeypatch)
    monkeypatch.setenv("VOICE_TTS_ENGINE", "local")
    fake = _wav(100)
    monkeypatch.setitem(vr._TTS_DISPATCH, "local",
                        lambda t, s, v: fake)
    out = vr.synthesize("好。" * 40)   # 80 字 → 2 段(60+20)
    assert out is not None
    with wave.open(io.BytesIO(out), "rb") as w:
        assert w.getnframes() == 200
        assert w.getframerate() == 16000


def test_synthesize_multiseg_engine_out(monkeypatch):
    """M4: 任一段失败 → 本引擎出局换下一引擎(逐段尝试)"""
    _configure_all(monkeypatch)
    monkeypatch.setenv("VOICE_TTS_ENGINE", "local")
    fake = _wav(100)
    local_calls = []

    def _local(t, s, v):
        local_calls.append(t)
        return None

    monkeypatch.setitem(vr._TTS_DISPATCH, "local", _local)
    monkeypatch.setitem(vr._TTS_DISPATCH, "aliyun",
                        lambda t, s, v: None)
    monkeypatch.setitem(vr._TTS_DISPATCH, "zhipu",
                        lambda t, s, v: fake)
    out = vr.synthesize("好。" * 40)
    assert len(local_calls) == 1      # 首段失败即出局(不再试后段)
    assert out is not None
    with wave.open(io.BytesIO(out), "rb") as w:
        assert w.getnframes() == 200


def test_synthesize_mp3_wav_fallback(monkeypatch):
    """MP3 转换失败回退返回 wav(bytes, 不置 None)"""
    _configure_all(monkeypatch)
    fake = _wav(100)
    monkeypatch.setitem(vr._TTS_DISPATCH, "zhipu",
                        lambda t, s, v: fake)
    import services.llm_client as llm
    monkeypatch.setattr(llm, "_wav_to_mp3", lambda w: None)
    assert vr.synthesize_mp3("你好") == fake
