# TRAE 云地协同 V4.4.1 · 阶段二/阶段三 故障注入与恢复演练报告

- 报告日期：2026-11-27
- 依据方案：`TRAE云地协同_V4.4.1_稳定性持久性与开发正确性升级_设计部署验收方案_20261126.docx`（§4.7 恢复演练 / 附录 D / 表 9-11、9-12）
- 授权范围：阶段二仅执行 **A 档（PC 侧网络注入）**；阶段三隔离库使用 **ECS-A 6381/db6 空库**
- 执行人：单兵（回填更正：常规会话无管理员权限，防火墙注入经 UAC 单次授权完成，详见 §2.2.2）
- 回填说明：本报告初版于 2026-11-27 上午出具；同日下午完成 4.4.2 / 4.4.3 / 4.4.4 整改与 A 档复测后回填。**§2.2 原始实测数据与原始判定一律保留不改**，新增内容均标注「回填」或「复测」。
- 结论摘要：
  - **阶段二 L 组：初版「未通过」→ 三例失败项已整改，A 档复测闭环。** 初版实测：L-01 切档 27.9s 且无 P1 告警；L-07 纯静默 228s、无告警、无降级，命中一票否决项③；L-09 黑障 3.80min、无 P0 告警通道。根因（连接超时缺失 / 告警与被监控对象同源 / 切备静默）已在 4.4.2→4.4.4 修复（详见 §2.2.1、§2.4、§5）。**L 组另有 9 例仍为 BLOCK（超出 A 档授权），属「未覆盖」而非「未通过」，故阶段二尚不能整体判定通过。**
  - **回填（2026-11-27 晚，P0-1 补做）：** L 组 12 例已完成 9 例实测——PASS 7（L-01/L-02/L-03/L-05/L-07/L-09/L-10）、部分通过 2（L-06/L-12）、BLOCK 3（L-04 无 Tair 控制台 / L-08 架构缺口 / L-11 按授权跳过）；逐例实测见 §2.2.3。
  - **阶段三 K 组：核心恢复链路通过，外部/异地链路存在阻断项。** 内容级恢复实测 RTO=118s、10/10 抽样文件 SHA256 与生产一致、误删可由每日备份重灌恢复；但**每日备份 dump 使用去密钥格式（未带 `--keep-secret-key`），无法直接用于恢复，属 P0 整改项**。
  - 阶段一整改项 G1（`--backup-meta 1h`）、G2（审计归档）复验 **PASS**（CHK-15 / CHK-09）。

---

## 1. 环境与隔离声明

| 项 | 值 |
|---|---|
| PC | `D:\ops\trae-module`，Python 3.12，**回填更正：常规会话无管理员权限，可经 UAC 单次授权提权；但提权会话不可见会话级 `J:` 盘（WinFsp 映射），故真实防火墙注入采用「非提权父进程 + 提权 Helper」两段式，详见 §2.2.2** |
| ECS-A（元数据 Redis 宿主） | `i-2zebz5dnx9903xdsbi7m`，`E:\ops\trae-module`，`C:\Python312\python.exe`，`39.107.43.149` |
| ECS-B（应用/挂载宿主） | `i-2zeffnv2z8lslm2pptxk`，`C:\ops\trae-module`，`C:\ops\python312\python.exe`，`8.141.4.200` |
| ECS-C（历史备份机） | `i-2zehgtof3x067lkwjjha`（无 redis-server，多例 BLOCK） |
| 生产元数据 | `rediss://jfs@39.107.43.149:6380/5`（ECS-A stunnel，Redis ACL 用户 `jfs`） |
| 演练隔离库 | `rediss://jfs@39.107.43.149:6380/6`（**全程只写 db6，未对 db5 执行 load/flush/del**） |
| 对象存储 | `oss://`（生产桶，只读访问；演练未执行 `gc`，不存在对象删除风险） |
| 远端执行通道 | 云助手 `aliyun-ecs-rpc.ps1`（Send/Invoke），SYSTEM 身份 |

隔离红线执行情况：
1. 生产 db5 只做 `juicefs dump`（只读）与 `juicefs status`（只读），无任何写操作。
2. db6 上所有 `flushdb/load/mount/umount` 均在演练窗口内完成，演练结束后 db6 保留 21335 inode 的快照副本（无业务影响）。
3. 演练用 dump 含明文可用密钥，已在使用后 **立即删除**（脚本内 `Remove-Item` + 2s 后回读校验 `DELF=True`）。
4. 未执行 `juicefs gc`、未删除任何对象存储数据。

---

## 2. 阶段二：L 组破坏性故障注入（A 档）

### 2.1 注入方式（A 档）

PC 侧 `J:\.agent\config.yaml` 的 `cloud.relay_endpoints` 为主备两端点，`common.redis_client()` 依序尝试。A 档以**配置级等效注入**实现"端点不可达"：

| 场景 | 配置变更 | 等效故障 |
|---|---|---|
| L-01 主端点故障 | 主端点改为 `127.0.0.1:1`（连接拒绝），备端点 `8.141.4.200:6386` 保留 | 主中继不可达、备中继可用 |
| L-07/L-09 双中继黑障 | 两端点改为 `39.107.43.149:6399` / `8.141.4.200:6399`（无监听、SYN 丢弃） | 双中继网络黑洞（超时而非拒绝） |

> 偏差 D-A1：PC 无管理员权限，Windows 防火墙规则（真实 TCP 阻断）无法下发；改用上述配置级注入。对客户端而言 `connect()` 行为与真实黑障一致（`TimeoutError`），区别在于未触及内核防火墙路径。原配置已备份至 `D:\ops\drill\20261127\config.yaml.bak`（SHA256 `D4D33C6D5DCBC233F6896131BE450F7687CE7A74A28B7A08EAAAE23251C4D6A9`）。
>
> **回填（2026-11-27 18:43）：D-A1 已闭环。** 初版「无管理员权限」判断有误——本机常规会话无管理员权限，但可经 UAC 单次授权提权；真实限制是**提权会话读不到会话级 `J:` 盘**，在管理员窗口直接执行会使 `status` 因 `J:\.agent\module_registry.yaml` 不可读而误报 exit 3。改为两段式后已完成真实防火墙阻断复测，见 §2.2.2；配置级注入保留为不依赖管理员的等效手段。

### 2.2 结果

| 用例 | 判据 | 实测 | 判定 |
|---|---|---|---|
| L-01 主端点故障→备接管 | ≤60s 切换、业务可用、P1 告警 | `client_ok=True`、`client_ms=27932/27877`；审计写入 `ok`；`fence=875` 不倒退；恢复后首连 0.7~1.2s | **部分通过**（切换达标，**P1 告警缺失**） |
| L-02~L-06 | — | 超出 A 档授权（需停 Redis/停 ECS-A/重启 PC 等） | BLOCK（未执行） |
| L-07 双中继黑障 120s | 只读/切备 + 告警 + 120s 内不静默 | 0~120s 每 10s 采样：两端点 TCP 探针均 3.0s 超时；`client_state=pending` 持续挂起；`audit-fallback.log` 全程 2822B 不增长；**第 227.96s 才抛** `RuntimeError: no cloud relay endpoint reachable` | **FAIL**（无告警、无降级、纯静默） |
| L-08 | 本地后端接管 | 本地 backend 已下线，无接管目标 | BLOCK |
| L-09 双中继长时（5min） | P0 5min 内告警 + 恢复 ≤60s + 不静默挂起 | 黑障总时长 3.80min < 5min（未达 P0 触发窗口）；恢复后首连约 1.0s、哈希回基线、`fence=875`；但**无 P0 告警通道**、无只读降级 | **未通过**（按"BLOCK 视为未通过"） |
| L-10~L-12 | — | 需停机/重启 PC/无控制台通道 | BLOCK |

