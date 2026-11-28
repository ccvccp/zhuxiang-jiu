# 代码BUG及代码错误修复 Agent 模块设计文档

> 版本：v1.0　　编制日期：2026-11-04　　适用站点：竹香酒官网全栈（zyjiu.com）
> 需求来源：`代码BUG及代码错误....txt`（设计蓝本，实测 119998 字节 / 89900 字符 / 3001 行，UTF-8 无 BOM）
> 现状来源：`d:\网站架构设计` 全站项目实测（`zhuxiang-jiu\backend` 四层架构 + `.trae\` 宿主目录）
> 用户裁定（三项，均已执行）：
> ① **交付形态 = 设计文档 + backend 内可运行代码**（本文 + `services/bugfix_*.py` + `routes/bugfix_routes.py` + 两份测试）
> ② **范围 = P0 + P1**（P0 捕获/Diff 入库/提炼；P1 去重/仲裁/剪枝/隔离/发布回滚/准确率/观测面）。**P2 可视化面板、P3 多用户团队合并只设计不实现**
> ③ **向量层 = 复用 `backend/core/vectordb` + 自建零 key 封装**。不引入 FAISS（全仓零第三方新增依赖），不用 `llm_client.embed`（需 api_key 且默认 2048 维 ≠ 本模块 1024 维）

---

## 0. 文档定位与阅读指引

### 0.1 本文要解决的三件事

| # | 问题 | 本文对应章节 |
|---|---|---|
| 1 | AI 生成的代码被人工改掉之后，**改掉的理由从来没有被记录下来**，同一个坑反复踩 | §1.4、§2.2、§3.3、§3.4 |
| 2 | 蓝本给的是一套 FAISS + networkx + LLM API 的完整方案，但**这三样在本仓当前环境全部不可直接用**，必须做等价改造而不是照抄 | §1.2、§2.2、§3.1、§3.5 |
| 3 | 「以正确为标准，否则回滚学习，记忆错误进化准确率」是三条**可执行铁规则**，不能只写在文档里，必须逐条落到代码并有测试指认 | §0.4、§3.5、§8、附录 B |

### 0.2 与现有资产的关系（不是推倒重来）

本站已经有：`core/vectordb`（向量存储抽象 + cosine）、`services/agent75_pitfall_service.py`（教训库范式）、`routes/evolution_routes.py`（全 GET 观测面范式）、`.github/workflows/ci.yml`（ruff + pytest 门禁）、`.git/hooks/pre-commit`（已启用，18529 B）、计划任务 `竹香酒单端巡检`（→ `zhuxiang-jiu/deploy/patrol-single.ps1`，**每日 08:30**）。

本设计的第一原则：

> **不新建第二套学习基础设施，而是在 `zhuxiang-jiu/backend` 四层架构内新增一条 `bugfix_*` 服务族，复用既有向量层、既有门禁、既有观测面范式。**

三个插入点（后文反复引用，先在此锚定）：

```
插入点 A（宿主层·规则注入）  d:\网站架构设计\.trae\rules\*.md
                             ↓ Trae CN 热加载；auto-learned.md 由回路写入
插入点 B（捕获层·Git 钩子）   .git\hooks\post-commit
                             ↓ 对比 AI 快照与提交 Diff，识别隐性人工修正
插入点 C（观测层·后端路由）   routes/bugfix_routes.py → main.py 装配
                             ↓ 10 个 GET 端点，零写入端点
```

### 0.3 术语表

| 术语 | 含义 |
|---|---|
| **显性拒绝** | 用户直接说「这个不对」并给出修正，通过 `report_rejection` 上报 |
| **隐性修正** | 用户没说什么，但把 AI 生成的代码改掉后才提交。**最有价值的 RLHF 信号**，靠 post-commit 对比快照与 Diff 识别 |
| **错误记忆** | 台账中 `verdict='incorrect'` 且带 `rule_id` 的条目；`accuracy()` 可指名道姓列出 |
| **候选区** | `candidate-rules.md`，未过门禁的规则停留处，**默认不注入 system prompt** |
| **晋升** | 候选规则满足「命中 ≥ 2 次 且 confidence ≥ 0.60 且 scope == global」后写入 `auto-learned.md` |
| **门禁** | `gate_check()`，用 `ruff` 做机器裁决；**fail-closed**：无法验证即判不正确 |
| **作用域（scope）** | 门禁扫描范围，`module`（默认，只扫自有文件）/ `repo`（全仓） |
| **硬规则隔离** | `security-hard-coded.md` 人工维护，学习回路永久只读，sha256 基线检测篡改 |
| **hash 降级** | 无本地 embedding 权重时用 md5 散列生成确定性 1024 维向量，backend tag = `hash-md5-1024` |
| **is_synthetic 分区** | 散列兜底向量与真模型向量不在同一语义空间，**去重只在同分区内比对** |

### 0.4 三条铁规则（本文最高约束，逐条可验证）

| 铁规则 | 用户原话 | 代码落点 | 测试指认 |
|---|---|---|---|
| ① | **以正确为标准** | `gate_check()` 跑 ruff；`ledger('gate', verdict, scope)`；门禁不过 ⇒ `publish()` 拒发、批次置 `blocked`、文件不落盘 | `test_gate_check_module_scope_passes_on_own_files`、`test_publish_refuses_and_blocks_batch_when_gate_incorrect` |
| ② | **否则回滚学习** | `publish_batches.backup_path` + `restore()` + `demote()` + `set_batch_status('rolled_back')` + `ledger('rollback','incorrect')` | `test_rollback_restores_previous_content_and_demotes_whole_batch`、`test_full_cycle_from_correction_to_publish_to_rollback` |
| ③ | **记忆错误进化准确率** | `accuracy_ledger` 全量留痕；`accuracy()` 聚合正确率 + `wrong_rule_ids` / `wrong_memories` | `test_accuracy_excludes_unknown_from_denominator`、`test_accuracy_names_the_wrong_memories` |

> **铁规则的执行顺序不可颠倒**：先门禁裁决 → 再落盘 → 落盘前必备份。任何「先写了再判」的实现都会让铁规则②失去还原点。

---

## 1. 现状盘点（As-Is）

### 1.1 全站项目地图（bugfix 相关部分）

工作区根 `d:\网站架构设计`，Git 仓库根亦在此。

| 路径 | 定位 | 与本模块的关系 |
|---|---|---|
| `zhuxiang-jiu\backend\` | 主站后端，Python 3.12 + FastAPI，四层 `core / repositories / services / routes` | **模块落地位置** |
| `zhuxiang-jiu\backend\core\vectordb\` | 向量存储抽象，含 `schema.cosine` | **复用**（去重/召回的相似度计算） |
| `zhuxiang-jiu\backend\ruff.toml` | 静态检查配置（根目录无 toml） | **复用为门禁裁决器** |
| `zhuxiang-jiu\backend\pytest.ini` + `conftest.py` | 测试配置，`testpaths=.`，测试平铺在 `backend/test_*.py` | **复用**（本模块两份测试同址平铺） |
| `.github\workflows\ci.yml` | CI：`ruff check`（第 79 行）+ `pytest -v --cov=main --cov-report=term-missing`（第 83 行） | 门禁口径来源 |
| `.git\hooks\pre-commit` | 已启用（18529 B） | **勿破坏**；post-commit 为新增独立钩子 |
| `.trae\` | Trae CN 宿主目录 | **规则注入点**；原本只含 `documents\`，无 `rules\` |
| `.gitignore` | 第 37 行 = `.trae/` | ⚠️ **规则文件与 `shadow-learn.db` 都不受 git 保护** |

### 1.2 蓝本方案的三处「实测不可直接用」

蓝本（3001 行）给的是完整可运行方案，但以下三处在本仓当前环境不成立，**必须做等价改造**：

| 蓝本原方案 | 为什么不可用 | 本模块的等价改造 |
|---|---|---|
| `faiss_deduper.py` + `FaissDeduper(dim=xxx)` + `faiss_index.bin` / `faiss_id_map.json` | 全仓零第三方新增依赖是既有裁定；FAISS 在 Windows 上安装成本高 | 复用 `core/vectordb` 内存/持久化 store + `schema.cosine` 暴力比对（规则量级为百，O(n²) 无需索引） |
| `networkx.find_cycle` 做规则依赖环路检测 | 同上，不新增依赖 | 纯 Python **DFS 三色标记**（白 0 / 灰 1 / 黑 2）自实现 `detect_cycles()`；只检测上报不删规则（与蓝本同口径） |
| `llm_client.embed` 做 embedding | 需 api_key；默认 2048 维 ≠ 蓝本口径 1024 维 | 自建 `bugfix_embed_service`：有本地权重走 FlagEmbedding，否则 **md5 确定性散列回落**，向量行带 `emb_backend` 标签 |
| `EMBED_DIM = 384` 写在 `adapter_distill.py` 配置区，要求「三处必须一致」 | 本模块不用 FAISS，维度只在一处生效 | 维度常量收敛到 `bugfix_embed_service`，`status()` 的 `vector.dim` 可自检 |

> **蓝本 L2091-2115 的「所有硬编码路径集中在配置区，统一改一处」这条运维要求本模块继承**：全部路径经 `store.home()` / `store.rules_dir()` 解析，环境变量 `BUGFIX_HOME` 一处改向，测试即靠它做硬隔离。

### 1.3 门禁现状：ruff 配置与全仓 1747 处历史告警

`zhuxiang-jiu/backend/ruff.toml`（本机 ruff 0.16.7）：

```toml
target-version = "py312"
line-length = 120
[lint]
select = ["E9", "F", "UP", "B", "SIM", "RUF012", "RUF015", "RUF100"]
[lint.per-file-ignores]
"test_*.py" = ["F401"]
"conftest.py" = ["F401"]
"*_smoke.py" = ["F401"]
"routes/*.py" = ["B008"]
"services/*.py" = ["B008"]
```

**实测硬结论（本模块设计据此定型）**：

1. ⚠️ **全仓 `ruff check .` = exit 1，共 1747 处告警**：services 782 / 根目录临时脚本 655 / routes 255 / repositories 36 / core 12 / scripts 6 / deploy 1。CI 门禁在本仓当前是红的，与本学习回路毫无关系。
   ⇒ **门禁默认作用域 = `module`**（只判自有文件），`BUGFIX_GATE_SCOPE=repo` 可收回全仓。若拿全仓当阻塞门禁，`publish()` 将永久 `gate_failed`，回路一条规则都发不出去，**铁规则①反而退化成「永远不正确」**。全仓健康度归 CI 治理。
2. ⚠️ **`select` 不含 `S`（bandit 规则集）** ⇒ 本仓静态门禁**不拦任何安全问题**，`ruff check` 全绿 ≠ 代码安全。这是 `security-hard-coded.md` 存在的根本理由（§6.3）。
3. ⚠️ **`select` 不含 `PLW` / `E402` / `SLF`**，但含 `RUF100`（unused-noqa）⇒ 任何 `# noqa: Sxxx` / `# noqa: PLWxxxx` / `# noqa: E402` 都会被判为多余 noqa 而挂门禁（前两者已实证）。私有成员访问（如测试里的 `memory._row_of`）**不会**被判。
4. `B905` 在 `B` 集合内 ⇒ 任何 `zip()` 必须带 `strict=`。
5. `per-file-ignores` 的 `B008` 豁免**只覆盖 `routes/*.py` 与 `services/*.py`，不覆盖 `test_*.py`**。
6. `E501` 行长 ≤ 120，**CJK 字符按宽度 2 计**，中文注释行要格外短。

### 1.4 现状能力矩阵与四大缺口

| 能力维度 | 改造前 | 改造后（P0+P1 已落地） |
|---|---|---|
| AI 生成快照留存 | ❌ 无 | ✅ `log_ai_generation` 入库 |
| 显性拒绝捕获 | ❌ 无（只有对话文本，不可检索） | ✅ `report_rejection` |
| **隐性人工修正识别** | ❌ **完全缺失（最大缺口）** | ✅ post-commit 对比快照与 Diff |
| 错误经验可检索 | ⚠️ `agent75_pitfall_service` 有教训库但面向业务坑，非代码规则 | ✅ 向量召回 `recall()` |
| 规则去重/冲突/剪枝 | ❌ 无 | ✅ `arbitrate()` 四步流水线 |
| 规则注入 system prompt | ❌ 无 | ✅ `.trae/rules/auto-learned.md` |
| 「正确」的机器裁决 | ⚠️ 只有 CI，事后且全仓红 | ✅ `gate_check()` 发布前阻塞 |
| 回滚 | ⚠️ 只有 git；`.trae/` 被 gitignore ⇒ **规则文件 git 无法回滚** | ✅ `_backup_current` / `restore` 自备还原点 |
| 准确率与错误记忆清单 | ❌ 无 | ✅ `accuracy()` 12 键 |

**四大缺口（改造前的根因）**：

1. **无信号采集**：人工修正是免费的高质量标注，但从未被捕获，等于把 RLHF 数据丢在地上。
2. **无验收标准**：「AI 说改好了」与「真的改好了」之间没有机器裁决，规则库一旦被污染就永久污染。
3. **无还原点**：规则文件在 gitignore 目录下，写坏了连 `git checkout` 都救不回来。
4. **无追责**：出错之后查不到「是哪条学来的规则害的」，进化没有方向。

---

## 2. 目标架构（To-Be）

### 2.1 定位重述

> 本模块不是「代码检查工具」，而是**一条把人工修正转化为可验收规则的闭环流水线**。
> 检查工具只回答「现在有没有错」；本模块回答「上次为什么错、这次别再错、错了怎么退回去、退回去之后准确率是多少」。

四问四答对应四条铁规则级设计：

| 问题 | 回答者 | 输出 |
|---|---|---|
| 上次为什么错？ | `bugfix_capture_service` + 提炼 | `pending_learnings` → `rules` 表 |
| 这次别再错 | `bugfix_memory_service.recall()` + `.trae/rules/auto-learned.md` | system prompt 注入 |
| 错了怎么退回去 | `bugfix_rules_service.rollback()` | 还原备份 + 规则打回候选区 |
| 退回去之后准确率多少 | `bugfix_rules_service.accuracy()` | 正确率 + 错误记忆清单 |

### 2.2 分层架构与蓝本对照

```
┌─ ① Trae CN 宿主层 ────────────────────────────────────────────┐
│ .trae\rules\security-hard-coded.md   人工底线（回路只读）      │
│ .trae\rules\auto-learned.md          已晋升规则（回路可写）    │
│ .trae\rules\candidate-rules.md       候选区（回路可写，禁执行）│
│ .trae\hooks.json + load_self_rules.py  SessionStart 注入        │
└──────────────────────▲────────────────────────────────────────┘
                       │ 热加载 / Hook 注入
┌─ ② 捕获层（本模块 P0）┴───────────────────────────────────────┐
│ log_ai_generation  AI 生成快照入库                             │
│ report_rejection   显性拒绝                                    │
│ .git\hooks\post-commit → 快照 vs 提交 Diff ⇒ 隐性人工修正      │
│ pending_learnings  任务池                                      │
└──────────────────────▲────────────────────────────────────────┘
                       │ run_once 轮询
┌─ ③ 提炼层（本模块 P0）┴───────────────────────────────────────┐
│ 结构化 Prompt → LLM Diff 归因 → 严格 JSON 规则                 │
│ 粒度校验：global / file / business（后两者不进全局规则库）     │
│ 零 key 环境：走白名单模板短路，不调 LLM                        │
└──────────────────────▲────────────────────────────────────────┘
                       │ put_rule（入库即去重）
┌─ ④ 规则库与仲裁层（本模块 P1）┴───────────────────────────────┐
│ arbitrate(): dedup → cycle → conflict → prune 四步流水线        │
│ promote_candidates(): 命中≥2 且 conf≥0.60 且 scope==global      │
│ gate_check(): ruff 机器裁决（fail-closed）                      │
│ publish(): 门禁 → 备份 → 写两个 md → 入批次 → 台账             │
│ rollback(): 还原备份 + demote + 批次 rolled_back                │
│ accuracy(): 正确率 + 错误记忆清单                               │
└──────────────────────▲────────────────────────────────────────┘
                       │ 10 个 GET
┌─ ⑤ 观测层 ────────────┴───────────────────────────────────────┐
│ routes/bugfix_routes.py → main.py 装配                          │
│ /api/bugfix/{status,accuracy,rules,batches,ledger,              │
│              arbiter-log,files,pending,recall,embedding}        │
└────────────────────────────────────────────────────────────────┘
```

蓝本组件 → 本模块实现对照：

| 蓝本组件 | 本模块实现 | 语义变化 |
|---|---|---|
| `FaissDeduper` | `dedup_by_vector()` + `core/vectordb` + `schema.cosine` | 索引 → 暴力比对；**新增 `is_synthetic` 分区铁律** |
| `ConflictDetector` | `detect_conflicts()` / `condition_overlap()` / `action_oppose()` | 无（Jaccard on keys、对立对、高 priority 胜、中文 `resolve_suggest` 全同口径） |
| `CycleDetector`（networkx） | `detect_cycles()`（DFS 三色标记） | 依赖换实现，**只检测不删**同口径 |
| `AutoPruner` | `prune_low_priority()` / `prune_conflict_rules()` | 无（平手剪 `rule_b`） |
| `RuleArbiter` | `arbitrate()` | 无（四步顺序、每步中文日志入 `arbiter_log`） |
| `arbiter_store.db` | `.trae\shadow-learn.db` | 表结构本地化，审计/回溯坏批次用途不变 |
| 安全硬规则只读 | `WRITABLE_RULES` 白名单 + `verify_isolation()` sha256 | **强化**：新增 out-of-band 基线锚点（§6.2） |

### 2.3 端到端时序

```
用户让 AI 改代码
  → log_ai_generation(file, ai_content, task)        [快照入库]
  → 用户手工改掉一部分 → git commit
  → post-commit hook: 取快照 vs 提交内容 → Diff 非空 ⇒ 隐性修正
  → insert pending_learnings(status='pending')
  → run_once(): 取 pending → 提炼（LLM 或白名单短路）→ JSON 规则
  → put_rule(): 向量去重 → 入库 status='candidate'
  → 后续会话 recall() 命中该规则 → bump_hit()
  → hit_count ≥ 2 且 confidence ≥ 0.60 且 scope='global'
  → promote_candidates(): candidate → promoted
  → publish(): gate_check() ── 不过 ─→ 批次 blocked + 台账 incorrect + 不落盘【铁规则①】
                    │过
                    ↓
             _backup_current()【铁规则②前置】→ 写 auto-learned.md + candidate-rules.md
                    → insert_batch(status='published') → ledger('publish','correct')
  → 若上线后发现学错了：rollback() → restore(backup) + demote(rule_ids)
                    → set_batch_status('rolled_back') → ledger('rollback','incorrect')
  → accuracy(): 分母只含 correct+incorrect，unknown 不计入【铁规则③】
```

### 2.4 与现有防线的耦合点（最小侵入改造）

| 耦合点 | 改造方式 | 侵入度 |
|---|---|---|
| `main.py` | 新增一行 `register_bugfix_routes(app)` | 极低（装配期建表，幂等） |
| `.git/hooks/post-commit` | 新增独立钩子文件，**不动已启用的 pre-commit** | 低（本地钩子，不入库） |
| `.trae/rules/` | 新建目录 + 三个 md | 低（`.trae/` 已 gitignore） |
| `core/vectordb` | 只 import `schema.cosine`，**不改一行** | 零 |
| `ruff.toml` / `pytest.ini` | **不改**，只作为外部裁决器调用 | 零 |
| CI | **不改**。全仓 1747 处告警归 CI 治理，不阻塞本模块 | 零 |

### 2.5 目录与文件布局

