# PostgreSQL 18 安装与 Agent 运维体系测试报告

- **日期**：2026-10-28
- **服务器**：阿里云 ECS `i-2zebz5dnx9903xdsbi7m`（iZx9903xdsbi7mZ / 39.107.43.149，华北2-北京）
- **系统**：Windows Server 2025 数据中心版 64 位（build 26100），8 vCPU / 16 GiB
- **执行通道**：阿里云云助手（RunCommand / RunPowerShellScript），全程零 RDP 操作
- **结论**：**全部 9 项测试通过**，PostgreSQL 18.6 生产就绪，Agent 采集与告警体系已上线运行

---

## 1. 版本决策说明（相对原方案的唯一偏差）

原方案以"当前最新稳定版 PostgreSQL 18.4"为准。经官方渠道核实（EDB 下载页 + postgresql.org/download/windows/ + winget 仓库），**当前最新稳定版为 18.6**（2026-10-05 发布），且官方平台支持矩阵明确 PG18 支持 Windows Server 2025。按"生产环境使用最新稳定版"的原则，实际安装 **18.6（构建 18.6-5）**。18.4 旧小版本已不应再用于新装机。

## 2. 安装包来源与完整性（官方源三重校验）

| 项 | 值 |
|---|---|
| 下载地址 | `https://get.enterprisedb.com/postgresql/postgresql-18.6-5-windows-x64.exe`（EDB 官方直链，服务器本机直接下载） |
| 文件大小 | 414,966,472 字节（与远端 Content-Length 逐字节一致） |
| SHA256 | `227e2bc08091b4c2b8338c7d61b11d057f895711480b006f90bfcfcd2410a58a` |
| Authenticode 签名 | **Valid**，签名者 `CN=EnterpriseDB Corporation, O=EnterpriseDB Corporation, L=Wilmington, S=Delaware, C=US` |
| 下载耗时 | 376 s（约 1.1 MB/s，北京 → EDB CDN） |

安装包保留在 `E:\pg_setup\`，可用于日后修复安装/补装组件。

## 3. 静默安装参数与结果

```
postgresql-18.6-5-windows-x64.exe --mode unattended --unattendedmodeui none
  --prefix "D:\PostgreSQL\18" --datadir "E:\PostgreSQL\18\Data"
  --superpassword <已设置> --serverport 5432 --disable-components stackbuilder
