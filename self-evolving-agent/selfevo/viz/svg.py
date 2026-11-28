"""极简 SVG 图表生成器（无 Matplotlib 依赖），用于实验报告与 HTML 仪表盘。"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import Iterable, Sequence

PALETTE = ["#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed", "#0891b2", "#db2777", "#4b5563"]
FONT = "Segoe UI, Noto Sans SC, PingFang SC, Microsoft YaHei, sans-serif"


def _fmt(value: float) -> str:
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    if abs(value) >= 10:
        return f"{value:.1f}"
    if abs(value) >= 0.01:
        return f"{value:.3f}"
    return f"{value:.4f}"


@dataclass
class Series:
    label: str
    values: Sequence[float]
    color: str = PALETTE[0]


def _nice_range(values: Iterable[float], pad: float = 0.05) -> tuple[float, float]:
    vals = [float(v) for v in values]
    lo, hi = min(vals), max(vals)
    if hi == lo:
        hi = lo + 1.0
    span = hi - lo
    return lo - span * pad, hi + span * pad


def _axes(
    width: int,
    height: int,
    y_min: float,
    y_max: float,
    x_labels: Sequence[str] | None = None,
    y_ticks: int = 5,
) -> tuple[list[str], float, float, float, float]:
    left, right, top, bottom = 64, 24, 42, 52
    plot_w = width - left - right
    plot_h = height - top - bottom
    parts = [
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}" stroke="#94a3b8" stroke-width="1"/>',
        f'<line x1="{left}" y1="{top + plot_h}" x2="{left + plot_w}" y2="{top + plot_h}" stroke="#94a3b8" stroke-width="1"/>',
    ]
    for i in range(y_ticks + 1):
        value = y_min + (y_max - y_min) * i / y_ticks
        y = top + plot_h - plot_h * i / y_ticks
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" stroke="#e2e8f0" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{left - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="11" fill="#64748b">{_fmt(value)}</text>'
        )
    if x_labels:
        n = len(x_labels)
        for i, label in enumerate(x_labels):
            x = left + (plot_w * (i + 0.5) / n if n > 0 else 0)
            parts.append(
                f'<text x="{x:.1f}" y="{top + plot_h + 20}" text-anchor="middle" font-size="11" fill="#475569">{escape(str(label))}</text>'
            )
    return parts, left, top, plot_w, plot_h


def line_chart(
    series: Sequence[Series],
    *,
    title: str,
    x_labels: Sequence[str] | None = None,
    y_min: float | None = None,
    y_max: float | None = None,
    width: int = 680,
    height: int = 340,
    y_suffix: str = "",
) -> str:
    values = [v for s in series for v in s.values]
    lo, hi = _nice_range(values, pad=0.08)
    lo = y_min if y_min is not None else lo
    hi = y_max if y_max is not None else hi
    parts, left, top, plot_w, plot_h = _axes(width, height, lo, hi, x_labels)
    parts.append(
        f'<text x="{left}" y="22" font-size="15" font-weight="600" fill="#0f172a">{escape(title)}</text>'
    )
    n = max((len(s.values) for s in series), default=1)
    for si, s in enumerate(series):
        color = s.color or PALETTE[si % len(PALETTE)]
        pts = []
        for i, value in enumerate(s.values):
            x = left + plot_w * (i + 0.5) / max(n, 1)
            y = top + plot_h - plot_h * (value - lo) / (hi - lo)
            pts.append(f"{x:.1f},{y:.1f}")
        parts.append(
            f'<polyline points="{" ".join(pts)}" fill="none" stroke="{color}" stroke-width="2.2" '
            f'stroke-linejoin="round" stroke-linecap="round"/>'
        )
        for i, value in enumerate(s.values):
            x = left + plot_w * (i + 0.5) / max(n, 1)
            y = top + plot_h - plot_h * (value - lo) / (hi - lo)
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2" fill="{color}"/>')
            parts.append(
                f'<text x="{x:.1f}" y="{y - 9:.1f}" text-anchor="middle" font-size="10" fill="{color}">{_fmt(value)}{y_suffix}</text>'
            )
        # 图例
        lx = left + si * 150
        ly = height - 16
        parts.append(f'<rect x="{lx}" y="{ly - 9}" width="10" height="10" fill="{color}" rx="2"/>')
        parts.append(f'<text x="{lx + 15}" y="{ly}" font-size="11" fill="#334155">{escape(s.label)}</text>')
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="{FONT}">' + "".join(parts) + "</svg>"


def grouped_bar_chart(
    categories: Sequence[str],
    series: Sequence[Series],
    *,
    title: str,
    width: int = 720,
    height: int = 360,
    y_suffix: str = "",
) -> str:
    values = [v for s in series for v in s.values]
    lo = 0.0
    hi = max(values) * 1.18 if values else 1.0
    parts, left, top, plot_w, plot_h = _axes(width, height, lo, hi, categories)
    parts.append(f'<text x="{left}" y="22" font-size="15" font-weight="600" fill="#0f172a">{escape(title)}</text>')
    n_cat = len(categories)
    n_series = max(len(series), 1)
    group_w = plot_w / max(n_cat, 1)
    bar_w = min(30.0, group_w * 0.7 / n_series)
    for si, s in enumerate(series):
        color = s.color or PALETTE[si % len(PALETTE)]
        for ci, value in enumerate(s.values):
            x = left + group_w * (ci + 0.5) - (n_series * bar_w) / 2 + si * bar_w
            h = plot_h * (value - lo) / max(hi - lo, 1e-9)
            y = top + plot_h - h
            parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w - 2:.1f}" height="{h:.1f}" fill="{color}" rx="2"/>')
            parts.append(
                f'<text x="{x + (bar_w - 2) / 2:.1f}" y="{y - 5:.1f}" text-anchor="middle" font-size="9.5" fill="#334155">{_fmt(value)}{y_suffix}</text>'
            )
        lx = left + si * 150
        ly = height - 16
        parts.append(f'<rect x="{lx}" y="{ly - 9}" width="10" height="10" fill="{color}" rx="2"/>')
        parts.append(f'<text x="{lx + 15}" y="{ly}" font-size="11" fill="#334155">{escape(s.label)}</text>')
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="{FONT}">' + "".join(parts) + "</svg>"


def scatter_chart(
    points: Sequence[tuple[float, float, str, str]],
    *,
    title: str,
    x_label: str,
    y_label: str,
    width: int = 680,
    height: int = 380,
    log_x: bool = False,
) -> str:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    if log_x:
        import math

        xs = [math.log10(max(x, 1.0)) for x in xs]
    x_lo, x_hi = _nice_range(xs, pad=0.08)
    y_lo, y_hi = _nice_range(ys, pad=0.08)
    parts, left, top, plot_w, plot_h = _axes(width, height, y_lo, y_hi)
    parts.append(f'<text x="{left}" y="22" font-size="15" font-weight="600" fill="#0f172a">{escape(title)}</text>')
    parts.append(
        f'<text x="{left + plot_w / 2:.1f}" y="{height - 6}" text-anchor="middle" font-size="11" fill="#64748b">{escape(x_label)}</text>'
    )
    parts.append(
        f'<text x="14" y="{top + plot_h / 2:.1f}" transform="rotate(-90 14 {top + plot_h / 2:.1f})" text-anchor="middle" font-size="11" fill="#64748b">{escape(y_label)}</text>'
    )
    for xv, yv, label, color in points:
        x = left + plot_w * (xv - x_lo) / max(x_hi - x_lo, 1e-9)
        y = top + plot_h - plot_h * (yv - y_lo) / max(y_hi - y_lo, 1e-9)
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{color}" fill-opacity="0.85"/>')
        parts.append(f'<text x="{x + 7:.1f}" y="{y + 3:.1f}" font-size="9.5" fill="#475569">{escape(label)}</text>')
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="{FONT}">' + "".join(parts) + "</svg>"


def hbar_chart(
    items: Sequence[tuple[str, float, str]],
    *,
    title: str,
    width: int = 620,
    height: int | None = None,
    max_value: float | None = None,
    suffix: str = "",
) -> str:
    n = len(items)
    height = height or max(160, 52 + n * 30)
    left, right, top = 150, 48, 40
    plot_w = width - left - right
    hi = max_value or max((v for _, v, _ in items), default=1.0)
    parts = [
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="20" y="24" font-size="15" font-weight="600" fill="#0f172a">{escape(title)}</text>',
    ]
    for i, (label, value, color) in enumerate(items):
        y = top + i * 30
        w = plot_w * max(0.0, min(1.0, value / max(hi, 1e-9)))
        parts.append(f'<text x="{left - 10}" y="{y + 14}" text-anchor="end" font-size="11" fill="#334155">{escape(label)}</text>')
        parts.append(f'<rect x="{left}" y="{y + 3}" width="{plot_w}" height="14" fill="#f1f5f9" rx="3"/>')
        parts.append(f'<rect x="{left}" y="{y + 3}" width="{w:.1f}" height="14" fill="{color}" rx="3"/>')
        parts.append(f'<text x="{left + w + 8:.1f}" y="{y + 14}" font-size="10.5" fill="#475569">{value:.2f}{suffix}</text>')
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="{FONT}">' + "".join(parts) + "</svg>"
