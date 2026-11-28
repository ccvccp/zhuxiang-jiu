# 向量数据库三层自适应架构 · 阶段二 Agent 层 交付总结

> 文档版本：v1.0 · 2026-10-27
> 交付范围：设计文档 §4「阶段二：Agent 基础设施」全部三项 checklist + 两条验收标准
> 设计依据：`向量数据库三层自适应架构模块设计文档.md` v1.0（§1.1 三层职责边界 / §2.1 数据质量评估 Agent / §2.3 资源调度与熔断 Agent / §3.3 Schema 维护元数据 / §3.4 维度一致性铁律 / §4 阶段二 / §5 风险 1 / §5.1 合成数据自我强化）
> 实施纪律：**纯代码、不出网、不开机、不删数据**——所有有副作用的落地动作（增强 / 归档 / 重微调 / 开机）一律走注入式回调，未注入即只告警不落地
> 测试载体：`backend/test_vectordb_p2.py`（约 1590 行 / 137 tests / 十章节）+ `backend/test_vectordb_p1.py`（1820 行 / 193 tests）

---

## 一、本轮总览

| 维度 | 数据 |
|---|---|
| 交付层 | 三层自适应架构的**第三层：Agent 智能维护层**（设计文档 §1 架构图 `Monitor / Evolve / Sync` 三节点） |
| 新增代码 | 3 个模块共 **1563 行**（quality_agent 829 / orchestrator 481 / scheduler 253） |
| 改动代码 | `core/metrics.py`（+5 指标）· `main.py`（+10 行双向注册）· `.env.example`（+74 行「七之三」段） |
| 新增测试 | `test_vectordb_p2.py` **137 passed in 2.65s** |
| 回归结论 | p1+p2 定向 **330 passed** · 全仓 **2309 passed, 197 skipped in 358.75s** |
| 静态检查 | 改动文件 ruff **全绿**（`main.py` 仅 2 个既有 RUF100，已 `git stash` 对照证实非本次引入） |
| 硬约束闸门 | AST 白名单 + 禁用标识符双闸门 **3×2 用例全绿**——Agent 层物理上无法 import `core.compute.autodl_pool` |
| 验收标准 | §4 阶段二 **2/2 实证通过**（含告警日志原文与路由翻转埋点） |
| 生产影响 | 零风险上线：`VECTORDB_AGENT_AUTO=off` 一键关闭；未注入 hooks 时是纯本地空扫 |

---

## 二、架构定位：设计文档三层 → 代码落地映射

设计文档 §1.1 定义的三层职责边界，本轮完成最后一层的落地：

| 设计文档层 | 载体（代码） | 计费模型 | 本轮状态 |
|---|---|---|---|
| 实时层（阿里百炼包月） | `core/vectordb/quota_probe.py`（237 行）额度真值探针 | 0 边际成本（额度封顶） | 阶段一已交付，本轮作为**输入源**被 orchestrator 消费 |
| 离线/重型层（AutoDL RTX 6000D） | `core/vectordb/smart_router.py`（292 行）四路由决策 | 按分钟（贵） | 阶段一已交付；本轮由 orchestrator **接管状态供给与 GPU 轨熔断** |
| **Agent 维护层（常驻 CPU）** | `core/vectordb/agents/quality_agent.py`<br>`core/vectordb/agents/orchestrator.py`<br>`services/vectordb_agent_scheduler.py` | 极低 | ★**本轮交付** |
| 存储层（三层共用一份物理库） | `core/vectordb/store.py` + `schema.py` | — | 阶段一已交付；本轮 quality_agent 通过 `all_rows()` 只读取数 |

**§1.2 三条关键取舍的落地情况：**

| 设计取舍 | 落地方式 |
|---|---|
| 向量库物理上只有一份，三层共用 | quality_agent 默认取数路径 `get_store().all_rows()`，不另建副本、不做全量拷贝 |
| 实时层不依赖 GPU 在线 | orchestrator 的 `GpuState(ready=False)` 是**默认态**，`decide_route` 直接落 `ALI_API_FALLBACK` |
| Agent 层是唯一决策入口 | `ResourceOrchestrator.decide()` 内部 `SmartRouter(state=self.observe)`——路由状态由 Agent 单点供给，业务侧不再自行探测 |

---

## 三、代码变更明细

### 3.1 新增文件（3 个）

