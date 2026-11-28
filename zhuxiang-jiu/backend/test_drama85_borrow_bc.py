"""85号·借鉴《v2-升级方案与验收报告》批次 B/C 契约测试(离线 SQLite 可跑)

覆盖范围(与批次 B/C 七小项对应; B2/B3 已有专测, 此处不重复造覆盖)
------------------------------------------------------------------
    C1  DOM class 前缀匹配   `_CLS_HASH` / `_cls()` 通式 + 20 例命中真值 +
                             三解析器(djb / rebang / djtj7)在「哈希 class」与
                             「精确等值 class」两形态下端到端等价。
    C2  别名表与季数保留     `_INVISIBLE` / `_SEASON_RE` / `_FULLWIDTH` / `ALIASES` /
                             `_CN_NUM` 五常量逐字 + `_cn2int` 12 例 + 季号改写 13 例 +
                             `norm` 全链 25 例 + 幂等性破口归因 + 季数保留四硬约束。
    C3  manifest 回填        `build()` 键集/签名/默认值 + `_PARSER_OF` 9 项与兜底 +
                             三写入口(media / xinbang / persist_worker)接线静态核对。
    C4  OCR provider 抽象    `resolve_ocr_cmd` 三道闸 + `_ocr_via_cmd` 六形态
                             (五形态 fail-closed, 第②形态如实断言穿透) +
                             行过滤闸门口径 + `ocr_chart_names` provider 二选一分派。
    B1  CrawlRun 台账契约面  `runlog_path` 三道校验 / `record` 返回 int 与非法 status /
                             `recent` 键集与 limit 夹取 / `sources` / `fail_streak` /
                             `_int_or_none` / 表结构与索引 / `check` 仅签名契约面。

断言来源纪律
------------------------------------------------------------------
    全部断言取自探针 `probe_bc5.py`(EXIT=0, 日志 312 行)的 S1-S6 六段实测输出,
    不凭推理。样本 DOM / GOOD_LINES / NORM_CASES 与探针逐字一致, 不自造。

    探针中已确认的三处「假象」一律不复刻:
      · 旧口径 `n = 1` —— 探针那行三元表达式恒取 DJB_OLD, 测的不是哈希 DOM;
        C1 的真证据改用其后两行实测的正则命中数(0 vs 4)。
      · `argv[0]` —— 探针桩件签名写成 `def _run_ok(cmd, *a, **k)`, 而生产代码把
        `[cmd, path]` 整个列表作为单个位置参数传入 ⇒ 打印出的 argv[0] 是那个列表。
        本文件桩件改为 `def _run_ok(argv, **kw)`, 于是 argv 形态可如实断言。
      · `names ⊆ lines` 为 False —— names 里的条目是 lines 经 `re.sub(r"\\s+","",ln)`
        清洗后的产物, 本非子集关系, 不作断言。

    9 例行过滤表里 `'3三号测试剧' len=6 / noise_len=5` 与 GOOD_LINES 的
    `'  3  三号·测试剧  '` 经步骤1推出的 `'3三号·测试剧' len=7` 自相矛盾, 而端到端
    `names` 实测含带 `·` 的形态 ⇒ 该两行的 len/noise_len 元数值不断言,
    只钉三条无歧义闸门事实 + 两个 pattern 常量 + 端到端 lines/names 逐字。

已知缺口(如实断言, 不掩盖)
------------------------------------------------------------------
    `_ocr_via_cmd` 里 `img.raise_for_status()` 在 try 体内, 而 except 子句是
    `(OSError, subprocess.SubprocessError)`; `httpx.HTTPStatusError` 继承链是
    HTTPStatusError → HTTPError → Exception, 不含 OSError ⇒ HTTP 4xx/5xx 穿透到
    调用方, 不走 fail-closed。探针 S5 第②形态实测 `!! 穿透 HTTPStatusError: bad`。
    本文件按生产实况断言穿透, **不**断言它返裸码。
"""

from __future__ import annotations

import inspect
import io
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_REAL_STDOUT = sys.stdout

import drama85_manifest as mfst
import drama85_media_crawler as md
import drama85_runlog as rl
import drama85_xinbang_crawler as xb

# matcher 导入期会执行 sys.stdout = io.TextIOWrapper(sys.stdout.buffer, ...):
# 先用一次性 BytesIO 顶包, 让它包住可丢弃的 buffer, 再还原真 stdout。
# 若不顶包, pytest 的 CaptureIO.buffer 会被 matcher 的 wrapper 接管, 而还原旧
# stdout 后那个 wrapper 失去引用被 GC ⇒ 关掉共享 buffer ⇒ 后续打印全炸
# ValueError: I/O operation on closed file。
sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
import drama85_matcher as mt

_SINK = sys.stdout          # 持有 matcher 换上的 wrapper, 防 GC 关掉共享 buffer
sys.stdout = _REAL_STDOUT

BACKEND = Path(__file__).resolve().parent


# ============================ C1 样本(探针逐字) ============================

_CLS_HASH_EXPECTED = r'(?:[_-]{1,2}(?=[0-9A-Za-z]{5,12}")[0-9A-Za-z]*\d[0-9A-Za-z]*)?'

