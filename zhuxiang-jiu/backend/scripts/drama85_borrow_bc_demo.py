"""85号·借鉴批次 B/C 跨层传导验收(门禁③)

为什么需要它(test_drama85_borrow_bc.py 覆盖不到的部分)
------------------------------------------------------------------
    171 条 pytest 各把一个函数/常量钉死。但批次 B/C 七小项的价值全在**层与层之间**:

      C1 前缀匹配 → 数据契约   `_cls` 把精确等值放宽成「前缀 + 哈希后缀」, 若放宽的
                               同时改变了字段取值, 三解析器单测各自全绿也会静默换语义。
      C1 → C2 归一             解析器吐出的剧名要交给 matcher.norm 做关联键;
                               两侧各自正确不等于同一个键。
      C3 manifest → 写入口     build() 造出溯源段只是一半, 三个写入口(media /
                               xinbang / persist_worker)有没有真把它塞进 raw_json
                               是另一半 —— 漏一个就等于该源快照永久无溯源。
      C4 白名单 → 子进程       resolve_ocr_cmd 放行之后, _ocr_via_cmd 是否真按
                               「参数列表 + 显式编码 + cwd 锁根」调用。
      B1 台账 → B2 巡检        record 写进去的行, 能否被 check 按六类阈值读出来;
                               阈值不触发和阈值恒定触发同样是失效。

    本脚本进程内跑真链路(零网络、零 MySQL), 只断言跨层不变量。

五阶段
------------------------------------------------------------------
    A  C1 DOM 前缀匹配端到端   哈希后缀 DOM 与精确等值 DOM 产出**逐字一致**;
                               旧精确等值口径在哈希 DOM 上命中 0、新口径命中 4。
    B  C2 归一跨层传导         榜单侧脏名与主表侧净名 norm 后同键; 季数保留四硬约束;
                               非幂等两例如实标注(不粉饰)。
    C  C3 manifest 三写入口    build 契约 + _PARSER_OF 分派表 + 三处 raw_json 接线。
    D  C4 OCR provider 全链    白名单三闸 → 六形态 fail-closed → 成功路径 argv/kwargs
                               → ocr_chart_names 直通 → names 是 lines 的有序子集。
    E  B1 台账 → B2 巡检       临时 SQLite 真写真读: 路径白名单 / record / recent /
                               sources / fail_streak / check 六类阈值触发与消除。

刻意不做的事
------------------------------------------------------------------
    · 不碰 MySQL: 本机 127.0.0.1:3306 未起, 故一律走 SQLite 台账 + `schema=False`
      (跳过 _probe_schema 子进程探测), 并在 E 阶段诚实标注该分支未被本脚本覆盖。
    · 不碰网络: httpx.get 与 subprocess.run 全用桩件替身, 且 with 块退出即还原。
    · 不断言 OCR 真识别出剧名: 那取决于本机 winsdk 中文语言包(实测可导入, 但
      识别结果不可复现), 故只钉外挂 provider 契约与 fail-closed 档位。
    · 不复刻探针三处假象: 旧口径「n=1」(三元式恒取 DJB_OLD)、`argv[0]`(桩件签名
      写错造成)、`names ⊆ lines`(同源假象)。断言一律取 probe_bc5 实测真值。

已知缺口(如实断言, 不掩盖)
------------------------------------------------------------------
    `_ocr_via_cmd` 对 HTTP 4xx/5xx **不** fail-closed: `img.raise_for_status()` 在
    try 体内, 而 except 子句是 `(OSError, subprocess.SubprocessError)`,
    `httpx.HTTPStatusError` 的继承链不含 OSError ⇒ 穿透到调用方。D6 钉的是实况。

门禁口径: 全过 ⇒ 打印 `RESULT=PASS` 并退出 0; 任一断言失败 ⇒ `RESULT=FAIL` + 退出 1。
"""

from __future__ import annotations

import inspect
import io
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

_REAL_STDOUT = sys.stdout

import drama85_manifest as mfst
import drama85_media_crawler as md
import drama85_runlog as rl
import drama85_xinbang_crawler as xb

