# TRAE云地协同开发智能Agent实施方案_V3.4 · 项目完整性检查报告

- 检查时间：2026-11-21 05:10–05:30（UTC+8）
- 检查视角：box3 `i-2zehgtof3x067lkwjjha`（COMPUTERNAME `IZ3X067LKWJJHAZ`），经只读挂载 `C:\网站架构设计` + rclone `pc:` 远端直连取证
- 检查对象：《TRAE云地协同开发智能Agent实施方案_V3.4.md》定义的全部交付物、部署凭证、验收清单，及其在当前位置的实际状态
- 检查方法：文档全文通读（526 行）+ 远端目录/哈希取证 + 本机运行副本/账本/计划任务实读 + 舰队状态聚合件判读。**全程只读，未触碰任何运行面。**

---

## 一、总体结论

| 维度 | 判定 |
|---|---|
| 静态交付物完整性（文档/工具链/证据链） | **完整 ✓**（四件核心工具 + 7 件扩展工具 + 审查底稿 + 部署证据 + 规则文件全部在位） |
| 部署凭证可追溯性 | **基本有效 ✓**（源码与运行副本哈希全匹配；文档钉死的 guard 26,981B 版备份哈希吻合；daemon 中间版凭证缺失，见 P3-1） |
| 文档内部一致性（D1–D22 / S1–S5 / C1–C8 / 验收清单） | **合格 ✓**（编号齐全连续；两处轻微瑕疵，见 P3-2） |
| 运行面健康度 | **部分退化 ⚠️**（三盒舰队中 2 盒健康；旧盒节点失联 ~34h；Diff 报告通道在只读挂载下断裂；金丝雀机制停滞） |
| 文档基线与实现的一致性 | **滞后 ⚠️**（实现已演进至 config v3.12.0 / 三盒舰队 / 只读挂载 / 八模式 / SHA 全覆盖，V3.4 与 V1.0 指导书均未跟进） |

**一句话结论**：V3.4 项目"造出来的东西"一件不缺、凭证可信；但"跑着的东西"有两处真实退化（旧盒失联、漂移报告丢失），且方案文档描述的世界（P: 双向挂载、单机部署、七模式、size-only）已被 2026-11-19 挂载重构与舰队化演进取代，文档需要升版。

---

## 二、交付物存在性核验矩阵

### 2.1 文档类

| 交付物 | 方案出处 | 实际状态 |
|---|---|---|
| `TRAE云地协同开发智能Agent实施方案_V3.4.md`（根目录） | 本体 | ✓ 存在，526 行，〇~十共 11 章齐全 |
| `TRAE云地协同_多机监护操作指导书_V1.0.md`（根目录） | 配套操作文档 | ✓ 存在；但基于 config V3.6.0 双机时代编写（见 P2-2） |
| `zhuxiang-jiu/deploy/tmp/traeagent-v33-extract.txt` | 〇章审查底稿 | ✓ 存在，247,577B；ReadAllLines 计 2,940 行（文末含 LF，文档称 2,941 行，差 1 为计数口径，见 P3-3） |
| `zhuxiang-jiu/deploy/tmp/zya1rxx4-pending-design.txt` | 六章 6.5 待办引用 | ✓ 存在 |
| `.trae/rules/p-drive-dev.md` | 六章 6.5 / 八章 8.4 引用 | ✓ 存在（5,046B）；**内容已按 20261119 新架构重写**，不再是 V3.4 所引"P 盘七条铁律"原文 |
| `.trae/rules/security-hard-coded.md` | 七章 S1–S5 人工底线 | ✓ 存在（4,916B），人工维护面完好 |

### 2.2 工具链（`zhuxiang-jiu/deploy/trae_agent/`，共 17 件）

