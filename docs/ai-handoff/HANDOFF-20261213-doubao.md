# HANDOFF-20261213-doubao

## 1. 本次改了什么

协作规则由「Trae + Kimi 双 AI 版」升级为「Trae + Kimi + 豆包 三方版」，并全部实测验证。

- `AGENTS.md`：工位表加豆包、分支图加 `dev/doubao`、目录领地加豆包四项（`prometheus/` `grafana/` `pg-agent-ops/` `.githooks/`）、自检清单补署名、第 10 节「三个工位」口径。
- `docs/AI协作开发规则.md`：升级 v2.0，新增第十一节「规则自检验证表」，历史代码规则保留并三方化。
- `scripts/ai-worktree.ps1`：参数化，`-Agent trae|kimi|doubao|all`，支持 `-Init` / `-Remove` / 默认状态；主工位禁止移除；状态表增加「落后 master N 个提交」。
- 新建 `D:\网站架构设计-doubao`（`dev/doubao`），已推送远程。

## 2. 当前分支与提交

- master：`836072aa`（已含三方规则 v2.0）
- dev/trae：`836072aa`
- dev/doubao：`836072aa`（报告提交后前移）
- dev/kimi：本地 `836072aa`，远程仍 `f4c49b20`

## 3. 未完成的点

1. `origin/dev/kimi` 需要 Kimi 自己推一次：`git push --force-with-lease origin dev/kimi`。
2. GitHub 分支保护规则未在本次核对（Settings → Branches）。
3. 豆包接手 `prometheus/` `grafana/` 后，Trae 侧如有本地未提交的监控改动，需要先沟通再合并。

## 4. 踩到的坑

- `dev/trae` 上有 3 个「规则提交」是内容重复的旧副本（master 已通过别的路径有了同内容），直接 rebase 会被 Git 判定为 skipped cherry-pick，属正常现象。
- rebase 后推 `dev/trae` 被拒（非快进），只能用 `--force-with-lease`；旧提交内容已在 master，无丢失。
- `.githooks/commit-msg` 必须保持 LF，`git ls-files --eol` 显示 `i/lf w/lf` 才算正常。

## 5. 下一步建议

- Kimi 开工先 `git pull --rebase origin master` 再 `git push --force-with-lease origin dev/kimi`，把远程分支对齐。
- Trae 下次改监控配置前，先看 AGENTS.md 第 5 节，监控已归豆包。
- 任何人新建工位统一用 `powershell -File scripts\ai-worktree.ps1 -Agent <名字> -Init`，不要再手工 `git worktree add`。

[ai:doubao]