"""通用工具：随机种子、数值统计、假设检验、矩阵谱指标与 JSON 序列化。

本模块只依赖标准库与 NumPy，保证整个项目可离线复现。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

# --------------------------------------------------------------------------- #
# 随机数 / 计时
# --------------------------------------------------------------------------- #


def make_rng(seed: int | None = None) -> np.random.Generator:
    """创建独立的 NumPy 随机数生成器（不污染全局状态）。"""
    return np.random.default_rng(seed)


def derive_seed(base: int, *keys: int | str) -> int:
    """由基础种子与若干键派生稳定子种子（跨进程可复现）。"""
    h = 2166136261
    for key in keys:
        if isinstance(key, str):
            for ch in key.encode("utf-8"):
                h = ((h ^ ch) * 16777619) & 0xFFFFFFFF
        else:
            for byte in int(key).to_bytes(8, "little", signed=True):
                h = ((h ^ byte) * 16777619) & 0xFFFFFFFF
    return (h ^ (base * 2654435761)) & 0x7FFFFFFF


class Timer:
    """轻量计时上下文。"""

    def __init__(self) -> None:
        self.elapsed = 0.0

    def __enter__(self) -> "Timer":
        self._t0 = time.perf_counter()
        return self

    def __exit__(self, *exc: object) -> None:
        self.elapsed = time.perf_counter() - self._t0


# --------------------------------------------------------------------------- #
# 基础数值
# --------------------------------------------------------------------------- #


def softmax(logits: np.ndarray, axis: int = -1) -> np.ndarray:
    z = logits - np.max(logits, axis=axis, keepdims=True)
    e = np.exp(z)
    return e / np.sum(e, axis=axis, keepdims=True)


def sigmoid(x: np.ndarray) -> np.ndarray:
    out = np.empty_like(x, dtype=np.float64)
    pos = x >= 0
    out[pos] = 1.0 / (1.0 + np.exp(-x[pos]))
    ex = np.exp(x[~pos])
    out[~pos] = ex / (1.0 + ex)
    return out


def one_hot(y: np.ndarray, num_classes: int) -> np.ndarray:
    out = np.zeros((len(y), num_classes), dtype=np.float64)
    out[np.arange(len(y)), y] = 1.0
    return out


def mean(values: Sequence[float]) -> float:
    return float(np.mean(values)) if len(values) else 0.0


def std(values: Sequence[float]) -> float:
    return float(np.std(values, ddof=1)) if len(values) > 1 else 0.0


def clamp(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


# --------------------------------------------------------------------------- #
# 矩阵谱指标（用于结构冗余 / 梯度分析）
# --------------------------------------------------------------------------- #


def effective_rank(matrix: np.ndarray) -> float:
    """Roy & Vetterli 有效秩：exp(奇异值归一化分布的熵)。"""
    if matrix.size == 0:
        return 0.0
    s = np.linalg.svd(matrix, compute_uv=False)
    s = s[s > 1e-12]
    if s.size == 0:
        return 0.0
    p = s / s.sum()
    return float(np.exp(-np.sum(p * np.log(p))))


def stable_rank(matrix: np.ndarray) -> float:
    """稳定秩：||A||_F^2 / ||A||_2^2，对异常值稳健。"""
    if matrix.size == 0:
        return 0.0
    fro2 = float(np.sum(matrix * matrix))
    spectral = float(np.linalg.norm(matrix, 2))
    if spectral <= 1e-12:
        return 0.0
    return fro2 / (spectral * spectral)


def participation_ratio(singular_values: np.ndarray) -> float:
    s = singular_values[singular_values > 1e-12]
    if s.size == 0:
        return 0.0
    return float(s.sum() ** 2 / np.sum(s**2))


# --------------------------------------------------------------------------- #
# 统计检验（无 SciPy 依赖）
# --------------------------------------------------------------------------- #


def _betacf(a: float, b: float, x: float, max_iter: int = 300, eps: float = 3e-14) -> float:
    """正则化不完全 Beta 函数的连分式展开（Numerical Recipes）。"""
    fpmin = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """正则化不完全 Beta 函数 I_x(a, b)。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_beta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(ln_beta + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: int) -> float:
    """学生 t 分布 CDF。"""
    x = df / (df + t * t)
    tail = 0.5 * betainc(df / 2.0, 0.5, x)
    return 1.0 - tail if t >= 0 else tail


@dataclass
class TTestResult:
    t: float
    p: float
    df: int
    mean_diff: float
    ci_low: float
    ci_high: float
    cohen_d: float
    n: int

    def as_dict(self) -> dict[str, float | int]:
        return {
            "t": self.t,
            "p": self.p,
            "df": self.df,
            "mean_diff": self.mean_diff,
            "ci95_low": self.ci_low,
            "ci95_high": self.ci_high,
            "cohen_d": self.cohen_d,
            "n": self.n,
        }