# matcher 导入期会执行 sys.stdout = io.TextIOWrapper(sys.stdout.buffer, ...):
# 先用一次性 BytesIO 顶包, 让它包住可丢弃的 buffer, 再还原真 stdout。
sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
import drama85_matcher as mt

_SINK = sys.stdout          # 持有 matcher 换上的 wrapper, 防 GC 关掉共享 buffer
sys.stdout = _REAL_STDOUT

CHECKS: list[tuple[str, bool, str]] = []

# 七个字段是 C1↔C2 的传导面(ctx 含 DOM 原文片段, 两形态必然不同, 单独判)
CORE_KEYS = ("board", "rank_type", "rank", "name", "heat", "plays", "unit")


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" :: {detail}" if detail else ""))


def _core(rows: list[dict]) -> list[dict]:
    return [{k: r[k] for k in CORE_KEYS} for r in rows]


@contextmanager
def _patched(obj, name: str, value):
    """临时替换模块属性, 退出即还原 —— 桩件绝不泄漏到后续阶段。"""
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


@contextmanager
def _runlog_db(suffix: str = ".sqlite3"):
    """把台账指向一次性临时库, 退出即还原环境变量。"""
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    os.unlink(path)                      # record() 自己会建库, 只借这个路径名
    old = os.environ.get("DRAMA85_RUNLOG_DB")
    os.environ["DRAMA85_RUNLOG_DB"] = path
    try:
        yield Path(path)
    finally:
        if old is None:
            os.environ.pop("DRAMA85_RUNLOG_DB", None)
        else:
            os.environ["DRAMA85_RUNLOG_DB"] = old
        Path(path).unlink(missing_ok=True)


# ---------- C1 样本(与 test_drama85_borrow_bc.py 同批探针真值, 不自造 DOM) ----------

DJB_HASH = (
    '<div class="list">'
    '<a href="/duanju/info-7693823855940357144.html" title="短剧《京夜诱温》" '
    'class="card__2Fx9a"><span>1.5万热度</span><span>全 78 集</span></a>'
    '<a href="/duanju/info-7693823855940357999.html" title="短剧《二号剧》" '
    'class="card-9Kb3c"><span>2万热度</span></a>'
    '<a href="/duanju/info-bad.html" title="短剧《缺热度》" class="card__7Qw2e">'
    '<span>全 10 集</span></a>'
    '<a href="/other.html" class="card__4Zz8r"><span>3.2万热度</span></a>'
    '</div>'
)
DJB_PLAIN = DJB_HASH.replace('class="card__2Fx9a"', 'class="card"')

REBANG = (
    '<div class="wrap__1a2b3">'
    '<span class="rank__a1b2c">3</span>'
    '<div class="title__d4e5f">测试剧名</div>'
    '<span class="hot-value__g7h8i">热度：热度：1.5万<br>都市逆袭｜共78集<br>主演：某某</span>'
    '<span class="rank__j1k2l">4</span>'
    '<div class="title__m3n4o">二号剧名</div>'
    '<span class="hot-value__p5q6r">热度：热度：8123<br>古装言情｜共60集</span>'
    '</div>'
)
REBANG_PLAIN = (REBANG.replace('__a1b2c', '').replace('__d4e5f', '')
                .replace('__g7h8i', '').replace('__j1k2l', '')
                .replace('__m3n4o', '').replace('__p5q6r', '')
                .replace('__1a2b3', ''))
REBANG_ONE_COLON = (
    '<span class="rank">3</span><div class="title">测试剧名</div>'
    '<span class="hot-value">热度：1.5万<br>都市逆袭｜共78集</span>'
)

DJTJ7 = (
    '<ul>'
    '<li><span class="rank-no__x1y2z">5</span><a href="/d/1">测试剧</a>'
    '<span class="rank-meta__x1y2z">抖音 · 热度 1.2万</span></li>'
    '<li><span class="rank-no__a9b8c">6</span><a href="/d/2"> 二号剧 </a>'
    '<span class="rank-meta__a9b8c">快手 · 热度 3.4亿</span></li>'
    '<li><span class="rank-no__d7e6f">7</span><a href="/d/3">三号剧</a>'
    '<span class="rank-meta__d7e6f">红果 · 热度 8123</span></li>'
    '</ul>'
)
DJTJ7_PLAIN = (DJTJ7.replace('__x1y2z', '').replace('__a9b8c', '')
               .replace('__d7e6f', ''))

