"""selfevo —— 自建 AI 模型自进化 Agent 智能体。

分层结构::

    selfevo.nn         纯 NumPy 神经网络内核（Dense / LayerNorm / Dropout / AdamW）
    selfevo.model      架构基因组（Genome）与权重移植
    selfevo.perception 运行时探针、指标体系、阈值规则与缺陷模式识别
    selfevo.prediction LSTM + 注意力进化趋势预测、PCA 与 Shapley 解释
    selfevo.evolution  规则库、GA / PSO、理论评估、仿真验证
    selfevo.agent      感知-预判-设计-验证-提交闭环与进化账本
    selfevo.experiments 自建任务、基线、对照实验、统计检验与报告
"""

from __future__ import annotations

__version__ = "0.1.0"
__all__ = ["__version__"]