| 文件 | 当前大小 | 修改时间(UTC) | 方案 8.1 定义 | 判定 |
|---|---|---|---|---|
| ta_config.json | 7,760B | 11-18 18:01 | ✓ 四件之一 | ✓（已演进至 v3.12.0） |
| ta_probe.ps1 | 17,012B | 11-18 18:01 | ✓ | ✓ |
| ta_guard.ps1 | 62,104B | 11-18 18:01 | ✓ | ✓（文档钉死版 26,981B 已演进，备份在位） |
| ta_daemon.ps1 | 19,359B | 11-18 18:01 | ✓ | ✓（9.1 凭证版 23,302B 已演进，见 P3-1） |
| ta_guard.ps1.bak-20261117104139 | 26,981B | 11-17 02:41 | 9.2 回滚备份 | ✓ **即文档钉死版** |
| ta_config/probe/daemon 同名 .bak | 1,361/7,504/6,821B | 11-17 | 9.2 回滚备份 | ✓ |
| ta_config.json.bak-20261117105846 | 2,057B | 11-17 | 演进备份 | ✓ |
| ta_bootstrap_ecs.ps1 / ta_fleet_status.ps1 / ta_onboard_new_ecs.ps1 / ta_repair_ecs.ps1 / ta_repair_tunnel_v2.ps1 / box3_all_in_one.ps1 / box3_step35_authorize_pcshare.ps1 | 12,507 / 10,345 / 25,015 / 31,655 / 13,662 / 12,658 / 11,667B | 11-18 | **超出 V3.4 范围** | ✓ 舰队化扩展件（V1.0 指导书与 config hosts 佐证其用途） |

### 2.3 部署证据（`zhuxiang-jiu/deploy/tmp/`）

`traeagent-deploy-out.txt` / `-out2` / `-out3`、`ta5rec1-out.txt` / `ta5rec2-out.txt`、`traeagent-v33-extract.txt`、`zya1rxx4-pending-design.txt` 全部在位 ✓（8.5 A–G 轮与验收 #10 熔断演练的取证载体存在；本轮未逐字复核内容）。

### 2.4 运行副本与计划任务（本机 box3 实测）

| 项 | 方案要求 | 实际 | 判定 |
|---|---|---|---|
| 运行目录 | `E:\ops\trae_agent`（旧盒） | 本机为 `C:\ops\trae_agent`（无 E: 盘，config hosts 按机解析） | ✓ 拓扑演进，非缺失 |
| 四件运行副本 | 与挂载源码同大小同 SHA | **SHA256 四件全匹配**（见 §三） | ✓ |
| `ledger.jsonl` | 权威账本 | ✓ 7,153 行，最新条目 2026-11-21 05:12(+08)，持续写入 | ✓ |
| `exchange/` | 本地权威副本 | ✓ manifest-ecs-IZ3X067LKWJJHAZ.json（3,880,653B，今日 05:01）+ fleet-status.json | ✓ |
| `state/` | 运行状态 | ✓ verify-offset.txt / guard-counter.txt(=633) / probe-state.json / probe-result.json / probe-last.log / ecs-hash-cache.json | ✓ |
| `EVOLUTION.md` | 进化审计报告 | 不存在 | **符合预期**：生产未启用 `-Evolve`（8.5G 明示），账本 evolve 条目=0 |
| `ESCALATE.flag` | 熔断旗标 | 不存在 | ✓ 本机熔断未打开 |
| 计划任务 `tra_agent_daemon` | 每 5 分钟 | ✓ 存在：`powershell … C:\ops\trae_agent\ta_daemon.ps1`，5min 周期，上次 05:07:01 rc=0，下次 05:12 | ✓ |
| 旧盒/新盒同名任务 | 每 5 分钟 | 本视角不可直达；redesign v2.4 文档 L310/L327/L337 坐实两盒任务自转、配置面未变、rc=0 | ✓（文档佐证） |

### 2.5 共享交换目录 `.trae-sync\`（远端实读）

