# TRAE 云地协同 V4.3 可靠性升级与验收报告

- 升级日期：2026-11-23（UTC+8）
- 升级范围：四机（pc-main / ecs-a / ecs-b / ecs-c）两套协同体系（V4.2 trae-module 主链路 + trae_agent 观测面）
- 触发来源：2026-11-23 运行可靠性检查发现的 5 个关注问题
- 升级原则：最小锚点改动、fail-closed、备份先行、四机同源、只读取证不动业务
- 配套前序：UnicodeDecodeError 修复（同日早时段，已四机验收，本报告问题 5 复核）

---

## 一、五个关注问题的处置结论（总览）

| # | 问题 | 处置策略（用户裁定） | 结果 |
|---|---|---|---|
| 1 | 金丝雀 SLA 失效：实测往返 ~100s，旧 8s SLA 不可达 | 修订 SLA 口径、保留观测 | **已闭环** |
| 2 | diff 861 条 ECS_ONLY 噪音（pip/lint 依赖、taro 缓存） | 加入 exclude_dirs 忽略 | **已闭环** |
| 3 | Redis 不可达时审计盲区（事故改进项 #4） | syncd/gate/daemon 本地兜底日志 | **已闭环并故障注入实测** |
| 4 | Redis 共因单点（JuiceFS 元数据 + 协同键空间共用 db5） | 仅出高可用评估，不改架构 | **方案见第六章，长期项** |
| 5 | 子进程 UnicodeDecodeError | 前序已修复，本次复核 | **复核通过** |

未纳入本次：主动告警计划任务（monitor_keyspace 周期化）、公网 IP 漂移看门狗——用户本轮未勾选，monitor_keyspace.py 已存在且实测 rc=0，后续注册计划任务即可启用，无开发缺口。

---

## 二、问题 1：金丝雀 SLA 口径修订

### 根因（取证）
- `ta_guard.ps1` Canary 模式的 `roundtrip_ms` 是「PC 写 canary → 轮询等待 ECS ack」的墙钟耗时（轮询间隔 500ms，deadline=`canary_timeout_sec=120`）。
- ECS 侧 daemon 为 5 分钟周期任务，ack 还要经 SFTP 反向隧道传播，因此实测往返稳定在 97–102s。
- 旧 `lag_sla_ms=8000`（8s）是 P: 双向挂载、单机时代的指标，在「5 分钟轮询 + SFTP」架构下物理不可达，导致 fleet 巡检恒判 SLA 超标，指标失去意义。

### 改动（ta_config.json，3.12.0 → 3.13.0）
| 键 | 旧值 | 新值 | 理由 |
|---|---|---|---|
| `sync.lag_sla_ms` | 8000 | **180000**（3 分钟） | 覆盖 5 分钟 daemon 轮询 + SFTP 传播的健康往返，留足余量 |
| `evolve_bounds.lag_sla_ms` | [3000, 20000] | **[120000, 240000]** | 自动进化边界同步放宽，否则 R2/R3 调整会被旧上界 20s 钳回 |

### 验收
- 三 ECS 经 daemon step-0 自更新，实测本地 ta_config 均为 `version=3.13.0 / lag_sla_ms=180000`。
- 金丝雀任务保留（tra_agent_canary_pc，30 分钟周期，Last Result=0），继续作为 ECS 跨隧道应答活性观测；真实活性以 V4.2 Redis 心跳（秒级）为准。

---

## 三、问题 2：diff 噪音消除

### 根因（取证）
861 条 ECS_ONLY 中 860 条集中在 `zhuxiang-jiu/backend/` 下的 `.lint_libs`、`.pip_libs`（ECS 侧 ruff/python 依赖安装产物），另 1 条为 `taro-app/.home`（Taro 本地缓存）。均为 ECS 本地构建态文件，不回传 PC 是设计行为，不是漂移，但持续污染 diff 报告。

### 改动（ta_config.json `guard.exclude_dirs`）
新增三个目录名：`.lint_libs`、`.pip_libs`、`.home`。该规则在 RemoteManifest 枚举（rclone `--filter '- <dir>/'`）与 Diff 分类两处同时生效，从源头跳过，不影响任何真实源码的漂移检测（真实源码不在这三个目录名下）。