| 文件 | 行数 | 职责 | 设计文档对应 |
|---|---|---|---|
| `core/vectordb/agents/quality_agent.py` | 829 | 数据质量体检：孤立簇 / 过时数据 / 归档候选 / 语义漂移 / 合成占比 | §2.1 |
| `core/vectordb/agents/orchestrator.py` | 481 | 资源编排：额度 TTL 缓存观测 / GPU 轨熔断 / 供给决策 / 路由自检 | §2.3 |
| `services/vectordb_agent_scheduler.py` | 253 | 定时驱动 + 81 号 HRM 闸门接入 + hooks 注入面 | §4 阶段二验收标准 1 的「下一个定时周期」驱动源 |
| `core/vectordb/agents/__init__.py` | 10 | 包出口 | — |

### 3.2 改动文件（3 个）

| 文件 | 改动 | 内容 |
|---|---|---|
| `core/metrics.py` | +5 指标声明 | `app_vectordb_agent_runs_total{agent,result}` / `app_vectordb_quality_findings_total{kind}` / `app_vectordb_agent_action_total{action,result}` / `app_vectordb_cluster_min_ratio` / `app_vectordb_drift_distance`；`reset_metrics()` 同步清理 |
| `main.py` | +10 行 | lifespan startup L721-726 `start_scheduler()` / shutdown L975-978 `stop_scheduler()`，双向注册 |
| `.env.example` | +74 行 | 「七之三」段 L423-496：16 个 Agent 层配置键（全注释态）+ 硬约束声明 L428-429 + 可观测面词表 L488-495 |

`main.py` 注册 diff 原文：

```python
    # 向量库三层架构·Agent 层定时体检(VECTORDB_AGENT_AUTO=off 可关闭;
    # 阶段二验收标准1"下一个定时周期内输出告警日志"的驱动源。
    # 未注入 hooks 时是纯本地空扫, 不开机、不出网)
    from services.vectordb_agent_scheduler import (
        start_scheduler as start_vectordb_agent)
    start_vectordb_agent()
```

---

## 四、核心模块设计

### 4.1 `quality_agent.py`——数据质量评估 Agent（§2.1）

**判定指标：设计文档 §2.1 建议阈值 → 代码默认值逐条对齐**

| 设计文档指标 | 设计阈值 | 代码默认值 | env 键 | Finding kind |
|---|---|---|---|---|
| 簇密度 | 单簇 < 全集 0.5% → 孤立簇 | `DEFAULT_ISOLATED_RATIO = 0.005` | `VECTORDB_QUALITY_ISOLATED_RATIO` | `isolated_cluster` |
| 数据新鲜度 | `now - created_at` P90 > 90 天 | `DEFAULT_STALE_DAYS = 90.0` | `VECTORDB_QUALITY_STALE_DAYS` | `stale_data` |
| 访问热度 | 尾部 20% 且 `last_accessed` > 60 天 | `DEFAULT_ARCHIVE_TAIL = 0.20`<br>`DEFAULT_ARCHIVE_DAYS = 60.0` | `VECTORDB_QUALITY_ARCHIVE_TAIL`<br>`VECTORDB_QUALITY_ARCHIVE_DAYS` | `archive_candidate` |
| 语义漂移 | 新旧质心余弦距离 > 0.15 | `DEFAULT_DRIFT_DISTANCE = 0.15` | `VECTORDB_QUALITY_DRIFT_DISTANCE` | `drift` |
| 合成占比（§5.1 应对 2） | 单簇 ≤ 30%，超限停止增强并告警 | `DEFAULT_SYNTHETIC_CAP = 0.30` | `VECTORDB_QUALITY_SYNTHETIC_CAP` | `synthetic_over_cap` |

**§2.1 三条进化动作 → 四个 Action 常量：**

| 设计文档动作 | 代码 Action | 默认行为（未注入回调） |
|---|---|---|
| ① 发现孤立簇 → 触发 GPU 开机 + `qwen3.8-max` 生成增强数据 | `ACT_AUGMENT = "augment"` | INFO 日志 + `RESULT_NOOP` 埋点，**不开机、不调模型** |
| ② 发现过时数据 → 压缩或归档 | `ACT_ARCHIVE = "archive"` | 同上 |
| ③ 语义漂移 → 提示重新微调 | `ACT_RETRAIN = "retrain_hint"` | 同上（完整蒸馏闭环属 §4 阶段三） |
| 条件不满足被跳过 | `ACT_SKIPPED = "skipped"` | — |

★ **对 §2.1「自动触发 GPU 开机」的收敛**：Agent 本身**不执行**开机。开机、写入、删除等副作用动作一律由上层通过 `install_hooks(augment=…, archive=…, retrain=…)` 注入；未注入时 `_fire()` 只打 INFO + 记 `RESULT_NOOP`。这是对 §5 风险 2「Agent 误判导致数据污染」的结构性防御——**误判的最坏后果被限制为一条告警日志**。

**簇归属三来源（`cluster_source`）：**