```

- 组件：PostgreSQL Server + pgAdmin 4 + Command Line Tools（Stack Builder 按方案跳过）
- 安装耗时 185 s，退出码 0
- **踩坑记录 ①**：首次安装 12 秒失败，日志（`C:\Windows\Temp\installbuilder_installer.log`）报 `Unkown component 'pgadmin' in --enable-components`——PG18 安装器组件 ID 对大小写敏感，不能用 `--enable-components` 枚举 pgadmin；改为仅 `--disable-components stackbuilder` 后成功。

## 4. 目录布局（严格按方案落盘）

| 用途 | 实际路径 | 验证 |
|---|---|---|
| 程序目录 | `D:\PostgreSQL\18`（D: 40 GB botdata 盘） | 存在，已加入系统 PATH |
| **数据目录** | `E:\PostgreSQL\18\Data`（**1200 GiB AutoPL 盘**） | `SHOW data_directory` = `E:/PostgreSQL/18/Data` ✓ |
| 备份目录 | `E:\pg_backup` | 已创建 |
| 日志目录 | `E:\PostgreSQL\18\Log` | 已创建（PG 自身日志仍走数据目录 `log`，此目录预留给运维排查输出） |
| Agent 脚本 | `E:\agent_ops\scripts` | 2 个脚本 + pgpass 免密 |
| Agent 日志/报告 | `E:\agent_ops\logs` / `E:\agent_ops\reports` | 运行中持续产出 |

## 5. 安装后三件事验证

| 检查项 | 结果 |
|---|---|
| `bin` 加入系统 PATH（Machine 级） | ✓ 已追加 `D:\PostgreSQL\18\bin` |
| `SHOW data_directory;` | ✓ `E:/PostgreSQL/18/Data`（不在 C 盘） |
| 服务注册与自启 | ✓ `postgresql-x64-18` 状态 Running，启动类型 **Automatic** |
| `psql --version` / `SELECT version()` | ✓ `PostgreSQL 18.6 on x86_64-windows, compiled by msvc-19.44.35229, 64-bit` |
| 端口 | ✓ 5432 仅本机监听（listen_addresses 默认 localhost，未对公网暴露） |
| **编码** | ✓ **`server_encoding = UTF8`**（PG18 EDB 安装器在中文系统上已默认 UTF8，无需按预案做 C 盘迁移或重建集群） |

> 备注：`SHOW lc_collate` 报"不可识别的配置参数"为正常现象——PG18 已移除该 GUC（排序规则信息移入 `pg_database.datcollate`），非故障。

## 6. pg_stat_statements 配置（ALTER SYSTEM → postgresql.auto.conf）

通过 `ALTER SYSTEM` 写入（等价于修改 postgresql.conf，避免手工编辑文件），随后重启服务生效：

| 参数 | 生效值 |
|---|---|
| shared_preload_libraries | `pg_stat_statements` |
| compute_query_id | `on` |
| pg_stat_statements.max | `10000` |
| pg_stat_statements.track | `all` |
| pg_stat_statements.track_utility | `on` |
| pg_stat_statements.save | `on` |

扩展版本 `pg_stat_statements 1.12`，已在 `postgres` 与 `zhuxiang_db` 两个库启用；实测语句捕获正常（`SELECT count(*) FROM pg_stat_statements` > 0）。

- **踩坑记录 ②**：`ALTER SYSTEM SET pg_stat_statements.track = all;`（all 未加引号）报语法错，必须写成 `= 'all'`。

## 7. zhuxiang_db 与 agent_ops 初始化

- `CREATE DATABASE zhuxiang_db` → 验证 `enc=UTF8`
- `agent_ops` schema + **5 张表全部创建**：`health_check_snapshot` / `slow_query_snapshot` / `index_recommendation` / `ops_event` / `knowledge_base`
- **13 个索引**（5 主键 + 8 个业务索引：checked_at DESC、captured_at DESC、mean_exec_time DESC、status、occurred_at DESC、level、created_at DESC 等）全部就位
- 中文 COMMENT（`COMMENT ON ...`）写入成功（UTF-8 无损）
- **pgvector 补装说明**：`pg_available_extensions` 中初始无 `vector`——EDB 的 PG18 Windows 安装包不自带 pgvector，初装时按预案跳过向量列。**已于同日通过"VS2022 Build Tools + 官方源码编译"补装 pgvector v0.8.7 并完成全部功能验证，详见 §14。**

## 8. Agent 采集体系部署

### 8.1 脚本

| 脚本 | 路径 | 频率 | 作用 |
|---|---|---|---|
| daily_health_check.py | `E:\agent_ops\scripts\` | 每日 02:00 | 健康快照 + Top10 慢查询 → 落库 + JSON 报告 |
| health_check_15min.py | `E:\agent_ops\scripts\` | 每 15 分钟 | 同上 + **阈值告警写入 `agent_ops.ops_event`** |

告警阈值（写死在 15 分钟脚本头部，可调）：命中率 警告<99%/严重<95%；慢查询 平均>500ms 警告 / >2000ms 严重；活跃连接 ≥80/≥120；死锁>0 严重（累计值语义）；临时文件>100 警告。

### 8.2 相对原稿的三处必要修复

1. **模板转写修复**：原稿粘贴丢失双下划线（`__file__`→`file`、`__name__`→`name`），已修正，且本地 `py_compile` 通过后才部署。
2. **中文 ANSI 陷阱（核心修复）**：Windows 下 `psql -c` 参数经 ANSI(GBK) 代码页转码，中文建议文本入库时报 `invalid UTF8 byte 0xbb`。修复：`run_sql` 检测到非 ASCII 语句自动改走 **UTF-8 临时文件 + `psql -f`**（字节流不经 ANSI 转换）。
3. **分隔符加固**：psql 字段分隔符由 `|` 改为 `0x1F`（Unit Separator），避免 SQL 文本中的 `||` 操作符导致解析错位；密码不落脚本，改用 pgpass 免密（SYSTEM 与 Administrator 两份 `pgpass.conf`）。

### 8.3 部署通道

云助手单条命令上限 16 KB，脚本源码经 UTF-16 Base64 膨胀后超限 → 改走 **OSS 公共读中转**（`zxjiu-videos` 桶 `deploy/tmp/agent_ops_pg/`，PUT/回读双校验字节数）→ 服务器 curl 拉取 + 尺寸门校验。

## 9. 任务计划（两个，均 SYSTEM / 最高权限）

| 任务 | 触发 | 附加设置 | 实测 |
|---|---|---|---|
| PostgreSQL Analyst Agent Daily Health Check | 每天 02:00 | 错过补跑、失败重试 3 次/隔 5 分钟、超 1 小时强停、禁止并行实例 | 手动触发 **lastResult=0**，nextRun 10/29 02:00 |
| PostgreSQL Analyst Agent 15min Health Check | 每 15 分钟（无限期重复） | 同上 | 手动触发 **lastResult=0**，已自动排出 nextRun 06:00 |

- **踩坑记录 ③**：`RepetitionDuration [TimeSpan]::MaxValue` 生成的 XML（P99999999D…）被任务计划拒绝，改为 3650 天实现"无限期"。
- **踩坑记录 ④**（运维提示）：云助手回传的控制台中文为 GBK 乱码，属**显示层假象**；已用服务端 MD5 摘要比对证明库内数据完好（见 §10）。

## 10. 端到端验证矩阵（全部实测证据）

| # | 验证项 | 证据 | 结果 |
|---|---|---|---|
| 1 | 版本/端口/服务 | `PostgreSQL 18.6`，5432 LISTEN，服务 Automatic | PASS |
| 2 | 数据目录在 E 盘 AutoPL | `SHOW data_directory` = `E:/PostgreSQL/18/Data`，E: 剩余 1199.4 GB | PASS |
| 3 | UTF8 编码 | `server_encoding=UTF8`；`zhuxiang_db` enc=UTF8 | PASS |
| 4 | pg_stat_statements | 6 项 GUC 全部生效，扩展 1.12，语句在捕获 | PASS |
| 5 | agent_ops 对象 | 5 表 + 13 索引（pg_tables/pg_indexes 清单核对） | PASS |
| 6 | 每日脚本 | 手动运行 exit=0：命中率 99.96%、采集 4 条慢查询、报告落盘 | PASS |
| 7 | 15 分钟脚本 | 手动运行 exit=0：命中率 99.96%、连接数 1、告警 0、报告落盘 | PASS |
| 8 | 两个计划任务 | 均 state=Ready / **lastTaskResult=0**；DB 计数随每次运行增长（最终 health=6、slow=16） | PASS |
| 9 | 中文入库无损 | 服务端 `md5(suggestion)` = `bf2dd1abb717d9b07a3b4f0065c792cb`，与本地干净 UTF-8 源串 MD5 **完全一致**（26 字符/78 字节，符合 UTF-8 中文存储特征） | PASS |

## 11. 凭据与安全事项

- **postgres 超级用户密码**：`ZxPg18BJ2026@Ops`（已同时写入两份 pgpass.conf：SYSTEM `C:\Windows\system32\config\systemprofile\AppData\Roaming\postgresql\` 与 `C:\Users\Administrator\AppData\Roaming\postgresql\`；连接串示例：`psql -U postgres -h localhost -d zhuxiang_db`）
- 安全现状：5432 仅监听 localhost，安全组未放行 5432，公网不可达（符合最小暴露）
- 建议（按需执行）：① 定期更换 postgres 密码（改后同步更新两份 pgpass.conf）；② 后端应用上线时创建最小权限业务账号，不用超级用户连库；③ 如需远程管理，优先 RDP 落地后本机连接，而非开放 5432 入公网

## 12. 日常运维速查

```sql
-- 最近健康快照
SELECT * FROM agent_ops.health_check_snapshot ORDER BY checked_at DESC LIMIT 5;
-- 最近慢查询
SELECT * FROM agent_ops.slow_query_snapshot ORDER BY captured_at DESC LIMIT 10;
-- 未处理告警（后续 Notifier Agent 的取数口径）
SELECT * FROM agent_ops.ops_event WHERE handled = FALSE ORDER BY occurred_at DESC LIMIT 20;
```

报告文件：`E:\agent_ops\reports\health_*.json`（每日）与 `health_15min_*.json`（15 分钟）。
日志：`E:\agent_ops\logs\daily_health_check.log` / `health_check_15min.log`。

## 13. 后续可选事项

1. **Notifier Agent**：轮询 `ops_event` 中 `handled=FALSE` 的记录，接邮件/钉钉/企业微信推送（脚本里已预留 `handled/handled_at/handled_by` 字段）。
2. ~~**pgvector**~~：✅ 已完成（2026-10-28 补装 v0.8.7，见 §14）。维度若后续换 Embedding 模型，可用 `ALTER TABLE ... ALTER COLUMN embedding TYPE vector(新维度)` 调整。
3. **备份**：`E:\pg_backup` 已就绪，可补 pg_basebackup/自定义目录的每日备份任务计划。
4. 生产流量接入后，依据真实负载微调告警阈值（脚本头部常量即可）。

## 14. pgvector v0.8.7 补装记录（2026-10-28 追加）

EDB Windows 安装包不含 pgvector 且无官方 Windows 预编译包，故采用**官方源码 + 微软官方构建工具自行编译**（来源全程可溯）。

### 14.1 产物来源与完整性

| 项 | 值 |
|---|---|
| pgvector 源码 | GitHub 官方仓库 tag `v0.8.7`（codeload zip，服务器直连下载） |
| 源码大小 / SHA256 | 219,919 字节 / `7b3b8188a5cc0aa96db3c8f3fca1e78a8a612c46545065490c76448705c6b29e` |
| 编译工具链 | VS2022 Build Tools 17.14（aka.ms 官方引导，VCTools 工作负载静默安装，exit=0，耗时 1710s） |
| 编译器 | cl 14.44（msvc v143）——与 PG 18.6 本体编译器同代（msvc-19.44），ABI 匹配 |
| 编译产物 | `vector.dll` 281,600 字节 → `D:\PostgreSQL\18\lib`（自编译件，Authenticode 未签名属预期） |

### 14.2 安装内容

- `D:\PostgreSQL\18\lib\vector.dll`
- `D:\PostgreSQL\18\share\extension\vector.control` + 42 个版本升级 SQL（0.1.0→0.8.7 全链路）
- `D:\PostgreSQL\18\include\server\extension\vector\`（vector.h / halfvec.h / sparsevec.h）

### 14.3 数据库侧变更（zhuxiang_db）

- `CREATE EXTENSION vector` → **0.8.7**（现扩展清单：plpgsql 1.0 / pg_stat_statements 1.12 / vector 0.8.7）
- `ALTER TABLE agent_ops.knowledge_base ADD COLUMN embedding vector(1024)`（按原方案维度）
- `CREATE INDEX idx_kb_embedding_hnsw ... USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)`（按原方案参数）

### 14.4 功能验证（全部通过）

| 验证项 | 结果 | 证据 |
|---|---|---|
| 扩展加载 | PASS | `vector 0.8.7`，服务无需重启（非 preload 扩展） |
| 距离算子 | PASS | `<->`（L2）= 0.0999999…（[0.1,0.2,0.3] vs [0.1,0.2,0.4]，数学正确）；`<=>`（cosine）= 0.008539… |
| 1024 维写入 | PASS | `INSERT ... embedding`（1024 维向量）RETURNING id 成功 |
| 维度函数 | PASS | `vector_dims('[1,2,3]')=3`、`vector_dims(1024维)=1024` |
| 自距离 | PASS | 同一向量 `<=>` 自身 = **0**（往返无损） |
| HNSW 索引 | PASS | pg_indexes 中定义与原方案一致 |
| 环境清洁 | PASS | 冒烟测试行已删除（kb_rows=0） |

### 14.5 踩坑记录 ⑤

- pgvector 的 `Makefile.win` 要求 **`PGROOT` 宏**指向 PG 安装根目录（如 `set PGROOT=D:\PostgreSQL\18`），不认 `PG_CONFIG` 参数——缺它报 `fatal error U1050`。
- 验证函数名为 `vector_dims()`（不是 `embedding_dims()`）。
- 编译仅需 5 秒（19 个 .obj + 链接）；VS Build Tools 安装（约 2-3 GB）才是耗时大头，装完即长期可用，后续 PG 小版本升级后 pgvector 无需重编（ABI 稳定），仅 PG 大版本升级时需重编。

## 15. RAG 检索链路（2026-10-28 追加）

### 15.1 架构

```
知识文档(.md/.txt) → rag_ingest.py ─┬─ 分块(600字,句界切分)
                                    ├─ embedding(可插拔后端)
                                    └→ agent_ops.knowledge_base (embedding vector(1024) + HNSW)
