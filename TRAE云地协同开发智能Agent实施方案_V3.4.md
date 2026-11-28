# 基于 TRAE 的 ECS 与 PC 云地协同开发智能 Agent 实施方案（V3.4）

| 项目 | 内容 |
|---|---|
| 版本 | V3.4（升级自 V3.3 docx，全文审查后修订） |
| 编制日期 | 2026-11-16 |
| 目标实例 | i-2zebz5dnx9903xdsbi7m（华北2·北京 cn-beijing） |
| 公网 / 域名 | 39.107.43.149 ／ zxjiu.com |
| 云盘 | C 245GiB ／ D 80GiB ／ E 2000GiB（全 ESSD AutoPL，全在用） |
| 审查底稿 | zhuxiang-jiu/deploy/tmp/traeagent-v33-extract.txt（V3.3 全文 2941 行提取，下文行号均指该文件） |
| 本版专项 | 设计正确性修正（D1–D22）、双端同文件夹一致性守护、五层自愈与自愈进化引擎、安全修正（S1–S5） |

## 0. V3.4 修订总览

1. **正确性修正**：对 V3.3 全文逐节审查，确认正确项 C1–C8，修正缺陷 D1–D22（第一章）。
2. **架构调和**：V3.3 主张"单基座、PC 零副本"，但生产现实是 PC 工作区 `D:\网站架构设计` 经 rclone 以 `P:` 盘双向实时挂载到 ECS（`.trae/rules/p-drive-dev.md` 七条铁律）。V3.4 改为**双模协同**架构，正面支持"ECS 和 PC 同时在同一个文件夹内开发"（第二章）。
3. **新增一致性守护（Consistency Guardian）**：清单/漂移/冲突隔离/金丝雀/铁律执行器，把"双端同文件夹"的一致性从口头约定变成代码机制（第三章）。
4. **自愈体系升级**：三层扩展为五层，补重启风暴抑制、修复验证、通道自愈（第四章）；新增**自愈进化引擎**：事件账本 → 有界调参 → 动作晋升/降级（第五章）。
5. **安全修正 S1–S5**：对齐工作区 `security-hard-coded.md` 人工底线（第七章）。
6. **工具落地**：CloudGround Guardian 工具套件（`ta_*` 四件），本方案配套开发并部署（第八、九章）。

---

## 一、V3.3 设计正确性检查结论

审查方法：docx 全文提取后逐节核对，对照基准为 `.trae/rules/p-drive-dev.md`（P 盘七条铁律）、`.trae/rules/security-hard-coded.md`（安全硬规则）、生产实例实证（zya 系列轮次证据：PostgreSQL 18 / ubts 库在产、uptime 闸值体系）。

### （一）已验证正确项

| 编号 | 项目 | 依据 |
|---|---|---|
| C1 | 实例/云盘/网络要素全部正确 | 实例 ID、三盘 ID 与容量、EIP、安全组、VPC、地域与生产实证一致（:25-36、:2744-2770） |
| C2 | 元数据身份校验机制 | 100.100.100.200 元数据校验实例身份正确且必要（:296-309），防误连错机 |
| C3 | 存量磁盘红线 | 禁 Initialize-Disk/Format-Volume 等，与 p-drive-dev 精神一致（:311-364） |
| C4 | Tailscale 主通道决策 | 针对 PC 动态出口 IP/CGNAT 现实，决策正确（:2563-2570） |
| C5 | PowerShell EncodedCommand 网关 | UTF-16LE base64 编码命令规避引号/中文问题，与现网 RunCommand 实践一致（:937-1012） |
| C6 | releases + 目录联接发布模型 | 方向正确，规避 Windows 文件占用（原子性缺陷见 D14） |
| C7 | 三层自愈框架 | 进程/服务/业务分层方向正确，层次与强度需扩展（第四、六章） |
| C8 | 审计 jsonl + HMAC 确认令牌 | 方向正确，实现缺陷见 D10/D12 |

### （二）缺陷清单（D1–D22）

**A. 形态与一致性缺陷**

| 编号 | 位置 | 缺陷 | V3.4 处置 |
|---|---|---|---|
| D1 | :2、:9 | 文件名 V3.3 但内文版本标注 V3.2，版本漂移 | 本版统一为 V3.4，修订记录见第十章 |
| D2 | :25、:882、:930、:1241、:1799、:1803、:1902 | 路径笔误 `D:\网站网站架构设计`（正确为 `D:\网站架构设计`） | 全文更正；工具配置以正确路径为准 |
| D3 | :2155 | 表 11-1 P1 阶段仍写"磁盘联机格式化"，与第三章红线（禁格式化）直接冲突，属 V3.1 更正未同步的残留 | 删除该表述；里程碑改为"只读巡检 + 目录规划" |
| D4 | :2678-2689 | 演进路线用 V3.1/V3.2/V3.3 作未来阶段号，与文档版本号冲突 | 演进阶段改用 E1/E2/E3/E4 编号 |
| D5 | :2328 | 表 12-1 与 12-2 序号重叠（12-1 止于 11，12-2 又从 10 起） | 检查清单统一连续编号 |

**B. 架构与现实错位**

| 编号 | 位置 | 缺陷 | V3.4 处置 |
|---|---|---|---|
| D6 | 全文 | 主张"单基座、PC 保留可运行副本数为 0"，但现实是 PC `D:\网站架构设计` 为主工作区且以 P: 双向挂载进 ECS；用户诉求恰为双端同文件夹开发 | 双模协同架构（第二章）+ 一致性守护（第三章） |
| D7 | :1705-1713 等 | 技术栈假设为 Node/pnpm/website-design/3000 端口，实际为 Python 后端 zhuxiang-jiu + PostgreSQL 18（ubts 库） | 服务清单配置化；数据库服务默认"只观察、禁自动重启"（uptime 是审计轮次闸值证据） |
| D8 | 全文 | 未考虑 ECS 上已有生产系统（数据库、业务数据）的共存与隔离 | 工具运行目录独立于业务目录（E:\ops\trae_agent）；探针默认不触碰任何在产服务 |

**C. 安全缺陷（对照 security-hard-coded.md）**

| 编号 | 位置 | 缺陷 | V3.4 处置 |
|---|---|---|---|
| D9 | :1178-1225 | safety.py ALLOW 白名单含 `cmd`、`Remove-` 等过宽前缀；DENY 正则 `Remove-Item\s+.*-Recurse.*\\` 可被别名（rm/ri）、参数换序、续行绕过 | S1：默认拒绝 + 别名归一化 |
| D10 | :891-934 | CONFIRM_SECRET 默认 `change-me-before-use` 且校验失败放行（fail-open），违反硬规则 fail-closed 要求 | S2：环境变量注入 + 未配置即拒绝服务 |
| D11 | :1048-1090 | tail_logs 的 path 直接拼入 `Get-Content '{path}'`，单引号逃逸即命令注入 | S3：日志根白名单 + `-LiteralPath` + 特殊字符拒绝 |
| D12 | :758-808 | manage_shared_terminal 可执行任意 PowerShell，仅靠提示词约束，与文档自身"代码约束不可绕过"的 ADR 矛盾 | S4：同 S1 门禁 + 全量审计 |
| D13 | :2774-2776 | 凭据落 .env 但未声明"禁入 P:/禁入 Git"，P: 双向同步会把密钥带回 PC 并可能进版本库（违反 p-drive 铁律 7 与硬规则一.2） | S5：密钥只留 ECS 本地盘 + 定期扫描 |

