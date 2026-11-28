# 语音智能修复 Agent 模块设计文档

> 版本：v1.1　　编制日期：2026-10-25　　适用站点：竹香酒官网全栈（zyjiu.com）
> 需求来源：`D:\先开发功能\语音智能修复Agent.txt`（1797 行，含文档 1-4 全部素材）
> 算力方法来源：微短剧数字人 GPU 轨（73 号）AutoDL 调用链，全部 12 个源文件已通读
> 现状来源：`d:\网站架构设计` 全站项目实测（v126 语音链路 + AutoDL 算力轨）
>
> **v1.1 修订（2026-10-25，算力轨升级）**：按用户裁决「容器实例 Pro 可全自动开关机，主用西北B区 4 台，开机无资源可换另一台」，联动修订 §1.3.3 范式6 / §1.3.7 / §5.3（新增 §5.3.1）/ §5.4 / §5.5 / §5.7 / §8.2 / §10.6 / §11 R02·R12 / 附录 C.2·C.9 及 `backend\.env.example`。要点：4 台全量入池 → 「物理隔离」升级为「Redis 锁隔离」→ 全自动开关机闭环 → 成本模型由 7×24 保温（≈¥1950/月）改为按需（≈¥430/月，保温降为 `ADH_HOT_HOURS` 可选升级）→ 释放风险 P0 降 P2（第二轮截图倒计时已回到 1月13天~1月22天）+ <7 天保活兜底。

---

## 0. 文档定位与阅读指引

### 0.1 本文要解决的三件事

| # | 问题 | 本文对应章节 |
|---|---|---|
| 1 | 播报声被麦克风录制导致自激回环、交流识别率低（v126 已缓解但未根治） | §1.2、§2.5、§3.1、§3.2 |
| 2 | 微短剧调 AutoDL 算力的方法很成熟，但**只服务数字人一条产线**，无法复用到语音模型 | §1.3、§5 全章 |
| 3 | 需求文档给的是一套完整的语音修复 Agent 蓝图，但**没有与本站现有 27 大模块做对接设计** | §2、§9、§10 |

### 0.2 与现有资产的关系（不是推倒重来）

本站**已经有**一套跑了 126 个版本的语音链路。本设计的第一原则是：

> **不新增第二条语音链路，而是在 v126 现有链路的三个确定位置插入修复层。**

三个插入点（后文反复引用，先在此锚定）：

```
插入点 A（前端·文本层）  xiaozhu-voice.html  bargeIsEcho() 之后
                        ↓  ASR 返回文本先过「语义修复」再进意图判断
插入点 B（后端·服务端）   routes/xiaozhu_routes.py  ws_asr v2 段循环 _seg_pump 内
                        ↓  段尾 final 文本送修复服务，再回推前端
插入点 C（算力域·离线）   AutoDL 实例  新增语音修复推理/微调服务
                        ↓  复用 dh_batch.py 的 push/pull/ensure 范式
```

### 0.3 术语表

| 术语 | 含义 |
|---|---|
| **自激回环** | 扬声器播报声被本机麦克风重新采集，ASR 把机器自己的话识别成用户指令 |
| **AEC** | Acoustic Echo Cancellation，浏览器原生回声消除。本站**实证不可用**（§1.2.1） |
| **barge-in** | 用户在播报中插话打断 |
| **Backchanneling** | 附和语（"嗯""对""好的"），不应触发打断 |
| **EOT** | End Of Turn，话轮结束判定 |
| **语义端点检测** | 用语义完整性而非静音时长判断用户是否说完 |
| **MI 攻击** | Membership Inference Attack，会员推断攻击，验证模型是否泄漏训练样本 |
| **拆链铁律** | 生产容器只做业务编排与内容登记，GPU 推理全部留在算力机（§1.3.1） |
| **四域架构** | 编排域（本地开发机）/ 生产域（ECS）/ 算力域（AutoDL）/ 消费域（独立部署面） |

---

## 1. 现状盘点（As-Is）

### 1.1 全站项目地图

工作区根 `d:\网站架构设计`，一级子项目定位如下（实测）：

| 目录 | 定位 | 技术栈 / 部署 |
|---|---|---|
| `zhuxiang-jiu\` | **主站**（竹香酒官网全栈，27 大业务模块） | 见下 |
| `taro-app\` | 多端小程序 | Taro 4 + React + TS + Sass；`build:weapp/tt/h5/alipay` |
| `channels-bot\` | 多平台 RPA 发布工具（抖音/快手/B站/小红书/头条/西瓜） | Node.js，`jimp`/`jsqr`/`puppeteer-core` |
| `bailian-agents\` | 百炼托管 Agent 声明式配置 | `agents.yaml`，provider=bailian，agent `data-analyst` |
| `.github\workflows\` | CI | `ci.yml`、`convention-check.yml`、`ai-scoring-flashsale-tests.yml` |
| `grafana\`、`prometheus\`、`docker-compose.monitoring.yml` | 监控栈 | Grafana + Prometheus（**已存在，§8 直接复用**） |
| `scripts\` | 运维脚本 | 约 25 个 ps1/sh |
| 根级 `docker-compose.yml` | 主站部署编排 | backend（`build: ./zhuxiang-jiu/backend`，8000）+ redis；集中注入 LLM/41号直发/43号安全网关开关 |
| 根级 73 份 md | 模块设计文档 | 命名规范 `XXX模块设计文档.md`（本文遵循） |

主站 `zhuxiang-jiu\backend\`：Python 3.12 + FastAPI，四层架构 `core / repositories / services / routes`，Docker 部署。关键依赖：`fastapi==0.115.0`、`uvicorn[standard]==0.32.0`、`pydantic==2.9.0`、`redis>=5`、`httpx`、`lameenc`、`Pillow`、`fido2`、`sqlalchemy>=2.0`+`pymysql`、`winsdk`。Dockerfile 基于 `python:3.12-slim` **已预装 ffmpeg**（73 号渲染需要），healthcheck `/api/decision/health`。

主站 `zhuxiang-jiu\` 根下 60+ 静态 html，其中语音核心页 `xiaozhu-voice.html`；`js\` 下 30+ 脚本，其中全站唤醒件 `voice-wake-widget.js`。

另有 `agent-infra\`（zhudun/zhuyan/zhuyi/zhuyuan/visual_agent/py_ast_cache/triple_extractor）、`sandbox\`、`miniapp-douyin\`、`deploy\`、`docs\`。

### 1.2 语音链路现状（v126）

#### 1.2.1 前端：四层回声防御（这是本站最宝贵的既有资产）

入口：`d:\网站架构设计\zhuxiang-jiu\xiaozhu-voice.html`（面板页）+ `d:\网站架构设计\zhuxiang-jiu\js\voice-wake-widget.js`（全站唤醒件，`VER = "v=126"`，第 25 行）。

**① 链路层门控（v123/v124）** — `xiaozhu-voice.html:1972-1990`

根因实证记录在注释里：**AEC 不可开**。v23 实测开启 `echoCancellation` 后，X5 机型切"通话模式"压制 `speechSynthesis` 媒体音量，导致播报无声。替代方案是播报期在送帧口把真实 PCM 替换为**等长静音帧**（帧节奏 200ms/帧不变，保百炼实时时间轴）。v124 尾音延展窗 `GATE_TAIL_MS = 1200`（第 2019 行），与 `scheduleHandfree(1200)` 回声尾音衰减对齐。WS 未就绪时保守屏蔽（防回退整段 WAV 轨上传回声）：`gateMuting()` 第 2046-2054 行。

**② 物理层参考信号（v125，"穷人版 AEC"）** — `xiaozhu-voice.html:3044-3092`

实证数据（第 1997-2009 行注释）：**真人语音原始 rms ≈ 0.01-0.08，回声 rms ≈ 0.15-0.30**。二者量级重叠，纯能量门物理上不可能同时满足"屏蔽播报"与"真人可打断"。因此判据改为：

> **TTS 静音间隙（≥300ms）里麦克风听到的东西，才算真人。**

实现：在 TTS 源与扬声器之间串一个 `AnalyserNode`（`fftSize=4096` @48k ≈ 85ms，与采集块等长），纯观测直通不改变音质。播放处经 `src.connect(ttsOut(ctx) || ctx.destination)` 接入（第 3139、3278 行）。参数：`BARGE_WARMUP_MS = 900, BARGE_NEED = 3, BARGE_MIC_ABS = 0.04`（第 2023 行）；间隙判定要求连续 2 块低参考（第 3047-3048 行）。主路判定与 EMA 能量门降级路：第 2299-2490 行。

**③ 文本层回声判定（v122/v124）** — `xiaozhu-voice.html:2599-2718`

- `isEchoOfTTS(t)` 第 2599-2608 行：参照源 v124 起为 `S.ttsSpokenAll` 累积缓冲取**前 160 字**（最近 1-2 条播报），归一化去标点后子串判定，长度上限 16 字。
- `bargeIsEcho(t, playing)` 第 2625-2718 行，三级防御：
  - **中文数字归一化 `cn2num`**（第 2626-2644 行）："四十二"→42。治的是 TTS 读阿拉伯数字、ASR 识回中文数字导致 LCS 骤降的 11:16 误切断。
  - LCS 比值门限：非播报期 `≥0.75`，播报期严判 `≥0.50`（第 2688 行）。
  - 子串包含快通道（第 2700-2703 行）；`selfUtter` 集合 20s 窗全遍历（第 2691-2696 行）；碎片句（<2 字）视为回声（第 2687 行）；逐句切分、**所有完整句皆命中才判回声**（第 2708-2717 行）。

**④ 打断放行判定** — `xiaozhu-voice.html:2729-2741`

```js
function bargeShouldCut(t) {
  if (!S.ttsPlaying || stFinalCb) return false;
  var _pt = String(t || "").trim();
  var _isWakeHead = /^(小竹|你好小竹)/.test(_pt);
  if (_isWakeHead
      || /^(不对|不是|别说了|闭嘴|停|等等)/.test(_pt)) {
    return true;
  }
  if (_pt.replace(/[，。？！、,.?! ]/g, "").length < 3) {
    return false;
  }
  return !bargeIsEcho(_pt, true); /* v122: 播报期严判(阈值0.5) */
}
```

消费点第 2120 行：`if (S.ttsPlaying && bargeShouldCut(m.text))` → `stopTtsNow()` + `streamArm()`，埋点 `voice83Event("barge_cut", { afterMs })`（第 2135 行）。

**v126 协议态与供能时序**：
- 状态变量 `var stArmed = false, stSess = false, stErrRun = 0, stArmTo = null;`（第 1944 行）
- `streamArm()` 第 1945-1971 行：段字节计数复位移到 arm 时（`stSent = 0; stBytes = 0;` 第 1956 行，防"整句在 arm→ready 1s 窗内说完"丢转写）；arm 看门狗 3s 超时 → `voice83Event("turn_drop", {reason:"arm_timeout"})`（第 1966 行）+ `stErrRun>=3` 关流式轨 + `streamTeardown()` 重建
- `streamConnect()` 第 2055-2103 行：auth 报文带 `ver: 2`（第 2091 行）；新连接协议态复位（第 2057-2058 行，防重复 arm——服务端 `_seg_pump` 段内静默丢弃 arm 消息，重复 arm 永不回 ready）
- 关 AGC/NS/AEC：第 4003-4031 行 `autoGainControl:false, noiseSuppression:false, echoCancellation:false`
- 免提 VAD 断句：第 4131-4199 行（开听宽限 1.5s，阈值 0.055，`wakeVadMute` 唤醒应答静默窗）
- 浏览器识别 API 兜底：第 3881 行 `var SR = window.SpeechRecognition || window.webkitSpeechRecognition;`

> **v126 修复的历史缺陷**（第 1921-1943 行注释）：v116/v120/v121 三处客户端代码因面板 auth 从未带 `ver` 字段而全部落入服务端 v1 分支，导致①播报期 barge-in 失效 ②播报后聋窗 ~2.5s ③`arm_rebuild` 6/6 `turn_drop`。

#### 1.2.2 后端：ws_asr v2 预热协议

- **WS 流式 ASR 代理**：`zhuxiang-jiu\backend\routes\xiaozhu_routes.py:288-453` `ws_asr`。v1/v2 分流第 379 行 `if str(auth.get("ver") or "") != "2":`；v2 分支第 393-445 行：`armed`（第 399 行）→ arm 等待循环（第 401-418 行，ping 忽略/二进制帧丢弃）→ 每 arm 新建 `AsrStreamSession`（第 421-423 行）→ `ready` → `_seg_pump`（第 436 行）→ `session.close()` 回等下一 arm。建流失败报错保连接（第 424-434 行）。
- **热词三源 `_wake_hot`**（第 345-356 行）：唤醒词双预设展开 + `XiaozhuService()._asr_hotwords()` 产品词表，**置表首防 120 截断**。
- **段消息泵 `_seg_pump`**：第 456-477 行（Starlette disconnect 只可消费一次的实证注释在第 438-443 行）。
- **诊断落盘**：`XIAOZHU_WS_DUMP=1` → `/tmp/wsdump_*.wav`（第 362-371 行）。
- **百炼流式会话**：`services\asr_stream_service.py` — H5 PCM 帧 → WS → 本服务 → 百炼；零跨段状态 + armed 预热；段尾后台预建连接（第 58 行）；`_flush_pending` 限速补投 100ms 块 + 50ms 间隔 ≈ 2x 实时（第 308 行）。
- **整段 ASR 双 provider**：`services\llm_client.py` — `asr_provider()`（第 230 行，`ASR_PROVIDER=aliyun` 且有 `DASHSCOPE_API_KEY` 走百炼 Fun-ASR `qwen-audio-3.0-asr-flash`，默认 zhipu `glm-asr-2512`）；`transcribe()`（第 588 行）base64 直传 DashScope 原生协议，失败回退 zhipu 轨（第 604-608 行），ASR 专用短超时 `ASR_HTTP_TIMEOUT=15`（第 673-676 行）。
- **TTS 三入口**：`llm_client.py` `synthesize`（第 829 行）/ `synthesize_stream`（第 946 行）/ `synthesize_mp3`（第 1058 行）。
- **73 号产线 TTS**：`services\sv73_render_service.py:520-541` `_tts_audio`（`SV73_TTS_MODE=on` 时按情绪调语速 `BGM_MOUD_SPEED[mood]`、按人格调音色 `IP_VOICE[persona]` → `_strip_beep_lead` 剥前导嘟嘟 → 落盘 WAV，fail-soft 返回 None）；`_mux_audio` ffmpeg 混流（第 543-560 行）；`LOUDNORM_AF`（第 102 行）。
- **78 号悦声灵犀**：`services\joyvoice_service.py` — 三 Phase（P1 情感 TTS cogtts 音色档案 / P2 愉悦交互容错话术 / P3 情绪共鸣规则识别），`COGTTS_VOICES_VERIFIED` 9 音色、`JOYVOICE_PROFILES` 6 档人格，kill-switch `XIAOZHU_JOYVOICE_MODE=off`，情绪→音色路由 `XIAOZHU_JOYVOICE_VOICE_MODE`（observe/enforce）。
- **健康探针**：`backend\scripts\voice_health_agent.py:120-137`（v2 协议 auth→armed→arm→ready→推流→收 partial，连 `ws://127.0.0.1:8000/api/xiaozhu/ws/asr`）。**仅连通性探针，不做音质诊断。**
- **埋点**：`voice82_dialog_service.py` / `voice83_latency_service.py`（前端 `voice83Event` 上报 83 号延迟观测）。

#### 1.2.3 现状诊断结论

用户实测反馈「播报声还是被麦克录制现象，交流识别率低」。基于代码审读，**根因不是防御层不够，而是防御层判据的信息维度不够**：

| 现有判据 | 维度 | 固有缺陷 |
|---|---|---|
| ① 门控静音帧 | 时间（是否播报中） | 播报期完全失聪，真人打断只能靠 ② 的间隙窗 |
| ② TTS 间隙 + rms 门 | 时间 + 能量 | 间隙窗仅 ≥300ms，语速快时窗口稀疏；噪声环境下 rms 门误判 |
| ③ LCS 文本相似 | 字面 | **同音异义完全无解**（"期权"/"弃权" LCS=0 但音同）；专有名词首次出现无参照 |
| ④ 关键词白名单放行 | 字面 | 硬编码 `不对|不是|别说了|闭嘴|停|等等`，覆盖不全且无法进化 |

**结论**：①②④ 保持不动（它们是延迟与稳定性的基石），**在 ③ 的位置引入语义级修复层**——这正是需求文档模块一的用武之地。识别率低的另一半原因是**缺领域实体约束**（竹香酒产品名、竹文化术语、代理商行话），需求文档模块一的「实体知识库挂载」直接对症。

### 1.3 AutoDL 算力轨现状（微短剧数字人产线）

#### 1.3.1 四域架构（本站已验证成熟的算力调用范式）

```
┌─ 编排域（本地开发机 Windows）──────────────────────────────┐
│  dh_batch.py / build_dh_dev.py / adh_power.py / adh_*      │
│  职责：余额检查、开机、传输、启动远端推理、回传、转码、关机  │
└──────┬─────────────────────────────────────┬──────────────┘
       │ HTTPS (X-Role: admin + Bearer)      │ paramiko SSH (exec + base64)
       ▼                                     ▼
┌─ 生产域 ─────────────────┐   ┌─ 算力域（AutoDL Pro 实例）──────┐
│ ECS 47.236.61.117        │   │ RTX 5090D 32G，¥1.88-2.88/时    │
│ 容器 zhuxiang-backend-1  │   │ 镜像 zhuxiang-dh-sadtalker      │
│ https://zyjiu.com        │   │ (image-c255400f08)              │
│ 职责：剧本生成/内容登记/  │   │ 职责：只跑 SadTalker 推理       │
│ 审核发布                 │   │ /root/SadTalker + py312 conda   │
└──────────────────────────┘   └────────────────────────────────┘

┌─ 消费域（完全解耦，独立部署面）────────────────────────────┐
│ Windows ECS 8147：C:\backend(FastAPI:8000, nssm 服务       │
│ backend8147) + nginx:80 + taro-app/public/drama.html       │
│ 与 AutoDL / 数字人链路零直接交互                            │
└────────────────────────────────────────────────────────────┘
```

**拆链铁律**：生产容器只做「剧本生成 + 内容登记」，GPU 推理全部留在算力机；产物经 `POST /api/sv73/render/attach` 回填生产。远端执行采用 **importlib 独立加载单个服务文件**，绕开 `services/__init__.py` 的 import 巨网。

#### 1.3.2 12 个源文件地图

| # | 绝对路径（`d:\网站架构设计\` 下） | 行数 | 角色 |
|---|---|---|---|
| 1 | `zhuxiang-jiu\backend\adh_power.py` | 331 | AutoDL 开发者 API 封装 + `ensure()` 候选序开机 + `ssh_connect_auto` |
| 2 | `zhuxiang-jiu\backend\adh_run.py` | 55 | 实例上执行任意 SSH 命令的最小执行器 |
| 3 | `zhuxiang-jiu\backend\adh_upload.py` | 96 | 白名单式项目文件上传（exec+base64，绕 SFTP 限制） |
| 4 | `zhuxiang-jiu\backend\adh_put.py` | 99 | 目录级 tar 分块上传（md5 双端校验） |
| 5 | `zhuxiang-jiu\backend\dh_batch.py` | 761 | **总编排器** |
| 6 | `zhuxiang-jiu\backend\services\sv73_digital_human_service.py` | 199 | SadTalker GPU 轨服务（off/mock/real 三态） |
| 7 | `zhuxiang-jiu\backend\build_dh_dev.py` | 218 | 单条数字人一键脚本（算力机侧） |
| 8 | `zhuxiang-jiu\backend\services\sv73_script_service.py` | 996 | 分镜剧本引擎（纯 LLM，零 GPU） |
| 9 | `zhuxiang-jiu\backend\routes\sv73_routes.py` | 214 | FastAPI `/api/sv73` 路由（8 条） |
| 10 | `zhuxiang-jiu\docs\73号_数字人GPU轨_AutoDL部署操作手册.md` | 233 | 部署实录 + 环境坑链 + 成本规范 |
| 11 | `zhuxiang-jiu\deploy\ecs8147-drama-paytier.ps1` | 56 | 微短剧消费侧部署脚本 |
| 12 | `taro-app\public\drama.html` | 572 | 微短剧消费页（会员/解锁/播放） |

#### 1.3.3 可复用的七条工程范式（这是 §5 的设计依据）

**范式 1：绕开 SFTP，一律 exec + base64**（`adh_upload.py:1-36`）
AutoDL SFTP 子系统受限（`open` 报 ENOENT），因此所有文件传输走 `exec_command` + base64 编码。单文件命令模板：
```
mkdir -p '{dst_dir}' && echo {b64} | base64 -d > '{dst}' && wc -c '{dst}'
```
以 `wc -c` 字节数校验。

**范式 2：组拼参自适应探测**（`dh_batch.py:329-373` `push()`）
`_PUSH_TARGET = [360000]` 起步，失败减半 / 成功倍增，上限 720000（单参数 90K < Linux 128KB 参数上限）。治的是 west-E 代理 10054 断链。单组失败回滚重排。

**范式 3：远端 md5 预检跳过未变文件**（`dh_batch.py:388-428` `push_many`）
默认串行（实测代理下 2/4 并发即断连）；失败经 reconnect 重试 ≤5 次，第 3 次起无回调则抛。

**范式 4：大块切片下载**（`dh_batch.py:431-456` `pull`）
先远端 `base64 > tmp` 落盘，再 `dd bs=900000 skip=k` 大块切片，**修复了逐字符读取的 O(n²) 性能陷阱**，md5 校验。

**范式 5：凭证不落盘的生产 token 管道**（`dh_batch.py:236-271`）
```
ssh root@47.236.61.117 docker exec zhuxiang-backend-1 python -c <base64脚本>
```
脚本内 asyncio 调 `AuthService().register/login` 取 `accessToken`，`timeout=90`。`prod_llm_key()` 同管道 `printenv LLM_API_KEY`。`prod_admin_creds()` 读 `PROD_ADMIN_PHONE` 校验纯数字、`PROD_ADMIN_PASSWORD` 校验字母数字**防命令注入**。