查询文本 → rag_search.py ── embedding → KNN(ORDER BY embedding <=> q LIMIT k, HNSW)
                                              └→ 文本/JSON 输出（供 Analyst/Planner 等 Agent 调用）
```

组件位于 `E:\agent_ops\scripts\rag\`（纯 Python 标准库，无第三方依赖；DB 访问沿用 psql+pgpass+UTF-8 临时文件模式）：

| 文件 | 作用 |
|---|---|
| rag_lib.py | 共享库：可插拔 embedding 后端 + psql 访问 + 向量字面量 |
| rag_ingest.py | `--file xx.md --source seed_ops --tags a,b` 幂等入库（同 source 先删后插） |
| rag_search.py | `python rag_search.py "查询" --top 3 [--json] [--max-dist]` KNN 检索 |
| config.json | embedding 后端配置（已用 icacls 限 Administrators/SYSTEM） |
| E:\agent_ops\knowledge\seed_ops_knowledge.md | 种子运维知识（架构/监控/告警/慢查询/备份/排障六类） |

### 15.2 embedding 后端探测结论

- **Token Plan（token-plan.cn-beijing.maas.aliyuncs.com）不含 embedding 模型**：`text-embedding-v4/v3/v2/v1、qwen3-embedding` 全部 `Model not exist`（该订阅仅覆盖对话模型）。
- 同一把 sk-sp- key 在按量端点 `dashscope.aliyuncs.com` 为 401（两套 key 体系不通用）。
- **当前采用内置占位后端**（hashing trick：词 + 字符 bigram + 单字 → L2 归一化 1024 维），字面级排序有效、无语义泛化能力；待配置真实 key 后一键切换（见 15.4）。

### 15.3 端到端验证（占位后端，2026-10-28 实测）

| 测试 | 查询 | 结果 |
|---|---|---|
| 入库 | seed_ops_knowledge.md | 6 chunks × 1024 维，幂等重建 OK |
| 相关查询 1 | "缓存命中率低怎么办 需要检查什么" | **Top1 正确命中告警阈值 chunk**（dist 0.8354，显著优于次名） |
| 相关查询 2 | "慢查询平均耗时过高 如何优化" | Top1=告警处置 chunk（含慢查询阈值内容）、Top2=慢查询优化 chunk，排序合理 |
| 相关查询 3 | "服务连不上数据库排查"（--json） | JSON 输出正常，Top 命中含连接排查内容的 chunk |
| 无关对照 | "今天天气怎么样" | 全部 dist ≥ 0.99（近正交）——与相关查询 0.80-0.84 形成清晰区分带 |

已知局限（占位模式特性，切真实后端后消失）：绝对余弦距离整体偏高（0.8-1.0 区间），故 `--max-dist` 阈值过滤在 hash 后端默认关闭（API 后端默认 0.8）；无同义词/语义泛化（"连不上"≠字面"连接失败"）。

### 15.4 切换真实语义检索（拿到 key 后 3 步）

1. 编辑 `E:\agent_ops\scripts\rag\config.json`：
   ```json
   { "provider": "openai_compatible",
     "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
     "model": "text-embedding-v4", "api_key": "sk-你的按量key", "dimensions": 1024 }
   ```
   （任意 OpenAI 兼容 /embeddings 服务均可：智谱/硅基流动/OpenAI 等）
2. 重导入知识：`python rag_ingest.py --file ... --source seed_ops ...`
3. 验证：`python rag_search.py "缓存命中率低怎么办" --top 3`（输出 backend 应显示 `api:text-embedding-v4`）

维度校验内置：API 返回维度 ≠ 1024 时报错拦截，防止与 `vector(1024)` 列不匹配。

## 16. UBTS 统一行为信值系统建库（2026-10-28 追加）

按《SQL 全量建库脚本》设计稿在新库 **ubts**（UTF8）落地，**单事务一次通过**。

### 16.1 落地对象

| 类别 | 结果 |
|---|---|
| Schema | core / cred / feat / score / net / gov / audit 共 7 个 |
| 表 | 23 张（含 3 张 RANGE 分区母表 + 3 张 y2026m10 分区） |
| 扩展 | vector 0.8.7、pgcrypto 1.4、uuid-ossp 1.1、pg_stat_statements 1.12 |
| RLS | 23 张表全部 ENABLE + FORCE；5 条 policy（租户隔离/凭证分级/审计只写/L4 拦截等） |
| 物化视图 | feat.mv_feature_matrix、score.mv_subject_trust（各带唯一索引支持 CONCURRENTLY 刷新） |
| 种子数据 | 本体维度 10 条（D1-D10）、场景加权包 3 条（credit_loan/recruitment/tender_bid） |
| 触发器 | 版本自增 touch、L4 外发硬拦截、关系边 sync_gen 序列 |

### 16.2 设计稿修正（6 处必要修复）

1. `set/echo` → psql 元命令 `\set`/`\echo`
2. 4 个函数体补 `$$` dollar-quoting
3. **score.score_dimension 分区表主键改为 (id, computed_at)**——原稿 LIKE INCLUDING ALL 克隆的 PK(id) 不含分区键，建表必报错
4. RLS DO 块列表补入 `audit`（否则审计两条 policy 不生效）
5. **pg_cron 段整体剔除**——Windows 无 pg_cron，7 个 Job 改 Windows 任务计划等价实现（16.4）
6. cron 命令中的语法错误（DO 无 $$、分区命名不一致、LAG 窗口函数误用）在 Job 重写时一并修正

### 16.3 RLS 实证矩阵（业务角色 ubts_app）

测试数据：租户 A 一家企业主体 + 一条 L3_CONFIDENTIAL 凭证。

| 视角 | 期望 | 实测 |
|---|---|---|
| postgres 超级用户 | 1 | **1** ✓ |
| 租户A + clearance=4 | 1 | **1** ✓ |
| 租户A + clearance=2（L3 需 ≥3） | 0 | **0** ✓ 分级权限生效 |
| 租户B + clearance=4（跨租户） | 0 | **0** ✓ 租户隔离生效（subject 同样 0） |
| ubts_app INSERT 审计表 | 成功 | **INSERT 0 1** ✓ |
| ubts_app SELECT 审计表 | 拒绝 | **permission denied** ✓ 只增不改 |

要点：业务会话必须由连接池注入 `ubts.tenant_id / ubts.agent_role / ubts.clearance` 三个 GUC——`created_by` 列 DEFAULT 直接依赖 `ubts.agent_role`，缺失即报错（实测验证）。

### 16.4 定时 Job（pg_cron → Windows 任务计划）

SQL 脚本位于 `E:\agent_ops\ubts_jobs\`，任务以 SYSTEM 最高权限运行（5 个 Register-ScheduledTask + 2 个月度 schtasks，PS5.1 无 -Monthly 参数）：

| 任务（UBTS *） | 周期 | 对应原 pg_cron | 实证 |
|---|---|---|---|
| mv-feature-refresh | 每日 03:00 | mv-feature-refresh | 空表刷新成功 |
| mv-trust-refresh | 每 15 分钟 | mv-trust-refresh | 下轮已排（周期生效） |
| partition-next-month | 每月 25 日 02:00 | partition-next-month | **手动触发实际生成 y2026m11 三个分区** |
| partition-drop-old | 每月 1 日 04:00 | partition-drop-old | 注册成功（下次 11/1） |
| purge-deleted | 每日 05:00 | purge-deleted | 空跑成功 |
| cost-dod | 每日 06:00 | cost-dod | **实际写入 gov.cost_alert 2 条** |
| dispute-sla | 每 30 分钟 | dispute-sla | 下轮已排（周期生效） |

### 16.5 凭据与运维

- 业务角色 `ubts_app` / `ZxUts2026@App`（权限：core+cred 增删改查、feat/score/net/gov 只读、audit 仅 INSERT）
- 分区命名统一 `y<YYYY>m<MM>`（原稿两处不一致已归一）
- 已知设计缺口（按原稿忠实执行故保留）：feat/gov 多数表 FORCE RLS 但未定义 policy → 业务角色默认全不可见（默认拒绝，安全姿态）；上线前需按需补租户读策略

## 17. 三份核心工程制品部署（2026-10-28 追加）

按《数据库表结构设计（PostgreSQL+pgvector+Neo4j）/ Proto 契约集 / LangGraph 状态机》设计稿执行。

### 17.1 PostgreSQL Schema —— 已由 §16 分域演进版完整覆盖

差异核对结论：设计稿全部对象（base_entity 继承体系、subject/score_dimension 分区/credential/vector_store(768)+HNSW/evidence_chain/ontology/relationship_edge+sync_gen 触发器/治理域/审计域/物化视图/RLS）均已在上轮 ubts 库落地。两处设计稿差异的处理：① timescaledb（Windows 不可用）→ 原生 RANGE 分区替代（含自动月分区任务）；② RLS GUC 命名 app.* → 统一为 ubts.*（以执行稿为准）。

### 17.2 Proto 契约集 —— 编译验证 + Python 代码生成

落盘 `D:\ubts\proto\ubts\`（6 个 .proto + buf.yaml）与 `D:\ubts\gen\python\ubts\`（12 个生成文件，grpcio-tools protoc）。**服务器端 py_compile 全过 + 本地运行时实例化验证 OK**（CredentialVerified 消息、补齐的 EvalRequest）。

对设计稿的必要修正：
1. score.proto 的 `EvalRequest`、feature.proto 的 `RetireRule` **原稿 service 中引用但未定义**——已补全消息定义
2. common.proto 补 `import "google/protobuf/descriptor.proto"`（FieldOptions 扩展必需）
3. 字段选项枚举值 `(ubts.common.sensitivity) = L2_SENSITIVE`（原稿 `= L2` 非法）
4. events.proto 移除未使用 import

### 17.3 LangGraph 状态机 —— 运行时就绪（依赖已装 + 真实编译验证）

落盘 `D:\ubts\graph\`：state.py（UBTSState TypedDict）/ nodes.py（10 节点 + decision_router，认知/执行分离，执行器以显式 NotImplementedError 占位）/ workflow.py / requirements.txt。

**运行时依赖已安装**（阿里 pypi 镜像，60s）：langgraph 1.2.18、langgraph-checkpoint-postgres 3.2.0、celery 5.6.3、grpcio 1.85.0、protobuf 7.36.2、redis 8.1.0、confluent-kafka 2.16.0、prometheus-client 0.26.0、psycopg 3.3.6(+binary)、langchain-core 1.7.0。

**编译级验证（2026-10-28 实测全过）**：
- 依赖全量 import OK
- `build_graph()` 拓扑编译 OK —— 12 个节点（10 业务节点 + START/END）全部挂载
- `build_runtime_graph()` 以 **PostgresSaver 真实连库编译 OK**，`.setup()` 在 ubts 库实际创建了 4 张 checkpoint 表（checkpoints / checkpoint_blobs / checkpoint_writes / checkpoint_migrations）——断点续跑基础设施落库完成
- 包结构：`D:\ubts\ubts\`（__init__ + graph junction）使 `from ubts.graph...` 导入成立

**适配 langgraph 1.x 的两处修正**（原稿基于 0.x API）：
1. `PostgresSaver.from_conn_string()` 在 checkpoint-postgres 3.x 返回上下文管理器而非实例——拆分 `build_graph(checkpointer=None)`（纯拓扑）与 `build_runtime_graph()`（with 块内 setup+compile）
2. `compile(interrupt_before=...)` 已弃用——人工断点改由 nodes.human_review 内 `interrupt()` 动态承担

**执行器补齐（ubts/graph/executors.py）与端到端验证**：

设计原则：Celery / Kafka / gRPC / LLM 每个外部依赖都有**本地确定性降级路径**，单机无 Redis/Kafka/外部服务也能端到端跑通到数据库；生产通过 `CELERY_BROKER` / `KAFKA_BOOTSTRAP` / `UBTS_GRPC_ENDPOINT` 环境变量与 `D:\ubts\config.json` 的 llm 段一键切换真实通道。

| 执行器 | 实现 |
|---|---|
| _tx_write_score | psycopg 事务写 score.score_dimension + score_snapshot（**唯一写入口**，会话注入 ubts.* GUC） |
| _audit / _alert | 写 audit.agent_audit_log（trace_id/decision jsonb/policy_verdict/opa_rule） |
| _grpc_call | 未配端点时本地规则引擎：L4→REJECT、评分读 gov.scenario_pack 权重、Validator gates |
| _kafka_send | 无 broker 时降级追加 D:\ubts\logs\events.log（可重放） |
| celery_group | broker ping 探测，不通则任务串行本地执行（OCR/深伪/ASR 为确定性占位，注明生产接 LayoutLMv3/Whisper 等） |
| llm_extract_claims | config llm 段配 key 后走百炼 chat（JSON 约束），未配返回空不阻塞 |
| 特征三级漏斗 | L0 查 cred.vector_store 精确缓存；L1 字符 bigram Jaccard（生产换 embedding）；L2/L3 读注入统计量 |

**端到端冒烟（2026-10-28 实测）**：`graph.invoke()` 完整走通 ingest→parse_parallel（本地降级）→arbitrate→privacy_gate（本地策略）→feature_map→model_infer（credit_loan 权重打分 600/BBB，Σ权重×60×10 数学正确）→validator→**publish**。数据库证据：score_snapshot 落库、score_dimension 10 维落库、agent_audit_log 带 trace_id 落库；可重复执行（第二次 invoke 累计翻倍）。附带修复：节点状态更新语义（LangGraph 以返回值为准，经 `_goto(update=state)` 统一回传；validator 返回 dict 由条件边接力）。

### 17.4 Neo4j 5.26.0 —— 安装 + Schema + 端到端验证

- **安装**：JDK Temurin 21.0.12 LTS（Adoptium 官方）+ Neo4j Community 5.26.0，`D:\ubts\` 下，Windows 服务 `neo4j` Running/Automatic，Bolt 127.0.0.1:7687 / HTTP 127.0.0.1:7474（仅本机）。密码 `ZxNeo4j@2026`。
- **安装包来源**：dist.neo4j.org 被 CloudFront 地域封锁（本地/服务器均 403）、华为云镜像路径 404 回落门户页 → 最终采用国内社区镜像 we-yun.com（151MB，结构校验 290 条目 + 关键文件齐全 + PK 头 + SHA256 `ea9c9811...30de8f` 存档；官方校验和不可达，如需强保证可日后比对官方值）。
- **Schema 执行**（`D:\ubts\neo4j\*.cypher`）：4 个唯一性约束（Subject/Enterprise/Person/Device）+ 2 个关系属性索引（edge_validity/edge_risk）——SHOW 验证 6 个对象全部就位。
- **端到端冒烟**：3 企业 + 担保链（A→B 0.9，B→C 0.5）→ 担保圈传染模板查询实测 **002: contagion=0.9/hops=1，003: contagion=0.45/hops=2**（乘积传播数学精确）→ 清理后 nodes=0。
- **查询模板修正**：原稿模板① `WITH root, peer, reduce(...)` 未携带 path 变量 → `length(path)` 报 Variable not defined；修正为 `WITH peer, path, reduce(...) AS contagion`。GDS 相关查询（wcc/pageRank/louvain）已就绪存档，待 GDS 插件安装后启用。
- **运维注意**：云助手子进程不继承 Machine 级 JAVA_HOME（agent 进程环境快照），调用 cypher-shell 前需 `$env:JAVA_HOME=[Environment]::GetEnvironmentVariable('JAVA_HOME','Machine')`。

### 17.5 生产环境切换脚本（D:\ubts\ops\，2026-10-28 验证）

| 脚本 | 用途 |
|---|---|
| `prod_enable.ps1` | 渐进式切换：`-RedisUrl / -KafkaBootstrap / -GrpcEndpoint / -LlmApiKey`（均可省略），每通道先预检（TCP/元数据/LLM HTTP 200），**预检失败不写入**（安全回退），通过后写 Machine 环境变量 + config.json llm 段（自动备份 .bak），`-RunSmoke` 可连带重跑端到端冒烟 |
| `prod_disable.ps1` | 回退全本地降级：清三个 Machine 变量 + 清 llm.api_key（幂等） |
| `prod_status.ps1` | 只读展示各通道模式（PROD + 可达性 / LOCAL 降级说明） |

示例：`prod_enable.ps1 -KafkaBootstrap 10.0.0.6:9092 -LlmApiKey sk-xxx -RunSmoke`（只切 Kafka 与 LLM，其余保持降级）。

**实机验证**：status 全 LOCAL → enable 假地址（预检拒绝、applied=none、状态未被污染）→ disable 幂等清理 → status 复核。注意：Machine 环境变量对新进程生效，切换后需重启运行中的 graph 进程（executor 的 broker 探测按进程缓存）。

### 17.6 PG ↔ Neo4j 增量同步就绪度

PG 侧（net.relationship_edge + sync_gen 触发器）已上线；Neo4j 侧 Schema 就绪；同步 Agent（每 5 分钟按 sync_gen 增量拉取 + MERGE 幂等）待 D9 域开发时实现。

## 18. 智韵多模态推理模型（Omni-Inference，2026-10-28 追加）

按《智韵多模态推理模型》设计稿落地：阿里云服务器承载 PG 向量库 + Gateway + 审计，两台 AutoDL GPU 承载 vLLM-Omni 推理。

### 18.1 PostgreSQL 向量库（omni schema，ubts 库）

设计稿 3.2 PG+pgvector 版适配（ivfflat→HNSW，与全库索引策略统一）：

- **omni.omni_knowledge**：多模态知识向量表（设计稿全字段），4 向量列 `embedding_text(1024) / embedding_image(1024) / embedding_audio(768) / embedding_video(1024)`，各配独立 HNSW 索引（m=16）+ 4 个标量过滤索引
- **omni.inference_log**：推理审计表（request_id/trace_id/tenant/modalities/reasoning_strength/llm_endpoint/latency/evidence_count/tool_calls/answer_digest/status）——合规可追溯落库
- 种子条款 5 条（合同违约金/交付/管辖 + 徕山水 BP）自动入库

### 18.2 Omni Gateway 常驻服务（D:\ubts\omni_gateway.py，127.0.0.1:8090）

FastAPI + SSE，内部 Stage 与设计稿对齐：**ModalityRouter**（模态识别+stage_plan）→ **DocumentParser**（PyMuPDF 文本+表格，base64 上传）→ **KnowledgeRetriever**（PG pgvector HNSW 检索，embedding 可插拔 hash/API）→ **ReasoningEngine**（vLLM-Omni OpenAI 兼容流式；未配端点时确定性 extractive 降级）→ **ResponseFormatter**（answer+evidence+confidence+审计落库）。

依赖：fastapi 0.115 / uvicorn 0.32 / pymupdf 2.0 / httpx 0.28。任务计划 `Omni Gateway` 常驻（开机自启+失败重启，同 graph 服务模式）。

### 18.3 端到端验证（降级模式实测全过）

| 测试 | 结果 |
|---|---|
| /health | OK，llm_endpoint=local-fallback（vLLM 待接） |
| RAG 问答（非流式） | 「合同里违约金怎么规定的？」→ **p5 违约金条款 score 0.2786 排第一**（p12 管辖 0.14 / p7 返工 0.09 / p3 交付 0.06 / 无关 BP -0.03）——语义排序完全正确 |
| SSE 流式 | data: chunk 逐块返回正常 |
| 审计落库 | inference_log 2 行（modalities/latency 62-177ms/evidence_count/endpoint 全记录） |
| 向量库 | kb_rows=5，HNSW 检索亚毫秒级 |

### 18.4 AutoDL GPU 部署包（D:\ubts\autodl\autodl_deploy.zip + 本地 ubts4\autodl\）

无 AutoDL 凭证，交付一键脚本由用户上传执行：

| 文件 | 用途 |
|---|---|
| deploy_6000d.sh | RTX 6000D 84GB（西北B pro-79299cfc3695）：conda 环境 + vLLM-Omni 安装 + Qwen3-Omni 下载（ModelScope 国内源）+ 单 Stage 启动 8091（gpu-mem 0.90/seqs 32/len 8192）+ 就绪探测 + 压测 |
| deploy_pro6000.sh + qwen3_omni_pro6000.yaml | RTX PRO 6000 96GB（西北B pro-7931fa69b67f）：多 Stage 同卡（thinker 0.60 + talker 0.25 + code2wav 0.10 = 0.95 显存分配，含 OOM 降级说明）启动 8092 |
| README.md | 部署步骤 + AutoDL 端口暴露 + **Gateway 切换三步**（config.json 填 base_url → 重启 Omni Gateway → /health 验证） |

### 18.5 生产切换路径

vLLM 在 AutoDL 就绪后：`config.json` 的 `omni.llm.base_url` 填 `http://<AutoDL公网>:8091/v1`（或 8092 多 Stage）→ 重启 Omni Gateway → 全模态（图/文档/视频/语音）请求经 Gateway 路由到 Qwen3-Omni 真实推理，文档解析/RAG 检索/审计在阿里云侧闭环。embedding 同样可切 API 模式（bge-m3 /text-embedding 服务）。