### 2.2.1 整改与 A 档复测（2026-11-27 回填）

原始判定按 V4.4.1 实测保留，复测列为本轮新增：

| 用例 | 原始判定（V4.4.1） | 整改版本 | 复测实测（A 档） | 复测判定 |
|---|---|---|---|---|
| L-01 | 部分通过（切档 27.9s，P1 告警缺失） | 4.4.3 / 4.4.4 | 主死备活：`PING_OK 3.24s`；`relay-switch from=- to=8.141.4.200:6386 cost=672ms failed=127.0.0.1:1`；`relay-recovered outage_s=234` | **PASS** |
| L-07 | FAIL（静默 228s、无告警、无降级） | 4.4.2 / 4.4.3 | 双死端点：P0 `relay-down` **1 条**；首轮扫描 **4.3s**（总预算 8s），同进程二次 0.12s；**57s 内**由 `TraeModuleAlert` 自主投递至台账，`alertd --once` 二次 `delivered=0`（幂等）；`status` 退出 3 | **PASS** |
| L-09 | 未通过（无 P0 通道 / 无降级） | 4.4.2 / 4.4.3 | 同上通道已验证；黑障期 `status` 退出 **3**（降级可见）；恢复后哈希回基线 | **PASS（限 5min 窗口内）**：本轮黑障仍为 3.80min，P0 的 5min 长时窗口未实测 |

补充（4.4.4）：切备告警按「获胜端点」去重（窗口 1800s），自测 S1~S5 覆盖「首次告警 / 同端点抑制 / 换端点立即告警 / 冷却过期补一条 / 无失败端点不告警」，并回归验证 `relay-recovered` 与冷却键共存不受影响。

部署核验：三机 ExitCode 0；四机 `ver=4.4.4`、`status` 退出 0、`relay_ok=true`、`relay_state=ok`、`locks={}`、`global_queue=0`。

关键证据：
- `D:\ops\drill\20261127\l_probe_base.csv`（基线：两中继均通，`client_ms≈27.9s`）
- `D:\ops\drill\20261127\l_probe_l01b.csv`（L-01 注入期间）
- `D:\ops\drill\20261127\l_probe_l01rec.csv`（L-01 恢复）
- `D:\ops\drill\20261127\l_probe_l0709.csv`（L-07/L-09 共 16 轮采样 + SUMMARY）

### 2.2.2 真实防火墙阻断复测（补做 D-A1，2026-11-27 18:43）

**方法：两段式执行（规避提权会话看不到 `J:` 的问题）。**

- 父进程（非提权，用户会话）：预检、基线 `status`、10s 周期双端点 TCP 探针、30s 周期 `status` 采样、P0 计数、恢复探测与全部判定门禁。
- Helper（UAC 提权）：仅做规则 add → 写 `l07_blocked.flag` 与父进程握手 → 保持 → `finally` 三次 delete 并校验 → 写 `l07_released.flag`。
- Helper 保持时长 = 父采样窗口 180s + 45s 余量，确保父进程最后一次采样（t=177s）时规则仍在；父进程异常退出时 Helper 到点自释放（fail-safe）。

**注入规则（真实内核级阻断，仅本次演练临时创建，结束即删）：**

```
netsh advfirewall firewall add rule name="TRAE-L07-DRILL" dir=out action=block protocol=TCP remoteip=39.107.43.149,8.141.4.200 remoteport=6385,6386 enable=yes profile=any
```

**实测与门禁：**

| 门禁 | 实测 | 判定 |
|---|---|---|
| 阻断期双端点不可达 | 18/18 次采样 `a_down=True,b_down=True`（探针耗时 0~5ms，属本地直接丢弃；配置级注入则为 3s 超时） | 满足 |
| 降级可观测 | `status` 于 t=20/52/84/115/146/177s 共 6/6 次 `exit=3`（ms 1028~2059） | 满足 |
| P0 告警 | `alerts.jsonl` 中 `relay-down` 计数 2 → 4（增量 2 ≥ 1） | 满足 |
| 规则生效与清理 | Helper `rule present` → `cleanup ok`；父进程用 `HNetCfg.FwPolicy2` 复核 `TRAE-L07-DRILL` 计数 = 0 | 满足 |
| 恢复 | 规则删除后 `post status exit=0`（ms=5422）、双端点 `recovered=True`（176s 内） | 满足 |
| 总判定 | `RESULT PASS L-07: real firewall block, status degraded (exit 3), P0 raised, full recovery`（脚本 exit 0） | **PASS** |

**证据文件：**

- `D:\ops\drill\20261127\p0_2_l07_20261127-184350.log` / `.csv`（父进程：预检、采样、判定）
- `D:\ops\drill\20261127\p0_2_l07_20261127-184358_helper.log`（提权 Helper：add / hold / cleanup）
- 脚本：`D:\ops\drill\20261127\p0_2_l07_fw_block.ps1`（默认 dry-run；`-Execute` 时仅防火墙动作经 UAC 提权）

**与配置级注入的差异：** 真实阻断下探针在 0~5ms 内失败（内核丢弃），配置级注入是 `connect()` 3s 超时；两者对 `redis_client()` 的结论一致（不可达）。真实阻断额外验证了不依赖 Python 配置改写、不改动生产 `config.yaml`（无配置漂移风险），并覆盖了内核防火墙路径。

### 2.2.3 P0-1 L 组其余 8 例实测（2026-11-27 回填）

本节为 P0-1 覆盖矩阵补做结果（除已完成的 L-10 外共 8 例）。注入方式：L-05 为 ECS-A/ECS-B 出站防火墙阻断 Tair（`172.30.245.242:6379`，规则名 `TRAE-L05-TAIR`，演练后删除并复核 `RULE_COUNT=0`）；L-02/L-06/L-12 为云助手 `Stop-Service JfsRedis` / `StopInstance`；L-03 为 `StartInstance`；L-10 为隔离库 db6 注入 fence；L-08 仅做架构取证与健康基线。全程未在 db5/db0 执行 load/flush/del，未执行 `juicefs gc`。

