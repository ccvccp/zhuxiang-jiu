# Supplementary Material

## Hypotheses and outcomes

| ID | Supported | Summary |
| --- | --- | --- |
| H1 | True | 混合预判将留出 MAE 从 0.0667 降至 0.0609（相对改善 8.7%），配对 bootstrap 95% CI 下界为 0.0019。 但未超过最佳单模型（MAE 0.0597），尚不足以证明混合优于岭回归。 |
| H2 | False | 高噪声下，表 6 阈值相对统一 3%/1pp：pass@1 误接收下降 94.4%、真接收损失 17.9pp；decode 误接收下降 100.0%、真接收损失 48.8pp。 |
| H3 | False | 多样性选择的选中方案真实效用比 Top-k 高 -0.0012。 |
| H4 | True | 固定 0.1 混合的 MAE 为 0.0573，验证选权为 0.0609，岭回归为 0.0597（相对岭回归 -4.1%）。 |
| H5 | False | 10 次轨迹划分上，固定 0.1 的平均 MAE 为 0.0550（std 0.0040），岭回归为 0.0573，验证选权为 0.0519（std 0.0094）。 固定 0.1 优于岭回归，但平均不如验证选权；它的优势是低方差而非高均值。 |
| H6 | True | 第二任务族（4 类、28 维）的 10 次划分上，固定 0.1 的平均 MAE 为 0.0462，岭回归为 0.0471，验证选权为 0.0490。 |

## Experiments

| Experiment | Hypothesis | Success | Key metrics |
| --- | --- | --- | --- |
| predictor_benchmark | H1 | True | test_mae_lstm=0.0667, test_mae_hybrid=0.0609, best_single_mae=0.0597, relative_improvement=0.0870, best_weight=0.7500, ci_low=0.0019, ci_high=0.0098 |
| gate_sensitivity | H2 | False | pass_false_accept_reduction=0.9444, pass_true_accept_loss=0.1794, decode_false_accept_reduction=1.0000, decode_true_accept_loss=0.4882 |
| selector_benchmark | H3 | False | topk_utility=0.8286, diversity_utility=0.8274, delta=-0.0012, ci_low=-0.0020 |
| ensemble_strategy_benchmark | H4 | True | fixed_mae=0.0573, selected_mae=0.0609, ridge_mae=0.0597, relative_to_ridge=-0.0409, ci_low=-0.0065, best_weight=0.7500 |
| ensemble_robustness | H5 | False | fixed_mean=0.0550, ridge_mean=0.0573, selected_mean=0.0519, fixed_std=0.0040, selected_std=0.0094, ci_low_vs_ridge=0.0018, ci_low_vs_selected=-0.0069 |
| external_replication | H6 | True | fixed_mean=0.0462, ridge_mean=0.0471, selected_mean=0.0490, fixed_std=0.0051, selected_std=0.0070, ci_low_vs_ridge=-0.0001, ci_low_vs_selected=0.0006 |

## Generated code

| Module | Template | Import OK | SHA-256 |
| --- | --- | --- | --- |
| h1_hybrid_lstm_ridge_69627350fb.py | hybrid_predictor.py.tpl | True | `69627350fbd6f107` |
| h2_layered_gate_sim_eb2e37b9fe.py | gate_policy_sim.py.tpl | True | `eb2e37b9fe562f7a` |
| h3_diversity_selector_07a6be16a2.py | diversity_selector.py.tpl | True | `07a6be16a2f4c00f` |
| h4_fixed_ridge_heavy_hybrid_86a44a8b87.py | hybrid_predictor.py.tpl | True | `86a44a8b87336698` |
| h5_fixed_ridge_heavy_robustness_86a44a8b87.py | hybrid_predictor.py.tpl | True | `86a44a8b87336698` |
| h6_fixed_ridge_heavy_external_86a44a8b87.py | hybrid_predictor.py.tpl | True | `86a44a8b87336698` |

## Reproduction

```powershell
python -m selfevo research run --cycles 2 --out artifacts/research
python -m selfevo research submit --out artifacts/research
```