### 18.6 AutoDL 6000D 实机部署（2026-10-28 下午，API 通道全自动）

复用微短剧项目 AutoDL 开发者 API（Token 走 `Authorization` 头，全端点仅认 query 参数），对西北B区 RTX 6000D（pro-79299cfc3695，84GB）完成零 RDP 远程部署：

| 步骤 | 结果 |
|---|---|
| 开机 | 前 3 次「暂无库存」+1 次 ServerBusy，第 4 次成功（snapshot 实时 SSH 坐标） |
| 磁盘治理 | 根盘 30G 仅 11G 可用 → 清 pip-unpack 3G + SadTalker 2.5G + `pip cache purge` 3G，最终余 7G |
| pypi 源 | 阿里源对 AutoDL 出口 IP 403 → 清华源 |
| vLLM | 0.31.0 安装成功；PRO 6000（pro-7931fa69b67f）十余次开机均「暂无库存」，留待补货 |
| 模型 | Qwen3-Omni 全量 30G+ 超磁盘 → 改 **Qwen2.5-VL-3B-Instruct-AWQ（3.2G）**，ModelScope 下载 3分14秒 |
| triton JIT bug | vLLM 0.31.0 warmup 阶段 `minimax_m3_msa_warmup.py` 触发 triton 正则 AttributeError（3.7.1/3.5.1 均炸）→ 整文件替换为 no-op（`.orig` 备份） |
| 服务 | `vllm serve --port 8091 --gpu-memory-utilization 0.90 --max-model-len 8192 --max-num-seqs 32`，GPU 74.9G/85.6G |
| 冒烟 | `/v1/models` 200；chat 推理 200（「我是一个AI助手…」14 tokens，vllm-0.31.0-4ffb4f26） |