| 用例 | 注入 / 实测要点 | 判定 |
|---|---|---|
| L-02 停 ECS-A（424s） | Stop 受理 19:51:04 → Stopped 19:51:35（31s）；PC 停机 **+0s** 落 P0 `relay-down-probe`，**+72s** `status rc=3` 并持续至恢复；ECS-B/C 到 Tair 全程 19–21ms，到 A:6380 探针 TIMEOUT（符合预期）；恢复 20:00:19（`rc=0`）；`Stopped→可读` 524s。P0 外发依赖 `J:`，停机期投递失败，19:59:02 补投 n=2 | **PASS**（附 D-L02-1~3） |
| L-03 ECS-A 重启后对账 | Start 受理 19:58:28 → Running 19:58:39（+11s）；四项通过（`J:` 可写 / 四会话 idle / 心跳 8.3–29.4s / `locks={}`），第 5 项 `agent.log` 无数据源；JfsMount 随系统自启成功（未复现 L-12 人工介入）；RTO `Stopped→可读` 524s、`Start→可读` 111s | **PASS**（4/5 对账，附 D-L03-1~4） |
| L-04 停 Tair 节点 | 无 Tair 控制台权限，节点级操作无法执行 | **BLOCK（未覆盖）** |
| L-05 Tair 主节点故障 | 两轮：①仅 A 侧阻断（A 探针 5.1s 超时、B 正常 0.26–1.0s，`status rc=0` 持续 305s、无 P0——属切备设计）；②A+B 同断（`status rc=3`，首轮 12.7s、后续 1.0s），P0 `relay-down` 4→5（增 1，按端点去重）；恢复后 **+0.6s** `rc=0`；规则删除后 `RULE_COUNT=0` | **PASS** |
| L-06 停 JfsRedis 331s | 文件系统面**全拒写**成立（元数据不可达→挂载消失、juicefs 退出）；缓存可读仅 **~12s**（19:34:54 即 `J_READ=ERR`），未满足；fsck `rc=0`、`ERRORS=0`、`DANGLING=3016`（与 L-12 同值）；协同写入走 Tair 不受影响（代码无 `MOD-019` 标识，见 D-L06-4）；恢复 19:40:54，`RTO_FROM_STOP_SEC=342` | **部分通过**（1/3 判据未满足，附 D-L06-1~4） |
| L-08 local 后端不被继承 | 架构缺口：无 `--config/--backend` 覆盖、后端仅由固定 `J:\.agent\config.yaml` 决定、无相关环境变量；仅取得健康基线 `CHK-05 PASS backend=cloud epoch=2 on 4/4`、`CHK-06 PASS fence=2000875 monotonic` | **BLOCK（未覆盖）** |
| L-10 fence 注入（db6） | 隔离守卫 `db=6`；3 次 epoch 抬升 fence 单调 `True`；epoch 回退 `2000003 < 4000002` 可被 CHK-06 拦截；stale 写入拒绝 **20/20**；锁释放 `key_gone=True`；`jfs:modfence:*` 还原 `pre==post` | **PASS** |
| L-11 PC 重启 | 按授权跳过（重启会中断本次演练链路与 `J:` 挂载） | **BLOCK（未覆盖）** |
| L-12 停 JfsRedis 63s | 停机 19:24:25 → 服务 63s → Start 19:25:26；**JfsMount 未自愈**，19:30:12 人工拉起，19:30:16 `J:` 恢复（`REMOUNT_SEC=4`）；fsck `rc=0`、`ERRORS=0`、`DANGLING=3016`；PC 审计连续至 19:33:09；`RTO=355s`（≤10min） | **部分通过**（自动重连未达成，附 D-L12-1~3） |

**汇总（12 例）：** PASS 7（L-01/L-02/L-03/L-05/L-07/L-09/L-10）、部分通过 2（L-06/L-12）、BLOCK 3（L-04/L-08/L-11）；实测覆盖 9/12。

**关键证据：**
- `D:\ops\drill\20261127\p0_1_l02_20261127.log`、`p0_1_l02_pc_watch_20261127.log`（19:50–20:00 共 10s 采样）
- `D:\ops\drill\20261127\p0_1_l03_20261127.log`
- `D:\ops\drill\20261127\p0_1_l05_20261127-191032_pre.log` / `-191058_during.log` / `-191705_during.log` / `-192040_post.log`（同名 `.csv`）
- `D:\ops\drill\20261127\p0_1_l06_20261127.log`、`p0_1_l06_pc_watch_20261127.log`
- `D:\ops\drill\20261127\p0_1_l08_20261127.log`
- `D:\ops\drill\20261127\p0_1_l10_20261127-190929.log` / `.csv`
- `D:\ops\drill\20261127\p0_1_l12_20261127.log`、`p0_1_l12_pc_watch_20261127.log`

**收尾核验：** 两机 `TRAE-L05-TAIR` 规则删除后计数 0；ECS-B 三防火墙 Profile 均回 `False`；ECS-A 四服务 Running、PC `status rc=0`、四设备 idle、`locks={}`；`J:` 无演练残留文件。

### 2.3 一票否决判定

方案一票否决项③：*双中继 / ECS-A / PC 重启故障出现「无告警且无降级」的静默失败*。

- L-07 实测：双中继黑障期间 **既无告警输出，也无只读/切备降级**，进程静默挂起 227.96s 后异常退出，`audit-fallback.log` 未增长（失败发生在审计写入之前，本地降级路径未覆盖该阶段）。
- **原始判定（V4.4.1）：一票否决项③成立（未通过）。**
- **回填结论（4.4.3 复测后）：③不再成立。** 三项前提同时被否定——静默挂起消除（首轮 4.3s 内完成判定并落 `relay-down`）、告警通道独立于中继（`alertd` 独立进程 + 计划任务）、降级态可观测（`status` 退出 3）。

### 2.4 阶段二整改项

| 编号 | 优先级 | 问题 | 建议 | 状态（回填） |
|---|---|---|---|---|
| L-A1 | P0 | 双中继不可达时静默挂起 228s，无告警、无降级、无本地审计兜底 | `redis_client()` 增加**连接超时上限**（如 `socket_connect_timeout=3`、总预算 ≤10s）与**快速失败**；失败即写 `audit-fallback.log` 并置只读模式；同时上报告警（本地事件 + 云侧心跳缺失检测） | **已闭环（4.4.2）**：`RELAY_CONNECT_TIMEOUT=3` / `RELAY_CMD_TIMEOUT=5` / `RELAY_TOTAL_BUDGET=8`；首次降级 1 条 P0 `relay-down` |
| L-A2 | P1 | 主端点故障切备无任何告警（切换成功但静默） | 切换事件必须产生 P1 级告警与审计事件（含 from/to 端点、耗时） | **已闭环（4.4.3 + 4.4.4）**：`relay-switch` 含 `from/to/cost/failed`；按获胜端点 1800s 去重 |
| L-A3 | P1 | 无 P0 告警通道（无邮件/短信/webhook 可达） | 引入独立于双中继的告警通道（如云监控/OSS 心跳探针） | **已闭环（4.4.3）**：`alert_event` outbox + `alertd` 独立投递，落 `J:\.agent\alerts\<device>.jsonl`；实测 57s 内送达、重复投递幂等 |
| L-A4 | P2 | 黑障检测全靠客户端连接超时（3s×2 端点）叠加 | 增加周期健康探针 + 状态缓存，客户端命中"已知不可用"时立即降级 | **已闭环（4.4.3，提前纳入）**：`relay_probe()` + `relay-probe.json` + `relay_health()` 透出 `status` |

