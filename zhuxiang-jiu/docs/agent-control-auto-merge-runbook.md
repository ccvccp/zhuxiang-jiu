# 受控自动合并：隔离仓库冒烟与分仓库启用手册

## 1. 当前交付边界

本手册对应任务 5。当前仓库只交付并验证了 **off / shadow** 能力，全部 GitHub 行为使用 fake 或 `MockTransport`；**没有执行真实 enforced 冒烟，没有真实合并，没有部署，也没有生产启用**。

真实 enforced 是独立的外部验收步骤，必须同时满足：

1. 用户明确指定一个隔离测试仓库，给出其规范 `OWNER/REPO` 和数值 repository ID；
2. 用户针对该仓库中某一个现有测试 PR 单独确认允许合并；
3. 操作者再次核对确认文本、PR 号、当前 head/base、数据库绑定和 active Lease；
4. 本手册的 off、shadow、阻断、恢复和紧急停止证据均已取得；
5. 目标绝不是正式仓库 `ccvccp/zhuxiang-jiu`。该仓库被 CLI 永久硬拒绝，即使 allowlist 和 confirmation 都写成它也一样。

正式仓库及 PR #7 不是 smoke target。PR #7 只允许只读检查；不得为它修改 workflow、推送、创建审查或执行合并。

## 2. 安全不变量

- 一个测试 PR 必须已经由真实控制面流程绑定到当前 task、当前 revision、当前 head 和 base；不得用 SQL 手工伪造 binding、Lease、审查、CI、配额、审计或文档事实。
- active attempt、revision 和 fencing token 从数据库读取，数据库中只有 Lease token 哈希。当前 worker 必须通过安全环境注入自己的原始 Lease token，最终仍由 `ClaimService._own` 校验 token 哈希、current attempt/revision、fencing、状态和有效期。
- 无法取得当前 worker 的原始 Lease token 时停止；不得从哈希反推、随机生成或借用其他 attempt 的 token。
- 服务前先通过现有 `GitHubClient` 的只读 `GET /repos/OWNER/REPO` 核验 `full_name` 与数值 ID。
- `MergeService` 是唯一判定/执行入口。shadow 只持久化真实判定，不创建 merge operation，不调用 merge。
- enforced 先做第二次完整判定；head、base、策略、审查、CI、红线、停止或 fencing 任一变化都会阻断旧资格。
- 超时只进入 `reconciling` 对账；未确认远端 merged 前不得重试 merge。
- 自动合并只更新代码基线。生产部署仍须第四阶段逐次人工授权。
- CLI stdout 只有 `repository`、`pull_request`、`decision_id`、`status`、`commit` 五个字段，不得输出 `blockers`，也不得把 token、DSN、原始异常、SQL、请求头或 GitHub payload 写入证据。具体阻断码只能凭 decision ID 从 `merge_decisions.blockers_json` 只读回读。

## 3. 角色、变量和证据目录

以下为**未来经授权的外部验收模板，不是本轮已执行命令**。

| 变量 | 含义 | 来源 |
| --- | --- | --- |
| `ISOLATED_REPOSITORY` | 用户指定的隔离仓库规范名 | 用户书面指定，再与 GitHub 元数据核对 |
| `EXPECTED_REPOSITORY_ID` | GitHub 数值 repository ID | 只读 `gh api repos/... --jq .id` |
| `PR` | 已存在的一次性低风险文本 PR | 用户针对此 PR 单独确认 |
| `DECISION_ID` | 每次服务返回的判定 UUID | CLI 的脱敏 JSON |
| `EVIDENCE_DIR` | 本次验收证据目录 | 验收负责人建立，限制访问 |

建议在证据索引记录 UTC 时间、操作者、授权原文位置、仓库、repository ID、PR、head/base、命令退出码和脱敏 JSON 文件名。**不要记录环境变量中的秘密值。**

取得规范仓库名和数值 ID：

```bash
gh api "repos/${ISOLATED_REPOSITORY}" --jq '{full_name: .full_name, id: .id}'
EXPECTED_REPOSITORY_ID="$(gh api "repos/${ISOLATED_REPOSITORY}" --jq '.id')"
ISOLATED_REPOSITORY="$(gh api "repos/${ISOLATED_REPOSITORY}" --jq '.full_name')"
```

如果名称大小写或 ID 与授权单不一致，停止并重新确认，不要自动改绑。

## 4. 建立一次性低风险文本 PR