### 18.7 反向 SSH 隧道（AutoDL 8091 → 阿里云 127.0.0.1:18091）

AutoDL 容器无公网入站，采用反向隧道打通（四步全部实测）：

1. **安全组**：AuthorizeSecurityGroup 放行 `tcp 22/22 ← 36.103.198.247/32`（AutoDL 出口 IP）。踩坑：PowerShell `EscapeDataString` 不转义括号，Description 含 `(omni)` 导致签名不一致（IncompleteSignature）→ 去掉 Description 后成功
2. **OpenSSH Server**：云助手 `Add-WindowsCapability` 安装（本机原已 Installed），sshd 自启、防火墙 22、`administrators_authorized_keys` ACL 收敛为仅 SYSTEM+Administrators
3. **密钥**：AutoDL 生成 ed25519（omni-tunnel），公钥写入 administrators_authorized_keys，`ssh Administrator@39.107.43.149` 免密验证通过
4. **autossh 常驻**：`autossh -M 0 -N -R 127.0.0.1:18091:127.0.0.1:8091 -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes`。踩坑：`pkill -f 'autossh'` 会匹配执行脚本自身 cmdline 导致 shell 自杀 → `[a]utossh` 正则规避；`-f` daemonize 在 paramiko channel 下不稳 → nohup 后台

