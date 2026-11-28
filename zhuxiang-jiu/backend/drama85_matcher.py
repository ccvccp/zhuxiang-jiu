"""85号·清洗与跨源合并(Day5, docs/短剧榜单采集持久化落地方案.md)

输入现状: drama 主表 215 部(share 池) + 快照 69 条(xinbang 29 / dataeye 16 / kuaishou 24, drama_id 全 NULL)。

匹配链(由强到弱):
  L1 精确: norm(快照剧名) == norm(主表剧名) → 自动补链
  L2 跨源建行: 同一 norm 名出现在 ≥2 个独立 source 的快照 → 新建主表行(main_platform=multi)
               并互链其全部快照——「同一部剧在不同榜单」的真正合并(实证: 莞东风云/步步登阶
               同时现身新榜周榜与 DataEye 红果/热力榜)
  L3 复核队列: 与主表 containment(≥4字,长度差≤3) 或相似度 0.70~0.90 → 只报告不自动链
               (实证: 《二嫁有喜》(dataeye) vs 《二嫁》(池)——两字之差, 可能同名不同剧, 留人工)

清洗审计: 主表 norm 名重复检查 / 剧名空白残留 / is_ai_drama 与西瓜 AI 带样本抽检。

用法:
  python drama85_matcher.py --report   # 只输出报告不落库
  python drama85_matcher.py --run      # 执行 L1 补链 + L2 建行互链(L3 永远只报告)
"""
from __future__ import annotations

import argparse
import io
import re
import sys
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

from sqlalchemy import func, select

from db import get_session
from models import Drama, DramaRankSnapshot

FUZZY_LO, FUZZY_HI = 0.70, 0.90     # L3 复核带(≥0.90 才可自动, 当前样本无命中故全走复核)
CONTAIN_MIN, CONTAIN_DIFF = 4, 3     # containment 下限/长度差上限


# ---------- C2 归一: 不可见字符清理 + 别名表 + 季号记法统一 ----------

# 不可见字符: OCR 与各榜 SSR 页夹带的控制符/零宽/不换行空白。Python 的 \s 只覆盖
# [\t\n\r\f\v ] 与 \x1c-\x1f, 下面这些会**穿过**归一, 让「肉眼同名」的两条剧名判
# 不等 ⇒ L1 精确链静默漏链(台账只表现为 unlinked 偏高, 与真·不同剧无法区分)。
_INVISIBLE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u00a0\u1680\u2000-\u200f"
    r"\u2028\u2029\u202f\u205f\ufeff\ufff9-\ufffb]")

# 全角 ASCII(！-～) → 半角: 榜单排版与 OCR 常把数字/字母打成全角,
# 「第２季」与「第2季」不折叠则跨榜同名判不等。
_FULLWIDTH = {i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)}

# 别名表(单一真值源): 只做「同一字符的不同记法」归一, **不做语义同义合并** ——
# 后者会把同名不同剧误链(实证: 《二嫁有喜》(dataeye) vs 《二嫁》(池), 见 L3 复核带)。
# 只收全角 ASCII 折叠覆盖不到的码位; 长键先替换, 防子串截断。
ALIASES: tuple[tuple[str, str], ...] = (
    ("・", "·"), ("•", "·"), ("‧", "·"),      # 点号三形 → 统一中点(随后被标点类清掉)
    ("﹕", "："), ("︰", "："),                # 竖排冒号 → 全角冒号
    ("―", "-"),                                 # 破折号 → ASCII 连字符(随后被标点类清掉)
)

# 季号记法 → 统一「第N季」/「第N部」(N 为阿拉伯数字)。
# ★ 季数必须**保留**(C2): 《X》与《X第二季》是两部独立作品, 抹掉季号会让跨季快照互链
#   到同一主行, 榜单出现「同一部剧同时占两个名次」。
#   实证: 更新日志「42 季长寿 IP」——《谁说没灵根不能修仙的？之无灵证道》入池 78 集为
#   无季数版, 而 djgc 快照早已观测其第 40/41/42 季三季同榜, L3 复核正确拦截季数差异留人工。
# 记法必须归一: 各榜分别写 第二季 / 第2季 / S2 / 2季, 不归一则 L1 精确链漏链。
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_SEASON_RE = re.compile(
    r"第([一二两三四五六七八九十\d]{1,3})([季部])|([Ss])(\d{1,2})|(\d{1,2})季")


