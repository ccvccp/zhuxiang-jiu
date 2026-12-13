# AGENTS.md — AI 协作开发总约定（三方版）

> 本文件是**所有 AI 工具（Trae / Kimi / 豆包 / 其他）进入本仓库后必须先读的第一份文件**。
> 详细规则见 `docs/AI协作开发规则.md`；编辑器侧行为规则见 `.trae/rules/`。
> 本文件优先级高于任何 AI 的默认习惯，冲突时以本文件为准。
> 版本 v2.0 ｜ 2026-12-13 ｜ 由双 AI 版升级为三方版

---

## 0. 一句话背景

竹香酒 / 信值电商全站：Python（FastAPI）+ Node.js（Taro）+ PostgreSQL + Redis，Docker 容器化。
PC 上的 `D:\网站架构设计` 是**唯一权威副本**，三台 ECS 通过 rclone + WinFsp **只读挂载**它。

### 本机工具链（HX-C512）

- Node：系统默认 v26（current）。taro 构建异常时用 `scripts\with-node22.ps1 "npm run build:weapp"` 切到 Node 22 LTS（装在 `D:\tools\nodejs-22`，不改系统环境）。
- Python：`C:\Python312`；`zhuxiang-jiu/backend` 与 `pg-agent-ops` 各用独立 `.venv`（backend 含 fastapi/asyncpg/sqlalchemy 等 38 个包，pgops 含 flask/psycopg2 及 pytest）。
- **三个工位的依赖各自独立**：worktree 不共享 `node_modules` 和 `.venv`。新建工位后必须补装，否则开发命令跑不起来。

---

## 1. 最高优先级：工作区隔离铁律

**同一时刻，一个工作目录只能由一个 AI 工具操作。**

| 工具 | 固定工作目录 | 固定分支 | 定位 |
|---|---|---|---|
| Trae | `D:\网站架构设计` | `dev/trae` | 主工位，后端 / 部署 / 编排 |
| Kimi | `D:\网站架构设计-kimi` | `dev/kimi` | 小程序前端与文档 |
| 豆包 | `D:\网站架构设计-doubao` | `dev/doubao` | AI 运维：pg-agent-ops / 监控 / 钩子 |

- 三个目录通过 `git worktree` 共享同一个 `.git` 对象库，但工作区、索引、HEAD 完全独立。
- **禁止**两个 AI 打开同一个目录同时操作。
- **禁止**用 `git clone` 建第二份副本（会产生独立仓库，无法共享分支与对象）。
- 查看三个工位状态：`powershell -File scripts\ai-worktree.ps1`
- 新建某个工位：`powershell -File scripts\ai-worktree.ps1 -Agent kimi -Init`（`trae` / `kimi` / `doubao`）
- 一次性建好三方工位：`powershell -File scripts\ai-worktree.ps1 -Agent all -Init`

### 只读挂载的连锁约束

ECS 三台只挂载 `D:\网站架构设计`，**看不到 Kimi 与豆包的工作区**。

因此：**Kimi 或豆包的改动必须先合入 `master`，再由主工位 `git pull` 拉下，ECS 才能看到。**
这是硬性顺序，不能跳过。三方通用。

---

## 2. 分支规则

```
master              ← 唯一可部署分支，受保护，AI 不得直接推送
├── dev/trae        ← Trae 常驻分支（主工位）
├── dev/kimi        ← Kimi 常驻分支
└── dev/doubao      ← 豆包常驻分支
```

- 所有 AI 只向自己的 `dev/<工具名>` 分支提交与推送。
- 大任务可在自己的 dev 分支下再开 `feature/<工具名>-<主题>`，完成后合回自己的 dev 分支。
- **禁止** `git push --force` 到 `master` 或他人的 `dev/*`。
- **禁止** AI 自行合并到 `master`。合并必须由人执行，或由人明确授权一次。
  授权仅对当次有效，不得理解为长期通行证。
- `master` 已开启 GitHub 分支保护：**只能通过 Pull Request 合并**，直接 `git push origin master` 会被服务端拒绝（`GH006: Changes must be made through a pull request`）。本地 `git merge` 后直推这条路已不存在。
- 保护同时禁止：force push、删除分支、绕过规则（含管理员）。

### 自动合并（2026-12-13 起已授权）