# 20 例命中真值: 前 8 True / 后 12 False(探针 §S1 逐条 .search() 实测)
CLS_CASES = [
    ('class="rank">', True),
    ('class="rank" >', True),
    ('class="rank" data-v-xxx="1">', True),
    ('class="rank__2Fx9a">', True),
    ('class="rank_2Fx9a">', True),
    ('class="rank-2Fx9a">', True),
    ('class="rank--2Fx9a">', True),
    ('class="rank_-2Fx9a">', True),
    ('class="ranking">', False),
    ('class="rank-no">', False),
    ('class="rank-meta">', False),
    ('class="rank_abcdef">', False),
    ('class="rank_abcde">', False),
    ('class="rank_abcdefghijkl">', False),
    ('class="rank_abcdefghijklm">', False),
    ('class="rank_x1">', False),
    ('class="rank__2Fx9a active">', False),
    ('class="rank2Fx9a">', False),
    ('class="my-rank">', False),
    ('class="rank__2Fx9a12345678">', False),
]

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
DJB_OLD = ('<a href="/duanju/info-1.html" title="短剧《旧口径》" '
           'class="card__2Fx9a">1万热度</a>')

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
# 生产口径是「热度：热度：」双写, 单冒号形态应命中 0 条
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

DJTJ7_EXPECT = [
    {'board': '混合热搜榜(抖音)', 'rank_type': 'hot', 'rank': 5, 'name': '测试剧',
     'heat': 12000, 'plays': None, 'unit': 'wan', 'ctx': 'plat=抖音 heat=1.2万'},
    {'board': '混合热搜榜(快手)', 'rank_type': 'hot', 'rank': 6, 'name': '二号剧',
     'heat': 340000000, 'plays': None, 'unit': 'yi', 'ctx': 'plat=快手 heat=3.4亿'},
    {'board': '混合热搜榜(红果)', 'rank_type': 'hot', 'rank': 7, 'name': '三号剧',
     'heat': 8123, 'plays': None, 'unit': 'raw', 'ctx': 'plat=红果 heat=8123'},
]

# rebang 两形态的 ctx 前缀不同(哈希形态吃到 class 尾巴, 精确等值形态吃到 `">`),
# 故 ctx 只钉「以 genre=题材 开头」这一稳定事实, 其余六字段逐字全等。
REBANG_CORE = [
    {'board': '百度短剧榜', 'rank_type': 'hot', 'rank': 3, 'name': '测试剧名',
     'heat': 15000, 'plays': None, 'unit': 'wan'},
    {'board': '百度短剧榜', 'rank_type': 'hot', 'rank': 4, 'name': '二号剧名',
     'heat': 8123, 'plays': None, 'unit': 'raw'},
]


# ============================ C2 样本(探针逐字) ============================

CN2INT_CASES = [('2', 2), ('十', 10), ('二十', 20), ('十五', 15), ('二十三', 23),
                ('一', 1), ('两', 2), ('零', None), ('', None), ('百', None),
                ('99', 99), ('S2', None)]

SEASON_SUB_CASES = [('第二季', '第2季'), ('第2季', '第2季'), ('S2', '第2季'),
                    ('s2', '第2季'), ('2季', '第2季'), ('第２季', '第2季'),
                    ('第二部', '第2部'), ('第十季', '第10季'),
                    ('第二十三季', '第23季'), ('第零季', '第零季'),
                    ('第一百季', '第一百季'), ('S10', '第10季'), ('第1部', '第1部')]

NORM_CASES = [
    ('第二季', '第2季'), ('第2季', '第2季'), ('S2', '第2季'), ('s2', '第2季'),
    ('2季', '第2季'), ('第２季', '第2季'), ('测试剧第二季', '测试剧第2季'),
    ('测试剧', '测试剧'), ('测试剧第2季', '测试剧第2季'), ('《测试剧》', '测试剧'),
    ('测试·剧', '测试剧'), ('测试・剧', '测试剧'), ('测试•剧', '测试剧'),
    ('测试‧剧', '测试剧'), ('rank-no', 'rankno'), ('hot-value', 'hotvalue'),
    ('第\n二季', '第二季'), ('第 二 季', '第二季'), ('\ufeff测试剧', '测试剧'),
    ('\u3000测试剧\u3000', '测试剧'), ('测试剧：第二季', '测试剧第2季'),
    ('测试剧（第二部）', '测试剧第2部'), ('测试剧-第二部', '测试剧第2部'),
    ('ＡＢＣ１２３', 'ABC123'), ('测试剧S2', '测试剧第2季'),
]

# norm 幂等性破口: 25 例里恰好这两条不幂等(探针实测)
NORM_NON_IDEMPOTENT = ['第\n二季', '第 二 季']

INT_OR_NONE_CASES = [(None, None), (0, 0), ('7', 7), ('abc', None), (3.9, 3),
                     (True, 1), ('', None), ([], None)]


# ============================ C4 样本与桩件 ============================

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

OCR_ERROR_CODES = ("OCR_UNAVAILABLE", "OCR_ENGINE_UNAVAILABLE",
                   "OCR_HEADER_MISSING", "OCR_COLUMN_EMPTY", "OCR_CMD_FAILED")


class _Resp:
    """httpx.Response 替身: 只给 _ocr_via_cmd 真正碰到的两个面。"""

    def __init__(self, content: bytes = b"png", status: int = 200) -> None:
        self.content = content
        self._status = status

    def raise_for_status(self) -> None:
        if self._status >= 400:
            raise xb.httpx.HTTPStatusError(
                "bad", request=object(), response=object())


class _Proc:
    """subprocess.CompletedProcess 替身。"""

    def __init__(self, rc: int = 0, out: str = "") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


_SEEN: dict = {}


def _get_ok(*_a, **_k):
    return _Resp(content=b"png")


def _get_404(*_a, **_k):
    return _Resp(status=404)


def _get_oserror(*_a, **_k):
    raise OSError("net down")


