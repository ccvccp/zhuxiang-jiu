# Trae × Kimi × 豆包 三方 AI 协作开发规则

> 版本 v2.0 ｜ 更新日期 2026-12-13（v1.0 双 AI 版 → 三方版）
> 适用仓库：`git@github.com:ccvccp/zhuxiang-jiu.git`
> 配套文件：根目录 `AGENTS.md`（AI 必读）、`scripts/ai-worktree.ps1`（工位管理）、`.githooks/commit-msg`（提交校验）

---

## 一、为什么必须隔离工作区

如果两个 AI 同时打开 `D:\网站架构设计`，会立刻发生三件事：

1. **文件互相覆盖** —— Trae 刚改完 `backend/app.py`，另一个工具基于旧内容又写一遍，前一次改动消失。
2. **Git 索引打架** —— 两边同时执行 git 命令，会抢 `.git/index.lock`，报 `Unable to create index.lock: File exists`，严重时索引损坏。
3. **上下文盲区** —— 各自以为看到的是最新代码，实际对方已经改了。

**结论：不是"最好隔离"，而是"必须隔离"。三方比两方更需要。**

`git worktree` 与 `git clone` 的区别：worktree **共享同一个 `.git` 对象库**，分支、提交历史、对象存储都是同一份，只有工作文件、索引、HEAD 各自独立。三个目录是同一个仓库的三张工位。

```
D:\网站架构设计          ← Trae 工位（主工位），分支 dev/trae
D:\网站架构设计-kimi     ← Kimi 工位，分支 dev/kimi
D:\网站架构设计-doubao   ← 豆包工位，分支 dev/doubao
        └──────── 共享 D:\网站架构设计\.git ────────┘
```

---

## 二、一次性落地步骤

### 步骤 1：确认主工位干净且在 dev/trae

```powershell
cd D:\网站架构设计
git status
git branch --show-current     # 必须是 dev/trae
```

### 步骤 2：建齐三个常驻分支

```powershell
git branch dev/trae    # 已存在会报 already exists，忽略
git branch dev/kimi
git branch dev/doubao
```

### 步骤 3：建 Kimi 与豆包工位

```powershell
powershell -File D:\网站架构设计\scripts\ai-worktree.ps1 -Agent all -Init
```

脚本会：为缺失的工位创建目录 → 检出/新建对应分支（基于 master）→ 配置 `core.hooksPath` → 打印状态表。

单独建某一个：`-Agent kimi -Init` / `-Agent doubao -Init`。

### 步骤 4：各工位首次推送

```powershell
cd D:\网站架构设计        ; git push -u origin dev/trae
cd D:\网站架构设计-kimi   ; git push -u origin dev/kimi
cd D:\网站架构设计-doubao ; git push -u origin dev/doubao
```

### 步骤 5：启用提交信息校验钩子

```powershell
cd D:\网站架构设计
git config core.hooksPath .githooks
```

worktree 共享 `.git/config`，设一次三个工位全部生效。之后缺少或写错 `[ai:xxx]` 的提交会被直接拒绝。

### 步骤 6：在 GitHub 上保护 master

仓库 Settings → Branches → Add branch protection rule：

- 分支名：`master`
- 勾选 **Require a pull request before merging**
- 勾选 **Do not allow bypassing the above settings**

这一步是最后防线：防止某个 AI 一时冲动直接推 master。

---

## 三、日常协作流程

### 3.1 每天开工（三个 AI 各自在自己的目录执行）

```powershell
git status                      # 确认干净
git fetch --all
git pull --rebase origin master # 吸收主干最新
```

### 3.2 干活中

- 只在自己的分支提交
- 一次提交只做一件事
- 提交信息格式：

```
<type>(<scope>): <摘要>

[ai:trae]    /    [ai:kimi]    /    [ai:doubao]
```

### 3.3 收工

```powershell
git push origin dev/trae     # 或 dev/kimi / dev/doubao
```

