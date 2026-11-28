# TRAE 云地协同 · 多机监护操作指导书 V1.0

> 适用版本：`ta_guard.ps1` / `ta_probe.ps1` / `ta_daemon.ps1` / `ta_bootstrap_ecs.ps1` + `ta_config.json` V3.6.0
> 依据：《TRAE云地协同开发智能Agent实施方案_V3.4.md》第 8 章（工具规格）、第 9 章（部署与验收）
> 落盘位置：`p:\TRAE云地协同_多机监护操作指导书_V1.0.md`（＝PC 侧 `D:\网站架构设计\`）

---

## 1. 三方角色与拓扑

| 角色 | 实例 | COMPUTERNAME | 公网 | P: 挂载点 | 运维目录（ops） |
|---|---|---|---|---|---|
| **PC（地端，权威源）** | 本机 | `IZX9903XDSBI7MZ`（PC 自身名） | 无固定 | `P:` ＝ `D:\网站架构设计` | 无 `ops`，共享目录即 `D:\网站架构设计\.trae-sync` |
| **华北2（北京）L** | `i-2zebz5dnx9903xdsbi7m` | `IZX9903XDSBI7MZ` | 39.107.43.149 | `C:\mnt\pcweb` | `E:\ops\trae_agent` |
| **华北2（北京）K** | `i-2zeffnv2z8lslm2pptxk` | `IZZ8LSLM2PPTXKZ` | 8.141.4.200 | `C:\网站架构设计` | `C:\ops\trae_agent` |

关系一句话：**PC 是唯一作者，两台 ECS 是并列的两个读者/校验者**。P: 双向挂载让三方看到同一份源码；两 ECS 之间**互不通信**，只通过共享目录 `.trae-sync\` 交换清单与金丝雀应答。

> K 机为什么挂在 `C:\网站架构设计` 而不是 `D:`/`C:\PC_WebArch`：`subst` 盘符按登录会话生效，SYSTEM 计划任务看不到；挂载点直连目录才对 SYSTEM 可见（见 `ta_config.json` 的 `hosts.IZZ8LSLM2PPTXKZ.note`）。K 机只有 80GB 的 C: 卷，无 E:。

配置解析规则（V3.5 双机名解析层）：脚本按 `$env:COMPUTERNAME` 查 `ta_config.json` 的 `hosts.<NAME>`；命中则用该机的 `ecs_p_root` / `ecs_ops_root`，未命中回落到顶层旧机值（fail-safe，不改行为）。**新增机器只需在 `hosts` 里加一节，脚本零改动。**

---

## 2. 写权矩阵（违反即产生互覆盖）

| 产物 | 路径 | 唯一写者 | 其他方行为 |
|---|---|---|---|
| `manifest-pc.json` | `.trae-sync\` | **PC** | ECS 只读 |
| `canary-<id>.txt` | `.trae-sync\` | **PC** | ECS 只读（发现即应答） |
| `manifest-ecs-<COMPUTERNAME>.json` | `.trae-sync\` | **对应那台 ECS** | 另一台 ECS 不写、不删 |
| `ack-<id>-<COMPUTERNAME>.txt` | `.trae-sync\` | **对应那台 ECS** | PC 只读聚合并计往返时延 |
| `reports\diff-*.txt` | `.trae-sync\reports\` | 谁跑 Diff 谁写 | 读取时按首行识别生产者 |
| `ledger.jsonl` / `state\` / `EVOLUTION.md` / `ESCALATE.flag` | 各机 `ops` 目录 | **本机独占** | 不跨机读 |
| `ledger-pc.jsonl` | `.trae-sync\` | **PC** | `ta_fleet_status` 只读算 P95 |

三条硬约束：

1. **禁止**在 ECS 上跑 `ta_guard.ps1 -Mode Manifest -Side ECS`（必被硬拦截 `exit 3`），ECS 视角一律用 `-Mode RemoteManifest -Side ECS`（rclone 远端直连，绝不枚举挂载卷）。
2. **禁止**在 ECS 上跑 `-Mode Rules -Side ECS`（`exit 3`，规则扫描只在 PC 侧做）。
3. **禁止**手工改名/删除别的机器的 `manifest-ecs-*` / `ack-*-*`；清理只能由 PC 用 rclone 远端直连做（见 §7.4）。

---

## 3. 日常巡检：`ta_fleet_status.ps1`（3~4 台同开时的总仪表）

**在 PC 本地盘运行，只读聚合 `.trae-sync` 产物，不需要 SSH 到任何 ECS**（因此不受 P: 卷禁枚举铁律影响）。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_fleet_status.ps1"
# 可选：放宽新鲜度阈值（默认 90 分钟）
powershell -NoProfile -ExecutionPolicy Bypass -File "...\ta_fleet_status.ps1" -MaxAgeMin 180
```

判读：

| 输出行 | 含义 | 正常期望 |
|---|---|---|
| `host=PC role=manifest files=N age_min=A stale=False` | PC 清单条数与年龄 | `stale=False`，`age_min` < 阈值 |
| `host=<NAME> role=remote-manifest files=N delta_vs_pc=D` | 该 ECS 清单条数、与 PC 的差额 | `delta_vs_pc=0`（或仅本轮新建文件的差值） |
| `canary=<id> responders=K/L` | 该轮金丝雀谁应答了 | 两台都应答；无应答且 `answer_age_min>5` 判 rc=1 |
| `host=<NAME> role=diff age_min=A diverged=0` | 最新 Diff 的漂移数 | **`diverged=0`** |
| `ledger_pc ... p95_ms=.. sla_ms=8000` | 金丝雀往返 P95 | `p95_ms ≤ sla_ms` |
| `legacy_artifacts=...` | V3.5 遗留无后缀产物 | 应为空（见 §7.4） |

退出码：`0` 新鲜且一致 / `1` 过期或漂移 / `2` PC 清单缺失或共享目录不存在（通道断）。

---

## 4. 3~4 台 TRAE 同开规则

### 4.1 分工（推荐）

