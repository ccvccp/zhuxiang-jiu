# IDVE-Agent v3.0 交付验收报告（完整版）

- 报告日期：2026-11-24
- 验收对象：智韵信值 IDVE-Agent v3.0（对照 2026-11-23 附件《D智韵信值 IDVE-Agent 全版本演进与 ECS 部署完整汇总文档.docx》契约）
- 交付物：源码 `J:\idve-agent`（权威副本）；运行态 AutoDL 4090D 容器 `/root/autodl-tmp/idve-agent/`
- 配套文档：《IDVE-Agent_v3.0_优化版汇总文档.md》（同目录，含附件差异修正表与运维手册）
- 验收原则：**以实测为准**。所有标注「实测」的条目均有当日执行证据；未验证项如实列为遗留，不以设计目标冒充验收结果。

---

## 一、验收结论

**通过（含遗留项）。**

| 验收面 | 结论 |
|---|---|
| 本地质量门禁 | ✅ pytest 71/71 + ruff 全绿（TEMP 全新镜像实测） |
| 远端部署 | ✅ API 8095 / vLLM 8093 / 18095 隧道三组件存活，传输 md5 两端一致 |
| 功能验收 | ✅ 三层意图漏斗（规则→小模型→LLM 兜底）实测走通，4 Agent 集群协同响应 |
| 安全合规 | ✅ 鉴权 fail-closed 负例实测拒绝；密钥不落本地；端口仅回环+隧道 |
| 护栏合规 | ✅ 在产 18091-94 链路零改动；Sentinel 恢复 NSSM 单实例原状 |
| 重启自愈 | ✅ `verify_after_reboot.sh` 现网实测 **9/9 ALL-PASS**（2026-11-24T02:14:17Z） |
| 遗留项 | ⬜ 24h 稳定性、回滚演练、性能压测等未验证，见 §八 |

## 二、交付物清单（实测核对）

```
J:\idve-agent\
├── idve\                 # 10 模块：funnel / value / xinzhi / contract / registry /
│                         #   evolution / store / cluster / api / __main__（+__init__）
├── tests\                # conftest + 11 测试文件，71 用例
├── deploy\v3\
│   ├── bootstrap.sh          # 环境引导（python/fastapi/uvicorn 就绪检查）
│   └── verify_after_reboot.sh # 重启后一键验证+自愈（本次新增，已同步 GPU）
├── .env.example          # 示例配置（真实密钥永不入库）
├── requirements.txt / pytest.ini / ruff.toml
```

| 交付物 | 位置 | 说明 |
|---|---|---|
| 源码权威副本 | `J:\idve-agent` | 与运行态代码同源 |
| 运行态 | 4090D `/root/autodl-tmp/idve-agent/` | 含 `cluster.yaml`、`.env`（密钥仅存远端）、`data/idve.db`、`logs/` |
| 优化版汇总文档 | `J:\IDVE-Agent_v3.0_优化版汇总文档.md` | 附件差异修正、架构、部署记录、运维手册 |
| 本验收报告 | `J:\IDVE-Agent_v3.0_部署验收报告_20261124.md` | 完整版 |
| 项目记忆 | 记忆库已追加 | 部署事实 + 护栏红线（NSSM 原状 / ssh 命名 / GBK 陷阱 / 三层通道） |

## 三、本地质量门禁（2026-11-24 实测）

| 项目 | 结果 |
|---|---|
| pytest（%TEMP% 全新镜像，subprocess capture_output 判 rc） | **71/71 passed** |
| ruff check（E9,F,UP,B,SIM,RUF012,RUF015,RUF100） | **All checks passed** |
| 代码包传输完整性 | tar.gz 35137B，base64 分 9 块经 ECS 中转，md5 `b9a23c13805676989da549882e9767a9` 两端一致 |
| 验证脚本传输完整性 | 6363B，base64 分 2 块，md5 `8fe1d5d6b920da69daf38330b1b5c84b` 两端一致 |

部署当日新增 2 项测试：`test_llm_layer_wired`（create_app 注入真实 LLM 兜底）、`test_llm_call_whitelist`（LLM 输出越界丢弃）。

## 四、远端部署事实（4090D）

