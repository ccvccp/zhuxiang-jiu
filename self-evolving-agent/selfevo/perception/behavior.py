# -*- coding: utf-8 -*-
"""行为层探针 (P1-5, 方案 §4.1 行为层 / §3.2 L2)。

职责: 接入既有轨迹源(bugfix 捕获库 / channels-bot 发布日志), 产出
  ① 失败模式簇 —— 规则粗分 + TF-IDF(char n-gram, 中文友好) + HDBSCAN 细分, 簇可命名
  ② 能力剖面 —— 任务域×难度 成功率 + Wilson 95% CI(样本不足如实标注)
  ③ 系统性判据 —— 样本量≥n_min ∧ 跨≥k个任务域 ∧ 时间上(≥2个自然日)稳定复现, 三条齐才判系统性

轨迹源映射(诚实口径, 宁可粗不可假):
  bugfix.pending_learnings:
    gate_fail        → fail(机器裁决)
    explicit_reject  → fail(用户显式拒绝)
    manual_edit done → fail(AI 产出被人工修正)
    manual_edit invalid → success(修正被判无意义, AI 原产出成立)
    manual_edit pending/fail → 跳过(未裁决不入统计)
  channels-bot *_run.log: 含 *_DONE/*_OK 标记 → success; 含 ERROR/Traceback/guard: false → fail

依赖: sklearn(TF-IDF + HDBSCAN) —— ECS/PC 均已就位。
"""
from __future__ import annotations

import math
import re
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

DEFAULT_MIN_N = 8          # 系统性判据: 最小样本量
DEFAULT_K_DOMAINS = 2      # 系统性判据: 最少跨域数
DEFAULT_MIN_DAYS = 2       # 系统性判据: 最少复现自然日
PROFILE_MIN_N = 5          # 能力剖面: 低于此样本量的格子标注 insufficient

_DONE_MARK = re.compile(r"\b([A-Z][A-Z0-9_]{2,})_(DONE|OK)\b")
_FAIL_MARK = re.compile(r"ERROR|Traceback|FAIL|guard:\s*false|发布失败", re.I)
_PLATFORM = re.compile(r"^(bili|douyin|xhs|kuaishou|toutiao|xigua|weibo)")


@dataclass
class Trace:
    trace_id: str
    source: str                 # bugfix | channels_bot | generic
    task_domain: str            # 路由/服务/仓储/平台名...
    difficulty: str             # api/service/repo/platform/simple...
    outcome: str                # success | fail
    reason: str = ""
    text: str = ""              # 供聚类嵌入的文本
    ts: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- 适配器
def _domain_of_path(file_path: str) -> str:
    """按后端分层目录归域: routes→api, services→service, repositories→repo, 其余按扩展名。"""
    parts = [p.lower() for p in (file_path or "").replace("\\", "/").split("/") if p]
    for key, dom in (("routes", "api"), ("services", "service"),
                     ("repositories", "repo"), ("tests", "test")):
        if key in parts:
            return dom
    if parts:
        ext = parts[-1].rsplit(".", 1)[-1]
        return ext if ext else "misc"
    return "misc"


def from_bugfix_sqlite(db_path: Path) -> list[Trace]:
    rows = sqlite3.connect(str(db_path)).execute(
        "SELECT id, file_path, type, status, human_correction, context, error, created_at "
        "FROM pending_learnings").fetchall()
    traces = []
    for rid, fp, typ, status, human, context, error, created in rows:
        domain = _domain_of_path(fp or "")
        reason = (error or context or "")[:200]
        text = (human or context or error or "")[:2000]
        if typ == "gate_fail":
            outcome = "fail"
        elif typ == "explicit_reject":
            outcome = "fail"
        elif typ == "manual_edit" and status == "done":
            outcome = "fail"                 # 被人工修正
            reason = reason or "human_correction"
        elif typ == "manual_edit" and status == "invalid":
            outcome = "success"              # 修正无意义 → AI 原产出成立
        else:
            continue                          # pending/未裁决不入统计
        traces.append(Trace(f"bf-{rid}", "bugfix", domain, domain, outcome, reason, text,
                            (created or "")[:10]))
    return traces


def parse_channels_log(path: Path) -> Trace | None:
    """单条 *_run.log → 一条 Trace; 无成功/失败标记的日志返回 None(宁缺毋滥)。"""
    name = path.stem
    m = _PLATFORM.match(name)
    platform = m.group(1) if m else "other"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if not lines:
        return None
    done = any(_DONE_MARK.search(ln) for ln in lines)
    failed = any(_FAIL_MARK.search(ln) for ln in lines)
    if not done and not failed:
        return None
    reason = next((ln.strip()[:200] for ln in lines if _FAIL_MARK.search(ln)), "")
    return Trace(f"cb-{name}", "channels_bot", platform, "platform",
                 "fail" if (failed and not done) else "success",
                 reason, "\n".join(lines)[:2000], datetime.fromtimestamp(
                     path.stat().st_mtime).strftime("%Y-%m-%d"))