DJB_EXPECT = [
    {'board': '聚合热播榜', 'rank_type': 'hot', 'rank': 1, 'name': '京夜诱温',
     'heat': 15000, 'plays': None, 'unit': 'wan',
     'ctx': 'sid=7693823855940357144 ep=78 heat=1.5万'},
    {'board': '聚合热播榜', 'rank_type': 'hot', 'rank': 2, 'name': '二号剧',
     'heat': 20000, 'plays': None, 'unit': 'wan',
     'ctx': 'sid=7693823855940357999 ep=? heat=2万'},
]
REBANG_CORE = [
    {'board': '百度短剧榜', 'rank_type': 'hot', 'rank': 3, 'name': '测试剧名',
     'heat': 15000, 'plays': None, 'unit': 'wan'},
    {'board': '百度短剧榜', 'rank_type': 'hot', 'rank': 4, 'name': '二号剧名',
     'heat': 8123, 'plays': None, 'unit': 'raw'},
]
DJTJ7_EXPECT = [
    {'board': '混合热搜榜(抖音)', 'rank_type': 'hot', 'rank': 5, 'name': '测试剧',
     'heat': 12000, 'plays': None, 'unit': 'wan', 'ctx': 'plat=抖音 heat=1.2万'},
    {'board': '混合热搜榜(快手)', 'rank_type': 'hot', 'rank': 6, 'name': '二号剧',
     'heat': 340000000, 'plays': None, 'unit': 'yi', 'ctx': 'plat=快手 heat=3.4亿'},
    {'board': '混合热搜榜(红果)', 'rank_type': 'hot', 'rank': 7, 'name': '三号剧',
     'heat': 8123, 'plays': None, 'unit': 'raw', 'ctx': 'plat=红果 heat=8123'},
]

# ---------- C4 样本(同上, 取探针实测的 lines/names 逐字) ----------

GOOD_LINES = "\n".join([
    "短剧名称", "1", "测试剧名一号", "都市逆袭", "免费",
    "2 二号测试剧", "测试剧名一号", "网微剧备字号2025", "某某某",
    "  3  三号·测试剧  ", "",
])
GOOD_LINES_EXPECT = ['短剧名称', '1', '测试剧名一号', '都市逆袭', '免费',
                     '2 二号测试剧', '测试剧名一号', '网微剧备字号2025',
                     '某某某', '3  三号·测试剧']
GOOD_NAMES_EXPECT = ['短剧名称', '测试剧名一号', '2二号测试剧', '3三号·测试剧']
IMG_URL = "https://pic.newrank.cn/x.png"


class _Resp:
    """httpx.Response 替身: 只在 >=400 时抛真 HTTPStatusError(复刻 D6 缺口现场)。"""

    def __init__(self, content: bytes = b"png", status: int = 200) -> None:
        self.content = content
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise xb.httpx.HTTPStatusError("bad", request=object(),
                                           response=object())


class _Proc:
    def __init__(self, rc: int = 0, out: str = "") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


_SEEN: dict = {}


def _get_ok(*_a, **_k):
    return _Resp()


def _get_404(*_a, **_k):
    return _Resp(status=404)


def _get_oserror(*_a, **_k):
    raise OSError("net down")


def _run_timeout(argv, **_kw):
    raise subprocess.TimeoutExpired(cmd=argv[0], timeout=1)


def _run_nonzero(argv, **_kw):
    return _Proc(rc=1, out=GOOD_LINES)


def _run_blank(argv, **_kw):
    return _Proc(rc=0, out="\n\n  \n")


def _run_spawn_oserror(argv, **_kw):
    raise OSError("spawn failed")


def _run_ok(argv, **kw):
    # 生产代码把 [cmd, path] 整个列表作为**单个**位置参数传入 ⇒ 桩件签名必须是
    # (argv, **kw); 写成 (cmd, *a, **k) 会产出 argv[0] 假象(探针踩过)。
    _SEEN["argv"] = list(argv)
    _SEEN["kw"] = dict(kw)
    return _Proc(rc=0, out=GOOD_LINES)


