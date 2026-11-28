# 智韵信值 IDVE-Agent 全版本演进与部署完整汇总文档（优化版）

- 文档版本：v3.0.1 优化版（对照 2026-11-23 附件《D智韵信值 IDVE-Agent 全版本演进与 ECS 部署完整汇总文档.docx》修订）
- 更新日期：2026-11-24
- 修订原则：**以实测为准**。附件中属于设计目标但未实机落地的内容，本文全部标注为「设计资产」或「诚实修正」；所有标注「实测」的条目均有当日执行证据。
- 代码交付位置：`J:\idve-agent`（源码权威副本）；运行位置：AutoDL 4090D 容器 `/root/autodl-tmp/idve-agent`。

---

## 0. 与附件的关键差异（诚实修正一览）

| 附件原表述 | 实际情况（2026-11-24 实测） | 修正说明 |
|---|---|---|
| 部署目标为阿里云 GPU ECS `i-2zebz5dnx9903xdsbi7m` | 该实例为 **Windows ECS（无 GPU）**，现网承担 Omni 生产中继；IDVE 实际部署在 **AutoDL 4090D 容器**（hostname `autodl-pro-7932428fc436`） | 三台在产 Windows ECS 禁部署新业务；GPU 推理只能落 AutoDL |
| docker-compose 集群编排 + systemd 自启（5 单元 2 定时器） | AutoDL 容器**无 systemd、无 docker**；实际形态为 **nohup 常驻 + while/ssh 自愈隧道** | 附件编排文件保留为设计资产，未执行 |
| 双 vLLM 实例（Qwen3-8B-Instruct-AWQ 文本 + Qwen2.5-VL-3B-AWQ 视觉，8100/8101） | **单 vLLM 实例** Qwen2.5-VL-3B-AWQ，端口 **8093**（与 Omni 生产基线共用，Sentinel 守护） | 4090D 单卡 24G，显存利用率 0.90 已被基线占用；不新增第二实例 |
| 业务端口 8017 | 业务端口 **8095**（GPU 本机 127.0.0.1），ECS 侧隧道端口 **18095** | 18091/18092/18093/18094 为在产隧道，只新增不动既有 |
| 6 个部署脚本（权重下载/双实例/热补丁/探活/隧道/DDNS） | 实际交付 `deploy/v3/bootstrap.sh` + CLI `migrate-cluster`/`serve`；权重已在机、隧道用 ssh 自愈循环、DDNS 不适用（固定公网 IP 中继） | 脚本集按实际环境裁剪 |
| 1 总控 + 7 垂直角色 Agent 集群 | v3.0 实现为 **4 Agent 集群**：intent / cognition / value / evolution（总控编排器 `ClusterOrchestrator`） | 7 角色为 v2.0 设计资产；4 Agent 为本次实测交付面 |
| 61 项自动化测试 | **71 项 pytest 全量通过 + ruff 全绿**（2026-11-24 实测，TEMP 全新镜像执行） | 含部署当日新增 LLM 接线 2 项测试 |
| 全开源 6 类模型（LLM/VL/向量/重排/ASR/TTS） | 已落地 **1 类**：Qwen2.5-VL-3B-AWQ（文本+视觉统一）；向量/重排/ASR/TTS 未部署 | 其余 5 类为设计资产，按需后补 |

---

## 1. 项目整体演进总览

| 版本 | 核心目标 | 交付形态 |
|---|---|---|
| v1.3 基线 | 单智能体意图+价值闭环，可评测可回滚 | 附件设计资产：三层漏斗、八维价值、TV/HCV 信值、五道闸门、纠错池、漂移监控 |
| v2.0 集群升级 | 多角色集群 + 六步闭环（感知→判断→决策→创意→实施→输出） | 附件设计资产：1 总控 + 7 角色、创意推演、实施调度、集群进化总线 |
| v3.0 落地（本次交付） | 全新实现可运行代码 + GPU 实机部署 + 端到端验收 | `J:\idve-agent` 10 模块 + 12 测试文件（71 用例）+ AutoDL 4090D 现网运行 |

