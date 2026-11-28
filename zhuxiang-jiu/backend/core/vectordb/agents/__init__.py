"""vectordb.agents 包:Agent 维护层(设计文档 §2 / §4 阶段二 + 阶段三)

三个 Agent 的落位(§2.1 / §2.2 / §2.3):
    quality_agent.DataQualityAgent     数据质量评估(孤立簇/过时/漂移)
    orchestrator.ResourceOrchestrator  额度感知路由 + GPU 供给决策
    evolution_agent.ModelEvolutionAgent 模型进化闭环(采样/教师标注/
                                       LoRA 微调/A-B 双指标闸门)

★ 全包纪律: 只做评估、决策与告警, 绝不自己开机(不 import core.compute
  算力池、不调 acquire —— 那会真实按量计费)、绝不自己调 LLM、绝不自己
  删数据或切 model_version —— 一切有副作用的落地动作都由调用方注入回调,
  未注入时只埋 result=noop 并打告警日志。

★ 三个模块刻意不在此包 __init__ 里 import:core 层任何一处 import 都
  会被调用链传染, 保持惰性可让 test_vectordb_p2 的 AST 闸门只对真实
  文件生效, 也避免 core.metrics 之外的模块级副作用。
"""