# ---------- 阶段 A: C1 DOM 前缀匹配端到端 ----------

def stage_a() -> None:
    print("[A] C1 DOM class 前缀匹配 → 三解析器数据契约")

    names = ("rank", "hot-value", "rank-no", "card", "title", "rank-meta")
    ok = all(md._cls(n) == f'class="{re.escape(n)}{md._CLS_HASH}"[^>]*>'
             for n in names)
    check("A1 _cls 通式对 6 个 class 名成立(含连字符转义)", ok)

    old_hits = len(re.compile(r'<a\s[^>]*class="card"[^>]*>').findall(DJB_HASH))
    new_hits = len(re.findall(rf'<a\s[^>]*{md._cls("card")}', DJB_HASH))
    check("A2 旧精确等值口径在哈希 DOM 上命中 0", old_hits == 0, f"实得 {old_hits}")
    check("A3 新 _cls 前缀口径在同一 DOM 上命中 4", new_hits == 4, f"实得 {new_hits}")

    hashed = md.djb_parse(DJB_HASH)
    check("A4 djb_parse(哈希 DOM) 端到端逐字", hashed == DJB_EXPECT,
          f"实得 {len(hashed)} 条")
    check("A5 传导: 精确等值 DOM 与哈希 DOM 产出逐字一致",
          md.djb_parse(DJB_PLAIN) == hashed)
    check("A6 传导: 前缀放宽未改字段值(heat=15000 且亿级换算精确)",
          hashed[0]["heat"] == 15000
          and md._scaled_int("8.2", "亿") == 820_000_000
          and md._scaled_int("3.4", "亿") == 340_000_000)

    check("A7 rebang_parse(哈希 DOM) 七字段逐字", _core(md.rebang_parse(REBANG)) == REBANG_CORE)
    check("A8 传导: rebang 两形态七字段全等",
          _core(md.rebang_parse(REBANG_PLAIN)) == REBANG_CORE)
    check("A9 rebang_parse(单冒号形态) 命中 0 条(生产认双写「热度：热度：」)",
          md.rebang_parse(REBANG_ONE_COLON) == [])

    check("A10 djtj7_parse(哈希 DOM) 端到端逐字", md.djtj7_parse(DJTJ7) == DJTJ7_EXPECT)
    check("A11 传导: djtj7 两形态产出逐字一致",
          md.djtj7_parse(DJTJ7_PLAIN) == DJTJ7_EXPECT)


# ---------- 阶段 B: C2 归一跨层传导 ----------

def stage_b() -> None:
    print("[B] C2 matcher 归一 → 榜单侧/主表侧同键")

    season = {mt.norm(s) for s in ("第二季", "第2季", "S2", "s2", "2季", "第２季")}
    check("B1 六种季号写法归一到同一键「第2季」", season == {"第2季"}, f"实得 {season}")
    check("B2 季数保留: norm('测试剧第二季') != norm('测试剧')",
          mt.norm("测试剧第二季") != mt.norm("测试剧"),
          f"{mt.norm('测试剧第二季')!r} vs {mt.norm('测试剧')!r}")
    check("B3 季与部不混同: norm('第2部') != norm('第2季')",
          mt.norm("第2部") != mt.norm("第2季"))
    check("B4 全角折叠: norm('ＡＢＣ１２３') == 'ABC123'",
          mt.norm("ＡＢＣ１２３") == "ABC123")

    alias = {mt.norm(f"测试{c}剧") for c in ("·", "・", "•", "‧")}
    check("B5 别名表只统一记法不并同义词(四种点号同归一空)",
          alias == {"测试剧"}, f"实得 {alias}")
    check("B6 控制字符/零宽/全角空格清理",
          mt.norm("\ufeff测试剧") == "测试剧"
          and mt.norm("\u3000测试剧\u3000") == "测试剧")

    non_idem = [s for s in ("第\n二季", "第 二 季", "第二季", "测试剧")
                if mt.norm(mt.norm(s)) != mt.norm(s)]
    check("B7 非幂等恰为两例(季号正则先于空白清理跑, 换行不在 _INVISIBLE 内)",
          non_idem == ["第\n二季", "第 二 季"], f"实得 {non_idem}")

    dirty = "\u3000《测试剧》第二季\u3000"
    clean = "测试剧第2季"
    check("B8 跨层传导: 榜单侧脏名与主表侧净名归一后同键",
          mt.norm(mt.norm(dirty)) == mt.norm(clean) == "测试剧第2季",
          f"{mt.norm(mt.norm(dirty))!r} vs {mt.norm(clean)!r}")
    check("B9 传导: 解析器吐出的真剧名不被 norm 改坏",
          all(mt.norm(r["name"]) == r["name"]
              for r in (DJB_EXPECT + REBANG_CORE + DJTJ7_EXPECT)))