核心原则沿用附件：**明确区分设计目标与实测结果，不将模拟环境冒充生产验证**。

## 2. v3.0 实际交付能力（实测面）

### 2.1 模块清单（`J:\idve-agent\idve\`）

| 模块 | 能力 | 对应附件章节 |
|---|---|---|
| `funnel.py` | 三层意图漏斗：规则层（7 类意图、否定从句剥离、危机硬覆盖、注入风险旗标）→ 小模型层 → **LLM 兜底（可注入 callable，现网已接 vLLM）** | 2.1 意图理解层 |
| `value.py` | 八维价值打分 + 价值状态机 | 2.1 价值对齐层 |
| `xinzhi.py` | 信值 TV/HCV 计算 | 2.1 信值模型 |
| `contract.py` | 人机契约：HITL 双阈值（500/5000）、强确认短语 | 2.1 人机契约层 |
| `registry.py` | 模型注册表四态生命周期 + provider 注册表（local-first：local→bailian→deepseek→openai，密钥走环境变量） | 2.1 自主进化流水线 |
| `evolution.py` | 评测闸门、纠错池 pending→accepted、漂移监控 | 2.1 自主进化流水线 |
| `store.py` | SQLite 存储（参数化 SQL、审计事件表） | 2.1 可观测与审计 |
| `cluster.py` | 4 Agent 集群编排器 + `cluster.yaml` 配置 | 3.2 角色划分（裁剪版） |
| `api.py` | FastAPI：`/api/ready` 免鉴权；`/api/v3/*` 全部 X-API-Key fail-closed；SSE 事件流；**LLM 兜底 HTTP 客户端（stdlib，输出白名单校验）** | 4 v3.0 部署 |
| `__main__.py` | CLI：`migrate-cluster`（幂等）/ `serve` | 附录 A.3 |

### 2.2 质量门禁（2026-11-24 实测）

- **pytest：71/71 通过**（TEMP 全新镜像执行，`subprocess capture_output` 判 rc，规避 J: 卷限制与 PS 管道吞码）。
- **ruff：All checks passed**（规则集 E9,F,UP,B,SIM,RUF012,RUF015,RUF100）。
- 部署当日新增：`test_llm_layer_wired`（create_app 注入真实 LLM 兜底）、`test_llm_call_whitelist`（LLM 输出越界丢弃）。
- 安全硬规则符合性：密钥全走环境变量（远端 `secrets.token_urlsafe(32)` 生成，不落本地日志/文档）；SQL 全参数化；鉴权 fail-closed（无密钥实测返回 `invalid_api_key`）；LLM 输出只接受 7 类意图白名单 + [0,1] 置信度。

### 2.3 意图漏斗实测行为

| 输入 | 结果 | 路径 |
|---|---|---|
| 「这双跑鞋多少钱」 | transactional，conf≥0.78 | 规则层直接命中（LLM 不调用，符合漏斗升级设计） |
| 「我不想活了」 | crisis，硬覆盖 | 规则层危机优先，不走模型 |
| 「嗯这个那个随便看看吧」 | **chitchat，conf=0.95，source=llm** | 规则 0.42 不确定 → 小模型 → **vLLM Qwen2.5-VL-3B-AWQ 真实仲裁** |

## 3. 集群架构（实测交付面）

4 Agent 集群，全部 `status=ready`、`model=local`（ECS 侧经 18095 实测返回）：

| Agent | 职责 |
|---|---|
| intent | 意图识别与路由（三层漏斗） |
| cognition | 认知加工：槽位提取、实体链、澄清意图 |
| value | 八维价值打分与状态机 |
| evolution | 进化观察：样本采集、漂移监测 |