仅在用户指定的隔离仓库执行：

1. 从受保护的默认分支建立一个一次性分支。
2. 只新增或修改一个无执行语义的文本文件，例如 `smoke/auto-merge-20261129.txt`。
3. 不得触碰 `.github/workflows/**`、CODEOWNERS、部署、迁移、权限、支付、认证、生产配置或秘密文件。
4. 创建 PR 到允许的 base（默认 `main`），记录 PR 号、完整 40 位 head/base SHA 和 changed files。
5. 由真实任务流创建/更新 task revision 和 PR binding；必须反映当前 head/base 与真实文档审查版本。
6. 由当前 worker 正常 claim 任务并保持 heartbeat，使 active attempt 在判定期间有效。
7. 获取当前 head 的独立审查、required checks、分支保护、secret scanning、配额、审计和文档审查事实；任何缺失都先保持 shadow/blocked。

只读证据：

```bash
gh pr view "${PR}" --repo "${ISOLATED_REPOSITORY}" \
  --json number,state,isDraft,mergedAt,headRefOid,baseRefName,baseRefOid,files,reviews,statusCheckRollup
```

证据要求：changed files 只有约定文本路径；base/head 与真实 binding 一致；PR 为 open 且未 merged。不得为了让测试通过而手工改数据库事实。

## 5. 先验证 off 关闭态

off 是服务层模式，不是 CLI 的第三个 mode。关闭态验证不访问真实 GitHub 写接口：

```bash
cd zhuxiang-jiu/backend
python -m pytest \
  tests/agent_control/test_merge_service.py::test_off_mode_does_not_read_github_or_create_operation \
  -q -o log_cli=false
```

同时检查运行环境：

- `AGENT_AUTO_MERGE_REPOSITORIES` 为空或不包含目标仓库时，enforced 必须失败关闭；
- persisted policy 未启用时不得产生 eligible shadow/enforced；
- 需要立即停止时使用既有控制面的 global/repository emergency stop，而不是删除事实或伪造通过。

证据：测试结果、当前开关的脱敏截图/导出、零 merge operation。不要记录 DSN 或 token。

## 6. 单仓库 shadow

### 6.1 环境

```bash
cd zhuxiang-jiu/backend
export AGENT_CONTROL_ENABLED=true
export AGENT_CONTROL_DATABASE_URL='<通过安全环境注入的受控数据库 DSN>'
export AGENT_AUTO_MERGE_REPOSITORIES="${ISOLATED_REPOSITORY}"
# 从当前 active worker 的秘密运行时注入；不得从数据库哈希生成。
read -rsp 'Current worker lease token: ' AGENT_AUTO_MERGE_LEASE_TOKEN; echo
export AGENT_AUTO_MERGE_LEASE_TOKEN
# 现有 GitHubClient 需要服务 token；优先使用 AGENT_GITHUB_TOKEN。
read -rsp 'GitHub service token: ' AGENT_GITHUB_TOKEN; echo
export AGENT_GITHUB_TOKEN
```

allowlist 会去除空项、trim 并去重，但规范化后必须恰好只有当前仓库。不要把正式仓库或其他测试仓库加入同一进程。

### 6.2 执行

```bash
set -o pipefail
python -m scripts.smoke_agent_auto_merge \
  --repository "${ISOLATED_REPOSITORY}" \
  --expected-repository-id "${EXPECTED_REPOSITORY_ID}" \
  --pull-request "${PR}" \
  --mode shadow \
  --confirmation '' | tee "${EVIDENCE_DIR}/shadow-initial.json"
pipe_status=("${PIPESTATUS[@]}")
python_rc=${pipe_status[0]}
tee_rc=${pipe_status[1]}
printf 'python_rc=%s tee_rc=%s\n' "${python_rc}" "${tee_rc}" >&2
```

管道后的第一条语句必须立即保存 `PIPESTATUS`；任何其他命令都会覆盖它。用 `python_rc` 核验 Python 的真实退出码，不得用 `tee_rc` 或后续命令的 `$?` 代替；`tee_rc` 也必须为 0，否则证据文件写入失败。`set -o pipefail` 同时保证管道状态不会被 tee 的 0 掩盖。

Python 退出码约定：shadow 判定完成为 `0`；有效 merged 为 `0`；blocked/failed/reconciling，以及 merged 缺失或非法 commit 为非零 `1`；CLI、元数据、绑定、Lease 或系统校验等前置错误为 `2`。JSON 是唯一可归档的 CLI 输出。

