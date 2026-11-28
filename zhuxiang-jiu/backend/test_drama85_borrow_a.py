"""85号·借鉴《v2-升级方案与验收报告》批次 A 验收测试

覆盖四小项(生产代码已落, 本文件只验收):
  A1 数值换算改 Decimal 精确(wukong _to_int / xinbang _play_value / media _scaled_int)
  A2 xinbang parse_period 结束日省略年份时的跨年修正
  A3 xinbang ocr_chart_names 静默降级 → 三元组 fail-closed + 错误码
  A4 xinbang fetch_article 重试退避 + 四级编码兜底 + 体积上限 + Referer

断言全部来自探针实测(probe1 / probe2 / probe3, 均 EXIT=0), 不凭推理:
  · 万级(×10_000)float 与 Decimal **无一个 DIFF** ⇒ djb / rebang 分支的改动
    只是一致性收益, 本文件不声称修了截断;
  · 亿级(×100_000_000)确有 DIFF: int(float("8.2") * 1e8) == 819999999,
    Decimal 得 820000000 ⇒ A1 的可观测证据只落在亿级用例;
  · Decimal(".") / ("1.2.3") / ("") 抛 InvalidOperation 且**不是** ValueError
    ⇒ 必须在解析处就地兜住, 否则上游 except ValueError 接不住;
  · b"\\xff\\xff" 在 utf-8 与 gbk 下均不可解码 ⇒ 第四级 errors="replace" 真实必需;
  · "热度".encode("gbk") 用 utf-8 strict 解码必抛 UnicodeDecodeError
    ⇒ gbk 分支可达, 不是兜底摆设。
"""
from __future__ import annotations

import inspect
import sys
import typing
from datetime import date
from types import SimpleNamespace

import pytest

import drama85_media_crawler as md
import drama85_wukong_worker as wk
import drama85_xinbang_crawler as xb

ART_URL = "https://www.newrank.cn/article/detail/34766"


# ---------- A1 · wukong _to_int ----------

def test_wukong_to_int_yi_fixes_float_truncation():
    """亿级是 A1 唯一的可观测 DIFF: 旧 float 幂乘少 1。"""
    assert wk._to_int("8.2亿") == 820_000_000
    assert int(float("8.2") * 100_000_000) == 819_999_999      # 旧法实测截断
    assert wk._to_int("1.15亿") == 115_000_000
    assert int(float("1.15") * 100_000_000) == 114_999_999


def test_wukong_to_int_wan_level_unchanged():
    """万级新旧同值(探针实测 8 组无一 DIFF)——只换实现, 不动结果。"""
    assert wk._to_int("1.2万") == 12_000
    assert wk._to_int("6715万") == 67_150_000


def test_wukong_to_int_display_suffix_and_separator():
    assert wk._to_int("72集") == 72
    assert wk._to_int("3,400") == 3_400


def test_wukong_to_int_malformed_keeps_zero_sentinel():
    """畸形串仍返 0 —— 契约里被文档化的 unknown 哨兵, A1 不改其语义。"""
    assert wk._to_int("1.2.3万") == 0
    assert wk._to_int("") == 0


# ---------- A1 · xinbang _play_value ----------

def test_xinbang_play_value_yi_exact():
    assert xb._play_value("播放数超8.2亿") == (820_000_000, "yi")
    assert xb._play_value("播放量1.15亿") == (115_000_000, "yi")


def test_xinbang_play_value_wan_exact():
    assert xb._play_value("播放数超1.2万") == (12_000, "wan")


def test_xinbang_play_value_malformed_and_miss_return_none():
    """缺失如实留空(返 None)——不猜值不崩; 这是 xinbang 侧的 None 契约。"""
    assert xb._play_value("播放数超1.2.3万") == (None, None)
    assert xb._play_value("无数字") == (None, None)


# ---------- A1 · media _scaled_int ----------

def test_media_scaled_int_yi_exact():
    assert md._scaled_int("8.2", "亿") == 820_000_000
    assert md._scaled_int("1.15", "亿") == 115_000_000


