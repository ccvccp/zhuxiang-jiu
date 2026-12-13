# AGENTS.md — AI 协作开发总约定

> 本文件是**所有 AI 工具（Trae / Kimi / 其他）进入本仓库后必须先读的第一份文件**。
> 详细规则见 `docs/AI协作开发规则.md`；编辑器侧行为规则见 `.trae/rules/`。
> 本文件优先级高于任何 AI 的默认习惯，冲突时以本文件为准。

---

## 0. 一句话背景

竹香酒 / 信值电商全站：Node.js + PostgreSQL + Redis，Docker 容器化。
PC 上的 `D:\网站架构设计` 是**唯一权威副本**，三台 ECS 通过 rclone + WinFsp **只读挂载**它。

---

## 1. 最高优先级：工作区隔离铁律

**同一时刻，一个工作目录只能由一个 AI 工具操作。**

| 工具 | 固定工作目录 | 固定分支 |
|---|---|---|
| Trae | `D:\网站架构设计` | `dev/trae` |
| Kimi | `D:\网站架构设计-kimi` | `dev/kimi` |

- 两个目录通过 `git worktree` 共享同一个 `.git` 对象库，但工作区、索引、HEAD 完全独立。
- **禁止**两个 AI 打开同一个目录同时操作。
- **禁止**用 `git clone` 建第二份副本（会产生两个独立仓库，无法共享分支与对象）。
- 新建 Kimi 侧工作区：`powershell -File scripts\ai-worktree.ps1 -Init`

### 只读挂载的连锁约束

ECS 三台只挂载 `D:\网站架构设计`，**看不到 Kimi 的工作区**。

因此：**Kimi 的改动必须先合入 `master`，再由 Trae 侧 `git pull` 拉下，ECS 才能看到。**
这是硬性顺序，不能跳过。

---

## 2. 分支规则

```
master              ← 唯一可部署分支，受保护，AI 不得直接推送
├── dev/trae        ← Trae 常驻分支
└── dev/kimi        ← Kimi 常驻分支
```

- 所有 AI 只向自己的 `dev/<工具名>` 分支提交与推送。
- 大任务可在自己的 dev 分支下再开 `feature/<工具名>-<主题>`，完成后合回自己的 dev 分支。
- **禁止** `git push --force` 到 `master` 或他人的 `dev/*`。
- **禁止** AI 自行合并到 `master`。合并必须由人执行，或由人明确授权一次。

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
  由 `.githooks/commit-msg` 强制校验，缺失会被拒绝提交。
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
| `prometheus/` `grafana/` | Trae | 监控配置 |
| `taro-app/` | Kimi | 小程序前端 |
| `docs/` `*.md`（根目录文档） | Kimi | 设计文档、复盘、说明 |
| `scripts/` | 共享 | 新建文件可用，改已有文件先沟通 |
| `docker-compose*.yml` | Trae | 容器编排，改动影响全局 |

**绝对禁区（任何 AI 都不得改）**：

- `C:\ProgramData\ssh\sshd_config`（PC 侧 SSH 配置）
- ECS 侧 `\EcsMount`、`\EcsSweep` 任务及其脚本
- 任何密钥、Token、`.env` 中的凭据值（只能引用变量名）

---

## 6. 冲突处理

1. 冲突由**后合并的一方**解决。
2. 解决时逐处阅读双方意图，**禁止**用 `checkout --ours` / `checkout --theirs` 整文件覆盖。
3. `backend/`、`docker-compose*.yml` 的冲突必须报告给人，不得自行裁决。
4. 解决后必须验证：后端改动跑 `pytest`，前端改动跑构建，配置改动跑 `docker compose config`。

---

## 7. 交接机制（跨 AI 传递上下文）

两个 AI 的会话上下文互不相通。**换手前必须留交接单。**

- 位置：`docs/ai-handoff/HANDOFF-<YYYYMMDD>-<工具名>.md`
- 必含：本次改了什么、当前分支与提交、未完成的点、踩到的坑、下一步建议
- 接手方开工前**先读最新一份交接单**

模板见 `docs/ai-handoff/_TEMPLATE.md`。

---

## 8. 安全与数据

- 不打印、不回读、不填写任何密码 / 私钥 / Token 值。
- 新增含敏感信息的文件必须同时加入 `.gitignore`，且永不提交。
- 不提交 `*.tar`、`*.tgz`、`data/`、日志、转储文件（`.gitignore` 已覆盖，不要用 `-f` 强推）。
- 在 ECS 只读挂载卷上**禁止**运行 pytest / git CLI / 递归枚举（会挂死），详见 `.trae/rules/p-drive-dev.md`。

---

## 9. 完成后自检清单

- [ ] 提交信息带 `[ai:trae]` 或 `[ai:kimi]`
- [ ] 已推送到自己的 `dev/*` 分支
- [ ] 没有误改他人领地文件（或已在提交信息中说明）
- [ ] 已写交接单（如果工作未完成）
- [ ] 没有提交任何敏感信息或大文件