"""85号·借鉴《v2-升级方案与验收报告》批次 A 跨层传导验收(门禁③)

为什么需要它(test_drama85_borrow_a.py 覆盖不到的部分)
------------------------------------------------------------------
    34 条 pytest 各把一个函数钉死: `_decode_body` 出正确文本、`_play_value` 出精确
    整数、`parse_period` 跨年修正、`ocr_chart_names` 返裸码。但**函数之间的传导**没有
    任何一处被验证过 —— 而批次 A 四项恰好全在链路上:

      A4 解码 → A1 解析    GBK 页若解成 mojibake, 「播放数超8.2亿」变乱码,
                           `_play_value` 的正则**静默不匹配**, plays=None 入库。
                           两个函数各自单测全绿, 链路上却把数据丢了。
      A4 解码 → A2 周期    同一条正文里, 解码错 ⇒ `parse_period` 也搜不到「统计周期为」。
      A4 重试 → A1 解析    第 1 次抛错、第 2 次成功时, 拿到的正文能否照常解析出条目。
      A3 错误码 → persist  ocr_chart_names 返了裸码, 若 persist 不接不住就等于没改。

    本脚本进程内跑真链路(零网络、零 DB), 只断言跨层不变量。

三阶段
------------------------------------------------------------------
    A 编码→解析真链路   GBK 字节(头里**不声明** charset, 复刻 httpx 静默 mojibake 的
                        现场) → `_decode_body` → `parse_text_entries` / `parse_period`。
                        并用「故意喂 mojibake」的反向用例证明解码不是装饰: 同一段正文
                        解错 ⇒ 条目数归零、周期丢失。
    B 重试→解析真链路   桩件第 1 次抛 RuntimeError、第 2 次返 GBK 字节 ⇒ fetch_article
                        退避后成功, 且**返回的正文照样解析出精确播放量**。
    C media 一文三榜    真实形态样本 → `de_parse`, 验亿级精确(A1) 与三榜 rank_type
                        分段归属不串档(既有纪律) 同时成立。

刻意不做的事
------------------------------------------------------------------
    · 不碰真库: `verify()` / `persist()` 都走 `get_session()` → MySQL(实测本机
      127.0.0.1:3306 WinError 10061 拒绝连接), 故 crawler 自带的 `--verify`
      在本机**不可达**。A3 的 persist 接线改为静态源码核对(见 D), 并诚实标注
      它不是运行时断言。
    · 不碰网络: 全部桩件替身。真链路的价值在字段传导, 不在真抓到页面。
    · 不断言 OCR 真识别出剧名: 那取决于本机 winsdk 中文语言包。D 阶段改为钉
      「模块缺失时返裸码而非空列表」这条 fail-closed 不变量。

门禁口径: 全过 ⇒ 打印 `RESULT=PASS` 并退出 0; 任一断言失败 ⇒ `RESULT=FAIL` + 退出 1。
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import drama85_media_crawler as md
import drama85_xinbang_crawler as xb

CHECKS: list[tuple[str, bool, str]] = []

# 与关键句无关的填充文本: 必须 > 220 字, 才能让 parse_text_entries 的
# `.{0,220}` 后缀窗口不越过它去吞掉下一条(否则两句会被合并成一次匹配)。
FILLER = "数据说明本榜单由第三方公开文章页采集而来只用于题材研究不含任何付费区内容" * 8

SSR_BODY = (
    "<div class=\"content\">"
    "<p>统计周期为2025年12月29日至1月4日</p>"
    "<p>《测试剧》位列本期短剧周榜第一，抖音播放数超8.2亿，由抖音账号“测试号”发布。</p>"
    f"<p>{FILLER}</p>"
    "<p>《二号剧》位列本期短剧周榜第二，抖音播放数超1.15亿，由抖音账号“二号号”发布。</p>"
    "</div>"
)

GBK_BYTES = SSR_BODY.encode("gbk")
ART_URL = "https://www.newrank.cn/article/detail/34766"


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" :: {detail}" if detail else ""))


# ---------- 桩件: 零网络 httpx ----------

class _Resp:
    def __init__(self, content: bytes, ctype: str | None = None) -> None:
        self.content = content
        self.headers = {"content-type": ctype} if ctype else {}

    def raise_for_status(self) -> None:
        return None


class _FakeHttpx:
    """替身 httpx: 可按次编排响应, 记录请求头以验 Referer 透传。"""

    def __init__(self, plan: list) -> None:
        self.plan = list(plan)
        self.seen_headers: list[dict | None] = []
        self.calls = 0

    def Client(self, **kw):        # 大写方法名: 复刻 httpx.Client 的调用形态
        # 头在 Client(...) 这一层就定死了(生产代码不往内层再传), 故在此记账
        self.seen_headers.append(kw.get("headers"))
        outer = self

        class _C:
            def __enter__(self):
                return self

            def __exit__(self, *exc) -> bool:
                return False

            def get(self, url):
                outer.calls += 1
                step = outer.plan.pop(0)
                if isinstance(step, Exception):
                    raise step
                return step

        return _C()


def _swap_httpx(fake: _FakeHttpx):
    real = xb.httpx
    xb.httpx = fake
    return real


# ---------- 阶段 A: 编码 → 解析真链路 ----------

def stage_a() -> None:
    print("[A] 编码→解析真链路(头里不声明 charset)")

    # 头里只有 text/html, 没有 charset —— 这正是 httpx 会静默按 utf-8 解出
    # mojibake 的现场。旧实现直接 return r.text, 拿到的是乱码。
    page = xb._decode_body(GBK_BYTES, "text/html")
    check("A1 GBK 正文解出真中文而非 mojibake", "统计周期为" in page and "测试剧" in page)

    entries = xb.parse_text_entries(page)
    by_rank = {e["rank"]: e for e in entries}
    check("A2 真链路解析出两条详评条目", len(entries) == 2, f"实得 {len(entries)}")
    check("A3 A4解码→A1解析 传导: 第一名播放量精确 8.2 亿",
          by_rank.get(1, {}).get("plays") == 820_000_000,
          f"实得 {by_rank.get(1, {}).get('plays')}")
    check("A4 亿级第二例 1.15 亿精确(旧 float 法得 114999999)",
          by_rank.get(2, {}).get("plays") == 115_000_000,
          f"实得 {by_rank.get(2, {}).get('plays')}")
    check("A5 剧名与账号随链路完整落地",
          by_rank.get(1, {}).get("name") == "测试剧"
          and by_rank.get(1, {}).get("account") == "测试号")

    period = xb.parse_period(page)
    check("A6 A4解码→A2周期 传导: 跨年周期成立且起 < 止",
          period is not None and period[0] < period[1],
          f"实得 {period}")
    check("A7 跨年修正落到 2026-01-04(旧写法会算成 2025-01-04)",
          period is not None and period[1].isoformat() == "2026-01-04",
          f"实得 {period[1] if period else None}")

    # 反向钉死: 同一段字节若按 utf-8 + replace 硬解(即旧 r.text 的等效后果),
    # 下游会**静默**交白卷 —— 证明 _decode_body 不是可有可无的装饰。
    mojibake = GBK_BYTES.decode("utf-8", errors="replace")
    check("A8 反向: mojibake 下条目归零(解码失败是静默丢数据)",
          xb.parse_text_entries(mojibake) == [] and xb.parse_period(mojibake) is None)


# ---------- 阶段 B: 重试 → 解析真链路 ----------

def stage_b() -> None:
    print("[B] 重试→解析真链路(第 1 次抛错, 第 2 次成功)")

    fake = _FakeHttpx([RuntimeError("boom-secret"), _Resp(GBK_BYTES, "text/html")])
    real = _swap_httpx(fake)
    try:
        page = xb.fetch_article(ART_URL, referer="https://www.newrank.cn/")
    finally:
        xb.httpx = real

    check("B1 首次失败后退避重试并成功", fake.calls == 2, f"实调 {fake.calls} 次")
    check("B2 Referer 只在给出时透传",
          fake.seen_headers[-1] is not None
          and fake.seen_headers[-1].get("Referer") == "https://www.newrank.cn/")
    check("B3 重试拿回的正文照样解析出精确播放量",
          {e["rank"]: e["plays"] for e in xb.parse_text_entries(page)}.get(1) == 820_000_000)

    # 全败: 消息只给异常类型名与次数, 不外泄 URL / 异常原文(安全硬规则⑩)
    fake2 = _FakeHttpx([RuntimeError("boom /internal/path secret")] * xb.FETCH_MAX_ATTEMPTS)
    real2 = _swap_httpx(fake2)
    try:
        xb.fetch_article(ART_URL)
        leaked = "未抛异常"
    except xb.FetchRejected as e:
        leaked = str(e)
    finally:
        xb.httpx = real2
    check("B4 连续失败抛 FetchRejected 且用尽尝试次数",
          fake2.calls == xb.FETCH_MAX_ATTEMPTS and "RuntimeError" in leaked, leaked)
    check("B5 拒绝消息不外泄 URL / 异常原文 / 内部路径",
          "newrank" not in leaked and "secret" not in leaked and "/internal/path" not in leaked,
          leaked)
    # B2 的另一半: 未给 referer 时不得凭空写死一个(否则"只在给出时透传"是假话)
    check("B2b 未给 referer 时请求头里确实没有 Referer",
          all(h is not None and "Referer" not in h for h in fake2.seen_headers),
          str(fake2.seen_headers[-1]))

    # 体积上限: 形态突变即停, 且不重试(重试只会把同一份超大页再拉一遍)
    fake3 = _FakeHttpx([_Resp(b"x" * (xb.FETCH_MAX_BYTES + 1), "text/html")])
    real3 = _swap_httpx(fake3)
    try:
        xb.fetch_article(ART_URL)
        oversize = "未抛异常"
    except xb.FetchRejected as e:
        oversize = str(e)
    finally:
        xb.httpx = real3
    check("B6 超上限即停且不重试", fake3.calls == 1 and "超上限" in oversize, oversize)


# ---------- 阶段 C: media 一文三榜 ----------

DE_TEXT = (
    "正式发布2026年9月热力榜百强榜：《甲剧》登顶，热力值达8.2亿。"
    "《乙剧》位列第二，日均热度799.6万。"
    "9月抖音端原生百强榜：《丙剧》登顶，热力值达1.15亿。"
    "9月红果百强榜：《丁剧》登顶，播放增量达6715万。"
)


def stage_c() -> None:
    print("[C] media 一文三榜(A1 精确换算 × 既有归属纪律)")

    items = {it["name"]: it for it in md.de_parse(DE_TEXT)}
    check("C1 三榜四剧全部落到条目", len(items) == 4, f"实得 {sorted(items)}")
    check("C2 亿级热力值精确(旧 float 法得 819999999)",
          items.get("甲剧", {}).get("heat") == 820_000_000,
          f"实得 {items.get('甲剧', {}).get('heat')}")
    check("C3 万级日均热度精确", items.get("乙剧", {}).get("heat") == 7_996_000)
    check("C4 三榜 rank_type 分段不串档",
          [items[n]["rank_type"] for n in ("甲剧", "丙剧", "丁剧")]
          == ["monthly", "monthly_douyin", "monthly_hongguo"],
          str([items[n]["rank_type"] for n in ("甲剧", "丙剧", "丁剧")]))
    check("C5 名次归属正确(登顶=1 / 位列第二=2)",
          items["甲剧"]["rank"] == 1 and items["乙剧"]["rank"] == 2
          and items["丙剧"]["rank"] == 1 and items["丁剧"]["rank"] == 1)
    check("C6 播放增量落 plays 而非 heat, 单位 wan",
          items.get("丁剧", {}).get("plays") == 67_150_000
          and items["丁剧"]["heat"] is None and items["丁剧"]["unit"] == "wan")

    period = md.de_period(DE_TEXT)
    check("C7 月周期推断为首日与月末",
          period == ("2026-09-01", "2026-09-30"), f"实得 {period}")


# ---------- 阶段 D: A3 fail-closed 接线 ----------

def stage_d() -> None:
    print("[D] A3 fail-closed(OCR 模块缺失 + persist 接线静态核对)")

    key = "winsdk.windows.globalization"
    saved = sys.modules.get(key, "__absent__")
    sys.modules[key] = None          # 复刻非 Windows / 未装 winsdk 的现场
    try:
        names, raw, err = xb.ocr_chart_names("https://example.invalid/x.png")
    finally:
        if saved == "__absent__":
            sys.modules.pop(key, None)
        else:
            sys.modules[key] = saved

    check("D1 模块缺失返裸码而非静默空列表",
          (names, raw, err) == ([], [], "OCR_UNAVAILABLE"), f"实得 {([], raw, err)}")

    # persist() 走 MySQL, 本机不可达 ⇒ 这里只能做静态接线核对, 不是运行时断言。
    src = inspect.getsource(xb.persist)
    check("D2 [静态] persist 接住了三元组第三项",
          "names, raw, ocr_err = ocr_chart_names" in src and 'st["ocr_error"] = ocr_err' in src)
    # 汇总行在 __main__ 块(L459-463)而非 persist 内 ⇒ 取模块源码核对, 作用域别搞错
    check("D3 [静态] ocr_error 进 CLI 汇总行(不会被静默丢弃)",
          "ocr_error=%s" in inspect.getsource(xb))
    check("D4 [静态] 台账初值显式置 None(成功态与未跑态可区分)", '"ocr_error": None' in src)


def main() -> int:
    try:
        for stage in (stage_a, stage_b, stage_c, stage_d):
            stage()
    except Exception as exc:                       # 门禁要看到崩在哪一阶段
        print(f"RESULT=FAIL CHECKS={len(CHECKS)} :: {type(exc).__name__}: {exc}")
        return 1

    bad = [n for n, ok, _ in CHECKS if not ok]
    if bad:
        print(f"RESULT=FAIL CHECKS={len(CHECKS)} FAILED={len(bad)} :: {'; '.join(bad)}")
        return 1
    print(f"RESULT=PASS CHECKS={len(CHECKS)} STAGES=4")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