工作没做完，写交接单：

```
docs/ai-handoff/HANDOFF-20261213-doubao.md
```

### 3.4 合并到主干（必须走 PR）

`master` 已开启分支保护，本地 `git merge` 后直推会被 GitHub 拒绝（`GH006`）。唯一通道是 Pull Request：

```powershell
git push origin dev/<工具名>

gh pr create --base master --head dev/<工具名> `
  --title "docs(collab): 一句话说明" `
  --body "改了什么、为什么、验证了什么"

gh pr merge <PR编号> --merge
```

- 审批人数要求为 0（单人仓库无法自我审批），但**必须经过 PR**，合并动作本身有记录可追溯。
- PR 里能看到完整 diff，是"防 AI 一时冲动"的实际防线。
- 合并后三个工位各自同步：

```powershell
git fetch --all
git pull --rebase origin master
```

**顺序很重要**：Kimi / 豆包的改动合并进 master 后，必须在主工位（Trae）拉一次，ECS 三台才能通过只读挂载看到新代码。

---

## 四、目录领地划分

目的：让三个 AI 尽量不碰同一个文件。

| 目录 / 文件 | 主责 | 冲突风险 | 说明 |
|---|---|---|---|
| `zhuxiang-jiu/backend/` | Trae | 高 | 后端核心，改动前后端必须跑通测试 |
| `zhuxiang-jiu/deploy/` | Trae | **极高** | 部署脚本、隧道件，改错会导致 ECS 失联 |
| `docker-compose*.yml` | Trae | 高 | 影响全局服务编排 |
| `taro-app/` | Kimi | 中 | 小程序前端 |
| `docs/`（除 `ai-handoff/`） | Kimi | 低 | 文档产出 |
| `docs/ai-handoff/` | 共享 | 低 | 各写各的交接单 |
| `prometheus/` `grafana/` | 豆包 | 低 | 监控配置与面板（自 v2.0 起由 Trae 移交豆包） |
| `pg-agent-ops/` | 豆包 | 中 | PG 运维 Agent，改动需 `pytest` |
| `.githooks/` | 豆包 | 低 | 提交校验钩子，改后必须实测拒绝/放行 |
| `scripts/` | 共享 | 中 | 新建可用，改已有先打招呼 |
| `.trae/` | Trae | 低 | 编辑器规则，其他人不要动 |

**跨领地改动的正确姿势**：在提交信息里写清楚原因，例如

```
fix(backend): 修正订单幂等键拼接错误（豆包跨领地修复，已通知 Trae）

[ai:doubao]
```

---

## 五、冲突处理

### 5.1 基本原则

- **后合并的一方负责解冲突**
- 禁止整文件覆盖（`git checkout --ours` / `--theirs` 一律不许用）
- 高风险文件冲突必须报告给人：`backend/`、`docker-compose*.yml`、`zhuxiang-jiu/deploy/`

### 5.2 标准动作

```powershell
git pull --rebase origin master
# 出现冲突后
git status                    # 看哪些文件冲突
# 逐个打开文件，找到 <<<<<<< ======= >>>>>>> 标记
# 阅读双方意图后手工合并，删除标记
git add <解决后的文件>
git rebase --continue
```

### 5.3 rebase 出错想反悔

```powershell
git rebase --abort
```

### 5.4 验证要求

| 改动类型 | 必须验证 |
|---|---|
| 后端代码 | `pytest` 通过 |
| 前端代码 | 构建成功 |
| compose / 监控配置 | `docker compose config` 或 `promtool check config` 无报错 |
| 部署脚本 | 在测试环境跑一遍，不直接上生产 |

---

## 六、三个 AI 的接入形态怎么适配

