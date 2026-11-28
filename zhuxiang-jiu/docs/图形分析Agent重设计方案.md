# 图形分析 Agent 重设计方案（vNext）

> 建立：2026-10-19 ｜ 借鉴：《针对"图形分析Agent"的深化设计》原文档 ｜ 定位：**吸收架构思想，替换技术假设**
> 体系总入口（六期交付总表+红线+运营速查+Backlog）：[图形分析Agent总方案启动计划.md](computer://d:\网站架构设计\zhuxiang-jiu\docs\图形分析Agent总方案启动计划.md)
> 前置：[Agent基建创新规划.md](computer://d:\网站架构设计\zhuxiang-jiu\docs\Agent基建创新规划.md)（P0-P3 已全部落地）

## 0. 为什么要重设计

原文档是一份优秀的**架构思想**（感知/认知/决策三层 + 契约化输出 + 场景适配 + 安全纵深），但技术假设与本站现实严重不匹配：

| 原文档假设 | 本站现实 | 重设计决策 |
|---|---|---|
| TypeScript + Zod + 微服务 | agent-infra 纯 Python 标准库，78 测试绿 | **Python 同构**，backend 可直接 import |
| PaddleOCR + YOLO + LayoutLMv3 | WinRT OCR 管线已实战验证（支付宝截图审查 6/6 合格） | **复用已有 OCR**，零新依赖 |
| 向量库 + CLIP 嵌入 | 商品仅 13 款，图片 18 张 | **dHash 指纹 + 汉明距离**，规模不需要向量库 |
| VLM 黑盒驱动 | 44 条三元组全部来自真实事故，幻觉必须防御 | **确定性管线为主**，LLM 仅增强且必降级 |
| KMS/TEE/联邦学习 | 单人项目，实际风险=截图里的手机号/单号 | **正则 PII + PIL 模糊**，复用 backend/core/pii.py |
| 异步队列/gRPC/背压 | 双端巡检已有 Schedule 每日任务 | **同步 CLI + 巡检集成** |

## 1. 核心定位（继承原文档，场景重排）

原文档定义了"从看图说话到视觉驱动工程"。本站的真实图形分析需求按频次排序：

| 优先级 | 场景 | 本站真实案例（已发生） | 原文档对应 |
|---|---|---|---|
| **P0 现在需求** | **报错/UI 截图诊断** | 过去 24+ 轮"支付截图显示商品不存在 NaN"、"仅剩 0 瓶"截图排查 | web-dev UI 自愈 |
| **P0 现在需求** | **凭证/申诉材料审查** | 支付宝申诉 6 张付款截图逐张合规审查 | after-sales 客诉分诊 |
| **P1 远期需求** | **以图搜酒/商品图巡检** | 站内 13 款商品图库，防外链图回潮 | product-search |
| Backlog | 质检鉴定/防伪微纹理 | 无产线，纯远期 | quality-inspection（暂不做） |

**重设计的关键洞察**：本站的"图形分析"工作其实一直在做（OCR 逐张放大识别、截图审查、知识库对照），只是没有固化成模块。本方案就是把这段已被验证的人工流程**工程化**。

## 2. 三层架构落地（Python 版）

```
agent-infra/visual_agent/
├── __init__.py
├── contracts.py         # 决策契约 VisualAnalysisDecision（原名 types.py, 避免遮蔽标准库改名）
├── perception.py        # 感知层: OCR(调 ocr-one.ps1) + SHA256 + dHash 指纹
├── cognition.py         # 认知层: OCR文本→实体→knowledge_query 关联 + PII 检测
├── decision.py          # 决策层: 置信度计算 + 行动分级 + requires_human_review
├── pipeline.py          # 编排: 感知→认知→决策, 同步可测
├── cli.py               # python cli.py analyze <img> --scene web-dev
└── test_visual_agent.py # 28 用例
```

### 2.1 决策契约（继承原文档 Schema，精简为本站字段）

```python
@dataclass
class VisualAnalysisDecision:
    id: str                      # 决策ID
    scene: str                   # web-dev | after-sales | product-search
    type: str                    # CODE_FIX | COMPLIANCE_REVIEW | PRODUCT_MATCH | SECURITY_ALERT
    priority: str                # P0 | P1 | P2 | P3
    evidence: dict               # image_sha256 / ocr_text / matched_triples / pii_hits / phash
    action: dict                 # summary / suggestion / target_file? / sanitized_path?
    confidence: float            # 0-1
    requires_human_review: bool  # confidence < 0.7 强制 True（原文档红线保留）
    created_at: str
```

### 2.2 行动分级（继承原文档 classifyAction 阈值）

```
confidence ≥ 0.95 且影响 LOW        → AUTO（仅限本地文件操作, 如生成脱敏副本）
confidence ≥ 0.80                  → SUGGEST（给出修复建议+关联三元组）
confidence ≥ 0.60                  → TICKET（登记待办, 等人工）
其他                                → HUMAN_REVIEW_ONLY
```

**红线**（继承原文档"决策不可追溯"+"绝不自动改线上"）：
- 决策只输出建议，**永不自动改线上数据/代码**（与巡检任务同一纪律）
- 每个决策绑定 image_sha256 + 规则版本，落 `visual_decisions/` 审计目录，**只存哈希不存原图**
- PII 命中即生成脱敏副本（PIL 马赛克），明文区域坐标记入决策

### 2.3 认知层 = 知识库查询（本站独有优势）

原文档的 knowledge-linker 需要新建知识图谱——**本站已经有了**（44 条三元组，含"商品不存在 NaN"、"仅剩 0 瓶"、totalQty、immutable 缓存等全部截图类事故的因果链）：

```
OCR 文本 → 提取关键词(错误信息/商品ID/金额/主体名) → query_knowledge(entity) → matched_triples
```

例：截图含"商品不存在" → 命中 `mock_product_notfound` → 返回 fixApplied `bundle_fallback_product` → 决策直接给出"历史上已用 chunk 兜底修复过, 建议核对当前线上 chunk 是否回退"。**这是通用 VLM 给不出的决策级输出。**

## 3. 分期计划

| 阶段 | 交付物 | 验收 | 状态 |
|---|---|---|---|
| **P0 基座** | contracts/perception/cognition/decision/pipeline + CLI + 单测 | 28 用例全绿(agent-infra 全量 106 绿)；真图实测: 支付截图→COMPLIANCE_REVIEW+checkout_flow 关联, 商品页截图→CODE_FIX+product_inventory 关联+金额/主体提取 | **✅ 2026-10-19** |
| **P1 场景+安全** | scenes 三适配器(SecurityPolicy+场景 SOP) + security 脱敏(词级 OCR 定位+PIL 马赛克副本) + 审计落盘 visual_decisions/ + kb_candidate 标记 | 40 用例全绿(全量 118); 合成 PII 凭证图真 OCR 端到端: phone 定位→*_sanitized.png 马赛克副本→审计 JSON 落盘; 真图修复订单号内嵌数字误判手机号 | **✅ 2026-10-19** |
| **P2 远期** | fingerprint.py(sha256+dHash+颜色直方图三级指纹库) + imgpatrol.py 双端内容巡检 + CLI search/patrol/build-db + product-search 场景接线 | 53 用例全绿(全量 132); 真图: 库图 sha 精确命中 ZZ/变体重编码仍命中并诚实报模板孪生组; 双端实跑 18/18 sha 一致 PASS, 已挂每日 08:30 巡检 | **✅ 2026-10-19** |

**P0 实施沉淀**：
- 原方案 `types.py` 改名 `contracts.py`（顶层脚本模式下遮蔽标准库 `types` 的隐患）
- 真图实测暴露 WinRT OCR 中文伪影：字间空格（"支 付 方 式"）致 CJK 正则失配 → 认知层 flat+compact 双副本匹配 + 回归用例（已入知识库）
- 置信度模型确定可解释：base 0.30 + OCR±0.10 + 错误关键词 0.25 + 知识关联 0.20/实体 + PII 0.15，封顶 0.95；<0.7 强制人工复核（契约校验器兜底红线）
- OCR 失败/知识库不可用均 fail-soft 降级不崩溃（ECS 联调教训固化）

**P1 实施沉淀**：
- 新增 [deploy/ocr-words.ps1](file:///d:/网站架构设计/zhuxiang-jiu/deploy/ocr-words.ps1)：词级 OCR 输出 JSON+坐标（BoundingRect /2 映射回原图）；PS5 单元素数组 JSON 退化 Python 侧归一化
- PII 区域定位：单词命中 + 相邻词拼接（首词须含数字/@，防"联系电话"标签词卷入区域）；马赛克 = 缩小 10 倍 NEAREST 再放大（均匀色块打码无效的教训→测试改棋盘格纹理断言）
- 真图实测暴露：订单号 `ZX1792408341209` 内嵌数字段误判手机号 → phone/id_card/tracking 正则加 `(?<![0-9A-Za-z])…(?!\d)` 边界守卫 + 回归用例（已入知识库）
- 场景策略落 evidence（留存天数/可否留原图/自动脱敏）；after-sales 命中 PII 自动生成 `*_sanitized.png`；审计默认落盘 `visual_decisions/<决策ID>.json`（`--no-audit` 可关），高置信/SECURITY_ALERT 打 kb_candidate 标记走 triple_extractor 人工确认
- 场景 SOP 引用统一归适配器管理（基础层去重），建议列表保序去重

**P2 实施沉淀**：
- 真图实测推翻原假设："dHash 即可搜酒"不成立——zz 系列 5 张同模板图 64 位 dHash **完全相同**（`8cb2323a32323030`×4），256 位 dHash、颜色直方图（族间 0.17 可分/族内 0.002 不可分）均无法区分模板孪生 → 落地为**三级判定**：sha256 精确层（部署复用/巡检场景直接定 ID）→ dHash+颜色联合结构层（跨族可靠）→ 模板孪生诚实标注 `ambiguous`+候选组（红线：不可分辨不硬判单 ID，需结合图上文字区分）
- 巡检通道复用既有资产：海外 ssh `sha256sum` + ECS 云助手跑 [imgprobe-ecs.ps1](file:///d:/网站架构设计/zhuxiang-jiu/deploy/imgprobe-ecs.ps1)（InvokeId 从 Send 输出实取），首跑双端 18/18 一致
- 商品图内容巡检已并入每日 08:30 巡检任务（fa991160 第 3 步），与 consistency-check/sla_gate 同批
- CLI：`build-db`（重建指纹库）/ `search <图>`（以图搜酒）/ `patrol`（双端内容巡检）；product-search 场景 analyze 自动带 product_match 证据

Backlog（原文档远期内容）：~~质检鉴定~~（**P0 已落地 2026-10-19**，见 [质检鉴定模块P0启动计划.md](computer://d:\网站架构设计\zhuxiang-jiu\docs\质检鉴定模块P0启动计划.md)：DefectStandard 规则引擎+黄金样本库+巡检挂钩；P1 客诉外观鉴定/P2 防伪核验待业务触发）、防伪微纹理（采集校准为前置门槛）、视频关键帧时序分析、词典反馈闭环引擎、灰度 A/B。

## 4. 与现有基建的集成点（原文档第三章思想，全部对上）

| 原文档要求 | 本站落地 |
|---|---|
| 复用 AST 缓存 | visual_agent 产出的 CODE_FIX 建议落库后，走既有 py_ast_cache 流程（暂仅 Python 文件适用） |
| 消费历史元数据图谱 | cognition 直接 import knowledge_query（时序折叠+衰减已实现） |
| 触发 Prompt 约束组装 | 决策 type=CODE_FIX 时调用 constraint_assembler 场景约束，附在 suggestion 里 |
| 决策入进化日志 | 高价值决策（确认真ushi的事故前兆）→ triple_extractor 候选队列 → 人工确认入 evolution_log |
| SLA 门禁 | pipeline 基准入 bench/sla_gate（P50 口径），防规则引擎性能退化 |

## 5. 风险与防御（原文档第四章保留项）

| 风险 | 防御（本站版） |
|---|---|
| OCR 误识别（WinRT 中文准确率约95%） | 关键判定字段（金额/单号/手机号）正则白名单复核；置信度<0.7 强制人工复核 |
| PII 泄露 | 分析前先 PII 扫描→生成脱敏副本→审计只存哈希；与巡检任务同一纪律：不外传、不落明文 |
| 误报导致误操作 | 决策永不自动执行线上变更；AUTO 级仅限生成脱敏副本这类本地无害操作 |
| 知识库过时误导 | matched_triples 携带时间衰减分数（knowledge_query 已实现），过期事实降权展示 |