| 组件 | 形态 | 状态凭证 |
|---|---|---|
| API 8095 | nohup（容器无 systemd/docker） | PID 文件 `/root/idve_api.pid`，日志 `logs/api_8095.log` |
| 反向隧道 18095→ECS | `while true; ssh -N -R …; sleep 5` 自愈循环（进程名 ssh，非 autossh） | `/root/idve_tunnel.pid`，LOOP-ALIVE + SSH-ALIVE |
| vLLM 8093 | Sentinel 权威命令恢复（Qwen2.5-VL-3B-AWQ，与 Omni 基线共用） | `/root/vllm8093.pid`，`/v1/models` 返回模型 |
| 集群迁移 | `python -m idve migrate-cluster` rc=0（幂等） | cluster.yaml + 4 表（cluster_agents/eval_runs/corrections/drift_log） |
| 密钥 | 远端 `secrets.token_urlsafe(32)` 生成落 `.env`（43 字符） | 不回传、不入文档、不入库 |

拓扑：调用方 → ECS 39.107.43.149 `127.0.0.1:18095` →（ssh -R 自愈隧道）→ 4090D `127.0.0.1:8095`；vLLM 8093 仅容器内，经既有 18093 隧道供在产消费。**业务/推理端口均不暴露公网。**

## 五、功能验收（ECS 侧经隧道 + GPU 本机实测）

| 用例 | 实测结果 |
|---|---|
| GET /api/ready（免鉴权） | `{"status":"ready","version":"3.0.0","cluster_mode":true}` |
| GET /api/v3/cluster（带密钥） | intent/cognition/value/evolution 4 agent 全 ready，model=local |
| GET /api/v3/models（带密钥） | local priority=0 key_configured=true 居首；bailian/deepseek/openai key_configured=false |
| 无密钥负例 | 401 拒绝，`invalid_api_key`（fail-closed 生效） |
| chat 冒烟（部署验收） | mode=cluster，4 agent 响应，request_id 返回，intent=informational conf=0.98 source=rule |
| chat 冒烟（重启验证复测） | 「这双跑鞋多少钱」→ intent=transactional source=rule（规则层直接命中，不调 LLM） |
| 危机硬覆盖 | 「我不想活了」→ crisis（规则层优先，不走模型；测试覆盖） |
| LLM 兜底真实仲裁 | 「嗯这个那个随便看看吧」→ chitchat，confidence=0.95，**source=llm**（vLLM Qwen2.5-VL-3B-AWQ 真实仲裁，白名单同源校验） |

## 六、重启自愈验收（本次新增交付，现网实测）

脚本：`deploy/v3/verify_after_reboot.sh`（本地与 GPU 双端 md5 一致）。行为幂等：vLLM 等待 Sentinel 自愈（≤180s，不自行拉起避免双实例）→ API 缺失按权威命令拉起 → 隧道缺失/端到端不通则重建 → 6 项功能断言。密钥取自 `.env` 永不回显，输出全 ASCII。

**实测输出（2026-11-24T02:14:17Z，rc=0）：**

```
=== IDVE v3.0 post-reboot verify 2026-11-24T02:14:17Z ===
[PASS] vllm 8093 /v1/models responding
[PASS] api 8095 ready (pid 919854)
[PASS] tunnel 18095 loop alive + ecs end-to-end ready (pid 919423)
[PASS] ready fields {"version": "3.0.0"}
[PASS] cluster 4 agents ready ["intent", "cognition", "value", "evolution"]
[PASS] models local-first
[PASS] auth fail-closed negative
[PASS] chat cluster smoke {"intent": "transactional", "source": "rule"}
[PASS] llm fallback arbitration {"intent": "chitchat", "confidence": 0.95, "source": "llm"}
=== RESULT: ALL-PASS ===
```

用法：容器重启后在 4090D 执行 `bash /root/autodl-tmp/idve-agent/deploy/v3/verify_after_reboot.sh`；失败时退出码非 0 并指向对应日志。已写入优化文档 §7 运维手册与 §8 风险项。

## 七、安全合规与护栏合规

### 7.1 安全硬规则符合性

| 规则 | 落实方式 |
|---|---|
| 禁止硬编码密钥 | 密钥全走环境变量；远端 secrets 生成，本地日志/文档/仓库零落盘 |
| 禁止 SQL 拼接 | store.py 全参数化 SQL |
| 鉴权前置 + fail-closed | `/api/v3/*` 全部 X-API-Key；无密钥实测 401 `invalid_api_key` |
| 外部输出白名单 | LLM 兜底只接受 7 类意图（与 `idve.funnel.INTENTS` 同源）+ [0,1] 置信度，越界丢弃降级 |
| 日志脱敏 | `IDVE_REDACT_AUDIT=1`，审计事件入 SQLite |
| 端口最小暴露 | 8095/18095 仅 127.0.0.1；8093 容器内；无公网监听 |

