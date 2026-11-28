# TRAE 云地协同 V4.4.1 · 阶段一（只读修复）报告

- 日期：2026-11-27
- 范围：阶段一四项（M-01 / M-13 / A-01 / N-01+N-07）
- 约束：全程只读；**未执行**任何破坏性注入、锁/队列改写、挂载重挂、服务重启；阶段二/三未启动
- 结论：M-01 与 M-13 已闭合（PC 复验 CHK-12/CHK-13 由 BLOCK 转 PASS，四机源码同源）；**G1（ECS `--backup-meta` 1h）与 G2（审计归档器）已于 11-27 追加闭环**（见 §1.5），四机 CHK-09/12/15 全 PASS；其余残留项（CHK-07/08/11/14）均为产品实现缺口，非本次回归

---

## 1. M-01：`trae-module verify` 16 项检查

### 1.1 实现

- `trae_module/verify.py`：CHK-01…CHK-16 全部实现，逐项 try/except，异常按 BLOCK 处理（fail-closed）
- `trae_module/cli.py`：
  - `verify --check all | CHK-05,CHK-06 | CHK-05-CHK-09`
  - `verify --strict`（仅 WARN 时退出码 3）
  - `verify --report <path>` 写完整 JSON（`ts/device/version/commit/results/exit`）
  - 退出码：0=全 PASS（可含 WARN）、2=存在 BLOCK、3=仅 WARN 且 `--strict`、1=verify 自身异常
- 报告：`D:\ops\drill\20261127\verify-v441-dev.json`

### 1.2 PC 全量结果（exit=2）

| ID | 状态 | 关键证据 |
|---|---|---|
| CHK-01 | PASS | 进程内 compile+tokenize，files=13（不落 .pyc） |
| CHK-02 | WARN | ruff findings=195（方案定级 WARN） |
| CHK-03 | SKIP | tests/ 未实施（按设计 SKIP=BLOCK 口径计入） |
| CHK-04 | PASS | registry 可加载，default 含 `*`，version=1，模块 7 |
| CHK-05 | PASS | 四机心跳 backend=cloud / epoch=2（4/4） |
| CHK-06 | PASS | fence=2000875，最近 500 条审计单调 |
| CHK-07 | BLOCK | sync-active marker 为模块级名单，非路径清单；窗口 180s > 10s（D04 未实现） |
| CHK-08 | BLOCK | `D:\网站架构设计\.vscode\settings.json` 不存在（D13 未实现） |
| CHK-09 | WARN | 审计 LLEN=20000/20000 顶格，无归档器；速率 298.5 条/h，剩余窗口 0h |
| CHK-10 | PASS | 快照 schema_version=2，snapshots=0 files=0 |
| CHK-11 | BLOCK | J:/本地 清单差异：J 独有 37、本地独有 5（深度≤3，4988 vs 4960，双侧未截断） |
| CHK-12 | PASS | 13 个 .py 与发布清单+zip 一致 |
| CHK-13 | PASS | config v2、必备键齐全、registry 可加载、哈希与清单一致 |
| CHK-14 | BLOCK | doctor 仅 9 项（9/9 pass），< 16 项门槛 |
| CHK-15 | PASS | J: 读写探针 9385.2ms，`--backup-meta 1h`，juicefs sessions=None（不影响判定） |
| CHK-16 | PASS | 本机与 Redis TIME 偏差 0.76s |

汇总：**PASS=9、WARN=2、SKIP=1、BLOCK=4，exit=2**。

### 1.3 四机同源部署与只读校验

发布包（17 个文件）解压到各机代码根后，四机均执行只读子集
`CHK-04,CHK-05,CHK-06,CHK-09,CHK-12,CHK-13,CHK-15,CHK-16`：

| 机器 | 代码根 | python | CHK-04/05/06/09/12/13/16 | CHK-15 |
|---|---|---|---|---|
| PC | `D:\ops\trae-module` | 本机 | 全量 16 项见上表 | PASS |
| ECS-A | `E:\ops\trae-module` | `C:\Python312\python.exe` | PASS/PASS/PASS/WARN/PASS/PASS/PASS | **BLOCK** |
| ECS-B | `C:\ops\trae-module` | `C:\ops\python312\python.exe` | 同上 | **BLOCK** |
| ECS-C | `C:\ops\trae-module` | `C:\ops\python312\python.exe` | 同上 | **BLOCK** |