| 来源 | 常量 | 触发条件 |
|---|---|---|
| 库内既有标注 | `CLUSTER_STORED = "stored"` | 行记录已带 `cluster_id`（§3.3 字段设计意图：孤立簇检测的直接索引，避免每次全量聚类） |
| 内置纯 Python K-Means | `CLUSTER_KMEANS = "kmeans"` | 无标注时兜底聚类；`kmeans_iters` 硬上限 4，样本硬上限 5000 行，簇数硬上限 64 |
| 无法聚类 | `CLUSTER_NONE = "none"` | 样本不足 |

**关键数据结构：**

```python
@dataclass(frozen=True)
class ClusterStat:
    cluster_id: str; size: int; ratio: float      # ratio = size / clustered
    synthetic: int; synthetic_ratio: float; ids: tuple = ()

@dataclass(frozen=True)
class Finding:
    kind: str; detail: dict; ids: tuple = ()

@dataclass(frozen=True)
class QualityReport:
    total, scanned, clustered, cluster_source, clusters, findings,
    min_cluster_ratio, drift_distance, stale_p90_days, archive_cut,
    archive_ids, synthetic_rows, synthetic_ratio, config, error, elapsed_seconds
```

`_findings()` 输出顺序**固定**：isolated → synthetic_cap → stale → archive → drift（保证日志与埋点可预期）。stale 判定是**严格大于**（`p90 > cfg.stale_days`），非 `>=`。

### 4.2 `orchestrator.py`——资源调度与熔断 Agent（§2.3）

**§2.3 决策树伪代码 → 代码逐行对齐（`smart_router.decide_route`）：**

| 设计文档伪代码 | 代码实现 | reason |
|---|---|---|
| `if ali_quota_remaining < SAFE_THRESHOLD: return "FORCE_GPU"` | `if quota.remaining_ratio < threshold` | `quota_low` |
| `if query.requires_rerank or query.is_batch: return "GPU_BATCH"` | `if query.heavy` | `heavy_query` |
| `if gpu_is_ready and gpu_load < 70%: return "LOCAL_GPU"` | `if gpu.ready and gpu.load < ceiling` | `gpu_idle` |
| `return "ALI_API_FALLBACK"` | 兜底 | `gpu_busy` / `gpu_not_ready` |

★ **额度口径换算说明**：设计文档 §2.3 用「已用额度百分比」（80% 预警 / 95% 强制），代码统一用**剩余比例**——`VECTORDB_QUOTA_SAFE_THRESHOLD = 0.2`（已用 80%）、`VECTORDB_QUOTA_CRITICAL_THRESHOLD = 0.05`（已用 95%）。两者语义等价，代码口径与 `QuotaReading.remaining_ratio` 字段一致，避免正负号混淆。

**额度未知时的 fail-open 语义**：`quota.unknown = True` → 打 WARNING `vectordb_quota_unknown(按充足处理, 不触发开机)`，**不**返回 `FORCE_GPU`。理由：额度探针故障不应触发按分钟计费的 GPU 开机（§0 硬约束二）。

**GPU 轨熔断（`BREAKER_CLOSED` / `BREAKER_OPEN`）：**

| 环节 | 行为 |
|---|---|
| 计数范围 | `record_result(route, ok)` **只对 `GPU_ROUTES`** 三条路由计数，`ALI_API_FALLBACK` 失败不影响熔断 |
| 开断 | 连续失败累加到 `cfg.breaker_fails`（默认 3）→ `BREAKER_OPEN` + WARNING `vectordb_orch_breaker_open` |
| 闭合 | 任一 GPU 路由成功即清零；或冷却期 `breaker_cooldown`（默认 300s）届满自动闭合 + INFO `vectordb_orch_breaker_close` |
| 熔断期行为 | `_effective_gpu_locked()` 强制返回 `GpuState(ready=False)` → 路由落 `ALI_API_FALLBACK`，**不再往故障 GPU 轨派单** |

对应设计文档 §2.3「熔断阈值建议：GPU 负载 70% 停止接新任务」——`VECTORDB_GPU_LOAD_CEILING = 0.7`。

**TTL 缓存观测**：`observe()` 带 `ttl_seconds`（默认 60s，上限 3600s）缓存，`_effective_gpu_locked` 在锁内合并额度与 GPU 双探测，避免每请求打一次上游。

**供给决策 `_supply(report)`**（锁外调用，避免长耗时占锁）：

| 条件 | 结果 |
|---|---|
| `gpu_ready = True` | `RESULT_EMPTY`（无需供给） |
| level ∈ `SUPPLY_LEVELS = (LEVEL_WARN, LEVEL_CRITICAL)` 且未注入 `gpu_supply` 回调 | `RESULT_NOOP` + WARNING `vectordb_orch_supply_noop` |
| 回调抛异常 | `RESULT_ERROR` |
| 回调成功 | `RESULT_OK` |

