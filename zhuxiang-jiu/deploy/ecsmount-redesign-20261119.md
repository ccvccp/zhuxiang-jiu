# ECS↔PC 挂载系统重构设计稿（已定稿）

- 版本: **v2.4** / 2026-11-21（v2.3 → **D21 已裁决=「新架构接管后清除」，四段执行全绿闭环**：P1 建同款清扫语义接管件 `C:\ProgramData\ecsmount\zombie_sweep.ps1` 3077B sha16=`e466d59faa84a9e2` nonAscii=0（权威源 `deploy\zombie-sweep.ps1` 同值）+ 任务 `\EcsSweep`（仿 `\EcsMount`，CK 17 项全 True），实测 `sweeper-start pid=11724`、首轮 `sweep-round killed=1 candidates=4 protected=9612`、`PROTECT-2222 ok=True`、`ROOTDIFF added=[EcsSweep] removed=[]`（45→46）；P2 D31 re-verify 后停 `pid=15504`，60s 复查 `count=0`（D10 口径）、旧锁 `readable=True`；P3a 四件+manifest 归档 `C:\ProgramData\ecsmount-archive\d21-zombie-old-20261121042423` 并推送 PC `deploy\tmp\d21-archive\`，双侧 sha256 校验 `bad=0`（只归档不删，D19 风险分离）；P3b 四件 sha256+远端在场重验全过才删除，`gone=True`、`MNT-POST count=3`（KEEP×3）、隧道 owners=9612 / 挂载 pid=28928 / ROOT=46 无回归。红线 R3/R4/D28 与旧盒 39 条业务任务零触碰；D20b 拉起者归因保持 `UNRESOLVED`。裁决总数 40→**41** 项全锁定（D26/D27 原文缺失诚实登记不变）。同步改头部、§1.2、§7/§7.1（D21 行 RESOLVED + 收束段 + 「D21 接管完成段」）、§10.2。v2.2 → **第 5 步建设 b1~b7 全部闭环，三盒 P4 验收全绿**：三盒唯一脚本 `C:\ProgramData\ecsmount\ecsmount.ps1` 17621B sha16=`d0ab0d8d0c26b81a` nonAscii=0（权威源 `deploy\ecsmount.ps1` 同值）、唯一任务 `\EcsMount`；**P4 验收** new `allPass=True windowMin=35`、box3 `allPass=True windowMin=50 d35ExemptOk=True`（两簇逐簇举证）、old `allPass=True windowMin=30`（零 connection lost、仅 D34 豁免 `rcloneERROR=1 d34ExemptOk=True`、owner pid=28928、`TASKROOT=45`、PUSH 5 件 `pushOk=True`）；三盒终 diff 均 `exit 0`（box3/old 用 `-D13Evidence`）。立 **D33**（rclone+WinFsp 要求挂载点 **ABSENT**，绝不预建目录；PLAIN 空壳先删记 `mp-empty-removed`，非空逐项 BLOCKER+guard-exit）、**D34**（G4 唯一 symlink ERROR 逐字豁免，限 mount-start 后 60s 内恰一条）、**D35**（connection lost 瞬态 ERROR 逐簇举证豁免：errs[0] 独立满足 D34、>60s 间隙分簇且每簇跨度≤60s、每簇对应 PC `ecstunnel.log` dial-exit→recovered 区间、mount-start 唯一且 pid=当前 owner、末簇后 health-ok、loopback≤2 同 owner，任一簇无证据 ⇒ fail-closed），裁决总数 37→**40** 项。**EcsTunnelGuard ACL 隐藏坐实**：非提权 `Get-ScheduledTask` 假 ABSENT（限制性 SD），三独立只读判据证存在（证据 `tmp\s05-b7-tunnelguard-pc-20261121014327.txt`），完整 XML 回读需提权（未做不声称）。**D21 面零触碰**：`zombie_sweep` 四件前后 sha16 一致、`pid=15504` 未动。**口径如实登记**：三盒 P4 G1 `rootVisible=174` 与 §6.0 PC 侧 visible=173 字面不符，以 `rootAll=174` 为准（见 §6.0 登记）。工程教训四条入稿（G2 真值路径 `deploy\trae_agent` 非 backend；userId/导出 XML 归一化后再 diff；共享读日志 `FileShare ReadWrite`；`Run-Rclone` 用 `ProcessStartInfo` 避 EAP stderr 升级）。同步改 §1.2、§3.5（契约 3/6/7）、§5.2、§6.0、§6.4、§6.5、§7.1（D33~D35 新行 + 「建设 b1~b7 完成段」）、§10.2。v2.1 → **第 4 步 S6b/S7 全部完成，S0~S7 拆除闭环**：**S6b** new/box3 各 P1/P2/P3 三段（载荷 `tmp\s04-s6b-migrate.ps1` 36995B/514 行），P1 建 3107B/75 行降级新脚本（new sha256=`2a8897c1…`、box3=`28592b90…`，§5.1 唯一显式例外兑现）、P2 任务 Action 改指 `C:\ProgramData\ecsmount\`（XML-DIFF 仅 L37 一行）、P3 复核+归档+推送+删旧三件；**new-P2 判红件**（`ExitCode: 4 blocked=1`，`NEW-PATH-PROOF` needle 端口占位为空）由 P3 `REV-P3 startedLine=True newLogBytes=88` 复核闭合，box3 P2 一次通过；终态 `C:\mnt` remain **new=7 / box3=6 / old=7**，`TASKROOT` 12/12/45 与 D17 逐一相符；old 盒 PRE 坐实 TW 三件+任务全 ABSENT 空动作。**S7** PC 侧四段：P1 只读归档 24 件/755730B（manifest 1687B/25 行 `e2187659b48e6411`，`blocked=1` STARTUP-DRIFT 由 D32 化解）→ P2 非提权 `blocked=8`（EcsTunnel 注销与 ssh 36872 击杀均「拒绝访问」，权限边界红件）→ P2b 提权 `blocked=0` 补齐（36872 cmdLen=301 坐实 D30；43368/25120 cmdLen=251/202 不含 fwd ⇒ D28 SPARE 坐实）→ P3 非提权 `blocked=0 deletedFiles=14 deletedDirs=4`；三任务 ABSENT、`TASKSCAN(nonElev) 189/0 ROOT=25`、三端口 localConns=0，红线 R3/R4/D28/D29/D32 全守。立 **D23~D32**（**D26/D27 编号在册、原文缺失，依用户裁决诚实登记**），裁决总数 27→**37** 项。同步改 §1.2、§4.2（S6b/S7 实测闭合块）、§4.4（剩余项与验收表）、§7.1（D23~D32 新行 + 「S6b/S7 完成段」）、§10.2。**遗留登记**：D21 未裁决（`HOLD-S6a` 四件 + `pid=15504` 仍不得触碰）、D26/D27 原文缺失、PC 遗留 ssh 43368/25120（D28 不动）、PC StartUp `mount-ecs-z.bat` 与 `C:\mnt` 8 件（R4/D29/D32 保留）。v2.0 → **第 4 步 S6a 三盒全部完成 + 立 D22（G1 rclone 持有者门禁细化）**：九次投递（三盒 × P1/P2/P3）全 `ExitCode: 0 Status: Success`，零 `BLK`、零 `CAP-REACHED`、零 `UNCLASSIFIED`/`MISSING-WL`/`DRIFT`，七类标签 `TALLY` 全 `match=True`；终态 archived/deleted/remain = **old 34/36/7**、**new 10/7/10**、**box3 9/8/9**，三盒 `pushOk=True`；**D5/D7/D8/D18/D20a/D20c 全部兑现**（box3 `D8-KH` 前后 sha16 均 `b009cb50698bc58b`；old `LOCK count=4`、`HOLD-S6a` 四件零触碰）。立 **D22**：rclone 进程存在不直接判红 —— 需同时满足 `FUSE-VOL count=0` + CommandLine 不含 mount 子命令 + 多轮复查归零才记 `RCLONE-TRANSIENT-OK`，CommandLine 读不到判 `tag=UNKNOWN` 红（修 `LOCAL-HOLDER` 假绿）；根因坐实为 `C:\ops\trae_agent\ta_daemon.ps1` 的 remote-direct SFTP rclone（~5:05 周期），**非挂载持有者**。同步改 §1.2（26→**27** 项）、§4.2-S6（新增「S6a 实测闭合块」+ 两项口径缺陷提示）、§4.4 验收表（三盒剩余项实测明细）、§7.1（新增 D22 行 + 「S6a 完成段」）。**S6b/S7 待做**）。v1.9 → **S6 前置取证与裁决批量落稿（S6a/S6b 待起跑）**：**S6-PRE 三盒只读取证完成**（回收件 `tmp\s6pre-{old,new,box3}.txt`，三盒 `RCLONE-ALL count=0` / `LOCAL-HOLDER count=0` ⇒ RK7 前置兑现、`ROOTNOW` 45/45、12/12、12/12 与 D17 基线逐一相符）；立 **D18**（实测修正：旧盒 `C:\mnt\*.lock` ×5→**×4**、归档项 39→**38**；S6-PRE 双向验证 `LOCK count=4` + `TALLY tag=ARCH-DEL-D5 count=38`）+ **D19**（S6 拆 **S6a→S6b 串行**：S6a 只清理与 watchdog 无关项并保留 `tunnel_watchdog.{ps1,log,lock}` 不动，S6b 做 D3 降级迁移 + 任务 Action 改指 `C:\ProgramData\ecsmount\` + 验证新路径产出，成功后再归档删除旧三件）+ **D20a**（认定 `.lock` 门禁缺陷，§4.4 口径改为「仅卡 `ARCH-DEL-D5` 标签的 `.lock` 必须 `readable=True`」）+ **D20b**（旧盒 `zombie_sweep` 只读归因两轮完成，回收件 `tmp\d20b-old.txt` 139 行 / `tmp\d20b2-old.txt` 45 行；驱动源坐实为常驻进程 `pid=15504`，**拉起者 `attribution UNAVAILABLE / UNRESOLVED`**，依 D14 不指认任何实体）+ **D20c**（旧盒 `zombie_sweep.{ps1,ps1.bak-20261118074500,log,lock}` 四件单列 **`HOLD-S6a`** 移出本批，其余 34 项照常）+ **D21 预告**；同步改 §4.2-S6 计数与 §4.4 验收口径。v1.8 → 第 4 步 **S5 三盒全部完成**（`.trae-sync` 阻塞目录同卷原子改名归档，三盒 `ExitCode: 0`、`S5-DONE blocked=0`、`MP-POST st=ABSENT`、`INVDIFF count=0`（RK5 缓解兑现、零数据丢失）、`ROOTNOW` 45/12/12 与 D17 基线逐一相符无 `WARN ROOT-COUNT-DELTA`、`SUBSTD ABSENT`（D12 未复活）、旧盒 `D:`(botdata)/`E:`(新加卷) 业务卷零触碰；**实测差异**：三盒 `.trae-sync` 全部 `sub=0` 空壳，与原稿「box3 sub=1 非空」字面不符 ⇒ 同卷 rename 本身不删除任何数据，与该差异无冲突，按 D14 裁决不阻断，回报按实测值记录）后回写。v1.7 → 第 4 步 **S4 三盒全部完成**（StartUp vbs 删除 + 两份 `C:\mnt\subst-d.vbs` 删除 + 按 **D12** 新盒/box3 `Unregister-ScheduledTask SubstD`，三盒 `ExitCode: 0`、`S4-DONE blocked=0`、归档→推送→校验→删除顺序兑现安全硬规则第 4 条）+ 立 **D17**（box3 根任务基线 drift 11→13→12，坐实 OneDrive 客户端自更新到 `26.204.1019.0007` 后自注册，与工程零关联）+ **D14 结案**（`tmp\s04-fx-box3.ps1` 只读取证坐实重建时刻 `20:11:33`，但 `SACL rules=0` ⇒ `attribution UNAVAILABLE`，用户裁决「记 UNRESOLVED，继续 S5」⇒ 不阻断工程）后回写。v1.6 → 第 4 步 **S3 三盒全部完成** + 立 **D16**（旧盒 `MP-E`(`E:\网站架构设计`) 实测 `ABSENT` 而原稿字面要求 `PLAIN`；事实为 WinFsp 卸载连带移除挂载点目录本身，用户答「判绿，ABSENT 优于 PLAIN，回写设计稿」⇒ 合格终态放宽为 `ABSENT` 或 `PLAIN` 空壳，连带 S5 旧盒只对 `C:\网站架构设计` 一处归档）后回写。v1.5 → 第 4 步 **S2 三盒全部完成** + 立 **D15**（旧盒孤儿 pid 27072 精确杀后 WinFsp 延迟卸载 ⇒ PHASE3 立即回读非空，但 D10 的 60 秒复查为空；用户答「根据项目需求你决定」⇒ 判绿，权威口径统一到 D10）后回写）
- 基线迁移注记（2026-11-21，§10.3 P4 追加，不改写历史）: §10.3 旧隧道残留清理已授权执行并 P0~P4 全绿闭环——配置 `bc8f376ea27ec9d0`/7760 → `0b3170e11b7ad016`/7964（mtime 定值 `2026-11-21 07:00:00`）；脚本 `d0ab0d8d0c26b81a`/17621 → `89fa2c3e33a91df4`/17621（nonAscii=0）；`rootAll/rootNameSig` 扩围 174/809864364 → 176/275934667（两份今日合法报告入根目录，用户裁决②）。新基线见 §6.0/§6.1/§6.2；执行记录、缺陷归因（含用户三项裁决）与 diff 观察项见 §10.3.9。历史版本段（v2.4 及以前）字面不改。
- 状态: **已定稿，D1~D35 在册（除 D26/D27 原文缺失依用户裁决诚实登记外全部锁定；D14 以 `attribution UNAVAILABLE / UNRESOLVED` 结案，不阻断；D21 已裁决=「新架构接管后清除」并执行闭环：`\EcsSweep` 接管、`pid=15504` 已停、`HOLD-S6a` 四件归档校验后删除）** — S0 已完成（三盒 `ExitCode: 0`、`blocked=0`，快照 12 件已回收 PC）；**S1 三盒全部完成**（新盒 / box3 / 旧盒均 `ExitCode: 0`、`S1-DONE blocked=0`、`S1c-DONE blocked=0`、门禁⑤配置级 diff 通过；box3 依 D13 豁免面判定，旧盒 0 DIFF 不依赖豁免）；**S2 三盒全部完成**（新盒 / box3 验证型 `RC-ALL count=0`、PHASE2 显式 skipped 未执行任何 `Stop-Process`；旧盒精确杀孤儿 `pid=27072`，R4 排除面零命中，幂等复投后两轮 60 秒复查 `count=0`、`S2-DONE blocked=0`）；**S3 三盒全部完成**（三盒 `ExitCode: 0`、`S3-DONE blocked=0`；**D15 承诺的 WinFsp 卸载证据三件套全部到手** —— 卷表层无 FUSE 卷（旧盒 `W:` 卷整体消失、`FUSE-NONR4 count=0`）/ reparse 判据非 `REPARSE` / 进程层 `MATCHED count=0`；旧盒 2222 端口回环 **清零**（第 1 步时点 23 条、S0 时点全盒 114 条）；旧盒 `MP-E` 实测 `ABSENT`，依 **D16** 判绿）；**S4 三盒全部完成**（三盒 `ExitCode: 0`、`S4-DONE blocked=0`；StartUp `SU-NONINI` 旧盒 2→1 / 新盒 2→1 / box3 1→0，与第 3 步实测基线一致；`UNREG-VERIFY ABSENT` 新盒+box3 各 1；归档件 3 份已推送 PC：`s4arch-new-20261119215139`(manifest 3241B/`a9d614f8983d660a`)、`s4arch-box3-20261119215223`(3165B/`b315896f74113b2a`)、`s4arch-old-20261119215350`(1608B/`cbaed0633faeb8ac`)，远端 `REMOTE-LSL rc=0` 逐盒核对一致）；**S5 三盒全部完成**（载荷 `tmp\s04-s5-mp-archive.ps1` 三盒共用、**全程未改一行**，225 行 / 16595 字节 / base64 22128 / margin 1837；投递顺序按 D6 串行 新盒→box3→旧盒，**S4 缺的 stdout 落盘范式已补回**（`2>&1 | Out-File ... -Encoding utf8`），三份回收件齐全；`$rootExp` 已按 D17 简化为单一哈希表 `@{ 'old'=45; 'new'=12; 'box3'=12 }`（S5 不改任何任务 ⇒ PRE==POST）；7 道 fail-closed 门禁全过：`MP-NOT-PLAIN-<st>` / `MP-ENTRIES-DRIFT` / `MP-NAMES-DRIFT` / `MP-HELD-BY-RCLONE` / `FUSE-VOL-STILL-PRESENT` / `ARCHDIR-ALREADY-EXISTS` / `UNKNOWN-BOX`；核心动作唯一一处 `[System.IO.Directory]::Move($mp,$archDir)`（同卷 rename，不删任何数据）；归档目录 `mountpoint-new-20261120010639` / `mountpoint-box3-20261120010734` / `mountpoint-old-20261120010823`；box3 `.trae-sync` created/written=`2026-11-19 20:11:33` 与 D14 取证重建时刻逐字一致）；**S6a 三盒全部完成**（载荷 `tmp\s04-s6a-mnt-clean.ps1` 438 行 / 29562 字节 / 纯 ASCII / LF 行尾，三盒共用一份源、装配器按 `$wlArr` **只注入目标盒白名单**并剔死代码（发错盒 ⇒ `WL-COUNT-DRIFT` + `UNKNOWN-BOX` 双红）；三段拆 P1（G1+G2 门禁并落计划文件）/ P2（复核计划 + G3 盒内归档 + G4 推送）/ P3（复核归档与推送 + DELETE + POST + ROOT/TBL/GUARD），**每段独立 fail-closed、后段不信前段**，重新比对硬编码白名单与 sha16；四道门禁 G1(D22 版 4 轮采样)→G2(逐项 name+kind+bytes+sha16)→G3(归档目录 sha16 一致)→G4(manifest 推送 PC + 远端 `lsl` rc=0) 全过才允许 DELETE，兑现安全硬规则第 4 条「备份先于写入」；三盒 `LOCAL-HOLDER count=0`、`FUSE-VOL count=0`、`CFREE` 均远超 524288000 下限；GUARD 按用户裁决 #3 判 `ok=True note=absent-by-design`（R4 排除面零触碰）；体积红线全守（最大 old-P3 18328 B，slack 104）；**两项字面不符已归因、不改基线、不阻塞验收**：① S6a 载荷 L410-411 复用 S5 的 `ROOTNOW ... expect-D17=` 字样但换了统计对象（S5 = 根计划任务数，S6a = `C:\` 根文件条目数）⇒ 三盒 `drift≠0` 无意义，属载荷标签接线缺陷，**S6b/S7 不得再以该字样承载目录计数**；② old `ARCH-POST sig` bytes 比 P1 `archBytes` 大 8，因 L219 只累加 `$flen >= 0` 的文件、DIR 项不计，而 L407 用 `Dir-Sig` 递归统计含目录条目本身，new/box3 无 DIR 类 AD 项 ⇒ 两者逐字相等，交叉验证成立）；**S6b 已完成**（new/box3 各 P1/P2/P3 六段 stdout 回收件全实存、落盘范式兑现；new-P2 `ExitCode: 4 blocked=1` 判红件 `NEW-PATH-PROOF-FAILED`（needle 端口占位为空）已由 P3 `REV-P3 startedLine=True newLogBytes=88` 复核闭合；box3 P2 `PROOF#1` 一次通过；两盒 `MNT-POST` 7/6 `match=True`、`REM-MATCH 0/0`、`TASKROOT` 12/12 `drift=0`；old 盒 PRE 坐实空动作）；**S7 已完成**（P1 归档 24 件/755730B → P2 非提权 `blocked=8` 权限边界红件 → P2b 提权 `blocked=0` 补齐 → P3 非提权 `blocked=0 deletedFiles=14 deletedDirs=4`；三任务 ABSENT、`TASKSCAN(nonElev) 189/0 ROOT=25`、三端口 0；红线 R3/R4/D28/D29/D32 全守）——**S0~S7 拆除全部闭环**，明细见 §4.2「S6b/S7 实测闭合块」与 §7.1「S6b/S7 完成段」；**第 5 步建设 b1~b7 全部闭环**（三盒 P4 `allPass=True` + 终 diff `exit 0`，D33~D35 在册，明细见 §7.1「建设 b1~b7 完成段」）；**D21 接管闭环**（用户裁决「新架构接管后清除」：接管件 `C:\ProgramData\ecsmount\zombie_sweep.ps1` 3077B sha16=`e466d59faa84a9e2` + 任务 `\EcsSweep` Running pid=11724，旧 `pid=15504` 已停（D31 re-verify + 60s 复查 count=0），四件归档双侧 sha256 校验 bad=0 后删除，旧盒 `C:\mnt` 终态=KEEP×3，`TASKROOT` 45→46 `added=[EcsSweep] removed=[]`，明细见 §7.1「D21 接管完成段」）
- 依据: 第 1 步只读全量盘点（载荷 A `s01a-inventory.ps1` + 载荷 B `s01b-inventory2.ps1`，三盒 ExitCode 全 0、PROBE-OK 全绿）；**第 3 步只读依赖扫描**（载荷 `s03-depscan.ps1` 三盒 + `s03b-depscan-old.ps1` 旧盒补扫，全部 `ExitCode: 0`，fail-closed 判据未触发）；**第 4 步 S0 只读快照**（载荷 `s04-s0-snapshot.ps1` 三盒共用，全部 `ExitCode: 0`、`S0-DONE blocked=0`）
- 回收件: `zhuxiang-jiu\deploy\tmp\s01a-{old,new,box3}-raw.txt`、`s01b-{old,new,box3}-raw.txt`、`dep-scan-{old,new,box3}-20261119.txt`、`dep-scan-old-b-20261119.txt`；**S0**: `tmp\s04-s0-{new,box3,old}-20261119.txt`（stdout 回收件）+ `tmp\snap-{new-20261119172915,box3-20261119173623,old-20261119173656}\snap-{tasks,mnt,mp,proc}-*.txt`（12 件，bytes+sha16 与远端 `REMOTE-LSL` 逐行一致）；**S1 新盒**: `tmp\s04-s1-new-20261119.txt` + `tmp\s04-s1b-new-20261119.txt` + `tmp\s04-s1c-new-20261119.txt` + `tmp\s1snap-new-20261119181819\`；**S1 box3**: `tmp\s04-s1-box3-20261119.txt` + `tmp\s04-s1c-box3-20261119.txt` + `tmp\s04-odev-box3-20261119.txt` + `tmp\s1snap-box3-20261119190158\`；**S1 旧盒**: `tmp\s04-s1-old-20261119.txt` + `tmp\s04-s1c-old-20261119.txt`（含门禁⑤ diff 全文）+ `tmp\s1snap-old-20261119193800\snap-s1tasks-old-20261119193800.txt`（bytes=125792 sha16=`fb72515417cd3820`）；**S2 三盒**: 载荷 `tmp\s04-s2-kill.ps1`（三盒共用，Grep `[^\x00-\x7F]` 无命中）+ `tmp\s04-s2-new-20261119.txt` + `tmp\s04-s2-box3-20261119.txt` + `tmp\s04-s2-old-20261119-run1.txt`（首轮延迟终止异常记录）+ `tmp\s04-s2-old-20261119-run2.txt`（幂等复投确认绿）；**S3 三盒**: 载荷 `tmp\s04-s3-umount-verify.ps1`（三盒共用、全程未改一行，纯只读：Grep `[^\x00-\x7F]` 无命中、零写操作、零卸载动作）+ `tmp\s04-s3-{old,new,box3}-20261119.txt`；**S4 三盒**: 载荷 `tmp\s04-s4-startup-unreg.ps1`（三盒共用，227 行 / 17074 字节 / base64 22768 / margin 1808，Grep `[^\x00-\x7F]` 无命中）+ **PC 侧持久证据仅三份归档 manifest**：`tmp\s4arch-new-20261119215139\manifest.txt`（43 行）、`tmp\s4arch-box3-20261119215223\manifest.txt`（42 行）、`tmp\s4arch-old-20261119215350\manifest.txt`（21 行）。⚠️ **诚实登记缺口**：S4 三盒投递**未按 stdout 落盘范式加 `2>&1 | Out-File`** ⇒ `tmp` 下**不存在** `s04-s4-{new,box3,old}-20261119.txt`（Glob 二次确认），S4 的 `ExitCode: 0` / `S4-DONE blocked=0` / `SU-ALL` / `UNREG-VERIFY ABSENT` 等 stdout 证据**未持久化到 PC**，仅存于会话回报与本稿 §7.1 D17 条的引用值中；盒内归档目录 `C:\ProgramData\ecsmount-archive\s4-<box>-<ts>` 与三份 manifest 仍是可复核的落盘证据。**S5~S7 投递必须补回落盘范式，不得再漏**；**S5 三盒**: 载荷 `tmp\s04-s5-mp-archive.ps1`（三盒共用未改一行，Grep `[^\x00-\x7F]` 无命中、写操作扫描 10 行逐条判定均为 §4.2-S5 授权动作或注释）+ **stdout 回收件三份**：`tmp\s04-s5-new-20261119.txt`、`tmp\s04-s5-box3-20261119.txt`、`tmp\s04-s5-old-20261119.txt`（均已落盘，**S4 缺口已补回**）+ **PC 侧归档 manifest 三份**（与盒内 `MANIFEST bytes=/lines=/sha16=` 逐字一致）：`tmp\s5arch-new-20261120010639\manifest.txt`（590B/10 行/`51af7a714ca8368d`）、`tmp\s5arch-box3-20261120010734\manifest.txt`（593B/10 行/`3c927a7a0286885f`）、`tmp\s5arch-old-20261120010823\manifest.txt`（10 行），远端 `REMOTE-LSL rc=0` 逐盒核对一致；**box3 只读取证**: `tmp\s04-fx-box3.ps1`（15563 字节 / base64 20752，纯只读）+ `tmp\s04-fx-box3-20261119.txt`（79 行，D14/D17 证据权威载体）；**S6a 三盒**: 载荷切片源 `tmp\s04-s6a-mnt-clean.ps1`（**438 行 / 29562 字节 / 纯 ASCII / LF 行尾**，三盒共用一份源、全程未改一行）+ 装配器 `tmp\assemble-s6a.ps1`（按 `$wlArr` 只注入目标盒白名单并剔死代码，L11 断言行数=438）+ **stdout 回收件实存 7 份**（PC 侧本地检查器 `%TEMP%\s6a-glue\chkman3.ps1` 实测 `shell_exit_code 0`）：`tmp\s04-s6a-box3-p1-20261120.txt`（3310B，**首跑判红件** `ExitCode: 4 Status: Failed` / `BLOCKED RCLONE-RUNNING-1`，D22 的成因证据）、`tmp\s04-s6a-box3-p1-r2-20261120.txt`（3372B，**D22 重跑绿件**）、`tmp\s04-s6a-box3-p2-20261120.txt`（3210B）、`tmp\s04-s6a-box3-p3-20261120.txt`（3701B）、`tmp\s04-s6a-old-p1-20261120.txt`（5750B）、`tmp\s04-s6a-old-p2-20261120.txt`（8288B）、`tmp\s04-s6a-old-p3-20261120.txt`（7078B）+ **PC 侧归档 manifest 三份**（与盒内 `MANIFEST bytes=/lines=/sha16=` 逐字一致，远端 `REMOTE-LSL rc=0` 逐盒核对通过）：`tmp\s6a-new-20261120090153\manifest.txt`（1452B / `b3b54948e9d9acbe` / 14 LF）、`tmp\s6a-box3-20261120110403\manifest.txt`（1282B / `997ce72f911e9581` / 13 LF）、`tmp\s6a-old-20261120111616\manifest.txt`（3984B / `c1a2d06800f09734` / 38 LF）。⚠️ **诚实登记缺口（S4 同类缺口复发）**：新盒三段投递**漏了 `2>&1 | Out-File` 落盘范式** ⇒ `tmp` 下**不存在** `s04-s6a-new-p1-20261120.txt` / `s04-s6a-new-p2-20261120.txt` / `s04-s6a-new-p3-20261120.txt`（`chkman3.ps1` 实测确认，`tmp` 下 `s04-s6a-*` 仅 7 份 stdout + 1 份载荷源）。新盒 S6a 的 `ExitCode: 0 Status: Success` / `blocked=0` / `TALLY` / `DELSUM` 等 stdout 证据**未持久化到 PC**，仅存于会话回报与本稿 §7.1「S6a 完成段」的引用值中；盒内归档目录 `C:\ProgramData\ecsmount-archive\mnt-s6a-new-20261120090153` 与上述 PC manifest 仍是可复核的落盘证据。**⇒ S6b/S7 起每段投递后必须立即确认落盘文件真实存在（不得只看 `OUTER-RC 0`），再进下一段**（S6b/S7 已兑现：六段+四段 stdout 全实存）；**S6b**: 载荷 `tmp\s04-s6b-migrate.ps1`（36995B/514 行）+ PRE 三份 `tmp\s04-s6bpre-{new,box3,old}-20261120.txt` + 六段 stdout `tmp\s04-s6b-{new,box3}-P{1,2,3}-20261120.txt`（new-P2 为判红件 `ExitCode: 4`，其余五段 `ExitCode: 0`）+ PC manifest 两份 `tmp\s6b-new-20261120160935\manifest.txt`（452B/6 行/`c5d2850ab16daecb`）、`tmp\s6b-box3-20261120161237\manifest.txt`（453B/6 行/`9a8f03740f0bb932`）（**PC 侧目录名无 tw- 前缀**，盒内归档目录才叫 `tw-s6b-*`）；**S7**: 归因 `tmp\s04-s7attrib-pc-20261120.txt`（49 行）+ 侦察 `tmp\s04-s7recon-pc-20261120.txt` + 四段 stdout `tmp\s04-s7pc-p{1,2,2b,3}-20261120.txt`（全实存）+ PC 归档 `tmp\s7arch-20261120171233\`（24 件/755730B，manifest 1687B/25 行/`e2187659b48e6411`，P3 `kept=24`）；**D21**: 只读探针 `tmp\d21-probe-old-20261121030534.txt` / `tmp\d21-probe2-old-20261121030742.txt` + 四段载荷 `tmp\d21-p1-takeover.ps1`(14959B) / `tmp\d21-p2-stoplegacy.ps1`(4967B) / `tmp\d21-p3a-archive.ps1`(5263B) / `tmp\d21-p3b-delete.ps1`(6510B) + 四段 stdout 回收件 `tmp\d21-p1-old-20261121042220.txt` / `tmp\d21-p2-old-20261121042251.txt` / `tmp\d21-p3a-old-20261121042419.txt` / `tmp\d21-p3b-old-20261121042557.txt`（全 `ExitCode: 0 Status: Success`）+ PC 归档 `tmp\d21-archive\`（四件 + manifest.txt 370B/4 行，双侧 sha256 校验 bad=0）
- 下一步: **第 4 步 S0~S7 拆除、第 5 步建设 b1~b7 与 D21 遗留处置均已全部完成，全工程闭环（v2.4 已回写）；剩余仅遗留登记（均判不动/诚实登记）**。遗留登记：① D26/D27 原文缺失（编号在册，诚实登记）；② PC 遗留 ssh 43368/25120（D28 判非隧道，不动）；③ PC StartUp `mount-ecs-z.bat`（22B/`76cac315ad3059c3`）与 PC `C:\mnt` 8 件（R4/D29/D32 保留）。（D21 已闭环移出遗留：`\EcsSweep` 接管、`pid=15504` 已停、四件归档校验后删除，见 §7.1「D21 接管完成段」）**S6b 已完成，以下为 S6b 历史要求存档**：**S6b**（详见 §4.2-S6 与 §7.1「S6a 完成段」）：`tunnel_watchdog.{ps1,log,lock}`（白名单 `SW` 标签保留项）按 **D3** 降级迁移到 `C:\ProgramData\ecsmount\` —— 删 level2 `Restart-Sshd`、保 level1 `Repair-Sessions`、`$port` 保持各盒原值 ⇒ 新盒/box3 两份不同 sha256（§5.1「三盒同一 sha256」的唯一显式例外）；计划任务 Action 改指新路径，**不停用、不 Unregister**，`repInt=PT1M` / `repDur=P3650D` 保持；**必须先验证新路径产出成功，再归档删除 `C:\mnt` 旧三件**；**旧盒 `SW` 计数为 0 ⇒ S6b 在旧盒为空动作**（`TW-SRC ABSENT`），只有新盒/box3 各 3 件；顺序仍按 D6 新盒 → box3 → 旧盒；⚠️ **载荷不得再以 `ROOTNOW ... expect-D17=` 字样承载目录计数**（S6a 已认定该口径缺陷）。**S6a 已完成，以下为 S6 历史要求存档**：（详见 §4.2-S6；`C:\mnt` 清理，旧盒 39 项归档后删 + `rc-cache\`/`E:\rc-cache-e\` 直接删；**D5** 保留 `rclone\`+两把 key、**D7** 新盒 4 份 sshd/密钥备份 + box3 2 份 `conf.bak` 只归档不删、**D8** box3 `known_hosts` 原地保留且前后 sha16 必须一致（S6 前先解析 box3 conf 取真实路径并回读）、**D3** `tunnel_watchdog.ps1` 不删而降级迁 `C:\ProgramData\ecsmount\`（删 level2 `Restart-Sshd`、保 level1 `Repair-Sessions`、`$port` 保持各盒原值 ⇒ 两盒不同 sha256，为 §5.1「三盒同一 sha256」的唯一显式例外）；大日志 `rclone-pc.log`(2,505,118B) 只归档尾部 200KB；⚠️ S6 载荷必然含真实删除动作 ⇒ 三检后须逐条对照 §4.2-S6 白名单声明授权来源，且必须先复核 S2 已终止全部 rclone 进程（S5 已复核三盒 `LOCAL-HOLDER count=0`）以免 VFS 缓存被占用产生半删除）。**S5 已完成，以下为 S5 历史要求存档**：（同卷原子改名归档 `C:\网站架构设计` → `C:\ProgramData\ecsmount-archive\mountpoint-<box>-<ts>`，按 **D16** 旧盒只归档一处，按 **D17** `$rootExp` 用 45/12/12）。**S4 已完成，以下为 S4 历史要求存档**：（删 §4.1 表内 StartUp vbs + 新盒/box3 `C:\mnt\subst-d.vbs` 副本，并按 **D12** 同批 `Unregister-ScheduledTask SubstD`，**范围仅限新盒/box3**；删后回读 StartUp count 按第 3 步实测基线卡：旧盒 **2→1**、新盒 **2→1**、box3 **1→0**；Unregister 后回读必须抛 not found，记 `UNREG-VERIFY ABSENT`，**不得连带 Unregister 任何表外任务**；回报须含 §4.3 subst 会话面诚实声明 —— `SUBST-SYSTEM-VIEW` 全空属预期，口径为「配置面已停用，当前登录会话可能有 `D:` 残影」，**不得谎报「已全部清除」**）。**S5 前必须先做 D14 只读取证并请示**（box3 `.trae-sync` 非空目录消失；S3 已取得三时点新证据，见 §7.1 D14 条）。授权语「好的，执行第 4 步拆除 S0~S7」已生效，覆盖 S4~S7；**S4/S5/S6a/S6b/S7 已完成；D14 请示已于 2026-11-19 S4 后发出并获用户裁决（「记 UNRESOLVED，继续 S5」）⇒ S5 前置门禁已解除，S5~S7 无需再请示；D22 已于 2026-11-20 S6a box3-P1 首跑判红（`RCLONE-RUNNING-1`）归因回报后获用户裁决 ⇒ S6b/S7 沿用 D22 版 G1；用户另裁决「先切窗口再回写」⇒ v2.1 回写已完成；S6b/S7 执行完毕后用户裁决「D26/D27 原文缺失 ⇒ 诚实登记缺失，继续回写」⇒ **v2.2 回写已完成，S0~S7 闭环**；第 5 步建设 b1~b7 执行完毕后三盒 P4 `allPass=True` + 终 diff `exit 0` ⇒ v2.3 回写已完成；D21 经只读探针与风险回报后用户裁决「新架构接管后清除」，四段执行全绿 ⇒ **v2.4 回写已完成，全工程含 D21 遗留处置闭环**

---

## §1 目标与已锁定裁决

### 1.1 用户总目标

废弃旧挂载系统并清理；PC 机及 3 台云 ECS 全部更换新的挂载系统；ECS 全部统一到 **C 盘挂载点 `C:\网站架构设计`**。

### 1.2 已批准裁决（本稿不得违背）

> **R1~R4** 见下表（用户总指令级）；**D1~D35** 见 §7.1（执行期裁决，其中 D7~D10 由第 4 步 S0 快照回报后用户批准，D11~D12 由第 4 步 S1 新盒回报后用户批准，D13 由第 4 步 S1 box3 门禁⑤归因回报后用户批准，D15 由第 4 步 S2 旧盒延迟终止回报后用户授权我方自决，**D16 由第 4 步 S3 旧盒 `MP-E` 实测回报后用户裁决**，**D14/D17 由第 4 步 S4 后 box3 只读取证回报后用户裁决**，**D18/D19/D20a/D20b/D20c 由第 4 步 S6-PRE 三盒取证与 D20b 两轮归因回报后用户逐条裁决**，**D21 由只读探针两轮与风险回报后用户裁决「新架构接管后清除」，四段执行全绿闭环（见 §7.1「D21 接管完成段」）**，**D22 由第 4 步 S6a box3-P1 首跑判红（`RCLONE-RUNNING-1`）归因回报后用户裁决**，**D23~D32 为 S6b/S7 执行期裁决（逐条出处见 §7.1 各行；D26/D27 编号在册、原文缺失，用户裁决「诚实登记缺失，继续回写」）**，**D33~D35 为第 5 步建设执行期裁决（D33 挂载点 ABSENT 契约、D34 唯一 symlink ERROR 逐字豁免、D35 connection lost 逐簇举证豁免，均已获用户批准；逐条出处见 §7.1 各行与「建设 b1~b7 完成段」）**）。共 **41 项**（R1~R4 = 4 + D1~D35 = 37；D20 拆 a/b/c 计 3 ⇒ +2），除 D14、D20b 拉起者（均 `attribution UNAVAILABLE / UNRESOLVED`）与 D26/D27（原文缺失，诚实登记）外全部已锁定。

| # | 裁决项 | 选定方案 | 对本稿的硬约束 |
|---|---|---|---|
| R1 | 迁移节奏 | 逐台串行；双盒双向验证 + 新盒回归前置（隧道稳定） | 每台门禁全绿才进下一台；不得并行改两台 |
| R2 | ECS 写路径 | 全走 `pc:` 远端直连 | 挂载必须加 `--read-only`；一切写入走 `rclone rcat/copy pc:/...` |
| R3 | sshd 兜底 | 暂不改，先观察 | **不动** `C:\ProgramData\ssh\sshd_config`；靠单盒连接预算把 25 压到 3 |
| R4 | RcloneZMount 范围 | 本次不动，只做三盒 ECS 侧 | `RcloneZMount` / `C:\mnt\zmount.ps1` / `zmount.vbs` / 挂载点 `C:\mnt\ecs`(volname=ECS_Eshare) / `%TEMP%\rclone-mount.log` **全部排除**，拆除与设计均不得纳入 |

### 1.3 执行铁律（最高优先级）

1. 每步等明确授权，授权语形如「好的，执行第 N 步」。
2. 每步完成立即回报**可观测证据**；明确拒绝 RequestId / InvokeId 作成功证据。
3. 绝不擅自动手、跳步、顺手优化、扩大范围。
4. 只读诊断在既有授权内；任何新增写操作必须先请求授权。
5. 安全底线 `.trae\rules\security-hard-coded.md` 永久只读，本稿不修改它。

### 1.4 挂起议题（本稿不涉及）

- 系统代理设置
- ChatGPT 桌面版安装报错 `0x80073D28`

---

## §2 现状事实基线（第 1 步坐实）

### 2.1 三盒标识

| 角色 | InstanceId | 主机名 | 公网 IP | 隧道端口 | 备注 |
|---|---|---|---|---|---|
| 旧盒 | i-2zebz5dnx9903xdsbi7m | IZX9903XDSBI7MZ | 39.107.43.149 | 2222 | 重载业务盒，根任务 45 条 |
| 新盒 | i-2zeffnv2z8lslm2pptxk | IZZ8LSLM2PPTXKZ | 8.141.4.200 | 2223 | 已达验收基准，可作参照端 |
| box3 | i-2zehgtof3x067lkwjjha | IZ3X067LKWJJHAZ | 8.141.114.98 | 2224 | 当前无挂载进程 |

### 2.2 关键差异矩阵

| 项 | 旧盒 | 新盒 | box3 |
|---|---|---|---|
| OS / PS | Server 2025 DC 26100 / 5.1.26100.33438 | 5.1.20348.5756 | 5.1.20348.5756 |
| 真实磁盘（判据 = `FileSystem`，**非** `DriveType`） | C:(NTFS 244.9G) / D:(NTFS 80G, volname=`botdata`) / E:(NTFS 2000G, volname=`新加卷`) | **仅 C:** | **仅 C:** |
| C: 可用/总量 | 181.7 GB / 263.0 GB | 53.9 GB / 85.8 GB | 55.5 GB / 85.8 GB |
| WinFsp SxS | `20261112T140917Z` | `20261116T231050Z` | `20261118T080506Z` |
| WinFsp.Launcher | Automatic / Running | Automatic / Running | Automatic / Running |
| WINFSP-BIN | count=19 | count=19（同构） | count=19（同构） |
| rclone.exe | v1.76.0 / 85647872 B / sha16 `acd80683e23151e9` | 同 | 同 |
| rclone.conf（SYSTEM 与 Administrator 两份内容相同） | 161 B `3944edc3d260c533` | 157 B `98fc08ff6dbdae5f` | 198 B `7597658294229642`（唯一含 `known_hosts_file`） |
| 活体挂载 | `W:`(pid 26864) + `E:\网站架构设计`(pid 27072) — **两者均为活体**（S0 修正，详见 §2.3） | `C:\网站架构设计`(pid 4332, 活体) | 挂载点 = **PLAIN 空壳**，但 **rclone 进程活体且被反复重拉**（S0 实测 pid 9376，详见 §2.5） |
| `C:\网站架构设计` 探针 | PLAIN entries=1 sig=433019503 | REPARSE entries=174 sig=809864364 | PLAIN entries=1 sig=433019503 |
| `--read-only` | 无 | 无 | — |
| `--sftp-idle-timeout` | `0`（永不断开） | `0` | — |
| `--links` | 两条命令行都带 | 不带 | — |
| `--config` 显式指定 | **未指定** | 已指定 SYSTEM profile conf | — |
| `.trae-sync` 阻塞 | 有，空目录 sub=0 | 无（已被挂载覆盖） | 有，sub=1 |
| `C:\mnt` 条目 | 42 | — | — |
| 相关计划任务 | TASKMATCH 6 / TASKROOT 45 | TASKMATCH 4 / TASKROOT 13 | TASKMATCH 4 / TASKROOT 11 |
| 回环 ESTABLISHED | **114** | 4 | 4 |

> 结论: 新盒与 box3 只有 C: 一个真实磁盘，`--vfs-cache-max-size 4G` 占可用空间约 7.4%，可接受；旧盒 E:/W: 双挂载与 `C:\mnt` 42 项残留是清理主战场。

### 2.3 旧盒僵尸铁证（连接预算主体）

| pid | 启动 | 挂载目标 | cache-dir | log | 2222 回环连接 | 状态 |
|---|---|---|---|---|---|---|
| 26864 | 2026-11-19 09:05:01 | `W:` | `C:\mnt\rc-cache` | `C:\mnt\rclone-pc.log` | **7 条独占** | `BASELINE mp=W ABSENT` ⇒ 僵尸 |
| 27072 | 2026-11-19 04:56:23 | `E:\网站架构设计` | `E:\rc-cache-e` | `C:\mnt\rclone-e.log` | **16 条独占** | 活体 |

合计 **23 条回环**，即 PC sshd 会话预算 24 的主体。`sshd_config` 无 `MaxSessions` / `MaxStartups` 配置，SSHD-EST total=24 全回环。

> ⚠️ **第 3 步补扫（`s03b`，2026-11-19 14:18:05）与本表存在冲突，未消解**：`VOL id=W: fs=FUSE-rclone volname=PC_WebArch` ＋ `WROOT entries=174` ⇒ **`W:` 当前仍在正常应答**，与本行「僵尸」判定不符。
> 可能解释：`C:\mnt\ecs_watchdog.ps1`（ln17 `$mp = 'W:\'`，对应 `EcsMountWatchdog` 任务，`repInt=PT1M`）在两次探测之间把它拉活；也可能是 pid 已被换掉（本表 pid 采集于第 1 步）。
> **处置**：不擅自认定任一方。**第 4 步 S0 快照必须加一次进程级只读复核**（`rclone` 全量 pid / StartTime / CommandLine ＋ `W:` reparse 与 entries ＋ 2222 回环按 pid 归属），复核结果为准，本表数据降级为「第 1 步时点快照」。