| 席位 | 机器 | 职责 | 禁止 |
|---|---|---|---|
| TRAE-1（主） | **PC** | 权威编辑、`Manifest`、`Canary`、`Rules`、跑 `ta_fleet_status` | 不要在 P: 上递归枚举（`Get-ChildItem -Recurse`） |
| TRAE-2 | **L（39.107.43.149）** | `RemoteManifest` → `Diff` → `Verify`；看本机 `ledger.jsonl` / `ESCALATE.flag` | 不跑 `Manifest -Side ECS`、不跑 `Rules -Side ECS` |
| TRAE-3 | **K（8.141.4.200）** | 同 TRAE-2（K 首次需先跑 `ta_bootstrap_ecs.ps1`） | 同上 |
| TRAE-4（可选，诊断） | 任一 ECS 或 PC | 只读排障：`ta_fleet_status`、读 `reports\`、`Verify` | **不得写共享目录**、不得改 `ta_config.json` |

### 4.2 并发编辑规则（最重要）

- **同一文件同一时刻只能有一台 TRAE 编辑**。P: 是 rclone 双向同步：两台同时改同一文件会以「后写覆盖」结束，且不会报错。
- 建议按目录分工（如 PC 负责 `backend\`、L 负责 `web\`、K 负责 `scripts\`），跨目录改动走 Git 提交而不是直接双写。
- 大文件（>1MB）避免高频整文件重写——历史上出过清零事故。
- 改完等 **≥12 秒**再回读（实测跨机可见延迟 10.3 秒：`--vfs-cache-mode full` + `--dir-cache-time 10s`），重要文件抽样比 SHA。早于该窗口回读会把「还没传播」误判成「内容丢失」。
- 高频状态文件（如 `self-evolving-agent\artifacts\*`）不参与漂移判定：已在 `ta_config.json` 的 `sync.churn_globs` 里登记，`Diff` 归入 `CHURN`（照实报数，但不进隔离区、不触发 rc=1）。
- 清单快照滞后不算漂移：ECS 侧 `manifest-ecs-*.json` 通常比 PC 侧快照早几秒生成，若升级/写入恰好落在两次快照之间，两侧哈希会不一致而本机文件其实已经是对的。`Diff` 遇到这种项会**先回读本机真实文件**再比 PC 的 SHA，相等则归入 `STALE_MANIFEST`（照实报数，不进隔离区、不触发 rc=1）；额外哈希次数由 `sync.stale_manifest_max`（默认 50）封顶，超限后按普通 `DIVERGED` 处理，避免大面积损坏时退化成全量重算。
- 快照早于写入同样不算漂移：镜像场景是**PC 侧快照**比写入更早（刚发布完新版本、PC 侧清单还没重新生成），此时两侧快照都无法裁决。`Diff` 若发现「本机文件与 PC 哈希不同、但本机文件 mtime 晚于两侧快照时间」，归入 `PENDING_SNAPSHOT`（照实报数，不进隔离区、不触发 rc=1）。它与 `STALE_MANIFEST` 共用同一套开关与额度（`sync.stale_manifest_recheck` / `sync.stale_manifest_max`），不新增配置键；下一轮 PC 清单刷新后若仍不一致，会自然回落为 `DIVERGED`，因此最多掩盖一轮。

### 4.3 定时任务不冲突

两台 ECS 的 `tra_agent_daemon` 任务都是 **5 分钟周期**，因为产物带主机后缀（`manifest-ecs-<COMPUTERNAME>.json`、`ack-<id>-<COMPUTERNAME>.txt`），并发运行不会互相覆盖；金丝雀由 PC 单写，两台同时应答反而让 PC 一次拿到两个 ack。

---

## 5. 八模式速查

| 模式 | 合法侧 | 命令 | 期望 |
|---|---|---|---|
| `Manifest` | **PC** | `ta_guard.ps1 -Mode Manifest -Side PC` | `TA-MANIFEST side=PC files=N`，rc=0；ECS 侧 rc=3 |
| `RemoteManifest` | **ECS** | `ta_guard.ps1 -Mode RemoteManifest -Side ECS` | 走 `rclone lsjson`，rc=0；rclone 缺失/超时 rc=2（fail-closed） |
| `Diff` | 两侧 | `ta_guard.ps1 -Mode Diff -Side <PC/ECS>` | 输出分类 `SAME / SAME_LAX / PC_ONLY / ECS_ONLY / DIVERGED / CHURN / STALE_MANIFEST / PENDING_SNAPSHOT`，`diverged>0` → rc=1（`CHURN` / `STALE_MANIFEST` / `PENDING_SNAPSHOT` 只报数不判失败） |
| `Verify` | 两侧 | `ta_guard.ps1 -Mode Verify -Side <...>` | 抽样重算 SHA，`ok/checked` 全额通过 |
| `Canary` | **PC** | `ta_guard.ps1 -Mode Canary -Side PC` | 写 `canary-<id>.txt` 并等 ack |
| `Ack` | **ECS** | `ta_guard.ps1 -Mode Ack -Side ECS` | 应答所有未 ack 的 canary |
| `Rules` | **PC** | `ta_guard.ps1 -Mode Rules -Side PC` | 只报 `file=` / `line=`，**不输出值**；ECS 侧 rc=3 |
| `Fleet` | 两侧 | `ta_guard.ps1 -Mode Fleet -Side ECS` | 跨节点看 `manifest-*.json`：`gen`（current/legacy）、`sha_coverage`、`age_min`；异常 rc=2 |

ECS 侧与 SFTP 有关的已知降级：SFTP 不返回哈希 ⇒ ECS 侧恒 `size-only`，Diff 汇总里 `hash_unavailable` 计数等于 `same_lax`，属预期，不是故障。

---

## 6. 故障处置

### 6.1 出现 `ESCALATE.flag`

触发条件：`breaker_limit=4` 连续失败，熔断打开。

1. **先取证**：读本机 `ops\ledger.jsonl` 最后 50 行、`state\probe-state.json`、`ESCALATE.flag` 内容。
2. `ta_probe.ps1 -DryRun` 复跑一次，确认失败项（`TA-PROBE-SUMMARY checks=7 fails=N escalations=1`）。
3. 若是被观察服务（`postgresql-x64-18`，`auto_restart=false`）：**不要重启**。它的 uptime 是审计门禁证据，重启即销毁证据。改为上报。
4. 修好根因后清熔断：删除本机 `ops\ESCALATE.flag` 与 `state\probe-state.json` 里的 `breaker_open`，再跑一次 `ta_probe.ps1 -DryRun` 确认 fail=0。

### 6.2 `pchannel FAIL`（通道断）

`ta_probe.ps1` 报 `pchannel FAIL sync_dir_missing_CHANNEL_DOWN` ＝ 挂载点看不到 `.trae-sync`：

1. 查 rclone 进程与挂载点：`Get-Process rclone`；K 机 `Test-Path 'C:\网站架构设计\.trae-sync'`。
2. 重启挂载（K 机示例）：`rclone mount pc: "C:\网站架构设计" --vfs-cache-mode writes`。
3. 恢复后 `ta_fleet_status.ps1` 应回 `rc=0`。

### 6.3 `diverged>0`

按 `reports\diff-*.txt` 里的 rel 逐条看：PC 与 ECS 内容都不对 → 以 **PC 为权威**；ECS 侧只是旧缓存 → 等下一轮 `RemoteManifest`；确属 ECS 上被误改 → 从 PC 覆盖（`rclone copy ... --inplace`）。

`STALE_MANIFEST` 不需要处置：它表示「本机文件已与 PC 一致，只是清单快照较早」，下一轮 `RemoteManifest` 会自然收敛。若同一个 rel 连续多轮仍是 `STALE_MANIFEST` 而不转为 `SAME`，说明快照生成本身卡住，按 §6.1 查通道。

`PENDING_SNAPSHOT` 同样不需要处置：它表示「本机文件比 PC 快照更新，快照还没捕捉到这次写入」，通常出现在刚发布完新版本的一轮里。下一轮 PC 清单刷新后会自动转为 `SAME`；若刷新后仍是 `PENDING_SNAPSHOT` 或转为 `DIVERGED`，才按 §6.1 排查（前者说明 PC 清单没有更新，后者说明两边内容真的不同）。

### 6.4 共享目录遗留物清理（只能 PC 做，rclone 远端直连）

V3.5 遗留的无后缀产物会让 `ta_fleet_status` 报 `legacy_artifacts=`：

```powershell
rclone deletefile "pc:/D:/网站架构设计/.trae-sync/manifest-ecs.json"
rclone deletefile "pc:/D:/网站架构设计/.trae-sync/ack-manual0001.txt"
rclone deletefile "pc:/D:/网站架构设计/.trae-sync/ack-rt1117a.txt"
```

**不要**删 `canary-*.txt`——金丝雀文件本来就不带主机后缀（PC 是唯一写者），不是遗留物。
挂载路径 `p:\...` 删除会报 `filename syntax is incorrect`，必须用 `pc:` 远端路径；刚写入不足 5 秒的删除失败，等 5 秒重试即可。

---

### 6.5 `TA-FLEET-ALERT`（跨节点代际/覆盖率告警）

`-Mode Fleet` 扫共享目录下所有 `manifest-*.json`，每节点一行 `TA-FLEET host=… local=… gen=… sha_coverage=… age_min=… status=…`，明细落 `fleet-status.json`。四种 `kind` 的处置：

| kind | 含义 | 处置 |
|---|---|---|
| `LEGACY_NODE` | 该节点清单缺 `stale`/`host` 字段 ⇒ 其工具链早于 step 0 自更新，**永远不会自愈** | 在该节点手工把 `deploy\trae_agent` 四件复制到本地 ops 目录并重建计划任务（见 §7） |
| `HASH_COVERAGE_LOW` | 清单里带 `sha` 的文件占比 < `min_sha_coverage`(0.95) | 同 `LEGACY_NODE`，通常是旧版 guard 产出 |
| `STALE_SNAPSHOT` | 清单 `age_min` > `manifest_max_age_min`(60) ⇒ 该节点 daemon/通道停了 | 查该节点 `Get-ScheduledTask tra_agent_daemon` 与 rclone 进程 |
| `MISSING_NODE` | 注册节点数 < `expected_nodes`(4) ⇒ 有机器没接入 | 核对未注册机器的 `ssh -R` 隧道与密钥授权 |

`LEGACY_NODE` 的关键之处：**该节点自己的 `Diff` 会报 `diverged=0` 看起来健康**（只能比 size/mtime，`hash_unavailable` 恒等于 `same_lax`）。只有 Fleet 的外部视角能揭穿，所以这一项不能只看本机结果。

---

## 7. K 机（8.141.4.200）首次引导

> 现状：22 端口可达，但 `root@` / `administrator@` 均 `Permission denied`（无免密凭证），**Agent 无法远程代跑**，必须在 K 机上手工执行本文步骤。

### 7.1 前置条件（三项缺一不可）

1. rclone 已安装且 `pc:` remote 已配置（指向 PC 侧 `D:\网站架构设计`）。
2. 已挂载到 `C:\网站架构设计`：`rclone mount pc: "C:\网站架构设计" --vfs-cache-mode writes`。
3. TRAE 已在 K 上安装并登录（并行开发同一文件夹）。

验证：

```powershell
Test-Path 'C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_config.json'   # True
Get-Content 'C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_config.json' -TotalCount 3
```

### 7.2 一键部署

在 **K 机上以管理员身份** 打开 PowerShell：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_bootstrap_ecs.ps1"
```