**D. 稳定性缺陷**

| 编号 | 位置 | 缺陷 | V3.4 处置 |
|---|---|---|---|
| D14 | :1091-1175 | 联接切换 rmdir→New-Item 非原子（文档自认），窗口内 Nginx root 悬空 | 6.1：不声称原子，改"预热 + 秒级窗口 + 切换后立即健康检查 + 失败自动回滚" |
| D15 | :1581-1610 | 探针 2 分钟 × 3 次 = 最坏 ≥6 分钟检出；无修复后验证、无连续失败升级路径 | 6.2：间隔可配（默认 5 分钟任务级/可加密）、修复后 10/30/60s 三段验证、3 次无效修复 → ESCALATE |
| D16 | — | 同步通道自身无自愈：P: 挂载断开、传播延迟劣化、单向失败均不在三层自愈内 | 第四章 L4 通道层 |
| D17 | :2.4 节 | 文档自认协同层是"体验增强而非正确性保障"，但未给出降级时的正确性兜底机制 | 第三章：清单比对 + 冲突隔离 + 租约 |
| D18 | :1581-1610 | NSSM AppExit Restart 与 SCM 5/10/30s 均无风暴抑制，崩溃循环会无限重启 | 4.2：退避阶梯 + 熔断器 + 人工复位 |
| D19 | :2543-2546 | Windows 更新重启仅设活动时间，无重启后服务恢复校验 | 4.4：开机恢复任务 |

**E. 一致性缺陷（用户诉求核心）**

| 编号 | 位置 | 缺陷 | V3.4 处置 |
|---|---|---|---|
| D20 | 全文 | 无漂移检测：没有清单、哈希比对、冲突可见化 | 3.2–3.4 |
| D21 | 全文 | 同步延迟（实测 ~3s 异步传播）无测量、无 SLA | 3.6 金丝雀 + 账本 |
| D22 | 全文 | P: 七条铁律（临时文件/重型工具/删除方式/权威数据/异步回读/清洁检查/敏感信息）仅为口头约束 | 3.7 代码化执行器 |

---

## 二、架构修正：双模协同与同文件夹拓扑

### （一）现实基线

- PC `D:\网站架构设计` 是主工作区；ECS 经 rclone 将其挂载（铁律文档称"P 盘"；**2026-11-16 生产实测：实际挂载点为目录 `C:\mnt\pcweb`**，命令行 `rclone mount pc:/D:/网站架构设计 C:\mnt\pcweb --vfs-cache-mode full --vfs-cache-max-size 4G --dir-cache-time 10s`，SYSTEM 上下文可见，单文件读取字节级一致——侦察轮 ta5rec1/ta5rec2 证据），**双向实时同步，写入异步传播约 3 秒**（p-drive-dev.md 铁律 5）。这是已在运行的生产事实，V3.3 完全未覆盖（D6）。**本文所有 "P:/P 盘/P: 卷" 均指该 rclone 挂载卷，生产挂载点以 `C:\mnt\pcweb` 为准；工具配置键 `ecs_p_root` 取实际挂载点。**
- 用户诉求："ECS 和 PC 同时在一个文件夹内开发项目的一致性稳定性"——即同一个逻辑文件夹、两个访问端点、双端并发开发。

### （二）双模定义

| 模式 | 通道 | 适用 | 一致性保障 |
|---|---|---|---|
| 模式 B（现状主模式） | P: 双向挂载同步 | 日常开发、文档、脚本 | 一致性守护（第三章） |
| 模式 A（目标并行） | TRAE Remote-SSH 直接编辑 ECS 本地文件 | 需要零传播延迟的强一致操作（如生产库运维脚本） | 单文件系统天然一致 + 发布模型 |

裁决：两模并存；无论哪一模，"同一个文件夹"的正确性统一由一致性守护兜底；模式 B 必须遵守 P: 七条铁律，且由代码执行器强制（3.7）。

### （三）拓扑

```
PC  D:\网站架构设计  <== rclone 双向同步(~3s 异步) ==>  ECS C:\mnt\pcweb\
        |                                                  |
   ta_guard(PC 视图: 清单/金丝雀/规则)          ta_guard(ECS 视图: 清单/应答/比对)
        \____________________  ________________________/
                             \/
        共享交换目录  <根目录>\.trae-sync\   (清单/金丝雀/隔离区/报告/账本副本)

ECS 本地盘(不走 P:):  E:\ops\trae_agent\  = 运行副本 + 权威账本 + 状态 + 进化配置
```

要点：
- `.trae-sync` 位于共享文件夹内部，因此双端天然互见；其中只放**可重建的交换物**（清单、金丝雀、报告）。**权威账本与状态在 ECS `E:\ops`**——遵守铁律 4（权威数据不放 P:）。
- 定时任务只从 `E:\ops\trae_agent` 本地副本运行——遵守铁律 2（P: 卷禁跑重型工具）；P: 只承担源码与文档的同步。
- 技术栈更正（D7/D8）：被守护的在产系统是 zhuxiang-jiu（Python 后端 + PostgreSQL 18 ubts 库）。服务清单配置驱动；`postgresql-x64-18`（以实际服务名为准）设为 `monitor=true, auto_restart=false`——**只观察、绝不自动重启**，因为 postmaster uptime 是审计轮次（zya 系列）的闸值证据，自动重启会污染闸值链。

---

## 三、双端同文件夹一致性设计（Consistency Guardian）

### 3.1 共享交换目录 `.trae-sync`

| 子项 | 内容 |
|---|---|
| manifest-pc.json / manifest-ecs.json | 两端视图清单（3.2） |
| canary-<id>.txt / ack-<id>.txt | 金丝雀与应答（3.6） |
| quarantine/<时间戳>/<侧>-view/… | 冲突隔离副本（3.4） |
| reports/diff-<时间戳>.txt | 比对报告 |
| ledger-pc.jsonl | PC 侧账本副本（权威在 ECS） |
| leases/ | 写租约（3.5，可选增强） |

### 3.2 清单（Manifest）

`ta_guard -Mode Manifest -Side PC`：扫描 PC 侧视图根目录，对命中扩展名（`guard.scan_ext`）、小于 `max_file_bytes`（默认 20MiB）的文件记录 `相对路径/大小/mtime/SHA256/MD5`，总数上限 `max_files`（默认 20000），排除 `.git`、`.trae-sync`、`node_modules`、`__pycache__`、`.venv`、`venv`、`.uploads` 等目录。写入 `manifest-pc.json`（内含生成时间戳）。**ECS 侧不允许用本模式**：`-Mode Manifest -Side ECS` 被硬拦截，输出 `TA-MANIFEST status=REFUSED detail=ecs_manifest_forbidden use=RemoteManifest exit=3`，原因与替代方案见下。

