# 竹香酒 Agent 基建创新规划(v1.0 · 2026-10-19)

> 源输入: 《针对您提出的三个深化…》方案文档(AST缓存/元数据知识图谱/Prompt约束组装 三大件 + 压测评估体系)
> 本文档完成"方案 → 本项目实情"的创新取舍与分期, **P0 已随本文档交付可运行代码**

## 一、方案映射与取舍(为什么这样做)

| 方案文档命题 | 本项目实情 | 取舍 | 理由 |
| --- | --- | --- | --- |
| ① AST 提取器三级缓存(ts-morph 双哈希) | 项目无 TS 工具链载体; 主体是 Python 后端 + 不可重建的线上 SPA | **P1 暂缓** | 空建模块=空中楼阁; 等 taro-app 恢复构建链或新建 TS 工具仓时引入, 双哈希思想已吸收进本规划 |
| ② 历史元数据知识图谱(三元组压缩) | 全天 24+ 轮真实事故 + 已有《规范 vNext》《进化清单》 | **P0 落地(Python)** | 数据现成、价值立现; TS 实现移植为纯标准库 Python |
| ③ Prompt 场景约束组装(YAML 原子化) | 场景真实存在(TOOL/API/MODEL/CONFIG + 项目专属 DEPLOY/SPA_PATCH) | **P0 落地(Python)** | 项目专属场景(双端同步/部署纪律)是文档没有的创新增量 |
| 压测体系(Vitest Bench + Clinic) | 无 vitest 工程 | P2 | 随 TS 载体到位一并引入; 冷/热/签名未变三组基准法已记入 |
| 批次号 Schema 守卫(Zod) | batch_id_generator 为历史案例 | P2 | 方案保留在知识库(replacedBy 未完成项), 待真实使用方出现 |

## 二、P0 交付物(已可运行)

```
agent-infra/
├── evolution_log.json        # 进化知识库: 30 条三元组(今日事故全量提炼) + 实体别名表
├── knowledge_query.py        # 查询引擎: 别名归一化/时序折叠/置信度衰减/因果链 why()
├── constraint_assembler.py   # 组装引擎: DSL 白名单求值/requires 递归/冲突消解/优先级渲染
│                             #   + SceneAmbiguityError 兜底 + build_system_prompt 主入口
├── constraints/*.yaml        # 10 个原子约束(通用 5 + 项目专属 5)
└── test_agent_infra.py       # 22 用例, 全绿(0.45s)
```

**项目专属场景约束**(文档没有的创新增量, 直接源自今日事故):
- `deploy-discipline`: 部署五步 + v= 升位 + bundle 热修换 URL(源自 immutable 缓存事故)
- `dual-end-sync`: 双端 Redis 同写 + consistency-check 七指标 PASS 才算完成
- `spa-patch`: SPA 不可重建原则 + `[class*=]` 通配 + Taro Image 整组覆盖

**验证方式**:
```
cd zhuxiang-jiu && python -m pytest agent-infra/test_agent_infra.py -v
```

## 三、使用方式(接入现有工作流)

1. **开工前**: `EvolutionKnowledgeBase.load().why("immutable_cache")` 查历史因果链, 避免重蹈
2. **任务分派时**: `build_system_prompt("DEPLOY", {"deploy"})` 生成场景化系统提示词
3. **交付后**: 新缺陷/修复/规则追加三元组到 evolution_log.json(进化注释同步写)

## 四、量化指标(采纳文档口径, 本项目度量方式)

| 指标 | 文档目标 | 本项目度量 |
| --- | --- | --- |
| 上下文 Token 压缩 | 75%±5% | why() 输出 vs 全部事故原文对比 |
| 检索 Top3 命中 | >90% | 以今日 8 类事故回查, 别名+折叠命中率(基线: 全绿用例) |
| 新场景接入成本 | 零侵入 | test_new_scene_zero_touch_extension 已验证 |
| 防回归拦截 | — | 进化清单条目 ↔ 知识库 introducedRule 三元组一一对应 |

## 五、路线图

- **P1(已落地 2026-10-19)**: ~~AST 双哈希缓存~~ → **agent-infra/py_ast_cache/**(纯标准库 Python 载体):
  双哈希(content/签名分离)+L3 依赖图失效传播+两段式键计算(L1 零解析先行,
  签名哈希延迟——修正了"热路径比不缓存慢"的架构缺陷)。真实大文件基准:
  冷 37.29ms → 热 L1 0.267ms(约 140 倍)。三组基准方法论(冷/热/签名未变)照文档执行。
  ts-morph 版留待 taro 构建链恢复时按同一架构移植。
- **P2(全部完成 2026-10-19)**: 批次号生成器 Schema 守卫 ✅(schema_guarded_batch_id.py, 15 用例) / **CI 性能门禁 ✅**(bench/sla_gate.py: P50/P95 三组报告, 绝对门禁 L1<冷×0.2·L2≤冷×1.1, 基线对比劣化30%拦截, P95 仅观测+最小样本保护) / **LLM 三元组自动抽取 ✅**(triple_extractor/: 规则引擎默认+LLM(OpenAI兼容/可注入mock)增强+坏输出降级, git log 真实数据源, 候选不盲写库)
- **持续**: 每次线上事故交付后 10 分钟内完成三元组入库(人工提炼或 triple_extractor 辅助, 候选确认后合并)