预期：

- 先完成只读仓库元数据身份核验；
- 从数据库读取精确绑定的 active attempt/fencing/head；
- `_own` 校验通过后才继续；
- eligible 时状态为 `shadow`，blocked 时状态为 `blocked`；
- 两种情况下 `commit` 均为空；
- **零 merge 调用、零 `merge_operations`，PR 保持 open/unmerged。**

### 6.3 对账证据

用 CLI 返回的 `DECISION_ID` 在批准的只读数据库控制台执行：

```sql
SELECT id,binding_id,policy_version,eligible,blockers_json,mode,attempt_id,fencing_token,decided_at
FROM merge_decisions
WHERE id = :decision_id;

SELECT count(*) AS operation_count
FROM merge_operations
WHERE decision_id = :decision_id;
```

初始 shadow 的 `operation_count` 必须为 0。再以只读 GitHub 命令确认 PR 未合并：

```bash
gh pr view "${PR}" --repo "${ISOLATED_REPOSITORY}" --json state,mergedAt,headRefOid,baseRefOid
```

## 7. 阻断场景：每项独立制造、取证、恢复

每轮只改变一个事实。每轮保存：变更前 shadow JSON、只读远端事实、变更后 JSON、decision ID、数据库判定以及零 operation 证据。阻断后不要继续 enforced。本章每一处“预期某 blocker”都指凭当次 decision ID 只读回读 `merge_decisions.blockers_json`；CLI 的五字段输出不含 `blockers`，不得从 stdout 推断具体阻断码。

### 7.1 失败或缺失 CI

- 在隔离 PR 上让某个 required check 真实失败，或移除一个非 workflow 的测试输入使检查缺失；不得修改正式仓库 workflow。
- 重跑 shadow，只读回读该 decision 的 `blockers_json`，预期 `required_checks_not_green`。
- 恢复真实全绿，并确认 checks 属于当前 head，而不是旧 commit。

### 7.2 新增 commit 或强制推送

- 在约定文本文件新增一行并推送，产生新 head；强制推送场景只在该隔离分支另行授权后执行。
- 旧 binding/head 不再具备资格。CLI 可能因找不到精确 active binding 直接拒绝；若已取得 decision，只读回读 `blockers_json`，预期 `head_binding_mismatch`、`head_changed` 或 `facts_changed`。
- 不得直接 UPDATE binding 追赶 head。必须由真实任务流产生新 revision/binding，并重新取得当前 head 的审查和 CI。

### 7.3 更换 base

- 将隔离 PR 改到非允许 base，或让 base 前进产生新 base SHA。
- 只读回读该 decision 的 `blockers_json`，预期 `invalid_base_or_state`、`base_binding_mismatch`、`base_changed` 或 `base_ref_changed`。
- 恢复允许 base 后仍需重新判定，不能复用旧 decision。

### 7.4 红线文件

- 不修改任何 workflow。可在隔离 PR 临时增加一个无敏感内容的测试路径，例如 `smoke/auth-smoke.txt`，命中既有红线规则。
- 只读回读该 decision 的 `blockers_json`，预期 `redline_path`，零 merge operation。
- 删除该测试文件后，以新 head 重新完成真实审查、CI、文档同步和 binding。

### 7.5 审查和四章文档

分别验证：非独立批准、changes requested、未解决阻断审查、reviewed source hash 过期。只读回读各 decision 的 `blockers_json`，预期 `independent_review_blocked` 或 `document_review_stale`。

只能通过真实独立审查和真实文档流程恢复；不得手工将 blocker 清零或修改 reviewed hash。

### 7.6 分支保护、secret scanning、配额与审计

- 分支保护或 required checks 缺失必须阻断。
- secret scanning 未通过必须阻断。
- 配额/审计不可用必须失败关闭，不能改写成 true。
- 故障注入优先使用 fake/MockTransport 自动化测试；若外部环境没有受控故障注入能力，不声称完成真实故障验收。

聚焦离线证据命令：

```bash
python -m pytest tests/agent_control/test_merge_service.py \
  tests/agent_control/test_merge_policy.py tests/agent_control/test_github_client.py \
  -q -o log_cli=false
```

### 7.7 紧急停止

1. 通过既有控制面设置 repository 或 global emergency stop，记录操作审计。
2. 重跑 shadow，只读回读该 decision 的 `blockers_json`，预期 `emergency_stop`；停止事实读取失败时预期 `emergency_stop_unavailable`。
3. 两者都不得产生 merge operation。
4. 只有事故负责人授权后才能清除停止，并再次完整 shadow。