它会做：复制四件到 `C:\ops\trae_agent` → 生成 `.bak-<时间戳>` → SHA256 双侧核验（`PARITY match=True`）→ `ta_probe.ps1 -DryRun` 期望 `fails=0 / rc=0` → `ta_guard.ps1 -Mode Manifest -Side ECS` 期望 **rc=3**（硬拦截生效）→ 注册计划任务 `tra_agent_daemon`（每 5 分钟，`SYSTEM` / `HIGHEST`）。

可选参数：

```powershell
# 从别的同步源目录取件
... ta_bootstrap_ecs.ps1 -SourceRoot "C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent"
# 只落地文件、先不建计划任务
... ta_bootstrap_ecs.ps1 -SkipTask
```

退出码：`0` 全绿 / `1` 核验不一致（看 `PARITY` / `PARSE` 行）/ `3` 拦截未生效（危险，停止）/ `4` 源目录不可见 / `5` 计划任务注册失败。

### 7.3 验收三连（K 机执行）

```powershell
schtasks /Query /TN tra_agent_daemon /FO LIST          # Status=Ready, 每 5 分钟
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\ops\trae_agent\ta_guard.ps1" -Mode RemoteManifest -Side ECS
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\ops\trae_agent\ta_guard.ps1" -Mode Diff -Side ECS
```

期望：清单条数与 PC 接近、`diverged=0`、`ecs_only=0`；报告落在 `.trae-sync\reports\diff-*.txt`，回 PC 跑 `ta_fleet_status.ps1` 即可看到 `host=IZZ8LSLM2PPTXKZ role=remote-manifest ...`。

### 7.4 升级（后续版本）

源码改动经 P: 同步到 `C:\网站架构设计` 后，**重跑同一脚本**即可：脚本对已存在文件自动 `.bak-<ts>` 备份后再覆盖，并重新做 SHA 核验。**不要**手工复制——手工复制会跳过 PARITY 与语法门禁。

---

## 8. 9.2 十项验收对照

| # | 项目 | 通过标准 | L 机（IZX9903XDSBI7MZ）实测 | K 机（IZZ8LSLM2PPTXKZ） |
|---|---|---|---|---|
| 1 | 身份校验 | 元数据返回实例 ID | **PASS** `i-2zebz5dnx9903xdsbi7m` | 待引导（`i-2zeffnv2z8lslm2pptxk`） |
| 2 | 文件落地 | 四件尺寸/SHA 与挂载源一致 | **PASS** 四件 `parity=True` | 待引导（脚本内置 PARITY） |
| 3 | 探测试跑 | 输出 SUMMARY，postgres 仅观察 | **PASS** `checks=7 fails=0 escalations=0 dryrun=True rc=0` | 待引导（脚本内置 DryRun 门禁） |
| 4 | 计划任务 | 可见且 5 分钟 | **PASS** `tra_agent_daemon status=Ready`，Next Run 有效 | **PASS** `\tra_agent_daemon` 模式=就绪，Next Run `2026/11/17 17:42:00`，登录状态 交互方式/后台方式（SYSTEM） |
| 5 | 金丝雀 | 双向打通且账本有样本 | **PASS** `Ack rc=0 acked=2`，`ledger` 含 canary OK 样本 | 待引导 |
| 6 | 清单比对 | 四分类 + ECS 侧硬拦截 exit 3 | **PASS** `Diff rc=0 same_lax=8945 pc_only=1 ecs_only=0 diverged=0`；`Manifest -Side ECS` rc=3 | 待引导 |
| 7 | 规则扫描 | 只报 file/line 不泄漏值 | **PASS**（8.5H 演练，ECS 侧 rc=3 拒跑） | 同（规则扫描只在 PC 做） |
| 8 | 账本 | ledger.jsonl 持续写入 | **PASS** `ledger.jsonl` 2,156+ 行 | **PASS** `ledger.jsonl` 266 行，末条 `ts=2026-11-17T09:37:26Z`（`pchannel=OK`，`svc_postgresql-x64-18=UNKNOWN` 属未装 PG，非 FAIL） |
| 9 | 熔断演练 | DryRun 下 ESCALATE 可达 | **PASS**（Case A rc=2 / Case B rc=1，服务未重启） | 同（脚本同源） |
| 10 | 进化演练 | 有界调整或 NO-CHANGE | **PASS** `strike_max 3→4→5` 触上界，第 3 次 `no_change` | 同（脚本同源） |

