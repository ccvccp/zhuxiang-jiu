"""假设选择与方法设计：把研究议程变成可执行的实验规格。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from selfevo.research.models import Hypothesis, MethodSpec


def load_agenda(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_agenda(agenda: dict[str, Any], path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(agenda, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def hypotheses(agenda: dict[str, Any]) -> list[Hypothesis]:
    return [Hypothesis(**item) for item in agenda.get("hypotheses", [])]


def select_next(agenda: dict[str, Any]) -> Hypothesis | None:
    pending = [h for h in hypotheses(agenda) if h.status == "pending"]
    if not pending:
        return None
    pending.sort(key=lambda h: (-h.priority, h.id))
    return pending[0]


def mark(agenda: dict[str, Any], hypothesis_id: str, status: str) -> None:
    for item in agenda.get("hypotheses", []):
        if item.get("id") == hypothesis_id:
            item["status"] = status
            return
    raise KeyError(hypothesis_id)


def design_method(hypothesis: Hypothesis) -> MethodSpec:
    if hypothesis.experiment == "predictor_benchmark":
        return MethodSpec(
            hypothesis_id=hypothesis.id,
            variant_name="hybrid_lstm_ridge",
            description="用验证集选择权重的 LSTM 集成 + 岭回归混合预判器",
            template="hybrid_predictor.py.tpl",
            params={"RIDGE_LAMBDA": 0.01, "DEFAULT_WEIGHT": 0.5},
            experiment="predictor_benchmark",
            baseline="LSTM ensemble",
            success_criterion="留出轨迹 MAE 低于 LSTM，且配对 bootstrap 95% CI 下界 > 0",
        )
    if hypothesis.experiment == "gate_sensitivity":
        return MethodSpec(
            hypothesis_id=hypothesis.id,
            variant_name="layered_gate_sim",
            description="在合成零效应/真效应混合流上比较 3%/1pp 与 8%/1.5pp 的误接收与真接收",
            template="gate_policy_sim.py.tpl",
            params={"DEFAULT_SEED": 7, "N_CHANGES": 800},
            experiment="gate_sensitivity",
            baseline="uniform_3pct_1pp",
            success_criterion="误接收率相对下降 ≥30%，真接收损失 ≤15pp",
        )
    if hypothesis.experiment == "ensemble_strategy_benchmark":
        return MethodSpec(
            hypothesis_id=hypothesis.id,
            variant_name="fixed_ridge_heavy_hybrid",
            description="固定 LSTM 权重 0.1 的岭回归为主混合，与验证集选权、岭回归对比",
            template="hybrid_predictor.py.tpl",
            params={"RIDGE_LAMBDA": 0.01, "DEFAULT_WEIGHT": 0.1},
            experiment="ensemble_strategy_benchmark",
            baseline="validation_selected_hybrid / ridge",
            success_criterion="固定 0.1 的 MAE 不劣于验证选权，且不超过岭回归的 1%",
        )
    if hypothesis.experiment == "ensemble_robustness":
        return MethodSpec(
            hypothesis_id=hypothesis.id,
            variant_name="fixed_ridge_heavy_robustness",
            description="10 次按轨迹分组的重复划分，比较岭回归、LSTM、固定 0.1 与验证选权",
            template="hybrid_predictor.py.tpl",
            params={"RIDGE_LAMBDA": 0.01, "DEFAULT_WEIGHT": 0.1},
            experiment="ensemble_robustness",
            baseline="ridge / validation_selected",
            success_criterion="固定 0.1 的平均 MAE 低于岭回归，且不高于验证选权",
        )
    if hypothesis.experiment == "external_replication":
        return MethodSpec(
            hypothesis_id=hypothesis.id,
            variant_name="fixed_ridge_heavy_external",
            description="在第二个任务族（4 类、28 维、深度 2 教师）上复现固定 0.1 混合的 10 次划分稳健性",
            template="hybrid_predictor.py.tpl",
            params={"RIDGE_LAMBDA": 0.01, "DEFAULT_WEIGHT": 0.1},
            experiment="external_replication",
            baseline="ridge / validation_selected on task2",
            success_criterion="固定 0.1 在 task2 上的平均 MAE 低于岭回归，且不高于验证选权",
        )
    if hypothesis.experiment == "selector_benchmark":
        return MethodSpec(
            hypothesis_id=hypothesis.id,
            variant_name="diversity_selector",
            description="在候选池中优先覆盖不同激活族，再按效用补足",
            template="diversity_selector.py.tpl",
            params={"DEFAULT_K": 2},
            experiment="selector_benchmark",
            baseline="utility_topk",
            success_criterion="最终选中方案的复合效用高于纯 Top-k",
        )
    raise ValueError(f"未知实验类型: {hypothesis.experiment}")
