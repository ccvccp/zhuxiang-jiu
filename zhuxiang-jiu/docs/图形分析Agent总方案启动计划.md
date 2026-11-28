# 图形分析 Agent 总方案启动计划

> 建立：2026-10-20 ｜ 状态：**全部落地 ✅（六期 + 词典闭环，2026-10-19/20 两天完成）**
> 本页为体系级总入口：规划+交付实录+运营速查合一；设计思想与各期细节见下级文档
> 源头：借鉴《针对"图形分析Agent"的深化设计》+ 本站现实重设计（TS/重模型栈 → Python 零新依赖确定性管线）

## 1. 定位

连接非结构化视觉信息（截图/凭证/商品图/客诉照片/喷码）与结构化工程决策：**OCR+指纹感知 → 知识库关联认知 → 契约化决策输出**，全部确定性管线（零 VLM 依赖，LLM 仅可选增强），服务本站三大真实场景：网站诊断、凭证审查、商品/防伪。

## 2. 体系架构（13 模块，agent-infra/visual_agent/）

| 层 | 模块 | 职责 |
|---|---|---|
| 契约 | contracts | VisualAnalysisDecision（5 类型 4 场景，校验器兜底红线） |
| 感知 | perception | OCR 整页/词级（复用 deploy/ocr-*.ps1）、sha256、dHash、颜色直方图 |
| 认知 | cognition | 错误关键词/PII（边界守卫）/业务要素 → 关联 69 条事故三元组 |
| 决策 | decision | 确定性置信度模型 + AUTO/SUGGEST/TICKET/HUMAN 分级 |
| 场景 | scenes | 三场景安全策略+SOP；security PII 马赛克脱敏；audit 审计落盘 |
| 搜图 | fingerprint | 三级指纹（sha 精确/结构联合/孪生消歧） |
| 巡检 | imgpatrol | 双端商品图内容巡检（ssh+云助手，挂每日任务） |
| 质检 | qc / complaint / antifake | 商品图质检 / 客诉外观鉴定+凭证图 / 防伪核验 |
| 进化 | dict_feedback | 词典反馈闭环（≥2 触发→人工合入 YAML） |

## 3. 交付与验收总表

| 期 | 内容 | 关键验收 | 测试 |
|---|---|---|---|
| 主线 P0 基座 | 契约+三层+CLI | 真图：支付截图关联 checkout_flow、商品页提取金额/主体；修复 WinRT 字间空格伪影 | 28 |
| 主线 P1 场景+安全 | 三适配器+PII 马赛克+审计 | 合成 PII 凭证图真 OCR 全链：定位→脱敏副本→审计；修订单号内嵌数字误判 | 40（全量 118） |
| 主线 P2 以图搜酒+巡检 | 三级指纹库+双端内容巡检 | 库图 sha 精确命中；孪生诚实消歧；双端 18/18；挂每日 08:30 任务 | 53（132） |
| 质检 P0 商品图质检 | DefectStandard YAML+五规则引擎 | 阈值基线校准（400）；18/18（词典校准后）；反例 4/4 | 12（144） |
| 质检 P1 客诉外观鉴定 | 词典主判+区域建议+工单+confirm 闭环 | 真 OCR 缺陷词命中+暗斑定位+脱敏；标注凭证图增强（红描边 415 处） | 16（177） |
| 质检 P2 防伪核验 | 批次号契约核验+校验码三用 | 合法喷码图→符合+溯源；篡改→SECURITY_ALERT；OCR 误读爆破纠错 | 15 |
| 词典反馈闭环（Backlog 提前） | submit→review→apply 状态机 | 真实回放："跑酒"漏报×2→合入生产词典 | 6 |

**终态**：全量 **177 测试绿**；知识库 **69 条三元组**（每期真图教训全入库）；真图实测累计抓出并修复缺陷 **12 个**（伪影/误判/统计陷阱/YAML 编辑坑等，均有回归用例）。

## 4. 红线体系（全部测试断言固化）

1. 置信度 <0.7 强制人工复核（契约校验器兜底）
2. 决策只建议，永不自动改线上数据/代码
3. 审计只存哈希不存原图；PII 检出即脱敏，对外附件用副本
4. 防伪法律红线：只说"符合/不符合出厂信息"，绝不"真/假"定性
5. 客诉标注只允许"疑似/建议关注"措辞；食品安全（酒体异常）P0 直转人工
6. 全链 fail-soft：OCR/知识库/字体/底图任一失效降级不崩溃

## 5. 运营速查（CLI 一览）