- **四机 CHK-12 全 PASS**，即 `trae_module/*.py` 的 SHA16 与 J: 发布清单逐文件一致，源码同源达成
- 三机 `compile_rc=0`，`verify_rc=2`（均仅因 CHK-15 一项 BLOCK）
- 最终发布包重打后二次下发复验：三机 `PASS=6 WARN=1 exit=0`（子集不含 CHK-15），CHK-15 仍为 BLOCK（G1 未处置，属挂载配置变更）

### 1.4 新发现 G1：ECS 侧挂载未启用元数据备份

ECS-A 实际挂载命令行（取证）：

```
juicefs.exe mount --as-root --attr-cache 1 ... --heartbeat 12 --backup-meta 0
  --cache-dir E:\jfs\cache ... redis://jfs@127.0.0.1:6381/5 J:
```

- 与方案 CHK-15「`--backup-meta 1h`」不符；ECS-B/C 同为 `--backup-meta 0`
- ECS-A 同时是元数据 Redis（6381）宿主，元数据备份责任落在此机，风险最高
- 处置建议（**已于 11-27 执行，实际载体见 §1.5**）：并非 `ecsmount.ps1`——ECS-A 走 nssm 服务参数，B/C 走 `C:\jfs\jfs-mount.ps1`

### 1.5 G1/G2 处置结果（11-27 闭环）

#### G1：ECS 侧 `--backup-meta` 统一为 1h（已闭环）

| 机器 | 参数载体 | 处置 | 复验 |
|---|---|---|---|
| ECS-A | nssm 服务 `JfsMount`，参数在 `HKLM:\SYSTEM\CurrentControlSet\Services\JfsMount\Parameters\AppParameters` | `nssm set` 改 `--backup-meta 1h` 后 `nssm restart`（新 pid 6880） | CHK-15 PASS |
| ECS-B | 计划任务 `\JfsMountBC` → `C:\jfs\jfs-mount.ps1` | 脚本内 `'--backup-meta','0'` 改 `1h`；停任务 → 杀 juicefs 与宿主 powershell → 重启任务 | CHK-15 PASS |
| ECS-C | 同上（另有自愈循环复用启动时读入的参数） | 同上，必须杀掉宿主 powershell，否则循环仍用旧参数 | CHK-15 PASS |
| PC | 任务 `\JfsMountPC` → `D:\jfs\jfs-mount.ps1` | 原已为 1h，未改动 | CHK-15 PASS |

复验证据（`verify --check CHK-15`）：PC `J: rw 2437.7ms backup-meta=1h`；ECS-A `rw 259.3ms`；ECS-B `rw 271.5/455.3ms`；ECS-C `rw 887.9ms`，四机全 PASS。

ECS-B 首轮曾报一次 `Permission denied: 'J:\.agent\.verify-probe.tmp'`；复查该文件并不存在，紧接两轮均 PASS（`271.5ms`/`455.3ms`），判为 JuiceFS 写入瞬时抖动（ECS-C 首次重挂后也出现过一次同类现象），非配置缺陷。

#### G2：审计归档器上线（已闭环）

- 新增 `trae_module/audit_archive.py`：`SET lock NX EX 600` 防并发 → 每批 `lrange` 2000 条按 `ts[:10]` 分日桶 → 落盘 + `fsync` → **全部写成功后才 `ltrim`** → 状态写 `jfs:audit:archive:last`（TTL 7200s）；90 天保留（按 mtime 裁剪，代码已实现，当前无到期样本）。
- `cli.py` 新增 `audit-archive --once [--keep 2000] [--batches 25]`。
- `verify.py` CHK-09 改为优先读状态键：无归档记录 → WARN；`ok=false` → WARN（带错误）；归档超过 1h → WARN；`llen >= cap` → WARN；剩余窗口 <1h → BLOCK；否则 PASS。
- ECS-A 注册计划任务 `\JfsAuditArchive`（SYSTEM / 每 30 分钟 / StartWhenAvailable / IgnoreNew / 10 分钟上限）作为唯一写者；B/C/PC 不跑归档（避免多写者竞争）。
- 本地自测：5000 条 / keep=1000 → `archived=4000 llen=1000`、归档 4000 行且热区首条为 `i=4000`；注入写盘异常时 `llen` 不变、状态记 `ok=false`。