★ 同 4.1：**Agent 只判定「该供给」，不执行开机**。开机通道由注入方持有，Agent 侧物理无 `autodl_pool` 依赖（见第五章闸门）。

### 4.3 `vectordb_agent_scheduler.py`——定时驱动

| 组件 | 设计 |
|---|---|
| 周期 | `VECTORDB_AGENT_INTERVAL_SECONDS` 默认 86400（日级，对齐 §2.1「每日定时」），下限 `MIN_INTERVAL = 60` |
| 开关 | `VECTORDB_AGENT_AUTO`，仅字面 `off`（大小写不敏感）关闭——与全站 `*_AUTO` 惯例同口径 |
| 执行 | `run_agent_cycle()` → `asyncio.to_thread(_run_sync_cycle)`，quality + orchestrator 串行一轮，写 `_last_cycle` |
| 异常隔离 | `_loop()` 内 `except Exception` 只打 WARNING「向量库 Agent 体检异常(继续运行)」，**不退出循环**——单轮失败不影响下一轮 |
| 幂等 | `start_scheduler()` 重复调用不新建 task；`stop_scheduler()` 重复调用安全 |
| hooks 注入面 | `install_hooks(**hooks)`，`HOOK_KEYS = ("rows","augment","archive","retrain","probe","gpu_probe","gpu_supply")`；**先校验后写入**（未知键抛 `TypeError`，不产生半更新态） |

**81 号 HRM 批任务闸门接入：**

```python
async def _loop() -> None:
    while True:
        try:
            from services.hrm81_service import run_gated   # 函数内 import
            await run_gated(MODULE_ID, run_agent_cycle)     # 传函数对象
        except Exception as exc:
            logger.warning("向量库 Agent 体检异常(继续运行): %s", exc)
        await asyncio.sleep(interval)
```

`run_gated(module_id, run)` 语义（`services/hrm81_service.py` L560-571）：水位 amber/red 时返回 `None` **跳过本轮**，下轮重试——幂等安全。

★ **刻意不注册进 `BATCH_GATED`**：`MODULE_ID = "vectordb_agent"` 未加入 `hrm81_service.BATCH_GATED`（该集合现有 25 项，已核验无 `vectordb_agent`）。理由——未注入 hooks 时本轮体检是**纯本地内存空扫**，不消耗 LLM、不占 GPU、不出网，把它纳入水位闸门只会在高水位时白白丢掉一次零成本的健康观测。该决定由 `test_module_id_is_not_hrm_gated` 用例固化，防止后人「顺手补上」。

### 4.4 `core/metrics.py`——5 个新增指标

| 指标 | 类型 | 标签 | 用途 |
|---|---|---|---|
| `app_vectordb_agent_runs_total` | Counter | `agent`, `result` | Agent 轮次成功率（`agent ∈ {quality, orchestrator}`，`result ∈ {ok, noop, blocked, error, empty, unknown}`） |
| `app_vectordb_quality_findings_total` | Counter | `kind` | 五类质量告警计数，Grafana 直接出趋势 |
| `app_vectordb_agent_action_total` | Counter | `action`, `result` | 进化动作执行结果——**`noop` 计数即「Agent 想动但没落地」的次数**，是接管落地动作前的观测基线 |
| `app_vectordb_cluster_min_ratio` | Gauge | — | 最小簇占比，孤立簇趋势 |
| `app_vectordb_drift_distance` | Gauge | — | 语义漂移距离，重微调触发预警 |

★ `Counter.inc(amount=0)` 直接 return——不会污染标签组合；`metrics_text()` **无条件**为全部 11 个指标输出 `# HELP` / `# TYPE`，因此 0 值指标在 Prometheus 端仍可见（不会因未触发而丢面板）。

---

## 五、硬约束与 AST 闸门（§5 风险 1）

`.env.example` L428-429 原文声明：

```
★ 硬约束: Agent 只做"判定 + 请求", 绝不 import core.compute.autodl_pool
  AST 白名单闸门见 test_vectordb_p2.py
```

`test_vectordb_p2.py` 第十节（L1474-1585）用 **AST 静态解析**（非运行时 mock）落实两道闸门：