| AI | 形态 | 适配规则 |
|---|---|---|
| **Trae** | IDE 内 Agent，能读写本地文件、执行命令 | 固定用 `D:\网站架构设计`，分支 `dev/trae` |
| **Kimi** | CLI / 网页版 / 自建 API Agent | CLI 用 `D:\网站架构设计-kimi`；网页版只能出方案和文档，改代码交给能落地的工具 |
| **豆包** | 本地 Agent（可执行命令）/ 网页版 | 本地 Agent 用 `D:\网站架构设计-doubao`；网页版只做设计、审阅、文档 |

**判断标准只有一条**：这个 AI 能不能自己执行 `git` 命令并写本地文件？

- 能 → 走 worktree 隔离，正常提交
- 不能 → 只做「出主意 + 写文档」，改代码由能落地的那个工具做，谁也不许声称"已改好文件"

---

## 七、绝对禁区

以下任何情况下都不得执行，违反可能造成生产事故：

1. 改 `C:\ProgramData\ssh\sshd_config`
2. 停用 / 删除 / 改写 ECS 侧 `\EcsMount`、`\EcsSweep` 任务及脚本
3. 在 ECS 只读挂载卷上跑 `pytest`、`git CLI`、`Get-ChildItem -Recurse`（会挂死）
4. `git push --force` 到 `master` 或他人分支
5. `git commit --no-verify` 跳过钩子
6. 提交密钥、Token、`.env` 中的真实凭据值
7. 用 `git add -f` 强推 `*.tar`、`*.tgz`、数据转储
8. 未经人确认，AI 自行把分支合并进 `master`

---

## 八、常见问题

**Q：三个 AI 能不能改同一个文件？**
不能同时改。要改就约定先后：A 改完提交推送 → B 先 pull 再改。顺序由人排。

**Q：`-kimi` / `-doubao` 目录会不会让 ECS 看到重复文件？**
不会。ECS 只挂 `D:\网站架构设计`。两个副工位对 ECS 完全不可见，这是它们不会污染生产的关键。

**Q：Kimi / 豆包的改动怎么让线上生效？**
提交 → 合入 master → 主工位 pull → ECS 通过只读挂载读到。三步，缺一不可。

**Q：能不能直接 clone 一份给豆包？**
不建议。clone 出来是独立仓库，分支和提交历史不共享，最后要人工比对合并，比 worktree 麻烦得多。

**Q：worktree 占多少额外空间？**
几乎不占。共享 `.git` 对象库，只额外存一份工作文件（仓库 5000+ 受控文件，约几百 MB）。三个工位约三份工作文件。

**Q：某个工位坏了/不想要了？**

```powershell
powershell -File D:\网站架构设计\scripts\ai-worktree.ps1 -Agent doubao -Remove
```

有未提交改动会拒绝；分支会保留不删；主工位不可移除。

---

## 九、配套文件清单

| 文件 | 作用 | 谁读 |
|---|---|---|
| `AGENTS.md` | 总约定，最高优先级 | 所有 AI 开工必读 |
| `docs/AI协作开发规则.md` | 本文档，详细说明 | 人 + AI |
| `scripts/ai-worktree.ps1` | 工位创建 / 移除 / 状态检查 | 人 |
| `.githooks/commit-msg` | 强制 AI 署名 | git 自动执行 |
| `.trae/rules/*.md` | Trae 专属行为规则 | Trae |
| `docs/ai-handoff/` | 交接单存放 | 三个 AI 互相读 |

---

## 十、修改历史代码与旧项目

### 10.1 一个关键区分

「修改以前的项目」在日常语境里混着三件完全不同的事，做法相反，先对号入座：

| 你实际想做的 | 性质 | 危险度 |
|---|---|---|
| 改三个月前写的一个模块 | 普通开发，只是文件比较老 | 低 |
| 撤销一个已经合进主干的错误提交 | 用反向提交抵消 | 中 |
| 修改提交历史本身（改信息、合并、删除提交） | **改写历史** | 高，原则上禁止 |

绝大多数情况都属于第一种，按正常流程走 `dev/*` 分支即可，不需要任何特殊操作。

### 10.2 为什么不能改写历史

