"""自进化 Agent 主闭环：感知 → 预判 → 设计 → 评估 → 验证 → 提交/回滚。"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

from selfevo.agent.memory import EvolutionLedger
from selfevo.evolution.objective import (
    ObjectiveConfig,
    estimated_latency_ms,
    utility_for_flops,
)
from selfevo.evolution.planner import Plan, Planner, PlannerConfig
from selfevo.evolution.simulator import SimulationResult, Simulator
from selfevo.experiments.workload import Workload
from selfevo.model.genome import Genome
from selfevo.model.zoo import flawed_baseline
from selfevo.perception.engine import PerceptionEngine, PerceptionResult
from selfevo.perception.pattern import DefectPatternModel
from selfevo.perception.profile import PerceptionConfig, ProfileReport, profile_model
from selfevo.prediction.features import STEP_DIM, action_vector, state_from_profile
from selfevo.prediction.trend import EvolutionTrendModel
from selfevo.utils import ensure_dir, to_jsonable, write_json

DEFAULT_OUTPUT = "artifacts/agent"


@dataclass
class AgentConfig:
    max_rounds: int = 2
    plans_top_k: int = 8
    proxy_top_k: int = 5
    verify_top_k: int = 2
    min_utility_gain: float = 0.003
    max_val_accuracy_drop: float = 0.01
    enable_prediction: bool = True
    use_pattern: bool = True
    enable_ga: bool = True
    enable_pso: bool = True
    seed: int = 0
    verbose: bool = True
    save_models: bool = True
    output_dir: str | None = None

    @classmethod
    def quick(cls, seed: int = 0) -> "AgentConfig":
        return cls(
            max_rounds=1,
            plans_top_k=6,
            proxy_top_k=3,
            verify_top_k=1,
            seed=seed,
            output_dir=f"artifacts/agent/quick-seed{seed}",
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EvolutionRun:
    run_id: str
    baseline: dict[str, Any]
    final: dict[str, Any]
    rounds: list[dict[str, Any]]
    ledger: dict[str, Any]
    config: dict[str, Any]
    timings: dict[str, Any]
    cost: dict[str, Any]
    predictor_metrics: dict[str, Any] | None = None
    pattern_metrics: dict[str, Any] | None = None
    improved: bool = False
    stop_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable(
            {
                "run_id": self.run_id,
                "baseline": self.baseline,
                "final": self.final,
                "rounds": self.rounds,
                "ledger": self.ledger,
                "config": self.config,
                "timings": self.timings,
                "cost": self.cost,
                "predictor_metrics": self.predictor_metrics,
                "pattern_metrics": self.pattern_metrics,
                "improved": self.improved,
                "stop_reason": self.stop_reason,
            }
        )

    def save(self, output_dir: str | Path | None = None) -> Path:
        out = ensure_dir(output_dir or DEFAULT_OUTPUT)
        write_json(out / "run.json", self.to_dict())
        (out / "ledger.json").write_text(
            json.dumps(self.ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return out

    def summary(self) -> str:
        b, f = self.baseline, self.final
        return (
            f"{self.run_id}: acc {b['test_accuracy']:.4f} -> {f['test_accuracy']:.4f} "
            f"({f['test_accuracy'] - b['test_accuracy']:+.4f}), "
            f"val_util {b['val_utility']:.4f} -> {f['val_utility']:.4f}, "
            f"params {b['params']} -> {f['params']}, "
            f"equiv_latency {b['equiv_latency_ms']:.4f} -> {f['equiv_latency_ms']:.4f} ms, "
            f"rounds={len(self.rounds)}"
        )


class EvolveAgent:
    def __init__(
        self,
        workload: Workload,
        config: AgentConfig | None = None,
        *,
        perception_config: PerceptionConfig | None = None,
        objective: ObjectiveConfig | None = None,
        predictor: EvolutionTrendModel | None = None,
        predictor_metrics: dict[str, Any] | None = None,
        pattern_model: DefectPatternModel | None = None,
        pattern_metrics: dict[str, Any] | None = None,
    ) -> None:
        self.workload = workload
        self.config = config or AgentConfig()
        self.perception_config = perception_config or PerceptionConfig()
        self.objective = objective or ObjectiveConfig(
            param_budget=self.perception_config.param_budget,
            latency_budget_ms=self.perception_config.latency_budget_ms,
            flops_budget=self.perception_config.flops_budget,
        )
        self.predictor = predictor
        self.predictor_metrics = predictor_metrics
        self.pattern_model = pattern_model
        self.pattern_metrics = pattern_metrics
        self.planner = Planner(
            PlannerConfig(
                enable_ga=self.config.enable_ga,
                enable_pso=self.config.enable_pso,
                top_k=self.config.plans_top_k,
            ),
            perception_config=self.perception_config,
            objective=self.objective,
        )
        self.engine = PerceptionEngine(self.perception_config, pattern_model)

    # ------------------------------------------------------------------ #
    def run(
        self,
        initial_genome: Genome | None = None,
        *,
        output_dir: str | Path | None = None,
    ) -> EvolutionRun:
        cfg = self.config
        out = Path(output_dir or cfg.output_dir or DEFAULT_OUTPUT)
        run_id = f"agent-seed{cfg.seed}-" + time.strftime("%H%M%S")
        ledger = EvolutionLedger(run_id)
        sim = Simulator(self.workload, config=self.perception_config, seed=cfg.seed)
        t_start = time.perf_counter()
        genome = initial_genome or flawed_baseline()

        base_sim = sim.run(genome, "full")
        assert base_sim.model is not None
        base_report = profile_model(
            base_sim.model,
            genome,
            self.workload,
            history=base_sim.train_result,
            config=self.perception_config,
        )
        perc = self.engine.perceive(
            base_sim.model, genome, self.workload, history=base_sim.train_result
        )
        incumbent = {
            "genome": genome,
            "model": base_sim.model,
            "sim": base_sim,
            "report": base_report,
            "perception": perc,
            "val_accuracy": base_sim.val_accuracy,
            "val_ece": base_sim.val_ece,
            "utility": utility_for_flops(
                base_sim.val_accuracy, base_sim.flops, base_sim.params, base_sim.val_ece, self.objective
            ),
        }
        baseline_snapshot = self._snapshot(base_report, genome, incumbent["utility"], perc)
        ledger.log("baseline", 0, baseline_snapshot, time.perf_counter() - t_start)
        if cfg.verbose:
            print(f"[agent] baseline {genome.describe()} | {perc.report.summary()}")
            print(f"[agent] defects: {perc.summary()}")

        rounds: list[dict[str, Any]] = []
        history_steps: list[np.ndarray] = []
        stop_reason = "达到最大进化轮数"

        for round_index in range(cfg.max_rounds):
            t_round = time.perf_counter()
            if not perc.defects:
                stop_reason = "未检测到显著架构缺陷"
                break
            if perc.health_score >= 0.92:
                stop_reason = "模型健康度已达阈值，停止不必要的进化"
                break

            current_genome = incumbent["genome"]
            delta_fn = self._make_delta_fn(incumbent, history_steps)
            plans, planner_stats = self.planner.build(
                perc.defects,
                perc.report,
                input_dim=self.workload.input_dim,
                num_classes=self.workload.num_classes,
                n_train=len(self.workload.train),
                delta_fn=delta_fn,
                use_ga=cfg.enable_ga,
                use_pso=cfg.enable_pso,
                seed=cfg.seed + round_index,
            )
            plans = plans[: cfg.plans_top_k]
            ledger.log(
                "design",
                round_index,
                {
                    "defects": [d.to_dict() for d in perc.defects],
                    "health_score": perc.health_score,
                    "planner": planner_stats,
                    "plans": [p.to_dict() for p in plans],
                },
                time.perf_counter() - t_round,
            )

            proxies = self._proxy_stage(plans, incumbent, sim)
            verified = self._verify_stage(proxies, sim)
            if not verified:
                stop_reason = "没有可验证的候选方案"
                break
            best = max(verified, key=lambda x: x["val_utility"])
            current_utility = incumbent["utility"]
            improved = best["val_utility"] >= current_utility + cfg.min_utility_gain
            accuracy_ok = best["val_accuracy"] >= incumbent["val_accuracy"] - cfg.max_val_accuracy_drop
            accepted = bool(improved and accuracy_ok)

            explanation = None
            if self.predictor is not None and cfg.enable_prediction:
                try:
                    from selfevo.prediction.explain import explain_action

                    explanation = explain_action(
                        self.predictor,
                        history_steps,
                        perc.report,
                        best["plan"].genome,
                        input_dim=self.workload.input_dim,
                        num_classes=self.workload.num_classes,
                        n_permutations=32,
                        seed=cfg.seed + round_index,
                    )
                except Exception:
                    explanation = None

            round_record = {
                "round": round_index,
                "health_before": perc.health_score,
                "defects": [d.to_dict() for d in perc.defects],
                "planner_stats": planner_stats,
                "plans": [p.to_dict() for p in plans],
                "proxies": [self._proxy_record(p) for p in proxies],
                "verifications": [self._verification_record(v) for v in verified],
                "selected": self._verification_record(best),
                "explanation": explanation,
                "incumbent_utility": current_utility,
                "candidate_utility": best["val_utility"],
                "accepted": accepted,
                "decision": "commit" if accepted else "rollback",
                "reason": (
                    f"验证效用 {best['val_utility']:.4f} vs 当前 {current_utility:.4f}"
                    if accepted
                    else f"未达到最小增益（候选 {best['val_utility']:.4f}，当前 {current_utility:.4f}）"
                ),
                "seconds": time.perf_counter() - t_round,
            }
            rounds.append(round_record)
            ledger.log("verify", round_index, round_record, time.perf_counter() - t_round)

            if not accepted:
                stop_reason = "候选方案未通过验证，保留当前模型（回滚）"
                if cfg.verbose:
                    print(f"[agent] round {round_index}: rollback — {best['plan'].label}")
                break

            before_report = perc.report
            step = np.concatenate(
                [
                    state_from_profile(before_report),
                    action_vector(
                        current_genome,
                        best["plan"].genome,
                        self.workload.input_dim,
                        self.workload.num_classes,
                    ),
                ]
            )
            history_steps.append(step)

            new_model = best["result"].model
            assert new_model is not None
            new_genome = best["plan"].genome
            new_sim = best["result"]
            new_report = profile_model(
                new_model,
                new_genome,
                self.workload,
                history=new_sim.train_result,
                config=self.perception_config,
            )
            perc = self.engine.perceive(
                new_model, new_genome, self.workload, history=new_sim.train_result
            )
            incumbent = {
                "genome": new_genome,
                "model": new_model,
                "sim": new_sim,
                "report": new_report,
                "perception": perc,
                "val_accuracy": new_sim.val_accuracy,
                "val_ece": new_sim.val_ece,
                "utility": best["val_utility"],
            }
            if cfg.verbose:
                print(
                    f"[agent] round {round_index}: commit {best['plan'].label} | "
                    f"val {new_sim.val_accuracy:.4f} util {best['val_utility']:.4f} | "
                    f"{perc.report.summary()}"
                )

        final_report = incumbent["report"]
        final_snapshot = self._snapshot(
            final_report, incumbent["genome"], incumbent["utility"], incumbent["perception"]
        )
        wall = time.perf_counter() - t_start
        cost = {
            "evaluations": sim.evaluations,
            "training_seconds": round(sim.training_seconds, 3),
            "wall_seconds": round(wall, 3),
        }
        run = EvolutionRun(
            run_id=run_id,
            baseline=baseline_snapshot,
            final=final_snapshot,
            rounds=rounds,
            ledger=ledger.to_dict(),
            config={**cfg.to_dict(), "perception": self.perception_config.to_dict(),
                    "objective": self.objective.to_dict()},
            timings={"wall_seconds": round(wall, 3), "training_seconds": round(sim.training_seconds, 3)},
            cost=cost,
            predictor_metrics=self.predictor_metrics,
            pattern_metrics=self.pattern_metrics,
            improved=bool(final_snapshot["val_utility"] > baseline_snapshot["val_utility"] + 1e-9),
            stop_reason=stop_reason,
        )
        run.save(out)
        if cfg.save_models:
            model_dir = ensure_dir(out / "models")
            base_sim.model.save(model_dir / "baseline.npz", meta={"genome": genome.to_dict()})
            incumbent["model"].save(
                model_dir / "final.npz", meta={"genome": incumbent["genome"].to_dict()}
            )
        if cfg.verbose:
            print(f"[agent] {run.summary()} | stop: {stop_reason} | cost: {cost}")
        return run

    # ------------------------------------------------------------------ #
    def _make_delta_fn(
        self, incumbent: dict[str, Any], history_steps: list[np.ndarray]
    ) -> Callable[[Genome], float] | None:
        if not self.config.enable_prediction or self.predictor is None:
            return None

        def delta_fn(genome: Genome) -> float:
            try:
                return self.predictor.predict_delta(
                    history_steps,
                    incumbent["report"],
                    genome,
                    input_dim=self.workload.input_dim,
                    num_classes=self.workload.num_classes,
                )
            except Exception:
                return 0.0

        return delta_fn

    def _estimated_latency(self, genome: Genome, incumbent: dict[str, Any]) -> float:
        base_latency = max(float(incumbent["report"].latency_ms), 1e-6)
        base_flops = max(float(incumbent["report"].flops), 1.0)
        flops = genome.flops(self.workload.input_dim, self.workload.num_classes)
        return base_latency * flops / base_flops

    def _proxy_stage(
        self, plans: list[Plan], incumbent: dict[str, Any], sim: Simulator
    ) -> list[dict[str, Any]]:
        proxies: list[dict[str, Any]] = []
        for plan in self._diverse(plans, self.config.proxy_top_k):
            result = sim.run(plan.genome, "proxy")
            proxy_utility = utility_for_flops(
                result.val_accuracy, result.flops, result.params, result.val_ece, self.objective
            )
            combined = 0.55 * proxy_utility + 0.45 * plan.score
            proxies.append(
                {
                    "plan": plan,
                    "result": result,
                    "estimated_latency": estimated_latency_ms(result.flops, self.objective),
                    "proxy_utility": proxy_utility,
                    "combined": combined,
                }
            )
        proxies.sort(key=lambda x: x["combined"], reverse=True)
        return proxies

    @staticmethod
    def _diverse(plans: list[Plan], k: int) -> list[Plan]:
        """优先覆盖不同激活函数，再按得分补足，避免代理评估同质化。"""
        selected: list[Plan] = []
        seen_uids: set[str] = set()
        activations: set[str] = set()
        for plan in plans:
            if len(selected) >= k:
                break
            if plan.uid in seen_uids:
                continue
            if not selected or plan.genome.activation not in activations:
                selected.append(plan)
                seen_uids.add(plan.uid)
                activations.add(plan.genome.activation)
        for plan in plans:
            if len(selected) >= k:
                break
            if plan.uid not in seen_uids:
                selected.append(plan)
                seen_uids.add(plan.uid)
        return selected

    def _verify_stage(
        self, proxies: list[dict[str, Any]], sim: Simulator
    ) -> list[dict[str, Any]]:
        verified: list[dict[str, Any]] = []
        chosen: list[dict[str, Any]] = []
        chosen_uids: set[str] = set()
        for item in proxies:
            if len(chosen) >= self.config.verify_top_k:
                break
            uid = item["plan"].uid
            if uid in chosen_uids:
                continue
            if not chosen or all(
                item["plan"].genome.activation != c["plan"].genome.activation for c in chosen
            ):
                chosen.append(item)
                chosen_uids.add(uid)
        for item in proxies:
            if len(chosen) >= self.config.verify_top_k:
                break
            uid = item["plan"].uid
            if uid not in chosen_uids:
                chosen.append(item)
                chosen_uids.add(uid)
        for item in chosen[: self.config.verify_top_k]:
            result = sim.run(item["plan"].genome, "full")
            val_utility = utility_for_flops(
                result.val_accuracy, result.flops, result.params, result.val_ece, self.objective
            )
            verified.append(
                {
                    "plan": item["plan"],
                    "result": result,
                    "proxy": item,
                    "val_utility": val_utility,
                    "val_accuracy": result.val_accuracy,
                }
            )
        verified.sort(key=lambda x: x["val_utility"], reverse=True)
        return verified

    # ------------------------------------------------------------------ #
    def _snapshot(
        self,
        report: ProfileReport,
        genome: Genome,
        val_utility: float,
        perception: PerceptionResult | None = None,
    ) -> dict[str, Any]:
        payload = {
            "genome": genome.to_dict(),
            "genome_uid": genome.uid,
            "test_accuracy": report.accuracy,
            "macro_f1": report.macro_f1,
            "ece": report.ece,
            "drift_accuracy": report.drift_accuracy,
            "hard_accuracy": report.hard_accuracy,
            "val_accuracy": report.val_accuracy,
            "val_utility": float(val_utility),
            "test_utility": utility_for_flops(
                report.accuracy, report.flops, report.params, report.ece, self.objective
            ),
            "params": report.params,
            "latency_ms": report.latency_ms,
            "equiv_latency_ms": report.indicators["equiv_latency_ms"],
            "latency_p90_ms": report.latency_p90_ms,
            "flops": report.flops,
            "model_kb": report.model_kb,
        }
        if perception is not None:
            payload["health_score"] = perception.health_score
            payload["defects"] = [d.code for d in perception.defects]
        return payload

    def _proxy_record(self, item: dict[str, Any]) -> dict[str, Any]:
        p: Plan = item["plan"]
        r: SimulationResult = item["result"]
        return {
            "code": p.code,
            "label": p.label,
            "source": p.source,
            "genome": p.genome.to_dict(),
            "genome_uid": p.genome.uid,
            "plan_score": p.score,
            "predicted_delta": p.predicted_delta,
            "proxy_val_accuracy": r.val_accuracy,
            "proxy_params": r.params,
            "estimated_latency_ms": item["estimated_latency"],
            "proxy_utility": item["proxy_utility"],
            "combined": item["combined"],
            "seconds": r.seconds,
        }

    def _verification_record(self, item: dict[str, Any]) -> dict[str, Any]:
        p: Plan = item["plan"]
        r: SimulationResult = item["result"]
        return {
            "code": p.code,
            "label": p.label,
            "source": p.source,
            "genome": p.genome.to_dict(),
            "genome_uid": p.genome.uid,
            "val_accuracy": r.val_accuracy,
            "val_ece": r.val_ece,
            "test_accuracy": r.test_accuracy,
            "test_macro_f1": r.test_macro_f1,
            "val_utility": item["val_utility"],
            "params": r.params,
            "latency_ms": r.latency_ms,
            "seconds": r.seconds,
            "epochs_run": r.epochs_run,
        }