def _run_timeout(argv, **_kw):
    raise subprocess.TimeoutExpired(cmd=argv[0], timeout=1)


def _run_nonzero(argv, **_kw):
    return _Proc(rc=1, out=GOOD_LINES)


def _run_blank_stdout(argv, **_kw):
    return _Proc(rc=0, out="\n\n  \n")


def _run_spawn_oserror(argv, **_kw):
    raise OSError("spawn failed")


def _run_ok(argv, **kw):
    # 生产代码把 [cmd, path] 整个列表作为**单个**位置参数传入 ⇒ 桩件签名必须是
    # (argv, **kw), 不能写成 (cmd, *a, **k)(探针就是写错了才产出 argv[0] 假象)。
    _SEEN["argv"] = list(argv)
    _SEEN["kw"] = dict(kw)
    return _Proc(rc=0, out=GOOD_LINES)


def _install_ocr_stubs(monkeypatch, run_stub, get_stub=_get_ok):
    monkeypatch.setattr(xb.httpx, "get", get_stub)
    monkeypatch.setattr(xb.subprocess, "run", run_stub)


# ================================ C1 ================================

def test_c1_cls_hash_suffix_constant_is_verbatim():
    assert md._CLS_HASH == _CLS_HASH_EXPECTED


@pytest.mark.parametrize("name", ["rank", "card", "hot-value", "rank-no",
                                  "rank-meta", "title"])
def test_c1_cls_general_form(name):
    """通式: class=" + re.escape(名) + 可选哈希后缀 + "[^>]*>"""
    assert md._cls(name) == f'class="{re.escape(name)}{md._CLS_HASH}"[^>]*>'


def test_c1_cls_escapes_hyphen_but_not_word_chars():
    assert re.escape("hot-value") == r"hot\-value"
    assert re.escape("rank-no") == r"rank\-no"
    assert re.escape("rank") == "rank"
    assert re.escape("a.b[c]") == r"a\.b\[c\]"


@pytest.mark.parametrize("snippet,hit", CLS_CASES)
def test_c1_cls_rank_hit_truth_table(snippet, hit):
    """20 例命中真值: 前 8 命中(含哈希后缀与带其它属性), 后 12 不命中。

    不命中的三类正是 C1 要守住的边界: 前缀同族但不同类(ranking / rank-no /
    rank-meta / my-rank)、后缀不含数字或长度越界(rank_abcdef / rank_abcde /
    rank_abcdefghijkl / rank_abcdefghijklm / rank_x1 / rank2Fx9a /
    rank__2Fx9a12345678)、以及 class 里还有别的类名(rank__2Fx9a active)。
    """
    assert bool(re.compile(md._cls("rank")).search(snippet)) is hit


def test_c1_djb_parse_hashed_dom_end_to_end():
    assert md.djb_parse(DJB_HASH) == DJB_EXPECT


def test_c1_djb_parse_plain_class_dom_is_byte_identical():
    """C1 的核心不变量: 精确等值 class 与哈希 class 解析结果逐字全等。"""
    assert md.djb_parse(DJB_PLAIN) == md.djb_parse(DJB_HASH) == DJB_EXPECT


def test_c1_old_exact_class_regex_misses_hashed_dom():
    """C1 的直接证据(探针实测 0 vs 4): 旧口径只认精确等值, 哈希 DOM 全漏。"""
    old_hits = re.findall(r'<a\s[^>]*class="card"[^>]*>', DJB_HASH)
    new_hits = re.findall(rf'<a\s[^>]*{md._cls("card")}', DJB_HASH)
    assert len(old_hits) == 0
    assert len(new_hits) == 4


def test_c1_djb_parse_legacy_dom_still_yields_one_row():
    """旧 DOM 形态(无哈希后缀)不被 C1 打断 —— 前缀匹配是超集不是替换。"""
    assert len(md.djb_parse(DJB_OLD)) == 1


def test_c1_rebang_parse_hashed_dom_core_fields():
    rows = md.rebang_parse(REBANG)
    assert len(rows) == 2
    for row, expect in zip(rows, REBANG_CORE, strict=True):
        assert {k: row[k] for k in expect} == expect
        assert row["ctx"].startswith("genre=")


def test_c1_rebang_parse_plain_class_shares_core_fields():
    """两形态六字段全等; ctx 允许不等(前缀吃到的 DOM 尾巴本就不同)。"""
    hashed = md.rebang_parse(REBANG)
    plain = md.rebang_parse(REBANG_PLAIN)
    assert len(plain) == 2
    keys = ("board", "rank_type", "rank", "name", "heat", "plays", "unit")
    for h, p in zip(hashed, plain, strict=True):
        assert {k: h[k] for k in keys} == {k: p[k] for k in keys}
    assert plain[1]["ctx"] == "genre=古装言情 "


def test_c1_rebang_parse_single_colon_form_yields_nothing():
    """生产口径认「热度：热度：」双写; 单冒号形态命中 0 条(不猜形态)。"""
    assert md.rebang_parse(REBANG_ONE_COLON) == []


def test_c1_djtj7_parse_hashed_dom_end_to_end():
    assert md.djtj7_parse(DJTJ7) == DJTJ7_EXPECT


def test_c1_djtj7_parse_plain_class_dom_is_byte_identical():
    assert md.djtj7_parse(DJTJ7_PLAIN) == md.djtj7_parse(DJTJ7) == DJTJ7_EXPECT