本仓库现状：2000+ 提交，2026-08-19 至今，远程有多条分支，三台 ECS 依赖它。

改写历史会同时引爆三件事：

1. **worktree 工位崩坏** —— 三个工位共享同一个对象库，历史一变，其他工位的 HEAD 指向一个不存在的提交，`git status` 直接报错。
2. **GitHub PR 全部失效** —— 已有 PR 引用的 commit hash 不存在了。
3. **全量重新同步** —— 所有机器必须重新克隆，而不是 pull。

代价远大于收益。所以规则是：**已推到远程的提交，只追加，不改写。**

### 10.3 正确操作对照

| 需求 | 命令 | 说明 |
|---|---|---|
| 撤销已推送的提交 | `git revert <hash>` | 生成一个反向提交，历史保留，最安全 |
| 搬运旧提交到当前分支 | `git cherry-pick <hash>` | 只取那个提交的改动 |
| 改本地未推送的提交信息 | `git commit --amend` | 仅在还没 push 时可用 |
| 找回误删的提交 | `git reflog` → `git cherry-pick <hash>` | reflog 保留 90 天 |
| 撤销 merge | `git revert -m 1 <merge-hash>` | 不要用 reset |

**禁止清单**：

- `git reset --hard` 后强推
- 对已推送的提交 `git rebase -i`
- `git push --force`（只能用 `--force-with-lease`，且必须人授权）
- 删除远程分支而不先确认未合并提交

### 10.4 万一必须改写

五个条件全部满足才能动手：

```powershell
# 1. 三个工位都干净
git -C D:\网站架构设计 status --short
git -C D:\网站架构设计-kimi status --short
git -C D:\网站架构设计-doubao status --short

# 2. 建备份分支（这条最重要，是后悔药）
git branch backup/before-rewrite-20261213

# 3. 通知其他 AI 停手

# 4. 单人操作，改完推送用
git push --force-with-lease origin <分支名>
```

`--force-with-lease` 比 `--force` 安全：如果远程在你操作期间被别人推过，它会拒绝，避免覆盖他人工作。

### 10.5 仓库里现存的遗留问题

**a) 废弃的双主线 `origin/main`**

`origin/main` 停留在 8 月的旧状态，`master` 已远超它。它是历史残留，但名字极易误导——**任何 AI 都不得以 `main` 为基准开发**，一律用 `master`。旧状态已打 tag `archive/origin-main-20261213` 归档。

**b) `agent/*` 遗留分支**

仓库里有若干旧的 `agent/*` 分支，是此前并行开发的产物。已知 `agent/inventory-redis-compat` 上曾有 9 个提交未合进 master（已打 tag `archive/agent-inventory-redis-compat-20261213` 后清理）。

处理任何遗留分支前，先逐条列出未合并提交，不要凭印象删：

```powershell
git for-each-ref --format="%(refname:short)" refs/remotes/origin | ForEach-Object {
    $n = git rev-list --count "origin/master..$_"
    if ($n -gt 0) { "$_ 未合并 $n 个提交" }
}
```

确认无用后再删除分支，删除是远程操作，需人确认。

**c) 标签锚点**

已建立 `v1.0-stable-20261213` 作为双 AI 规则落地时的稳定基线。后续每次大改造合并进 master 后，建议再打一个日期 tag，方便回滚。

### 10.6 想改的是**另一个** GitHub 项目

本规则只约束 `zhuxiang-jiu`。如果要在别的仓库工作：

- 用**完全独立的目录**，绝不放进 `D:\网站架构设计`
- 每个仓库自己维护一份 `AGENTS.md`
- 不要把两个仓库的 worktree 挂进同一个 `.git`
- 路径示例：`D:\其他项目` 与 `D:\其他项目-doubao`

---

## 十一、规则自检：怎么证明规则真的生效

规则写完不算数，要能跑出结果。每条规则对应的验证动作：