```python
_AGENT_IMPORT_WHITELIST = {
    qa: {"__future__", "collections", "collections.abc", "core.metrics",
         "core.vectordb.schema", "core.vectordb.store", "dataclasses",
         "datetime", "logging", "math", "os", "time"},
    oc: {"__future__", "collections.abc", "core.metrics", "dataclasses",
         "logging", "os", "threading", "time",
         "core.vectordb.quota_probe", "core.vectordb.smart_router"},
    sched: {"asyncio", "datetime", "logging", "os", "typing",
            "core.vectordb.agents.orchestrator",
            "core.vectordb.agents.quality_agent", "services.hrm81_service"},
}
_AGENT_BANNED_IDS = {
    "AutoDLPool", "autodl_pool", "pool", "compute", "acquire", "release",
    "adh_power", "paramiko", "subprocess", "socket", "urllib", "requests",
    "httpx",
}
```

| 闸门用例 | 覆盖 | 作用 |
|---|---|---|
| `test_agent_imports_stay_within_whitelist[qa/oc/sched]` | 三模块 | 白名单外任何 import 即失败——**新增依赖必须显式扩表并留下评审痕迹** |
| `test_agent_never_touches_gpu_pool[qa/oc/sched]` | 三模块 | 扫描全部 `ast.Name.id` 与 `ast.Attribute.attr`（跳过字符串常量），命中禁用标识符即失败——堵住「不 import 但用 getattr 绕」的旁门 |
| `test_module_id_is_not_hrm_gated` | scheduler | 固化 4.3 的刻意不接入决定 |

★ 禁用标识符表同时封死了 `subprocess / socket / urllib / requests / httpx`——即 **Agent 层在语法层面就无法出网**，「不出网」不是一句口头承诺而是可执行断言。

---

## 六、配置面（20 个 env 键）

`test_all_agent_env_keys_are_documented` 用例逐键比对 `.env.example`，实测 **MISSING = []**（20/20 全部落档）。

| 分组 | 键 | 默认 |
|---|---|---|
| 质量判定 | `VECTORDB_QUALITY_ISOLATED_RATIO` | 0.005 |
| | `VECTORDB_QUALITY_STALE_DAYS` | 90 |
| | `VECTORDB_QUALITY_ARCHIVE_DAYS` | 60 |
| | `VECTORDB_QUALITY_ARCHIVE_TAIL` | 0.20 |
| | `VECTORDB_QUALITY_DRIFT_DISTANCE` | 0.15 |
| | `VECTORDB_QUALITY_SYNTHETIC_CAP` | 0.30 |
| 扫描成本 | `VECTORDB_QUALITY_SCAN_ROWS` | 1000（硬上限 100000） |
| | `VECTORDB_QUALITY_CLUSTERS` | 8（硬上限 64） |
| | `VECTORDB_QUALITY_KMEANS` | on（仅字面 `off` 关闭） |
| | `VECTORDB_QUALITY_KMEANS_ROWS` | 500（硬上限 5000） |
| | `VECTORDB_QUALITY_KMEANS_ITERS` | 4（硬上限 4） |
| 编排 | `VECTORDB_ORCH_TTL_SECONDS` | 60（上限 3600） |
| | `VECTORDB_ORCH_BREAKER_FAILS` | 3（上限 100） |
| | `VECTORDB_ORCH_BREAKER_COOLDOWN_SECONDS` | 300 |
| 调度 | `VECTORDB_AGENT_AUTO` | on |
| | `VECTORDB_AGENT_INTERVAL_SECONDS` | 86400（下限 60） |
| 额度（阶段一） | `VECTORDB_QUOTA_MONTHLY_CALLS` | 0 |
| | `VECTORDB_QUOTA_SAFE_THRESHOLD` | 0.2 |
| | `VECTORDB_QUOTA_CRITICAL_THRESHOLD` | 0.05 |
| 路由（阶段一） | `VECTORDB_GPU_LOAD_CEILING` | 0.7 |

非法值一律**告警 + 回退默认**，绝不抛异常中断体检：日志 `vectordb_quality_bad_env %s=%r 非法, 回退 %s` / `vectordb_router_bad_env` / `vectordb_quota_bad_env`。

---

## 七、可观测面

### 7.1 四类结构化日志行

| 日志行 | 级别 | 含义 |
|---|---|---|
| `vectordb_quality_finding kind=%s detail=%s` | WARNING | 单条质量告警（验收标准 1 的抓手） |
| `vectordb_quality_cycle_done total=… scanned=… findings=… drift=… stale_p90=… elapsed=…` | INFO | 质量轮汇总，一行一轮 |
| `vectordb_orch_cycle_done route=… reason=… remaining=… level=… breaker=… gpu_ready=… actions=… elapsed=…` | INFO | 编排轮汇总 |
| `vectordb_agent_cycle_done scanned=… findings=… remaining=… route=… actions=… elapsed=…` | INFO | 调度器整轮汇总（quality + orchestrator 合并） |

### 7.2 Prometheus 渲染样例（实测原文）