def test_c1_scaled_int_is_exact_not_float_truncated():
    """A1 的 Decimal 口径在 C1 三解析器上仍然精确(亿级不丢 1)。"""
    assert md._scaled_int("8.2", "亿") == 820_000_000
    assert md._scaled_int("3.4", "亿") == 340_000_000
    assert md._scaled_int("8123", "") == 8123


def test_c1_scaled_int_malformed_returns_none():
    assert md._scaled_int("1.2.3", "万") is None
    assert md._scaled_int("", "万") is None


def test_c1_unit_scale_table():
    assert md._UNIT_SCALE == {"万": 10000, "亿": 100_000_000, "": 1}


# ================================ C2 ================================

def test_c2_invisible_pattern_is_verbatim_literal():
    """raw string ⇒ .pattern 就是含反斜杠的字面文本, 可逐字钉死。

    关键事实: `\\x0a`(换行)**不在**字符类内(类是 \\x00-\\x08 + \\x0b + \\x0c +
    \\x0e-\\x1f), 这正是 norm 对「第\\n二季」不幂等的根因。
    """
    assert mt._INVISIBLE.pattern == (
        r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u00a0\u1680\u2000-\u200f"
        r"\u2028\u2029\u202f\u205f\ufeff\ufff9-\ufffb]")
    assert mt._INVISIBLE.sub("", "第\n二季") == "第\n二季"
    assert mt._INVISIBLE.sub("", "\ufeff测试剧") == "测试剧"


def test_c2_season_pattern_is_verbatim_literal():
    assert mt._SEASON_RE.pattern == (
        r"第([一二两三四五六七八九十\d]{1,3})([季部])|([Ss])(\d{1,2})|(\d{1,2})季")


def test_c2_aliases_unify_notation_only_not_synonyms():
    """别名表只做「同一字符的不同记法」归一, 不做语义同义合并。

    源码注释明写: 后者会把同名不同剧误链(实证《二嫁有喜》vs《二嫁》)。
    """
    assert mt.ALIASES == (("・", "·"), ("•", "·"), ("‧", "·"),
                          ("﹕", "："), ("︰", "："), ("―", "-"))


def test_c2_fullwidth_map_is_ascii_block_only():
    """range(0xFF01, 0xFF5F) ⇒ 94 项; 全角空格 0x3000 不在内(由末步显式清)。"""
    assert len(mt._FULLWIDTH) == 94
    assert mt._FULLWIDTH[0xFF11] == 49
    assert 0x3000 not in mt._FULLWIDTH


def test_c2_cn_num_table():
    assert mt._CN_NUM == {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


@pytest.mark.parametrize("raw,expect", CN2INT_CASES)
def test_c2_cn2int(raw, expect):
    """不识别一律 None —— 不猜值(「零」「百」「S2」都返 None)。"""
    assert mt._cn2int(raw) == expect


@pytest.mark.parametrize("raw,expect", SEASON_SUB_CASES)
def test_c2_season_repl(raw, expect):
    """三记法 → 「第N季」/「第N部」; 中文数字转不动则原样返回。"""
    assert mt._SEASON_RE.sub(mt._season_repl, raw) == expect


@pytest.mark.parametrize("raw,expect", NORM_CASES)
def test_c2_norm_full_chain(raw, expect):
    """五步链: 清不可见 → 折全角 → 别名表 → 季号归一 → 去标点空白。"""
    assert mt.norm(raw) == expect


def test_c2_norm_idempotency_breaks_exactly_on_whitespace_split_season():
    """25 例里恰好两条不幂等, 且成因可由源码直接证实。

    季号归一(第4步)跑在空白清理(第5步)**之前**: `第\\n二季` 第一遍因 `\\n` 阻断
    季号正则不匹配, 末步清掉 `\\n` 得 `第二季`; 第二遍季号正则才命中 ⇒ `第2季`。
    """
    broken = [raw for raw, _ in NORM_CASES if mt.norm(mt.norm(raw)) != mt.norm(raw)]
    assert broken == NORM_NON_IDEMPOTENT
    assert mt.norm("第\n二季") == "第二季"
    assert mt.norm(mt.norm("第\n二季")) == "第2季"


def test_c2_norm_season_notation_unified():
    """四种记法归一后全等, 值为「第2季」。"""
    values = {mt.norm(s) for s in ("第二季", "第2季", "S2", "2季")}
    assert values == {"第2季"}


def test_c2_norm_season_is_preserved_not_erased():
    """季数保留硬约束: 有季号 != 无季号(否则第二季会被误链到第一季)。"""
    assert mt.norm("X第二季") != mt.norm("X")
    assert mt.norm("X第二季") == "X第2季"
    assert mt.norm("X") == "X"


def test_c2_norm_fullwidth_season_folds_to_halfwidth():
    assert mt.norm("第２季") == mt.norm("第2季") == "第2季"


def test_c2_norm_season_and_part_are_distinct():
    """「第2部」!= 「第2季」—— 记法归一不等于语义合并。"""
    assert mt.norm("第2部") != mt.norm("第2季")
    assert mt.norm("第2部") == "第2部"


def test_c2_norm_signature_and_no_dunder_all():
    sig = inspect.signature(mt.norm)
    assert list(sig.parameters) == ["s"]
    assert str(sig.return_annotation) == "str"
    assert getattr(mt, "__all__", None) is None


# ================================ C3 ================================

def test_c3_manifest_version_and_build_key_set():
    assert mfst.MANIFEST_VERSION == 1
    got = mfst.build(source="dataeye", parser="de_parse", url="https://x/y")
    assert sorted(got) == ["crawled_at", "parser", "period", "source", "url", "v"]


def test_c3_manifest_build_defaults():
    got = mfst.build(source="dataeye", parser="de_parse", url="https://x/y")
    assert got["v"] == 1
    assert got["source"] == "dataeye"
    assert got["parser"] == "de_parse"
    assert got["url"] == "https://x/y"
    assert got["period"] is None
    # 秒级 ISO(不含微秒/时区) ⇒ 长度固定 19
    assert len(got["crawled_at"]) == 19


def test_c3_manifest_build_full_args_are_verbatim():
    got = mfst.build(source="xinbang", parser="text+ocr", url="https://n/a/1",
                     period="2026-01-01~2026-01-07",
                     crawled_at="2026-11-07T00:00:00")
    assert got == {"v": 1, "source": "xinbang", "parser": "text+ocr",
                   "url": "https://n/a/1", "period": "2026-01-01~2026-01-07",
                   "crawled_at": "2026-11-07T00:00:00"}


def test_c3_manifest_build_signature_is_keyword_only():
    sig = inspect.signature(mfst.build)
    assert list(sig.parameters) == ["source", "parser", "url", "period",
                                    "crawled_at"]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY
               for p in sig.parameters.values())
    assert sig.parameters["period"].default is None
    assert sig.parameters["crawled_at"].default is None
    assert str(sig.return_annotation) == "dict"