def paired_t_test(a: Sequence[float], b: Sequence[float], alpha: float = 0.05) -> TTestResult:
    """配对 t 检验（a - b），返回均值差、95% 置信区间与 Cohen's d。"""
    va = np.asarray(a, dtype=np.float64)
    vb = np.asarray(b, dtype=np.float64)
    if va.shape != vb.shape or va.size < 2:
        raise ValueError("配对样本长度必须一致且不少于 2")
    diff = va - vb
    n = diff.size
    md = float(diff.mean())
    sd = float(diff.std(ddof=1))
    se = sd / math.sqrt(n) if sd > 0 else 0.0
    t = md / se if se > 0 else 0.0
    df = n - 1
    p = 2.0 * (1.0 - t_cdf(abs(t), df)) if se > 0 else 1.0
    tcrit = _t_critical(df, 1.0 - alpha / 2.0) if se > 0 else 0.0
    d = md / sd if sd > 0 else 0.0
    return TTestResult(t, float(min(max(p, 0.0), 1.0)), df, md, md - tcrit * se, md + tcrit * se, d, n)


def _t_critical(df: int, q: float) -> float:
    """二分法求 t 分位数，避免额外依赖。"""
    lo, hi = 0.0, 200.0
    for _ in range(120):
        mid = 0.5 * (lo + hi)
        if t_cdf(mid, df) < q:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def bootstrap_ci(
    values: Sequence[float], n_boot: int = 4000, alpha: float = 0.05, seed: int = 0
) -> tuple[float, float, float]:
    """样本均值的 Bootstrap 置信区间，返回 (mean, low, high)。"""
    arr = np.asarray(values, dtype=np.float64)
    if arr.size == 0:
        return 0.0, 0.0, 0.0
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, arr.size, size=(n_boot, arr.size))
    means = arr[idx].mean(axis=1)
    return float(arr.mean()), float(np.quantile(means, alpha / 2)), float(np.quantile(means, 1 - alpha / 2))


def spearman_rho(x: Sequence[float], y: Sequence[float]) -> float:
    """Spearman 秩相关（平均秩处理并列）。"""
    a = _rankdata(np.asarray(x, dtype=np.float64))
    b = _rankdata(np.asarray(y, dtype=np.float64))
    if a.std() == 0 or b.std() == 0:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def _rankdata(x: np.ndarray) -> np.ndarray:
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty(len(x), dtype=np.float64)
    ranks[order] = np.arange(1, len(x) + 1, dtype=np.float64)
    # 平均秩
    sorted_x = x[order]
    i = 0
    while i < len(x):
        j = i
        while j + 1 < len(x) and sorted_x[j + 1] == sorted_x[i]:
            j += 1
        if j > i:
            ranks[order[i : j + 1]] = (i + j + 2) / 2.0
        i = j + 1
    return ranks


def r2_score(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    yt = np.asarray(y_true, dtype=np.float64)
    yp = np.asarray(y_pred, dtype=np.float64)
    ss_res = float(np.sum((yt - yp) ** 2))
    ss_tot = float(np.sum((yt - yt.mean()) ** 2))
    return 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0


def mae(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    return float(np.mean(np.abs(np.asarray(y_true) - np.asarray(y_pred))))


def rmse(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    return float(np.sqrt(np.mean((np.asarray(y_true) - np.asarray(y_pred)) ** 2)))


# --------------------------------------------------------------------------- #
# 文件 / JSON
# --------------------------------------------------------------------------- #


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def to_jsonable(obj: Any) -> Any:
    """递归地把 NumPy / Path / dataclass 转成可 JSON 序列化的对象。"""
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (np.floating, np.integer)):
        return obj.item()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_jsonable(obj.to_dict())
    if hasattr(obj, "__dataclass_fields__"):
        return {f: to_jsonable(getattr(obj, f)) for f in obj.__dataclass_fields__}
    return obj


def write_json(path: str | Path, payload: Any) -> Path:
    p = Path(path)
    ensure_dir(p.parent)
    p.write_text(json.dumps(to_jsonable(payload), ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


@dataclass
class RunningStats:
    """在线均值/方差（Welford），用于探针聚合。"""

    n: int = 0
    mean: float = 0.0
    m2: float = 0.0

    def update(self, x: float | np.ndarray) -> None:
        arr = np.asarray(x, dtype=np.float64).ravel()
        for v in arr:
            self.n += 1
            delta = float(v) - self.mean
            self.mean += delta / self.n
            self.m2 += delta * (float(v) - self.mean)

    @property
    def variance(self) -> float:
        return self.m2 / (self.n - 1) if self.n > 1 else 0.0

    @property
    def std(self) -> float:
        return math.sqrt(self.variance)


def format_pct(x: float, digits: int = 1) -> str:
    return f"{100.0 * x:.{digits}f}%"


def safe_ratio(a: float, b: float, default: float = 0.0) -> float:
    return a / b if b not in (0, 0.0) else default


def chunked(seq: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]