人已明确授权：AI 完成开发后**可以自己开 PR 并合并，不需要人手动点**。唯一执行方式：

```powershell
powershell -File scripts\ai-merge.ps1 -Agent <trae|kimi|doubao> -Title "<type>(<scope>): 摘要"
```

脚本内置五道闸门，任一不通过立即停手，不产生任何远端改动：

1. 只在本人 `dev/*` 分支
2. 工作区必须干净
3. 不落后 `master`
4. 每个提交署名完整
5. 不触碰禁区文件（`.env`、密钥、`*.tar`、`data/`、日志等）

**禁止绕过脚本**：不得本地 merge 后直推（GH006 会拒），不得 `--admin` 强合，不得关闭分支保护。脚本拒绝时必须交回人工判断，不得改用其他手段硬推。

---

## 3. 开始工作前的固定动作

每次会话开始，按顺序执行，缺一不可：

```powershell
git status          # 必须干净或有明确归属的改动
git fetch --all
git pull --rebase origin master    # 先吸收主干最新
```

- 如果 `git status` 有不是你本次改动的内容，**停下来问人**，不要继续。
- 如果 `pull --rebase` 产生冲突，按第 6 节处理，不要硬跳过。

---

## 4. 提交规范（强制）

```
<type>(<scope>): <一句话摘要>

[ai:<trae|kimi|doubao|human>]
```

- `type`：`feat` / `fix` / `refactor` / `docs` / `chore` / `test` / `perf`
- 署名行 `[ai:xxx]` **必须存在**，取值 `[ai:trae]`、`[ai:kimi]`、`[ai:doubao]`、`[ai:human]` 之一。
  由 `.githooks/commit-msg` 强制校验，缺失或写错（如 `[ai:gpt]`）都会被拒绝提交。
- 人手工提交时写 `[ai:human]`。
- 一次提交只做一件事，不要混合无关改动。
- 禁止 `--no-verify` 跳过钩子。

示例：

```
fix(backend): 修正订单状态机并发更新丢单

[ai:kimi]
```

---

## 5. 目录领地（减少冲突）

改到自己领地之外的文件时，**先确认对方没在改**，并在提交信息里说明原因。

| 目录 / 文件 | 主责 | 说明 |
|---|---|---|
| `zhuxiang-jiu/backend/` | Trae | 后端核心逻辑，改动需跑测试 |
| `zhuxiang-jiu/deploy/` | Trae | 部署脚本与隧道件，**高危，改动前必须问人** |
| `docker-compose*.yml` | Trae | 容器编排，改动影响全局 |
| `taro-app/` | Kimi | 小程序前端 |
| `docs/`（除 `ai-handoff/`） | Kimi | 设计文档、复盘、说明 |
| `docs/ai-handoff/` | 共享 | 各方写自己的交接单，不改他人已归档的 |
| `prometheus/` `grafana/` | 豆包 | 监控配置与面板（自 v2.0 起由 Trae 移交豆包） |
| `pg-agent-ops/` | 豆包 | PG 运维 Agent，改动需跑 `pytest` |
| `.githooks/` | 豆包 | 提交校验钩子，改动后必须实测一次拒绝/放行 |
| `scripts/` | 共享 | 新建文件可用，改已有文件先沟通 |

**绝对禁区（任何 AI 都不得改）**：

- `C:\ProgramData\ssh\sshd_config`（PC 侧 SSH 配置）
- ECS 侧 `\EcsMount`、`\EcsSweep` 任务及其脚本
- 任何密钥、Token、`.env` 中的凭据值（只能引用变量名）

---

## 6. 冲突处理

1. 冲突由**后合并的一方**解决。
2. 解决时逐处阅读双方意图，**禁止**用 `checkout --ours` / `checkout --theirs` 整文件覆盖。
3. `backend/`、`docker-compose*.yml` 的冲突必须报告给人，不得自行裁决。
4. 解决后必须验证：后端改动跑 `pytest`，前端改动跑构建，配置改动跑 `docker compose config`，监控改动跑 `docker compose config` 或 `promtool check config`。

---

## 7. 交接机制（跨 AI 传递上下文）

各 AI 的会话上下文互不相通。**换手前必须留交接单。**