```
app_vectordb_agent_runs_total{agent="quality",result="ok"} 1.0
app_vectordb_quality_findings_total{kind="isolated_cluster"} 1.0
app_vectordb_agent_action_total{action="augment",result="noop"} 1.0
app_vectordb_cluster_min_ratio 0.001
app_vectordb_drift_distance 0.0
```

对应设计文档 §4 阶段一验收标准 3「Grafana 可见阿里额度消耗曲线与 GPU 开机时长曲线」——本轮补齐了 Agent 层的曲线源。

---

## 八、验收标准实证（§4 阶段二）

### 验收标准 1
> 注入人工构造的稀疏簇，Agent 在下一个定时周期内识别并输出告警日志（含 `cluster_id`）。

抓手用例：`test_acceptance_1_isolated_cluster_alerted_in_one_cycle`
构造：999 行 `cluster_id="big"` + 1 行 `cluster_id="thin"` → 占比 0.001 < 阈值 0.005
链路：`sched.install_hooks(rows=…, probe=…)` → `asyncio.run(sched.run_agent_cycle())`（走**完整调度链路**，不是直接调 Agent）

实测日志原文：

```
23:08:40 [WARNING] vectordb_quality_finding kind=isolated_cluster
detail={'cluster_id': 'thin', 'size': 1, 'clustered': 1000, 'ratio': 0.001,
        'threshold': 0.005, 'sample_ids': ('thin-0',)}
```

断言：`summary["quality"]["findings"] == ["isolated_cluster"]` · `"'cluster_id': 'thin'" in caplog.text` · `actions[("augment","noop")] == 1.0`
**结论：通过**（含 `cluster_id`，且落地动作被正确抑制为 noop）

### 验收标准 2
> 模拟额度降至 80%，路由自动切换出口从 `ALI_API_FALLBACK` 变为 `FORCE_GPU`，且有埋点可查。

抓手用例：`test_acceptance_2_route_flips_when_quota_drops`
构造：探针返回值从 0.9（充足）翻转为 0.15（< `SAFE_THRESHOLD = 0.2`，即已用 85%）

| 阶段 | route | reason |
|---|---|---|
| 额度充足 | `ALI_API_FALLBACK` | `gpu_not_ready` |
| 额度跌破阈值 | **`FORCE_GPU`** | **`quota_low`** |

埋点可查：`app_vectordb_route_total{route="FORCE_GPU",reason="quota_low"}` 计数 +1
**结论：通过**（双路实证——路由出口翻转 + 埋点落地）

### 可观测面综合实证（`test_metrics_text_exposes_agent_observability` 实测四行连打）

```
23:08:40 [WARNING] vectordb_quality_finding kind=isolated_cluster detail={'cluster_id': 'thin', ...}
23:08:40 [INFO] vectordb_quality_augment cluster=thin size=1 ratio=0.001000 ids=1 (未注入回调, 只告警不落地)
23:08:40 [INFO] vectordb_quality_cycle_done total=1000 scanned=1000 clustered=1000 source=stored clusters=2 findings=1 min_ratio=0.0010 drift=0.0000 stale_p90=0.0 archive=0 synthetic=0.0000 elapsed=0.008s
23:08:40 [INFO] vectordb_orch_cycle_done route=ALI_API_FALLBACK reason=gpu_not_ready remaining=0.9000 source=probe level=ok gpu_ready=False gpu_load=1.00 gpu_probed=False breaker=closed gpu_fails=0 actions=1 elapsed=0.000s
```

★ 第二行 `(未注入回调, 只告警不落地)` 是「纯代码纪律」的**运行时自证**——日志本身就在声明它没有产生副作用。

---

## 九、测试工程

### 9.1 十章节结构（`test_vectordb_p2.py`，137 tests）

| 章节 | 起始行 | 覆盖 |
|---|---|---|
| 一、quality_agent 纯函数 | L182 | `_percentile` / `_unit` / `_centroid` / `_kmeans` / `_drift_distance` / `_split_centroids` 等 |
| 二、evaluate | L408 | 五类 Finding 判定与边界 |
| 三、apply | L589 | `_fire` 三态（ok / noop / error）与回调注入 |
| 四、取数与 run_cycle 外壳 | L693 | `fetch_rows()` 双路径（hook / `get_store()`）、扫描截断 |
| 五、orchestrator 配置与探测 | L764 | TTL 缓存、`config_from_env` 边界、探针异常 |
| 六、GPU 轨熔断 | L881 | 开断 / 成功闭合 / 冷却期满自动闭合 |
| 七、供给决策 | L978 | `_supply` 四分支 |
| 八、路由自检 / 接线 / run_cycle | L1050 | `decide()` / `bind_router()` / **验收标准 2** |
| 九、调度器 | L1219 | `_loop` 首轮即跑 / 失败续跑 / 暂缓容忍 / 无事件循环 / AUTO=off / start-stop 幂等 |
| 十、硬约束闸门与两条验收标准 | L1474 | AST 双闸门 + **验收标准 1** + env 落档 + 指标渲染 |