def _cn2int(s: str) -> int | None:
    """中文数字→整数(一~九十九/阿拉伯直转); 不识别返回 None —— 不猜值。"""
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        return (_CN_NUM.get(a, 1) if a else 1) * 10 + (_CN_NUM.get(b, 0) if b else 0)
    return _CN_NUM.get(s)


def _season_repl(m: re.Match) -> str:
    """季号三记法 → 「第N季」/「第N部」; 中文数字转不动则原样返回。"""
    if m.group(1):                                  # 第N季 / 第N部
        n = _cn2int(m.group(1))
        return f"第{n}{m.group(2)}" if n else m.group(0)
    if m.group(3):                                  # S2 / s2 → 第2季
        return f"第{m.group(4)}季"
    return f"第{m.group(5)}季"                      # 2季 → 第2季


def norm(s: str) -> str:
    """规范化: 清不可见字符 → 折全角 → 别名表 → 季号归一 → 去标点空白。

    季号只归一**记法**不抹除(见 _SEASON_RE 注释): 归一后「第二季」==「第2季」,
    但两者都 != 无季号版本 —— 这是季数保留的硬约束, 由测试钉死。
    """
    s = _INVISIBLE.sub("", s).translate(_FULLWIDTH)
    for a, b in ALIASES:
        s = s.replace(a, b)
    s = _SEASON_RE.sub(_season_repl, s)
    return re.sub(r"[\s\u3000：:，,．.·！!？?《》「」''\"\"'（）()【】\[\]-]+", "", s)


# ---------- 审计 ----------

def audit() -> dict:
    st = {"pool": 0, "pool_norm_dup": [], "snap": 0, "snap_blank": 0, "ai_rows": []}
    with get_session() as s:
        pool = s.execute(select(Drama.drama_id, Drama.drama_name, Drama.main_platform,
                                Drama.is_ai_drama)).all()
        st["pool"] = len(pool)
        seen: dict[str, str] = {}
        for did, name, plat, is_ai in pool:
            n = norm(name)
            if n in seen:
                st["pool_norm_dup"].append((name, seen[n]))
            else:
                seen[n] = name
            if name != name.strip():
                st["snap_blank"] += 1
            if is_ai:
                st["ai_rows"].append((name, plat))
        st["snap"] = s.execute(select(func.count()).select_from(DramaRankSnapshot)).scalar()
    return st


# ---------- 匹配 ----------