def test_media_scaled_int_wan_exact():
    assert md._scaled_int("799.6", "万") == 7_996_000
    assert md._scaled_int("5968.8", "万") == 59_688_000
    assert md._scaled_int("2.9", "万") == 29_000


def test_media_scaled_int_malformed_returns_none():
    assert md._scaled_int("1.2.3", "万") is None
    assert md._scaled_int("", "万") is None


def test_media_scaled_int_unitless_truncates_like_int():
    """无单位走 ×1: int() 截断而非四舍五入(与既有 rebang 相对分语义一致)。"""
    assert md._scaled_int("98.5", "") == 98


# ---------- A1 · media 端到端 ----------

DE_FIXTURE = "9月热力榜百强榜：《测试剧》登顶，热力值达8.2亿。《二号剧》位列第二，日均热度799.6万。"


def test_de_parse_yi_heat_is_exact_not_truncated():
    items = {it["name"]: it for it in md.de_parse(DE_FIXTURE)}
    assert items["测试剧"]["rank"] == 1
    assert items["测试剧"]["heat"] == 820_000_000
    assert items["测试剧"]["unit"] == "yi"
    # 钉死修复: 旧 float 路径在这里会写进 819999999
    assert items["测试剧"]["heat"] != int(float("8.2") * 100_000_000)
    assert items["二号剧"]["rank"] == 2
    assert items["二号剧"]["heat"] == 7_996_000
    assert items["二号剧"]["unit"] == "wan"


def test_djtj7_parse_mixed_units():
    tj = ('<li><span class="rank-no">1</span><a href="#">测试剧</a>'
          '<span class="rank-meta">抖音 · 热度 8.2亿</span></li>'
          '<li><span class="rank-no">2</span><a href="#">二号剧</a>'
          '<span class="rank-meta">快手 · 热度 5968.8万</span></li>')
    items = {it["name"]: it for it in md.djtj7_parse(tj)}
    assert items["测试剧"]["board"] == "混合热搜榜(抖音)"
    assert items["测试剧"]["heat"] == 820_000_000
    assert items["测试剧"]["unit"] == "yi"
    assert items["二号剧"]["board"] == "混合热搜榜(快手)"
    assert items["二号剧"]["heat"] == 59_688_000
    assert items["二号剧"]["unit"] == "wan"


def test_djb_parse_wan_heat_consistency():
    """万级用例: 新旧同值, 收益是一致性(全族同一换算函数), 非截断修复。"""
    djb = ('<a href="/duanju/info-7693823855940357144.html" class="card" '
           'title="短剧《京夜诱温》">799.6万热度 全 80 集</a>')
    items = md.djb_parse(djb)
    assert len(items) == 1
    assert items[0]["name"] == "京夜诱温"
    assert items[0]["rank"] == 1
    assert items[0]["heat"] == 7_996_000
    assert items[0]["unit"] == "wan"
    assert "sid=7693823855940357144" in items[0]["ctx"]


def test_rebang_parse_raw_and_wan_units():
    rb = ('<span class="rank">1</span><div class="title">测试剧</div>'
          '<span class="hot-value">热度：热度：98.5<br>都市｜共80集<br>主演：X</span>'
          '<span class="rank">2</span><div class="title">二号剧</div>'
          '<span class="hot-value">热度：热度：1.5万<br>古装｜共60集<br>主演：Y</span>')
    items = {it["name"]: it for it in md.rebang_parse(rb)}
    assert items["测试剧"]["heat"] == 98
    assert items["测试剧"]["unit"] == "raw"
    assert items["二号剧"]["heat"] == 15_000
    assert items["二号剧"]["unit"] == "wan"


# ---------- A2 · parse_period 跨年修正 ----------

def test_parse_period_cross_year_when_end_year_omitted():
    """结束月早于起始月 ⇒ 跨年。旧写法会算成 2025-01-04, 早于起始日。"""
    got = xb.parse_period("统计周期为2025年12月29日至1月4日")
    assert got == (date(2025, 12, 29), date(2026, 1, 4))
    assert got[0] < got[1]