### 9.2 打桩策略（5 个入口，全离线）

```
monkeypatch.setattr(oc, "read_quota", …)     额度采集崩掉的上游故障
monkeypatch.setattr(oc, "SmartRouter", …)    run_cycle 的 error 分支
monkeypatch.setattr(vs, "get_store", …)      fetch_rows 的默认取数路径
monkeypatch.setattr(hrm81, "run_gated", …)   81号 HRM 批任务闸门
sched.install_hooks(...)                     Agent 回调注入(唯一正道)
```

不依赖真实 lancedb / pyarrow / 阿里百炼 / AutoDL GPU / Redis。**且不依赖 pytest-asyncio**——异步用例统一 `async def scenario()` + `asyncio.run(scenario())`，即使 `pytest.ini` 已设 `asyncio_mode = auto` 也保持零插件耦合。

### 9.3 fixture 三重隔离（均 `autouse=True`）

| fixture | 清理内容 |
|---|---|
| `_clean_vdb_env` | `for k in _ENV_KEYS: monkeypatch.delenv(k, raising=False)`（20 键） |
| `_clean_agent_state` | `reset_metrics()` + `qp.reset_quota_probe()` + `sched._hooks.clear()` + `sched._last_cycle.clear()` + `sched.stop_scheduler()` + `sched.reset_agents()`，yield 后**同款再清一遍** |

---

## 十、验证结果汇总

| 验证项 | 命令 | 结果 |
|---|---|---|
| 本轮单文件 | `python -m pytest test_vectordb_p2.py -q` | **137 passed in 2.65s** |
| 阶段一+二定向回归 | `pytest test_vectordb_p1.py test_vectordb_p2.py -q` | **330 passed**（p1=193 / p2=137） |
| 改动文件静态检查 | `python -m ruff check <8 文件>` | **全绿**（`main.py` 仅 2 个既有 RUF100） |
| 全仓用例收集 | `pytest --co -q` | 2506 tests collected in 51.43s |
| **全仓回归** | `pytest -q -p no:cacheprovider` | **2309 passed, 197 skipped, 5 warnings in 358.75s (0:05:58)** |
| 全仓静态检查 | `python -m ruff check .` | 1741 errors（★既有基线，见第十二章） |

`main.py` 2 个 RUF100 的归属判定过程：`git stash push main.py` → ruff **仍报同样 2 个错** → `git stash pop` → 仍报 2 个错。结论：`main.py:739:32` / `main.py:891:32` 的 `# noqa: BLE001` 是既有基线（`ruff.toml` 的 `select` 未启用 `BLE001`，故 noqa 被判为冗余），**与本次 10 行注册无关，未修改**。

---

## 十一、过程修复沉淀

### 11.1 本窗口两处修正

| 问题 | 根因 | 修复 |
|---|---|---|
| `test_kmeans_switch_only_off_disables` 失败 | `@pytest.mark.parametrize("key", ["KMEANS_ENV"])` 把**字面字符串** `"KMEANS_ENV"` 当 env 键名传入，实际写入的是名为 `KMEANS_ENV` 的环境变量；`qa.KMEANS_ENV`（值 `"VECTORDB_QUALITY_KMEANS"`）从未被设置 → 走默认 `on` | 去掉 parametrize，改用 `monkeypatch.setenv(qa.KMEANS_ENV, …)` 引用常量本体 |
| `test_stale_threshold_is_strictly_greater` 假阳性 | `_row(days=90)` 在**造行时刻**调 `utcnow()`，`evaluate()` 内部 L572 **再调一次**（晚数微秒）→ 年龄变成 90.0000001 **严格大于** 90.0 → 误触发 `stale_data`。不是产品 bug，是用例边界构造方式错 | 冻结时钟：`monkeypatch.setattr(qa, "utcnow", lambda: frozen)`（`qa.utcnow` 是模块级 import，可拦截） |

### 11.2 跨窗口累积的实现事实（9 条，已固化进用例）