```
d:\网站架构设计\                              ← store.home() 默认解析（parents[3]）
├── .trae\
│   ├── shadow-learn.db                       ← SQLite 台账（gitignore）
│   ├── rules\
│   │   ├── security-hard-coded.md            ← 人工底线，4916 B，只读
│   │   ├── auto-learned.md                   ← 回路产出（首轮发布前不存在）
│   │   └── candidate-rules.md                ← 回路产出
│   ├── rules-backup\{batch_id}__auto-learned.md   ← 回滚还原点
│   ├── hooks.json                            ← 方案A（待启用，见 §5.1）
│   └── load_self_rules.py                    ← 方案A（待启用）
└── zhuxiang-jiu\backend\
    ├── services\bugfix_embed_service.py      ← 零 key 向量层
    ├── services\bugfix_store_service.py      ← SQLite 台账 + ledger
    ├── services\bugfix_capture_service.py    ← 快照/拒绝/Diff/提炼/晋升阈值
    ├── services\bugfix_memory_service.py     ← 错误记忆库 + 去重 + 召回
    ├── services\bugfix_rules_service.py      ← 仲裁/发布/回滚/门禁/准确率
    ├── routes\bugfix_routes.py               ← 10 个 GET
    ├── test_bugfix_agent_p0.py               ← 24 个测试
    └── test_bugfix_agent_p1.py               ← 40 个测试
```

> ⚠️ **本仓没有 `tests/` 目录**，约 540 个测试全部平铺在 `backend/test_*.py`。`GATE_MODULE_GLOBS` 若写成 `"tests/test_bugfix*.py"` 会永远 glob 落空 —— 门禁扫不到测试文件，铁规则①对测试就形同虚设。这是实测踩出来的坑，已在代码注释里钉死。

---

## 3. 五大核心模块详细设计

### 3.1 `bugfix_embed_service` — 零 key 向量层

**职责**：把规则文本变成 1024 维向量，且**在没有 api_key、没有本地权重的环境里也必须能跑**。

**双后端策略**：

| 后端 | 触发条件 | 向量来源 | `emb_backend` 标签 |
|---|---|---|---|
| 真模型 | `BUGFIX_EMBED_MODEL` 指向本地 bge-m3 权重目录且目录存在 | FlagEmbedding 推理 | 模型名 |
| **hash 降级** | 默认（无权重） | md5 确定性散列展开为 1024 维 | `hash-md5-1024` |

**实测 `status().vector` 输出（真实环境，2026-11-04）**：

```json
{ "degraded": true, "configured_model_dir": "", "model_dir_exists": false,
  "model_loaded": false,
  "warning": "向量后端已降级为确定性散列(hash-md5-1024): 语义去重仅在同 backend 内有效,
              且召回质量低于 bge-m3。设置 BUGFIX_EMBED_MODEL 指向本地 bge-m3 权重目录可恢复。" }
```

**设计要点**：

1. **降级必须自曝**，不能静默。`degraded=true` + 中文 warning 直接进观测面，运维一眼看到「现在的去重是散列级不是语义级」。
2. **散列是确定性的**：同一文本永远得同一向量 ⇒ 完全同文的重复仍能去掉，且测试可复现（`test_bugfix_agent_p1.py` 全靠它造「库里躺着两条同义规则」的前置状态）。
3. **`is_synthetic` 分区铁律**：hash 兜底向量与真模型向量**不在同一语义空间**，跨分区比对会产生伪去重（静默删掉好规则）。因此 `dedup_by_vector()` 只在 `is_synthetic` 相同的分区内比 cosine，`memory.put_rule()` 入库去重同口径。
4. **md5 在此属显式豁免**：`security-hard-coded.md` 禁止项 6 禁的是「用弱哈希做安全用途」；这里 md5 做**向量散列**，非安全用途，已在硬规则文件里点名豁免，避免规则自相矛盾。

### 3.2 `bugfix_store_service` — SQLite 台账

**职责**：一切状态与裁决的单一真相源。库文件 `.trae\shadow-learn.db`。

**路径解析**：`home()` = `Path(__file__).resolve().parents[3]`（实测层级：`parents[0]`=services、`[1]`=backend、`[2]`=zhuxiang-jiu、`[3]`=网站架构设计），可被 `BUGFIX_HOME` 覆盖。**`home()` 与 `memory._default_uri()` 均在调用期读 env**，`rs` 无路径级缓存 ⇒ 测试用 `monkeypatch.setenv` 即可硬隔离，无需重载模块；唯一需要重置的是 `memory._store` 模块级单例（`memory.reset()`）。

**核心表**：

| 表 | 用途 | 关键字段 |
|---|---|---|
| `rules` | 规则主档 | `rule_id` / `category` / `rule_statement` / `trigger_scenario` / `bad_practice` / `good_practice` / `confidence` / `priority` / `action` / `condition`(JSON) / `depends_on`(JSON) / `status` / `hit_count` / `last_hit_at` / `is_synthetic` / `emb_backend` / `source_file` / `source_type` |
| `pending_learnings` | 提炼任务池 | `status` ∈ pending/done/invalid/fail |
| `publish_batches` | 发布批次 | `batch_id` / `rule_count` / `checksum` / **`backup_path`** / `status` / `gate_ok` / `note` |
| `accuracy_ledger` | 全量裁决留痕 | `event` / `verdict` / `rule_id` / `batch_id` / `scope` / `detail` |
| `arbiter_log` | 仲裁四步中文日志 | `batch_id` / `step` / 消息 |

**状态常量**：`STATUS_CANDIDATE` / `STATUS_PROMOTED` / `STATUS_PRUNED` / `STATUS_ROLLED_BACK`。

**两条不可让的设计约束**：

1. **`upsert_rule` 的 `ON CONFLICT` 刻意不更新 `hit_count` / `last_hit_at`**。命中数是**观测到的事实**，不是可以随手覆写的配置项 —— 否则「连续两次命中才晋升」可以被一次 upsert 伪造。命中只能走 `bump_hit(rule_id)`。
2. **SQL 一律占位符 + 参数绑定**，`f-string` 里只允许出现占位符个数（正例 `demote()`）。这既遵守 `security-hard-coded.md` 禁止项 5，也躲开 ruff 的 `UP031/UP032`（禁 `%` 与 `.format()`）。

### 3.3 `bugfix_capture_service` — 信号捕获与提炼

**职责**：把「人工修正」这个动作变成结构化规则。

**三种信号源，价值递减**：

| 信号 | 采集方式 | 价值 | 说明 |
|---|---|---|---|
| **隐性人工修正** | post-commit 对比 AI 快照与提交 Diff | ⭐⭐⭐ 最高 | 用户懒得解释但手上已经改了，这是最真实的偏好标注 |
| **显性拒绝** | `report_rejection` | ⭐⭐ | 带自然语言理由，但样本稀疏 |
| **AI 生成快照** | `log_ai_generation` | ⭐ 基线 | 单独无价值，是前两者的比对基准 |

**提炼的粒度校验（蓝本风险②的落地）**：LLM 产出的每条规则必须自报 `scope`：

- `global` —【全局项目规范】⇒ 有资格晋升进 `auto-learned.md`
- `file` —【单文件临时逻辑】⇒ **只存库供 RAG 召回，永不晋升**
- `business` —【业务特例】⇒ 同上

`promote_candidates()` 卡 `scope == 'global'` 的理由（代码 docstring 原文）：后两者一旦写进 `auto-learned.md` 就会全局注入，**等于拿一次性 hack 污染所有会话**。

**晋升阈值常量**（`status().thresholds` 实测值）：

| 阈值 | 值 | 出处 |
|---|---|---|
| `promote_min_hits` | 2 | 蓝本风险①「连续 2 次命中才晋升」 |
| `promote_min_confidence` | 0.60 | 蓝本置信度分档 |
| `dedup_min_score` | 0.92 | 语义近重复判定 |
| `recall_min_score` | 0.55 | 召回下限 |
| `condition_overlap` | 0.7 | 冲突判定的 Jaccard 门槛 |
| `min_priority` | 3 | 天然滤掉 Style(priority=2) 噪声，实现分层加载 |
| `prune_stale_days` | 90 | 蓝本 90 天剪枝 |

**零 key 环境的降级**：提炼需要 LLM，但本仓裁定「零第三方 api_key」。因此提炼层带**白名单短路**：命中已知模式（如 `eval` → `ast.literal_eval`）直接产出模板规则，不调 LLM；未命中则任务留在 `pending_learnings` 等人工或等 LLM 可用。这与 §4.4 的 fail-closed 一致：**没有 LLM 不等于可以瞎猜规则**。

### 3.4 `bugfix_memory_service` — 错误记忆库

**职责**：规则的向量索引与召回，复用 `core/vectordb`。

| API | 语义 |
|---|---|
| `put_rule(rec, vec)` | 入库即去重（cosine ≥ `DEDUP_MIN_SCORE` 且同 `is_synthetic` 分区 ⇒ 合并到既有规则，累加权重） |
| `recall(text, k)` | 按相似度召回，低于 `RECALL_MIN_SCORE` 不返回 |
| `vector_store()` | 后端由 `BUGFIX_VECTOR_BACKEND` 决定（测试用 `memory`） |
| `quality_of(confidence, hit_count)` | 规则质量分，参与去重时「留谁」的排序 |
| `_row_of(rec, vec, quality)` | 组装向量行（测试直写用，绕开 `put_rule` 的合并） |
| `reset()` | 清模块级单例 `_store`（测试隔离唯一必需的重置） |

**为什么入库已去重、发布口还要再扫一遍**（`dedup_by_vector` docstring 原文要旨）：阈值调过、或历史数据跨 embedding 后端混存时，库里可能已经躺着语义重复的两条。**发布是直接注入 system prompt 的动作，重复规则会白烧 Token（蓝本风险④）**，所以发布口再拦一次。

### 3.5 `bugfix_rules_service` — 仲裁 / 晋升 / 门禁 / 发布 / 回滚 / 准确率

这是三条铁规则的**唯一执行者**，也是本模块最重的一层。

#### 3.5.1 冲突仲裁原语

```python
condition_overlap(a, b)   # Jaccard(condition.keys())，双空 → 1.0
action_oppose(a, b)       # frozenset({a.lower(), b.lower()}) in OPPOSE_PAIRS
OPPOSE_PAIRS = {allow↔deny, enable↔disable, pass↔block}
```

> **只比键集合不比值**：值是文件路径/语言等每次都可能变的东西，拿值比会让同一类冲突永远检测不出来。

实测口径（`test_condition_overlap_is_jaccard_on_keys_not_values`）：
`{scope,category}` vs `{scope,category}` = 1.0；`{scope}` vs `{scope,category}` = 0.5；`{}` vs `{}` = 1.0；`{scope}` vs `{category}` = 0.0（< 0.7 ⇒ 不判冲突）。

`detect_conflicts()` 每项 6 键：`rule_a / rule_b / conflict_type='action_oppose' / score / winner / resolve_suggest`；胜者 = `pa >= pb ? ra : rb`。

> ⚠️ **级联冲突必须一次全查出来**：若 A(deny,9)、B(allow,4)、C(deny,2) 三条共存，B 与 A、B 与 C 各构成一对对立 ⇒ **两对**而不是一对。顺序由 `list_rules` 的 priority DESC 决定，`rule_a` 恒为列表里靠前那条。只报第一对会漏掉剪枝目标。

#### 3.5.2 环路检测（DFS 三色标记替代 networkx）

白 0 / 灰 1 / 黑 2；灰→灰即成环，用 `frozenset(cycle)` 去重同一环的多个起点。

**只检测不删**（与蓝本 `CycleDetector` 同口径）：环路意味着规则互相依赖无法定序，属于**提炼器产出的脏数据**，交人工裁决而不是自动删规则 —— **删错规则的代价比留着更高**。指向库外 `rule_id` 的悬空依赖直接忽略（不构成环）。

#### 3.5.3 仲裁流水线 `arbitrate()`

```
dedup_by_vector → detect_cycles → detect_conflicts + prune_conflict_rules → prune_low_priority
```

每步 `store.log_arbiter(batch_id, step, 中文消息)`，`batch_id = f"arb-{uuid4().hex[:12]}"`。
返回 **10 键**：`success / batch_id / input_count / ok_rules / pruned_rules / dedup_removed / conflict_list / cycle_rules / log(4 条中文) / _kept_detail`。
`pruned = sorted({*dedup_removed, *conflict_pruned, *low_pruned})`，非空才 `set_status(pruned, PRUNED)`。

#### 3.5.4 门禁 `gate_check()` — 铁规则①的机器裁决

返回体固定 **7 键**：`ok / skipped / verdict / scope / targets / checks / note`。

**fail-closed 三档**：

| 情形 | 结果 |
|---|---|
| 工具缺失（ruff 不可执行） | `ok=False`（**无法验证就不算正确**），除非 `BUGFIX_GATE_SKIP=on` |
| 执行异常 | `ok=False` + 异常入 `note` |
| `BUGFIX_GATE_SKIP=on` | `ok=True` 但 `verdict='unknown'`（**绝不谎报 correct**） |

**作用域**：

```python
GATE_MODULE_GLOBS = ("services/bugfix_*.py", "routes/bugfix_routes.py", "test_bugfix*.py")
```

`scope='module'`（默认）展开为具体文件列表；**glob 落空时回落 `["."]`** —— 找不到自己的文件本身就是不正确，仍是 fail-closed。`scope='repo'` ⇒ `targets=["."]`。

**pytest 默认关**（`BUGFIX_GATE_PYTEST` 开）：backend 根平铺约 540 个 `test_*.py`，内联跑会把发布拖成小时级。

> **门禁必须真跑**：`test_bugfix_agent_p1.py` 里有两个测试会真起 ruff subprocess（module 作用域 + repo 作用域各一次）。这是刻意的 —— **门禁不真跑一次，铁规则①就退化成文档里的一句口号**。

#### 3.5.5 发布 `publish()` — 顺序即正确性

```
① arbitrate()            四步流水线
② promote_candidates()   候选晋升
③ 渲染 auto-learned.md 内容 + candidate-rules.md 内容（含 CANDIDATE_NOTE 横幅）
④ 门禁裁决归一化 → gate 7 键
⑤ store.ledger('gate', gate.verdict, scope=..., batch_id=..., detail=note[:500])
⑥ 若 not gate.ok:
      insert_batch(status='blocked', gate_ok=0) + logger.error + return {success:False, reason:'gate_failed'}
      ⇒ 文件一个字节都不落盘【铁规则①】
⑦ 若 dry_run: return（不建批次，但 ⑤ 的 gate 台账已写 ⇒ 诚实留痕）
⑧ backup_path = _backup_current(batch_id)   ← 必须在写之前【铁规则②前置】
⑨ write_rules_file(auto-learned) + write_rules_file(candidate)
      OSError ⇒ ledger('publish','incorrect') + restore(backup) + return rolled_back:True
⑩ insert_batch(status='published', gate_ok=1, backup_path=...) + ledger('publish','correct')
```

**门禁结果四种入参形态**（供 CI 或人工接管）：

| `run_gate` | 归一化结果 |
|---|---|
| `None` | 自动跑 `gate_check()` |
| `dict` | 外部裁决：`scope` 默认 `"external"`，`verdict` 由 `ok` 推导 |
| `True` | `{ok:True, verdict:'correct', scope:'caller'}` |
| `False` | `{ok:False, skipped:True, verdict:'unknown', scope:'caller'}` |

> **`scope` 必须入台账**：铁规则③要求事后能查出「这次门禁到底判了什么范围」，否则 `correct` 与「作用域配歪了扫到空集」在账上长得一样。

**渲染排序**：`sorted(rules, key=(-priority, rule_id))` ⇒ 分层加载时高价值规则先进 Token 预算（蓝本风险④）。

**首轮发布的备份语义**：`_backup_current` 在源文件不存在时**写一个真实存在的空文件占位**，保证回滚路径恒定存在。因此首轮回滚 `restored is True` 且 `auto-learned.md` 被还原成 `""` —— 这是正确行为，不是 bug。

#### 3.5.6 回滚 `rollback()` — 铁规则②

返回 **7 键**：`success / batch_id / restored / backup_path / demoted / rule_ids / note`；
无已发布批次时返回 **3 键**：`{success:False, reason:'no_published_batch', batch_id}`。

四个动作缺一不可：`restore(backup_path)` + `demote(rule_ids)`（promoted → candidate，**保留规则本身不删，留审计证据**）+ `set_batch_status('rolled_back')` + `ledger('rollback','incorrect', detail=f"{note[:300]}|restored=..|demoted=..")`。

#### 3.5.7 准确率 `accuracy()` — 铁规则③

返回 **12 键**：`success / correct / incorrect / unknown / judged / accuracy / by_event / wrong_rule_ids / wrong_memories / wrong_events / gate_history / note`（Grep `def accuracy` 逐键清点复核，源码与实测一致）。

- **`note` 逐字**：`"分母只含已裁决条目(correct+incorrect), unknown 不计入"`。把 `unknown` 计入分母会让「跳过门禁」拉低准确率，逼运维去开 `BUGFIX_GATE_SKIP` 造假 —— 分母口径必须诚实。
- `accuracy` = `round(correct/judged, 4)`，`judged == 0` 时为 `None`（不是 0.0，**没数据不等于全错**）。
- `wrong_memories` 每项 6 键：`rule_id / status`（规则已删则 `"missing"`）`/ category / confidence / rule_statement[:200] / events`。
- `gate_history` 取 `event='gate'` 最近 20 条。

> **「记忆错误进化」的可操作定义**：出错之后能**指名道姓**查出是哪条学来的规则害的（`wrong_rule_ids`），把它打回候选区，然后准确率数字会变。查不出名字，进化就无从下手。

#### 3.5.8 只读隔离

| API | 行为 |
|---|---|
| `rules_path(name)` | `name` 不在 `(auto-learned, candidate-rules, security-hard-coded)` ⇒ `ValueError`（**防路径穿越**） |
| `write_rules_file(name, content)` | `name` 不在 `WRITABLE_RULES`（只含前两个）⇒ `PermissionError` |
| `files_status()` | 每文件 5 键 `exists / size / mtime / sha256 / writable_by_agent` |
| `verify_isolation()` | 6 键，与最近基线比对；`note` ∈ {基线未登记, 一致, 被篡改} |
| `record_hard_rules_baseline(note)` | 人工确认后调用，写 `ledger('hard_rules_baseline','unknown', detail=sha256)` |

`rules_path` 白名单**大小写敏感**：`"SECURITY-HARD-CODED.MD"` 同样 `ValueError`（已被 `test_rules_path_rejects_unknown_names_and_traversal` 钉死，该测试四个入参 `../../evil.md` / `auto-learned.md.bak` / `""` / 大写变体全部拒绝）。

### 3.6 `bugfix_routes` — 观测面（10 个 GET，零写入端点）

| 端点 | 用途 |
|---|---|
| `GET /api/bugfix/status` | 学习回路总览（9 键） |
| `GET /api/bugfix/accuracy?limit_wrong=` | 准确率 + 错误记忆清单 |
| `GET /api/bugfix/rules?status=` | 规则库（candidate/promoted/pruned/rolled_back，空=全部） |
| `GET /api/bugfix/batches?limit=` | 发布批次（新→旧） |
| `GET /api/bugfix/ledger?event=` | 全量裁决台账 |
| `GET /api/bugfix/arbiter-log?batch_id=` | 仲裁四步日志 |
| `GET /api/bugfix/files` | 三件套落盘现状 + 篡改检测 |
| `GET /api/bugfix/pending?status=` | 提炼任务池 |
| `GET /api/bugfix/recall?text=` | 向量召回自检 |
| `GET /api/bugfix/embedding` | 向量后端自检（真模型 or hash 降级） |

**三条范式约束**：

1. **端点必须用同步 `def`**：服务层是 sqlite3 短连接 + subprocess 的同步实现，`async def` 会把阻塞压在事件循环上。
2. **全 GET、零写入端点**：由 `test_routes_expose_no_decision_endpoints` 钉死，**不得新增写端点**（`security-hard-coded.md` 强制项 2）。发布/回滚是运维动作，走 Python API 或脚本，不暴露 HTTP 决策面。
3. **端点函数不可直调测试**：`Query(...)` 默认对象不会被解析，直调会抛 `sqlite3.ProgrammingError: type 'Query' is not supported`。必须用 `fastapi.testclient.TestClient` 走真实 HTTP；测试里用**全新空 `FastAPI()` + `register_bugfix_routes(app)`**，不 import `main`（太重，会拉起整个后端依赖图）。