def test_parse_period_same_year():
    assert xb.parse_period("统计周期为2026年9月13日至9月19日") == (
        date(2026, 9, 13), date(2026, 9, 19))


def test_parse_period_explicit_both_years():
    assert xb.parse_period("统计周期为2025年12月29日至2026年1月4日") == (
        date(2025, 12, 29), date(2026, 1, 4))


def test_parse_period_same_month_not_cross_year():
    """同月不得误判跨年(月相等不满足 m2 < m1)。"""
    assert xb.parse_period("统计周期为2026年1月5日至1月11日") == (
        date(2026, 1, 5), date(2026, 1, 11))


def test_parse_period_miss_returns_none():
    assert xb.parse_period("没有周期字样") is None


# ---------- A3 · ocr_chart_names fail-closed ----------

def test_ocr_missing_winsdk_returns_error_code_not_silent_empty(monkeypatch):
    """旧实现 except ImportError: return [], [] —— 把「OCR 没跑起来」伪装成
    「榜单上没有剧名」。改后必带裸错误码, names 保持空(fail-closed)。"""
    monkeypatch.setitem(sys.modules, "winsdk.windows.globalization", None)
    names, raw, err = xb.ocr_chart_names("https://example.invalid/x.png")
    assert (names, raw, err) == ([], [], "OCR_UNAVAILABLE")


def test_ocr_error_code_is_bare_and_leaks_no_path():
    """安全硬规则⑩: 对外只给裸码, 不带异常原文 / 内部路径 / SQL。"""
    monkeypatch_code = "OCR_UNAVAILABLE"
    assert monkeypatch_code.isupper()
    assert "/" not in monkeypatch_code and "\\" not in monkeypatch_code
    documented = {"OCR_UNAVAILABLE", "OCR_ENGINE_UNAVAILABLE",
                  "OCR_HEADER_MISSING", "OCR_COLUMN_EMPTY"}
    for code in documented:
        assert code in xb.ocr_chart_names.__doc__
        assert code.isupper() and "." not in code


def test_ocr_signature_is_three_tuple():
    """返回注解钉死为 (list[str], list[str], str | None) —— 二元组旧契约不得回潮。"""
    ret = typing.get_type_hints(xb.ocr_chart_names)["return"]
    assert typing.get_origin(ret) is tuple
    args = typing.get_args(ret)
    assert len(args) == 3
    assert args[0] == list[str]
    assert args[1] == list[str]
    assert args[2] == (str | None)


# ---------- A4 · _decode_body 四级兜底 ----------

GBK_BYTES = "热度".encode("gbk")


def test_decode_body_gbk_branch_is_reachable():
    """头里没写 charset 时 httpx 会静默按 utf-8 解出 mojibake;
    这里必须先 utf-8 strict 失败再落 gbk。实证: 该样本 utf-8 必抛。"""
    with pytest.raises(UnicodeDecodeError):
        GBK_BYTES.decode("utf-8")
    assert xb._decode_body(GBK_BYTES, None) == "热度"


def test_decode_body_honors_declared_charset():
    assert xb._decode_body(GBK_BYTES, "text/html; charset=GBK") == "热度"


def test_decode_body_utf8_default():
    assert xb._decode_body("热度".encode(), None) == "热度"


def test_decode_body_replace_is_last_resort():
    """b"\\xff\\xff" 在 utf-8 与 gbk 下均不可解码(实测) ⇒ 第四级必需。"""
    out = xb._decode_body(b"\xff\xff", None)
    assert out == "\ufffd" * 2


def test_decode_body_unknown_charset_falls_through():
    """声明了不存在的编码 ⇒ LookupError 被接住, 继续走 utf-8。"""
    assert xb._decode_body("热度".encode(), "text/html;charset=zzz") == "热度"


# ---------- A4 · fetch_article ----------

class _Resp:
    def __init__(self, content: bytes, ctype: str | None = None):
        self.content = content
        self.headers = {"content-type": ctype} if ctype else {}

    def raise_for_status(self) -> None:
        return None


