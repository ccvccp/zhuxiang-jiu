# -*- coding: utf-8 -*-
"""研究项目池 (P4-17, 方案 §4.3「研究项目池」+ §九-17)。

把研究当作引擎而非场景: 20-40 个可独立推进的研究任务, 三来源分派——
  defect_driven    缺陷驱动(S1/S2 与假设池派生)
  profile_driven   能力剖面驱动(能力洼地: 口径文件 pending 指标/评测红线/管线空转)
  external_intel   外部情报驱动(本地语料复现改进 + 方案已取证的外部事实)
每任务必备: 可验证验收标准 + 算力配额(GPU 小时); 论文面向任务保留人工复核位(§7.3)。

禁入过滤(§11 纪律): 物理重资产方向(冷链/前置仓/VR 硬件/机器人本体等)不自建——
入池时按关键词拒绝。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

SOURCE_DEFECT = "defect_driven"
SOURCE_PROFILE = "profile_driven"
SOURCE_INTEL = "external_intel"

# §11 规则 2: 物理重资产项不自建、走合作接入 —— 研究池显式排除
BANNED_KEYWORDS = ("冷链", "前置仓", "vr硬件", "vr 硬件", "机器人本体", "产线机械",
                   "仓储自动化", "物流硬件")


@dataclass
class ResearchTask:
    id: str
    title: str
    source: str                    # defect_driven | profile_driven | external_intel
    origin: str                    # defect_id / 假设号 / 指标名 / 语料引用
    motivation: str                # 单句动机(为什么值得做)
    acceptance: list[str]          # 可验证验收标准(产物/指标形态)
    gpu_hours: float = 0.0         # 算力配额; 0=纯分析/设计
    human_gate: bool = False       # 论文/对外产物 → True(人工复核位, §7.3)
    status: str = "open"           # open | running | done | blocked
    notes: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def admit_task(task: ResearchTask, existing_titles: set[str] | None = None) -> tuple[bool, str]:
    """入池闸: 禁入方向 ∧ 验收标准非空 ∧ 配额非负 ∧ 标题去重。"""
    blob = (task.title + " " + task.motivation).lower()
    for kw in BANNED_KEYWORDS:
        if kw in blob:
            return False, "BANNED_DIRECTION(%s): 物理重资产不自建(方案§11)" % kw
    if not task.acceptance or not all(a.strip() for a in task.acceptance):
        return False, "NO_ACCEPTANCE(验收标准缺失或为空)"
    if task.gpu_hours < 0:
        return False, "NEGATIVE_QUOTA"
    if existing_titles and task.title in existing_titles:
        return False, "DUPLICATE_TITLE"
    return True, "OK"


# ---------------------------------------------------------------- 缺陷驱动
_DEFECT_TEMPLATES: dict[str, dict] = {
    "D-ENV-4090D-KERNELWARMUP": dict(
        title="kernel_warmup 无守卫 import 补丁的幂等重打自动化",
        motivation="pip 升级 vllm 会覆盖 site-packages 直改补丁, 重打靠人工必遗漏",
        acceptance=["重打脚本入库(幂等: 二次执行无 diff)", "补丁漂移检测纳入 RunManifest 环境快照检查项", "单测覆盖 try/except 降级路径"],
        gpu_hours=0.0, notes="派生自 D-ENV-4090D-KERNELWARMUP 补丁脆弱性证据"),
    "D-ENV-4090D-FLASHINFER": dict(
        title="flashinfer sampler 恢复的 nvcc 兼容矩阵与回退方案",
        motivation="H-04 前置研究: 升级 nvcc 恢复 sampler 的风险面需先摸清",
        acceptance=["nvcc×flashinfer×vllm 版本兼容矩阵文档", "失败回退步骤演练记录(回到注入开关)", "恢复后 decode 对比实验设计(≥8% 门禁口径)"],
        gpu_hours=2.0, notes="实验段 blocked_auth(需开机授权); 文档段 0 成本可先行"),
    "D-ENV-BJ6000-ED25519-FALSEOK": dict(
        title="wake_chain 前置断言清单与误拒测试设计(H-07 就绪包)",
        motivation="SSH 派发假成功要等 600s 端口轮询才暴露, 前置断言可秒级暴露",
        acceptance=["断言清单(模型路径/密钥/autossh/vllm 版本四项)", "正常路径误拒回归测试设计", "暴露时延度量方案(600s 基线对照)"],
        gpu_hours=1.0, notes="执行需开机授权; 设计与测试可先落"),
    "D-ENV-BJ6000-UNKNOWNSTATE": dict(
        title="BJ6000 开机后九段体检执行计划与判据预登记",
        motivation="四项关键状态未知只能开机确认, 判据须先登记防事后解释",
        acceptance=["A~I 九段检查项与通过判据表(预注册)", "体检输出与 DefectEvent 更新的映射规则", " powered_by_us 所有权闸门语义复核"],
        gpu_hours=0.5, notes="r8p2_healthcheck.py 载体已在; 执行需授权"),
    "D-ENV-SEMANTIC-ROLE-TIER": dict(
        title="role/tier 解耦语义的只读回归探针固化",
        motivation="tier-05 改造语义目前只活在注释里, 需钉死防回退",
        acceptance=["route_candidates/baseline 参与决策的只读断言脚本", "default_tier 告警路径复测", "语义文档与代码一致性核对记录"],
        gpu_hours=0.0, notes="覆盖 role_baseline 同族语义"),
}

_GENERIC_DEFECT = dict(
    title="缺陷根因深挖与复现包: {defect_id}",
    motivation="已入池缺陷需根因报告与一键复现, 供假设生成器检索",
    acceptance=["根因分析报告(证据链)", "reproduce_cmd 一键重跑验证", "DefectEvent 证据字段补全(CI 或直接观测标注)"],
    gpu_hours=0.0, notes="")


def from_defects(defect_events: list[dict]) -> list[ResearchTask]:
    """从缺陷事件池派生; 模板未覆盖的家族走通用根因深挖模板。"""
    tasks: list[ResearchTask] = []
    seen_families: set[str] = set()
    for ev in defect_events:
        did = ev.get("defect_id", "")
        fam = did.rsplit("-", 1)[0] if did else ""
        tpl = _DEFECT_TEMPLATES.get(did) or _DEFECT_TEMPLATES.get(fam)
        if tpl is None:
            if ev.get("status") == "archived":
                continue          # archived 语义知识不是待处置缺陷, 不生成根因任务
            spec = dict(_GENERIC_DEFECT)
            spec["title"] = spec["title"].format(defect_id=did)
            tpl = spec
        key = tpl["title"]
        if key in seen_families:
            continue
        seen_families.add(key)
        tasks.append(ResearchTask(
            id="", source=SOURCE_DEFECT, origin=did or "unknown",
            title=tpl["title"], motivation=tpl["motivation"],
            acceptance=list(tpl["acceptance"]), gpu_hours=tpl["gpu_hours"],
            notes=tpl.get("notes", "")))
    # 假设池就绪包(H-01/H-02 实验设计, 执行前零成本)
    tasks.append(ResearchTask(
        id="", source=SOURCE_DEFECT, origin="H-01",
        title="前缀缓存实验就绪包(ChangeSpec 草案+容差声明)",
        motivation="Omni 开 prefix_caching 的 TTFT≥10% 假设需就绪包, 实例在线即可跑",
        acceptance=["ChangeSpec 六槽位草案(含通过判据引用门禁指标编号)",
                    "数值一致性容差声明模板(量化模型)", "双回放窗口实验计划"],
        gpu_hours=0.0, notes="执行段 2.0 GPU·h(blocked_gpu)"))
    tasks.append(ResearchTask(
        id="", source=SOURCE_DEFECT, origin="H-02",
        title="CUDA graph(enforce_eager=false)实验就绪包",
        motivation="解码≥8% 假设的数值一致性与显存红线判据需先声明",
        acceptance=["ChangeSpec 六槽位草案", "显存增幅≤3% 红线监控接入方案", "双窗口实验计划"],
        gpu_hours=0.0, notes="执行段 2.0 GPU·h(blocked_gpu)"))
    return tasks


# ---------------------------------------------------------------- 能力剖面驱动
# 来源: metrics_caliber.v1.yaml 的 pending/baseline 状态 + 统计红线 + 管线实况(如实标注)
_PROFILE_GAPS: list[dict] = [
    dict(title="训练吞吐口径与采集器设计文档",
         origin="metrics_caliber.training_metrics_pending",
         motivation="训练吞吐按有效 token 计的口径只在压测侧, 训练侧无定义无采集",
         acceptance=["口径定义入 metrics_caliber v1.1 草案", "采集器接口设计(step 级滑窗)", "伪代码评审记录"]),
    dict(title="气泡率/通信重叠率探针原型(模拟器级)",
         origin="metrics_caliber.bubble_ratio/comm_overlap_ratio",
         motivation="训练侧两指标完全空白, 先以模拟负载验证探针形态",
         acceptance=["探针原型+合成负载回归测试", "指标定义对齐口径文件", "真机接入前置条件清单"]),
    dict(title="PSI/KL 分布漂移探针实现与合成回归",
         origin="metrics_caliber.psi/kl_divergence",
         motivation="PSI≥0.1 预警/≥0.25 告警口径已定, 实现缺位",
         acceptance=["PSI/KL 实现+分桶单测(10-20桶)", "漂移注入合成数据全绿", "接 data 版本清单触发"]),
    dict(title="域占比/去重率统计器(data manifest 之上)",
         origin="metrics_caliber.domain_ratio/duplication_rate",
         motivation="数据侧两指标前置的数据版本化已就位(dv001), 统计器可建",
         acceptance=["按清单版本的统计器", "空目录/单文件边界测试", "与 manifest verify 的联动命令"]),
    dict(title="评测集扩充方案(1499→≥5000)与 MDE 重算",
         origin="metrics_caliber.statistics.noise_floor",
         motivation="1499 条上 <1pp 差异≈噪声, 扩评测集是数据类改进硬前置",
         acceptance=["扩充来源与采样策略文档", "MDE/σ/n 重算表(目标可分辨 ≤0.5pp)", "新旧集合分布对照(PSI)"]),
    dict(title="pass@1/pass@k 分离统计改造",
         origin="metrics_caliber.task_success_rate",
         motivation="两口径混记会互相污染结论, 需分离落盘",
         acceptance=["research workload 跑批输出分列", "口径文件状态 ready 更新", "历史结果重算对照"]),
    dict(title="失败模式簇稳定性评估(HDBSCAN 参数敏感性)",
         origin="metrics_caliber.failure_cluster_ratio",
         motivation="行为层聚类的簇稳定性未评估, 换参即变簇会误导系统性判据",
         acceptance=["min_cluster_size/维度扫描实验记录", "簇标签稳定性度量(ARI)", "参数默认值建议+理由"]),
    dict(title="成本口径统一: BILLABLE_SECONDS→cost 指标接入导出器",
         origin="metrics_caliber.cost",
         motivation="哨兵已有计费秒数据, 未接进指标链路, 成本红线无消费方",
         acceptance=["导出器 cost 序列+标签规范", "哨兵数据拉取适配器", "成本红线阈值建议表"]),
    dict(title="裸机对照口径采集方案(H-05 就绪包)",
         origin="metrics_caliber.path_scope.bare_metal",
         motivation="端到端含隧道噪声, TTFT 方差归因需裸机对照",
         acceptance=["机内直连采集脚本方案", "与 e2e 同负载配对方案", "方差 F 检验判据"]),
    dict(title="bugfix 捕获管线启用与种子数据计划",
         origin="behavior_report.json: bugfix:0",
         motivation="捕获库 0 行=行为探针半盲, 需启用钩子并规划种子期",
         acceptance=["三路捕获(gate_fail/manual_edit/explicit_reject)启用步骤", "种子期(2周)数据量预期表", "隐私与白名单边界复核"]),
]


def from_capability_gaps() -> list[ResearchTask]:
    return [ResearchTask(id="", source=SOURCE_PROFILE, origin=g["origin"], title=g["title"],
                         motivation=g["motivation"], acceptance=list(g["acceptance"]),
                         gpu_hours=g.get("gpu_hours", 0.0)) for g in _PROFILE_GAPS]


# ---------------------------------------------------------------- 外部情报驱动
# 来源: 本地语料(research/corpus/literature.json, 11 篇)+方案已取证外部事实(§5/§10)
_INTEL_SEEDS: list[dict] = [
    dict(title="AI Scientist 闭环与本仓 research loop 差距分析",
         origin="corpus:arXiv:2408.06292",
         motivation="对标最成熟的自动科研闭环, 找本仓研究引擎的可移植差距",
         acceptance=["逐模块差距表(想法生成/实验/写作/评审)", "可移植项优先级排序", "复现实验设计与否证条件"],
         human_gate=True, notes="产出若成文, 保留人工复核位"),
    dict(title="群体智能决策综述→多探针投票/集成裁决机制设计",
         origin="corpus:自动化学报2022综述",
         motivation="单探针易误报, 群体决策方法可迁移到缺陷裁决",
         acceptance=["投票/加权机制设计文档", "与 cross_validate(单源×0.7)的整合方案", "仿真验证记录"]),
    dict(title="视觉行为分析范式→Agent 轨迹标注规范迁移",
         origin="corpus:高电压技术2024行为分析",
         motivation="行为识别的标注-评测范式可迁移到轨迹切分标注质量评估",
         acceptance=["标注规范 v1(计划-工具-观测-反思-产出)", "标注一致性(IAA)度量方案", "抽样复核流程"]),
    dict(title="AWQ 量化模型数值一致性容差框架",
         origin="方案§10.2 量化红线",
         motivation="量化模型逐 token 一致几乎不可达, 容差框架是内核类改动的前提",
         acceptance=["容差分级定义(逐token/分布级/任务级)", "参照实现声明模板", "与门禁 G0 数值检查的对接"]),
    dict(title="代理实验失真校准(Spearman 秩相关)流程",
         origin="方案§4.1 异常检测选型表",
         motivation="小规模→全量增益外推失真会白烧算力, 校准流程缺位",
         acceptance=["历史对(小规模,全量)数据结构定义", "秩相关计算与降权规则", "冷启动(样本<5对)处理策略"]),
    dict(title="Apex-35B 累计改进路径拆解→3B/7B 可迁移项清单",
         origin="方案§5.2 对标事实",
         motivation="业界累计 45-60% 增益路径中哪些在 3B/7B 单机栈可迁移, 需逐项裁",
         acceptance=["改进项清单(带文献/出处)", "可迁移性三档判定+理由", "迁移项→假设池转化规则"]),
    dict(title="配对 bootstrap vs McNemar 适用边界研究",
         origin="方案§4.1 显著性选型",
         motivation="两法混用会误判显著性, 边界需明确成文",
         acceptance=["适用条件对照表(指标类型/样本结构)", "仿真验证(已知效应量下的检验功效)", "口径文件引用更新"]),
    dict(title="自进化元缺陷监控指标设计(假设重复率/结论不一致率)",
         origin="方案§4.1 行为层自进化专属探针",
         motivation="元缺陷=系统自身的病, 无监控则自进化退化为只修已知",
         acceptance=["元缺陷指标定义与阈值草案", "从 KB/假设池的计算口径", "与告警预算的联动设计"]),
]


def from_external_intel() -> list[ResearchTask]:
    return [ResearchTask(id="", source=SOURCE_INTEL, origin=s["origin"], title=s["title"],
                         motivation=s["motivation"], acceptance=list(s["acceptance"]),
                         gpu_hours=s.get("gpu_hours", 0.0),
                         human_gate=s.get("human_gate", False),
                         notes=s.get("notes", "")) for s in _INTEL_SEEDS]


# ---------------------------------------------------------------- 组池
def build_pool(defect_events: list[dict]) -> tuple[list[ResearchTask], list[dict]]:
    """三源组池 + 逐项入池闸。返回 (tasks, rejected[带原因])。"""
    candidates = from_defects(defect_events) + from_capability_gaps() + from_external_intel()
    admitted: list[ResearchTask] = []
    rejected: list[dict] = []
    titles: set[str] = set()
    for t in candidates:
        ok, reason = admit_task(t, titles)
        if ok:
            titles.add(t.title)
            admitted.append(t)
        else:
            rejected.append({"title": t.title, "reason": reason})
    for i, t in enumerate(admitted, 1):
        t.id = "R-%03d" % i
    return admitted, rejected