`register_bugfix_routes(app)` 在**装配期建表**而不是每个请求里建：幂等且只做一次，避免首个 GET 因并发建表抖动。

---

## 4. Prompt 工程化与输出契约

### 4.1 System Message 结构（提炼用，不是会话用）

本节说的是**提炼层**（把一次人工修正变成一条规则）的 Prompt，与会话期的规则注入（§5）是两件事，不要混。

```
你是本项目的「规则提炼器」。输入是一次被人工修正过的代码 Diff。
你的唯一任务：判断这次修正是否值得沉淀成一条**可复用的全局规则**。

硬约束：
1. 只输出 JSON，不要解释、不要 markdown 代码围栏。
2. 无法从 Diff 中确定归因时，输出 {"skip": true, "reason": "..."}，
   绝不猜测、绝不编造规则。
3. 规则必须描述「做法」，不得描述「本次业务内容」——
   凡规则里出现具体产品名、具体表名、具体接口路径，一律判为业务特例，输出 skip。
4. 不得输出与既有规则语义重复的条目（下面会给你已召回的相似规则）。
```

四条硬约束的来源：①② 对应蓝本风险「提炼 LLM 不稳定」；③ 对应蓝本风险②「必须区分【全局项目规范】/【单文件临时逻辑】/【业务特例】，特例只存 RAG 不进全局规则库」；④ 对应向量去重的前置过滤——**在 Prompt 里先去一次重，比事后靠 cosine 兜底便宜得多**。

### 4.2 严格 JSON 输出契约

单条规则的 10 个字段（与 `rules` 表列一一对应，缺字段即判解析失败并丢弃，不做「补默认值」的宽容处理）：

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `rule_id` | str | 前缀 `bf-` | 提炼层生成，冲突仲裁按 id 排序稳定输出 |
| `category` | str | 枚举 | `Security` / `Bug` / `Performance` / `Style` / `Convention` |
| `rule_statement` | str | 非空 | 一句话祈使句，**这是唯一会被向量化的文本** |
| `trigger_scenario` | str | 非空 | 什么情况下该想起这条规则（用于 RAG 召回与人工审阅） |
| `bad_practice` | str | 非空 | 反例代码片段 |
| `good_practice` | str | 非空 | 正例代码片段 |
| `confidence` | float | 0.0-1.0 | 晋升阈值 ≥ 0.60 |
| `priority` | int | 1-5 | **`Style` 固定给 2**，被 `MIN_PRIORITY=3` 天然滤出主文件 |
| `action` | str | 对立对之一 | `allow`/`deny`、`enable`/`disable`、`pass`/`block` |
| `condition` | object | 键集合参与 Jaccard | 冲突检测**只比键不比值**（实测口径，§3.5.1） |

> **为什么 `category=Style` 固定 priority=2**：蓝本风险④「规则膨胀导致 Token 开销」要求分层加载。把风格类规则压在 `MIN_PRIORITY=3` 门槛之下，等于用**一个数字**同时实现了「不进 `auto-learned.md`、不参与冲突剪枝、只留在库里供 RAG 召回」三件事。这比引入独立的「加载层级」字段更省，也更难被写错。

### 4.3 动态插槽与 Few-Shot 召回

Prompt 里两个动态插槽：

| 插槽 | 内容来源 | 目的 |
|---|---|---|
| `{{RECALLED_RULES}}` | `memory.recall(diff_text, min_score=0.55)` Top-K | 让提炼器看见「已经学过的相似规则」，从源头减少重复产出 |
| `{{DIFF_CONTEXT}}` | AI 快照 + 人工提交 Diff + 文件路径 | 归因素材 |

`RECALL_MIN_SCORE = 0.55` 比 `DEDUP_MIN_SCORE = 0.92` 低得多，这是刻意的：**召回要宽（宁可多给几条让 LLM 自己判断是不是同一件事），去重要严（0.92 以上才敢合并，误合并会静默删掉好规则）**。两个阈值不可互换。

### 4.4 白名单短路层（零 key 环境的降级路径）

本仓当前无可用 api_key（用户裁定：全自建、零第三方 api_key）。提炼层因此有一条**不调 LLM 的短路路径**：

```
Diff 命中白名单模板（如：新增 try/except 包裹、eval→ast.literal_eval、
shell=True→参数列表、字符串拼 SQL→参数绑定、math.random→secrets）
    ⇒ 直接产出对应规则，confidence 给固定档位，scope=global
未命中 ⇒ 写入 pending_learnings 并保持 status='pending'，等待有 key 的环境批量提炼
```

短路层的价值不在于覆盖率（很低），而在于**它让整条回路在零 key 环境下依然能端到端跑通并被测试验证**——`security-hard-coded.md` 的 10 条禁止项恰好就是这张白名单的内容来源，人工底线与自动提炼在这里合流。

### 4.5 粒度校验：三级 scope 与晋升闸门

蓝本风险②的落地形态，是 `rules.scope` 的三值枚举，并**只有 `global` 能晋升**：

| scope | 含义 | 能否进 `auto-learned.md` | 处置 |
|---|---|---|---|
| `global` | 全局项目规范 | ✅ | 参与晋升/去重/仲裁/剪枝 |
| `file` | 单文件临时逻辑 | ❌ | 留库供 RAG 召回 |
| `business` | 业务特例 | ❌ | 留库供 RAG 召回 |

`promote_candidates()` 的 `blocked` 项会带 `{"rule_id", "reason": "scope=file"}` 入台账，**被拦下来的原因必须可查**，否则「为什么这条规则一直没生效」会变成又一个无人能答的问题。

> **已知限制**：晋升要求「命中 ≥ 2 次」，但 `hit_count` 是**累计**命中而非严格「连续」命中。规则被采纳后不再产生反例，累计近似连续；若要严格连续需再引入 miss 计数，当前不做（登记入 §12）。

---

## 5. 规则注入：Trae Hook 与候选区隔离

### 5.1 方案A：`SessionStart` Hook（蓝本推荐）

蓝本 L2013-2060 原文，项目根新建 `.trae/hooks.json`：

```json
[
  {
    "event": "SessionStart",
    "run": "python .trae/load_self_rules.py",
    "out_env": "AGENT_RULES"
  }
]
```

`.trae/load_self_rules.py`：

```python
#!/usr/bin/env python3
import os
from pathlib import Path

# 规则文件路径，和adapter_distill保持一致
RULE_PATH = Path("./.trae/rules/auto-learned.md")

def load_rules() -> str:
    if not RULE_PATH.exists():
        return "【自学习规则】暂无学习到的规则。"
    content = RULE_PATH.read_text(encoding="utf-8").strip()
    prompt = f"""
===== 自学习约束规则（动态加载）=====
{content}
===== 遵守要求 =====
你必须优先遵循下面所有规则；所有代码输出、方案、评审都不能违反本批次规则。
规则会持续自动更新，以当前文件内容为准。
"""
    return prompt

if __name__ == "__main__":
    rule_text = load_rules()
    # 写入Trae环境变量，后续system prompt模板读取 $AGENT_RULES
    env_file = os.environ.get("TRAE_ENV_FILE")
    if env_file:
        with open(env_file, "a", encoding="utf-8") as f:
            f.write(f'AGENT_RULES={rule_text}\n')
```

System Prompt 模板里直接引用变量：

```
你是专业代码Agent。
$AGENT_RULES
你的任务：xxx
```

蓝本原话（逐字）：

> ✅ **每次新开对话，自动读取最新 auto-learned.md 注入系统提示词**，规则文件更新后，下一轮会话自动生效，不需要重启Trae。

### 5.2 方案B：外部封装脚本（自定义 MCP / 独立调用 Agent）

蓝本 L2062-2085 原文：

```python
from pathlib import Path

def load_agent_self_rules() -> str:
    rule_file = Path("./.trae/rules/auto-learned.md")
    if not rule_file.exists():
        return ""
    raw = rule_file.read_text(encoding="utf-8")
    system_suffix = f"""
【动态自学习规则】
{raw}
所有代码生成、重构、方案输出必须严格遵守以上规则。
"""
    return system_suffix

# 使用示例
base_system_prompt = "你是资深工程Agent，负责代码编写和评审。"
full_system = base_system_prompt + load_agent_self_rules()
# 传给LLM的messages[0]["content"] = full_system
```

### 5.3 ⭐ 本地化关键发现：`.trae/rules/` 热加载洞（蓝本未覆盖）

**蓝本两个方案的注入源都只有 `auto-learned.md` 一个文件**，候选区不经 Hook 注入。蓝本据此认为「候选规则默认不注入 system prompt」已经满足（风险①补强措施）。

**这个结论在本机不成立。** 实测证据：用 Read 工具打开本设计文档时，工具返回体末尾自动附带了

```
Rules relevant to this file:
Rule Name: d:\网站架构设计\.trae\rules\security-hard-coded.md
（+ 该文件全文）
```

即 **Trae CN 会把 `.trae/rules/` 目录下的全部 `*.md` 当项目规则热加载并注入上下文**，与文件名无关，与 Hook 无关。推论直接命中要害：

> `candidate-rules.md` 一旦落盘，就会被宿主当项目规则执行 —— 而候选区的定义是「**尚未通过『以正确为标准』门禁**」。未证明正确的规则被当约束执行，**铁规则①当场失效**。

**修补**：候选文件头部强制自带 `CANDIDATE_NOTE` 横幅（`bugfix_rules_service.py` 常量区），并在 `publish()` 渲染时显式传入 `note=CANDIDATE_NOTE`：

```
> ⚠️ 候选区(未验收): 以下规则尚未通过「以正确为标准」门禁, 仅供人工审阅与
> RAG 召回, **禁止作为约束规则执行, 禁止注入 system prompt**。
> 晋升条件: 命中 >= 2 次 且 confidence >= 0.60 且 scope == global,
> 晋升后才会写入 auto-learned.md 生效。
```

由 `test_publish_stamps_candidate_file_with_do_not_execute_banner` 钉死（同时断言主文件**不带**候选区横幅、带 `MD_NOTE`）。

> **为什么用「横幅」而不是「换个目录放候选文件」**：把候选文件挪出 `.trae/rules/` 确实更彻底，但那样 `files_status()` 的三件套观测口径、`rules_path()` 的白名单防穿越、备份/还原的相对路径都要跟着分裂成两套根目录。**用一个文本横幅换取全部路径逻辑单根**，是更划算的取舍——代价是「横幅必须永远在」，所以它被写成常量 + 测试断言，而不是靠人记得。

### 5.4 分层加载与 Token 预算

蓝本风险④「规则膨胀导致 Token 开销」的补强是分层加载：安全必加载 / 项目规范按技术栈按需 / 低权重仅 RAG 召回。本模块的落地映射：

| 层 | 载体 | 加载时机 | Token 控制手段 |
|---|---|---|---|
| 安全底线 | `security-hard-coded.md`（4916 B） | 每会话必载（宿主热加载） | 人工控制篇幅，**不参与任何自动裁剪** |
| 已晋升规范 | `auto-learned.md` | 每会话必载 | `MIN_PRIORITY=3` 滤掉 Style；`prune_low_priority` 定期清库；渲染按 `(-priority, rule_id)` 降序 ⇒ 超预算时可从头截断而不丢高优先级 |
| 候选 / 低权重 / 业务特例 | `candidate-rules.md` + SQLite | **不注入**，仅 RAG 召回 | `recall(min_score=0.55)` 按查询按需取 Top-K |

### 5.5 规则目录约定的可配置化

蓝本 L2091-2115 要求「所有硬编码路径集中在配置区，统一改一处即可」，并给出改根目录、改文件名、按日期分归档目录的示例。本模块的对应实现：

| 蓝本要求 | 本模块落点 |
|---|---|
| 路径集中一处 | `store.home()` / `store.rules_dir()` 统一解析，`BUGFIX_HOME` 一处改向 |
| 改根目录 | `BUGFIX_HOME=/opt/learn-rules` 即可，无需改代码 |
| 改归档为按日期子目录 | `BACKUP_RELPATH = (".trae", "rules-backup")` 常量化，批次目录名已含 `batch_id`（时间戳语义） |
| 维度三处必须一致 | 不用 FAISS ⇒ 维度只在 `bugfix_embed_service` 一处生效，`status().vector` 可自检 |

> **`BUGFIX_HOME` 的双重身份**：它既是部署期的「规则目录约定」，也是测试期的**硬隔离开关**。两份测试的 `bugfix_home` fixture 全部指向 `tmp_path`，因此 64 个测试跑完，仓库真实的 `.trae/rules/` 一个字节都不会变。这是「配置集中一处」带来的额外红利。

---

## 6. 安全与合规

### 6.1 只读隔离的三重防线

`security-hard-coded.md` 是**唯一一份学习回路不得触碰的规则文件**。三重防线层层递进，任一层单独存在都不够：

| # | 防线 | 实现 | 失败形态 | 测试指认 |
|---|---|---|---|---|
| 1 | 白名单拒写 | `WRITABLE_RULES = (AUTO_LEARNED_FILE, CANDIDATE_FILE)`，`write_rules_file()` 对名单外抛 `PermissionError` | 代码 bug 或后续开发者「顺手加一个文件」 | `test_write_rules_file_refuses_security_hard_coded`、`test_files_status_marks_only_two_files_writable` |
| 2 | 路径穿越防护 | `rules_path(name)` 不在三件套内即 `ValueError` | 外部传入 `../../etc/passwd` 式名字 | `test_rules_path_rejects_unknown_names_and_traversal` |
| 3 | sha256 基线比对 | `record_hard_rules_baseline()` 登记，`verify_isolation()` 比对，漂移即 `tampered=True` | **绕过代码直接改文件**（编辑器、脚本、其他 Agent） | `test_verify_isolation_detects_tamper_against_baseline` |

> 前两层防「回路自己写坏」，第三层防「回路之外有人改」。**第三层是唯一能发现宿主/人工/其他 Agent 篡改的手段**，因为前两层对不走 Python API 的改动完全无效。

### 6.2 sha256 基线与 out-of-band 锚点（已登记实测值）

基线已于 2026-11-04 登记，实测输出：

```
2026-11-04 10:22:24 [INFO] services.bugfix_rules_service: bugfix_hard_rules_baseline
    sha256=644481d2d4698ebf note=首次登记: 人工编写安全底线
{'success': True,
 'sha256': '644481d2d4698ebf82e0e4814ba6aedfba856d396a40b0985ef1b6d0918d306a'}
{'file': 'security-hard-coded.md',
 'sha256':   '644481d2d4698ebf82e0e4814ba6aedfba856d396a40b0985ef1b6d0918d306a',
 'baseline': '644481d2d4698ebf82e0e4814ba6aedfba856d396a40b0985ef1b6d0918d306a',
 'tampered': False, 'writable_by_agent': False, 'note': '一致'}
```

⚠️ **co-location 风险与缓解**：基线存在 `.trae/shadow-learn.db`，被保护文件在 `.trae/rules/`，而 `.gitignore` 第 37 行 = `.trae/` —— **两者同在 git 不可回滚的目录下**。攻击者（或误操作）删掉整个 `.trae/` 就能同时抹掉文件与基线，`verify_isolation()` 会退化成「基线未登记」而非「被篡改」。