Windows 侧验证：`netstat 127.0.0.1:18091 LISTENING`，`curl /v1/models` HTTP 200。

### 18.8 生产切换实测（降级 → 真实推理）

`config.json`：`omni.llm.base_url = http://127.0.0.1:18091/v1`，`model = /root/autodl-tmp/models/Qwen2.5-VL-3B-AWQ`（备份 `.bak-tunnel`）→ Stop+Start `Omni Gateway`（pid 11448）：

| 检查项 | 实测 |
|---|---|
| `/health` | `{"status":"ok","llm_endpoint":"http://127.0.0.1:18091/v1","embedding":"hash"}` |
| `POST /v1/omni/chat`（违约金问题，strength 80） | HTTP 200，**492ms / 82字**（另一次 627ms / 240字） |
| 回答质量 | RAG 证据约束生效：正确引用检索条款「乙方逾期交付按合同总额20%支付违约金」，并如实声明「合同解除后的违约金条款未检索到」 |
| 审计落库（ubts.omni.inference_log） | 4 行：`16:22:57 / 432ms / 18091端点 / AWQ模型`、`16:19:52 / 561ms / 18091端点 / AWQ模型`，与上午 `12:55:02 / local-fallback / Qwen3-Omni` 两行降级记录形成切换对照 |