- 位置：`docs/ai-handoff/HANDOFF-<YYYYMMDD>-<工具名>.md`
- 必含：本次改了什么、当前分支与提交、未完成的点、踩到的坑、下一步建议
- 接手方开工前**先读最新一份交接单**（按日期取最新，不区分是谁写的）

模板见 `docs/ai-handoff/_TEMPLATE.md`。

---

## 8. 安全与数据

- 不打印、不回读、不填写任何密码 / 私钥 / Token 值。
- 新增含敏感信息的文件必须同时加入 `.gitignore`，且永不提交。
- 不提交 `*.tar`、`*.tgz`、`data/`、日志、转储文件（`.gitignore` 已覆盖，不要用 `-f` 强推）。
- 在 ECS 只读挂载卷上**禁止**运行 pytest / git CLI / 递归枚举（会挂死），详见 `.trae/rules/p-drive-dev.md`。

---

## 9. 完成后自检清单

- [ ] 提交信息带 `[ai:trae]` / `[ai:kimi]` / `[ai:doubao]` 之一
- [ ] 已推送到自己的 `dev/*` 分支
- [ ] 没有误改他人领地文件（或已在提交信息中说明）
- [ ] 已写交接单（如果工作未完成）
- [ ] 没有提交任何敏感信息或大文件

---

## 10. 碰"以前的"东西怎么办

### 铁律：历史只追加，不改写

本仓库有 2000+ 提交、多个远程分支、三台 ECS 依赖它。改写历史（reset / rebase 已推送的提交 / 强行改写）会导致：
- 另一个工位的 HEAD 悬空、索引错乱
- GitHub 上已有 PR 引用旧提交，全部失效
- 所有人被迫重新克隆

**因此：已经推到远程的提交，一律不改写。**

### 三种情况，三种做法

| 你想做的事 | 正确做法 | 严禁操作 |
|---|---|---|
| 改很久以前写的**代码内容** | 正常修改 + 提交，就是普通开发 | — |
| 撤销某个**已经推送**的提交 | `git revert <hash>` 生成反向提交 | `git reset --hard` 后强推 |
| 把旧提交的改动**搬到当前分支** | `git cherry-pick <hash>` | — |
| 只想改**最近一次**、尚未推送的提交信息 | `git commit --amend` | 对已推送的提交 amend |
| 找回误删的提交 | `git reflog` 找到后 `cherry-pick` | — |
| 改动别人分支上的内容 | 先沟通，由该分支所有者自己改 | 直接往别人分支提交 |

### 唯一允许改写历史的情形

必须**同时**满足以下全部条件，缺一不可：

1. 人明确下达指令
2. 通知其他 AI 停手，且三个工位都 `git status` 干净
3. 先建备份分支：`git branch backup/before-rewrite-<日期>`
4. 只由一个工具执行
5. 推送用 `--force-with-lease`，**绝不用 `--force`**

### 处理历史遗留分支

仓库里存在 `agent/*` 系列（旧的并行开发分支）和已废弃的 `origin/main`。
不要基于它们继续开发，也不要在未确认的情况下删除。

如需清理，先跑一次检查把"未合并提交"列出来，交由人决定：

```powershell
git for-each-ref --format="%(refname:short)" refs/remotes/origin | ForEach-Object {
    $n = git rev-list --count "origin/master..$_"
    if ($n -gt 0) { "$_ 未合并 $n 个提交" }
}
```

### 操作**另一个** GitHub 仓库

本规则只约束 `zhuxiang-jiu` 这一个仓库。若要在别的项目上工作：

- 用**独立目录**，不要放进 `D:\网站架构设计`
- 每个仓库各自维护一份 `AGENTS.md`
- 不要把两个仓库的 worktree 混在一个 `.git` 里

---

## 11. 自动化脚本编写约定（PowerShell 5.1 / worktree）

> 2026-12-13 新增。起因：`scripts/ai-merge.ps1` 在 Kimi 工位连续踩了三个坑——找不到 `gh`、推送被误判为失败、日志写不进去。三次都是"脚本不够皮实"，环境本身没坏。

本机脚本可能被三种宿主调用：PowerShell 7（Claude/终端）、**Windows PowerShell 5.1**（Kimi、Trae 客户端内置终端）、Git Bash。写脚本时一律按 **5.1 是下限** 来兼容。

### 11.1 原生命令的 stderr 会中止脚本