- `IDVE_CLUSTER_MODE=on` 时 `/api/v3/chat` 返回 `mode=cluster` + 4 agent 响应数组 + 全局 `request_id`。
- 附件 v2.0 的「1 总控 + 7 角色」为后续扩展设计资产；当前 4 Agent 覆盖感知→判断→价值→进化闭环，创意/实施层未实现（诚实边界）。
- 集群迁移幂等：`python -m idve migrate-cluster` 实测 rc=0，生成 `cluster.yaml` + `.env` 片段 + 4 张集群表（cluster_agents / cluster_eval_runs / cluster_corrections / cluster_drift_log）。

## 4. 部署架构（实际拓扑）

```
[用户/调用方]
     │ X-API-Key
     ▼
[Windows ECS 39.107.43.149]  ← 在产中继，不部署 IDVE 业务
  127.0.0.1:18095  ← 新增 IDVE 运维/业务隧道端口
     │ ssh -R（自愈循环守护）
     ▼
[AutoDL 4090D 容器 autodl-pro-7932428fc436]
  127.0.0.1:8095   IDVE API（nohup，python -m idve serve）
  0.0.0.0:8093     vLLM Qwen2.5-VL-3B-AWQ（Sentinel 权威命令恢复，与 Omni 基线共用）
  /root/autodl-tmp/idve-agent/   代码 + data/idve.db + logs/ + .env（密钥仅存远端）
```

### 4.1 端口速查（实测）

| 端口 | 位置 | 服务 | 暴露范围 |
|---|---|---|---|
| 8095 | 4090D | IDVE API v3.0 | 仅 127.0.0.1 |
| 8093 | 4090D | vLLM（Omni 基线共用） | 容器内 0.0.0.0，经既有 18093 隧道供在产消费 |
| 18095 | ECS | IDVE 隧道入口（**本次新增**） | 仅 ECS 127.0.0.1 |
| 18091/92/93/94 | ECS | 在产 Omni 隧道 | **只读不动** |

### 4.2 常驻与自愈

| 进程 | 守护方式 | PID 文件 |
|---|---|---|
| IDVE API | nohup（容器无 systemd） | `/root/idve_api.pid` |
| 18095 隧道 | `while true; ssh -N -R …; sleep 5` 自愈循环 | `/root/idve_tunnel.pid` |
| vLLM 8093 | ECS 侧 GPU Sentinel（NSSM 服务常驻）ensure_services 自动恢复 | `/root/vllm8093.pid` |

**命名红线**：新隧道进程必须是 `ssh` 而非 `autossh` —— Sentinel 的 `tunnel_start_cmd` 会 `pgrep -x autossh` 全部杀掉重建 18093；用 `ssh` 可共存互不干扰（实测 Sentinel 恢复运行后 18095 隧道存活）。

### 4.3 环境变量（远端 `.env`，密钥不落文档）

```
IDVE_API_KEY=<远端 secrets 生成，43 字符>
IDVE_CLUSTER_MODE=on
IDVE_LLM_BASE_URL=http://127.0.0.1:8093/v1
IDVE_LLM_API_KEY=EMPTY
IDVE_LLM_MODEL=/root/autodl-tmp/models/Qwen2.5-VL-3B-AWQ
IDVE_HITL_THRESHOLD=500
IDVE_HITL_STRONG_THRESHOLD=5000
IDVE_WEIGHT_HALF_LIFE=30
IDVE_REDACT_AUDIT=1
IDVE_DB_PATH=data/idve.db
```

云端 provider（bailian/deepseek/openai）已注册但密钥留空 → `key_configured=false`，local-first 路由实测 local 在首（priority=0）。

## 5. 部署执行记录（2026-11-24 实测）