def from_channels_bot_logs(dir_path: Path, pattern: str = "*_run.log") -> list[Trace]:
    out = []
    for p in sorted(Path(dir_path).glob(pattern)):
        t = parse_channels_log(p)
        if t:
            out.append(t)
    return out


# ---------------------------------------------------------------- 统计工具
def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson 区间(小样本成功率必用, 禁止裸除法冒充置信区间)。"""
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def capability_profile(traces: list[Trace]) -> list[dict]:
    cells: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])  # [success, total]
    for t in traces:
        c = cells[(t.task_domain, t.difficulty)]
        c[1] += 1
        if t.outcome == "success":
            c[0] += 1
    out = []
    for (dom, diff), (succ, total) in sorted(cells.items()):
        lo, hi = wilson_ci(succ, total)
        out.append({"task_domain": dom, "difficulty": diff, "n": total,
                    "success_rate": round(succ / total, 4),
                    "wilson95": [round(lo, 4), round(hi, 4)],
                    "sufficient_sample": total >= PROFILE_MIN_N})
    return out


# ---------------------------------------------------------------- 失败模式聚类
def cluster_failures(traces: list[Trace], min_cluster_size: int = 3) -> list[dict]:
    """失败轨迹: 规则粗分(域) + TF-IDF char n-gram + HDBSCAN 细分 → 可命名簇。

    返回每簇: cluster_id(-1=噪声), size, share, top_terms(簇内高频特征词),
    domains, days, systematic(系统性判据)。无 sklearn 时抛 ImportError(fail-closed, 不静默)。
    """
    fails = [t for t in traces if t.outcome == "fail" and (t.text or t.reason)]
    if len(fails) < max(min_cluster_size, 2):
        return []
    from sklearn.cluster import HDBSCAN
    from sklearn.feature_extraction.text import TfidfVectorizer

    corpus = [f"{t.reason}\n{t.text}"[:2000] for t in fails]
    vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), min_df=2, max_features=5000)
    X = vec.fit_transform(corpus)
    labels = HDBSCAN(min_cluster_size=min_cluster_size, metric="euclidean",
                     copy=True).fit_predict(X.toarray())
    names = vec.get_feature_names_out()

    clusters = []
    total_fail = len(fails)
    for cid in sorted(set(labels)):
        idx = [i for i, l in enumerate(labels) if l == cid]
        members = [fails[i] for i in idx]
        # 簇命名: 簇内均值 tf-idf 最高的特征词(去包含关系的冗余)
        scores = (X[idx].toarray().mean(axis=0) if idx else X.toarray().mean(axis=0))
        top = sorted(zip(names, scores), key=lambda kv: -kv[1])[:40]
        picked: list[str] = []
        for term, _s in top:
            if not any(term in p or p in term for p in picked):
                picked.append(term)
            if len(picked) >= 6:
                break
        days = sorted({t.ts for t in members if t.ts})
        clusters.append({
            "cluster_id": int(cid),
            "size": len(members),
            "share": round(len(members) / total_fail, 4),
            "top_terms": picked,
            "domains": sorted({t.task_domain for t in members}),
            "days": days,
            "systematic": is_systematic(members),
            "trace_ids": [t.trace_id for t in members][:20],
        })
    return sorted(clusters, key=lambda c: -c["size"])


def is_systematic(members: list[Trace], n_min: int = DEFAULT_MIN_N,
                  k_domains: int = DEFAULT_K_DOMAINS, min_days: int = DEFAULT_MIN_DAYS) -> bool:
    """系统性判据三条件(蓝图: 抑制误报的核心闸门): 样本量 ∧ 跨域 ∧ 时间稳定。"""
    if len(members) < n_min:
        return False
    if len({t.task_domain for t in members}) < k_domains:
        return False
    days = {t.ts[:10] for t in members if t.ts}
    return len(days) >= min_days


# ---------------------------------------------------------------- 报告
def build_behavior_report(traces: list[Trace]) -> dict:
    fails = sum(1 for t in traces if t.outcome == "fail")
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "total_traces": len(traces),
        "fail_traces": fails,
        "by_source": dict(sorted(_count_by(t.source for t in traces).items())),
        "capability_profile": capability_profile(traces),
        "failure_clusters": cluster_failures(traces),
        "criteria": {"min_n": DEFAULT_MIN_N, "k_domains": DEFAULT_K_DOMAINS,
                     "min_days": DEFAULT_MIN_DAYS, "profile_min_n": PROFILE_MIN_N},
    }


def _count_by(seq):
    d: dict[str, int] = defaultdict(int)
    for x in seq:
        d[x] += 1
    return d