# ---------- 阶段 C: C3 manifest 与三写入口 ----------

def stage_c() -> None:
    print("[C] C3 manifest 溯源段 → 三写入口接线")

    mf = mfst.build(source="xinbang", parser="text+ocr", url="https://n/a/1",
                    period="2026-01-01~2026-01-07", crawled_at="2026-11-07T00:00:00")
    check("C1 MANIFEST_VERSION == 1 且 build 全参逐字",
          mfst.MANIFEST_VERSION == 1 and mf == {
              'v': 1, 'source': 'xinbang', 'parser': 'text+ocr',
              'url': 'https://n/a/1', 'period': '2026-01-01~2026-01-07',
              'crawled_at': '2026-11-07T00:00:00'})

    auto = mfst.build(source="dataeye", parser="de_parse", url="https://x/y")
    check("C2 缺省 crawled_at 为秒级 ISO(长度 19) 且键集 6 项",
          len(auto["crawled_at"]) == 19 and sorted(auto) == [
              'crawled_at', 'parser', 'period', 'source', 'url', 'v']
          and auto["period"] is None)

    check("C3 _PARSER_OF 九项逐字(七种解析器, 三个 sdc* 共用 sdc_parse)",
          md._PARSER_OF == {
              'dataeye': 'de_parse', 'duanjubaike': 'djb_parse',
              'rebang_baidu': 'rebang_parse', 'djtj7': 'djtj7_parse',
              'djgc': 'djgc_parse', 'sdc': 'sdc_parse',
              'sdc_global': 'sdc_parse', 'sdc_ai': 'sdc_parse',
              'sdc_actors': 'sdc_actors_parse'}     # 独有解析器, 不共用 sdc_parse
          and len(set(md._PARSER_OF.values())) == 7)
    check("C4 未列出的 source 走兜底 ks_parse(不 KeyError)",
          md._PARSER_OF.get("brand_new_source", "ks_parse") == "ks_parse")

    src_md = inspect.getsource(md)
    src_xb = inspect.getsource(xb)
    # persist_worker 有模块级副作用, 读磁盘源码而非 import
    src_pw = (BACKEND / "drama85_persist_worker.py").read_text(encoding="utf-8")
    wired = {'"manifest": mf' in src_md, '"manifest": mf' in src_xb,
             '"manifest": mf' in src_pw}
    check("C5 传导: 三写入口都把 manifest 塞进 raw_json",
          wired == {True}, f"media/xinbang/persist_worker = {sorted(wired)}")
    check("C6 传导: 三写入口都经 manifest.build 造段(不各自手搓字典)",
          src_md.count("manifest.build(") >= 1
          and src_xb.count("manifest.build(") >= 1
          and src_pw.count("manifest.build(") >= 1)


# ---------- 阶段 D: C4 OCR provider 全链 ----------