> 回填说明：L-A1~L-A4 代码侧均已交付并部署四机（`ver=4.4.4`）。唯一未做的是 L-A1 建议中的「云侧心跳缺失检测」这一外部链路（需告警收件方），当前以本地台账 + `alertd` 投递替代，见 §4 D-A2。

### 2.5 JfsMount 自启整改与复测（2026-11-27 22:18 回填）

对应 D-L12-1 / D-L06-2。§2.2.3 的原始实测与「部分通过」判定保留不改，本节为整改后的独立复测。

**根因修正（与初版判断不同）：** 现场探测（InvokeId `t-bj074dtfs0bgmps`）确认 `JfsMount` 的服务依赖为 `JfsRedis`，且 NSSM 的 `AppExit` **原本已是 `Restart`**、`AppRestartDelay=5000`。因此 L-12/L-06 未自愈的路径不是"崩溃未重启"，而是 **依赖服务停服时 SCM 连带优雅停止 `JfsMount`**——这属于"管理员/SCM 主动停止"，NSSM 的 `AppExit` 机制设计上就看不到，故必须另有兜底。

**整改内容（ECS-A）：**

| 层 | 配置 | 值 |
|---|---|---|
| NSSM | `AppExit` / `AppRestartDelay` / `AppThrottle` | `Default=Restart`（原值）/ `5000`（原值）/ `1500 → 10000`（放宽节流，避免连续崩溃被永久压制） |
| SCM | `sc failure` | `reset= 86400 actions= restart/5000 restart/10000 restart/30000`（原 `RESET_PERIOD=0`、无动作）；`failureflag=1`（原已为 TRUE） |
| 看门狗 | 计划任务 `JfsMountWatchdog` | `/sc minute /mo 1 /ru SYSTEM /rl HIGHEST`；脚本 `C:\ProgramData\jfsmount\watchdog.ps1`（984B）；仅当 `JfsRedis=Running` 且 `JfsMount=Stopped` 时 `Start-Service`，随后 90s 内轮询 `J:\.agent` 就绪并写 `C:\ProgramData\jfsmount\watchdog.log` |

> 保留依赖关系（未删除 `DEPENDENCIES=JfsRedis`）：若去掉依赖换取"依赖恢复后 SCM 自动拉起"，会把开机时序风险引入启动链路；改为"保留依赖 + 每分钟看门狗"，代价是依赖恢复后最长约 60s 的检测延迟。

**复测 1｜进程崩溃路径（kill juicefs，InvokeId `t-bj074dti9hr0irk`）：**

| 项 | 实测 |
|---|---|
| 旧进程 | `OLD_PID=3916`（kill -Force） |
| 自动恢复 | `AUTO_RESTART_OK=True`，`ELAPSED_SEC=9.4`，`NEW_PID=11228` |
| 数据面 | `J_CONFIG_LEN=904`（基线）、`J_LIST=229`（基线） |
| 瞬态 | `OBSERVED_STOPPED_SAMPLES=9`（NSSM 重启窗口内 SCM 显示 `Paused`，非卡死） |
| 事后状态（InvokeId `t-bj074dtlgsesjk0`） | `SVC=Running`、`NSSM_STATUS=SERVICE_RUNNING`、`JUICEFS_COUNT=1 PID=11228 PPID=10740`、`J_AGENT=True`、`REDIS=Running` |

**复测 2｜依赖停机路径（复现 L-12 注入，InvokeId `t-bj074dtv3fb198g`）：**

| 时间 | 事件 |
|---|---|
| 22:17:51（推算，记录点 22:17:57） | `Stop-Service JfsRedis -Force` 完成；`JfsMount=Stopped`、`J_AFTER_DEP_STOP=False`（L-12 现象复现） |
| 22:18:00 | `Start-Service JfsRedis` 完成，`JfsRedis=Running`；`JfsMount` 仍为 `Stopped`（符合 SCM 不自动拉起依赖方的语义） |
| 22:18:01 | 看门狗触发：`watchdog.log` 记 `action=start dep=Running` |
| 22:18:12 | `J:\.agent` 就绪；`ELAPSED_SEC=12`（自依赖恢复计）、`J_CONFIG_LEN=904`、`J_LIST=229`、`JUICE_PID=3388` |

**判定：** D-L12-1 / D-L06-2 **整改闭环**——崩溃路径 9.4s 自愈、依赖停机路径在依赖恢复后 12s 自愈（本次恰逢整分钟调度点；一般情形下最长约 60s + 启动时间）。L-12/L-06 的原始"部分通过"判定不改，其 RTO 中的人工介入耗时在新配置下不再发生。

**残留：** ①看门狗为分钟级调度，检测延迟上限约 60s，若需秒级可将任务改为重复间隔 20~30s；②告警外发仍依赖 `J:`（D-L02-1），与本节无关、未整改。

---

## 3. 阶段三：K 组恢复演练

### 3.1 结果总表

| 用例 | 判据 | 实测 | 判定 |
|---|---|---|---|
| K-01 异地 OSS 备份可下载 | OSS 上可拉取 dump | 仅存在上传工具 `oss_upload.py`，无下载工具/无 ossutil/无控制台权限 | BLOCK |
| K-02 每日备份产物完整性 | 文件存在、大小/哈希与 manifest 一致 | `meta-daily-20261127.bin` 3335362B、`8C1F6605…` 与 manifest 一致 | PASS（附缺陷 K-D1） |
| K-03 manifest 一致性 | 每行可对应唯一文件 | **20261126 两行重复且命名错记**（3173684/2D3527EA 记为 `meta-daily-20261126.bin`，3174336/2D993F9F 重复行） | 部分通过（缺陷 K-D1） |
| K-04 误删恢复 | 误删后可由备份恢复 | 隔离库内删除 `.agent\sha16-manifest-4.4.1.txt` 成功（`DEL=True`）；重灌 dump 后该文件 SHA256 复原（计入 10/10） | **PASS** |
| K-05 内容级恢复（附录 D 主场景） | dump→load→mount→抽样哈希一致、RTO | dump 105s（3.38MB，`--keep-secret-key --binary`）→ flush+load rc=0（1s）→ 目录挂载 2s → **10/10 SHA256 一致** → umount 正常；**全链路 RTO=118s**；db6 `UsedInodes=21335`、`UsedSpace=6,206,492,672`（与 db5 差 1 inode） | **PASS** |
| K-06 元数据 fsck | 无损坏 | rc=0/72s；`Found 22648 blocks (7,888,222,973 bytes)`、`Used by 17868 slices (6,152,248,938 bytes)`；0 丢失切片、0 损坏；另自动清理 3008 个不可达 inode（隔离库内） | **PASS**（附 K-D2 待核） |
| K-07 14 天历史备份回滚 | 有 ≥14 天历史 | 备份目录仅保留近 2 天（1126/1127） | BLOCK |
| K-08 审计归档 | 归档目录按天切分、状态键健康 | `J:\.agent\audit` 17 个文件、3.51MB、按小时批次（`audit-2026-11-27.ecs-a-*.jsonl`）；状态键 `jfs:audit:archive:last` = `{"ts":"2026-11-27T13:28:19+08:00","by":"ecs-a","ok":true,"archived":137,"llen_before":2137,"llen_after":2000,...}` | **PASS** |
| K-09 异地恢复通道 | 可在异地重建 | 无 OSS 下载工具/无 Tair 控制台 | BLOCK |
| K-10 配置恢复 | 配置文件哈希 + CHK-13 | `J:\.agent\config.yaml` SHA256=`D4D33C6D…`（与基线一致）；`CHK-13 PASS config v2 modules=7` | **PASS** |
| K-11 生产卷健康 | 只读 status + backup-meta | db5 `UUID=2669d85f-8c3e-40af-8864-cf105ff45b8b`、`UsedInodes=21335`、`UsedSpace=6,206,492,672`；挂载参数含 `--backup-meta 1h`；`CHK-15 PASS J: rw 1325.6ms backup-meta=1h` | **PASS** |
| K-12 元数据服务重建（Tair） | 控制台可操作 | 无控制台/无高权限 | BLOCK |