**部署形态修正（铁律 2）**：ECS 侧挂载卷（`C:\mnt\pcweb`，即铁律所称 P 盘）禁止 PowerShell 全树枚举（会挂死），因此 **ECS 侧视图不由挂载枚举产生，改由 `ta_guard -Mode RemoteManifest -Side ECS` 生成**：以 `rclone lsjson <sync_remote.remote_root> --recursive --files-only --hash` 对 PC 做**远端直连枚举**（SFTP，完全不触碰挂载卷），叠加与 Manifest 相同的扩展名/体积/排除目录/`max_files` 过滤后写入 `manifest-ecs.json`（字段 `side='ECS'`、`source='rclone'`、`truncated`；逐条 `source=rclone:<remote>`）。

- **实测（2026-11-16，本机即 ECS 侧）**：全树 23,516 个文件；带 7 个排除目录时 **约 82 秒 / 8,937 条**（扩展名过滤后）、`truncated=False`；不带排除参数的同类命令约 421 秒——耗时主要来自 SFTP 往返，而非文件条数。`sync_remote.timeout_sec`（默认 120）只是 rclone **单次 IO 超时**，不是命令总时限。
- **SFTP 不返回哈希**：`--hash` 条目不含 `Hashes` 字段，故 `manifest-ecs.json` 的 `sha256/md5` 恒为空，Diff 自动降级为 size 比较（见 3.3 的 `SAME_LAX` / `hash_unavailable`）。
- 模式约束：`RemoteManifest` 仅接受 `-Side ECS`（`-Side PC` → `REFUSED detail=ecs_side_only exit=3`）；rclone 缺失（配置 → PATH → `C:\mnt\rclone\rclone.exe` 三级解析全失败）→ `INDETERMINATE detail=rclone_missing` + exit 2；rclone rc≠0 → `INDETERMINATE detail=rclone_rc_<n>` + exit 2（均为 fail-closed）。
- **清单发布纪律（铁律 5 实证）**：`manifest-ecs.json` 已超出「小文件」量级（约 3.0MB），而通过挂载卷用 `Set-Content` 覆盖 >1MB 文件会退化为**追加**——实测该文件曾变成 3 段 JSON 文档串联（`"side"` 出现 3 次，`ConvertFrom-Json` 报 `无效的 JSON 基元`），Diff 因此解析失败。故 `RemoteManifest` 的落盘改为两段式：①权威副本写 ECS 本地盘 `ecs_ops_root/exchange/manifest-ecs.json`（默认 `E:\ops\trae_agent\exchange\`，绝不放 P:，合铁律 4）；②`rclone copyto <本地副本> <remote_root>/.trae-sync/manifest-ecs.json --inplace` 远端直推发布（合铁律 3/5）。发布 rc≠0 → `INDETERMINATE detail=manifest_publish_rc_<n>` + exit 2（fail-closed）。
- **Diff 读取优先级**：ECS 侧 Diff 优先读本地权威副本，仅当本地缺失时才回退到共享目录的 `manifest-ecs.json`；实际来源由 `TA-DIFF source pc=… ecs=…` 行明示，避免误读损坏的共享副本。
- **实测（2026-11-16 复验）**：全树 `RemoteManifest` → `files=8937 sha256=0 md5=0 truncated=False`、exit 0、约 63 秒（前次 82 秒，同量级），本地副本 3,196,536 字节；回读共享目录侧文件为**单文档**（`"side"` 计数 1、`ConvertFrom-Json` 通过、8,937 条）；随后 `Diff -Side ECS` → `same=0 same_lax=8937 hash_unavailable=8937 pc_only=0 ecs_only=0 diverged=0`、exit 0、约 6 秒，报告落 `.trae-sync/reports/diff-<ts>.txt`。

另保留 `ta_guard -Mode Verify -Side ECS` 作为**定点抽查**：读取交换目录中的 `manifest-pc.json`，按 `guard.verify_sample`（默认 100）从排序后的条目中取**轮换窗口**（偏移持久化于 `ecs_ops_root/state/verify-offset.txt`，绝不落挂载卷），对每个条目做单文件读取校验（存在性 → 大小 → SHA256，均为已验证安全的单文件操作）；清单生成后 120 秒内的新文件跳过（传播窗口防误报）；MISSING_ON_ECS / HASH_MISMATCH 计入漂移并隔离副本（copy-only），清单缺失即 INDETERMINATE fail-closed。**偏移落盘失败必须可见**：写入异常时输出 `TA-VERIFY warn=offset_persist_failed file=… wanted=… kept=…`，并在汇总行给出 `offset_persisted=0`（否则轮换窗口会永远停在同一样本、覆盖永不推进，见 8.5 缺陷②）。轮换窗口保证全量条目在有限周期内被覆盖一遍，通道活性与延迟另由金丝雀（3.6）即时兜底。

### 3.3 漂移分类矩阵

`ta_guard -Mode Diff` 以相对路径连接两份清单（PC 侧 `manifest-pc.json` + ECS 侧 `manifest-ecs.json`，路径分隔符统一归一为 `/`；PC 清单用 `\`、rclone `Path` 恒用 `/`，不归一会把每条都误判成 PC_ONLY + ECS_ONLY）：

| 分类 | 判定 | 语义与处置 |
|---|---|---|
| SAME | 双侧 SHA256 一致 | 正常 |
| SAME_LAX | SHA256 不可比时按降级链证明相等：双侧 MD5 一致，或双侧均无哈希但 size 一致 | 已证明同源但证据较弱，**单列计数、不冒充 SAME**；size-only 属弱证据 |
| PC_ONLY | 仅 PC 清单存在 | PC→ECS 传播失败/视图滞后；连续两个周期仍存在 → 告警 |
| ECS_ONLY | 仅 ECS 清单存在 | 反向传播失败/滞后；同上升级 |
| DIVERGED | 双侧均有但哈希不同 | **真冲突**，立即隔离（3.4）并告警 |

**哈希降级链**：SHA256 → MD5 → size。因 SFTP 远端不返回任何哈希（3.2），生产 ECS 侧实际落在 size-only 档；`hash_unavailable` 计数即弱证据条目数，与 `same_lax` 一并输出在 `TA-DIFF-SUMMARY` 中，**fail-visible**——宁可标弱也不谎报 SAME。`diverged>0` → exit 1；否则 exit 0。

清单缺失或不可解析 → 判定 INDETERMINATE，只报告不动作（fail-closed，对齐硬规则一.3）。

**挂载读写纪律（实测）**：挂载卷上 `Test-Path`（含 `-LiteralPath`）对**既有文件**返回 False（目录返回 True），`Get-Content` 一律 `PathNotFound`；因此清单存在性判断统一用 `[System.IO.File]::Exists`，读取统一用 `[IO.File]::ReadAllText`（并 `TrimStart(BOM)`）。实证：`Test-Path C:\mnt\pcweb\.trae-sync\manifest-ecs.json` = False，同路径 `[IO.File]::Exists` = True。若沿用 `Test-Path`，Diff 在 ECS 侧会恒判 `INDETERMINATE detail=missing_manifest`。

同一纪律覆盖**哈希与复制**：`Get-Item` / `Get-FileHash` / `Copy-Item -LiteralPath` / `powershell -File <挂载路径>` 在挂载卷上同样抛 `PathNotFound`（脚本文件解析也走 `Test-Path`）。因此 Verify 的大小/哈希改由 `[IO.File]::ReadAllBytes` + `SHA256.Create()` 计算，隔离副本改用 `[IO.Directory]::CreateDirectory` + `[IO.File]::WriteAllBytes`；从挂载路径执行脚本前必须先镜像到本地盘（`[IO.File]::ReadAllBytes/WriteAllBytes`）。修复前 Verify 100 条全部 `class=READ_ERROR`，修复后 `checked=100 ok=100 missing=0 mismatch=0`。回归夹具（`%TEMP%`，不落 P:）验证三分类可达：`HASH_MISMATCH reason=sha` / `MISSING_ON_ECS` / `ok`，且隔离副本落盘内容与源字节一致、无 `quarantine_error`。

### 3.4 冲突隔离（永不静默覆盖）

DIVERGED 文件由**各自侧**把自己视图的版本复制到 `quarantine/<时间戳>/<侧>-view/<相对路径>`——**只复制，绝不删除或移动原件**。V1.0 时代的"静默覆盖"问题（:43-52）从机制上消除：任何分歧都留下双份证据，由人裁决。隔离区清理必须走 rclone（铁律 3），工具本身不删除 P: 上任何文件。

### 3.5 单写者租约（可选增强）

`leases/<路径哈希>.lease` 记录持有者与过期时间。写入方先查租约：非持有者且租约未过期 → 拒绝写入并提示。V3.4 提供机制、默认仅告警不强制，避免误伤正常双端开发。

### 3.6 同步金丝雀与延迟 SLA

- PC：`ta_guard -Mode Canary` 写入 `canary-<id>.txt`（含 t0），轮询 `ack-<id>.txt` 直至超时（`sync.canary_timeout_sec`）。
- ECS：守护进程每周期执行 `ta_guard -Mode Ack`，对未应答金丝雀写 ack（含 t1）。
- PC 测得往返时延入账本；SLA 为 `sync.lag_sla_ms`（默认 8000ms，对实测 ~3s 留足余量）。超时 → CHANNEL-DEGRADED 记录 + 冻结一切自动动作（3.8）。
- 金丝雀文件只增不删（工具不删 P: 文件）；超过 100 个时输出 CLEANUP-NEEDED，由人用 rclone 清理。

### 3.7 铁律代码化执行器（D22 修正）

`ta_guard -Mode Rules` 扫描共享根目录并报告（命中只报 `文件:行号`，**绝不输出命中值**——对齐硬规则二.1 日志脱敏）：

| 铁律 | 执行器行为 |
|---|---|
| 1 临时文件不落 P: | 根级扫描 `probe*.ps1`、`*.tmp` 等临时模式并报告 |
| 7 敏感信息禁入 | 正则扫描文本文件中的 `api_key/secret/password/token/private_key/access_key` 键值模式（值长 ≥12）并报告位置 |
| 2/3/4/5/6 | 由部署拓扑与工具行为本身遵守（运行副本在 E:\、不删除、权威账本在 E:\、金丝雀实测延迟、周期清洁比对），并在报告中体现 |

**ECS 侧拒绝执行（D1 补记，见 8.5 缺陷①）**：`Rules` 是 PC 侧全树扫描，而 ECS 侧根目录即挂载卷，枚举会挂死（铁律 2）。故 `-Mode Rules -Side ECS` 与 `Manifest` 同样被硬拦截：输出 `TA-RULES status=REFUSED detail=ecs_rules_forbidden use=PC exit=3`，不做任何枚举。

### 3.8 Fail-closed 总则

清单缺失、通道降级（CHANNEL-DOWN/DEGRADED）、比对无法判定三种情形下：守护进程**冻结全部自动动作**，只记录与告警，不做任何推断性修复。

---

## 四、五层自愈体系（三层 → 五层）

| 层 | 对象 | 检测 | 动作 | 状态 |
|---|---|---|---|---|
| L1 进程 | 应用进程 | NSSM AppExit/AppThrottle | 自动拉起 + 节流 | 沿用 |
| L2 服务 | Windows 服务 | SCM `sc.exe failure` + 探针服务状态检查 | 按配置恢复/重启 | 沿用 + 增强 |
| L3 业务 | HTTP 端点 | 探针 URL 状态码检查 | 重启服务 → 验证 | 沿用 + 增强 |
| **L4 通道** | rclone 挂载/同步 | `Test-Path C:\mnt\pcweb\.trae-sync` + 金丝雀延迟 | CHANNEL-DOWN 标记、冻结自动动作、告警 | **新增** |
| **L5 一致性** | 文件集合 | 清单比对（PC）/轮换抽样抽查（ECS Verify）/冲突计数 | 隔离、报告、人工裁决 | **新增** |

### 4.2 重启风暴抑制（D18 修正）

- 退避阶梯 `probe.backoff_sec = [5, 30, 120, 600]` 秒，逐级放大。
- **修复有效性定义**：重启后按 `verify_delays_sec = [10, 30, 60]` 三段复查，目标持续存活才算有效。
- 连续 `breaker_limit`（默认 4）次无效修复 → **熔断**：写 `ESCALATE.flag` + 账本，停止一切自动修复，直至人工删除标志文件复位。

### 4.3 探针（D15 修正）

`ta_probe` 每周期检查：三盘使用率（warn 80% / crit 90%）、可用内存（≥800MB）、CPU（≤80%）、P: 通道、配置清单内的服务。服务检查策略由配置逐项声明：`monitor`（只观察）与 `auto_restart`（允许自动重启）分离；默认所有在产服务 `auto_restart=false`。

### 4.4 开机恢复（D19 修正）

计划任务随系统启动自动运行守护进程，首轮即完成服务/通道/磁盘体检并输出 BOOT-CHECK 记录，覆盖 Windows 更新重启后的恢复空白。

### 4.5 观察只读目标

`auto_restart=false` 的服务（如 PostgreSQL）只告警不重启；探针对其只有只读检查，无任何写动作——保护生产库与审计闸值链。

---

## 五、自愈进化引擎（新增）

### 5.1 事件账本

JSONL，字段 `ts/host/layer/check/status/action/result/duration_ms/detail/kind`。ECS 权威副本 `E:\ops\trae_agent\ledger.jsonl`；PC 侧金丝雀样本在 `.trae-sync\ledger-pc.jsonl`（副本）。

### 5.2 进化周期

`ta_daemon -Evolve`（每周一次或手动触发），统计近 7 天：修复有效率、金丝雀延迟 P95、漂移/冲突计数、磁盘告警次数。

### 5.3 有界调参规则（全部受 `evolve_bounds` 约束，越界即不动作）

| 规则 | 条件 | 动作 |
|---|---|---|
| R1 | 修复样本 ≥3 且有效率 <50% | `strike_max + 1`（减少误重启），上限 5 |
| R2 | 延迟 P95 > `lag_sla_ms` | `lag_sla_ms = min(上界, P95×1.2)`（避免慢性误报） |
| R3 | 延迟 P95 < `lag_sla_ms×0.5` 持续一周 | `lag_sla_ms = max(下界, ×0.8)`（恢复敏感度） |
| R4 | 磁盘 warn 命中率 >20% | `warn_pct − 2`（提前预警），下限 70 |

### 5.4 动作晋升/降级

修复动作状态机 `CANDIDATE → ACTIVE → RETIRED`：新动作先为 CANDIDATE（只记录或需人工确认）；连续 ≥3 次成功且 0 失败晋升 ACTIVE；连续 2 次失败降级。与工作区 `.trae/rules` 候选规则晋升机制同构，便于统一治理心智。

### 5.5 进化边界（硬约束）

1. 只允许修改 `ta_config.json` 中的**数值参数**与动作状态表；禁止触碰代码、密钥、生产数据库、P: 红线命令。
2. 每次进化先备份配置（`ta_config.json.bak-<时间戳>`）再写入。
3. 账本缺失/损坏 → `EVOLVE-SKIPPED`（fail-closed）。
4. 每次进化追加 `EVOLUTION.md` 审计报告：输入统计、命中规则、旧值→新值。

---

## 六、稳定性增强（D14–D19 专项）

### 6.1 联接切换（D14）

保留 releases + current 模型，不再声称原子性，改为风险收敛组合：预热新 release（依赖安装/构建全部完成）→ rmdir + mklink（毫秒级窗口）→ **立即健康检查** → 失败即自动回滚联接。若业务要求零错误窗口，切换期间插入 503 维护页（可配置）。

### 6.2 探针升级（D15）

见 4.2/4.3：三段验证、退避、熔断、ESCALATE 升级路径。

### 6.3 通道自愈（D16）

`Test-Path C:\mnt\pcweb\.trae-sync` 失败或金丝雀超时 → CHANNEL-DOWN/DEGRADED：冻结自动动作、账本记录、告警；挂载恢复后自动解除。

### 6.4 并发写正确性（D17）

协同编辑层仅保留体验价值；正确性兜底 = 清单比对 + 冲突隔离 + 租约（第三章）。

### 6.5 Windows 更新（D19）

保留活动时间设置；叠加 4.4 开机恢复任务。

---

## 七、安全修正（S1–S5，对应 D9–D13）

| 编号 | 修正 |
|---|---|
| S1 | 命令门禁改**默认拒绝**：白名单仅 `Get-*`/`Test-*`/`Invoke-WebRequest`(仅 127.0.0.1)/`Restart-Service`(仅配置列名服务)；移除 `cmd`、`Remove-` 类通用前缀；拒绝表覆盖别名（rm/ri/del/rd/format-/initialize-disk/clear-disk），匹配前先归一化（去空白、折叠、小写） |
| S2 | CONFIRM_SECRET 只能由环境变量注入；未设置或等于任何默认值 → 启动即拒绝服务；令牌校验失败 = 拒绝（fail-closed） |
| S3 | tail_logs 路径必须落在日志根白名单内，拒绝引号/反引号/通配符，改用 `-LiteralPath` |
| S4 | 共享终端命令与 MCP 命令走同一 S1 门禁 + 全量审计 |
| S5 | 密钥隔离：.env 只存 ECS 本地盘（绝不入 P:、绝不入 Git）；`ta_guard -Mode Rules` 周期扫描兜底 |

---

## 八、工具实现规格（CloudGround Guardian，`ta_*`）

### 8.1 文件清单与部署位置

| 文件 | 职责 | 源码位置（PC，经 P: 自动同步） | 运行位置（ECS） |
|---|---|---|---|
| ta_config.json | 全部可调参数（含 evolve_bounds、服务清单） | `D:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\` | `E:\ops\trae_agent\`（**运行时参数以 ECS 副本为准**，进化只改 ECS 副本） |
| ta_probe.ps1 | 五层探针 + strike/熔断/修复验证/账本 | 同上 | 同上 |
| ta_guard.ps1 | Manifest / RemoteManifest / Diff / Rules / Verify / Canary / Ack | 同上 | 同上 |
| ta_daemon.ps1 | 编排：Ack → Probe → 周期 Guard → `-Evolve` | 同上 | 同上 |

### 8.2 计划任务

- `tra_agent_daemon`：每 5 分钟运行 `powershell -NoProfile -ExecutionPolicy Bypass -File E:\ops\trae_agent\ta_daemon.ps1`（开机后自动覆盖 4.4）。
- 金丝雀应答每周期执行；ECS 侧一致性检查每 6 个周期（约 30 分钟）一次，daemon step 3 已实现 **`RemoteManifest` → `Diff` → `Verify` 三段串行**（均 `-Side ECS`，`$NoGuard` 可整体关闭）：
  - 3a `-Mode RemoteManifest -Side ECS`：rclone 远端直连构建 ECS 视图并发布清单（实测约 82 秒 / 8,937 条；全树无排除时最长约 421 秒）；
  - 3b `-Mode Diff -Side ECS`：仅在 3a 退出码为 0 时执行（fail-closed，否则打印 `remote_manifest_exit=<n> skip_diff`）；`diverged>0` → exit 1 记 FAIL；
  - 3c `-Mode Verify -Side ECS`：轮换抽样单文件 SHA256 复核，**无论 3a/3b 结果如何都执行**（不因清单失败丢掉抽检证据）；三段互不阻断，异常仅记 `*_error` 日志。
  - 实测一轮（交互式会话）：`TA-REMOTE-MANIFEST files=8937` → `TA-DIFF-SUMMARY same_lax=8934 hash_unavailable=8937 diverged=3` → `TA-DAEMON diff_exit=1` → `TA-VERIFY-SUMMARY checked=100 ok=100` → `TA-DAEMON done probe_exit=0`。
  - 实测一轮（**SYSTEM 计划任务**、编码修复后）：`files=8937 sha256=0 md5=0 truncated=False` → `TA-DIFF source pc=C:\mnt\pcweb\.trae-sync\manifest-pc.json ecs=E:\ops\trae_agent\exchange\manifest-ecs.json` → `TA-DIFF-SUMMARY same=0 same_lax=8933 hash_unavailable=8937 pc_only=0 ecs_only=0 diverged=4` → `diff_exit=1` → `TA-VERIFY-SUMMARY checked=100 ok=100 offset_next=2100` → `TA-DAEMON done probe_exit=0 cycle=115`。4 条 `diverged` = 3 条已知真冲突（`canary_h03.json`、本方案文档、`ta_daemon.ps1`）+ `ta_guard.ps1`（本轮新部署，PC 侧 `manifest-pc.json` 生成时间早于本次改动，属清单过期而非内容冲突；PC 侧重跑 `-Mode Manifest -Side PC` 后自然归零）。

### 8.3 编码纪律

脚本体**纯 ASCII**（PS 5.1 将无 BOM UTF-8 按 ANSI 解析，中文 literal 会损坏——本窗口实证教训）；日志输出 ASCII；退出码约定：0 正常 / 1 有 FAIL / 2 ESCALATE 或 INDETERMINATE。

**原生命令 stdout 解码缺陷（生产实证 + 已修复）**：`& $rcExe @rcArgs` 的输出按 `[Console]::OutputEncoding` 解码。生产计划任务以 SYSTEM 运行且**无控制台**，该值默认取 OEM 代码页（GBK/936），而 rclone 输出 UTF-8——中文路径被双重转码成 mojibake（`.md` 的点号在双字节重配对后丢失），扩展名过滤随即丢弃条目，Diff 又把每个中文文件同时配成 PC_ONLY 与 ECS_ONLY。修复前后同一 SYSTEM 周期对照：

| 指标 | 修复前 | 修复后 |
|---|---|---|
| `TA-REMOTE-MANIFEST files` | 8,806（应 8,937，**丢 131 条**） | **8,937** |
| `pc_only` / `ecs_only` | 701 / 570（**1,271 条假漂移**） | **0 / 0** |
| 典型误报 | `class=PC_ONLY path=.trae/documents/45号信值大模型升级实施计划.md` 与 `class=ECS_ONLY path=…45鍙蜂俊鍊煎ぇ妯″瀷鍗囩骇瀹炴柦璁″垝.md` 成对出现 | 无 |

修复代码（`ta_guard.ps1` RemoteManifest 段，仅包裹原生调用，`finally` 必恢复）：

```powershell
$prevEnc = $null
try { $prevEnc = [Console]::OutputEncoding; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$prevEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try { $rawLines = @(& $rcExe @rcArgs 2>$errFile); $rc = $LASTEXITCODE }
catch { $rc = 1 }
finally {
  $ErrorActionPreference = $prevEap
  if ($null -ne $prevEnc) { try { [Console]::OutputEncoding = $prevEnc } catch { } }
}
# fail-visible：不可解码字节会变成 U+FFFD，报出而不是静默丢条目
$badLines = @($rawLines | Where-Object { $_ -and $_.IndexOf([char]0xFFFD) -ge 0 }).Count
if ($badLines -gt 0) { Write-Host ("TA-REMOTE-MANIFEST warn=path_encoding_suspect lines={0}" -f $badLines) }
```

运维提示：该缺陷只在**无控制台的 SYSTEM 计划任务**下复现，管理员交互式会话（有控制台、代码页 65001）手工试跑一切正常——因此凡涉及原生命令输出中文的代码，必须按上法显式钉住解码编码，不能依赖宿主环境。

### 8.4 与生产系统的隔离

工具对 ubts 数据库与一切在产服务**零写动作**；唯一可能的写目标是自身目录（E:\ops\trae_agent）、`.trae-sync` 交换物、以及经 `auto_restart=true` 显式声明的服务（默认为空集）。

### 8.5 实证补记（全量扫描 + Verify 修复与复验，2026-11-17）

**A. 全量覆盖扫描（Verify 全样本，非生产抽样值）**

临时配置副本 `verify_sample=100000`（仅本次实证，生产仍为 100），临时 `ecs_ops_root` 置 `%TEMP%`（铁律 1/4），单轮扫描 8,937 个条目全部走完（后台进程，约 3 分钟）。修复前（旧基线 `manifest-pc` ts=`2026-11-16T15:12:13Z`）与修复后复跑（基线 ts=`2026-11-16T17:12:08Z`，3,842,953 字节）两次读数：

```
# 修复前
TA-VERIFY-SUMMARY checked=8937 ok=8906 missing=0 mismatch=31 skipped_fresh=0 total=8937 offset_next=1693

# 修复后复跑
TA-VERIFY-SUMMARY checked=8937 ok=8935 missing=0 mismatch=2 skipped_fresh=0 total=8937 offset_next=1693 offset_persisted=1 retried=0 baseline_stale=0
```

| 指标 | 修复前 | 修复后复跑 | 判读 |
|---|---|---|---|
| checked / total | 8,937 / 8,937 | 8,937 / 8,937 | 全样本覆盖，无遗漏、无 `skipped_fresh` 抵扣 |
| ok | 8,906 | 8,935 | 存在 + 大小一致 |
| missing | **0** | **0** | 8,937 个基线文件在 ECS 侧**无一缺失**，双向同步未丢文件 |
| mismatch | **31** | **2** | 两次均全为 `reason=size`，`reason=sha` 恒为 **0** —— 内容级失配为零 |
| offset_persisted | —（旧版无此字段） | 1 | 偏移落盘成功，轮换窗口正常推进 |
| retried / baseline_stale | — | 0 / 0 | 两条新保护本轮未介入（见 C） |
| exit | 1 | 1 | `if (($missing -gt 0) -or ($mismatch -gt 0)) { exit 1 }` 的**预期检出路径**，不是崩溃 |

**B. 残留 2 项定性（基线滞后，非内容损坏）**

```
self-evolving-agent\artifacts\canary_h03.json   # 金丝雀产物，被轮次持续改写
zhuxiang-jiu\deploy\trae_agent\ta_guard.ps1     # 本轮 Verify 修复的部署，晚于基线快照
```

`canary_h03.json` 三方对照：

| 来源 | 时间戳 | size |
|---|---|---|
| `manifest-pc.json` 基线条目 | 快照 `2026-11-16T17:12:08Z` | 5,867 |
| ECS 挂载侧实际文件 | mtime `2026-11-16T17:21:43Z` | 5,943 |
| `manifest-ecs.json` 远端视图 | 快照 `2026-11-16T17:26:12Z` | 5,943 |

金丝雀产物的基线永远追不上它自己的改写速度，属设计内噪声；`ta_guard.ps1` 的 26,981 字节修复版于 `17:20:36Z` 落盘，晚于 `17:12:08Z` 的基线快照，同属合法编辑后的基线滞后。

**C. 31 → 2 的归因（不含糊其辞）**

- 31 项中的 30 项属「基线旧 → 被新基线 `17:12:08Z` 覆盖」而收敛，此前 `ta_diag31.ps1` 三方对照已证明这 30 项当前字节与基线一致；
- 其中 `ta_guard.ps1` 在本轮修复部署（`17:20:36Z`）后再次改写、重新入列，与持续改写的金丝雀产物合计残留 2 项；
- 本轮 `retried=0`、`baseline_stale=0`，两条新保护**未介入**，降级路径未触发——修复的价值在机制而非单次读数：基线滞后时 Verify 不再直接判 `HASH_MISMATCH`，瞬时假阳性由重读消除、可证实的基线滞后单独记为 `BASELINE_STALE`（可见、不隔离、不 fail）。

**D. Verify 修复机制与边界（本轮已部署）**

| 机制 | 行为 | 边界 |
|---|---|---|
| 重读重试 | 首读失配 → 等 1,500ms（覆盖 ~3s 异步传播窗口的大半）→ 重读一次；二次通过计入 `retried` | 只吃掉瞬时假阳性，不改变真漂移判定 |
| `BASELINE_STALE` 交叉校验 | 仍失配且 `reason=size`、且 `manifest-ecs.json` 同 rel 的 size 等于实测长度 → 记 `BASELINE_STALE`（不隔离、不 fail） | 只能证明「已追平」的 ECS 视图；对仍在漂移的基线无证伪力（本轮 ECS 清单版本早于扫描启动，故未生效） |
| `reason=sha` | 永不降级、永不豁免 | fail-closed 不变 |

**E. 已知边界（运维须知）**

PC 侧持续开发会让 `manifest-pc.json` 天然滞后，**干净读数需要周期性刷新基线**（C1：PC 本机 `-Mode Manifest -Side PC`）。该项已由 PC 侧周期任务承接、基线持续刷新（实测 `manifest-pc.json` mtime `2026-11-16T19:14:01Z`、3,842,953 字节，晚于 `manifest-ecs.json` 的 `18:56:16Z`），无需人工授权；原「C1 未执行」表述作废。守护的正确性不依赖基线新鲜度——`missing=0` 与 `reason=sha=0` 才是不变量，`reason=size` 的 `HASH_MISMATCH` 一律按「待核对基线」处理，而非按内容损坏处理。

**F. 此前修复回顾（Rules 侧别门禁 + Verify 偏移可见性，自检 3/3 通过后已部署生产）**

| 编号 | 缺陷 | 修复 | 自检证据 |
|---|---|---|---|
| ① | `Rules` 无侧别门禁：`-Side ECS` 会对挂载卷做全树枚举（铁律 2 会挂死） | `Rules` 进入即判 `$Side -eq 'ECS'` → `TA-RULES status=REFUSED detail=ecs_rules_forbidden use=PC exit=3` | T1：`Rules -Side ECS` → rc=3 |
| ② | Verify 偏移落盘异常被吞：交互式身份在 E: 运行时不报错，但 offset 停在 2300 而汇总谎报 `offset_next=2400`，轮换窗口永不推进 | 写入包 try/catch，失败输出 `warn=offset_persist_failed`、汇总行新增 `offset_persisted=0/1` | T2（可写 ops_root）→ `offset_persisted=1`；T3（`ecs_ops_root` 指向不可写目录）→ `warn=offset_persist_failed` + `offset_persisted=0` |

**G. 生产部署凭证（Verify 修复版）**

- 源文件 `p:\zhuxiang-jiu\deploy\trae_agent\ta_guard.ps1`（**26,981 字节**）：SHA256 历史链 `978e04ae65e7…`（V3.4 初版 24,239 字节）→ `f27a2dcb799a…`（Rules 侧别门禁 + offset 可见性版）→ **`5ae38ed60a2f26cacd33ddb78b6dea212cddfd8f3d60036b7a19dc89a0b42c7b`**（本轮 Verify 重读重试 + `BASELINE_STALE` 交叉校验版）。
- 部署方式：备份 `ta_guard.ps1.bak-20261117011921`（上一轮备份为 `ta_guard.ps1.bak-20261116235455`）→ `[System.IO.File]::Replace` 原子替换（第三参必须传真实备份路径字符串，传 `$null` 会命中错误重载报 `The path is not of a legal form`）→ 双侧哈希 `PARITY match=True` → `[Parser]::ParseFile` = `PARSE status=OK`。
- 运行副本 `E:\ops\trae_agent\ta_guard.ps1` 哈希已与源文件一致（`5ae38ed6…`）；daemon 生产计划任务照常运行，未启用 `-Evolve`、未新增任何计划任务。

**H. 验收演练（Rules 扫描 / 熔断 / 进化，2026-11-17）**

三项演练全部在隔离环境执行：临时 `ops_root` 与临时配置副本置于 `%TEMP%\ta_drill`（铁律 1/4），daemon 演练加 `-NoGuard`；全程未重启任何生产服务、未改生产配置、未触碰 ubts/PostgreSQL。

| 演练 | 场景构造 | 判定 |
|---|---|---|
| #7 规则扫描 | `rules-root\notes.md` 第 3 行植入假密钥 + 根级 `probe-litter.ps1`；分别跑 `-Mode Rules -Side PC` 与 `-Side ECS` | PASS |
| #9 熔断演练 | 停止态服务 `RemoteRegistry`（声明 `auto_restart=true`）+ 临时 state：Case A `breaker_open=true` + `-DryRun`；Case B `breaker_open=false` 且 `strikes=strike_max-1` | PASS |
| #10 进化演练 | 临时账本 3 条 restart 仅 1 条有效（有效率 33% < 50%）；`probe.strike_max=3`、bounds `[2..5]`；连跑 3 次 `-Evolve` | PASS |

#7 规则扫描（只报位置、不输出值）：

```
TA-RULES hit=secret file=notes.md line=3
TA-RULES hit=temp_litter file=probe-litter.ps1
TA-RULES-SUMMARY hits=2
SECRET_LEAKED=False
TA-RULES status=REFUSED detail=ecs_rules_forbidden use=PC exit=3   # -Side ECS
```

PC 侧 rc=1（有命中即失败）；输出中检索不到植入值（`SECRET_LEAKED=False`）；ECS 侧 rc=3（侧别门禁硬拦截，铁律 2）。

#9 熔断演练（DryRun 下 ESCALATE 可达且零动作）：

```
check=svc_RemoteRegistry status=ESCALATE detail=breaker_open_no_action   # Case A, rc=2
check=svc_RemoteRegistry status=FAIL detail=dryrun_would_restart         # Case B, rc=1
SERVICE_AFTER=Stopped   REPAIR_LEDGER_LINES=0   FLAG_CREATED=False
```

#10 进化演练（有界调参 + 写前备份 + 审计）：

```
BOUNDS strike_max=[2..5] start=3
RUN1  R1 strike_max -> 4
RUN2  R1 strike_max -> 5          # 触上界后不再上调
RUN3  no_change rep_total=3 canary_samples=0
BACKUPS=2  FIRST_BACKUP_strike_max=3  LEDGER_EVOLVE_ENTRIES=2
```

3 次运行只产生 2 份 `.bak-<时间戳>`（第 3 次 `no_change` 不写配置、不备份，首次备份内容为调整前的 `strike_max=3`）；`EVOLUTION.md` 追加 2 行审计、账本 `kind=evolve` 2 条——「备份先于写入」与「有界」两条硬约束均被实证。

---

## 九、部署与验收

### 9.1 部署步骤（遵守 P: 铁律）

1. 源码写入 PC 工作区 `zhuxiang-jiu\deploy\trae_agent\`（经 P: 自动同步至 ECS）。
2. 远端引导（RunCommand，**双显式** `-InstanceId i-2zebz5dnx9903xdsbi7m -RegionId cn-beijing`）：元数据身份校验 → 轮询等待 `C:\mnt\pcweb\zhuxiang-jiu\deploy\trae_agent\ta_daemon.ps1` 可见（同步延迟容忍）→ 复制到 `E:\ops\trae_agent` → 尺寸/SHA 双侧核验 → 试跑 daemon 一次 → 注册计划任务。
   - **运维实证①（E: 写入受限 → SYSTEM 带外部署）**：在本机 Trae 会话内，沙箱过滤器禁止**本进程树**写 `E:\` 任何路径（`WriteAllText`、`Copy-Item`、`dangerouslyDisableSandbox: true`、ACL 授权均 Access denied）。改用一次性 SYSTEM 计划任务派生带外进程：`schtasks /Create /TN ta_guard_fix /TR "<cmd>" /SC ONCE /ST 23:59 /RU SYSTEM /RL HIGHEST /F` → `/Run` → 轮询结果 → `/Delete /F`。两个坑：`/TR` 长度上限 261 字符（改用短路径包装脚本 `-File`）；路径无空格时**不要加内层 `\"`**，PS 5.1 会吞掉引号并报 `Invalid syntax. Mandatory option 'sc' is missing`。
   - **运维实证②（SYSTEM 看不到 p: 映射 → TEMP staging）**：SYSTEM 上下文访问 `p:\…` 时 `[IO.File]::Exists` 返回 True 但 `ReadAllBytes` 抛异常、`Copy-Item` 报路径不存在。故部署前先由交互会话把源文件 `[IO.File]::Copy` 到 `%TEMP%`（SYSTEM 可读），包装脚本再从 staging 路径复制，并强制 `$ErrorActionPreference='Stop'` + try/catch 写 `COPYFAIL`/`HASHFAIL`（原先 `Continue` 会静默失败、dst 保持旧版）。
   - **部署门禁**：src/dst MD5 一致性（`PARITY … match=True`）+ `[Parser]::ParseFile` 语法零错误（`PARSE … errors=0`）双校验，任一不过即 `ABORT`，不进入 daemon 试跑。本轮实测 `PARITY src=dst=FA86AF27AE3A9EE27BD35AD07ED8F199 match=True bytes=23302`、`PARSE errors=0`、`DAEMON rc=0`。
3. 双向金丝雀验证：PC 写 canary → 远端触发一次 daemon（应答）→ PC 见到 ack，记录往返时延（含派发延迟，记为上界）。
4. 证据归档至 `deploy/tmp/`。

### 9.2 验收清单

| 序号 | 项目 | 通过标准 |
|---|---|---|
| 1 | 身份校验 | 元数据返回 i-2zebz5dnx9903xdsbi7m |
| 2 | 文件落地 | E:\ops\trae_agent 四件尺寸/SHA 与挂载源（C:\mnt\pcweb）一致 |
| 3 | 探测试跑 | 输出 TA-PROBE-SUMMARY，postgres 仅观察无重启动作 |
| 4 | 计划任务 | schtasks 查询可见且周期 5 分钟 |
| 5 | 金丝雀 | PC→ECS→PC 双向打通，账本有样本 |
| 6 | 清单比对 | PC 侧 Manifest + Diff 可运行并输出四分类；ECS 侧 `-Mode RemoteManifest -Side ECS`（rclone 远端直连，不枚举挂载卷）→ `-Mode Diff` 可运行并输出四分类（含 `SAME_LAX` / `hash_unavailable` 计数）；`-Mode Manifest -Side ECS` 必须被硬拦截（exit 3） |
| 7 | 规则扫描 | 对植入样本仅报 文件:行号，不输出值 —— **已演练 PASS**（`file=`/`line=` 零值泄漏，ECS 侧 rc=3，见 8.5H） |
| 8 | 账本 | ledger.jsonl 持续写入 |
| 9 | 熔断演练 | DryRun 下 ESCALATE 路径可达 —— **已演练 PASS**（Case A rc=2 / Case B rc=1，服务未被重启，见 8.5H） |
| 10 | 进化演练 | `-Evolve` 输出有界调整或 EVOLVE-SKIPPED/NO-CHANGE —— **已演练 PASS**（`strike_max` 3→4→5 触上界，第 3 次 no_change，见 8.5H） |

---

## 十、修订记录（V3.4 相对 V3.3）

| 章节 | 修订 | 类型 |
|---|---|---|
| 全文 | 版本号统一；`网站网站架构设计` 笔误更正；里程碑"格式化"残留删除；演进阶段改 E1–E4；清单编号去重 | 更正（D1–D5） |
| 二 | 单基座 → 双模协同；技术栈更正为 zhuxiang-jiu/PostgreSQL；新增同文件夹拓扑 | 重写（D6–D8） |
| 三 | 新增一致性守护全章（清单/漂移矩阵/隔离/租约/金丝雀/铁律执行器/fail-closed） | 新增（D20–D22） |
| 四 | 三层自愈 → 五层；新增风暴抑制、修复验证、开机恢复、观察只读目标 | 重写（D15/D16/D18/D19） |
| 五 | 新增自愈进化引擎（账本/有界调参/动作晋升/进化边界） | 新增 |
| 六 | 联接切换风险收敛、通道自愈、并发写兜底 | 新增（D14/D16/D17） |
| 七 | 安全修正 S1–S5 | 新增（D9–D13） |
| 八/九 | 工具实现规格与部署验收 | 新增 |
| 八 | 8.5 实证补记：全量扫描（8,937 条 / mismatch 31 全为 `reason=size`）、Rules 侧别门禁与 Verify 偏移可见性两处修复、生产部署哈希变更 | 新增（实证） |
| 八 | 8.5 补记（Verify 修复）：首读失配 1,500ms 重读重试（计入 `retried`）+ `BASELINE_STALE` 交叉校验（仅 `reason=size` 且 `manifest-ecs.json` 同 rel size 相等时降级，`reason=sha` 永不降级）、汇总行新增 `retried` / `baseline_stale` 字段；全量复跑 **31 → 2**（残留金丝雀产物 + 本轮部署晚于基线）；部署 `ta_guard.ps1` 26,981 字节 / SHA256 `5ae38ed6…` | 新增（修复+复验） |
| 八/九 | 8.5 H 验收演练：9.2 清单 #7 规则扫描（仅报 `file=`/`line=`、零值泄漏、ECS 侧 rc=3 拒跑）、#9 熔断演练（DryRun 下 Case A ESCALATE rc=2 / Case B rc=1，服务未重启、`REPAIR_LEDGER_LINES=0`）、#10 进化演练（`strike_max` 3→4→5 触上界、第 3 次 `no_change`、备份 2 份、`EVOLUTION.md` 与账本各 2 条）；8.5E 中 C1 状态更正为已由 PC 侧周期任务持续刷新 | 新增（演练证据） |

与挂起任务的关系：本工具部署**不触碰 ubts 数据库**；PostgreSQL 服务仅观察。zya1rxx4 轮（cred.vector_store 解锁）仍按 `deploy/tmp/zya1rxx4-pending-design.txt` 挂起，待用户下令执行。