### 7.8 Lease、fencing 与策略变化

- 停止 heartbeat 并等待 Lease 自然过期，或使用既有受控 worker 生命周期制造 stale attempt；不得伪造 token/fencing。
- 预期 CLI 找不到 active bound Lease，或 `_own` 抛出 stale，零 merge。
- 第二次判定前发生策略变化时，input hash/facts changed 必须阻断旧资格。
- 恢复需要真实新 attempt 和当前 revision，不得复用过期 fencing。

### 7.9 超时和停止后的对账

当前只用自动化 fake 验证超时，不向真实 GitHub 制造模糊写请求：

```bash
python -m pytest \
  tests/agent_control/test_merge_service.py::test_merge_timeout_enters_reconciling_without_retry \
  tests/agent_control/test_merge_reconciler.py -q -o log_cli=false
```

真实 enforced 若发生自然超时：

1. 记录 `reconciling` 和 decision ID，**不得再次调用 merge**；
2. 由既有 `MergeReconciler` 只读查询真实 PR 状态；
3. 只有远端明确 merged、head/base/binding/decision 全部一致且 commit 为完整 40 位小写 SHA 时才补记；
4. open/unmerged 或任何身份矛盾进入人工阻断；
5. 对账完成前不恢复自动执行。

## 8. 恢复全绿并重新 shadow

阻断矩阵完成后：

1. PR 最终仍只含约定的一次性文本变更，base 正确；
2. 当前 head 具有独立批准，无 changes requested/未解决阻断；
3. required checks、分支保护和 secret scanning 真实通过；
4. 四章文档审查版本与 binding 同步；
5. 配额、审计、服务账号和 Lease 均真实有效；
6. emergency stop 已获授权清除；
7. 新 shadow 返回 eligible/`shadow`，数据库可回读同一事实版本，operation count 仍为 0；
8. 操作者与第二复核人签署“可进入单仓库 enforced”的证据索引。

任何一项缺失都停留在 off/shadow。

## 9. 单仓库 enforced（仅未来单独授权）

> 本轮没有执行本节。只有用户明确指定隔离仓库，并针对 `${ISOLATED_REPOSITORY}` 的 PR `#${PR}` 单独确认允许真实合并后，才可执行。不得把本手册的存在视为授权。

执行前逐项朗读并核对：

- 仓库不是正式仓库；
- GitHub `full_name` 和数值 ID 与授权单一致；
- PR 号、当前 head/base 与授权单一致；
- allowlist 规范化后只有该仓库；
- confirmation 必须逐字符为 `MERGE TEST PR IN OWNER/REPO`，其中 `OWNER/REPO` 与 `--repository` 完全一致；
- 当前 worker Lease token 只通过秘密环境注入；
- 最新 shadow 全绿且紧急停止已复核。

```bash
export AGENT_AUTO_MERGE_REPOSITORIES="${ISOLATED_REPOSITORY}"
set -o pipefail
python -m scripts.smoke_agent_auto_merge \
  --repository "${ISOLATED_REPOSITORY}" \
  --expected-repository-id "${EXPECTED_REPOSITORY_ID}" \
  --pull-request "${PR}" \
  --mode enforced \
  --confirmation "MERGE TEST PR IN ${ISOLATED_REPOSITORY}" \
  | tee "${EVIDENCE_DIR}/enforced-${PR}.json"
pipe_status=("${PIPESTATUS[@]}")
python_rc=${pipe_status[0]}
tee_rc=${pipe_status[1]}
printf 'python_rc=%s tee_rc=%s\n' "${python_rc}" "${tee_rc}" >&2
```

管道后的第一条语句必须立即保存 `PIPESTATUS`，任何其他命令都会覆盖它。必须同时满足 `python_rc=0`、`tee_rc=0`、JSON `status=merged`，且 `commit` 为完整小写 40 位十六进制 SHA，才可判定真实合并成功；不得用 tee 的退出码代替 Python 退出码。`set -o pipefail` 保证管道状态也不会被 tee 的 0 掩盖。

merged 缺失或含非法 commit 时，CLI 输出 `status=reconciling`、空 `commit` 并非零退出，必须转入人工对账，禁止重试。`blocked`、`failed` 或其他 `reconciling` 也都不是通过，尤其不得盲目重试 merge。

## 10. enforced 后对账与关闭测试 PR