| # | 事实 |
|---|---|
| 1 | `reset_metrics()` **确实**清 `_llm_daily`（L319）→ fixture 必须用三件套 |
| 2 | `_split_centroids` 是**升序**排序 → `old` = `created_days` 更大的一批 |
| 3 | archive 用例必须只动 `last_accessed`（`created_at` 保持 now），否则额外触发 `stale_data`，断言不干净 |
| 4 | 扫描截断用例不能断言 findings（81 行时 thin.ratio = 1/81 ≈ 0.0123 > 0.005，不告警） |
| 5 | `_refresh_locked` 的 `RESULT_ERROR` return 在 `self._cached_at = now` **之前** → 异常后缓存时刻保持 `-1.0`，探针调用数断言只能用增量式 |
| 6 | 缓存类用例必须显式 `agent._cached_at = -1e9`，否则被 TTL 挡住 |
| 7 | 所有跑 `_loop` / `run_agent_cycle` 的用例**必须注入 `rows` hook**，否则触真实 lancedb |
| 8 | 五处命名易错点：`report.min_cluster_ratio`（非 `min_ratio`）· `qa.Finding`（非 `QualityFinding`）· `_ocfg(breaker_cooldown=…)`（非 `breaker_cooldown_seconds`）· `DataQualityAgent(retrain=…)`（非 `retrain_hint`）· `report.stale_p90_days`（非 `stale_p90`） |
| 9 | 六个行为陷阱：`_centroid([[0.0,0.0]])` 返回 `[0.0,0.0]`（只有 `[[],[]]` 才 `== []`）· `zip(strict=True)` 抛 **ValueError** 非 TypeError · `Finding.detail["sample_ids"]` 是 **tuple** · orchestrator error 分支只能锁外 `decide()` 触发 · `install_hooks` **先校验后写入** · `_split_by_dim` 平票取**维度小者** |

---

## 十二、已知边界与技术债

| 项 | 现状 | 处置 |
|---|---|---|
| 全仓 `ruff check .` | **1741 errors**（1004 fixable） | ★既有基线，非本次引入。`ruff.toml` 注释声称「CI 质量门禁：退出码 0 = 通过」，但该门禁当前**并未真正达标**，属全站技术债，本轮**未触碰**（避免万级无关改动淹没本次 diff） |
| `main.py` 2 个 RUF100 | L739:32 / L891:32 `# noqa: BLE001` 冗余 | 既有基线，已 stash 对照证实，未修 |
| `ci-local-sim.ps1` | Job1 真跑版本检查（52 assertions），Job2 只跑 `test_risk_control.py`（期望 21 passed），Job3-5 dry-run | 该脚本**不覆盖**向量库测试，也**不跑** ruff 全仓门禁 → 本轮回归靠本地手工全仓 pytest 兜住 |
| LanceDB 真机 | 未验证 | 设计文档 §4 阶段一验收标准 1「关机 → 重启 → 条数与校验和一致」需 AutoDL 真机，本轮全离线替身（`_FakeStore` 只实现 `all_rows()`） |
| `Sync` 索引同步 Agent | 未落地 | 设计文档 §1 架构图第三节点，对应 §5 风险 3「GPU 冷启动期间写入冲突 → 增量合并」。属阶段三范畴 |
| §2.2 模型蒸馏与进化 Agent | 仅落地 `retrain_hint` 信号 | 采样 → 教师标注 → LoRA 微调 → A/B 完整闭环属 §4 阶段三 |

---

## 十三、下一步（对齐设计文档 §4 阶段三）

阶段二交付后，Agent 层已具备「发现问题 + 请求动作」的完整能力，落地通道刻意留空。阶段三的工作即是**逐条接管这些 noop**：

| 阶段三 checklist | 本轮已就绪的接口 |
|---|---|
| 教师标注 Pipeline（Qwen-Max 自动打标） | `install_hooks(augment=…)` —— 注入即生效；采样时须按 §5.1 应对 1 **排除 `is_synthetic = true`** |
| AutoDL LoRA 微调环境 | `install_hooks(retrain=…)` —— 当前 `retrain_hint` 的 noop 计数即需求强度信号 |
| A/B 测试框架 | `model_version` 字段（§3.3「污染溯源与一键回滚的唯一依据」）已在 Schema 层强制隔离 |

**上线接管顺序建议**：先接 `archive`（风险最低，可回滚）→ 再接 `augment`（受 `synthetic_cap = 0.30` 硬上限保护）→ 最后接 `retrain`（需 A/B 框架先到位，且验收须含 §5 风险 4 的**多样性指标**，不能只看召回率）。

---

## 附：一句话结论

设计文档 §7 说「阶段一是全部后续能力的地基……跳过阶段一直接做 Agent，等于让大脑指挥一条不存在的路」。本轮完成的是**大脑本身**——它已经能看见数据的问题、能算出该走哪条路、能在 GPU 轨故障时自动熔断，并且被 AST 闸门物理约束为**只能判定、不能动手**。落地通道全部留成注入点，`app_vectordb_agent_action_total{result="noop"}` 的计数就是阶段三待接管工作的实时清单。
