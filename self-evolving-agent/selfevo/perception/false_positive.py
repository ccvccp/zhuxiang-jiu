# -*- coding: utf-8 -*-
"""误报治理四道手段 + GPU 空闲样本过滤夹具 (P1-7, 方案 §4.1「误报治理四道手段」)。

四道手段(蓝图逐字落地):
  ① 复现即证据 —— S1/S2 提升前必须在独立种子/独立数据子集上复现一次, 复现失败直接降级 S3
  ② 双探针交叉验证 —— 结构层与行为层互相印证, 单源告警一律降权
  ③ 反馈闭环学习 —— 门禁/人工裁决回写为缺陷标签, 按探针历史准确率做先验抑制
  ④ 告警预算 —— 每探针每周缺陷配额由历史准确率决定, 准确率下降自动缩配额

回归夹具: 4090D 压测「未过滤空闲 SM 样本 → 误报降频 67 个 → baseline 假 FAIL」案例
(4090D_baseline_bench_report.html 取证), 对应 metrics_caliber.v1.yaml
gpu_telemetry_idle_filter 口径。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# ---------------------------------------------------------------- GPU 空闲样本过滤
# 空闲判据(压测报告取证): SM 频率≈空闲档(210MHz 档) ∧ util=0% ∧ 温度∈空闲区间(28-34℃)
IDLE_SM_MHZ_MAX = 250     # 空闲档上界(210MHz 档 + 容差)
IDLE_UTIL_PCT = 0
IDLE_TEMP_C_RANGE = (25.0, 36.0)
DOWNCLOCK_MHZ_DROP = 210  # 相对基线的掉频幅度判定


def is_idle_sample(sm_mhz: float, util_pct: float, temp_c: float) -> bool:
    """metrics_caliber.v1.yaml §gpu_telemetry_idle_filter 的唯一实现。"""
    lo, hi = IDLE_TEMP_C_RANGE
    return (sm_mhz <= IDLE_SM_MHZ_MAX and util_pct == IDLE_UTIL_PCT
            and lo <= temp_c <= hi)


def split_idle_samples(samples: list[dict]) -> tuple[list[dict], int]:
    """把遥测样本分为 (活跃样本, 空闲样本数)。

    sample 字段: sm_mhz / util_pct / temp_c (多余字段原样保留)。
    未过滤直接判降频会把空闲样本(210MHz)误当掉频 —— 即「67 个假降频」案例的成因。
    """
    active, idle = [], 0
    for s in samples:
        if is_idle_sample(float(s.get("sm_mhz", 0)), float(s.get("util_pct", -1)),
                          float(s.get("temp_c", -999))):
            idle += 1
        else:
            active.append(s)
    return active, idle


def count_downclock(samples: list[dict], baseline_mhz: float) -> int:
    """活跃样本中相对基线掉频 ≥ DOWNCLOCK_MHZ_DROP 的个数(热降频判定)。"""
    return sum(1 for s in samples
               if baseline_mhz - float(s.get("sm_mhz", baseline_mhz)) >= DOWNCLOCK_MHZ_DROP)


# ---------------------------------------------------------------- ① 复现即证据
GRADE_DEMOTED = "S3"


def reproduction_gate(grade: str, reproductions: list[bool]) -> dict:
    """S1/S2 晋升前置: 独立复现列表中存在复现失败 → 降级 S3。

    reproductions: 每个元素为一次独立(种子/数据子集)复现的结果。
    空 S3/S4 直接放行(低等级不占复现成本)。
    """
    if grade not in ("S1", "S2"):
        return {"grade": grade, "demoted": False, "reason": "below_s2_no_gate"}
    if reproductions and all(reproductions):
        return {"grade": grade, "demoted": False, "reason": "reproduced"}
    return {"grade": GRADE_DEMOTED, "demoted": True,
            "reason": "reproduction_failed" if reproductions else "no_reproduction_attempt"}


# ---------------------------------------------------------------- ② 双探针交叉验证
SINGLE_SOURCE_FACTOR = 0.7     # 单源告警降权系数(蓝图: 单源告警一律降权)


def cross_validate(events: list[dict]) -> list[dict]:
    """按 (title, scope 关键字段) 分组; 仅一个 detector 来源 → score*0.7 并标记。

    events: 含 detector/scope/title 与 severity.score 的字典(DefectEvent.to_dict 形态即可)。
    返回携带 adjusted_score / single_source / corroborated_by 的新列表(不修改入参)。
    """
    groups: dict[tuple, set[str]] = {}
    for ev in events:
        key = (ev.get("title", ""), ev.get("scope", {}).get("hardware", ""),
               ev.get("scope", {}).get("sw", ""))
        groups.setdefault(key, set()).add(ev.get("detector", "unknown"))
    out = []
    for ev in events:
        key = (ev.get("title", ""), ev.get("scope", {}).get("hardware", ""),
               ev.get("scope", {}).get("sw", ""))
        detectors = sorted(groups[key])
        single = len(detectors) < 2
        score = float(ev.get("severity", {}).get("score", 0.0))
        out.append({**ev, "single_source": single,
                    "corroborated_by": detectors,
                    "adjusted_score": round(score * (SINGLE_SOURCE_FACTOR if single else 1.0), 4)})
    return out


# ---------------------------------------------------------------- ③ 反馈闭环学习
@dataclass
class FeedbackLedger:
    """按探针记录 TP/FP 裁决, 输出拉普拉斯平滑准确率与先验抑制因子。

    抑制因子供假设生成器的 P(success) 先验使用(方案 §4.3):
    accuracy 低 → 新告警更可能是误报 → 先验下压。冷启动(min_n 未满)不抑制。
    """
    min_n: int = 10
    records: dict[str, dict[int, int]] = field(default_factory=dict)  # detector -> {tp: x, fp: y}

    def record(self, detector: str, verdict: str) -> None:
        if verdict not in ("tp", "fp"):
            raise ValueError("verdict must be 'tp' or 'fp'")
        d = self.records.setdefault(detector, {"tp": 0, "fp": 0})
        d[verdict] += 1

    def accuracy(self, detector: str) -> float:
        d = self.records.get(detector, {"tp": 0, "fp": 0})
        tp, fp = d["tp"], d["fp"]
        return (tp + 1) / (tp + fp + 2)     # Laplace(1,2)

    def suppression_factor(self, detector: str) -> float:
        """1.0=不抑制; 准确率越低抑制越强(因子越小)。样本不足返回 1.0。"""
        d = self.records.get(detector)
        if not d or d["tp"] + d["fp"] < self.min_n:
            return 1.0
        return round(self.accuracy(detector), 4)

    def from_accuracy_ledger_rows(self, rows: list[dict]) -> None:
        """从 bugfix accuracy_ledger 表行引导历史(把 correct/incorrect 映射为 tp/fp)。

        rows 需含字段: scope(=探针/规则域), verdict(correct|incorrect)。
        """
        mapping = {"correct": "tp", "incorrect": "fp"}
        for r in rows:
            v = mapping.get(str(r.get("verdict", "")).lower())
            det = str(r.get("scope", "") or "unknown")
            if v:
                self.record(det, v)


# ---------------------------------------------------------------- ④ 告警预算
@dataclass
class AlarmBudget:
    """每探针每周缺陷配额 = base_quota × 该探针历史准确率; 超额告警被抑制并标记。

    蓝图: 「准确率下降自动缩配额」—— 通过把 accuracy 直接乘进配额实现。
    冷启动(无反馈记录)按 base_quota 全额放行(观察期不饿死新探针)。
    """
    base_quota: int = 20
    used: dict[tuple[str, str], int] = field(default_factory=dict)   # (detector, week) -> n
    ledger: FeedbackLedger | None = None

    def quota_for(self, detector: str) -> int:
        if self.ledger is None:
            return self.base_quota
        d = self.ledger.records.get(detector)
        if not d or d["tp"] + d["fp"] < self.ledger.min_n:
            return self.base_quota
        return max(1, round(self.base_quota * self.ledger.accuracy(detector)))

    def allow(self, detector: str, week: str) -> dict:
        key = (detector, week)
        used = self.used.get(key, 0)
        quota = self.quota_for(detector)
        if used < quota:
            self.used[key] = used + 1
            return {"allowed": True, "quota": quota, "remaining": quota - used - 1}
        return {"allowed": False, "quota": quota, "remaining": 0,
                "suppressed": True, "reason": "weekly_budget_exhausted"}