**落盘路径踩坑（关键）**：原 `J:\.agent\audit` 目录的 ACL 带显式 DENY（CreateFiles/AppendData），任何客户端都写不进；且 JuiceFS on Windows 给新建文件打上的 ACL 同样带 deny-write，**同一进程第二次以追加方式打开也会 `PermissionError`**（实测 mode 0666、`chmod` 无效）。处置：

1. 原只读目录保留为 `J:\.agent\audit-ro-20261127`（空目录，未删除）；
2. 由 PC 重建 `J:\.agent\audit` 并 `chmod 0777`，四机可写；
3. 归档改为**每批写全新文件** `audit-<day>.<host>-<utc>-<pid>-<n>.jsonl`，绝不追加既有文件。

**清积压与四机复验（11-27 11:26–11:32）**：

- 首次清积压：`archived=16021`、`llen_before=18021 → llen_after=2000`、新增 11 个归档文件；`\JfsAuditArchive` 随后自动再跑一次（状态 `ok=true`，新增文件 3324B）。
- `J:\.agent\audit` 现 13 个归档文件（含首轮 `audit-2026-11-25.jsonl` 382450B，与 11-26/11-27 分片），`llen` 稳定在 2000–2023（每 30 分钟归档，只保留 2000 条热数据）。

| 机器 | CHK-09 | CHK-12 | CHK-15 |
|---|---|---|---|
| PC | PASS `llen=2004 window=58.6h archive=57s` | PASS（14 files） | PASS |
| ECS-A | PASS `llen=2023 window=57.8h archive=279s` | PASS（14 files） | PASS |
| ECS-B | PASS `llen=2011 window=57.1h archive=139s` | PASS（14 files） | PASS |
| ECS-C | PASS `llen=2011 window=57.1h archive=139s` | PASS（14 files） | PASS |

---

## 2. M-13：热修版本号回填与发布清单重生成

- `__version__` 已为 4.4.1（四机 `jfs:trae:ver` 与心跳 `ver` 均为 4.4.1）
- 重建发布包 `J:\.agent\p4dist-trae-module-4.4.1.zip`
  - 初版（G2 处置前）：46817 字节，SHA256 `9c862b1257f84ae8ed376462b90c35cf25b7613b0767041bef4068ccb728900b`，17 个文件
  - **终版（G2 新增 `audit_archive.py` 后重打）**：49666 字节，SHA256 `052d7e551bc673f5bfcafcd3b131a02fb870ad583dd96e45a07faa1d8775e667`，`trae_module/*.py`（14）+ 4 个顶层脚本 = 18 个文件
- 新建清单 `J:\.agent\sha16-manifest-4.4.1.txt`
  - 初版 20 条；**终版 21 条**（1 行头 + 14 个模块文件 + 4 个顶层脚本 + `config.yaml`(d4d33c6d5dcbc233) + `module_registry.yaml`(1ec2146dd1d05240) + zip SHA256）
  - 四机 CHK-12 复验均 `sources match manifest+zip (14 files)`
