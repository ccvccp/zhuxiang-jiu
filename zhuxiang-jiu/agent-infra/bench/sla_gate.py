"""CI 性能门禁: py_ast_cache 三组基准的 SLA 守护(P2 · 方案文档评估体系落地)

# [进化 2026-10-19] 采纳文档方法论: 仅看均值会掩盖长尾 -> P50/P95;
#   冷启动/热运行/签名未变 必须分开报告; 基线对比守护防回归。

用法:
    python agent-infra/bench/sla_gate.py            # 门禁运行(对比基线, 劣化>30% exit 1)
    python agent-infra/bench/sla_gate.py --update   # 刷新基线(性能优化合入后)

SLA 规则(绝对门禁 + 相对门禁):
    绝对: L1_p50 < 冷_p50 × 0.2   (零解析级命中, 源自 P1 两段式教训)
          L2_p50 ≤ 冷_p50 × 1.1  (签名未变不应慢于冷路径)
    相对: 任一指标较基线劣化 > 30% -> FAIL(回归拦截)
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))

from py_ast_cache.cache_keys import extract_signature  # noqa: E402
from py_ast_cache.cache_manager import ASTCacheManager  # noqa: E402

FIXTURE = HERE.parents[1] / "backend" / "repositories" / "product_repository.py"
BASELINE = HERE / "baseline.json"

REGRESSION_TOLERANCE = 1.30  # 劣化>30% 拦截
SCENES = ("cold", "warm_l1", "sig_unchanged_l2")


def pctl(values: list[float], q: float) -> float:
    s = sorted(values)
    idx = min(len(s) - 1, int(round(q * (len(s) - 1))))
    return s[idx]


def sample_ms(fn, iterations: int) -> list[float]:
    out = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000)
    return out


def run_benchmark(iterations: int = 30) -> dict[str, dict[str, float]]:
    """三组场景采样 -> {scene: {p50, p95}} (ms)"""
    src = FIXTURE.read_text(encoding="utf-8")
    body_changed = src.replace("# 初始产品清单", "# 初始产品清单(注释润色)")

    m = ASTCacheManager()
    m.get_or_compute("fixture.py", src, lambda s: extract_signature(s))

    scenes = {
        "cold": lambda: extract_signature(src),
        "warm_l1": lambda: m.get_or_compute("fixture.py", src,
                                            lambda s: extract_signature(s)),
        "sig_unchanged_l2": lambda: m.get_or_compute("fixture2.py", body_changed,
                                                     lambda s: extract_signature(s)),
    }
    report: dict[str, dict[str, float]] = {}
    for name, fn in scenes.items():
        vals = sample_ms(fn, iterations)
        report[name] = {"p50": round(statistics.median(vals), 3),
                        "p95": round(pctl(vals, 0.95), 3)}
    return report


def check_absolute(report: dict) -> list[str]:
    """绝对 SLA: 热路径相对冷路径的比例门禁"""
    errors = []
    cold_p50 = report["cold"]["p50"]
    if report["warm_l1"]["p50"] >= cold_p50 * 0.2:
        errors.append(f"绝对SLA违约: L1_p50={report['warm_l1']['p50']}ms "
                      f"应 < 冷_p50×0.2={cold_p50 * 0.2:.2f}ms")
    if report["sig_unchanged_l2"]["p50"] > cold_p50 * 1.1:
        errors.append(f"绝对SLA违约: L2_p50={report['sig_unchanged_l2']['p50']}ms "
                      f"应 ≤ 冷_p50×1.1={cold_p50 * 1.1:.2f}ms")
    return errors


def check_regression(report: dict, baseline: dict) -> list[str]:
    """相对 SLA: 较基线劣化>30% 拦截

    # [进化 2026-10-19] 仅对 P50 门禁: 小样本 P95 噪声可达 ±75%
    # (iterations=5 实测 46->81ms 误杀), P95 仅记录观测不拦截。
    """
    errors = []
    for scene in SCENES:
        base_v = baseline.get(scene, {}).get("p50")
        cur_v = report[scene]["p50"]
        if base_v and base_v > 0 and cur_v > base_v * REGRESSION_TOLERANCE:
            errors.append(f"回归拦截: {scene}.p50 {base_v}ms -> {cur_v}ms "
                          f"(劣化{(cur_v / base_v - 1) * 100:.0f}% > 30%)")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="py_ast_cache 性能 SLA 门禁")
    ap.add_argument("--update", action="store_true", help="刷新基线")
    ap.add_argument("--iterations", type=int, default=30)
    args = ap.parse_args(argv)

    if not FIXTURE.exists():
        print(f"!! fixture 缺失: {FIXTURE}")
        return 2

    report = run_benchmark(args.iterations)
    print(f"{'场景':<18}{'P50(ms)':>10}{'P95(ms)':>10}")
    for scene in SCENES:
        print(f"{scene:<18}{report[scene]['p50']:>10}{report[scene]['p95']:>10}")

    errors = check_absolute(report)

    if args.update or not BASELINE.exists():
        BASELINE.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                            encoding="utf-8")
        print(f"基线已写入: {BASELINE}")
    elif args.iterations < 10:
        # [进化 2026-10-19] 最小样本保护: <10 次采样的分位数噪声不可靠
        # (iterations=5 实测 p50 也波动>30% 误杀), 仅执行绝对门禁
        print("采样不足(<10), 跳过回归对比(仅绝对门禁)")
    else:
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        errors += check_regression(report, baseline)

    if errors:
        print("\n".join("✗ " + e for e in errors))
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