def stage_d() -> None:
    print("[D] C4 OCR provider: 白名单 → 子进程契约 → fail-closed")

    root = Path(tempfile.mkdtemp(prefix="ocrroot"))
    fake = root / "fake_ocr.py"
    fake.write_text("print('x')\n", encoding="utf-8")
    old_roots = os.environ.get("DRAMA85_OCR_CMD_ROOTS")
    os.environ["DRAMA85_OCR_CMD_ROOTS"] = str(root)
    try:
        check("D1 OCR_CMD_TIMEOUT == 300(无 timeout 的 subprocess 会挂死整轮采集)",
              xb.OCR_CMD_TIMEOUT == 300)
        check("D2 resolve_ocr_cmd 放行白名单内真实文件为绝对路径",
              xb.resolve_ocr_cmd(str(fake)) == str(fake))

        rejected = {}
        for label, target in (
                ("bare-relative", "fake_ocr.py"),
                ("outside", r"C:\Windows\System32\notepad.exe"),
                ("not-a-file", str(root / "missing.py")),
                ("is-dir", str(root)),
                ("traversal", str(root / ".." / ".." / "evil.py"))):
            try:
                xb.resolve_ocr_cmd(target)
                rejected[label] = "ALLOWED"
            except xb.OcrCmdNotAllowed as e:
                rejected[label] = str(e)
        check("D3 白名单三闸: 五种非法输入全部拒绝且只吐裸码",
              rejected == {"bare-relative": "ocr_cmd_outside_whitelist",
                           "outside": "ocr_cmd_outside_whitelist",
                           "not-a-file": "ocr_cmd_not_a_file",
                           "is-dir": "ocr_cmd_not_a_file",
                           "traversal": "ocr_cmd_outside_whitelist"},
              f"实得 {rejected}")

        forms = {}
        for label, run_stub, get_stub in (
                ("1-http-oserror", _run_ok, _get_oserror),
                ("3-timeout", _run_timeout, _get_ok),
                ("4-nonzero", _run_nonzero, _get_ok),
                ("5-blank-stdout", _run_blank, _get_ok),
                ("6-spawn-oserror", _run_spawn_oserror, _get_ok)):
            with _patched(xb.httpx, "get", get_stub), \
                    _patched(xb.subprocess, "run", run_stub):
                forms[label] = xb._ocr_via_cmd(IMG_URL, str(fake))
        check("D4 传导: 五种失败形态一律 fail-closed 为 ([], [], 'OCR_CMD_FAILED')",
              all(v == ([], [], "OCR_CMD_FAILED") for v in forms.values()),
              f"实得 {sorted(set(map(str, forms.values())))}")

        with _patched(xb.httpx, "get", _get_404), \
                _patched(xb.subprocess, "run", _run_ok):
            try:
                xb._ocr_via_cmd(IMG_URL, str(fake))
                propagated = False
            except xb.httpx.HTTPStatusError:
                propagated = True
        check("D5 已知缺口如实钉: HTTP 404 穿透而非 fail-closed", propagated)

        _SEEN.clear()
        with _patched(xb.httpx, "get", _get_ok), \
                _patched(xb.subprocess, "run", _run_ok):
            names, lines, err = xb._ocr_via_cmd(IMG_URL, str(fake))
        img_path = Path(_SEEN["argv"][1]) if len(_SEEN.get("argv", [])) > 1 else Path()
        check("D6 传导: argv=[cmd, 图片绝对路径(.png)] 且禁 shell",
              err is None and _SEEN["argv"][0] == str(fake)
              and img_path.is_absolute() and img_path.suffix == ".png"
              and "shell" not in _SEEN["kw"], f"argv={_SEEN.get('argv')}")
        check("D7 传导: subprocess 走显式编码 + 白名单根作 cwd + timeout",
              _SEEN["kw"] == {"capture_output": True, "text": True,
                              "encoding": "utf-8", "errors": "replace",
                              "timeout": 300, "cwd": str(root)},
              f"实得 {_SEEN.get('kw')}")
        check("D8 行过滤闸门: 10 行原文收敛为 4 条剧名(逐字)",
              lines == GOOD_LINES_EXPECT and names == GOOD_NAMES_EXPECT,
              f"lines={len(lines)} names={len(names)}")
        # names 是「去空白 + strip('．.·|')」后的形态, 与 lines 原文不逐字相等
        # (如 '2 二号测试剧' → '2二号测试剧') ⇒ 必须先按生产同一步归一再比,
        # 直接断言 names ⊆ lines 是探针假象, 会 ValueError。
        norm_lines = [re.sub(r"\s+", "", ln).strip("．.·|") for ln in lines]
        idx = [norm_lines.index(n) for n in names]
        check("D9 传导: names 是归一后 lines 的**有序**子集(不重排、不造词)",
              all(n in norm_lines for n in names) and idx == sorted(idx),
              f"idx={idx}")

        with _patched(xb.httpx, "get", _get_ok), \
                _patched(xb.subprocess, "run", _run_ok):
            via_provider = xb.ocr_chart_names(IMG_URL, str(fake))
        check("D10 传导: ocr_chart_names 直通外挂 provider(与 _ocr_via_cmd 同结果)",
              via_provider == (GOOD_NAMES_EXPECT, GOOD_LINES_EXPECT, None))

        with _patched(xb.httpx, "get", _get_oserror), \
                _patched(xb.subprocess, "run", _run_ok):
            via_fail = xb.ocr_chart_names(IMG_URL, str(fake))
        check("D11 传导: provider 层同样接住失败态(错误码不被吞成空列表)",
              via_fail == ([], [], "OCR_CMD_FAILED"))
    finally:
        if old_roots is None:
            os.environ.pop("DRAMA85_OCR_CMD_ROOTS", None)
        else:
            os.environ["DRAMA85_OCR_CMD_ROOTS"] = old_roots
        fake.unlink(missing_ok=True)
        root.rmdir()