### 3.2 K-05 恢复步骤与计时（附录 D · D-1）

| 步骤 | 命令（要点） | 耗时 |
|---|---|---|
| 1. 生成演练 dump | `juicefs dump --keep-secret-key --binary rediss://…/5 C:\jfs\logs\k28-dump.bin` | 105s（3,383,587B） |
| 2. 清空隔离库 | python redis：`db=6 … flushdb()` → `F 0` | <1s |
| 3. 加载 | `juicefs load --binary rediss://…/6 <dump>` → rc=0 | 1s |
| 4. 挂载 | `juicefs mount --as-root --as-local-volume --cache-dir C:\jfs-cache-k2 --cache-size 1024 --free-space-ratio 0.05 --backup-meta 0 <u6> C:\jfs-k` | 2s（`Test-Path` 就绪） |
| 5. 抽样校验 | 10 个哨兵文件 SHA256 对比生产 `J:` | ~10s，**10/10 一致** |
| 6. 卸载与清理 | `juicefs umount C:\jfs-k`；删除 dump；删除挂载点 | 2s；`DELF=True` |
| **合计 RTO** | 从"开始 dump"到"抽样校验完成" | **118s** |

10 个哨兵：`.agent\config.yaml`、`.agent\module_registry.yaml`、`.agent\sha16-manifest-4.4.1.txt`、`.agent\p4dist-trae-module-4.4.1.zip`、`.agent\p3bak-ecs-iz3x067lkwjjhaz-trae-module-20261126132155.zip`、`.agent\handoff-chat\ss-20261126-183404-pc-main.md`、`TRAE四机协同_入口机与使用规范_20261122.md`、`代理商升级收益对比分析图.txt`、`.agent\p3dist-trae-module-4.4.0.zip`、`TRAE云地协同_V4.4_…_20261125.docx`（1.66MB）。

挂载方式说明（偏差 D-K1）：生产挂载为盘符方式；演练中发现**同一卷名（`trae-proj`）在已挂载 `J:` 时以盘符 `K:` 再挂会报 `Failed to mount volume trae-proj: juicefs mount command exit with error`（WinFsp 层）**。改用 `--as-local-volume` + **不存在的目录挂载点**后成功（挂载点必须不存在，否则报 `you should not mount to an existing directory`）。建议纳入运维手册：同机双挂同一卷需不同卷名或本地卷模式。

### 3.3 K-06 元数据 fsck

- 该版本 `fsck` **不支持 `--threads`**（`FATAL: unknown option: "--threads"`），可用参数：`--path / --repair / --recursive / --sync-dir-stat / --repair-dir-mode`。
- 对 db6 执行 `juicefs fsck <u6>`（不带 `--repair`）：rc=0，耗时 72s，结果见 §3.1。
- 附注（K-D2）：日志中 `cleanupLeakedInodes` 出现 3008 次——元数据中约 3008 个不可达 inode（占 21335 的 14.1%），被 fsck 在隔离库内自动清理。生产 db5 是否存在同类遗留需在维护窗口评估；**切勿在生产直接跑 fsck 或 repair**（二者都会改写元数据）。

### 3.4 阶段三暴露的关键缺口（P0）

**每日备份不可直接用于恢复。** `run_jfs_dump.ps1` 使用 `juicefs dump --binary`（未带 `--keep-secret-key`），dump 内 `SecretKey` 被替换为 `"removed"`：

- 直接 `load` 后 `juicefs status` 正常，但挂载报 `FATAL: object storage: format decrypt: secret was removed`，**内容级恢复失败**（K-05 首轮即卡在此处）。
- 反向尝试（从 db5 取 `setting.SecretKey` 再 `juicefs config --secret-key`）触发双重加密 → `SignatureDoesNotMatch`，**不可行**。
- 结论：**备份产物必须保留密钥（`--keep-secret-key`）并对 dump 文件做静态加密/最小权限托管**，否则"备份存在但无法恢复"，等同于无备份。演练中通过临时 `--keep-secret-key --binary` dump 完成恢复验证，验证后立即删除该 dump。

---

## 4. 偏差与残留