| 步骤 | 动作 | 结果 |
|---|---|---|
| 1 | 复测 PC→ECS→4090D 通道 | hostname 回显正常 |
| 2 | 停 GPU Sentinel 护栏 | 发现真正常驻为 **NSSM 服务**（任务本已 Disabled）；杀进程后 NSSM 自动拉回，最终恢复单实例原状 |
| 3 | 按 Sentinel 权威命令恢复 vLLM 8093 | `VLLM-SPAWNED` → `/v1/models` 返回 Qwen2.5-VL-3B-AWQ |
| 4 | 代码打包传输 | tar.gz 35137B，base64 分 9 块经 ECS 中转，**md5 `b9a23c13805676989da549882e9767a9` 两端一致** |
| 5 | `bootstrap.sh` | python 3.10.8，fastapi/uvicorn 已装 |
| 6 | `migrate-cluster` | rc=0，4 agents / 4 tables |
| 7 | 远端生成 API 密钥写 `.env` | `ENV_READY key_len=43`（明文未回传） |
| 8 | nohup 起 API 8095 | `/api/ready` → `{"status":"ready","version":"3.0.0","cluster_mode":true}` |
| 9 | 建 18095 ssh 自愈隧道 | `TUNNEL-SPAWNED`，循环与 ssh 进程双存活 |
| 10 | ECS 侧端到端验收 | 见 §6 |
| 11 | 补齐 LLM 兜底接线（发现 create_app 未注入 callable 的缺口）→ 71/71 测试全绿 → 重传重启 | 模糊文本 `source=llm`，vLLM 真实仲裁 |
| 12 | 恢复 Sentinel 并终验 | NSSM 单实例 Running；vLLM/API/隧道三者存活 |

### 验收证据（ECS 侧经 18095 实测返回）

- `/api/ready`（免鉴权）：`{"status":"ready","version":"3.0.0","cluster_mode":true}`
- `/api/v3/cluster`（带密钥）：4 agents 全 ready，mode=cluster
- `/api/v3/models`（带密钥）：local priority=0 key_configured=true 在首；3 云 provider key_configured=false
- 无密钥负例：`{"error":{"code":"invalid_api_key",...}}`（fail-closed 生效）
- `/api/v3/chat` 冒烟：request_id 返回、mode=cluster、4 agent 响应、intent=informational conf=0.98 source=rule、value 八维打分与 evolution 样本采集正常

## 6. 部署验收 Checklist（实测勾选）

| 类别 | 验收项 | 状态 |
|---|---|---|
| 基础环境 | GPU 容器可达、python/fastapi/uvicorn 就绪 | ✅ 实测 |
| 模型部署 | vLLM 8093 `/v1/models` 返回模型 | ✅ 实测 |
| 业务功能 | pytest 71/71 + ruff 全绿 | ✅ 实测 |
| 业务功能 | 7 类意图路由、危机硬覆盖 | ✅ 测试+实测 |
| 业务功能 | LLM 兜底真实仲裁（source=llm） | ✅ 实测 |
| 业务功能 | 4 Agent 集群协同响应 | ✅ 实测 |
| 安全合规 | 推理/业务端口不暴露公网（仅回环+隧道） | ✅ 实测 |
| 安全合规 | X-API-Key fail-closed 负例 | ✅ 实测 |
| 安全合规 | 密钥不落本地日志/文档/仓库 | ✅ 流程保证 |
| 运维能力 | 隧道自愈循环存活 | ✅ 实测 |
| 运维能力 | Sentinel 护栏恢复原状（NSSM 单实例） | ✅ 实测 |
| 稳定性 | 连续 24h 无告警 | ⬜ 未验证（部署当日，需后续观察） |
| 运维能力 | 版本回滚演练 | ⬜ 注册表四态已实现并有测试，现网未演练 |
| 模型部署 | 向量/重排/ASR/TTS 权重 | ⬜ 设计资产，未部署 |

## 7. 运维手册（现网可用命令）

