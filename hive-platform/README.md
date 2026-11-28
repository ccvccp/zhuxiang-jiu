# hive-platform（V9.0 任务平台服务层）

对应设计文档《Agent群Token资源优化模型-可开发部署方案-V9.0》第 56—72 章。
双入口：**入口 A** = MCP Server（TRAE CN 客户端驱动），**入口 B** = 站点后端 REST + 异步回调。

## 一、目录结构

```
hive/
  settings.py        运行期配置（环境变量，缺失 fail-closed）
  errors.py          错误码 + 人话提示
  validator.py       表 69-1 契约 17 字段校验 + 签名
  guard.py           危险动作守卫（删除/发布/合并/付款/授权）
  contract_prompt.md 第 70 章契约提示词（prompts/）
  docindex.py        /v1/arch/query 的文档索引
  mcp_tools.py       表 63-1 七动词 handler
  server.py          入口 A(/mcp) + 入口 B(/v1/entry/backend/*) + /v1/arch/query
  orchestrator.py    任务编排
  blackboard.py      任务状态机（Redis）
  acceptance.py      验收闸门（平台重算）
  evidence_check.py  第 71 章证据核验
  scoring.py         评分
  diffscan.py        差异扫描
  drafting.py        契约草案生成
  artifacts.py       产物存储
  budget_fuse.py     第 65 章预算熔断
  compress.py        Token 压缩
  prompt_prefix.py   提示词前缀
  xrouter.py         模型路由
  repository.py      Postgres 持久化
  tenants.py         租户注册表 + QPS 配额
  schema.py          sql/ 建表定义
tests/               373 例，全中文命名
sql/001_init.sql     基础表
sql/002_add_acceptance.sql  验收表
prompts/contract_prompt.md  契约提示词模板
```

## 二、七动词（表 63-1）

| 动词 | 作用 | 人类保留点 |
| --- | --- | --- |
| `hive_plan` | 意图 → 契约草案（含澄清项） | — |
| `hive_submit` | 提交契约 | `human_confirmed` 必填 true |
| `hive_status` | 状态 / 用量 / 闸门 / 是否需人 | — |
| `hive_evidence` | 拉证据包（均含哈希） | — |
| `hive_verdict` | 回写验收结论（平台现算） | — |
| `hive_amend` | 补丁修订（预算只可下调） | `human_confirmed` 必填 true |
| `hive_escalate` | 升级人工仲裁 | — |

## 三、路由

| 入口 | 方法 / 路径 | 鉴权 | 超时 / 重试 |
| --- | --- | --- | --- |
| A | `POST /mcp` | `Authorization: Bearer <HIVE_CN_TOKEN>` + `X-Hive-Tenant` + `X-Hive-Client` | 流式，30 分钟长连接 |
| B | `POST /v1/entry/backend/review` | `X-Hive-Ts` + `X-Hive-Sign` | 60s / 0 次 |
| B | `POST /v1/entry/backend/task` | 同上 | 30s / 2 次 |
| B | `POST /v1/entry/backend/summarize` | 同上 | 20s / 1 次 |
| B | `GET /v1/arch/query` | 同上 | 20s / 1 次 |
| — | `GET /health` | 无 | 只读观测 |

签名（代码 57-2）：`HMAC-SHA256(secret, ts + "." + body)`，时间戳偏差 > 300s 拒绝；
请求带 `X-Idempotency-Key`（`{contract_id}:{sha256(body)[:16]}`），幂等 24 小时。
平台 → 站点回调（`/api/hive/callback/review|task`）同样带 `X-Hive-Ts` / `X-Hive-Sign`，双向验签。