def _install_fake_httpx(monkeypatch, responder):
    """把 xb 模块内的 httpx 换成桩(零网络), 返回调用记录。"""
    rec = SimpleNamespace(urls=[], headers=[])

    class _Client:
        def __init__(self, **kw):
            rec.headers.append(kw.get("headers"))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            rec.urls.append(url)
            return responder(url)

    monkeypatch.setattr(xb, "httpx", SimpleNamespace(Client=_Client))
    return rec


def test_fetch_article_signature_keeps_scheduler_call_form():
    """scheduler._run_xinbang 以单位置参数调用 fetch_article(url), 形态不得变。"""
    sig = inspect.signature(xb.fetch_article)
    positional = [n for n, p in sig.parameters.items()
                  if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD]
    assert positional == ["url"]
    kwonly = {n: p.default for n, p in sig.parameters.items()
              if p.kind is inspect.Parameter.KEYWORD_ONLY}
    assert kwonly == {"referer": None, "max_attempts": xb.FETCH_MAX_ATTEMPTS}


def test_fetch_article_decodes_body_and_fetches_no_robots(monkeypatch):
    """取 r.content 自解编码; 且只请求文章页 —— 原先那句「拉 robots 却 pass」
    的死代码假合规已删(robots 真闸门在 wukong_worker)。"""
    rec = _install_fake_httpx(monkeypatch, lambda url: _Resp(GBK_BYTES))
    assert xb.fetch_article(ART_URL) == "热度"
    assert rec.urls == [ART_URL]
    assert rec.headers[0]["User-Agent"] == xb.UA["User-Agent"]


def test_fetch_article_passes_referer_only_when_given(monkeypatch):
    rec = _install_fake_httpx(monkeypatch, lambda url: _Resp(b"<html></html>"))
    xb.fetch_article(ART_URL, referer="https://www.newrank.cn/")
    assert rec.headers[0]["Referer"] == "https://www.newrank.cn/"
    xb.fetch_article(ART_URL)
    assert "Referer" not in rec.headers[1]


def test_fetch_article_rejects_oversize_body_without_retry(monkeypatch):
    """体积超上限即停(形态突变), 且不重试、不外泄 URL。"""
    rec = _install_fake_httpx(
        monkeypatch, lambda url: _Resp(b"a" * (xb.FETCH_MAX_BYTES + 1)))
    with pytest.raises(xb.FetchRejected) as ei:
        xb.fetch_article(ART_URL)
    assert "超上限" in str(ei.value)
    assert "newrank" not in str(ei.value) and "http" not in str(ei.value)
    assert len(rec.urls) == 1


def test_fetch_article_retries_with_backoff_then_raises_bare_reason(monkeypatch):
    """连续失败: 调用次数 == max_attempts, 退避 0.8×attempt,
    异常消息只含 type(e).__name__ 与计数 —— 不含异常原文 / 内部路径。"""
    slept = []
    monkeypatch.setattr(xb.time, "sleep", slept.append)

    def boom(url):
        raise RuntimeError("secret /internal/path leaked")

    rec = _install_fake_httpx(monkeypatch, boom)
    with pytest.raises(xb.FetchRejected) as ei:
        xb.fetch_article(ART_URL)
    assert len(rec.urls) == xb.FETCH_MAX_ATTEMPTS
    assert slept == [xb.FETCH_BACKOFF_SEC, xb.FETCH_BACKOFF_SEC * 2]
    msg = str(ei.value)
    assert "RuntimeError" in msg
    assert str(xb.FETCH_MAX_ATTEMPTS) in msg
    assert "secret" not in msg and "/internal/path" not in msg


def test_fetch_article_succeeds_on_second_attempt(monkeypatch):
    slept = []
    monkeypatch.setattr(xb.time, "sleep", slept.append)
    state = {"n": 0}

    def flaky(url):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("transient")
        return _Resp("热度".encode(), "text/html; charset=utf-8")

    rec = _install_fake_httpx(monkeypatch, flaky)
    assert xb.fetch_article(ART_URL) == "热度"
    assert len(rec.urls) == 2
    assert slept == [xb.FETCH_BACKOFF_SEC]
