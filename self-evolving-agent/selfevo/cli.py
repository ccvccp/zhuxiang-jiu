"""命令行入口：demo / experiment / report / train-predictor / train-pattern / perceive。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from selfevo.agent.agent import AgentConfig, EvolveAgent
from selfevo.acceptance import (
    AcceptanceConfig,
    ChangeSpec,
    GateEngine,
    calibration_table,
    explain,
    overlay,
)
from selfevo.evolution.simulator import Simulator
from selfevo.experiments.runner import ExperimentConfig, run_experiment
from selfevo.experiments.workload import load_or_make
from selfevo.experiments.report import build_report
from selfevo.model.zoo import flawed_baseline
from selfevo.perception.engine import PerceptionEngine
from selfevo.perception.pattern import DefectPatternModel, train_pattern_model
from selfevo.perception.profile import PerceptionConfig
from selfevo.prediction.trend import EnsembleTrendModel, train_trend_model
from selfevo.research import LiteratureCorpus, ResearchAgent, ResearchConfig, survey_bundle
from selfevo.utils import to_jsonable


def _load_predictor(path: str) -> EnsembleTrendModel | None:
    p = Path(path)
    return EnsembleTrendModel.load(p) if p.exists() else None


def _load_pattern(path: str) -> DefectPatternModel | None:
    p = Path(path)
    return DefectPatternModel.load(p) if p.exists() else None


def cmd_demo(args: argparse.Namespace) -> int:
    workload = load_or_make(args.data)
    predictor = _load_predictor(args.predictor)
    pattern = _load_pattern(args.pattern)
    config = AgentConfig(
        max_rounds=args.rounds,
        proxy_top_k=args.proxy,
        verify_top_k=args.verify,
        seed=args.seed,
        output_dir=args.out,
        enable_prediction=predictor is not None and not args.no_predict,
        use_pattern=pattern is not None,
    )
    print(f"workload: {workload.describe()}")
    print(f"predictor={'on' if predictor else 'off'} pattern={'on' if pattern else 'off'}")
    agent = EvolveAgent(workload, config, predictor=predictor, pattern_model=pattern)
    run = agent.run()
    print("\n" + run.summary())
    print(f"stop_reason: {run.stop_reason}")
    print(f"artifacts: {args.out}")
    return 0


def cmd_experiment(args: argparse.Namespace) -> int:
    seeds = [int(s) for s in args.seeds]
    methods = args.methods
    cfg = ExperimentConfig(
        seeds=seeds,
        methods=methods,
        output_dir=args.out,
        data_path=args.data,
        predictor_path=args.predictor,
        pattern_path=args.pattern,
        max_rounds=args.rounds,
        quick=args.quick,
        enable_prediction=not args.no_predict,
    )
    payload = run_experiment(cfg)
    if args.report:
        paths = build_report(Path(args.out) / "results.json", out_dir=Path(args.out) / "report")
        print(f"report: {paths['html']}")
    return 0 if not payload.get("failures") else 1


def cmd_report(args: argparse.Namespace) -> int:
    paths = build_report(args.results, out_dir=args.out, docs_path=args.docs)
    print(json.dumps({k: str(v) for k, v in paths.items()}, ensure_ascii=False, indent=2))
    return 0


def cmd_train_predictor(args: argparse.Namespace) -> int:
    workload = load_or_make(args.data)
    t0 = time.perf_counter()
    result = train_trend_model(
        workload,
        args.out,
        dataset_path=args.dataset,
        n_trajectories=args.trajectories,
        steps=args.steps,
        seed=args.seed,
        epochs=args.epochs,
        verbose=True,
    )
    print(
        json.dumps(
            {
                "seconds": round(time.perf_counter() - t0, 1),
                "test": result["test_metrics"].to_dict(),
                "train": result["train_metrics"].to_dict(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_train_pattern(args: argparse.Namespace) -> int:
    workload = load_or_make(args.data)
    t0 = time.perf_counter()
    result = train_pattern_model(
        workload,
        args.out,
        seed=args.seed,
        n_variants=args.variants,
        train_epochs=args.epochs,
        verbose=True,
    )
    print(
        json.dumps(
            {
                "seconds": round(time.perf_counter() - t0, 1),
                "eval": result["eval"].to_dict(),
                "train_size": result["train_size"],
                "test_size": result["test_size"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_perceive(args: argparse.Namespace) -> int:
    workload = load_or_make(args.data)
    perception_config = PerceptionConfig()
    pattern = _load_pattern(args.pattern)
    engine = PerceptionEngine(perception_config, pattern)
    genome = flawed_baseline()
    sim = Simulator(workload, config=perception_config, seed=args.seed)
    result = sim.run(genome, "full")
    assert result.model is not None
    perception = engine.perceive(result.model, genome, workload, history=result.train_result)
    print(json.dumps(perception.to_dict(), ensure_ascii=False, indent=2, default=str))
    return 0


def _parse_noise(text: str) -> dict[str, tuple[float, int]]:
    """解析 "ttft_pct=0.7,8 psi=0.015,3" 形式的噪声覆盖。"""
    out: dict[str, tuple[float, int]] = {}
    if not text:
        return out
    for token in text.split():
        if "=" not in token or "," not in token:
            raise ValueError(f"噪声参数格式应为 metric=sigma,n: {token}")
        name, value = token.split("=", 1)
        sigma, n = value.split(",", 1)
        out[name] = (float(sigma), int(n))
    return out


def cmd_gate(args: argparse.Namespace) -> int:
    config = AcceptanceConfig.load(args.config)
    if args.noise:
        config = config.with_noise(_parse_noise(args.noise))
    if args.explain:
        print(f"{'metric':18s}{'role':10s}{'kind':16s}{'floor':>9s}{'SE':>9s}{'threshold':>11s}  source")
        for policy in explain(config, change_type=args.change_type or None):
            se = f"{policy.se:.4f}" if policy.se is not None else "-"
            print(
                f"{policy.metric:18s}{policy.role:10s}{policy.kind:16s}"
                f"{policy.floor:9.4f}{se:>9s}{policy.threshold:11.4f}  {policy.source}"
            )
        if config.warnings:
            print("\n配置提示:")
            for warning in config.warnings:
                print(" -", warning)
        print()

    change = ChangeSpec.load(args.change)
    verdict = GateEngine(config).evaluate(change)
    verdict.save(args.out)
    print(verdict.summary())
    print(f"\n审计已写入: {args.out}")
    return 0


def cmd_gate_calibrate(args: argparse.Namespace) -> int:
    config = AcceptanceConfig.load(args.config)
    overrides = _parse_noise(args.noise)
    rows = calibration_table(config, overrides, change_type=args.change_type or None)
    header = f"{'metric':18s}{'role':10s}{'unit':8s}{'sigma':>9s}{'n':>4s}{'SE':>9s}{'floor':>9s}{'primary':>10s}{'guardrail':>11s}"
    print(header)
    print("-" * len(header))
    for row in rows:
        primary_text = f"{row['primary_threshold']:.4f}" if row["primary_threshold"] is not None else "-"
        guard_text = f"{row['guardrail_threshold']:.4f}" if row["guardrail_threshold"] is not None else "-"
        print(
            f"{row['metric']:18s}{row['role']:10s}{row['unit']:8s}{row['sigma']:9.4f}{row['n']:4d}"
            f"{row['se']:9.4f}{row['effect_floor']:9.4f}{primary_text:>10s}"
            f"{guard_text:>11s}"
        )
    print("\n提示: 上限型指标（如 psi）不随噪声放宽，判定使用单侧置信上界；")
    print("      MDE > effect_floor 时，当前噪声/样本量无法可靠检出目标增益。")
    if args.out:
        import yaml

        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            yaml.safe_dump(overlay(config, rows), fh, allow_unicode=True, sort_keys=False)
        print(f"\noverlay written: {args.out}")
    return 0


def cmd_research(args: argparse.Namespace) -> int:
    if args.action == "survey":
        corpus = LiteratureCorpus.load("research/corpus/literature.json")
        theme = args.theme
        if not theme:
            agenda = json.loads(Path("research/agenda.json").read_text(encoding="utf-8"))
            theme = agenda.get("theme", "自进化 Agent")
        _, _, markdown = survey_bundle(corpus, theme)
        print(markdown)
        return 0
    if args.action == "submit":
        # 投稿包基于已落盘的轮次产物重建（resume 会读回 findings/results/code），
        # 因此这里不跑新轮次，只复用 out_dir 与 theme。
        agent = ResearchAgent(
            ResearchConfig(project_root=Path("."), out_dir=Path(args.out), theme=args.theme)
        )
        package = agent.prepare_submission(venue=args.venue, anonymous=args.anonymous)
        print(json.dumps(to_jsonable(package), ensure_ascii=False, indent=2))
        return 0
    config = ResearchConfig(
        project_root=Path("."),
        out_dir=Path(args.out),
        cycles=args.cycles,
        quick=args.quick,
        theme=args.theme,
    )
    summary = ResearchAgent(config).run()
    print(
        json.dumps(
            {
                "theme": summary["theme"],
                "cycles": summary["cycles"],
                "findings": [
                    {"id": f["hypothesis_id"], "supported": f["supported"], "summary": f["summary"]}
                    for f in summary["findings"]
                ],
                "review": summary["review"],
                "paper_markdown": summary["paper_markdown"],
                "paper_docx": summary["paper_docx"],
                "elapsed_seconds": summary["elapsed_seconds"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="selfevo", description="自建 AI 模型自进化 Agent")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data", default="artifacts/data/workload.npz")
    common.add_argument("--seed", type=int, default=3)

    demo = sub.add_parser("demo", parents=[common], help="运行一次完整进化演示")
    demo.add_argument("--out", default="artifacts/demo")
    demo.add_argument("--rounds", type=int, default=2)
    demo.add_argument("--proxy", type=int, default=4)
    demo.add_argument("--verify", type=int, default=2)
    demo.add_argument("--predictor", default="artifacts/prediction/trend_model.json")
    demo.add_argument("--pattern", default="artifacts/perception/pattern_model.npz")
    demo.add_argument("--no-predict", action="store_true")
    demo.set_defaults(func=cmd_demo)

    exp = sub.add_parser("experiment", help="运行多方法对照实验")
    exp.add_argument("--seeds", nargs="+", default=["1", "2", "3"])
    exp.add_argument("--methods", nargs="+", default=["static", "rule_only", "ga_only", "expert", "agent"])
    exp.add_argument("--out", default="artifacts/experiment")
    exp.add_argument("--data", default="artifacts/data/workload.npz")
    exp.add_argument("--predictor", default="artifacts/prediction/trend_model.json")
    exp.add_argument("--pattern", default="artifacts/perception/pattern_model.npz")
    exp.add_argument("--rounds", type=int, default=2)
    exp.add_argument("--quick", action="store_true")
    exp.add_argument("--no-predict", action="store_true")
    exp.add_argument("--report", action="store_true", default=True)
    exp.set_defaults(func=cmd_experiment)

    rep = sub.add_parser("report", help="根据 results.json 生成报告")
    rep.add_argument("--results", default="artifacts/experiment/results.json")
    rep.add_argument("--out", default="artifacts/report")
    rep.add_argument("--docs", default="docs/实验报告.md")
    rep.set_defaults(func=cmd_report)

    pred = sub.add_parser("train-predictor", parents=[common], help="采集轨迹并训练趋势预判模型")
    pred.add_argument("--out", default="artifacts/prediction")
    pred.add_argument("--dataset", default=None)
    pred.add_argument("--trajectories", type=int, default=48)
    pred.add_argument("--steps", type=int, default=6)
    pred.add_argument("--epochs", type=int, default=500)
    pred.set_defaults(func=cmd_train_predictor)

    pat = sub.add_parser("train-pattern", parents=[common], help="训练缺陷模式识别模型")
    pat.add_argument("--out", default="artifacts/perception")
    pat.add_argument("--variants", type=int, default=3)
    pat.add_argument("--epochs", type=int, default=5)
    pat.set_defaults(func=cmd_train_pattern)

    perc = sub.add_parser("perceive", parents=[common], help="打印初始模型画像与缺陷")
    perc.add_argument("--pattern", default="artifacts/perception/pattern_model.npz")
    perc.set_defaults(func=cmd_perceive)

    gate = sub.add_parser("gate", help="执行 G0-G4 验收门禁")
    gate.add_argument("--config", default="acceptance/acceptance_gate_config.yaml")
    gate.add_argument("--change", default="acceptance/examples/change_g2_blocked.json")
    gate.add_argument("--out", default="artifacts/gate/verdict.json")
    gate.add_argument("--noise", default="", help="覆盖评测噪声，如 psi=0.015,5")
    gate.add_argument("--change-type", default="", help="按改进类型展示专用 floor")
    gate.add_argument("--explain", action="store_true", help="先打印各指标阈值策略")
    gate.set_defaults(func=cmd_gate)

    gcal = sub.add_parser("gate-calibrate", help="按评测噪声重标定门禁阈值")
    gcal.add_argument("--config", default="acceptance/acceptance_gate_config.yaml")
    gcal.add_argument("--noise", default="", help="如 ttft_pct=0.7,8 pass_at_1=0.006,8 psi=0.015,3")
    gcal.add_argument("--change-type", default="", help="按改进类型套用专用 floor")
    gcal.add_argument("--out", default="artifacts/gate/recalibrated.yaml")
    gcal.set_defaults(func=cmd_gate_calibrate)

    research = sub.add_parser("research", help="运行自主研究闭环（文献→设计→代码→实验→论文→复审）")
    research.add_argument("action", nargs="?", choices=["run", "survey", "submit"], default="run")
    research.add_argument("--cycles", type=int, default=2)
    research.add_argument("--out", default="artifacts/research")
    research.add_argument("--theme", default="")
    research.add_argument("--quick", action="store_true")
    research.add_argument("--venue", default="generic", help="投稿目标，取值见 selfevo.research.venues.VENUES")
    research.add_argument(
        "--anonymous",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否匿名化稿件；缺省时由目标 venue 的 profile 决定",
    )
    research.set_defaults(func=cmd_research)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