## 四、环境变量

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `HIVE_ENV` | 否 | `dev` | `prod` 时进入生产校验 |
| `HIVE_MCP_HOST` | 否 | `127.0.0.1` | 只监听内网，由 nginx 反代 |
| `HIVE_MCP_PORT` | 否 | `8100` | |
| `HIVE_REDIS_URL` | 否 | `redis://127.0.0.1:6379/0` | 幂等键 / 黑板书 / QPS 计数 |
| `HIVE_PG_DSN` | 是（持久化） | — | 缺失时契约无法落库 |
| `HIVE_ARTIFACT_ROOT` | 是（证据） | — | 证据文件根目录 |
| `HIVE_DOCS_ROOT` | 否 | — | 未配置时 `/v1/arch/query` 直接 503 |
| `HIVE_CONTRACT_SECRET` | 是 | — | 契约签名密钥 |
| `HIVE_CN_TOKEN` | 是（入口 A） | — | Bearer 令牌，缺失则入口 A 全 401 |
| `HIVE_SITE_SECRET` | 是（入口 B） | — | HMAC 共享密钥，缺失则入口 B 全 401 |
| `HIVE_CALLBACK_TIMEOUT` | 否 | `10` | 回调超时（秒） |
| `HIVE_TOKEN_CAP` | 否 | `900000` | 单任务 Token 绝对闸门 |
| `HIVE_CALLS_CAP` | 否 | `80` | 单任务调用次数绝对闸门 |
| `HIVE_LOG_LEVEL` | 否 | `INFO` | |

站点侧（`zhuxiang-jiu/backend`）另配：`HIVE_BASE_URL`（默认 `https://hive.zxjiu.com`）、
`HIVE_SHARED_SECRET`（= 平台 `HIVE_SITE_SECRET`，同一值）、`HIVE_SITE_TENANT`、`HIVE_SITE_ENTRY`、
`HIVE_REVIEW_MODE`（`off|observe|enforce`）、`HIVE_TASK_MODE`（`off|assist|full`）、
`HIVE_SUMMARY_MODE`（`off|on`）。**三开关默认 off**，非法值一律落 `off`。

## 五、本地运行与测试

依赖：Python 3.11+、Redis、Postgres（测试全用假实现，不需要真依赖）。

```bash
pip install -r requirements.txt
# 启动（开发）
HIVE_ENV=dev HIVE_CN_TOKEN=xxx HIVE_SITE_SECRET=yyy \
HIVE_CONTRACT_SECRET=zzz HIVE_PG_DSN=... HIVE_ARTIFACT_ROOT=./artifacts \
python -m hive.server
```

测试（按 P 盘纪律不得在挂载盘直跑）：

```powershell
rclone sync pc:D:\网站架构设计\hive-platform "$env:TEMP\hivechk" --exclude ".git/**"
python -c "import subprocess,sys; r=subprocess.run([sys.executable,'-m','pytest','-q'],cwd=r'%TEMP%\hivechk',capture_output=True,text=True); print(r.stdout[-3000:]); print('RC',r.returncode)"
```

当前基线：**373 例全绿**。

## 六、部署（Windows Server）

### 6.1 目标机与盘位

| 项 | 值 |
| --- | --- |
| 实例 | `i-2zebz5dnx9903xdsbi7m`（华东1 杭州） |
| 公网 IP | `39.107.43.149`（`hive.zxjiu.com` 的 A 记录指向此 IP） |
| 操作系统 | Windows Server（无图形桌面） |
| 数据盘 1 | `d-2ze4q9pyo91zy3qv279t` ESSD AutoPL 80 GiB / 5800 IOPS → **D:** |
| 数据盘 2 | `d-2ze07r378z8p9mw3j5fb` ESSD AutoPL 2000 GiB / 50010 IOPS → **E:** |

平台与站点后端**同机部署**：`HiveMCP` 监听 `127.0.0.1:8100`，站点后端 `zhuxiang-jiu`
监听 `127.0.0.1:8080`，由同一个 `HiveNginx` 分别反代 `/mcp` 与 `/v1/entry/backend/`。
因此入口 B 的来源白名单默认 `127.0.0.1` + `39.107.43.149`（`02-stack.ps1 -SiteIps`、
`entry_health.ps1 -SiteIps` 两处同值），站点换机时只改这两个参数。

NTFS 簇统一 64 KB（PostgreSQL 推荐），并关闭 last access 时间戳降低元数据写放大。

### 6.2 目录职责