| 编号 | 偏差/残留 | 影响 | 处置 |
|---|---|---|---|
| D-A1 | 初版未做真实防火墙阻断，采用配置级注入 | 未验证内核级丢包行为 | **已闭环（2026-11-27 18:43）**：真实出站防火墙阻断复测 PASS（18/18 采样不可达、6/6 次 `status` exit=3、P0 `relay-down` 2→4、清理后规则计数 0、恢复后 exit=0），见 §2.2.2；配置级注入保留为不依赖管理员的等效手段 |
| D-A2 | 外部告警收件方（邮件/短信/webhook/云监控）未接入 | P0/P1 仅落本地台账 `J:\.agent\alerts\*.jsonl`，无人值守时无外部触达 | 列入 P2；`alertd` 通道已就绪，接入只需替换投递适配器 |
| D-K1 | 演练挂载用"本地卷 + 目录挂载点"，生产用盘符 | 挂载形态不同 | 已验证 `--as-local-volume` 可用；同机双挂同卷需注意卷名冲突 |
| D-K2 | 隔离库为 db6（ECS-A 6380/6），非独立实例 | 与生产共用同一 Redis 实例（不同 db） | 全程未触碰 db5；演练后 db6 保留快照，可按需 flush |
| D-K3 | 演练 dump 含可用密钥 | 短期敏感文件落盘 | 使用后立即删除并回读确认（`DELF=True`）；未上传任何位置 |
| D-K4 | 单兵执行，无第二人复核 | 操作风险 | 报告已附全部 InvokeId 与日志路径，可追溯复核 |
| K-D1 | manifest 20261126 行重复且命名错记 | 备份审计失真 | **已闭环（2026-11-27 22:47 回填）**：`run_jfs_dump.ps1` 追加逻辑改为幂等（同日同产物只写一行），本轮生产 dump 实测 manifest 仅新增单行 `20261127 → meta-daily-20261127.bin.enc`；历史重复行按「不改写历史数据」原则保留 |
| K-D2 | 元数据存在约 3008 个不可达 inode | 元数据膨胀/潜在垃圾 | 维护窗口评估后再决定是否清理 |
| D-L02-1 | P0 告警投递与业务同源（`J:`） | ECS-A 停机期 P0 仅落本地 ledger，19:56–19:58 报 `alerts-deliver-error PermissionError [WinError 5] 'J:\.agent'`，恢复后 19:59:02 补投 n=2 | **已闭环（2026-11-27 23:05 回填）**：`alertd` 改为「本地磁盘队列（`alerts-spool.jsonl`，tmp+fsync+os.replace）先行落盘 → 再推进 cursor → 独立 sink 重放」，`J:` 台账降级为 best-effort 缓存。ECS-A 实测台账不可写时 `rc=0`、`pending=2`、记 `alerts-ledger-degraded`；`--ledger-dir` 指向可写独立 sink 后重放 `delivered=2, pending=0`，spool 自动删除并写 `alerts-last-ok`。本机同样降级后重放 `delivered=1, pending=0`。外部触达仍需配置 `JFS_ALERT_WEBHOOK`（见 D-A2） |
| D-L02-2 | ECS-B/C 无 `JfsMount/JfsRedis` 同名服务（`SVC` 全 NA） | 服务级判据只能在 ECS-A 覆盖 | B/C 统一服务封装后再纳入服务级判据 |
| D-L02-3 | ECS-A 停机后 PC/B/C 的 `J:` 立即不可读（`J_READ=ERR`、`J_LIST=-2`） | 无缓存兜底 | 与 L-06 合并，按「明确只读 + 告警」设计，不依赖缓存 |
| D-L03-1 | `J:` 实测可写，与 `p-drive-dev.md` 记载的「挂载面只读」不一致 | 只读约束实属 `C:\网站架构设计`（rclone/WinFsp）面 | 方案中澄清两处只读边界，并为 `J:` 建立写权限基线与巡检 |
| D-L03-2 | 目录项计数口径不一（非隐藏 58/119 波动，`-Force`/Python 稳定 229） | 巡检数据可能误判 | 巡检统一用 `-Force` 或 `os.listdir`，基线固定 229 |
| D-L03-3 | L-03 写测试产生临时文件 | 已即时删除并复核 `AFTER=False` | 已处置，无残留 |
| D-L03-4 | 第 5 项「`agent.log` 无启动竞态」无可观测数据源（PC 窗口内无新行、A 侧无该文件） | 该项无法判定 | 四机统一 agent 日志落本地盘后再纳入判据 |
| D-L06-1 | 元数据中断后 PC 侧缓存可读仅 ~12s | 「缓存可读」不构成可用降级路径 | 改为显式降级（拒进入 + 告警），不依赖内核缓存 |
| D-L06-2 | `JfsMount` 无失败自启（同 D-L12-1），RTO 342s 主要为人工介入 | 元数据抖动即需人工 | **已闭环（2026-11-27 22:18）**：NSSM `AppExit=Restart` + SCM `sc failure` 三条重启动 + 计划任务 `JfsMountWatchdog`；依赖停机实测恢复 12s，见 §2.5 |
| D-L06-3 | 目录项在窗口内 26→119（中断前为缓存不完整视图） | 巡检基线漂移 | 恢复后 PC/ECS-A 一致为 119（`-Force` 229 口径见 D-L03-2） |
| D-L06-4 | 判据「四机全拒写（`MOD-019`）」与架构不符：协同写入面为 Tair，不经 `J:`，代码无该标识 | 该判据只能覆盖文件系统面 | 拆为「文件系统面拒写」与「协同写路径拒写」两条（后者由 L-04/L-05 覆盖） |
| D-L08 | 无 `--config/--backend` 覆盖，后端仅由固定 `config.yaml` 决定 | 无法构造「不继承配置」故障态 | 后续版本提供显式覆盖或独立 profile 后重测 |
| D-L11 | 按授权跳过 PC 重启 | 未覆盖 | 独立窗口执行，重启前保存演练状态 |
| D-L12-1 | `JfsMount` 无失败自启：juicefs 随元数据不可达退出后服务停留 Stopped | 需人工 `Start-Service JfsMount`，RTO 中 296s 为人工时间 | **已闭环（2026-11-27 22:18）**：`AppExit` 原已为 `Restart`（缺陷实为依赖连带停止）；已补 `sc failure` + `JfsMountWatchdog`，kill 9.4s / 依赖停机 12s 自愈，见 §2.5 |
| D-L12-2 | `fsck` 鉴权依赖 `META_PASSWORD` 环境变量 | 手工执行报 `FATAL: NOAUTH` | 运维手册注明，或改为受控凭据读取 |
| D-L12-3 | `fsck` 报 3016 个 dangling inode、无块级错误（INFO 级） | 与 L-06 同值，无停机前基线可比 | 单列垃圾回收评估，不在生产直接 `fsck --repair` |
| S3-1-A | dump 口令仅存于 ECS-B `C:\jfs-secrets\dump-pass.txt`（ACL：SYSTEM FullControl + Administrators Read） | 单机故障即口令丢失，备份不可解 | **待办（P1）**：口令需离线托管（纸质/密码库/KMS），助手全程未打印明文；同时把口令纳入周期性备份校验清单 |
| S3-1-B | 保留期内的旧明文 `meta-daily-20261127.bin` 未删除 | 短期敏感性残留 | **待办（保留期结束）**：人工确认后按 14d 过渡期淘汰，仅保留 `.enc` 产物 |
| R-1 | `%TEMP%` 下 `v441_*`、`D:\ops\drill\20261127\s31_p*` / `probe_s31_*`、`D:\ops\deploy\20261127\p0\probe_agents.ps1` 等一次性脚本 | 残留 | **已清理（2026-11-27 23:10）**：本轮下发脚本全部删除，仅保留权威源 `dump_crypto.py`、`run_jfs_dump.ps1`、`restore_drill.ps1`、`build_s31_payload.ps1` |
| R-2 | db6 保留演练快照（21335 inode） | 占用隔离库空间 | 如需回收：`flushdb`（db6）；本月恢复演练已复用该库并在演练后再次 `flushdb`（隔离守卫 `db=6`） |

---

## 5. 验收结论