# ---------- 阶段 E: B1 台账 → B2 巡检 ----------

def stage_e() -> None:
    print("[E] B1 CrawlRun 台账(SQLite) → B2 六类告警巡检")

    with _runlog_db(".txt"):
        try:
            rl.runlog_path()
            msg = "ALLOWED"
        except rl.RunLogUnavailable as e:
            msg = str(e)
    # 生产消息是 `{p.suffix or p.name}`: .txt 后缀非空 ⇒ 真值是后缀而非文件名
    check("E1 路径白名单: .txt 后缀被拒(防借环境变量覆盖任意文件)",
          msg == "台账路径后缀不在白名单: .txt", f"实得 {msg}")

    with _runlog_db(".sqlite3"):
        rid = [rl.record("s1", None, "success"),
               rl.record("s1", None, "failed"),
               rl.record("s2", "https://x", "skipped")]
        check("E2 record 返回自增 run_id", rid == [1, 2, 3], f"实得 {rid}")

        try:
            rl.record("s1", None, "SUCCESS")
            verr = "ALLOWED"
        except ValueError as e:
            verr = str(e)
        check("E3 非法 status 一律 ValueError(不静默写脏台账)",
              verr == "非法 status='SUCCESS', 只允许 success/failed/skipped",
              f"实得 {verr}")

        rows = rl.recent(limit=2)
        check("E4 传导: recent 回读 14 列且按 run_id 降序",
              len(rows) == 2 and [r["run_id"] for r in rows] == [3, 2]
              and sorted(rows[0]) == [
                  "detail", "error_code", "finished_at", "items", "linked",
                  "period", "run_id", "snap_dup", "snap_new", "source",
                  "started_at", "status", "unlinked", "url"],
              f"keys={len(rows[0])}")
        check("E5 limit 夹取: 0→全量3 / -5→1 / 99999→3",
              len(rl.recent(limit=0)) == 3 and len(rl.recent(limit=-5)) == 1
              and len(rl.recent(limit=99999)) == 3)
        check("E6 传导: sources() 去重字典序", rl.sources() == ["s1", "s2"],
              f"实得 {rl.sources()}")

        rl.record("s3", None, "success")
        rl.record("s3", None, "failed")
        rl.record("s3", None, "failed")
        n2 = rl.fail_streak("s3")
        rl.record("s3", None, "failed")
        n3 = rl.fail_streak("s3")
        rl.record("s3", None, "skipped")
        n0 = rl.fail_streak("s3")
        check("E7 传导: fail_streak 由 DB 尾序推得(重启不失忆), 遇非 failed 即停",
              (n2, n3, n0) == (2, 3, 0) and rl.fail_streak("never_ran") == 0,
              f"实得 {(n2, n3, n0)}")

        c = rl.record("s4", None, "success",
                      counts={"items": "7", "linked": "abc"})
        row4 = rl.recent(source="s4", limit=1)[0]
        check("E8 传导: counts 字符串归一为 int, 非法值留 None 而非崩(不造数)",
              c >= 1 and row4["items"] == 7 and row4["linked"] is None,
              f"items={row4['items']} linked={row4['linked']}")

    # 干净库跑巡检全链: 六类阈值的触发与消除
    with _runlog_db(".sqlite3"):
        rows, code = rl.check(schema=False)
        empty_codes = sorted(r["code"] for r in rows)
        check("E9 传导: 空台账首日巡检不假绿(共享池双端点各报 SNAP_MISS)",
              code == 1 and empty_codes == ["SNAP_MISS", "SNAP_MISS"]
              and sorted(r["source"] for r in rows) == list(rl.SHARE_POOL_SOURCES),
              f"实得 {empty_codes}")

        rl.record(rl.SHARE_POOL_SOURCES[0], None, "success",
                  counts={"items": 5, "snap_new": 5, "snap_dup": 0})
        rows, _ = rl.check(schema=False)
        check("E10 传导: 写入今日成功快照行后该源 SNAP_MISS 消除(阈值可复位)",
              [r["source"] for r in rows if r["code"] == "SNAP_MISS"]
              == [rl.SHARE_POOL_SOURCES[1]],
              f"实得 {[r['source'] for r in rows if r['code'] == 'SNAP_MISS']}")

        rl.record("s_zero", None, "success", counts={"items": 0})
        rl.record("s_link", None, "success", counts={"linked": 1, "unlinked": 19})
        rl.record("s_none", None, "success")
        rl.record("s_fail", None, "failed")
        rl.record("s_fail", None, "failed")
        rows, code = rl.check(schema=False)
        got = {(r["code"], r["source"]) for r in rows}
        check("E11 传导: PARSE_ZERO / LINK_LOW / FAIL_STREAK 各自按阈值触发",
              {("PARSE_ZERO", "s_zero"), ("LINK_LOW", "s_link"),
               ("FAIL_STREAK", "s_fail")} <= got and code == 1,
              f"实得 {sorted(got)}")
        check("E12 传导: 计数列全 None 的源不误报(「没这项数据」不是 0)",
              not any(r["source"] == "s_none" for r in rows))
        check("E13 传导: 告警按 ALARM_CODES 优先级排序",
              [r["code"] for r in rows]
              == sorted((r["code"] for r in rows),
                        key=rl.ALARM_CODES.index),
              f"实得 {[r['code'] for r in rows]}")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_main = rl.main(["--no-schema"])
        out = buf.getvalue()
        check("E14 传导: CLI main --no-schema 有告警即退出 1 并打印 RESULT=ALARM",
              rc_main == 1 and "RESULT=ALARM" in out and "alarms=" in out,
              f"rc={rc_main}")

    with _runlog_db(".sqlite3"):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_empty = rl.main(["--no-schema", "--json"])
        payload = buf.getvalue().splitlines()
        check("E15 传导: --json 输出可解析数组, 空台账仍退出 1",
              rc_empty == 1 and len(payload) >= 2
              and isinstance(__import__("json").loads(payload[0]), list),
              f"rc={rc_empty} lines={len(payload)}")

    check("E16 诚实标注: SCHEMA_DRIFT 分支需 MySQL, 本脚本以 schema=False 跳过",
          True, "未覆盖 _probe_schema 子进程探测")


def main() -> int:
    try:
        for stage in (stage_a, stage_b, stage_c, stage_d, stage_e):
            stage()
    except Exception as exc:                       # 门禁要看到崩在哪一阶段
        print(f"RESULT=FAIL CHECKS={len(CHECKS)} :: {type(exc).__name__}: {exc}")
        return 1

    bad = [n for n, ok, _ in CHECKS if not ok]
    if bad:
        print(f"RESULT=FAIL CHECKS={len(CHECKS)} FAILED={len(bad)} :: {'; '.join(bad)}")
        return 1
    print(f"RESULT=PASS CHECKS={len(CHECKS)} STAGES=5")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