| 盘 | 目录 | 用途 |
| --- | --- | --- |
| D: | `D:\hive` | 应用 + venv + `.env` |
| D: | `D:\nginx` | nginx for Windows（站点配置放 `conf\conf.d`） |
| D: | `D:\certs` | win-acme 落地的 PEM（`<域名>-chain.pem` / `<域名>-key.pem`） |
| D: | `D:\acme` | 80 端口 ACME webroot |
| D: | `D:\win-acme`、`D:\nssm` | 证书与服务管理二进制 |
| D: | `D:\redis` | Memurai 数据目录 |
| D: | `D:\logs` | `nginx\`、`health\`、`hive.out.log`、`hive.err.log` |
| E: | `E:\pgsql` | PostgreSQL 程序与 PGDATA |
| E: | `E:\artifacts` | 证据产物根目录 |
| E: | `E:\docs` | `/v1/arch/query` 的文档索引源 |
| E: | `E:\backups` | `pg\` 与 `artifacts\` 备份 |

### 6.3 密钥与配置

`D:\hive\.env`（ACL 收敛到 `SYSTEM` + `Administrators`，不进 NSSM 注册表）：

```
HIVE_ENV=prod
HIVE_MCP_HOST=127.0.0.1
HIVE_MCP_PORT=8100
HIVE_REDIS_URL=redis://127.0.0.1:6379/0
HIVE_PG_DSN=postgresql://hive:<口令>@127.0.0.1:5432/hive
HIVE_ARTIFACT_ROOT=E:\artifacts
HIVE_DOCS_ROOT=E:\docs
HIVE_CONTRACT_SECRET=<32 字节随机>
HIVE_CN_TOKEN=<32 字节随机>
HIVE_SITE_SECRET=<32 字节随机>
HIVE_TOKEN_CAP=900000
HIVE_CALLS_CAP=80
HIVE_LOG_LEVEL=INFO
```

`run-hive.ps1` 逐行读入并注入**当前进程**环境后再拉起 `hive.server`，密钥不出现在命令行与注册表。

### 6.4 上线顺序

1. `01-disks.ps1`（默认 DRY-RUN 盘点；加 `-Apply` 才初始化 GPT / NTFS 64K 簇 / 建 21 个目录）
2. 装二进制：Python 3.11 venv → `D:\hive\venv`；nginx for Windows → `D:\nginx`；NSSM → `D:\nssm`；win-acme → `D:\win-acme`；Memurai；PostgreSQL 16（`PGDATA=E:\pgsql\data`，`listen_addresses='127.0.0.1'`）
3. 建库建角色 + 跑 `sql/001_init.sql`、`sql/002_add_acceptance.sql`
4. `02-stack.ps1`（预检 → 生成 `hive-entry-allow.conf` → 挂 include → 防火墙只放 80/443 → `.env` 模板 + ACL → 注册 `HiveMCP` / `HiveNginx`，不自动启动）
5. 编辑 `D:\hive\.env` 填真实密钥，然后 `Start-Service HiveMCP`
6. `issuance.ps1`（win-acme webroot 首签 → `D:\certs\hive.zxjiu.com\` → 自动创建续期计划任务 → `nginx -t` 通过才 reload）
7. `Start-Service HiveNginx`
8. `entry_health.ps1 -Local` 留证（证书 / 双入口 / 回调 / 磁盘 / 服务 / 积压）
9. TRAE CN 侧按 `deploy\trae\hive-mcp.json` 填 `${HIVE_CN_TOKEN}` 并重启
10. 站点侧（同机 `zhuxiang-jiu\backend`）`.env` 配 `HIVE_BASE_URL=https://hive.zxjiu.com` 与 `HIVE_SHARED_SECRET`（= 平台 `HIVE_SITE_SECRET`），确认监听 `127.0.0.1:8080` 后启动；入口 B 白名单已含 `127.0.0.1`

### 6.5 产物位置

| 产物 | 位置 |
| --- | --- |
| 磁盘初始化 / 目录骨架 | `p:\deploy\windows\01-disks.ps1` |
| 栈落地（nginx + 防火墙 + .env + 服务） | `p:\deploy\windows\02-stack.ps1` |
| 服务启动包装（.env 注入） | `p:\deploy\windows\run-hive.ps1` |
| 证书首签 + 续期（win-acme） | `p:\deploy\tls\issuance.ps1` |
| nginx 双入口（80 ACME + 443 反代） | `p:\deploy\nginx\hive-entry.conf` |
| 巡检（对外探测 + 本机自检） | `p:\deploy\entry_health.ps1` |
| TRAE CN MCP 配置模板 | `p:\deploy\trae\hive-mcp.json` |
| Linux 旧机归档（不再使用） | `p:\deploy\tls\issuance.sh`、`p:\deploy\entry_health.sh` |