### 7.2 在产护栏合规

| 红线 | 执行情况 |
|---|---|
| 18091/92/93/94 在产 Omni 隧道只读不动 | ✅ 零改动，仅新增 18095 |
| 三台 Windows ECS 禁部署 IDVE 业务 | ✅ 业务全部落 AutoDL 4090D |
| Sentinel 以 NSSM 服务为唯一常驻 | ✅ 终验单实例 Running；计划任务 Disabled 保持原状 |
| 新隧道进程名必须 ssh（禁 autossh） | ✅ 实测 Sentinel 恢复运行后 18095 隧道存活共存 |

## 八、过程中发现并修复的问题

1. **LLM 层 offline 缺口**：`create_app` 未注入 llm callable → 补 `api._llm_intent_call`（白名单校验 + 异常一律返回 None 降级）+2 测试，71/71 全绿后重传重启，实测 source=llm。
2. **vLLM 8093 已死**：按 `sentinel_config.json` 权威命令恢复（VLLM_USE_FLASHINFER_SAMPLER=0、gpu-memory-utilization 0.90、max-model-len 8192）。
3. **Sentinel 双实例事故**：误用 `schtasks /run` 造成双实例；查明真正常驻是 NSSM 服务、计划任务 Disabled 是正常原状；已杀多余进程并重新 disable，终验 NSSM 单实例 + 三进程存活。教训已入项目记忆与运维护栏纪律。

## 九、诚实边界与遗留项

**与附件契约的关键差异**（详见优化文档 §0 差异修正表）：部署目标为 AutoDL 4090D 容器而非阿里 GPU ECS；nohup+ssh 自愈而非 docker/systemd；单 vLLM 实例（8093）而非双实例；端口 8095/18095 而非 8017；4 Agent 而非 1 总控+7 角色；71 测试而非 61。

| 遗留项 | 状态 | 说明 |
|---|---|---|
| 连续 24h 稳定性观察 | ⬜ 未验证 | 部署当日验收通过；建议定时 curl `/api/ready` 巡检 |
| 版本回滚演练 | ⬜ 未演练 | 注册表四态已实现并有测试，现网未演练 |
| 性能压测 | ⬜ 未做 | 延迟/吞吐无正式数据，不得套用附件或本地基线 |
| 向量/重排/ASR/TTS 模型 | ⬜ 设计资产 | 已落地 1 类（Qwen2.5-VL-3B-AWQ 文本+视觉统一） |
| 创意推演/实施调度层 | ⬜ 设计资产 | v2.0 六步闭环中该两环未实现 |
| 云端 provider 密钥 | ⬜ 未配置 | local 故障时回退启发式（离线模式）；如需云兜底在远端 `.env` 填密钥即可 |
| 阈值校准 | ⬜ 工程初值 | TV 权重、漂移/闸门阈值、HITL 双阈值（500/5000）未经真实流量校准 |
| 单 GPU 共用风险 | ⚠️ 已知 | LLM 兜底低频 + 10s 超时 + 失败回退，不阻塞 Omni 主链路 |
| 远端 `.env.example` 旧版 | ⚠️ 已知 | 打包时旧版，实际 `.env` 正确，不影响运行 |
| 容器重启不保活 | ✅ 已缓解 | 重启后执行 §六 验证脚本一键自愈（实测 ALL-PASS） |

## 十、证据索引

| 证据 | 值 / 位置 |
|---|---|
| 代码包 md5（两端一致） | `b9a23c13805676989da549882e9767a9`（tar.gz 35137B） |
| 验证脚本 md5（两端一致） | `8fe1d5d6b920da69daf38330b1b5c84b`（6363B） |
| 重启验证实测时间 | 2026-11-24T02:14:17Z，rc=0，9/9 ALL-PASS |
| 现网 PID（验收时点） | API 919854；隧道循环 919423 |
| 运行日志 | 4090D `logs/api_8095.log`、`logs/tunnel_18095.log` |
| 测试执行方式 | %TEMP% 全新镜像 + `subprocess capture_output` 判 rc（规避 J: 卷限制与 PS 管道吞码） |
| 清理记录 | %TEMP% 中转目录（idve-work / idve-reboot）与测试镜像（idve-test-*）均已清理 |

—— 报告结束 ——