`git`、`gh`、`docker` 会把进度写到 stderr。PS 5.1 在 `$ErrorActionPreference = 'Stop'` 下会把它包装成 `NativeCommandError` 直接中止脚本，**即使命令本身成功了**。

标准写法：

```powershell
$out = @(& git push origin $branch 2>&1 | ForEach-Object { "$_" })
if ($LASTEXITCODE -ne 0) { throw "推送失败: $($out -join ' | ')" }
```

要点：

- `2>&1 | ForEach-Object { "$_" }` 把错误记录转成纯字符串；少了这一层，后续 `| Select-Object` 会把 ErrorRecord 再打到错误流，看起来像失败。
- 成败看 `$LASTEXITCODE`，不要依赖异常。
- 需要失败即停时，用 `$ErrorActionPreference = 'Continue'` + 每一步显式检查，而不是全局 `Stop`。

### 11.2 不能假设 `gh` 在 PATH 里

客户端进程可能在 `gh` 安装前就已启动，子进程继承的是旧 PATH 快照。必须回落查找：

```powershell
$GhExe = (Get-Command gh -CommandType Application -ErrorAction SilentlyContinue).Source
if (-not $GhExe) {
    foreach ($c in @(
        'C:\Program Files\GitHub CLI\gh.exe',
        'C:\Program Files (x86)\GitHub CLI\gh.exe',
        (Join-Path $env:LOCALAPPDATA 'GitHubCLI\gh.exe')
    )) { if (Test-Path -LiteralPath $c) { $GhExe = $c; break } }
}
if (-not $GhExe) { throw '找不到 gh，请安装: winget install --id GitHub.cli' }
& $GhExe auth status    # 提前检查登录态，别等合并时才报错
```

### 11.3 worktree 的 `.git` 是文件，不是目录

`D:\网站架构设计-kimi\.git` 是一个文本指针文件，内容形如 `gitdir: D:/网站架构设计/.git/worktrees/...`。任何"往 `.git` 下写日志"的代码都会报 `找不到路径的一部分`。

正确解析公共 `.git` 目录：

```powershell
$gitCommon = (& git -C $dir rev-parse --path-format=absolute --git-common-dir 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $gitCommon) {
    $gitCommon = (& git -C $dir rev-parse --git-common-dir 2>$null)
}
$gitCommon = (($gitCommon | Select-Object -First 1) -as [string]).Trim()
if (-not [System.IO.Path]::IsPathRooted($gitCommon)) { $gitCommon = Join-Path $dir $gitCommon }
$gitCommon = [System.IO.Path]::GetFullPath($gitCommon)
if (Test-Path -LiteralPath $gitCommon -PathType Leaf) {
    $p = (Get-Content -LiteralPath $gitCommon -TotalCount 1 -Encoding UTF8) -replace '^gitdir:\s*', ''
    if ($p) { $gitCommon = Split-Path (Split-Path $p.Trim() -Parent) -Parent }
}
```

### 11.4 读无 BOM 文件必须显式指定编码

PS 5.1 的 `Get-Content` 默认按系统 ANSI 解码（中文环境是 GBK），读 UTF-8 无 BOM 文件会乱码——中文路径一旦乱码就必然找不到文件。

- 读文件：`Get-Content -LiteralPath $f -Encoding UTF8`
- 脚本文件本身：存成 **UTF-8 with BOM**，否则 5.1 读脚本源码就会乱码
- 写日志：`[System.IO.File]::AppendAllText($path, $line, (New-Object System.Text.UTF8Encoding($false)))`

### 11.5 脚本自检清单

新增或修改 `scripts/*.ps1` 后，至少做到：

1. 语法在 7 和 5.1 下都能通过：`[System.Management.Automation.Language.Parser]::ParseFile(...)`
2. 先用 `-DryRun` 验证闸门与路径解析，再做真实推送
3. 模拟客户端环境跑一次——把 GitHub CLI 从 PATH 里摘掉：
   `$env:PATH = (($env:PATH -split ';') | Where-Object { $_ -notlike '*GitHub CLI*' }) -join ';'`
4. 改动 `ai-merge.ps1` 时，必须至少在一个 **worktree**（非主工位）里跑通一次，不能只在主工位验证
5. 合并成功但日志写失败时，脚本只提示、不改退出码——合并结果优先于记录