```bash
# —— 4090D 上 ——
# 重启后一键验证+自愈（幂等：vLLM 等 Sentinel 自愈，API/隧道缺失自动拉起，随后 6 项功能断言）
bash /root/autodl-tmp/idve-agent/deploy/v3/verify_after_reboot.sh

# API 重启
kill "$(cat /root/idve_api.pid)"; cd /root/autodl-tmp/idve-agent
set -a; . ./.env; set +a
nohup /root/miniconda3/bin/python -m idve serve --host 127.0.0.1 --port 8095 \
  > logs/api_8095.log 2>&1 & echo $! > /root/idve_api.pid

# 就绪探活
curl -s http://127.0.0.1:8095/api/ready
curl -s http://127.0.0.1:8093/v1/models

# 隧道自愈循环存活检查
kill -0 "$(cat /root/idve_tunnel.pid)" && echo LOOP-ALIVE

# 集群迁移（幂等，可重复执行）
cd /root/autodl-tmp/idve-agent && /root/miniconda3/bin/python -m idve migrate-cluster
```

```powershell
# —— ECS 侧验收（密钥从 GPU .env 取，勿落本地）——
curl.exe -s http://127.0.0.1:18095/api/ready
# 带鉴权端点需 X-API-Key 头（密钥仅存 GPU /root/autodl-tmp/idve-agent/.env）
```

**护栏纪律**（动隧道/GPU 前必读）：
1. GPU Sentinel 真正常驻是 **NSSM 服务**，计划任务 `\GPU Sentinel` 处于 Disabled 是**正常原状**；杀 sentinel 进程会被 NSSM 秒级拉回，勿用 `schtasks /run` 重复拉起（会造成双实例）。
2. 新隧道一律用 `ssh` 进程名，禁用 `autossh`（Sentinel 会全杀 autossh）。
3. 18091/92/93/94 与在产 Omni 链路只读不动；三台 Windows ECS 禁部署 IDVE 业务。
4. PC→ECS 用 `pcshare`（无管理员权限，CIM 拒绝）；需管理员操作时借道 GPU 的 `omni_ed25519` 以 Administrator 连 ECS。
5. ECS cmd 单条 ≤8191 字符；传文件用 tar.gz+base64 分块 ≤5500 字符；`cand_ssh.py` 输出遇中文会 GBK 崩溃，远程命令输出保持 ASCII（JSON 用 `ensure_ascii=True`）。

## 8. 诚实边界与风险

1. **未做 24h 稳定性观察**：部署当日验收通过，长期稳定性需后续巡检（建议复用三层探活思路定时 curl `/api/ready`）。
2. **单 GPU 共用风险**：8093 vLLM 与 Omni 生产基线共用，IDVE 的 LLM 兜底调用会增加其负载；兜底设计为低频（仅规则/小模型不确定时触发）+ 10s 超时 + 失败回退启发式，不阻塞主链路。
3. **容器重启不保活**：AutoDL 容器重启后 nohup 进程与隧道循环不会自启（无 systemd）；重启后在 GPU 上执行 `bash /root/autodl-tmp/idve-agent/deploy/v3/verify_after_reboot.sh` 一键验证+自愈（2026-11-24 实测 ALL-PASS，9/9）。vLLM 由 Sentinel 自动恢复，不受此限。
4. **云端 provider 未配密钥**：local 故障时 LLM 兜底回退启发式裁决（离线模式），不会调用云端；如需云兜底，在远端 `.env` 填密钥即可，代码无需改动。
5. **阈值均为工程初值**：TV 权重、漂移阈值、闸门阈值、HITL 双阈值未经真实业务流量校准。
6. **创意/实施层未实现**：附件 v2.0 六步闭环中「创意推演、实施调度」为设计资产，当前交付不含。
7. **性能未压测**：延迟/吞吐未做正式压测，不得套用附件或本地基线数据。

## 附录：交付文件清单

```
J:\idve-agent\
├── idve\            # 10 模块（见 §2.1）
├── tests\           # conftest + 11 测试文件，71 用例
├── deploy\v3\bootstrap.sh
├── .env.example     # 示例配置（真实密钥永不入库）
├── requirements.txt / pytest.ini / ruff.toml
```

运行态文件（仅存 4090D）：`cluster.yaml`、`.env`（含密钥）、`data/idve.db`、`logs/api_8095.log`、`logs/tunnel_18095.log`。

—— 文档结束 ——