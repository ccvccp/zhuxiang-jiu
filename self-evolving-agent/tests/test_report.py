from __future__ import annotations

import json

from selfevo.experiments.report import build_report


def _metric(mean: float, values: list[float]) -> dict:
    return {"mean": mean, "std": 0.0, "values": values}


def test_report_builds_html_and_markdown(tmp_out):
    results = {
        "config": {"seeds": [1], "max_rounds": 1, "methods": ["static", "agent"]},
        "workload": {
            "generator": "toy",
            "input_dim": 20,
            "num_classes": 5,
            "sizes": {"train": 100, "val": 20, "test": 20},
        },
        "aggregate": {
            "static": {
                "n": 1,
                "test_accuracy": _metric(0.80, [0.80]),
                "macro_f1": _metric(0.79, [0.79]),
                "test_utility": _metric(0.76, [0.76]),
                "params": _metric(100000, [100000]),
                "equiv_latency_ms": _metric(0.06, [0.06]),
                "ece": _metric(0.04, [0.04]),
                "drift_accuracy": _metric(0.78, [0.78]),
                "seconds": _metric(5.0, [5.0]),
            },
            "agent": {
                "n": 1,
                "test_accuracy": _metric(0.84, [0.84]),
                "macro_f1": _metric(0.83, [0.83]),
                "test_utility": _metric(0.83, [0.83]),
                "params": _metric(30000, [30000]),
                "equiv_latency_ms": _metric(0.02, [0.02]),
                "ece": _metric(0.03, [0.03]),
                "drift_accuracy": _metric(0.82, [0.82]),
                "seconds": _metric(12.0, [12.0]),
            },
        },
        "runs": [
            {"method": "static", "seed": 1, "params": 100000, "test_accuracy": 0.80},
            {"method": "agent", "seed": 1, "params": 30000, "test_accuracy": 0.84},
        ],
        "comparisons": {
            "static": {
                "accuracy": {"p": 0.2, "cohen_d": 1.0},
                "utility": {"p": 0.1},
                "accuracy_delta_mean": 0.04,
                "utility_delta_mean": 0.07,
            }
        },
        "predictor_metrics": {},
        "pattern_metrics": {},
        "failures": [],
        "elapsed_seconds": 20.0,
    }
    path = tmp_out / "results.json"
    path.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    paths = build_report(path, out_dir=tmp_out / "report", docs_path=tmp_out / "report.md")
    assert paths["html"].exists()
    assert paths["markdown"].exists()
    html = paths["html"].read_text(encoding="utf-8")
    assert "自建 AI 模型自进化 Agent" in html
    assert "静态基线" in html
    assert (tmp_out / "report" / "charts" / "accuracy.svg").exists()
