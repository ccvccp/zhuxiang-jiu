"""门禁统计：配对 bootstrap 置信区间、配对 t 检验与 BH-FDR。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Sequence

import numpy as np

from selfevo.utils import paired_t_test


@dataclass
class PairedStats:
    n: int
    mean: float
    sd: float
    se: float
    ci_low: float
    ci_high: float
    ci_low_one_sided: float
    ci_high_one_sided: float
    p_value: float
    t_stat: float
    values: list[float]

    def to_dict(self) -> dict:
        return asdict(self)


def paired_stats(
    values: Sequence[float],
    *,
    n_boot: int = 4000,
    alpha: float = 0.05,
    seed: int = 0,
) -> PairedStats:
    arr = np.asarray(values, dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return PairedStats(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, [])
    mean = float(arr.mean())
    sd = float(arr.std(ddof=1)) if n > 1 else 0.0
    se = sd / np.sqrt(n) if n > 1 else 0.0
    if n == 1:
        return PairedStats(1, mean, 0.0, 0.0, mean, mean, mean, mean, 1.0, 0.0, arr.tolist())
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(n_boot, n))
    means = arr[idx].mean(axis=1)
    ci_low, ci_high = float(np.quantile(means, alpha / 2)), float(np.quantile(means, 1 - alpha / 2))
    ci_lo1, ci_hi1 = float(np.quantile(means, alpha)), float(np.quantile(means, 1 - alpha))
    if se > 0:
        test = paired_t_test(arr.tolist(), [0.0] * n)
        p_value, t_stat = float(test.p), float(test.t)
    else:
        # 退化情形：所有配对差值相同。非零恒定差视为确定性改进/退化。
        p_value = 0.0 if abs(mean) > 1e-12 else 1.0
        t_stat = float("inf") if abs(mean) > 1e-12 else 0.0
    return PairedStats(
        n=n,
        mean=mean,
        sd=sd,
        se=float(se),
        ci_low=ci_low,
        ci_high=ci_high,
        ci_low_one_sided=ci_lo1,
        ci_high_one_sided=ci_hi1,
        p_value=min(max(p_value, 0.0), 1.0),
        t_stat=t_stat,
        values=arr.tolist(),
    )


def bh_fdr(p_values: Sequence[float], q: float = 0.05) -> dict[str, list[float] | list[bool]]:
    """Benjamini-Hochberg 校正；返回 q 值与逐项拒绝标记。"""
    p = np.asarray(p_values, dtype=np.float64)
    m = len(p)
    if m == 0:
        return {"p_values": [], "q_values": [], "rejected": []}
    order = np.argsort(p)
    ranked = p[order]
    raw_q = ranked * m / np.arange(1, m + 1)
    q_values_sorted = np.minimum.accumulate(raw_q[::-1])[::-1]
    q_values = np.empty(m)
    q_values[order] = np.clip(q_values_sorted, 0.0, 1.0)
    rejected = q_values <= q
    return {
        "p_values": p.tolist(),
        "q_values": q_values.tolist(),
        "rejected": rejected.tolist(),
    }