说明：

- L 机 `pc_only=1` 是 PC 侧新建的 `ta_bootstrap_ecs.ps1` 晚于上轮 `manifest-pc.json`，下一轮 `Manifest` 后自然归零，**不是漂移**。
- `same_lax=8945` = `hash_unavailable=8945`，属 SFTP 不返哈希的既定降级，见 §5。
- K 机 10 项在 `ta_bootstrap_ecs.ps1` 跑完后，第 1/2/3/4/6/8 项由脚本现场打印；第 5 项由 PC 侧 `Canary` + `ta_fleet_status` 的 `responders=IZZ8LSLM2PPTXKZ` 证实；第 7/9/10 项与 L 机同源同脚本，按同一口径归档。
- K 机第 4/8 项已由 `schtasks /Query` 与 `ledger.jsonl` 实测关闭（2026-11-17 17:37 取证）；第 1/2/3/6 项待 `C:\ops\trae_agent\reports\bootstrap-*.log` 回传后关闭——注意 `<stamp>` 是模板占位符，真实文件名形如 `bootstrap-20261117173000.log`，取最新一份即可。

---

## 9. 退出码总表

| 脚本 | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| `ta_fleet_status` | 新鲜一致 | 过期/漂移 | 清单缺失或通道断 | — | — | — |
| `ta_guard` | 成功（含 `Fleet` 全节点 OK） | 有 FAIL / `diverged>0` | INDETERMINATE（fail-closed）；`Fleet` 有 LEGACY/STALE/MISSING | REFUSED（侧别门禁） | — | — |
| `ta_probe` | 全 OK | 存在 FAIL | ESCALATE（熔断打开） | — | — | — |
| `ta_bootstrap_ecs` | 全绿 | 核验不一致 | — | 拦截未生效 | 源目录不可见 | 计划任务注册失败 |
| `ta_daemon` | 正常 | — | — | — | — | — |

---

## 10. 一页速查

```powershell
# PC：出清单 + 金丝雀
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_guard.ps1" -Mode Manifest -Side PC
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_guard.ps1" -Mode Canary -Side PC

# ECS（两台都跑）：远端清单 + 比对 + 应答
powershell -NoProfile -ExecutionPolicy Bypass -File "<ops>\ta_guard.ps1" -Mode RemoteManifest -Side ECS
powershell -NoProfile -ExecutionPolicy Bypass -File "<ops>\ta_guard.ps1" -Mode Diff -Side ECS
powershell -NoProfile -ExecutionPolicy Bypass -File "<ops>\ta_guard.ps1" -Mode Ack -Side ECS
powershell -NoProfile -ExecutionPolicy Bypass -File "<ops>\ta_guard.ps1" -Mode Fleet -Side ECS

# PC：总仪表（3~4 台同开时的唯一入口）
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_fleet_status.ps1"
```

`<ops>`：L 机 `E:\ops\trae_agent`，K 机 `C:\ops\trae_agent`。

---

## 11. 冻结节点一次性修复（ta_repair_ecs.ps1）

### 11.1 什么情况需要跑

某台 ECS 的 `manifest-ecs-<COMPUTERNAME>.json` 满足以下任一特征，说明它的工具链**冻结在自更新之前**，自己永远不会升级（它跑的 daemon 就是旧的那个）：

- 清单里没有 `stale` / `host` 字段；
- `with_sha64 = 0`（全部哈希缺失，比对永远“通过”却毫无校验力）；
- `ta_daemon.ps1` 体积明显偏小（L 机基线 19359B），或 `ta_guard.ps1` 头部字段少于 12 个。

Fleet 模式会直接把这类节点标成 `TA-FLEET-ALERT kind=LEGACY_NODE`。

### 11.2 怎么跑（不需要动 PC）

在**阿里云 ECS 控制台 → 运维与监控 → 发送命令（Cloud Assistant）**，目标实例选该机，命令类型选 PowerShell，粘贴下面一行执行（SYSTEM 身份，无需登录）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_repair_ecs.ps1"
```

K 机（`i-2zeffnv2z8lslm2pptxk`）挂载点就是 `C:\网站架构设计`，可直接执行；L 机把路径换成 `E:\ops\trae_agent\ta_repair_ecs.ps1`（本地已有，等价于从 `W:\zhuxiang-jiu\deploy\trae_agent\` 取）。

先自检不做改动：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_repair_ecs.ps1" -DryRun
```

### 11.3 它做了什么（五段，全部幂等）

| 段 | 动作 | 失败退出码 |
|---|---|---|
| 1 | 定位挂载根与 `zhuxiang-jiu\deploy\trae_agent` 源目录 | 1 |
| 2 | **先校验**源 `ta_config.json`（JSON）与三个 `.ps1`（解析器），不合格则不碰线上 | 2 |
| 3 | 按 SHA256 比对，仅替换不同文件，旧文件留 `.bak-<时间戳>` | 3 |
| 4 | 校正 `tra_agent_daemon` 计划任务（SYSTEM、每 5 分钟、IgnoreNew、参数归一化比对，已正确则不重注册） | 4 |
| 5 | 立即跑一轮 `-Mode RemoteManifest -Side ECS` 作为可用性证明 | 5 |

输出末尾必为 `RESULT=OK repaired` 或 `RESULT=FAIL stage=...`，可直接用退出码判定。

### 11.4 修复后的判定标准