| 产物 | V3.4 §3.1 规格 | 实际 | 判定 |
|---|---|---|---|
| manifest-pc.json | PC 单写 | ✓ 3,664,658B，今日 04:43(+08) 刷新，9,200 文件 | ✓ PC 基线任务存活 |
| manifest-ecs.json | ECS 单写 | 演进为 **per-host**：`manifest-ecs-<COMPUTERNAME>.json` ×3 | ✓ 舰队化防互覆盖（V1.0 §2 写权矩阵定义） |
| canary-<id>.txt / ack | PC 写 canary，ECS 应答 | ✓ 2 轮（manual0001 / rt1117a）× 3 主机 ack 全齐 | ✓ 历史完整；**但 11-18 后无新轮次**（P2-1） |
| reports/ | diff 报告 | ✓ 214 份；**最新停在 2026-11-19 19:24:07** | ⚠️ 报告通道断裂（P1-2） |
| quarantine/<ts>/ | 只移不删 | ✓ 139 个时间戳目录（11-16 21:53 → 11-19 18:53） | ✓ 历史完整；11-19 后无新增 |
| fleet-status.json | （V3.4 未定义） | ✓ 2,625B，今日 05:08(+08)，观察者 IZZ8LSLM2PPTXKZ | ✓ 舰队扩展件 |
| **ledger-pc.jsonl** | PC 侧账本副本，P95 数据源 | **缺失** | ⚠️ P2-1 |
| leases/ | 编辑租约（**文档标注可选**） | 未实现 | 不计缺失（可选增强项） |

---

## 三、哈希与部署凭证核验

### 3.1 源码 ↔ 运行副本一致性（验收 #2）

| 文件 | 远端源码 SHA256(前16位) | 本机运行副本 SHA256(前16位) | 判定 |
|---|---|---|---|
| ta_config.json | BC8F376EA27EC9D0 | BC8F376EA27EC9D0 | ✓ |
| ta_probe.ps1 | 900707B4023FBEAA | 900707B4023FBEAA | ✓ |
| ta_guard.ps1 | 2241604C6D2792F3 | 2241604C6D2792F3 | ✓ |
| ta_daemon.ps1 | BC2EFAE2085E9913 | BC2EFAE2085E9913 | ✓ |

### 3.2 文档钉死凭证复核

- **ta_guard.ps1 26,981B / SHA256 `5ae38ed60a2f26ca…`**（9.1/8.5C/D14 多处钉死）：备份件 `ta_guard.ps1.bak-20261117104139` 实测 26,981B、SHA256 前 16 位 `5AE38ED60A2F26CA`，**吻合 ✓**。凭证链可追溯。
- **ta_daemon.ps1 23,302B / MD5 `FA86AF27AE3A9EE2…`**（9.1）：当前源码 19,359B（11-18 重写），源码目录内**无 23,302B 中间版备份**（.bak-20261117104139 为 6,821B 部署前原版）。该版凭证仅存于文档与旧盒运行目录（本视角不可达）。见 P3-1。
- 当前四件源码 mtime 均为 2026-11-18 18:01 UTC，与 config `version=3.12.0 / updated_at=2026-11-18` 自洽。

---

## 四、文档内部一致性核验

| 检查项 | 结果 |
|---|---|
| D1–D22 处置表 | ✓ 22 条齐全（A 组 D1–D5 / B 组 D6–D8 / C 组 D9–D13 / D 组 D14–D19 / E 组 D20–D22） |
| S1–S5 安全修正 | ✓ 五条齐全，与 D9–D13 一一对应 |
| C1–C8 架构检查结论 | ✓ 八条齐全 |
| 9.2 验收清单编号 | ✓ 1–10 连续无跳号（D5 落实） |
| 版本号统一（D1） | ✓ 标题/正文均为 V3.4；"V3.2" 仅出现 2 处，皆为 D1/D4 行对 V3.3 缺陷的元描述 |
| 路径笔误（D2） | ✓ `网站网站架构设计` 仅出现 2 处（L48 D2 行、L513 修订记录），皆为元描述；正文路径全部正确 |
| "磁盘联机格式化" P1 残留（D3） | ✓ 正文无里程碑/格式化残留 |
| 章节结构 | ✓ 〇~十共 11 章；3.1–3.8 / 4.2–4.5 / 5.1–5.5 / 6.1–6.5 / 8.1–8.5 / 9.1–9.2 齐全 |
| 轻微瑕疵 | ⚠️ 修订记录声称"演进阶段改 E1–E4"，但 V3.4 正文**无演进路线章节**（重构时删除，E1–E4 仅存于 D4 行与修订记录）；第四章能力总表未标 4.1，小节自 4.2 起。见 P3-2 |

