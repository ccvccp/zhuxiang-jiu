# Kimi × Trae 双 AI 协作开发规则

> 版本 v1.0 ｜ 制定日期 2026-12-13
> 适用仓库：`git@github.com:ccvccp/zhuxiang-jiu.git`
> 配套文件：根目录 `AGENTS.md`（AI 必读）、`scripts/ai-worktree.ps1`（工作区管理）、`.githooks/commit-msg`（提交校验）

---

## 一、为什么必须隔离工作区

如果两个 AI 同时打开 `D:\网站架构设计`，会立刻发生三件事：

1. **文件互相覆盖** —— Trae 刚改完 `backend/app.py`，Kimi 基于旧内容又写一遍，前一次改动消失。
2. **Git 索引打架** —— 两边同时执行 git 命令，会抢 `.git/index.lock`，报 `Unable to create index.lock: File exists`，严重时索引损坏。
3. **上下文盲区** —— 各自以为看到的是最新代码，实际对方已经改了。

**结论：不是"最好隔离"，而是"必须隔离"。**

`git worktree` 是唯一正确的做法：它与 `git clone` 的区别在于**共享同一个 `.git` 对象库**，所以分支、提交历史、对象存储都是同一份，只有工作文件和 HEAD 各自独立。两个目录看到的是同一个仓库的两个"工位"。

```
D:\网站架构设计          ← Trae 工位，分支 dev/trae
D:\网站架构设计-kimi     ← Kimi 工位，分支 dev/kimi
        └──── 共享 D:\网站架构设计\.git ────┘
```

---

## 二、一次性落地步骤

按顺序做完这 6 步，环境就绪。

### 步骤 1：确认主仓库干净

```powershell
cd D:\网站架构设计
git status
```

必须输出 `nothing to commit, working tree clean`。有未提交改动先处理掉。

### 步骤 2：创建两个常驻分支

```powershell
git branch dev/trae
git branch dev/kimi
```

### 步骤 3：建立 Kimi 工作区

```powershell
powershell -File D:\网站架构设计\scripts\ai-worktree.ps1 -Init
```

脚本会自动：创建 `D:\网站架构设计-kimi` → 检出 `dev/kimi` → 输出验证结果。

### 步骤 4：把 Trae 切到自己的分支

在 `D:\网站架构设计` 执行：

```powershell
git checkout dev/trae
git push -u origin dev/trae
```

Kimi 侧同理：

```powershell
cd D:\网站架构设计-kimi
git push -u origin dev/kimi
```

### 步骤 5：启用提交信息校验钩子

```powershell
cd D:\网站架构设计
git config core.hooksPath .githooks
```

之后任何缺少 `[ai:trae]` / `[ai:kimi]` 标识的提交会被直接拒绝。

### 步骤 6：在 GitHub 上保护 master

仓库 Settings → Branches → Add branch protection rule：

- 分支名：`master`
- 勾选 **Require a pull request before merging**
- 勾选 **Do not allow bypassing the above settings**

这一步是最后防线：防止某个 AI 一时冲动直接推 master。

---

## 三、日常协作流程

### 3.1 每天开工（两个 AI 各自执行）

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

[ai:trae]    或    [ai:kimi]
```

### 3.3 收工

```powershell
git push origin dev/trae     # 或 dev/kimi
```

如果工作没做完，写一份交接单：

```
docs/ai-handoff/HANDOFF-20261213-kimi.md
```

### 3.4 合并到主干（人来做）

推荐用 GitHub Pull Request：

1. 在 GitHub 上开 PR：`dev/kimi` → `master`
2. 人工 review 改动
3. 有冲突在 PR 页面解决，或本地解决后重推
4. 合并后，两边各自：

```powershell
git fetch --all
git pull --rebase origin master
```

**顺序很重要**：Kimi 的改动合并进 master 后，必须在 Trae 侧拉一次，ECS 三台才能通过挂载看到新代码。

---

## 四、目录领地划分

目的是让两个 AI 尽量不碰同一个文件。

| 目录 / 文件 | 主责 | 冲突风险 | 说明 |
|---|---|---|---|
| `zhuxiang-jiu/backend/` | Trae | 高 | 后端核心，改动前后端必须跑通测试 |
| `zhuxiang-jiu/deploy/` | Trae | **极高** | 部署脚本、隧道件，改错会导致 ECS 失联 |
| `prometheus/` `grafana/` | Trae | 低 | 监控配置 |
| `docker-compose*.yml` | Trae | 高 | 影响全局服务编排 |
| `taro-app/` | Kimi | 中 | 小程序前端 |
| `docs/`、根目录 `*.md` | Kimi | 低 | 文档产出 |
| `scripts/` | 共享 | 中 | 新建可用，改已有先打招呼 |
| `.trae/` | Trae | 低 | 编辑器规则，Kimi 不要动 |

**跨领地改动的正确姿势**：在提交信息里写清楚原因，例如

```
fix(backend): 修正订单幂等键拼接错误（Kimi 跨领地修复，已通知 Trae）

[ai:kimi]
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
| compose 配置 | `docker compose config` 无报错 |
| 部署脚本 | 在测试环境跑一遍，不直接上生产 |

---

## 六、Kimi 的三种接入方式怎么适配