def test_c3_parser_of_table_is_verbatim():
    assert md._PARSER_OF == {
        "dataeye": "de_parse", "duanjubaike": "djb_parse",
        "rebang_baidu": "rebang_parse", "djtj7": "djtj7_parse",
        "djgc": "djgc_parse", "sdc": "sdc_parse", "sdc_global": "sdc_parse",
        "sdc_ai": "sdc_parse", "sdc_actors": "sdc_actors_parse"}
    assert len(md._PARSER_OF) == 9
    assert len(set(md._PARSER_OF.values())) == 7


def test_c3_parser_of_fallback_is_ks_parse():
    """未列出的 source 走兜底 —— manifest 不会因新源而 KeyError。"""
    assert md._PARSER_OF.get("nope", "ks_parse") == "ks_parse"


def test_c3_media_write_entry_wires_manifest_into_raw_json():
    src = inspect.getsource(md)
    assert "import drama85_manifest as manifest" in src
    assert 'manifest.build(source=source, parser=_PARSER_OF.get(source, "ks_parse")' in src
    assert 'raw_json={"board": it["board"], "ctx": it["ctx"], "manifest": mf}' in src


def test_c3_xinbang_write_entry_wires_manifest():
    src = inspect.getsource(xb)
    assert "import drama85_manifest as manifest" in src
    assert 'manifest.build(source=SOURCE, parser="text+ocr", url=article_url' in src
    assert '"manifest": mf' in src


def test_c3_persist_worker_write_entry_wires_manifest():
    """persist_worker 不做导入探测(避免其模块级副作用), 直接读磁盘源码静态核对。"""
    src = (BACKEND / "drama85_persist_worker.py").read_text(encoding="utf-8")
    assert "import drama85_manifest as manifest" in src
    assert 'manifest.build(source=c["sourcePlatform"], parser="clean"' in src
    assert 'raw_json={"contract": raw, "manifest": mf}' in src


# ================================ C4 ================================

def test_c4_ocr_cmd_timeout_constant():
    assert xb.OCR_CMD_TIMEOUT == 300


def test_c4_resolve_ocr_cmd_accepts_file_inside_root(tmp_path, monkeypatch):
    root = tmp_path / "ocrroot"
    root.mkdir()
    fake = root / "fake_ocr.py"
    fake.write_text("print('x')\n", encoding="utf-8")
    monkeypatch.setenv("DRAMA85_OCR_CMD_ROOTS", str(root))
    assert xb._ocr_cmd_roots() == [root.resolve()]
    assert xb.resolve_ocr_cmd(str(fake)) == str(fake.resolve())


def test_c4_resolve_ocr_cmd_rejects_bare_relative_name(tmp_path, monkeypatch):
    """裸名解析到 cwd 下, 不在白名单根内 ⇒ 拒(不放「顺手就能跑任意脚本」)。"""
    root = tmp_path / "ocrroot"
    root.mkdir()
    monkeypatch.setenv("DRAMA85_OCR_CMD_ROOTS", str(root))
    with pytest.raises(xb.OcrCmdNotAllowed) as exc:
        xb.resolve_ocr_cmd("fake_ocr.py")
    assert str(exc.value) == "ocr_cmd_outside_whitelist"


@pytest.mark.parametrize("rel,code", [
    (r"C:\Windows\System32\notepad.exe", "ocr_cmd_outside_whitelist"),
    ("missing.py", "ocr_cmd_not_a_file"),
    ("", "ocr_cmd_not_a_file"),
    (os.path.join("..", "..", "evil.py"), "ocr_cmd_outside_whitelist"),
])
def test_c4_resolve_ocr_cmd_three_gates(tmp_path, monkeypatch, rel, code):
    """三道闸: resolve 消 ../ → 必须落在根内 → 必须是已存在的普通文件。

    异常消息只含裸码(不含路径), 对齐安全硬规则禁止项⑧⑩。
    """
    root = tmp_path / "ocrroot"
    root.mkdir()
    monkeypatch.setenv("DRAMA85_OCR_CMD_ROOTS", str(root))
    target = rel if Path(rel).is_absolute() else str(root / rel) if rel else str(root)
    with pytest.raises(xb.OcrCmdNotAllowed) as exc:
        xb.resolve_ocr_cmd(target)
    assert str(exc.value) == code