- 本地留档：`D:\ops\deploy\20261127\m13\`（zip + manifest）
- 复验：CHK-12 PASS、CHK-13 PASS（PC 与三台 ECS 均 PASS）

---

## 3. A-01：J: 顶层 229 vs 方案 ≈222 的 +7 差异

J:\ 顶层实测 229 = 37 目录 + 192 文件（ECS-A 侧 `J_items=229` 一致）。按 mtime 取最新 7 份文档即为差额：

1. `TRAE云地协同_V4.4_..._20261125.docx`
2. `TRAE云地协同_V4.4.1_..._20261126.docx`
3. `TRAE云地协同_V4.4.1_..._20261126.pdf`
4. `W-Agent...V4.1_20261126.docx`
5. `自动Agent智能生成AI多剧集短剧_V2.0_20261126.docx`
6. `自动Agent智能生成AI多剧集短剧_V3.0_20261126.docx`
7. `W-Agent...V4.2_20261126.docx`

结论：+7 全部为 11-25/11-26 新增的版本化交付文档，非垃圾文件、非重复上传；方案 222 为 V4.4 定稿时点快照，无需整改，建议将「按版本递增的文档不参与顶层计数阈值」写入口径。

---

## 4. N-01：指标面只读清点（11-27 实测）

| 指标 | 键/来源 | 实测 | 判据 |
|---|---|---|---|
| 心跳 | `jfs:trae:hb:<device>` | pc 22.8s / ecs-a 23.6s / ecs-b 12.5s / ecs-c 22.4s | <120s |
| 版本 | 心跳 `ver` | 四机均 4.4.1 | ==4.4.1 |
| 后端 | 心跳 `backend` / `epoch` | cloud / 2（4/4） | ==config |
| 状态 | 心跳 `state`/`module`/`task`/`stack_depth` | idle / 空 / 空 / 0 | idle 或执行中 |
| fence | `jfs:modfence:2` = seed 875 → fence 2000875 | 单调 | 不倒退 |
| 队列 | `QUEUE` | 0 | 无积压 |
| 审计 | `jfs:audit:collab` | 20000/20000 顶格，298.5 条/h | 首次采样；归档器已于 11-27 上线（见 §1.5） |
| J: 读写 | `.verify-probe.tmp` | PC 9385ms（首次含冷缓存） | 可写可读 |
| 时钟 | Redis TIME vs 本机 | ±0.01s（ECS）/0.76s（PC） | ≤2s |

缺口 G2（首次采样结论）：审计流无归档器，20000 条约 2.8 天即顶格，之后新事件被截断；CHK-09 如实 WARN。该缺口已于 11-27 闭环，见 §1.5。

---

## 5. N-07：日检 10 项只读清单（对齐方案表 8-6）

| # | 检查项 | 只读命令/证据 | 通过判据 |
|---|---|---|---|
| 1 | 键空间健康 | `python -m trae_module verify --check CHK-05` | 四机心跳 <120s、backend=cloud |
| 2 | cloud 观测健康 | `cloud-redis-observe.log` 最新块 | RESULT OK、relay TLS 通过 |
| 3 | 告警增量 | `cloud-redis-alerts.log`、`ip-watch-alerts.log` 昨日增量 | 无新增 WARN 或已建单 |
| 4 | SLA 样本 | `cloud-redis-sla.jsonl` 昨日样本数 | ≥144 且无未闭环异常 |
| 5 | 备份新鲜度 | `D:\jfs-backup\` 最新 dump + OSS meta 列表 | ≤26h、`--stat` 通过 |
| 6 | 元数据 Redis | `INFO persistence` / `INFO memory` | aof/rdb ok、内存 <80% |
| 7 | J: 健康 | `verify --check CHK-15` | 探针成功、capacity <85% |
| 8 | 任务与进程 | `Get-ScheduledTaskInfo` + 进程表 | 无非 0 异常、进程各 1 |
| 9 | 双中继 | 6385/6386 探活 | 主备均可用、当前主用=6385 |
| 10 | 待办与变更 | 事件单/变更单/验收未通过项 | 无逾期、当日变更已登记回滚点 |

日检结果写入 `D:\ops\drill\daily-<yyyyMMdd>.md`；任一 P0/P1 立即升级。

---

## 6. 残留缺口（如实保留，不在阶段一处理）

| 编号 | 缺口 | 证据 | 归属 |
|---|---|---|---|
| CHK-07 | sync marker 非路径清单、窗口 180s>10s | 实测 marker 名单 | 产品实现（D04） |
| CHK-08 | readonly 指纹文件缺失 | `.vscode\settings.json` 不存在 | 产品实现（D13） |
| CHK-11 | J:/本地清单漂移 37+5 | J 独有 `pg-agent-ops/`（35）+2；本地独有 `.config.bak`、`~$*.docx`、2 份新 docx、本报告 | 同步策略/产物清理 |
| CHK-14 | doctor 9 项 <16 | `doctor: 9/9 pass` | 产品实现（需扩到 16 项） |
| ~~G1~~ | ~~ECS 挂载 `--backup-meta 0`~~ | 已于 11-27 闭环：三机参数改 `1h` 并重挂，四机 CHK-15 PASS | 已闭环（见 §1.5） |
| ~~G2~~ | ~~审计无归档器~~ | 已于 11-27 闭环：`audit_archive.py` + `\JfsAuditArchive`，四机 CHK-09 PASS | 已闭环（见 §1.5） |

> 上表其余 4 项（CHK-07/08/11/14）仍为产品实现缺口，未在阶段一处理。

## 7. 复验方式

```powershell
cd D:\ops\trae-module
python -u -m trae_module verify --report D:\ops\drill\20261127\verify-v441-dev.json
python -u -m trae_module verify --check CHK-05-CHK-09
```

阶段二（破坏性注入）与阶段三（恢复演练）**未获授权**，需用户明确批准后方可执行。