| Kimi 形态 | 能力 | 适配规则 |
|---|---|---|
| **Kimi CLI / Kimi for Coding** | 能读写本地文件、执行命令 | 完全按本规则执行，工作区用 `D:\网站架构设计-kimi` |
| **Kimi 网页版（上传文件）** | 只能读你上传的内容，不能改本地 | 只能做**方案设计、代码审阅、文档撰写**；产出以补丁或文档形式交给人，由人落到仓库；不得声称已修改文件 |
| **Kimi API 自建 Agent** | 取决于你的封装 | 按 CLI 模式要求，必须能在独立 worktree 内运行 |

**判断标准只有一条**：这个 AI 能不能自己执行 `git` 命令并写本地文件？

- 能 → 走 worktree 隔离，正常提交
- 不能 → 只做「出主意 + 写文档」，改代码由能落地的那个工具做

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

**Q：两个 AI 能不能改同一个文件？**
不能同时改。要改就约定先后：A 改完提交推送 → B 先 pull 再改。谁先谁后，在人这边排个序。

**Q：`D:\网站架构设计-kimi` 会不会让 ECS 看到重复文件？**
不会。ECS 只挂 `D:\网站架构设计`。Kimi 工作区对 ECS 完全不可见，这是它不会污染生产的关键。

**Q：Kimi 的改动怎么让线上生效？**
Kimi 提交 → 合入 master → Trae 侧 pull → ECS 通过只读挂载读到。三步，缺一不可。

**Q：能不能直接 clone 一份给 Kimi？**
不建议。clone 出来的是独立仓库，分支和提交历史不共享，最后要人工比对合并，比 worktree 麻烦得多。

**Q：worktree 占多少额外空间？**
几乎不占。它共享 `.git` 对象库，只额外存一份工作文件（你仓库 5242 个受控文件，约几百 MB）。

**Q：想删掉 Kimi 工作区怎么办？**
```powershell
cd D:\网站架构设计
git worktree remove D:\网站架构设计-kimi
```
删除前先确认 Kimi 侧没有未提交改动。

---

## 九、配套文件清单

| 文件 | 作用 | 谁读 |
|---|---|---|
| `AGENTS.md` | 总约定，最高优先级 | 所有 AI 开工必读 |
| `docs/AI协作开发规则.md` | 本文档，详细说明 | 人 + AI |
| `scripts/ai-worktree.ps1` | 工作区创建 / 状态检查 | 人 |
| `.githooks/commit-msg` | 强制 AI 署名 | git 自动执行 |
| `.trae/rules/*.md` | Trae 专属行为规则 | Trae |
| `docs/ai-handoff/` | 交接单存放 | 两个 AI 互相读 |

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

本仓库现状：2002 个提交，2026-08-19 至今，远程有多条分支，三台 ECS 依赖它。

改写历史会同时引爆三件事：

1. **worktree 双工位崩坏** —— 两个工位共享同一个对象库，历史一变，另一个工位的 HEAD 指向一个不存在的提交，`git status` 直接报错。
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
- 删除远程分支

### 10.4 万一必须改写

五个条件全部满足才能动手：

```powershell
# 1. 两个工位都干净
git -C D:\网站架构设计 status --short
git -C D:\网站架构设计-kimi status --short

# 2. 建备份分支（这条最重要，是后悔药）
git branch backup/before-rewrite-20261213

# 3. 通知另一个 AI 停手

# 4. 单人操作，改完推送用
git push --force-with-lease origin <分支名>
```

`--force-with-lease` 比 `--force` 安全：如果远程在你操作期间被别人推过，它会拒绝，避免覆盖他人工作。

### 10.5 仓库里现存的遗留问题

**a) 废弃的双主线 `origin/main`**

`origin/main` 停留在 8 月的旧状态，`master` 已领先它 1915 个提交。它是个历史残留，但名字极易误导——**任何 AI 都不得以 `main` 为基准开发**，一律用 `master`。

**b) `agent/*` 遗留分支**

仓库里有 6 条旧的 `agent/*` 分支，是此前并行开发的产物：

| 分支 | 最后提交 | 未合并提交 |
|---|---|---|
| `agent/inventory-redis-compat` | 2026-12-04 | **9 个** |
| `agent/1-kimi-work-team` | 2026-11-27 | 0 |
| `agent/external-json-recovery` | 2026-11-28 | 0 |
| 其余 3 条 | 2026-11-27~30 | 需逐条核查 |

**`agent/inventory-redis-compat` 上有 9 个提交没有合进 master**，可能是未完成的库存 Redis 兼容工作。处理建议：

```powershell
# 逐条列出所有未合并分支，不要凭印象删
git for-each-ref --format="%(refname:short)" refs/remotes/origin | ForEach-Object {
    $n = git rev-list --count "origin/master..$_"
    if ($n -gt 0) { "$_ 未合并 $n 个提交" }
}

# 看那 9 个提交到底是什么
git log --oneline origin/master..origin/agent/inventory-redis-compat
```

确认无用后再删除分支，删除是远程操作，需人确认。

**c) 没有标签**

2000 个提交一个 tag 都没有，出问题想回滚某个"稳定版本"时没有锚点。建议现在打一个：

```powershell
git tag -a v1.0-stable-20261213 -m "双 AI 协作规则落地时的稳定基线" master
git push origin v1.0-stable-20261213
```

### 10.6 想改的是**另一个** GitHub 项目

本规则只约束 `zhuxiang-jiu`。如果要在别的仓库工作：

- 用**完全独立的目录**，绝不放进 `D:\网站架构设计`
- 每个仓库自己维护一份 `AGENTS.md`
- 不要把两个仓库的 worktree 挂进同一个 `.git`
- 路径示例：`D:\其他项目` 与 `D:\其他项目-kimi`