| 项 | 原始判定（V4.4.1） | 回填结论（4.4.4 复测后） |
|---|---|---|
| L-01 主备切换 | 部分通过（P1 告警缺失） | **PASS**（切档 3.24s；`relay-switch` + `relay-recovered` 齐备） |
| L-07 双中继黑障 | **FAIL**，一票否决项③成立 | **PASS**（4.3s 内判定、P0 告警 1 条、57s 内投递、降级可见；③不再成立）；另：真实防火墙阻断复测亦 PASS（§2.2.2） |
| L-09 双中继 5min | 未通过（无 P0 告警/无降级） | **PASS（限 5min 窗口内）**；≥5min 长时窗口未实测 |
| L-02 停 ECS-A | BLOCK | **PASS**（+72s 只读 `rc=3`、P0 +0s 落账、RTO 524s；外发依赖 `J:` 已由 4.4.5 闭环，见 S2-5 行） |
| L-03 ECS-A 重启对账 | BLOCK | **PASS**（自启成功，RTO 111s/524s，对账 4/5，见 D-L03-1~4） |
| L-04 停 Tair 节点 | BLOCK | **仍 BLOCK**（无 Tair 控制台权限） |
| L-05 Tair 主节点故障 | BLOCK | **PASS**（双中继全断 `rc=3`、P0 增 1 条、恢复 0.6s、规则零残留） |
| L-06 停 JfsRedis 331s | BLOCK | **部分通过**（文件系统面拒写 + fsck 无损坏；缓存可读仅 12s，判据映射见 D-L06-4）。**补：** JfsMount 自启已闭环并复测，见 §2.5 |
| L-08 local 后端不被继承 | BLOCK | **仍 BLOCK**（架构缺口：无后端覆盖入口，仅健康基线） |
| L-10 fence 注入 | BLOCK | **PASS**（跨 3 次 epoch 单调、stale 拒写 20/20、还原 pre==post） |
| L-11 PC 重启 | BLOCK | **仍 BLOCK**（按授权跳过） |
| L-12 停 JfsRedis 63s | BLOCK | **部分通过**（RTO 355s、fsck 无损坏、审计连续；JfsMount 未自愈，D-L12-1）。**补：** 2026-11-27 22:18 已补自启并复测（崩溃 9.4s / 依赖停机 12s），见 §2.5 |
| S2-5 告警投递本地化 | —（新增，4.4.5） | **PASS**（回填 2026-11-27 23:05）：本地 spool 先落盘后推进 cursor；ECS-A 台账不可写时 `rc=0`/`pending=2`，独立 sink 重放 `delivered=2, pending=0` 且 spool 自动清理；本机同类重放 `delivered=1, pending=0`。外部触达（webhook/邮件/短信）仍待配置，见 D-A2 |
| K-02/K-03 备份产物 | 通过（含 manifest 缺陷 K-D1） | **PASS（限产物完整性）**，K-D1 幂等已修复；产物密钥策略缺陷转 S3-1 处理 |
| K-04 误删恢复 | 通过 | 不变 |
| K-05 内容级恢复 | **通过，RTO=118s，10/10 抽样一致** | 不变 |
| S3-1 备份加密与可恢复 | 未通过前提：每日 dump 去密钥、无法直接恢复 | **PASS（回填 2026-11-27 22:47）**：dump 改 `--keep-secret-key` 并以 AES-256-GCM（scrypt 派生）静态加密，产物 `meta-daily-20261127.bin.enc` 上传成功（`PROD_EXIT=0`）；db6 恢复演练 `DRILL_EXIT=0`、`state=OK`、nodes=24359 / edges=21336 / inodes=21336（`inodes>=edges`），临时明文即时删除；月度任务 `TraeJfsRestoreDrill` 已注册（每月 1 日 04:30，SYSTEM/HIGHEST） |
| K-06 fsck | 通过（rc=0，0 丢失/0 损坏），附 K-D2 | 不变 |
| K-08 审计归档 | 通过（CHK-09 PASS，window=63.0h） | 不变 |
| K-10 配置恢复 | 通过（CHK-13 PASS） | 不变 |
| K-11 生产卷健康 | 通过（CHK-15 PASS，backup-meta=1h） | 不变 |
| K-01/K-07/K-09/K-12 | BLOCK（无下载工具/无历史/无控制台） | 不变（未覆盖） |

**阶段二结论（回填）：** 初版「整体未通过」的三例失败项根因已全部整改，A 档复测闭环；L 组 12 例中 3 例通过、9 例为**未覆盖**。当前准确表述为「**已修复项复测通过，覆盖度不足，阶段二尚不能整体判定通过**」；一票否决项③的判定前提已消除，不再成立。另经真实防火墙出站阻断复测（§2.2.2）确认同一判据成立，偏差 D-A1 闭环。 **回填（P0-1 补做后）：** L 组覆盖度更新为 9/12 实测（7 PASS + 2 部分通过），L-04/L-08/L-11 仍为未覆盖，原因见 §2.2.3 与 §4。其中 L-06/L-12 的唯一失败项（JfsMount 不自愈，D-L12-1/D-L06-2）已于 22:18 完成整改与复测，见 §2.5。

**阶段三结论（回填 2026-11-27 22:47）：** 原「核心链路通过、备份密钥策略须整改」中的 P0 项 **S3-1 已闭环**——每日 dump 保留密钥并静态加密、口令最小权限托管、月度恢复演练任务已注册并首跑 PASS，故可宣称「**备份可恢复**」，但附三项约束：①口令需离线托管（S3-1-A）；②旧明文 `.bin` 待保留期结束淘汰（S3-1-B）；③恢复演练需积累 3 次月度记录后才可判定长期可靠。K-07/K-09/K-12/S3-2/S3-3/S3-4/S3-6 仍为未覆盖，阶段三整体仍未判定通过。

---

## 6. 证据索引