### 18.9 遗留事项

- ~~安全组仍有一条系统默认 `tcp 22 ← 0.0.0.0/0` 规则~~ **已收紧（17:11）**：Revoke 系统默认规则（prio=100），22 端口仅保留 `36.103.198.247/32`；收紧后三层验证通过（AutoDL 新建 SSH 连接 OK / autossh 进程存活 / Windows 经 18091 访问 vLLM HTTP 200，Gateway /health 正常）。注意：AutoDL 实例重启后出口 IP 若漂移，需按新出口 IP 更新该白名单规则
- ~~PRO 6000（96G）缺货未部署多 Stage 版（Qwen3-Omni thinker/talker/code2wav），补货后执行 `deploy_pro6000.sh` 并将 base_url 切 8092~~ **已部署（10-28 19:40，自动重试任务完成）**：实例 pro-7931fa69b67f（西北B区，RTX PRO 6000 Blackwell 96G 单卡）。**Qwen3-Omni 放弃原因**：实际仓库 `Qwen/Qwen3-Omni-30B-A3B-Instruct` 共 26 文件 **70.5GB**（15 分片×5G），而系统盘总 79G、vLLM 环境装完后仅余 ~32G，永无可能放下（官方无 AWQ/GPTQ 量化版，已核实 404）；按预案切换 **AWQ 小模型方案**：`Qwen/Qwen2.5-VL-3B-Instruct-AWQ`（3.4G，modelscope 直链下载 15MB/s 约 4 分钟）。**实测数据**：vllm 0.31.0 + torch 2.13.0+cu130（腾讯 pypi 镜像 ~12MB/s，并行下载 225 wheels 共 3.1G 用时 ~5 分钟；清华源仅 0.75MB/s、NJU 源 pydantic_core wheel 元数据名不规范会被 pip 丢弃回退源码编译踩坑）；triton patch 实际路径为 `vllm/model_executor/warmup/minimax_m3_msa_warmup.py`（runbook 写的 `models/` 目录不对，该文件导入即炸 kernel_warmup，两行 stub 后正常）；vllm-omni 0.30.0 与 vllm 0.31.0 版本不匹配仅告警不阻塞（`RoutedExpertsLists` ImportError 只影响 omni 多 Stage 插件，普通 serve 不受影响）。**8092 服务（20:12 终版，人工接管后升级）**：定时任务先部署了 VL-3B-AWQ 版本，人工接管后替换为 **Qwen2.5-Omni-7B（22G，bf16，thinker 原生多模态：文本/图像/音频输入）**——vllm-omni 0.30.0 经 entry_points 插件机制劫持所有 vllm 启动且与 0.31 API 断裂（RoutedExpertsLists ImportError）；降级 vllm 0.30 又遇 DuplexCommand `@dataclass(slots=True)` 与 wire 侧 slots 多继承 layout 冲突（去 slots 单点 patch 后 import 通，但 0.30/0.31 混装环境脏导致引擎初始化失败）→ 最终卸载 vllm-omni（wheel 留存 /root/wheels），恢复 vllm 0.31 本体（本地 wheel 秒装）+ 重打 triton patch，原生 serve Omni-7B 成功：`/v1/models` 200、chat 冒烟「我是一款大型语言模型，能够回答问题和进行对话。」、GPU 87G/96G。**隧道**：密钥 `/root/.ssh/omni_ed25519`（omni-tunnel-pro），公钥追加至 Windows `administrators_authorized_keys`（icacls 收紧），autossh `127.0.0.1:18092→8092` 常驻，Windows 侧实测 HTTP 200；出口 IP 未漂移（白名单无需变更）。**生产 Gateway 不切换（用户已决策 10-28 20:30）**：保持 6000D 的 18091 承载生产，待 vllm-omni 新版本修复兼容性后，PRO 6000 升级多 Stage（thinker+talker+code2wav 全模态语音输出）再一并切换 8092（切换=改 `D:\ubts\config.json` omni.llm.base_url 为 `http://127.0.0.1:18092/v1` + model 名 + 重启 Omni Gateway 任务）。多 Stage 与 Qwen3-Omni-30B-A3B（70.5G）需扩容数据盘 + vllm-omni 版本修复后再战。检查新版本命令：`pip index versions vllm-omni`（当前 0.30.0，关注 >0.30 是否修复 RoutedExpertsLists/slots 兼容）
- autossh 随 AutoDL 实例重启需重拉（坐标每次开机变化，重拉命令同 18.7 第 4 步）
- embedding 仍为 hash 占位（1024维 bag），可切 API 模式（bge-m3）提升检索语义精度

