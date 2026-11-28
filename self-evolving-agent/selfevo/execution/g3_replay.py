# -*- coding: utf-8 -*-
"""G3 影子/回放编排 (P3-14, 方案 §4.5 G3 + §九-14)。

判据(蓝图逐字): 线上流量回放, 主指标增益与 G2 **同号且衰减 <30%**;
载体 = bench_4090d 的 8 prompt 业务负载轮转(候选挂 tier=30/40 影子, 生产流量 tier=10 不受影响);
需 **2 个独立流量回放窗口**。

与 acceptance.engine 的关系: 引擎消费 gate_metrics["G3_shadow_replay"](缺数据判 not_run,
fail-closed); 本模块是「线上编排器侧」——把双窗口回放样本加工成该 gate 的 MetricSeries
与同号/衰减判据, attach 到 ChangeSpec 后交引擎复评。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from selfevo.acceptance.engine import MetricSeries

DECAY_LIMIT = 0.30          # 回放增益相对 G2 的最大允许衰减
MIN_WINDOWS = 2             # 两个独立回放窗口


@dataclass
class ReplayWindow:
    """单窗口回放样本: baseline=生产轨, candidate=影子轨, 同长度逐位配对。"""
    window_id: str
    samples: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    # samples 形如 {"ttft": {"baseline": [..], "candidate": [..]}, ...}

    def validate(self) -> None:
        for metric, pair in self.samples.items():
            b, c = pair.get("baseline", []), pair.get("candidate", [])
            if not b or not c:
                raise ValueError("窗口 %s 指标 %s 缺 baseline/candidate 样本" % (self.window_id, metric))
            if len(b) != len(c):
                raise ValueError("窗口 %s 指标 %s 两侧样本不配对" % (self.window_id, metric))


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def g3_verdict(g2_gain: dict[str, float], windows: list[ReplayWindow],
               higher_is_better: dict[str, bool] | None = None,
               decay_limit: float = DECAY_LIMIT) -> dict:
    """G3 专属判据: 与 G2 同号 ∧ 衰减<decay_limit ∧ 窗口数≥2。

    g2_gain: {metric: G2 离线增益(带符号, 正=改善后的方向由 higher_is_better 定义)}
      约定: g2_gain 一律记「改善幅度为正」; TTFT 这类下降型指标传入改善量(如 +12 表示降了12%)。
    higher_is_better: 指标原始值方向(默认 True; ttft 类传 False)。
    返回: {pass, per_metric:{metric:{replay_gain, decay_pct, same_sign}}, windows, reasons}
    """
    if len(windows) < MIN_WINDOWS:
        return {"pass": False, "reasons": ["WINDOWS_LT_2(需两个独立回放窗口, 当前 %d)" % len(windows)],
                "per_metric": {}, "windows": len(windows)}
    for w in windows:
        w.validate()
    hib = higher_is_better or {}
    per: dict[str, dict] = {}
    reasons: list[str] = []
    ok_all = True
    for metric, g2 in g2_gain.items():
        gains = []
        for w in windows:
            pair = w.samples.get(metric)
            if not pair:
                reasons.append("METRIC_MISSING:%s@%s" % (metric, w.window_id))
                ok_all = False
                continue
            b, c = _mean(pair["baseline"]), _mean(pair["candidate"])
            raw_delta = c - b
            # 统一为「改善为正」: 原始值越低越好的指标取反
            improved = raw_delta if hib.get(metric, True) else -raw_delta
            base_scale = abs(b) if b else 1.0
            gains.append(improved / base_scale * 100.0)      # 相对改善%
        if not gains:
            continue
        replay_gain = sum(gains) / len(gains)
        same_sign = (replay_gain > 0) == (g2 > 0)
        decay = 0.0 if abs(replay_gain) >= abs(g2) else 1.0 - abs(replay_gain) / abs(g2) if g2 else 1.0
        ok = same_sign and decay < decay_limit
        ok_all = ok_all and ok
        if not same_sign:
            reasons.append("SIGN_FLIP:%s(G2=%+.2f%% 回放=%+.2f%%)" % (metric, g2, replay_gain))
        elif decay >= decay_limit:
            reasons.append("DECAY:%s(%.1f%%≥%.0f%%, 离线增益未外推到线上)" % (metric, decay * 100, decay_limit * 100))
        per[metric] = {"replay_gain_pct": round(replay_gain, 4),
                       "decay_pct": round(decay * 100, 2), "same_sign": same_sign}
    return {"pass": ok_all and bool(per), "per_metric": per,
            "windows": len(windows), "reasons": reasons or ["OK"]}


def attach_to_changespec(spec, windows: list[ReplayWindow], gate_id: str = "G3_shadow_replay") -> dict:
    """把双窗口样本拼成引擎可消费的 gate_metrics(gate 级 MetricSeries, 逐窗口配对)。"""
    series: dict[str, MetricSeries] = {}
    metric_names: set[str] = set()
    for w in windows:
        metric_names.update(w.samples.keys())
    for name in metric_names:
        base, cand = [], []
        for w in windows:
            pair = w.samples.get(name)
            if pair:
                base.append(_mean(pair["baseline"]))
                cand.append(_mean(pair["candidate"]))
        series[name] = MetricSeries(baseline=base, candidate=cand)
    spec.gate_metrics[gate_id] = series
    return {"gate_id": gate_id, "metrics": sorted(series.keys()), "windows": len(series and windows)}