1. 该机清单出现 `"stale":false` 与 `"host":"<COMPUTERNAME>"`，`with_sha64` 接近文件总数；
2. 下一轮 Fleet 审计里该节点从 `legacy` 变为 `ok`；
3. `ta_guard.ps1` / `ta_daemon.ps1` 与该机 `exchange\` 内基线体积一致（L：54674B / 19359B）。

> 首次接入的全新机器仍走 `ta_onboard_new_ecs.ps1`（建隧道、装 rclone/WinFsp、挂载、注册任务）；`ta_repair_ecs.ps1` 只负责“已在编队、但工具链过期”的节点。

## 12. 实测踩坑与加固清单（V3.12 / 2026-11-18）

本节每一条都来自真实故障复现，不是推测。新增改动前请先对照本节，避免重复踩坑。

### 12.1 枚举必须有「硬墙钟超时」，`rclone --timeout` 不够

`--timeout` 是 IO 空闲计时器：反向上行隧道半开（TCP 已建立、对端已消失）时它**永不触发**，进程会挂在 socket read 上无限等。实测一次 `lsjson` 卡死超过 10 分钟（CPU 仅 1.3s），而计划任务是 `MultipleInstances=IgnoreNew`，后续 5 分钟触发全部被丢弃 —— 整个 Agent 静默停摆。

正确做法：用 `System.Diagnostics.ProcessStartInfo` 起子进程，`WaitForExit(ms)` 超时即 `Kill()`，返回码记 `rc=124`：

| 结果 | 处理 |
|---|---|
| `rc=0` | 正常解析 |
| `rc=124`（硬超时） | `staleEnum=true` → 复用上一份清单，不覆盖 |
| 其他非 0 | 同上；无旧清单则 fail-closed `exit 2` |

预算公式：`$hardSec = [Math]::Max($rcTimeout * 4, 600)`。低于健康一轮（本树剪枝后约 360–480s）会让每轮都退化成「复用旧清单」，Fleet 随即全员 stale。

同时把重定向流编码钉成 UTF-8：SYSTEM 会话没有控制台，PS 5.1 会按 OEM/GBK 解码 rclone 的 UTF-8 输出，中文路径直接乱码。

### 12.2 目录剪枝只能用 `--filter '- <dir>/'`

实测结论（同一棵树、同一版本 rclone）：

- `--exclude '**/<dir>/**'` —— **不剪枝**，递归仍吐 912 条 `.git` 条目并钻进 `node_modules`；
- `--filter '- <dir>/'` —— 在目录节点就剪掉，`.git` 命中降为 0。

尾斜杠表示「目录规则」，这是关键。`lsjson` 是单 goroutine 逐目录串行走，成本 = 目录数 × RTT（实测 66–75 files/s），不剪枝必然撞硬超时。

### 12.3 计划任务 `ExecutionTimeLimit` 必须 ISO-8601

`New-ScheduledTaskSettingsSet -ExecutionTimeLimit` 只认 `'PT20M'` 这类 ISO-8601 时长串；传 `'00:20:00'` 会抛类型错误或静默不生效。

### 12.4 枚举收缩门禁（防「挂载掉一半」被当成真删除）

远端枚举成功但文件数骤降，可能是挂载/隧道故障而非真删。门禁参数在 `ta_config.json`：

```json
"guard": { "enum_shrink_ratio": 0.5, "enum_shrink_min_files": 200 }
```

判据：非 stale 枚举 且 基线 ≥ `min_files` 且 本次 < `floor(基线 × ratio)` → 输出
`TA-REMOTE-MANIFEST status=REFUSED detail=enum_shrink ... keep_cache=1`，
**保留哈希缓存不剪枝**、不覆盖远端清单、退出码 2。这是「宁可停一轮，不可写坏基线」。

### 12.5 manifest 增加 `hash` 遥测块（把「sha 全空」变成可归因）

`manifest-ecs-<host>.json` 顶层 `hash` 字段：

| 字段 | 含义 |
|---|---|
| `enabled` | 1 = 本轮开启字节级哈希 |
| `hashed` / `cached` / `pending` | 本轮新算 / 缓存命中 / 预算耗尽沿用 |
| `fail` | 读取失败数（`read:<rel>:<异常类型>:<消息>` 取首条） |
| `hung` | 分块读超时次数（≥3 触发本轮整体放弃） |
| `err` | 首条错误，**K 机 sha 全空的定性依据就在这里** |

配合 Fleet 判据：`hashFail >= files` 或（`hashFail > 0` 且 `hashNew == 0`）→ `HASH_DEAD`，并输出 `TA-FLEET-ALERT kind=MOUNT_UNREADABLE`。此时不是「比对不一致」，而是「这台机的挂载对 .NET IO 不可读」，处理方式是重建挂载，不是重传文件。

### 12.6 P: 写权：Edit/Write 直写必失败，只能镜像回写

- `Edit` / `Write` 直写 `p:\...` → `EPERM: operation not permitted ... (os error 5)`；
- 正确流程：把远端文件镜像到**本地**临时目录 → 本地编辑 → `rclone copyto <本地> "pc:/D:/网站架构设计/<相对路径>" --inplace` → **≥12 秒**后回读双侧 size/md5。

查询侧同理：`rclone lsl` / `rclone lsjson` 走远端直连；读文件内容用 [System.IO.File]，`Test-Path` / `Get-Content` / `Get-FileHash` 对 WinFsp 挂载会误报 PathNotFound。

### 12.7 rclone v1.76.0 没有 `local:` 后端

`rclone listremotes` 只有 `pc:`。写 `local:C:/x` 会报 `didn't find section in config file ("local")`。**本地绝对路径直接写在参数里**（`C:/Users/...`）即可被当作本地后端。

### 12.8 PowerShell 5.1 单元素管道 `.Count` 返回 `$null`

```powershell
(@($arr) | Where-Object { $_.rel -eq 'x' }).Count -gt 0   # 命中 1 条时结果 False，假失败
(@(@($arr) | Where-Object { $_.rel -eq 'x' })).Count -gt 0 # 正确
```

写断言/门禁时一律双层 `@()`。本轮 `A_CACHE_KEPT` 假失败就是这个原因。

### 12.9 挂载存活判定不能用 `Get-Volume`

WinFsp 卷在 `Get-Volume` 里恒报 MISSING。用：

```powershell
Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='W:'"
```

读文件一律 .NET IO，并对每次分块读设 30s 超时；「读长 ≠ lsjson size」视为 torn read，不得入缓存。

### 12.10 四道「假信号」过滤器（顺序不可乱）

| 顺序 | 过滤器 | 拦掉的假信号 |
|---|---|---|
| 1 | `CHURN` | 高频写入目录造成的假漂移 |
| 2 | `STALE_MANIFEST` | 复用旧清单导致的假不一致 |
| 3 | `PENDING_SNAPSHOT` | 哈希预算未跑完导致的假缺哈希 |
| 4 | `Fleet` | `HASH_DEAD` / `HASH_LOW` / `LEGACY` 分流，退出码计入 |

Fleet 退出码：任一节点 `legacy + hash_low + hash_dead + stale + parse_error + missing > 0` → `exit 2`，**不允许**把「没校验成功」报成「健康」。

### 12.11 daemon 自更新（step 0）是唯一正确升级通道