```
python cli.py analyze <截图> --scene web-dev|after-sales|product-search  # 通用分析(自动场景策略/脱敏/搜图/审计)
python cli.py search <图>            # 以图搜酒       build-db          # 重建指纹库
python cli.py patrol                 # 双端商品图巡检(挂每日 08:30, fa991160)
python cli.py qc <商品图>            # 商品图质检     qc --golden-rebuild
python cli.py complaint <客诉照>     # 鉴定辅助(自动出脱敏副本+标注凭证图+工单草稿)
python cli.py qc-confirm <ID> --verdict 成立|不成立                      # 人工定性回写
python cli.py antifake --image|--batch                                  # 防伪核验
python cli.py dict-feedback submit|suggest|apply                        # 词典进化
```

## 6. 文档网络

- 设计思想与重设计对照：[图形分析Agent重设计方案.md](computer://d:\网站架构设计\zhuxiang-jiu\docs\图形分析Agent重设计方案.md)（主线 P0-P2 沉淀）
- 质检线：[质检鉴定模块P0启动计划.md](computer://d:\网站架构设计\zhuxiang-jiu\docs\质检鉴定模块P0启动计划.md)（P0/P1/P2+词典闭环+凭证图）
- 客诉独立版：[客诉外观鉴定模块P1启动计划.md](computer://d:\网站架构设计\zhuxiang-jiu\docs\客诉外观鉴定模块P1启动计划.md)
- 运维挂钩：[库存巡检计划.md](computer://d:\网站架构设计\zhuxiang-jiu\docs\库存巡检计划.md)（patrol+qc 复检 SOP 1.5 步）

## 7. 拍照识酒功能收录（2026-10-20，素材+服务上线）

**使用场景推理**（原文档"以图搜酒/客诉分诊"的手机端落地）：
1. **顾客拍照识酒**（C 端核心）：线下店/宴席/送礼场景拍瓶身或包装盒 → 识别款式 → 跳转购买；孪生组诚实提示"以瓶身度数确认"
2. **客服快速定位**：顾客发图秒定位商品族 → 结合库存/单价处理咨询，联动 complaint 鉴定流程
3. **店主/经销商盘点**：拍实物对库（21 款基准）
4. **防伪入口（后续可挂）**：拍喷码走 antifake 核验

**交付**：
- **素材录入**：52°经典 4 张实拍（前/背/盒前/盒侧，3072×4096 原图）→ qc 质检（golden REJECT=未入库预期、盒面清晰度 REVIEW=纯色品类盲区，人工判放行）→ 压缩 1200px/q88 入库（front 替换升级旧模板图，3 张新增）→ 指纹库 18→**21 条** → 原图搜索 4/4 命中（汉明 0-1）→ 双端部署（海外 scp / ECS OSS+云助手）→ patrol **21/21 PASS**
- **识别服务**：[visual_server.py](file:///d:/网站架构设计/zhuxiang-jiu/deploy/visual_server.py)（纯标准库 http.server，base64 JSON，**上传图即用即删不留存**）+ [visual.html](file:///d:/网站架构设计/zhuxiang-jiu/deploy/visual.html) 移动端页（拍照/上传→canvas 压 960px→识别→结果卡+购买入口，含"图片不保存"提示）
- **部署形态**：海外 /opt/visual + systemd visual-search（pip3 装 PIL）；ECS C:\www\visual + schtasks ONSTART（nssm 注册失败实锤后换标准工具）+ nginx `/api/visual/` 反代双端就位
- **验证**：本地全链测试绿（healthz 21/原图命中/非商品图不命中/无临时残留）；公网 https://zyjiu.com/visual.html 200 + 真图命中（distance 1）；ECS 本机 API 200 全通，公网 403=未备案域名国内既定拦截，备案后自动可用
- **巡检挂载**：每日任务第 4 步新增识酒服务存活检查（healthz/systemctl）

**部署过程实锤的坑**（入知识库）：nssm 注册静默不成活（换 schtasks）；nginx.exe -t 需 -p 前缀且 PS5 对原生命令 stderr 在 Stop 下会炸（cmd /c 包装）；传输源要用修复后文件（旧版 server GET 路径不含 /api/visual/healthz）。

## 8. Backlog 与触发条件（无触发不开发）

| 项 | 门槛 | 触发动作 |
|---|---|---|
| 微纹理视觉防伪 | 固定光源+标定板照片入 antifake_calibration/ | 采集后启动（antifake 已留接口） |
| 视频关键帧时序分析 | 真实客诉视频出现 ≥3 例 | 出启动计划再开发 |
| 外部工单系统对接 | 确定平台（飞书/企微/Zendesk） | 工单草稿字段已备，接 API 即可 |
| 词典灰度 A/B | 词典变更频繁到需对比 | dict_feedback 已有版本化基础 |
