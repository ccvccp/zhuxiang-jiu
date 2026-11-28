# 验收门禁（Acceptance Gate）

本目录存放《自建AI模型自进化Agent智能体设计与实施方案》第六章“验证实施与验收门禁”的可执行产物。

| 文件 | 说明 |
| --- | --- |
| `acceptance_gate_config.yaml` | v1.0 源文件（G0–G4、指标口径、噪声标定、审批位、审计要求；保持原样） |
| `acceptance_gate_config.v1.1.yaml` | **推荐口径**：按改进类型分层 floor + 显式守护上限 + power/MDE 声明 |
| `gate_threshold_calibration.py` | 原阈值标定脚本（保留作对照，见下方“已知问题”） |
| `examples/change_g2_blocked.json` | 通过 G0–G2、因缺少 G3/G4 被 `blocked` 的 ChangeSpec |
| `examples/change_full_promote.json` | 五级全通过并带人工审批的 ChangeSpec |

可执行引擎在 `selfevo/acceptance/`。v1.1 推荐用法：

```bash
# 按改进类型查看有效阈值（推理解码 8%、TTFT 10%）
python -m selfevo gate --config acceptance/acceptance_gate_config.v1.1.yaml --explain --change-type inference_kernel

# 执行示例：G0–G2 通过，但停在 G3（未提供影子回放数据）
python -m selfevo gate --config acceptance/acceptance_gate_config.v1.1.yaml --change acceptance/examples/change_g2_blocked.json

# 五级全通过（含 merge_to_prod 人工审批）
python -m selfevo gate --config acceptance/acceptance_gate_config.v1.1.yaml --change acceptance/examples/change_full_promote.json

# 用实测噪声重标定（可叠加 --change-type）
python -m selfevo gate-calibrate --config acceptance/acceptance_gate_config.v1.1.yaml \
  --change-type inference_kernel --noise "ttft_pct=0.7,8 decode_pct=0.5,8 psi=0.015,3"
```

完整设计、判定语义、v1.1 口径决策与审计发现见 [`docs/验收门禁.md`](../docs/验收门禁.md)。

## 已知问题（v1.0 源文件，保留对照）

1. **PSI 是上限指标，但脚本用 `max(floor, k·SE)`**：噪声越大反而放宽上限。引擎改为固定上限 + 单侧置信上界判定。
2. **`fixed_threshold.ttft_pct = -5.0` 与正值幅度语义冲突**：引擎按“改善幅度”取绝对值。
3. **缺失守护指标标定**：`memory_peak`、`error_rate`、`oob_rate`、`p99_latency`、`safety_violation` 未在 `eval_noise` 中；v1.1 已显式写入 `guardrail_limits`，v1.0 由引擎补默认值。
4. **overlay 未被消费**：脚本生成的 `recalibrated_threshold` 不改变原配置；引擎直接按 `sigma/n` 计算，或通过 `--noise` 覆盖。
5. **`effect_floor` 低于设计文档表 6**：v1.0 为 3%/1pp；v1.1 将其降为兜底，并按改进类型写入 5%–10%/1.5pp 专用 floor。

v1.0 源 YAML 未做修改；v1.1 是新增文件，所有修正均可审计。
