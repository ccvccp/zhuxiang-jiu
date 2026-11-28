"""进化方案规划：规则候选 + GA 全局搜索 + PSO 局部精化 + 预判排序。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable

import numpy as np

from selfevo.evolution.ga import GAConfig, run_ga
from selfevo.evolution.objective import ObjectiveConfig, utility_for_flops
from selfevo.evolution.pso import PSOConfig, run_pso
from selfevo.evolution.rules import Action, RuleLibrary, drop_layer, fit_param_budget
from selfevo.evolution.theory import TheoryReport, analyze
from selfevo.model.genome import Genome
from selfevo.perception.defects import Defect
from selfevo.perception.profile import PerceptionConfig, ProfileReport


@dataclass
class PlannerConfig:
    max_rule_plans: int = 10
    enable_ga: bool = True
    enable_pso: bool = True
    ga: GAConfig = field(default_factory=lambda: GAConfig(population_size=14, generations=4, max_evaluations=80))
    pso: PSOConfig = field(default_factory=lambda: PSOConfig(particles=8, iterations=5))
    max_params: int = 200_000
    top_k: int = 4
    prediction_weight: float = 0.75

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_rule_plans": self.max_rule_plans,
            "enable_ga": self.enable_ga,
            "enable_pso": self.enable_pso,
            "ga": self.ga.to_dict(),
            "pso": self.pso.to_dict(),
            "top_k": self.top_k,
            "prediction_weight": self.prediction_weight,
        }


@dataclass
class Plan:
    code: str
    label: str
    rationale: str
    genome: Genome
    source: str
    addresses: list[str]
    expected: dict[str, float]
    theory: TheoryReport
    score: float
    predicted_delta: float | None = None
    predicted_accuracy: float | None = None
    predicted_utility: float | None = None
    prior_score: float = 0.0

    @property
    def uid(self) -> str:
        return self.genome.uid

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "rationale": self.rationale,
            "genome": self.genome.to_dict(),
            "genome_uid": self.genome.uid,
            "source": self.source,
            "addresses": self.addresses,
            "expected": self.expected,
            "theory": self.theory.to_dict(),
            "score": self.score,
            "predicted_delta": self.predicted_delta,
            "predicted_accuracy": self.predicted_accuracy,
            "predicted_utility": self.predicted_utility,
            "prior_score": self.prior_score,
        }


class Planner:
    """混合策略规划器。

    - 规则库提供可解释的“缺陷 → 动作”候选；
    - GA 在基因空间中做全局重组与变异；
    - PSO 在最优点附近做连续超参精化；
    - 预判模型（可选）为每个方案给出性能增量预测，用于排序。
    """

    def __init__(
        self,
        config: PlannerConfig | None = None,
        perception_config: PerceptionConfig | None = None,
        objective: ObjectiveConfig | None = None,
    ) -> None:
        self.config = config or PlannerConfig()
        self.perception_config = perception_config or PerceptionConfig()
        self.objective = objective or ObjectiveConfig()
        self.rule_library = RuleLibrary(
            param_budget=self.perception_config.param_budget,
            target_latency_ms=self.perception_config.latency_budget_ms,
        )

    # ------------------------------------------------------------------ #
    def build(
        self,
        defects: list[Defect],
        current: ProfileReport,
        *,
        input_dim: int,
        num_classes: int,
        n_train: int,
        delta_fn: Callable[[Genome], float] | None = None,
        use_ga: bool | None = None,
        use_pso: bool | None = None,
        seed: int = 0,
    ) -> tuple[list[Plan], dict[str, Any]]:
        import time

        t0 = time.perf_counter()
        genome = Genome.from_dict(current.genome)
        actions = self.rule_library.propose(
            defects, genome, input_dim, num_classes, max_actions=self.config.max_rule_plans
        )
        plans: dict[str, Plan] = {}

        def score_of(g: Genome, source: str, label: str, rationale: str,
                     addresses: list[str], expected: dict[str, float]) -> Plan:
            theory = analyze(g, input_dim, num_classes, n_train, self.perception_config)
            predicted_delta = None
            predicted_acc = None
            predicted_util = None
            if delta_fn is not None:
                predicted_delta = float(delta_fn(g))
                predicted_acc = float(np.clip(current.val_accuracy + predicted_delta, 0.0, 1.0))
                predicted_util = utility_for_flops(
                    predicted_acc,
                    theory.flops,
                    theory.params,
                    current.val_ece * (0.9 if g.label_smoothing > genome.label_smoothing else 1.0),
                    self.objective,
                )
            base_util = utility_for_flops(
                current.val_accuracy,
                theory.flops,
                theory.params,
                current.val_ece,
                self.objective,
            )
            if predicted_util is None:
                bonus = float(expected.get("accuracy", 0.0)) * (0.5 + (defects[0].severity if defects else 0.0))
                predicted_acc = float(np.clip(current.val_accuracy + bonus, 0.0, 1.0))
                predicted_util = utility_for_flops(
                    predicted_acc,
                    theory.flops,
                    theory.params,
                    current.val_ece,
                    self.objective,
                )
                score = 0.55 * base_util + 0.45 * predicted_util
            else:
                score = predicted_util
            score += 0.02 * (theory.prior_score - 0.5)
            if defects and set(addresses) & {defects[0].code}:
                score += 0.002
            return Plan(
                code=f"{source}:{label}",
                label=label,
                rationale=rationale,
                genome=g,
                source=source,
                addresses=addresses,
                expected=expected,
                theory=theory,
                score=float(score),
                predicted_delta=predicted_delta,
                predicted_accuracy=predicted_acc,
                predicted_utility=predicted_util,
                prior_score=theory.prior_score,
            )

        for action in actions:
            if action.genome.param_count(input_dim, num_classes) > self.config.max_params:
                continue
            p = score_of(
                action.genome, "rule", action.label, action.rationale, action.addresses, action.expected
            )
            plans.setdefault(p.uid, p)

        stats: dict[str, Any] = {"rule_candidates": len(actions), "ga_evaluations": 0,
                                 "pso_evaluations": 0, "planner_seconds": 0.0}

        # 探索性候选：保证激活函数/深度方向被覆盖，避免规则候选同质化
        explore_bases = sorted(plans.values(), key=lambda p: p.score, reverse=True)[:2]
        seen_activations = {p.genome.activation for p in plans.values()}
        for base_plan in explore_bases:
            compact = fit_param_budget(
                base_plan.genome, input_dim, num_classes, self.perception_config.param_budget
            )
            variants = [compact]
            if compact.depth > 2:
                variants.append(drop_layer(compact))
            for variant in variants:
                for act in ("tanh", "gelu", "relu"):
                    if act == variant.activation or act in seen_activations:
                        continue
                    g = variant.with_updates(
                        activation=act,
                        norm="layernorm",
                        dropout=max(0.05, variant.dropout),
                    )
                    if g.param_count(input_dim, num_classes) > self.config.max_params:
                        continue
                    p = score_of(
                        g, "explore", f"探索：{act} 激活（预算内）",
                        f"把候选压到参数预算内，并把 {variant.activation} 替换为 {act}，探索激活空间。",
                        [], {"accuracy": 0.0},
                    )
                    plans.setdefault(p.uid, p)
                    seen_activations.add(act)

        # 随机结构变异：提供规则之外的多样性
        for i in range(3):
            base_plan = sorted(plans.values(), key=lambda p: p.score, reverse=True)[0]
            g = base_plan.genome.mutate(np.random.default_rng(seed + 100 + i))
            if g.param_count(input_dim, num_classes) > self.config.max_params:
                continue
            p = score_of(
                g, "explore", "随机变异探索", "对当前最优规则候选做一次随机结构/超参变异。",
                [], {"accuracy": 0.0},
            )
            plans.setdefault(p.uid, p)

        # GA：以规则候选 + 当前模型为种子，在预判得分上搜索
        if use_ga is None:
            use_ga = self.config.enable_ga
        if use_ga:
            seeds = [p.genome for p in plans.values()] + [genome]
            ga_result = run_ga(
                seeds,
                lambda g: self._fast_score(g, current, input_dim, num_classes, n_train, delta_fn),
                input_dim=input_dim,
                num_classes=num_classes,
                config=self.config.ga,
            )
            stats["ga_evaluations"] = ga_result.evaluations
            stats["ga_history"] = ga_result.history
            for g in [ga_result.best] + ga_result.population[:2]:
                if g.param_count(input_dim, num_classes) > self.config.max_params:
                    continue
                p = score_of(g, "ga", "GA 搜索候选", "通过选择/交叉/变异在架构基因空间中搜索到的候选。", [], {"accuracy": 0.0})
                plans.setdefault(p.uid, p)

        # PSO：在最规则候选附近做连续超参精化
        if use_pso is None:
            use_pso = self.config.enable_pso
        if use_pso and plans:
            best_rule = max(plans.values(), key=lambda p: p.score)
            pso_result = run_pso(
                best_rule.genome,
                lambda g: self._fast_score(g, current, input_dim, num_classes, n_train, delta_fn),
                input_dim=input_dim,
                num_classes=num_classes,
                config=self.config.pso,
            )
            stats["pso_evaluations"] = pso_result.evaluations
            stats["pso_history"] = pso_result.history
            if pso_result.best.param_count(input_dim, num_classes) <= self.config.max_params:
                p = score_of(
                    pso_result.best, "pso", "PSO 精化候选",
                    "在规则最优点附近对宽度、深度、Dropout、学习率与归一化做连续搜索。", [], {"accuracy": 0.0},
                )
                plans.setdefault(p.uid, p)

        ranked = sorted(plans.values(), key=lambda p: (p.score, p.theory.prior_score), reverse=True)
        stats["planner_seconds"] = time.perf_counter() - t0
        stats["plans_total"] = len(ranked)
        return ranked[: self.config.top_k], stats

    # ------------------------------------------------------------------ #
    def _fast_score(
        self,
        genome: Genome,
        current: ProfileReport,
        input_dim: int,
        num_classes: int,
        n_train: int,
        delta_fn: Callable[[Genome], float] | None,
    ) -> float:
        theory = analyze(genome, input_dim, num_classes, n_train, self.perception_config)
        if delta_fn is not None:
            delta = float(delta_fn(genome))
            acc = float(np.clip(current.val_accuracy + delta, 0.0, 1.0))
        else:
            acc = current.val_accuracy
        return utility_for_flops(acc, theory.flops, theory.params, current.val_ece, self.objective) + 0.02 * (
            theory.prior_score - 0.5
        )
