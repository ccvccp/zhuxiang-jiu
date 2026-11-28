"""轻量科研图表：用 Pillow 绘制可直接嵌入 DOCX/PDF 的 PNG。"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

_FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/msyhbd.ttc",
]
_COLORS = ["#2563eb", "#059669", "#d97706", "#dc2626", "#7c3aed", "#0891b2"]


def _font(size: int) -> ImageFont.FreeTypeFont:
    for path in _FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def bar_chart(
    path: str | Path,
    labels: Sequence[str],
    series: Sequence[dict],
    *,
    title: str,
    y_label: str = "",
    errors: Sequence[Sequence[float]] | None = None,
    width: int = 1200,
    height: int = 700,
) -> Path:
    """画分组柱状图；series=[{"name":..., "values":[...]}, ...]；errors 与 series 对齐。"""
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    title_font = _font(26)
    label_font = _font(17)
    value_font = _font(15)
    legend_font = _font(16)

    margin_left, margin_right = 90, 40
    margin_top, margin_bottom = 110, 110
    plot_w = width - margin_left - margin_right
    plot_h = height - margin_top - margin_bottom
    max_value = 0.0
    for s in series:
        for v in s["values"]:
            max_value = max(max_value, float(v))
    for errs in errors or []:
        for v, e in zip(series[0]["values"], errs):
            max_value = max(max_value, float(v) + float(e))
    max_value = max(max_value * 1.18, 1e-6)

    # title
    tw = draw.textlength(title, font=title_font)
    draw.text(((width - tw) / 2, 38), title, fill="#0f172a", font=title_font)

    # axes
    x0, y0 = margin_left, margin_top + plot_h
    x1, y1 = margin_left + plot_w, margin_top
    draw.line([(x0, y0), (x1, y0)], fill="#334155", width=2)
    draw.line([(x0, y0), (x0, y1)], fill="#334155", width=2)

    # grid
    for i in range(5):
        y = y0 - plot_h * i / 4
        draw.line([(x0, y), (x1, y)], fill="#e2e8f0", width=1)
        value = max_value * i / 4
        text = f"{value:.2f}"
        tw = draw.textlength(text, font=value_font)
        draw.text((x0 - tw - 10, y - 8), text, fill="#64748b", font=value_font)

    n_groups = len(labels)
    n_series = len(series)
    group_w = plot_w / max(n_groups, 1)
    bar_w = group_w * 0.72 / max(n_series, 1)
    for gi, label in enumerate(labels):
        gx = x0 + group_w * gi + group_w * 0.14
        for si, s in enumerate(series):
            value = float(s["values"][gi])
            bar_h = plot_h * value / max_value
            left = gx + si * bar_w
            draw.rectangle([left, y0 - bar_h, left + bar_w * 0.88, y0], fill=_COLORS[si % len(_COLORS)])
            err = float(errors[si][gi]) if errors and si < len(errors) else 0.0
            eh = plot_h * err / max_value
            text = f"{value:.4f}" if value < 1 else f"{value:.2f}"
            tw = draw.textlength(text, font=value_font)
            draw.text((left + bar_w * 0.44 - tw / 2, y0 - bar_h - eh - 24), text, fill="#0f172a", font=value_font)
            if err > 0:
                cx = left + bar_w * 0.44
                draw.line([(cx, y0 - bar_h - eh), (cx, y0 - bar_h + eh)], fill="#0f172a", width=2)
                draw.line([(cx - 6, y0 - bar_h - eh), (cx + 6, y0 - bar_h - eh)], fill="#0f172a", width=2)
                draw.line([(cx - 6, y0 - bar_h + eh), (cx + 6, y0 - bar_h + eh)], fill="#0f172a", width=2)
        tw = draw.textlength(label, font=label_font)
        draw.text((x0 + group_w * gi + (group_w - tw) / 2, y0 + 14), label, fill="#0f172a", font=label_font)

    # y label
    if y_label:
        tw = draw.textlength(y_label, font=label_font)
        draw.text((x0 + (plot_w - tw) / 2, height - 42), y_label, fill="#64748b", font=label_font)

    # legend
    lx = x0
    for si, s in enumerate(series):
        color = _COLORS[si % len(_COLORS)]
        draw.rectangle([lx, 82, lx + 16, 98], fill=color)
        draw.text((lx + 24, 78), s["name"], fill="#334155", font=legend_font)
        lx += 24 + draw.textlength(s["name"], font=legend_font) + 28

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    image.save(p, format="PNG")
    return p
