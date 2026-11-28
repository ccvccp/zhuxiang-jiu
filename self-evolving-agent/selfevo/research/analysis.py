"""实验分析：把实验结果转成可写入论文的 Finding。"""

from __future__ import annotations

from selfevo.research.models import ExperimentResult, Finding, Hypothesis


def analyze(hypothesis: Hypothesis, result: ExperimentResult) -> Finding:
    if result.error:
        return Finding(
            hypothesis_id=hypothesis.id,
            title=hypothesis.title,
            supported=False,
            summary=f"实验未能完成：{result.error}",
            evidence={"error": result.error},
            caveats=["运行失败，不能据此支持或否定假设"],
        )

    if hypothesis.experiment == "predictor_benchmark":
        mae_lstm = float(result.metrics.get("test_mae_lstm", 0.0))
        mae_hybrid = float(result.metrics.get("test_mae_hybrid", 0.0))
        best_single = float(result.metrics.get("best_single_mae", mae_lstm))
        beats_best = bool(result.metrics.get("beats_best_single", False))
        improvement = float(result.metrics.get("relative_improvement", 0.0))
        ci_low = float(result.metrics.get("ci_low", 0.0))
        summary = (
            f"混合预判将留出 MAE 从 {mae_lstm:.4f} 降至 {mae_hybrid:.4f}"
            f"（相对改善 {improvement * 100:.1f}%），配对 bootstrap 95% CI 下界为 {ci_low:.4f}。"
        )
        if not beats_best:
            summary += f" 但未超过最佳单模型（MAE {best_single:.4f}），尚不足以证明混合优于岭回归。"
        return Finding(
            hypothesis_id=hypothesis.id,
            title=hypothesis.title,
            supported=bool(result.success),
            summary=summary,
            evidence=dict(result.metrics),
            caveats=[
                "轨迹来自 48 条合成轨迹，测试样本仅数十条",
                "混合权重在内层验证集选择，未使用测试集调参；权重选择本身可能过拟合内层验证",
                "岭回归与 LSTM 的误差差异较小，需在真实数据上复核",
                f"最佳单模型 MAE={best_single:.4f}；混合未超过它" if not beats_best else "混合超过最佳单模型",
            ],
        )

    if hypothesis.experiment == "ensemble_strategy_benchmark":
        fixed = float(result.metrics.get("fixed_mae", 0.0))
        selected = float(result.metrics.get("selected_mae", 0.0))
        ridge = float(result.metrics.get("ridge_mae", 0.0))
        rel = float(result.metrics.get("relative_to_ridge", 0.0))
        summary = (
            f"固定 0.1 混合的 MAE 为 {fixed:.4f}，验证选权为 {selected:.4f}，"
            f"岭回归为 {ridge:.4f}（相对岭回归 {rel * 100:+.1f}%）。"
        )
        return Finding(
            hypothesis_id=hypothesis.id,
            title=hypothesis.title,
            supported=bool(result.success),
            summary=summary,
            evidence=dict(result.metrics),
            caveats=[
                "固定权重 0.1 是预注册值，未在测试集上调参",
                "测试样本仅 60 条，MAE 差异可能不稳定",
                "若固定 0.1 仅与岭回归持平，工程上应优先选择更简单的岭回归",
            ],
        )

    if hypothesis.experiment == "ensemble_robustness":
        fixed = float(result.metrics.get("fixed_mean", 0.0))
        ridge = float(result.metrics.get("ridge_mean", 0.0))
        selected = float(result.metrics.get("selected_mean", 0.0))
        fixed_std = float(result.metrics.get("fixed_std", 0.0))
        selected_std = float(result.metrics.get("selected_std", 0.0))
        summary = (
            f"{result.metrics.get('n_seeds', 0)} 次轨迹划分上，固定 0.1 的平均 MAE 为 {fixed:.4f}"
            f"（std {fixed_std:.4f}），岭回归为 {ridge:.4f}，验证选权为 {selected:.4f}"
            f"（std {selected_std:.4f}）。"
        )
        if fixed < ridge and fixed > selected:
            summary += " 固定 0.1 优于岭回归，但平均不如验证选权；它的优势是低方差而非高均值。"
        return Finding(
            hypothesis_id=hypothesis.id,
            title=hypothesis.title,
            supported=bool(result.success),
            summary=summary,
            evidence=dict(result.metrics),
            caveats=[
                "10 次划分仍来自同一批 48 条合成轨迹，不是独立数据集",
                "验证选权的均值更低但方差更大；均值与稳定性需要按业务目标取舍",
                "固定 0.1 是预注册值，未在测试划分上调参",
            ],
        )

    if hypothesis.experiment == "external_replication":
        fixed = float(result.metrics.get("fixed_mean", 0.0))
        ridge = float(result.metrics.get("ridge_mean", 0.0))
        selected = float(result.metrics.get("selected_mean", 0.0))
        summary = (
            f"第二任务族（4 类、28 维）的 {result.metrics.get('n_seeds', 0)} 次划分上，"
            f"固定 0.1 的平均 MAE 为 {fixed:.4f}，岭回归为 {ridge:.4f}，验证选权为 {selected:.4f}。"
        )
        if fixed >= selected:
            summary += " 固定 0.1 未能在第二任务族上复现“不劣于验证选权”的结论，说明该优势是任务相关的。"
        return Finding(
            hypothesis_id=hypothesis.id,
            title=hypothesis.title,
            supported=bool(result.success),
            summary=summary,
            evidence=dict(result.metrics),
            caveats=[
                "第二任务族的预判模型本身弱于岭回归，外部复现受模型质量限制",
                "10 次划分仍来自同一批 48 条第二任务轨迹",
                "第二任务族与主任务共享同一生成器家族，只是类别/维度/教师深度不同",
            ],
        )

    if hypothesis.experiment == "gate_sensitivity":
        pass_reduction = float(result.metrics.get("pass_false_accept_reduction", 0.0))
        pass_loss = float(result.metrics.get("pass_true_accept_loss", 0.0))
        decode_reduction = float(result.metrics.get("decode_false_accept_reduction", 0.0))
        decode_loss = float(result.metrics.get("decode_true_accept_loss", 0.0))
        summary = (
            f"高噪声下，表 6 阈值相对统一 3%/1pp：pass@1 误接收下降 {pass_reduction * 100:.1f}%、"
            f"真接收损失 {pass_loss * 100:.1f}pp；decode 误接收下降 {decode_reduction * 100:.1f}%、"
            f"真接收损失 {decode_loss * 100:.1f}pp。"
        )
        return Finding(
            hypothesis_id=hypothesis.id,
            title=hypothesis.title,
            supported=bool(result.success),
            summary=summary,
            evidence=dict(result.metrics),
            caveats=[
                "模拟假设零效应占 60%，真效应分布为人为设定",
                "门禁判定使用配对 bootstrap 近似，未覆盖 G3/G4",
                "阈值提高的收益依赖误接收/真接收的相对成本，需业务侧定价",
            ],
        )

    if hypothesis.experiment == "selector_benchmark":
        delta = float(result.metrics.get("delta", 0.0))
        summary = f"多样性选择的选中方案真实效用比 Top-k 高 {delta:.4f}。"
        return Finding(
            hypothesis_id=hypothesis.id,
            title=hypothesis.title,
            supported=bool(result.success),
            summary=summary,
            evidence=dict(result.metrics),
            caveats=["候选池为合成分布，未覆盖真实代理评分偏差"],
        )

    return Finding(
        hypothesis_id=hypothesis.id,
        title=hypothesis.title,
        supported=False,
        summary="未知实验类型，无法分析。",
        evidence={},
        caveats=["分析器未实现该实验类型的规则"],
    )
