# -*- coding: utf-8 -*-
"""首批改进假设池 (P2-13, 方案 §八——全部由已取证缺陷派生, 非臆造)。

每条满足 ProductionHypothesis 契约(含否证条件)。执行可用性分档如实登记:
  runnable_now   无需 GPU(探针/治理逻辑)
  blocked_gpu    机器当前关机/隧道不通, 无需额外授权但需实例在线
  blocked_auth   需新的明示开机授权(方案 §八 H-04/H-07 声明)
"""
from __future__ import annotations

from selfevo.cognition.hypotheses import ProductionHypothesis

POOL = [
    ProductionHypothesis(
        id="H-01", defect_id="D-ENV-4090D-KERNELWARMUP",  # 关联同族: Omni 配置取证缺陷
        claim="开启前缀缓存可在 8 prompt 轮转负载下降低 TTFT ≥10%",
        target="omni_yaml(6000 实例 vllm_start_cmd 前缀: enable_prefix_caching)",
        direction="inference.prefix_caching",
        expected_gain={"ttft_p95_pct": -10, "ci_note": "配对bootstrap 95%CI 下界>0"},
        cost_gpu_hours=2.0, cost_human_minutes=30,
        experiment_draft="bench_4090d 载体, 候选挂 tier=30 影子; 2 个独立回放窗口",
        falsification="TTFT 增益 CI 下界 ≤0, 或 P99 劣化",
        novelty=0.3, risk=0.2, status="blocked", block_reason="blocked_gpu: 6000(Omni) 关机, 隧道不通"),
    ProductionHypothesis(
        id="H-02", defect_id="D-ENV-4090D-KERNELWARMUP",
        claim="关闭 eager(启用 CUDA graph)可提升解码速度 ≥8%",
        target="omni_yaml(enforce_eager=true → false)",
        direction="inference.cuda_graph",
        expected_gain={"decode_pct": 8, "ci_note": "95%CI 下界>0; 输出与参照逐token一致或声明容差内"},
        cost_gpu_hours=2.0, cost_human_minutes=30,
        experiment_draft="同 H-01 载体; 数值一致性测试随 ChangeSpec 槽位③一并声明",
        falsification="数值一致性超声明容差, 或显存增幅 >3%",
        novelty=0.3, risk=0.3, status="blocked", block_reason="blocked_gpu: 6000(Omni) 关机"),
    ProductionHypothesis(
        id="H-03", defect_id="D-ENV-4090D-KERNELWARMUP",
        claim="4090D max-num-seqs 16→32 可在不排队溢出前提下提升吞吐",
        target="4090D vllm_start_cmd(--max-num-seqs)",
        direction="inference.batch_capacity",
        expected_gain={"throughput_pct": 10, "ci_note": "吞吐衰减判据绝对值<10%同口径复验"},
        cost_gpu_hours=1.5, cost_human_minutes=20,
        experiment_draft="bench_4090d 并发=32 重跑; 对照基线报告 8 项硬指标",
        falsification="衰减判据绝对值 ≥10%, 或显存峰值超卡容量红线(81.1%→>95%)",
        novelty=0.2, risk=0.4, status="blocked", block_reason="blocked_gpu: 4090D 隧道 18093 当前不通"),
    ProductionHypothesis(
        id="H-04", defect_id="D-ENV-4090D-FLASHINFER",
        claim="升级 GPU 机 nvcc 后可恢复 flashinfer sampler 并降低采样开销",
        target="GPU 机环境(nvcc) + sampler 注入开关",
        direction="inference.sampler_backend",
        expected_gain={"decode_pct": 5, "ci_note": "解码≥8%单次门禁口径; 本条为累计方向"},
        cost_gpu_hours=4.0, cost_human_minutes=120,
        experiment_draft="开机后 nvcc --version + flashinfer 探针(体检工具 D 段)",
        falsification="nvcc 升级破坏 kernel_warmup.py 补丁且无法自动重打",
        novelty=0.5, risk=0.6, status="blocked",
        block_reason="blocked_auth: 需新的明示开机授权(方案 §八 H-04 声明)"),
    ProductionHypothesis(
        id="H-05", defect_id="D-ENV-4090D-KERNELWARMUP",
        claim="建立裸机对照口径可分离隧道噪声, 降低 TTFT 方差",
        target="采集层(bench 口径 path_scope=bare-metal)",
        direction="measurement.tunnel_noise",
        expected_gain={"ttft_variance_pct": -30, "ci_note": "两窗口方差 F 检验"},
        cost_gpu_hours=1.0, cost_human_minutes=45,
        experiment_draft="GPU 机内直连 :809x 与 ECS 端到端同负载对照",
        falsification="裸机与端到端差异不显著(说明隧道非主要噪声源)",
        novelty=0.6, risk=0.1, status="blocked", block_reason="blocked_gpu: 需任一 GPU 实例在线"),
    ProductionHypothesis(
        id="H-06", defect_id="D-ENV-BJ6000-ED25519-FALSEOK",
        claim="探针前置空闲样本过滤可消除『未过滤误报降频 67 个』类假 FAIL",
        target="感知层探针(gpu_telemetry_idle_filter)",
        direction="perception.idle_filter",
        expected_gain={"false_alarm_count": -67, "ci_note": "夹具级确定性验证(非统计CI)"},
        cost_gpu_hours=0.0, cost_human_minutes=10,
        experiment_draft="test_idle_filter_fixture_67_false_downclocks(P1-7 已固化)",
        falsification="过滤后仍出现假 FAIL(说明另有根因)",
        novelty=0.1, risk=0.0, status="validated",
        block_reason=""),
    ProductionHypothesis(
        id="H-07", defect_id="D-ENV-BJ6000-ED25519-FALSEOK",
        claim="vllm_start_cmd 增加模型路径与密钥前置断言, 可把失败暴露时延从 600s 降到秒级",
        target="执行层(gpu_sentinel wake_chain 前置断言)",
        direction="execution.preflight_assert",
        expected_gain={"failure_exposure_seconds": -594, "ci_note": "时延对比非统计口径"},
        cost_gpu_hours=1.0, cost_human_minutes=90,
        experiment_draft="模拟缺密钥路径的派发并计时暴露时延(体检工具联动)",
        falsification="前置断言在正常路径上引入误拒",
        novelty=0.4, risk=0.3, status="blocked",
        block_reason="blocked_auth: 需新的明示开机授权(方案 §八 H-07 声明)"),
    ProductionHypothesis(
        id="H-08", defect_id="D-ENV-SEMANTIC-ROLE-TIER",
        claim="接入 health_down_since 字段可让路由在健康下降早期即切换 tier",
        target="治理层(gpu_sentinel route_candidates 健康因子)",
        direction="governance.early_failover",
        expected_gain={"failed_requests_pct": -20, "ci_note": "影子窗口失败请求数对比"},
        cost_gpu_hours=0.5, cost_human_minutes=60,
        experiment_draft="observe 影子窗口对比(不动线上路由), 需实例在线产生健康轨迹",
        falsification="提前切换导致 promote_min_gap_s=600 抖动",
        novelty=0.5, risk=0.5, status="blocked", block_reason="blocked_gpu: 需实例在线产生健康轨迹"),
]


def pool_dicts() -> list[dict]:
    return [h.to_dict() for h in POOL]