| 证据 | 位置 |
|---|---|
| L 组采样（基线/注入/恢复） | `D:\ops\drill\20261127\l_probe_base.csv`、`l_probe_l01b.csv`、`l_probe_l01rec.csv`、`l_probe_l0709.csv` |
| 配置备份与哈希 | `D:\ops\drill\20261127\config.yaml.bak`（`D4D33C6D…`） |
| L-07 真实防火墙阻断复测 | `D:\ops\drill\20261127\p0_2_l07_20261127-184350.log` / `.csv`、`p0_2_l07_20261127-184358_helper.log`、脚本 `p0_2_l07_fw_block.ps1` |
| CHK-11/CHK-12 历史取证 | `D:\ops\drill\20261127\chk11.json`、`chk12.json` |
| 复验输出 | `D:\ops\drill\20261127\verify-v441-dev.json` |
| ECS-B 演练日志 | `C:\jfs\logs\k21dump.txt`、`k21load.txt`、`k24mount.txt`、`k26dump.txt`、`k26load.txt`、`k26load2.txt`、`k28dump.txt`、`k28load.txt`、`k28mount.txt`、`k31fsck.txt` |
| 云助手 InvokeId | k20 `t-bj074ci3lzx9xq8`、k21 `t-bj074ci62zljojk`、k22 `t-bj074cifn8r9pfk`、k23 `t-bj074cihpqxqsjk`、k24 `t-bj074cin05hls00`、k25 `t-bj074cit89gnklc`、k26 `t-bj074ciz5h8mznk`、k28 `t-bj074cj9nmeroqo`、k29 `t-bj074cjknoynshs`、k31 `t-bj074cjqg59mayo`、k32 `t-bj074ck4qsthngg`、k33 `t-bj074ck6mruiosg` |
| 审计归档文件 | `J:\.agent\audit\audit-2026-11-27.ecs-a-*.jsonl`（17 个，3.51MB） |
| 4.4.4 发布制品（复测） | `J:\.agent\p4dist-trae-module-4.4.4.zip`（55870B，sha256 `d88959f816bfc21fe877485f5bd05cdef0d8165a45d61289c4c936c81a3addb0`）、`J:\.agent\sha16-manifest-4.4.4.txt`（22 条） |
| 复测告警台账 | `J:\.agent\alerts\pc-main.jsonl`（5 行）；PC 本地 `D:\ops\trae-module\alerts.jsonl` 尾部 `relay-switch` 16:24:01 / `relay-recovered` 16:24:01 / `relay-switch` 16:24:19 |
| 复测配置还原 | `J:\.agent\config.yaml` SHA256 回基线 `D4D33C6D…C4D6A9`（904B） |
| 三机部署 InvokeId（复测） | ecs-a `t-bj074czxi0uyyo0`、ecs-b `t-bj074czxk8f8sn4`、ecs-c `t-bj074czxm5zwxs0`（均 ExitCode 0） |
| P0-1 L 组实测日志 | `D:\ops\drill\20261127\p0_1_l02_20261127.log`、`p0_1_l02_pc_watch_20261127.log`、`p0_1_l03_20261127.log`、`p0_1_l05_20261127-1910*_*.log`（4 段 + csv）、`p0_1_l06_20261127.log`、`p0_1_l06_pc_watch_20261127.log`、`p0_1_l08_20261127.log`、`p0_1_l10_20261127-190929.log` / `.csv`、`p0_1_l12_20261127.log`、`p0_1_l12_pc_watch_20261127.log` |
| P0-1 云助手 InvokeId | L-02 `t-bj074dgowebwoao` / `t-bj074dgox0biolc` / `t-bj074dgtvldocg0` / `t-bj074dgtw6tb2tc` / `t-bj074dh8xs8r5s0` / `t-bj074dh8yhp7w8w`；L-03 `t-bj074dhlg9f181s` / `t-bj074dhtqkvz37k`；L-06 `t-bj074dfbb0b3wu8`；L-12 `t-bj074dee197vl6o` / `t-bj074dewooqtnuo` / `t-bj074df614jzcow` / `t-bj074df7jgeh3wg` |
| P0-1 告警台账与投递 | `D:\ops\trae-module\alerts.jsonl`（L-02 19:51:22 P0 / 19:59:00 P1；L-05 `relay-down` 4→5）、`D:\ops\trae-module\alerts-deliver.log`（19:56–19:59 失败与补投） |
| JfsMount 自启整改复测 | `D:\ops\drill\20261127\p0_1_jfsmount_recovery_20261127.log`；ECS-A 常驻看门狗 `C:\ProgramData\jfsmount\watchdog.ps1`（984B）+ 日志 `C:\ProgramData\jfsmount\watchdog.log`；计划任务 `JfsMountWatchdog`（SYSTEM / 每分钟） |
| JfsMount 复测 InvokeId | 探测 `t-bj074dtfs0bgmps`、配置+kill `t-bj074dti9hr0irk`、状态 `t-bj074dtlgsesjk0`、看门狗安装 `t-bj074dtt3uwrif4`、依赖停机复验 `t-bj074dtv3fb198g`（均 ExitCode 0） |
| S3-1 云助手 InvokeId | 前置探测 `t-bj074dwi92hij28`；加密+生产 dump `t-bj074dww79l4000`；恢复演练 `t-bj074dwx74mmuww`；任务核验/清理 `t-bj074dwz2ipiio0`（均 ExitCode 0） |
| S3-1 备份产物与任务 | ECS-B 产物 `meta-daily-20261127.bin.enc`（`PROD_EXIT=0`、`UPLOAD=OK`）；manifest 单行 `20261127 → meta-daily-20261127.bin.enc`；恢复演练报告 `restore-drill-last.txt`（`state=OK`、nodes=24359、edges=21336、inodes=21336）；计划任务 `TraeJfsRestoreDrill`（SYSTEM/HIGHEST、每月 1 日 04:30、`ExecutionTimeLimit=PT1H`、`MultipleInstances=IgnoreNew`、`StartWhenAvailable=true`、NextRun 2026-12-01 04:30）；`TraeJfsDump` LastTaskResult=0、Next=11/28 03:30 |
| S3-1 口令与脚本 | 口令 `C:\jfs-secrets\dump-pass.txt`（SYSTEM FullControl + Administrators Read，内容未打印）；权威源 `D:\ops\drill\20261127\dump_crypto.py`（AES-256-GCM/scrypt/MAGIC `TJENC1`）、`run_jfs_dump.ps1`（sha16 `E63325ED562F37E7`）、`restore_drill.ps1`、`build_s31_payload.ps1` |
| S3-1 密钥目录 ACL 收紧（2026-11-28 04:23） | InvokeId `t-bj074eqgj82ueps`：`icacls C:\jfs-secrets /inheritance:r` + 仅 SYSTEM/Administrators，原 ACL 备份 `C:\jfs-secrets-acl-20261128.txt`；收紧后 4 个文件 `READ_OK` 且 SHA256 与基线一致；`TraeJfsRestoreDrill` 实跑 `RESULT=0`（`state=OK`、nodes=24373/edges=21350/inodes=21350，`t-bj074eqirgtxaf4`）；`TraeJfsDump` 实跑 `RESULT=0`、产物 `meta-daily-20261128.bin.enc`（3387731B，manifest 单行，`t-bj074eqqvbxb4sg`） |
| S3-1 数字封装件复做冷恢复（2026-11-28 06:11） | `JFS-DP-2026-002.pkg.enc`（1747 B，SHA256 `CAF1ED6B…A2DE94`）；包 SHA256 = meta；`unseal dec ok plain=1697` → 包内 `dump-pass.txt` 指纹 `4C2564B5…593072` 匹配 → `dec ok plain=3387681` → `Backup Version: 1`、node=24375 / edge=21352 → db6 `UsedInodes=21352 ≥ edge` → 复清 db6；`RESULT=PASS`、`ExitCode 0`，`CLEAN_DIR_GONE/PLAIN_GONE/EXTRACT_GONE=True`。口令由保管人从 KeePassXC/打印件重新手打，脚本全程不读 `C:\jfs-secrets`（InvokeId `t-bj074eu2iwgpe68`/`t-bj074eypb22uozk`/`t-bj074f02jft6pkw`/`t-bj074f0a618ubk0`）。**包尚未落离线介质，S3-1-A 不关闭** |
| S2-5 部署与验证 InvokeId | 部署 A `t-bj074dxcjbzjpc0` / B `t-bj074dxcyxs7lds` / C `t-bj074dxdfzj99mo`；重启代理 A `t-bj074dxk5nulq80` / B `t-bj074dxktsbas5c` / C `t-bj074dxosw4vpc0`；ECS-A 降级验证 `t-bj074dxt8mnmayo`；独立 sink 重放 `t-bj074dxuwiyytxc`（均 ExitCode 0） |
| S2-5 本地队列证据 | ECS-A `alerts-spool.jsonl`（降级期 pending=2）→ 重放 `delivered=2, pending=0`；本机同流程 `delivered=1, pending=0`；`alerts-last-ok` 内容 `{"ts":"2026-11-27T23:03:17+08:00","n":1}`；降级日志标记 `alerts-ledger-degraded` |
| 4.4.5 发布制品 | `J:\.agent\p4dist-trae-module-4.4.5.zip`（57054B，sha256 `7524ad468d20bf5b596a29b5e44143fab230260907fcdc6d81ade9f2e31de89d`）、`J:\.agent\sha16-manifest-4.4.5.txt`；四机 `ver=4.4.5`，`status` 均含 `alerts` 字段；ECS 三机 `TraeModuleAgent` 重启后 `AGENT_PID` 更新（A=2072 / B=9344 / C=4892）、`RELAY=up` |

---

*本报告不含任何密钥/口令明文；文件名中的日期与哈希均为公开元数据。*