ECS 侧 `E:\ops\trae_agent\` 对交互式 Shell 无写权，只有 SYSTEM 计划任务能写。所以升级一律：

1. 权威源改 `p:\zhuxiang-jiu\deploy\trae_agent\`（镜像回写，见 12.6）；
2. 等下一轮 `tra_agent_daemon`（每 5 分钟）的 step 0 自动拉取；
3. 校验：`E:\ops\trae_agent\ta_guard.ps1` 体积变化 + 出现 `ta_guard.ps1.bak-<ts>` 备份（旧版本归档）。

实测 18:15 一轮完成 V3.8(57043B) → V3.12(62104B) 自更新，备份 `ta_guard.ps1.bak-20261118181502`，`rc=0`。

> 注意：`RemoteManifest` 与 `Fleet` 受 `counter % 6 -eq 1` 门控，升级后要等到下一个门控轮才能看到新格式清单；中间的轮次只做 ack/probe，属正常。

### 12.12 box3（`i-2zehgtof3x067lkwjjha`）接入操作手册

**目标**：把第三台 ECS（公网 8.141.114.98 / 私网 172.18.192.60）接入同一套监护，使 `fleet-status.json` 从 `missing=1 / observed=3 / ok=2` 变为 `missing=0 / observed=4 / ok=3`。

**前置实测（L 机 5s 超时 TCP 探测）**：

| 目标 | 结果 |
|---|---|
| `8.141.114.98:22`（box3 公网） | **OPEN** |
| `172.18.192.60:22`（box3 私网） | **OPEN** |
| `8.141.4.200:22`（K 公网，对照） | OPEN |
| L 本机监听 | 仅 `127.0.0.1:2222` / `[::1]:2222`（pid 25288）→ box3 约定 **2224** 无冲突 |

**三条阻断项（不解决则 box3 永远 `missing=1`）**：

1. box3 的 `COMPUTERNAME` 未登记在 `ta_config.json` 的 `hosts` 里 → `ta_bootstrap_ecs.ps1` 直接 `exit=5 unknown host`，且它无法从实例 ID 推断。
2. 首发必须携带**当前 PC 权威源**（含 `self_update` 段的三件套）；旧副本不含 step 0，装上去就永久 legacy、自己永不自愈。
3. L 机**没有交互登录私钥**（`Permission denied (publickey)`），所以 box3 的首次引导不能由 Agent 远程代跑，只能在 box3 上执行（阿里云控制台 Workbench / VNC），或由 PC 侧执行。

#### 步骤 0：分工

| 步骤 | 在哪台 | 谁执行 |
|---|---|---|
| 1 登录 box3 | box3 | 你（阿里云控制台 Workbench） |
| 2 十段环境采集 | box3 | 你（粘贴输出回给我） |
| 3 改 `ta_config.json` 三件事 | L 机权威源 | 我（Agent） |
| 4 开 2224 反向隧道 | **PC** | 你（唯一必须 PC 的一步） |
| 5 配 rclone remote | box3 | 你 |
| 6 挂载 | box3 | 你 |
| 7 跑 bootstrap | box3 | 你 |
| 8 验收 `fleet-status` | 任一 ECS | 我（Agent） |

#### 步骤 1：登录 box3

阿里云控制台 → 实例 `i-2zehgtof3x067lkwjjha` → **远程连接 → Workbench（免密登录）**，先以 `administrator` 身份进 PowerShell。不要用 `root@` / `administrator@` 从 L 直连（实测 22 端口 publickey 拒绝）。

#### 步骤 2：十段采集（整段粘贴到 box3 的 PowerShell，把输出回贴）

```powershell
$ErrorActionPreference = 'Continue'
"=== 1 HOST ==="
$env:COMPUTERNAME
"=== 2 DISKS ==="
Get-CimInstance Win32_LogicalDisk | Where-Object { $_.DriveType -eq 3 } |
  Select-Object DeviceID, VolumeName,
    @{n='FreeGB';e={[math]::Round($_.FreeSpace/1GB,1)}},
    @{n='SizeGB';e={[math]::Round($_.Size/1GB,1)}} | Format-Table -AutoSize