def match(do_run: bool) -> dict:
    out = {"l1_linked": 0, "l2_created": 0, "l2_linked": 0,
           "l3_review": [], "cross_pairs": []}
    now = datetime.now()
    with get_session() as s:
        pool = s.execute(select(Drama)).scalars().all()
        pool_n = {norm(d.drama_name): d for d in pool}
        snaps = s.execute(select(DramaRankSnapshot).where(
            DramaRankSnapshot.drama_id.is_(None))).scalars().all()

        # L1 精确
        for sn in snaps:
            d = pool_n.get(norm(sn.drama_name))
            if d is not None:
                sn.drama_id = d.drama_id
                d.last_seen_at = now
                out["l1_linked"] += 1

        # L2 跨源建行(≥2 独立 source 同 norm 名)
        by_norm: dict[str, list] = defaultdict(list)
        for sn in snaps:
            by_norm[norm(sn.drama_name)].append(sn)
        for n, group in by_norm.items():
            srcs = sorted({sn.source for sn in group})
            if len(srcs) < 2:
                continue
            if n in pool_n:          # 已有主表行(理论上 L1 已链) 跳过
                continue
            best_name = max((sn.drama_name for sn in group), key=len)
            row = Drama(drama_name=best_name, main_platform="multi",
                        platforms=",".join(srcs), status="new",
                        first_seen_at=now, last_seen_at=now)
            s.add(row)
            s.flush()
            for sn in group:
                sn.drama_id = row.drama_id
                out["l2_linked"] += 1
            out["l2_created"] += 1
            out["cross_pairs"].append((best_name, srcs))

        # L3 复核队列(只报告): 剩余未链快照 vs 主表
        remain = [sn for sn in snaps if sn.drama_id is None]
        for sn in remain:
            nn = norm(sn.drama_name)
            cand = None
            for pn, d in pool_n.items():
                if (min(len(nn), len(pn)) >= CONTAIN_MIN
                        and (nn in pn or pn in nn)
                        and abs(len(nn) - len(pn)) <= CONTAIN_DIFF):
                    cand = ("contain", 1.0, d.drama_name)
                    break
            if cand is None:
                best, br = None, 0.0
                for pn, d in pool_n.items():
                    r = SequenceMatcher(None, nn, pn).ratio()
                    if r > br:
                        br, best = r, d.drama_name
                if best and FUZZY_LO <= br < FUZZY_HI:
                    cand = ("fuzzy", round(br, 3), best)
            if cand:
                out["l3_review"].append((sn.source, sn.drama_name, cand[0], cand[1], cand[2]))

        if not do_run:
            s.rollback()
            return out

        # AI 标注反哺(2026-10-15): sdc_ai 快照互链的主行 → is_ai_drama=True。
        # 依据: SceneTrace「AI 短剧」分类=站方定义级「AI 生成的漫剧非实拍」
        # (榜首详情页 FAQ/JSON-LD genre["AI漫剧"] 实证, 见 docs/AI榜与红果漫剧池关联分析.md)
        ai_ids = {sn.drama_id for sn in s.execute(select(DramaRankSnapshot.drama_id)
                   .where(DramaRankSnapshot.source == "sdc_ai",
                          DramaRankSnapshot.drama_id.isnot(None))).all()}
        if ai_ids:
            rows = s.execute(select(Drama).where(
                Drama.drama_id.in_(ai_ids), Drama.is_ai_drama.is_(False))).scalars().all()
            for d in rows:
                d.is_ai_drama = True
            out["ai_flagged"] = len(rows)
        else:
            out["ai_flagged"] = 0
    return out


def report(st: dict, m: dict) -> bool:
    print("== 清洗审计 ==")
    print("pool=%d snapshots=%d 主表norm重复合对=%d 剧名空白残留=%d" % (
        st["pool"], st["snap"], len(st["pool_norm_dup"]), st["snap_blank"]))
    for a, b in st["pool_norm_dup"]:
        print("  DUP? %s <-> %s" % (a, b))
    print("is_ai_drama 行(%d): %s" % (len(st["ai_rows"]),
          ", ".join("%s[%s]" % (n, p) for n, p in st["ai_rows"])))
    print("\n== 匹配结果 ==")
    print("L1 精确补链=%d" % m["l1_linked"])
    print("L2 跨源建行=%d 互链快照=%d" % (m["l2_created"], m["l2_linked"]))
    for name, srcs in m["cross_pairs"]:
        print("  CROSS %s <= %s" % (name, srcs))
    print("L3 复核队列=%d" % len(m["l3_review"]))
    for src, name, kind, score, target in m["l3_review"]:
        print("  REVW [%s] %s %s(%.2f) ~~ %s" % (src, name, kind, score, target))
    # 验收: 复核队列 < 10% 快照总量; L2 跨源对人工可核(打印即证据)
    ok = len(m["l3_review"]) < st["snap"] * 0.10
    print("\nDAY5_ACCEPT_%s (复核队列 %d/%d = %.1f%% < 10%%)" % (
        "OK" if ok else "FAIL", len(m["l3_review"]), st["snap"],
        100.0 * len(m["l3_review"]) / max(1, st["snap"])))
    return ok


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="85号 清洗与跨源合并")
    ap.add_argument("--run", action="store_true", help="执行落库(L1+L2)")
    ap.add_argument("--report", action="store_true", help="只报告")
    args = ap.parse_args()
    if not (args.run or args.report):
        ap.print_help()
        raise SystemExit(2)
    st = audit()
    m = match(do_run=args.run)
    # 退出码接 report() 的验收判定(原写法 `0 if True else 1` 是死代码, 恒 0 ⇒
    # DAY5_ACCEPT_FAIL 也报成功)。与 media/xinbang 的 `0 if verify() else 1` 同口径。
    raise SystemExit(0 if report(st, m) else 1)