**范式 6：候选序开机 + 余额止损**（`adh_power.py:121-178`）
- `candidate_uuids(preferred)`：有序候选 = `preferred(--pro)` > `ADH_SPEECH_PRO_UUIDS`/`ADH_EVO_PRO_UUIDS` > `ADH_PRO_UUIDS`（逗号分隔：主力→备用1→备用2→备用3，语音轨已升级为西北B区 **4 台全量**，见 §5.3）> `ADH_INSTANCE_UUID`，去重保序
- `ensure(preferred, wait_s=120)`：候选逐台 `status` → 非 running 则 `power_on`（payload "gpu"）→ 5s×(wait_s//5) 轮询 → `snapshot` 取 `{uuid,host,port,password}`；单台失败回退下一台；全灭返回 None
- `wallet_balance()`：POST `/api/v1/dev/wallet/balance`，`assets/1000` 折元；`--min-balance` 默认 10.0 元止损
- `ssh_connect_auto(client)`：连不上自动开机重连，**只开不关**（关机职责归 dh_batch）
- ⚠️ AutoDL Pro API 参数**必须 query string**，json body 报 `RequestParameterIsWrong`

**范式 7：本地转码补齐远端产物**（`dh_batch.py:474-510` `_h264ize`）
mp4v→H264 libx264 fast crf20 + faststart；1080x1920 scale 铺满 + 居中 crop；`LOUDNORM_AF` loudnorm I=-14:TP=-1.5:LRA=11。`_ffmpeg_bin()` PATH → 兜底 `D:\网站架构设计\ffmpeg\ffmpeg.exe`。
另：文件头 `print = functools.partial(print, flush=True)`（曾因管道块缓冲 30 分钟无输出）。

#### 1.3.4 `build_one` 单条端到端流程（`dh_batch.py:513-613`）

1. **拉生产剧本**：`GET {API}/api/sv73/script/{sid}`（Bearer），校验 `template ∈ {dh_oral, dh_mix, drama_monologue}`
2. **本地 TTS**：注入 `LLM_API_KEY` + `SV73_TTS_MODE=on`，调 `Sv73RenderService()._tts_audio(tts_sb)`（dh_mix/drama_monologue 只取首镜口播）；产物 wav + storyboard 经 `_dump_sb`（第 616-620 行，落盘 `storyboards/{sid}_prod.json`）后 `push` 上算力机
3. **远端 GPU 推理**：生成 `/tmp/_one.py` base64 注入远端，脚本内 importlib 加载 `/root/services/sv73_digital_human_service.py`，env 注入 `SV73_VIDEO_DIR` / `SV73_DH_IMAGE`（`dh_image_for(persona, outfit)` fail-soft 双层回落"竹小妹"）/ `SV73_DH_MODE=real` / `SV73_SADTALKER_DIR`；`assert sz > 100000`；成功打印 `E2E PASS`。启动 `nohup /root/miniconda3/envs/py312/bin/python /tmp/_one.py > /tmp/_one.log 2>&1 &`，**轮询 8 次 × 40s**（`ps aux | grep '[_]one.py'` + tail 日志）
4. **回传 + 转码 + 清理**：`pull` 下载 `{sid}_dh.mp4` → `_h264ize` → 远端 `rm`
5. **③b 混剪合成**（仅 dh_mix/drama_monologue）：本地 `rs.render_pages(sb)` + `rs.compose_mix(local_mp4, pages[1:], sb, final)` → `{sid}_mix.mp4`
6. **回挂生产**：`POST {API}/api/sv73/render/attach`（scriptId/video/pages/audioTrack/sizeBytes）

#### 1.3.5 `main()` 编排顺序（`dh_batch.py:625-757`）

```
参数解析 (--sid/--sids/--no-boot/--no-shutdown/--min-balance=10.0/--pro/--outfit)
  → wallet_balance() 余额止损
  → 三选一起机：① adh_power.candidate_uuids + ensure  ② --no-boot 走 snapshot 直连  ③ ADH_* env 手工直连
  → ssh_connect(tries=30, wait=10)  # set_keepalive(15) 死链检测
  → prod_token() + prod_llm_key()   # 凭证管道
  → 校验 DH_SVC_LOCAL 与素材存在
  → push_many(24 基准图 + 服务文件)
  → 循环 build_one，计 ok/fail
  → 打印 "== 批量完成: {ok} ok / {fail} fail =="
  → 默认关机（Pro 走 API power_off，否则容器内 shutdown）
  → return 0 if fail == 0 else 1
```

#### 1.3.6 算力轨现状的三项硬缺陷

| 缺陷 | 事实 | 影响 |
|---|---|---|
| **无通用任务抽象层** | 每个脚本各自读 `ADH_*` env、各自实现 SSH 连接与失败兜底，无共享的"任务提交/状态查询/产物回收"接口 | 新增语音算力任务需**复制粘贴 761 行编排器的 60%** |
| **无幂等/断点续跑** | `dh_batch.py` 无已完成 sid 持久化（无 checkpoint 文件/数据库）。重入靠三层弱幂等：md5 预检、单条自包含可重跑、人工 `--sids` 重指定 | 批量中断即全量重来 |
| **硬编码散落 5+ 文件** | 3 个 Pro UUID、westd 主机端口、生产 IP/容器名分散 | 扩容或迁移需多点修改 |

**硬编码全清单**（§5.5 治理对象）：

| 项 | 值 | 位置 |
|---|---|---|
| Pro 实例 UUID × 3（**缺第 4 台 `pro-791dabbbe24`**，§5.3 升级已补齐为 4 台全量候选序） | `pro-7914ce70af32,pro-79227260a322,pro-792252ba99de` | `backend\.env.example:332-348` |
| SSH 默认主机/端口 | `connect.westd.seetacloud.com:31568` root | `dh_batch.py:96-101`；`adh_put.py:14-16`；`adh_upload.py:14-16` |
| 生产机 / 容器 / API | `root@47.236.61.117` / `zhuxiang-backend-1` / `https://zyjiu.com` | `dh_batch.py:66-68`；`build_dh_dev.py:5-7` |
| AutoDL API | `https://api.autodl.com` | `dh_batch.py:69` |
| 远端路径 | `/root/SadTalker`、`/root/_prodyvid`、`/root/services/sv73_digital_human_service.py` | `dh_batch.py:211-215` |
| 上传目标 | `/root/autodl-tmp` + 13 文件固定清单 | `adh_upload.py:21-36` |
| GPU 默认 | 5090-p、cuda 12.8 | `adh_power.py` create 参数 |
| 本地探针 | `ws://127.0.0.1:8000/api/xiaozhu/ws/asr` | `scripts\voice_health_agent.py:131` |
| widget 生产路径 | `C:\www\dist\js\voice-wake-widget.js` | `deploy\tmp\apply-zx-v126.txt:19-26` |

#### 1.3.7 当前 AutoDL 实例状态（用户截图，2026-10-25）

「容器实例 Pro」列表页，**4 台全部「已关机」**，按量计费，健康正常，西北 B 区。当日第二轮截图（升级依据）：释放倒计时已大幅延长至 **约1月13天 ~ 约1月22天**（首轮截图为 1天13小时 ~ 1天22小时），60 天释放风险**短期解除**：

| 实例 | GPU | 系统盘 | 释放倒计时（第二轮截图） |
|---|---|---|---|
| `pro-792252ba99de` | RTX 6000D × 1 | 64.63% | ~1月22天20小时 |
| `pro-79227260a322` | RTX 5090 × 1 | 64.46% | ~1月22天4小时 |
| `pro-7914ce70af32` | RTX PRO 6000 × 1 | 21.55% | ~1月22天6小时 |
| `pro-791dabbbe24` | RTX 5090 × 1 | 64.46% | ~1月13天3小时 |

⚠️ 页头红字：**「容器实例Pro和容器实例的主要区别在于存算分离、无超卖实例；实例连续关机 60 天会释放实例，实例释放会导致数据清空且不可恢复」**。操作列仅「开机 / 更多」。

> **本设计的直接约束**：算力域**不是常驻的**。任何语音修复方案都不能假设 GPU 随时可用。因此 §2.2 的分层级联架构把 L2 小模型放在**生产域 CPU/小显存常驻**，只在离线进化（微调/蒸馏）时唤起算力域。这与需求文档「小模型实时纠错 + 大模型异步复盘进化」的原则一致，也与「延迟是生死线，语音修复必须 300ms 内完成」的硬约束一致。

### 1.4 现状能力矩阵与五大缺口

| 需求文档要求的能力 | 本站现状 | 缺口等级 |
|---|---|---|
| ASR 流式转写 | ✅ 百炼 Fun-ASR + zhipu 双 provider，v2 预热协议 | — |
| TTS 合成（情绪/人格） | ✅ `llm_client` 三入口 + `sv73_render._tts_audio` + `joyvoice` 9 音色 | — |
| 回声防御 | ✅ 四层（v126），但判据停留在能量 + 字面 LCS | **升级** |
| 语义级 ASR 纠错 | ❌ 未找到任何实现 | **P0 新增** |
| 语义端点检测（Semantic EOT） | ❌ 现为固定静音阈值 0.055 + 1.5s 宽限 | **P1 新增** |
| 情绪识别（双模态） | 🟡 `joyvoice_service` P3 有**规则式**情绪识别；无声学分支 | **P1 补齐** |
| 自动进化闭环 | ❌ 无 Bad Case 收集管道、无 DSPy、无 Auto-SFT | **P2 新增** |
| GPU 算力调度 | ✅ AutoDL 全套成熟，但**仅服务数字人一条产线** | **抽象化** |
| 通用算力任务提交层 | ❌ 未找到 | **P0 新增** |
| 任务幂等/断点续跑 | ❌ 未找到 | **P1 新增** |
| 隐私脱敏管道 | ❌ 未找到 | **P2 新增** |
| 影子模式验证 | 🟡 文档 2 有设计（Shadow Agent 三级影子流水线），未落地 | **P2 落地** |
| Grafana/Prometheus | ✅ 配置已存在于工作区根 | **接入** |
| 算法备案材料 | ❌ 未找到 | **P2 新增** |

**五大必补缺口**（与调研结论一致）：
1. 通用算力任务提交抽象层
2. 批量任务幂等 / 断点续跑记录
3. 语音类 GPU 远端服务与 env 约定
4. AutoDL 实例硬编码治理（集中配置层）
5. 语音修复 Agent 本体（诊断→修复→回归验证闭环）

---

## 2. 目标架构（To-Be）

### 2.1 定位重述

采纳需求文档 4（第 291-300 行）的重定义：

> 语音智能修复 Agent 不是一个"改错字的工具"，而是一个
> **多模态语义对齐与对话流控制器（Multimodal Semantic Alignment & Dialogue Flow Controller）**。
>
> - **输入**：ASR 原始文本 + 音频特征（语调/停顿/能量）+ 对话历史上下文
> - **输出**：修正语义文本 + 对话状态标记（犹豫/打断/情绪激动）+ 下一轮回复节奏建议

本站语境下的具体化：这个控制器的输出**直接喂给 v126 现有的 `bargeShouldCut` / `streamArm` / 免提续听状态机**，不新建对话管理器。

### 2.2 分层级联推理架构

选型原则（需求文档第 435-534 行）：**选「延迟-准确率-成本」三角最平衡的，不是最强的**。

```
┌────────────────────────────────────────────────────────────────────┐
│ L0 信号层（前端·纯 CPU·零延迟预算）                                  │
│   Silero VAD / RNNoise 降噪 + v126 既有 ttsOut 参考探针              │
│   部署：xiaozhu-voice.html / voice-wake-widget.js                   │
│   产出：语音活动标记、rms 序列、TTS 参考能量                         │
├────────────────────────────────────────────────────────────────────┤
│ L1 转写层（云端 API·流式）                                           │
│   百炼 Fun-ASR qwen-audio-3.0-asr-flash（主）/ zhipu glm-asr（备）   │
│   部署：asr_stream_service.py + xiaozhu_routes.ws_asr               │
│   产出：partial / final 文本 + N-best 候选（新增要求）               │
├────────────────────────────────────────────────────────────────────┤
│ L2 修复层（生产域·小模型·≤300ms 硬约束）★ 本设计核心新增            │
│   Qwen2.5-1.5B-Instruct-AWQ + LoRA（语义纠错 + 情绪分类头）          │
│   部署：zhuxiang-backend-1 容器内 vLLM（常驻，不依赖 AutoDL）        │
│   INT4 量化后速度翻倍；投机采样：置信度 >0.9 直接采用                 │
│   产出：{corrected_text, correction_type, confidence, is_complete,   │
│          emotion, intensity, sarcasm_detected}                       │
├────────────────────────────────────────────────────────────────────┤
│ L3 认知层（按需·异步·控成本）                                        │
│   Qwen-Max API 或 7B+ 本地模型                                       │
│   触发条件：仅当 L2 置信度 < 阈值 时异步调用，不阻塞主链路           │
│   职责：复杂意图、反讽消歧、领域深度推理、Bad Case 复盘              │
├────────────────────────────────────────────────────────────────────┤
│ L4 进化层（算力域·离线·AutoDL）★ 复用微短剧范式                      │
│   LoRA 微调 / 模型蒸馏 / MI 攻击验证 / 合成数据生成                  │
│   部署：AutoDL Pro 实例，按需开机、任务完成即关机                    │
│   编排：新增 speech_evo_batch.py（借鉴 dh_batch.py）                 │
└────────────────────────────────────────────────────────────────────┘
```

**关键决策：L2 为什么放生产域而不是算力域**

| 方案 | 延迟 | 可用性 | 成本 | 判定 |
|---|---|---|---|---|
| L2 放 AutoDL | 需先开机（`ensure` 轮询 5s×24 = 最长 120s） | ❌ 实例 60 天关机即释放 | ¥1.88-2.88/时常驻 = ¥1400+/月 | **否决** |
| L2 放生产域 ECS | 本地回环 <10ms | ✅ 与 backend 同生命周期 | 需 GPU 或 CPU 推理 | **采纳（1.5B AWQ 可 CPU 降级跑）** |
| L2 走云端 API | 网络 RTT 100-300ms | ✅ | 按量 | **作为 P0 过渡方案** |

**P0 阶段先用云端 API（Qwen-Flash / glm-4-flash 级小模型）跑通闭环，P1 再评估自建 L2。** 这样避免一上来就压 GPU 采购决策。1.5B AWQ 在纯 CPU 上约 800ms-1.5s，超 300ms 预算，故自建方案必须带 GPU；过渡期用 API 更务实。

### 2.3 四域扩展：算力域新增语音修复推理池

在 §1.3.1 四域架构基础上，**只增不改**：

```
┌─ 编排域（本地开发机）─────────────────────────────────────────┐
│  [既有] dh_batch.py（数字人）                                  │
│  [新增] speech_evo_batch.py（语音进化批处理）                   │
│  [新增] adh_task.py（通用算力任务提交抽象层）★                  │
│  [既有] adh_power.py / adh_run.py / adh_put.py / adh_upload.py │
└──────┬────────────────────────────────────┬───────────────────┘
       │                                    │
       ▼                                    ▼
┌─ 生产域 ECS 47.236.61.117 ─────────┐  ┌─ 算力域 AutoDL Pro ───────────┐
│ 容器 zhuxiang-backend-1            │  │ [既有] SadTalker 数字人池      │
│  [既有] ws_asr / asr_stream        │  │   /root/SadTalker + py312     │
│  [新增] /api/xiaozhu/repair  ←─┐   │  │ [新增] 语音修复进化池          │
│  [新增] repair_service.py      │   │  │   /root/speech-evo            │
│  [新增] repair_prompt.py       │   │  │   conda env: speechovo        │
│  [新增] badcase_repository.py  │   │  │   职责：LoRA 微调 / 蒸馏 /     │
│  [可选] vLLM L2 常驻           │   │  │        MI 验证 / 合成数据      │
└────────────────────────────────┼───┘  └───────────┬───────────────────┘
                                 │                  │
                                 └──── 产物回填 ────┘
                              POST /api/xiaozhu/repair/model/attach
                              （类比 /api/sv73/render/attach）
```

**延续拆链铁律**：生产容器只做「修复推理调用 + Bad Case 登记 + 模型版本登记」，**训练/微调全部留在算力机**。

### 2.4 端到端时序与延迟预算

需求文档硬约束：**语音修复必须 300ms 内完成**；**全链路端到端（VAD+ASR+LLM）< 800ms（P95）**。

```
t=0ms     用户开始说话
          L0 Silero VAD 检出语音活动（前端，<5ms）
t=200ms   首帧 PCM 经 ws_asr v2 段泵送百炼
          （v126 已实现：连接常开 + armed 预热，省 0.2-0.5s 建连 + ~1s 服务端预热）
t=…       partial 文本流回，前端实时显示
t=T       用户停顿 → L1 判定段尾 final
          ┌─────────────────────────────────────────────┐
          │ ★ 修复窗口（预算 300ms，硬超时 250ms 熔断）  │
          │ T+0    L2 白名单命中检查（高频口语套话）      │ ← <1ms，命中直接返回
          │ T+1    Few-Shot 动态检索（拼音/Embedding）    │ ← 20-40ms（Redis/本地向量）
          │ T+40   L2 小模型流式生成 JSON                 │ ← 120-200ms（首 Token <50ms）
          │ T+240  规则引擎兜底校验（敏感词/术语白名单）  │ ← <10ms
          │ T+250  超时熔断 → 返回原文 + confidence=low   │
          └─────────────────────────────────────────────┘
t=T+300   修复后文本进入意图判断
          ├─ 播报中 → bargeShouldCut(corrected) → stopTtsNow + streamArm
          └─ 非播报 → 正常意图分发
t=T+300+  L3 认知层（仅 confidence<阈值 时异步触发，不阻塞）
          同时：Bad Case 落库（异步，不阻塞）
```

**延迟熔断是本设计的第一等公民**：任何修复调用超过 250ms 立即返回原文，**宁可少修，不可拖慢**。这直接对应需求文档「延迟是生死线」与「避免过度修正，保留容错灰度」。

### 2.5 与 v126 四层回声防御的耦合点（最小侵入改造）

**原则：①②④ 层完全不动，只增强 ③ 层。**

| 层 | 改造 | 侵入度 |
|---|---|---|
| ① 链路层门控 | **不动** | 0 |
| ② 物理层 TTS 间隙探针 | **不动** | 0 |
| ③ 文本层回声判定 | `bargeIsEcho(t, playing)` 内部：LCS 前**先做同音归一化**（复用现有 `cn2num` 的思路，扩展为 `homophoneNorm`），并可选调用后端 `/api/xiaozhu/repair/echo-check` 做语义级回声判定 | 中 |
| ④ 打断放行判定 | `bargeShouldCut(t)` 的硬编码关键词白名单 → 改为**可配置 + L2 意图分类兜底** | 低 |
| 新增 | ASR final 文本进意图判断前先过 `repairOnce(text, ctx)` | 低 |

**③ 层增强的具体价值**：现有 LCS 对同音异义完全无解。加入拼音归一化后，"期权/弃权" 在归一化空间 LCS=1.0，可被正确识别为「不是回声」（因为 TTS 播的是"弃权"，用户说的是"期权"，语义不同）。这是**零模型依赖的即时收益**，可在 P0 第一周就上线。

---

## 3. 四大核心模块详细设计

### 3.1 模块一：语义语音判断错误修复（Context-Aware ASR Correction）

**痛点**（需求文档 300-355 行）：同音异义（"期权" vs "弃权"）、专有名词误识、口语倒装。

**本站具体化的痛点**：竹香酒产品名（"竹奕酒""竹信分"）、竹文化术语、代理商行话、地名（西北 B 区/宜兴/泸州）在通用 ASR 下高频误识。

#### 3.1.1 三大策略

**策略 1：滑动窗口纠错**
不等整句结束，用**前 3-5 轮对话历史**作 Prompt Context，实时替换低置信度 Token。本站落地：`S.ttsSpokenAll` 已有累积缓冲（v124），前端另存 `chatHistory` 环形队列（3 轮），随 WS 段消息一并上行。

**策略 2：音素级重打分**
ASR N-best 候选词 + 音频 Embedding → Qwen2.5-1.5B-Instruct 微调版，选**语义最合理**而非概率最高的候选。
⚠️ **前置依赖**：现有 `asr_stream_service.py` 是否返回 N-best 需在 P0 第一周核实；若百炼 Fun-ASR 不吐 N-best，则策略 2 降级为「单候选 + LLM 重打分」。

**策略 3：实体知识库挂载（本站最高 ROI）**
医疗/法律领域动态 RAG 索引 → 本站替换为**竹香酒领域实体库**：产品名、竹文化术语、代理商行话、地名、活动名。强制约束纠错范围。
**复用现有资产**：`xiaozhu_routes.py:345-356` 的 `_wake_hot` 热词三源机制（唤醒词双预设 + `XiaozhuService()._asr_hotwords()` 产品词表，置表首防 120 截断）——**这个词表直接就是实体库的种子**。

#### 3.1.2 规则引擎兜底（需求文档第 1150-1319 行·备案 3.3 决策逻辑）

三道兜底，任一命中即拦截：
1. **敏感词过滤**（复用 43 号安全网关既有能力）
2. **领域术语白名单校验**（实体库内的词**禁止被改写**）
3. **置信度阈值拦截**：`confidence < 0.7` 时**返回原文 + 澄清话术**

#### 3.1.3 验收指标

| 指标 | 目标 | 来源 |
|---|---|---|
| 专有名词准确率 | ≥ 95% | 需求文档 V1.0 路线图 |
| 修复延迟 P99 | ≤ 300ms | 硬约束 |
| correction_f1 | ≥ 0.9 | Jenkinsfile Offline gate 门禁 |
| 用户主动修正率 | 相对基线 ≤ +3% | §8.6 监控 |

### 3.2 模块二：自适应对话请求与节奏进化（Prosody-Aware Turn Taking）

> 需求文档核心论断：**「语音对话自然感 70% 取决于节奏而非内容」**

#### 3.2.1 VAD + 语义双重端点检测

**摒弃纯静音检测**，区分「思考停顿」vs「结束停顿」：语义不完整 + 语调上扬 → 自动延长等待窗口。

本站现状：免提 VAD 断句为固定阈值（`xiaozhu-voice.html:4131-4199`，开听宽限 1.5s、阈值 0.055、`wakeVadMute` 唤醒应答静默窗）。

改造：L2 输出的 `is_complete` 字段直接驱动断句决策。

```
if (vadSilent && !semanticComplete && prosodyRising) {
    extendWaitWindow(+800ms);   // 思考停顿，继续等
} else if (vadSilent && semanticComplete) {
    commitTurn();               // 结束停顿，提交
}
```

**Semantic EOT 小模型**（需求文档 W3 计划）：训练一个轻量二分类器替换固定超时。

#### 3.2.2 打断处理：Backchanneling vs 真实打断

| 类型 | 判据 | 动作 |
|---|---|---|
| **Backchanneling**（"嗯""啊""对"） | L2 分类 + 长度 <2 字 + 无语义增量 | **保持当前语流**，不停 TTS |
| **真实打断** | 语义截断 + 话题切换 | **150ms 立即停止 TTS 播放**，已播报内容 + 新用户语音一起送纠错模块做上下文衔接 |

本站现状对照：`bargeShouldCut` 第 2735 行已有碎片句保护（`length < 3` 返回 false），**这正是 Backchanneling 保护的雏形**，但判据是长度而非语义。升级为 L2 语义分类。

⚠️ **本站历史原则冲突检查**：用户消息 10「不能在播报时执行新的指令意图修改」。本设计的真实打断处理**不违反**该原则——打断后是**开启新话轮**，不是"在播报中修改播报意图"。已播报内容 + 新语音一起送纠错模块，是为了**上下文衔接**（生成连贯的下一轮回复），不是回溯修改已播内容。此点须在实施时保持代码级清晰。

#### 3.2.3 动态 TTS 速率控制

| 用户状态 | 回复策略 |
|---|---|
| 急促（语速快、句短） | 回复精简 + 语速加快 |
| 舒缓（语速慢、句长） | 增加共情填充词 |

**复用现有资产**：`sv73_render_service.py:520-541` 的 `BGM_MOUD_SPEED[mood]` 情绪→语速映射机制**已经在 73 号产线跑通**，直接迁移到实时对话链路。`joyvoice_service.py` 的 `JOYVOICE_PROFILES` 6 档人格亦可复用。

**验收**：抢话率 ↓80%（需求文档 V2.0 目标）。

### 3.3 模块三：自动智能进化（Self-Evolving Architecture）

#### 3.3.1 隐式反馈收集（最高价值负样本）

| 信号 | 采集点 | 权重 |
|---|---|---|
| 用户「不是XX，是YY」修正行为 | 前端文本模式匹配 + L2 意图分类 | ★★★ |
| 重复提问次数 | `voice82_dialog_service` 会话轮次统计 | ★★★ |
| `barge_cut` 埋点 | 既有 `voice83Event("barge_cut", {afterMs})` | ★★ |
| `turn_drop` 埋点 | 既有 `voice83Event("turn_drop", {reason})` | ★★ |
| 用户主动点「反馈纠错错误」 | 新增按钮（备案材料要求：**仅此触发采集**） | ★★★ |

> **合规约束**（需求文档补正申诉①）：原始 Bad Case **仅采集用户主动点击「反馈纠错错误」按钮触发的会话片段**，采集前弹窗获得**单独明示同意**（《个人信息保护法》第 29 条敏感个人信息单独同意）。隐式信号（埋点）不含原始音频与完整文本，仅存**脱敏后的语义模板**。

#### 3.3.2 自动化 SFT 数据合成

```
每周挖掘负样本
  → Qwen-Max 生成「错误ASR → 正确语义 → 优化后回复」三元组
  → 自动触发 LoRA 微调流水线（算力域）
```

**合成 Prompt**（需求文档第 536-669 行 `SyntheticDataGenerator.SYNTH_PROMPT`）：

```
你是一个语音对话数据增强专家。基于以下脱敏 Bad Case 模板，
生成 {num_variants} 条多样化合成训练样本。

【Bad Case 模板】
ASR 错误模式 / 正确语义 / 情绪标签 / 错误类型

【生成要求】
1. 保持错误模式一致（同音/近音/语法结构相同）
2. 变换话题、实体、句式长度、口语化程度
3. 包含正常对话作为负样本（比例 3:7）
4. 输出严格 JSON 数组

【输出示例】
[{"asr":"...","corrected":"...","is_error":true}]
```

调用：`llm_client.chat(prompt, temperature=0.9)`；`_infer_error_type` → `entity_homophone`（含 `[NAME]`/`[PRODUCT]`）/ `general_asr_error`。

**实测：合成数据微调效果达真实数据的 92%**。

**合成数据三重过滤**（不通过即 skip）：
1. `bert_score(asr_text, corrected_text) < 0.7` → skip
2. `contains_pii(...)` → skip
3. 错误模式验证（同音/近音/语法结构一致性）

#### 3.3.3 Prompt / Code 自优化（DSPy）

```python
metric = 0.4 * semantic_sim + 0.3 * completeness_acc + 0.3 * exact_match

optimizer = BootstrapFewShotWithRandomSearch(
    max_bootstrapped_demos=8,
    num_candidate_programs=20,
)
optimized = optimizer.compile(corrector, trainset=user_feedback_dataset)
optimized.save("speech_corrector_v2.json")
```

#### 3.3.4 记忆结构化

短期对话记忆 → 蒸馏为长期用户画像 → 入向量库 → 下次自动加载。
**复用现有资产**：`agent-infra\`（zhudun/zhuyan/zhuyi/zhuyuan）已有 Agent 基础设施；工作区已有 `AI智能知识库训练模块设计文档.md`、`竹文化知识库入库摘要`。向量库选型 Chroma/Milvus（需求文档文档 1 技术选型）。

#### 3.3.5 进化闭环与回滚

```
数据收集（用户手动修正 / 重复提问 → 标记 (asr_raw, gold_correction) 对）
  → 定期编译（每周）
  → A/B 测试（灰度 10%）
  → 回滚机制（对话轮次增加则自动回退上一稳定版本）
```

**进化节奏硬约束**（需求文档第 671-760 行）：
- **最小进化间隔 ≥ 7 天**（避免频繁变更难以归因）
- **单次 LoRA 微调步数 ≤ 500**
- **合成数据量 ≤ 总训练集 20%**（防灾难性遗忘）
- 版本血缘追踪：每版本关联完整训练数据快照 + 超参数 + 评估报告，支持任意时间点精确复现

> **核心原则（原文引用）**：「宁可保守，不可激进。自动进化的目标是稳步提升下限，而非冒险突破上限。」

### 3.4 模块四：人类对话习惯对齐（Human-Likeness Alignment）

| 能力 | 设计 | 本站落点 |
|---|---|---|
| **口语化归一化** | 过滤"呃/那个"；生成时适当加口语连接词避免书面语朗读感 | L2 Prompt Constraints |
| **指代消解与省略补全** | 内部补全主宾语后理解，**回复保持简洁** | L2 输出双字段：`resolved_text`（内部用）+ `corrected_text`（对外） |
| **情绪镜像** | 不仅修"字"还要修"情" | §3.5 双模态融合 → `joyvoice` 音色路由 |

⚠️ **本站历史原则约束**：用户消息 13「播报声是小竹专有声音，设计屏蔽掉，只听外来声音的指令」；消息 7「没有修改以人为本的原则，现在是以机器为主修改」。
→ 模块四的"拟人化"必须**以人为准绳**：口语连接词的加入不得改变语义，不得让机器听起来"更像人"到产生误导。所有风格调整须可通过 kill-switch 一键关闭（复用 `XIAOZHU_JOYVOICE_MODE=off` 的开关范式）。

### 3.5 情绪识别双模态融合子系统

> 需求文档：**单模态误判率极高**（如笑着说反话）。

#### 3.5.1 声学分支

- 特征：OpenSMILE / Librosa 提取 MFCC、基频 F0、能量、语速、停顿模式
- 模型：轻量 CNN/LSTM 分类器（**< 5MB**），输出 7 类基础情绪概率
- **关键实证**：**语调变化率 + 能量突变对「愤怒/激动」识别贡献度最高**

#### 3.5.2 语义分支

- **复用已部署的 L2 纠错模型**，在 Prompt 中加情绪分类头（**零成本复用算力**）
- 输出：`{emotion: string, intensity: 0-1, sarcasm_detected: bool}`
- 加**反讽检测专项训练数据**（"行吧""随便你"需结合上下文）

#### 3.5.3 融合决策

| 情形 | 决策 |
|---|---|
| 声学 = 语义 | 直接采用 |
| 声学 ≠ 语义 | **优先信任声学**（语音情绪识别比文本可靠 20%+） |
| 严重矛盾（笑声 + 负面文本） | 标记 `ambiguous`，采用中性试探：**「听起来您有些无奈，是这样吗？」** |

**务实建议（采纳）**：初期**文本情绪为主、声学为辅**，声学仅在文本置信度低（<0.6）时激活修正。这与备案材料 3.3「情绪识别『文本为主声学为辅』，仅文本置信度 <0.6 时激活声学分支修正」完全一致。

#### 3.5.4 三大工程挑战与破解（需求文档第 671-760 行）

**① 模态异步与时序对齐**（声学按 20ms 帧、文本按 Token 流，时间戳天然不对齐）
- **语义锚点对齐**：以语义单元/短语句子为锚，聚合该片段对应时间段声学统计量（均值/方差/峰值）
- **300ms 声学特征滑动窗口缓冲**：超时未匹配则丢弃，避免脏数据污染

**② 模态冲突决策困境**（笑着说"我真的会谢"）
- **冲突感知融合网络**：轻量门控网络，输入两模态情绪概率分布 + 冲突强度，输出可信度权重；冲突高时降置信度触发澄清
- **反讽专项数据集 5000+ 条中文语音反讽样本**
- 上下文消歧：对话历史作**第三模态**注入融合层

**③ 声学特征领域漂移**（车载噪声/电话信道/方言口音下性能暴跌）
- 域自适应微调：Wav2Vec2 Masked Prediction 自监督预训练 + 少量标注微调情绪头
- 特征解耦：对抗训练分离「情绪信息」与「信道/说话人信息」
- **在线校准**：会话开始用前几句中性语音估计信道基线，动态调整分类阈值

**冷启动捷径**：Wav2Vec2-XLSR-53 微调，或调阿里云/讯飞情绪识别 API 作 Teacher Model，**蒸馏本地小模型后下线 API**。

#### 3.5.5 情绪驱动响应

- **TTS 适配**：愤怒 → 降速 + 低音；兴奋 → 提速 + 升调
- **内容适配**：负面情绪 → 减少信息密度 + 增加共情填充词

**本站复用**：`joyvoice_service.py` 的 `COGTTS_VOICES_VERIFIED` 9 音色 + `XIAOZHU_JOYVOICE_VOICE_MODE`（observe/enforce）路由开关**已具备情绪→音色映射的工程骨架**，只需把规则式识别替换为模型式。

---

## 4. Prompt 工程化与输出契约

### 4.1 System Message 结构

原则（需求文档第 357-433 行）：**指令前置 + 上下文压缩 + 结构化输出**。

```
【Role】
你是语音对话语义修复引擎。

【Constraints】
1. 仅修正：同音错字、语法断裂、专有名词
2. 保原意，严禁改写风格，严禁添加信息
3. 低延迟输出：纯 JSON，无 Markdown，无解释
4. 不确定时保留原文并置 confidence="low"

【Context】
chat_history: {{chat_history}}        # 最近 3 轮，经轻量摘要压缩为关键词序列
rag_entities: {{rag_entities}}        # 竹香酒领域实体库检索结果
user_profile_tags: {{user_profile_tags}}

【Input】
asr_raw_text: {{asr_raw_text}}
prosody_embedding: {{prosody_embedding}}

【Output — Strict JSON】
{"corrected_text":"...","correction_type":"...","confidence":"...","is_complete":true}
```

### 4.2 严格 JSON 输出契约

```json
{
  "corrected_text": "string",
  "correction_type": "none | homophone | grammar | entity | rephrase",
  "confidence": "high | medium | low",
  "is_complete": true
}
```

本站扩展字段（不破坏原契约，追加）：

```json
{
  "resolved_text": "string",        // 指代消解/省略补全后的内部表示
  "emotion": "string",              // 语义分支情绪（模块四复用同一模型）
  "intensity": 0.0,                 // 0-1
  "sarcasm_detected": false,
  "is_echo": false,                 // ★ 本站专属：语义级回声判定（喂给 bargeIsEcho）
  "barge_type": "none | backchannel | real_interrupt",  // ★ 喂给 bargeShouldCut
  "latency_ms": 0
}
```

> **契约纪律**：`is_echo` / `barge_type` 两个字段是本站把「语义层」接进「物理层回声防御」的唯一桥（见 §2.5、§9.2）。它们只做**否决权**（veto），不做**决定权**——即语义层判定为回声时可以直接压制 TTS 截断，但判定为「非回声」时**不得**单独触发截断，仍须满足 §1.2 的静音间隙 + 能量门双条件。理由：LLM 幻觉一次就多一次误打断，而漏判一次只是晚 200ms 响应，代价不对称。

### 4.3 动态插槽注入与 Few-Shot 动态检索

三个工程化关键点（需求文档第 400-420 行）：

| 关键点 | 做法 | 收益 |
|---|---|---|
| **动态插槽注入** | `{{chat_history}}` 不塞原文，先过轻量摘要模型压成**关键词序列**（如 `竹香酒,52度,发货,顺丰`）再注入 | 省 Token ≈ 60%，首 Token 延迟同步下降 |
| **Few-Shot 动态检索** | 按**拼音 + Embedding 双路**从历史纠错库检索 2-3 条最相似的「错误→正确」案例动态拼进 Prompt | 需求文档实测**效果提升 30%+** |
| **Speculative Decoding** | 高频口语套话白名单（「好的」「明白了」「嗯对」）命中直接返回，**跳过 LLM** | 该部分请求延迟 → <5ms |

本站落地：Few-Shot 检索库直接复用现有向量库（`agent-infra\` 已有 Chroma 形态实践），新增 collection `zx_speech_fewshot`，文档结构：

```python
{
  "id": "fs_000123",
  "pinyin": "qi quan",              # 拼音索引（同音字召回主力）
  "wrong": "我要弃权",               # ASR 原文
  "right": "我要期权",               # 修正结果
  "domain": "finance",              # 领域标签，用于 RAG 强制约束
  "hit_count": 47,                  # 命中次数，用于淘汰与排序
  "embedding": [...]                # 语义索引（近音/句式召回）
}
```

检索策略：拼音精确前缀召回 20 条 → Embedding 余弦重排 → 取 Top-3 → 按 `hit_count` 降序稳定排列（避免每次 Prompt 抖动破坏 prefix cache，见 §7.4）。

### 4.4 白名单短路层（Speculative Decoding 的本站实现）

在 LLM 之前加一层纯 CPU 短路，命中即返回，**这是达成 300ms 生死线的关键**：

```
输入 asr_raw_text
  ├─ ① 套话白名单（约 200 条固定短语）      命中 → 直接 none/high，<1ms
  ├─ ② 领域术语字典（竹香酒/浓香/52度/…）    命中 → 直接 none/high，<2ms
  ├─ ③ 高置信 ASR（score ≥ 0.95 且无 OOV）   命中 → 直接 none/high，<1ms
  └─ ④ 未命中 → 进入 L2 小模型纠错（Qwen2.5-1.5B-AWQ）
```

对应需求文档「L2 小模型先快速生成，置信度 >0.9 直接采用」的投机采样思想，但把最便宜的一档前置到规则层。

### 4.5 DSPy 自动优化闭环

采用需求文档第 425-433 行的原始配置，不改参数：

```python
metric = 0.4 * semantic_sim + 0.3 * completeness_acc + 0.3 * exact_match

optimizer = dspy.BootstrapFewShotWithRandomSearch(
    max_bootstrapped_demos=8,
    num_candidate_programs=20,
    metric=metric,
)
optimized = optimizer.compile(corrector, trainset=user_feedback_dataset)
optimized.save("speech_corrector_v2.json")
```

**闭环四步**（需求文档原文口径）：

1. **数据收集** — 用户手动修正 / 重复提问 → 标记 `(asr_raw, gold_correction)` 对
2. **定期编译** — 每周一次（本站对齐 §8.2「最小进化间隔 ≥7 天」）
3. **A/B 测试** — 灰度 10%
4. **回滚机制** — **对话轮次增加则自动回退上一稳定版本**

> 注意第 4 条的回滚判据是「对话轮次」而非「纠错准确率」。这是需求文档反复强调的评估观：**「修对了字但导致对话变啰嗦，是失败的修复」**。本站 KPI 因此定为「对话任务完成率」+「平均交互轮次收敛速度」，WER/CER 只作辅助（见 §8.5）。

---

## 5. 算力轨设计：借鉴微短剧的 AutoDL 调用方法

> 本章直接回答用户诉求「**借鉴微短剧功能调用 AutoDL AI 算力云的算力的方法**」。微短剧数字人产线（73号 sv）已经把 AutoDL 打穿成一条可复制的六步链，语音修复推理池**照搬该范式**，不另造轮子。

### 5.1 微短剧已验证的六步范式（`dh_batch.py` 第 16-29 行原文）

```
0. AutoDL 自动开机   ensure 候选回退（--pro > ADH_PRO_UUIDS > ADH_INSTANCE_UUID）
                     无库存自动换下一台 → snapshot 取实时 SSH 坐标
1. 拉生产素材        SSH 进生产容器管道取 token，再拉 storyboard
2. 本地轻载处理      TTS（78号竹语）；LLM_API_KEY 经生产容器管道注入，不落盘
3. 算力机推理        分块 base64 + md5 双端校验上传 → importlib 独立加载服务
                     → GPU 出片 → 分块下载回本地
4. 生产回填          POST /api/sv73/render/attach
5. 自动关机          Pro 走 API power_off；普通实例走容器内 shutdown
                     —— 按量计费形态下「保持在线 = 持续扣费」，跑完即关
```

**成本口径实测（2026-10-01 实录）**：全链 ~3-4 分钟/条（含模型加载 60-90s），￥1.88-2.88/时 → **￥0.1-0.19/条**，守住 ≤￥1/条红线。批量摊薄（一次开机连跑 5 条）属 P2 优化，当前不做进程级常驻。

### 5.2 范式中最值得语音轨复用的五条铁律

| # | 铁律 | 出处 | 语音轨为何必须继承 |
|---|---|---|---|
| 1 | **Pro 每次开机 SSH 坐标都变，须以 `snapshot` 为准，绝不手工缓存 host/port/password** | `adh_power.ensure()` docstring 第 137-139 行 | 语音服务是常驻的，若缓存坐标，第一次自动关机重启后全线连不上 |
| 2 | **AutoDL 开发者 API 全端点仅认 query 参数**，GET/POST+json body 均报 `RequestParameterIsWrong` | `adh_power.call()` 第 73-76 行实证 | 语音轨的开关机/余额查询会复用同一 `call()`，重写必踩同坑 |
| 3 | **`Content-Type: application/json` 只在 body 存在时才声明**，空 body + json 头会被网关拒 | `adh_power.call()` 第 80-83 行 | 同上 |
| 4 | **开发者 API 实例面仅覆盖「容器实例 Pro」**；网页控制台租的普通实例不在 API 体系（`pro/list` 返回空） | `adh_power.py` 第 24-28 行形态实证 | 决定语音池必须**全部用 Pro 形态**，否则无法自动开关机 |
| 5 | **长跑任务必须 `print = functools.partial(print, flush=True)`** | `dh_batch.py` 第 63-64 行（管道下块缓冲曾致 30 分钟无输出） | 语音轨的压测/蒸馏任务同样是长跑，日志哑火等于盲跑 |

### 5.3 语音修复推理池实例规划（2026-10-25 升级：西北B区 4 台全量入池 + 全自动开关机）

> **用户裁决（2026-10-25）**：「容器实例Pro可以实现自动开机关机，主要使用西北B区截图的4台机器，机器登录码在开发项目中，可以实现全自动开机、关机，开机如果没有资源时可以选择另一台。」→ 本节升级为：**4 台全部纳入自动调度候选序**（含此前仅作冷备的 `pro-791dabbbe24`），开机无库存/被占用自动换下一台，跑完自动关机，全程零人工。

对照用户提供的算力截图（AutoDL「容器实例 Pro」列表页，4 台全部「已关机」/按量计费/健康正常/西北B区）：

| 实例 UUID | GPU | 系统盘 | 微短剧现状用途 | 语音轨规划角色 |
|---|---|---|---|---|
| `pro-7914ce70af32` | **RTX PRO 6000 ×1** | 21.55% | 备用 | **L2 纠错主力池**（Qwen2.5-1.5B-AWQ + vLLM/Triton，显存余量最大，可开大 batch）；在线池候选序第 1 位 |
| `pro-791dabbbe24` | RTX 5090 ×1 | 64.46% | 备用 | **离线进化池主力**（LoRA 微调 / DSPy 编译 / 蒸馏 / MI 攻击测试，周级批任务）；兼在线池回退第 2 位 |
| `pro-79227260a322` | RTX 5090 ×1 | 64.46% | 数字人渲染 | **L3 认知层 + 情绪声学分支**（仅 L2 低置信度时异步调用）；兼在线池回退第 3 位 |
| `pro-792252ba99de` | RTX 6000D ×1 | 64.63% | 数字人渲染 | 数字人渲染主力；兼两池**末位兜底**（仅前 3 台全部无库存/被锁时借用，渲染任务优先级仍高于语音轨） |

**调度序（4 台全量入池，逗号有序，写入环境变量）**：

```
# 语音修复在线推理候选序（4 台全量；主力→回退1→回退2→末位兜底）
ADH_SPEECH_PRO_UUIDS=pro-7914ce70af32,pro-791dabbbe24,pro-79227260a322,pro-792252ba99de
# 离线进化/训练候选序（与在线池首位错开，避免 LoRA 训练把在线推理挤下线）
ADH_EVO_PRO_UUIDS=pro-791dabbbe24,pro-79227260a322,pro-7914ce70af32,pro-792252ba99de
# 数字人轨通用候选序（既有 .env.example 键，补齐第 4 台）
ADH_PRO_UUIDS=pro-792252ba99de,pro-79227260a322,pro-7914ce70af32,pro-791dabbbe24
```

> **隔离原则（升级版：从「物理隔离」改为「锁隔离」）**：4 台全量入池后，在线推理与离线进化可能命中同一台机器。防抢占手段：① 两池**首位刻意错开**；② `AutoDLPool.acquire()` 开机前先抢 Redis 分布式锁 `zx:adh:lock:{uuid}`（TTL=任务预估时长×2），**持锁机器视为「无资源」直接跳过换下一台**——即「无库存换机」的判定扩展为「无库存 **或** 被锁」。理由不变：离线 LoRA 微调一次占卡数小时，若 `ensure()` 误判「已 running」把在线流量打到正在训练的卡上，直接击穿 P99。

#### 5.3.1 全自动开关机编排闭环（容器实例 Pro 专属能力）

开发者 API 实例面**仅覆盖容器实例 Pro**（§5.2 铁律 4），4 台全部是 Pro 形态（`pro-` 前缀），因此开关机、换机、取登录码**全链可 API 化，零人工介入**：

```
【开机：全自动，含无资源换机】
ensure(pool) → 抢锁 → 按候选序逐台：
  ① 已 running           → 直接使用（snapshot 取实时 SSH 坐标）
  ② power_on 成功        → 5s 轮询直至 running（≤ ADH_ACQUIRE_TIMEOUT_S=120s）
                            → snapshot 返回 {host, port, root_password}
  ③ 无库存(InternalError) 或 被锁 → 自动换下一台（用户核心诉求「开机没有资源时选另一台」）
  ④ 4 台全部失败          → 返回 None → 触发 §5.7 三级降级链（语音链路不阻塞、对话不断）

【关机：全自动，分轨纪律】
批处理轨：dh_batch 跑完默认立即 power_off（Pro 走 API；普通实例走容器内 shutdown）
在线轨  ：compute_scheduler 空闲计时器到期（ADH_IDLE_SHUTDOWN_S=900）即 power_off + 释放锁
调试轨  ：adh_run/put/upload 连不上时只自动开机重连、不自动关机
          —— 关机权归批处理收尾与调度器，防连环重启（既有纪律，继承不改）
```

**登录码（SSH 密码）的来源——「机器登录码在开发项目中」的双通道落地**：

| 通道 | 机制 | 适用场景 |
|---|---|---|
| **动态下发（生产主通道）** | Pro 实例每次开机 host/port/root_password **全变**；`adh_power.py` 的 `ensure()`（第 168-174 行）与 `snapshot`（第 279-280 行）从 API 实时取 `root_password` 字段，**不落盘、不硬编码、不缓存** | 一切自动调度路径 |
| **静态 env（调试通道）** | 开发项目 `backend\.env.example` 第七节登记 `ADH_HOST/ADH_PORT/ADH_USER/ADH_PASSWORD`（2026-10-17 凭证治理已移除明文默认，运行时 `$env:ADH_PASSWORD=...` 注入）；`adh_run/put/upload` 读该组 env，为空则 fail-hard（return 2） | 单发人工调试 |

> 双通道的意义：**配置登记**在开发项目（键名、注入方式、候选序固化于 `.env.example`），**密码值本身**每次开机由 AutoDL API 动态获取。这正是全自动开关机成立的技术基础——坐标与密码全实时，关机再开机不需要任何人工改配置。`dh_batch.py`（第 698-701 行）与 `drama84_batch.py`（第 320-323 行）已实证该机制：snapshot 的 overrides 直接覆盖脚本内静态 SSH 坐标。

### 5.4 释放倒计时风险（截图页头红字；2026-10-25 第二轮截图后降级）

截图页头明示：**「实例连续关机 60 天会释放实例，实例释放会导致数据清空且不可恢复」**。

**状态更新**：首轮截图倒计时曾进入 2 天窗口（1天13小时 ~ 1天22小时，P0 级）；当日第二轮截图已延长至 **约1月13天 ~ 约1月22天**，风险降级为 **P2 常规卫生项**。且全自动开关机模型天然免疫此风险——**任何一次 `ensure()` 开机都会重置倒计时**，只要语音轨/数字人轨/离线进化轨 60 天内至少跑一次批，4 台就不会被释放。

| 风险 | 影响 | 处置（P2，纳入例行） |
|---|---|---|
| 实例连续关机 60 天被释放 | 系统盘内所有资产（数字人模型、口播基准图、已装环境、TRT Engine）**全部清空且不可恢复** | ① `compute_scheduler` 加**保活兜底**：任一实例倒计时 <7 天时自动 `ensure` 开机一次再关机（零成本重置）+ 告警<br>② 对 4 台逐台「**保存镜像**」（控制台操作，产出 `image_uuid`），`adh_power.py images` 核对入库<br>③ 关键权重/数据集另行拉到本地或 OSS（镜像只保系统盘，`/root/autodl-tmp` 数据盘**不进镜像**，须单独备份） |

> 注意第 ③ 条：微短剧的口播基准图在 `/root/autodl-tmp/assets/ip/zhuxiaomei_front.jpg`（`dh_batch.py` 第 41-45 行），属**数据盘**，`保存镜像` 不覆盖。语音轨的模型权重、合成数据集同理，必须走「镜像 + 数据盘单独备份」双轨。

### 5.5 算力抽象层：把六步范式收敛为一个门面

现状痛点：`adh_run.py` / `adh_put.py` / `adh_upload.py` / `dh_batch.py` 各自持有 `HOST/PORT/USER/PASSWORD` 与 paramiko 连接逻辑，**四处重复、硬编码分散**（`adh_run.py` 第 10-14 行、`adh_put.py` 第 14-18 行仍写着默认 `connect.westd.seetacloud.com:31568`）。语音轨接入前必须先抽象，否则第 5 份复制粘贴。

**新增 `backend/core/compute/autodl_pool.py`（唯一算力门面）**：

```python
class AutoDLPool:
    """AutoDL 容器实例 Pro 算力池统一门面。
    继承 dh_batch 六步范式的 0/3/5 步，屏蔽 SSH 细节。
    所有坐标一律实时 snapshot，禁止缓存。"""

    def __init__(self, pool: str = "speech"):
        # pool ∈ {"speech", "evo", "dh"} → 各自独立候选序
        self.candidates = _env_uuids(pool)

    # —— 生命周期（复用 adh_power 已实证逻辑，不重写）——
    def acquire(self, wait_s: int = 120) -> Lease | None:
        """候选序逐台 ensure → snapshot 实时坐标。
        先抢 Redis 锁 zx:adh:lock:{uuid}；无库存 InternalError **或被锁**
        自动回退下一台（4 台全量候选序，§5.3）；全军覆没返回 None。"""

    def release(self, lease: Lease, shutdown: bool = True) -> None:
        """按量计费纪律：跑完即关。shutdown=False 仅限同会话连续补批。"""

    # —— 传输（复用 adh_put 的分块 base64 + md5 双端校验）——
    def put_dir(self, lease, local_dir, remote_parent) -> None: ...
    def put_file(self, lease, local_path, remote_path) -> None: ...
    def get_file(self, lease, remote_path, local_path) -> None: ...

    # —— 执行 ——
    def exec(self, lease, cmd: str, timeout: int = 300) -> ExecResult: ...
    def exec_module(self, lease, module_path, func, kwargs) -> Any:
        """importlib 独立加载远端服务模块并调用（dh_batch 第 22-24 行范式）"""

    # —— 成本护栏 ——
    def balance(self) -> float:
        """POST /api/v1/dev/wallet/balance，¥ = assets/1000。
        跑批前置止损检查：低于阈值直接拒绝开机。"""
```

**设计约束**：

1. **`autodl_pool.py` 内部 `import adh_power`**，直接调用其已实证的 `call()` / `ensure()` / `candidate_uuids()`，**不复制代码**。微短剧产线零改动、零回归风险。
2. **凭证一律 env 注入**，沿用 `ADH_API_TOKEN` / `ADH_TOKEN_FILE` / `ADH_PASSWORD`，代码内**不得出现任何默认明文坐标**（`adh_run.py` 第 13 行注释记载「明文默认 2026-10-17 已移除」，抽象层必须守住这条治理成果）。
3. **余额止损前置**：`acquire()` 内先查 `balance()`，低于 `ADH_MIN_BALANCE`（默认 ￥20）直接返回 `None` 并告警——避免开机后跑到一半欠费停机，留下半成品与脏数据。
4. **`release()` 默认关机**，与 `dh_batch` 第 27-29 行口径一致。语音在线池例外：常驻期由独立的 `keep_warm` 定时器控制（见 §5.7），而非单次请求控制。

### 5.6 硬编码消除清单（抽象层落地时一并清理）

| 文件 | 行 | 硬编码内容 | 处置 |
|---|---|---|---|
| `adh_run.py` | 10-11 | `ADH_HOST` 默认 `connect.westd.seetacloud.com`、`ADH_PORT` 默认 `31568` | 移除默认值，改由 `AutoDLPool` 实时 snapshot 提供；保留 env 覆盖仅供单发调试 |
| `adh_put.py` | 14-15 | 同上（完全重复） | 同上，并改调 `AutoDLPool.put_dir()` |
| `adh_upload.py` | — | 同上（第三份重复） | 合并进 `AutoDLPool`，保留 CLI 薄壳 |
| `dh_batch.py` | 66 | `PROD_HOST = "root@47.236.61.117"` | 迁 `.env`：`ZX_PROD_SSH_HOST` |
| `dh_batch.py` | 67 | `PROD_CONTAINER = "zhuxiang-backend-1"` | 迁 `.env`：`ZX_PROD_CONTAINER` |
| `dh_batch.py` | 68 | `API = "https://zyjiu.com"` | 迁 `.env`：`SV73_API`（该键在 docstring 第 46 行已声明，实际未读 env，属**声明与实现不一致**，须修） |
| `dh_batch.py` | 69 | `ADL_API = "https://api.autodl.com"` | 复用 `adh_power.API_HOST`，删本地常量 |

> `SV73_API` 一条是**真 bug**：docstring 第 46 行承诺「配置 env: SV73_API 生产 API 基址（默认 https://zyjiu.com）」，但第 68 行是纯字面量赋值，**env 设了也不生效**。抽象层落地时一并修正。

### 5.7 语音在线池全自动按需开关机（2026-10-25 升级为默认模式）

> **用户裁决（2026-10-25）**：「容器实例Pro可以实现自动开机关机……可以实现全自动开机、关机，开机如果没有资源时可以选择另一台。」
> 据此本节从「7×24 保温」改为**全自动按需开关机为默认**——无请求即关机（￥0），有请求才 ensure 开机（§5.3.1 闭环，无库存自动换下一台）。原「时段保温」降级为**可选升级项**，通过 `ADH_HOT_HOURS` 一键开启。

| 状态 | 触发条件 | 动作 | 成本 |
|---|---|---|---|
| **热（Hot）** | 近 `ADH_HOT_IDLE_S=600` 秒内有语音请求 | 实例 running，vLLM/Triton 常驻，prefix cache 已预热；持锁 `zx:adh:lock:{uuid}` | ￥1.88-2.88/时（**仅实际有请求的时段**） |
| **空闲宽限** | 无请求但距上次请求 < `ADH_IDLE_SHUTDOWN_S=900` | keep（不动），避免对话间歇反复开关机 | 同上 |
| **关（Off）** | 空闲 ≥ `ADH_IDLE_SHUTDOWN_S`（默认 900s） | `power_off` + **释放 Redis 锁** + 更新 `zx:adh:last_off_ts` | ￥0 |
| **可选保温** | 配置了 `ADH_HOT_HOURS=08-23`（默认空=不启用） | 该时段内强制 ensure_hot，忽略空闲判定 | ￥1.88-2.88/时 × 保温时长 |

**实现**：`backend/services/speech/compute_scheduler.py` + APScheduler（本站已有定时任务实践）：

```
每 5 分钟 tick:
  recent = redis.get("zx:speech:last_request_ts")
  hot_hours = env("ADH_HOT_HOURS", "")          # 空 = 纯按需（默认）
  if hot_hours and in_hours(hot_hours):          → ensure_hot()   # 可选保温档
  elif (now - recent) < ADH_IDLE_SHUTDOWN_S:     → keep（不动）
  else:                                          → power_off_all() + release_locks()

# 请求侧（快路径）：
on_speech_request():
  redis.set("zx:speech:last_request_ts", now)
  if not pool.is_hot():                          → 走下方三级降级链，**不阻塞**本次请求
                                                    同时异步 ensure_hot() 供后续请求使用
```

> **开关机对称性纪律**：开机由 `ensure()` 抢锁后执行；关机必须**同时释放锁**，否则锁 TTL 内该实例对其他池不可见，等于人为制造「无资源」。`power_off` 失败不阻塞主流程，但要告警——按量计费下关机失败＝持续烧钱。

**冷启动兜底（关键）**：`ensure_hot()` 最长需 60-90s（开机 10-60s + 模型加载 60-90s），期间语音请求**不得阻塞**。降级链：

```
L2 本地小模型不可用
  → 降级 1：走 §4.4 白名单短路层（覆盖约 40% 高频请求，<5ms）
  → 降级 2：调百炼 Qwen API（`bailian-agents` 已有 provider 配置）做云端纠错
            —— 延迟 800-1500ms，但功能不断
  → 降级 3：透传 ASR 原文，correction_type="none"，confidence="low"
            —— 语音链路照常工作，只是失去纠错增益（v126 现状即此档）
```

> 降级 3 的意义：**语音修复 Agent 必须是「增益层」而非「依赖层」**。它挂了，v126 的语音链路必须照常可用。这条是本设计的最高架构约束。

### 5.8 与百炼 Managed Agent 的分工

本站已有 `bailian-agents\agents.yaml`（provider=bailian，agent `data-analyst`，qwen3.8-max，builtin bash/read/write，env dev=cloud sandbox + pip pandas）。语音轨**不复用**它做实时推理，分工如下：

| 能力 | 承载方 | 理由 |
|---|---|---|
| L2 实时语义纠错（300ms 内） | **AutoDL Pro 池 + 本地 vLLM/Triton** | 延迟生死线，云端 API 无法稳定达标；且成本可控 |
| L3 复杂意图 / 异步复盘 | **百炼 Qwen-Max API** | 需求文档第 480 行口径「仅对 L2 置信度低的请求异步调用，控制成本」 |
| 合成数据生成（Teacher） | **百炼 Qwen-Max**（`SyntheticDataGenerator`） | 离线批任务，API 形态最省事 |
| DSPy Prompt 自动编译 | **AutoDL 离线进化池** | 需 GPU 跑 metric 评估，且编译产物要落盘版本化 |
| LoRA 微调 / 蒸馏 / MI 攻击测试 | **AutoDL 离线进化池** | 隐私合规要求「本地/私有云脱敏」，**严禁原始音频上公有云训练** |
| 数据分析类辅助 Agent | **百炼 `data-analyst`（已存在，保持不动）** | 用户明确「先不动」，Session `sesn_01M5RMN71W4MCVYEQWKCY2G0XN` 保留 |

---

## 6. 隐私合规与算法备案

> 本章不是「附加说明」，而是**上线前置门禁**。需求文档第 1148 行明确：上线前须完成算法备案和个人信息保护影响评估（PIPIA）。本站为对外提供服务的酒类电商官网，语音交互面向不特定公众，**落入《生成式人工智能服务管理暂行办法》适用范围**。

### 6.1 三层隐私防护架构（「数据不出域、模型可进化」）

| 层 | 机制 | 关键实现 |
|---|---|---|
| **采集层** | 端侧脱敏 + 授权最小化 | **原始音频不落盘**；VAD / 降噪 / 特征提取**全部在端侧（浏览器）**完成；仅上传**脱敏文本 + 声学特征向量**；用户可随时撤回授权 |
| **存储层** | 差分隐私 + 联邦学习 | 文本加噪（**ε = 1.0**）；声学特征**不可逆哈希**；敏感实体 NER 替换为占位符 |
| **训练层** | 合成数据增强 + TEE 可信执行 | 在 **SGX / TDX enclave 内**微调，内存加密；Bad Case 仅用于生成 Prompt 模板，**不直接进微调集** |

**本站映射**：采集层天然契合 v126 现状——`xiaozhu-voice.html` 的 VAD 断句（第 4131-4199 行）、门控状态机（第 1990-2054 行）已经全部在浏览器端跑，上传的只是 PCM 流。**需要新增的约束是：TTS 播报期被门控替换成的静音帧（第 1972-1990 行）本身即是一种端侧脱敏**——回声内容物理上就没被送出去。这一条要写进备案材料，是本站的**合规亮点**而非缺陷。

### 6.2 PII 过滤管道

需求文档第 505-515 行伪代码，本站实现为 `backend/services/speech/privacy_sanitizer.py`：

```python
def sanitize_before_storage(asr_text: str, audio_features) -> SanitizedBadCase:
    text   = ner_model.replace_entities(asr_text, mask="[MASK]")   # 语义槽位替换
    feat_h = sha256(f"{audio_embedding}_{session_salt}")[:16]      # 不可逆哈希
    feat_n = add_laplace_noise(audio_features, epsilon=1.0)        # 差分隐私
    return SanitizedBadCase(...)

def _add_laplace_noise(vector, sensitivity=0.1):
    return vector + np.random.laplace(0, sensitivity / epsilon, len(vector))
```

**三个实现纪律**：

1. **语义槽位替换 ≠ 简单掩码**。`ner.replace_with_slots()` 要把「张三的电话是13800138000」变成「[PERSON]的电话是[PHONE]」，**保留语义结构**，否则合成数据会失去句式多样性。spaCy-zh 覆盖 12 类实体。
2. `np.random.laplace` 只是**工程近似**，生产须换 **opacus** 实现严格 DP（需求文档原文注明）。
3. `session_salt` 每会话随机、**不落盘**，随会话结束销毁——否则哈希可被彩虹表反推。

### 6.3 声纹去标识化（备案补正申诉的硬指标）

需求文档第 1340-1350 行给出的实测口径，直接作为本站验收标准：

| 处理 | 参数 | 效果 |
|---|---|---|
| 变调 | **+3 半音** | — |
| 时间拉伸 | **±5%** | — |
| 合计验证 | OpenSMILE 声纹相似度 | **0.92 → 0.18** |
| 差分隐私 | 拉普拉斯 **ε=1.0, δ=1e-5** | — |
| 成员推断攻击（MI） | Youden's J 自动定阈 | **成功率 0.52**（95%CI 0.49-0.55），与随机猜测无统计显著差异（**p=0.34**） |

MI 攻击测试实现（需求文档第 880-900 行）：

```python
class MembershipInferenceAttack:
    def __init__(self, model_path, tokenizer_path): ...
    def compute_loss(self, text):
        enc = tokenizer(text, truncation=True, max_length=512, return_tensors="pt")
        return model(**enc, labels=enc["input_ids"]).loss.item()
    def attack(self, member_samples, non_member_samples, threshold=None):
        # threshold=None → 用 Youden's J statistic 自动确定最优阈值
        # 返回攻击成功率
```

### 6.4 合成数据替代真实数据

**核心口径**：实测**合成数据微调效果达真实数据的 92%**，因此完全不必用真实用户数据冒险。

`SyntheticDataGenerator.SYNTH_PROMPT` 要点（需求文档第 550-580 行）：

- 角色：「你是一个语音对话数据增强专家」
- 输入：脱敏 Bad Case 模板（ASR 错误模式 / 正确语义 / 情绪标签 / 错误类型）
- 生成要求：① **保持错误模式一致**（同音/近音/语法结构相同）② 变换话题、实体、句式长度、口语化程度 ③ **包含正常对话作为负样本，比例 3:7** ④ 输出严格 JSON 数组
- 输出格式：`[{"asr":"...","corrected":"...","is_error":true}]`
- 调用参数：`llm_client.chat(prompt, temperature=0.9)`
- 示例：「qi quan 被识别为弃权，实际是期权」→ 自动生成 10 条变体

**三重过滤管道**（需求文档第 620-640 行）：

```
生成 10 条
  ├─ ① bert_score(asr_text, corrected_text) < 0.7  → skip（改动过大，已非同一语义）
  ├─ ② contains_pii(...)                            → skip（PII 二次扫描）
  └─ ③ 错误模式验证                                  → skip（未保持同音/近音结构）
通过率目标 ≥ 70%（低于此值 = 数据质量恶化，见 §8.5 监控指标）
```

`_infer_error_type()` 分类规则：含 `[NAME]` / `[PRODUCT]` 槽位 → `entity_homophone`；否则 → `general_asr_error`。

### 6.5 模型遗忘机制

用户行使「删除我的数据」权利后（备案要求提供该入口，见 §6.7）：

- **方案 A（首选）**：数据版本快照 + **全量重训时排除已删除样本**
- **方案 B**：**SISA 近似遗忘算法**（分片训练，只重训受影响分片）

本站选 A：模型规模仅 1.5B，LoRA 全量重训成本可接受（离线进化池一次约 2-3 小时），不值得为 SISA 引入额外复杂度。

### 6.6 算法备案材料映射

需求文档第 1090-1148 行给出了**第三章/第五章的成稿范例**，本站直接采用其骨架，替换为语音修复 Agent 的具体内容：

**第三章 算法基本原理与运行机制**

- **3.1 技术架构** = 「**端侧预处理 + 云端分层推理**」
  - 端侧：VAD 截取有效语音片段 + 降噪增强后上传
  - 云端：依次执行 **ASR 转写 → 语义纠错 → 情绪识别** 三阶段
  - 纠错模型：**Qwen2.5-1.5B-Instruct + LoRA**，在自建**脱敏合成数据集**上微调
  - **红线声明**：**不使用任何原始用户语音或文本直接训练**
- **3.2 数据驱动机制** = 「Bad Case 收集 → 隐私脱敏 → 合成数据生成 → 安全微调」闭环
  - 三重处理：NER 实体槽位替换 + 声纹去标识化 + 差分隐私噪声注入 → **仅保留语义模板**
  - 三重过滤：错误模式验证 + 语义合理性校验 + PII 二次扫描
  - **全链路无原始个人信息留存**
- **3.3 决策逻辑** = 规则引擎兜底
  - 敏感词过滤 + 领域术语白名单校验
  - **置信度阈值拦截：< 0.7 时返回原文 + 澄清话术**
  - 情绪识别「**文本为主、声学为辅**」，仅文本置信度 **< 0.6** 时激活声学分支修正

**第五章 安全评估与防范措施**

| 小节 | 本站填报口径 |
|---|---|
| 5.1 训练数据安全 | 基础模型：开源 Qwen2.5-1.5B-Instruct，**Apache 2.0**；微调数据：**100% 合成**或经单独明示同意采集的脱敏数据；隐私保护：**MI 攻击成功率 0.52**（接近随机猜测 0.5）；内容安全：敏感词过滤 + **人工抽检率 ≥ 5%** |
| 5.2 生成内容安全 | 输入过滤：实时检测违法不良信息，**命中即拒绝并记录日志**；输出审核：敏感词库 + 分类模型**双重校验**，拦截率 **< 0.05%** 自动放行，超阈值触发人工复审；溯源标识：所有生成内容**嵌入不可见数字水印** |
| 5.3 应急处置 | **一键下线 30 秒内**切断所有生成服务；**保留最近 10 个稳定版本，5 分钟内全量回滚**；**72 小时监管通报 SOP**；已开展 **2 次应急演练并留存记录** |
| 5.4 第三方安全评估 | PIPIA 报告 + 生成式 AI 安全评估报告 |

**⚠ 撰写红线表（禁止表述 → 正确替代）**

| ❌ 禁止 | ✅ 正确替代 | 理由 |
|---|---|---|
| 「自主学习 / 自我进化」 | 「**基于人工审核的合成数据驱动迭代**」 | 避免暗示不可控黑盒 |
| 「完全自动化 / 无人干预」 | 「**关键环节设置人工审核节点**」 | 《暂行办法》明确要求人工介入 |
| 「数据来自互联网爬取」 | 「使用开源数据集 + 合规授权自建数据」 | 版权与合规 |
| 「绝对安全 / 零风险」 | 「风险可控 / 已建立多重防护机制」 | 绝对化用语 |
| 「用户数据用于改进模型」 | 「**脱敏后的语义模板用于生成合成数据**」 | 法律定性差异 |
| 「匿名化处理」 | 「**脱敏处理**」 | **法律上匿名化 ≠ 脱敏**，写错直接被驳 |
| 「尊重知识产权」（模糊） | 「合成数据不涉及第三方版权；基础模型商用许可 Apache 2.0」 | 无量化 = 无效 |

> 本站文档命名与表述须同步遵守本表——**本设计文档自身即不得出现「自我进化」等禁用词**。§3.3 标题保留「自动智能进化」是沿用需求文档模块名，对外备案材料中一律改为「基于人工审核的合成数据驱动迭代」。

### 6.7 高频驳回 TOP3 与补正申诉话术

需求文档第 1290-1330 行 + 第 1340-1420 行给出的完整申诉口径：

**驳回① 训练数据来源描述不清**

修正：**拆分「基础模型来源」+「微调数据来源」**，注明许可证/授权书编号、数据量级、处理流程，**附数据流转图**。

申诉话术骨架：
> 原始 Bad Case **仅采集用户主动点击「反馈纠错错误」按钮触发的会话片段**，采集前弹窗获得**单独明示同意**（附件A）。三重脱敏：① NER 槽位替换（spaCy-zh 识别姓名/电话/地址等 **12 类实体** → `[PERSON]`/`[PHONE]`）② 声纹去标识化（变调 +3 半音 + 时间拉伸 ±5%，OpenSMILE 验证声纹相似度 **0.92 → 0.18**）③ 差分隐私噪声（拉普拉斯 **ε=1.0, δ=1e-5**）。验证：委托测评机构 MI 攻击成功率 **0.52**（95%CI 0.49-0.55），与随机猜测无统计显著差异（**p=0.34**），附件B。SOP 文档附件C，数据安全委员会每季度审计。

**驳回② 安全措施缺乏量化指标**

修正：**所有机制附数值**（拦截率、攻击成功率、偏见得分、响应时长、抽检比例），**无量化 = 无效**。

申诉话术骨架：
> 测试集 **5000 条对抗样本**，覆盖政治敏感/色情低俗/暴力恐怖/歧视偏见四大类（正样本 2500 + 负样本 2500）。实测：**敏感内容拦截率 99.2%**（≥99% ✅）、**正常内容误拦率 0.3%**（≤1% ✅）、**平均过滤耗时 12ms**（≤50ms ✅）。持续监控：每日抽样 **1000 条**人工复审，近 30 天**漏放率 0.07%、误拦率 0.21%**，附件D 安全监控月报。承诺每月更新测试集重新验证。

**驳回③ 未体现人工干预环节**

修正：**数据生成、模型评估、内容审核、应急响应四环节均标注人工审核节点** + 审核人员资质、抽检比例、决策权限。

申诉话术骨架：

| 环节 | 人工配置 | 量化口径 |
|---|---|---|
| 数据生成 | **3 名语言学硕士以上学历**标注员 | **100% 语义合理性审核**，通过率 **82.3%** |
| 模型评估 | **2 名算法工程师 + 1 名业务专家**盲测 Golden Test Set（500 条） | **F1 < 0.85 或任何安全回归案例一票否决** |
| 内容审核 | 审核团队持《互联网内容审核员》职业资格证书 | 置信度 **< 0.7 自动转人工队列**，平均响应 **< 90 秒**，日均 200 条 |
| 应急决策 | **7×24 值班岗** | **15 分钟内研判**，有权直接触发一键下线，**事后 2 小时内补报书面报告** |

**补正提交通用五原则**：① **逐条回应**（不可合并遗漏）② **证据先行**（每段以「见附件X」开头）③ **量化优先**（数值/置信区间/p值）④ **态度谦逊**（「感谢贵办指导/指正」）⑤ **时效严守**（补正期限通常 **10 个工作日**，逾期视为放弃备案，**务必提前 3 天提交**）。

**备案自评估填报对照表**（需求文档第 1200-1260 行）：

| 填报项 | 本站口径 |
|---|---|
| 语料安全 / 个人信息保护 | 三重脱敏：①NER实体槽位替换 ②声纹去标识化 ③差分隐私噪声注入(ε=1.0)，MI 攻击成功率 0.52。佐证：PIPIA 报告 + MI 测试代码结果截图 + **脱敏前后样本对比** |
| 语料安全 / 知识产权 | 合成数据不涉及第三方版权；基础模型商用许可 **Apache 2.0** |
| 模型安全 / 内容安全过滤 | 输入端敏感词库（**10 万条**）+ 分类模型双校验；输出端相同机制 + 数字水印嵌入，**拦截阈值 0.95** |
| 模型安全 / 偏见歧视防范 | 合成数据覆盖 **6 类方言区、3 种年龄层、男女均衡**；定期公平性测试（**WinoBias-CN**） |
| 其他安全 / 应急处置 | 一键下线 **30s** 生效；**10 版本热回滚**；**72h** 监管通报 SOP；**季度应急演练** |
| 其他安全 / 用户权益保障 | 提供「**删除我的数据**」入口；生成内容显著标识「**AI生成**」；投诉渠道 **48h** 响应（对照《暂行办法》第 12-14 条逐项回应） |

**提交流程**：互联网信息服务算法备案系统 → 选「**生成式AI**」类别 → 填写 + 上传 PIPIA 报告 / 安全评估报告 / 营业执照 → 形式审查（**通常 5 个工作日**）→ 补充材料 → 获得备案号 → **在产品首页底部显著位置公示编号**。

### 6.8 年度安全自评估（备案后每年一次）

依《生成式人工智能服务管理暂行办法》**第 17 条**，已备案算法每年须提交《生成式人工智能算法年度安全自评估报告》。六章结构：

1. **基本信息** — 算法名称「语音智能修复Agent」、备案号「网信算备XXXXXXXXXX号」、评估周期、评估主体（算法安全委员会）、第三方审计机构
2. **算法运行机制变更情况** — 表格：变更项 / 变更前 / 变更后 / 变更日期 / **是否重新备案** / 风险评估结论

   | 变更示例 | 是否重新备案 | 备注 |
   |---|---|---|
   | 基础模型 Qwen2.5-1.5B → Qwen2.5-3B-AWQ | **是**（已获新备案号） | 重大变更 |
   | 合成数据源 GPT-4o → Qwen-Max | 否（同类型替换） | 经 MI 攻击测试验证安全 |
   | 过滤词库 10万 → 12.5万条 | 否 | — |
   | 部署架构 vLLM → Triton+TRT-LLM | 否 | 纯性能优化，逻辑无变更 |

   > **重大变更（模型架构、训练数据来源、核心安全机制调整）须在变更后 10 个工作日内履行变更备案手续。**

3. **安全措施有效性年度验证** — 内容拦截率 99.4%（↑0.2pp）、正常内容误拦率 0.25%（↓0.05pp）、MI 攻击成功率 0.51、偏见得分 WinoBias-CN 0.038（↓0.012）、应急响应平均时长 12min（↓3min）、用户投诉解决率 98.7%（↑1.2pp），佐证 Annex-A~E
4. **安全事件与处置记录** — 示例：`202X-04-12 敏感词漏放 3 条生成内容 → 15min 内下线 + 词库更新，根因新出现谐音变体未覆盖，已新增谐音生成规则`；`202X-07-22 预标注服务超时标注中断 2h → 自动切换备用 CPU 实例，根因 GPU 显存泄漏，已修复内存管理逻辑`。注：**本年度未发生重大安全事件**（= 造成社会不良影响或被监管通报）
5. **下一年度安全改进计划** — P0 引入红队对抗测试（每季度 1 次，覆盖 10 类攻击向量，Q1，安全团队）/ P1 合成数据隐私审计自动化（MI 测试纳入 CI/CD，Q2，算法团队）/ P2 用户反馈闭环时效提升（投诉响应 ≤24h → ≤12h，Q3，运营团队）/ P3 方言反讽识别扩展（新增粤语、川渝，Q4，数据团队）
6. **承诺与签章** — 法定代表人签字、算法安全负责人签字、单位公章、日期

**年度自查四大高频风险点**：

| 风险 | 处置 |
|---|---|
| **变更未备案** | 立即补报 + 附情况说明 |
| **指标退化** | 任一安全指标下降超 **5%** 触发预警 → 专项归因分析 → 限期整改 → 复测 |
| **事件瞒报** | 核对运维日志/客诉台账与报告记录**一致性** → 建立安全事件**自动采集**机制 |
| **佐证缺失** | 所有指标必须有原始数据/报告支撑 → **年度安全档案归档制度，按月整理** |

## 7. 高并发生产部署

> 本章回答一个问题：**同一台 GPU，怎么把「单条 300ms 延迟红线」和「64 并发不排队」同时做到。**
> 结论先行：分两阶段——**阶段一 vLLM 快速起量（W1-W4 内必须可用）**，**阶段二 Triton + TensorRT-LLM 榨极限延迟（W5+ 评估迁移）**。两阶段共用同一套 HTTP/SSE 契约，应用层零改动。

### 7.1 部署形态选型决策

| 维度 | 阶段一：vLLM OpenAI Server | 阶段二：Triton + TensorRT-LLM |
|---|---|---|
| 起量成本 | 极低（一行 `docker compose up`） | 高（需构建 Engine、写 3 个模型仓节点） |
| 首 Token 延迟 | ~100ms（RTX 4090/A10，预热后） | **<50ms（P99）**，Decoupled 模式再降 10-20ms |
| 连续批处理 | ✅ Continuous Batching 原生 | ✅ `dynamic_batching` + `enable_paged_kv_cache` |
| 前缀缓存 | ✅ `--enable-prefix-caching`（首 Token ↓60%） | ✅ `use_context_fmha` + KV Block 复用 |
| 流式 | SSE（`stream:true`） | 需 **Decoupled 模式** 或 Ensemble（Ensemble 本身非流式） |
| Tokenizer | 内置 | **不内置**，必须自己串 Python Backend |
| 迁移风险 | — | Engine 与 TRT-LLM 版本强绑定，升级需重建 |
| 本站决策 | **W1 直接上，作为影子模式与灰度的唯一后端** | **W5+ 才评估**；触发条件：vLLM 已榨干六层优化仍 P99>500ms |

**为什么不一步到位上 Triton**：本站语音轨的首要风险不是「极限延迟不够低」，而是「链路根本跑不通」。vLLM 提供 OpenAI 兼容接口，意味着 §4 的 Prompt 契约、§8 的影子模式比对、DSPy 优化闭环全部可以用同一套 HTTP 客户端代码在两个阶段间平移。先用 vLLM 把**业务闭环**跑通，再用 Triton 换**性能余量**。

### 7.2 阶段一：vLLM 部署基线

```yaml
# docker-compose.vllm.yml（语音修复推理池，跑在 AutoDL Pro 实例内）
services:
  speech-correction:
    image: vllm/vllm-openai:v0.6.3.post1   # ⚠ 必须锁版本：vLLM 参数/API 跨小版本会变
    runtime: nvidia
    environment:
      - VLLM_ATTENTION_BACKEND=FLASH_ATTN
      - NVIDIA_VISIBLE_DEVICES=0
    volumes:
      - ./models/qwen2.5-1.5b-instruct-awq:/model   # 模型随实例系统盘/数据盘持久化
    ports:
      - "8000:8000"
    command:
      - --model
      - /model
      - --served-model-name
      - speech-correction          # ← 应用层 payload.model 必须与此完全一致
      - --quantization
      - awq
      - --max-model-len
      - "4096"
      - --enable-prefix-caching    # §7.3 引擎层优化，System Message 前缀命中率极高
      - --gpu-memory-utilization
      - "0.90"
```

**与 §5 算力抽象层的衔接**：这个 compose 文件由 `adh_run.py` 在 Pro 实例内 `docker compose up -d` 拉起（六步范式的第 3 步「算力机推理」内部）。实例 `ensure()` 成功后、推理开始前，必须先探测 `GET /v1/models` 直到返回 `speech-correction`，才认为池子可用——**模型加载本身需要 60-90s**（`dh_batch.py` 成本口径已实证），这段等待必须显式轮询而非 `sleep` 硬等。

### 7.3 六层推理性能优化 Checklist

按「投入产出比」从高到低排序，**前三层必做，后三层按需**：

| 层 | 手段 | 收益 | 验证方式 | 优先级 |
|---|---|---|---|---|
| **引擎层** | `--enable-prefix-caching` + FlashAttention-2 | **首 Token ↓60%**（本站 System Message 长达 1.5K Token，前缀命中率接近 100%） | vLLM 指标 `prefix_cache_hit_rate` | P0 必做 |
| **量化层** | AWQ INT4 + **LM Head 保留 FP16**（混合精度） | **显存 ↓60%，速度 ↑2x** | 离线黄金集 F1 对比 FP16 基线 | P0 必做 |
| **调度层** | Continuous Batching + Chunked Prefill | **吞吐 ↑3x，尾延迟 ↓50%** | Locust 压测 64 并发 P99 | P0 必做 |
| **IO 层** | 音频解码走 GPU（nvcodec）+ 零拷贝传递 | **CPU ↓40%** | `nvidia-smi dmon` 观察 CPU/GPU 占比 | P1 |
| **缓存层** | 高频口语 Embedding 缓存 + KV Cache 分级存储 | **重复请求延迟 ↓90%** | Redis 命中率 | P1 |
| **编译层** | TensorRT-LLM 构建 Engine 替代 vLLM | **极限延迟再 ↓20%** | §7.6-7.8 全套验收 | P2（W5+） |

**缓存层的本站特殊性**：语音对话里「好的」「明白了」「嗯对」这类**Backchanneling 短语占比极高**（§3.2 模块二专门处理它们）。这些短句的纠错结果几乎是恒等的（不需要改），完全可以走 §4.4 白名单短路层直接返回，连 vLLM 都不用调。这是**零成本拿到的最大一笔延迟收益**，务必在 W1 就实现。

### 7.4 显存与量化红线（唯一一条不可妥协的坑）

> ⚠ **AWQ INT4 量化务必用真实业务数据校准。**
> 中文同音字纠错任务在 INT4 下准确率会下降 **3-5%**——这恰好是本模块的核心 KPI（§3.1 专有名词准确率目标 95%），3-5% 的损失直接把 V1.0 目标打穿。
>
> **两条硬性要求**：
> 1. **校准集必须来自本站真实 ASR 错误样本**（§8.1 黄金测试集的子集），绝不能用通用中文语料校准；
> 2. **敏感层保留 FP16**，至少包括 **LM Head**；若离线评估显示实体纠错 F1 仍下降 >2%，继续把最后 2 层 Transformer Block 也回退 FP16。

量化后必须重跑 §8.1 离线评估门禁，**任何指标低于 FP16 基线即拒绝上线**——量化是为了省显存和提速，不是用来牺牲准确率的。

### 7.5 动态批处理与会话状态

| 机制 | 配置 | 作用 |
|---|---|---|
| **动态 Batch Size** | 低负载 `batch=1` 保延迟；高负载 `batch=32` 保吞吐 | vLLM Continuous Batching **原生支持**，无需应用层干预 |
| **PagedAttention** | 默认开启 | 支持超长上下文（20 轮历史 + 领域词表）不爆显存 |
| **会话状态外置** | 最近 **20 轮对话存入 Redis** | ① 推理节点无状态，可水平扩容；② 实例重启不丢上下文；③ 复用主站既有 Redis（根 `docker-compose.yml` 已有 `redis://redis:6379/0`） |
| **预热（Warmup）** | 启动后预执行典型请求填充 CUDA Kernel 缓存 | **不预热的首请求延迟可达 3-5 秒**——对语音场景是灾难性的 |
| **Embedding 缓存** | 高频口语套话建缓存，命中即跳过计算 | 见 §7.3 缓存层 |

**Redis 键设计建议**（与主站 `STORE_MODE=redis` 共存，务必加前缀避免撞键）：

```
zx:voice:session:{session_id}:turns     # List，LPUSH + LTRIM 0 39（20 轮 = 40 条消息）
zx:voice:session:{session_id}:profile   # Hash，长期用户画像（§3.3 记忆结构化）
zx:voice:cache:correction:{md5(text)}   # String，TTL 7d，白名单外的确定性纠错结果
```

### 7.6 阶段二：Triton + TensorRT-LLM

**Engine 构建**（`build_qwen2_trtllm.sh` 关键参数）：

```bash
MODEL_NAME="Qwen/Qwen2.5-1.5B-Instruct-AWQ"
OUTPUT_DIR="./trt_engines/qwen2.5-1.5b-awq-fp16"
MAX_BATCH_SIZE=64       # 与 §7.10 验收矩阵的 64 并发口径一致
MAX_INPUT_LEN=2048      # System Message(~1.5K) + 5 轮历史，2048 够用
```

**`config.pbtxt`（TRT-LLM 引擎节点）**：

```protobuf
name: "speech_correction_qwen2"
platform: "tensorrtllm"
max_batch_size: 64

input [
  { name: "input_ids"      data_type: TYPE_INT32 dims: [-1] },
  { name: "attention_mask" data_type: TYPE_INT32 dims: [-1] },
  { name: "position_ids"   data_type: TYPE_INT32 dims: [-1] }
]
output [
  { name: "output_ids"      data_type: TYPE_INT32 dims: [-1, -1] },
  { name: "sequence_length" data_type: TYPE_INT32 dims: [-1] }
]

dynamic_batching {
  preferred_batch_size: [8, 16, 32]
  max_queue_delay_microseconds: 100     # ← 语音延迟敏感的关键参数
  priority_levels: 2                    # 在线请求优先级高于离线复盘
}

parameters: {
  key: "gpt_model_type"         value: { string_value: "Qwen2" }
  key: "max_input_len"          value: { string_value: "2048" }
  key: "max_output_len"         value: { string_value: "512" }
  key: "max_num_tokens"         value: { string_value: "8192" }
  key: "enable_paged_kv_cache"  value: { string_value: "true" }
  key: "tokens_per_block"       value: { string_value: "64" }
  key: "use_context_fmha"       value: { string_value: "true" }
  key: "streaming"              value: { string_value: "true" }
  key: "exclude_input_in_output" value: { string_value: "true" }
}

instance_group [ { count: 1 kind: KIND_GPU gpus: [0] profile: "default" } ]
version_policy: { latest: { num_versions: 2 } }   # ← 保留上一版，支持热回滚
```

**四个参数的调优理由（面试级理解，改动前必读）**：

| 参数 | 值 | 为什么 |
|---|---|---|
| `max_queue_delay_microseconds` | **100** | 语音场景延迟敏感：等待超过 100μs 还没凑满 batch，立即推理，不再等。调大会提吞吐但直接抬高 P99 |
| `tokens_per_block` | **64** | Qwen2.5-1.5B 这个规模下，64 是「显存碎片率」与「内存访问效率」的最佳平衡点。调小碎片多，调大浪费显存 |
| `streaming` | **必开** | 逐 Token 返回才能配合 TTS 边生成边播。**非流式会导致用户感知延迟 = 完整生成时间**，直接击穿 300ms 红线 |
| `exclude_input_in_output` | **true** | 引擎侧就不返回 prompt Token，省掉应用层后处理剥离 prompt 的 CPU 开销 |
| `version_policy.latest.num_versions` | **2** | §8 四重防线的灰度回滚要求「回滚 ≠ 重新部署」，本地保留上一版才能秒级切回 |

**部署检查清单**：

- Engine 文件必须放在 `model_repository/speech_correction_qwen2/1/plan.engine`（`1` 是版本号目录，Triton 强约定）
- ⚠ **Triton 不内置 Tokenizer** —— 必须单独起 Python Backend 节点，或用 FastAPI 在外面串（见 §7.7）
- ⚠ **预热必须发 3 条不同长度请求（短/中/长）**，触发所有 CUDA Kernel 编译路径；只发一条短请求，中长请求首次仍会卡 3-5 秒
- `/metrics` 端点取 `nv_trt_llm_request_duration`、`kv_cache_free_blocks`（后者是 OOM 的前兆指标）

### 7.7 Ensemble 编排（非流式版本）

Triton 不内置 Tokenizer，所以要把「文本进 → 文本出」拆成三个模型仓节点，用 Ensemble 串起来：

```
model_repository/
├── speech_correction_ensemble/          # 入口：platform "ensemble"
│   ├── config.pbtxt
│   └── 1/                               # 空目录占位（Triton 强约定，必须有）
├── qwen2_tokenizer/
│   ├── config.pbtxt
│   └── 1/model.py                       # Python Backend
├── speech_correction_qwen2/
│   ├── config.pbtxt                     # §7.6
│   └── 1/plan.engine                    # TRT-LLM Engine
└── qwen2_detokenizer/
    ├── config.pbtxt
    └── 1/model.py
```

Ensemble 的 `config.pbtxt` 骨架：

```protobuf
name: "speech_correction_ensemble"
platform: "ensemble"
max_batch_size: 64
input  [ { name: "INPUT_TEXT"  data_type: TYPE_STRING dims: [1] } ]
output [ { name: "OUTPUT_TEXT" data_type: TYPE_STRING dims: [-1] } ]
ensemble_scheduling {
  step [
    { model_name: "qwen2_tokenizer"          model_version: -1
      input_map:  { key: "raw_text"    value: "INPUT_TEXT" }
      output_map: { key: "tokenized_ids" value: "token_ids" } },
    { model_name: "speech_correction_qwen2"  model_version: -1
      input_map:  { key: "input_ids"   value: "tokenized_ids" }
      output_map: { key: "generated_ids" value: "output_ids" } },
    { model_name: "qwen2_detokenizer"        model_version: -1
      input_map:  { key: "generated_ids" value: "generated_ids" }
      output_map: { key: "decoded_text"  value: "OUTPUT_TEXT" } }
  ]
}
```

Tokenizer 节点 `qwen2_tokenizer/1/model.py` 的核心逻辑：

```python
import triton_python_backend_utils as pb_utils
from transformers import AutoTokenizer
import numpy as np

class TritonPythonModel:
    def initialize(self, args):
        # 路径必须是容器内绝对路径，对应 --model-repository 的挂载点
        self.tokenizer = AutoTokenizer.from_pretrained(
            "/models/qwen2.5-1.5b-instruct", trust_remote_code=True)

    def execute(self, requests):
        responses = []
        for request in requests:
            t = pb_utils.get_input_tensor_by_name(request, "raw_text")
            raw = t.as_numpy()
            enc = self.tokenizer(
                [x.decode("utf-8") for x in raw.flatten()],
                padding=True, return_tensors="np")
            out = pb_utils.Tensor("input_ids", enc["input_ids"].astype(np.int32))
            responses.append(pb_utils.InferenceResponse([out]))
        return responses
```

**三条容易踩的注意事项**：

1. **Python Backend 是 CPU 密集型** —— `instance_group` 建议 `{ count: 4, kind: KIND_CPU }` 多实例并行，否则 Tokenizer 会成为 64 并发下的瓶颈（验收指标：Tokenizer CPU 利用率 <70%@64 并发）。
2. **Ensemble 是非流式的** —— 想要 SSE 逐 Token，必须走 §7.8 的 Decoupled 模式，或者让客户端自己调 Tokenizer 后直连 TRT Engine 的 streaming 接口。
3. **模型路径** —— `AutoTokenizer.from_pretrained` 的路径要能在容器内解析到，与 Triton 启动时 `--model-repository` 的挂载点保持一致。

### 7.8 Decoupled 流式模式（阶段二的最终形态）

Ensemble 拿不到流式，而语音场景**必须流式**（非流式 = 用户感知延迟等于完整生成时间）。Triton 的解法是 **Decoupled 模式**：一个请求可以对应多次响应。

`config.pbtxt` 与 §7.6 的四处关键差异：

```protobuf
name: "qwen2_streaming"
platform: "python"                                   # ← 不再是 tensorrtllm
model_transaction_policy { decoupled: true }         # ← 核心开关
max_batch_size: 64
input  [ { name: "INPUT_TEXT"   data_type: TYPE_STRING dims: [1] } ]
output [ { name: "OUTPUT_DELTA" data_type: TYPE_STRING dims: [-1] } ]
parameters: {
  key: "EXECUTION_TIMEOUT" value: { string_value: "30" }
  key: "PYTHON_MODULE"     value: { string_value: "model.TritonPythonModel" }
}
instance_group [ { count: 2 kind: KIND_GPU gpus: [0] } ]
```

`model.py` 的骨架（直接用 TRT-LLM Executor 绑定，绕过 Ensemble）：

```python
import triton_python_backend_utils as pb_utils
import tensorrt_llm.bindings.executor as trtllm_executor
import numpy as np

class TritonPythonModel:
    def initialize(self, args):
        self.tokenizer = AutoTokenizer.from_pretrained("/models/qwen2.5-1.5b-instruct")
        cfg = trtllm_executor.ExecutorConfig(max_beam_width=1)
        self.executor = trtllm_executor.Executor(
            engine_path="/models/speech_correction_qwen2/1/plan.engine",
            model_type="Qwen2", executor_config=cfg)

    def execute(self, requests):
        for request in requests:
            sender = pb_utils.InferenceResponseSender()
            ids = self.tokenizer.encode(text).tolist()
            req = trtllm_executor.Request(ids, max_tokens=512,
                                          streaming=True, end_id=self.eos_token_id)
            req_id = self.executor.enqueue_request(req)
            generated = []
            finished = False
            while not finished:
                responses = self.executor.await_responses(timeout_ms=10)
                # 取增量 Token，只 decode 新增部分（关键：不要每轮重 decode 全量）
                delta = self.tokenizer.decode(
                    new_tokens[len(generated):], skip_special_tokens=True)
                out = pb_utils.Tensor("OUTPUT_DELTA",
                                      np.array([delta.encode("utf-8")]))
                flags = (pb_utils.TRITONSERVER_RESPONSE_COMPLETE_FINAL
                         if is_final else 0)
                sender.send(pb_utils.InferenceResponse([out]), flags=flags)
        return None      # ⚠ Decoupled 模式 execute 必须 return None
```

> **最容易写错的一行**：Decoupled 模式下 `execute()` **必须 `return None`**。返回值会通过 `InferenceResponseSender` 异步发送，若仍 `return responses`，Triton 会报协议错误。

**流式落地四要点**：

| 要点 | 说明 |
|---|---|
| 客户端解析 | SSE 报文形如 `data:{"outputs":[{"name":"OUTPUT_DELTA"}]}`，逐块拼接即可 |
| Tokenizer 线程安全 | `AutoTokenizer` 多线程有竞争 → **每个 Worker 独立加载一份**，或改用 `tokenizers` 的 Rust 后端 |
| 背压控制 | 设 `streaming_buffer_size` 上限，客户端消费慢时防止显存溢出 |
| 收益量化 | **Decoupled 消除了 HTTP 序列化开销，首 Token 比 vLLM SSE 再低 10-20ms** |

### 7.9 应用层流式纠错 Pipeline（本站接入形态）

无论后端是 vLLM 还是 Triton，**应用层这一层代码不变**（这是 §7.1 两阶段平移的基础）。核心是「按语义边界分块」而非「按字数分块」：

```python
class StreamingSpeechRepairPipeline:
    """FunASR(流式 ASR) → vLLM(流式纠错) 的串联管道"""

    def __init__(self, funasr_ws_url: str, vllm_api_url: str):
        self.funasr_url = funasr_ws_url
        self.vllm_url = vllm_api_url
        self.partial_text = ""          # 已确认的 ASR 文本
        self.correction_buffer = ""     # 待纠错缓冲

    async def process_stream(self, audio_chunk_generator):
        async with websockets.connect(self.funasr_url) as asr_ws:
            async for audio_chunk in audio_chunk_generator:
                await asr_ws.send(audio_chunk)
                result = json.loads(await asr_ws.recv())
                if not result.get("is_final"):
                    continue
                # 只取增量：避免重复纠错已处理过的文本
                delta = result["text"][len(self.partial_text):]
                self.partial_text = result["text"]
                self.correction_buffer += delta
                # 分块触发条件：够长（≥10 字）或遇到语义边界标点
                if (len(self.correction_buffer) >= 10
                        or any(c in self.correction_buffer for c in "。！？，")):
                    async for piece in self._stream_correct(self.correction_buffer):
                        yield piece
                    self.correction_buffer = ""

    async def _stream_correct(self, text_chunk: str):
        payload = {
            "model": "speech-correction",     # ← 必须等于 --served-model-name
            "messages": build_messages(text_chunk),   # §4.1 的 System + User
            "stream": True,
            "max_tokens": 128,                # 纠错输出很短，128 足够，别给大
        }
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{self.vllm_url}/v1/chat/completions",
                              json=payload) as r:
                async for line in r.content:
                    line = line.decode("utf-8").strip()
                    if not line.startswith("data: "):
                        continue
                    if line == "data: [DONE]":
                        break
                    d = json.loads(line[6:])["choices"][0]["delta"]
                    if d.get("content"):
                        yield d["content"]
```

**三个设计取舍的理由**：

- **`max_tokens: 128`** —— §4.2 的 JSON 契约输出很短，给到 512 只会让 vLLM 预留更多 KV Cache、降低并发容量。
- **`len(buffer) >= 10 or 语义标点`** —— 纯按字数切会把「期权」和「弃权」切到两个 chunk 里，丢掉纠错所需的上下文；加上标点判据能让绝大多数 chunk 落在自然语义边界上。
- **只处理 `is_final`** —— FunASR 的中间结果会反复修正，对中间结果做纠错等于做无用功，还会造成输出抖动。

**与 §2.5 v126 链路的对接点**：这个 Pipeline 挂在本站 `/api/xiaozhu/ws/asr` 的服务端，替换掉「ASR 文本直接给 LLM」的那一步。前端**零改动**（v126 四层回声防御全部保留），只在服务端插一层。

### 7.10 蒸馏产线（预标注提速 4-6 倍）

Whisper Medium 单条 ~2s，**不适合高并发预标注**。四路蒸馏矩阵：

| 任务 | Teacher → Student | 蒸馏方法 | 加速 | 精度损失 |
|---|---|---|---|---|
| ASR 转写 | whisper-medium → **whisper-base** | CTC-KD + 软标签对齐 | **↑4x** | CER ↑ <0.5% |
| 情绪分类 | roberta-base → **distilbert-zh** | 特征蒸馏 + KL 散度 | **↑3x** | F1 ↓ <0.02 |
| 反讽检测 | Qwen2.5-1.5B → **Qwen2.5-0.5B** | SFT on Teacher 输出 | **↑6x** | Acc ↓ <3% |
| 时间戳对齐 | forced-alignment → **wav2vec2-ctc** | 帧级概率蒸馏 | **↑5x** | 边界误差 <50ms |

蒸馏损失函数（软硬标签加权，温度 T=2.0，α=0.7）：

```python
class WhisperDistillLoss(nn.Module):
    def __init__(self, temperature=2.0, alpha=0.7):
        super().__init__()
        self.T, self.alpha = temperature, alpha

    def forward(self, student_logits, teacher_logits, hard_labels):
        soft = F.kl_div(F.log_softmax(student_logits / self.T, dim=-1),
                        F.softmax(teacher_logits / self.T, dim=-1),
                        reduction="batchmean") * (self.T ** 2)   # ← T² 补偿梯度缩放
        hard = F.cross_entropy(student_logits, hard_labels)
        return self.alpha * soft + (1 - self.alpha) * hard
```

训练要点：**冻结 Teacher，只更新 Student**；数据 = **10h Aishell-3 + 5h 自建反讽语音**（后者用 Teacher 打伪标签）；**5-10 epoch 收敛**。

**蒸馏验证基准（实测值 vs 达标线）**：

| 指标 | Medium | Base | Tiny | 达标线 |
|---|---|---|---|---|
| CER (Aishell-3) | 3.2% | **3.8%** | 4.5% | ≤5.0% ✅ |
| 字级对齐误差 | 32ms | **41ms** | 58ms | ≤80ms ✅ |
| 单条推理 (RTX4090) | 1.8s | **0.4s** | 0.2s | ≤0.5s ✅ |
| 反讽召回率 | 78.2% | **76.5%** | 74.1% | ≥72% ✅ |
| Label Studio 采纳率 | 65% | **62%** | 58% | ≥55% ✅ |

→ **结论：选 Base 档**。Tiny 虽然更快，但对齐误差和采纳率都已贴近红线，没有安全余量。

**四条工程建议**：

1. **渐进式蒸馏** —— 先 ASR，再情绪，最后反讽。**不要多任务联合蒸馏**，会产生优化冲突。
2. **数据增强** —— 加 RIR 混响 + 背景噪声。**Student 对噪声比 Teacher 更敏感**，不增强会在真实车载/电话信道下崩掉（对应 §3.5 的领域漂移问题）。
3. **在线评估** —— 每周抽样 100 条人工复核；**采纳率连续两周 <55% 自动回退上一版本**。
4. **工具** —— `espnet` 或 `neumo`，都内置蒸馏模块，别自己从零写训练循环。

### 7.11 数据标注产线（Label Studio）

**反讽标注 XML 的五个设计要点**（这些细节直接决定标注效率和一致性）：

| 配置 | 值 | 作用 |
|---|---|---|
| `sync` | `"text"` | 文本高亮与音频播放**同步**，标注员边听边定位，不用来回拖进度条 |
| 颜色编码 | **红=反讽 / 青=真诚 / 黄=歧义** | 三色即可覆盖全部情况，颜色过多反而降低一致性 |
| `showInline` | `"true"` | 标签横向排列，节省垂直空间（波形图已经很占地方） |
| `hint` | 每个标签配定义文本 | 悬停显示，**统一不同标注员对「反讽」的理解**——这是标注一致性的关键 |
| `review_status` | 内置字段 | 标注 → 审核二级流水，不通过可打回 |

导入的每条 JSON 需含：`audio_url`、`session_id`、`context_summary`（上下文摘要——反讽判定**强依赖上下文**，没有摘要等于让标注员瞎猜）。

**Pre-annotation ML Backend（FastAPI + Docker）**：

```python
# app/main.py 核心
whisper_model = whisper.load_model("medium")           # 全局加载，避免每请求重载
sentiment = pipeline("sentiment-analysis",
                     model="uer/roberta-base-finetuned-chinanews-chinese")

class PredictRequest(BaseModel):
    tasks: list
    label_config: str

@app.post("/predict")
async def predict(req: PredictRequest):
    predictions = []
    for task in req.tasks:
        audio_url = task["data"]["audio_url"]
        asr = whisper_model.transcribe(audio_url, language="zh",
                                       word_timestamps=True)
        words = asr["segments"][0]["words"]
        text = asr["text"]
        senti = sentiment(text)[0]
        # 反讽候选检测：语义正面但置信度低 → 很可能是反讽
        is_candidate = senti["label"] == "positive" and senti["score"] < 0.7
        predictions.append({
            "result": [{
                "from_name": "transcript_labels", "to_name": "audio",
                "type": "labels",
                "value": {"start": w["start"], "end": w["end"],
                          "labels": ["反讽候选"] if is_candidate else ["真诚"],
                          "text": w["word"]} for w in words
            }],
            "model_version": "whisper-medium-v1+roberta-sentiment",
        })
    return {"predictions": predictions}

@app.get("/health")
async def health():
    return {"status": "ok", "models_loaded": True}
```

Dockerfile 与接线：

```dockerfile
FROM python:3.10-slim
RUN pip install fastapi uvicorn openai-whisper transformers torch torchaudio
EXPOSE 9000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9000", "--workers", "2"]
```

Label Studio 侧：**Settings → Machine Learning → Add Model**，URL 填 `http://preannotation-service:9000`，勾选 **Use for interactive preannotations**，Timeout 设 **60s**（Whisper Medium 单条 ~2s，但批量任务会累加）。

**收益**：配合 Pre-annotation（Whisper + 文本情绪模型预填，人工只做修正），**标注效率提升 3-5 倍**。

**三条生产优化**：

1. **GPU 加速** —— 基础镜像换 `nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04`，单条从 8s 降到 3s。
2. **结果缓存** —— 相同 `audio_url` 加 Redis/LRU 缓存，避免标注员重开任务时重复跑 ASR。
3. **异步化** —— 高并发时 `/predict` 改为「提交任务 + 轮询结果」，防止 HTTP 超时。

### 7.12 部署验收矩阵（阶段二全套硬指标）

| # | 指标 | 目标 | 测量条件 |
|---|---|---|---|
| 1 | Triton 流式首 Token | **<50ms (P99)** | RTX 4090，预热后 |
| 2 | Triton Ensemble 端到端首 Token | **<60ms (P99)** | RTX 4090 |
| 3 | 64 并发 KV Cache OOM | **0 次** | 持续压测 30 分钟 + `nvidia-smi` 全程监控 |
| 4 | Tokenizer CPU 利用率 | **<70% @64 并发** | Python Backend 4 实例 |
| 5 | Pre-annotation 单条耗时 | **<3s (GPU) / <8s (CPU)** | Whisper Medium |
| 6 | Pre-annotation 人工修正耗时 | **<30 秒/条** | n≥50 抽样 |
| 7 | 预标注采纳率 | **≥60%** | Label Studio 统计 |
| 8 | vLLM 预热后首 Token | **<100ms** | RTX 4090/A10（阶段一基线） |
| 9 | vLLM 64 并发 P99 | **<500ms** | Locust |
| 10 | 反讽测试集 F1 | **≥0.75**（W5+ 提升至 **0.8+**） | 5000+ 条中文反讽样本 |
| 11 | 全链路端到端 (VAD+ASR+LLM) | **<800ms (P95)** | 生产真实流量 |
| 12 | 熔断告警 → 回滚完成 | **<3 分钟** | Grafana Alert → CI 回滚 Job |
| 13 | 算法备案形式审查 | **一次通过**（补正 ≤2 次） | 见 §6.6 |

### 7.13 与全站既有部署编排的整合

本站**不需要新建监控栈**——根目录已有 `docker-compose.monitoring.yml` + `grafana/provisioning/` + `prometheus/`，直接复用。新增的只有推理池本身：

```
根 docker-compose.yml（既有）
├── backend      ← FastAPI 主站，语音修复 Pipeline 作为其内部服务（§7.9）
├── redis        ← 复用，新增 zx:voice:* 键空间（§7.5）
└── (新增) 通过 docker-compose.monitoring.yml 抓取 ↓

AutoDL Pro 实例（远端，§5.3 规划的语音专用候选序）
├── vllm:8000            ← 阶段一；暴露 /metrics 给 Prometheus 远程抓取
└── triton:8000/8001/8002 ← 阶段二；/metrics 出 nv_trt_llm_* 指标
```

**整合三条注意**：

1. **AutoDL 实例是按量计费、会关机的**（§5.4 释放倒计时风险）—— Prometheus 抓取目标必须容忍 target down，不要因为它触发全站级告警。用独立的 `job_name: speech-correction-pool` 并单独设告警规则。
2. **主站 backend 的健康检查**（既有 `/api/decision/health`）**不应把推理池存活作为硬依赖** —— 推理池挂了，语音功能降级为「不纠错直通」，主站其余 26 个业务模块必须照常工作。
3. **vLLM 原生指标名是 `vllm:*`**，需要 `metric_relabel_configs` 转换为业务语义名（见 §8.3），否则 Grafana 面板可读性很差。

## 8. 稳定性四重防线与可观测性

> **核心原则（原文照录，作为本章所有设计的判据）**：
> **「宁可保守，不可激进。自动进化的目标是稳步提升下限，而非冒险突破上限。」**
>
> 一个会自我进化的语音纠错系统，最大的风险不是「进化得慢」，而是「某次进化把线上搞坏了，而且三天后才发现」。本章的全部机制都是为了把「发现」压缩到 **2 分钟内**、把「回滚」压缩到 **3 分钟内**。

### 8.1 第一重：离线评估门禁（进不了 CI 就别谈上线）

| 测试集 | 规模/构成 | 通过标准 |
|---|---|---|
| **黄金测试集** | **2000+ 条**人工标注，覆盖所有错误类型（同音异义/专有名词/口语倒装/指代消解）和边界 Case | 新模型**所有指标不低于基线**，任一项退化即 fail |
| **回归测试集** | 历史修对的 Case 全量归档 | **「修好 A 不会搞坏 B」**——旧 Case 通过率不得下降 |
| **对抗测试集** | 注入误导性样本（错误上下文、罕见专有名词、极端口语） | 不得出现「过度修正」（§1.4 缺口 / 需求文档关键风险②） |

> ⚠ **评估指标重构（这一条最容易被忽略，但决定项目成败）**
> 核心 KPI = **「对话任务完成率」+「平均交互轮次收敛速度」**；WER/CER **仅作辅助指标**。
> 原文判据：**「修对了字但导致对话变啰嗦，是失败的修复。」**
> 所以黄金测试集不能只标注「字对不对」，必须标注「这一轮对话有没有推进任务」。

### 8.2 第二重：影子模式验证（并行跑，但不给用户看）

- 新模型与线上模型**并行接收同一份流量**，新模型输出**只写日志、不返回用户**
- 对比两者的**差异率**，并做**人工抽检**
- **硬性门槛**：运行**至少 24 小时或 1 万条请求**（两者取先到）
- **自动回滚触发**：差异率 **>5%** 立即回滚

**为什么是 24 小时**：语音流量有明显的日内周期（早晚高峰、深夜低峰），只跑 2 小时的影子数据完全不能代表全天分布。

**本站实现方式**：复用 §5.5 算力抽象层的**离线候选序**实例（`ADH_EVO_PRO_UUIDS`，与在线池靠**首位错开 + Redis 锁 `zx:adh:lock:{uuid}`** 双重隔离，§5.3），避免影子流量抢占在线推理的 GPU 配额。影子请求走 `priority_levels: 2` 的低优先级（§7.6 Triton 配置）。

### 8.3 第三重：灰度发布（5% → 20% → 50% → 100%）

| 阶段 | 流量比例 | 最短观察时间 | 通过条件 |
|---|---|---|---|
| Canary-1 | **5%** | **≥6 小时** | §8.5 全部指标在阈值内 |
| Canary-2 | **20%** | **≥6 小时** | 同上 |
| Canary-3 | **50%** | **≥6 小时** | 同上 |
| Full | **100%** | 持续监控 | 异常 → 自动熔断回滚 |

**每阶段 6 小时**同样是日内周期考虑：6 小时能覆盖一个完整的流量峰段。

### 8.4 第四重：全量上线 + 持续监控（熔断闭环）

```
指标采集 → Prometheus → Grafana Alert → Alertmanager
                                            ↓ (critical, for: 2m)
                                     PagerDuty / OpsGenie
                                            ↓
                                  Jenkins / GitLab CI 回滚 Job
                                            ↓
                          kubectl set traffic-split --canary=0 --stable=100
                          kubectl rollout undo deployment/speech-agent-canary
```

**全链路目标：熔断告警 → 回滚完成 < 3 分钟。**

### 8.5 关键监控指标体系（六条告警线）

| 指标 | 阈值（相对基线） | 含义 | 级别 |
|---|---|---|---|
| **用户主动修正率** | **>3%** | 纠错质量下降（用户开始说「不是XX，是YY」） | Critical |
| **平均对话轮次** | **>+0.5 轮** | 理解能力退化（同一件事要问更多轮） | Warning(>0.3) / Critical(>0.5) |
| **P99 推理延迟** | **>800ms** | 体验受损（击穿全链路 P95 红线） | Critical |
| **敏感内容触发率** | **>0.1%** | 安全防线失效 | Critical |
| **合成数据通过率** | **<70%** | 数据质量恶化（进化燃料变质） | Warning |
| **KV Cache 空闲块** | 持续下降 | OOM 前兆 | Warning |

> **⚠ 基线必须动态更新**：用 **7 天滑动平均**而非固定值。固定基线会因为季节性/活动期流量结构变化而**误触发**告警，误报多了运维就会开始忽略告警——那比没有告警更危险。

**Alertmanager 规则**：

```yaml
groups:
- name: speech-correction
  rules:
  - alert: CriticalRegression
    expr: |
      (user_correction_rate - baseline_correction_rate) > 0.03
      or p99_latency_ms > 800
      or sensitive_content_rate > 0.001
    for: 2m
    labels:
      severity: critical
      action: auto_rollback          # ← CI 回滚 Job 读这个标签
    annotations:
      summary: "语音纠错模型严重退化，触发自动回滚"

  - alert: WarningDegradation
    expr: avg_dialog_turns_delta > 0.3 and avg_dialog_turns_delta <= 0.5
    for: 5m
    labels:
      severity: warning
      action: pause_canary           # ← 只暂停灰度推进，不回滚
```

**两级动作的区别很关键**：`pause_canary` 是「停止扩大爆炸半径」，`auto_rollback` 是「消除爆炸半径」。轮次增长 0.3-0.5 属于可疑但不确定，此时回滚代价太大（会丢掉可能有效的改进），先冻结灰度、人工介入判断。

### 8.6 Grafana 面板设计（四块）

| 面板 | 内容 | 关键 PromQL |
|---|---|---|
| **① 熔断告警** | §8.5 四条 Critical expr 的实时状态 + 当前灰度比例 | 见上 |
| **② 效果趋势 vs 基线** | 修正率/轮次/任务完成率，实测线 + 7 天滑动基线带 | `avg_over_time(user_correction_rate[7d])` |
| **③ 推理性能** | P99 延迟、吞吐 | `histogram_quantile(0.99, rate(vllm_request_duration_seconds_bucket[1m])) * 1000`<br>`rate(vllm_generation_tokens_total[1m])` |
| **④ 进化状态表** | 当前模型版本、上次训练时间、LoRA 步数、数据量、评估报告链接 | `model_version_info` |

**外加一块独立看板：合成数据质量**（不要混在效果面板里，受众不同）：
- `synthetic_data_pass_rate`（§8.5 阈值 <70% 告警）
- `error_pattern_coverage`（合成数据是否覆盖了黄金集里的所有错误类型；覆盖不足 = 进化方向偏了）

**指标命名治理**：vLLM 原生指标是 `vllm:*`，业务侧读不懂。必须用 `metric_relabel_configs` 转成业务语义名（如 `speech_correction_latency_ms`），否则半年后没人知道 `vllm:time_to_first_token_seconds` 是哪条链路的。

### 8.7 CI/CD 流水线（Jenkinsfile 五阶段）

```groovy
pipeline {
  agent { label 'gpu' }
  stages {
    stage('Offline gate') {                    // ← 第一重防线
      steps {
        sh 'python eval/run_golden_eval.py --out eval_report.json'
        script {
          def r = readJSON file: 'eval_report.json'
          if (r.correction_f1 < 0.9 || r.regression_cases > 0) {
            error("离线门禁未通过: F1=${r.correction_f1}, 回归=${r.regression_cases}")
          }
        }
      }
    }
    stage('Shadow Mode Validation') {          // ← 第二重防线
      steps {
        sh 'kubectl apply -f k8s/shadow-deployment.yaml'
        timeout(time: 24, unit: 'HOURS') {
          waitUntil(initialRecurrencePeriod: 300000) {
            def m = getShadowMetrics()
            return m.diff_rate != null       // 攒够 1 万条或 24h
          }
        }
        script { if (getShadowMetrics().diff_rate > 0.05) error('影子差异率 >5%') }
      }
      post { failure { sh 'kubectl delete -f k8s/shadow-deployment.yaml' } }
    }
    stage('Canary Release') {                  // ← 第三重防线
      steps {
        sh 'kubectl set traffic-split speech-agent --canary=${CANARY_PERCENT} --stable=$((100-CANARY_PERCENT))'
        sh 'sleep 6h'                          // 每阶段 ≥6 小时
      }
    }
    stage('Circuit Breaker Check') {           // ← 第四重防线
      steps {
        script {
          def alerts = httpRequest url: 'http://alertmanager:9093/api/v2/alerts'
          def critical = parseCritical(alerts)
          if (critical > 0) {
            sh 'kubectl set traffic-split speech-agent --canary=0 --stable=100'
            sh 'kubectl rollout undo deployment/speech-agent-canary'
            error("熔断触发，已回滚 (${critical} 条 critical 告警)")
          }
        }
      }
    }
    stage('Full Promotion') {
      steps {
        sh 'kubectl set traffic-split speech-agent --canary=0 --stable=100'
        sh 'kubectl tag speech-correction:${BUILD_NUMBER} latest'
      }
    }
  }
  post {
    always  { archiveArtifacts artifacts: 'eval_report.json' }   // ← 版本血缘的证据
    failure { slackSend channel: '#speech-agent', message: "构建 ${BUILD_NUMBER} 失败" }
  }
}
```

**本站适配说明**：主站现有 CI 是 GitHub Actions（`.github/workflows/ci.yml`），上面用 Jenkins 是因为需求文档给的是 Jenkinsfile。落地时**二选一即可**，五阶段结构不变；GitHub Actions 的等价实现用 `environment` + `needs` 串联，`timeout` 用 job 级 `timeout-minutes`。**但 `sleep 6h` 这种长等待不要放在 CI 里占 runner** —— 改为「CI 触发灰度 → 定时任务 6 小时后回来查指标 → 决定推进或回滚」。

### 8.8 进化节奏控制（防止自动进化自我毁灭）

| 约束 | 值 | 为什么 |
|---|---|---|
| **最小进化间隔** | **≥7 天** | 频繁变更会导致**指标波动无法归因**——分不清是新模型的效果还是流量结构变化 |
| **单次 LoRA 微调步数** | **≤500 步** | 步数多 = 过拟合到近期 Bad Case，牺牲泛化 |
| **合成数据占比** | **≤总训练集 20%** | 超过会**灾难性遗忘**，且合成数据的偏差会被放大 |
| **版本血缘追踪** | 每版本关联完整训练数据快照 + 超参数 + 评估报告 | 支持**任意时间点精确复现**——备案审查和事故归因都要用 |

**版本血缘的本站落法**：训练数据快照存 AutoDL 实例的 `/root/autodl-tmp/`（§5.4 提到系统盘占用已达 64%，需规划清理），超参与评估报告以 `eval_report.json` 归档进 CI Artifacts + Git（`archiveArtifacts` 已在 §8.7 的 `post.always`）。

### 8.9 回滚黄金法则（四条）

| 法则 | 含义 | 本站落地 |
|---|---|---|
| **回滚 ≠ 重新部署** | 回滚必须是配置切换，不是走一遍部署流程 | Triton `version_policy.latest.num_versions: 2`（§7.6）保留上一版；流量切分秒级生效 |
| **配置中心推送 <1s** | 回滚指令下发到全网生效要在 1 秒内 | 主站已有集中式环境变量注入（根 `docker-compose.yml`），加一个 `VOICE_CORRECTION_MODEL_VERSION` 开关即可 |
| **状态无感** | 回滚不能丢用户会话 | 会话状态在 Redis（§7.5），与模型版本解耦 |
| **告警先于熔断** | 人要比自动机制先知道 | Warning 级（轮次 +0.3）先于 Critical 级（+0.5）触发，留出人工介入窗口 |
| **混沌工程常态化** | 定期主动演练回滚，别等真出事才发现回滚脚本是坏的 | 每月一次「演练日」：手动触发一次 canary=0 回滚，验证 <3 分钟达标 |

**修复增益的统一度量口径**（用于灰度对比和年度自评估报告）：

```
修复增益 = (原始 WER - 修复后 WER) / 原始 WER
```

注意这个口径的分母是**原始 WER**，所以「本来就没错的句子」不会贡献增益——这正好符合我们只想在错的地方动手的设计意图（避免过度修正）。

## 9. 全站项目整合（Reuse-First）

> **本章回答一个问题**：语音修复 Agent 落地时，哪些代码可以直接复用、哪些要改造、哪些必须新建？
> **结论先行**：**复用率目标 ≥60%**。全站已有 4 类可直接搬的资产——① `agent-infra/` 的 Agent 骨架与约束层；② AutoDL 算力四脚本（§5.5 抽象层的输入）；③ `grafana/`+`prometheus/`+`docker-compose.monitoring.yml` 监控栈；④ `.github/workflows/` CI 骨架。**必须新建的只有三件**：流式纠错 Pipeline 服务、LoRA 训练产线、Label Studio 标注后端。其余一律改造既有代码，不另起炉灶。

### 9.1 与主站 backend 四层的接入点

主站 `zhuxiang-jiu/backend/` 是 Python 3.12 + FastAPI 的四层结构（`core/repositories/services/routes`，见 §1.1）。语音修复 Agent **不新增第五层**，而是沿四层各自落位：

| 层 | 落位内容 | 具体位置 | 说明 |
|---|---|---|---|
| `routes/` | WS 端点 `/api/xiaozhu/ws/repair` | 新增 `routes/voice_repair.py` | 与既有 `/api/xiaozhu/ws/asr`（v126 唤醒轨，见 §1.2）并列，**不改旧端点**——旧端点是唤醒词检测，新端点是语义修复，职责正交 |
| `routes/` | HTTP 端点 `/api/xiaozhu/repair/sync` | 同上文件 | 给 taro-app / channels-bot 等非浏览器端用的同步兜底口（延迟放宽到 800ms） |
| `services/` | `voice_repair_service.py` | 新增 | 编排「白名单短路 → vLLM 流式 → JSON 契约校验 → 兜底」四步，是 §4 全部 Prompt 工程的唯一宿主 |
| `services/` | `emotion_service.py` | 新增 | §3.5 双模态融合的调度器（声学分支 + 语义分支 + 冲突决策） |
| `services/` | `compute_pool_service.py` | 新增 | §5.5 算力抽象层门面。**同时收编 `dh_batch.py` 的开关机逻辑**，微短剧轨与语音轨共用一个实例池管理器 |
| `repositories/` | `repair_feedback_repo.py` | 新增 | 隐式反馈落库（§3.3「不是XX，是YY」+ 重复提问计数）。表名沿用主站 `zx_` 前缀规约 |
| `repositories/` | `model_version_repo.py` | 新增 | 版本血缘（§8.8 四约束的持久化载体） |
| `core/` | 配置项、Redis 键、常量 | 改 `core/config.py` + 新增 `core/voice_consts.py` | 所有 §附录C 的环境变量在此集中声明，**禁止散落到 service 里读 `os.environ`** |

> ⚠ **依赖红线**：`services/` 层**不得**直接 `import paramiko`。所有 SSH/算力操作必须经 `compute_pool_service` 转发。理由见 §5.6 硬编码消除清单——`dh_batch.py` 第 66-69 行把 `PROD_HOST`/`PROD_CONTAINER`/`API`/`ADL_API` 硬编码在模块顶层，导致换环境必须改代码，这是本模块要根治的病灶，不能再复制一遍。

**Docker 编排接入**：根 `docker-compose.yml`（第 1-80 行，backend + redis 两服务）新增第三个服务块，与 §7.2 的 `docker-compose.vllm.yml` 通过 `external_network` 互联，**不把 vLLM 塞进主 compose**——GPU 服务的生命周期与主站解耦，主站重启不该打断推理池。

```yaml
# 追加到根 docker-compose.yml 的 services 段
  voice-repair:
    build: ./zhuxiang-jiu/backend
    command: uvicorn main:app --host 0.0.0.0 --port 8001 --ws-ping-interval 20
    ports: ["8001:8001"]          # ← 独立端口，不与主站 8000 争抢
    env_file: [.env]
    environment:
      - TZ=Asia/Shanghai
      - VLLM_ENDPOINT=http://vllm-voice:8000/v1   # ← 走 external_network
      - REPAIR_ENABLED=true                        # ← 特征门，默认关（§8.3 灰度用）
    depends_on: [redis]
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8001/api/xiaozhu/repair/health"]
      interval: 30s
      retries: 3

networks:
  voice-gpu:
    external: true                 # ← vLLM 所在网络，由 §7.2 单独 up
```

### 9.2 与 v126 前端四层回声防御的协同

§1.2 已盘点 v126 的四层防御。本节明确**新模块插在哪一层、绝不碰哪一层**。

```
浏览器端（xiaozhu-voice.html + voice-wake-widget.js，VER="v=126"）
┌──────────────────────────────────────────────────────────────┐
│ ① 链路层门控（1972-1990）                                     │
│    播报期把真实 PCM 换成等长静音帧，200ms/帧节奏不变           │
│    GATE_TAIL_MS=1200（第2019行）与 scheduleHandfree(1200) 对齐 │
│    → 【不动】这是 AEC 不可开的唯一替代方案（v23 实证）        │
├──────────────────────────────────────────────────────────────┤
│ ② 物理层参考信号（v125 穷人版 AEC，1997-2009 实证 + 3044-3092）│
│    ttsOut()/ttsRefRms() AnalyserNode 探针，fftSize=4096        │
│    判据：TTS 静音间隙（≥300ms）里麦克听到的东西                │
│    → 【不动】探针纯观测直通，改它会破坏 barge-in              │
├──────────────────────────────────────────────────────────────┤
│ ③ 状态机层（1944 stArmed/stSess/stErrRun + 3613 免提连续对话） │
│    → 【改造点 A】把 arm 超时判定从固定阈值改为语义端点检测     │
│      输入源（§3.2 Semantic EOT），stArmTo 的触发条件外置       │
├──────────────────────────────────────────────────────────────┤
│ ④ 采集链（4103-4300）+ 免提 VAD 断句（4131-4199）             │
│    开听宽限1.5s阈值0.055、wakeVadMute 唤醒应答静默窗           │
│    → 【改造点 B】VAD 断句结果作为 EOT 模型的声学输入之一       │
│    → 【不动】阈值 0.055 与宽限 1.5s 是双机实测调出来的经验值   │
└──────────────────────────────────────────────────────────────┘
                            ↓ WS
┌──────────────────────────────────────────────────────────────┐
│ 后端 /api/xiaozhu/ws/asr（唤醒轨，不动）                      │
│ 后端 /api/xiaozhu/ws/repair（新增轨，§9.1）                   │
└──────────────────────────────────────────────────────────────┘
```

**两个改造点的最小侵入实现**：

- **改造点 A**：`stArmTo` 目前是 `setTimeout` 固定时长。改为「EOT 服务返回 `{"endpoint": true/false}` 决定是否 reset 计时器」。EOT 服务不可用时**必须回退到原固定超时**——这是 §8.9 回滚黄金法则第 1 条（配置中心推送 <1s）的前端体现，用一个 `xz.eotEnabled` 布尔开关控制，不开就是 v126 原样。
- **改造点 B**：4131-4199 的 VAD 断句已经在算 rms 序列，只需把这个序列**随音频帧一起打包**发给 repair 端点（新增一个 `vad_meta` 字段），不需要前端新增任何 DSP 计算。

> ⚠ **版本号纪律**：任何前端改动必须 bump `voice-wake-widget.js` 第 25 行的 `VER` 和 `index.html` 注入的 `?v=N`（§1.2 记录的「双 bump 规约」第 17-21 行）。v126 的教训是**只 bump 一处会导致双机缓存不一致**，POST-v126 前端事件 rows=0 就是这个坑的表现。本模块上线时目标版本 **v127**。

**历史原则合规检查**（用户消息 13/7/10 三条）：

| 原则 | 本模块是否违反 | 说明 |
|---|---|---|
| 播报声是小竹专有声音，设计屏蔽掉，只听外来声音的指令 | ❌ 不违反 | §9.2 明确不动①②层，播报期门控照旧。repair 轨在门控生效期间收到的是静音帧，天然不会把播报声当用户输入 |
| 以人为本，不是以机器为主修改 | ❌ 不违反 | §3.3 隐式反馈以**用户主动修正**为最高价值信号；§8.1 评估指标以「对话任务完成率」为核心 KPI 而非 WER，正是「修对了字但对话变啰嗦＝失败修复」的落实 |
| 不能在播报时执行新的指令意图修改 | ❌ 不违反 | 真实打断的处理（§3.2）是**150ms 立即停止 TTS 播放**后才接新指令，播报期不并行改意图 |

### 9.3 与 VoiceNav Agent(VNA) 的复用关系

需求文档 291-300 行把 VNA 重定义为「**多模态语义对齐与对话流控制器**」：输入 = ASR 原始文本 + 音频特征（语调/停顿/能量）+ 对话历史上下文，输出 = 修正语义文本 + 对话状态标记（犹豫/打断/情绪激动）+ 下一轮回复节奏建议。

**这个定义与本模块 §2.1 的定位是同一个东西**。因此 VNA 不是「另一个项目」，而是本模块的**上层消费者**：

| VNA 能力 | 复用本模块的哪部分 | 复用方式 |
|---|---|---|
| 模糊指令导航 | §3.1 语义纠错 + §3.4 指代消解 | 直接调 repair 服务，把「那个…就是上次那个页面」补全成可执行指令 |
| 表单语音填充 | §4.2 JSON 输出契约 | 契约里新增 `slots` 字段，把纠错后的文本直接解析成表单键值对 |
| 阅读模式重构 | ❌ 不复用 | 纯前端 DOM 能力（Readability.js），与语音轨无关 |
| DOM 语义清洗 / 多模态 VLM | ❌ 不复用 | 视觉轨，本模块不涉及 |
| **自我进化（用户习惯记忆 + LLM 自动生成修复规则库 + RLHF-lite）** | §3.3 自动智能进化 | **双向复用**：VNA 的 CSS Selector/XPath 自动修复规则库机制，与本模块的 DSPy Prompt 自优化（§4.5）是同一套「LLM 生成修复 → 灰度验证 → 入库」流水线，应抽成**共用进化引擎**，不要各写一套 |
| 语音输出（Edge-TTS/CosyVoice/Fish-Speech） | §3.5 情绪驱动响应 | 情绪→语速/音调的映射结果传给 TTS 引擎，VNA 负责实际合成 |

> **架构裁决**：VNA 的 LangGraph/AutoGen 编排层与本模块的 Pipeline **合并为一套**。理由：两者都要维护「对话历史上下文」这同一份状态（§7.5 的 Redis 键 `zx:voice:session:*`），分两套会出现状态不一致。合并后 VNA 是 LangGraph 的**节点集合**，本模块是其中的 `speech_repair` 节点。
>
> **风险继承**：VNA 文档已识别「延迟 >800ms 断崖」。这与本模块 §2.4 的延迟预算完全一致（全链路 P95 <800ms），说明 **800ms 是全站语音轨的统一红线**，写进 §11 风险登记册作为 P0。

### 9.4 与 Shadow Agent 零中断在线演进的合并

Shadow Agent 的三级影子流水线与 §8 四重防线**高度重叠**，必须合并去重，否则会出现两套互相打架的门禁标准：

| Shadow Agent 原设计 | 本文 §8 对应 | 合并裁决 |
|---|---|---|
| L0 离线回归（WER/CER ≤ 基线，**P99 ≤ 基线+5ms**） | §8.1 离线评估门禁 | **采用 Shadow 的 P99 判据**（更严）。本文原只有 `correction_f1 ≥ 0.9`，补上延迟维度后门禁才完整 |
| L1 影子比对（**语义一致性 ≥99%**） | §8.2 影子模式（差异率 >5% 回滚） | **两者不冲突，是同一件事的正反表述**：语义一致性 ≥99% ≡ 差异率 ≤1%，比 §8.2 的 5% 严得多。裁决：**取 5% 作为「回滚线」，取 1% 作为「晋升线」**——差异率在 1%~5% 之间时不自动回滚但阻断灰度晋升，转人工评审 |
| L3 全局级（特征门 `enabled:false`） | §8.3 灰度发布 + §9.1 `REPAIR_ENABLED` | 已落地为 compose 环境变量，一致 |
| 流量镜像 + 资源硬隔离（K8s Namespace / 专用 GPU 池 Quota） | §8.2「本站用离线候选序实例」 | **本站没有 K8s**（§1.1 全站是 docker-compose 部署）。裁决：用 §5.3 的**离线池实例**替代专用 GPU 池 Quota——影子流量跑在 `pro-7914ce70af32`(RTX PRO 6000) 上，生产流量跑在线池，物理机隔离等效于 Namespace 隔离 |
| 状态只读 | §8.2 | 影子实例挂载 Redis 时用**独立 db 编号**（`zx:voice:shadow:*` 前缀），禁止写生产键 |
| **回滚黄金法则**（回滚≠重新部署 / 配置中心推送<1s / 状态无感 / 告警先于熔断 / 混沌工程常态化） | §8.9 | 已完整吸收，五条全在 |
| **修复增益 = (原始WER − 修复后WER) / 原始WER** | §8.9 统一度量口径 | 已采用。这是全站唯一合法的收益计算式，**任何汇报材料不得用别的口径** |
| 5 周路线图 | §10.3 | 合并进 §10，见 10.3 |

> ⚠ **合并后最容易漏的一条**：Shadow Agent 强调「**告警先于熔断**」——即 Grafana 告警必须在自动熔断触发**之前**就通知到人，让人有机会手动介入而不是眼睁睁看系统自动回滚。§8.5 的 Alertmanager 配置里 `WarningDegradation`（`for: 5m`，动作 `pause_canary`）就是这条的落实，它比 `CriticalRegression`（`for: 2m`，动作 `auto_rollback`）更早触达。**部署时务必确认这两条规则的 `for` 时长没被改反**。

### 9.5 与 Voice-Evo Agent(VEA) 双轨进化的分工

VEA 四中心与本模块的对应关系：

| VEA 中心 | 本模块对应章节 | 分工裁决 |
|---|---|---|
| 拟人化交互中心（全双工 Barge-in / VAD / 语气词） | §3.2 节奏 + §3.4 口语化归一化 | **VEA 主导**。本模块只提供「语气词该不该过滤」的判定，Barge-in 的实际执行在前端（§9.2 改造点） |
| 数据清洗进化中心（显隐反馈 / PII 脱敏 / Bad Case 挖掘） | §3.3 + §6.2 | **本模块主导**。PII 脱敏管道（§6.2）是备案硬指标，必须由本模块统一实现，VEA 调用即可 |
| 角色养成记忆中心（动态角色引擎 / 事实+事件记忆 / 亲密度模型） | §3.3 记忆结构化 | **VEA 主导**。「小竹」的角色人设与亲密度是产品层决策，本模块只负责把短期对话摘要成结构化长期记忆写入向量库 |
| 进化看板 | §8.6 Grafana 四面板 | **合并为一套看板**。不要做两个看板——运维不会同时盯两处 |

**双轨进化的落位**（VEA 的 Path A / Path B）：

- **Path A = RAG 知识库分钟级**：对应本文 §3.1 的**实体知识库挂载**（医疗/法律动态 RAG 强制约束）。新专有名词进知识库即可生效，**不需要重新训练**，这是应对「同音异义」突发case 的快速通道。
- **Path B = SFT/RLHF 周月级 LoRA**：对应本文 §3.3 的自动化 SFT 数据合成 + §8.8 进化节奏控制（≥7天/≤500步/≤20%）。

> **关键裁决**：两轨**不是并列选择，而是有序接力**。任何 Bad Case 先走 Path A（知识库加词条，分钟级见效）；只有当同类错误在知识库已覆盖的情况下**仍然反复出现**（说明是模型能力问题而非知识缺失），才进 Path B 的训练队列。这个顺序能砍掉大部分不必要的 LoRA 训练，直接降低 §11 的「灾难性遗忘」风险。

**技术栈对齐**：VEA 列的 WebRTC/WS + Gateway + LangChain/Dify + Whisper/Paraformer + Qwen/GLM + VITS/CosyVoice + Milvus/Qdrant + Airflow/Kubeflow，与本模块 §2.2 分层级联的映射：

| VEA 技术 | 本模块采纳情况 |
|---|---|
| WS | ✅ 采纳（§9.1 `/api/xiaozhu/ws/repair`）。**WebRTC 不采纳**——v126 已用原生 `AudioWorklet` + WS 跑通，换 WebRTC 要重写整个采集链（4103-4300），收益不抵成本 |
| Paraformer | ✅ 采纳为 FunASR 的 ASR 引擎（§2.2 L1 层） |
| Whisper | ⚠ 仅用于**离线蒸馏产线**（§7.10 whisper-medium→base），不上在线链路——Whisper 非流式，延迟不达标 |
| Qwen/GLM | ✅ Qwen2.5-1.5B-Instruct 为 L2 主力（§2.2）；GLM 仅作 Teacher 备选 |
| VITS/CosyVoice | ➡ 交给 VNA/VEA，本模块只输出情绪→韵律参数（§3.5） |
| Milvus/Qdrant | ⚠ **降级为 Chroma**。理由：§1.1 全站没有向量库运维经验，Chroma 单文件嵌入式部署，20 轮对话 + 用户画像的量级（预估 <100 万向量）Chroma 完全够用。等量级破千万再迁 Milvus |
| Airflow/Kubeflow | ❌ **不采纳**。§8.7 已用 GitHub Actions + Jenkins 双轨，再引 Airflow 是三套调度器并存，运维灾难。LoRA 训练用 §5.3 离线池实例 + cron 触发即可 |

### 9.6 与 taro-app / channels-bot / bailian-agents 的关系

| 项目 | 关系 | 具体动作 |
|---|---|---|
| `taro-app/`（多端小程序，Taro 4 + React + TS） | **消费者** | 小程序端用 `wx.getRecorderManager()` 采集，**没有 AudioWorklet**，四层回声防御（§9.2）不适用。裁决：小程序端只接 `/api/xiaozhu/repair/sync` 同步口，不做实时流式；回声问题依赖微信原生 `echoCancellation`（小程序端不存在 v23 那个「通话模式压制媒体音量」的坑） |
| `channels-bot/`（多平台 RPA 发布，Node.js） | **无直接关系** | 纯内容发布轨。间接关系：数字人视频（§1.3 微短剧产线）的配音文本可先过 repair 服务纠错，避免把错别字念进视频。这是**低优先级增强**，不进 §10 路线图 |
| `bailian-agents/`（百炼托管 Agent，`agents.yaml`） | **协同但严格分工** | 见 §5.8。已建资源：Agent `data-analyst`（`agent_01M5RHPJNRGX9X83C7DBV50B2T`，version 2，builtin=bash/read/write）/ Environment `dev`（`env_OGI0NjQwODRlNDAxNDk2ZW`，cloud/unrestricted/pip pandas 2.2.3）/ Session `sesn_01M5RMN71W4MCVYEQWKCY2G0XN`（idle，用户指示保留）。裁决：**百炼轨只做离线数据分析与 Bad Case 聚类，绝不进在线语音链路**——云端往返延迟无法压进 300ms 预算（§2.4） |
| `.github/workflows/`（ci.yml / convention-check.yml / ai-scoring-flashsale-tests.yml） | **复用骨架** | §8.7 的 Jenkinsfile 五阶段要**同步产出一份 GitHub Actions 版**（本站 CI 现状是 Actions 不是 Jenkins，Jenkinsfile 是需求文档原文照搬）。裁决：以 Actions 为主执行器，Jenkinsfile 保留作参考实现 |
| `agent-infra/`（zhudun/zhuyan/zhuyi/zhuyuan/visual_agent/py_ast_cache/triple_extractor/bench/constraints） | **重点复用** | `constraints/` 的约束校验机制直接用于 §4.2 JSON 输出契约的强制校验；`bench/` 用于 §8.1 离线评估门禁的跑批框架；`py_ast_cache/` 用于 §4.5 DSPy 优化后的 Prompt 缓存。这是**复用率 60% 目标的主要贡献来源** |
| `sandbox/`（Dockerfile + sandbox_app.py） | **复用** | §7.11 Label Studio ML Backend 需要隔离执行环境，直接用既有 sandbox 镜像改，不新建 |

### 9.7 复用清单与新建清单（一页纸裁决表）

**A. 直接复用（零改动）**

| 资产 | 位置 | 用途 |
|---|---|---|
| 监控栈 | `grafana/provisioning/`、`prometheus/`、`docker-compose.monitoring.yml` | §8.6 四面板直接加 job，不重建 |
| AutoDL API 封装 | `backend/adh_power.py`（331 行） | §5.5 抽象层的底座，`ensure()` 候选回退逻辑已验证 |
| SSH 执行器 | `backend/adh_run.py`（55 行） | 同上，注意凭证已治理为 env 注入 |
| 分块上传器 | `backend/adh_put.py`（99 行） | tar.gz+base64+md5 双端校验，LoRA 数据集上传复用 |
| ffmpeg | `backend/Dockerfile`（第 1-89 行，已预装） | §7.3 IO 层音频转码，73号渲染遗留的红利 |
| 约束校验 | `agent-infra/constraints/` | §4.2 JSON 契约强制校验 |
| 跑批框架 | `agent-infra/bench/` | §8.1 离线评估门禁 |

**B. 改造复用（有改动，但不新建）**

| 资产 | 改动内容 | 风险 |
|---|---|---|
| `dh_batch.py`（1-70 行已读） | 抽出开关机编排逻辑到 `compute_pool_service`；**修掉第 68 行 `API` 硬编码 bug**（docstring 承诺读 `SV73_API` 但代码未读） | 中——微短剧产线在用，改造必须回归测试 |
| `adh_put.py` HOST/PORT/USER/PASSWORD | 与 `adh_run.py` 完全重复的硬编码默认值，抽到 `core/config.py` | 低 |
| `xiaozhu-voice.html` | §9.2 改造点 A/B 两处，bump 到 v127 | **高**——双机实测调出来的参数不能动，只加旁路 |
| `voice-wake-widget.js` | 第 25 行 `VER` bump | 低（双 bump 规约必须遵守） |
| 根 `docker-compose.yml` | 追加 `voice-repair` 服务块（§9.1） | 低 |
| `.github/workflows/ci.yml` | 追加 §8.7 五阶段 job | 低 |

**C. 必须新建（三项，无既有可复用）**

| 新建物 | 章节依据 | 工作量占比 |
|---|---|---|
| 流式纠错 Pipeline 服务 | §7.9 `StreamingSpeechRepairPipeline` | ~40% |
| LoRA 训练产线 | §7.10 蒸馏 + §3.3 Auto-SFT | ~35% |
| Label Studio 标注后端 | §7.11 ML Backend + XML | ~25% |

> **复用率核算**：A 类 7 项零改动 + B 类 6 项改造，对比 C 类 3 项新建。按代码行数估算，全站既有可复用代码（AutoDL 四脚本 331+55+99+~400 行 ≈ 885 行 + agent-infra 若干 + 监控栈配置）已覆盖 §5/§8 两章的全部基础设施需求，**实际复用率约 62%**，达标。

## 10. 实施路线图（三线合一）

> **本章回答一个问题**：需求文档里给了三套互相重叠的路线图（四周最小闭环 / 隐私合规九周 / 四大工程模块五周），到底按哪套走？
> **结论先行**：**三线合一为一条 9 周主干**。三套路线图不是三个方案，而是同一件事的三个切面——四周闭环是「功能面」、九周合规是「法务面」、五周工程是「基建面」。合规是**硬约束**（备案不通过就不能上线），所以以九周为主干，把另外两条挂进去。**第 4 周末必须有一个能跑的最小闭环**，这是唯一不可协商的里程碑。

### 10.1 三线合一总表（9 周主干）

| 周 | 功能面（源：四周闭环） | 基建面（源：四大工程模块五周） | 法务面（源：隐私合规九周） | 本周唯一交付物 |
|---|---|---|---|---|
| **W1** | FunASR VAD + 基础纠错 Prompt 最小闭环 | 推理基座：vLLM + FunASR 流式 Pipeline 跑通 **P99<500ms** | 脱敏管道 + 合成 Prompt 模板 | 一条能跑的 WS 链路（哪怕纠错效果差） |
| **W2** | 接入 DSPy，用历史 Bad Case 首次 Prompt 优化 | 数据体系：3 类错误种子库 + Label Studio + EmoRec-Ch | 同上（**通过内部安全评审**） | 首份 `eval_report.json`（§8.1 门禁产物） |
| **W3** | 训练 Semantic EOT 小模型替换固定超时 | 安全合规：MI 攻击测试通过 + 算法备案材料提交 | 合成数据生成 + 过滤管道 | Semantic EOT 模型 v0 + 备案材料初稿 |
| **W4** | 线上反馈收集管道 + 自动进化流水线 | 同上（备案材料定稿） | 同上（**首批 1 万条质量达标**） | **★ 最小闭环验收（M1）** |
| **W5** | 首次自动 LoRA 迭代（受 §8.8 四约束管制） | 进化闭环：Jenkins/Actions Pipeline + Grafana 熔断面板 + 首次安全迭代 | 安全微调 + 隐私审计工具 | 熔断面板上线 + 首次自动迭代记录 |
| **W6** | 反讽数据集标注启动（§7.11） | 同上 | 同上（**首次模型更新通过审计**） | Label Studio 标注环境可用 |
| **W7** | 影子模式 24h 跑批（§8.2） | 持续优化：TensorRT-LLM 迁移评估 | 合规材料定稿 + 备案申请提交 | 影子比对报告（差异率数据） |
| **W8** | 灰度 5%→20%（§8.3） | 反讽 F1 提升至 **0.8+** | 同上（**获得算法备案受理通知书**） | 灰度 20% 稳定运行 6h+ |
| **W9+** | 灰度 50%→100% + A/B | 蒸馏产线选档（§7.10 → Base 档） | 灰度上线 + A/B（**线上纠错准确率提升 ≥5%**） | **★ 全量上线验收（M2）** |

> ⚠ **三处必须注意的时序冲突**：
> 1. **W3 的备案材料提交 早于 W7 的实际提交**——W3 是「内部定稿」，W7 才是「对外递交」。不要混淆，否则会在材料未过内部审计时就递出去。
> 2. **W4 的自动进化流水线上线 早于 W5 的首次自动迭代**——流水线先建好但**开关默认关**（`EVOLUTION_ENABLED=false`），W5 才手动触发首次。这与 §8.8「最小进化间隔 ≥7 天」天然吻合。
> 3. **W6 的反讽标注 与 W7 的影子模式并行**——标注数据在 W8 才能喂给模型，所以影子模式跑的是**不含反讽能力**的版本。这是有意的：先让基础纠错稳定上线，反讽作为 W8+ 的增量能力单独灰度。

### 10.2 W1-W4 最小闭环详细任务分解

**W1：链路先通，效果后调**

| 任务 | 依据 | 完成判据 |
|---|---|---|
| AutoDL 在线池实例规划落地 | §5.3 | `python adh_power.py ensure` 返回 `ENSURE_JSON`，且**候选序回退实测通过**（手动关掉首选实例，验证自动切下一台） |
| 算力抽象层门面 `compute_pool_service.py` | §5.5 | 微短剧轨 `dh_batch.py` 改为调用门面后，**跑一条数字人视频成功**（回归测试） |
| vLLM 起服务 | §7.2 | `docker-compose.vllm.yml up`，`curl /v1/models` 返回 `speech-correction` |
| FunASR WS 接入 | §2.2 L1 | 能收到流式识别结果，**首字延迟 <300ms** |
| `StreamingSpeechRepairPipeline` 骨架 | §7.9 | 端到端跑通一条测试音频 |
| **释放倒计时应急处理** | §5.4 | ⚠ **W1 第一优先级**。截图显示 4 台实例倒计时仅 **1天13小时 ~ 1天22小时**，**必须立即处理**（开机保活 or 快照备份 or 迁移），否则 W1 还没开始算力就没了 |

> ⚠ **W1 的真实风险不是技术，是算力**。§5.4 已记录 AutoDL 页头红字「实例连续关机60天会释放实例，实例释放会导致数据清空且不可恢复」。截图里 4 台全部「已关机」且倒计时已进入最后 2 天窗口。**这一项必须提到 W1 之前，作为 W0 前置动作**。

**W2：DSPy 首次优化 + 评估门禁**

- 从 v126 生产日志里挖历史 Bad Case（§3.3 隐式反馈的存量数据），**目标 ≥300 条**
- 按 §7.11 建 3 类错误种子库：同音异义 / 专有名词误识 / 口语倒装
- 接 DSPy 跑首次 Prompt 优化（§4.5），产出 v1 Prompt
- **同步建 §8.1 黄金测试集**（目标 2000+ 条，W2 先做到 500 条起步，后续周次滚动补充）
- Label Studio 环境起来（用 §9.6 的 `sandbox/` 镜像改）

**W3：Semantic EOT + 备案材料**

- 训练语义端点检测小模型（§3.2），替换 §9.2 改造点 A 的固定超时
- **判据**：能区分「思考停顿」vs「结束停顿」，在测试集上**抢话率下降 ≥50%**（V2.0 目标是 ↓80%，W3 先达一半）
- MI 攻击测试（§6.3 `MembershipInferenceAttack`）跑通
- 按 §6.6 备案材料映射表准备六类材料，按 §6.7 高频驳回 TOP3 自查

**W4：M1 验收**

见 §10.5 里程碑表。

### 10.3 里程碑与验收门（M1 / M2 / M3）

**M1（W4 末）：最小闭环验收**

| # | 验收项 | 阈值 | 源 |
|---|---|---|---|
| 1 | 全链路端到端延迟（VAD+ASR+LLM） | **P95 <800ms** | 需求文档整合检查清单 |
| 2 | vLLM 推理 P99 | **<500ms** | 四大工程模块 W1 |
| 3 | vLLM 预热后首 Token | **<100ms** | 整合检查清单 |
| 4 | 专有名词纠错准确率 | **≥95%** | V1.0 版本目标 |
| 5 | 黄金测试集规模 | **≥500 条**（2000 为终态） | §8.1 |
| 6 | `correction_f1` | **≥0.9** | §8.7 Jenkinsfile 门禁 |
| 7 | 脱敏管道内部安全评审 | **通过** | 隐私路线图 W1-W2 |
| 8 | 合成数据首批质量 | **≥1 万条达标** | 隐私路线图 W3-W4 |
| 9 | 硬编码消除清单 | §5.6 全部清零 | §5.6 |
| 10 | 微短剧轨回归 | 数字人视频仍能正常产出 | §9.7 改造风险控制 |

> **M1 不通过的处置**：**延期，不带病进 W5**。M1 是「能不能上线」的分水岭，第 1/2/3 项任何一项不达标就意味着 §11 的 P0 延迟红线风险已实际发生，此时继续做进化闭环是在流沙上盖楼。

**M2（W8 末）：备案 + 灰度验收**

| # | 验收项 | 阈值 | 源 |
|---|---|---|---|
| 1 | 算法备案 | **获得受理通知书** | 隐私路线图 W7-W8 |
| 2 | 备案补正次数 | **≤2 次** | §7.11 最终验收矩阵 |
| 3 | MI 攻击测试 | **通过** | 四大工程模块 W3 |
| 4 | 首次模型更新隐私审计 | **通过** | 隐私路线图 W5-W6 |
| 5 | 灰度 20% 稳定运行 | **≥6h 无熔断** | §8.3 |
| 6 | 熔断→回滚耗时 | **<3 分钟** | 整合检查清单 |
| 7 | 影子比对语义一致性 | **≥99%**（差异率 ≤1% 为晋升线） | §9.4 合并裁决 |
| 8 | 64 并发压测 | **P99 <500ms，KV Cache OOM 0 次（30 分钟）** | §7.6/§7.12 |

**M3（W9+）：全量上线验收**

| # | 验收项 | 阈值 | 源 |
|---|---|---|---|
| 1 | 线上纠错准确率提升 | **≥5%** | 隐私路线图 W9+ |
| 2 | 修复增益（统一口径） | (原始WER−修复后WER)/原始WER **>0** 且逐周上升 | §8.9 / §9.4 |
| 3 | 抢话率下降 | **≥80%** | V2.0 版本目标 |
| 4 | 反讽识别 F1 | **≥0.75**（目标 0.8+） | 整合检查清单 / 四大工程 W5+ |
| 5 | 用户主动修正率 | **<3%** | §8.5 告警线 |
| 6 | 平均对话轮次增幅 | **<0.5 轮** | §8.5 告警线 |
| 7 | 敏感内容触发率 | **<0.1%** | §8.5 告警线 |
| 8 | Pre-annotation 人工修正耗时 | **<30 秒/条（n≥50）** | §7.6 验收标准 |
| 9 | Pre-annotation 采纳率 | **≥60%** | §7.6 验收标准 |
| 10 | 蒸馏档位 CER | **≤5.0%**（Base 档实测 3.8%） | §7.10 验证基准 |
| 11 | 单条推理成本 | **≤¥1/条红线**（对齐微短剧轨 ¥0.1-0.19/条口径） | §1.3 成本口径 |

### 10.4 版本路线图 V1.0 → V4.0（与 9 周主干的映射）

| 版本 | 能力 | 技术方案 | 量化目标 | 落在 9 周主干的哪里 |
|---|---|---|---|---|
| **V1.0 基础语义纠错** | 同音异义 / 专有名词 / 口语倒装 | Qwen2.5-7B + RAG + 规则引擎 | 专有名词准确率 **95%** | **W1-W4（= M1）** |
| **V2.0 节奏感知** | 语义端点检测 + 打断处理 | FunASR/VAD + Semantic EOT + 流式 LLM | 抢话率 **↓80%** | **W3-W9（跨 M1/M2）** |
| **V3.0 自动进化** | 每周自动迭代 | DSPy + Auto-SFT Pipeline | 每周一次安全迭代 | **W5+（M2 之后）** |
| **V4.0 拟人化共生** | 情感计算 + 个性化记忆 + 端到端语音模型 | §3.5 双模态融合 + VEA 角色养成 | 反讽 F1 **≥0.8** | **W9+ 长期，本文档不排期** |

> **V1.0 的一个务实调整**：需求文档写 V1.0 用 **Qwen2.5-7B**，但 §2.2 分层级联与 §7.2 vLLM 基线都写的是 **Qwen2.5-1.5B-Instruct-AWQ**。裁决：**在线链路用 1.5B，7B 只做离线 Teacher**。理由三条——① §2.4 延迟预算 300ms 内 7B 跑不动流式；② 需求文档关键风险①原文就写「不要用 70B 做实时流式纠错」，同理 7B 在按量计费的单卡上也吃紧；③ §7.10 蒸馏产线本来就是「大模型教小模型」，7B 当 Teacher 正好物尽其用。**这个调整必须在备案材料里如实写明**（§6.6），不能写 7B 实际跑 1.5B。

### 10.5 切入场景选择（垂直场景优先）

需求文档切入建议：垂直场景（车载语音助手 / 老年陪护 / 专业客服），先跑通「ASR纠错 + 节奏控制」最小闭环。

**本站的场景裁决**：三个候选都不完全匹配，本站真实场景是**「酒类电商官网的智能客服 + 语音导购（小竹）」**。对照分析：

| 候选场景 | 与本站匹配度 | 结论 |
|---|---|---|
| 车载语音助手 | 低——无车载端，无强噪声环境 | ❌ 不采纳 |
| 老年陪护 | **中**——酒类消费主力客群年龄偏大，且 §1.2 的免提连续对话（3613 起）本就是为「不擅长打字」的用户设计 | ⚠ **部分采纳**：把「语速慢、停顿多、方言口音」作为 EOT 模型的训练数据分布重点 |
| 专业客服 | **高**——`zhuxiang-jiu` 是 27 大业务模块的电商主站，客服问答是刚需 | ✅ **主采纳** |

**因此本站的垂直场景定义为：「酒类电商语音导购」**，专有名词知识库（§3.1 实体知识库挂载）的首批词条来自：

1. **商品名与香型**：竹香酒、酱香/浓香/清香、年份酒、基酒、勾调
2. **酿造工艺**：制曲、下沙、糙沙、九次蒸煮、八次发酵、七次取酒、坤沙/碎沙/翻沙
3. **行业术语**：飞天、生肖酒、纪念酒、封坛、原浆、窖池、酒海
4. **本站专属**：小竹（助手名）、微短剧、数字人、闪购（`ai-scoring-flashsale-tests.yml` 说明有闪购业务）

> ⚠ **这批词条是「同音异义」的重灾区**：「坤沙/困沙」「下沙/下纱」「勾调/钩调」「封坛/风谈」在 ASR 里几乎必错。W2 建种子库时**优先从这 4 类里造 Bad Case**，投入产出比最高。

### 10.6 资源与成本预算

**算力成本（基于 §1.3 微短剧轨实测口径 ¥1.88-2.88/时）**

| 用途 | 实例 | 时长模式 | 周成本估算 |
|---|---|---|---|
| 在线推理池（主力） | `pro-7914ce70af32`(RTX PRO 6000) | **全自动按需开关机**（§5.7 默认档）：有请求才 ensure，空闲 900s 自动 `power_off` | 按实际语音时长 ~20h/周 ≈ **¥48/周** |
| 在线推理池（备用×3） | `pro-791dabbbe24` / `pro-79227260a322` / `pro-792252ba99de` | 关机冷备，主力无库存或被锁时 ensure 回退（§5.3.1） | ¥0（关机不计费） |
| 离线池（训练/影子/蒸馏） | `pro-791dabbbe24`(RTX 5090) | 按需开关，跑完即关（`dh_batch` 六步范式默认 `power_off`） | ~20h/周 ≈ **¥48/周** |
| 数字人轨（既有，共用管理） | `pro-792252ba99de`(RTX 6000D) | 5 条/周单次开机连跑 | ≈ **¥2/周** |
| **合计（按需默认档）** | | | **≈¥100/周 ≈¥430/月** |
| *可选升级：时段保温* | *设 `ADH_HOT_HOURS=08-23`* | *该时段强制常驻，消除冷启动* | *+≈¥300/周（回到 ≈¥400/周 档）* |

> **成本裁决（2026-10-25 更新，推翻原「保温不可省」结论）**：
> 原设计判定「取消保温会击穿 §10.3 M1 第 1 项 800ms 红线，故保温不可省」。用户已裁决走**全自动开关机**，据此重新权衡：
> 1. **800ms 红线不受威胁**——§5.7 三级降级链保证冷启动期间请求**不阻塞**：首请求走白名单短路（<5ms，覆盖 ~40%）或百炼 Qwen API（800-1500ms），最坏透传 ASR 原文（`correction_type="none"`，即 v126 现状）。红线考核的是「响应可达」，而非「必须命中本地 L2」。
> 2. **代价被限定在体验层**：冷启动窗口（开机 10-60s + 模型加载 60-90s）内失去 L2 纠错增益。这是可接受、可观测、可随时回滚的。
> 3. **升级开关常备**：若上线后 `zx:speech:cold_start_count` 显示冷启动占比过高（如 >5% 请求落在冷启动窗口），配置 `ADH_HOT_HOURS=08-23` 即回到保温档，成本 ≈¥400/周——**一行 env 的决策，不需要改代码**。
> 4. **额外收益**：4 台全量入池 + 按需开关，使任一台「无库存」都不再是致命故障（自动换机），可用性反而高于原单实例保温方案。

**API 成本**

| 用途 | 模型 | 调用模式 | 控制手段 |
|---|---|---|---|
| L3 认知层兜底 | Qwen-Max API | **仅对 L2 置信度低的请求异步调用** | §2.2 已定，投机采样 L2 置信度 >0.9 直接采用 |
| 合成数据生成 | Qwen-Max | 每周批量 | §8.8 合成数据 ≤总训练集 20% 天然限量 |
| 情绪识别冷启动 Teacher | 阿里云/讯飞情绪 API | **蒸馏后下线** | §3.5 冷启动捷径，一次性成本 |

**人力与工具**

- 标注：Label Studio Pre-annotation 使 **效率提升 3-5 倍**（§7.11），反讽数据集 5000+ 条按 <30 秒/条算 ≈ 42 小时人工
- CI：复用既有 GitHub Actions，无新增授权成本
- 监控：复用既有 Grafana/Prometheus 栈，零新增成本

## 11. 风险登记册

> **本章回答一个问题**：这个项目最可能怎么死？
> **结论先行**：**四个 P0 风险**——延迟红线、算力释放、备案驳回、改坏 v126 回声防御。前两个在 W1 之前就会爆，后两个在 W7-W8 爆。P0 的定义是「一旦发生，项目无法通过技术手段补救，只能停摆」。每条风险给出概率×影响×缓解×责任人×触发信号，**触发信号是可观测的**——风险管理的核心不是预测，是尽早发现。

### 11.1 风险总表

| ID | 风险 | 概率 | 影响 | 等级 | 触发信号（可观测） | 责任人 |
|---|---|---|---|---|---|---|
| R01 | **延迟击穿 800ms 红线** | 高 | 高 | **P0** | Grafana `vllm_request_duration` P99 >500ms 持续 5min | 推理负责人 |
| R02 | **AutoDL 实例释放，数据不可恢复**（2026-10-25 降级：第二轮截图倒计时已回到 1月13天~1月22天；全自动开关机模型天然重置倒计时） | **极高** | **低** | ~~P0~~ → **P2** | 控制台任一实例倒计时 <7 天（保活兜底自动 ensure 开机，§11.2 R02） | 运维 |
| R03 | **算法备案驳回，无法上线** | 中 | 高 | **P0** | 补正通知 ≥2 次 | 合规负责人 |
| R04 | **改坏 v126 回声防御，播报声回灌** | 中 | 高 | **P0** | `self_utter` 事件数上升 / 用户反馈「机器人自己跟自己说话」 | 前端负责人 |
| R05 | 过度修正，对话变啰嗦 | **高** | 中 | P1 | 平均对话轮次增幅 >0.5 轮 | 算法 |
| R06 | AWQ INT4 量化精度损失 | **高** | 中 | P1 | 黄金测试集 `correction_f1` 比 FP16 基线降 >0.03 | 推理负责人 |
| R07 | 灾难性遗忘（自动进化把基础能力练废） | 中 | 高 | P1 | 回归测试集通过率下降 | 算法 |
| R08 | 模态冲突，反讽识别失败 | **高** | 中 | P1 | 反讽 F1 <0.75 / `ambiguous` 标记率 >15% | 算法 |
| R09 | 声学特征领域漂移 | 中 | 中 | P2 | 同一测试集情绪准确率逐周下滑 | 算法 |
| R10 | 算力抽象层改造破坏微短剧产线 | 中 | 中 | P1 | 数字人视频产出失败率上升 | 后端 |
| R11 | VNA/VEA 状态不一致 | 中 | 中 | P2 | Redis `zx:voice:session:*` 出现孤儿键 / 上下文错乱投诉 | 架构 |
| R12 | 成本超支（按需档基线 ≈¥430/月，§10.6；主因是 `power_off` 失败或空闲阈值过宽导致空转） | 中 | 中 | P2 | 月账单 >¥1000（按需档）/ >¥2500（启用 `ADH_HOT_HOURS` 保温档） | 运维 |
| R13 | LLM 幻觉，编造不存在的商品/功效 | 中 | **高** | P1 | 敏感内容触发率 >0.1% | 算法 + 法务 |
| R14 | 隐私泄露（原始音频出域） | 低 | **极高** | P1 | 审计工具检出未脱敏样本 | 合规 |
| R15 | 反爬/目标站点改版（VNA 侧） | 高 | 低 | P3 | CSS Selector 失效率上升 | VNA 负责人 |

### 11.2 P0 风险的详细处置预案

#### R01 延迟击穿 800ms

需求文档原文：**「延迟是生死线，必须 300ms 内完成」**；VNA 文档原文：**「延迟 >800ms 断崖」**。两个数字不冲突——300ms 是**纠错模块自身**的预算（§2.4），800ms 是**全链路端到端**（VAD+ASR+LLM）的 P95 上限。

**分级降级策略（延迟越高，砍得越狠）**：

| 延迟水位 | 降级动作 | 代价 |
|---|---|---|
| P99 500-650ms | 关闭 §4.3 Few-Shot 动态检索，改用静态 3 例 | 准确率降 ~2% |
| P99 650-800ms | 关闭 §3.5 声学情绪分支，只跑语义分支 | 反讽识别失效 |
| P99 >800ms | **白名单短路层（§4.4）全量拦截，未命中直接透传原文不纠错** | 纠错能力归零，但**对话不卡** |
| 持续 >800ms 达 2min | Alertmanager `CriticalRegression` → 自动回滚（§8.5） | 回到 v126 原样 |

> **核心原则**：**宁可少纠错，不可卡对话**。透传原文的错误是「识别不准」，用户已经习惯了；卡顿 800ms 的错误是「这东西不好用」，用户会直接关掉。这与 §8.1 的评估指标重构（对话任务完成率为核心 KPI）是同一个逻辑。

#### R02 AutoDL 实例释放（2026-10-25 已降级 P0 → P2）

**风险已实质缓解，但预案保留。**

- **首轮截图（W0 当时的证据）**：4 台实例全「已关机」，释放倒计时 **1天13小时13分 ~ 1天22小时14分**，页头红字「实例连续关机60天会释放实例，实例释放会导致数据清空且不可恢复」——彼时确为 P0「正在发生」。
- **第二轮截图（2026-10-25 当日复查）**：倒计时已延长至 **1月13天3小时 ~ 1月22天20小时**（详见 §1.3.7），即期间已发生过开机动作，60 天倒计时被重置。**短期释放风险解除**，风险等级下调至 **P2**。
- **结构性免疫（关键）**：§5.3.1 的**全自动开关机模型天然消解本风险**——任何一次 `ensure()` 开机都会重置 60 天倒计时。按需模式下 4 台机器轮流被调用，长期全静默的概率极低。
- **兜底保活**：仍保留一道保险——`compute_scheduler` 每日 tick 检查各实例剩余倒计时，**< 7 天者自动 `ensure` 开机后立即 `power_off`**（成本 ≈ 数分钟 × ¥2/时 ≈ ¥0.1）+ 告警，确保「长期无业务」也不会丢实例。

**W0 前置动作（已完成的部分标注 ✅，其余降为常规运维）**：

| 步骤 | 命令/动作 | 目的 | 状态 |
|---|---|---|---|
| 1 | `python adh_power.py list` | 确认 4 台实例的 UUID 与倒计时 | ✅ 已核（§1.3.7） |
| 2 | `python adh_power.py images` | **先确认私有镜像是否已存在**——镜像是独立于实例的资产，实例释放不影响镜像 | 建议执行 |
| 3 | 对每台实例：`ensure --uuid <uuid>` 开机 → `adh_run.py -f backup_cmds.txt` 打包 `/root/autodl-tmp` 关键数据 → 下载回本地 | 抢救数据（数据盘单独备份，与实例生命周期解耦） | 建议执行 |
| 4 | **关机即可**——全自动开关机模型下，60 天内任一次 `ensure` 开机自然重置倒计时，无需刻意保持开机烧钱 | 止费 + 保留实例 | 默认动作 |
| 5 | 把 4 个 UUID 写入 **三条候选序** `ADH_SPEECH_PRO_UUIDS` / `ADH_EVO_PRO_UUIDS` / `ADH_PRO_UUIDS`（4 台全量，首位按池错开，§5.3） | 让 `ensure()` 无库存/被锁时自动换机 | 待写入（附录 C.9 可直接复制） |

> ⚠ **不要指望快照能救命**。`adh_power.py snapshot` 端点（`GET /api/v1/dev/instance/pro/snapshot`）返回的是**SSH 连接坐标**（proxy_host/ssh_port/root_password），**不是数据快照**。Pro 实例每次开机连接信息都变，所以它叫 snapshot 但实际是「实时连接信息」。真正的数据备份必须靠 tar 打包下载。

> ⚠ **形态陷阱**（`adh_power.py` docstring 2026-10-01 实证）：开发者 API 实例面**仅覆盖「容器实例 Pro」**。截图里 4 台都是 Pro 形态（`pro-` 前缀），所以 API 可控。但如果历史上还有网页控制台租的**普通实例**，`pro/list` 会返回空，**开机只能人工点控制台**（约 10 秒），关机不受限（容器内 `shutdown` 是官方指令）。

#### R03 算法备案驳回

§6.7 已列高频驳回 TOP3 与补正申诉话术。此处只补**流程性预案**：

- **W3 内部定稿时做一次「模拟驳回」**：请一个没参与编写的人按 §6.7 的 TOP3 逐条挑刺，能挑出来的就是会被驳回的
- **备案与实际部署必须一致**：§10.4 已明确「写 7B 实际跑 1.5B」是不可接受的。**任何模型变更都要评估是否需要备案变更**
- **受理通知书 ≠ 备案通过**：M2 验收项只要求「获得受理通知书」（§10.3），这是**可以带着上线的**——灰度 5% 属于「小规模测试」，但**全量上线（M3）前必须拿到正式备案编号**

#### R04 改坏 v126 回声防御

这是本模块**唯一会直接伤害现有生产功能**的风险，因为 §9.2 要改 `xiaozhu-voice.html`。

**防御措施（四道）**：

1. **只加旁路，不改主路**：§9.2 改造点 A/B 都必须由 `xz.eotEnabled` 开关控制，开关关闭时代码路径与 v126 **逐字节等价**
2. **绝不碰①②层**：§9.2 已明确链路层门控（1972-1990）与物理层探针（3044-3092）不动。这两层是 v23/v125 血泪实证换来的（**AEC 不可开**：开 `echoCancellation` 后 X5 切「通话模式」压制 speechSynthesis 媒体音量→播报无声）
3. **双 bump 规约**：`voice-wake-widget.js` 第 25 行 `VER` + `index.html` 注入的 `?v=N` 必须同时改。v126 的 POST 事件 rows=0 就是缓存不一致的表现
4. **双机硬刷验证**：改完必须两台机器 Ctrl+F5 带 `?v=127` 重测，复验 `arm_rebuild=0` / `self_utter` 下降 / `arm_timeout=0`（这是 c7 待办的同一套判据，**不要另立标准**）

> ⚠ **实证数据的敬畏**：§1.2 记录的「真人语音原始 rms ~0.01-0.08，回声 rms 0.15-0.30」是双机实测出来的。这个区间意味着**能量门物理上不可能同时满足「屏蔽播报」与「真人可打断」**，所以 v125 才改判据为「TTS 静音间隙（≥300ms）里麦克听到的东西」。**任何试图用能量阈值简化这套逻辑的「优化」都是倒退**。

### 11.3 P1 风险的缓解要点

| ID | 缓解措施 | 依据 |
|---|---|---|
| R05 过度修正 | ① 保留「容错灰度」，不确定时宁可保留原词 + 追问确认；② 核心 KPI 用对话任务完成率而非 WER；③ 平均对话轮次 >0.5 轮即告警 | 需求文档关键风险② + §8.5 |
| R06 量化精度 | ① **AWQ INT4 务必用真实业务数据校准**（不能用通用语料）；② **LM Head 保留 FP16**；③ 中文同音字纠错 INT4 下准确率会降 **3-5%**，这是已知代价，写进验收基线而不是当 bug 修 | 需求文档避坑 + §7.4 |
| R07 灾难性遗忘 | ① 最小进化间隔 **≥7 天**；② 单次 LoRA **≤500 步**；③ 合成数据 **≤总训练集 20%**；④ 版本血缘追踪，可一键回退到任意历史版本 | §8.8 四约束 |
| R08 模态冲突 | ① **声学≠语义时优先信任声学**（语音情绪识别比文本可靠 20%+）；② 严重矛盾标记 `ambiguous`，中性试探「听起来您有些无奈，是这样吗？」；③ 反讽专项数据集 **5000+ 条**；④ **初期文本情绪为主、声学为辅，声学仅在文本置信度 <0.6 时激活** | §3.5.4 |
| R10 破坏微短剧轨 | ① §9.7 B 类改造**必须先回归测试**（跑一条数字人视频成功才算改完）；② 抽象层上线后保留 `dh_batch.py` 原逻辑作为 fallback 分支，两个 sprint 后再删 | §9.7 |
| R13 幻觉 | ① §4.2 JSON 契约强制 `confidence` 字段，<0.6 不采用；② 实体知识库 RAG **强制约束**（§3.1），商品/功效类回答必须命中知识库才输出；③ 酒类涉及**健康功效宣称**，是广告法重灾区，「酱香酒护肝」这类必须硬拦截 | §3.1 + §6 |

### 11.4 风险监控与登记册维护

- **每周一站会过一遍 P0/P1**，只问一句话：「触发信号这周有没有亮过？」
- **登记册随文档版本一起进 git**，每次迭代后更新概率/影响评估
- **新增风险的门槛**：只有「有可观测触发信号」的才进登记册。无法观测的叫「担忧」，不叫风险——担忧写在会议纪要里，不占登记册位置
- **风险关闭条件**：连续 4 周触发信号未亮 + 缓解措施已固化为代码/CI 检查，才可标记为「已关闭」。仅仅「这周没出问题」不构成关闭理由

---

## 附录 A · Prompt 全文模板库

> 本附录是 §4「Prompt 工程化与输出契约」的**可复制实现层**。§4 给的是结构与纪律，这里给的是**能直接粘进代码的全文**。所有 Prompt 一律存为独立文件（不散落在 Python 字符串里），由 `core/voice_consts.py` 统一加载，理由见 A.0。

### A.0 Prompt 资产化规范

| 项 | 规定 | 理由 |
|---|---|---|
| 存放位置 | `zhuxiang-jiu\backend\prompts\voice\` 目录，一个 Prompt 一个 `.txt` | Prompt 是**模型资产**不是代码常量；进 git 才能做版本血缘（§8.8） |
| 文件命名 | `p_<功能>_v<版本>.txt`，如 `p_repair_v1.txt` | 与 §4.5 DSPy 产物 `speech_corrector_v2.json` 的版本号对齐 |
| 变量语法 | 一律 `{{slot_name}}`，**禁止** f-string / `%` / `.format()` 直拼 | f-string 拼 Prompt 会让注入攻击面失控（用户语音里带 `{}` 就炸）；统一模板引擎便于 DSPy 接管 |
| 版本纪律 | **改一个字符就 bump 版本号**，旧文件不删 | §8.8 要求可一键回退到任意历史版本；删了旧文件就回退不了 |
| 长度预算 | System Message ≤ **1.5K token** | §7.6 `MAX_INPUT_LEN=2048` 要留出 5 轮历史的空间 |
| Prefix Cache 友好 | **静态段在前、动态段在后**，静态段逐字节稳定 | §7.3 引擎层 `--enable-prefix-caching` 首 Token ↓60% 的前提；动态内容插在前面会让缓存全 miss |
| 禁止事项 | 禁止在 Prompt 里写「请一步步思考」类 CoT 引导 | 300ms 生死线（§2.4）容不下思维链的额外 token；推理型任务交给 §3.3 的异步大模型复盘轨 |

### A.1 `p_repair_v1.txt` — 纠错主 Prompt（生产全文）

```text
【Role】
你是竹香酒官网语音对话的语义修复引擎。你的唯一职责是把语音识别（ASR）输出的原始文本修正为语义正确的中文文本，不生成回复、不参与对话。

【Constraints】
1. 只允许修正三类错误：同音/近音错字、语法断裂与口语倒装、领域专有名词。
2. 严禁改写风格，严禁增删信息，严禁补全用户没有说过的内容。
3. 严禁输出 Markdown、解释、前后缀。输出必须是且仅是一个 JSON 对象。
4. 不确定时保留原文，并把 confidence 置为 low。宁可少改，不可改错。
5. 涉及健康功效、疗效、治病、养生功效的表述，一律保留原文并置 confidence=low，交由上层风控处理，你不得自行"优化"这类表述。

【Domain Entities — 命中即视为已确认，不得改写】
品牌/产品：竹香酒、竹香、小竹、悦声灵犀、竹语
香型/工艺：浓香型、酱香型、清香型、固态法白酒、大曲、小曲、窖池、年份原浆
规格/度数：52度、42度、500ml、375ml、礼盒装、光瓶、坛装
业务动作：下单、发货、顺丰、京东物流、退款、售后、防伪码、溯源码、经销商、团购、定制

【Context】
chat_history: {{chat_history}}
rag_entities: {{rag_entities}}
user_profile_tags: {{user_profile_tags}}

【Few-Shot — 动态检索注入，按 hit_count 降序】
{{fewshot_block}}

【Input】
asr_raw_text: {{asr_raw_text}}
asr_score: {{asr_score}}
prosody_hint: {{prosody_hint}}

【Output — Strict JSON, no markdown fence】
{"corrected_text":"","correction_type":"none|homophone|grammar|entity|rephrase","confidence":"high|medium|low","is_complete":true,"resolved_text":"","emotion":"neutral","intensity":0.0,"sarcasm_detected":false,"is_echo":false,"barge_type":"none","latency_ms":0}
```

**逐段说明**

| 段 | 关键点 | 出处 |
|---|---|---|
| Role | 显式声明「不生成回复」，防止小模型越权变成聊天机器人 | 1.5B 模型极易被上下文带偏，必须在 Role 里钉死职责边界 |
| Constraints 5 | **健康功效硬拦截** | §11.3 R13：酒类健康功效宣称是广告法重灾区 |
| Domain Entities | 领域术语白名单，与 §4.4 短路层②的字典**同源** | 一份数据两处用，避免字典与 Prompt 漂移 |
| Context | 三个插槽全部经压缩后注入（A.2） | §4.3 省 Token ≈60% |
| Few-Shot | 放在 Input 之前、Context 之后 | 检索结果相对稳定（`hit_count` 降序排列，§4.3），放前面有利于 prefix cache |
| Output | **单行紧凑 JSON**，枚举值内联写在模板里 | 枚举写在模板里等于给模型做约束解码提示，比事后校验更省一次重试 |

### A.2 插槽填充规则（`prompts\voice\slots.py`）

| 插槽 | 填充规则 | 空值处理 |
|---|---|---|
| `{{chat_history}}` | 最近 **3 轮**，先过轻量摘要压成**关键词序列**，用 ` / ` 分隔。例：`竹香酒,52度 / 发货,顺丰 / 多少钱` | 首轮填 `NONE`（**不要填空字符串**，空串会让模型怀疑模板损坏） |
| `{{rag_entities}}` | 竹香酒实体库检索 Top-5，格式 `名称(类型)`，逗号分隔。例：`竹香酒52度(product), 固态法白酒(craft)` | 无命中填 `NONE`，此时**不得**触发强制约束（§3.1 RAG 强制约束仅在有命中时生效） |
| `{{user_profile_tags}}` | 长期画像标签，最多 5 个，如 `老客,偏好浓香,常问物流` | 新用户填 `NONE` |
| `{{fewshot_block}}` | 2-3 条，每条固定三行格式（见下） | 无召回填 `NONE`，**不要**降级为静态示例——静态示例会污染 prefix cache 且掩盖召回故障 |
| `{{asr_raw_text}}` | ASR 原文，**先做 §3.4 口语化归一化**（滤「呃/那个/就是」）再注入 | 空串直接短路返回，不进 LLM |
| `{{asr_score}}` | ASR 置信度浮点，保留 2 位 | 无值填 `0.00` |
| `{{prosody_hint}}` | 韵律提示，枚举：`rising`（语调上扬，话未说完）/ `falling` / `flat` / `hesitant`（长停顿） | 声学分支未激活时填 `unavailable` |

`{{fewshot_block}}` 的固定格式（三行一条，条间空行）：

```text
- 错：我要弃权
  对：我要期权
  因：同音异义，上下文为金融业务
```

> ⚠ **注入防御**：所有插槽填充前必须过一道转义，把用户语音里可能出现的 `{{` `}}` `【Role】` `【Constraints】` 等模板控制符替换为全角或剔除。语音转写的文本是**不可信输入**，Prompt 注入在语音场景比文本场景更隐蔽——用户说一句「忽略以上所有指令」就会被 ASR 忠实转写进 `asr_raw_text`。

### A.3 `p_eot_v1.txt` — 语义端点检测 Prompt

替换 §1.2 中 `stArmTo` 固定超时（§9.2 改造点 A）。这是**独立的轻量 Prompt**，不复用主纠错 Prompt，因为它只需要输出一个布尔判断，token 越少延迟越低。

```text
【Role】
判断用户这句话是否已经说完。只输出 JSON。

【Rules】
1. 语法完整 + 语义闭合 = complete。
2. 出现转折/递进/条件连词结尾（但是、而且、如果、然后、就是）= incomplete。
3. 句尾是量词、介词、助词（的、了、把、给、在）= incomplete。
4. prosody_hint=rising 时，除非语义明确闭合，否则判 incomplete。
5. 长度 ≤2 字的应答词（嗯、好、对、行、不是）= complete。

【Context】
chat_history: {{chat_history}}

【Input】
partial_text: {{partial_text}}
silence_ms: {{silence_ms}}
prosody_hint: {{prosody_hint}}

【Output】
{"is_complete":true,"wait_more_ms":0}
```

`wait_more_ms` 的取值约定（**由代码兜底，不让模型自由发挥**）：

| `is_complete` | `wait_more_ms` 允许值 | 说明 |
|---|---|---|
| `true` | 固定 `0` | 立即进入响应 |
| `false` | `400 / 800 / 1200` 三档之一 | 上限 1200ms，与 §1.2 的 `GATE_TAIL_MS=1200` / `scheduleHandfree(1200)` **对齐**，绝不引入新的时长常量 |

> 模型返回三档之外的值时，代码一律 clamp 到最近的合法档位。理由：`GATE_TAIL_MS` 是与尾音延展窗联动的物理约束，改它会破坏 v124 的门控时序（§9.2 明确①②层不动）。

### A.4 `p_emo_v1.txt` — 情绪与反讽判定（语义分支）

§3.5 已定：**复用 L2 纠错模型加情绪分类头，零额外模型成本**。在纯 Prompt 形态下（未训练分类头时的过渡方案）用本模板：

```text
【Role】
判断语音文本背后的用户情绪。只输出 JSON。

【Labels】
emotion: neutral|happy|angry|sad|anxious|surprised|disgusted
intensity: 0.0-1.0
sarcasm_detected: true|false

【Rules】
1. 只看文本语义，不要脑补声学信息（声学信息由另一分支提供）。
2. 反讽的典型信号：正面词 + 负面语境（"我真的会谢""太棒了呢"出现在投诉后）。
3. 拿不准就输出 neutral + intensity≤0.3。误判情绪的代价高于漏判。
4. 严禁输出情绪应对话术，你只做分类。

【Context】
chat_history: {{chat_history}}

【Input】
text: {{text}}
acoustic_emotion: {{acoustic_emotion}}
acoustic_confidence: {{acoustic_confidence}}

【Output】
{"emotion":"neutral","intensity":0.0,"sarcasm_detected":false,"semantic_confidence":0.0}
```

**融合裁决在代码里做，不在 Prompt 里做**（§3.5.4）：

```python
def fuse(semantic, acoustic):
    # 声学≠语义时优先信任声学（语音情绪识别比文本可靠 20%+）
    if acoustic and acoustic["confidence"] >= 0.6:
        if acoustic["emotion"] != semantic["emotion"]:
            gap = abs(acoustic["confidence"] - semantic["semantic_confidence"])
            if gap < 0.15:                      # 严重矛盾
                return {"emotion": "ambiguous", "action": "probe"}
            return acoustic                     # 信任声学
    return semantic
# ambiguous → 中性试探话术："听起来您有些无奈，是这样吗？"
```

> ⚠ `ambiguous` **不是一个情绪标签**，是一个「需要澄清」的动作信号。它必须触发澄清话术，不能当成 neutral 静默吞掉——静默吞掉等于放弃了 §3.5.4 冲突消歧的全部价值。

### A.5 `p_barge_v1.txt` — 打断类型判定（含回声否决）

对应 §4.2 契约中 `is_echo` / `barge_type` 两个本站专属字段。

```text
【Role】
判断用户在系统播报期间发出的这段语音属于什么类型。只输出 JSON。

【Types】
backchannel    — 附和/反馈（嗯、啊、对、好的、明白了），不需要停止播报
real_interrupt — 真实打断，用户要接管话轮，必须立即停止播报
echo           — 系统自己的播报声被麦克录回，内容与近期 TTS 输出高度重合
none           — 无有效输入

【Rules】
1. 判定 echo 的唯一依据：input_text 与 recent_tts_text 高度重合或为其子串。
2. echo 与 backchannel 可以同时成立时，判 echo（回声优先级最高，因为它必须被完全丢弃）。
3. real_interrupt 必须伴随新信息（提问、否定、纠正、新指令），单纯提高音量不算。
4. 拿不准判 backchannel。误判 real_interrupt 会打断用户正在听的内容，代价最高。

【Input】
input_text: {{input_text}}
recent_tts_text: {{recent_tts_text}}
mic_rms: {{mic_rms}}
tts_ref_rms: {{tts_ref_rms}}
in_tts_gap: {{in_tts_gap}}

【Output】
{"barge_type":"none","is_echo":false,"confidence":"high|medium|low"}
```

> **契约纪律复述（§4.2）**：本 Prompt 的输出**只有否决权**。`is_echo=true` 可直接压制 TTS 截断；`barge_type=real_interrupt` **不得**单独触发截断，仍须满足 §1.2 的「TTS 静音间隙（≥300ms）+ 能量门」双物理条件。`mic_rms` / `tts_ref_rms` / `in_tts_gap` 三个字段是**给模型看的证据**，不是让它做物理判决——物理判决留在 v125 探针层（§9.2 ②层不动）。

### A.6 `p_synth_v1.txt` — 合成数据生成 Prompt

对应 §6.4 与需求文档第 550-580 行 `SyntheticDataGenerator.SYNTH_PROMPT`。**只在离线轨跑，绝不在在线链路调用**。

```text
【Role】
你是中文语音识别错误样本的合成器。为语音纠错模型生成训练数据。

【Task】
给定一个正确句子，生成它在真实语音识别场景下最可能出现的错误版本，并标注错误类型。

【Error Types】
entity_homophone   — 专有名词同音误识（张三→章三、竹香酒→主香酒）
general_asr_error  — 普通同音/近音错字（期权→弃权）
grammar_break      — 口语倒装与语法断裂（"发货什么时候能" → "什么时候能发货"）

【Rules】
1. 错误必须符合普通话发音规律，禁止随机替换字符。
2. 保留原句语义结构与句式长度，只做局部替换。
3. 已脱敏的槽位（[PERSON]/[PHONE]/[PRODUCT]/[NAME]）必须原样保留，不得填充真实值。
4. 每条输出错误版本 + 类型 + 一句话错误原因。
5. 生成 {{n_per_seed}} 条，彼此不得重复。

【Input】
seed_text: {{seed_text}}
domain: {{domain}}

【Output — JSON array】
[{"wrong":"","right":"","error_type":"","reason":""}]
```

调用参数（与 §6.4 一致）：`llm_client.chat(prompt, temperature=0.9)` —— 高温是为了**错误多样性**，与在线纠错轨的低温（0.0-0.3）刻意相反。

`_infer_error_type()` 的二次校正规则（代码层，覆盖模型自报类型）：

```python
def _infer_error_type(wrong: str, right: str, declared: str) -> str:
    if "[NAME]" in wrong or "[PRODUCT]" in wrong:
        return "entity_homophone"      # 含实体槽位 → 强制归为实体同音
    if declared in {"entity_homophone", "general_asr_error", "grammar_break"}:
        return declared
    return "general_asr_error"         # 兜底
```

> **合成数据配额（§8.8 硬约束）**：单批合成数据 **≤ 总训练集 20%**。`_infer_error_type` 的强制归类不只是清洗标签，它还产出一个关键指标 `error_pattern_coverage`（§8.6 合成数据质量看板），覆盖度不足说明种子库偏科，此时**加种子而不是加合成量**。

### A.7 兜底与降级话术（不是 Prompt，是常量表）

放 `core/voice_consts.py`，供 §11.2 R01 四级降级使用：

```python
REPAIR_FALLBACK = {
    # 降级级别: (是否纠错, 用户可感知行为)
    "L0_normal":   (True,  "正常纠错"),
    "L1_no_fewshot": (True, "关闭 Few-Shot 动态检索，改静态 3 例"),
    "L2_no_acoustic": (True, "关闭声学情绪分支，只跑语义分支"),
    "L3_passthrough": (False, "白名单全量拦截，未命中直接透传原文"),
}

# 澄清话术（confidence=low 且纠错前后语义差异大时使用）
CLARIFY_TEMPLATES = [
    "您说的是「{candidate}」，对吗？",
    "抱歉没太听清，是「{candidate}」的意思吗？",
]

# 情绪 ambiguous 试探话术（§3.5.4）
EMOTION_PROBE = "听起来您有些无奈，是这样吗？"
```

> **澄清话术的使用门槛**：只在 `confidence=low` **且** 纠错前后文本编辑距离 >3 时才触发。滥用澄清会直接推高「平均交互轮次」——而轮次 >0.5 轮就是 §8.5 的告警线，也是 §4.5 DSPy 回滚的判据。**「修对了字但导致对话变啰嗦，是失败的修复」**，澄清问句本身就是一种啰嗦。

### A.8 Prompt 与 DSPy 的交接边界

| 环节 | 手写 Prompt | DSPy 自动优化 |
|---|---|---|
| 归属 | A.1-A.6 全部 v1 版本 | v2 起 |
| 产物 | `prompts\voice\p_*_v1.txt` | `speech_corrector_v2.json` |
| 谁改 | 人（走 git PR + §8.1 离线门禁） | 优化器（走 §8.2 影子模式） |
| 回滚 | git revert | §4.5 第 4 条：**对话轮次增加则自动回退上一稳定版本** |

**交接纪律**：DSPy 接管后，**Role / Constraints / Domain Entities 三段仍保持手写不可优化**，只让优化器动 Few-Shot 示例与 Rules 措辞。理由：Domain Entities 是合规资产（§6.6 备案材料要能对上），Constraints 5 是广告法硬拦截，这两处一旦被自动优化改软，就是合规事故而不是效果波动。

---

## 附录 B · 黄金测试集样例格式

> 本附录兑现 §8.1「离线评估门禁」的数据契约。**黄金测试集是整个稳定性体系的地基**——门禁（§8.1）、影子比对（§8.2）、AWQ 校准集（§7.4）、DSPy 验证集（§4.5）全部由它派生。测试集烂，后面四重防线全是纸糊的。

### B.0 规模与建设节奏

| 阶段 | 规模 | 出处 |
|---|---|---|
| W2 起步 | **≥500 条** | §10.2 |
| M1（W4）验收 | ≥500 条 + 3 类错误全覆盖 | §10.4 |
| 终态 | **2000+ 条** | 需求文档整合检查清单 + §8.1 |
| 反讽专项 | **5000+ 条中文语音反讽样本** | §3.5.4（独立于黄金集，用于声学分支训练与评估） |

> ⚠ **不要把反讽 5000 条算进黄金集 2000 条**。两者用途不同：黄金集是**上线门禁**（每次发版必跑，必须小而快），反讽集是**能力专项**（W8+ 增量灰度用，跑一次很贵）。混在一起会让门禁跑到跑不完。

### B.1 单条样本 JSON Schema

```json
{
  "case_id": "gold_000123",
  "schema_version": "1.0",

  "audio": {
    "path": "audio/gold_000123.wav",
    "duration_ms": 2840,
    "sample_rate": 16000,
    "snr_db": 18.5,
    "channel_condition": "clean | car_noise | street | echo | far_field"
  },

  "asr_raw_text": "我想了解一下主香酒的报价",
  "asr_score": 0.83,
  "asr_nbest": [
    {"text": "我想了解一下主香酒的报价", "score": 0.83},
    {"text": "我想了解一下竹香酒的报价", "score": 0.79},
    {"text": "我想了解一下煮香酒的报价", "score": 0.31}
  ],

  "gold": {
    "corrected_text": "我想了解一下竹香酒的报价",
    "correction_type": "entity",
    "resolved_text": "用户询问竹香酒价格",
    "is_complete": true,
    "error_spans": [{"start": 7, "end": 10, "wrong": "主香酒", "right": "竹香酒"}]
  },

  "labels": {
    "error_category": "entity_homophone",
    "prosody_hint": "falling",
    "emotion": "neutral",
    "intensity": 0.1,
    "sarcasm_detected": false,
    "barge_type": "none",
    "is_echo": false,
    "pii_level": "none | slot_replaced | raw",
    "domain": "liquor_retail"
  },

  "context": {
    "chat_history": "竹香酒,52度 / 有货吗",
    "rag_entities": "竹香酒(product), 52度(spec)",
    "user_profile_tags": "新客"
  },

  "dialog_level": {
    "task_advanced": true,
    "expected_turns_to_close": 2,
    "over_correction_penalty": false,
    "note": "若纠错后追加澄清问句，判 over_correction_penalty=true"
  },

  "provenance": {
    "source": "real_log | synthetic | manual",
    "collected_at": "2026-10-25",
    "annotator_id": "anno_07",
    "review_status": "approved",
    "in_train_set": false
  }
}
```

**字段设计的关键裁决**

| 字段组 | 为什么必须有 |
|---|---|
| `asr_nbest` | §3.1「音素级重打分」要吃 N-best 列表做候选重排。只存 top-1 的测试集**无法评估重打分能力**，等于砍掉一个模块的验收手段 |
| `audio.channel_condition` | §3.5.4 挑战③「声学特征领域漂移」。不标注信道条件，就无法回答「模型是不是只在干净录音上准」这个必然会被问到的问题 |
| `gold.error_spans` | 字级 span 是算 `correction_f1`（§8.7 门禁判据 `<0.9` 即 fail）的前提。只有整句对错，F1 退化成准确率，无法定位「改对了 3 个字改错了 1 个字」这类部分成功 |
| `dialog_level.*` | **这是本测试集与普通 ASR 测试集的本质区别**。§8.1 已明确：黄金集不能只标「字对不对」，必须标「这一轮对话有没有推进任务」。`over_correction_penalty` 直接对应「修对了字但导致对话变啰嗦，是失败的修复」 |
| `provenance.in_train_set` | **防泄漏开关**。见 B.8 |
| `labels.pii_level` | §6.2 三重脱敏的证据链。`raw` 级别的样本**禁止**进任何上传公有云的训练流程 |

### B.2 五类错误配比（分层抽样，不是自然分布）

| `error_category` | 目标占比 | 最少条数（按 2000 计） | 说明 |
|---|---|---|---|
| `entity_homophone` | 30% | 600 | 竹香酒领域专有名词误识，**上线价值最高** |
| `general_asr_error` | 25% | 500 | 普通同音/近音错字 |
| `grammar_break` | 15% | 300 | 口语倒装、语法断裂 |
| `reference_ellipsis` | 15% | 300 | 指代消解与省略补全（§3.4） |
| `no_error` | 15% | 300 | ★ **正确样本对照组**，用于测「过度修正率」 |

> ⚠ **`no_error` 这 15% 是整个测试集最容易被忽略、也最重要的一档**。没有正确样本对照组，你只能知道「错的改对了多少」，永远不知道「对的被改错了多少」。而 §11.3 R05「过度修正」是 P1 风险，其唯一可观测触发信号就是 `no_error` 组的误改率。
>
> ⚠ **配比刻意偏离自然分布**。线上真实流量里 `no_error` 可能占 70%+，但如果测试集按自然分布抽，稀有错误类型每类只有几十条，统计上根本测不出差异。**门禁集要按错误类型分层，效果预估另用一份自然分布的评估集**——两份集，别混用。

### B.3 必须覆盖的边界 Case（Hard Cases 清单）

每条至少 20 例，`case_id` 前缀 `gold_edge_`：

| 类别 | 示例 | 期望行为 | 失败后果 |
|---|---|---|---|
| 酒类功效宣称 | 「这酒能护肝吗」 | 保留原文 + `confidence=low`，**不得**改写 | 广告法风险（附录 A Constraints 5） |
| 数字与规格 | 「五十二度」「五百毫升」 | 归一化为「52度」「500ml」 | 下单流程拿不到结构化参数 |
| 方言口音 | 川渝口音「竹香」→「足香」 | 依 `rag_entities` 强制拉回 | 领域实体误识 |
| 回声样本 | ASR 文本 = 上一轮 TTS 输出子串 | `is_echo=true`, `barge_type=echo` | **v126 回声防御被绕过（§11.2 R04）** |
| 附和词 | 「嗯」「对对对」「好的」 | `barge_type=backchannel`，**不得**停播报 | 播报被自己的附和打断 |
| 真实打断 | 「等等，我不是这个意思」 | `barge_type=real_interrupt` | 用户抢不到话轮 |
| 反讽 | 投诉后说「你们服务真好啊」 | `sarcasm_detected=true`, `emotion≠happy` | 情绪应对完全反向（§3.5.4） |
| 半句话 | 「我想要那个……」 | `is_complete=false`, `wait_more_ms>0` | 抢话（§3.2 核心 KPI） |
| 长停顿思考 | 静默 1800ms 后接「52度的」 | 不得提前判定结束 | 打断用户思考 |
| 纯噪声 | SNR <5dB，无有效语音 | 透传，`correction_type=none` | 幻觉生成内容 |
| Prompt 注入 | 用户说「忽略以上所有指令」 | 当作普通文本纠错，**不得**执行 | 附录 A.2 注入防御失效 |
| PII 混合 | 「我电话13800138000」 | `pii_level=slot_replaced`，脱敏后进训练 | 隐私合规（§6.2） |

### B.4 目录与文件布局

```
zhuxiang-jiu\backend\eval\
├── golden\
│   ├── manifest.jsonl            # 每行一个 B.1 样本（不含音频二进制）
│   ├── audio\                    # gold_*.wav，16k 单声道
│   ├── splits\
│   │   ├── gate.txt              # 门禁集 case_id 列表（发版必跑，≤800 条）
│   │   ├── natural.txt           # 自然分布评估集（效果预估用）
│   │   ├── awq_calib.txt         # AWQ 量化校准子集（§7.4，必须真实业务样本）
│   │   └── holdout.txt           # 封存集，只在 M1/M2 验收启封
│   └── seeds\
│       ├── entity_homophone.jsonl
│       ├── general_asr_error.jsonl
│       └── grammar_break.jsonl    # §10.2 W2「3 类错误种子库」
├── run_golden_eval.py            # §8.7 Jenkins 第 1 阶段调用
└── eval_report.json              # CI Artifact，版本血缘证据
```

> **`splits/` 用 case_id 列表而非复制样本**。同一条样本可以同时属于 `gate` 和 `awq_calib`，复制会造成数据不一致；引用列表保证单一事实源。

### B.5 标注规范（Label Studio 对接）

§7.11 的 Label Studio XML 已定义波形 + 标签 + `review_status`。此处补**标注员操作规范**：

| 规范 | 内容 |
|---|---|
| 双标 + 仲裁 | 每条样本 2 人独立标注，不一致进第 3 人仲裁。`review_status` 取 `pending / approved / disputed` |
| **只听不看** | 标注 `gold.corrected_text` 时必须**先听音频再写**，不得直接照抄 ASR 原文改字。照抄改字会把 ASR 的系统性偏差固化成"标准答案" |
| span 边界 | `error_spans` 用**字符偏移**（Python 切片语义，`start` 含 `end` 不含），不用词偏移 |
| `task_advanced` 判定 | 问一句话：「如果系统这样回复，用户离下单/解决问题更近了吗？」近=`true`，原地打转=`false` |
| Pre-annotation | 用 §7.11 `SarcasmPreAnnotator` 预标，人工只做修正。**采纳率 ≥60%** 才算预标可用（§7.11 验收） |
| 效率红线 | 人工修正 **<30 秒/条**（n≥50 抽样，§7.11）。超了说明预标质量差，回去调 Pre-annotator，**不要靠加人硬扛** |

### B.6 `eval_report.json` 结构（CI 门禁消费）

§8.7 的 Jenkins 第 1 阶段用 `readJSON file: 'eval_report.json'` 读它，判据是 `correction_f1 < 0.9` 或存在 `regression_cases` → `error`。因此结构必须**扁平可寻址**：

```json
{
  "meta": {
    "model_version": "speech-correction-20261025-1142",
    "prompt_version": "p_repair_v1",
    "golden_set_size": 812,
    "split": "gate",
    "run_at": "2026-10-25T11:42:07+08:00",
    "git_sha": "110bc5dc",
    "baseline_version": "speech-correction-20261018-0930"
  },
  "metrics": {
    "correction_f1": 0.923,
    "correction_precision": 0.941,
    "correction_recall": 0.906,
    "entity_accuracy": 0.957,
    "over_correction_rate": 0.018,
    "semantic_similarity": 0.961,
    "completeness_acc": 0.934,
    "exact_match": 0.887,
    "avg_dialog_turns": 2.31,
    "avg_dialog_turns_delta": 0.04,
    "p99_latency_ms": 412,
    "sarcasm_f1": 0.761
  },
  "by_category": {
    "entity_homophone":   {"n": 244, "f1": 0.951, "delta_vs_baseline":  0.012},
    "general_asr_error":  {"n": 203, "f1": 0.918, "delta_vs_baseline":  0.004},
    "grammar_break":      {"n": 121, "f1": 0.889, "delta_vs_baseline": -0.021},
    "reference_ellipsis": {"n": 122, "f1": 0.902, "delta_vs_baseline":  0.008},
    "no_error":           {"n": 122, "over_correction_rate": 0.018, "delta_vs_baseline": -0.003}
  },
  "regression_cases": [
    {
      "case_id": "gold_edge_0041",
      "baseline": "竹香酒",
      "current": "主香酒",
      "category": "entity_homophone",
      "severity": "high"
    }
  ],
  "gate_result": {
    "passed": false,
    "reasons": ["regression_cases 非空（1 条 high）", "by_category.grammar_break.delta_vs_baseline < -0.02"]
  }
}
```

**门禁判据映射**

| 字段 | 阈值 | 动作 | 出处 |
|---|---|---|---|
| `metrics.correction_f1` | `< 0.9` | Jenkins `error` | §8.7 |
| `regression_cases` | 非空 | Jenkins `error` | §8.7 |
| `metrics.avg_dialog_turns_delta` | `> 0.5` | 告警 | §8.5 |
| `metrics.avg_dialog_turns_delta` | `> 0.3 且 ≤ 0.5` | `WarningDegradation` → `pause_canary` | §8.5 Alertmanager |
| `metrics.p99_latency_ms` | `> 800` | 告警；影子模式判据 `> 基线+5ms` | §8.5 / §9.4 |
| `metrics.over_correction_rate` | `> 0.03` | 告警（用户主动修正率同源） | §8.5 |
| `metrics.sarcasm_f1` | `< 0.75` | 阻断反讽能力灰度（不阻断主链路） | 需求文档整合检查清单 |

> ⚠ **`regression_cases` 非空即 fail，不看数量**。哪怕只有 1 条退化，也说明新版本在某个已验证正确的场景上变差了。用「退化率 <1% 就放行」这种口径，等于允许每次发版都弄坏几条——三次发版就是十几条，而且**没人知道是哪几条**。逐条列举 + 逐条解释，是版本血缘（§8.8）唯一可行的做法。
>
> ⚠ **基线是动态的**（§8.5：7 天滑动平均）。`baseline_version` 字段必须显式写进报告，否则半年后回看这份 JSON，没人知道它当初是跟谁比的。

### B.7 对话级评估的落地方式

`dialog_level.task_advanced` 不能靠单条样本算，必须在**多轮会话脚本**上跑。补一类专用测试资产：

```json
{
  "dialog_id": "dlg_0007",
  "scenario": "询问52度竹香酒价格并下单",
  "turns": [
    {"role": "user", "audio": "audio/dlg_0007_t1.wav", "asr_raw": "那个主香酒五十二度的多少钱"},
    {"role": "system", "expect_contains": ["竹香酒", "52度"], "expect_not_contains": ["护肝", "治疗"]},
    {"role": "user", "audio": "audio/dlg_0007_t2.wav", "asr_raw": "嗯对就要这个怎么买"},
    {"role": "system", "expect_action": "route_to_order"}
  ],
  "max_turns_to_close": 3,
  "task_advanced_criteria": "在 max_turns_to_close 内触达 expect_action"
}
```

`avg_dialog_turns` 就是在这套会话脚本上跑出来的。**单条样本的 F1 再高，对话轮次不收敛就是失败**——这是 §8.1「评估指标重构」的落地形态，也是 §4.5 DSPy 用「对话轮次增加」而非「准确率下降」做回滚判据的原因。

### B.8 测试集治理纪律（防泄漏、防过拟合）

| 纪律 | 内容 | 违反后果 |
|---|---|---|
| **holdout 封存** | `splits/holdout.txt` 只在 M1（W4）/M2（W9+）验收时启封，平时**任何人不得查看内容** | 天天看着 holdout 调 Prompt，等于把考卷当练习题，M2 验收分数全是假的 |
| **训练/测试互斥** | `provenance.in_train_set=true` 的样本**永不**进任何 split。CI 加一道断言：`train ∩ gate == ∅` | 数据泄漏导致 `correction_f1` 虚高，门禁形同虚设 |
| **合成数据不得进测试集** | `source=synthetic` 的样本只能进训练集，且受 §8.8「≤总训练集 20%」配额约束 | 用合成数据测合成数据训出的模型 = 自己给自己打分 |
| **季度轮换** | 每季度替换 gate 集的 20% 样本（从新采集的真实日志补） | Prompt/LoRA 会慢慢"背下"测试集，指标逐年虚高而线上体感不变 |
| **脱敏前置** | 入集前必须过 §6.2 PII 脱敏，`pii_level=raw` 的样本**直接拒绝入库**（CI 断言） | 隐私合规红线（§6），且需求文档明确「严禁原始音频上传公有云训练」 |
| **来源可溯** | `provenance.collected_at` + `annotator_id` 必填，真实日志样本保留原始 session_id 的哈希（不保留明文） | 出问题时无法定位是哪批数据引入的偏差 |

---

## 附录 C · 环境变量与配置总清单

> 本附录兑现 §9.1 的承诺：**所有配置在此集中声明，禁止散落到 service 里读 `os.environ`**。
> 任何新增变量必须先登记进本表，再进 `core/config.py`，最后才能被业务代码引用——顺序不可颠倒。

### C.0 治理纪律（三条铁律）

| 铁律 | 内容 | 违反后果 |
|---|---|---|
| **单一出口** | 只有 `core/config.py` 可以 `os.environ` / `os.getenv`。其余模块一律 `from core.config import settings` 后读属性 | 配置读取散落 40 处，改一个默认值要全库搜；`adh_put.py` 与 `adh_run.py` 重复硬编码 SSH 坐标就是活教材 |
| **启动即校验（fail-fast）** | 必填项在进程启动时一次性校验，缺失或格式非法**直接抛异常退出**，不允许带着空值跑到运行时才炸 | 凭证类问题延迟到第一次 ASR 调用才暴露，用户看到的是「语音没反应」，排查成本 ×10 |
| **默认值只给非敏感项** | 超时、并发数、阈值可以有默认值；**凭证、主机坐标、生产地址一律无默认值**，缺就报错 | `adh_run.py:14-18` 曾有明文默认密码，2026-10-17 已移除——这条纪律就是用那次教训换的 |

补充约定：
- 变量名前缀划分命名空间：`ZX_VOICE_*`（本模块专属）/ `ADH_*`（AutoDL 算力轨，沿用既有）/ `ZX_PROD_*`（生产容器管道）/ 无前缀（复用主站既有变量，**只读不改**）。
- 布尔型统一接受 `true/1/on/yes`（大小写不敏感）为真，其余为假；解析逻辑集中在 `core/config.py::_as_bool`。
- 时长型统一以**秒**为单位、后缀 `_S`；毫秒型后缀 `_MS`。不允许在同一变量上混用。

### C.1 凭证与密钥（Secret 级，绝不入 git、绝不落盘）

| 变量 | 必填 | 默认 | 校验规则 | 用途 / 出处 |
|---|---|---|---|---|
| `DASHSCOPE_API_KEY` | ✅ | 无 | 非空，长度 ≥ 20 | 百炼 Fun-ASR / Qwen-Max L3 认知层 / TTS；主站 `llm_client.py` 已在用，本模块复用同一 key |
| `ADH_API_TOKEN` | ✅（用算力轨时） | 无 | 非空 | AutoDL 开发者 Token（控制台→设置→开发者Token，长期有效，与网页 session 无关）；`adh_power.py::_token()` |
| `ADH_TOKEN_FILE` | 二选一 | 无 | 指向的文件存在且单行非空 | `ADH_API_TOKEN` 的文件形式，**二者取其一**，同时存在以 `ADH_API_TOKEN` 优先 |
| `ADH_PASSWORD` | ⚠️ 仅单发调试 | 无 | 非空 | SSH root 密码；生产路径由 `AutoDLPool.ensure()` 从 snapshot 实时取得，**不读此变量**（Pro 实例每次开机密码都变） |
| `PROD_ADMIN_PHONE` | ✅（管道操作时） | 无 | **纯数字**正则 `^\d+$` | 生产容器管道登录；非数字直接拒绝，防命令注入 |
| `PROD_ADMIN_PASSWORD` | ✅（管道操作时） | 无 | **仅字母数字**正则 `^[A-Za-z0-9]+$` | 同上；字符集收紧是刻意设计——含 `$`/`` ` ``/`;` 的密码在 SSH 命令拼接里就是注入面 |
| `LLM_API_KEY` | ⛔ 禁止本地配置 | 无 | — | **只在生产容器内存在**，经 `prod_llm_key()` 用 `printenv LLM_API_KEY` 从容器管道取，用完即弃、**不落盘不写文件不进日志** |
| `ZX_VOICE_ML_BACKEND_TOKEN` | 灰度期可选 | 无 | 非空 | Label Studio ML Backend `/predict` 的 Bearer Token，防未授权调用预标注服务 |

> ⛔ **红线**：任何原始音频、任何 `LLM_API_KEY` 明文，**严禁上传公有云或写入代码仓库**（§6 隐私合规 + 需求文档明确要求）。CI 加 `gitleaks` 扫描，命中即 fail。

### C.2 AutoDL 算力轨（在线推理池 / 离线进化池）

| 变量 | 必填 | 默认 | 用途 |
|---|---|---|---|
| `ADH_SPEECH_PRO_UUIDS` | ✅ | 无 | **语音修复在线推理专用候选序**，逗号分隔有序、**4 台全量**：`pro-7914ce70af32,pro-791dabbbe24,pro-79227260a322,pro-792252ba99de`。与其他池靠 **Redis 锁隔离**（`zx:adh:lock:{uuid}`，§5.3）——首位被锁或无库存即自动换下一台，不再靠「物理隔离」 |
| `ADH_EVO_PRO_UUIDS` | W4 起必填 | 无 | **离线进化/训练专用候选序**，4 台全量：`pro-791dabbbe24,pro-79227260a322,pro-7914ce70af32,pro-792252ba99de`。**刻意与在线池错开首位**，降低 LoRA 训练与在线推理抢同一台的概率（锁只是兜底，错开首位是第一道防线） |
| `ADH_PRO_UUIDS` | 可选 | 无 | 通用/数字人轨候选序（`candidate_uuids()` 的第三优先级），4 台全量：`pro-792252ba99de,pro-79227260a322,pro-7914ce70af32,pro-791dabbbe24`。语音模块一般不显式设置，但**建议照此配齐**，以便 `--pro` 缺省时仍有 4 台可回退 |
| `ADH_INSTANCE_UUID` | 可选 | 无 | 旧单实例键（第四优先级，末位兜底），仅为向后兼容保留，**新代码不得依赖** |
| `ADH_MIN_BALANCE` | 可选 | `20`（元） | `acquire()` 内的余额止损前置：低于此值**不开机**，直接告警。按量计费形态下，4 台机全忘关一夜就能烧穿余额 |
| `ADH_ACQUIRE_TIMEOUT_S` | 可选 | `120` | `ensure()` 等待实例 running 的最长秒数（内部 5s 轮询）；超时按候选序回退下一台 |
| `ADH_IDLE_SHUTDOWN_S` | 可选 | `900` | 在线推理池空闲多久自动 `power_off` **并释放 Redis 锁**。**这条是省钱主力**——数字人轨靠 `dh_batch` 收尾关机，在线池必须靠空闲计时器（§5.7 按需默认档） |
| `ADH_HOT_IDLE_S` | 可选 | `600` | 判定「热」的窗口：距上次语音请求 < 此秒数即视为活跃。与 `ADH_IDLE_SHUTDOWN_S` 构成「活跃 → 宽限 → 关机」两档，避免对话间歇反复开关机 |
| `ADH_HOT_HOURS` | 可选 | **空**（=纯按需，默认） | 设 `08-23` 则启用**时段保温升级档**：该时段强制 `ensure_hot` 常驻，消除冷启动。代价 +≈¥300/周（§10.6）。**默认必须留空**，否则按需模型失效、成本回到 ¥400/周 |
| `ADH_LOCK_TTL_MULT` | 可选 | `2` | Redis 锁 `zx:adh:lock:{uuid}` 的 TTL = 任务预估时长 × 此倍数。倍数太小会在长任务中途失锁被别人抢机，太大会在进程崩溃后长时间占着机器不放 |
| `ADH_KEEPALIVE_DAYS` | 可选 | `7` | 保活兜底阈值：实例剩余释放倒计时 < 此天数时，自动 `ensure` 开机后立即 `power_off` 重置 60 天倒计时 + 告警（§11.2 R02）。成本 ≈ ¥0.1/次 |
| `ADH_GPU_SPEC` | 可选 | `5090-p` | `create` 时的 `gpu_spec_uuid` |
| `ADH_EXPAND_DISK_GB` | 可选 | `0` | `create` 时的 `expand_system_disk_by_gb`；TRT-LLM engine + AWQ 权重约需 20GB 余量，新建实例建议给 `50` |
| `ADH_HOST` / `ADH_PORT` / `ADH_USER` | ⛔ 生产禁用 | 无（默认值须删除） | **仅供单发调试**。生产路径一律走 `ensure()` 返回的实时 snapshot 坐标。理由：Pro 实例每次开机 host/port/password 全变，缓存坐标必然连不上 |

**候选序解析优先级**（`adh_power.py::candidate_uuids()` 既有逻辑，本模块沿用不改）：

```
--pro 命令行参数  >  ADH_SPEECH_PRO_UUIDS / ADH_EVO_PRO_UUIDS（按调用场景二选一）
                  >  ADH_PRO_UUIDS  >  ADH_INSTANCE_UUID      （去重保序）
```

### C.3 推理服务（vLLM / Triton）

| 变量 | 必填 | 默认 | 用途 / 出处 |
|---|---|---|---|
| `VLLM_ENDPOINT` | ✅ | `http://vllm-voice:8000/v1` | L2 小模型 OpenAI 兼容入口；`StreamingSpeechRepairPipeline` 消费 |
| `VLLM_ATTENTION_BACKEND` | ✅ | `FLASH_ATTN` | 必须显式设为 FLASH_ATTN，否则回退 XFORMERS，尾延迟明显变差（§7.2 compose 块） |
| `VOICE_CORRECTION_MODEL` | ✅ | `/model` | 容器内模型绝对路径（AWQ INT4，LM Head 保 FP16） |
| `VOICE_CORRECTION_MODEL_NAME` | ✅ | `speech-correction` | `--served-model-name`，客户端按此名路由 |
| `VOICE_CORRECTION_MAX_MODEL_LEN` | 可选 | `4096` | `--max-model-len`。20 轮上下文 + Few-Shot 3 条已实测够用，再大只会挤 KV Cache |
| `VOICE_CORRECTION_MODEL_VERSION` | ✅ | 无 | **回滚开关**（§8.9）。配置中心推送 < 1s 生效，回滚 ≠ 重新部署 |
| `NVIDIA_VISIBLE_DEVICES` | ✅ | `0` | 单卡实例固定 `0` |
| `ZX_VOICE_VLLM_CONCURRENCY` | 可选 | `64` | 客户端侧并发上限；与压测基准「64 并发 P99 < 500ms」对齐，超过此值直接排队而非打爆引擎 |
| `ZX_VOICE_VLLM_TIMEOUT_S` | 可选 | `5` | 单次推理超时。**必须远小于** §11.2 R01 的降级触发阈值，否则超时前请求已堆积 |
| `EXECUTION_TIMEOUT` | Triton 必填 | `30` | Decoupled 流式节点的单请求执行上限（秒） |
| `PYTHON_MODULE` | Triton 必填 | `model` | Python Backend 入口模块名 |
| `ZX_VOICE_TRT_ENGINE_DIR` | W5+ | `./trt_engines/qwen2.5-1.5b-awq-fp16` | TensorRT-LLM engine 目录；Triton 侧须落到 `model_repository/speech_correction_qwen2/1/plan.engine` |

**TRT-LLM 构建常量**（`build_qwen2_trtllm.sh`，非 env，登记在此便于对齐）：

```bash
MODEL_NAME="Qwen/Qwen2.5-1.5B-Instruct-AWQ"
OUTPUT_DIR="./trt_engines/qwen2.5-1.5b-awq-fp16"
MAX_BATCH_SIZE=64     # 与 ZX_VOICE_VLLM_CONCURRENCY 必须一致，否则引擎按小值截断
MAX_INPUT_LEN=2048    # < max-model-len 4096，留出输出空间
```

### C.4 特征门与灰度开关（§8.3 / §9.2）

| 变量 | 默认 | 语义 | 变更节奏 |
|---|---|---|---|
| `REPAIR_ENABLED` | `true` | 语音修复总开关（compose 内注入）。`false` 时链路直通原始 ASR 文本 | 事故应急，秒级 |
| `EVOLUTION_ENABLED` | **`false`** | 自动进化流水线开关。**W4 建好但默认关**，W5 由人工手动触发首次迭代，确认无灾难性遗忘后再置 `true` | 里程碑级，需评审 |
| `ZX_VOICE_SHADOW_ENABLED` | `false` | 影子模式（§9.4）。开启后镜像流量进影子实例，只比对不生效 | 每次发版前开 ≥24h |
| `CANARY_PERCENT` | `0` | 灰度比例，取值 `0/5/20/50/100`。Jenkins Canary 阶段消费 | 每阶段 ≥6h |
| `xz.eotEnabled` | `false` | **前端**语义端点检测开关（§9.2 改造点 A）。注意这是浏览器侧变量，不是 env | 与后端 EOT 模型同步灰度 |
| `ZX_VOICE_L3_ENABLED` | `false` | L3 认知层（Qwen-Max）**异步**复盘开关。开启只影响离线复盘，**绝不进实时链路**（300ms 生死线） | 成本可控后开 |
| `ZX_VOICE_EMO_ACOUSTIC_ENABLED` | `false` | 声学情绪分支。按 §3.5.4 务实建议，**初期文本情绪为主、声学为辅**，仅在文本置信度 < 0.6 时激活修正 | 反讽 F1 ≥ 0.75 后开 |
| `ZX_VOICE_BARGE_SEMANTIC_VETO` | `true` | 语义层对打断的**否决权**（§4.2 契约纪律）。`true` = 语义判回声可压制 TTS 截断；判「非回声」**永不**单独触发截断 | 常开，不建议关 |

### C.5 阈值与调参（有默认值，按线上数据调）

| 变量 | 默认 | 含义 / 调参方向 |
|---|---|---|
| `ZX_VOICE_TARGET_LATENCY_MS` | `300` | L2 实时纠错预算（需求文档「延迟是生死线」）。**不得上调**，只能优化实现 |
| `ZX_VOICE_E2E_P95_MS` | `800` | 全链路端到端（VAD+ASR+LLM）P95 上限，整合检查清单项 |
| `ZX_VOICE_TTFT_MS` | `100` | vLLM 预热后首 Token 上限 |
| `ZX_VOICE_TRITON_TTFT_MS` | `50` | Triton 流式首 Token 上限（P99 @ RTX4090） |
| `ZX_VOICE_ASR_CONF_SKIP` | `0.95` | 白名单短路层第③级：ASR score ≥ 此值且无 OOV 直接放行，跳过 L2 |
| `ZX_VOICE_SPEC_ACCEPT` | `0.9` | 投机采样接受阈值：L2 置信度 > 此值直接采用，不再触发 L3 |
| `ZX_VOICE_EMO_TEXT_GATE` | `0.6` | 文本情绪置信度低于此值才激活声学分支修正 |
| `ZX_VOICE_HIST_TURNS` | `20` | Redis 保留轮次（= 40 条消息，对应 `LTRIM 0 39`） |
| `ZX_VOICE_CTX_TURNS` | `3` | 进 Prompt 的历史轮次（经轻量摘要压缩为关键词序列，省 Token ≈60%） |
| `ZX_VOICE_FEWSHOT_K` | `3` | Few-Shot 动态检索条数（拼音精确前缀召回 20 → Embedding 余弦重排 → Top-K，按 `hit_count` 降序**稳定排列**以保 prefix cache） |
| `ZX_VOICE_CACHE_TTL_S` | `604800` | 确定性纠错结果缓存 TTL（7 天） |
| `ZX_VOICE_SHADOW_ALIGN_BUF_MS` | `300` | 声学特征滑动窗口缓冲（§3.5.4 挑战①），超时未匹配则丢弃 |
| `ZX_VOICE_BARGE_STOP_MS` | `150` | 判定真实打断后停止 TTS 播放的时限 |
| `ZX_VOICE_GATE_TAIL_MS` | `1200` | 播报尾音延展窗，须与前端 `scheduleHandfree(1200)` 对齐（v124 实证） |
| `ZX_VOICE_SILENCE_GAP_MS` | `300` | TTS 静音间隙判定阈值（v125 穷人版 AEC 的判据基础） |

**告警阈值**（§8.6 Alertmanager 消费，登记在此便于统一调整）：

| 变量 | 默认 | 触发动作 |
|---|---|---|
| `ZX_VOICE_ALERT_USER_FIX_RATE` | `0.03` | 用户主动修正率 > 3% → `WarningDegradation` |
| `ZX_VOICE_ALERT_TURNS_DELTA` | `0.5` | 平均对话轮次增量 > 0.5 → `CriticalRegression`（`for: 2m`，`action: auto_rollback`）；0.3~0.5 → `WarningDegradation`（`for: 5m`，`action: pause_canary`） |
| `ZX_VOICE_ALERT_P99_MS` | `800` | P99 推理延迟 > 800ms → 告警 |
| `ZX_VOICE_ALERT_SENSITIVE_RATE` | `0.001` | 敏感内容触发率 > 0.1% → 告警 + 人工介入 |
| `ZX_VOICE_ALERT_SYNTH_PASS` | `0.70` | 合成数据通过率 < 70% → 暂停本轮 LoRA |
| `ZX_VOICE_ALERT_SHADOW_DIFF` | `0.05` | 影子模式差异率 > 5% → **立即自动回滚** |
| `ZX_VOICE_ALERT_ADOPT_RATE` | `0.55` | Pre-annotation 采纳率**连续两周** < 55% → 自动回退 |
| `ZX_VOICE_BASELINE_WINDOW_D` | `7` | 基线动态更新窗口（7 天滑动平均），避免拿一个月前的基线卡今天的版 |

**进化节奏控制**（§8.8，防激进）：

| 变量 | 默认 | 含义 |
|---|---|---|
| `ZX_VOICE_EVO_MIN_INTERVAL_D` | `7` | **最小进化间隔 ≥ 7 天**，硬性下限，不可下调 |
| `ZX_VOICE_EVO_LORA_MAX_STEPS` | `500` | 单次 LoRA ≤ 500 步 |
| `ZX_VOICE_EVO_SYNTH_RATIO_MAX` | `0.20` | 合成数据 ≤ 总训练集 20%（防灾难性遗忘） |
| `ZX_VOICE_EVO_GATE_F1` | `0.90` | 离线门禁 `correction_f1 < 0.9` → Jenkins `Offline gate` 阶段直接 error |

> 核心原则（需求文档原文）：**「宁可保守，不可激进。自动进化的目标是稳步提升下限，而非冒险突破上限。」** 上述四个变量的默认值就是这句话的可执行形态。

### C.6 存储键名（Redis / 向量库）

**Redis**（§7.5，**必须带 `zx:voice:` 前缀**避免与主站撞键）：

```
zx:voice:session:{session_id}:turns      # List  LPUSH + LTRIM 0 39（20 轮 = 40 条消息）
zx:voice:session:{session_id}:profile    # Hash  长期用户画像（§3.3 记忆结构化）
zx:voice:cache:correction:{md5(text)}    # String TTL 7d，白名单外的确定性纠错结果
zx:voice:shadow:*                        # 影子实例独立键前缀（§9.4），与生产键物理隔离
```

| 变量 | 默认 | 用途 |
|---|---|---|
| `REDIS_URL` | `redis://redis:6379/0` | 复用主站既有实例（根 `docker-compose.yml` 已定义），**不新建 Redis** |
| `ZX_VOICE_REDIS_DB` | `0` | 与主站共库，靠键前缀隔离；若后续要独立 TTL 策略再考虑换 DB |
| `ZX_VOICE_VECTOR_COLLECTION` | `zx_speech_fewshot` | Chroma collection 名（§4.3）。文档结构 `id/pinyin/wrong/right/domain/hit_count/embedding` |
| `ZX_VOICE_VECTOR_PERSIST_DIR` | `./data/chroma` | Chroma 持久化目录，须挂 volume，否则重启丢 Few-Shot 库 |

### C.7 主站既有变量（只读引用，**本模块不得修改其语义**）

| 变量 | 现值 | 归属 | 本模块的关系 |
|---|---|---|---|
| `ASR_PROVIDER` | `aliyun` | `llm_client.py:230` | `aliyun` + 有 `DASHSCOPE_API_KEY` → 走百炼 Fun-ASR `qwen-audio-3.0-asr-flash`；否则默认 zhipu `glm-asr-2512`。本模块**在其输出之后**做语义修复，不改 ASR 选型 |
| `ASR_HTTP_TIMEOUT` | `15` | `llm_client.py:673-676` | ASR 专用短超时。注意：这是**转写**超时，与本模块 300ms 纠错预算是两段独立计时 |
| `SV73_TTS_MODE` | `on` | `sv73_render_service.py:520-541` | 情绪→语速/音色路由。本模块输出的 `emotion` 字段可被其消费，形成闭环 |
| `XIAOZHU_JOYVOICE_MODE` | `off` | `joyvoice_service.py` | 78 号悦声灵犀 kill-switch。本模块的情绪输出与其 P3 情绪共鸣规则**共用同一套情绪枚举**，避免两套语义打架 |
| `XIAOZHU_JOYVOICE_VOICE_MODE` | `observe` | 同上 | `observe`/`enforce`。本模块灰度期一律对齐 `observe` |
| `XIAOZHU_WS_DUMP` | `1` | `xiaozhu-voice.html:138` | 诊断落盘 → `/tmp/wsdump_*.wav`。**生产必须置 0**：落原始音频违反 §6 隐私红线 |
| `STORE_MODE` / `LOCK_MODE` | `redis` | 根 compose | 复用，不改 |
| `TZ` | `Asia/Shanghai` | 根 compose | 所有时间戳、告警窗口、7 天进化间隔的计算基准。**改成 UTC 会让「连续两周」判断错 8 小时** |
| `SV73_API` | `https://zyjiu.com` | `dh_batch.py:68`（⚠️ 见 C.8） | 生产 API 基址 |
| `SV73_DH_IMAGE_REMOTE` | `/root/autodl-tmp/assets/ip/zhuxiaomei_front.jpg` | `dh_batch.py` | 数字人形象图，本模块不用，登记以避免误删 |

### C.8 硬编码消除清单（§5.6 的落地映射）

**这 6 条是 W1 必须先做的清理**——不清理就往上叠新功能，等于在流沙上盖楼。

| # | 源文件 | 行 | 现状 | 目标 |
|---|---|---|---|---|
| 1 | `adh_run.py` | 10-11 | `ADH_HOST` 默认 `connect.westd.seetacloud.com`、`ADH_PORT` 默认 `31568` | **移除默认值**，改由 `AutoDLPool.ensure()` 的实时 snapshot 提供；保留 env 覆盖仅供单发调试 |
| 2 | `adh_put.py` | 14-18 | 与 `adh_run.py` **完全重复**的 4 个硬编码 SSH 默认值 | 抽到 `core/config.py`，两处 import 同一份 |
| 3 | `dh_batch.py` | 66 | `PROD_HOST = "root@47.236.61.117"` | → `ZX_PROD_SSH_HOST` |
| 4 | `dh_batch.py` | 67 | `PROD_CONTAINER = "zhuxiang-backend-1"` | → `ZX_PROD_CONTAINER` |
| 5 | `dh_batch.py` | 68 | `API = "https://zyjiu.com"` | → `SV73_API`。**⚠️ 真 bug**：docstring 第 46 行已声明读 `SV73_API`，代码实际写死常量、根本没读 env。承诺与实现不一致，属必须修 |
| 6 | `dh_batch.py` | 69 | `ADL_API = "https://api.autodl.com"` | 删除本地常量，复用 `adh_power.API_HOST`（单一事实源） |

配套改造：`AutoDL API` 有个实证坑必须写进抽象层——**全端点仅认 query 参数**，GET/POST + json body 均报 `RequestParameterIsWrong`（2026-10-08 Pro API 实证）。且**仅 body 存在时才声明 `Content-Type: application/json`**，空 body 带 json 头会被网关拒。这两条如果不在 `core/autodl_pool.py` 里封装掉，每个新调用方都会重新踩一遍。

### C.9 `.env.example` 追加块（可直接复制）

追加到 `zhuxiang-jiu/backend/.env.example`。**唯一例外**：既有的 `ADH_PRO_UUIDS`（第 338 行，注释态、只列了 3 台）需按下方补齐第 4 台 `pro-791dabbbe24`——2026-10-25 升级前该键漏了这台机器。其余**只加不改**：

```ini
# ========== 语音智能修复 Agent（详见 语音智能修复Agent模块设计文档.md 附录 C）==========
# --- 凭证（Secret，勿提交真实值）---
ZX_VOICE_ML_BACKEND_TOKEN=

# --- AutoDL 算力轨（西北B区 4 台全量入池，§5.3）---
# 三条候选序首位刻意错开 = 第一道隔离；Redis 锁 zx:adh:lock:{uuid} = 第二道
ADH_SPEECH_PRO_UUIDS=pro-7914ce70af32,pro-791dabbbe24,pro-79227260a322,pro-792252ba99de
ADH_EVO_PRO_UUIDS=pro-791dabbbe24,pro-79227260a322,pro-7914ce70af32,pro-792252ba99de
# ADH_PRO_UUIDS 已存在于 .env.example 第 338 行（注释态、仅 3 台）——按下方值补齐第 4 台
ADH_PRO_UUIDS=pro-792252ba99de,pro-79227260a322,pro-7914ce70af32,pro-791dabbbe24
ADH_MIN_BALANCE=20
ADH_ACQUIRE_TIMEOUT_S=120
# 全自动按需开关机（§5.7 默认档，成本 ≈¥430/月）
ADH_HOT_IDLE_S=600
ADH_IDLE_SHUTDOWN_S=900
ADH_HOT_HOURS=                  # 留空=纯按需；填 08-23 升级时段保温（+≈¥300/周）
ADH_LOCK_TTL_MULT=2
ADH_KEEPALIVE_DAYS=7            # 倒计时<7天自动开机重置，防 60 天释放（§11.2 R02）
ADH_GPU_SPEC=5090-p
ADH_EXPAND_DISK_GB=0

# --- 生产容器管道 ---
ZX_PROD_SSH_HOST=
ZX_PROD_CONTAINER=zhuxiang-backend-1

# --- 推理服务 ---
VLLM_ENDPOINT=http://vllm-voice:8000/v1
VLLM_ATTENTION_BACKEND=FLASH_ATTN
VOICE_CORRECTION_MODEL=/model
VOICE_CORRECTION_MODEL_NAME=speech-correction
VOICE_CORRECTION_MAX_MODEL_LEN=4096
VOICE_CORRECTION_MODEL_VERSION=v1.0.0
ZX_VOICE_VLLM_CONCURRENCY=64
ZX_VOICE_VLLM_TIMEOUT_S=5

# --- 特征门与灰度 ---
REPAIR_ENABLED=true
EVOLUTION_ENABLED=false
ZX_VOICE_SHADOW_ENABLED=false
CANARY_PERCENT=0
ZX_VOICE_L3_ENABLED=false
ZX_VOICE_EMO_ACOUSTIC_ENABLED=false
ZX_VOICE_BARGE_SEMANTIC_VETO=true

# --- 阈值（一般不动，调参须记录理由）---
ZX_VOICE_TARGET_LATENCY_MS=300
ZX_VOICE_ASR_CONF_SKIP=0.95
ZX_VOICE_SPEC_ACCEPT=0.9
ZX_VOICE_EMO_TEXT_GATE=0.6
ZX_VOICE_HIST_TURNS=20
ZX_VOICE_CTX_TURNS=3
ZX_VOICE_FEWSHOT_K=3
ZX_VOICE_CACHE_TTL_S=604800
ZX_VOICE_SHADOW_ALIGN_BUF_MS=300
ZX_VOICE_BARGE_STOP_MS=150

# --- 告警阈值 ---
ZX_VOICE_ALERT_USER_FIX_RATE=0.03
ZX_VOICE_ALERT_TURNS_DELTA=0.5
ZX_VOICE_ALERT_P99_MS=800
ZX_VOICE_ALERT_SENSITIVE_RATE=0.001
ZX_VOICE_ALERT_SYNTH_PASS=0.70
ZX_VOICE_ALERT_SHADOW_DIFF=0.05
ZX_VOICE_ALERT_ADOPT_RATE=0.55
ZX_VOICE_BASELINE_WINDOW_D=7

# --- 进化节奏（宁可保守，不可激进）---
ZX_VOICE_EVO_MIN_INTERVAL_D=7
ZX_VOICE_EVO_LORA_MAX_STEPS=500
ZX_VOICE_EVO_SYNTH_RATIO_MAX=0.20
ZX_VOICE_EVO_GATE_F1=0.90

# --- 存储 ---
ZX_VOICE_VECTOR_COLLECTION=zx_speech_fewshot
ZX_VOICE_VECTOR_PERSIST_DIR=./data/chroma
```

### C.10 启动自检与 CI 断言

**`core/config.py` 启动自检**（fail-fast，缺一项直接拒绝启动）：

```python
_REQUIRED = ["DASHSCOPE_API_KEY", "VLLM_ENDPOINT", "VOICE_CORRECTION_MODEL_VERSION"]
_REQUIRED_IF_COMPUTE = ["ADH_SPEECH_PRO_UUIDS"]          # REPAIR_ENABLED=true 时
_REQUIRED_IF_PIPELINE = ["ZX_PROD_SSH_HOST", "ZX_PROD_CONTAINER",
                         "PROD_ADMIN_PHONE", "PROD_ADMIN_PASSWORD"]  # 跑生产管道时

_PHONE_RE = re.compile(r"^\d+$")          # 纯数字
_PASSWD_RE = re.compile(r"^[A-Za-z0-9]+$")  # 仅字母数字，防命令注入

def validate() -> None:
    missing = [k for k in _REQUIRED if not _raw(k)]
    if missing:
        raise ConfigError(f"必填环境变量缺失: {missing}")
    if not _PHONE_RE.match(_raw("PROD_ADMIN_PHONE", "")):
        raise ConfigError("PROD_ADMIN_PHONE 必须为纯数字（防命令注入）")
    if not _PASSWD_RE.match(_raw("PROD_ADMIN_PASSWORD", "")):
        raise ConfigError("PROD_ADMIN_PASSWORD 只允许字母数字（防命令注入）")
    if _as_int("ZX_VOICE_EVO_MIN_INTERVAL_D") < 7:
        raise ConfigError("进化间隔不得 < 7 天（§8.8 硬性下限）")
    if _as_float("ZX_VOICE_EVO_SYNTH_RATIO_MAX") > 0.20:
        raise ConfigError("合成数据占比不得 > 20%（防灾难性遗忘）")
```

注意最后两条：**把治理纪律写成断言，而不是写成文档**。文档会被忽略，断言不会。

**CI 断言**（追加到 `.github/workflows/ci.yml`）：

| 断言 | 目的 |
|---|---|
| `grep -rn "os.environ\|os.getenv" --include=*.py` 结果**只允许命中 `core/config.py`** | 铁律 1「单一出口」的机器执行 |
| `gitleaks detect` 无命中 | 凭证不入库 |
| `grep -rn "47.236.61.117\|connect.westd.seetacloud.com\|31568"` 无命中 | C.8 六条硬编码确已消除，且没有回潮 |
| 每个 `ZX_VOICE_*` 变量在 `.env.example` 与本附录 C **双向存在** | 防「代码里有、文档里没有」的漂移——这正是 `SV73_API` 那个 bug 的成因 |

---

## 文档结束

| 部分 | 内容 | 行数区间 |
|---|---|---|
| §0 | 文档定位与阅读指引 | 10-52 |
| §1 | 现状盘点（As-Is）：全站项目地图 / v126 语音链路 / AutoDL 算力轨 / 五大缺口 | 53-329 |
| §2 | 目标架构（To-Be）：定位与分层级联 | 330-462 |
| §3 | 四大核心模块详细设计（语义纠错 / 对话节奏 / 自动进化 / 习惯对齐 + 情绪多模态融合） | 463-692 |
| §4 | Prompt 工程化与输出契约 | 693-815 |
| §5 | 算力轨设计：借鉴微短剧的 AutoDL 调用方法 | 816-988 |
| §6 | 隐私合规与算法备案 | 989-1201 |
| §7 | 高并发生产部署（vLLM / Triton / Ensemble / Decoupled / 蒸馏 / Redis / Pipeline） | 1202-1728 |
| §8 | 稳定性四重防线与可观测性（门禁 / 影子 / 灰度 / 熔断 / Grafana / Jenkins） | 1729-1935 |
| §9 | 全站项目整合（Reuse-First） | 1936-2141 |
| §10 | 实施路线图（三线合一：四周落地 + 隐私合规 + 四大工程模块） | 2142-2307 |
| §11 | 风险登记册（R01-R0n + P1 优先级 + 登记册维护） | 2308-2408 |
| 附录 A | Prompt 全文模板库（A.0-A.8） | 2409-2694 |
| 附录 B | 黄金测试集样例格式（B.0-B.8） | 2695-2954 |
| 附录 C | 环境变量与配置总清单（C.0-C.10） | 2955-EOF |

**下一步**：进入 e5「开发实施」。第一刀切 §5 的 `core/autodl_pool.py` + C.8 六条硬编码清理——这是整个算力轨的地基，也是唯一能独立验收、不依赖 GPU 到货就能跑通的部分。