"=== 3 CROOT ==="
Get-ChildItem C:\ -Force -ErrorAction SilentlyContinue | Select-Object Mode, Name | Format-Table -AutoSize
"=== 4 TOOLCHAIN ==="
foreach ($p in @('C:\mnt\rclone\rclone.exe','C:\mnt\ecs2pc_key','C:\mnt\pcweb','C:\网站架构设计','C:\ops\trae_agent','W:\')) {
  '{0} = {1}' -f $p, ([System.IO.File]::Exists($p) -or [System.IO.Directory]::Exists($p))
}
"=== 5 RCLONE CONF ==="
$c = "$env:APPDATA\rclone\rclone.conf"
"conf=$c exists=$([System.IO.File]::Exists($c))"
if ([System.IO.File]::Exists($c)) { (Get-Content $c) -replace '(?i)(key_file|pass|password)\s*=.*', '$1 = <redacted>' }
"=== 6 SSHD ==="
(Get-Service sshd -ErrorAction SilentlyContinue | Select-Object Name, Status, StartType | Format-List | Out-String).Trim()
"port22_local=" + (Test-NetConnection 127.0.0.1 -Port 22 -WarningAction SilentlyContinue).TcpTestSucceeded
"=== 7 PORT 2224 ==="
(Get-NetTCPConnection -LocalPort 2224 -ErrorAction SilentlyContinue | Measure-Object).Count
"=== 8 TASK ==="
schtasks /Query /TN tra_agent_daemon /FO LIST 2>&1
"=== 9 PSVER ==="
$PSVersionTable.PSVersion.ToString()
[Environment]::OSVersion.VersionString
"=== 10 ADMIN ==="
([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)
```

判读（不符时先处理，别急着往下走）：

| 段 | 期望 | 不符时的处理 |
|---|---|---|
| 1 HOST | 8~15 位大写字母数字，无空格/中文 | 它就是 `hosts` 的键，**逐字符**核对 |
| 2 DISKS | ≥1 条固定磁盘，`FreeGB ≥ 20` | 盘满先清；挂载缓存要空间 |
| 3 CROOT | 有 `Windows` / `Program Files` / `Users` | 确认不是精简镜像 |
| 4 TOOLCHAIN | 全 `False` 属正常（首次接入） | 若 `C:\网站架构设计` 已为 True，说明有旧挂载残留，先确认来源 |
| 5 RCLONE CONF | 不存在也正常（步骤 5 会建） | 已存在则复用其 `[pc]` 段，别覆盖 |
| 6 SSHD | `Status=Running`、`port22_local=True` | 不通则 `Set-Service sshd -StartupType Automatic; Start-Service sshd` |
| 7 PORT 2224 | `0`（全新机器，等步骤 4 开隧道） | 非 0 不一定是占用：`2` 多为**双栈活隧道**（`127.0.0.1` + `::1` 各 1 个 Listen）。box3 实测即此形态且为既有活隧道，验证后**直接复用、未换 2225**。判别法：配好步骤 5 的 `[pc]` 后跑 `rclone lsd pc:`——通则跳过步骤 4 复用现有隧道；仅当验证失败（确属他进程占用）才改用 2225，并在步骤 4/5 同步改 |
| 8 TASK | 「系统找不到指定的任务」 | 已有任务说明曾被部署过，先按 §7 复查再决定是否重建 |
| 9 PSVER | ≥ 5.1 | 低于 5.1 不支持本工具链 |
| 10 ADMIN | `True` | 否 → 关掉重开并「以管理员身份运行」 |

#### 步骤 3：我改 `ta_config.json`（三件事，你不需要动）

1. `version`：`3.11.0` → `3.12.0`（与脚本版本对齐，否则 step 0 的 age gate 失真）；
2. `hosts` 新增一节 `"<box3 COMPUTERNAME>"`：`ecs_p_root` / `ecs_ops_root` / `mount_require_letters`（或 `mount_require_paths`）/ `note`，与另外两台同构；
3. `expected_nodes` 保持 `4`（已正确，无需改）。

落地方式遵守 12.6：镜像到本地 `%TEMP%` → 编辑 → `rclone copyto ... --inplace` 回写 → 等 ≥12 秒后双侧核验字节数与首尾内容。

#### 步骤 3.5：box3 授权 `pcshare` 公钥（隧道账号，必须在 PC 开隧道之前做完）

**账号是双向不对称的，这是最容易踩死的一步**：

| 方向 | 账号 | 认证材料 | 账号属于 |
|---|---|---|---|
| **PC → ECS**（步骤 4 的 `ssh -R` 隧道） | **`pcshare`** | 公钥 `pc-pcshare-sftp` | 每台 ECS 上的本地账号 |
| **ECS → PC**（步骤 5 的 rclone `[pc]` 段） | **`ccvcc`** | 私钥 `C:\mnt\ecs2pc_key` | PC 上的账号 |

所以 `ssh ccvcc@8.141.114.98` 必然失败（box3 上不存在 `ccvcc`），表现为反复三次 `Permission denied, please try again.`。**换 PowerShell 版本解决不了**：`ssh.exe` 是 Win32-OpenSSH 自带二进制，pwsh 7 与 5.1 调的是同一个文件。

在 box3 上（Workbench / VNC，管理员 PowerShell）执行：

```powershell
# 1) 建账号（无密码）
$u = 'pcshare'
if (-not (Get-LocalUser -Name $u -ErrorAction SilentlyContinue)) {
    New-LocalUser -Name $u -NoPassword -Description 'L2TP VPN + SMB account'
}
Enable-LocalUser -Name $u

# 2) 加入 OpenSSH 组（中文系统组名可能不同，动态取）
$g = (Get-LocalGroup | Where-Object { $_.Name -like '*penSSH*' } | Select-Object -First 1).Name
Add-LocalGroupMember -Group $g -Member $u -ErrorAction SilentlyContinue

# 3) 写公钥（与 L/K 同一把，ASCII，末尾必须带换行）
$kf  = 'C:\ProgramData\ssh\pcshare_authorized_keys'
$key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPq/ybgO7LlAlewfyzBLGDORyJhC67jhd8Nll8oLf2n+ pc-pcshare-sftp'
[System.IO.File]::WriteAllText($kf, $key + "`r`n", [System.Text.Encoding]::ASCII)

# 4) 收紧 ACL（StrictModes 会拒绝继承来的写权限）
icacls $kf /inheritance:r
icacls $kf /grant "${u}:R" /grant "Administrators:F" /grant "SYSTEM:F"

# 5) sshd_config 追加（Match 必须位于文件末尾）
$cfg = 'C:\ProgramData\ssh\sshd_config'
Copy-Item $cfg "$cfg.bak-$(Get-Date -Format yyyyMMddHHmmss)"
$block = @"

AllowGroups administrators "$g"

Match User $u
    AuthorizedKeysFile C:/ProgramData/ssh/pcshare_authorized_keys
"@
if (-not (Select-String -Path $cfg -Pattern "Match User $u" -Quiet)) {
    Add-Content -Path $cfg -Value $block -Encoding ascii
}

# 6) 重启并自检
Restart-Service sshd
Start-Sleep -Seconds 2
& "$env:WINDIR\System32\OpenSSH\sshd.exe" -T | Select-String -Pattern 'allowgroups|authorizedkeysfile'
```

自检期望：出现 `authorizedkeysfile` 且值为 `C:/ProgramData/ssh/pcshare_authorized_keys`；`allowgroups` 含实际 OpenSSH 组名。

> 不要往 `C:\Users\ccvcc\.ssh\authorized_keys` 写：box3 上没有 `ccvcc` 账号；且 `AllowGroups` 已把可登录范围收窄到 `administrators` + `openssh users` 两个组，账号不在组内时公钥放在哪都不生效。

#### 步骤 4：PC 侧开 2224 反向隧道（唯一必须 PC 的一步）

PC 是唯一在 `127.0.0.1:22` 上跑 sshd 的机器，所以隧道方向固定是 **PC → box3**：

```powershell
# PC 侧 PowerShell（管理员）
while ($true) {
  ssh -N -R 2224:127.0.0.1:22 -o ExitOnForwardFailure=yes `
      -o ServerAliveInterval=15 -o ServerAliveCountMax=3 pcshare@8.141.114.98
  Start-Sleep -Seconds 10
}
```

成功判据（**在 box3 上**跑）：

```powershell
(Get-NetTCPConnection -LocalPort 2224 -State Listen -ErrorAction SilentlyContinue | Measure-Object).Count   # 期望 1；双栈时 2 也正常（127.0.0.1 + ::1）
```

报错对照：

| 现象 | 原因 | 处理 |
|---|---|---|
| `Connection refused` | box3 sshd 没起，或安全组没放 22 | 步骤 2 第 6 段 / 阿里云安全组入方向 |
| 反复三次 `Permission denied, please try again.`（并弹 password 提示） | 登录名写成了 PC 本地账号 `ccvcc`；或 `pcshare` 的公钥没落到 box3 | 用户名必须是 `pcshare@8.141.114.98`；公钥按**步骤 3.5** 落到 `C:\ProgramData\ssh\pcshare_authorized_keys`。与 PowerShell 版本无关 |
| `Permission denied (publickey)` | `pcshare` 已在，但公钥/ACL/Match 块没生效 | 回步骤 3.5 第 3~6 小节，用 `sshd -T` 确认 `authorizedkeysfile` 指向 `pcshare_authorized_keys` |
| `remote port forwarding failed` | box3 的 2224 已被其他进程占用（双栈活隧道可用时不会报此错） | 先按步骤 2 第 7 段判别活隧道（`2` = 双栈正常形态，`rclone lsd pc:` 通即可复用、无需重开）；确属占用才换 2225（三步同步改） |
| 隧道起来了但 rclone 报 `connection reset` | PC sshd 的 `AllowTcpForwarding` 关闭 | PC 侧 `sshd_config` 置 `AllowTcpForwarding yes` 后重启 sshd |

> 隧道断开时 `rclone mount` 会进入重连等待而不是退出，`ta_fleet_status` 会先看到该节点 `age_min` 超阈值（`STALE_SNAPSHOT`），再看到 `missing` 增长。这属于预期降级，不要当成挂载坏死。

#### 步骤 5：box3 配 rclone remote（四小步）

**5.1 搬运 `rclone.exe`**：从 [rclone 官网](https://rclone.org/downloads/) 下载同版本 1.76.0 的 Windows amd64 单体包，解到 `C:\mnt\rclone\rclone.exe`（本套工具链只用这一个文件，不需要 `rclone.exe` 旁的 dll）。

**5.2 搬运挂载用私钥**（二选一，**私钥绝不入 `P:`**）：

- 方案 A（复用现有）：把 L 机 `C:\mnt\ecs2pc_key` 通过 Workbench 的文件上传到 box3 的 `C:\mnt\ecs2pc_key`；
- 方案 B（新生成，隔离性更好）：

```powershell
ssh-keygen -t ed25519 -f C:\mnt\ecs2pc_key_box3 -N '""'
Get-Content C:\mnt\ecs2pc_key_box3.pub     # 交给 PC 侧追加到 PC 上 ccvcc 的 C:\Users\ccvcc\.ssh\authorized_keys（注意：这是 ECS→PC 方向，账号是 PC 的 ccvcc）
```

然后收紧 ACL（只留 Administrators / SYSTEM）：

```powershell
icacls C:\mnt\ecs2pc_key_box3 /inheritance:r /grant:r "Administrators:F" "SYSTEM:F"
```

**5.3 写 `rclone.conf`**（已存在则只追加 `[pc]` 段，不要覆盖他项）：

```powershell
New-Item -ItemType Directory -Force 'C:\mnt\rclone' | Out-Null
$confPath = "$env:APPDATA\rclone\rclone.conf"
if ([System.IO.File]::Exists($confPath)) { Copy-Item $confPath "$confPath.bak-$(Get-Date -Format yyyyMMddHHmmss")" }
$conf = @'
[pc]
type = sftp
host = 127.0.0.1
port = 2224
user = ccvcc
key_file = C:\mnt\ecs2pc_key
shell_type = cmd
md5sum_command = none
sha1sum_command = none
'@
Set-Content -Path $confPath -Value $conf -Encoding ascii
```

> `md5sum_command` / `sha1sum_command` 必须为 `none`：SFTP 侧本来就不返回哈希，留着命令只会每次多一轮失败调用。真正的内容校验由 ECS 侧字节级 SHA256（`ecs_hash`）承担，见 12.5。

**5.4 通断验证**：

```powershell
& C:\mnt\rclone\rclone.exe lsd "pc:/D:/网站架构设计" --timeout 30s    # 期望看到 .trae-sync / zhuxiang-jiu
& C:\mnt\rclone\rclone.exe size "pc:/D:/网站架构设计/.trae-sync"      # 期望非 0
```

报错对照：`connection refused` → 2224 隧道没起（回步骤 4）；`permission denied` → 私钥/用户不对；`no such host` → 把 `host` 写成 `127.0.0.1` 而不是公网 IP。

#### 步骤 6：挂载（两套命令，二选一）

```powershell
# 方案 A：盘符挂载（与 L 一致，推荐；Win32_LogicalDisk 可查，SYSTEM 计划任务可见）
& C:\mnt\rclone\rclone.exe mount pc: W: --vfs-cache-mode full --dir-cache-time 10s `
    --volname PC_WebArch --network-mode

# 方案 B：目录挂载（与 K 一致；若 rclone 报 directory-type mountpoint 不支持，改用方案 A）
& C:\mnt\rclone\rclone.exe mount pc: "C:\网站架构设计" --vfs-cache-mode full --dir-cache-time 10s
```

若选方案 A，`hosts.<box3>` 里写 `mount_require_letters: ["W:"]`、`mount_require_paths: []`；选方案 B 则相反（`mount_require_letters: []`、`mount_require_paths: ["C:\\网站架构设计"]`）。

验证（**必须用 .NET IO，不能用 `Test-Path` / `Get-Content` / `Get-FileHash`**，见 12.9）：

```powershell
[System.IO.Directory]::Exists('W:\zhuxiang-jiu\deploy\trae_agent')
[System.IO.Directory]::Exists('W:\.trae-sync')
Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='W:'" | Select-Object DeviceID, VolumeName, Size
```

#### 步骤 7：跑 bootstrap（免挂载优先）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "W:\zhuxiang-jiu\deploy\trae_agent\ta_bootstrap_ecs.ps1"
```

若挂载还没稳（`exit=4 source dir or mount not ready`），改用**免挂载兜底**——先 `rclone copy` 落到本地 staging，再以 staging 为 `SourceRoot`：

```powershell
$stage = 'E:\ops\stage'; New-Item -ItemType Directory -Force $stage | Out-Null
& C:\mnt\rclone\rclone.exe copy "pc:/D:/网站架构设计/zhuxiang-jiu/deploy/trae_agent" $stage `
    --include "ta_*.ps1" --include "ta_config.json" --inplace
powershell -NoProfile -ExecutionPolicy Bypass -File "$stage\ta_bootstrap_ecs.ps1" -SourceRoot $stage
```

（box3 若没有 E: 卷，把 `$stage` 换成 `C:\ops\stage`。）

退出码全表：

| rc | 含义 | 处置 |
|---|---|---|
| `0` | 全绿（`WARN` 允许） | 继续 |
| `1` | 核验不一致 / 解析失败 | 看 `PARITY` / `PARSE` 行，说明 staging 与 ops 双侧字节不同 |
| `3` | 拦截未生效（ECS 能跑 `Manifest` / `Rules`） | **危险，停止**，工具链版本不对 |
| `4` | 源目录或挂载未就绪 | 走上面的免挂载兜底 |
| `5` | `unknown host` | 步骤 3 的 `hosts` 键与 `$env:COMPUTERNAME` 不一致，逐字符比对 |

#### 步骤 8：验收（在任一 ECS 上跑，我这边执行）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "E:\ops\trae_agent\ta_guard.ps1" -Mode Fleet -Side ECS
```

`fleet-status.json` 判据：

| 字段 | 接入前 | 接入后目标 |
|---|---|---|
| `missing` | 1 | **0** |
| `observed` | 3 | **4** |
| `ok` | 2 | **3** |
| `expected_nodes` | 4 | 4（不变） |
| box3 的 `generation` | — | **`current`** |
| box3 的 `sha_coverage` | — | 首轮可能 <0.95，**第 2~3 轮**才补齐 |

任一不达标时的定性：`LEGACY` → 工具链没带上 `self_update`，重跑步骤 7；`HASH_DEAD` / `TA-FLEET-ALERT kind=MOUNT_UNREADABLE` → 挂载对 .NET IO 不可读，重建挂载（不是重传文件）；`STALE_SNAPSHOT` → 查 `tra_agent_daemon` 任务与 2224 隧道。

#### 最容易踩的 6 个坑

1. **`hosts` 键必须逐字符等于 `$env:COMPUTERNAME`**（大写、无空格）。不一致就是 `exit=5`，且日志只说 `unknown host`，不告诉你差在哪。
2. **首发不带 `self_update` 段 = 永久 legacy**。该机的 daemon 不会自升级，Fleet 会一直报 `LEGACY_NODE`，而它自己的 `Diff` 永远是 `diverged=0`（只能比 size/mtime），看起来「很健康」。
3. **隧道方向是 PC → box3**，不是 box3 → PC；且隧道登录账号是 **ECS 上的 `pcshare`**，不是 PC 本地账号 `ccvcc`。写成 `ccvcc@` 会反复弹 `Password` 并三次 `Permission denied, please try again.`——这不是网络问题，也不是 PowerShell 版本问题。
4. **私钥只放 `C:\mnt\`，永不入 `P:`**，并且用 `icacls` 收到 Administrators/SYSTEM。
5. **`subst` 盘符对 SYSTEM 隐身**：交互式会话里 `P:` 好使不代表计划任务里好使。挂载用 WinFsp 盘符（`Win32_LogicalDisk` 可查）或直连目录。
6. **首轮 `sha_coverage < 0.95` 不是故障**：`ecs_hash` 每轮预算 5000 文件 / 2GB / 1500s，8952 个文件要 2~3 轮才补齐。判失败前先看 `hash.pending` 是否仍在下降。