| # | 规则 | 验证命令 | 通过标准 |
|---|---|---|---|
| 1 | 工位隔离 | `git worktree list` | 三个目录，分支互不相同 |
| 2 | 分支归属 | `git -C <dir> rev-parse --abbrev-ref HEAD` | 每个工位在自己分支上 |
| 3 | 署名强制 | 不带署名提交 | 被钩子拒绝，退出码非 0 |
| 4 | 署名合法 | 带 `[ai:doubao]` 提交 | 通过 |
| 5 | 非法署名 | 带 `[ai:gpt]` 提交 | 被拒绝 |
| 6 | 钩子不可绕过 | 检查规则与 review | `--no-verify` 列为禁区 |
| 7 | 钩子换行 | `file .githooks/commit-msg` | ASCII text，不是 CRLF，可执行 |
| 8 | 工位互不污染 | A 工位留改动，B 工位 `git status` | B 工位干净 |
| 9 | 主工位不可删 | `-Agent trae -Remove` | 拒绝执行 |
| 10 | 远程分支齐备 | `git ls-remote --heads origin` | 有 master / dev/trae / dev/kimi / dev/doubao |
| 11 | 主干同步 | 各工位 `rev-list --count HEAD..master` | 0 |

最近一次实测记录见 `docs/AI协作开发规则_三方验证报告_20261213.md`。

---

## 十二、自动化合并：AI 自己开 PR、自己合

### 12.1 授权来源与边界

人已明确授权（2026-12-13）：AI 完成开发后可以自动开 PR 并合并，不需要人手动点。授权**不包含**以下行为：

- 关闭或绕过 master 分支保护
- 用 `--admin` 强制合并
- 本地 merge 后直接推 master
- 合并任何触碰禁区文件的改动

### 12.2 一条命令

```powershell
powershell -File scripts\ai-merge.ps1 -Agent doubao -Title "fix(backend): 修正订单状态"
```

脚本按顺序做：检查闸门 → 推送分支 → 开 PR（已存在则复用）→ 合并 → 三个工位自动同步。

附加参数：

| 参数 | 作用 |
|---|---|
| `-NoMerge` | 只开 PR 不合并，留给人看 |
| `-DryRun` | 只跑检查，不推送、不开 PR |
| `-Body "..."` | 自定义 PR 描述 |

### 12.3 五道闸门

| # | 闸门 | 不通过时的行为 |
|---|---|---|
| 1 | 当前分支必须是本人的 `dev/*` | 拒绝，提示应切回的分支 |
| 2 | 工作区必须干净 | 列出未提交文件，拒绝 |
| 3 | 不能落后 `master` | 提示先 `pull --rebase` |
| 4 | 每个非 merge 提交都带 `[ai:*]` 署名 | 列出缺署名的提交，拒绝 |
| 5 | 改动不涉及禁区文件 | 列出命中文件，拒绝并交人工 |

禁区文件匹配规则：`.env*`、`sshd_config`、`*.pem`、`*.key`、`*.pfx`、`*.p12`、`*.tar`、`*.tgz`、`*.gz`、`*.dump`、`data/`、`logs/`。

### 12.4 合并后自动做的事

- 主工位、Kimi 工位、豆包工位依次 `fetch` + `rebase origin/master`
- 在 `.git/ai-merge.log` 追加一行记录：时间、AI、PR 号、master 版本、提交数、标题

### 12.5 失败怎么处理

脚本任何一步失败都会打印 `[X]` 并退出，**不会**半途推送或留下半成品 PR。处理顺序：

1. 按提示修（补提交、rebase、清理工作区）
2. 重新执行同一条命令
3. 如果闸门 5 被拒（禁区文件），必须人看过 diff 后手工在网页合并

### 12.6 为什么这样设计是安全的

- master 保护是**服务端**的，脚本再怎么写也绕不过 GH006
- 脚本只增加效率，不扩大权限：它用的还是 AI 自己的账号
- 每次合并都有 PR 记录 + 本地日志，可追溯、可回滚（`git revert`）