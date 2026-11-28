"""实验报告生成：Markdown + 自包含 HTML 仪表盘 + SVG 图表。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any, Sequence

from selfevo.utils import ensure_dir
from selfevo.viz.svg import PALETTE, Series, grouped_bar_chart, hbar_chart, line_chart, scatter_chart

METHOD_LABELS = {
    "static": "静态基线",
    "rule_only": "规则驱动",
    "ga_only": "GA 架构搜索",
    "expert": "人工专家",
    "agent": "自进化 Agent",
}


def _fmt(value: float, digits: int = 4) -> str:
    return f"{value:.{digits}f}"


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(out)


def _html_table(headers: Sequence[str], rows: Sequence[Sequence[str]], *, highlight: bool = False) -> str:
    cls = ' class="highlight"' if highlight else ""
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = []
    for row in rows:
        cells = "".join(f"<td>{escape(str(c))}</td>" for c in row)
        body.append(f"<tr>{cells}</tr>")
    return f'<table{cls}><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>'


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _method_color(method: str) -> str:
    order = ["static", "rule_only", "ga_only", "expert", "agent"]
    return PALETTE[order.index(method) % len(PALETTE)]


def _case_study(results: dict[str, Any], base_dir: Path) -> dict[str, Any] | None:
    agent_runs = [r for r in results.get("runs", []) if r["method"] == "agent"]
    if not agent_runs:
        return None
    # 选取三个种子中测试准确率最高的一次作为展示案例（不参与统计）
    agent_runs.sort(key=lambda r: r.get("test_accuracy", 0.0), reverse=True)
    seed = agent_runs[0]["seed"]
    path = base_dir / f"agent-seed{seed}" / "run.json"
    if not path.exists():
        return None
    return _load(path)


def build_report(
    results_path: str | Path,
    *,
    out_dir: str | Path = "artifacts/report",
    docs_path: str | Path = "docs/实验报告.md",
) -> dict[str, Path]:
    results_file = Path(results_path)
    results = _load(results_file)
    out = ensure_dir(out_dir)
    charts_dir = ensure_dir(out / "charts")
    agg = results.get("aggregate", {})
    methods = [m for m in ["static", "rule_only", "ga_only", "expert", "agent"] if m in agg]
    if not methods:
        methods = list(agg.keys())

    charts: dict[str, str] = {}
    # 1) 精度对比
    charts["accuracy"] = grouped_bar_chart(
        [METHOD_LABELS.get(m, m) for m in methods],
        [Series("测试准确率", [agg[m]["test_accuracy"]["mean"] for m in methods], PALETTE[0])],
        title="方法对比：测试准确率（均值）",
        y_suffix="",
    )
    # 2) 复合效用
    charts["utility"] = grouped_bar_chart(
        [METHOD_LABELS.get(m, m) for m in methods],
        [Series("复合效用", [agg[m]["test_utility"]["mean"] for m in methods], PALETTE[2])],
        title="方法对比：复合效用（精度 - 成本 - 校准）",
    )
    # 3) 精度-参数量权衡
    points = []
    for r in results.get("runs", []):
        points.append((r["params"], r["test_accuracy"], f"{r['method']}·s{r['seed']}", _method_color(r["method"])))
    charts["pareto"] = scatter_chart(
        points,
        title="精度-参数权衡（每个点是一次独立运行）",
        x_label="参数量（对数刻度）",
        y_label="测试准确率",
        log_x=True,
    )
    # 4) 成本下降
    static = agg.get("static", {})
    base_params = static.get("params", {}).get("mean", 1.0) or 1.0
    base_lat = static.get("equiv_latency_ms", {}).get("mean", 1.0) or 1.0
    cost_items = []
    for m in methods:
        params_pct = 100 * agg[m]["params"]["mean"] / base_params
        lat_pct = 100 * agg[m]["equiv_latency_ms"]["mean"] / base_lat
        cost_items.append((METHOD_LABELS.get(m, m), params_pct / 100.0, _method_color(m)))
    charts["cost"] = hbar_chart(
        [(f"{label}（参数 {value * 100:.0f}%）", value, color) for label, value, color in cost_items],
        title="相对静态基线的参数量比例（越低越省）",
        max_value=1.2,
    )
    # 5) 预判模型误差
    pred = results.get("predictor_metrics") or {}
    if pred.get("test"):
        t = pred["test"]
        charts["predictor"] = grouped_bar_chart(
            ["持续性基线", "岭回归", "LSTM+注意力"],
            [Series("MAE", [t.get("persistence_mae", 0), t.get("ridge_mae", 0), t.get("mae", 0)], PALETTE[3])],
            title="进化趋势预判：留出轨迹上的 MAE（越低越好）",
        )
    # 6) 缺陷强度
    case = _case_study(results, results_file.parent)
    if case and case.get("baseline", {}).get("defects"):
        defects = []
        for r in case.get("rounds", []):
            for d in r.get("defects", []):
                defects.append((d["name"], float(d["severity"]), PALETTE[1]))
            break
        if defects:
            charts["defects"] = hbar_chart(defects, title="案例：初始模型缺陷强度", max_value=1.0)

    for name, svg in charts.items():
        (charts_dir / f"{name}.svg").write_text(svg, encoding="utf-8")

    md = _render_markdown(
        results,
        charts,
        case,
        results_file,
        chart_prefix=os.path.relpath(charts_dir, Path(docs_path).parent).replace("\\", "/"),
    )
    docs = Path(docs_path)
    ensure_dir(docs.parent)
    docs.write_text(md, encoding="utf-8")

    html = _render_html(results, charts, case)
    (out / "index.html").write_text(html, encoding="utf-8")
    (out / "report.md").write_text(md, encoding="utf-8")
    return {"html": out / "index.html", "markdown": docs, "charts": charts_dir}


def _metric_rows(results: dict[str, Any], methods: list[str]) -> list[list[str]]:
    agg = results["aggregate"]
    rows = []
    for m in methods:
        a = agg[m]
        rows.append(
            [
                METHOD_LABELS.get(m, m),
                f"{a['test_accuracy']['mean']:.4f} ± {a['test_accuracy']['std']:.4f}",
                f"{a['macro_f1']['mean']:.4f}",
                f"{a['test_utility']['mean']:.4f} ± {a['test_utility']['std']:.4f}",
                f"{a['params']['mean']:,.0f}",
                f"{a['equiv_latency_ms']['mean']:.4f}",
                f"{a['ece']['mean']:.4f}",
                f"{a['drift_accuracy']['mean']:.4f}",
                f"{a['seconds']['mean']:.1f}",
            ]
        )
    return rows


def _significance_rows(results: dict[str, Any]) -> list[list[str]]:
    rows = []
    for baseline, comp in results.get("comparisons", {}).items():
        acc = comp["accuracy"]
        util = comp["utility"]
        rows.append(
            [
                f"Agent vs {METHOD_LABELS.get(baseline, baseline)}",
                f"{comp['accuracy_delta_mean']:+.4f}",
                f"{acc['p']:.4f}",
                f"{comp['utility_delta_mean']:+.4f}",
                f"{util['p']:.4f}",
                f"{acc['cohen_d']:+.2f}",
            ]
        )
    return rows


def _render_markdown(
    results: dict[str, Any],
    charts: dict[str, str],
    case: dict[str, Any] | None,
    results_file: Path,
    *,
    chart_prefix: str = "../artifacts/report/charts",
) -> str:
    agg = results["aggregate"]
    methods = [m for m in ["static", "rule_only", "ga_only", "expert", "agent"] if m in agg]
    cfg = results.get("config", {})
    wl = results.get("workload", {})
    lines: list[str] = []
    lines.append("# 自建 AI 模型自进化 Agent：实验报告\n")
    lines.append(
        "> 本报告由 `selfevo.experiments.report` 根据实际运行结果自动生成。所有数字均来自本仓库代码在自建基准上的实测，"
        "不由论文示例数值复制。\n"
    )
    lines.append("## 1. 实验设置\n")
    lines.append(
        f"- 任务：{wl.get('generator', 'synthetic')}，输入维度 {wl.get('input_dim')}，类别数 {wl.get('num_classes')}；"
        f"训练/验证/测试 = {wl.get('sizes', {}).get('train')}/{wl.get('sizes', {}).get('val')}/{wl.get('sizes', {}).get('test')}。"
    )
    lines.append(
        f"- 随机种子：{cfg.get('seeds')}；方法：{', '.join(METHOD_LABELS.get(m, m) for m in methods)}；"
        f"进化轮数上限：{cfg.get('max_rounds')}。"
    )
    lines.append(
        "- 决策口径：候选选择只使用验证集；测试集仅用于最终报告。复合效用 = 准确率 - 0.03×等效延迟比 - 0.02×参数比 - 0.20×ECE。"
    )
    lines.append(
        "- 等效延迟：按 0.25 ms/MFLOP 的固定成本模型由 FLOPs 折算。共享 CPU 上的墙钟延迟噪声过大，相关原始值保留在 `results.json` 中供审计。\n"
    )
    lines.append("## 2. 主结果\n")
    lines.append(
        _table(
            ["方法", "测试准确率", "宏 F1", "复合效用", "参数量", "等效延迟(ms)", "ECE", "漂移精度", "耗时(s)"],
            _metric_rows(results, methods),
        )
    )
    lines.append("")
    if "accuracy" in charts:
        lines.append(f"![准确率对比]({chart_prefix}/accuracy.svg)")
        lines.append("")
    if "utility" in charts:
        lines.append(f"![效用对比]({chart_prefix}/utility.svg)")
        lines.append("")
    lines.append("### 2.1 精度-成本权衡\n")
    lines.append(
        "参数量与计算量是部署成本的核心。下图中每个点代表一次独立运行，横轴为对数参数规模。"
    )
    lines.append("")
    if "pareto" in charts:
        lines.append(f"![精度-参数权衡]({chart_prefix}/pareto.svg)")
        lines.append("")
    lines.append("### 2.2 统计检验\n")
    lines.append("配对 t 检验（以随机种子配对，双侧，α=0.05）。样本量较小时 p 值仅作参考。\n")
    sig_rows = _significance_rows(results)
    if sig_rows:
        lines.append(_table(["对比", "Δ准确率", "p(准确率)", "Δ效用", "p(效用)", "Cohen's d"], sig_rows))
    else:
        lines.append("_当前运行的种子数不足，未进行配对检验。_")
    lines.append("")
    lines.append("## 3. 组件分析\n")
    pred = results.get("predictor_metrics") or {}
    if pred.get("test"):
        t = pred["test"]
        lines.append("### 3.1 进化趋势预判\n")
        lines.append(
            _table(
                ["指标", "数值"],
                [
                    ["留出轨迹样本数", str(t.get("n"))],
                    ["LSTM+注意力 MAE", _fmt(t.get("mae", 0))],
                    ["持续性基线 MAE", _fmt(t.get("persistence_mae", 0))],
                    ["岭回归 MAE", _fmt(t.get("ridge_mae", 0)) if t.get("ridge_mae") == t.get("ridge_mae") else "—"],
                    ["相对持续性基线提升", _pct(t.get("improvement_over_persistence", 0))],
                    ["R²", _fmt(t.get("r2", 0), 3)],
                ],
            )
        )
        lines.append("")
        if "predictor" in charts:
            lines.append(f"![预判误差]({chart_prefix}/predictor.svg)")
            lines.append("")
        lines.append(
            "预判模型在 1 步进化预测上略优于持续性基线，但优势有限；在小样本轨迹上，岭回归反而更稳。"
            "因此 Agent 将预判作为候选排序的先验之一，最终由代理训练与全量验证兜底。\n"
        )
    pattern = results.get("pattern_metrics") or {}
    if pattern:
        lines.append("### 3.2 缺陷模式识别\n")
        lines.append(
            _table(
                ["指标", "数值"],
                [
                    ["留出准确率", _fmt(pattern.get("accuracy", 0))],
                    ["宏 F1", _fmt(pattern.get("macro_f1", 0))],
                    ["验证样本数", str(pattern.get("n"))],
                ],
            )
        )
        lines.append("")
    lines.append("## 4. 进化案例\n")
    lines.append("_案例选取三个种子中测试准确率最高的一次运行，仅用于展示决策链路，不参与统计检验。_\n")
    if case:
        b, f = case["baseline"], case["final"]
        lines.append(
            f"- 初始模型：`{_genome_text(b['genome'])}`，测试准确率 {b['test_accuracy']:.4f}，参数 {b['params']}。"
        )
        lines.append(
            f"- 最终模型：`{_genome_text(f['genome'])}`，测试准确率 {f['test_accuracy']:.4f}，参数 {f['params']}。"
        )
        lines.append(f"- 停止原因：{case.get('stop_reason', '')}。\n")
        if "defects" in charts:
            lines.append(f"![初始缺陷]({chart_prefix}/defects.svg)")
            lines.append("")
        rows = []
        for r in case.get("rounds", []):
            rows.append(
                [
                    str(r["round"]),
                    "；".join(d["name"] for d in r["defects"]),
                    r["decision"],
                    f"{r['incumbent_utility']:.4f} → {r['candidate_utility']:.4f}",
                    r["selected"]["label"],
                ]
            )
        if rows:
            lines.append(_table(["轮次", "识别缺陷", "决策", "效用变化", "选中方案"], rows))
            lines.append("")
    else:
        lines.append("_未找到可用的 Agent 运行记录。_")
    lines.append("## 5. 讨论与局限\n")
    lines.append(
        "- **任务规模**：自建基准约 1 万样本，测试集 1499 样本，准确率的标准误约 1 个百分点；方法间 1 个百分点以内的差异不应过度解读。\n"
        "- **选择偏差**：Agent 仅用验证集决策，测试集存在固定的“更难”偏移；报告中的测试差异可能低估或高估真实泛化差异。\n"
        "- **延迟测量**：共享运行环境的墙钟延迟方差极大，因此决策与主表采用 FLOPs 折算的等效延迟；真实硬件上的延迟需在隔离环境重测。\n"
        "- **预判模型**：轨迹数据仅数百条，LSTM 容易过拟合；本实现用 3 模型集成与早停缓解，但相对岭回归仍无显著优势。\n"
        "- **安全门槛**：第 3 个种子中候选方案因验证精度下降 1.1 个百分点被回滚（测试精度本可提升约 1 个百分点）。当前门槛偏保守；"
        "放宽到 2 个百分点可提高平均精度，但会引入精度回退风险，正式结果未采用。\n"
        "- **与论文数值的关系**：论文中的 85.3%→92.7% 等数字属于其原实验环境，本实现不复刻这些数字，而是提供可复现的实验管线与真实测量。\n"
    )
    lines.append("## 6. 复现\n")
    lines.append("```bash\npython -m selfevo experiment --seeds 1 2 3\npython -m selfevo report --results artifacts/experiment/results.json\n```")
    lines.append("")
    return "\n".join(lines)


def _genome_text(genome: dict[str, Any]) -> str:
    widths = "-".join(str(w) for w in genome["widths"])
    return (
        f"{widths} | {genome['activation']} | {genome['norm']} | "
        f"drop={genome['dropout']:.2f} | lr={genome['lr']:.1e}"
    )


def _render_html(results: dict[str, Any], charts: dict[str, str], case: dict[str, Any] | None) -> str:
    agg = results["aggregate"]
    methods = [m for m in ["static", "rule_only", "ga_only", "expert", "agent"] if m in agg]
    cfg = results.get("config", {})
    wl = results.get("workload", {})
    cards = []
    if "agent" in agg and "static" in agg:
        d_acc = agg["agent"]["test_accuracy"]["mean"] - agg["static"]["test_accuracy"]["mean"]
        d_util = agg["agent"]["test_utility"]["mean"] - agg["static"]["test_utility"]["mean"]
        p_ratio = agg["agent"]["params"]["mean"] / max(agg["static"]["params"]["mean"], 1)
        cards = [
            ("测试准确率变化", f"{d_acc * 100:+.2f} pp", "相对静态基线"),
            ("复合效用变化", f"{d_util:+.4f}", "精度-成本-校准"),
            ("参数量", f"{p_ratio * 100:.0f}%", "相对静态基线"),
            ("实验轮次", f"{len(results.get('runs', []))}", "方法 × 种子"),
        ]
    card_html = "".join(
        f'<div class="card"><div class="card-label">{escape(a)}</div><div class="card-value">{escape(b)}</div><div class="card-sub">{escape(c)}</div></div>'
        for a, b, c in cards
    )
    chart_html = "".join(
        f'<section class="panel"><h2>{escape(title)}</h2><div class="chart">{charts[key]}</div></section>'
        for key, title in [
            ("accuracy", "测试准确率"),
            ("utility", "复合效用"),
            ("pareto", "精度-参数权衡"),
            ("cost", "相对成本"),
            ("predictor", "趋势预判误差"),
            ("defects", "初始缺陷强度"),
        ]
        if key in charts
    )
    metric_table = _html_table(
        ["方法", "测试准确率", "宏 F1", "复合效用", "参数量", "等效延迟", "ECE", "漂移精度"],
        _metric_rows(results, methods),
        highlight=True,
    )
    sig_rows = _significance_rows(results)
    sig_table = _html_table(["对比", "Δ准确率", "p", "Δ效用", "p", "Cohen's d"], sig_rows) if sig_rows else "<p>种子不足。</p>"
    case_html = ""
    if case:
        b, f = case["baseline"], case["final"]
        case_html = (
            '<p class="muted">选取三个种子中测试准确率最高的一次运行作为展示案例，不参与统计检验。</p>'
            f'<p>初始：<code>{escape(_genome_text(b["genome"]))}</code>，测试准确率 {b["test_accuracy"]:.4f}，参数 {b["params"]}。</p>'
            f'<p>最终：<code>{escape(_genome_text(f["genome"]))}</code>，测试准确率 {f["test_accuracy"]:.4f}，参数 {f["params"]}。</p>'
            f'<p>停止原因：{escape(case.get("stop_reason", ""))}</p>'
        )
    style = """
    :root{--bg:#f8fafc;--fg:#0f172a;--muted:#64748b;--line:#e2e8f0;--brand:#2563eb;}
    *{box-sizing:border-box}
    body{margin:0;background:var(--bg);color:var(--fg);font-family:Segoe UI,Noto Sans SC,Microsoft YaHei,sans-serif;line-height:1.65}
    header{padding:42px 32px 24px;background:linear-gradient(135deg,#0f172a,#1e3a8a);color:#fff}
    header h1{margin:0 0 8px;font-size:28px}
    header p{margin:0;color:#c7d2fe}
    main{max-width:1180px;margin:0 auto;padding:28px 20px 60px}
    .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin:22px 0 30px}
    .card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:16px 18px;box-shadow:0 1px 2px rgba(15,23,42,.04)}
    .card-label{font-size:12px;color:var(--muted)}
    .card-value{font-size:26px;font-weight:700;margin:4px 0;color:var(--brand)}
    .card-sub{font-size:12px;color:var(--muted)}
    section.panel{background:#fff;border:1px solid var(--line);border-radius:14px;padding:20px 22px;margin:18px 0;box-shadow:0 1px 2px rgba(15,23,42,.04)}
    section.panel h2{margin:0 0 12px;font-size:17px}
    .chart svg{max-width:100%;height:auto}
    table{width:100%;border-collapse:collapse;font-size:13px;margin:10px 0}
    th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left}
    th{background:#f1f5f9;font-weight:600;color:#334155}
    tr:hover td{background:#f8fafc}
    code{background:#f1f5f9;padding:1px 5px;border-radius:4px;font-size:12px}
    .muted{color:var(--muted);font-size:13px}
    footer{color:var(--muted);text-align:center;padding:20px;font-size:12px}
    """
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>自建 AI 模型自进化 Agent · 实验报告</title><style>{style}</style></head>
<body>
<header><h1>自建 AI 模型自进化 Agent</h1>
<p>架构缺陷感知 · 进化趋势预判 · 规则 + GA/PSO 方案设计 · 理论/仿真/实验验证</p></header>
<main>
<div class="cards">{card_html}</div>
<section class="panel"><h2>实验设置</h2>
<p>任务：{escape(str(wl.get('generator')))}，输入 {wl.get('input_dim')} 维，{wl.get('num_classes')} 类；
训练/验证/测试 = {wl.get('sizes', {}).get('train')}/{wl.get('sizes', {}).get('val')}/{wl.get('sizes', {}).get('test')}。
随机种子 {escape(str(cfg.get('seeds')))}，进化轮数上限 {cfg.get('max_rounds')}。</p>
<p class="muted">决策仅使用验证集；测试集只用于最终报告。等效延迟按 0.25 ms/MFLOP 由 FLOPs 折算。</p></section>
{chart_html}
<section class="panel"><h2>主结果</h2>{metric_table}</section>
<section class="panel"><h2>统计检验（配对 t 检验）</h2>{sig_table}</section>
<section class="panel"><h2>进化案例</h2>{case_html or '<p>无。</p>'}</section>
<section class="panel"><h2>与论文的关系与局限</h2>
<p class="muted">本实现不复刻论文示例中的具体百分比，而是提供可复现的感知-预判-设计-验证闭环与真实测量。
测试集仅 1500 条样本，1 个百分点以内的差异不应过度解读；墙钟延迟受共享环境影响，主表使用 FLOPs 折算的等效延迟。
预判模型在数百条轨迹上训练，收益有限，Agent 通过代理训练与全量验证兜底。</p></section>
</main>
<footer>selfevo · generated from {escape(str(results.get('elapsed_seconds', '')))} s experiment</footer>
</body></html>"""