---

## 五、运行面健康度（检查时点实测）

### 5.1 舰队状态（fleet-status.json，今日 05:08 +08）

| 节点 | 清单文件数 | 清单年龄 | sha_coverage | 状态 |
|---|---|---|---|---|
| PC（权威源） | 9,200 | 25.6min | — | OK |
| IZ3X067LKWJJHAZ（box3，本机） | 9,200 | 6.9min | 1.0 | OK |
| IZZ8LSLM2PPTXKZ（新盒） | 9,200 | 0.8min | 1.0 | OK |
| **IZX9903XDSBI7MZ（旧盒）** | 8,938 | **2,025min（~33.8h）** | 1.0 | **STALE** |

### 5.2 本机 daemon 活性

- 账本 7,153 行：probe=6,974 / fleet=106 / diff=73；最新条目今日 05:12(+08)。
- 最近探针：`TA-PROBE-SUMMARY checks=11 fails=0 escalations=0`；pc_manifest age 28.3min OK、peer_manifest 4.2min OK（peers=2）、rclone mount_procs=1 OK。
- `svc_postgresql-x64-18 → UNKNOWN service_not_found`：本机无 PG 服务，**monitor-only 不重启，符合 V3.4 约束**（审计轮闸门在旧盒/PC 侧）。
- 最近 Diff（今日 05:01）：**diff_exit=1 → FAIL（diverged>0）**；最近 Fleet（05:02）：fleet_exit=2 → WARN（旧盒 stale）。
- **今日 Diff 判 FAIL 但报告无法取回**：ta_guard.ps1 L727 以 `Set-Content` 直写 `$syncDir\reports`（=挂载面 `.trae-sync\reports`），新架构挂载为 `--read-only` ⇒ 写入失败、报告丢失；共享 reports/ 因此停在 11-19 19:24（旧盒 writable 挂载时代的最后一份）。**当前存在已检出但明细不可得的真实漂移。**

### 5.3 金丝雀与 SLA 计量

- 历史 2 轮 canary（manual0001、rt1117a）三主机 ack 全齐（11-17/11-18），机制曾经闭环 ✓。
- **11-18 之后无新 canary**；`ledger-pc.jsonl` 缺失 ⇒ 往返 P95 无法计算，验收 #5 的"P95≤8s"当前不可度量。

---

## 六、架构演进对照（V3.4 基线 vs 当前实现）