缓解措施：**把基线 sha256 抄进本设计文档**（本文位于被 git 跟踪的 `d:\网站架构设计\` 根目录），作为 out-of-band 锚点。任何重建场景都以本文的值为权威：

```
security-hard-coded.md 权威 sha256（v1.0 基线，2026-11-04）
644481d2d4698ebf82e0e4814ba6aedfba856d396a40b0985ef1b6d0918d306a
size = 4916 bytes，mtime = 1793758563
```

人工修订该文件后，必须重新登记（cwd = `zhuxiang-jiu/backend`）：

```powershell
python -c "from services import bugfix_rules_service as r; print(r.record_hard_rules_baseline('人工修订'))"
```

### 6.3 为什么本仓必须有这份人工底线（ruff 不拦安全问题）

`ruff.toml` 的 `select = ["E9","F","UP","B","SIM","RUF012","RUF015","RUF100"]` —— **不含 `S`（bandit 规则集）**。直接推论：

> `ruff check` 全绿 ≠ 代码安全。本仓的静态门禁**不拦任何安全问题**：`eval` 外部输入、`shell=True`、字符串拼 SQL、硬编码密钥、`pickle.load` 不可信数据、`verify=False` —— ruff 一条都不报。

在把 bandit 纳入 CI 之前，`security-hard-coded.md` 是**唯一的安全约束面**。这也解释了铁规则①的一个隐含边界：**门禁判「正确」，判的是「符合本仓既有静态规范」，不是「安全」**。安全性靠人工底线 + 冲突仲裁（`action_oppose` + 高 priority 让底线胜出）共同兜住，不能只靠 `gate_check()`。

`security-hard-coded.md` 内容摘要（全文 4916 B，10 禁止项 + 5 强制项 + 与学习回路的关系三节）：

| 分类 | 条目 |
|---|---|
| **禁止项 10 条** | ① `eval`/`exec`/`compile` 解析外部输入（用 `ast.literal_eval`）② 硬编码密钥 ③ `subprocess`/`os.system` 拼接外部输入、禁 `shell=True` ④ 反序列化不可信数据（`pickle.load`/`yaml.load` 无 SafeLoader/`marshal.load`）⑤ SQL 字符串拼接 ⑥ 弱哈希做安全用途（`md5`/`sha1`）⑦ `math.random` 生成安全随机数 ⑧ 路径穿越 ⑨ 关闭 TLS 校验与关 SQLite 外键约束绕过报错 ⑩ 异常堆栈/内部路径/SQL 返回客户端 |
| **强制项 5 条** | ① 日志脱敏（手机号/身份证/邮箱/地址/密钥）② 鉴权前置 + 观测面全 GET ③ **fail-closed** ④ **备份先于写入** ⑤ 只读资源不得被自动化改写 |
| **与回路的关系** | 本文件不参与去重/仲裁/剪枝/Token 裁剪；冲突时**本文件胜**；发现已晋升规则违规走 `rollback()`，**不要手工编辑 `auto-learned.md`** |

### 6.4 两处显式豁免（必须写清楚，否则会被误判为违规）

| 豁免 | 表面违规项 | 豁免理由 |
|---|---|---|
| `bugfix_embed_service.hash_embed` 用 **md5** | 禁止项⑥「弱哈希做安全用途」 | 此处 md5 是**向量散列**（把文本映射到确定性 1024 维），不承担任何完整性/签名/口令职责。禁的是「做安全用途」，不是「出现 md5」 |
| `gate_check()` 用 **subprocess 跑 ruff** | 禁止项③「`subprocess` 拼接外部输入」 | 命令与目标路径全部来自代码内常量（`GATE_MODULE_GLOBS`）与 `sys.executable`，**无外部输入参与拼接**，且用参数列表形式、不带 `shell=True` |

### 6.5 数据合规

| 项 | 结论 |
|---|---|
| 个人信息 | 入库内容 = 代码 Diff + 规则文本，**不含终端用户个人信息**。但 AI 快照可能截获含密钥的代码片段 ⇒ `security-hard-coded.md` 强制项①的脱敏义务同样适用于 `pending_learnings.raw_diff` |
| 数据出境 | 零 key 环境下提炼层不调用任何外部 LLM ⇒ **无出境**。若未来接入云端提炼，Diff 即出境数据，需重新评估（登记入 §11 风险 R05） |
| 算法备案 | 本模块不做面向公众的个性化推荐/生成式服务，规则库仅作用于内部开发流程 ⇒ **不触发**《生成式人工智能服务管理暂行办法》备案义务 |
| 可解释性 | 每条规则可追溯到 `pending_learnings` 原始 Diff + `arbiter_log` 决策链 + `accuracy_ledger` 裁决 ⇒ **满足「决策可回溯」** |

---

## 7. 高并发与生产部署

### 7.1 负载画像（先算清楚，再谈并发）

本模块**不是高并发在线服务**。真实负载画像：

| 维度 | 量级 | 依据 |
|---|---|---|
| 写入 QPS | < 0.01（每次 git commit 触发一次 post-commit） | 单人/小团队开发节奏 |
| 规则总量 | 百级（长期上限千级） | 晋升门槛 + 90 天剪枝双重收敛 |
| 去重计算 | O(n²) cosine，n≈百 ⇒ 万级运算，毫秒级 | **这是敢用暴力比对替代 FAISS 的量化理由** |
| 观测面读取 | 人工查看，偶发 | 10 个 GET 端点 |
| 唯一重操作 | `gate_check()` 跑 ruff/pytest subprocess | ruff 秒级；pytest 内联跑全仓会到分钟~小时级 ⇒ **默认关** |
| 钩子自身开销 | 每次提交数百 ms（**实测**，附录 B.9） | helper 一 import 就拉起整条 `services` 链，连带触发 `core.auth` 的 JWT_SECRET WARNING；真实钩子用 `>/dev/null 2>&1` 吞掉，不泄漏到终端 |

> **结论：不需要引入任何并发基础设施**（消息队列、worker 池、分布式锁全部不需要）。蓝本的 `Async Distiller Daemon` 轮询模型在本场景是**过度设计**，本模块改为「事件触发 + 手动/计划任务批处理」，见 §7.2。

### 7.2 部署形态：三种触发方式

| 方式 | 命令 | 适用 |
|---|---|---|
| **事件触发**（推荐） | `.git/hooks/post-commit` 调 `capture.capture_commit()` | 每次提交自动捕获隐性修正，零人工 |
| **手动批处理** | `python -c "from services import bugfix_rules_service as r; print(r.publish(run_gate=True))"` | 规则攒够一批后人工确认发布 |
| **计划任务** | 复用既有巡检任务 `竹香酒单端巡检`（`deploy/patrol-single.ps1`，每日 08:30）；`[2.6/4]` 段已挂只读断言 ✅ | 每日核对 F1/F4；⚠️ `arbitrate()` 是写操作，**刻意不挂巡检**（§9.5） |

⚠️ **`.git/hooks/pre-commit` 已启用（18529 B），post-commit 是新增独立钩子，不得覆盖或合并进 pre-commit**。两者职责不同：pre-commit 是提交前门禁，post-commit 是提交后信号采集。

### 7.3 环境变量全集（一处配置，零硬编码）

| 变量 | 默认 | 作用 |
|---|---|---|
| `BUGFIX_HOME` | `Path(__file__).resolve().parents[3]` = `d:\网站架构设计` | 规则根目录；**测试隔离靠它** |
| `BUGFIX_VECTOR_BACKEND` | 自动探测 | `memory` / 持久化；测试强制 `memory` |
| `BUGFIX_EMBED_MODEL` | 空 | 指向本地 bge-m3 权重目录；空则 hash 降级 |
| `BUGFIX_GATE_SCOPE` | `module` | `repo` 收回全仓（当前全仓红，慎用） |
| `BUGFIX_GATE_PYTEST` | 关 | 开则门禁内联跑 pytest（慢） |
| `BUGFIX_GATE_SKIP` | 关 | 开则跳过工具执行，但 **verdict 记 `unknown`，绝不谎报 `correct`** |

`store.home()` 与 `memory._default_uri()` 都在**调用期**读 env（不是 import 期），这是 fixture 能用 `monkeypatch.setenv` 生效的前提。唯一需要显式重置的是 `memory._store` 模块级单例 ⇒ `memory.reset()`。

### 7.4 启动顺序与依赖

蓝本要求「仲裁服务(8001) → embedding → daemon → monitor」。本模块无独立进程，顺序简化为：

```
1. store.init_db()                    建表（幂等）
2. register_bugfix_routes(app)        装配期建表 + include_router
3. verify_isolation()                 首次请求前自检基线
4. （可选）record_hard_rules_baseline()  人工修订后重新登记
```

**无 8001 端口、无 daemon 进程、无启动竞态**。这是「不新建第二套基础设施」原则在部署面的直接收益。

### 7.5 观测面 10 端点（全 GET，已上线验证）

| 端点 | 用途 |
|---|---|
| `GET /api/bugfix/status` | 一页纸总览：9 键（rules/vector/files/isolation/accuracy/wrong_rule_ids/latest_batch/pending/thresholds） |
| `GET /api/bugfix/accuracy` | **铁规则③的主观测面**：正确率 + 错误记忆清单 |
| `GET /api/bugfix/rules?status=` | 规则明细（按状态过滤） |
| `GET /api/bugfix/batches?limit=` | 发布批次与备份路径 |
| `GET /api/bugfix/ledger?event=` | 全量台账（gate/publish/rollback/promote/baseline） |
| `GET /api/bugfix/arbiter-log?batch_id=` | 仲裁四步决策链 |
| `GET /api/bugfix/files` | 三件套落盘现状（exists/size/mtime/sha256/writable） |
| `GET /api/bugfix/pending?status=` | 待提炼任务池 |
| `GET /api/bugfix/recall?text=` | RAG 召回验证（`min_score=0.55`） |
| `GET /api/bugfix/embedding` | 向量后端状态与降级警告 |

**实测 `status()` 转储（2026-11-04，作为验收基线）**：

```json
"vector": { "degraded": true, "model_loaded": false,
  "warning": "向量后端已降级为确定性散列(hash-md5-1024): 语义去重仅在同 backend 内有效,
              且召回质量低于 bge-m3。设置 BUGFIX_EMBED_MODEL 指向本地 bge-m3 权重目录可恢复。" },
"files": {
  "auto-learned.md":        {"exists": false, "size": 0, "writable_by_agent": true},
  "candidate-rules.md":     {"exists": false, "size": 0, "writable_by_agent": true},
  "security-hard-coded.md": {"exists": true, "size": 4916, "mtime": 1793758563,
    "sha256": "644481d2d4698ebf82e0e4814ba6aedfba856d396a40b0985ef1b6d0918d306a",
    "writable_by_agent": false}},
"isolation": {"tampered": false, "note": "一致"},
"accuracy": {"correct": 0, "incorrect": 0, "unknown": 1, "judged": 0, "accuracy": null},
"latest_batch": null, "pending": {"total": 0},
"thresholds": {"promote_min_hits": 2, "promote_min_confidence": 0.6,
  "dedup_min_score": 0.92, "recall_min_score": 0.55,
  "condition_overlap": 0.7, "min_priority": 3, "prune_stale_days": 90}
```

> `accuracy: null` 而不是 `0.0`：`judged == 0` 时**无定义**，谎报 0.0 会让人误以为「学到的规则全错」。这是 `test_accuracy_is_none_when_nothing_judged` 钉死的语义。
> `auto-learned.md` / `candidate-rules.md` 的 `exists: false` 是**正确状态**：这两个文件由回路生成，**不手工造**（用户裁定）。

### 7.6 部署验收矩阵

| # | 硬指标 | 验收方式 | 实测结果 |
|---|---|---|---|
| 1 | 测试全绿 | `python -m pytest test_bugfix_agent_p1.py test_bugfix_agent_p0.py -q -o log_cli=false` | ✅ **64 passed in 18.73s，exit 0**（P1=40 + P0=24） |
| 2 | 静态门禁全绿 | `ruff check services/bugfix_*.py routes/bugfix_routes.py test_bugfix_agent_p0.py test_bugfix_agent_p1.py` | ✅ **All checks passed! exit 0** |
| 3 | 三条铁规则各有测试指认 | 见 §0.4 表格与测试文件头 docstring 映射 | ✅ ①②③ 均有具名测试 |
| 4 | 门禁真跑过 ruff（不是 mock） | `test_gate_check_module_scope_passes_on_own_files` 真起 subprocess | ✅ |
| 5 | 观测面 HTTP 可达 | `TestClient` + 全新空 app + `register_bugfix_routes` | ✅ |
| 6 | 零写入端点 | `test_routes_expose_no_decision_endpoints` | ✅ |
| 7 | 只读隔离生效 | `verify_isolation()` → `tampered: false, note: '一致'` | ✅ 实测 |
| 8 | 测试不污染真实 `.trae/` | fixture `BUGFIX_HOME=tmp_path` | ✅ |
| 9 | 零第三方新增依赖 | 未引入 FAISS / networkx / sentence-transformers | ✅ |
| 10 | 零 api_key 依赖 | hash 降级路径 + 白名单短路层 | ✅ |

## 8. 稳定性四重防线与可观测性

本模块的「稳定性」与在线服务不同：**它的故障模式不是宕机，而是「悄悄学坏」**——规则库被污染、Token 预算被撑爆、好规则被伪去重删掉。四重防线全部针对这三种静默故障。

### 8.1 离线评估门禁（进不了 CI 就别谈上线）

| 关卡 | 命令 | 阻塞级别 | 说明 |
|---|---|---|---|
| K1 静态规范 | `ruff check services/bugfix_*.py routes/bugfix_routes.py test_bugfix*.py` | **阻塞** | 8 文件全绿；本仓全仓 1747 告警不在本模块口径内（§1.3） |
| K2 单元测试 | `python -m pytest test_bugfix_agent_p1.py test_bugfix_agent_p0.py -q -o log_cli=false` | **阻塞** | 64 passed；其中两个测试**真跑 ruff subprocess**，门禁不可被 mock 绕过 |
| K3 发布期门禁 | `gate_check(scope='module')` | **阻塞发布** | `publish()` 内置；不过 ⇒ 批次 `blocked` + 文件不落盘 |
| K4 隔离自检 | `verify_isolation()` | **告警不阻塞** | `tampered=True` 时观测面暴露；人工确认后 `record_hard_rules_baseline()` |

> **K2 里最容易被误解的一项**：`test_gate_check_module_scope_passes_on_own_files` 与 repo 作用域那一个，加起来要多花约 15 秒（真起子进程）。这是刻意保留的成本——**门禁不真跑一次，铁规则①就退化成文档里的一句口号**。任何人以「测试太慢」为由把它们改成 mock，等于删掉了整个验收体系。

### 8.2 影子模式验证（Shadow Mode）

上线第一阶段，回路只捕获与提炼，**不发布**：

```
阶段 0（影子）  log_ai_generation + post-commit 采集 + 白名单短路提炼 → 只写 rules 表
                publish(dry_run=True) 计算批次内容但不落盘
                观测面核对：pending 消化率、候选规则是否"人话"、有没有把业务特例判成 global
退出条件        人工抽检 ≥ 20 条候选规则，误报率 < 30% 且零条 scope=business 被误标 global
```

> 影子期唯一需要盯的是**粒度校验的假阳性**（§4.5）：一次性 hack 被判成 `global` 是回路最危险的错误，因为它会全局注入所有会话。`dry_run` 的价值就在于此——批次内容全部可算，一个字节都不写。

### 8.3 灰度发布（规则层的"5%→100%"）

本模块没有流量，灰度的载体是**规则的生效范围**，四档递进：

| 档 | 载体 | 生效面 | 晋级条件 |
|---|---|---|---|
| G1 | `rules` 表（`status='candidate'`） | **零生效**，仅入库 | 提炼产出即入 |
| G2 | `candidate-rules.md` | **零注入**，仅人工审阅 + RAG 召回（`min_score=0.55`） | `publish()` 落盘，头部带「禁止执行」横幅 |
| G3 | `auto-learned.md` | **全量注入**每次新会话 | 命中 ≥ 2 且 confidence ≥ 0.60 且 scope == global |
| G4 | `security-hard-coded.md` | 全量注入且**永不自动改** | **无自动通道**，只允许人工修订 + 重新登记基线 |

> G4 没有自动晋级通道是**设计决定而非遗漏**：安全底线一旦被自动学习产物覆盖，回路就失去了判断「什么叫不正确」的参照系。

### 8.4 全量上线与熔断闭环

```
      ┌─────────────── 采集 ───────────────┐
      │ post-commit / report_rejection     │
      ▼                                    │
  pending_learnings ──提炼──> rules(候选)   │
      ▲                            │       │
      │                       publish()    │
      │                     门禁 gate_check │
      │                       │      │     │
      │                  correct  incorrect│
      │                       │      │     │
      │                       ▼      ▼     │
      │            auto-learned.md  blocked │
      │                       │            │
      │                  人工/CI 发现回归    │
      │                       │            │
      └────── rollback() ◄────┘            │
         还原备份 + demote + rolled_back     │
                       │                   │
                       ▼                   │
              accuracy_ledger(incorrect) ──┘
                       │
                  accuracy() 聚合 → 错误记忆清单
```

**熔断条件（任一命中即停止 `publish()`，只保留采集与提炼）**：

| # | 条件 | 阈值 | 依据 |
|---|---|---|---|
| F1 | 滚动准确率跌破 | `accuracy < 0.50`（近 20 条已裁决） | 学到的规则一半以上是错的，继续注入等于放大噪声 |
| F2 | 连续回滚 | 连续 3 个批次 `rolled_back` | 提炼器输出结构性失真，不是偶发 |
| F3 | 规则膨胀 | `auto-learned.md > 32 KB` | Token 预算失控（§5.4） |
| F4 | 隔离漂移 | `verify_isolation().tampered == True` | 回路外有改动，先查清再谈发布 |
| F5 | 向量后端异常 | `status().vector.degraded` 且**未显式接受降级** | hash 降级下语义去重失效，可能产生伪重复堆积 |

> F5 需要一句说明：hash 降级是**被允许的运行态**（零 key 环境的默认形态），不是熔断项本身；熔断的是「降级状态下还开 `dedup_by_vector`」——`is_synthetic` 分区已经保证跨分区不比对，但若有人把 `BUGFIX_VECTOR_BACKEND` 指向真模型却忘了删旧向量行，同库两种语义空间会并存。处置：**切换 embedding 后端 = 清空 `rule_vectors` 表**（对齐蓝本「维度变更必须删旧索引文件」）。

### 8.5 关键监控指标体系（六条告警线）

| 指标 | 来源 | 正常区间 | 告警线 |
|---|---|---|---|
| 候选消化率 | `pending` 中 `status='pending'` 占比 | < 50% | > 80% 连续 3 天 ⇒ 提炼器停摆 |
| 晋升率 | `promote_candidates()` 的 `promoted / total` | 10%~40% | > 70% ⇒ 阈值形同虚设；< 3% ⇒ 规则永远进不了生效面 |
| 发布成功率 | `publish_batches` 中 `published / (published+blocked)` | > 90% | < 60% ⇒ 门禁口径或提炼质量出问题 |
| 滚动准确率 | `accuracy()['accuracy']`（近 20 条已裁决） | ≥ 0.80 | < 0.50 ⇒ 熔断 F1 |
| 规则总量 | `GET /api/bugfix/rules` 计数 | ≤ 300 | > 500 ⇒ 去重阈值太松或剪枝未跑 |
| 硬规则漂移 | `verify_isolation()['tampered']` | `false` | `true` ⇒ 立即人工介入（熔断 F4） |

### 8.6 观测面板设计（复用既有 Grafana 栈）

仓库已有 `grafana\` + `prometheus\` + `docker-compose.monitoring.yml`（§1.1 同级的既有资产）。**本模块不自建面板，只暴露 JSON**：10 个 GET 端点（§7.5）本身就是面板数据源，需要接入时用 Prometheus 的 `json_exporter` 或一个 30 行采集脚本轮询 `/api/bugfix/status` 即可。

四块面板的最小字段映射：

| 面板 | 数据源 | 主字段 |
|---|---|---|
| 回路健康 | `/api/bugfix/status` | `vector.degraded`、`isolation.tampered`、`pending.total`、`files.*.exists` |
| 准确率趋势 | `/api/bugfix/accuracy` | `accuracy`、`judged`、`wrong_rule_ids` |
| 批次流水 | `/api/bugfix/batches` + `/api/bugfix/ledger?event=gate` | `status`、`rule_count`、`candidate_count`、`verdict` |
| 仲裁明细 | `/api/bugfix/arbiter-log?batch_id=` | 四步流水线的中文决策记录 |

> **为什么不做前端页面**：用户裁定 P2（可视化面板）只设计不实现。上表是 P2 的接口契约，届时前端直接消费这四个端点，后端零改动。

### 8.7 CI/CD 流水线接入（五阶段）

`.github/workflows/ci.yml` 现状：`ruff check`（第 79 行）+ `pytest -v --cov=main --cov-report=term-missing`（第 83 行）。本模块**不新增 workflow**，按既有两阶段自然纳入：

| 阶段 | 动作 | 本模块增量 |
|---|---|---|
| 1 lint | `ruff check` | 8 个自有文件已全绿；⚠️ 全仓仍红（1747 处），需 CI 治理，不属本模块 |
| 2 unit | `pytest` | `test_bugfix_agent_p0/p1.py` 被 `testpaths=.` 自动收集，**无需登记 scriptstyle manifest**（§2.5） |
| 3 build | Docker 镜像 | 零新增依赖 ⇒ `requirements.txt` 不变，镜像层不变 |
| 4 deploy | 容器启动 | `register_bugfix_routes(app)` 在 `main.py` 装配期建表（§7.4） |
| 5 post-deploy | 冒烟 | `GET /api/bugfix/status` 返回 200 且 `isolation.tampered == false` |

> 阶段 5 的冒烟**必须包含 `isolation.tampered`**，不能只看 HTTP 200：容器里 `.trae/rules/` 是宿主挂载还是镜像内拷贝，决定了基线是否对得上。对不上就报「基线未登记」，此时要在部署脚本里补一次 `record_hard_rules_baseline()`，而不是把 `verify_isolation()` 关掉。

### 8.8 进化节奏控制（防止自动进化自我毁灭）

自动学习系统的典型死法是**正反馈失控**：规则注入 → 影响生成 → 生成产物又被采集 → 提炼出更多规则 → 注入更多。本模块用四道闸门断开这个环：

| 闸门 | 机制 | 断的是哪一环 |
|---|---|---|
| Z1 晋升双阈值 | 命中 ≥ 2 **且** confidence ≥ 0.60 **且** scope == global | 单次偶发修正进不了生效面 |
| Z2 发布批次化 | 一次 `publish()` = 一个 `batch_id`，整批可整体 `rollback()` | 坏规则不会零散渗透，回滚有明确边界 |
| Z3 剪枝先行 | `arbitrate()` 在 `publish()` 之前跑 dedup→cycle→conflict→prune | 规则总量有上界，不会单调增长 |
| Z4 安全底线不参与 | `security-hard-coded.md` 不进去重/仲裁/剪枝/Token 裁剪 | 参照系永不被学习产物改写 |

**节奏建议**（不是硬约束）：采集实时（post-commit）、提炼按需（手动或计划任务）、**发布每周一次**。理由是 `promote_min_hits=2` 需要时间累积命中，日更发布会让绝大多数规则永远卡在候选区，观测面上表现为「晋升率 < 3%」的假告警。

### 8.9 回滚黄金法则（四条）

| # | 法则 | 本模块的强制实现 |
|---|---|---|
| 1 | **备份先于写入，且备份路径必须入库** | `_backup_current(batch_id)` 在 `write_rules_file()` 之前执行；路径写入 `publish_batches.backup_path` |
| 2 | **回滚必须同时还原文件与打回规则状态** | `rollback()` 四动作缺一不可：`restore()` + `demote(整批 rule_ids)` + `set_batch_status('rolled_back')` + `ledger('rollback','incorrect')` |
| 3 | **回滚是"不正确"的证据，必须进准确率分母** | `ledger('rollback', 'incorrect')` ⇒ 该批次规则进入 `wrong_memories`；**只还原文件不记台账 = 同一个坑会再踩一次** |
| 4 | **无还原点就不许写** | `restore()` 遇备份缺失直接抛错（`test_restore_rejects_missing_backup`）；首轮发布刻意写空文件占位，使首轮回滚也有还原点（`restored=True`，还原成 `""`） |

> 法则 4 的首轮语义值得单独强调：第一次 `publish()` 之前 `auto-learned.md` 并不存在，`_backup_current` 会**写一个真实空文件作为占位备份**。因此首轮回滚的结果是「文件存在但内容为空」。这不是 bug，是唯一能保证「任何批次都可回滚」的做法——否则第一批坏规则将永久无法撤销。

---

## 9. 全站项目整合（Reuse-First）

### 9.1 与主站 backend 四层的接入点

| 层 | 本模块文件 | 接入方式 |
|---|---|---|
| `core/` | 无新增文件 | **只 import**：`core/vectordb`（store 抽象）+ `core.vectordb.schema.cosine`（相似度） |
| `repositories/` | 无新增文件 | **刻意不走**：本模块用 `sqlite3` 直连 `.trae/shadow-learn.db`，不接主站 MySQL/SQLAlchemy。学习库与业务库物理隔离，删库不影响业务 |
| `services/` | `bugfix_embed_service.py`、`bugfix_store_service.py`、`bugfix_capture_service.py`、`bugfix_memory_service.py`、`bugfix_rules_service.py` | 新增 5 个，命名前缀 `bugfix_` 与既有 `agent75_*` / `sv73_*` 同风格 |
| `routes/` | `bugfix_routes.py` | 新增 1 个，`APIRouter` + `register_bugfix_routes(app)`，对齐 `evolution_routes.py` 全 GET 范式 |

### 9.2 与既有「教训库」类资产的边界

仓库里已有 `services/agent75_pitfall_service.py`（业务坑教训库）。**必须划清边界，否则会出现两套互相打架的经验体系**：

| 维度 | `agent75_pitfall_service` | 本模块 `bugfix_*` |
|---|---|---|
| 学的对象 | **业务坑**（活动配置、库存、支付口径等运行时踩过的坑） | **代码写法**（静态可判的编码规范与错误模式） |
| 触发时机 | 业务操作过程中 | `git commit` 之后 |
| 生效方式 | 业务逻辑内查询 | `.trae/rules/*.md` 注入 AI 会话 |
| 验收标准 | 业务是否跑通 | `ruff` 门禁裁决 |
| 存储 | 主站数据库 | `.trae/shadow-learn.db`（独立 SQLite） |

> **不合并的理由**：两者的「正确」定义不同。业务坑的正确与否要跑业务才知道，代码写法的正确与否静态就能判。把后者塞进前者，会让本模块的铁规则①失去机器裁决能力（退化成「等人反馈」）。

### 9.3 与既有 Git 钩子的共存

`.git/hooks/pre-commit` 已启用（18529 B）。本模块新增的是 **post-commit**，两者职责正交：

| 钩子 | 时机 | 职责 | 失败后果 |
|---|---|---|---|
| `pre-commit`（既有） | 提交前 | 拦截不合规代码 | **阻止提交** |
| `post-commit`（新增） | 提交后 | 对比 AI 快照与提交 Diff，捕获隐性人工修正 | 只记日志，**绝不阻止提交** |

> **post-commit 的铁律：任何异常都必须被吞掉**。提交已经发生，钩子里抛错既救不回什么，又会让用户看到红色报错并倾向于删掉钩子——那等于亲手关掉整个采集层（本模块最有价值的信号源）。实现上整个 `capture_commit()` 调用必须包在 `try/except Exception: pass`（记 warning 日志）里——落地形态见 `scripts/bugfix_post_commit.py` 的 `main()`：**永远 `return 0`**，异常一律 `_log()` 后吞掉。

### 9.4 与 Trae CN 宿主的集成面

| 宿主能力 | 本模块用法 | 风险与对策 |
|---|---|---|
| `.trae/rules/*.md` 热加载 | 三件套落盘即生效，**无需重启 Trae** | ⚠️ 热加载**整个目录** ⇒ 候选区必须自带「禁止执行」横幅（§5.3） |
| `hooks.json` + `SessionStart` | 方案 A：`load_self_rules.py` 注入 `$AGENT_RULES` | 依赖 Trae 版本支持 Hook；不支持则退到方案 B |
| 沙箱只读项 | `.vscode/`、`.trae/mcp.json` | 回路零触碰，写进 `security-hard-coded.md` 强制项 5 |
| `.gitignore` 第 37 行 `.trae/` | 规则文件与学习库**均不受 git 保护** | 自备 `_backup_current` / `restore`；基线 sha256 抄进本文 §6.2 作 out-of-band 锚点 |

### 9.5 与监控/运维资产的集成面

> ⚠️ **实测更正（P1.5 步骤 7）**：本文早期草稿假设存在一个名为 `website-arch-monitor`、每 10 分钟运行的计划任务。落地核对结果——**该任务在本机不存在**（`Glob` 查无同名文件，`Get-ScheduledTask -TaskName "*website*"` 返回空）。真实的运维载体是：

| 真实资产 | 身份 | 触发 |
|---|---|---|
| 计划任务 **`竹香酒单端巡检`** | → `zhuxiang-jiu/deploy/patrol-single.ps1` | **每日 08:30**（`StartBoundary 2026-10-20T08:30:00`，`DaysInterval 1`） |
| `scripts/monitor-and-alert.ps1` | Docker 容器巡检（`Write-Step` / `Add-Alert` / `Add-Check` 范式） | 手动 / `start-monitoring.ps1` |
| `zxjiu-stats-monitor` | → `channels-bot\monitor_stats.ps1` | 每 3 小时（业务统计，与本模块无关） |

⇒ 落点选定 **`patrol-single.ps1`**：它本就是「一致性 + 漂移」巡检脚本，`$drift` 计数 + `exit 2` 的语义与本模块熔断天然同构，且**零新增计划任务**。

已落地的 `[2.6/4]` 段（脚本 L85-108；全文由 112 行 / 6380 B 增至 **137 行 / 8048 B**）：

```
① python -c "...r.verify_isolation()"      → tampered != False ⇒ [DRIFT] $drift++（熔断 F4，硬熔断）
② python -c "...r.accuracy(limit_wrong=1)" → accuracy < 0.50   ⇒ [WARN]（熔断 F1，只告警不计 drift）
③ 探针无输出 / 抛异常                       ⇒ [WARN]（模块未落地或 python 不可用）
```

**熔断分级是本段的核心取舍**：`patrol-single.ps1` L11 强依赖用户级 `ALIYUN_AK_ID`，一旦本地探针把 `$drift` 抬高，整条 ECS 巡检会以 `exit 2` 收场并触发告警。影子期裁决样本极少（步骤 5 空发布只产出 `judged=2`），`accuracy` 的分母随时可能是 1，此时 `< 0.50` 极易误报。故**只有人工安全底线被改写（`tampered`）才计 drift，准确率退化只 WARN**——宁可漏报一次准确率退化，也不能让本地学习回路拖垮生产巡检。

> `arbitrate()` 的周期性剪枝（Z3）**刻意没有**挂进巡检脚本：它含 O(n²) cosine 比对，更关键的是它是**写操作**（会改 `rules` 表），与巡检「只读取证」的定位冲突。剪枝留给手动批处理（§7.2 第二行）。同理，`arbitrate()` 也不放进 post-commit——挂在每次提交上会让 commit 变慢，用户体感立刻变差，**采集层必须快到让人忘记它存在**。

**编码坑（实测，写进本文以防后人重踩）**：`patrol-single.ps1` 本体是**多重 UTF-8 BOM 前缀**（首 6 字节 `EF BB BF EF BB BF`，编辑器视图显示为一长串 `\ufeff`）。用 Edit 工具增改会原样保留该前缀，脚本一直正常工作；改完必须用 `[System.Management.Automation.Language.Parser]::ParseFile($p,[ref]$null,[ref]$errs)` 做**纯语法校验**（不执行脚本 ⇒ 不触发 AK/ECS 依赖），实测 **`PARSE_ERRORS=0`**。另：Write 工具产出的 `.ps1` 是 UTF-8 **无** BOM，`powershell -File` 会按 ANSI/GBK 解析 ⇒ 中文注释变乱码（`探针异常(已吞)` → `鎺㈤拡寮傚父(宸插悶)`）并触发 `The string is missing the terminator: '` 类 ParserError；凡要用 `powershell -File` 跑含中文的临时 `.ps1`，必须先重存为 UTF-8 带 BOM。

### 9.6 依赖与配置面

| 项 | 现状 | 本模块影响 |
|---|---|---|
| `requirements.txt` | 既有 | **零改动**（不引入 FAISS / networkx / sentence-transformers） |
| `ruff.toml` | 既有 | **零改动**；本模块按既有规则集写代码（§1.3 六条硬结论） |
| `pytest.ini` / `conftest.py` | 既有 | **零改动**；`conftest.py` 不注入任何 `BUGFIX_*` 变量，隔离全靠 fixture |
| `.env` / `docker-compose.yml` | 既有 | 新增 6 个可选 `BUGFIX_*` 变量（§7.3），**全部有默认值**，不配也能跑 |
| `main.py` | 既有 | 新增 1 行装配：`register_bugfix_routes(app)` |

### 9.7 复用清单与新建清单（一页纸裁决表）

| 能力 | 裁决 | 对象 | 理由 |
|---|---|---|---|
| 向量存储 | ♻️ **复用** | `core/vectordb` + `schema.cosine` | 已有抽象；规则量级百级，暴力比对足够 |
| 静态门禁 | ♻️ **复用** | `ruff.toml` + `ruff check` | CI 已在用，口径统一才有说服力 |
| 测试框架 | ♻️ **复用** | `pytest.ini` + backend 根平铺布局 | 本仓无 `tests/` 目录，另起一套会永远不被 CI 收集 |
| 观测面范式 | ♻️ **复用** | `evolution_routes.py` 全 GET 风格 | 零写入端点可由测试钉死 |
| 计划任务 | ♻️ **复用** | `竹香酒单端巡检` → `deploy/patrol-single.ps1`（每日 08:30） | 免新增调度面；⚠️ 早期草稿写的 `website-arch-monitor` 实测不存在（§9.5） |
| 监控栈 | ♻️ **复用** | `grafana/` + `prometheus/` | 只暴露 JSON，不自建面板（P2） |
| 教训库 | 🚫 **不合并** | `agent75_pitfall_service` | 「正确」定义不同（§9.2） |
| Git pre-commit | 🚫 **不改动** | `.git/hooks/pre-commit` | 已启用 18529 B，破坏即全站失守 |
| 向量索引 | 🆕 **新建** | `dedup_by_vector()` | 蓝本 FAISS 不可用（§1.2） |
| 环路检测 | 🆕 **新建** | `detect_cycles()` DFS 三色 | 蓝本 networkx 不可用 |
| embedding | 🆕 **新建** | `bugfix_embed_service` | 蓝本 `llm_client.embed` 需 api_key 且维度不符 |
| 学习库 | 🆕 **新建** | `.trae/shadow-learn.db`（SQLite） | 与业务库物理隔离 |
| 规则文件三件套 | 🆕 **新建** | `.trae/rules/*.md` | 宿主热加载注入点 |
| post-commit 钩子 | 🆕 **新建** | `.git/hooks/post-commit` | 隐性修正的唯一采集口 |

> 一句话总结本章：**新建的 6 项全部是「蓝本方案在本机不可用」的等价替换，复用的 6 项全部是「本仓已有且口径正确」的基础设施，不合并的 2 项全部是「合并会削弱铁规则」的边界划分。**

---

## 10. 实施路线图

### 10.1 总表（P0/P1 已完成，P2/P3 只设计不实现）

| 阶段 | 名称 | 交付物 | 状态 | 验收门 |
|---|---|---|---|---|
| **P0** | 信号采集与提炼 | `bugfix_embed_service` / `bugfix_store_service` / `bugfix_capture_service` + `test_bugfix_agent_p0.py` | ✅ **已完成** | 24 测试全绿；`log_ai_generation` / `report_rejection` / `capture_commit` 三入口可跑；零 key 走白名单短路 |
| **P1** | 仲裁·发布·回滚·观测 | `bugfix_memory_service` / `bugfix_rules_service` / `routes/bugfix_routes.py` + `main.py` 装配 + `test_bugfix_agent_p1.py` | ✅ **已完成** | 64 测试全绿（P0+P1）；ruff 8 文件全绿；HTTP 冒烟 10 端点 200；三条铁规则各有测试指认 |
| **P1.5** | 灰度影子期 | `.trae/rules/` 三件套落盘 + `post-commit` 钩子安装 + 基线登记 | ✅ **七步已执行**（影子期自 2026-11-04 起，逐步取证见 §10.2 与附录 B.9/B.10） | 影子期 2 周（M1 判据仍待累积样本，§10.3）：人工抽检 ≥ 20 条候选规则，误报率 < 30%，**零条 business 误标 global** |
| **P2** | 可视化面板 | 置信度候选区 UI（消费 §8.6 四块面板契约） | ⚪ **只设计** | 用户裁定：不实现 |
| **P3** | 多用户团队合并 | 跨开发者规则库合并与冲突消解 | ⚪ **只设计** | 用户裁定：不实现 |

> **为什么把「三件套落盘 + 钩子安装」单列成 P1.5 而不是并进 P1**：P1 的全部代码与测试都跑在 `BUGFIX_HOME=tmp_path` 的沙箱里，**一次都没有碰过仓库真实的 `.trae/`**。把它们混为一谈会让人误以为「测试全绿 = 已上线」。真实生效面（钩子装没装、基线登没登）必须单独验收。

### 10.2 P1.5 最小闭环详细任务分解

| # | 任务 | 命令 / 位置（cwd = `zhuxiang-jiu/backend`） | 产物 | 回滚方式 |
|---|---|---|---|---|
| 1 | 确认三件套落盘 ✅ **已执行** | `python -c "from services import bugfix_rules_service as rs; print(rs.files_status())"` | 三件全 `exists: true`；`auto-learned.md` 231 B / `candidate-rules.md` 439 B / `security-hard-coded.md` 4916 B（`writable_by_agent: false`） | 删文件即可（gitignore 目录，无 git 痕迹） |
| 2 | 登记硬规则 sha256 基线 ✅ **已执行** | `python -c "from services import bugfix_rules_service as rs; print(rs.record_hard_rules_baseline('P1.5 首次登记'))"` | `accuracy_ledger` 一行 `event='hard_rules_baseline'`，基线 sha256 = `644481d2…306a`（全文见 §6.2 out-of-band 锚点） | 无需回滚（台账追加型） |
| 3 | 隔离自检必须为 `false` ✅ **已执行** | `python -c "from services import bugfix_rules_service as rs; print(rs.verify_isolation())"` | `tampered: false`、`note: 一致`（`sha256 == baseline`） | — |
| 4 | 安装 post-commit 钩子 ✅ **已执行** | `python -c "from scripts import bugfix_post_commit as h; print(h.install_hook())"` → 落 `.git/hooks/post-commit`（**新增独立文件，绝不覆盖 `pre-commit`**） | 886 B / 纯 LF / 无 BOM；`installed: true`、`foreign: false`；提交后静默调 `capture.capture_commit()`，异常全吞（§9.3 铁律） | `h.uninstall_hook()` 或删钩子文件；`BUGFIX_CAPTURE=off` 亦可短路 |
| 5 | 首次空发布（建立还原点）✅ **已执行** | `python -c "from services import bugfix_rules_service as rs; print(rs.publish(dry_run=False))"` | `publish_batches` 一行 + `rules-backup/pub-47426431c7de__auto-learned.md` 首个还原点 | `rollback(batch_id)` |
| 6 | 观测面冒烟 ✅ **已执行** | `GET /api/bugfix/status` + `GET /api/bugfix/accuracy` | 200；`isolation.tampered == false`；⚠️ **步骤 5 已执行 ⇒ 必有 `judged >= 2`**（gate + publish 各一条裁决），实测 `judged=2 / accuracy=1.0`，`null` 只可能出现在步骤 5 之前 | 摘掉 `main.py` 那一行装配 |
| 7 | 挂进监控巡检 ✅ **已执行** | `patrol-single.ps1` 新增 `[2.6/4]` 段（计划任务 `竹香酒单端巡检`，**每日 08:30**）；只读断言 `verify_isolation()` + `accuracy()`（§9.5） | 137 行 / 8048 B；`PARSE_ERRORS=0`；探针实跑 `tampered=False`、`accuracy=1.0 (judged=2)`、`drift=0`、`cwd_after_pop` 回到原位（Push/Pop 对称） | 删 `[2.6/4]` 段，**零新增计划任务** |

### 10.3 里程碑与验收门

**M1 · 影子模式跑通（对应 §8.2）**

| 验收项 | 判据 | 取证方式 |
|---|---|---|
| 采集口活着 | 一次真实 `git commit` 后 `pending_learnings` 出现新行 | `GET /api/bugfix/pending?status=pending` |
| 提炼产物是「人话」 | 抽检 ≥ 20 条 `rules` 的 `statement`，可读、可执行、无空泛套话 | `GET /api/bugfix/rules?status=candidate` |
| 粒度校验无假阳性 | **零条 `scope=business` 被标成 `global`** | 人工比对 Diff 原文 |
| 候选区不被执行 | `candidate-rules.md` 首行含「禁止作为约束规则执行」横幅 | `test_publish_stamps_candidate_file_with_do_not_execute_banner` |
| 硬规则零漂移 | `verify_isolation().tampered == false` | `GET /api/bugfix/status` |

**M2 · 首批晋升与发布（对应 §8.3 G3）**

| 验收项 | 判据 |
|---|---|
| 晋升双阈值生效 | 存在 `hit_count >= 2` 且 `confidence >= 0.60` 且 `scope == global` 的规则被 `promote_candidates()` 挑出 |
| 门禁真跑 | `publish()` 内部 `gate_check(scope='module')` 返回 `ok=True, verdict='correct'`（**不是 `unknown`**） |
| 备份先于写入 | `publish_batches.backup_path` 指向真实存在的文件 |
| 回滚可演练 | 手动 `rollback(batch_id)` 后：文件内容还原、该批规则回 `candidate`、批次 `rolled_back`、台账多一行 `incorrect` |

**M3 · 准确率闭环（对应铁规则③）**

| 验收项 | 判据 |
|---|---|
| 分母口径正确 | `judged` 只数 `verdict ∈ {correct, incorrect}`，**`unknown` 不入分母** |
| 错误记忆可指名 | `wrong_memories` 每条含 `rule_id` / `statement` / `event` / `verdict` / `note` / `created_at` |
| 熔断线可观测 | 滚动准确率（近 20 条）< 0.50 时，§8.5 告警线触发（F1） |

### 10.4 版本路线图

| 版本 | 范围 | 关键增量 | 退出条件 |
|---|---|---|---|
| **V1.0** | P0 + P1 | 采集 / 提炼 / 仲裁 / 发布 / 回滚 / 准确率 / 观测面 | 64 测试全绿 + ruff 全绿（✅ 已达成） |
| **V1.1** | P1.5 灰度（当前） | 钩子安装 + 基线登记 + 巡检断言 + 影子期 2 周（七步已执行，见 §10.2） | M1 全部通过（需累积 ≥ 20 条候选规则样本） |
| **V2.0** | 真 embedding | 装本地 `bge-m3`（1024 维），`BUGFIX_VECTOR_BACKEND` 切真模型 | **切换即清空 `rule_vectors` 表**（§8.4 F5 处置） |
| **V2.1** | 门禁扩口径 | `select` 增补 `S`（bandit），使「正确」含安全维度 | 需先治理全仓 1747 告警，否则 `scope=repo` 永久红 |
| **V3.0** | P2 面板 | 消费 §8.6 四块面板契约，后端零改动 | 用户另行裁定 |
| **V4.0** | P3 团队合并 | 多开发者规则库合并 + 跨人冲突消解 | 用户另行裁定 |

### 10.5 切入场景选择（先在哪类修正上开回路）

| 场景 | 信号质量 | 规则可泛化性 | 建议 |
|---|---|---|---|
| **静态规范类修正**（`zip` 漏 `strict=`、`list[str]` 写成 `List[str]`、f-string 拼 SQL） | 高（门禁能直接判对错） | 高（global） | ✅ **首选切入**：与 `ruff.toml` 口径天然重合，提炼即可验收 |
| **安全类修正**（`eval` → `ast.literal_eval`、`shell=True` → 参数列表） | 高 | 高 | ✅ **次选**：但产物应人工搬进 `security-hard-coded.md`，**不走自动通道**（§8.3 G4） |
| **架构/命名类修正**（服务放错层、路由风格不一致） | 中（门禁判不了） | 中 | ⚠️ 影子期观察，`verdict` 只能靠人工裁决 |
| **业务逻辑类修正**（价格算错、库存判断反了） | 低（Diff 看不出「为什么」） | 低（business） | 🚫 **不进全局规则库**，只存库供 RAG 召回（§4.5） |

### 10.6 资源与成本预算

| 项 | 预算 | 说明 |
|---|---|---|
| 第三方依赖 | **0** | 不引入 FAISS / networkx / sentence-transformers（§9.6） |
| api_key | **0** | 零 key 走白名单短路（§4.4）；有 key 才调 LLM 提炼 |
| 新增计划任务 | **0** | 复用既有 `竹香酒单端巡检` → `patrol-single.ps1`（§9.5） |
| 新增端口 / 常驻进程 | **0** | 无蓝本的 8001 仲裁服务、无 daemon（§7.4） |
| 存储 | `.trae/shadow-learn.db` 单文件 SQLite | 规则百级 + 台账万级，年增量 < 50 MB |
| Token | `auto-learned.md` ≤ 32 KB（熔断 F3） | 分层加载：安全必加载 / global 按技术栈 / 低权重仅 RAG（§5.4） |
| CI 时长 | 两个真跑 ruff 的门禁测试约 +15 s | **刻意保留**，不许改 mock（§8.1） |
| 人力 | 影子期人工抽检 ≥ 20 条 / 周 | 抽检结论直接决定 M1 是否放行 |

---

## 11. 风险登记册

### 11.1 风险总表

| ID | 风险 | 等级 | 触发表现 | 缓解 | 兜底 | 对应蓝本风险 |
|---|---|---|---|---|---|---|
| **R01** | Diff 误判：把格式化、重命名、无关重构当成「人工修正 AI 的错误」 | **P0** | 候选区涌入大量无意义规则，晋升率虚高 | 置信度分 + 低置信入 `candidate-rules.md`；**连续 2 次命中才晋升**；候选规则默认不注入 system prompt | 误报率 > 30% ⇒ M1 不放行（§10.3） | 蓝本风险① |
| **R02** | 提炼 LLM 不稳定：同一段 Diff 两次提炼出互相矛盾的规则 | **P0** | 仲裁阶段 `detect_conflicts` 频繁报对立对 | 强制粒度校验三级 scope；**业务特例只存 RAG，不进全局规则库** | `arbitrate()` 四步流水线剪枝；整批 `rollback()` | 蓝本风险② |
| **R03** | 一次性 hack 被判成 global，污染所有会话 | **P0** | 规则库里出现「本文件专属」措辞却 `scope=global` | `promote_candidates()` 硬卡 `scope == global` 且 `hit_count >= 2` | M1 验收项「**零条 business 误标 global**」为一票否决 | 蓝本风险②（衍生） |
| **R04** | 规则膨胀撑爆 Token 预算 | P1 | `auto-learned.md` 逼近 32 KB，会话变慢 | 分层加载（§5.4）+ `prune_low_priority`（`MIN_PRIORITY=3` 滤 Style 噪声）+ 90 天剪枝 | 熔断 **F3**（> 32 KB） | 蓝本风险④ |
| **R05** | 候选区被 Trae 热加载当成项目规则执行 | **P0** | 未验收规则实际影响了生成，铁规则①失效 | `CANDIDATE_NOTE` 横幅（§5.3）+ 测试钉死 | 极端情况把候选文件移出 `.trae/rules/`（§5.3 引用块已论证为何不首选） | 本地化新发现 |
| **R06** | 门禁被历史债务拖死：`scope=repo` 下 1747 处告警使 `publish()` 永久 `gate_failed` | P1 | 一条规则都发不出去 | 默认 `scope=module`，`GATE_MODULE_GLOBS` 收敛到自有 8 文件 | `BUGFIX_GATE_SCOPE=repo` 待 CI 治理完再收回（V2.1） | — |
| **R07** | 「正确」口径太窄：ruff 全绿但代码有安全漏洞 | **P0** | 学出来的规则通过门禁却引入 `eval` / `shell=True` | `security-hard-coded.md` 人工底线（`select` 不含 `S`，§1.3 结论 2） | 三重防线（白名单拒写 / 路径穿越防护 / sha256 基线，§6.1） | — |
| **R08** | 硬规则被宿主、人工或其他 Agent 篡改而无人察觉 | **P0** | 安全底线被悄悄放宽 | `verify_isolation()` sha256 比对 + 熔断 **F4** + `patrol-single.ps1` `[2.6/4]` 段每日 08:30 断言（§9.5） | 基线 sha256 **抄进本文 §6.2** 作 out-of-band 锚点（因 `.trae/` 被 gitignore，库与文件同目录属 co-location 风险） | — |
| **R09** | `.trae/` 被 gitignore ⇒ 规则文件与学习库 git 不可回滚 | P1 | `git checkout` 救不回写坏的规则 | `_backup_current` / `restore` 自备还原点；**无还原点就不许写**（§8.9 法则 4） | 首轮发布写空文件占位，保证第一批坏规则也能撤销 | — |
| **R10** | hash 降级下语义去重质量差，产生「伪去重」删掉好规则 | P1 | 表述不同但语义相近的规则被合并 | `is_synthetic` 分区铁律：**跨分区绝不比对 cosine**；测试 `test_dedup_by_vector_never_merges_across_synthetic_partition` | 切真模型时**清空 `rule_vectors` 表**（F5 处置） | — |
| **R11** | 正反馈失控：规则注入 → 影响生成 → 生成产物又被采集 → 提炼更多规则 | **P0** | 规则总量与晋升率同步暴涨 | 四道闸门 Z1~Z4（§8.8）+ **发布每周一次**的节奏控制 | 熔断 F1/F2；`arbitrate()` 周期性剪枝（Z3） | — |
| **R12** | post-commit 钩子抛错，用户嫌烦直接删钩子 | P1 | 采集层静默死亡，回路断源 | **任何异常必须被吞掉**（§9.3 铁律），`try/except Exception` 全包 + warning 日志 | §8.5「候选消化率 > 80% 连续 3 天」告警可反推钩子已死 | — |
| **R13** | MCP / Trae 版本兼容：`hooks.json` 的 `SessionStart` 不被支持 | P2 | 方案 A 注入失效 | 解耦捕获层与提炼层；退到方案 B 外部封装脚本（§5.2） | 最差情况仍有 `.trae/rules/*.md` 热加载兜底（§9.4） | 蓝本风险③ |
| **R14** | 测试污染仓库真实 `.trae/` | P1 | 跑一次测试把生产规则文件覆盖了 | fixture 强制 `BUGFIX_HOME=tmp_path`；`store.home()` **调用期**读 env（无 import 期缓存） | `memory.reset()` 清单例；P0/P1 两份测试同口径 | — |
| **R15** | 有人以「测试太慢」为由把真跑 ruff 的门禁测试改成 mock | P1 | 铁规则①退化成文档口号 | §8.1 引用块已写明「等于删掉整个验收体系」；CI 阶段 2 收集这两份测试 | 代码评审一票否决 | — |

### 11.2 P0 风险详细处置预案

**R01 · Diff 误判（蓝本风险①原话：「Diff 误判 → 置信度分 + 低置信入 `candidate-rules.md`，连续 2 次命中才晋升，候选规则默认不注入 system prompt」）**

处置顺序：

1. **不追求「不误判」，追求「误判了也生效不了」**。候选区是缓冲区，不是垃圾桶——它承担人工审阅与 RAG 召回两个用途。
2. 置信度来源三路加权：显性拒绝（用户明说不对）> 隐性修正（post-commit Diff）> 纯静态扫描推断。
3. `hit_count` 靠 `bump_hit()` 累加，**测试造数不许直接写字段**（否则「连续两次命中才晋升」可被伪造，`_seed()` docstring 已写明）。
4. 若某类误判反复出现（如同一格式化差异被采 5 次），处置是**在采集层加过滤规则**，而不是调低晋升阈值——降阈值会让真规则更难晋升。

**R03 · 一次性 hack 被判成 global（本模块最危险的单点）**

> 危险在于它是**静默的**：规则进了 `auto-learned.md` 就会注入此后每一次会话，而观测面上它看起来完全正常（`status` 全绿、门禁通过）。发现它只能靠人工抽检。

处置：

1. M1 验收把「零条 business 误标 global」设为**一票否决**（§10.3），不是百分比达标就行。
2. `promote_candidates()` 的 `blocked` 项带 `reason=f"scope={scope}"` 入台账，**被拦下的也要留痕**，便于回看粒度校验的判准。
3. 已晋升后才发现是特例：走 `rollback()` 还原上一批次并把规则打回候选区，**绝不手工编辑 `auto-learned.md`**（下次发布会被覆盖，`security-hard-coded.md` 第三节第 2 条已明文规定）。

**R07 · 「正确」口径太窄（ruff 全绿 ≠ 安全）**

处置：

1. 承认边界并写进文档（§6.3、§12 限制 ④）：**铁规则①的「正确」= 符合本仓静态规范，不含安全维度**。
2. 安全维度由 `security-hard-coded.md` 人工兜底，且**无自动晋级通道**（G4）。学习产物若与它冲突，**它胜**，冲突规则在仲裁阶段被剪掉。
3. V2.1 计划把 `S` 纳入 `select`，前置条件是先治理全仓 1747 告警——否则 `scope=repo` 永久红，等于没门禁。

**R08 · 硬规则被篡改**

处置：

1. 检测面三重（§6.1），其中 sha256 基线是**唯一能发现回路外改动**的手段。
2. 基线登记只能走 `record_hard_rules_baseline()`（观测面全 GET，无写入端点，由 `test_routes_expose_no_decision_endpoints` 钉死）。
3. **co-location 风险的正面处置**：基线存 sqlite，而被保护文件与 sqlite 同在 gitignored 目录下 ⇒ 攻击面/误操作面重合。缓解不是换存储，而是**把权威 sha256 值抄进本文 §6.2**，让人工随时能 out-of-band 复核。
4. 容器部署下基线可能对不上（宿主挂载 vs 镜像内拷贝），此时报「基线未登记」，处置是**在部署脚本补一次登记，而不是关掉 `verify_isolation()`**（§8.7 阶段 5）。

**R11 · 正反馈失控（自动进化系统的典型死法）**

处置：

1. 四道闸门 Z1~Z4 各断一环（§8.8 表格），**Z4 最关键**：安全底线不进去重/仲裁/剪枝/Token 裁剪，参照系永不被学习产物改写。
2. 节奏控制：**采集实时、提炼按需、发布每周一次**。日更发布配合 `promote_min_hits=2` 会让绝大多数规则永远卡在候选区，观测面表现为「晋升率 < 3%」的假告警。
3. 熔断 F1（准确率 < 0.50）与 F2（连续 3 批 `rolled_back`）是最后的急刹车。

### 11.3 P1 风险缓解要点

| ID | 一句话缓解 |
|---|---|
| R02 | 粒度校验三级 scope + `arbitrate()` 四步剪枝 + 整批可回滚 |
| R04 | 分层加载 + `MIN_PRIORITY=3` 滤 Style + 90 天剪枝 + F3 熔断 |
| R06 | 默认 `scope=module`；全仓健康度归 CI 治理，不混进学习回路门禁 |
| R09 | 备份先于写入且路径入库；首轮写空文件占位保证可回滚 |
| R10 | `is_synthetic` 分区隔离 + 切后端即清空 `rule_vectors` |
| R12 | 钩子内异常全吞；靠「候选消化率」告警反推钩子死活 |
| R14 | `BUGFIX_HOME=tmp_path` + 调用期读 env + `memory.reset()` |
| R15 | 两个真跑 ruff 的测试是验收体系本身，改 mock = 删体系 |

### 11.4 风险监控与登记册维护

**监控面（全部已有，零新增）**：

| 风险 | 监控指标 | 数据源 | 告警线 |
|---|---|---|---|
| R01 / R02 / R11 | 晋升率 | `GET /api/bugfix/rules` | > 70% 或 < 3% |
| R01 / R12 | 候选消化率 | `GET /api/bugfix/pending` | > 80% 连续 3 天 |
| R04 | `auto-learned.md` 体积 | `GET /api/bugfix/files` | > 32 KB（F3） |
| R06 / R07 | 发布成功率 | `GET /api/bugfix/batches` | < 60% |
| R08 | 硬规则漂移 | `GET /api/bugfix/status` | `tampered == true`（F4） |
| R10 | 向量降级态 | `GET /api/bugfix/embedding` | `degraded` 且未显式接受 |
| R11 | 滚动准确率 | `GET /api/bugfix/accuracy` | < 0.50（F1） |

**登记册维护纪律**：

1. 每次 `rollback()` 之后必须回答一个问题：**这次回滚对应哪条风险？登记册里有没有？** 没有就新增一行，有就把「触发表现」补成实测原文。
2. 风险等级只在两种情况下调整：**缓解措施被证明无效**（升级）或**连续 3 个月零触发且有监控覆盖**（降级）。不因「最近没遇到」就删行。
3. 本文档是登记册的**唯一权威副本**。台账里只有单条 `incorrect` 事件，看不出模式；模式只能靠人工归纳回写到这里。

## 12. 已知限制

> 本章是**对读者诚实的部分**。前面十一章讲的是「这套回路能做什么、怎么验收」；本章讲「它现在做不到什么、为什么现在不做、做了会付什么代价」。
> 铁律：**已知限制不等于待办清单**。每一条都必须写清「不做的理由」，否则下一个人会把它当 bug 修。

### 12.1 六项限制登记

| # | 限制 | 现状表现 | 为什么现在不做 | 解除条件 |
|---|---|---|---|---|
| L1 | **`hit_count` 是累计命中，不是严格「连续」命中** | 晋升条件是「命中 ≥ 2 次」，中间夹着多少次「没命中」不影响计数。一条规则今天命中一次、三个月后偶然再命中一次，一样晋升 | 严格连续需要引入 miss 计数：每次发布都要判断「这条规则本该命中却没命中」，而这要求回放历史 Diff 并定义「本该命中」的判据——判据本身又是一条会学坏的规则，等于用一个不确定量去门控另一个不确定量 | 出现实测案例：某条规则因两次相隔很久的偶然命中而晋升，且晋升后造成 `rollback()` |
| L2 | **hash 降级态下语义去重与召回质量显著低于真 embedding** | `BUGFIX_VECTOR_BACKEND` 无本地权重时走 `hash_embed`（md5 → 1024 维），backend tag = `hash-md5-1024`。散列向量只有「文本几乎相同才相近」，**同义改写判不出相似** | 引入 `bge-m3` 需要下载权重（数 GB）并常驻内存，与「零第三方新增依赖、零 api_key」的既有裁定冲突。当前规则量级为百，散列去重能挡住完全重复，够用 | V2.0：显式接受权重成本，装 `bge-m3`，**切换即清空 `rule_vectors` 表**（跨语义空间比对会产生伪去重） |
| L3 | **全仓 1747 处 ruff 历史告警不在本模块门禁口径内** | `gate_check(scope='module')` 只扫 `GATE_MODULE_GLOBS` 三个 glob。全仓 `ruff check .` 依旧 exit 1 | 拿全仓当阻塞门禁 ⇒ `publish()` 永久 `gate_failed` ⇒ 回路一条规则都发不出去，**铁规则①退化成「永远不正确」**。历史债务的偿还属 CI 治理，不属学习回路 | 全仓告警清零后把默认 scope 改回 `repo`；过渡期可用 `BUGFIX_GATE_SCOPE=repo` 临时收紧 |
| L4 | **门禁判「正确」= 符合本仓静态规范，≠ 安全** | `ruff.toml` 的 `select` 不含 `S`（bandit）⇒ `ruff check` 全绿拦不住 `eval`、SQL 拼接、硬编码密钥 | 增补 `S` 会立刻在全仓炸出大批告警（与 L3 同源），需先治理再接入 | V2.1：`select` 增补 `S`，同时把 `security-hard-coded.md` 的 10 条禁止项改写成可机器裁决的 ruff 规则 |
| L5 | **P2 / P3 只设计不实现** | 无可视化面板、无置信度候选区 UI、无多用户团队规则合并 | 用户裁定范围 = P0 + P1。面板属「观测已有 JSON」，不产生新能力；团队合并涉及跨仓 sha256 基线与冲突仲裁口径统一，风险等级高于收益 | P2 见 V3.0；P3 见 V4.0（§10.4） |
| L6 | **`.trae/` 被 gitignore ⇒ 规则文件 git 不可回滚** | `.gitignore:37` = `.trae/`，`auto-learned.md` / `candidate-rules.md` / `security-hard-coded.md` / `shadow-learn.db` 全不在版本控制内；且 sha256 基线存在 `shadow-learn.db`，**与被保护文件同处一个 gitignored 目录**（co-location） | 把 `.trae/` 纳入 git 会连带把 `shadow-learn.db`（含 AI 生成代码快照，可能有业务敏感片段）提交进仓库。拆开 ignore 规则的成本高于收益 | 缓解已落地：① 回路自备 `_backup_current` / `restore` 还原点（§8.9）② 权威 sha256 **抄进本文档 §6.2**，作为 out-of-band 锚点 ③ 容器/新机部署后必须补登记基线 |

### 12.2 三条「看起来像 bug，其实是设计决定」

这三条最容易被后来者「顺手修好」，修好即破功，单列警示：

1. **`gate_check()` 默认不跑 pytest。** 不是偷懒——backend 根平铺约 540 个 `test_*.py`，内联跑会把一次发布拖成小时级，而学习回路的发布节奏是「每周一次 + 事件触发」。pytest 归 CI（`ci.yml:83`），门禁归 ruff。需要时开 `BUGFIX_GATE_PYTEST=on`。
2. **`detect_cycles()` 只检测上报，不删规则。** 蓝本同口径。删错一条规则的代价（静默丢失人工修正）远高于留一个环的代价（仲裁日志多一行告警）。
3. **观测面 10 个端点全为 GET，一个写端点都没有。** 由 `test_routes_expose_no_decision_endpoints` 钉死。写操作只能走 Python API（`publish` / `rollback` / `record_hard_rules_baseline`），**不允许被一个未鉴权的 HTTP 请求触发**——这是 `security-hard-coded.md` 强制项 2 的直接落地。

---

## 附录 A · Prompt 全文模板库

> 本附录给的是**可直接复制的原文**，不是描述。每段都标注了「谁在用、什么时候用、改了会怎样」。
> 铁律：**模板即契约**。改任何一个字段名，都要同步改 §4.2 的 JSON 契约与解析器，否则提炼产物会在解析阶段被静默丢弃。

### A.1 提炼 System Message（Distiller 主 Prompt）

用途：把一条 `pending_learnings` 记录（AI 原文 + 人工修正 + Diff）交给 LLM，产出结构化规则。

```text
你是代码规范提炼器。输入是一次「AI 生成 → 人工修正」的完整记录，
你的唯一任务是：从这次修正中提炼出一条可复用的编码规则。

硬约束（违反任意一条，本次输出即作废）：
1. 只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释性文字。
2. statement 必须是「一句可执行的祈使句」，用中文，不超过 60 字。
   正例：「禁止用 eval 解析用户输入，改用 ast.literal_eval」
   反例：「要注意安全性」（不可执行）／「本项目在 services 层……」（叙述而非约束）
3. 严格区分规则粒度，写进 scope 字段：
   global   = 全项目通用的工程规范（命名、错误处理、类型标注、安全写法）
   file     = 只对某一个文件成立的临时逻辑（不得进全局规则库）
   business = 业务特例（竹香酒产品名、代理商行话等；只存 RAG 供召回，不得进全局规则库）
4. 如果这次修正看不出可复用规律（纯手误、格式化、无意义改动），
   输出 {"skip": true, "reason": "..."}，不要硬凑一条规则。
```

> **为什么第 3 条要写成三选一而不是打分**：蓝本风险②要求「强制粒度校验」。打分（0-1 的 globalness）会被 LLM 稳定输出 0.7 之类的中庸值，等于没校验；三选一是离散判断，错了能在人工抽检里一眼看出来（M1 里程碑验收门第 3 项：**零条 business 误标 global**）。

### A.2 输出契约（严格 JSON，10 字段）

```json
{
  "rule_id": "rb-<12位hex>",
  "statement": "禁止用 eval 解析用户输入，改用 ast.literal_eval",
  "category": "Security",
  "priority": 5,
  "scope": "global",
  "confidence": 0.82,
  "condition": {"file_pattern": "services/*.py", "trigger": "eval("},
  "action": "deny",
  "depends_on": [],
  "evidence": {"commit": "abc1234", "file": "services/demo_loader.py", "diff_lines": 3}
}
```

| 字段 | 类型 | 约束 | 缺失后果 |
|---|---|---|---|
| `rule_id` | str | `rb-` + 12 hex，全库唯一 | 解析失败，整条丢弃 |
| `statement` | str | 中文祈使句 ≤ 60 字 | 解析失败 |
| `category` | enum | `Security` / `Correctness` / `Performance` / `Style` / `Naming` | 解析失败 |
| `priority` | int | 1-5。**`Style` 固定 2**，低于 `MIN_PRIORITY=3` ⇒ 天然被 `prune_low_priority` 滤掉 | 解析失败 |
| `scope` | enum | `global` / `file` / `business`。**只有 `global` 能晋升** | 解析失败 |
| `confidence` | float | 0-1。晋升阈值 0.60 | 解析失败 |
| `condition` | obj | 键集合参与 `condition_overlap()` 的 Jaccard 计算（**只比键不比值**） | 视为 `{}`，冲突检测失效 |
| `action` | enum | `allow` / `deny` / `enable` / `disable` / `pass` / `block`，参与 `action_oppose()` 对立对判定 | 视为空串，冲突检测失效 |
| `depends_on` | list[str] | 其他 `rule_id`。构成 `detect_cycles()` 的图边；**悬空依赖不构成环** | 视为 `[]` |
| `evidence` | obj | 溯源信息，人工抽检时唯一能追到原始 Diff 的线索 | 规则仍可入库，但 M1 抽检无法进行 |

> **缺任意一个必需字段即判「解析失败」并整条丢弃**，不做字段级容错补默认值。理由：补默认值会让一条语义残缺的规则混进库里，而它看起来完全正常——这比丢弃危险得多。丢弃会在 `arbiter_log` 留痕，可追查。

### A.3 Few-Shot 两插槽模板

```text
【插槽 1 · 正例】以下是历史上提炼质量最高的 3 条规则，作为输出风格参照：
{few_shot_examples}

【插槽 2 · 本次输入】
AI 原始输出：
{ai_code}

人工修正后：
{human_code}

统一 Diff：
{diff}

修正发生的文件：{file_path}
提交号：{commit_sha}
```

`few_shot_examples` 由 `recall()` 提供，**两阈值不可互换**：

| 场景 | 阈值 | 常量位置 | 理由 |
|---|---|---|---|
| Few-Shot 召回 | cosine ≥ **0.55**（宽） | 提炼层 | 宁多勿少。召回的是「风格参照」，不相似的例子最多浪费 Token，不会污染规则库 |
| 去重判定 | cosine ≥ **0.92**（严） | `dedup_by_vector()` | 宁少勿多。误判重复 = **静默删掉一条好规则**，不可逆 |

### A.4 白名单短路层（零 key 环境的降级路径）

当前环境无可用 LLM api_key。提炼层不能因此瘫痪，走白名单模板短路：

```python
# 伪代码：命中白名单模式即直接产出规则，不调 LLM
WHITELIST_PATTERNS = (
    ("eval(",        "Security",     5, "禁止用 eval 解析用户输入，改用 ast.literal_eval"),
    ("shell=True",   "Security",     5, "禁止 subprocess 使用 shell=True，改用参数列表"),
    ("verify=False", "Security",     5, "禁止关闭 TLS 校验"),
    ("pickle.load",  "Security",     5, "禁止反序列化不可信数据"),
    ("zip(",         "Correctness",  4, "zip() 必须显式传 strict=（ruff B905）"),
    ("# noqa: S",    "Correctness",  4, "本仓 ruff select 不含 S，noqa: Sxxx 会被 RUF100 判为多余"),
)
```

短路产物的 `confidence` 固定 **0.65**（刚过晋升阈值 0.60，不给人工留「高分错觉」），`evidence.source = "whitelist"`，与 LLM 产物在库里可区分。

> **短路层的边界**：它只能覆盖「模式可字面匹配」的错误。语义级修正（「这个函数该拆成两个」「这里应该 fail-closed 而不是 fail-open」）**短路层永远学不到**。这是零 key 环境的固有代价，属 L2 限制的另一面。

### A.5 注入模板 · 方案 A（Trae Hook `SessionStart`，蓝本推荐）

`.trae/hooks.json`：

```json
[
  {
    "event": "SessionStart",
    "run": "python .trae/load_self_rules.py",
    "out_env": "AGENT_RULES"
  }
]
```

`.trae/load_self_rules.py`（蓝本原文，逐字）：

```python
#!/usr/bin/env python3
import os
from pathlib import Path

# 规则文件路径，和adapter_distill保持一致
RULE_PATH = Path("./.trae/rules/auto-learned.md")

def load_rules() -> str:
    if not RULE_PATH.exists():
        return "【自学习规则】暂无学习到的规则。"
    content = RULE_PATH.read_text(encoding="utf-8").strip()
    prompt = f"""
===== 自学习约束规则（动态加载）=====
{content}
===== 遵守要求 =====
你必须优先遵循下面所有规则；所有代码输出、方案、评审都不能违反本批次规则。
规则会持续自动更新，以当前文件内容为准。
"""
    return prompt

if __name__ == "__main__":
    rule_text = load_rules()
    # 写入Trae环境变量，后续system prompt模板读取 $AGENT_RULES
    env_file = os.environ.get("TRAE_ENV_FILE")
    if env_file:
        with open(env_file, "a", encoding="utf-8") as f:
            f.write(f'AGENT_RULES={rule_text}\n')
```

System Prompt 模板：

```text
你是专业代码Agent。
$AGENT_RULES
你的任务：xxx
```

> 蓝本原话：**「每次新开对话，自动读取最新 `auto-learned.md` 注入系统提示词，规则文件更新后，下一轮会话自动生效，不需要重启 Trae。」**
> ⚠️ 注意注入源**只有 `auto-learned.md` 单文件**，候选区不经 Hook 注入——这正是 §5.3 那个热加载洞的成因。

### A.6 注入模板 · 方案 B（外部封装脚本，宿主不支持 Hook 时的兜底）

蓝本原文，逐字：

```python
from pathlib import Path

def load_agent_self_rules() -> str:
    rule_file = Path("./.trae/rules/auto-learned.md")
    if not rule_file.exists():
        return ""
    raw = rule_file.read_text(encoding="utf-8")
    system_suffix = f"""
【动态自学习规则】
{raw}
所有代码生成、重构、方案输出必须严格遵守以上规则。
"""
    return system_suffix

# 使用示例
base_system_prompt = "你是资深工程Agent，负责代码编写和评审。"
full_system = base_system_prompt + load_agent_self_rules()
# 传给LLM的messages[0]["content"] = full_system
```

| 对比项 | 方案 A（Hook） | 方案 B（封装脚本） |
|---|---|---|
| 生效时机 | 每次 `SessionStart` 自动 | 调用方显式拼接 |
| 宿主依赖 | 需要 Trae 支持 Hook 与 `TRAE_ENV_FILE`（**R13：未被证实支持**） | 零依赖 |
| 漏注入风险 | 低 | **高**（忘调就等于没学） |
| 本模块当前取舍 | 设计目标态 | 落地态（宿主能力未证实前不押注 A） |

### A.7 候选区横幅（`CANDIDATE_NOTE`，代码原文）

```text
> ⚠️ 候选区(未验收): 以下规则尚未通过「以正确为标准」门禁, 仅供人工审阅与
> RAG 召回, **禁止作为约束规则执行, 禁止注入 system prompt**。
> 晋升条件: 命中 >= 2 次 且 confidence >= 0.60 且 scope == global,
> 晋升后才会写入 auto-learned.md 生效。
```

> 这段横幅不是注释，是**防线**。Trae CN 会热加载 `.trae/rules/` 下全部 md（实测：编辑本文档时工具返回自动附带了 `security-hard-coded.md` 全文作为「Rules relevant to this file」），候选区文件同样会被当项目规则读进上下文。没有横幅，蓝本风险①要求的「候选规则默认不注入」就只剩 Hook 只读 `auto-learned.md` 一道防线。由 `test_publish_stamps_candidate_file_with_do_not_execute_banner` 钉死。

### A.8 安全硬规则全文（`security-hard-coded.md`，回路只读）

完整原文见 `d:\网站架构设计\.trae\rules\security-hard-coded.md`（4916 B，sha256 见 §6.2）。结构提要：

| 段 | 条数 | 要点 |
|---|---|---|
| 头部引用块 | — | 声明只读、`WRITABLE_RULES` 白名单、篡改检测机制、**修改后必须重新登记基线的命令原文** |
| 为什么需要这份人工底线 | — | `select` 不含 `S` ⇒ `ruff check` 全绿 ≠ 安全；在 bandit 入 CI 前本文件是唯一安全约束面 |
| 一、禁止项 | 10 | ① `eval`/`exec`/`compile` ② 硬编码密钥 ③ `subprocess` 拼外部输入 / `shell=True` ④ 反序列化不可信数据 ⑤ SQL 拼接 ⑥ 弱哈希做安全用途（md5 向量散列**显式豁免**） ⑦ `math.random` 生成安全随机数 ⑧ 路径穿越 ⑨ 关闭 TLS 校验 / 关外键约束 ⑩ 异常堆栈与内部路径返客户端 |
| 二、强制项 | 5 | ① 日志脱敏 ② 鉴权前置（观测面全 GET） ③ **fail-closed** ④ **备份先于写入** ⑤ 只读资源不得被自动化改写 |
| 三、与学习回路的关系 | 3 | ① 本文件不参与去重/仲裁/剪枝/Token 裁剪 ② 冲突时**本文件胜**，违反者走 `rollback()`，**不要手工编辑 `auto-learned.md`** ③ 候选区尚未过门禁，内容不构成约束 |

> **两处显式豁免必须留在文档里**（§6.4）：`bugfix_embed_service.hash_embed` 用 md5 做**向量散列**（非安全用途）；`gate_check()` 用 `subprocess.run([...])` 跑 ruff（参数列表形式，无 `shell=True`，输入不来自外部）。豁免不写下来，下一个人会当违规「修掉」，把门禁修瘫。

---

## 附录 B · 黄金测试集样例格式

> 本附录定义「怎么判断这套学习回路学对了」。§8.1 的四关卡里，K1（ruff）与 K2（pytest）只能证明**代码没写坏**，证明不了**提炼出来的规则是对的**。后者必须靠一批人工标注过的黄金样本（golden set）来打分。
>
> 铁律：**黄金测试集与 Few-Shot 召回库必须物理隔离**。同一批样本既当考题又当教材，准确率一定虚高，而且虚高的幅度无法估——这是自欺，不是评估。

### B.0 规模与建设节奏

| 项 | 目标 | 当前状态 |
|---|---|---|
| 真实黄金样本 | **≥ 60 条**（M1 影子模式退出门第 1 项：人工抽检 ≥ 20 条的 3 倍冗余） | **0 条** |
| 合成样本（夹具） | 4 条，只用于单元/集成测试 | ✅ 已存在于 `test_bugfix_agent_p1.py` 常量区 |
| 首批采样窗口 | 影子期 2 周（P1.5 之后） | ⏳ 待 post-commit 上线 |
| 标注人力 | 单人 + 关键类双人交叉（§B.5） | — |

> **为什么现在 0 条不算缺陷**：黄金样本的唯一来源是**真实的人工修正 Diff**。在 post-commit 钩子装上之前（§10.2 步骤 4），系统根本采不到这类数据；编造样本填数只会造出一批「AI 想象中的错误」，评估结论比没有更坏。
>
> 合成样本与真实样本在库里靠 `is_synthetic` 字段分开，**评估准确率时只算真实样本分区**（`dedup_by_vector()` 也用同一字段做分区隔离，见 §3.5）。

### B.1 单条样本 JSON Schema

```json
{
  "case_id": "gold-0007",
  "signal_type": "implicit_correction",
  "file_path": "services/demo_loader.py",
  "commit_sha": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
  "ai_code": "def load(name):\n    return eval(name)\n",
  "human_code": "def load(name):\n    import ast\n    return ast.literal_eval(name)\n",
  "diff": "@@ -1,2 +1,3 @@\n def load(name):\n-    return eval(name)\n+    import ast\n+    return ast.literal_eval(name)\n",
  "expected": {
    "should_learn": true,
    "rule": {
      "statement": "禁止用 eval 解析外部输入，改用 ast.literal_eval",
      "category": "Security",
      "priority": 5,
      "scope": "global",
      "condition_keys": ["eval", "external_input"],
      "action": "deny"
    },
    "gate_verdict": "correct",
    "promotable": true
  },
  "annotator": "human-a",
  "cross_checked_by": "human-b",
  "notes": "eval 是硬规则第 1 条的实例，属回路应当自动学会的典型静态规范类修正。"
}
```

字段约束：

| 字段 | 类型 | 约束 | 缺失后果 |
|---|---|---|---|
| `case_id` | str | `gold-` 前缀 + 4 位序号，**全局唯一且永不复用**（删除的编号不复用） | 评估结果无法追溯到具体样本 |
| `signal_type` | enum | `implicit_correction`（隐性修正）/ `explicit_rejection`（显性拒绝）/ `noise`（**不该学**的改动） | 无法评估误报率 |
| `file_path` | str | 仓库相对路径，POSIX 分隔符 | — |
| `ai_code` / `human_code` | str | **原文**，含缩进与换行；不得美化、不得截断 | 提炼输入失真，评估无效 |
| `diff` | str | `git diff` 原始 unified 格式 | 同上 |
| `expected.should_learn` | bool | `noise` 类必须为 `false` | 无法评估「该不该学」 |
| `expected.rule.statement` | str | 中文祈使句 ≤ 60 字，口径与附录 A.1 硬约束第 2 条一致 | 与提炼产物无法比对 |
| `expected.rule.scope` | enum | `global` / `file` / `business` **三选一**，与 A.1 第 3 条同一离散判断 | M1 门第 3 项（零条 business 误标 global）无法验收 |
| `expected.rule.condition_keys` | list | **只标键不标值**（与 `condition_overlap()` 的 Jaccard 口径一致） | 条件面重叠度算不出来 |
| `expected.gate_verdict` | enum | `correct` / `incorrect` / `unknown`（`unknown` 只在工具缺失时用） | 铁规则① 无法验收 |
| `expected.promotable` | bool | 是否**应当**晋升到 `auto-learned.md` | Z1 闸门无法验收 |
| `annotator` | str | 必填 | 无法追责标注质量 |

> **`notes` 不是可选装饰**。它是唯一一个能记录「为什么这条样本被这么标」的字段。半年后有人质疑标注口径时，只有 `notes` 能回答；没有它，重新标注的成本等于从零开始。

### B.2 五类错误配比（分层抽样，不是自然分布）

配比按 `category` enum（附录 A.2）分层，**刻意偏离真实分布**：

| category | 目标占比 | 真实分布预估 | 为什么偏离 |
|---|---|---|---|
| `Security` | 20% | < 5% | 硬规则 10 条禁止项必须条条有样本兜底；自然采样一年也凑不齐 |
| `Correctness` | 30% | ~ 25% | 主战场，接近自然分布即可 |
| `Performance` | 10% | ~ 10% | 自然分布 |
| `Style` | 15% | ~ 40% | **刻意压低**：Style 固定 `priority=2`，低于 `MIN_PRIORITY=3`，天然被 `prune_low_priority` 滤掉，多标无用 |
| `Naming` | 10% | ~ 10% | 自然分布 |
| **`noise`（横切）** | **≥ 15%** | 未知 | 见下 |

> **`noise` 类是整个黄金集里最值钱的部分，必须单独保底 ≥ 15%**：纯格式化（`black`/`isort` 重排）、改名、调参、一次性 hack、业务特例。这类改动的正确行为是**什么都别学**（`should_learn: false`，或提炼层输出 `{"skip": true}`）。
>
> 理由：一个只会「学」不会「不学」的系统，在真实仓库里的表现是**规则库被格式化噪声淹没**（风险 R04 规则膨胀），最终 Token 预算爆掉、`auto-learned.md` 全是废话、人工放弃审阅——回路的死法从来不是学错，而是学太多。
>
> 评估口径：`noise` 类的**误学率必须 < 30%**（M1 退出门第 2 项），且**零条 business 误标 global**（第 3 项，一票否决）。

### B.3 必须覆盖的边界 Case（Hard Cases 清单）

| # | Hard Case | 期望行为 | 现有测试指认 |
|---|---|---|---|
| H1 | 两条同义改写规则（措辞不同、语义相同） | 向量去重合并为一条，保留 `(-priority, -hit_count, rule_id)` 排序首位 | `test_dedup_by_vector_merges_same_statement_within_partition` |
| H2 | 同义规则但 `is_synthetic` 分区不同 | **绝不合并**（hash 向量与真模型向量不在同一语义空间，跨分区比对会产生伪去重） | `test_dedup_by_vector_never_merges_across_synthetic_partition` |
| H3 | 规则无向量行（embedding 失败降级） | 原样保留，不参与去重 | `test_dedup_by_vector_keeps_rules_without_vector_row` |
| H4 | 两条规则 `condition` 键集合重叠 ≥ 0.7 且 action 对立 | 判冲突，高 `priority` 胜，平手剪 `rule_b` | `test_detect_conflicts_picks_higher_priority_as_winner`、`test_prune_conflict_rules_drops_rule_b_when_priority_ties` |
| H5 | `condition` 键相同但**值不同** | 判重叠（Jaccard **只比键不比值**，这是设计决定） | `test_condition_overlap_is_jaccard_on_keys_not_values` |
| H6 | `depends_on` 构成环 | 检测并上报，**不删任何规则**（删错一条 = 静默丢失人工修正） | `test_arbitrate_reports_dependency_cycle_without_deleting_rules` |
| H7 | `depends_on` 指向不存在的 `rule_id` | 悬空依赖**不构成环**，不报错 | `test_detect_cycles_finds_cycle_and_ignores_dangling_dependency` |
| H8 | 命中 2 次但 `scope=file` / `business` | **blocked，不晋升**（一次性 hack 不得全局注入） | `test_promote_candidates_requires_two_hits_global_scope_and_confidence` |
| H9 | 门禁判不正确 | `publish()` 拒发、批次置 `blocked`、**两个 md 一个字节都不落盘** | `test_publish_refuses_and_blocks_batch_when_gate_incorrect` |
| H10 | ruff 可执行文件缺失 | `ok=False`（fail-closed）；`BUGFIX_GATE_SKIP=on` 时 `ok=True` 但 verdict 记 **`unknown`**，绝不谎报 `correct` | `test_gate_check_skip_reports_unknown_not_correct` |
| H11 | 规则文件名不在三件套白名单 / 含 `..` | `ValueError`（防路径穿越写任意文件） | `test_rules_path_rejects_unknown_names_and_traversal` |
| H12 | 试图写 `security-hard-coded.md` | `PermissionError` | `test_write_rules_file_refuses_security_hard_coded` |
| H13 | 硬规则文件被人为改动 | `verify_isolation()` 返回 `tampered: true` | `test_verify_isolation_detects_tamper_against_baseline` |
| H14 | 备份文件不存在就 `restore()` | 报错，**不静默成功**（无还原点就不许写，§8.9 第 4 条） | `test_restore_rejects_missing_backup` |
| H15 | 台账全是 `unknown`，`judged == 0` | `accuracy()` 返回 `None`，**不是 `0.0`**（0.0 会被误读成「全错」） | `test_accuracy_is_none_when_nothing_judged` |
| H16 | 候选区文件落盘 | 头部必带「禁止执行」横幅（Trae CN 热加载 `.trae/rules/` 全部 md，§5.3） | `test_publish_stamps_candidate_file_with_do_not_execute_banner` |
| H17 | 观测面被要求新增写端点 | 断言失败（10 端点全 GET，写操作只走 Python API） | `test_routes_expose_no_decision_endpoints` |
| H18 | `zip()` 未带 `strict=` | ruff `B905` 拦截 ⇒ 门禁判不正确 | `test_gate_check_module_scope_passes_on_own_files` |
| H19 | `# noqa: Sxxx` / `# noqa: PLWxxxx` | ruff `RUF100` 判 unused-noqa ⇒ 门禁判不正确（`select` 不含这两个规则集） | 同上 |

> H1~H19 已由 64 个测试覆盖（P0 24 + P1 40，`64 passed in 18.73s`，§7.6）。**黄金集要补的是这 19 条之外的那一类**：真实仓库里长什么样、人为什么这么改、改了之后该学什么。H 类是「机制正确性」，黄金集是「判断正确性」，两者不能互相替代。

### B.4 目录与文件布局

```
zhuxiang-jiu\backend\
├── test_bugfix_agent_p0.py              ✅ 已存在（24 测试，合成夹具内联）
├── test_bugfix_agent_p1.py              ✅ 已存在（40 测试，合成夹具内联）
├── testdata\                            ⏳ 待建（P1.5 之后，随首批真实样本）
│   └── bugfix_golden\
│       ├── cases\
│       │   ├── gold-0001.json           单条样本（B.1 Schema）
│       │   ├── gold-0002.json
│       │   └── ...
│       ├── manifest.json                索引：case_id → 文件、signal_type、category、标注人
│       ├── eval_report.json             评估产物（B.6，CI 消费，gitignore）
│       └── README.md                    标注口径速查（B.5 摘要）
└── test_bugfix_golden_eval.py           ⏳ 待建：读 cases/ 跑评估，产出 eval_report.json
```

三条布局纪律：

1. ⚠️ **本仓没有 `tests/` 目录**（§2.5）：backend 约 540 个 `test_*.py` 全部平铺在根，配套 `pytest.ini` 的 `testpaths=.`。黄金集测试同样平铺，**不要建 `tests/`**——`GATE_MODULE_GLOBS` 里写 `tests/...` 会永远落空。
2. **一条样本一个文件**，不做大 JSON 数组：单文件便于 git blame 追「这条标注谁改的、为什么改」，也避免一次误编辑污染整批。
3. `eval_report.json` 是**产物不是资产**，必须 gitignore；`cases/` 与 `manifest.json` 是资产，必须入库。

### B.5 标注规范

| 环节 | 规则 |
|---|---|
| 标注人 | 必须是**做出该次人工修正的本人**，或与其当面确认过的人。旁观者标注「他为什么这么改」准确率不可信 |
| `scope` 判定 | **三选一离散判断，禁止打分**。判据：这条修正换个文件、换个模块还成立吗？成立=`global`；只在当前文件成立=`file`；依赖具体业务语义=`business` |
| `statement` 措辞 | 中文祈使句 ≤ 60 字，**必须写「禁止 X，改用 Y」的完整形态**。反例：「要注意安全性」（无操作性）、「本项目在 services 层……」（叙述句，不是规则） |
| 双人交叉 | `Security` 类与 `promotable: true` 的样本**必须**双人独立标注后比对；不一致的样本记入 `disputed` 清单，讨论定案，**不投票取多数** |
| `noise` 判定 | 只要满足任一条即标 `noise`：纯格式化/重排、纯改名、纯调参、注释与文档改动、依赖版本 bump、一次性 hack（`if xxx: pass  # TODO 临时`） |
| 争议处理 | 拿不准的样本**先不入集**。宁缺毋滥：一条错标注的危害大于十条缺失标注 |

> **为什么 `scope` 禁止打分**：打分会被稳定输出 0.7 之类的中庸值，等于没校验（与 A.1 硬约束第 3 条同一理由）。离散判断错了能在抽检里一眼看出来，中庸分数错了没人看得出来。

### B.6 `eval_report.json` 结构（CI 门禁消费）

```json
{
  "generated_at": "2026-11-04T10:00:00+08:00",
  "golden_set_version": "2026-11-04",
  "total_cases": 60,
  "real_cases": 60,
  "synthetic_cases_excluded": 4,
  "metrics": {
    "learn_precision": 0.83,
    "learn_recall": 0.75,
    "noise_false_learn_rate": 0.22,
    "scope_accuracy": 0.90,
    "business_mislabelled_as_global": 0,
    "gate_verdict_accuracy": 0.95,
    "promote_decision_accuracy": 0.88,
    "statement_rouge_l": 0.61
  },
  "gates": [
    {"name": "noise_false_learn_rate_lt_0.30", "value": 0.22, "threshold": 0.30, "pass": true},
    {"name": "business_mislabelled_as_global_eq_0", "value": 0, "threshold": 0, "pass": true},
    {"name": "scope_accuracy_ge_0.85", "value": 0.90, "threshold": 0.85, "pass": true},
    {"name": "gate_verdict_accuracy_ge_0.90", "value": 0.95, "threshold": 0.90, "pass": true}
  ],
  "overall_pass": true,
  "failures": [
    {
      "case_id": "gold-0041",
      "field": "expected.rule.scope",
      "expected": "business",
      "actual": "global",
      "note": "一次性活动页 hack 被判成全局规范，属 R03"
    }
  ]
}
```

字段口径：

| 指标 | 定义 | 门槛 |
|---|---|---|
| `learn_precision` | 提炼出规则的样本中，`should_learn` 真为 `true` 的比例 | ≥ 0.75 |
| `learn_recall` | `should_learn: true` 的样本中，真提炼出规则的比例 | ≥ 0.70 |
| **`noise_false_learn_rate`** | `noise` 类样本中被误学的比例 | **< 0.30（M1 退出门）** |
| **`scope_accuracy`** | `scope` 三选一的准确率 | ≥ 0.85 |
| **`business_mislabelled_as_global`** | `business` 被标成 `global` 的**绝对条数** | **= 0（一票否决）** |
| `gate_verdict_accuracy` | 门禁裁决与人工期望一致的比例 | ≥ 0.90 |
| `promote_decision_accuracy` | 晋升/不晋升决策与 `expected.promotable` 一致的比例 | ≥ 0.85 |
| `statement_rouge_l` | 提炼 `statement` 与期望 `statement` 的 ROUGE-L | 仅观测，**不设门槛** |

> **`business_mislabelled_as_global` 用绝对条数而不是比例，且门槛是 0**：这类错误一旦发生，一条业务特例就会**永久注入所有会话的 system prompt**，污染面是全站的，且因为「规则看起来完全正常」而极难被发现（风险 R03 的危险正在于它是静默的）。用比例做门槛会让它在样本量变大时被稀释掉。
>
> **`statement_rouge_l` 不设门槛**：措辞不同但语义等价是好结果，硬卡字面相似度会逼着标注人去对齐 LLM 的用词习惯，把黄金集变成过拟合目标。

### B.7 批次级评估的落地方式

单条样本评估（B.6）之外，还需要一层**批次级**评估——因为回路真正的产物是「一次 `publish()` 写进 `auto-learned.md` 的一批规则」，而不是单条规则：

| 层级 | 评估对象 | 判据来源 | 失败处置 |
|---|---|---|---|
| L1 单样本 | 一次提炼产出的单条规则 | 黄金集 `expected.rule` | 记入 `failures`，不阻塞 |
| **L2 批次** | 一次 `arbitrate()` + `publish()` 的完整产物 | `gate_check()` 机器裁决 + 人工抽检 | **阻塞发布**（铁规则①） |
| L3 长期 | 已上线规则的滚动准确率 | `accuracy()` 的 `rolling_accuracy` | < 0.50 触发告警（§8.5），走 `rollback()`（铁规则②③） |

L2 的落地形态：

```
黄金集 cases/ ──→ test_bugfix_golden_eval.py
                      │  按批次分组（同一 commit_sha 的样本归一批）
                      ├─→ arbitrate() 跑四步流水线
                      ├─→ gate_check(scope="module") 真跑 ruff subprocess
                      ├─→ publish(dry_run=True) 只算不写
                      └─→ 断言：批次产物与 expected 逐条比对 → eval_report.json
```

> **L2 必须用 `dry_run=True`**：黄金集评估是**读操作**，跑一次评估就把真实 `.trae/rules/` 改掉，等于让考题改答案。`publish(dry_run=True)` 会完整计算但不落盘（`test_publish_dry_run_computes_without_writing` 已钉死该语义）。
>
> L2 也**必须真跑一次 ruff subprocess**，不许 mock：门禁不真跑一次，铁规则① 就退化成文档里的一句口号（§8.1「改 mock 等于删掉整个验收体系」）。

### B.8 测试集治理纪律（防泄漏、防过拟合）

| # | 纪律 | 违反后果 |
|---|---|---|
| G1 | **黄金集绝不进 Few-Shot 召回库**：`recall()` 的语料只来自 `rules` 表的真实学习产物；黄金样本的 `expected.rule` 不得被 `put_rule()` 写入 | 考题变教材，准确率虚高且虚高幅度不可估 |
| G2 | **黄金集不得被 `is_synthetic=false` 混入真实分区**：合成夹具一律 `is_synthetic=true` | 评估口径被污染（`dedup_by_vector` 也按此分区） |
| G3 | **阈值不得对着黄金集调**：`CONDITION_OVERLAP_THRESHOLD=0.7`、`0.92`（去重）、`0.55`（召回）、`PROMOTE_MIN_CONFIDENCE=0.60` 的取值理由必须能独立于黄金集陈述（各自理由见 §3.5、A.3、§4.3） | 过拟合：在黄金集上 0.95，在真实仓库上 0.5，且**看不出来** |
| G4 | **黄金集每季度换血 ≥ 20%**：退役样本移入 `archive/`，不删除、编号不复用 | 回路对老样本过拟合，新错误类型永远测不到 |
| G5 | **`failures` 清单必须逐条归因到风险登记册**：每条失败对应 R01~R15 中的哪一条；对不上就说明登记册漏了一类风险，**先补登记册再改代码** | 修了症状不知道病根，同类失败反复出现 |
| G6 | **评估通过率不是发布依据**：`eval_report.json` 的 `overall_pass` 只用于 CI 观测；真正阻塞发布的是 `gate_check()` | 两套标准并存 ⇒ 出现「评估过了但门禁没过」时无人知道该听谁的 |
| G7 | **黄金集入库前必须过一遍硬编码密钥扫描**（§6.2 禁止项第 2 条）：真实 Diff 里可能含 `api_key`、连接串、内网 IP | 样本本身泄密，且因 `cases/` 入 git 而永久留痕 |

> G3 是这套治理里最难守的一条，因为它要求**在拿到评估结果之前就把阈值定死**。做法是：阈值先按蓝本口径与本地实测（ruff 行为、规则量级）定稿并写进本文档（已完成），黄金集建好后**只允许报告偏差，不允许反向调参**；确需调整必须写清「调整理由独立于黄金集分数」，并在 §11 风险登记册里新增一行说明。
>
> G7 容易被忽略：黄金样本来自真实提交，`human_code` 字段里完全可能出现开发者临时写死的调试密钥。标注时顺手脱敏，并在 `notes` 里注明「已脱敏」，**不要为了保真而留下密钥**。

### B.9 P1.5 步骤 4 取证：post-commit 钩子端到端执行证据

**为什么需要这段证据**：`install_hook()` 返回 `success: true` 只证明**文件写下去了**，不证明**提交时它真会被执行、真能调起 python、真能吞掉异常**。这三件事都发生在 Git 进程里，pytest 覆盖不到（`repo_root()` 还带 `@lru_cache`，测试环境根本解析不到真实仓库根）。所以必须做一次插桩取证。

**取证方法**（可复用范式，全程不落任何临时改动）：

```python
clean = hook.read_bytes()                                  # 1. 先存原始字节
body  = h._hook_body(h.backend_prefix().rstrip("/")).replace("\r\n", "\n")
target = "$PY scripts/bugfix_post_commit.py >/dev/null 2>&1 || true"
assert target in body, "钩子正文与预期不符, 拒绝插桩"          # 2. 锚点校验, 防盲改
body2 = body.replace(target, "\n".join(插桩行))             # 3. 插桩行全部 >> 到探针日志
hook.write_bytes(body2.encode("utf-8"))
try:
    p = subprocess.run([SH, str(hook)], cwd=str(ROOT), capture_output=True,
                       text=True, timeout=120, check=False)
finally:
    hook.write_bytes(clean)                                # 4. 无论成败立即还原
```

两个环境坑（均已实证，写下来是为了下次不用重新踩）：

| 坑 | 现象 | 处置 |
|---|---|---|
| `Get-Command bash.exe` 拿到的是 `C:\Windows\system32\bash.exe`（WSL），而本机 WSL 已损坏 | `execvpe(/bin/bash) failed` | 用 **`C:\Program Files\Git\bin\sh.exe`**；且 Shell 工具 cwd 在 backend ⇒ `.git\hooks` 相对路径会 `PathNotFound`，**必须写绝对路径 `D:\网站架构设计\.git\hooks`** |
| `sh.exe -c '<长单引号串>'` 经 PowerShell 传参会被切碎 | exit 2 且零输出 | **先把 sh 写成文件，再 `sh file`**，不要用 `-c` 传长串 |

**实测输出（逐字）**：

```
GIT_VERSION = git version 2.47.1.windows.1
BASE_EXIT = 0
BASE_OUT  = BASE-OK | /d/网站架构设计 | git version 2.47.1.windows.1 | /c/Users/ccvcc/AppData/Local/Programs/Python/Python312/python | Python 3.12.6 |
CLEAN_BYTES = 886   PRE_COMMIT = (18529, 1792532652.7161214)
INSTRUMENTED_BYTES = 1430
HOOK_EXIT = 0   HOOK_OUT = ''   HOOK_ERR = ''
RESTORED_BYTES = 886
PRE_COMMIT_AFTER = (18529, 1792532652.7161214)   UNCHANGED = True
--- probe log ---
PROBE-MARKER pwd=/d/网站架构设计/zhuxiang-jiu/backend
PROBE-PY=python
Python 3.12.6
PROBE-PYTHON-RAN
2026-11-04 12:57:28 [WARNING] core.auth: JWT_SECRET 未注入——正使用开发回退密钥(生产必须经环境变量注入)
PROBE-DONE rc-of-helper=0
--- end ---
HOOK_STATUS = {'exists': True, 'installed': True, 'foreign': False,
               'path': 'D:\\网站架构设计\\.git\\hooks\\post-commit', 'size': 886}
```

**四条结论（逐条对应 §9.3 铁律）**：

| # | 结论 | 证据 |
|---|---|---|
| 1 | 仓库根解析 + `cd BACKEND` 成功 | `PROBE-MARKER pwd=/d/网站架构设计/zhuxiang-jiu/backend` |
| 2 | `command -v python` 分支命中（未退化到 `py -3`） | `PROBE-PY=python` |
| 3 | python **真被执行**，helper `main()` exit 0 | `PROBE-PYTHON-RAN` + `PROBE-DONE rc-of-helper=0` |
| 4 | **绝不向终端输出**成立 | `HOOK_OUT = ''`、`HOOK_ERR = ''`——真实钩子的 `>/dev/null 2>&1` 把 `core.auth` 那条 WARNING 完全吞掉（探针日志里能看到它，正是因为它被重定向进了文件） |
| 5 | **绝不干扰既有钩子** | `PRE_COMMIT` 插桩前后 `(18529, 1792532652.7161214)` 完全一致，`UNCHANGED = True`；`RESTORED_BYTES = 886` 证明还原干净 |

> 副作用发现（已回写 §7.1 负载画像）：`import services.bugfix_capture_service` 会连带 import 整条 services 链并触发 `core.auth` 的 JWT_SECRET WARNING。这意味着**每次 commit 都要付一次 Python 解释器冷启动 + 全链 import 的成本**（数百 ms 级）。当前判定为可接受：post-commit 是异步于用户操作的，且 `MAX_FILES=20` 已经限制了后续 diff 处理量。若将来提交延迟变得可感知，第一优化项是把 helper 改成延迟 import（只在真有改动文件时才 import `services`）。

### B.10 P1.5 步骤 6/7 取证：观测面复跑与巡检探针运行时输出

**观测面**（步骤 6）：`GET /api/bugfix/status` + `GET /api/bugfix/accuracy` 均 200，`isolation.tampered == false`，`judged=2 / accuracy=1.0`。

> ⚠️ 这里坐实了 §10.2 步骤 6 早期验收标准的一处**顺序性矛盾**：原文写「`accuracy` 为 `null`（尚无裁决）或 `>= 0.50`」，但步骤 5 的空发布本身就会写入 gate + publish 两条裁决 ⇒ 按 §10.2 从上到下执行，走到步骤 6 时 `judged` 必然 ≥ 2，`null` 根本不可能出现。`null` 只在「跳过步骤 5」时成立。已按实测更正该行。

**巡检探针**（步骤 7）：`patrol-single.ps1` 的 `[2.6/4]` 段单独抽出实跑（避开 L11 的 `ALIYUN_AK_ID` 强依赖），运行时输出：

```
===== [2.6/4] bugfix 学习回路只读断言(设计文档 §9.5, 熔断 F4/F1) =====
  backend = d:\网站架构设计\zhuxiang-jiu\backend  exists=True
  isolation.tampered = False
  accuracy = 1.0 (judged=2)
  [PASS] 硬规则零漂移(tampered=False)
RESULT drift=0  cwd_after_pop=D:\网站架构设计
probe exit=0
```

| # | 结论 | 证据 |
|---|---|---|
| 1 | `$bfBackend` 路径推导正确 | `Join-Path (Split-Path -Parent $DEP) 'backend'` → `…\zhuxiang-jiu\backend`，`exists=True` |
| 2 | 熔断 F4 未触发 | `tampered=False` ⇒ 走 `[PASS]` 分支，`$drift` 未加 |
| 3 | 与步骤 5 的产物吻合 | `judged=2` 正是 gate + publish 两条裁决；`accuracy=1.0` ⇒ F1 的 `<0.50` 告警未触发 |
| 4 | **Push/Pop 对称** | `cwd_after_pop=D:\网站架构设计` = 探针启动目录（**不是** backend）——`Pop-Location` 的正确语义就是还原到 Push 前位置，因此本段不会污染脚本后续 `[3/4]`、`[4/4]` 段的工作目录 |

> 纯语法校验（不执行整个脚本，避开 AK/ECS 依赖）：
> `[System.Management.Automation.Language.Parser]::ParseFile($p,[ref]$null,[ref]$errs)` → **`PARSE_ERRORS=0`**，137 行 / 8048 B。

---

**文档结束。** 本文档与 `zhuxiang-jiu\backend\services\bugfix_*.py`、`routes\bugfix_routes.py`、两份 `test_bugfix_agent_p*.py` 共同构成本模块的完整交付物；其中 §11 风险登记册与 §12 已知限制是本文档的**唯一权威副本**，代码注释中的同类说明以本文档为准。