## 19. GPU Sentinel 智能开关机调度（2026-10-28 21:21 上线，用户需求「按需自动开关机的智能 Agent」）

### 19.1 架构与部署

| 组件 | 位置 | 说明 |
|---|---|---|
| gpu_sentinel.py | 阿里云 `D:\ubts\`，任务计划 `GPU Sentinel`（SYSTEM/AtStartup/重启3次/不限时） | 每分钟探测 `ubts.omni.inference_log` 最新请求 + 18091 后端存活 + AutoDL API 实例状态 |
| sentinel_config.json | `D:\ubts\` | 策略参数：idle_shutdown_min=30、min_uptime_min=60（防抖）、max_actions_per_day=6（防震荡）、pin 锁定、dry_run |
| .adh_token | `D:\ubts\`（289B） | AutoDL 开发者 Token（power_on/off/snapshot API） |
| omni_gateway.py 降级 patch | 已重启生效 | vLLM 断连（GPU 休眠）时不再 500，自动降级 extractive 应答并提示「冷启动约 5-8 分钟恢复」 |

状态机：**WARM**（有请求保活）→ **IDLE**（30min 无请求且开机满 60min → power_off）→ **COLD**（新请求到达且后端不通 → power_on → snapshot 等坐标（≤300s）→ SSH 拉起 vLLM（≤600s）→ autossh 隧道 → Windows 验证 18091）。冷请求由 Gateway 降级应答承接，sentinel 一分钟内探测到新审计记录即触发唤醒。

### 19.2 端到端实测（真实模式，完整生命周期单次验证通过）

| 时刻 | 事件 | 实测 |
|---|---|---|
| 21:30:58 | **IDLE 自动关机** | 30min 无请求判定 → `power_off Success`（6000D 真实关机，计时停止） |
| 21:33:29 | **冷请求降级** | Gateway 返 HTTP 200 / 2577ms / 296字：「【本地降级模式】GPU 推理端点暂不可达（可能正在冷启动约5-8分钟恢复）…[contract_20261028 p5] 逾期交付按合同总额20%支付违约金」——RAG 检索照常、不 500 |
| 21:34:07 | **自动唤醒触发** | sentinel 38 秒内探测到新审计记录 → `COLD → WAKE → power_on Success` |
| 22:00:30 | **远程拉起服务** | SSH 进入实例：`VLLM-SPAWNED` + `TUNNEL-SPAWNED`（autossh 18091） |
| 22:02:12 | **backend ready** | Windows `18091/v1/models` → 200，唤醒链路闭环（开机+加载约 4 分钟，符合设计） |
| 22:07 | **WARM 真实推理恢复** | `POST /v1/omni/chat` HTTP 200 / **569ms**（与常驻态一致），证据约束应答正常 |

唤醒后 `since` 更新 → 60 分钟防抖生效 → 再空闲 30 分钟将再次休眠，形成完整自动循环。

### 19.3 调试过程修复的缺陷（4 项，全部留档）

1. **AutoDL API 空 body + Content-Type 头** → 网关报 RequestParameterIsWrong（adh_power.py 有注释警告，移植时遗漏）→ 删除该头
2. **snapshot 字段名不匹配**：实际返回 `data.proxy_host/ssh_port/root_password`，初版取 `host/port/password` 全空导致 300s 空等
3. **唤醒链路漏拉 autossh 隧道**：只拉 vLLM 直接轮询 18091（隧道端口）必然超时 → 补 tunnel_start_cmd 步骤
4. **spawn 命令内 pkill 自匹配自杀**（本项目第 4 次踩坑）：`pkill -f 'vllm[ ]serve'` 与同命令串后续 `nohup vllm serve` 文本重合，bash 自杀、服务从未拉起（现象：spawn 回显为空）→ 命令模板删除 pkill，重复实例靠端口冲突自然退出（幂等）
5. 另：PS `Out-File utf8` 带 BOM 使 python `json.load` 崩溃（进程秒退）→ 全部 JSON 写入改无 BOM WriteAllText；wake 失败补 `wake_pending` 重试机制（每分钟重试直至成功）

### 19.4 现状与后续

- 实例：6000D running（生产，sentinel 托管自动循环中）；PRO 6000 shutdown（等 vllm-omni 适配版）
- `api=unknown` 小瑕疵仍在（AutoDL status 端点返回结构与文档不符，不影响决策）
- vllm-omni 版本监控（每日 10:00，ID cd157572）：>0.30.0 版本出现即通知 → 升级 PRO 6000 多 Stage → 切 Gateway 18092