def test_c4_resolve_ocr_cmd_supports_multiple_roots(tmp_path, monkeypatch):
    r1 = tmp_path / "ocrroot"
    r2 = tmp_path / "ocrroot2"
    r1.mkdir()
    r2.mkdir()
    f2 = r2 / "b.py"
    f2.write_text("print('x')\n", encoding="utf-8")
    monkeypatch.setenv("DRAMA85_OCR_CMD_ROOTS", str(r1) + os.pathsep + str(r2))
    assert xb._ocr_cmd_roots() == [r1.resolve(), r2.resolve()]
    assert xb.resolve_ocr_cmd(str(f2)) == str(f2.resolve())


def test_c4_via_cmd_form1_http_oserror_is_fail_closed(monkeypatch):
    _install_ocr_stubs(monkeypatch, _run_ok, get_stub=_get_oserror)
    assert xb._ocr_via_cmd(IMG_URL, "x") == ([], [], "OCR_CMD_FAILED")


def test_c4_via_cmd_form2_http_status_error_propagates(monkeypatch):
    """★已知缺口: HTTP 4xx/5xx 不 fail-closed, HTTPStatusError 穿透到调用方。

    成因(生产源码逐字): `img.raise_for_status()` 在 try 体内, 而 except 子句是
    `(OSError, subprocess.SubprocessError)`; HTTPStatusError 的继承链不含 OSError。
    本断言钉的是**实况**, 不是应然 —— 修好它之后这条测试会失败, 届时应同步改断言。
    """
    _install_ocr_stubs(monkeypatch, _run_ok, get_stub=_get_404)
    with pytest.raises(xb.httpx.HTTPStatusError):
        xb._ocr_via_cmd(IMG_URL, "x")


def test_c4_via_cmd_form3_subprocess_timeout_is_fail_closed(monkeypatch):
    _install_ocr_stubs(monkeypatch, _run_timeout)
    assert xb._ocr_via_cmd(IMG_URL, "x") == ([], [], "OCR_CMD_FAILED")


def test_c4_via_cmd_form4_nonzero_returncode_is_fail_closed(monkeypatch):
    _install_ocr_stubs(monkeypatch, _run_nonzero)
    assert xb._ocr_via_cmd(IMG_URL, "x") == ([], [], "OCR_CMD_FAILED")


def test_c4_via_cmd_form5_blank_stdout_is_fail_closed(monkeypatch):
    """stdout 全空行 = 「OCR 没跑出东西」, 绝不伪装成「榜单上没有剧名」。"""
    _install_ocr_stubs(monkeypatch, _run_blank_stdout)
    assert xb._ocr_via_cmd(IMG_URL, "x") == ([], [], "OCR_CMD_FAILED")


def test_c4_via_cmd_form6_spawn_oserror_is_fail_closed(monkeypatch):
    _install_ocr_stubs(monkeypatch, _run_spawn_oserror)
    assert xb._ocr_via_cmd(IMG_URL, "x") == ([], [], "OCR_CMD_FAILED")


def test_c4_via_cmd_success_argv_and_kwargs_contract(tmp_path, monkeypatch):
    """契约: argv=[cmd, 图片绝对路径(.png)], subprocess 走参数列表 + 显式编码。"""
    root = tmp_path / "ocrroot"
    root.mkdir()
    fake = root / "fake_ocr.py"
    fake.write_text("print('x')\n", encoding="utf-8")
    _SEEN.clear()
    _install_ocr_stubs(monkeypatch, _run_ok)

    # 生产成功路径是 `return names, lines, None` —— 三元组第一位是 names, 反直觉。
    names, lines, err = xb._ocr_via_cmd(IMG_URL, str(fake))

    assert err is None
    assert _SEEN["argv"][0] == str(fake)
    img_path = Path(_SEEN["argv"][1])
    assert img_path.is_absolute()
    assert img_path.suffix == ".png"
    assert _SEEN["kw"] == {"capture_output": True, "text": True,
                           "encoding": "utf-8", "errors": "replace",
                           "timeout": 300, "cwd": str(root)}
    assert lines == GOOD_LINES_EXPECT
    assert names == GOOD_NAMES_EXPECT
    assert len(lines) == 10
    assert len(names) == 4


def test_c4_line_filter_pattern_constants_are_verbatim():
    assert xb.FOOTER_MARK.pattern == "网微剧备字号|统计周期|公开数据|数据说明"
    assert xb.NOISE_CHARS.pattern == "[ⅡⅡIⅠlⅠ℃°N0-9]"


def test_c4_line_filter_gate_facts():
    """三条无歧义闸门事实(9 例表里有两行元数值自相矛盾, 故不复刻其 len)。"""
    assert xb.FOOTER_MARK.search("网微剧备字号2025") is not None
    assert "1".isdigit() is True
    assert len(xb.NOISE_CHARS.sub("", "某某某")) == 3      # < 4 ⇒ 丢


def test_c4_genre_residue_gate():
    assert xb._genre_residue_empty("都市逆袭") is True
    assert xb._genre_residue_empty("测试剧名一号") is False


def test_c4_chart_names_dispatches_to_cmd_provider(monkeypatch):
    """ocr_cmd 非 None ⇒ 走外挂 provider, 不碰 winsdk。"""
    calls = []

    def _stub(img_url, cmd):
        calls.append((img_url, cmd))
        return ["测试剧名一号"], ["测试剧名一号"], None

    monkeypatch.setattr(xb, "_ocr_via_cmd", _stub)
    assert xb.ocr_chart_names(IMG_URL, ocr_cmd="c") == (
        ["测试剧名一号"], ["测试剧名一号"], None)
    assert calls == [(IMG_URL, "c")]