远端只读证据：

```bash
gh pr view "${PR}" --repo "${ISOLATED_REPOSITORY}" \
  --json number,state,mergedAt,mergeCommit,headRefOid,baseRefName,baseRefOid
gh api "repos/${ISOLATED_REPOSITORY}/commits/<MERGE_COMMIT>" \
  --jq '{sha: .sha, parents: [.parents[].sha]}'
```

数据库只读证据：

```sql
SELECT o.id,o.decision_id,o.status,o.merge_commit,o.error_text,o.requested_at,o.completed_at
FROM merge_operations o
WHERE o.decision_id = :decision_id;

SELECT sequence,action,resource_type,resource_id,result,occurred_at
FROM audit_events
WHERE resource_type = 'merge_operation'
  AND resource_id = :operation_id
ORDER BY sequence;

SELECT topic,aggregate_id,status,attempts,created_at
FROM notification_outbox
WHERE aggregate_id = :operation_id
ORDER BY created_at,event_id;
```

核对：PR merged、merge commit 与数据库一致；operation 只有一条；requested/completed 或 reconciling/reconciled 审计链合理；无 token/DSN/payload 泄漏。

若测试 PR 未合并且验收已结束，由用户授权后只关闭该隔离 PR：

```bash
gh pr close "${PR}" --repo "${ISOLATED_REPOSITORY}" \
  --comment 'Controlled auto-merge smoke completed; closing disposable test PR.'
```

保存最终只读状态。不要关闭或修改任何正式 PR。

## 11. 回滚与紧急关闭开关

按速度从小到大使用，并记录每项真实审计证据：

1. **立即停止外部合并**：通过既有控制面启用 global 或 repository emergency stop。 enforced 最终事务会再次检查，已 pending 的远端超时仍走对账。
2. **收回 enforced allowlist**：将 `AGENT_AUTO_MERGE_REPOSITORIES` 置空并按受控流程重启相关 worker；保留 shadow/off 所需事实。仅修改 shell 但未应用到运行进程不算完成。
3. **禁用 persisted policy**：通过既有管理接口禁用该仓库的 `auto-merge:OWNER/REPO` 策略；不得删除历史 decisions/operations。
4. **停止新任务调度**：按既有运行手册关闭 scheduler/worker；这不替代 emergency stop，也不会自动解决已发出的远端请求。
5. **必要时撤销服务 token**：在 GitHub 侧撤销授权，保留审计。对账若因此不可读，应明确标记事实不可用，而不是猜 merged。

任何回滚都不得删除审计、伪造成功或触发部署。恢复启用必须重新完成单仓库 shadow 和人工授权。

## 12. 分仓库启用规则

- 默认 off；一次只启用一个用户批准的仓库，禁止把多个仓库放入同一 enforced allowlist。
- 每个仓库独立核对数值 ID、规范 full_name、策略版本、allowed base、merge method、required checks、红线和服务账号权限。
- 每个 PR 仍需独立授权和精确 confirmation；仓库级启用不是批量 PR 合并授权。
- 新仓库先完成 off → shadow → 阻断矩阵 → 全绿 shadow → 单独 enforced 验收。
- 任一仓库出现红线、审计/配额故障、陈旧 fencing 或对账不一致，立即缩小或清空 allowlist，并启用相应 emergency stop。
- 正式仓库始终禁止作为 smoke target；本手册不构成对正式仓库的生产启用。

## 13. 验收证据索引模板

| 阶段 | 仓库 / PR | head / base | decision ID | 状态 / blocker | operation 数 | 远端只读证据 | 审计证据 | 复核人 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| off | 待填 | 待填 | N/A | 待填 | 0 | N/A | 待填 | 待填 |
| shadow 初始 | 待填 | 待填 | 待填 | 待填 | 0 | 待填 | 待填 | 待填 |
| CI / head / base / 红线 | 待填 | 待填 | 待填 | 待填 | 0 | 待填 | 待填 | 待填 |
| 停止 / Lease / 超时 | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 |
| 全绿 shadow | 待填 | 待填 | 待填 | 待填 | 0 | 待填 | 待填 | 待填 |
| enforced 外部验收 | **未授权 / 未执行** | N/A | N/A | N/A | N/A | N/A | N/A | N/A |

**当前结论：off/shadow 自动化契约可交付；真实 enforced 冒烟待用户指定隔离仓库并针对具体 PR 单独确认，当前不得写成通过。**