### 验收（05:06 / 05:13 两轮实测收敛）
- 三 ECS 自更新后 `exclude_dirs` 均含新三项。
- **依赖/缓存噪音归零**：05:06 报告中 `.pip_libs`/`.lint_libs`/`.home` 三类 ECS_ONLY = 0（升级前为 860 条）。
- **diverged=0**：本轮升级的 5 个文件在 05:06 报告中已全部从 DIVERGED 收敛为 SAME。
- PC manifest 任务 05:11 轮 rc=0，新清单 8380 文件，任务健康（早前 267009=0x41301 仅为「运行中」状态码，非错误）。

### 残留 316 条 ECS_ONLY 的定性（非本次升级问题，非损坏）
05:06 报告仍有 316 条 ECS_ONLY，经逐条取证定性为 **ECS 侧真实存在、PC 工作区本就没有的后端源码**（`backend/routes` 128、`repositories` 96、`storyboards` 31、`core` 25、`scripts` 19 等）：
- PC 磁盘 `D:\网站架构设计\zhuxiang-jiu\backend\` 实际只有 `.deps/services/sv73_videos` 等目录，**物理上不存在** routes/repositories/core，故不是清单漏枚举，而是 ECS 上开发、尚未回传 PC 的源码。
- 这是「ECS 可直接写 J:、PC 经 syncd 单向同步」拓扑的预期产物，与本次 exclude 改动无关，`diverged=0` 证明两侧同名文件内容零冲突。
- 处置建议（不在本次范围）：若需 PC 也持有这些源码，走正常的 ECS→J:→PC pull 流程或 git 归并，不应靠 diff 忽略规则掩盖真实源码差异。

---

## 四、问题 3：Redis 不可达本地兜底日志（核心可靠性增强）

### 根因（对应 2026-11-22 IP 漂移事故改进项 #4）
审计通道 `jfs:audit:collab` 与 JuiceFS 元数据共用同一 Redis db5。Redis 不可达时，`audit()` 的 `rpush` 抛异常，而 daemon/gate/syncd 各异常分支普遍是 `except: pass`，导致断联窗口 PC 侧零留痕（事故复盘 §3 已记录该盲区）。

### 改动（V4.2 trae-module，4 个文件，四机同源）
1. **common.py**
   - 新增 `fallback_log(line)`：把审计行追加到本机 `local_ops_dir()/audit-fallback.log`（PC=`D:\ops\trae-module`，ecs-a=`E:\ops\trae-module`，b/c=`C:\ops\trae-module`），纯本地盘、不依赖 J:/Redis；文件超 1 MiB 自动保留尾部 512 KiB，自身永不抛异常。
   - 改造 `audit()`：`rpush/ltrim` 包 try/except，Redis 故障时自动转 `fallback_log`，保证「审计永不静默丢失」且 audit 调用方无感知。
2. **daemon.py**：新增 `_local_fallback()`；心跳、resume、scheduler 三个循环的 `except: pass` 全部替换为「先 audit，失败则本地兜底」，并把异常信息从仅类名扩充为 `类型: 消息`。
3. **gate.py**：`on_any_event` 与 `_handle` 的 redis-down 两处 `except: pass` 同样接入兜底。
4. **syncd.py**：主循环 sync-cycle-error 分支接入兜底，并补 `import json`。

### 分发与验证
- 权威源 `D:\网站架构设计\zhuxiang-jiu\deploy\trae-module` → PC 运行副本（SHA16 一致）；三 ECS 用云助手纯 ASCII 锚点补丁（11 个锚点全部唯一命中、fail-closed 计数校验、py_compile 门禁、.bak-fb- 时间戳备份），保留各机行尾/MT 变体。
- 四模块 POST16：三 ECS 完全一致，gate.py 与 PC 完全一致（`4E6D5659B654C2BB`）。
- **故障注入实测（四机全过）**：构造 `DeadRedis`（rpush/ltrim 恒抛 ConnectionError），调用 `audit()`，断言 `audit-fallback.log` 生成且内容为合法 JSON、字段正确；测试后自动清理日志。
  - pc-main：ALL FALLBACK TESTS PASSED
  - ecs-a：ECS-FALLBACK-OK `E:\ops\trae-module\audit-fallback.log`
  - ecs-b：ECS-FALLBACK-OK `C:\ops\trae-module\audit-fallback.log`
  - ecs-c：ECS-FALLBACK-OK `C:\ops\trae-module\audit-fallback.log`
- 四机常驻进程均已重启加载新代码（PC gate/syncd、ECS TraeModuleAgent 各 1 个 headless 进程，新 PID）。

---

## 四·补、IP 漂移看门狗落地（事故复盘改进项 #3）

### 目标
把「PC 移动宽带公网 IP 漂移」和「Redis 6380 不可达」从靠偶然发现的隐性故障，变成周期性、可观测的本地告警事件。**PC 专属**（ECS 为固定公网 IP，不运行）。

### 组件
- 脚本：`zhuxiang-jiu/deploy/trae-module/ip_drift_watchdog.ps1`（权威源，纯 ASCII），运行副本 `D:\ops\trae-module\ip_drift_watchdog.ps1`（SHA16 `2CABD0EA09C6E5A0`）。
- 计划任务：`\TraeIpDriftWatchdog`，LogonTrigger + 5 分钟周期（P3650D）、Hidden、IgnoreNew、ExecutionTimeLimit=PT5M，InteractiveToken 以 ccvcc 运行。
- 运行态（纯本地盘，不依赖 J:/Redis——否则 Redis 挂时看门狗也失明）：
  - `ip-watch-state.json`：最近一次公网 IP、时间戳、6380 可达标志。
  - `ip-watch-alerts.log`：分级告警，超 256 KiB 自动保留尾部 400 行。

### 检测逻辑与退出码
1. 三端点（ipv4.icanhazip / api.ipify / ipv4.ifconfig.me）依次用 `curl.exe -4` 取公网 IPv4，首个合法值生效，全失败 → `IP_UNKNOWN`，exit 2。
2. 与 state 中上次 IP 比对：不同 → `IP_DRIFT`（含 old/new，提示核查安全组白名单）；首次 → `IP_BASELINE`；相同 → `IP_STABLE`。
3. .NET TcpClient 5s 超时预检 `39.107.43.149:6380`：不通 → `REDIS_UNREACHABLE`。
4. 漂移或不可达 → exit 1；全绿 → exit 0。

### 验收（三场景干跑 + 计划任务实跑）
| 场景 | 注入方式 | 实测事件 | 退出码 |
|---|---|---|---|
| 正常 | 真实探测 DryRun | IP_BASELINE + REDIS_REACHABLE | 0 |
| IP 漂移 | state 预置旧 IP 1.2.3.4 | `IP_DRIFT old=1.2.3.4 new=111.17.28.249`，state 自动更新 | 1 |
| 端口不可达 | 探测未开放的 6379 | `REDIS_UNREACHABLE target=...:6379`，state 标 redis_reachable=false | 1 |

计划任务注册后实跑 Last Result=0，state 由任务在 5:51:12 更新（IP=111.17.28.249、redis_reachable=true），稳定态不产生告警（仅首次基线入 alerts）。

### 踩坑与处置
首次注册任务返回 -196608（0xFFFD0000）、无产出。根因：任务 XML 以 UTF-16 注册时，Arguments 中的中文路径 `D:\网站架构设计\` 被错误解码为乱码，任务找不到脚本（PS 5.1 GBK 解码陷阱的又一例）。处置：运行副本落到纯 ASCII 路径 `D:\ops\trae-module\`，任务仅引用英文路径后即 RC=0。

---

## 四·补二、Redis 键空间巡检计划任务落地（事故复盘改进项 #2）

### 目标
把心跳超龄、在持锁无 TTL、队列积压等异常从「人工偶尔跑 monitor」变成周期自动巡检，rc=1 即异常信号。**PC 侧**巡检（只读，覆盖四机视角，因为 Redis 是协同中枢）。

### 组件（全部纯 ASCII 路径）
- 探针：`monitor_keyspace.py`（权威源 `deploy/trae-module/`，运行副本 `D:\ops\trae-module\monitor_keyspace.py`，SHA16 `67901222DF28D869`）。只读 PING/GET/TTL/HGETALL/LLEN/SCAN，不写任何键。
- 包装：`D:\ops\trae-module\run_monitor_keyspace.ps1`（纯 ASCII），强制 UTF-8 输出（探针含中文）、调 `--audit 0` 精简输出、把结果按时间块追加到 `monitor-keyspace.log`（>512 KiB 留尾 600 行）、**透传探针退出码**。
- 计划任务：`\TraeKeyspaceMonitor`，LogonTrigger + 5 分钟周期（P3650D）、Hidden、IgnoreNew、PT5M、ccvcc InteractiveToken。

### 退出码语义
- 0 = 正常（四机心跳新鲜、锁均有 TTL、队列无积压）。
- 1 = 异常（Redis 不可达 / 心跳缺失或超 `--max-age`（默认 120s）/ 在持锁无 TTL）。

### 验收
| 项 | 实测 | 结果 |
|---|---|---|
| 单次巡检 | 八锁 owner/fence/ttl 全列出，四机 hb_age 17.4/2.3/19.9/26.4s，队列 0，结论 OK | rc=0 |
| 失败注入 | `--max-age 1` 强制心跳超龄，输出 `ANOMALY: 心跳超龄…` 四机 | rc=1（告警路径有效） |
| 中文编码 | monitor-keyspace.log 中文正常无乱码 | ✅ |
| 计划任务实跑 | 注册即触发 Last Result=0，Arguments 纯 ASCII 无乱码 | ✅ |
| 自动周期 | 6:05 自驱运行 rc=0，日志自动追加第 3 块，无人工干预 | ✅ |

至此事故复盘（2026-11-22）改进项 #2（主动告警巡检）、#3（IP 漂移看门狗）、#4（本地兜底日志）全部落地；#1（安全组宽段）事故当时已修复，#5（恢复 runbook）见本报告与记忆，#6（回滚抽样）、#7（Redis HA）、#8（手册 RPC 描述修订）为后续项。

---

## 五、问题 5：UnicodeDecodeError 复核

前序修复（GBK 解码 + errors="replace"，覆盖 cli.py schtasks 与 syncd.py robocopy 两处 subprocess.run）复核：
- PC 运行副本两文件 `encoding=SUBPROC_ENCODING` 补丁均在。
- PC `doctor` 8/8 pass，无任何 UnicodeDecodeError 输出。
- 三 ECS 前序已四机验收，本轮未回退。

---

## 六、问题 4：Redis 共因单点高可用评估（不改架构，长期项）

### 现状事实（实测）
- 实例：Redis 7.4.11，**standalone 单机模式**，部署在 ecs-a（39.107.43.149），TLS，监听 6380（本机 6381）。
- 负载极轻：used_memory 仅 **11.12 MiB**，协同键空间规模小（锁 8、心跳 4、审计 list 上限 20000）。
- 共因关系：JuiceFS `jfs-bite-cloud` 元数据引擎与协同键空间同库 db5，单实例失联会同时打击文件系统与协同系统，且审计同库导致故障期失去留痕（问题 3 已补齐本地兜底这一短板）。

### 三个候选方案与取舍

| 方案 | 做法 | 优点 | 代价/风险 | 适配度 |
|---|---|---|---|---|
| A. Redis Sentinel 哨兵（1主2从+3哨兵） | ecs-a 主，ecs-b/c 各起一从 + 哨兵，自动故障转移 | 官方成熟、自动 failover、改造成本中等 | Windows 无官方 Redis，当前为 MSYS 移植版，主从+哨兵在 Windows 移植栈的运维成熟度低；三盒任一宕机仲裁受限 | 中 |
| B. 协同与元数据**拆库**（优先推荐的第一步） | 协同键空间迁移到独立 Redis 实例/独立 db，与 JuiceFS 元数据物理隔离 | 直接消除「一断俱断」的共因放大；改动面小（仅 common.redis_client 的 db 编号/连接） | 需新增一个 Redis 进程；不解决单实例自身可用性 | **高（建议先做）** |
| C. 外部托管 Redis（云数据库 Redis 版） | 买阿里云 Redis，双副本/集群 | 免运维、自带高可用与备份 | 增加持续成本、出网依赖、TLS 与白名单改造；与现有移动宽带 IP 漂移问题叠加 | 中低 |

### 推荐演进路径（不在本次实施）
1. **第一步（低成本高收益）**：方案 B 拆库——协同键空间独立实例，故障域与 JuiceFS 解耦。11MB 数据量迁移近乎零成本。
2. **第二步（按可用性要求）**：对协同库做 Sentinel 或直接上云托管；元数据库维持现状（JuiceFS 自身有对象存储后端，元数据丢失可重建）。
3. 本次已落地的本地兜底日志（问题 3）在任何 HA 方案下都应保留，作为网络分区/脑裂场景的最后证据面。

### 不本次改动的理由
生产 Redis 变更属高风险操作，当前单机负载极低且已有 IP 白名单宽段修复 + 本地兜底，单点的实际故障影响已被显著收敛；HA 改造应单独立项、安排停机窗口与回滚预案。

---

## 七、升级后全量验收结果

| 验收项 | 口径 | 结果 |
|---|---|---|
| 四机心跳 | hb_age 全部 < 600s，ver=4.2.0 | ✅ pc 21.8s / ecs-a 31.6s / ecs-b 3.8s / ecs-c 9.8s |
| PC doctor | 8/8 pass，无解码异常 | ✅ |
| ta_config 版本 | 三 ECS 自更新到 3.13.0 | ✅ 三机均 3.13.0 / lag 180000 / exclude 含新三项 |
| SLA 口径 | lag_sla_ms 与进化边界一致 | ✅ 180000 ∈ [120000,240000] |
| diff 噪音 | 依赖/缓存三类归零、diverged=0 | ✅ pip_libs/lint_libs/.home=0，5 升级文件收敛 SAME |
| 兜底日志 | 四机故障注入实测 | ✅ 4/4 FALLBACK-OK，日志合法、已清理 |
| 代码同源 | 四模块分发哈希 | ✅ 三 ECS POST16 一致，gate 与 PC 一致 |
| 常驻进程 | 四机 headless 进程存活 | ✅ 各 1 个，新 PID，无控制台窗 |
| 语法门禁 | 四模块 py_compile | ✅ 全过 |
| 备份 | 配置与代码均可回滚 | ✅ ta_config TEMP 备份；ECS .bak-fb-* 与 .bak-* 留存 |

### 残留观察项（非阻塞，已定性）
1. diff 剩余 316 条 ECS_ONLY 是 ECS 侧 backend 真实源码（routes/repositories/core 等），PC 工作区物理不存在这些目录，属 ECS 开发未回传的拓扑常态、`diverged=0` 无冲突；不是升级引入，不能用忽略规则掩盖，需回传时走 ECS→J:→PC pull 或 git 归并。
2. 主动告警两半均已落地：**IP 漂移看门狗 `\TraeIpDriftWatchdog`**（第四章·补）与 **Redis 键空间巡检 `\TraeKeyspaceMonitor`**（第四章·补二），均 5 分钟周期、Hidden、纯 ASCII 路径，实测 rc 正确、自动调度正常。
3. Redis HA 为长期项，按第六章路径单独立项（推荐先做协同/元数据拆库）。

---

## 八、回滚方法

- **ta_config.json**：PC 权威源备份在 `%TEMP%\v42-deploy\ta_config.bak-20261123042543.json`；回滚后 daemon step-0 会自动把旧版分发回三 ECS。
- **trae-module 四模块**：三 ECS 本地有 `.bak-fb-<时间戳>`（本轮）与 `.bak-<时间戳>`（unicode 轮）；PC 权威源可用 git/备份还原。回滚后重启对应计划任务即可。
- 兜底日志机制为纯增强（仅在异常路径写本地文件），即使保留也不影响正常流程，无需紧急回滚。

---

## 九、事故改进项 #5 / #6 闭环（2026-11-23 追加）

### #5 标准恢复 runbook 固化
- 交付：`zhuxiang-jiu/deploy/trae-module/RUNBOOK_ip_drift_recovery.md`（v1.0），把 2026-11-22 事故的实际处置流程固化为 9 步标准动作：触发条件（两个看门狗告警）→ 确认真实公网 IP → 预检 6380 → 安全组对齐移动宽段（SGAuth/SGRevoke + 回读断言）→ 重新认领 8 模块 → 验证 push 恢复 → 三重终验（monitor rc=0 + 四机心跳 + 根目录差集）→ 回滚核查 → 安全边界。
- 每步带**判定标准**（如 `VERIFIED: rule is gone` 才算删除成功、robocopy rc≤7 为 ok、不得 `--force` 抢锁），命令均在现网实测可用（monitor rc=0、module list 正常）。
- 关联自动化已就位：IP 漂移看门狗、键空间巡检、本地兜底日志，使 runbook 第 0 步的故障发现从「偶然」变为「主动」。

### #6 回滚抽样哈希比对（181 条回滚是否误伤合法 pull）
- 背景：事故无租约窗口内 gate 对未授权修改执行 fail-closed 回滚，审计共 1643 条 violation（其中 1638 条 `violation-modify restored`，涉及 1487 个唯一文件，按模块 backend 1149 / miniapp 218 / channels 141 / default 112 / docs 15 / agents 2 / infra 1）。
- 方法：对被恢复文件做三方 SHA256 比对——PC 权威源（应有内容）、J: 当前副本（gate 恢复结果）、preimage 基线（gate 实际恢复源），**只读哈希不改文件**。
- 三轮分层抽样结果：

| 轮次 | 抽样数 | 覆盖模块 | J==PC | 误回滚 | 结论 |
|---|---|---|---|---|---|
| 首轮定向 | 13 | 7 模块各代表文件 | 13 | 0 | 全部正确 |
| 扩样（每模块≤5） | 28 | 7 模块 | 28 | 0 | preimage 亦全匹配 |
| 大样本（每模块≤20） | 98 | 7 模块，重点 backend | 98 | 0 | 覆盖率 6.59% |
| 合计 | **139** | 全 7 模块 | **139** | **0** | **零误回滚** |

- 结论：在 6.59% 分层抽样、覆盖全部涉及模块且向高占比 backend 倾斜的条件下，未发现任何合法 syncd pull 内容被误回滚；gate 的 fail-closed 回滚与 PC 权威源完全一致，事故中的保护性动作正确。脚本留存 `%TEMP%\v42-deploy\r6_hash_sample.py` / `r6_hash_expanded.py`，可随时扩大样本复跑。
- 局限：抽样而非全量 1487 文件全哈希，结论是「高置信度无误伤」而非数学穷尽；若后续出现 `J != PC` 的 REVIEW 项需单文件人工核验。

### 事故改进项闭环状态汇总
| # | 改进项 | 状态 |
|---|---|---|
| 1 | 6380 白名单对齐移动宽段 | 事故时已完成 |
| 2 | monitor_keyspace 周期巡检告警 | ✅ `\TraeKeyspaceMonitor` |
| 3 | 公网 IP 漂移看门狗 | ✅ `\TraeIpDriftWatchdog` |
| 4 | Redis 不可达本地兜底日志 | ✅ fallback_log 四机 |
| 5 | 标准恢复 runbook | ✅ 本节，RUNBOOK 文档 |
| 6 | 回滚抽样哈希比对 | ✅ 139 抽样零误回滚 |
| 7 | Redis HA（拆库/Sentinel） | **阶段一拆库已上线**（见下），阶段二待决策 |
| 8 | 手册 RPC 通道描述修订（trae-cli→云助手） | 待下版手册修订 |

### #7 Redis HA 设计取证与方案（2026-11-23 完成设计，未动生产）
现网实测拓扑：外部 6380(TLS) 由 ecs-a 的 **stunnel**（服务 JfsTls）转发到 127.0.0.1:**6381** 的 MSYS2 Redis 7.4.11（服务 JfsRedis，AOF+RDB，standalone 无从库，maxmemory 512mb/noeviction）；另有独立的 C:\redis:6379（服务 redis8147，与本方案无关、勿动）。db5 共 42296 键，其中 **JuiceFS 元数据键 42277（99.95%）、协同键仅 19 个约 1MB**；ecs-b/c 无任何 Redis，但到 ecs-a:6380 均可达、各有 ~47GB 空闲与 Python312。协同客户端统一收敛在 `common.redis_client()` 单一入口。
核心判断：真正的共因是「同库」而非单纯「单机」；MSYS2 移植栈自建 Sentinel 缺生产验证，且不应把 JuiceFS 4 万元数据键卷入未验证复制拓扑。
方案（详见 `zhuxiang-jiu/deploy/trae-module/DESIGN_Redis_HA.md`）：
- **阶段一（推荐先做，低风险）**：ecs-a 新增独立协同实例 6383 + stunnel TLS 6382，冷迁 19 个 `jfs:*` 键（<5 分钟停机、JuiceFS 全程不中断），只改 `redis_client()` 一个入口，故障域物理隔离，可秒级回滚。
- **阶段二（阶段一稳定后二选一）**：2A 云托管 Redis（稳定优先）或 2B ecs-b/c 自建主从+Sentinel（控成本但须先做移植栈故障演练）。
待用户拍板：是否批准阶段一及维护窗口、端口/目录命名、阶段二方向、是否独立密码。

### #7 阶段一拆库实施记录（2026-11-23 已上线，用户批准后执行）
按建议端口/目录落地，全程四机只读取证 + 云助手变更，JuiceFS 未中断。
1. **协同实例**：ecs-a 部署独立 MSYS2 Redis `E:\jfs\redis-collab`，配置 `redis6383.conf`（port 6383、bind 127.0.0.1、独立 data/AOF、maxmemory 64mb/noeviction、复用 jfs ACL），nssm 服务 `JfsRedisCollab`（LocalSystem、Auto、失败 5s 重启）。
   - 踩坑：MSYS2 版 redis 用绝对配置路径会按 cygdrive 规则拼到 system32 报 Fatal；成功范式=AppDirectory 指向包目录 + AppParameters 用纯配置文件名（与 JfsRedis 一致）。
2. **TLS 入口**：stunnel.conf 增 `[redis-collab]` accept 0.0.0.0:6382→127.0.0.1:6383（复用同一证书）；安全组 sg-2zeggkounnlhobrja1l6 放行 6382（111.16/14、223.104/16、8.141.114.98/32、8.141.4.200/32），PC 端 TLS 读写实测 PONG。
3. **冷迁**：四机先冻结协同（任务 End + 清理残留 headless 孤儿进程），Python DUMP/RESTORE 把 19 个 `jfs:*` 键从 6381/db5 迁到 6383/db0，携带 TTL；初次校验出现 5 个 list/hash「差异」，定性为冻结不彻底导致源库持续写入的时差（hash 仅 hb/since 时间戳不同、audit 前 5262 条完全相同），彻底清进程后重同步，内容零 mismatch、audit 长度一致（5327）。
4. **客户端切换**：`common.redis_client()` 改为 ecs-a 本地 6383/db0、其余 TLS 6382/db0（新增常量 COLLAB_DB/LOCAL_PORT/TLS_PORT）；monitor 的 db 显示改取常量。四机整文件分发（先备份 .bak-split、py_compile 门禁、连通探针校验 19 键）。
5. **验收**：
   - 四机 doctor 8/8、monitor 标题 `db=0` 结论 OK；四机心跳全部 fresh（4.8–29.3s）、八锁在 pc-main、audit 恢复增长（5327→5396）。
   - **故障域隔离实证**：停掉 JfsRedisCollab 后，元数据库 6381 仍 PONG、db5 的 42306 个 JuiceFS 元数据键完好，恢复后协同库 19 键正常；PC 侧 J: 全程可读写。
   - 三服务（JfsRedis/JfsRedisCollab/JfsTls）均 Running+Auto；端口 6380/6381/6382/6383 监听正确；两个 TLS 端点 PC 均可达。
6. **回滚兜底**：原元数据库 db5 的 19 个旧 jfs 键暂保留未删；各机代码留 `.bak-split-*`；独立回滚手册 `RUNBOOK_redis_split_rollback.md`。
- 阶段二（协同库主机级 HA：云托管 2A 或自建哨兵 2B）仍待决策；当前协同库本身仍是 ecs-a 单实例，但已与 JuiceFS 故障域隔离。

---

*报告生成：2026-11-23，四机只读取证 + 云助手分发 + 故障注入实测。所有写操作经 PC 权威源或云助手，未触碰红线保留面（R4/D28、EcsSweep、C:\mnt 三件）。*