def test_c4_chart_names_positional_form_hits_same_branch(monkeypatch):
    calls = []
    monkeypatch.setattr(
        xb, "_ocr_via_cmd",
        lambda img_url, cmd: calls.append(cmd) or (["测试剧名一号"],
                                                   ["测试剧名一号"], None))
    assert xb.ocr_chart_names(IMG_URL, "c") == (
        ["测试剧名一号"], ["测试剧名一号"], None)
    assert calls == ["c"]


def test_c4_chart_names_passes_through_provider_error(monkeypatch):
    monkeypatch.setattr(xb, "_ocr_via_cmd",
                        lambda img_url, cmd: ([], [], "OCR_CMD_FAILED"))
    assert xb.ocr_chart_names(IMG_URL, ocr_cmd="c") == (
        [], [], "OCR_CMD_FAILED")


def test_c4_chart_names_falsy_cmd_falls_back_to_winsdk(monkeypatch):
    """分派是 `if ocr_cmd:` 真值判定(非 is not None) ⇒ 空串走内置 winsdk 路径。"""
    monkeypatch.setattr(xb, "_ocr_via_cmd",
                        lambda *a, **k: pytest.fail("空串不应走外挂 provider"))
    monkeypatch.setitem(sys.modules, "winsdk.windows.globalization", None)
    assert xb.ocr_chart_names(IMG_URL, ocr_cmd="") == (
        [], [], "OCR_UNAVAILABLE")


def test_c4_chart_names_signature_and_error_catalogue():
    sig = inspect.signature(xb.ocr_chart_names)
    assert list(sig.parameters) == ["img_url", "ocr_cmd"]
    assert sig.parameters["ocr_cmd"].default is None
    assert str(sig.return_annotation) == "tuple[list[str], list[str], str | None]"

    doc = xb.ocr_chart_names.__doc__ or ""
    for code in OCR_ERROR_CODES:
        assert code in doc
        # 裸码: 不含路径分隔符, 不把异常原文/内部路径带出去
        assert "/" not in code and "\\" not in code


# ================================ B1 ================================

@pytest.fixture()
def logdb(tmp_path, monkeypatch):
    """独立台账库: 每测试一个新 SQLite 文件, 零 MySQL 依赖(本机 MySQL 未起)。"""
    p = tmp_path / "t.sqlite3"
    monkeypatch.setenv("DRAMA85_RUNLOG_DB", str(p))
    return p


def test_b1_exports_and_constants():
    assert rl.__all__ == ["ALARM_CODES", "FAIL_STREAK_ALARM", "SHARE_POOL_SOURCES",
                          "STATUS_VALUES", "RunLogUnavailable", "check",
                          "fail_streak", "main", "recent", "record",
                          "runlog_path", "sources"]
    assert rl.STATUS_VALUES == ("success", "failed", "skipped")
    assert rl.ALARM_CODES == ("FAIL_STREAK", "PARSE_ZERO", "LINK_LOW", "STALE",
                              "SCHEMA_DRIFT", "SNAP_MISS")
    assert rl.FAIL_STREAK_ALARM == 2
    assert rl.STALE_HOURS == 26
    assert rl.LINK_MIN_TOTAL == 10
    assert rl.LINK_MIN_RATIO == 0.5
    assert rl.SHARE_POOL_SOURCES == ("share_pool_8510", "share_pool_8511")
    assert rl._STREAK_SCAN == 50
    assert set(rl._ALLOWED_SUFFIXES) == {".db", ".sqlite3"}


def test_b1_runlog_unavailable_is_runtime_error_with_bare_code():
    assert rl.RunLogUnavailable.code == "RUNLOG_UNAVAILABLE"
    assert [c.__name__ for c in rl.RunLogUnavailable.__mro__] == [
        "RunLogUnavailable", "RuntimeError", "Exception", "BaseException", "object"]


def test_b1_runlog_path_honors_env(logdb):
    assert rl.runlog_path() == logdb.resolve()


def test_b1_runlog_path_default_lives_next_to_module(monkeypatch):
    monkeypatch.delenv("DRAMA85_RUNLOG_DB", raising=False)
    p = rl.runlog_path()
    assert p.name == "drama85_runlog.sqlite3"
    assert p.parent.is_dir()