### 2.4 反模式任务清单（拆除必须精确按名匹配）

| 任务名 | 旧盒 | 新盒 | box3 | 反模式 |
|---|---|---|---|---|
| `RclonePMount` | Running | Running | Running | BootTrigger/SYSTEM/PT72H — **唯一真正承载挂载的任务** |
| `EcsMountWatchdog` | Running | — | — | repInt=PT1M + IgnoreNew，每分钟抢锁失败即退 |
| `RclonePMountE` | Running | — | — | execLimit=PT0S + restartCount=3 + PT1M，与上者争同一远端 |
| `PmountP` | Disabled | — | — | 与 `RclonePMount` 同脚本，重复入口 |
| `PmountUser` | Disabled | **Ready** | **Ready** | execLimit=PT0S + restartCount=999 + restartInt=PT1M ⇒ 活的无限重启；Logon/Interactive 主体与 SYSTEM 挂载冲突 |
| `PSubstUser` | Disabled | — | — | P: subst 入口 |
| `SubstD` | — | **Ready** | **Ready** | **无任何 Trigger**（僵尸配置），execLimit=PT15M/restart=3 ⇒ **D4 已裁决：废除** |
| `TunnelWatchdog` | — | Running | Running | repInt=PT1M + repDur=P3650D ⇒ **D3 已裁决：降级迁移**（见下） |

**`TunnelWatchdog` 定性修正（第 3 步取回全文后）**：先前记为「错位监督」**不准确**。`C:\mnt\tunnel_watchdog.ps1`（新盒 3494B/87 行/sha16 `cf407b999c4e75f5`，`$port = 2223`；box3 3494B/sha16 `2b76c630c4c7aa78`，`$port = 2224`）脚本头自述为 `resident zombie -R forward reaper for this ECS box`，即**本盒 ECS 侧 sshd 的僵尸 `-R`/`-z` 会话回收器**，不是隧道监督器：

- level1（3 次 badbanner/noport）：杀 stale `sshd.exe` `-R`/`-z` 会话 —— **廉价、定向、保留**
- level2（5 次）：`Restart-Service sshd -Force` —— **会断掉本盒全部 SSH 会话**，含用于部署的 Cloud Assistant 通道与 rclone 自身的 sftp 连接，与 R1「观察窗内隧道稳定」直接冲突 ⇒ **去掉**
- 脚本自述 `never touches rclone, mounts or other scheduled tasks`、`ASCII only`
- 新架构用 `--sftp-connections` + `--sftp-idle-timeout 60s` 后 rclone 不再泄漏连接，level1 的触发条件本就大幅减少

> 旧盒 TASKROOT 45 条中，业务任务（`channels-bot-keepalive-*`、`UBTS *`×8、`zx-*`、`tra_*`、`SelfEvoCleanupAgent`、`SessionUnifier`、`RustDeskServer`、`PostgreSQL Analyst Agent *`、`voice-health-agent`、`zyjiu-certbot-renew`、`CanaryH03Check`、`H08ShadowCheck` 等）**严禁误伤**。

### 2.5 PC 侧隧道现状

- 3 条隧道任务 `EcsTunnel` / `EcsTunnel2` / `EcsTunnel3`，入口为 4 个 vbs（单行 `Wscript.Shell.Run` → powershell；`zmount.vbs` 缺 `-WindowStyle Hidden`）。
- ssh 进程 5 个，但 `sess=0`(SYSTEM) 只有 2 个（pid 25120 / 43368，Path 与 StartTime 均 NOACCESS），而隧道任务有 3 条 ⇒ **至少一条隧道当前无活进程**。
- 隧道不稳的两个独立根因:
  1. **结构性**: `EcsTunnel`/`EcsTunnel3` `rep-interval=PT1M` + `MultiInst=IgnoreNew` ⇒ 每分钟抢 mutex 失败即退，日志被 `guard-exit` 灌满（tunnel-run 994 行 / tunnel3-run 1657 行）。
  2. **链路性**: `EcsTunnel2` 每 25–50 分钟 `dial-exit code=255`（dur=3020s/1496s/2060s/1834s，next-backoff=10s）。
- `rclone-pc.log` 已长到 2,505,118 B 无滚动。

---

## §3 目标架构

### 3.1 总览

```
┌── PC（39.107.43.149 为旧盒，PC 为本地开发机）────────────────────┐
│  D:\网站架构设计  ← 唯一权威副本                                 │
│  sshd :22         ← 不动 sshd_config（R3）                       │
│  C:\ProgramData\ecstunnel\ecstunnel.ps1                          │
│    └─ 单守护任务 EcsTunnelGuard（SYSTEM / Boot / 无 repInt）     │
│         ├─ ssh -R 2222:127.0.0.1:22 → 旧盒                       │
│         ├─ ssh -R 2223:127.0.0.1:22 → 新盒                       │
│         └─ ssh -R 2224:127.0.0.1:22 → box3                       │
│  【排除】RcloneZMount / zmount.vbs / C:\mnt\zmount.ps1 /          │
│          C:\mnt\ecs / %TEMP%\rclone-mount.log        （R4）      │
└──────────────────────────────────────────────────────────────────┘
                              ▲ 三盒各自 127.0.0.1:<port>
┌── ECS ×3（三盒完全同构，仅 rclone.conf 的 port 不同）────────────┐
│  C:\ProgramData\ecsmount\ecsmount.ps1   ← 唯一脚本，三盒同一份   │
│  单任务 EcsMount（SYSTEM / BootTrigger / 无 repInt）             │
│  C:\mnt\rclone\rclone.exe mount pc:/D:/网站架构设计              │
│        → C:\网站架构设计   --read-only                           │
│  写入路径: 一律 rclone rcat/copy "pc:/D:/网站架构设计/..."  (R2) │
└──────────────────────────────────────────────────────────────────┘
```

**收敛结果**: 每盒 1 个挂载点、1 个脚本、1 条任务、1 个 rclone 进程；PC 侧 3 条隧道由 1 个守护统管。

### 3.2 ECS 侧目录规范（三盒逐字一致）

| 路径 | 用途 | 说明 |
|---|---|---|
| `C:\ProgramData\ecsmount\ecsmount.ps1` | 唯一挂载脚本 | 三盒同一份内容、同一 sha256；纯 ASCII 载荷投递 |
| `C:\ProgramData\ecsmount\ecsmount.log` | 脚本自身日志 | 滚动上限 4 MB × 3 份 |
| `C:\ProgramData\ecsmount\rclone.log` | rclone 日志 | `--log-level NOTICE`，滚动上限 4 MB × 3 份 |
| `C:\ProgramData\ecsmount\ecsmount.lock` | 单实例标记 | 0 字节，配合命名 mutex |
| `C:\ProgramData\ecsmount\rc-cache\` | VFS 缓存 | 上限 4 GB；可重建数据 |
| `C:\ProgramData\ecsmount-archive\` | 归档区 | 旧 `C:\mnt` 产物 + `.trae-sync`，按 `<name>-<box>-<yyyyMMddHHmmss>` 命名 |
| `C:\mnt\rclone\rclone.exe` | rclone 本体 | **原地保留**（见 §7 D5） |
| `C:\mnt\ecs2pc_key` / `.pub` | 隧道私钥/公钥 | **原地保留、绝不删改**（安全底线：密钥不入 P:、不移动） |

### 3.3 canonical rclone 命令行（三盒逐字一致）

以新盒现存命令行为模板（它已达验收基准），叠加 R2 与连接预算约束：

```
"C:\mnt\rclone\rclone.exe" mount pc:/D:/网站架构设计 C:\网站架构设计 ^
  --config C:\Windows\system32\config\systemprofile\AppData\Roaming\rclone\rclone.conf ^
  --read-only ^
  --vfs-cache-mode full --vfs-cache-max-size 4G ^
  --cache-dir C:\ProgramData\ecsmount\rc-cache ^
  --volname PC_WebArch ^
  --dir-cache-time 15s ^
  --sftp-idle-timeout 60s ^
  --sftp-connections 2 ^
  --low-level-retries 20 ^
  --transfers 2 --checkers 2 ^
  --log-file C:\ProgramData\ecsmount\rclone.log --log-level NOTICE