| 维度 | V3.4 文档基线（11-16/17） | 当前实现（11-18/19/21） | 证据 |
|---|---|---|---|
| 部署规模 | 单 ECS（i-2zebz5dnx9903xdsbi7m）+ PC | PC + 3 ECS 舰队（expected_nodes=4） | config hosts 三节、fleet-status |
| 通道 | P: / C:\mnt\pcweb **双向**挂载 | 三盒各自 `C:\网站架构设计` **只读**挂载；写入一律 rclone `pc:` 直连 | p-drive-dev.md（重写版）、ecsmount-redesign-20261119.md v2.4 |
| 旧盒挂载 | C:\mnt\pcweb | **已随新隧道切换为 C:\网站架构设计**（铁律：不修复旧隧道）；config hosts 旧盒节仍留 `W:\`（pmount V3.8），属待清理遗留残留 | config L8–14 vs 规则文件；用户铁律（2026-11-21） |
| guard 模式 | 7 模式 | 8 模式（+Fleet） | V1.0 §5、daemon L283 |
| 一致性证据 | SFTP 无哈希 ⇒ 恒 size-only | ECS 侧读挂载实算 SHA256 + 缓存，sha_coverage=1.0 | config ecs_hash、fleet-status |
| 工具分发 | 人工部署 + parity 门禁 | daemon step-0 自更新（解析+字节比对门禁，.bak 留存） | config self_update |
| 漂移分类 | SAME/DIVERGED/ECS_ONLY/PC_ONLY | +CHURN/STALE_MANIFEST/PENDING_SNAPSHOT（防误报） | config sync、V1.0 §4.2 |
| 监护任务处置 | — | redesign v2.4 将 tra_agent_daemon 列为"无关业务任务"**保留不拆**，三盒自转 rc=0 | redesign L261/L310/L327/L337/L859 |

**结论**：V3.4 的核心设计（fail-closed、备份先行、只移不删、账本、熔断、进化边界）在演进中被完整继承并加强；但文档的通道前提（双向挂载）已被取代，且**报告落盘、金丝雀计量两条支路未随只读化迁移**，形成 §五 的退化。

> **用户铁律（2026-11-21）**：不修复旧隧道——已新建隧道替代原隧道，根据新隧道，三盒挂载点全部改在 `C:\网站架构设计`（只读）。本报告一切恢复/对齐动作均以新隧道为唯一前提，禁止恢复旧隧道或 W: 盘符。

---

## 七、问题清单（分级）

### P1（运行面退化，建议优先处置）

| # | 问题 | 证据 | 建议 |
|---|---|---|---|
| P1-1 | **旧盒节点失联 ~34h**：manifest-ecs-IZX9903XDSBI7MZ.json 停在 11-19 19:24(+08)，fleet 判 STALE。config 旧盒节仍要求 `W:\` 盘符——属**旧隧道遗留残留**（新隧道已替代旧隧道，三盒挂载点统一 `C:\网站架构设计`），疑似挂载切换后 pchannel fail-closed 冻结 | fleet-status age_min=2025；config hosts L8–14；redesign 三盒挂载点定义；用户铁律（2026-11-21） | **铁律：不修复旧隧道、不恢复 W: 盘符**。唯一恢复路径：上旧盒实读 ledger/ESCALATE.flag 确认冻结原因（只读取证）→ 将 hosts 旧盒节 ecs_p_root/mount_require 改为 `C:\网站架构设计`（走 PC 权威源发布，触发自更新）→ 复核后恢复清单发布 |
| P1-2 | **Diff 报告通道断裂**：报告以 Set-Content 直写只读挂载 ⇒ 11-19 后共享 reports/ 零新增；今日 box3 diff_exit=1（真实漂移）但明细丢失 | ta_guard.ps1 L710–727；reports/ 最新 11-19 19:24；本机账本 diff FAIL | 将 Diff 报告/quarantine 共享落盘迁移为 rclone 两段式（与 RemoteManifest 同纪律）；迁移前先在本机 ops 落一份报告副本兜底；取回今日漂移明细并处置 |

### P2（机制停滞 / 文档滞后）

| # | 问题 | 证据 | 建议 |
|---|---|---|---|
| P2-1 | 金丝雀 11-18 后无新轮次；ledger-pc.jsonl 缺失 ⇒ P95 SLA 不可度量（验收 #5 退化） | .trae-sync 仅 2 个 canary；无 ledger-pc.jsonl | 核查 PC 侧 Canary 计划任务与账本汇聚脚本是否随重构停摆；恢复周期金丝雀与 PC 账本落盘 |
| P2-2 | 文档基线滞后：V3.4（单机/双向挂载/7模式/size-only）与 V1.0 指导书（双机/config V3.6/"ECS 恒 size-only"）均落后于现状；V3.4 所引 p-drive-dev.md 已被重写 | §六对照表；V1.0 L3/L11–15/L110 | 出具 V3.5（或 V3.4 增补附录）：三盒拓扑、只读通道、八模式、SHA 覆盖、自更新、报告通道迁移；指导书升 V1.1 补 box3 与新挂载 |

### P3（轻微 / 口径 / 可追溯性）

| # | 问题 | 说明 |
|---|---|---|
| P3-1 | 9.1 的 ta_daemon 23,302B/MD5 FA86AF27… 凭证版在源码目录无备份（当前 19,359B） | 凭证链部分不可追溯；建议从旧盒 .bak 回收入库或在文档标注版本演进 |
| P3-2 | 修订记录声称"E1–E4 演进阶段/里程碑更正"，但正文无对应章节（重构时删除）；第四章总表缺 4.1 编号 | 文档自洽性瑕疵，不影响技术结论 |
| P3-3 | v33-extract 实测 2,940 行（ReadAllLines，文末 LF），文档称 2,941 行 | 尾随换行计数口径差 1，非内容缺失 |
| P3-4 | 账本无 verify 层独立条目（layers 仅 probe/fleet/diff），Verify 轮转抽样仅能由 verify-offset.txt 佐证 | 可观测性小缺口；建议 Verify 结果入账本 |

**不计缺失项**：leases/（文档标注可选）；EVOLUTION.md（-Evolve 未启用，符合 8.5G 设计）；本机无 postgresql 服务（monitor-only 预期 UNKNOWN）。

---

## 八、验收清单（9.2）逐项对照

| # | 验收项 | 本视角判定 |
|---|---|---|
| 1 | 身份先确认 | ✓ 方法有效；本检查在 box3 执行，旧盒身份需上机复核（P1-1 处置时一并做） |
| 2 | 四件大小/SHA 一致 | ✓ 本机运行副本与源码 SHA256 全匹配（路径按 hosts 演进为 C:\ops） |
| 3 | 探针全绿 | ✓ 本机 checks=11 fails=0 escalations=0；旧盒不可达 |
| 4 | 任务 5min 周期 rc=0 | ✓ 本机实测；旧盒/新盒由 redesign 文档坐实自转 |
| 5 | 金丝雀三圈 P95≤8s | ⚠️ 退化：历史 ack 全齐，但无新轮次、ledger-pc.jsonl 缺失，P95 不可算（P2-1） |
| 6 | 三段式发布 | ✓ exchange 本地权威 + rclone 直推 + --inplace；三方清单今日新鲜 |
| 7 | Verify 100/100 轮转 | ⚠️ 部分：verify-offset.txt 在位；账本无 verify 条目，全额通过记录不可查证（P3-4） |
| 8 | 账本持续写入 | ✓ 本机 7,153 行至今日 05:12；旧盒停更（P1-1） |
| 9 | Rules 命中凭证行 | ✓ 规则文件在位（4,916B）；Rules 为 PC 侧模式，命中明细本视角不可查证 |
| 10 | fail-closed 演练 | ✓ 证据文件在位（ta5rec1/2-out.txt 等）；内容未逐字复核 |

---

## 九、检查局限

1. 本视角位于 box3，**旧盒（E:\ops、W: 盘残留、ESCALATE.flag）与 PC 侧计划任务不可直达**，相关判定依赖共享产物时间戳与 redesign v2.4 文档佐证；P1-1 的最终归因需上旧盒实读。
2. 今日 Diff FAIL 的漂移明细因报告丢失（P1-2）不可取回，本报告不猜测漂移内容。
3. 部署证据文件（deploy-out 系列、ta5rec 系列）仅核验存在性，未逐字复核 8.5 各轮数值。
4. 全程只读取证：未运行 ta_* 任何模式、未改任何配置/任务/文件，符合铁律 6 与"观察不动手"约束。

---

## 十、证据索引

| 证据 | 位置 |
|---|---|
| 舰队状态 | `.trae-sync/fleet-status.json`（2026-11-21 05:08 +08） |
| 本机账本 | `C:\ops\trae_agent\ledger.jsonl`（7,153 行） |
| 本机探针 | `C:\ops\trae_agent\state\probe-last.log` |
| 源码哈希 | rclone 镜像至本地临时目录后 Get-FileHash（SHA256），用毕即删 |
| 任务定义 | `schtasks /Query /TN tra_agent_daemon /V`（本机） |
| 架构重构 | `zhuxiang-jiu/deploy/ecsmount-redesign-20261119.md`（v2.4，2026-11-21） |
| 规则面 | `.trae/rules/p-drive-dev.md`（5,046B）/ `security-hard-coded.md`（4,916B） |

*报告生成：2026-11-21，box3 只读检查。落盘走 rclone `pc:` 远端直连（R2），不经挂载面写入。*