def test_b1_runlog_path_rejects_bad_suffix(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAMA85_RUNLOG_DB", str(tmp_path / "x.txt"))
    with pytest.raises(rl.RunLogUnavailable) as exc:
        rl.runlog_path()
    assert str(exc.value) == "台账路径后缀不在白名单: .txt"


def test_b1_runlog_path_rejects_suffixless(tmp_path, monkeypatch):
    """无后缀时消息回落到文件名(源码 `p.suffix or p.name`), 不给空串。"""
    monkeypatch.setenv("DRAMA85_RUNLOG_DB", str(tmp_path / "no-suffix"))
    with pytest.raises(rl.RunLogUnavailable) as exc:
        rl.runlog_path()
    assert str(exc.value) == "台账路径后缀不在白名单: no-suffix"


def test_b1_runlog_path_rejects_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAMA85_RUNLOG_DB", str(tmp_path))
    with pytest.raises(rl.RunLogUnavailable) as exc:
        rl.runlog_path()
    assert "台账路径是目录" in str(exc.value)


def test_b1_record_returns_incrementing_int(logdb):
    assert rl.record("s1", None, "success") == 1
    assert rl.record("s2", None, "skipped") == 2
    assert isinstance(rl.record("s2", None, "success"), int)


@pytest.mark.parametrize("bad", ["bogus", "SUCCESS", "", None])
def test_b1_record_rejects_illegal_status(logdb, bad):
    """大小写与空值一律拒 —— 台账是审计真值, 不接受「差不多」的 status。"""
    with pytest.raises(ValueError) as exc:
        rl.record("s1", None, bad)
    assert str(exc.value) == (
        f"非法 status={bad!r}, 只允许 success/failed/skipped")


def test_b1_record_counts_are_coerced_or_none(logdb):
    rid = rl.record("s1", None, "success", counts={"items": "7", "linked": "abc"})
    row = rl.recent(source="s1", limit=1)[0]
    assert row["run_id"] == rid
    assert row["items"] == 7
    assert row["linked"] is None


def test_b1_record_without_counts_leaves_metrics_null(logdb):
    rl.record("s2", None, "skipped")
    row = rl.recent(source="s2", limit=1)[0]
    assert row["status"] == "skipped"
    for col in ("items", "snap_new", "snap_dup", "linked", "unlinked",
                "error_code", "detail", "period", "url"):
        assert row[col] is None


def test_b1_recent_key_set_is_fourteen_columns(logdb):
    rl.record("s1", None, "success")
    row = rl.recent(limit=1)[0]
    # 字典序: snap_dup 在 snap_new 之前('d' < 'n'); DDL 列序则相反, 两者不可混用。
    assert sorted(row) == ["detail", "error_code", "finished_at", "items",
                           "linked", "period", "run_id", "snap_dup", "snap_new",
                           "source", "started_at", "status", "unlinked", "url"]


def test_b1_recent_is_newest_first_and_source_filtered(logdb):
    rl.record("s1", None, "success")
    rl.record("s2", None, "skipped")
    rl.record("s2", None, "success")
    assert [r["run_id"] for r in rl.recent()] == [3, 2, 1]
    assert len(rl.recent(source="s1")) == 1
    assert rl.recent(source="nope") == []


@pytest.mark.parametrize("limit,expect", [(0, 3), (-5, 1), (1, 1), (2, 2),
                                          (99999, 3), (None, 3), ("abc", 3),
                                          ("3", 3)])
def test_b1_recent_limit_clamping(logdb, limit, expect):
    """limit 夹取 1..1000; 非法值经 _int_or_none 回落默认 50 再被行数截断。"""
    for i in range(3):
        rl.record("s1", None, "success", counts={"items": i})
    assert len(rl.recent(limit=limit)) == expect


def test_b1_sources_is_dedup_and_sorted(logdb):
    rl.record("s2", None, "success")
    rl.record("s1", None, "success")
    rl.record("s2", None, "failed")
    assert rl.sources() == ["s1", "s2"]


def test_b1_fail_streak_stops_at_first_non_failed(logdb):
    rl.record("s3", None, "success")
    rl.record("s3", None, "failed")
    rl.record("s3", None, "failed")
    assert rl.fail_streak("s3") == 2

    rl.record("s3", None, "failed")
    assert rl.fail_streak("s3") == 3

    rl.record("s3", None, "skipped")
    assert rl.fail_streak("s3") == 0


def test_b1_fail_streak_unknown_source_is_zero(logdb):
    rl.record("s1", None, "failed")
    assert rl.fail_streak("never-ran") == 0


@pytest.mark.parametrize("raw,expect", INT_OR_NONE_CASES)
def test_b1_int_or_none(raw, expect):
    """非法值留 None 而不是崩(台账宁缺勿假, 不造数)。"""
    assert rl._int_or_none(raw) == expect


def test_b1_table_schema_and_single_index(logdb):
    rl.record("s1", None, "success")
    conn = sqlite3.connect(str(logdb))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(crawl_run)")]
        idx = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name='crawl_run'")]
        total = conn.execute("SELECT COUNT(*) FROM crawl_run").fetchone()[0]
    finally:
        conn.close()
    assert cols == ["run_id", "source", "url", "status", "started_at",
                    "finished_at", "items", "snap_new", "snap_dup", "linked",
                    "unlinked", "error_code", "detail", "period"]
    assert idx == ["idx_crawl_run_source"]
    assert total == 1


def test_b1_check_signature_is_keyword_only_contract_face():
    """只钉签名契约面; 六类告警阈值判定归 test_drama85_check.py(35 test)。"""
    sig = inspect.signature(rl.check)
    assert list(sig.parameters) == ["limit", "schema"]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY
               for p in sig.parameters.values())
    assert sig.parameters["limit"].default == 200
    assert sig.parameters["schema"].default is True
    assert str(sig.return_annotation) == "tuple[list[dict], int]"


def test_b1_check_returns_rows_and_exit_code_on_empty_ledger(logdb):
    """空台账 + 关掉 schema 探测(本机无 MySQL) ⇒ 只可能报共享池 SNAP_MISS。

    不断言具体告警条数(B2 阈值面), 只钉返回形态 (list[dict], int) 与
    「有告警 ⇒ 退出码 1 / 无告警 ⇒ 0」这条契约。
    """
    rows, code = rl.check(limit=10, schema=False)
    assert isinstance(rows, list)
    assert all(isinstance(r, dict) and set(r) == {"code", "source", "detail"}
               for r in rows)
    assert code == (1 if rows else 0)
    assert all(r["code"] in rl.ALARM_CODES for r in rows)