```

逐条变更理由:

| 变更 | 从 | 到 | 理由 |
|---|---|---|---|
| **新增** `--read-only` | 无 | 有 | R2 硬要求。挂载面只读 ⇒ 写路径唯一化为 `pc:` 远端直连 |
| **删除** `--links` | 旧盒两条带 | 不带 | 与新盒（参照端）对齐。基准 `174/809864364` 在带与不带两种情形下**逐字相同**，证明本工作区根目录无符号链接依赖；且 `--links` 会产生 `.rclonelink` 写入语义，与 `--read-only` 相冲 |
| **改** `--sftp-idle-timeout` | `0`（永不断开） | `60s`（rclone 默认） | 连接池可回收。这是把单盒 23 条回环压到个位数的**主杠杆** |
| **新增** `--transfers 2 --checkers 2` | 默认 4/8 | 2/2 | 压低并发上限 ⇒ 压低峰值 SSH 连接数（每盒独立 SSH 连接，实测旧盒 7+16 条） |
| **新增** `--sftp-connections 2` | 默认 `0`（无上限） | `2` | 第 3 步 `rclone help flags sftp` 坐实该旗标存在（`Maximum number of SFTP simultaneous connections, 0 ...`）；§3.7 原已预承诺「若有则加上做硬约束」⇒ 属执行既有设计，非新裁决。与 `--transfers 2 --checkers 2` 对齐，构成连接数的**硬上限**，而非仅靠并发间接压制 |
| **改** `--dir-cache-time` | `10s` | `15s` | 减少重复列目录的连接churn；15s 对开发工作流仍足够新鲜（见 §7 D2） |
| **改** `--config` | 旧盒未指定 | 显式指定 SYSTEM profile conf | 消除「谁跑就用谁的 profile」的不确定性；旧盒 161 B conf 与新盒 157 B conf 内容键集不同，显式指定后行为可复现 |
| **改** `--cache-dir` / `--log-file` | `C:\mnt\*`、`E:\rc-cache-e` | `C:\ProgramData\ecsmount\*` | 脱离待清理的 `C:\mnt`；三盒路径统一 |
| **保留** `--vfs-cache-mode full` / `--vfs-cache-max-size 4G` / `--volname PC_WebArch` / `--low-level-retries 20` | — | — | 与参照端一致；`--read-only` 下 VFS full 缓存无脏数据回刷风险 |

### 3.4 canonical 计划任务（三盒逐字一致，唯一一条 `EcsMount`）

| 属性 | 值 | 理由 |
|---|---|---|
| TaskName / TaskPath | `EcsMount` / `\` | 与旧任务名全部不同，避免与 45/13/11 条既有任务撞名 |
| Principal | `SYSTEM` / `ServiceAccount` / `Highest` | 与 `RclonePMount` 一致；SYSTEM 才能读 SYSTEM profile conf 与私钥 |
| Trigger | `MSFT_TaskBootTrigger`，**无 repInt / 无 repDur** | 治 §2.5 结构性根因：不用周期触发器抢锁，脚本内部自己常驻循环 |
| Action | `powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\ProgramData\ecsmount\ecsmount.ps1` | `-WindowStyle Hidden` 补齐旧盒 vbs 缺失项 |
| ExecutionTimeLimit | `PT0S`（无限） | 常驻进程不得被 72h 上限杀掉 |
| RestartCount / RestartInterval | `999` / `PT1M` | 任务级兜底：脚本整体崩溃才由任务重启；正常自愈在脚本内完成 |
| MultipleInstances | `IgnoreNew` | 配合脚本内命名 mutex，双保险且**不产生 guard-exit 日志洪水** |
| StartWhenAvailable | `True` | 错过启动窗口后补跑 |
| DisallowStartIfOnBatteries / StopIfGoingOnBatteries | `False` / `False` | 服务器无电池语义，避免旧盒 `battery=True` 的隐患 |
| Hidden | `False` | 便于 `Get-ScheduledTask` 巡检可见 |

### 3.5 `ecsmount.ps1` 行为契约

1. **单实例**: 取全局命名 mutex；取不到 ⇒ 静默 `exit 0`，**不写日志**（根治 guard-exit 洪水）。
2. **前置校验（fail-closed）**: 依次校验 `rclone.exe` 存在且 sha16=`acd80683e23151e9`；conf 存在且 `[pc]` 段 `host/port/user/key_file` 四键非空；私钥文件存在；WinFsp 驱动 `WinFsp*` 处于 Running（必须用 `Get-CimInstance Win32_SystemDriver`，**`Get-Service -Name WinFsp` 必然假阴性**）。任一不满足 ⇒ 记 `PRECHK-FAIL` 并 `exit 1`。
3. **挂载点校验（fail-closed，D33）**: 用 `[IO.Directory]::Exists()`（**不用 `Test-Path`**）判定。rclone+WinFsp 要求挂载点 **ABSENT**（WinFsp 自建 reparse point），**绝不预建目录**。
   - 不存在（ABSENT）⇒ 保持 ABSENT，直接交给 rclone/WinFsp 创建。
   - 存在且为 REPARSE ⇒ 已在挂载，进入健康检查分支，**不重复挂载**。
   - 存在且为 PLAIN 且 entries=0 ⇒ 先删除空壳目录（记 `mp-empty-removed`），回到 ABSENT 再挂载。
   - 存在且为 PLAIN 且 entries>0 ⇒ 逐项记 `BLOCKER kind=DIR name=<n> sub=<n>` 并 guard-exit（`exit 1`）。**脚本绝不自动清理非空挂载点内的残留**（隐藏写入不可接受），交由操作员在授权步骤内归档。
4. **挂载**: 以 §3.3 命令行启动 rclone，父进程为脚本自身；捕获 stdout/stderr 首屏。
5. **就绪等待**: 轮询至挂载点变 REPARSE，超时 90 s ⇒ `MOUNT-TIMEOUT` + `exit 1`。
6. **实读自检**: 读 `<挂载根>\zhuxiang-jiu\deploy\trae_agent\ta_config.json`（**真值路径是 `deploy\trae_agent`，不是 `backend`**），比对 **§6.0** 唯一真值基准（bytes / mtime / first16hex / sha16 / parentEntries + rootEntries-all / rootNameSig；rootEntries-all 与 rootEntries-visible 双口径均记日志）。不符 ⇒ `SELFCHECK-FAIL` + `exit 1`（fail-closed，绝不谎报 correct）。
7. **常驻守护循环**: 每 30 s 检查 rclone 进程存活 + 挂载点仍为 REPARSE；异常则杀子进程并按 **D15** 等待 WinFsp 延迟卸载完成（60 s 复查口径），再退避重挂（10 s→20 s→40 s→…→300 s 上限 + 抖动）；重挂后必须重新走就绪等待（契约 5）+ 实读自检（契约 6），每次仅写 1 行结构化日志。
8. **日志滚动**: `ecsmount.log` / `rclone.log` 超 4 MB 时轮转，保留 3 份。
9. **禁止项**: 脚本内不得出现 `eval`/`exec`/`Invoke-Expression` 解析外部输入；不得拼接外部输入进 `subprocess`/`shell=True` 语义；不得硬编码任何密钥；不得关闭 TLS/host-key 校验；异常细节只进日志、不外泄。

### 3.6 PC 侧单守护设计（治隧道两个根因）

| 项 | 设计 | 治哪个根因 |
|---|---|---|
| 任务 | 单条 `EcsTunnelGuard`，SYSTEM / `ServiceAccount` / Highest / BootTrigger **无 repInt** / `PT0S` / restart 999×PT1M / IgnoreNew / StartWhenAvailable=True | **结构性**: 取消 `rep-interval=PT1M`，不再每分钟抢 mutex ⇒ `guard-exit` 归零 |
| 脚本 | `C:\ProgramData\ecstunnel\ecstunnel.ps1`，内部维护 3 条子进程 `ssh -R <port>:127.0.0.1:22 <ecs>`（2222/2223/2224） | 3 任务 → 1 任务，消除 vbs 中转与 `-WindowStyle Hidden` 缺失 |
| 退避 | 每条隧道独立指数退避 10 s→…→300 s 上限 + 抖动；`code=255` 只写 1 行 `dial-exit`，**不再每次重复刷屏** | **链路性**: `EcsTunnel2` 每 25–50 分钟 `dial-exit code=255` 从「日志洪水」变为「可计数事件」 |
| 健康判定 | 子进程存活 **且** 最近 N 秒 stderr 无新增 `code=255` / `forcibly closed`；**日志 suspicious 词表必须含 `guard-exit`、`dial-exit`、`code=255`**，否则计数假绿 | 防假绿 |
| 日志 | `C:\ProgramData\ecstunnel\ecstunnel.log`，滚动 4 MB × 3 | 治 994 / 1657 行无限增长 |
| 隧道端口 | **保持 2222 / 2223 / 2224 不变** | 改端口会使 `[127.0.0.1]:<port>` 的 known_hosts 条目失效（box3 显式配了 `known_hosts_file`），徒增风险 |
| 明确不动 | `C:\ProgramData\ssh\sshd_config`（R3）；`RcloneZMount` / `zmount.vbs` / `C:\mnt\zmount.ps1` / `C:\mnt\ecs`（R4） | **PC 侧 `C:\mnt` 目录不得删除**（它与 ECS 侧 `C:\mnt` 同名但承载排除项） |

### 3.7 连接预算（R3 的落地方式）

| 指标 | 现状 | 目标 | 达成手段 |
|---|---|---|---|
| 单盒稳态回环连接 | 旧盒 23（僵尸 7 + 活体 16） | **≤1** | `--sftp-idle-timeout 60s` 让空闲连接回收 |
| 单盒峰值回环连接 | 同上 | **≤3** | `--transfers 2 --checkers 2` 限并发 + 单一挂载（不再有 W:/E: 双挂载） |
| 三盒合计稳态 | 24（SSHD-EST total） | **≤3** | 即用户裁决「把 25 压到 3」 |
| 三盒合计峰值 | — | **≤9** | 远低于 OpenSSH 默认 `MaxStartups 10:30:100` 的拒绝阈值，且为排除项 RcloneZMount 留余量 |
| 基线扣除 | 新盒/box3 `loopbackEstablished=4` 为业务基线 | 计数时**按 rclone pid 归属统计**，不用全机回环总数 | 避免基线污染导致假红/假绿 |

> ✅ **已确认（第 3 步 box3 探针，`ExitCode: 0`）**: rclone v1.76.0 **提供** sftp 连接数硬上限旗标 —— `RCFLAG --sftp-connections :: int  Maximum number of SFTP simultaneous connections, 0 `。已加入 §3.3 canonical 命令行，取 `2`。
> 同批另确认：`--sftp-concurrency :: int`（单连接未完成请求数上限，本稿不用）；`--sftp-idle-timeout :: Duration  Max time before closing idle connections (default 1m` ⇒ **印证 §3.3 把 `0` 改 `60s` 就是回归 rclone 默认值**，不是自定义激进值。
> 表中「实测峰值」待第 4/5 步按 rclone pid 归属回填。

---

## §4 拆除设计（只读快照 → 停用 → 卸挂载 → 归档 → 删除）

### 4.0 拆除总原则

1. **先快照后动手**：任何停用/删除动作之前，先把该盒 `TASKROOT` 全部任务的 XML 与状态逐条落盘到 PC 本地归档目录。旧盒 `TASKROOT=45`，其中 **39 条与本任务无关**（channels-bot-keepalive、UBTS×8、zx-auto-release、tra_agent_daemon、SelfEvoCleanupAgent、SessionUnifier、RustDeskServer、PostgreSQL Analyst Agent×2、voice-health-agent、zyjiu-certbot-renew、CanaryH03Check、H08ShadowCheck 等），**严禁误伤**。
2. **精确按名，不用通配**：任务停用一律 `Get-ScheduledTask -TaskName '<精确名>' -TaskPath '\'`；**禁用 `Get-ScheduledTask | Where TaskName -like '*mount*'` 这类模糊匹配**（会命中 `RcloneZMount` 等排除项）。
3. **先 Disable 再 Stop**：带周期触发器的任务只 `Stop-ScheduledTask` 会立刻重生。顺序固定为 `Disable-ScheduledTask` → `Stop-ScheduledTask`。
4. **归档不删除**（除可重建缓存）：`C:\mnt` 脚本、日志、`.trae-sync` 全部先移到归档区再考虑删除，保证可回退。
5. **fail-closed**：任一步验证不过 ⇒ 停下上报，**不得继续下一步**，不得「顺手修」。

### 4.1 拆除对象清单（按盒）

| 盒 | 待停任务（精确名） | 待杀进程 | 待卸挂载点 | 待删 StartUp |
|---|---|---|---|---|
| 旧盒 | `EcsMountWatchdog` / `PmountP` / `PmountUser` / `PSubstUser` / `RclonePMount` / `RclonePMountE`（共 6 条） | pid 26864（挂 `W:`）/ pid 27072（挂 `E:\网站架构设计`）**（pid 为第 1 步时点值，S0 须复核，见 §2.3 冲突声明）** | `W:` / `E:\网站架构设计` | `subst-p.vbs`(531B, sha16 `bc3dbaeaef4de029`)，**仅 1 份**；`C:\mnt\backup-subst-p-20261113004118.bat`(117B) 归 S6 归档 |
| 新盒 | `PmountUser` / `RclonePMount` / `SubstD`（共 **3** 条；`SubstD` 停用后 **Unregister**，D4） | rclone（1 条 PROC，挂 `C:\网站架构设计`） | `C:\网站架构设计`(REPARSE) / `D:`(subst) | `subst-d.vbs` **两份**：`C:\ProgramData\Microsoft\Windows\Start Menu\Programs\StartUp\subst-d.vbs` + `C:\mnt\subst-d.vbs`（均 715B/21 行，同 sha16 `d0b2b93fc4282db7`） |
| box3 | `PmountUser` / `RclonePMount` / `SubstD`（共 **3** 条；同上，D4） | 无（第 1 步已确认无挂载进程） | `C:\网站架构设计`(PLAIN) / `D:`(subst) | `subst-d.vbs` **两份**：StartUp + `C:\mnt\subst-d.vbs`（均 715B/21 行，同 sha16 `1abe626ad66c6afb`） |

> **`TunnelWatchdog` 已从「待停」列移出**（D3 = **降级迁移**，改造而非停用，新盒/box3 各一条）：
> - 脚本 `C:\mnt\tunnel_watchdog.ps1` → 降级后落 `C:\ProgramData\ecsmount\tunnel_watchdog.ps1`
> - **删除 level2 段**：`function Restart-Sshd` 内的 `Restart-Service sshd -Force -ErrorAction Stop` 及其 `Write-Log 'level2: ...'`；**保留 level1**（`Repair-Sessions`：杀 stale `sshd.exe` `-R`/`-z` 会话）
> - 脚本内 `$log` / `$lockPath` 由 `C:\mnt\tunnel_watchdog.{log,lock}` 改 `C:\ProgramData\ecsmount\tunnel_watchdog.{log,lock}`
> - `$port` **保持各盒原值**（新盒 `2223` / box3 `2224`）⇒ 降级版**两盒不同 sha256**，此为 §5.1「三盒同一 sha256」的**唯一显式例外**，例外范围仅限本脚本
> - 任务 Action 改指新路径；任务本身**不停用、不 Unregister**，`repInt=PT1M` / `repDur=P3650D` 保持
> - 降级版仍须 **ASCII only**（脚本头自述约束）；旧路径 `C:\mnt\tunnel_watchdog.ps1` 按 S6 归档后删除

> **不在本表内的一律不动**：`RcloneZMount`、`WinFsp.Launcher`、`sshd` 相关任务、以及旧盒那 39 条业务任务。

### 4.2 拆除步骤（每台盒内固定 8 步）

**S0 只读快照**（无写入）
- 导出 `\` 路径下全部任务的 `TaskName / State / Trigger / Action / Principal` 到 `snap-tasks-<box>-<ts>.txt`
- 导出 `C:\mnt` 全量清单（name/length/mtime/sha16）到 `snap-mnt-<box>-<ts>.txt`
- 导出挂载点探针（`Probe-Dir` 语义：PLAIN/REPARSE/ABSENT + entries + nameSig）到 `snap-mp-<box>-<ts>.txt`
- 导出 `Get-Process rclone` 的 pid/StartTime/CommandLine + 回环连接归属到 `snap-proc-<box>-<ts>.txt`
- **快照文件先落 `%TEMP%`，回收到 PC 后才算完成**（P: 禁跑重型工具，权威数据不落 P:）

> ✅ **S0 已完成（2026-11-19 17:29:15 ~ 17:36:56）**：载荷 `s04-s0-snapshot.ps1` 三盒共用，`run-ecs.ps1` 回读 **三盒全部 `ExitCode: 0` / `Status: Success`**，尾行 `S0-DONE blocked=0`。
> - stdout 回收件：`tmp\s04-s0-{new,box3,old}-20261119.txt`
> - 快照 12 件（三盒 × `{tasks,mnt,mp,proc}`）`XFER rc=0` 回收到 `tmp\snap-new-20261119172915\`、`tmp\snap-box3-20261119173623\`、`tmp\snap-old-20261119173656\`；`REMOTE-LSL rc=0` 逐行 bytes/sha16 与 PC 侧落盘一致（`OUTBYTES approx=11584`）
> - 旧盒 `TASKROOT count=45` 全量落 `snap-tasks-old-20261119173656.txt`（**6 条表内 + 39 条表外**逐条 `State` 基线），补齐 stdout `TASK-CAP-REACHED used=4994` 截断的 16 条
> - **S0 与设计稿不符 / 粒度不足 5 处 ⇒ 已由用户裁决为 D7~D10（见 §7.1）**：① 旧盒 `W:` **非僵尸、是活体**（§2.3 冲突就此消解，以 S0 进程级复核为准）；② box3 挂载点虽是 PLAIN 空壳，但 **rclone 进程活体且被反复重拉**（S0 实测 pid 9376）；③ 三盒 `C:\mnt\*.lock` 全部 `Get-Sha16 = ERR` ⇒ **正被进程持有**；④ box3 `rclone.conf` 显式配 `known_hosts_file`，该文件**原不在 S6 保留清单**；⑤ 新盒 4 份 sshd/密钥备份 + box3 2 份 `conf.bak` 处置**原未定义**
> - 附带坐实：旧盒 `D:` 是**真实 NTFS 业务卷**（volname=`botdata`，80G），**不是 subst** ⇒ D4 废除范围仅限新盒/box3

**S1 停用任务**：按 4.1 精确名逐条 `Disable-ScheduledTask` → `Stop-ScheduledTask`；逐条回读 `State` 必须为 `Disabled`，否则 BLOCKER。

- **D9（锁文件竞态）**：三盒 `C:\mnt\*.lock` 被常驻进程持有（S0 `Get-Sha16 = ERR`）⇒ 允许对**表内**任务临时 `Stop-ScheduledTask` 一次以释放持有者，再切路径。**仅限 §4.1 表内任务**，表外 39 条业务任务严禁 Stop。Stop 后必须在同一步内回读 `State=Disabled`，不得留「已 Stop 未 Disable」的中间态。

> 🟡 **S1 新盒已实质完成（2026-11-19 18:18:19）**，box3 / 旧盒待投递。载荷 `s04-s1-disable.ps1`（三盒共用，per-box 白名单）。
> - **首次投递 `ExitCode: 4 / Status: Failed`，`S1-DONE blocked=1`**：3 条表内任务全部 `post=Disabled`、`GUARD TunnelWatchdog st=Running touch=NONE`、`POSTROOT count=13`、`OUTTABLE count=10`、快照 `bytes=36346 sha16=0a4a107bfeb61c39` **均已产出**；唯一 blocked 是 `XFER rc=1`（快照推 PC 失败），且错误行被 `Esc` 的 150 字符截断 ⇒ **不可见，未擅自认定原因**
> - **重试载荷 `s04-s1b-xfer-retry.ps1`（零系统配置写入，新增 `EmitRaw` 160 字符不截断 + `Invoke-Rc` + `PROBE-LSD` H1/H2/H3 判别器 + 隧道端口连接态探针）⇒ `ExitCode: 0`、`S1b-DONE blocked=0`**：`PROBE-LSD rc=0`（PC 侧 `deploy/tmp` 可列）、`XFER rc=0`（35.494 KiB / Transferred 1/1 / `Copied (new)`）、`REMOTE-LSL rc=0` 显示 `36346 2026-11-19 18:18:23 snap-s1tasks-new-20261119181819.txt` ⇒ **原 `rc=1` 判定为瞬态（H3）**；PC 侧复核 `bytes=36346 sha16=0a4a107bfeb61c39 mtime=18:18:23` 与 ECS 侧逐字一致
> - **教训（约束 S2~S7 载荷设计）**：诊断类输出**禁用 `Esc` 的 150 字符截断**，一律走 `EmitRaw` 分块；凡涉及 rclone / 外部命令，一律 `Invoke-Rc` + `EmitRaw` 原样打印 stdout+stderr
> - **门禁⑤（§6.5）表外回归：已用两份快照做配置级全字段 diff（`PRINCIPAL`/`TRIGGERS`/`ACTION`/`SETTINGS`/`XML`，大小写敏感），脚本 `%TEMP%\s1diff-new.ps1`** ⇒ `PARSE s0Tasks=13 s1Tasks=13`、`SET added=0 removed=0`、**9 条表外 `IDENT`（全字段逐字一致，含 `TunnelWatchdog st=Running tg=Time`）**、`OUTTABLE-DIFF-COUNT 1`
>   - 唯一差异 `tra_agent_daemon`：S0 `Ready` → S1 快照 `Running`，**`cfgFieldsChanged=`（空）⇒ 配置面逐字未变**
>   - **只读复核载荷 `s04-s1c-verify.ps1` 坐实为自转，非我方触碰**：`ExitCode: 0`、`S1c-DONE blocked=0`，`INFO trigger=Time enabled=True repetition(int=PT5M dur=)`、`LastRunTime=18:27:27 LastTaskResult=0 NextRunTime=18:32:32 Missed=0`、`action=... -File C:\ops\trae_agent\ta_daemon.ps1`；S1c 时点该任务已回到 `state=Ready` ⇒ **5 分钟周期业务守护，S1 快照恰好抓在运行中**。门禁⑤判为**通过（附证据）**
>   - S1c 同时复核：`INTABLE-DISABLED 3/3`（`PmountUser`/`RclonePMount`/`SubstD` 仍 `Disabled`，无自动复启）、`GUARD TunnelWatchdog st=Running touch=NONE`、`GUARD RcloneZMount st=ABSENT touch=NONE`（R4）
> - ⚠️ **与设计稿不符的实测（新发现，未擅自认定）**：S1c 探针 `MP path=C:\网站架构设计` **`PLAIN entries=1`**（S0 为 `REPARSE entries=174 sig=809864364`），且 **`RCLONEPROC count=0`**（S0 为 pid 4332 活体）⇒ **S1 的 `Stop-ScheduledTask RclonePMount` 连带终止了其子进程 rclone，挂载已自行脱落**。后果：新盒 **S2（杀进程）/ S3（卸挂载）退化为「验证型 no-op」**；`C:\网站架构设计` 现是 PLAIN 且含 1 项（疑为 `.trae-sync` 空壳，同型于旧盒/box3 的 `entries=1 sig=433019503`，**名称待探针坐实**）⇒ **S5 归档改名在新盒同样需要**
> - **§4.3 subst 诚实声明**：`SUBST-SYSTEM-VIEW` 为空属**预期内**（Cloud Assistant 跑 SYSTEM session 0，看不到 Administrator 会话的 subst）。S1 未做 `SubstD` 的 Unregister（严格按 §4.2 S1 书面范围）⇒ **D4「`SubstD` 停用后 Unregister」在 §4.2 未指派子步，待用户指派（建议 S4，与 `subst-d.vbs` 两份副本同批）**。回报口径必须是「配置面已停用，当前登录会话可能有 `D:` 残影」，**不得谎报「已全部清除」**
> - 回收件：`tmp\s04-s1-new-20261119.txt`（首投）、`tmp\s04-s1b-new-20261119.txt`（重试）、`tmp\s04-s1c-new-20261119.txt`（只读复核）、`tmp\s1snap-new-20261119181819\snap-s1tasks-new-20261119181819.txt`

> 🟢 **S1 box3 已完成（2026-11-19 19:01:58），门禁⑤经 D13 裁决判通过**。载荷 `s04-s1-disable.ps1` **未改**（per-box 白名单已含 box3），一次投递即绿。
> - **`ExitCode: 0 / Status: Success`、`S1-DONE blocked=0`**：`TARGETS n=3 :: PmountUser,RclonePMount,SubstD`；逐条 `S1 n=PmountUser pre=Ready dis=ok stop=ok post=Disabled`、`n=RclonePMount pre=Running dis=ok stop=ok post=Disabled`、`n=SubstD pre=Ready dis=ok stop=ok post=Disabled`
> - **GUARD 段（表外只读回读）**：`TunnelWatchdog st=Running touch=NONE`（D3 降级迁移对象，未被停用）、`RcloneZMount st=ABSENT touch=NONE`（R4 排除项，box3 本无此任务）
> - **`POSTROOT count=13`、`OUTTABLE count=10`**（S0 为 11 条根任务 ⇒ +2，见下）；快照 `bytes=36307 sha16=9f97678fd4afc65d`，`XFER rc=0` / `REMOTE-LSL rc=0` 一次成功（**无新盒式瞬态失败**）
> - **只读复核 `s04-s1c-verify.ps1` ⇒ `ExitCode: 0`、`S1c-DONE blocked=0`**（19:03:15）：`INTABLE-DISABLED 3/3`、`POSTROOT count=13`、`RCLONEPROC count=0`（S0 为 pid 9376 活体且被反复重拉 ⇒ **D11 的「Stop 连带杀子进程」在 box3 二次坐实**）、GUARD 两条 `touch=NONE`
> - ⚠️ **与设计稿不符的实测（新发现，D13 未覆盖，S5 前必须请示）**：S1c 探针 `MP path=C:\网站架构设计` **`PLAIN entries=0`**，而 S0 为 `PLAIN entries=1 sig=433019503` 且 `.trae-sync` **sub=1（非空，RK5 保护对象）** ⇒ **该非空目录在 17:36:23~19:03:15 之间消失了**。可能解释：挂载脱落后 WinFsp 目录状态回滚、或有第三方（OneDrive/备份代理）介入、或 S0 探针读数受挂载残影影响。**不擅自认定**，登记为 **D14 待裁决项**，S5 前须先只读取证（含 `C:\ProgramData\ecsmount-archive\` 是否已有产物、卷影/回收站、`$MFT` 时点）再请示
> - **门禁⑤（§6.5）表外回归：配置级全字段 diff（复用 `%TEMP%\s1diff-new.ps1`，显式传 `-S0`/`-S1` 规避编码陷阱）** ⇒ `PARSE s0Tasks=11 s1Tasks=13`、`SET added=2 removed=0`、`OUTTABLE-DIFF-COUNT 3`
>   - 3 条差异**全部是 OneDrive**（`OneDrive Reporting Task-…-500` + 两条新增的 `OneDrive Startup Task-…-{500,1000}`），且**全 `stateSame=True`**、`cfgFieldsChanged=ACTION+XML`：Action 路径 `C:\Program Files (x86)\Microsoft OneDrive\…` → `C:\Program Files\Microsoft OneDrive\…`，`StartBoundary` 被重写
>   - **只读归因取证 `s04-od-evidence.ps1` ⇒ `ExitCode: 0`、`ODEV-DONE blocked=0`（19:07:28），六点决定性铁证**：① `C:\Program Files\Microsoft OneDrive\OneDriveStandaloneUpdater.exe` `bytes=4456808 mtime=2026-11-19 18:20:24 sha16=f99b5df2fca3b261`；② 该目录 `entries=9`，**全部条目 mtime 落在 18:20:23~18:20:24**（含新装版本目录 `D 26.204.1019.0007`）；③ `C:\Program Files (x86)\Microsoft OneDrive` **`upd=ABSENT`**（自更新器已从 x86 路径消失 ⇒ Action 路径变更是升级器所为）；④ `ODPROC count=1`：`pid=11076 name=OneDrive.Sync.Service.exe start=2026-11-19 18:20:29`（**启动时刻紧接 ②**）；⑤ `ODEV count=0`（Application 日志 17:30~19:10 无相关事件，非我方触发）；⑥ `INTABLE` 三条复核仍全 `Disabled`。⇒ **归因成立：OneDrive 自升级器在 S0(17:36)~S1(19:01) 之间完成 23.038 → 26.204 版本自更新并重写了自己的任务定义，与 S1 载荷无因果关系**
>   - **静态核验佐证**：`s04-s1-disable.ps1` 经 Grep 确认**不含** `Set-ScheduledTask` / `Register-ScheduledTask` / `Unregister-ScheduledTask` / `New-ScheduledTask` / `schtasks` / `OneDrive` 任一项 ⇒ **不具备改写表外任务的能力**
>   - 其余表外任务全 `IDENT`：`BaiduPinyinUpdate`、`MicrosoftEdgeUpdateTaskMachineCore{…}`、`MicrosoftEdgeUpdateTaskMachineUA{…}`、`tra_agent_daemon`、`TunnelWatchdog`
>   - **D13 裁决（用户选推荐项）⇒ 判门禁⑤通过**，并把「第三方自更新类任务」列为**门禁⑤已知豁免面**（写入 §6.5 第 1 条）：这类任务只要求 `State` 未被我方改变，配置字段 DIFF 不计为误伤；**其余表外任务仍须全 `IDENT`**
> - 回收件：`tmp\s04-s1-box3-20261119.txt`、`tmp\s04-s1c-box3-20261119.txt`、`tmp\s04-odev-box3-20261119.txt`、`tmp\s1snap-box3-20261119190158\snap-s1tasks-box3-20261119190158.txt`

> 🟢 **S1 旧盒已完成（2026-11-19 19:38:00），门禁⑤干净通过（`GATE5 rc=0`，D13 豁免面未被触发）**。载荷 `s04-s1-disable.ps1` **未改**（per-box 白名单已含 old），一次投递即绿。
> - **`ExitCode: 0 / Status: Success`、`S1-DONE blocked=0`**：`TARGETS n=6 :: EcsMountWatchdog,PmountP,PmountUser,PSubstUser,RclonePMount,RclonePMountE`；逐条 `pre`→`post`：`EcsMountWatchdog Running→Disabled`、`PmountP Disabled→Disabled`、`PmountUser Disabled→Disabled`、`PSubstUser Disabled→Disabled`、`RclonePMount Running→Disabled`、`RclonePMountE Running→Disabled`（全 `dis=ok stop=ok`）
> - **GUARD 段（表外只读回读）**：`TunnelWatchdog st=ABSENT touch=NONE`、`RcloneZMount st=ABSENT touch=NONE` ⇒ **旧盒本无这两条任务**（与新盒/box3 不同，`TunnelWatchdog` 仅存在于后两盒，D3 降级迁移范围不含旧盒）；R4 排除项未被触碰
> - **`POSTROOT count=45`、`OUTTABLE count=39`**（与 S0 逐条一致，无增减）；快照 `bytes=125792 sha16=fb72515417cd3820`，`XFER rc=0` / `REMOTE-LSL rc=0` 一次成功；`OUTBYTES approx=4191`（预算 ~11900，未触发 `POST-CAP-REACHED`）
> - **只读复核 `s04-s1c-verify.ps1` ⇒ `ExitCode: 0`、`S1c-DONE blocked=0`**（19:47:46）：`INTABLE-DISABLED 6/6`、`POSTROOT count=45`、GUARD 两条 `touch=NONE`、`MP path=C:\网站架构设计 PLAIN entries=1`
> - ★**`RCLONEPROC count=1`（S0 为 2）**：唯一存活 `pid=27072 exe=C:\mnt\rclone\rclone.exe`，cl 为 `mount pc:/D:/网站架构设计 E:\网站架构设计 --links --vfs-cache-mode full --vfs-cache-max-size 4G --cache-dir E:\rc-cache-e --volname PC_WebArch_E --dir-cache-time 10s --log-file C:\mnt\r..TR`。**S0 时挂 `W:` 的 pid 26864 已消失** ⇒ 「`Stop-ScheduledTask` 连带终止任务实例子进程树」在**第三盒坐实**。但 **pid 27072 仍存活**（其宿主任务已全部 Disabled ⇒ 疑为 `RclonePMountE` 的**孤儿进程**，Stop 未收干净）⇒ **S2 必须按 D11 ① 探针命中后精确杀这一条**，旧盒 S2 **不退化为 no-op**
> - ⚠️ **`tra_agent_daemon` 复核（同新盒自转型）**：`st=Ready`、`LastRunTime=19:45:01 LastTaskResult=0 NextRunTime=19:50:00 Missed=0`、`trigger=Time enabled=True repetition(int=PT5M dur=P3650D)`、`action=... -File E:\ops\trae_agent\ta_daemon.ps1 -ConfigPath E:\ops\trae_agent\ta_config.json` ⇒ 5 分钟周期业务守护自转，非我方触碰
> - **门禁⑤（§6.5）表外回归：配置级全字段 diff（新建 `%TEMP%\s1diff-old.ps1`，`$InTable` 硬编码 6 条以规避 `-File` 数组绑定陷阱，附 `GATE5 rc=` 退出码门禁）** ⇒ `PARSE s0Tasks=45 s1Tasks=45`、`SET added=0 removed=0`、**`OUTTABLE-IDENT-COUNT 39` / `OUTTABLE-DIFF-COUNT 0`**、`INTABLE-DISABLED 6/6`、**`GATE5 rc=0`**
>   - **39 条表外业务任务全 `IDENT`**（`channels-bot-keepalive-*`×2、`UBTS *`×8、`zx-*`×3、`tra_*`×3、`ta_v36_verify`、`SelfEvoCleanupAgent`、`SessionUnifier`、`RustDeskServer`/`RustDeskHbbsTest`、`PostgreSQL Analyst Agent *`×2、`voice-health-agent`、`zyjiu-certbot-renew`、`CanaryH03Check`、`H08ShadowCheck`、`Embed Service`、`GPU Sentinel`、`OCR Service`、`Omni Gateway`、`VisualSearch`、`MicrosoftEdgeUpdate*`×2、`OneDrive *`×5）⇒ **零表外漂移，严禁误伤清单全数完好**
>   - **旧盒 3 条 OneDrive 类任务全 `IDENT`（与 box3 的 3 条 DIFF 不同）** ⇒ **D13 豁免面在旧盒未被触发，本次判定不依赖 D13**
> - 回收件：`tmp\s04-s1-old-20261119.txt`、`tmp\s04-s1c-old-20261119.txt`（含门禁⑤ diff 全文）、`tmp\s1snap-old-20261119193800\snap-s1tasks-old-20261119193800.txt`

**S2 终止 rclone 进程**：**按 `exe 全路径 + 命令行特征` 精确匹配**（如命令行含 `mount pc:/D:/` 且 exe = `C:\mnt\rclone\rclone.exe`），**绝不按进程名 `rclone.exe` 泛杀**（`RcloneZMount` 的 rclone 同名）。**杀完回读的权威口径依 D15 = D10 的 60 秒复查必须为空**（原字面「杀完立即回读 `Get-Process` 必须为空」在 WinFsp 延迟卸载下会误判，已修正）。

- **D11（S2 执行形态，2026-11-19 用户裁决）= 先探针后兜底精确杀**：S1 载荷**保持不变**（`Disable-ScheduledTask` → `Stop-ScheduledTask`），因为 **S1c 实测证明 `Stop-ScheduledTask RclonePMount` 会连带终止任务实例的子进程 rclone，WinFsp 挂载随之自行脱落**（新盒 `MP path=C:\网站架构设计 PLAIN entries=1`，S0 为 `REPARSE entries=174`；`RCLONEPROC count=0`，S0 为 pid 4332 活体）。故 S2 形态改为：① **先只读探针**（`Win32_Process` 按 `Name='rclone.exe'` + `ExecutablePath` + `CommandLine` 特征匹配，逐条打 pid/exe/cl）；② **仅当探针命中残留**才执行精确杀（`Stop-Process -Id`，逐 pid），命中 0 条则只回报 `RCLONE-MATCH count=0`，不做任何杀动作；③ 杀后（或探针为空后）**回读必须为空**。连带效应：S3 在已做 S1 的盒上同样退化为**验证型**（以 `Probe-Dir` reparse 判据 + `Get-CimInstance Win32_LogicalDisk.FileSystem` 复核挂载是否已脱落），**不得因「无动作可执行」而跳过回报**。

- **D10（复活复查，已授权）**：S2 杀完后**等待 60 秒再复查一次** `Get-Process`（同特征匹配）。理由：box3 实测 rclone 被反复重拉（S0 pid 9376），旧盒 `EcsMountWatchdog`（`repInt=PT1M`）/ `RclonePMountE`（`restartInt=PT1M`）也可能在 S1 生效前抢拉。60 秒 ≥ 一个 `PT1M` 重拉周期 ⇒ 复查仍为空才算 S2 真绿；若复活 ⇒ 记 `BLOCKER kind=RESPAWN` 并回报，**不擅自扩大杀进程范围**。

- **D15（S2 权威门禁口径，2026-11-19 旧盒实测后用户授权我方自决）= D10 的 60 秒复查为唯一权威判据**。PHASE3「杀完立即回读」**允许因 WinFsp 延迟卸载而非空**：持有 WinFsp 挂载点的 rclone 进程被 `Stop-Process -Force` 后，`TerminateProcess` 须等卸载完成进程才真正消失 ⇒ 短窗内 `Get-Process` 仍可见**同一 pid**（非新 pid，故不是复活）。§4.2-S2 字面已据此修正。不追加额外 WinFsp 取证（该证据本就是 **S3** 的核查内容：reparse 判据 + `Win32_LogicalDisk.FileSystem`）；不改用其他终止手段。`KILL rc=STILL-ALIVE` / `REREAD-MATCH-NOT-EMPTY` 两个 BLOCKED 属**已知延迟窗口告警**，不构成不绿，但**必须回报**。

> 🟢 **S2 三盒全部完成（2026-11-19）**。载荷 `tmp\s04-s2-kill.ps1` **三盒共用一份、全程未改**（D11 三段 + D10 复查；R4 排除标记 `C:\mnt\ecs`/`ECS_Eshare`/`zmount`；匹配规则 `ExecutablePath -ieq 'C:\mnt\rclone\rclone.exe'` **AND** cl 含 `mount pc:/D:/` **AND** 不含任何 R4 标记）。三盒 R4 排除面**零命中**。
> - **新盒**（`ExitCode: 0`、`S2-DONE blocked=0`）：`PHASE1 RC-ALL count=0` ⇒ `PHASE2 KILL skipped`（**未执行任何 `Stop-Process`**）、`PHASE3 count=0`、`RECHECK count=0`；`OUTBYTES approx=513`
> - **box3**（`ExitCode: 0`、`S2-DONE blocked=0`）：同上四阶段全 `count=0`，`OUTBYTES approx=514` ⇒ **顺带坐实 S0 时点的「rclone 被反复重拉」（pid 9376）已停止**，宿主任务 `PmountUser`/`RclonePMount`/`SubstD` Disabled 后不再拉起
> - **旧盒 run1**（`ExitCode: 4`、`blocked=2`，20:14:31）：`PHASE1 RC-ALL count=1`，唯一 rclone.exe = **`pid=27072 tag=MATCH`**（cl len=257，挂 `E:\网站架构设计`，`--volname PC_WebArch_E`，即 S1c 坐实的 `RclonePMountE` 孤儿）；`Stop-Process -Id 27072 -Force` **未抛错**，但 +400ms 探测 `rc=STILL-ALIVE`、`PHASE3 RC-ALL count=1`（**同一 pid 27072**）；`RECHECK RC-ALL count=0` ⇒ BLOCKED = `KILL-STILL-ALIVE-27072` + `REREAD-MATCH-NOT-EMPTY-1`，**按 D15 属已知延迟窗口告警**
> - **旧盒 run2（幂等复投同一载荷，未改一行）**（`ExitCode: 0`、`S2-DONE blocked=0`，20:17:12）：三阶段 `RC-ALL count=0`，`OUTBYTES approx=1240`
> - **无复活时间线（已坐实）**：20:14:31 下发杀 → +400ms 仍活 → PHASE3 仍 `count=1` → 20:15:31 首轮 D10 复查 `count=0`（首次观测到消失）→ 20:17:12 二轮 PHASE1 `count=0` → 20:18:12 二轮 D10 复查 `count=0` ⇒ 累计约 **3 分 41 秒无 RESPAWN**
> - 分区预算 `HDR400+PROBE4200+KILL1600+REREAD1400+RECHECK1800+TAIL700 ≈ 10100B` < 18432B，实测**无一分区触顶**
> - 回收件：`tmp\s04-s2-{new,box3}-20261119.txt`、`tmp\s04-s2-old-20261119-run{1,2}.txt`

**S3 卸载挂载点**：`rclone rc` 不可用时用 WinFsp 卸载手段（`launchctl` 语义在 Windows 下为 `net use /delete` 不适用，实际以 `Get-Volume`/reparse 探针为准）。**卸载后必须验证**：旧盒 `MP-W` → `ABSENT`，`MP-E`（`E:\网站架构设计`）→ **`ABSENT` 或 `PLAIN` 空壳**（原字面仅写 `PLAIN`，依 **D16** 修正：WinFsp 卸载会把挂载点目录一并移除，`ABSENT` 是比 `PLAIN` 空壳更彻底的正常终态；**仅 `REPARSE`（仍挂载）或 `PLAIN` 非空才判红，非空不删**）。

- **D16（S3 挂载点验收口径，2026-11-19 旧盒实测后用户裁决「判绿，ABSENT 优于 PLAIN」）**：卸载后挂载点的合格终态 = **`ABSENT`** 或 **`PLAIN` 且 `entries=0`**，两者等价合格；`ABSENT` 不记 BLOCKED、不补做取证。举证面仍是 **D15 承诺的三件套**（卷表层无 FUSE 卷 / reparse 判据非 `REPARSE` / 进程层 `MATCHED count=0`）。连带影响：**S5 在旧盒只对 `C:\网站架构设计` 一处做归档改名**，`E:\网站架构设计` 已 `ABSENT` ⇒ 无归档对象。

> 🟢 **S3 三盒全部完成（2026-11-19）**。载荷 `tmp\s04-s3-umount-verify.ps1` **三盒共用一份、全程未改**（纯只读：零写操作、零卸载动作、不写文件、不推送；Grep `[^\x00-\x7F]` 无命中；Grep 写操作关键字仅命中注释/常量/WMI 名称过滤/`subst.exe` 无参列举）。依 **D11 连带条款**，S3 在已做 S1+S2 的三盒上均为**验证型但未跳过回报**。分区预算 `HDR500+VOL1900+MP2600+PROC2200+WINFSP1600+SUBST500+TAIL700 ≈ 11000B` < 18432B，三盒**无一分区触顶**。
>
> **D15 承诺的 WinFsp 卸载证据三件套 — 三盒全部到手**：
>
> | 证据 | 旧盒（20:57:22） | 新盒（20:49:51） | box3（20:51:38） |
> |---|---|---|---|
> | ① 卷表层 | `VOLS count=3`，三卷 `fs=NTFS`（C: / D:`botdata` / E:`新加卷`），`FUSE-NONR4 count=0`；★ **`W:` 卷整体消失**（S0 时点为 `fs=FUSE-rclone volname=PC_WebArch`） | `VOLS count=1`，唯一卷 `C: fs=NTFS bytes=85792387072`，`FUSE-NONR4 count=0` | `VOLS count=1`，唯一卷 `C: fs=NTFS bytes=85792387072`，`FUSE-NONR4 count=0` |
> | ② reparse 判据 | `W:\`=`ABSENT`；`E:\网站架构设计`=`ABSENT`（**依 D16 合格**）；`C:\网站架构设计`=`PLAIN attrs=Directory` | `C:\网站架构设计`=`PLAIN entries=1 sig=433019503 attrs=Directory` | `C:\网站架构设计`=`PLAIN entries=1 sig=433019503 attrs=Directory` |
> | ③ 进程层 | `RCLONE-ALL count=0` ⇒ `MATCHED count=0 pids=`；`MP-CMDLINE-HOLDERS count=0` | `RCLONE-ALL count=1` 但 **`tag=OTHER`**（见下）⇒ `MATCHED count=0 pids=`；`MP-CMDLINE-HOLDERS count=0` | **`RCLONE-ALL count=0`**（全机零 rclone）⇒ `MATCHED count=0`；`MP-CMDLINE-HOLDERS count=0` |
>
> - 三盒 `ExitCode: 0`、`S3-DONE blocked=0`；`OUTBYTES approx` = 旧盒 3544 / 新盒 1701 / box3 1097
> - 三盒 `WinFsp.Launcher st=Running start=Automatic`（**未动**）、`WinFsp st=ABSENT`、`WINFSP-PROC count=1` 仅 `launcher-x64.exe`（常驻启动器，非挂载实例）⇒ 无挂载残留
> - **连接预算收益（旧盒，坐实 S2 成果）**：`LOOP-EST total=58`，其中 **2222 端口回环 0 条**。对比 §2.3 第 1 步时点 pid 26864(`W:`) 独占 7 条 + pid 27072(`E:\网站架构设计`) 独占 16 条 = **23 条**，S0 时点旧盒回环合计 **114 条** ⇒ 挂载系统对 PC sshd 会话预算的占用已**清零**。现存 58 条全归属业务进程（python→6379 22 条、redis-server 自环 22 条、python 其他 12 条、AliYunDun 2 条；自洽核验 22+22+12+2=58=`LOOP-EST total=58`）
> - **box3 顺带坐实**：`LOOP-EST total=2` 全为 AliYunDun，**2224 端口零回环**（S0 时点 box3 = 4 条回环、rclone 占 2 条）⇒ S0 记录的「rclone 被反复重拉」（pid 9376）循环已随 S1 停用宿主任务而终止
> - **旧盒 `D:`（`botdata` 业务卷）仅做 `Probe-Dir` 只读探测**，8 个业务子目录（`channels-bot` sub=215、`ubts` sub=69 等）完好，**未做任何写操作**
> - **S6 现状取证（旧盒）**：`C:\mnt\pcweb` = `PLAIN entries=1`，唯一子项 `.trae-sync`（**sub=0 空**）⇒ S6 中 `pcweb\` 属「归档后删除」项，实测其内无任何业务数据，归档体积极小
> - **新增观测（未处置，仅记录）**：新盒存在一个 `tag=OTHER` 的 **rclone `lsjson` 只读递归列举**进程（`pid=5096`，start 20:47:10，exe=`C:\mnt\rclone\rclone.exe`，cl len=346，`lsjson pc:/D:/网站架构设计 --recursive --files-only ... --filter "- .trae-sync/"`，占 2223 回环 2 条）。定性：① **不匹配 S2 杀进程规则**（正确未杀 ⇒ 精确匹配面未被扩大）；② 不是挂载、不持有挂载点、不影响 S3 门禁；③ §2.2 只记录新盒的 mount 进程，**未记录此类 `lsjson` 扫描消费方** ⇒ 属新增观测。**处置：不杀、不查、不改（§1.3 铁律 3）**，仅记录供 S4~S6 参考（S6 保留清单已含 `rclone\`，无冲突）
> - **★ D14 关键新证据（box3，仍待裁决）**：三时点对比 —— 17:36:23 S0 `PLAIN entries=1 sig=433019503`、`.trae-sync` **sub=1 非空** → 19:03:15 S1c **`PLAIN entries=0`（目录本身整体消失）** → 20:51:38 S3 `PLAIN entries=1 sig=433019503`、`.trae-sync` **sub=0（目录回来了但为空）**。可确证：`sig=433019503` 三处一致且与新盒一致 ⇒ 该名集签名就是 `{.trae-sync}`；消失的是**目录及其内 1 个子项**，目录壳随后被**重新创建为空**，**内容未回来**；「会被自动重建为空」指向存在某个按需创建 `.trae-sync` 的代理/工具，但只读载荷**未取证创建者与创建时间，不擅自归因**
> - 回收件：`tmp\s04-s3-{old,new,box3}-20261119.txt`

**S4 删 StartUp 项 + `SubstD` Unregister**：删除 4.1 表内 vbs。新盒/box3 的 `C:\mnt\subst-d.vbs` 副本虽不属 StartUp，但同属 subst 入口，**在本步一并删除**（不留到 S6，避免中间态下 StartUp 已删而副本仍在造成误判）。

- **D12（D4 落点指派，2026-11-19 用户裁决）= `SubstD` 的 `Unregister-ScheduledTask` 并入 S4**，与两份 `subst-d.vbs` 同批执行 ⇒ 入口与任务同时消失，不留「任务已 Unregister 但 vbs 仍在」或反向的中间态。**范围仅限新盒/box3**（旧盒无 `SubstD`，其 `D:` 是真实 `botdata` NTFS 80G 业务卷，严禁触碰）。Unregister 后必须回读 `Get-ScheduledTask -TaskName SubstD` 抛 `not found`（记为 `UNREG-VERIFY ABSENT`），且**不得连带 Unregister 任何表外任务**。
- 删后回读 StartUp 目录 count 必须减 1，**按第 3 步实测基线**：旧盒 **2→1**、新盒 **2→1**、box3 **1→0**（旧盒/新盒剩 `RustDesk Tray.lnk`；box3 清空）
- ⚠️ 原稿写「旧盒 3→2，剩 `desktop.ini` + `RustDesk Tray.lnk`」**与实测不符**（探针 `STARTUP-ALL` 未把 `desktop.ini` 计入，旧盒实测 `count=2`）⇒ **以实测值为准**，验收按上条数字卡

**S5 `.trae-sync` 阻塞目录处理**
- 旧盒：`C:\网站架构设计` 为 `PLAIN entries=1 sig=433019503`，`.trae-sync` sub=0（空壳）
- box3：`.trae-sync` ~~**sub=1，非空 ⇒ 必须保留数据**~~ **S5 实测修正（v1.9）**：box3 `.trae-sync` 实为 **sub=0 空壳**（created/written=`2026-11-19 20:11:33`，即 D14 取证的重建时刻）；原稿「sub=1 非空」为第 1 步时点值，已过期。**三盒实测全部 `sub=0`**，`INV-PRE total=1`、`INVDIFF count=0`；因处理方式是同卷 rename（不删除任何数据），无论 sub 为 0 或 1 均零丢失 ⇒ 与该差异无冲突，按 **D14 裁决不阻断**，回报一律按实测值记录
- 处理方式：**同卷原子改名归档**，`Move-Item 'C:\网站架构设计' 'C:\ProgramData\ecsmount-archive\mountpoint-<box>-<ts>'`（同卷 rename，不走复制，避免大目录耗时与半途中断）。**不删除**，保留可回退。
- 归档后 `C:\网站架构设计` 必须为 `ABSENT`，才满足 WinFsp 目录挂载「absent-or-empty」前提。

**S6 `C:\mnt` 清理**（旧盒 `MNTALL count=42` = 4 目录 + 38 文件，第 3 步 `s03b` 逐项实测核对通过）— **〔S6a 已于 2026-11-20 三盒全部完成（`ExitCode: 0`、`blocked=0`）；S6b `tunnel_watchdog` 处置亦已完成（new/box3 各 P1/P2/P3，new-P2 判红件由 P3 复核闭合，old 盒 PRE 坐实空动作），明细见 §7.1「S6a 完成段」「S6b/S7 完成段」〕**
- **保留（原地不动）**：`rclone\`（含 `rclone.exe` v1.76.0 / 85647872B / sha16 `acd80683e23151e9`）、`ecs2pc_key`(399B `63d44fb05da9bd39`)、`ecs2pc_key.pub`(92B `c04d9d83e3f68c51`)
  - 理由：rclone.conf 的 `key_file` 指向现位置，移动密钥 = 改 conf = 新增风险，收益仅「目录整洁」，不成比例。
  - **D8（新增保留项）**：box3 `rclone.conf` 唯一显式配置了 `known_hosts_file` ⇒ 其指向的 `known_hosts` 文件**加入保留清单、原地保留、绝不删改**（删除会使 host-key 校验重新交互确认或失败，属安全底线范围）。S6 执行前必须先解析 box3 conf 取到该文件真实路径并回读确认存在，再据实卡验收。
  - **D7（备份文件处置）**：新盒 4 份 sshd/密钥备份 + box3 2 份 `conf.bak` ⇒ **归档到 PC 后保留原地**（只复制、不删除）。理由：这些是 sshd 与密钥的**唯一可回退副本**，删除后 §8 回滚路径断裂；体积可忽略，「原地保留」不增加任何运行期风险。
- **归档后删除（38 项，仅旧盒；D18 实测修正 39→38）**：其中 **34 项 `ARCH-DEL-D5`** 归档后删 + **4 项 `HOLD-S6a`** 依 **D20c** 移出本批（见下条）：`pmount.ps1`(9076B) / `pmount-e.ps1`(6140B) / `ecs_watchdog.ps1`(8532B) / `psubst.ps1`(1530B) / `zombie_sweep.ps1`(2290B) / `fix_pgpass.ps1`(163B，hits=0 孤儿) / `rclone-pc.log`(**2,505,118B，无滚动**) / `rclone-e.log`(18968B) / `rclone-w.log`(371B) / `pmount.log`(**92210B**，`s03b` 实测；原稿 91990 已过期) / `ecs_watchdog.log`(26889B) / `pmount-e.log`(8653B) / `zombie_sweep.log`(4228B) / `psubst.log`(556B) / 各 `.bak-*`×8 / `rc-test*.log`×4 / `pcweb.path`(25B) / `pcweb\` / `mp-test\` / 各 `.lock`(0B)**×4**（**D18**：S6-PRE 实测 `LOCK count=4`，原稿 `×5` 已过期）
  - **D18 计数闭合**：S6-PRE `TALLY tag=ARCH-DEL-D5 count=38` = 34 项本批删除 + 4 项 `HOLD-S6a`；`clsTableEntries=42` = 4 目录（`rclone\`/`pcweb\`/`mp-test\`/`rc-cache\`）+ 38 文件
  - **D20c `HOLD-S6a`（旧盒专属，四项移出 S6a，不在本批删除）**：`zombie_sweep.ps1`(2290B sha16 `16a26ec2ab402a37`) / `zombie_sweep.ps1.bak-20261118074500` / `zombie_sweep.log`(7078B@2026-11-20 02:54:04，仍在增长) / `zombie_sweep.lock`(0B，`readable=False` 被独占)。**必要性已由 D20b 完全证实**：常驻进程 `pid=15504` 存活，`Add-Content` 会不断重建 `.log`，且 log>64KB 时脚本内 `Set-Content` 清空 ⇒ 若按原口径删这四件，S6a 验收必见「已删项复活」，属假红。四件由 **D21（待裁决）** 单独处置，S6a 验收口径改为「剩余项 = KEEP×3 + HOLD×4」
  - ⚠️ 本条 `.bak-*`×8 是**旧盒** `C:\mnt` 内的产物，与 **D7 保护的新盒 4 份 sshd/密钥备份 + box3 2 份 `conf.bak` 不是同一批**；D7 项**只归档不删**，不得套用本条。
- **直接删除不归档（可重建）**：`rc-cache\`、`E:\rc-cache-e\`
  - **前置条件**：必须先确认 S2 已终止全部 rclone 进程，否则 VFS 缓存文件被占用删不掉，产生半删除状态。
- 大日志（2.5MB）只归档**尾部 200KB**，全文留在盒上原地压缩或直接归档，避免 Cloud Assistant Output 24576B 上限被击穿。
- ⚠️ `C:\mnt\rclone-mount.log`(626B) 是**旧盒 ECS 侧文件**，与 R4 排除的 **PC 侧** `%TEMP%\rclone-mount.log` **不是同一物** ⇒ 属本步归档删除范围，不受 R4 保护。
- **S6a 实测闭合（2026-11-20，三盒七类标签 TALLY 全 `match=True`，零 `UNCLASSIFIED` / `MISSING-WL` / `DRIFT`）**：

| 盒 | `AD` | `AO` | `DN` | `K5` | `K8` | `SW` | `HS` | archived | deleted | remain | pushOk |
|---|---|---|---|---|---|---|---|---|---|---|---|
| old | 34 | 0 | 1 | 3 | 0 | 0 | 4 | 34 | 36（34 AD + 1 DN + extra `E:\rc-cache-e`） | 7 | True |
| new | 6 | 4 | 1 | 3 | 0 | 3 | 0 | 10 | 7 | 10 | True |
| box3 | 7 | 2 | 1 | 3 | 1 | 3 | 0 | 9 | 8 | 9 | True |

  - **G1 已升级为 D22 版**（4 轮采样 + `FUSE-VOL count=0` + CommandLine 语义判定）；三盒 `LOCAL-HOLDER count=0`、`FUSE-VOL count=0`、`CFREE` 均远超 524288000 下限。**本条「前置条件」已由 G1 兑现**。
  - **D8 兑现**（box3）：`D8-CONF known_hosts_file=[C:\mnt\known_hosts]` + `D8-KH exists=True sha16=b009cb50698bc58b expect=b009cb50698bc58b`，前后一致、原地保留。
  - **D7 兑现**（new 4 份 + box3 2 份）：只复制不删，`POST-ENT count == expect` 且 `POST-NAMEDIFF count=0`。
  - **D18 兑现**（old）：`LOCK count=4` 口径成立，`.lock` 三件已随 AD 归档删除，第四件 `zombie_sweep.lock` 属 `HS` 未动。
  - **D20c 兑现**（old）：`HOLD-S6a` 四件零触碰，remain=7 = KEEP×3 + HOLD×4，与设计稿逐字一致。
  - ⚠️ **口径缺陷提示（不得复用）**：S6a 载荷 L410-411 复用了 S5 的 `ROOTNOW ... expect-D17=` 字样但**换了统计对象**（S5 = 根计划任务数，S6a = `C:\` 根文件条目数）⇒ 三盒 `drift≠0` 无意义，属载荷标签接线缺陷，**不改 D17 基线、不阻塞验收**；根任务数权威核验在 S5 已 `match=True`，S6a 侧另有 `TBL` 全 Disabled + `GUARD ok=True` 独立佐证。**S6b/S7 载荷不得再以该字样承载目录计数**。
  - ⚠️ **`ARCH-POST sig` bytes 可比 P1 `archBytes` 大**（仅 old，+8）：L219 `archBytes` 只累加 `$flen >= 0` 的文件，DIR 项（`mp-test`/`pcweb`）不计；L407 `ARCH-POST` 用 `Dir-Sig` 递归统计含目录条目本身。new/box3 无 DIR 类 AD 项 ⇒ 两者逐字相等，交叉验证成立。

- **S6b 实测闭合（2026-11-20，new/box3 各 P1/P2/P3 三段，载荷 `tmp\s04-s6b-migrate.ps1` 36995B/514 行；old 盒仅 PRE 取证、无迁移投递）**：
  - **PRE 取证**（`tmp\s04-s6bpre-{new,box3,old}-20261120.txt`，三盒 `blocked=0`）：new ts=13:57:00（TW-PS1 3494B `cf407b999c4e75f5`、TW-LOG 8945B `0a1e9aff06428f85`、lock 0B 独占、`$port=2223`、任务 XML 40 行 L37 旧路径、`lastResult=2147946720` PRE 时点即存在、`ECSDIR ABSENT`、`ARCHROOT dirs=3`、`MNT=10`、`TASKROOT=12`）；box3 ts=13:58:33（TW-PS1 `2b76c630c4c7aa78`、TW-LOG 8707B `4d1f48b8cee80226`、`$port=2224`、`MNT=9` 含 `known_hosts` 846B `b009cb50698bc58b` + `conf.bak`×2 159B `14f7f2ef0aff7c4d`、`TASKROOT=12`）；**old ts=14:00:14：TW 三件 + `TunnelWatchdog` 任务全 `ABSENT`**（`TW-TASK-NOTE` 引本稿 L333「old box has no TunnelWatchdog by design」，D3 范围排除旧盒 ⇒ 空动作坐实），`MNT=7 match=True`（KEEP×3 + `HOLD-S6a`×4，`zombie_sweep.log` 时点 9586B `5dbd0c6713d6e0f7` 仍在增长）、G1 四轮全 0/0、`TASKROOT=45 match=True`。
  - **P1 建新**（D3 降级 + §5.1 唯一显式例外兑现）：`ECSDIR created`，`BUILT/WROTE` 75 行/3107B 新 `tunnel_watchdog.ps1` 落 `C:\ProgramData\ecsmount\`（new sha256=`2a8897c139579cbd1ecf8ceba00b294bddb3c12c352e7bb1801b2e7ae61228bf`、box3=`28592b909ec968b576f93cebefde75490b8cbec222d42aaef2c76a771f6c6f5e`），`ANCHORS 15/0`；new 侧 `NEW-H4 level2 removed`（D3/D23）；`TASK-UNTOUCHED argHasOld=True`（P1 不改任务）。
  - **P2 切换**：`CENSUS` 记录旧 watchdog pid（new=11204 / box3=8872）→ `STOP` 一次（D24）→ 任务 XML 改指新路径，`XML-DIFF` 仅 L37 一行（40→40 行，`nonArg=0`）→ `PROOF#1~#20` 轮询新路径产出。
  - **⚠️ new-P2 判红件（诚实登记，已闭合）**：`ExitCode: 4 blocked=1`，唯一红件 `NEW-PATH-PROOF-FAILED` —— needle 端口占位为空（实测 needle=`tunnel watchdog started (port )`），属**载荷证明串装配缺陷**，非新脚本未产出；P3 `REV-P3 newPs1ShaMatch=True newLogBytes=88 startedLine=True newLockReadable=False twNewPath=1(pid=1328)` 复核闭合。box3-P2 `PROOF#1` 一次通过（`startedLine=True newLogBytes=88`、needle port 2224、`lastResult=267009` 运行中、pid=8588）。
  - **P3 归档+推送+删旧**：盒内归档 `tw-s6b-new-20261120160935` / `tw-s6b-box3-20261120161237`（ps1/log/lock 三件 `ARC-COPY` 全 match），manifest 推送 PC（new 452B/6 行 `c5d2850ab16daecb` → `tmp\s6b-new-20261120160935\manifest.txt`；box3 453B/6 行 `9a8f03740f0bb932` → `tmp\s6b-box3-20261120161237\manifest.txt`；**PC 目录无 `tw-` 前缀**），`PUSH rc=0 pushOk=True`、`REMOTE-LSL rc=0`；`DELSUM 3/0` 删旧三件，`REM-MATCH 0/0`、旧三件 `ABSENT`。
  - **终态**：`MNT-POST` **new=7 / box3=6** 均 `match=True`（new = backup-pcshare_authorized_keys×1 + backup-sshd_config×3 + ecs2pc_key + pub + rclone\；box3 = ecs2pc_key + pub + known_hosts + rclone\ + conf.bak×2），`ARCHROOT dirs=4`（3+1），`TASKROOT` 12/12 `drift=0`；old 盒 `MNT=7`、`TASKROOT=45` 与 D17 逐一相符。box3-P3 G1 `distinctRclone=1(pid=7016)` 为 TRANSIENT lsjson，按 D22 不判红。

**新盒 / box3 的 `C:\mnt` 差异（第 3 步实测，D3/D4 落点）**

| 盒 | `MNTSCAN scripts` | 处置 |
|---|---|---|
| 新盒 | **3**：`pmount.ps1`(2606B/47 行/hits=1)、`subst-d.vbs`(715B)、`tunnel_watchdog.ps1`(3494B/hits=0) | `pmount.ps1` 归档后删；`subst-d.vbs` **D4 归档后删**；`tunnel_watchdog.ps1` **D3 不删** —— 降级后迁至 `C:\ProgramData\ecsmount\`（见 §4.1 改造说明） |
| box3 | **5**：上述 3 项 + `box3_all_in_one.ps1`(16249B/350 行/hits=1，ln303 `$remoteRoot = 'pc:/D:/' + $CN`) + `box3_step35_authorize_pcshare.ps1`(10551B/233 行/hits=0) | 同新盒；两个 `box3_*` 一次性建盒脚本归档后删 |

> box3 的 `hits=1` 命中的是关键词 `D-fs`（`pc:/D:/`），指向**远端 PC 侧真实 D 盘**，不是本机 subst `D:` ⇒ **不受 D4 影响**；两脚本也无任何计划任务引用（box3 `TASKHIT-COUNT total=1`，唯一命中是 `SubstD` 自身），故 §5.0 fail-closed 判据未触发。

**S7 PC 侧拆除**
- 停并删 `EcsTunnel` / `EcsTunnel2` / `EcsTunnel3` 三条任务 + 对应 `C:\Users\ccvcc\ecs-tunnel{,2,3}\tunnel{,2,3}.vbs`
- 归档 `%TEMP%` 隧道日志（`tunnel-run` 994 行 / `tunnel3-run` 1657 行 guard-exit 证据）
- **PC 侧 `C:\mnt` 目录不得删除**：与 ECS 侧同名但承载 R4 排除项（`zmount.ps1` / `zmount.vbs` / 挂载点 `ecs`）
- **不动 `C:\ProgramData\ssh\sshd_config`**（R3）

- **S7 实测闭合（2026-11-20，PC 侧四段 P1→P2→P2b→P3，回收件 `tmp\s04-s7pc-{p1,p2,p2b,p3}-20261120.txt` + 归档 `tmp\s7arch-20261120171233\`）**：
  - **P1 只读归档**（ts=20261120171233，`blocked=1` 唯一红件 `STARTUP-DRIFT count=2`，由 **D32** 双口径化解：`desktop.ini` 174B `cdb11958506a5ba5` 属系统隐藏文件，排除且永不触碰）：`ARCHIVE files=24 totalBytes=755730`，manifest 1687B/25 行 `e2187659b48e6411`；SSH-CENSUS 5 件 —— 43368(ppid=768)/25120(ppid=23204) `cmdLen=0 estab22=0` ⇒ `NOTOUCH-LEGACY`（D28）；36872(ppid=24540) `cmdLen=0 estab22=1 remote=39.107.43.149:22` ⇒ `TUNNEL-2222-BYD30`（D30）；21952 `cmdLen=298` ⇒ TUNNEL-2223（remote=8.141.4.200:22）；33076 `cmdLen=300 estab22=3` ⇒ TUNNEL-2224（remote=8.141.114.98:22）。HOST-KILLPLAN 仅 T2:37672 / T3:31988；`wscript=0`；rclone=1(pid=41156) R4 不动。三任务 Ready（ACT `wscript.exe`+`*.vbs`；EcsTunnel/3 lastRun=17:12:12 lastResult=0，EcsTunnel2 lastRun=2026-11-17 07:03:03 nextRun=NULL），XML 1327B `5975aaebdbacb6ce` / 1491B `224afa3bf466d367` / 1285B `0b27f64c8e5e32c9`；`TASKROOT=28`（D32 根路径口径）；三目录 `entriesRecurse` 11/2/2，14 件逐件 archived `verify=OK`；TEMP 6 件全 OK（tunnel-run 172169B `49bfc1d62e2e3cc9`、tunnel-err 285878B `76bb7014c8448475`、tunnel2-run 1989B `e29f7f765ea25567`、tunnel2-err 17420B `0fe6d30d2b987fc6`、tunnel3-run 217606B `631011140580f2d5`、tunnel3-err 34938B `0a58e1cc5fd76c20`）；`PCMNT=8`（ecs DIR + 4 份 backup + zmount.ps1 1156B `a57fb24f3bee05e6` + zmount.ps1.bak-20261115 同 sha + zmount.vbs 121B `4d3857ad16dcb7cd`）；SSHD-CONFIG 2297B `99f373a06dfa706f`（R3）；StartUp files=2（desktop.ini + mount-ecs-z.bat 22B `76cac315ad3059c3`）。
  - **P2 非提权（权限边界红件，诚实登记）**：ts=20261120173658→DONE 173822 **`blocked=8`** —— `EcsTunnel` stop=OK 但 **unregister=ERR 拒绝访问** verify=PRESENT ⇒ `UNREG-FAILED`/`UNREG-ERR`；EcsTunnel2/3 注销 OK ABSENT；`ROOT-POST=26`≠25 ⇒ `ROOT-COUNT-DRIFT`；`TASKSCAN total=190 tunnelHits=1` ⇒ `TASK-RESID`；**ssh 36872 击杀 Access is denied** ⇒ `SSH-KILL-ERR`；HOST-KILL 37672/31988 OK（D31 CommandLine re-verified）、SSH-KILL 21952/33076 OK（killed=2 spared=2）；60s 复查 `EcsTunnel Ready` ⇒ `RESPAWN tasks=1`、36872 仍在 ⇒ `RESPAWN tunnelSsh=1`、`ROOT-COUNT-DRIFT-POST`。**八红件全部归因非提权权限边界**（`cmdLen=0` 是权限可见性问题，非进程不存在）。⚠️ DONE 汇总行 `tasksUnregistered=3` 是载荷汇总口径，**逐行证据 EcsTunnel 在 P2 注销失败（P2b 才完成），以逐行为准**。`filesDeleted=0`。
  - **P2b 提权补齐**：ts=20261120175427→DONE 175542 **`blocked=0`**（`GATE-0 elevated=True`）：`UNREG EcsTunnel`（principal=ccvcc/Interactive/Highest）stop=OK unregister=OK verify=ABSENT；HOST-KILL 24540 OK（D31 re-verified，`tunnel_svc.ps1`），tunnel2/3 宿主 NOT-RUNNING；提权后 CommandLine 可见 —— **43368 cmdLen=251 / 25120 cmdLen=202，均不含 fwd 且 estab22=0 ⇒ SPARE（D28 坐实）**；**36872 ppid=24540(GONE) cmdLen=301 estab22=1 remote=39.107.43.149:22 ⇒ TUNNEL-2222，kill OK（D30 坐实）**；60s 复查三任务 ABSENT、`SSH-NOW count=2 tunnelClassified=0`、`HOST-NOW=0`、`wscript=0`、三端口 localConns=0；`TASKSCAN total=267 tunnelHits=0`（**提权口径**；行内 `expect 189/0` 为非提权期望，按 D32 双口径不可混比）、`ROOT-NOW=38 expect=38`（`WARN ROOT-PRE-UNEXPECTED got=39 want=26`：第三方任务可能自注册，cf D17，非阻断，post 按 pre−1 核验）；D29 三份 backup 原地 sha16 逐件列出；`SRC-STATIC 14/14`（P2b 不删任何文件）。
  - **P3 非提权删除+终验**：ts=20261120182809 **`blocked=0 deletedFiles=14 deletedDirs=4`**：GATE-A manifest 逐字一致 + `archCopiesVerified=20 bad=0` + xml 3/3；GATE-B 三任务 ABSENT、`TASKSCAN(nonElev) 189/0 ROOT=25`、leftoverSshPids=43368,25120；GATE-C 三目录 14 件 sha16 全 MATCH（files 10/10、2/2、2/2）；**6 件 TEMP 日志 GATE-C 时点已 ABSENT（already gone，非本载荷所删）**，`extraTunnelFiles=0 logPlanCount=0` ⇒ `planDirs=3/3 planLogs=0/6`，只删目录不删日志；DEL 14 文件 + 4 目录（含 `disabled-startup`）全 ok=True，POST 三目录 ABSENT、`dirFilesRemaining=0`、`TEMP tunnelPrefixedFiles=0`。**红线全守**：`PCMNT=8` 原地（D29 三份 backup + zmount 件 + ecs DIR，R4）、StartUp `nonHiddenFiles=1`（仅 mount-ecs-z.bat，D32）、`desktop.ini st=PRESENT` 永不触碰、sshd_config `99f373a06dfa706f`（R3）、HKCU/HKLM Run `tunnelHits=0`、`RCLONE-ALIVE=1`（R4）、`SSH-NOW count=2 pids=43368,25120`（D28 遗留不动）、三端口 localConns=0；归档目录 kept=`tmp\s7arch-20261120171233` files=24。

### 4.3 subst 会话面诚实声明

`subst` 是 **per-logon-session** 的：Cloud Assistant 以 SYSTEM/session 0 运行，看不到 Administrator 会话的 subst 映射。因此：
- 删除 `subst-d.vbs` / `subst-p.vbs` + 停用 `SubstD`/`PSubstUser` = **配置面已清除**（可验证：文件不存在、任务 Disabled）
- 当前已登录会话里可能仍有 `D:`/`P:` 盘符残影，**待注销/重启自动消失**
- **回报时必须写明这一层，不得谎报「已全部清除」**（fail-closed：会话面无法验证 ⇒ 不判绿）

### 4.4 拆除完成的验收（每盒）

| 项 | 期望 |
|---|---|
| 4.1 表内任务 State | 全 `Disabled`（或已 Unregister） |
| 4.1 表外任务 | **逐条与 S0 快照比对，状态完全不变**（旧盒 39 条） |
| `Get-Process rclone`（排除 RcloneZMount 特征） | 空 |
| 旧盒 `W:` | `ABSENT` |
| 旧盒 `E:\网站架构设计` | **依 D16：`ABSENT` 或 `PLAIN` 空壳（`entries=0`）两者等价合格**；仅 `REPARSE`（仍挂载）或 `PLAIN` 非空才判红，**非空 ⇒ BLOCKER，不删**（`ABSENT` 不记 BLOCKED、不补取证） |
| **S3 卸载证据三件套（D15 承诺）** | ① 卷表层 `Win32_LogicalDisk` **无 `FUSE-rclone` 卷**（旧盒 `W:` 卷整体消失、`FUSE-NONR4 count=0`）；② reparse 判据**非 `REPARSE`**；③ 进程层按 S2 精确规则 **`MATCHED count=0`**（`RcloneZMount` 同名进程不计入）。三盒实测：`ExitCode: 0` + `S3-DONE blocked=0` |
| `C:\网站架构设计` | `ABSENT`（已归档）— **S5 三盒实测达标**：`MP-POST st=ABSENT entries=-1`、`DST st=PLAIN entries=1`、`VERDICT MP ABSENT (design 4.4 acceptance met)` |
| `C:\mnt` 剩余项 | `rclone\` + `ecs2pc_key` + `ecs2pc_key.pub`（D5）**＋ D7 保护的备份（新盒 4 份 sshd/密钥、box3 2 份 `conf.bak`，只复制不删）＋ box3 `known_hosts`（D8，原地保留）＋ ~~新盒/box3 `tunnel_watchdog.{ps1,log,lock}`（D19，S6b 才处置）~~ **S6b 已完成：旧三件归档推送后删除，新脚本迁至 `C:\ProgramData\ecsmount\`（D3）**＋ 旧盒 `HOLD-S6a` 四件 `zombie_sweep.*`（D20c，S6a 不删）** — **S6a 三盒实测达标**：old **7**（KEEP×3 = `rclone\`(sig `1:85647872`) / `ecs2pc_key`(399B `63d44fb05da9bd39`) / `ecs2pc_key.pub`(92B `c04d9d83e3f68c51`)；HOLD×4 = `zombie_sweep.lock`(0B `ERR` 独占) / `.log`(8978B `fb35a427a59b08d9`) / `.ps1`(2290B `16a26ec2ab402a37`) / `.ps1.bak-20261118074500`(1283B `ea16c5cb233aae5b`)）；new **10**（KEEP×3 + AO×4 + SW×3）；box3 **9**（KEEP×3 + K8×1 + AO×2 + SW×3）。三盒 `POST-ENT count == expect`、`POST-NAMEDIFF count=0`。**S6b 后终态实测：new=7（KEEP×3 + AO×4）/ box3=6（KEEP×3 + K8×1 + AO×2）/ old=7（不变），`MNT-POST match=True`、`REM-MATCH 0/0`、`TASKROOT` 12/12/45 与 D17 逐一相符** |
| StartUp | vbs 已消失，count 减 1 |
| **S2 后 60 秒复查（D10，依 D15 为权威判据）** | `Get-Process`（同特征匹配）**仍为空**；复活 ⇒ `BLOCKER kind=RESPAWN`，不判绿。PHASE3 立即回读非空但 pid 未变 ⇒ 属 WinFsp 延迟卸载告警，**不判红但必须回报** |
| **`C:\mnt\*.lock`（D9 + D20a 修正口径）** | **仅卡 `ARCH-DEL-D5` 标签的 `.lock` 必须 `readable=True`**（S1 临时 `Stop-ScheduledTask` 后可读、归档后删除）；**`S6B-WATCHDOG-D3` 标签的 `tunnel_watchdog.lock` 由 S6b 单独处置**（D19，**已完成**：旧 lock 随三件归档删除，新路径 lock `readable=False` 属新 watchdog 独占的预期态，`REV-P3 newLockReadable=False` 不判红）、**`HOLD-S6a` 标签的 `zombie_sweep.lock` 由 D21 单独处置**（D20c，`readable=False` 属常驻进程 `FileShare::None` 独占的预期态，**不判红**） |
| **box3 `known_hosts`（D8）** | **仍存在、内容未变**（S6 前后 sha16 一致）；路径以解析 box3 conf 的 `known_hosts_file` 实测值为准 |
| **新盒 4 份 sshd/密钥备份 + box3 2 份 `conf.bak`（D7）** | 已归档到 PC **且原地仍在**（只复制不删）；数量与 sha16 归档前后一致 |
| **S6b watchdog 迁移验证（D3/D19/D23/D24）** | 新脚本落 `C:\ProgramData\ecsmount\tunnel_watchdog.ps1`（75 行/3107B，sha256 new=`2a8897c1…` / box3=`28592b90…`）；任务 XML 仅 L37 一行改指新路径（`XML-DIFF nonArg=0`）；新路径产出实证 `startedLine=True newLogBytes=88`（new 经 P3 `REV-P3` 复核闭合 P2 needle 装配缺陷红件；box3 `PROOF#1` 一次通过）；旧三件归档推送后删除（`DELSUM 3/0`、`REM-MATCH 0/0`）；`MNT-POST` new=7 / box3=6 `match=True` |
| **S7 PC 任务与目录（D28/D30/D31/D32）** | `EcsTunnel{,2,3}` 三任务 ABSENT（EcsTunnel 经 P2b 提权注销）；`TASKSCAN(nonElev) 189/0 ROOT=25`（提权口径 267/0，D32 双口径不混比）；三目录 14 文件 + 4 目录删除（`deletedFiles=14 deletedDirs=4`），POST 全 ABSENT；6 件 TEMP 日志 P3 时点 already gone（`logPlanCount=0`，非本载荷所删，诚实登记）；三端口 2222/2223/2224 `localConns=0` |
| **S7 PC 红线（R3/R4/D28/D29/D32）** | sshd_config sha16 `99f373a06dfa706f` 未动（R3）；`RCLONE-ALIVE=1` 未触碰（R4）；遗留 ssh 43368/25120 SPARE 不动（D28，提权后 cmdLen=251/202 坐实非隧道）；`C:\mnt` 8 件原地含 D29 三份 backup（sha16 逐件核验）；StartUp 仅 `mount-ecs-z.bat`（22B `76cac315ad3059c3`），`desktop.ini` PRESENT 永不触碰（D32） |
| PC sshd 回环会话 | 从 24 显著下降（目标见 §3.7）— **S7 实测：三端口 2222/2223/2224 `localConns=0`，回环清零** |

---

## §5 建设计

### 5.0 前置：第 3 步必须先做的只读依赖扫描（写操作前的唯一门槛）

**为什么必须做**：新盒/box3 只有 `C:` 一个真实磁盘，`D:` 是 `SubstD` 任务造出的 subst 盘符；`--read-only` 会让一切经挂载面的写入失败。如果 ECS 侧已有自动化在用 `D:\...` 路径或往挂载点写文件，直接切换会**静默打断业务**。

**扫描范围（全部只读）**：
1. 该盒 `TASKROOT` 全部任务的 `Action.Arguments` / `Action.WorkingDirectory`
2. `C:\mnt` 下全部 `.ps1` / `.vbs` / `.bat` / `.cmd` 的正文
3. `C:\ProgramData` 下与本任务相关的自启脚本（不含排除项）
4. 已知的 `zhuxiang-jiu` 部署目录内的配置引用

**搜索关键词**（逐个 grep，命中即记录到清单）：
`D:\`、`P:`、`W:`、`E:\网站架构设计`、`C:\网站架构设计`、`C:\mnt\pcweb`、`.trae-sync`

**产出**：`dep-scan-<box>-<ts>.txt` ＝ 真实消费方清单（消费方 → 引用的路径 → 可迁移到的新路径 → 迁移方式）。

**fail-closed 判据**：若清单中存在**无法迁移到 `C:\网站架构设计`** 的消费方（例如硬编码盘符且二进制不可改），⇒ **停下上报，不进第 4/5 步**，由用户裁决。

**同批附带取回**：`C:\mnt\tunnel_watchdog.ps1`（新盒/box3）全文 —— 用于裁决 §7 的 **D3**（`TunnelWatchdog` 去除 vs 迁移）。取回前不做任何决定。

**执行结果（2026-11-19，已完成）**

| 项 | 结果 |
|---|---|
| 载荷 | 三盒主扫 `s03-depscan.ps1` ＋ 旧盒补扫 `s03b-depscan-old.ps1`（补 `MNT-CAP-REACHED` 缺口并坐实 `D:` 性质） |
| 退出码 | 三盒主扫 + 旧盒补扫 **全部 `ExitCode: 0` / `Status: Success`** |
| 回收件 | `tmp\dep-scan-{old,new,box3}-20261119.txt` + `tmp\dep-scan-old-b-20261119.txt` |
| **fail-closed 判据** | **未触发** —— 三盒无任何计划任务或 `C:\mnt` 脚本把 `P:` / `W:` / `E:\网站架构设计` / `C:\网站架构设计` / `C:\mnt\pcweb` / `.trae-sync` 当消费方 |
| 新盒 / box3 命中 | `TASKHIT-COUNT total=1`，唯一命中是 `SubstD` 自身（`Arg kw=SUBST :: //b "C:\mnt\subst-d.vbs"`）⇒ **零外部消费方** |
| 旧盒命中 | `TASKHIT-COUNT total=23`，**全部落在 §9 保护的 39 条业务任务排除集内**：`D-bs` 指向**真实 `botdata` NTFS 80G 盘**（`channels-bot-keepalive-*` / `Embed Service` / `OCR Service` / `UBTS *`×7 / `zx-sv73-*`），或 `SUBST` = `PSubstUser` 自身（`-File C:\mnt\psubst.ps1`）⇒ **无一引用挂载路径** |
| box3 特例 | `box3_all_in_one.ps1` ln303 `$remoteRoot = 'pc:/D:/' + $CN` 命中 `D-fs`，指向**远端 PC 侧真实 D 盘**，非本机 subst ⇒ 不受 D4 影响 |
| `tunnel_watchdog.ps1` | **已取回全文**（新盒 3494B/87 行 sha16 `cf407b999c4e75f5` `$port=2223`；box3 3494B sha16 `2b76c630c4c7aa78` `$port=2224`）⇒ **D3 已裁决为「降级迁移」**（见 §2.4 / §4.1 / §7.1） |
| `subst-d.vbs` | `VBSSCAN found=2`（`C:\mnt\` + StartUp，两份同 sha16）⇒ **D4 已裁决为「废除」**（见 §4.1 / §4.2-S4 / §7.1） |
| 附带产出 | `RCFLAG --sftp-connections :: int` 坐实存在 ⇒ 已加入 §3.3（见 §3.7 note） |
| **未消解冲突** | 旧盒 `W:` 在第 1 步判「僵尸」、第 3 步补扫仍正常应答（`WROOT entries=174`）⇒ 见 §2.3 冲突声明，**S0 必须进程级复核**，不擅自认定任一方 |

### 5.1 交付物清单（三盒逐字一致）

| 交付物 | 路径 | 一致性要求 |
|---|---|---|
| 挂载脚本 | `C:\ProgramData\ecsmount\ecsmount.ps1` | **三盒同一 sha256**（用纯 ASCII 载荷投递，中文路径用 `[char]0x7F51,...` 拼装） |
| 计划任务 | `\EcsMount` | 三盒 XML 逐字段一致（见 §3.4） |
| 日志/锁/缓存 | `C:\ProgramData\ecsmount\{ecsmount.log, rclone.log, ecsmount.lock, rc-cache\}` | 由脚本自建 |
| 归档区 | `C:\ProgramData\ecsmount-archive\` | 由拆除阶段自建 |
| rclone 本体 | `C:\mnt\rclone\rclone.exe` | **原地保留，不动** |
| rclone.conf | SYSTEM profile + Administrator profile 各一份 | **不动**（新盒 157B `98fc08ff6dbdae5f` / box3 198B `7597658294229642` / 旧盒 161B `3944edc3d260c533`，三盒 conf 内容本就不同，**不强行统一**，只要求四键非空） |
| SSH 密钥 | `C:\mnt\ecs2pc_key{,.pub}` | **原地保留、绝不删改** |

### 5.2 PC 侧交付物

| 交付物 | 路径 | 说明 |
|---|---|---|
| 隧道守护脚本 | `C:\ProgramData\ecstunnel\ecstunnel.ps1` | 单进程管 3 条 `ssh -R 2222|2223|2224:127.0.0.1:22` |
| 计划任务 | `\EcsTunnelGuard` | SYSTEM / Boot trigger / **无 repInt** |
| 日志 | `C:\ProgramData\ecstunnel\ecstunnel.log` | 4MB×3 滚动 |
| 被替换项 | `EcsTunnel` / `EcsTunnel2` / `EcsTunnel3` + 三个 vbs + `tunnel_svc.ps1` | 归档后删除 |
| 端口 | **2222/2223/2224 保持不变** | 改端口会使 known_hosts 条目失效 |
| 不动项 | `sshd_config`(R3)、`RcloneZMount` 全家(R4)、PC 侧 `C:\mnt` | — |

> **EcsTunnelGuard ACL 隐藏（b7 实测坐实，证据 `tmp\s05-b7-tunnelguard-pc-20261121014327.txt`）**：该任务安全描述符为限制性 SD，非提权 `Get-ScheduledTask` 返回**假 ABSENT**（CimJobException）、`schtasks /query` 报 `Access is denied`（**非 not-found**）。存在性由三条独立只读判据证明：① 任务文件 `Test-Path` 抛 `UnauthorizedAccessException`（非 False）；② 注册表任务树 `Test-Path=True` + `Get-ItemProperty` 抛 `SecurityException`；③ 守护进程 CIM 实测 `pid=35104`（created 2026-11-20 21:49:22）+ `ecstunnel.log` `guardian-start 21:49:25 tunnels=3`。**完整 XML 回读需提权（未做，不声称）**。教训：`Get-Process` / `Get-ScheduledTask` 返回 null ≠ 进程死亡 / 任务不存在，须用 CIM `Win32_Process` 与异常语义核实。

### 5.3 建设顺序（串行，R1 裁决）

```
第 3 步 只读依赖扫描（三盒并行，纯只读）
   ↓ 清单无阻塞项
第 4 步 建设 · 第 1 台 = 新盒（风险最低，且已达验收基准，可作交叉参照端）
   ↓ §6 五道门禁全绿 + 观察窗（建议 30 分钟）隧道稳定
第 5 步 建设 · 第 2 台 = box3（白纸，但 .trae-sync 非空须先归档）
   ↓ 同上
第 6 步 建设 · 第 3 台 = 旧盒（最重：6 条任务 / 2 个僵尸进程 / 42 项 C:\mnt / 39 条不可误伤任务）
   ↓ 同上
第 7 步 PC 侧单守护切换（可与第 4 步并行，但建议放在至少一台 ECS 验收后，便于归因）
```

**串行门禁语义（R1 逐字）**：每台的通过条件 ＝ **双向验证 ＋ 回归 ＋ 隧道稳定（观察窗内 badbanner=0）**，三者齐备才进下一台。任一项不过 ⇒ 停在该台，回滚或上报，**不得跳步**。

### 5.4 双向验证的主参照端

**主参照端 ＝ PC 本地真值**（不依赖第二台 ECS）：
直接在 PC 上读 `D:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_config.json`，算 bytes / mtime / first16hex / sha256_16 / parentEntries。
**交叉参照端 ＝ 新盒**（其当前挂载已达基准值，切换前后应保持不变）。

这样即使另两台盒不可用，验证链依然闭合。

---

## §6 验收门禁（每台 5 道，全绿才进下一台）

### 6.0 基准值（唯一真值来源）

```
PC 真值路径  = D:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_config.json
ECS 侧路径   = C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_config.json

bytes          = 7964
mtime          = 2026-11-21 07:00:00
first16hex     = 7b0a20202276657273696f6e223a2022
sha256_16      = 0b3170e11b7ad016        ← 比 first16hex 更强，作为主判据
parentEntries  = 17                      （-Force 与 visible 同为 17）
rootEntries    = 176（含隐藏项，-Force；权威判据） / visible 未独立实测（PC 口径推算 175=173+2 份今日可见报告；ECS/PC visible 口径差异见下方 v2.3 注，以 -all 为准）
rootNameSig    = 275934667
```

> **口径警告**：ECS 探针语义 ＝ **含隐藏项**（等价 PC 侧 `Get-ChildItem -Force`）。基准值 176 是 `-Force` 口径；若脚本自检误用 visible 口径会得 175（PC 推算值）⇒ **假红**。新脚本必须在日志里同时打 `rootEntries-all` 与 `rootEntries-visible` 两个数，以 `-all` 为准。

> **v2.3 实测确认（建设 b4~b6 三盒 P4）**：三盒 SELFCHECK 全中基准无漂移（`bytes=7760 / mtime=2026-11-18 19:04:00 / first16hex=7b0a20202276657273696f6e223a2022 / sha16=bc8f376ea27ec9d0 / parent=17 / rootAll=174 / nameSig=809864364`）。**口径差异如实登记**：三盒 P4 G1 实测 `rootVisible=174`，与本节 PC 侧 visible=173 字面不符；成因未坐实（不杜撰隐藏属性传播机制），以 `rootAll=174` 为权威判据，三盒全中。

> **2026-11-21 基线迁移（§10.3 P0~P4 执行闭环，P4 再登记）**：配置 `bc8f376ea27ec9d0`/7760 → `0b3170e11b7ad016`/7964（mtime 定值 `2026-11-21 07:00:00`，first16hex/parentEntries 不变）；脚本 `d0ab0d8d0c26b81a`/17621 → `89fa2c3e33a91df4`/17621（nonAscii=0）。`rootAll/rootNameSig` 174/809864364 → **176/275934667**：归因两份今日合法报告入根目录（`TRAE云地协同_V3.4_完整性检查报告_20261121.md` 18746B、`隧道开发项目完整度检查报告-20261121.md` 12750B；用户裁决②，见 §10.3.9 缺陷#2），非挂载漂移。三盒 P3 经挂载实读全中新基线（box3 本地 + 旧/新盒 Cloud Assistant，ExitCode=0，owner pid 不变）。上方 v2.3 注属历史，保留不改。

### 6.1 门禁① 结构门禁

| 检查项 | 期望 |
|---|---|
| `Probe-Dir C:\网站架构设计` | `REPARSE` |
| 目录 attributes | 含 `ReparsePoint` |
| `rootEntries-all` | 176 |
| `rootNameSig` | 275934667 |
| `--links` 影响 | 带与不带两种情形下**逐字相同**（v2.3 于 174/809864364 时点实测；2026-11-21 扩围 +2 为普通报告文件，结论沿用）⇒ 已确认无符号链接依赖，删除 `--links` 安全 |

### 6.2 门禁② 实读门禁（五维）

读 `C:\网站架构设计\zhuxiang-jiu\deploy\trae_agent\ta_config.json`，五项**全部**与 §6.0 一致：
`bytes=7964` ＋ `mtime=2026-11-21 07:00:00` ＋ `first16hex=7b0a...` ＋ `parentEntries=17` ＋ `sha256_16=0b3170e11b7ad016`

实现复用第 1 步已验证的 helper（`s01b-inventory2.ps1` 内）：`Esc-Text` / `Get-NameSig`（`$h*31+$c % 1000000007`，外层 `*37`）/ `Probe-Dir`（PLAIN/REPARSE/ABSENT + entries）。
**读文件用 `[IO.File]::ReadAllBytes`，不用 `Get-Content`**（避免编码/BOM 干扰字节数）。

### 6.3 门禁③ 只读门禁（证明 R2 已生效）

| 子项 | 操作 | 期望 |
|---|---|---|
| ③a 挂载面写入必须失败 | 向 `C:\网站架构设计\.ro-probe` 写一个字节 | **失败**（抛异常/拒绝访问）；若成功 ⇒ `--read-only` 未生效 ⇒ BLOCKER |
| ③b 远端直连写入必须成功 | `rclone rcat pc:/D:/网站架构设计/zhuxiang-jiu/deploy/tmp/.rw-probe-<box>-<ts>` | **成功** ⇒ 证明写路径已切到 `pc:` |
| ③c 清理 | `rclone deletefile "pc:/D:/网站架构设计/zhuxiang-jiu/deploy/tmp/.rw-probe-<box>-<ts>"` | 删后 `rclone lsjson` 复核为空 |

> **删除路径铁律**：必须走 `pc:` 远端直连，**禁用挂载路径**（`p:/...` 报语法错；`C:\mnt\pcweb\...` 与 `os.remove()` 报 `[WinError 193]`）。刚写入 <5 秒的文件删除会失败（远端未落地）⇒ 等 5 秒重试，不会复活。
> ③a 的失败**不算门禁失败**，它恰恰是期望结果；脚本必须把这个「预期异常」与真实异常区分开，记为 `RO-OK`。

### 6.4 门禁④ 隧道门禁（观察窗内）

| 检查项 | 期望 |
|---|---|
| `guard-exit` 计数 | **0**（结构性根因已治：取消 `rep-interval=PT1M` + `IgnoreNew`） |
| `dial-exit code=255` 计数 | **0**（链路性根因已治：变为可计数事件 + 退避） |
| `badbanner` | **0**（R1 逐字要求） |
| 单盒 rclone 回环连接 | 稳态 ≤1、峰值 ≤3（现旧盒 23） |
| 三盒合计 | 稳态 ≤3、峰值 ≤9（现 PC sshd 回环 24） |
| ECS `rclone.log` ERROR 行数 | 0；仅两类逐字/逐簇豁免：**D34**（mount-start 后 60 s 内恰一条 `symlinks not supported without the --links flag: /`）、**D35**（connection lost 瞬态簇，逐簇举证，见 §7.1）；豁免外任何 ERROR ⇒ 红 |
| PC sshd 会话总数 | 从 24 显著下降 |

观察窗长度见 §7 **D6**（建议 30 分钟）。

### 6.5 门禁⑤ 回归门禁

1. **任务面**：该盒 `TASKROOT` 中**不在 4.1 拆除表内**的任务，逐条与 S0 快照比对 `State` / `Trigger` / `Action`，**完全不变**。旧盒 39 条为重点。
   - **D13 已知豁免面（2026-11-19 用户裁决）**：**第三方自更新类任务**（`OneDrive*`、`MicrosoftEdgeUpdate*`、`BaiduPinyinUpdate` 等**自升级器可自重写定义**的任务）只要求 **`State` 未被我方改变**（`stateSame=True`），其 `ACTION` / `XML` / `StartBoundary` 等**配置字段 DIFF 不计为误伤**。
   - **豁免的举证责任在我方**：命中豁免面时**必须**先跑只读归因取证（模板 = `s04-od-evidence.ps1`：自更新器 `bytes/mtime/sha16` + 安装目录全量条目 mtime 聚集 + 旧路径 `upd=ABSENT` + 相关进程 `StartTime` + 事件日志 + 表内任务复核），取得**决定性铁证**后才可判通过；**取证不足 ⇒ 按 §6.6 fail-closed 判 `unknown` 视同不通过**，并登记为新裁决项请示。
   - **豁免面之外的一切表外任务仍须全字段 `IDENT`**；豁免面**不得跨盒套用**（旧盒若出现同类 DIFF 须重新取证，不得直接引用 box3 结论）。
   - **D13 扩展（建设期裁决）**：瞬态 `Running↔Ready` 状态波动豁免（第三方自更新器自升级期间短暂 Running）；D13 面任务若为 `Disabled` ⇒ 恒 FAIL（豁免只覆盖配置字段 DIFF 与瞬态波动，不覆盖我方致停）。`s05-diff.ps1` 提供 `-D13Evidence` 开关（exit 0=通过 / 1=失败 / 2=NEEDS-EVIDENCE），豁免**逐盒独立取证**：box3 证据 = `tmp\s05-d13-box3-20261121001509.txt`；旧盒证据 = `tmp\s05-d13-old-20261121013326.txt`（EdgeUpdate `1.3.315.17→1.3.319.41`、exe 208224B mtime 2026-11-20 17:28:51 sha16=`f69a7c2b90d27efe`、StartBoundary 17:33:51/18:03:51 均早于建设时点、`EDGEUPDATE-PROC count=0`）。
2. **依赖面**：§5.0 依赖扫描清单里的每个消费方，逐一**实跑**或**静态确认路径可达**（`[IO.File]::Exists` / `[IO.Directory]::Exists`）。
3. **业务面**：`zhuxiang-jiu` 后端只读探针（若第 3 步依赖扫描显示有在跑的服务）确认未因 `--read-only` 报错。

### 6.6 门禁判定规则

- **全绿** ＝ ①②③④⑤ 全部通过 ⇒ 可进下一台
- **任一红** ⇒ **停在该台**，不得进下一台；先回滚（§8）或上报等裁决
- **无法验证** ⇒ 判 `unknown`，按 **fail-closed** 视同不通过（**绝不谎报 correct**）
- **禁止**用 `RequestId` / `InvokeId` 作为成功证据；只认 `ExitCode: 0` + 可观测输出
- Cloud Assistant Output base64 上限 ~24576 ⇒ **原始 stdout ≤18432 字节**，探针必须裁剪输出

---

## §7 决策记录（D1~D35 在册；除 D26/D27 原文缺失外全部已裁决）

| # | 议题 | 事实 | 裁决 | 裁决理由 |
|---|---|---|---|---|
| **D1** | WinFsp SxS 三版本是否统一 | 旧 `20261112T140917Z` / 新 `20261116T231050Z` / box3 `20261118T080506Z`；三盒均 `Manual` + `Running`；`WinFsp.Launcher` 均 `Automatic`+`Running`；`WINFSP-BIN count=19` 三盒同构 | **不统一**，只把「驱动存在且 Running」作为验收项；差异记为**已知偏差** | SxS 设计本就允许多版本并存；重装驱动需重启，风险与收益不成比例 |
| **D2** | `--dir-cache-time` 取值 | 旧配置 10s；本稿 §3.3 写 15s | 保持 **15s** | 目录缓存久一点 ⇒ 少发 SSH 请求 ⇒ 服务连接预算；15s 对开发场景的「新鲜度」损失可忽略 |
| **D3** | ECS 侧 `TunnelWatchdog` 去除 vs 迁移 | 新盒/box3 各一条 `TunnelWatchdog`（`Running`，`repInt=PT1M`，`repDur=P3650D`，执行 `C:\mnt\tunnel_watchdog.ps1`）；第 3 步已取回全文（3494B/87 行；新盒 sha16 `cf407b999c4e75f5` `$port=2223`，box3 `2b76c630c4c7aa78` `$port=2224`）；脚本头自述 `resident zombie -R forward reaper`，**level1** 杀 stale `sshd -R/-z`、**level2** `Restart-Service sshd -Force` | ✅ **已裁决 = b 降级迁移**：迁至 `C:\ProgramData\ecsmount\tunnel_watchdog.ps1`，**保留 level1、删除 level2**；任务 Action 改指新路径，**不停用不 Unregister** | 先前「错位监督」的判断**不准确**——它管的是本盒 sshd 的僵尸会话，不是隧道方向；level2 会断掉本盒全部 SSH 会话（含 Cloud Assistant 部署通道与 rclone 自身 sftp 连接），与 R1「观察窗内隧道稳定」直接冲突；level1 廉价且定向，新架构 `--sftp-connections 2` + `--sftp-idle-timeout 60s` 后触发条件本就大幅减少。详见 §2.4 / §4.1 |
| **D4** | `SubstD` / `D:` subst 是否一并废除 | 新盒/box3 各一条 `SubstD`（`Ready`，**无任何 Trigger**，`execLimit=PT15M`，`restart3`，`wscript.exe //b "C:\mnt\subst-d.vbs"`）；`VBSSCAN found=2`（`C:\mnt\` + StartUp，两份同 sha16）；两盒真实磁盘**仅 C:**；§5.0 扫描 `TASKHIT-COUNT total=1`（唯一命中是 `SubstD` 自身） | ✅ **已裁决 = 废除**：`SubstD` 任务 `Disable` → `Unregister`，`D:` subst 卸载，两份 `subst-d.vbs` 归档后删除 | 用户总指令是「ECS 全部统一到 C 盘挂载」，`D:` subst 与之矛盾；§5.0 依赖扫描**已完成且零外部消费方**，fail-closed 判据未触发；另：旧盒 `D:` 是真实 `botdata` NTFS 80G 盘 ⇒ 同盘符在三盒语义分歧，废除可消除误写隐患。详见 §4.1 / §4.2-S4 / §4.2-S6 |
| **D5** | `C:\mnt` 是否彻底清空 | 保留项：`rclone\rclone.exe`（v1.76.0 / 85647872B / sha16 `acd80683e23151e9`，三盒同一份）+ `ecs2pc_key`(399B) + `ecs2pc_key.pub`(92B) | **不彻底清空**，保留上述 3 项 | 迁 rclone.exe 或密钥都要改 conf（`key_file` 路径），新增风险，收益仅目录整洁 |
| **D6** | 观察窗长度 & 串行顺序 | R1 已定「逐台串行 + 双向验证 + 回归 + 隧道稳定」，但未定窗长与先后 | 窗长 **30 分钟**；顺序 **新盒 → box3 → 旧盒** | 新盒已达基准、风险最低，可作交叉参照端；box3 是白纸但 `.trae-sync` 非空；旧盒最重（45 条根任务、2 个僵尸、42 项 `C:\mnt`）放最后 |

> **D3 / D4 硬前置已全部解除**：第 3 步只读依赖扫描完成（三盒主扫 + 旧盒补扫全部 `ExitCode: 0`），fail-closed 判据未触发，D3/D4 已由用户裁决（D3 = b 降级迁移，D4 = 废除）。
> **D7~D10** 由第 4 步 **S0 只读快照回报**后用户裁决（2026-11-19，四项全选推荐项），补齐了 S0 暴露的 5 处设计缺口（旧盒 `W:` 活体定性、box3 rclone 被反复重拉、三盒 `.lock` 被持有、box3 `known_hosts` 不在保留清单、备份文件处置未定义）。
> **D1~D13、D15~D25、D28~D35 全部锁定（D26/D27 编号在册、原文缺失，依用户裁决「诚实登记缺失，继续回写」占位登记）；S0~S7 全部完成 + 第 5 步建设 b1~b7 全部闭环（S6a/S6b/S7 明细见 §7.1「S6a 完成段」「S6b/S7 完成段」与 §4.2 实测闭合块）。D14（box3 `.trae-sync` 非空目录消失）已于 S4 后只读取证并由用户裁决「记 UNRESOLVED，继续 S5」结案；D20b 拉起者同为 `attribution UNAVAILABLE / UNRESOLVED`。D21 已裁决=「新架构接管后清除」并执行闭环（`\EcsSweep` 接管、停 `pid=15504`、四件归档校验后删除，见 §7.1「D21 接管完成段」）。**

### 7.1 裁决记录（2026-11-19 用户已批）

| # | 裁决结果 | 效力 |
|---|---|---|
| **D1** | **不统一** WinFsp SxS 版本，记为已知偏差；验收项只保留「驱动存在且 `Running`」 | 已锁定，等同 R 级裁决 |
| **D2** | `--dir-cache-time` = **15s** | 已锁定，§3.3 canonical 命令行即为终稿 |
| **D5** | `C:\mnt` **保留 3 项**（`rclone\rclone.exe` + `ecs2pc_key` + `ecs2pc_key.pub`），其余 39 项归档后删除 | 已锁定，§4.2-S6 即为终稿 |
| **D6** | 观察窗 **30 分钟**；串行顺序 **新盒 → box3 → 旧盒** | 已锁定，§5.3 即为终稿 |
| **D3** | **降级迁移（方案 b）**：`C:\mnt\tunnel_watchdog.ps1` → `C:\ProgramData\ecsmount\tunnel_watchdog.ps1`；**保留 level1**（`Repair-Sessions`：杀 stale `sshd.exe` `-R`/`-z` 会话），**删除 level2**（`Restart-Sshd` 内 `Restart-Service sshd -Force -ErrorAction Stop` 及其 `Write-Log 'level2: ...'`）；`$log` / `$lockPath` 由 `C:\mnt\tunnel_watchdog.{log,lock}` 改 `C:\ProgramData\ecsmount\tunnel_watchdog.{log,lock}`；`$port` **保持各盒原值**（新盒 `2223` / box3 `2224`）；`TunnelWatchdog` 任务 Action 改指新路径，**不停用、不 Unregister**，`repInt=PT1M` / `repDur=P3650D` 保持；降级版仍须 **ASCII only** | 已锁定，落点 §2.4 / §4.1 / §4.2-S6；此脚本是 §5.1「三盒同一 sha256」的**唯一显式例外**（例外范围仅限本脚本） |
| **D4** | **废除**：`SubstD` 任务 `Disable-ScheduledTask` → `Unregister-ScheduledTask`；卸载 `D:` subst；删除两份 `subst-d.vbs`（StartUp + `C:\mnt\`，**S4 归档后删**）。依据：§5.0 扫描零外部消费方（新盒/box3 `TASKHIT-COUNT total=1`，唯一命中是 `SubstD` 自身）；旧盒 `D:` 是真实 `botdata` NTFS 80G 盘 ⇒ 同盘符在三盒语义分歧，废除消除误写隐患 | 已锁定，落点 §4.1 / §4.2-S4 / §4.2-S6 |
| **D7** | **备份文件处置 = 归档到 PC 后保留原地（只复制、不删除）**。范围：新盒 4 份 sshd/密钥备份 + box3 2 份 `conf.bak`。理由：这些是 sshd 与密钥的**唯一可回退副本**，删除后 §8 回滚路径断裂；体积可忽略，原地保留不增加运行期风险。**⚠️ 与 §4.2-S6「归档后删除」的旧盒 `.bak-*`×8 不是同一批**，D7 项严禁套用该条删除 | 已锁定，落点 §4.2-S6 保留清单 / §4.4 验收表 |
| **D8** | **box3 `known_hosts` 加入 S6 保留清单，原地保留、绝不删改**。理由：box3 `rclone.conf` 是**三盒中唯一显式配置 `known_hosts_file`** 的（198B / sha16 `7597658294229642`）；删除该文件会使 host-key 校验重新交互确认或直接失败，属安全底线（`.trae\rules\security-hard-coded.md` 第 9 条）范围。执行要求：**S6 前先解析 box3 conf 取到 `known_hosts_file` 真实路径并回读确认存在**，再据实卡验收（S6 前后 sha16 必须一致） | 已锁定，落点 §4.2-S6 保留清单 / §4.4 验收表 |
| **D9** | **锁文件竞态 = 允许对「表内」任务临时 `Stop-ScheduledTask` 一次以释放持有者，再切路径**。事实：S0 实测三盒 `C:\mnt\*.lock` 全部 `Get-Sha16 = ERR` ⇒ 正被常驻进程持有。约束：**仅限 §4.1 拆除表内任务**，表外 39 条业务任务（旧盒）**严禁 Stop**；Stop 后必须在同一步内回读 `State=Disabled`，不得留「已 Stop 未 Disable」中间态 | 已锁定，落点 §4.2-S1 / §4.4 验收表 |
| **D10** | **授权 S2 杀完后等待 60 秒再复查一次** `Get-Process`（同 `exe 全路径 + 命令行特征` 匹配）。理由：box3 实测 rclone 被反复重拉（S0 pid 9376）；旧盒 `EcsMountWatchdog`（`repInt=PT1M`）/ `RclonePMountE`（`restartInt=PT1M`）也可能在 S1 生效前抢拉。60 秒 ≥ 一个 `PT1M` 重拉周期 ⇒ **复查仍为空才算 S2 真绿**；若复活 ⇒ 记 `BLOCKER kind=RESPAWN` 并回报，**不擅自扩大杀进程范围** | 已锁定，落点 §4.2-S2 / §4.4 验收表 |
| **D11** | **S2 执行形态 = 先探针后兜底精确杀**。S1 载荷保持不变（box3/旧盒照投，D9 授权的 Stop 仍用于释放 `*.lock` 持有者）；S2 先只读探针（`Win32_Process` 按 `Name='rclone.exe'` + `ExecutablePath` + `CommandLine` 特征匹配），**仅命中残留才** `Stop-Process -Id` 逐 pid 精确杀，命中 0 条只回报 `RCLONE-MATCH count=0`；杀后（或探针为空后）回读必须为空，随后仍执行 D10 的 60 秒复活复查。事实依据：S1c 实测 `Stop-ScheduledTask RclonePMount` 连带杀子进程 rclone、挂载自行脱落（新盒 `MP PLAIN entries=1` / `RCLONEPROC count=0`）。连带：S3 在已做 S1 的盒上退化为验证型，**不得跳过回报** | 已锁定，落点 §4.2-S2 / §4.2-S3 / §4.4 验收表 |
| **D12** | **D4 的 `SubstD` `Unregister-ScheduledTask` 落点 = 并入 S4**，与两份 `subst-d.vbs`（StartUp + `C:\mnt\`）同批 ⇒ 入口与任务同时消失，不留中间态。范围**仅限新盒/box3**（旧盒无 `SubstD`，其 `D:` 是真实 `botdata` NTFS 80G 业务卷，严禁触碰）。Unregister 后必须回读 `Get-ScheduledTask -TaskName SubstD` 抛 `not found`（记 `UNREG-VERIFY ABSENT`），不得连带 Unregister 任何表外任务 | 已锁定，落点 §4.2-S4 / §4.1 / §4.4 验收表 |
| **D13** | **box3 门禁⑤表外 3 条 OneDrive 任务 DIFF（`ACTION`+`XML`，全 `stateSame=True`）判通过**。归因六点铁证（`s04-od-evidence.ps1`，只读，19:07:28 `ExitCode: 0`）：① 自更新器 `OneDriveStandaloneUpdater.exe` bytes=4456808 mtime=2026-11-19 18:20:24 sha16=`f99b5df2fca3b261`；② 新安装目录 `entries=9` 且全条目 mtime 聚集在 18:20:23~24（含新版本目录 `26.204.1019.0007`）；③ x86 旧路径 `upd=ABSENT`；④ `OneDrive.Sync.Service.exe` pid=11076 `start=18:20:29`；⑤ Application 日志 17:30~19:10 `ODEV count=0`（非我方触发）；⑥ 表内 3 条复核仍全 `Disabled`。**静态核验佐证**：`s04-s1-disable.ps1` 不含 `Set-ScheduledTask`/`Register-ScheduledTask`/`Unregister-ScheduledTask`/`New-ScheduledTask`/`schtasks`/`OneDrive` 任一项 ⇒ 不具备改写表外任务能力。**连带**：把「第三方自更新类任务」列为**门禁⑤已知豁免面**（只卡 `State`，配置字段 DIFF 不计误伤），**举证责任在我方**，取证不足按 §6.6 fail-closed 判 `unknown`，**豁免面不得跨盒套用** | 已锁定，落点 §6.5 第 1 条 / §4.2-S1 / §7 收束语 |
| **D15** | **S2 权威门禁 = D10 的 60 秒复查；PHASE3「杀完立即回读」允许因 WinFsp 延迟卸载而非空**。事实依据（旧盒 S2 首轮 `t-bj073kz7wi2vtog`，20:14:31，`ExitCode: 4`）：`Stop-Process -Id 27072 -Force` 未抛错，但 +400ms 探测与 PHASE3 立即回读**仍是同一 pid 27072（非新 pid）**，D10 +60s 复查才 `RC-ALL count=0`；二轮幂等复投（`t-bj073kzgis8tslc`，20:17:12，`ExitCode: 0`）三阶段全 0 ⇒ 终止延迟落在 (400ms, 60s)，自 20:14:31 至 20:18:12 累计 3 分 41 秒**无 RESPAWN**。推断（未坐实）：该进程持有 WinFsp 挂载 `E:\网站架构设计`，`TerminateProcess` 须等 WinFsp 卸载完成进程才真正消失。裁决：**判 S2 旧盒绿**，以 D10 复查为唯一权威判据；§4.2-S2 字面「杀完回读 `Get-Process` 必须为空」由本条修正为「**60 秒复查回读必须为空**」。不追加 WinFsp 取证 —— 该证据本就是 **S3 的核查内容**（reparse 判据 + `Win32_LogicalDisk.FileSystem`），下一步即取得。**不改用其他终止手段**（会引入本稿未定义的新写序列，违反 §1.3 铁律 3）。连带：S2 载荷的 `KILL rc=STILL-ALIVE` / `REREAD-MATCH-NOT-EMPTY` 两个 BLOCKED 属**已知延迟窗口告警**，不构成不绿，但**必须回报**，且仍须靠 D10 复查 + 幂等复投确认 | 已锁定，落点 §4.2-S2 / §4.4 验收表 |
| **D16** | **S3 挂载点验收口径 = `ABSENT` 与「`PLAIN` 且 `entries=0`」等价合格**。事实依据（旧盒 S3，20:57:22，`ExitCode: 0`）：`EXPECT MP-W want=ABSENT got=ABSENT` ✅，但 `EXPECT MP-E want=PLAIN got=ABSENT` ⚠️ 与本稿 §4.2-S3 / §4.4 字面（要求 `E:\网站架构设计` → `PLAIN`）不符。根因：**WinFsp 卸载会连带移除挂载点目录本身**（旧盒 `E:\网站架构设计` 在 S0 是 `REPARSE` 活体挂载点、宿主 pid 27072，S2 精确杀掉该 pid 后目录壳随卸载一并消失），`E:` 真实卷健在（NTFS 2000G，`entries=11`）。用户裁决：**判绿，ABSENT 优于 PLAIN，回写设计稿** ⇒ 本条修正字面口径。约束：**举证面不变**，仍是 D15 承诺的三件套；`ABSENT` **不记 BLOCKED、不补做取证**；仅 `REPARSE`（仍挂载）或 `PLAIN` **非空**才判红，且非空不删。连带：**S5 在旧盒只对 `C:\网站架构设计` 一处做归档改名**（`E:\网站架构设计` 已 `ABSENT` ⇒ 无归档对象），§4.4 验收表同步行已改 | 已锁定，落点 §4.2-S3 / §4.2-S5 / §4.4 验收表 |
| **D17** | **box3 根任务基线由 S0 的 11 更新为 12（载荷门禁 `PRE=13` / `POST=12`），并把 `OneDrive*` 通配纳入 D13 门禁⑤豁免面**。事实依据（`tmp\s04-fx-box3.ps1` 只读载荷，2026-11-19 22:10:44 `ExitCode: 0`，回收件 `tmp\s04-fx-box3-20261119.txt` 79 行）：`ROOTNOW count=12 BASELINE-S0-173623 count=11`、`ROOTDIFF removed=1 [SubstD] added=2 [OneDrive Startup Task-S-1-5-21-479449793-715403636-203236740-1000, OneDrive Startup Task-...-500]`。**归因铁证**：两条新任务 `XML bytes=3534 sha16=7ec2e55cc2580f0e` / `bytes=3528 sha16=0119c42dbcf7282d`，`created=written=2026-11-19 18:20:27`（同一时刻）；其 `ACT1 exec=C:\Program Files\Microsoft OneDrive\26.204.1019.0007\OneDriveLauncher.exe args=/startInstances`，该 EXE `bytes=878480 sha16=43bf43c539f54aa3 created=written=2026-11-19 18:20:24`（早 3 秒）⇒ **OneDrive 客户端自更新到 `26.204.1019.0007` 后自注册**；`INFO lastRun=1999-11-30 00:00:00 lastResult=267011`（`SCHED_S_TASK_HAS_NOT_RUN`，从未运行）；`PRINC userId=pcshare` / `Administrator`、`TRIGGERS count=1 TR1 cls=MSFT_TaskLogonTrigger`、`runLevel=Limited` ⇒ 与 subst / 挂载 / `.trae-sync` **零关联**。时间线闭合：S0 17:36:23(11) → OneDrive 18:20:27(13) → S4 21:52:23(`ROOTPRE=13`，Unregister `SubstD`) → 现在 12。**连带**：① S5~S7 载荷 `$rootPreMap['box3']` 由 `11` 改 **`13`**、`$rootPostMap['box3']` 由 `10` 改 **`12`**；② D13 豁免面由「box3 表外 3 条 OneDrive 任务」扩为 **`OneDrive*` 通配**（只卡 `State`，存在性与配置字段 DIFF 不计误伤），**豁免面仍不得跨盒套用**；③ 范围举证权威判据仍是 `ROOTDIFF` **名字集 diff**（`removed` 必须只含 §4.1 列名任务、`added` 必须为空或全在豁免面内），计数差降级为 `WARN ROOT-COUNT-DELTA`，不阻断。**D12 反向断言同批全绿**：两份 `subst-d.vbs` `exists=False`、`SU-ALL=1 SU-NONINI=0`（唯一条目 `SUE name=desktop.ini`）、`SUBSTD now=ABSENT` | 已锁定，落点 §4.2-S4 / §4.2-S5~S7 载荷基线 / §6.5 第 1 条 / §7.1 |
| **D18** | **旧盒 `C:\mnt` 计数一律以 S6-PRE 实测为准回写：`*.lock` ×5→**×4**、`ARCH-DEL-D5` 归档项 39→**38**。**事实依据（`tmp\s6pre-old.txt`，S6-PRE 只读载荷，`ExitCode: 4` 属 BLOCKED 预期）：`MNT C:\mnt clsTableEntries=42 liveExpect=42`、`LOCK count=4`、`TALLY tag=ARCH-DEL-D5 count=38`、`RCLONE-ALL count=0`、`LOCAL-HOLDER count=0`、`ROOTNOW count=45`（与 D17 基线相符）。**双向闭合验证**：`TALLY 38` = 本批删除 **34** 项 + **D20c `HOLD-S6a` 4** 项；`clsTableEntries=42` = 4 个目录（`rclone\`/`pcweb\`/`mp-test\`/`rc-cache\`）+ 38 个文件。**连带**：§4.2-S6 第 401 行清单尾部 `×5` 与「39 项」两处字面已改；§7 下一步行的「旧盒 39 项」以本条为准读作 38 项（34 删 + 4 HOLD）。**用户裁决**：「以实测为准并回写设计稿」 | 已锁定，落点 §4.2-S6 第 401~403 行 / §7 下一步 / §7.1 |
| **D19** | **S6 拆为 S6a→S6b 串行，不得合并为一步投递。**理由：`tunnel_watchdog.{ps1,log,lock}` 的 D3 降级迁移（改 level2 删除 + `$log`/`$lockPath` 改路径 + 任务 Action 改指 `C:\ProgramData\ecsmount\`）是**写代码 + 改任务**动作，与 S6a 的**归档后删除**动作风险面完全不同；一旦同批投递，删除失败会连带掩盖迁移失败，违反 fail-closed 可归因原则。**分段定义**：**S6a** = 只清理与 watchdog 无关项（旧盒 34 项 `ARCH-DEL-D5` + `rc-cache\`；新盒 `pmount.ps1`；box3 `pmount.ps1` + 两个 `box3_*`），**保留 `tunnel_watchdog.{ps1,log,lock}` 三件不动**；**S6b** = D3 降级迁移到 `C:\ProgramData\ecsmount\tunnel_watchdog.ps1` + 任务 Action 改指新路径（**任务不停用、不 Unregister**，`repInt=PT1M`/`repDur=P3650D` 保持）+ **验证新路径产出成功后**再归档删除 `C:\mnt` 旧三件。**顺序**：仍按 D6 串行 新盒→box3→旧盒（旧盒无 `tunnel_watchdog.ps1`，`TW-SRC ABSENT`，S6b 在旧盒为空动作）。**用户裁决**：「拆 S6a→S6b 串行」 | 已锁定，落点 §4.2-S6 / §4.4 验收表 / §7.1 |
| **D20a** | **认定「`.lock` 必须 `readable=True`」为门禁缺陷，S6a 可跑。**根因：`zombie_sweep.ps1` 以 `New-Object System.IO.FileStream(...,[System.IO.FileShare]::None)` 持**独占锁**，只要有常驻进程活着，`readable=False` 就是**设计态而非异常**；原门禁把合格态判红属误伤。**修正口径**：§4.4 改为「**仅卡 `ARCH-DEL-D5` 标签的 `.lock` 必须 `readable=True`**」；`S6B-WATCHDOG-D3` 标签的 `tunnel_watchdog.lock` 由 S6b 单独处置；`HOLD-S6a` 标签的 `zombie_sweep.lock` 由 D21 单独处置，其 `readable=False` **不判红**。**fail-closed 未被削弱**：`ARCH-DEL-D5` 面的可读性门禁原样保留，仅把两类非本批对象移出该判据。**用户裁决**：「认定门禁缺陷，S6a 可跑」 | 已锁定，落点 §4.4 第 446 行 / §4.2-S6 / §7.1 |
| **D20b** | **授权对旧盒 `zombie_sweep` 做只读归因探针（两轮），不得夹带任何写/删/改任务/杀进程动作。**两轮载荷 `tmp\s04-d20b-zombie-attrib.ps1`（第一轮，回收件 `tmp\d20b-old.txt` 139 行）与 `tmp\s04-d20b2-zombie-proc.ps1`（第二轮，回收件 `tmp\d20b2-old.txt` 45 行），两轮均 `ExitCode: 0`，均在 HDR 显式打印 `MODE read-only: no delete, no move, no task change, no kill, no write outside stdout`。**结论**：**驱动源可确证** = 常驻进程 `pid=15504`（命令行 `-File C:\mnt\zombie_sweep.ps1`，`created=2026-11-18 08:42:12`，两轮间隔 10 分钟仍存活）；**拉起者不可确证** = `attribution UNAVAILABLE`（父 `pid=25316 GONE`），依 D14 记 **`UNRESOLVED`，不指认任何实体**。详见下方 **D20b 取证段**。**用户裁决**：「授权只读探针」 | 已结案（拉起者 `UNRESOLVED`），落点 §7.1 D20b 取证段 / §7.1 |
| **D20c** | **旧盒 `zombie_sweep` 四件单列 `HOLD-S6a` 移出 S6a 批次，其余 34 项照常。**四件：`zombie_sweep.ps1`(2290B sha16 `16a26ec2ab402a37`) / `zombie_sweep.ps1.bak-20261118074500` / `zombie_sweep.log`(7078B @2026-11-20 02:54:04，**仍在增长**) / `zombie_sweep.lock`(0B，`readable=False` 被独占)。**必要性已由 D20b 完全证实**：`pid=15504` 活着 ⇒ 脚本内 `Add-Content` 会不断重建 `.log`，且 `log>64KB` 时 `Set-Content` 清空 ⇒ 若按原口径删这四件，S6a 验收必见「已删项复活」，属**假红**，会污染 S6a 的 `blocked=0` 判据。**S6a 验收口径随之改为**：旧盒 `C:\mnt` 剩余项 = **KEEP×3**（`rclone\` + `ecs2pc_key` + `ecs2pc_key.pub`）**+ HOLD×4**（`zombie_sweep.*`）。四件的最终处置由 **D21（未裁决）** 单列。**用户裁决**：「zombie_sweep 四件单列 HOLD，其余 34 项照常」 | 已锁定，落点 §4.2-S6 第 403 行 / §4.4 第 443、446 行 / §7.1 |
| **D21** | ✅ **已裁决 = 新架构接管后清除**（2026-11-21，只读探针两轮+风险回报后用户选定）。**四段全 `ExitCode: 0 Status: Success`**：**P1** 建同款清扫语义接管件 `C:\ProgramData\ecsmount\zombie_sweep.ps1`（3077B sha16=`e466d59faa84a9e2` nonAscii=0，权威源 `deploy\zombie-sweep.ps1` 同值；600s 循环杀无监听 `sshd -R/-z`、age>5min、conn=0，**绝不杀 2222 Listen 持有者**，从不碰 rclone；mutex 单实例+0B lock+4MB×3 log 滚动+每轮 `sweep-round` 心跳）+ 任务 `\EcsSweep`（SYSTEM/BootTrigger/IgnoreNew/PT0S/RestartOnFailure 999×PT1M，CK 17 项全 True）；实测 `sweeper-start pid=11724`、首轮 `sweep-round killed=1 candidates=4 protected=9612`、`PROTECT-2222 ok=True`、TUNNEL owners=9612 / MOUNT pid=28928 前后不变、LEGACY-UNTOUCHED、`ROOTDIFF added=[EcsSweep] removed=[]`（45→46）。**P2** D31 re-verify（cmdLen=145）后停 `pid=15504`，即时 `stillAlive=False` + **60s 复查 count=0**（D10 口径），旧锁 `readable=True bytes=0`。**P3a** 盒内归档 `C:\ProgramData\ecsmount-archive\d21-zombie-old-20261121042423\` + manifest，5 件 copyto 推送 PC `deploy\tmp\d21-archive\`，REMOTE-LSL 字节逐件符，PC sha256 交叉校验 **bad=0**（只归档不删，D19 风险分离）。**P3b** 四件 sha256 重验+远端在场重验全过才 `Remove-Item`，四件 `gone=True`，`MNT-POST count=3`（KEEP×3）、隧道/挂载/ROOT=46 无回归。归因保持 `UNRESOLVED`（D20b）；红线 R3/R4/D28 与旧盒 39 条业务任务零触碰。明细见「D21 接管完成段」 | 已锁定（RESOLVED），落点 §7.1「D21 接管完成段」/ §10.2 |
| **D22** | **S6a G1（rclone 门禁）判据细化 —— 「存在 rclone 进程」不再直接判红。**触发事实：box3 S6a-P1 首跑判红 `RCLONE-RUNNING-1`（`RC procId= start=2026-11-20 09:42:09 tag=OTHER cl=<ERR>`），归因坐实为 **`C:\ops\trae_agent\ta_daemon.ps1` 的 remote-direct SFTP rclone**（依赖 `C:\mnt\rclone\rclone.exe`，周期 ~5:05，走 `copyto`/`lsjson`，**从不走 WinFsp 挂载**）⇒ 该进程**不是挂载持有者**，原门禁属误伤。**修正后判据**：G1 采 **4 轮采样**，需**同时**满足 `FUSE-VOL count=0` + 每个存活 rclone 的 `CommandLine` **不含 `C:\mnt` 挂载语义** + 多轮复查 pid 归零，才记 `RCLONE-TRANSIENT-OK` 放行；出现 FUSE 卷或 mount 子命令立即判红。**fail-closed 未被削弱**：`CommandLine` 读不到 ⇒ `tag=UNKNOWN` **判红**（不落 `OTHER` 假绿），修掉原 `LOCAL-HOLDER` 假绿面。**输出面变更**：`RCLONE-ALL count=` 已被 `RCLONE-SAMPLE rounds=4 counts(cim/gp)=... distinct=... bad=...` 取代；阻塞码 `RCLONE-RUNNING-N` **废除**，新增 `RCLONE-CIM-ERR` / `RCLONE-CL-UNKNOWN` / `RCLONE-MOUNT-RUNNING`（`MNT-HELD-BY-RCLONE` 保留）。**预算与耗时**：GATE 分区上限 1400→**2000**，P1 段执行时间 **+12s**。**适用范围**：box3（首跑判红后重跑通过）与旧盒（首跑即过）跑在 D22 新 G1 下；**新盒跑在 pre-D22 旧 G1 下**（时点更早，其 `blocked=1` 来自旧 GUARD 判据，已由 D22-#3 裁决修正为「按实际判定」，非实体故障）。**用户裁决**：「GUARD 按实际判定」+ G1 细化 | 已锁定，落点 §4.2-S6 G1 / §4.4 验收表 / §7.1 |
| **D23** | **S6b 降级新脚本必须实际删除 level2（`Restart-Service sshd -Force` 及其日志行），以构建期静态断言兑现 D3**。实测：new/box3 P1 均 `NEW-H4 level2 removed (D3/D23)`；新脚本 3107B/75 行（new sha256=`2a8897c139579cbd…`、box3=`28592b909ec968b5…`），属 §5.1「三盒同一 sha256」唯一显式例外范围 | 已锁定，落点 §4.2-S6b 实测闭合块 / §7.1 S6b/S7 完成段 |
| **D24** | **S6b 切换窗口内对旧 `TunnelWatchdog` 仅允许 `Stop-ScheduledTask` 一次以释放 `tunnel_watchdog.lock` 持有者（D9 口径在 S6b 的落点），不得反复 Stop、不得 Disable/Unregister**。实测：new-P2 / box3-P2 各 STOP 一次；两盒任务终态仍注册且 Action 已改指 `C:\ProgramData\ecsmount\`，`TASKROOT 12/12 drift=0`（D17） | 已锁定，落点 §4.2-S6b / §4.4 验收表 |
| **D25** | **S6b 新建 `C:\ProgramData\ecsmount\` 不改 ACL（沿用系统默认继承）**。**诚实限定**：该裁决仅载荷 `tmp\s04-s6b-migrate.ps1` 头注可引，stdout 只有 `ECSDIR created=`，无 ACL 专项输出行 ⇒ 不声称有独立 ACL 实测证据 | 已锁定（证据面限定如左），落点 §4.2-S6b |
| **D26** | **编号在册、裁决原文缺失**。依用户裁决「诚实登记缺失，继续回写」占位登记，不得杜撰原文；后续如取得原文再补录 | 原文缺失，诚实登记（计入裁决总数） |
| **D27** | **编号在册、裁决原文缺失**。同 D26：依用户裁决「诚实登记缺失，继续回写」占位登记，不得杜撰原文 | 原文缺失，诚实登记（计入裁决总数） |
| **D28** | **PC 遗留 ssh `pid=43368`（ppid=768）/ `pid=25120`（ppid=23204）判 SPARE，不动**。S7-P1 时点 `cmdLen=0 estab22=0` ⇒ NOTOUCH-LEGACY；S7-P2b 提权后 `cmdLen=251/202` 均不含端口转发语义 ⇒ **SPARE 坐实**；P3 `leftoverSshPids=43368,25120` 原样保留并登记 | 已锁定，落点 §4.2-S7 实测闭合块 / §4.4 验收表 / 遗留登记 |
| **D29** | **PC `C:\mnt` 三份 backup 原地保留，绝不删改**：`backup-orphan-tunnel-20261113131602.vbs`（145B `0a77f4ff89ad625e`）/ `backup-orphan-tunnel_svc-20261113131602.ps1`（571B `77c9ba29ba6fb3d5`）/ `backup-tunnel_svc-20261113075359.ps1`（533B `74faf695383057d4`）。S7-P2b/P3 `PCMNT entries=8` 三件 sha16 逐一 MATCH，R4 面零触碰 | 已锁定，落点 §4.2-S7 / §4.4 验收表 / §9 |
| **D30** | **`cmdLen=0`（非提权读不到 CommandLine）时按 `estab22=1 + remote=39.107.43.149:22` 定性 `pid=36872` 为 TUNNEL-2222（`TUNNEL-2222-BYD30`），授权提权后击杀**。S7-P2b 提权实测 `cmdLen=301` 含转发语义 ⇒ **定性坐实**，`SSH-KILL pid=36872 OK`；`cmdLen=0` 是权限可见性问题，非进程不存在 | 已锁定，落点 §4.2-S7 实测闭合块 / §7.1 S6b/S7 完成段 |
| **D31** | **HOST-KILL 前必须 CommandLine re-verified**：S7-P2 杀 `pid=37672/31988`、P2b 杀宿主 `pid=24540` 均先复核命令行指向 `tunnel_svc.ps1` 再执行（`OK (D31 re-verified)`），不得按名泛杀 | 已锁定，落点 §4.2-S7 / §4.4 验收表 |
| **D32** | **PC 侧任务/StartUp 计数双口径**：① 根任务计数仅根路径口径（`ROOT(nonElev)`）；`TASKSCAN` 提权/非提权不可混比（提权 total=267 vs 非提权 190(P2)/189(P3)）；② StartUp 只数非隐藏文件（`desktop.ini` 排除且**永不触碰**；`mount-ecs-z.bat` 属 R4/D29 保留面）。S7-P1 `STARTUP-DRIFT count=2` 判红由本条化解（`blocked=1` 非实体故障）；P2b 行内 `expect 189/0` 为非提权期望，提权实测 `267/0` 按本条表述不判红 | 已锁定，落点 §4.2-S7 / §4.4 验收表 |
| **D33** | **挂载点契约 = ABSENT 优先（用户已批准）**：rclone+WinFsp 要求挂载点 **ABSENT**（WinFsp 自建 reparse point），**绝不预建目录**。四分支：ABSENT ⇒ 保持 ABSENT 直接交给 rclone；REPARSE ⇒ 健康检查分支不重复挂载；PLAIN 空壳 ⇒ 先删（记 `mp-empty-removed`）回到 ABSENT 再挂载；PLAIN 非空 ⇒ 逐项 `BLOCKER` + guard-exit，脚本绝不自动清理。实现见 `ecsmount.ps1` L316-334/L396 | 已锁定，落点 §3.5 契约 3 |
| **D34** | **G4 唯一 symlink ERROR 逐字豁免**：`rclone.log` 允许恰一条逐字 `symlinks not supported without the --links flag: /`，限 mount-start 后 60 s 内、恰一条；其余任何 ERROR 或超条数 ⇒ 红。实测：new 盒 P4 `rcloneERROR=1 d34ExemptOk=True`；old 盒 P4 同（零 connection lost） | 已锁定，落点 §6.4 / §7.1 建设 b1~b7 完成段 |
| **D35** | **connection lost 瞬态 ERROR 逐簇举证豁免**。触发事实：box3 P4 首跑 `rcloneERROR=7` 判红（`d34ExemptOk=False`）。豁免条件（须全部成立）：① errs[0] 独立满足 D34；② 其余全为 connection lost 类；③ >60 s 间隙分簇、每簇跨度 ≤60 s；④ 每簇对应 PC `ecstunnel.log` dial-exit→recovered 区间；⑤ mount-start 唯一且 pid=当前 owner；⑥ 末簇后 health-ok；⑦ G1/G2/banner 全 PASS；⑧ loopback ≤2 同 owner；**任一簇无证据 ⇒ fail-closed**。证据 `tmp\s05-d35-box3-20261121005200.txt`（两簇 n=4@00:24:56 / n=2@00:41:17 逐簇举证 + ecstunnel.log L222-238 逐字）；裁决后改造 p4.ps1 重跑 `allPass=True d35ExemptOk=True lbLimit=2` | 已锁定，落点 §6.4 / §7.1 建设 b1~b7 完成段 |

> **D1~D13、D15~D25、D28~D35 全部已锁定（D26/D27 编号在册、原文缺失，依用户裁决诚实登记）；D14 与 D20b 的「拉起者」均已结案为 `attribution UNAVAILABLE / UNRESOLVED`（不阻断、不指认实体）；D21 已裁决=「新架构接管后清除」并执行闭环**（D3/D4 于 2026-11-19 第 3 步只读扫描回报后裁决：D3 = b 降级迁移，D4 = 废除；**D7~D10 于 2026-11-19 第 4 步 S0 只读快照回报后由用户裁决**，四项全选推荐项；**D11~D12 于 2026-11-19 第 4 步 S1 新盒回报后由用户裁决**，两项全选推荐项；**D13 于 2026-11-19 第 4 步 S1 box3 门禁⑤归因回报后由用户裁决**，选推荐项「接受归因，判通过，继续旧盒 S1」；**D15 于 2026-11-19 第 4 步 S2 旧盒延迟终止回报后裁决**，用户答「根据项目需求你决定」⇒ 由我方选推荐项 a「判绿，D10 为权威口径」并立本条；**D16 于 2026-11-19 第 4 步 S3 旧盒 `MP-E` 实测 `ABSENT` 与设计稿字面不符回报后由用户裁决**，用户答「判绿，ABSENT 优于 PLAIN，回写设计稿」⇒ 立本条并完成 v1.7 回写；**D14 与 D17 于 2026-11-19 第 4 步 S4 完成后、S5 之前，由 `tmp\s04-fx-box3.ps1` 只读取证（22:10:44 `ExitCode: 0`）回报后由用户裁决**：D14 选「记 UNRESOLVED，继续 S5」⇒ 以 `attribution UNAVAILABLE / UNRESOLVED` 结案不阻断工程；D17 选「立 D17：基线改 12 + `OneDrive*` 入豁免面」⇒ box3 `$rootPreMap`=13 / `$rootPostMap`=12；**D18/D19/D20a/D20b/D20c 于 2026-11-20 第 4 步 S6-PRE 三盒只读取证（`tmp\s6pre-{old,new,box3}.txt`）与 D20b 两轮旧盒归因（`tmp\d20b-old.txt` / `tmp\d20b2-old.txt`）回报后由用户逐条裁决**：D18 选「以实测为准并回写设计稿」、D19 选「拆 S6a→S6b 串行」、D20a 选「认定门禁缺陷，S6a 可跑」、D20b 选「授权只读探针」（拉起者依 D14 记 `attribution UNAVAILABLE / UNRESOLVED`）、D20c 选「zombie_sweep 四件单列 HOLD，其余 34 项照常」；**D22 于 2026-11-20 第 4 步 S6a box3-P1 首跑判红 `RCLONE-RUNNING-1` 归因回报（坐实为 `C:\ops\trae_agent\ta_daemon.ps1` 的 remote-direct SFTP rclone，非挂载持有者）后由用户裁决**：选「GUARD 按实际判定」+「G1 判据细化（4 轮采样 + FUSE-VOL + CommandLine 语义）」，并选「先切窗口再回写」⇒ 立本条并完成 v2.1 回写；**D23~D32 于 2026-11-20 第 4 步 S6b/S7 执行与回报过程中确立**（D26/D27 原文缺失，依用户裁决「诚实登记缺失，继续回写」占位登记；D23~D25/D28~D32 语义以盘上回收件实测为权威，逐项证据见 §4.2「S6b 实测闭合」「S7 实测闭合」块）；**D33~D35 于 2026-11-20~21 第 5 步建设 b1~b6 执行与回报过程中确立，均已获用户批准**（D33 = 挂载点 ABSENT 契约；D34 = 唯一 symlink ERROR 逐字豁免；D35 = box3 P4 首跑 7 ERROR 逐簇举证豁免，裁决后改造 p4.ps1 重跑 `allPass=True`；逐条证据见上表 D33~D35 行与「建设 b1~b7 完成段」）；**D21 于 2026-11-21 只读探针两轮（`tmp\d21-probe-old-20261121030534.txt` / `tmp\d21-probe2-old-20261121030742.txt`）与风险回报后由用户裁决「新架构接管后清除」，四段执行全绿，见「D21 接管完成段」**），后续步骤**不得偏离**；如需变更须重新请示。**裁决总数：R1~R4（4）+ D1~D35（名义 35，D20 拆 a/b/c 计 3 ⇒ +2，共 37）= 41 项；除 D14、D20b 拉起者与 D26/D27（原文缺失、诚实登记）外全部已锁定**；**S0~S7 已全部完成 + 第 5 步建设 b1~b7 全部闭环**（S6a/S6b/S7 授权语已兑现，明细见下方完成段与「建设 b1~b7 完成段」）；**D21 遗留处置亦已闭环**（`\EcsSweep` Running pid=11724，旧 `pid=15504` 已停、四件已归档校验后删除，明细见「D21 接管完成段」）。
> **D14（已裁决 = `UNRESOLVED-ATTRIB`，用户于 2026-11-19 S4 后取证回报时选「记 UNRESOLVED，继续 S5」）**：box3 S1c 实测 `MP path=C:\网站架构设计` **`PLAIN entries=0`**，而 S0 为 `PLAIN entries=1 sig=433019503` 且 `.trae-sync` **sub=1 非空**（RK5 保护对象）⇒ 该非空目录在 17:36:23~19:03:15 之间消失。**D13 未覆盖此项**，S5 前必须先只读取证（`C:\ProgramData\ecsmount-archive\` 是否已有产物、卷影/回收站、`$MFT` 时点）再向用户请示，**不得擅自认定原因**。
> **D14 补充证据（S3 时点 20:51:38，第三时点）**：box3 `MP path=C:\网站架构设计` 已回到 **`PLAIN entries=1 sig=433019503`**、唯一子项 `.trae-sync` **`sub=0`（空）**。三时点串起来 = 17:36:23 `entries=1` + `.trae-sync` sub=1 **非空** → 19:03:15 `entries=0`（**目录本身整体消失**）→ 20:51:38 `entries=1` + `.trae-sync` sub=0（**目录壳被重建为空，内容未回来**）。可确证：`sig=433019503` 三处一致且与新盒一致 ⇒ 该名集签名就是 `{.trae-sync}`；消失对象 = 该目录及其内 1 个子项。**未取证项（不得归因）**：重建者身份与重建时间。取证骨架可复用 `tmp\s04-od-evidence.ps1`。

> **D14 终局取证（第四时点，2026-11-19 22:10:44，`tmp\s04-fx-box3.ps1` 只读载荷 `ExitCode: 0`，回收件 `tmp\s04-fx-box3-20261119.txt` 79 行）—— 重建时刻坐实、重建者身份归因不可得**：
> ① **重建时刻 = `SYNC created=2026-11-19 20:11:33 written=2026-11-19 20:11:33 accessed=2026-11-19 20:11:33`，`SYNC entries=0`，`attrs=Directory reparse=False`**；父目录 `MPROOT created=2026-11-19 09:18:06 written=20:11:33`、`entries=1`、唯一子项 `ENTRY kind=DIR name=.trae-sync sub=0`。四时点链闭合：17:36:23 `entries=1`+sub=1 非空 → 19:03:15 `entries=0` 整体消失 → **20:11:33 目录壳被重建为空** → 20:51:38 观测 `entries=1`+sub=0。
> ② **归因面 = `UNAVAILABLE`**：`SACL rules=0` ⇒ 明文 `SACL NONE => Security 4663 process attribution UNAVAILABLE; fail-closed: must NOT attribute`。`WINDOW from=2026-11-19 20:01:33 to=2026-11-19 20:21:33`（±10min）全维扫描：`TASKHIT total=1 scanned=174`（唯一命中 `QueueReporting`，`lastRun=20:10:10 result=0`，无因果）、`PROCHIT total=0 scanned=132`、`XMLHIT total=0`、`TS-OP unavailable`、`SEC4663 none-or-unavailable`、`SYS7045 none`。引用扫描：`REFTASK hits=0 scanned=174`、`REFSVC hits=0 scanned=218`、`REFRUN hits=0 keysPresent=4/5`。
> ③ **已排除清单（均有硬证据）**：全部 174 条计划任务、全部 218 个服务、注册表 Run/RunOnce、`tra_agent_daemon`（`XML created=written=2026-11-18 20:47:35`，窗口外未改写且不含 needle）、窗口内新装服务、窗口内被写 Tasks XML、窗口内新启进程（⇒ 重建者为长驻或已退出）、拆除工程自身（S3 载荷纯只读零写、S2 只按 exe 全路径+命令行特征精确杀 rclone）。
> ④ **唯一命中 needle 但不构成重建者**：`REFPROC pid=2740 name=rclone.exe mask=5` —— `lsjson` 只读无建目录能力；`--filter "- .trae-sync/"` **显式排除**该目录；`start=2026-11-19 22:07:09` 距重建近 2 小时；`mask=5` ⇒ bit0(`.trae-sync`)+bit2(`网站架构设计`) 命中而 **bit1(`C:\网站架构设计`) 未命中** ⇒ 操作对象是 **PC 侧远端路径**（`pc:/D:/网站架构设计`）而非 box3 本地挂载点。
> ⑤ **数据面零损失可举证**：PC 侧权威副本 `D:\网站架构设计\.trae-sync` **递归子项 1083 个完好**，`CreationTime=2026-11-16 12:34:25`、`LastWriteTime=2026-11-18 21:24:50`（早于本次工程 11-19 全部动作）；box3 挂载为 `--read-only`（R2）⇒ box3 不可能写过 `.trae-sync`。该目录性质坐实为 **Trae 云地协同同步目录**（`manifest-pc.json` / `manifest-ecs-<HOST>.json`×3 / `fleet-status.json` / `canary-*` / `ack-*` / `quarantine\<ts>\ecs-view\...`），**PC 侧是权威端**。
> ⑥ **附带发现（只读消费方，不属 §4.1 拆除范围，故不动、无需新授权）**：`TRA st=Running` `INFO lastRun=2026-11-19 22:07:07 result=267009 nextRun=2026-11-19 22:12:12` ↔ `RC pid=2740 start=2026-11-19 22:07:09`（**2 秒差**，5 分钟周期）⇒ **`tra_agent_daemon` 是那个周期性 `rclone lsjson pc:/D:/网站架构设计 --recursive --files-only --filter "- .trae-sync/"` 的发起者**。§2.2 未记录此类消费方，登记为已知观测，S5~S7 不得触碰。
> **用户裁决（2026-11-19，S4 完成后 / S5 之前请示）**：「记 UNRESOLVED，继续 S5」⇒ 本项以 **`attribution UNAVAILABLE / UNRESOLVED`** 结案，**不阻断 S5~S7**；不得在后续任何文档中把该重建归因于拆除工程或任一具体实体。RK5 缓解措施（同卷 `Move-Item` 原子改名不删除）继续有效。

> **D20b 取证段（旧盒 `zombie_sweep` 只读归因，两轮 `ExitCode: 0`，回收件 `tmp\d20b-old.txt` 139 行 + `tmp\d20b2-old.txt` 45 行）—— 驱动源坐实、拉起者归因不可得**：
> ① **可确证驱动源 = 常驻进程 `pid=15504`**：`PROC-MATCH pid=15504 ppid=25316 name=powershell.exe created=2026-11-18 08:42:12 cmd="C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\mnt\zombie_sweep.ps1`；两轮（`02:51:11` / `03:01:52`，间隔 10 分钟）均存活，`PROCM total=259 matchCount=1`（全表唯一命中）。
> ② **不可确证拉起者 = `attribution UNAVAILABLE`**：`PROC-PARENT lvl=1 pid=25316 GONE (absent from live table; pid may also have been reused)`；`C:\mnt` **无 SACL**；无 Security 4663 / Sysmon 7045 事件可查 ⇒ 依 **D14** 记 **`UNRESOLVED`，不指认任何实体**，不得在后续文档中把该进程的来源归因于拆除工程或任一具体主体。
> ③ **排除面（均有硬证据，非推测）**：
> - **非计划任务**：第一轮 `TASKXML scanned=259 totalHits=6`，6 条命中全是 `C:\mnt` pattern，恰为 §4.1 表内已 Disabled 的 6 条（`EcsMountWatchdog` / `PmountP` / `PmountUser` / `PSubstUser` / `RclonePMount` / `RclonePMountE`）；`zombie` pattern **零命中**，第二轮反向确认 `TASKZ scanned=259 zombieHits=0`。
> - **非 Run 键**：`RUN totalHits=0`（HKCU Run 在 SYSTEM 下 `ABSENT`；HKLM Run 仅 `AzureArcSetup` + `SecurityHealth`）。
> - **与 `E:\selfevo` 无关**：`SELF scanned=11 totalHits=0`，11 个文件逐个列名可复核范围 —— `canary_check.py`(7784B) / `canary_h03.json`(7856B) / `cleanup_agent.py`(7487B) / `defect_events.jsonl`(6567B) / `h08_shadow.json`(285B) / `h08_shadow.py`(6383B) / `knowledge_base.db`(16384B) / `research_pool.json`(13623B) / `sentinel_config.json.bak-H03-20261114-110919`(10327B) / `session_unifier.ps1`(1862B) / `__pycache__\canary_check.cpython-312.pyc`(8622B)。
> ④ **时间锚（仅时序事实，不构成归因）**：脚本 `mtime=2026-11-18 08:40:22` → 进程 `created=2026-11-18 08:42:12`，间隔 **110 秒**。
> ⑤ **源码与产物取证**：`SRC 2290B sha16=16a26ec2ab402a37 sha256=16a26ec2ab402a375cc2a37a60094f553fd25b93eba102aa2ca94824b9d4f482 mtime=2026-11-18 08:40:22 nonAsciiBytes=0 B64LEN=3056 LINES=31`，**无 CAP 标记 ⇒ byte-exact 完整回收**（全文 31 行，核心为 `while ($true) { ... Start-Sleep -Seconds 600 }` 并持 `FileShare::None` 独占锁）；`LOG path=C:\mnt\zombie_sweep.log bytes=7078 mtime=2026-11-20 02:54:04 totalLines=187`，尾部 12 行严格 10 分钟节奏（`[11-20 01:03:59] swept 1 zombie sshd` … `[11-20 02:54:04] swept 3 zombie sshd`）⇒ 坐实**常驻循环**而非周期任务；`LOCKREPROBE path=C:\mnt\zombie_sweep.lock bytes=0 mtime=2026-11-18 07:43:07 readable=False`。
> ⑥ **D20c 必要性由此证实**：`pid=15504` 活着 ⇒ 脚本 `Add-Content -Path $log` 会持续**重建** `.log`，且 `log>64KB` 时 `Set-Content -Path $log -Value ''` 会清空 ⇒ 若按原口径把四件一并删除，S6a 验收必见「已删项复活」的**假红**，污染 `blocked=0` 判据。故四件单列 `HOLD-S6a`，最终处置归 **D21（未裁决）**。


> **S6a 完成段（2026-11-20，三盒 P1/P2/P3 全部 `ExitCode: 0 Status: Success`）—— `C:\mnt` 清理已落地，零 BLK、零 CAP-REACHED、零 UNCLASSIFIED / MISSING / DRIFT**：
>
> | 盒 | 归档 ts | archived | deleted | remain | pushOk | blocked | G1 版本 |
> |---|---|---|---|---|---|---|---|
> | new | 20261120090153 | 10 | 7 | 10 | True | 1（旧 GUARD 判红，已由 D22-#3 裁决修正为「按实际判定」，非实体故障） | pre-D22 旧 G1 |
> | box3 | 20261120110403 | 9 | 8 | 9 | True | 0 | D22 新 G1（首跑判红后重跑通过） |
> | old | 20261120111616 | 34 | 36 | 7 | True | 0 | D22 新 G1（首跑即过） |
>
> **载荷与投递**：`tmp\s04-s6a-mnt-clean.ps1` 438 行 / 29562 B / 纯 ASCII / LF 行尾，为 P1/P2/P3 三段切片的**唯一源**（装配器 `tmp\assemble-s6a.ps1` 断言行数=438）；按 **D19 三段拆**逐段投递，每段独立 fail-closed、后段不信前段、重新比对硬编码白名单与 sha16；按 **裁决 #2** 装配器只注入目标盒白名单（`$wlArr = @{ '<box>' = $wl<Name> }`），发错盒即 `WL-COUNT-DRIFT` + `UNKNOWN-BOX` 双红。投递顺序按 **D6** 串行：新盒 → box3 → 旧盒。回收件（全部已落盘 `tmp\`，S4 缺口未复发）：`s04-s6a-new-p{1,2,3}-20261120.txt`、`s04-s6a-box3-p{1,2,3}-20261120.txt`（含首跑判红件 `s04-s6a-box3-p1-20261120.txt`）、`s04-s6a-old-p{1,2,3}-20261120.txt`。
>
> **关键门禁实测**：
> - **new**：P1 `WL parsed=17` / `CLS-LIVE count=17` / `PLAN AD=6 AO=4 DN=1 archBytes=69629` / `PLANFILE bytes=410 lines=15 sig=cfb4d0383f1efcc3 readback=833b2876c904f366`；P2 `PV-SUM kindOf=11 blocked=0 gate=True` / `ARCHLIST count=10 mismatch=0` / `MANIFEST bytes=1452 lines=14 sha16=b3b54948e9d9acbe` / `XFER rc=0` / `PUSHOK True`；P3 `DELSUM deleted=7 failed=0` / `POST-ENT count=10 expect=10` / `POST-NAMEDIFF count=0` / `ARCH-POST sig=13:69629`。PC 侧只读复核 8/8 全绿。
> - **box3**：P1 `PLAN AD=7 AO=2 DN=1 archBytes=407861` / `PLANFILE bytes=343 lines=14 sig=34ce3fb7f188a01a readback=17f6c053ee66cdaf`；P2 `MANIFEST bytes=1282 lines=13 sha16=997ce72f911e9581` / `ARCHLIST count=9 mismatch=0` / `PUSHOK True`；P3 `DELSUM deleted=8 failed=0` / `POST-ENT count=9 expect=9` / `ARCH-POST sig=12:407861` / `TBL` 两项 Disabled / `GUARD ABSENT ok=True`。**D8 兑现**：`D8-CONF known_hosts_file=[C:\mnt\known_hosts]` + `D8-KH exists=True sha16=b009cb50698bc58b expect=b009cb50698bc58b`（前后一致，原地保留）。box3 未动项（留给 S6b）：K5 三件、K8 `known_hosts`、AO 两份 `rclone.conf.bak-20261119-084401-{system,user}`、SW `tunnel_watchdog.{lock,log,ps1}`。
> - **old**：G1（D22）首跑即过 `RCLONE-SAMPLE rounds=4 counts(cim/gp)=0/0,0/0,0/0,0/0 distinct=0 bad=0` + `LOCAL-HOLDER count=0` + `FUSE-VOL count=0` + `CFREE bytes=181587464192`；G2 42/42 全过、七类 TALLY 全 `match=True`；G3 `ARCHLIST count=34 mismatch=0 ok=True`；G4 `XFER rc=0` + `REMOTE-LSL rc=0`(3984 B) + `PUSHOK True`，PC 侧本地重算三方一致（`bytes=3984` / `PC-SHA16=c1a2d06800f09734` / `PC-LF=38`）；P3 `PLANFILE lines=39 sigGot=sigExp=fc2147cfc3e1bf3f match=True` / `AVLIST count=34 mismatch=0` / `DELSUM deleted=36 failed=0`（36 = 34 AD + 1 DN + extra `E:\rc-cache-e`）/ `POST-ENT count=7 expect=7 expSet=7` / `POST-NAMEDIFF count=0` / `ARCH-POST sig=39:2742412` / `TBL` 6 项全 Disabled / `GUARD RcloneZMount st=ABSENT touch=NONE zmArt=0 ok=True` / `S6A-DONE box=old deleted=36 archived=34 remain=7 pushOk=True blocked=0`。
>
> **old 盒留存 7 项 REM 明细（= KEEP×3 + HOLD×4，与 D20c 口径逐字一致）**：K5 `ecs2pc_key` 399 B / `63d44fb05da9bd39`；K5 `ecs2pc_key.pub` 92 B / `c04d9d83e3f68c51`；K5 DIR `rclone` `sig=1:85647872`；HS `zombie_sweep.lock` 0 B / `ERR`（独占）；HS `zombie_sweep.log` 8978 B / `fb35a427a59b08d9`；HS `zombie_sweep.ps1` 2290 B / `16a26ec2ab402a37`；HS `zombie_sweep.ps1.bak-20261118074500` 1283 B / `ea16c5cb233aae5b`。
>
> **PC 侧归档落地**：`tmp\s6a-old-20261120111616\manifest.txt`（3984 B / sha16 `c1a2d06800f09734` / 38 LF / 首行 `=== S6A ARCHIVE MANIFEST box=old ts=20261120111817 host=IZX9903XDSBI7MZ ===`）；new / box3 同理各一份。安全硬规则第 4 条「备份先于写入」由 G3（盒内归档 sha16 一致）+ G4（manifest 推送 PC 并远端 lsl rc=0）两道共同兑现。
>
> **两项实测与设计稿字面不符，均已归因坐实为「非故障」，按 D14 原则记录不阻断**：
>
> 1. **`ROOTNOW ... expect-D17=` 口径接线缺陷（三盒均 `drift≠0`，载荷自标 `(non-blocking)`）**
>
>    | 载荷 | 行 | 统计对象 | old 实测 |
>    |---|---|---|---|
>    | `tmp\s04-s5-mp-archive.ps1` | L207-209 `$rootNow = @(Get-ScheduledTask -TaskPath '\')` | **根计划任务数** | `ROOTNOW count=45 expect-D17=45` ✅ |
>    | `tmp\s04-s6a-mnt-clean.ps1` | L410-411 `GetFileSystemEntries('C:\')` | **`C:\` 根文件条目数** | `ROOTNOW count=37 expect-D17=45`（`drift=-8`） |
>
>    S6a 复用了 S5 的 `ROOTNOW ... expect-D17=` 字样但**换了统计对象**，仍拿 D17 的「根任务数」基线去比「根目录条目数」⇒ `drift` **无意义**，非真实丢失。old 盒根任务数的权威核验在 S5 已 `match=True`，S6a 侧 `TBL` 6 项全 Disabled、`GUARD` ABSENT `ok=True` 独立佐证任务面未被误动；new / box3 的 `16 vs 12 drift=+4` 同因。**处置**：记为载荷标签接线缺陷，**不改 D17 基线、不阻塞验收**，S6b/S7 载荷不得再复用该字样承载目录计数。
>
> 2. **`ARCH-POST sig` 的 bytes 大于 P1 `archBytes`（仅 old 盒，+8）**
>    - 源 L219 `archBytes` 仅在 `$flen >= 0` 时累加 ⇒ **只统计 AD/AO 的文件长度**；DIR 项（old 的 `mp-test` / `pcweb`）`$flen = -1` 不计入。
>    - 源 L407 `ARCH-POST` 用 `Dir-Sig` **递归**统计归档目录 ⇒ old：32 文件 + 2 顶层目录 + 5 嵌套条目（合计 8 B）= `39:2742412`，而 P1 `archBytes=2742404`。
>    - **交叉验证**：new / box3 无 DIR 类 AD 项 ⇒ `sig bytes == archBytes`（new `13:69629`、box3 `12:407861`）逐字相等，证明差异来源就是 DIR 递归计数，非数据增减。

> **S6b/S7 完成段（2026-11-20，S0~S7 拆除全部闭环）—— 一切引用值以盘上回收件实测为权威，逐项明细见 §4.2「S6b 实测闭合」「S7 实测闭合」块，此处只记结论与裁决落点**：
>
> - **S6b（new/box3 各 P1/P2/P3 六段，old 盒仅 PRE 空动作）**：载荷 `tmp\s04-s6b-migrate.ps1`（36995B/514 行）。P1 建降级新脚本 3107B/75 行（new sha256=`2a8897c139579cbd…`、box3=`28592b909ec968b5…`，`NEW-H4 level2 removed (D3/D23)`，§5.1 唯一显式例外兑现）；P2 任务 Action 改指 `C:\ProgramData\ecsmount\`（XML-DIFF 仅 L37 一行，nonArg=0），旧 watchdog 仅 STOP 一次（D24）；**new-P2 判红件**（`ExitCode: 4 blocked=1`，`NEW-PATH-PROOF` needle 端口占位为空 ⇒ **载荷证明串装配缺陷，非单纯时序**）由 P3 `REV-P3 startedLine=True newLogBytes=88` 复核闭合；box3-P2 `PROOF#1` 一次通过（needle port 2224）。P3 归档+推送+删旧三件：`DELSUM 3/0`、`MNT-POST` new=7 / box3=6 `match=True`、`REM-MATCH 0/0`、`TASKROOT 12/12 drift=0`（D17）；PC 侧 manifest `tmp\s6b-new-20261120160935\manifest.txt`（452B/6 行 `c5d2850ab16daecb`）、`tmp\s6b-box3-20261120161237\manifest.txt`（453B/6 行 `9a8f03740f0bb932`），`PUSH/REMOTE-LSL rc=0`。old 盒 PRE 坐实 TW 三件+任务全 ABSENT（本稿无旧盒 TunnelWatchdog 设计），`MNT=7 match`、`TASKROOT=45`，零投递。新路径 lock `readable=False` 属新 watchdog 独占预期态（D19/D20a 口径），`REV-P3 newLockReadable=False` 不判红。
> - **S7（PC 侧 P1/P2/P2b/P3 四段）**：回收件 `tmp\s04-s7pc-{p1,p2,p2b,p3}-20261120.txt`。**P1** 只读归档 24 件/755730B（manifest 1687B/25 行 `e2187659b48e6411`，`tmp\s7arch-20261120171233`），`blocked=1`（STARTUP-DRIFT count=2）由 **D32** 化解；SSH-CENSUS 5 件按 **D28/D30** 分类（43368/25120 NOTOUCH-LEGACY、36872 TUNNEL-2222-BYD30、21952/33076 TUNNEL-2223/2224）。**P2** 非提权 `blocked=8` 全部为权限边界红件（EcsTunnel 注销「拒绝访问」、ssh 36872 `Access denied`、连带 ROOT/TASK/RESPAWN 漂移）；**诚实登记**：P2 DONE 汇总行 `tasksUnregistered=3` 是载荷汇总口径，逐行证据 EcsTunnel 注销失败（P2b 才完成），**以逐行为准**。**P2b** 提权 `blocked=0`：EcsTunnel unregister OK ABSENT、HOST-KILL 24540（D31）、SSH-KILL 36872（`cmdLen=301` 坐实 D30）、43368/25120 `cmdLen=251/202` 不含转发语义 ⇒ SPARE 坐实（D28）、60s 三任务 ABSENT、`TASKSCAN total=267 tunnelHits=0`（提权口径，D32；行内 `expect 189/0` 为非提权期望，不混比）、`ROOT-NOW=38 expect=38`（`WARN ROOT-PRE-UNEXPECTED got=39 want=26` 属第三方自注册，cf D17，非阻断）、D29 三份 backup 原地、`SRC-STATIC 14/14`。**P3** 非提权 `blocked=0 deletedFiles=14 deletedDirs=4`：GATE-A/B/C 全过（14 件 sha16 全 MATCH；**6 件 TEMP 日志 GATE-C 时点已 ABSENT「already gone」，非本载荷所删**，`logPlanCount=0` ⇒ `planLogs=0/6`，诚实登记）；POST 三目录 ABSENT、`PCMNT=8`（R4/D29）、`desktop.ini PRESENT`（D32 永不触碰）、sshd sha `99f373a06dfa706f` 一致（R3）、RUNKEY 0、RCLONE-ALIVE=1（R4）、SSH-NOW=2（D28 遗留）、三端口 localConns=0、归档目录 kept files=24。
> - **红线与遗留**：R3/R4/D28/D29/D32 全守。遗留登记 = ① D21 未裁决（`HOLD-S6a` 四件 + `pid=15504` 不得触碰）；② D26/D27 原文缺失（诚实登记）；③ PC 遗留 ssh 43368/25120（D28 不动）；④ PC StartUp `mount-ecs-z.bat` 与 `C:\mnt` 8 件（R4/D29/D32 保留）。后续 §5 建设计需另行授权。（v2.3 注：建设授权已获，b1~b7 全部闭环，见下方完成段）（v2.4 注：D21 已裁决「新架构接管后清除」并执行闭环，遗留①解除，见「D21 接管完成段」）

> **建设 b1~b7 完成段（2026-11-20~21，第 5 步建设全部闭环）—— 一切引用值以盘上回收件实测为权威**：
>
> - **终态**：三盒唯一脚本 `C:\ProgramData\ecsmount\ecsmount.ps1` **17621B sha16=`d0ab0d8d0c26b81a` nonAscii=0**（权威源 `deploy\ecsmount.ps1` 同值）、唯一任务 `\EcsMount`（SYSTEM / BootTrigger PT0S / IgnoreNew / RestartOnFailure 999×PT1M / 无 repetition interval）。PC 侧 `deploy\ecstunnel.ps1` + `\EcsTunnelGuard`（三隧道 2223/2224/2222 全通；ACL 隐藏三判据见 §5.2 注记）。
> - **P4 验收（三盒全绿，各 PUSH 5 件 `pushOk=True`）**：
>
>    | 盒 | 回收件 | 窗口 | owner pid | G4 | TASKROOT | 结果 |
>    |---|---|---|---|---|---|---|
>    | new | `tmp\s05-new-p4-20261120235343.txt` | `firstMountReady=2026-11-20 23:18:55` windowMin=35 | 9232 | banner×3 OK、loopback=1、`rcloneERROR=1 d34ExemptOk=True`、guard-exit=0、mount-exit255=0 | 12 | `allPass=True` |
>    | box3 | `tmp\s05-box3-p4-20261121005213.txt` | `00:02:07` windowMin=50 | 3356 | banner×3 OK、loopback=2、`rcloneERROR=7 d34ExemptOk=False` ⇒ **D35** 两簇 n=4@00:24:56 / n=2@00:41:17 逐簇举证 `d35ExemptOk=True lbLimit=2` | 12 | `allPass=True` |
>    | old | `tmp\s05-old-p4-20261121012908.txt` | `00:59:03` windowMin=30 | 28928 | banner×3 OK、`rcloneERROR=1 d34ExemptOk=True` **零 connection lost**、TW ABSENT（expected，D23）、DEP PSubstUser=Disabled D-volumeOk=True | 45 | `allPass=True` |
>
>    三盒 G1 均 `st=REPARSE entries=174 rootAll=174 rootVisible=174 nameSig=809864364`；G2 五维全中（`bytes=7760 / mtime=2026-11-18 19:04:00 / first16hex=7b0a20202276657273696f6e223a2022 / sha16=bc8f376ea27ec9d0 / parent=17`）。box3 首跑（`-003212`）FAIL 7 ERROR ⇒ D35 裁决后改造 p4.ps1 重跑 PASS；D35 逐簇举证件 = `tmp\s05-d35-box3-20261121005200.txt`（ecstunnel.log L222-238 逐字：三隧道齐断 00:24:56~00:25:01→00:26:03/04 恢复；box3 单断 00:40:00→00:41:43 恢复；mount-start pid=3356 恰一次 00:02:03；health-ok round 10..80 末 00:45:17）。
> - **终 diff**：三盒均 `exit 0`（box3/old 用 `-D13Evidence`，证据 `tmp\s05-d13-box3-20261121001509.txt` / `tmp\s05-d13-old-20261121013326.txt`，见 §6.5）。
> - **D21 面零触碰取证**：`zombie_sweep.ps1` 2290B sha16=`16a26ec2ab402a37`、`.bak` 1283B sha16=`ea16c5cb233aae5b` 前后一致；常驻进程 `pid=15504` 未动；log 12094→12208B 为常驻自追加（我方零写 `C:\mnt`）。
> - **工程教训四条（不得重犯）**：① G2 真值路径是 `deploy\trae_agent\ta_config.json`，**不是 `backend`**；② userId / 导出 XML 须归一化后再 diff（导出 XML `<UserId>` 为 SID 形式）；③ 读他进程持有的日志须 `FileShare ReadWrite` 共享读；④ `Run-Rclone` 用 `ProcessStartInfo` + 事件队列 drain stdio，避免 EAP 把 stderr 升级为终止错误。另：`Get-Process` / `Get-ScheduledTask` 返回 null ≠ 不存在（须 CIM 与异常语义核实，见 §5.2 EcsTunnelGuard 注记）。
> - **口径登记**：三盒 G1 `rootVisible=174` vs §6.0 PC 侧 visible=173 字面不符，以 `rootAll=174` 为权威（见 §6.0 登记，成因未坐实不杜撰）。
> - **证据索引**：s05* 回收件共 **77 件**（`deploy\tmp\` 下），关键件如上表；receipt/census 件全部推送 PC 且远端 `lsl` 逐件一致。

> **D21 接管完成段（2026-11-21，遗留处置闭环）**：用户裁决「新架构接管后清除」，四段投递旧盒 `i-2zebz5dnx9903xdsbi7m` 全 `ExitCode: 0 Status: Success`（可观测输出为证，非 InvokeId）。
> - **P1 接管件建设**（ts=`20261121042224`）：部署 `C:\ProgramData\ecsmount\zombie_sweep.ps1` **3077B sha16=`e466d59faa84a9e2` sha256=`e466d59faa84a9e2b49e2716462cce3343c4548a9fdab8b26e00f4bf64f7cfe7` nonAscii=0**（权威源 `deploy\zombie-sweep.ps1` 同值）；清扫语义与旧件同款：600s 循环、CommandLine 匹配 `\s-[Rz]\s*$` 的 `sshd.exe`、age>5min、conn=0 才杀，**2222 Listen 持有者（tunnelPids）绝对保护**，从不触碰 rclone；`Global\EcsSweepGuard` mutex 单实例 + 0B lock + 4MB×3 log 滚动 + 每轮 `sweep-round killed=N candidates=M protected=<pids>` 心跳。任务 `\EcsSweep` 仿 `\EcsMount`（SYSTEM S-1-5-18 / BootTrigger / IgnoreNew / PT0S / RestartOnFailure 999×PT1M），注册后 **CK 17 项全 True**，`TASKXML bytes=2862` 存 `C:\ProgramData\ecsmount\ecssweep-task.xml`。实测：`sweeper-start pid=11724`@04:22:27、首轮 `sweep-round killed=1 candidates=4 protected=9612`@04:22:28（**清扫有效性实证**）、`PROTECT-2222 ok=True`、`TUNNEL listen=2 owners=9612`（IPv4+IPv6 同 owner）、`MOUNT-OWNER pid=28928` 前后不变、LEGACY-UNTOUCHED（四件+pid=15504 零触碰）、`ROOTPOST=46` `ROOTDIFF added=[EcsSweep] removed=[]`（基线 45→46，D17 口径仅新增本任务）。
> - **P2 停旧进程**（ts=`20261121042255`）：D31 杀前 CommandLine re-verify（`cmdLen=145` 与探针一致）后才 `Stop-Process pid=15504`；即时 `stillAlive=False` + **60s 复查 `count=0` 无 RESPAWN**（D10 权威口径）；旧锁 `C:\mnt\zombie_sweep.lock` `readable=True bytes=0`（句柄已释放）。
> - **P3a 归档推送（只归档不删，D19 风险分离）**（ts=`20261121042419`）：盒内归档 `C:\ProgramData\ecsmount-archive\d21-zombie-old-20261121042423\` 四件 + `manifest.txt`（370B/4 行）；5 件 `rclone copyto` 推送 PC `deploy\tmp\d21-archive\` 全 `PUSH rc=0`、`REMOTE-LSL rc=0` 字节逐件符、PC 侧 sha256 交叉校验 **`bad=0`**。四件全 sha256：`zombie_sweep.ps1` 2290B=`16a26ec2ab402a375cc2a37a60094f553fd25b93eba102aa2ca94824b9d4f482`、`zombie_sweep.ps1.bak-20261118074500` 1283B=`ea16c5cb233aae5bf9b9d2f3a2236b5696dd1f097e3aa40ea72f33af2e68196d`、`zombie_sweep.log` 12854B=`de2eb7a456a4371167ce8cc658039a64c8a55c902a0a8f46ab439b616a3f3f0a`、`zombie_sweep.lock` 0B=`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`。**口径登记**：log 12854B 较探针时点 12588B 增长，系旧进程存活至 P2 期间自追加（最后写入 04:15:20），以 P3a 时点实测为准，非指纹漂移。
> - **P3b 校验后删除（后段不信前段）**（ts=`20261121042602`）：四件 sha256 重验 `shaMatch=True` + 远端在场重验 `REMOTE-PRESENCE ok` 全过才 `Remove-Item`；四件 `gone=True`；`MNT-POST count=3 names=[ecs2pc_key,ecs2pc_key.pub,rclone]`（KEEP×3，旧盒 `C:\mnt` 终态与 D5 保留面对齐）；隧道 owners=9612 / 挂载 pid=28928 / ROOT=46 无回归。
> - **红线与归因**：R3（sshd_config）/ R4（PC rclone 41156、PC `C:\mnt` 8 件、`mount-ecs-z.bat`）/ D28（PC ssh 43368/25120）与旧盒 39 条业务任务全程零触碰；`pid=15504` 拉起者归因保持 `attribution UNAVAILABLE / UNRESOLVED`（D20b，不指认实体）。
> - **证据索引**：只读探针 2 份 `tmp\d21-probe-old-20261121030534.txt` / `tmp\d21-probe2-old-20261121030742.txt`；载荷 4 份 `tmp\d21-p1-takeover.ps1`（14959B）/ `tmp\d21-p2-stoplegacy.ps1`（4967B）/ `tmp\d21-p3a-archive.ps1`（5263B）/ `tmp\d21-p3b-delete.ps1`（6510B）；stdout 回收件 4 份 `tmp\d21-p1-old-20261121042220.txt` / `tmp\d21-p2-old-20261121042251.txt` / `tmp\d21-p3a-old-20261121042419.txt` / `tmp\d21-p3b-old-20261121042557.txt`；PC 归档 `deploy\tmp\d21-archive\`（四件+manifest）；接管件权威源 `deploy\zombie-sweep.ps1`。

**ecstunnel.ps1 sha16 基线补登记（2026-11-21，据《隧道开发项目完整度检查报告-20261121.md》§5.1 缺口①销项）**：PC 隧道守护脚本权威源 `zhuxiang-jiu\deploy\ecstunnel.ps1` 与 PC 部署件 `C:\ProgramData\ecstunnel\ecstunnel.ps1` 双侧实测 **7959B / sha256=`b336f59622fa16892d19c0f86e859b689c1348244f04e701b5d1953c4909d44d`（sha16=`b336f59622fa1689`）**，逐字节一致，与部署回执 `s05-pcguard-p1:3,8` 相符。自此与 `ecsmount.ps1`（sha16=`d0ab0d8d0c26b81a`）、`zombie-sweep.ps1`（sha16=`e466d59faa84a9e2`）同列基线；`.trae/skills/ecs-pc-mount/SKILL.md`「PC 侧单守护」条目同步登记。本段为纯追加 dated 注记，不改写历史、不升版本号、不触碰任何运行中任务/进程；写入前设计稿 sha256=`FB2448FF583B5C9AEF86924524C4FC0EF4D77697E1B8FF0AC14BBCE4A43B2580`；两文件改前备份登记于 `deploy\tmp\ecsmount-redesign-20261119.md.bak-20261121-sha16reg` 与 `deploy\tmp\SKILL.md.bak-20261121-sha16reg`（tmp gitignore）。

---

## §8 风险与回滚

### 8.1 风险登记

| # | 风险 | 概率 | 影响 | 缓解 |
|---|---|---|---|---|
| RK1 | 停用任务时误伤旧盒 39 条业务任务 | 中 | **高**（业务中断） | §4.0 精确按名 + S0 全量快照 + 门禁⑤ 逐条比对 |
| RK2 | 按进程名泛杀 rclone，误杀 `RcloneZMount`（R4 排除项） | 中 | 高 | §4.2-S2 按 exe 全路径 + 命令行特征匹配 |
| RK3 | `--read-only` 静默打断 ECS 侧写挂载面的自动化 | 低（原 **中高**，扫描后下调） | 高 | §5.0 依赖扫描**已完成**（三盒主扫 + 旧盒补扫全部 `ExitCode: 0`），**fail-closed 判据未触发** —— 无任何任务或 `C:\mnt` 脚本以挂载路径为消费方；门禁③ 双向证明 |
| RK4 | 废 `D:` subst 打断硬编码 `D:\` 的消费方 | 低（原「中」，扫描后下调） | 高 | §5.0 扫描**已完成**：新盒/box3 `TASKHIT-COUNT total=1`（唯一命中是 `SubstD` 自身）⇒ 零外部消费方；旧盒 23 条 `D:\` 命中**全部指向真实 `botdata` NTFS 80G 盘**，与 subst 无关 ⇒ **D4 已裁决废除**（见 §7 / §7.1） |
| RK5 | `.trae-sync` 归档时数据丢失（box3 sub=1 非空） | 低 | **高** | 同卷 `Move-Item` 原子改名，**不删除**，可原名回滚 |
| RK6 | 卸载挂载失败 → `C:\网站架构设计` 非 ABSENT → 新挂载起不来 | 中 | 中 | 门禁①前置探针 `Probe-Dir`；非 ABSENT ⇒ `BLOCKER kind=DIR` + exit 1，**脚本绝不自动清理残留** |
| RK7 | VFS 缓存未释放导致 `rc-cache` 半删除 | 中 | 低 | §4.2-S6 前置：先确认 rclone 进程已终止 |
| RK8 | WinFsp 三版本差异导致行为不一致 | 低 | 中 | D1 记为已知偏差；门禁①② 用同一基准值卡三盒 |
| RK9 | Cloud Assistant Output 超 24576B 被截断 → 假红/假绿 | 中 | 中 | stdout ≤18432B；大日志只取尾部；只认 `ExitCode: 0` |
| RK10 | PC 单守护切换期间三盒隧道全断 | 低 | **高** | §5.3 建议放在至少一台 ECS 验收后；切换前先起新守护再停旧任务（重叠窗） |
| RK11 | 隧道端口变更导致 known_hosts 失效 | — | 高 | §3.6/§5.2 明确 **2222/2223/2224 不变** |
| RK12 | 大文件（>1MB）高频整文件重写触发历史清零事故 | 低 | **高** | 遵循 p-drive-dev 铁律：用追加或分段；回写必须 `--inplace` |

### 8.2 回滚设计

**备份先于写入**（安全硬规则强制项）：任何覆盖式落盘前先备份，**且备份路径必须记录**，否则「不正确则回滚」无从执行。

| 层级 | 备份物 | 位置 | 回滚动作 |
|---|---|---|---|
| L1 任务面 | S0 全量任务快照 XML | PC 本地归档 + 盒上 `%TEMP%` | `Register-ScheduledTask -Xml` 逐条还原；先 `Enable` 回原 State |
| L2 挂载点 | `C:\网站架构设计`（含 `.trae-sync`） | `C:\ProgramData\ecsmount-archive\mountpoint-<box>-<ts>\` | `Move-Item` 原名移回 |
| L3 脚本面 | `C:\mnt` 归档的 39 项 | `C:\ProgramData\ecsmount-archive\mnt-<box>-<ts>\` | 逐项 `Move-Item` 回 `C:\mnt` |
| L4 新脚本 | `ecsmount.ps1` / `ecstunnel.ps1` | PC 本地为唯一权威源 | 重新投递（三盒同一 sha256） |
| L5 PC 隧道 | `EcsTunnel{,2,3}` XML + vbs + `tunnel_svc.ps1` | PC 本地归档 | 重新注册 + 还原 vbs |
| **不备份** | `rc-cache\` / `E:\rc-cache-e\` | — | 可重建数据，直接删（RK7 前置已控） |

**回滚触发条件**：门禁①-⑤ 任一红，或观察窗内出现 `badbanner` / 业务报错。
**回滚后必须重跑 S0 快照比对**，确认盒上状态与拆除前逐条一致，才算回滚完成。

### 8.3 不可回滚项（明示）

- `rc-cache` / `E:\rc-cache-e` 删除后不可回滚（可重建，无数据价值）
- 已 Unregister 的任务若 XML 未导出成功则不可回滚 ⇒ **S0 必须先确认导出成功再进 S1**

---

## §9 范围排除（本稿与本任务一律不触碰）

| 排除项 | 依据 | 具体对象 |
|---|---|---|
| **RcloneZMount 全家** | R4「本次不动，只做三盒 ECS 侧」 | 任务 `RcloneZMount`；脚本 `C:\mnt\zmount.ps1`、`C:\mnt\zmount.vbs`；挂载点 `C:\mnt\ecs`（volname `ECS_Eshare`）；日志 `%TEMP%\rclone-mount.log`（109097B，mtime 2026-11-19 11:14:12，尾部 12 行全 ERROR＝`wsarecv forcibly closed`×10 + `Statfs failed: not supported with shell type "cmd"`×3）；远端 `sftp://pcshare@39.107.43.149:22//E:/网站架构设计PC` |
| **PC 侧 `C:\mnt` 目录** | 承载 R4 排除项 | 与 ECS 侧同名但语义完全不同，**不得删除** |
| **`sshd_config`** | R3「暂不改，先观察」 | `C:\ProgramData\ssh\sshd_config`（现无 `MaxSessions` / `MaxStartups`；SSHD-EST total=24 全回环） |
| **系统代理设置** | 用户挂起议题① | 一切代理相关改动 |
| **ChatGPT 桌面版 0x80073D28** | 用户挂起议题② | 安装报错排查 |
| **`security-hard-coded.md`** | 安全硬规则：人工维护，回路永久只读 | `d:\网站架构设计\.trae\rules\security-hard-coded.md`（改写会抛 `PermissionError`，checksum 漂移判 `tampered`） |
| **旧盒 39 条业务任务** | 与本任务无关 | channels-bot-keepalive-douyin/channels、UBTS×8、zx-auto-release、zx-sv73-*、tra_agent_daemon、tra_deploy_v36、tra_v36_verify、tra_hash_fill、SelfEvoCleanupAgent、SessionUnifier、RustDeskServer、PostgreSQL Analyst Agent×2、voice-health-agent、zyjiu-certbot-renew、CanaryH03Check、H08ShadowCheck、Embed/OCR/Omni/VisualSearch/UBTS Graph Service(Disabled)、Edge/OneDrive 系统任务 |
| **rclone.conf 内容统一** | 三盒 conf 本就不同且均可用 | 只校验「四键非空」，不强行统一（旧 161B `3944edc3d260c533` / 新 157B `98fc08ff6dbdae5f` / box3 198B `7597658294229642`，box3 唯一含 `known_hosts_file`） |
| **WinFsp 版本统一** | **不做**（D1 已裁决：三盒 SxS 版本各自保持现状，记为已知偏差） | 见 §7.1 D1 |

---

## §10 文档收尾

### 10.1 后续须同步更新的规则/技能文档（todo n7）

| 文件 | 改动 |
|---|---|
| `d:\网站架构设计\.trae\rules\p-drive-dev.md` | 挂载点 `P:` / `D:` → `C:\网站架构设计`；标题「P盘开发规范」语义须改写；「禁用挂载路径」铁律保留但更新路径示例 |
| `d:\网站架构设计\.trae\skills\ecs-pc-mount\SKILL.md` | 挂载点、任务名、脚本路径全部按本稿 §3 更新；反模式清单（`rep-interval=PT1M`+`IgnoreNew`、无 Trigger 僵尸任务）写入「禁止模式」章节 |
| `d:\网站架构设计\.trae\rules\security-hard-coded.md` | **不改**（永久只读） |

> ✅ **同步已完成（2026-11-21，v2.4 收尾，todo n7 闭环）**：① `p-drive-dev.md` 已改写为「ECS 挂载卷开发规范（C:\网站架构设计 只读挂载；写入一律走 pc: 远端直连）」——新增「新架构现状」段（唯一脚本/任务指纹、\EcsSweep 接管件、D5 保留面、R4/D28 红线、D33 禁预建），7 条铁律全保留，旧 P: 时期报错串标注「历史实测（未在新挂载点复现验证）」；② `ecs-pc-mount\SKILL.md` 已按 §3/§5 重写（canonical 命令行与 §3.3 旗标集一致、脚本行为要点、PC EcsTunnelGuard ACL 隐藏三判据、旧盒 \EcsSweep 专属段），新增「禁止模式」6 条（PT1M+IgnoreNew、无 Trigger 僵尸任务、预建挂载点违 D33、挂载路径写删、触碰 \EcsMount/\EcsSweep 与红线、复活旧体系），references 旧体系转录标注「仅取证参考不得据此建设」；旧「Add a new ECS box」流程因设计稿未覆盖第四盒扩展而移除，改为「范围」段（新增盒须先更新设计稿并获授权）；③ `security-hard-coded.md` 未触碰。两文件改后已逐项核对 sha16/任务名/路径与本稿一致。

> ✅ **同步完成登记（2026-11-21，v2.3 → v2.4 架构同步收束 · 旧隧道残留清理命令生成）**：三盒新隧道已统一为 `C:\网站架构设计` 只读目录挂载（rclone SFTP + WinFsp，唯一任务 `\EcsMount` + 唯一脚本 `C:\ProgramData\ecsmount\ecsmount.ps1`），旧隧道体系（`W:` 盘符 / `P:`/`D:` subst / `C:\mnt\pcweb` / `E:\网站架构设计`）已在 S0~S7 全部拆除并由新隧道替代。**用户铁律（2026-11-21）：不得修复旧隧道，一切以新隧道 `C:\网站架构设计` 为准。** 残留盘点：`ta_config.json`（v3.12.0）尚存三处 `W:` 引用——顶层 `ecs_p_root="W:\"`、旧盒 `hosts.IZX9903XDSBI7MZ`（`ecs_p_root="W:\"` + `mount_require_letters=["W:"]`）、`mount.require_letters=["W:"]`；此即旧盒 manifest 自 2026-11-19 19:24 STALE 的根因（`ta_probe.ps1` 按盘符查 `W:` 必 `FAIL drive_letter_missing`，host 键存在即覆盖顶层，新盒/box3 因 host 节已对齐故不受影响）。另有 `ta_probe.ps1` L179 硬编码回退 `@('W:')` 为潜在残留（配置清理后不可达）。**关键保护耦合**：`ecsmount.ps1` L41-47 硬编码 §6.0 基线（bytes/mtime/sha16），`Invoke-SelfCheck` 失败即 `guard-exit reason=selfcheck` 拆挂载——故清理 `ta_config.json` 必须同步更新脚本基线并三盒投递，否则下次重挂将击穿新隧道。具体清理操作命令（含新隧道保护前置/后置门禁、基线同步、回滚）已生成于 **§10.3**，**待授权执行；本次仅生成与登记，未执行任何清理或配置变更**。

### 10.2 本稿状态

| 项 | 值 |
|---|---|
| 版本 | v2.4（D21 裁决「新架构接管后清除」执行闭环回写，S0~S7 拆除 + 第 5 步建设 + D21 遗留处置全部闭环） |
| 日期 | 2026-11-21 |
| 状态 | **已定稿**（第 4 步 S0~S7 + 第 5 步建设 b1~b7 + D21 遗留处置全部完成；裁决除 D26/D27 原文缺失诚实登记外全部锁定） |
| 已锁定裁决 | R1~R4 ＋ D1~D35 在册（D20 拆 a/b/c 计 3；D21 已裁决 RESOLVED；D26/D27 原文缺失诚实登记仍计数）⇒ 裁决总数 **41** 项，不得违背；变更须重新请示 |
| 遗留登记 | D26/D27 原文缺失（依用户裁决诚实登记）；PC 遗留 ssh 43368/25120（D28 不动）；PC StartUp `mount-ecs-z.bat` 与 `C:\mnt` 8 件（R4/D29/D32 保留）。（D21 已裁决执行闭环，移出遗留，见 §7.1「D21 接管完成段」） |
| 下一步 | 建设、D21 遗留处置与 §10.1 规则/技能文档同步全部闭环；新增 §10.3 旧隧道残留清理 runbook（`ta_config.json` 三处 `W:` 引用 + §6.0 基线同步），**2026-11-21 已授权执行闭环（P0~P4 全绿，执行记录与缺陷归因见 §10.3.9）**；其余剩余 = 遗留登记三项（均判不动/诚实登记）+ §10.3.9 观察项（diff_exit=1，另案跟进） |

> **执行铁律重申**：未获授权前不得动手，不得跳步，不得扩大范围。授权语形如「好的，执行第 N 步」。每步完成立即回报可观测证据；明确拒绝 `RequestId`/`InvokeId` 作成功证据。

---

### 10.3 旧隧道残留清理操作命令（v2.4 登记生成 · 2026-11-21 已授权执行，P0~P4 全绿闭环，见 §10.3.9）

> **状态：2026-11-21 已授权执行闭环（P0~P4 全绿；执行记录、缺陷归因与观察项见 §10.3.9）。以下执行纪律为授权口径存档：** 执行须用户明确授权（形如「好的，执行 §10.3 清理」）；逐段 fail-closed，前段不过不得进后段。全程保护新隧道（`\EcsMount` / `ecsmount.ps1` / 旧盒 `\EcsSweep` / D5 保留面 / R4/D28 红线），**绝不修复或复活旧隧道**（用户铁律 2026-11-21）。所有临时/备份文件落本地盘（`%TEMP%` 显式绝对路径），**不落挂载卷、不入真值目录 `deploy\trae_agent`**；删除只走 `rclone ... pc:` 远端直连。

#### 10.3.1 残留清单（清理对象）

| # | 位置 | 现值（v3.12.0） | 目标值 |
|---|---|---|---|
| 1 | `ta_config.json` 顶层 `ecs_p_root` | `"W:\"` | `"C:\网站架构设计"` |
| 2 | `hosts.IZX9903XDSBI7MZ.ecs_p_root` | `"W:\"` | `"C:\网站架构设计"` |
| 3 | `hosts.IZX9903XDSBI7MZ.mount_require_letters` | `["W:"]` | `[]` |
| 4 | `hosts.IZX9903XDSBI7MZ.mount_require_paths` | `[]` | `["C:\网站架构设计"]` |
| 5 | `mount.require_letters` | `["W:"]` | `[]` |
| 6 | `mount.require_paths` | `[]` | `["C:\网站架构设计"]` |
| 7 | 旧盒 `note` 与 `mount.note` | 描述 `W:` 盘符语义 | 改写为目录挂载语义（见 P1） |
| 8 | `version` / `updated_at` | `3.12.0` / `2026-11-18` | `3.13.0` / 执行日 |
| 9 | `ta_probe.ps1` L179 回退 `@('W:')`（潜在·可选） | `@('W:')` | `@()`（配置清理后不可达，可延后，不阻塞） |

> **不动面**：新盒/box3 host 节已是 `C:\网站架构设计`，不改；`mount.volume_name="PC_WebArch"` 与 canonical rclone `--volname` 一致，保留；顶层 `ecs_ops_root="E:\ops\trae_agent"`（旧盒本地 ops 盘）非隧道残留，保留；`sync_remote.rclone_path` 等保留。

#### 10.3.2 保护耦合（为什么不能只改配置）

`ecsmount.ps1` L41-47 硬编码 §6.0 唯一真值基线；`Invoke-SelfCheck` 在**挂载启动与每次重挂**时比对 `ta_config.json` 的 bytes/mtime/first16hex/sha16/parentEntries/rootEntries/rootNameSig，不符即 `SELFCHECK-FAIL` → `Stop-Child` → `guard-exit reason=selfcheck`（拆挂载，任务每分钟重启仍会持续失败）。因此改 `ta_config.json` 必须**同步**改脚本基线 `$expBytes/$expMtime/$expSha` 并三盒投递：

- `$expHex` **不变**——首 16 字节 `7b0a20202276657273696f6e223a2022`（`{\n  "version": "`）布局保持（P1 断言）。
- `$expParent=17 / $expRootAll=174 / $expRootSig=809864364` **不变**——原地编辑不增减 `deploy\trae_agent` 与根目录条目（备份不入真值目录；`--inplace` 无 `.partial`）。
- 运行中的挂载实例脚本已加载入内存，替换磁盘 `ecsmount.ps1` 不影响它；健康循环（L353+）**不重跑** SELFCHECK，故发布窗口内运行挂载不受扰动。

#### 10.3.3 P0 保护前置（只读，三盒 + PC）

盒侧载荷（Cloud Assistant 投递，纯 ASCII，中文路径 `[char]` 拼装；以可观测输出为证，拒 `RequestId`）：

```powershell
$cn = -join [char[]](0x7F51,0x7AD9,0x67B6,0x6784,0x8BBE,0x8BA1)
$mp = 'C:\' + $cn; $base = 'C:\ProgramData\ecsmount'
$f = Join-Path $base 'ecsmount.ps1'
$sha = (Get-FileHash $f -Algorithm SHA256).Hash.ToLower().Substring(0,16)
$bytes = (Get-Item $f).Length
$t = Get-ScheduledTask -TaskName 'EcsMount'
$attr = [IO.File]::GetAttributes($mp)
$own = @(Get-CimInstance Win32_Process -Filter "Name='rclone.exe'" | Where-Object { $_.CommandLine -match '(\s|^)mount(\s|$)' })
Write-Output ('P0 script sha16=' + $sha + ' bytes=' + $bytes)   # expect d0ab0d8d0c26b81a / 17621
Write-Output ('P0 task=' + $t.State)                            # expect Running
Write-Output ('P0 mp=' + $attr)                                 # expect Directory, ReparsePoint
Write-Output ('P0 owner pid=' + ($own.ProcessId -join ','))     # record current owner
if ($env:COMPUTERNAME -eq 'IZX9903XDSBI7MZ') {
  $sw = Get-ScheduledTask -TaskName 'EcsSweep'
  $zsha = (Get-FileHash (Join-Path $base 'zombie_sweep.ps1') -Algorithm SHA256).Hash.ToLower().Substring(0,16)
  $mnt = @(Get-ChildItem 'C:\mnt' -Force | Select-Object -ExpandProperty Name) -join ','
  $da = Get-ScheduledTask -TaskName 'tra_agent_daemon'
  Write-Output ('P0 sweep=' + $sw.State + ' zombie sha16=' + $zsha)  # expect Running / e466d59faa84a9e2
  Write-Output ('P0 mnt=' + $mnt)                                    # expect ecs2pc_key,ecs2pc_key.pub,rclone
  Write-Output ('P0 daemon=' + $da.State)                            # record only (business task, read-only)
}
Write-Output 'P0-DONE'
```

**门禁**：三盒 `sha16=d0ab0d8d0c26b81a bytes=17621`、`task=Running`、`mp=Directory, ReparsePoint`、owner 非空；旧盒另需 `EcsSweep=Running`、`zombie=e466d59faa84a9e2`、`C:\mnt` 恰三件。任一不符 ⇒ 停、上报、不得继续。PC 侧只读记录红线面（RcloneZMount rclone 进程存活、`C:\mnt` 8 件、StartUp `mount-ecs-z.bat`、遗留 ssh 43368/25120），**一律不动**。

#### 10.3.4 P1 本地制备（PC 侧，临时目录，不落挂载卷）

```powershell
$rc = 'C:\mnt\rclone\rclone.exe'
$td = 'C:\Users\Administrator\AppData\Local\Temp\ta_clean'
New-Item -ItemType Directory -Force -Path $td | Out-Null
$cfgRel = 'pc:/D:/网站架构设计/zhuxiang-jiu/deploy/trae_agent/ta_config.json'
$scrRel = 'pc:/D:/网站架构设计/zhuxiang-jiu/deploy/ecsmount.ps1'
& $rc copyto $cfgRel (Join-Path $td 'ta_config.json')
& $rc copyto $scrRel (Join-Path $td 'ecsmount.ps1')
$ts = Get-Date -Format 'yyyyMMddHHmmss'
Copy-Item (Join-Path $td 'ta_config.json') (Join-Path $td ('ta_config.json.bak-' + $ts))   # 备份先于写入
Copy-Item (Join-Path $td 'ecsmount.ps1')  (Join-Path $td ('ecsmount.ps1.bak-' + $ts))
$enc = New-Object System.Text.UTF8Encoding $false   # UTF-8 no BOM, LF preserved
function Rep([string]$s, [string]$old, [string]$new, [int]$exp) {
  $n = ([regex]::Matches($s, [regex]::Escape($old))).Count
  if ($n -ne $exp) { throw ('REP-COUNT got=' + $n + ' exp=' + $exp + ' old=' + $old) }
  return $s.Replace($old, $new)
}
$c = [IO.File]::ReadAllText((Join-Path $td 'ta_config.json'))
$c = Rep $c '"ecs_p_root": "W:\\"' '"ecs_p_root": "C:\\网站架构设计"' 2
$c = Rep $c '"mount_require_letters": ["W:"]' '"mount_require_letters": []' 1
$c = Rep $c '"mount_require_paths": []' '"mount_require_paths": ["C:\\网站架构设计"]' 1
$c = Rep $c '"require_letters": ["W:"]' '"require_letters": []' 1
$c = Rep $c '"require_paths": []' '"require_paths": ["C:\\网站架构设计"]' 1
$c = Rep $c '"version": "3.12.0"' '"version": "3.13.0"' 1
$c = Rep $c '"updated_at": "2026-11-18"' '"updated_at": "<执行日 YYYY-MM-DD>"' 1
# 旧盒 note（整段替换，1 处）
$c = Rep $c 'old box i-2zebz5dnx9903xdsbi7m: rclone/WinFsp volume W: (pmount.ps1 V3.8), ops on the local E: volume. The drive letter is used instead of C:\\mnt\\pcweb because rclone 1.76 rejects directory-type mountpoints, and instead of P: because subst letters are per-logon-session and invisible to the SYSTEM daemon.' 'old box i-2zebz5dnx9903xdsbi7m: new architecture (ecsmount-redesign v2.4). rclone SFTP + WinFsp read-only directory mount at C:\\网站架构设计 driven by \\EcsMount + C:\\ProgramData\\ecsmount\\ecsmount.ps1; ops on the local E: volume. The legacy W: drive (pmount.ps1 V3.8) and P:/C:\\mnt\\pcweb were dismantled in S0~S7 and must not be revived; mount is checked by path, not letter.' 1
# mount.note（整段替换，1 处）
$c = Rep $c 'Checked via Win32_LogicalDisk, never Get-Volume: WinFsp/rclone volumes report MISSING to Get-Volume. The rclone mount process is the real server behind the letter.' 'Directory-type mount (new architecture v2.4): require_paths is checked by a child-process Directory.Exists probe with hard timeout; require_letters is empty on all three boxes. Win32_LogicalDisk letter checks apply only if a letter is ever listed; Get-Volume never sees WinFsp/rclone volumes. The rclone mount process is the real server behind the mount point.' 1
[IO.File]::WriteAllText((Join-Path $td 'ta_config.json'), $c, $enc)
$newMtime = [datetime]::ParseExact('<执行时点 yyyy-MM-dd HH:mm:ss>', 'yyyy-MM-dd HH:mm:ss', $null)
(Get-Item (Join-Path $td 'ta_config.json')).LastWriteTime = $newMtime   # 定值 mtime，rclone 保留源 mtime
$null = $c | ConvertFrom-Json   # JSON 合法性门禁
$cb = [IO.File]::ReadAllBytes((Join-Path $td 'ta_config.json'))
$newBytes = $cb.Length
$newShaCfg = (Get-FileHash (Join-Path $td 'ta_config.json') -Algorithm SHA256).Hash.ToLower().Substring(0,16)
$hex = ($cb[0..15] | ForEach-Object { $_.ToString('x2') }) -join ''
if ($hex -ne '7b0a20202276657273696f6e223a2022') { throw 'FIRST16-DRIFT' }   # $expHex 不变
$mt = $newMtime.ToString('yyyy-MM-dd HH:mm:ss')
Write-Output ('P1 cfg bytes=' + $newBytes + ' sha16=' + $newShaCfg + ' mtime=' + $mt + ' first16=' + $hex)
# ecsmount.ps1 基线三行（ASCII；$expHex/$expParent/$expRootAll/$expRootSig 不动）
$s = [IO.File]::ReadAllText((Join-Path $td 'ecsmount.ps1'))
$s = Rep $s '$expBytes = 7760' ('$expBytes = ' + $newBytes) 1
$s = Rep $s "`$expMtime = '2026-11-18 19:04:00'" ("`$expMtime = '" + $mt + "'") 1
$s = Rep $s "`$expSha   = 'bc8f376ea27ec9d0'" ("`$expSha   = '" + $newShaCfg + "'") 1
[IO.File]::WriteAllText((Join-Path $td 'ecsmount.ps1'), $s, $enc)
$newShaScr = (Get-FileHash (Join-Path $td 'ecsmount.ps1') -Algorithm SHA256).Hash.ToLower().Substring(0,16)
$newBytesScr = (Get-Item (Join-Path $td 'ecsmount.ps1')).Length
$na = @([IO.File]::ReadAllBytes((Join-Path $td 'ecsmount.ps1')) | Where-Object { $_ -gt 127 }).Count
if ($na -ne 0) { throw 'SCRIPT-NONASCII' }
Write-Output ('P1 script bytes=' + $newBytesScr + ' sha16=' + $newShaScr + ' nonAscii=' + $na)
Write-Output 'P1-DONE'
```

> 记 P1 产出四常量供 P2/P3/P4 引用：`<NEWBYTES>`、`<NEWMTIME>`、`<NEWSHA16CFG>`（配置）、`<NEWSHA16SCR>`/`<NEWBYTESSCR>`（脚本）。`Rep` 计数门禁保证不误伤新盒/box3 节（`mount_require_paths: []` 仅旧盒一处）。

#### 10.3.5 P2 投递与发布（先三盒脚本 → 后 PC 配置+权威脚本）

**P2a 三盒脚本基线更新**（Cloud Assistant 纯 ASCII 载荷，三盒同一份常量；**不重启 `\EcsMount`**，运行实例内存不受扰）：

```powershell
$base = 'C:\ProgramData\ecsmount'; $f = Join-Path $base 'ecsmount.ps1'
$pre = (Get-FileHash $f -Algorithm SHA256).Hash.ToLower().Substring(0,16)
if ($pre -ne 'd0ab0d8d0c26b81a') { Write-Output ('BLK pre-sha drift=' + $pre); exit 1 }
$enc = New-Object System.Text.UTF8Encoding $false
$orig = [IO.File]::ReadAllText($f)
$s = $orig.Replace('$expBytes = 7760', '$expBytes = <NEWBYTES>')
$s = $s.Replace("`$expMtime = '2026-11-18 19:04:00'", "`$expMtime = '<NEWMTIME>'")
$s = $s.Replace("`$expSha   = 'bc8f376ea27ec9d0'", "`$expSha   = '<NEWSHA16CFG>'")
$bak = $f + '.bak-' + (Get-Date -Format 'yyyyMMddHHmmss')
[IO.File]::WriteAllText($bak, $orig, $enc)                 # 备份先于写入
[IO.File]::WriteAllText($f, $s, $enc)
$post = (Get-FileHash $f -Algorithm SHA256).Hash.ToLower().Substring(0,16)
$na = @([IO.File]::ReadAllBytes($f) | Where-Object { $_ -gt 127 }).Count
Write-Output ('P2a pre=' + $pre + ' post=' + $post + ' nonAscii=' + $na + ' bak=' + $bak)
if ($post -ne '<NEWSHA16SCR>') { Write-Output 'BLK post-sha'; exit 1 }   # 与 P1 权威源逐字节一致
if ($na -ne 0) { Write-Output 'BLK nonAscii'; exit 1 }
Write-Output 'P2a-DONE'
```

**P2b PC 发布**（三盒 P2a 全绿后；`--inplace` 必带）：

```powershell
& $rc copyto (Join-Path $td 'ta_config.json') $cfgRel --inplace
& $rc copyto (Join-Path $td 'ecsmount.ps1')   $scrRel --inplace
Start-Sleep 3
& $rc lsjson 'pc:/D:/网站架构设计/zhuxiang-jiu/deploy/trae_agent' --files-only   # ta_config.json Size=<NEWBYTES>
& $rc copyto $cfgRel (Join-Path $td 'readback_cfg.json')
$rb = (Get-FileHash (Join-Path $td 'readback_cfg.json') -Algorithm SHA256).Hash.ToLower().Substring(0,16)
Write-Output ('P2b readback sha16=' + $rb)   # == <NEWSHA16CFG>，防 null==null 假匹配
if ($rb -ne '<NEWSHA16CFG>') { throw 'P2b-READBACK-DRIFT' }
Write-Output 'P2b-DONE'
```

> **窗口期自愈说明**：P2a 完成到 P2b 落地之间（数秒），若某盒自发重挂，新脚本+旧配置 ⇒ `SELFCHECK-FAIL` ⇒ `guard-exit` ⇒ `\EcsMount` 1min 后重启（届时两侧已齐）⇒ 自愈，不持久损坏。运行挂载在此窗口不受扰（健康循环不重跑 SELFCHECK）。

#### 10.3.6 P3 保护后置校验（只读证明优先，受控重挂可选）

1. **三盒重跑 P0 探针**：`mp=Directory, ReparsePoint`、owner pid **与 P0 相同**（运行挂载未扰动）、`task=Running`；旧盒 `\EcsSweep`/D5 三件不变。
2. **经挂载实读新基线**（盒侧 `[IO.File]`，不用 `Get-Content`）：`ta_config.json` 的 bytes/sha16/mtime/first16 == `<NEWBYTES>/<NEWSHA16CFG>/<NEWMTIME>/7b0a...`，`parentEntries=17 / rootAll=174 / rootNameSig=809864364` 不变。**此项 + P2a 磁盘 sha16==`<NEWSHA16SCR>` 即构成「下次重挂必过 SELFCHECK」的充分只读证明**（SELFCHECK = 经挂载读配置 + 比对脚本硬编码基线，两侧已独立验证）。
3. **受控重挂证明（可选·R1 串行）**：如需实证，逐盒 box3 → 新盒 → 旧盒，`Stop-ScheduledTask -TaskName EcsMount` 后 `Start-ScheduledTask -TaskName EcsMount`，待 `MP-OK attrs=REPARSE` + 新 owner pid + 日志 `SELFCHECK ... ok=True` + `health-ok`；观察窗 `badbanner=0 / guard-exit=0`。任一红 ⇒ 立即回滚（§10.3.8）。**默认不做**，以只读证明为准，最大化保护新隧道。
4. **daemon 自更新传播与旧盒复活**：三盒 step-0 拉新 `ta_config.json`（selfupdate ledger `files=ta_config.json`）；旧盒探针转 `mount_path_1 OK`（不再 `mount_W FAIL`）；旧盒 `manifest-ecs-IZX9903XDSBI7MZ.json` mtime 转新鲜（≤10min，5min 周期×2）；新盒/box3 manifest 持续新鲜无回归。若旧盒 `tra_agent_daemon` 非 Running ⇒ **只读上报**（业务任务保护面），不擅自启动。

#### 10.3.7 P4 基线再登记（执行成功后）

- 设计稿 **§6.0 块**：`bytes/mtime/sha256_16` 改 `<NEWBYTES>/<NEWMTIME>/<NEWSHA16CFG>`（`first16hex/parentEntries/rootEntries/rootNameSig` 不变）；**§6.2 五维**同步。
- 设计稿头部 / §7.1 历史完成段：**不改写历史**，追加 dated 注记「基线迁移：配置 `bc8f376ea27ec9d0`/7760 → `<NEWSHA16CFG>`/`<NEWBYTES>`；脚本 `d0ab0d8d0c26b81a`/17621 → `<NEWSHA16SCR>`/`<NEWBYTESSCR>`」。§6.0 v2.3 实测确认注（L592）属历史，保留。
- 活规则 `.trae\rules\p-drive-dev.md` 与技能 `.trae\skills\ecs-pc-mount\SKILL.md` 的脚本 sha16/bytes 引用改 `<NEWSHA16SCR>`/`<NEWBYTESSCR>`（经 `pc:` 远端发布，改后回读核验）。

#### 10.3.8 回滚（任一段红）

成对回滚（配置与脚本基线必须同批复原，否则 SELFCHECK 仍裂）：恢复旧 `ta_config.json`（P1 bak）+ 旧 `ecsmount.ps1`（三盒 P2a `.bak` + 权威源 P1 bak），同序投递（先三盒脚本后 PC 配置），回读 sha16 == `d0ab0d8d0c26b81a`（脚本）/ `bc8f376ea27ec9d0`（配置），三盒挂载 `REPARSE` 恢复、owner 复存。备份路径入库登记（安全硬规则第 4 条）。

> **授权门禁重申（2026-11-21 更新）**：本节命令生成时未执行，**2026-11-21 经用户授权执行闭环（P0~P4 全绿，见 §10.3.9）**。任何重跑仍须用户明确授权；逐段回报可观测证据，拒 `RequestId`/`InvokeId` 作成功证据；不得借清理之名触碰 `\EcsMount`/`\EcsSweep`/D5/R4/D28 保护面或复活旧隧道。

#### 10.3.9 执行记录与缺陷归因（2026-11-21 P4 追加）

**执行结果：P0~P4 全绿闭环**（逐段 fail-closed，可观测输出为证，拒 `RequestId`/`InvokeId` 作成功证据）。

- **P0**：三盒探针 `sha16=d0ab0d8d0c26b81a bytes=17621` / `task=Running` / `mp=Directory,ReparsePoint`；owner pid **box3=3356 / old=28928 / new=9232**（全程未扰动）；旧盒附加 `\EcsSweep=Running`、`zombie_sweep sha16=e466d59faa84a9e2`、`C:\mnt` 恰三件（D5）；PC 红线面（RcloneZMount rclone pid=41156、遗留 ssh 43368/25120、StartUp `mount-ecs-z.bat`、PC `C:\mnt` 8 件）只读记录零触碰。
- **P1**：备份先于写入（`ta_clean\ta_config.json.bak-ta-20261121065417` / `ecsmount.ps1.bak-ta-20261121065417`）；恰数替换全部字面 `W:` 引用（实测 **5** 处，见缺陷#1）；note 改 **W-drive** 措辞（缺陷#3），清理后字面 `W:` 计数=0（回读实测）；`ecs_p_root` 三盒均改 `C:\网站架构设计`、`mount_require_letters=[]`、`mount_require_paths/require_paths=["C:\\网站架构设计"]`；mtime 定值 `2026-11-21 07:00:00`；新基线 cfg=**7964B/0b3170e11b7ad016**、脚本=**17621B/89fa2c3e33a91df4/nonAscii=0**；JSON 合法性 + first16hex 门禁过。
- **P2a**：三盒按 D6 序 **new→box3→old**；pre 门禁 `d0ab0d8d0c26b81a` 全中，post `89fa2c3e33a91df4` 与 P1 权威源逐字节一致；备份 `C:\ProgramData\ecsmount\ecsmount.ps1.bak-20261121080324`（new）/ `.bak-20261121080351`（box3）/ `.bak-20261121080512`（old）；**不重启任务**。
- **P2b**：PC 发布 `ta_config.json` + `ecsmount.ps1`（`--inplace`）；Sleep3 回读 sha16==`0b3170e11b7ad016`/`89fa2c3e33a91df4`，lsjson Size/mtime 门禁过，Sleep7 挂载面 Exists=True。
- **P3**：三盒重跑 P0 探针全绿（owner 不变）；经挂载实读新基线**精确匹配**（bytes/mtime/first16hex/sha16/parent=17/rootAll=176/rootSig=275934667）；daemon selfupdate 传播新 cfg（ledger `files=ta_config.json`）；旧盒探针 `mount_path_1 OK`；四份共享面 manifest 新鲜/按周期推进（08:28 取证：旧 08:24:56 / 新 08:21:11 / box3 08:10:44 / PC 08:15:19）。受控重挂默认不做（只读证明充分）。
- **P4**：本节登记 + §6.0/§6.1/§6.2 新基线 + 头部 dated 注记 + 活规则/技能脚本指纹改 `89fa2c3e33a91df4`/17621（经 `pc:` 发布、回读 sha 核验、挂载面 Exists）。

**缺陷归因（用户裁决三项，登记为 runbook 缺陷）**：

1. **缺陷#1（W: 计数不符）**：§10.1/§10.2 摘要口径「`ta_config.json` 三处 `W:` 引用」与 §10.3.1 残留清单（实列 5 处）及实测不符——旧 cfg 字面 `W:` 实为 **5** 处（顶层 `ecs_p_root`、旧盒 host `ecs_p_root`、host `mount_require_letters`、`mount.require_letters`、旧盒 note 文本）。用户裁决①按实测 5 处归因为 runbook 计数缺陷；P1 恰数替换全覆盖，清理后字面 `W:`==0。
2. **缺陷#2（根目录基线扩围）**：§6.0/§10.3.2「`rootAll=174/rootSig=809864364` 不变」已过期——今日两份合法报告入根目录（`TRAE云地协同_V3.4_完整性检查报告_20261121.md` 18746B @05:42:18、`隧道开发项目完整度检查报告-20261121.md` 12750B @06:41:34），实测 **176/275934667**。用户裁决②扩围登记，归因合法业务产物而非挂载漂移；脚本基线 `$expRootAll/$expRootSig` 同步改。
3. **缺陷#3（note 措辞自相矛盾）**：P1 原替换注记文本自带字面「W:」（"The legacy W: drive..."），与「清理后字面 W:==0」门禁冲突。用户裁决③改用「W-drive」措辞；发布件实测字面 `W:` 计数=0、`W-drive` 计数=2，门禁成立。

**P3 实证新增发现（证据支持，供用户审阅）**：

4. **缺陷#4（P3.4 周期误述）**：「manifest mtime 转新鲜（≤10min，5min 周期×2）」误述周期——`ta_daemon.ps1` step-3 manifest 仅在计数器 **n%6==1** 轮执行（≈30min，非每 5min）。修正门禁＝新 cfg 生效后首个 n%6==1 轮内各节点 manifest mtime 推进且不回退；08:28 取证 **SATISFIED**（证据 `ta_clean\p3-sync-lsjson-0828.txt`）。
5. **旧盒 manifest 管线冻结根因（P2b 自修复实证）**：旧 cfg `ecs_p_root=W:\`（S0~S7 拆除后死盘）+ `ta_guard.ps1` `$ErrorActionPreference='Stop'` ⇒ RemoteManifest/Verify/Fleet 子进程崩溃 exit=1（Fleet 自身 exit 词汇只有 0/2，账本 `fleet_exit=1` 为子进程级崩溃铁证）；自 11-19 19:24:04 最后成功轮后本地 exchange manifest/hash-cache/verify-offset/fleet-status 全冻结、无 diff 条目、fleet 账本每 30min exit=1 INDETERMINATE。今日 08:10:03 selfupdate 落新 cfg ⇒ **08:20 轮（n=775）首个新 cfg manifest 轮完全健康**：枚举 ~289s、9207 文件、214 个新挂载哈希 fail=0 hung=0、08:24:56 发布共享面、Verify offset→3046、fleet_exit=0。五重印证（时间线/冻结面/exit 码词汇/cfg 唯一相关变更/修复后 214 次挂载读全成功）；精确崩溃行未定位，属证据支持的推断。此为 P2b 步骤自身的修复效果，未越权干预、未复活隧道、未重启任务。
6. **观察项（只读上报，不修）**：`diff/consistency @2026-11-21T00:25:00Z diff_exit=1 FAIL`——11-19 以来首次 Diff 即报真实漂移，属同步系统自身职责面，超出 §10.3 范围，建议另案跟进。

**执行偏差登记（诚实口径）**：发布 cfg `version` 保持 **3.12.0**（P1 第 8 项原拟升 3.13.0；实际仅改 `updated_at=2026-11-21`，version 未升）。功能无影响（daemon self_update 按 hash/bytes 比对，不读 version）；不静默改版触发基线再漂移，留用户裁决是否另案升版。**用户裁决（2026-11-21 10:23）**：先不升版，保持 **3.12.0**；先检测验收，后继续跟进 diff 漂移观察项（第 6 条，已授权只读调查，处置另报）。

**证据件与备份**：box3 本地 `ta_clean`（`p0-smoke.ps1`、`p1-manifest.txt`、`ta_config.json.new`、`ecsmount.ps1.new`、`readback_cfg.json`/`readback_scr.ps1`、`p3-{old,new,box3}-out.txt`、`p3m-old-out-0819.txt`、`p3n-old-out.txt`、`p3-sync-lsjson-0828.txt`、`pre-p2b_cfg.json`、`p2a-baks.txt`）；P4 备份 `ta_clean\p4-{redesign,rules,skill}.md.bak-20261121084132`（并推 PC `deploy\tmp\p4-bak-20261121084132\`）。回滚按 §10.3.8 成对回滚（备份路径已入库登记，安全硬规则第 4 条）。

#### 10.3.10 只读回归固化 dated 注记（2026-11-21 旧盒登记，不改写以上任何历史节）

- **回归脚本**：`deploy/regression-readonly.ps1`（23360B，sha256_16=`daa565ab58d4fb57`）三盒五维只读回归，`-Box old|new|box3`；exit 0=PASS / 1=硬 FAIL（结构破坏）/ 2=NEEDS-EVIDENCE（值漂移/首跑 INIT/D35 c4 待 PC 证据）。七项适配 A1-A7 见脚本头注；其中 **A6 回环门禁为泄漏检测语义峰值≤8**，与 §6 门禁④「稳态≤1 峰值≤3」（P4 空闲验收指标）语义不同，不构成设计变更（取证：mount rclone 2 通道+并发取证 rclone 2 通道=稳态 4 合法）。
- **旧盒试点**：`\EcsRegressionPatrol` 每日 09:10（SYSTEM/IgnoreNew/PT10M/Hidden，XML sha16=cf47db78f8d36765），部署副本 `C:\ProgramData\ecsmount\regression\regression-readonly.ps1` 与入仓件同 hash；TASKROOT 指纹基线 47 任务（XML-sha16 diff，首跑 INIT）；实测 INIT→PASS，EcsMount/EcsSweep/owner pid=28928 零扰动。新盒/box3 未装，安装载荷 `deploy/tmp/regress-install-cloudassistant.ps1`（5754B，sha256_16=`9501643d12c558d5`）待 PC 侧云助手投递（IMDS 自动识盒；old 09:10/new 09:20/box3 09:30）。
- **待跑件（PC 侧职责，ECS 盒不远程执行）**：缺口③ `deploy/pcguard-xml-verify.ps1`（6612B，sha256_16=`32692ff46f8ae000`，提权只读 XML 回读比对，期望值内嵌自 s05-pcguard-p1:22-61）；缺口④ `deploy/tmp/box3-link-diag-readonly.ps1`（8272B，sha256_16=`834a1fb217b83d60`，box3 只读链路诊断+PC 伴生只读命令）。
- **待归因（诚实登记）**：试点安装前根任务数 45→46，TaskScheduler/Operational 日志未启用（enabled=False），无 106 注册事件可查，UNRESOLVED；回归 A4 以现 47 任务指纹钉死，任何增删改即 FAIL。
- 处置详情、交付件全量 sha256 与 11-28 AK 观察期提醒见根目录 `隧道开发项目完整度检查报告-20261121.md` §5/§5.1/§8.5。本轮文档备份：`deploy/tmp/{report-20261121.md,ecsmount-redesign-20261119.md,SKILL.md}.bak-20261121-regress`。




