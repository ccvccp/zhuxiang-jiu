# document_parser 文档解析模块设计文档

> 版本：v1.0 · 生成时间：2026-11-04 · 状态：**P0/P1/P2 已落地并通过三门禁**
> 代码根：`d:\网站架构设计\zhuxiang-jiu\backend`
> 骨架对齐：`代码BUG及代码错误修复Agent模块设计文档.md`（同仓同期交付，章节层级一致，便于并列阅读）

---

## 0. 文档定位与阅读指引

### 0.1 本文要解决的三件事

1. **把一份外部 Triton 蓝本落成本仓可跑的真实解析器。**
   蓝本给的是 `models/document_parser/1/model.py` 形态（PyMuPDF + pdfplumber + Tesseract，
   输入 `stage_plan` TYPE_STRING 张量，输出 `doc_blocks` JSON）。本仓**零 Triton 资产**，
   落地形态是 FastAPI 四层的纯函数服务 + 进程内顺序编排。本文记明「保留了什么契约、
   换掉了什么载体、为什么」。
2. **把降级讲清楚。**
   PDF 解析天然是脏活：坏字节、扫描件、空白页、OCR 引擎缺失、超大文件。
   本模块的核心设计不是「解析得多准」，而是**任何失败都有名字、都有台账、都能被调用方看见**。
   六态 `doc_parse` / 六态 `video_parse` / 六态 `image_parse` / 六态 `audio_parse` /
   `stages[]` 台账 / `response.degraded` 五者构成本文的降级面（P3 前只有前两个模态）。
3. **把验收证据钉死。**
   §8 的三门禁与附录 B 的 demo 原文是**本机实测输出**，不是设计意图。
   任何后续改动若让附录 B 的档位发生变化，必须先改本文再改代码。

### 0.2 与现有资产的关系（不是推倒重来）

| 既有资产 | 关系 |
|---|---|
| `services/omni_gateway.py` | **不直接改**。解析能力经 `services/omni_gateway_docparse_adapter.py` 注入（`verify_contract` → `install`/`uninstall`），改动面收敛在一个独立文件 |
| `services/document_store_service.py` 的 `omni_knowledge` 表 | **复用**。蓝本「审计字段可直接映射 omni_knowledge」的建议已按原样落地（`source_uri` / `source_id` / `page` / `confidence`） |
| `.trae/rules/security-hard-coded.md` | **只读遵守**。本文 §6 逐条映射到该文件的禁止项/强制项 |
| bugfix 模块的 store 范式（SQLite 台账 + fail-closed + 观测面全 GET） | **同构复用**。本模块的 9 个 GET 端点与 bugfix 的 10 个 GET 端点是同一套设计哲学，但**互不共享代码** |
| `ruff.toml`（`select = E9,F,UP,B,SIM,RUF012,RUF015,RUF100`） | **门禁基准**。新增文件一律纳入 scoped ruff 列表，见 §8.1 |

### 0.3 术语表

| 术语 | 定义 |
|---|---|
| **蓝本** | 用户提供的 Triton Python Backend 参考实现（`document_parser` / `vision_encoder` / `audio_preprocessor` 三个 `model.py` + 两个 `config.pbtxt`） |
| **stage_plan** | Stage-1 `route_modalities()` 产出的编排计划 dict，**19 键**，键名沿用蓝本以便平移 |
| **doc_blocks** | Stage-2 产出的块列表，每块含 `block_id` / `type` / `page` / `content` / `confidence` + 审计字段 |
| **frames** | Stage-3 产出的视频帧列表，每帧 **12 个标量字段**，刻意不含像素二进制 |
| **档位（parse state）** | `doc_parse` / `video_parse` / `image_parse` / `audio_parse` 四个模态各自的枚举值，是降级面的唯一真值来源 |
| **image_features** | Stage-4 产出的视觉特征列表，每条 **13 个键**，`vector` 是 `list[float]`，刻意不含像素二进制 |
| **audio_segments** | Stage-5 产出的转写段列表，每段 **10 个键**，只含文本与时间戳，采样点不落结构 |
| **verdict** | 单段结论三值：`correct` / `incorrect` / `unknown`（fail-closed） |
| **ok** | 单段是否**按预期完成**。与 verdict **不等价**，见 §4.5 |
| **观测面** | `routes/document_parser_routes.py` 的 9 个 GET 端点，只读，零写入 |
| **Ensemble** | `run_ensemble()` 的七段顺序调用，等价于蓝本 `config.pbtxt` 的 ensemble DAG |

### 0.4 三条红线（本文最高约束，逐条可验证）

**红线① 原始二进制不进 Prompt、不出对外视图。**

- 落点：`document_ensemble_service.py` 的 `_STRICT_BYTE_KEYS`（9 个键）/
  `_LOOSE_BYTE_KEYS`（`data`/`raw`/`payload`）/ `_BASE64_MIN_LEN = 512` / `_MAX_DEPTH = 16` /
  `_REDACTED_PREFIX = "<redacted:"`。
- 自检原语：`find_payload_paths(obj)` 返回形如 `["document.bytes"]` 的路径列表，
  **出 stage 的视图必须为空**；`scrub_payload(obj)` 深拷贝并替换为
  `<redacted:bytes:N>` / `<redacted:b64:N>` / `<redacted:payload:N>`。
- 为什么保留占位而不删键：删掉之后「上游到底传没传 PDF」在响应里就看不出来，
  排障时无法区分「没传文档」和「传了但被脱敏」。
- `_is_redacted()` 必须存在：否则 `find_payload_paths` 会把已脱敏的占位符再判成泄漏，
  于是 `response_formatter` 被记成 `incorrect`，真泄漏与假泄漏不可区分。
- 视频侧更强：**帧在类型上就不携带像素**。PNG 编码只在送 OCR 的瞬时局部变量里存在，
  出函数的 frame 只有 12 个标量字段 ⇒ `find_payload_paths(frames) == []`。
- 视觉侧同源：`make_image_feature` 的 13 键里**没有像素二进制**，`vector` 是
  `list[float]`（键名刻意避开 `data`/`raw`/`payload`），PNG 字节只在解码瞬时存在。
- 音频侧同源：`make_segment` 的 10 键只含文本与时间戳，采样点在 `wave` 读完即丢，
  不落进任何出 stage 的结构。

**红线② 不允许静默失败。**

- 落点：每段记 `ok` / `verdict` / `elapsed_ms` / `detail` 进 `stages[]`；
  档位在 `response.omni.doc.doc_parse` / `response.omni.video.video_parse` /
  `response.omni.image.image_parse` / `response.omni.audio.audio_parse` **四处**原样透出；
  文档失败档（`FAILED_NO_TEXT` / `OCR_UNAVAILABLE` / `PARSE_ERROR`）额外把
  `degrade_prefix(meta)` 写进**回答正文**：

  ```
  【本地降级模式】文档解析失败({doc_parse})，以下回答未采信文档原文。
  ```

- 调用方拿到 HTTP 200 也必须看见降级，只写日志不算数。
- **视频 / 视觉 / 音频失败都不写 degrade_prefix**（用户裁定，见 §4.5）：
  前缀与 `confidence` 惩罚**专属文档解析降级档**，避免把非文档故障混进文档语义。
  三段故障只经 `stages[].ok=False` 点亮 `response.degraded`，
  并在各自的 `omni.video` / `omni.image` / `omni.audio` 里透出档位。

**红线③ 引擎字段任何路径非空。**

- 受此约束的字段共五个：`ocr_engine`（doc/video）、`encode_backend` 与
  `pixel_backend`（image）、`asr_engine` 与 `probe_backend`（audio）、
  `diarization_engine`（audio）。
- 无内容 / 无后端时填字符串 `"none"`（与 `omni_gateway._parse_meta` 同口径），
  有能力时填真实名（`tesseract` / `winsdk` / `opencv` / `PIL` / `onnxruntime` /
  `whisper` / `faster_whisper` / `wave`）。任何路径都不留空串。
- 为什么必须非空：`"none"` 与 `""` 的语义不同 —— 前者是「探测过，确实没有」，
  后者是「没人写过这个字段」。本机 `encode_backend=none` +
  `asr_engine=none` 正是缺口 G5 的**可审计证据**，而不是待修的 bug。
- 可验证：附录 B 的 demo 四档 `ocr_engine=` 全为 `none`（无一为空串）；
  B.3 的 `capability()` 如实报**探测原值**（本机 `encode_backend=""` / `asr_backend=""`），
  出 stage 进审计视图时由 ensemble 统一折成 `"none"` —— 实测 `stages[].detail` 为
  `pixel_backend=opencv; encode_backend=none`、`asr_engine=none; probe_backend=wave`。
  六个字段无一走空串路径。

---

## 1. 现状盘点（As-Is）

### 1.1 全站项目地图（docparse 相关部分）

```
zhuxiang-jiu/backend/
├── main.py                                   # L523-524 装配观测面
│     from routes.document_parser_routes import register_document_parser_routes
│     register_document_parser_routes(app)
├── routes/
│   └── document_parser_routes.py             # 200 行 · 9 个 GET · 零写入端点
├── services/
│   ├── document_parser_service.py            # 907 行 · Stage-2 解析核
│   ├── video_preprocessor_service.py         # 478 行 · Stage-3 视频核
│   ├── vision_encoder_service.py             # 639 行 · Stage-4 视觉编码核（P3 新增）
│   ├── audio_preprocessor_service.py         # 638 行 · Stage-5 音频/ASR 核（P3 新增）
│   ├── document_store_service.py             # 783 行 · Stage-6 落库 + 台账
│   ├── document_ensemble_service.py          # 1251 行 · 七段编排 + 契约视图
│   └── omni_gateway_docparse_adapter.py      # 342 行 · 注入 gateway（不改 gateway）
├── scripts/
│   └── document_ensemble_demo.py             # 316 行 · 端到端示例（门禁 3）
├── test_document_parser_p0.py                # 595 行 · 35 个 test_ 定义
├── test_document_parser_p1.py                # 557 行 · 27 个 test_ 定义
└── test_document_parser_p2.py                # 1457 行 · 55 个 test_ 定义（pytest 实跑 58 passed，含参数化）
```

三张 SQLite 表（`document_store_service.init_db()` 建，库文件 `{DOCPARSE_HOME}\.trae\docparse.db`）：

| 表 | 用途 |
|---|---|
| `omni_knowledge` | 块级知识镜像（蓝本建议的映射目标，列名见 `dps.OMNI_COLUMNS`） |
| `parse_ledger` | 解析事件台账（`EVENT_PARSE` / `EVENT_MIRROR` / `EVENT_ERROR`） |
| `store_ledger` | 存储动作台账（`EVENT_PG_WRITE` / `EVENT_PG_SKIP` / `EVENT_ERROR`） |

### 1.2 蓝本方案的三处「实测不可直接用」

蓝本代码质量不错，但直接搬进本仓会在三处翻车。这三处都已在落地版本中修掉，
且都有测试钉死。

**① Triton 载体不存在。**
蓝本的 `pb_utils.get_input_tensor_by_name` / `np.array([out_bytes], dtype=object)` /
`config.pbtxt` 的 `instance_group` 全部依赖 Triton Python Backend。全仓搜不到任何
`models/*/config.pbtxt`，也没有在跑的 GPU 推理服务。ensemble DAG 的收益
（BLS 调度、显存复用、跨模型 batch）在这里为零，代价（多一跳 gRPC/HTTP、
model repo 部署面、Python Backend 实例数调优）却是实打实的。
⇒ **保留 stage_plan 键名与各 stage 输入输出契约，换掉载体为进程内顺序调用。**

**② `try/except: pass` 会吞掉真实故障。**
蓝本 `_extract_text_and_tables` 的整个函数体包在 `except Exception: pass` 里，
`_ocr_page` 同样。后果：pdfplumber 抛的任何异常（包括依赖缺失、内存不足）
都会让该页「看起来没有表格」，与「这页真的没表格」不可区分 —— 正是红线②
要杜绝的形态。
⇒ 落地版本改为**分级捕获 + 显式档位**：文本层失败 → `FAILED_NO_TEXT`；
OCR 引擎缺失 → `OCR_UNAVAILABLE`；PDF 打不开 → `PARSE_ERROR`；
OCR 自身异常 → 产出 `ocr_error` 类型块（四级降级终点），而不是静默返回空。
另：`except Exception: pass` 在本仓还会被 ruff 的 **SIM105** 判挂，
必须写 `contextlib.suppress(...)`。

**③ OCR 依赖链在本机是断的。**
蓝本要求 `apt-get install tesseract-ocr tesseract-ocr-chi-sim`。本机是 Windows，
`shutil.which("tesseract")` 为 None ⇒ `dps.capability()["tesseract_cmd"] == ""`、
`ocr_engines == ["winsdk"]`。若照搬蓝本，所有扫描件会直接静默返回空文本。
⇒ 落地版本做**四级 OCR 降级链**：tesseract → winsdk（Windows.Media.Ocr）→
显式 `ocr_error` 块 → `OCR_UNAVAILABLE` 档位，且 `ocr_engine` 字段如实上报
**实际用到的那个引擎**，不是配置里想要的那个。

**（附）第④处非缺陷的环境差异：** 蓝本 `fitz.Matrix(2, 2)` 固定 2x 放大。
落地版本改用 `DOCPARSE_OCR_DPI`（默认 150）换算 zoom，理由是 dpi 是可审计的量，
而「2x」在不同 PDF 基准分辨率下含义不同。

### 1.3 门禁现状：ruff 配置与 scoped 校验

`zhuxiang-jiu/backend/ruff.toml`：

```toml
select = ["E9", "F", "UP", "B", "SIM", "RUF012", "RUF015", "RUF100"]
target-version = "py312"
line-length = 120
```

对本模块写代码影响最大的五条：

| 规则 | 后果 | 应对 |
|---|---|---|
| **RUF100** | 写了不在 `select` 内的 `# noqa`（如 `BLE001`/`ARG001`/`S101`）会被判「无用 noqa」而挂 | **不要凭习惯加 noqa**。例外：`# noqa: E402` 在本仓临时脚本里合法 |
| **RUF015** | `[x for x in y if c][0]` 被判「应优先用 next()」 | 写 `next(x for x in y if c)`。本仓已实证 3 处（p2 的 L934 / L1197 / L1220） |
| **SIM105** | `try/except/pass` 挂 | 用 `contextlib.suppress(...)` |
| **B009** | `getattr(mod, "x")` 挂 | 直接 `mod.x` |
| **不含 E501** | 行长不被 ruff 拦，但 `line-length=120` 且 **CJK 计宽 2** | 自觉控制在 120 视觉列内 |

`select` **不含 `S`（bandit）** ⇒ `ruff check` 全绿 ≠ 代码安全，
安全约束面只有 `.trae/rules/security-hard-coded.md`（见 §6）。

**scoped 校验清单（门禁 1 的确切命令，cwd = `backend`）**：

```
python -m ruff check services/document_parser_service.py \
                     services/document_ensemble_service.py \
                     services/video_preprocessor_service.py \
                     test_document_parser_p2.py \
                     scripts/document_ensemble_demo.py
```

不用 `ruff check .` 的原因：全仓有大量历史告警，全量跑会把本模块的信号淹没。
`document_store_service.py` / `omni_gateway_docparse_adapter.py` /
`test_document_parser_p0.py` / `_p1.py` 在各自交付批次已过 ruff，本批次未改动。

### 1.4 现状能力矩阵与四大缺口

**本机能力真值**（`dps.capability()` 实测输出，逐字，采集于 2026-11-04T23:46:18+00:00）：

```json
{"checked_at": "2026-11-04T23:46:18+00:00",
 "defaults": {"max_pages": 200, "ocr_lang": "chi_sim+eng", "ocr_dpi": 150,
              "table_strategy": "lines", "enable_ocr": true, "hybrid_ocr": false},
 "degraded": [], "ocr_engines": ["winsdk"], "ocr_ready": true,
 "render_backend": "pymupdf", "success": true, "table_backend": "pdfplumber",
 "tesseract_cmd": "", "text_backend": "pymupdf",
 "text_backend_version": "2.1", "winocr_lang": "zh-CN"}
```

| 能力 | 后端 | 状态 |
|---|---|---|
| 文字层提取 | pymupdf 2.1 | ✅ 可用（`fitz` 仅是弃用别名） |
| 表格识别 | pdfplumber（`lines` 策略） | ✅ 可用 |
| 页面渲染 | pymupdf pixmap | ✅ 可用 |
| OCR | tesseract | ❌ 二进制不在 PATH（`tesseract_cmd=""`） |
| OCR | winsdk（Windows.Media.Ocr） | ✅ 可用，`winocr_lang="zh-CN"` |
| 视频解码 | cv2 5.0.0（内建 FFMPEG） | ✅ 可用，`ffmpeg_builtin=True` |
| 视频编码（造样本用） | cv2 VideoWriter `mp4v` | ✅ 写读往返 16 帧实测成立 |
| 系统级 ffmpeg / ffprobe | — | ❌ `shutil.which` 均为 None |
| av / imageio / pymediainfo / moviepy | — | ❌ 全部 ModuleNotFoundError |
| PostgreSQL 写路径 | psycopg | ⚠️ 可选，默认关（`DOCPARSE_PG_ENABLED`） |

**四大缺口（已闭环 vs 仍开放）**：

| # | 缺口 | 状态 |
|---|---|---|
| G1 | 文字型 PDF 无结构化提取（原来只有 gateway 的粗提取） | ✅ 已闭环：pymupdf 文本块 + pdfplumber 表格块分流 |
| G2 | 扫描件/图片页无 OCR | ✅ 已闭环：四级 OCR 降级链 |
| G3 | 解析结果无审计字段、无法落库 | ✅ 已闭环：`block_id`/`source_uri`/`source_id`/`page`/`confidence` → `omni_knowledge` |
| G4 | 视频模态完全缺失（蓝本也没给） | ✅ 已闭环：Stage-3 `video_preprocessor` |
| G5 | **真实视觉编码 / 真实 ASR** | ⚠️ **链路已闭环，后端仍缺**：P3 已落地 `vision_encoder_service.py`（Stage-4）+ `audio_preprocessor_service.py`（Stage-5）并完成 ensemble 接线，`stage_plan` 的 `images` / `audio` 不再只做路由脱敏。**但本机无 ONNX 编码器权重、无 whisper/faster_whisper** ⇒ 实际档位恒为 `FAILED_NO_WEIGHTS` / `FAILED_NO_ASR`：图片只产客观 `stats`（不产语义向量），音频只产 `wave` 探针指标（不产转写）。这是**诚实失败态**而非谎报产出，`capability()` 与 `omni.image` / `omni.audio` 如实上报 |
| G6 | **中文 OCR 精度** | ❌ **仍开放**：winsdk 对印刷体中文可用，对手写体/低质扫描件弱于 PaddleOCR。蓝本的生产化建议（换 PaddleOCR / EasyOCR / DeepSeek-OCR）尚未实施 |

---

## 2. 目标架构（To-Be）

### 2.1 定位重述

本模块**不是**一个推理服务，也**不是**一个 RAG 检索器。它的定位是：

> 把「一份不可信的外部文件字节」变成「一组带审计字段、带置信度、带降级标记的
> 结构化证据」，并保证这个转化过程**永不抛异常、永不静默失败、永不泄漏原始二进制**。

三个「永不」分别对应 fail-closed（安全硬规则强制项③）、红线②、红线①。

### 2.2 分层架构与蓝本对照

| 蓝本（Triton Python Backend） | 本仓落地（FastAPI 四层，零 Triton） | 契约保留度 |
|---|---|---|
| `models/modality_router/1/model.py` | `document_ensemble_service.route_modalities()` | **键名 100% 沿用**（`enable_document` / `enable_image` / `enable_audio` / `enable_video` / `document` / `images` / `audio` / `video` …） |
| `models/document_parser/1/model.py` | `services/document_parser_service.py` | 输入契约同构（`stage_plan.document.bytes/uri/source_id`）；输出 `doc_blocks` 字段名同构（`block_id`/`type`/`page`/`content`/`confidence`/`table_index`/`source_uri`/`source_id`） |
| *（蓝本未提供）* | `services/video_preprocessor_service.py` | **新增**，按 document_parser 同构范式补齐 |
| `models/vision_encoder/1/model.py` | `services/vision_encoder_service.py`（639 行） | 输入契约同构（`stage_plan.images[].bytes/uri/source_id`）；输出 `image_features` 字段名同构（`image_id`/`index`/`width`/`height`/`mode`/`vector`/`feature_dim`/`encoded`/`stats`/`source_uri`/`source_id`/`bytes_len`/`vector_norm`，**13 键**）。**刻意不照搬**：维度不写死 1024、无权重时不伪造 embedding |
| `models/audio_preprocessor/1/model.py` | `services/audio_preprocessor_service.py`（638 行） | 输入契约同构（`stage_plan.audio.bytes/uri/source_id`）；输出 `audio_segments` 字段名同构（`segment_id`/`index`/`start_sec`/`end_sec`/`text`/`speaker`/`confidence`/`language`/`source_uri`/`source_id`，**10 键**）。**刻意不照搬**：无 ASR 后端时只产 stdlib `wave` 客观探针指标，绝不谎报转写 |
| `models/response_formatter/1/model.py` | `document_ensemble_service.format_response()` | OpenAI 兼容响应形态 + `omni` 扩展块 |
| 落库 `omni_knowledge` | `services/document_store_service.store_document` | 蓝本「审计字段可直接映射 omni_knowledge」按原样落地 |
| `config.pbtxt` 的 ensemble DAG | `run_ensemble()` 顺序函数调用 | 段序一致 |
| Triton `stage_plan` 张量（TYPE_STRING） | 同名 dict | 序列化形态换成进程内对象 |
| *（蓝本无观测面）* | `routes/document_parser_routes.py` 9 个 GET | **新增** |
| *（蓝本无适配层）* | `services/omni_gateway_docparse_adapter.py` | **新增**，用户裁定①「不直接改 omni_gateway.py」 |

`vision_encoder` / `audio_preprocessor`：**P3 已落地**（用户授权「要继续补这两个」），
分别对应 Stage-4 / Stage-5，见 §10.4。`stage_plan` 的 `enable_image` / `images` /
`enable_audio` / `audio` 四个字段在 P0-P2 期间就已保留，故本次接线**路由层零改动** ——
这正是当初保留空壳字段的收益兑现。

### 2.3 七段 DAG 端到端时序

```
调用方 body（OpenAI 兼容 + document/video 扩展）
   │
   ▼
Stage-1  modality_router          route_modalities(body) -> stage_plan(19 键)
   │      · 扫 messages[] 的 content[] part（document/file/image/image_url/audio/input_audio/video）
   │      · 也读 body["document"] / body["video"] 顶层（gateway 口径）
   │      · base64 → bytes，失败记 decode_error，绝不静默吞
   │      · 用 origin 字段记明载荷来源（messages[0].content[1] / body.document …）
   ▼
Stage-2  document_parser          run_document_stage(stage_plan) -> (blocks, meta)
   │      · enable_document=False → doc_parse=NO_DOCUMENT，blocks=[]，meta.degraded=["no_document_in_request"]
   │      · len(bytes) < 1024 → file_too_small → PARSE_ERROR
   │      · pymupdf 文字层 → BLOCK_TEXT；pdfplumber lines 策略 → BLOCK_TABLE（table_to_html）
   │      · 无文字层且 ocr_ready → 渲染 pixmap → ocr_image → BLOCK_OCR_TEXT
   │      · 页面无任何内容 → BLOCK_BLANK；OCR 自身异常 → BLOCK_OCR_ERROR
   │      · max_pages 闸门（默认 200，蓝本口径）
   ▼
Stage-3  video_preprocessor       run_video_stage(stage_plan) -> (frames, vmeta)
   │      · enable_video=False → video_parse=NO_VIDEO，frames=[]，degraded=["no_video_in_request"]
   │      · bytes 落系统临时目录（cv2.VideoCapture 只吃路径），finally unlink
   │      · 后缀白名单 _KNOWN_SUFFIXES(10) 外一律 .mp4；容器判定实际由 cv2 嗅探完成
   │      · _stride_of(total, max_frames, stride) 均分抽帧，全序读 + idx % stride 抽样
   │        （不用 cap.set(CAP_PROP_POS_FRAMES)：seek 在部分容器上不准）
   │      · enable_ocr=True 时逐帧委托 dps.ocr_image（共用同一条 OCR 降级链与 ocr_engine 口径）
   │      · 帧不含像素二进制（红线①，类型层面保证）
   ▼
Stage-4  vision_encoder           run_vision_stage(stage_plan) -> (image_features, imeta)
   │      · enable_image=False 或 images 为空 → image_parse=NO_IMAGE，ok=True, verdict="correct"
   │        （空模态**不是失败**，与 NO_VIDEO / NO_DOCUMENT 同口径，见 §4.5）
   │      · 有 ONNX 权重（VISIONPARSE_MODEL_PATH）→ onnxruntime 真编码，CLIP mean/std 归一化
   │      · 无权重（本机实况）→ image_parse=FAILED_NO_WEIGHTS，vector=[] / encoded=False，
   │        只产客观 stats（brightness / channel_mean / channel_std / edge_density / aspect）
   │      · **绝不伪造 embedding**：维度不一致只记 degraded=feature_dim_mismatch，不截断不补零
   │      · 特征记录不携带像素二进制（红线①，类型层面保证）
   ▼
Stage-5  audio_preprocessor       run_audio_stage(stage_plan) -> (audio_segments, ameta)
   │      · 无音频 → audio_parse=NO_AUDIO，ok=True, verdict="correct"
   │      · stdlib `wave` 探针恒可用 → 如实上报 sample_rate / channels / sampwidth /
   │        duration_sec / frames_read / rms / peak（probe_backend="wave"）
   │      · whisper / faster_whisper 均缺失（本机实况）→ audio_parse=FAILED_NO_ASR，
   │        segments=[]，asr_engine="none"，errors 记明缺失原因，**绝不谎报已产转写**
   │      · 类型闸门早于临时文件写入：非 bytes 载荷 → AUDIO_ERROR + degraded=no_audio_payload
   ▼
Stage-6  knowledge_store          store.store_document(...) -> store 结果
   │      · omni_knowledge 镜像 + parse_ledger + store_ledger
   │      · store_enabled=False（调用方干跑）→ 记 ok=True, verdict="unknown",
   │        detail="store_disabled_by_caller"
   │      · 可选 PG 写路径（DOCPARSE_PG_ENABLED / DOCPARSE_PG_DSN），
   │        状态 PG_OK / PG_SKIP / PG_ERROR / PG_UNAVAILABLE / PG_DISABLED
   │      · **本轮不把视觉特征/转写落库**：两段产出只进 prompt 与 omni 审计视图，
   │        落 omni_knowledge 是后续项（接口位已留，见 §10.4）
   ▼
Stage-7  response_formatter       compose_prompt(...) → format_response(...) -> response
          · compose_prompt 只吃**文本**（blocks_to_prompt / frames_to_prompt /
            image_summary_line / features_to_prompt / audio_summary_line / segments_to_prompt）
          · format_response 内置红线① 自检：find_payload_paths(response) 必须为空
          · degraded = any(not s.get("ok", True) for s in stages)
          · omni.stages 只含**前 6 段**（本段尚未完成），第 7 段由 run_ensemble 事后追加
          · 顶层 out["stages"] 恒 7 段，两者互不别名（显式 list(stages) 拷贝）
   ▼
run_ensemble 返回 out（19 键 + 条件键 observation）
   │      · out["stage_plan"] 已脱敏（public_stage_plan）
   │      · verdict = 全 correct→correct / 任一 incorrect→incorrect / 否则 unknown
   ▼
观测面读回   observe(parse_id) → 9 个 GET 端点
```

**段序为什么是 document → video → store**：帧文本与文档块一样是「待落库的证据」，
顺序颠倒会让 store 看不到视频侧产出。

### 2.4 与 omni_gateway 的耦合点（最小侵入）

用户裁定①：**不直接改 `omni_gateway.py`**，适配层单独成文件。
`services/omni_gateway_docparse_adapter.py`（342 行）的公开 API：

| 函数 | 作用 |
|---|---|
| `verify_contract(module)` | 注入前校验 gateway 的既有符号与**函数元数（arity）**是否匹配；不匹配即拒绝安装（fail-closed） |
| `install(module)` | 打补丁。原函数存进 `module._DOCPARSE_ADAPTER_BACKUP` |
| `uninstall(module)` | 从备份还原，幂等 |
| `capability()` | 转发 `dps.capability()`，供 gateway 侧观测 |
| `build_prompt(...)` | gateway 侧 Prompt 组装入口 |
| `degrade_prefix(meta)` | 降级前缀（红线②） |
| `response_confidence(...)` | 置信度封顶逻辑 |
| `verify_contract` 内部工具 | `_arity` / `_backup` / `_check_symbol` / `_error_parsed` / `_parse_meta` / `_to_parsed` |

**契约口径**：`omni_gateway.parse_document` 返回**精确 8 键**，
`_parse_meta` 返回**精确 6 键**。适配层用 `_arity` 校验元数而非只看名字存在，
理由是 gateway 侧改签名时「名字还在但参数变了」是最难查的一类破坏。

`BACKUP_ATTR = "_DOCPARSE_ADAPTER_BACKUP"` 的存在使 install/uninstall 可以在测试里
反复装拆而不污染模块状态 —— 这是 p0/p1 测试能隔离 gateway 的前提。

### 2.5 目录与文件布局

见 §1.1 的项目地图。补充三条布局约束：

1. **不建 `models/` 目录。** 全仓无 Triton，建 model repo 只会制造「看起来像能部署」的假资产。
2. **适配层与被适配者分文件。** `omni_gateway.py` 与 `omni_gateway_docparse_adapter.py`
   各自独立，卸载适配层不需要回滚 gateway。
3. **demo 在 `scripts/` 不在 `tests/`。** 它退出码可当门禁（0/1），但它会真的解码视频、
   真的渲染 PDF，比单测重；放 `scripts/` 让它既能当示例又能当集成门禁，
   且不拖慢 `pytest` 的默认收集。

---

## 3. 五大核心模块详细设计

### 3.1 `document_parser_service` — 解析核（907 行）

**块类型枚举（模块常量，非字符串字面量）**：

| 常量 | 值 | 产出条件 |
|---|---|---|
| `BLOCK_TEXT` | `text` | pymupdf 文字层非空 |
| `BLOCK_TABLE` | `table` | pdfplumber `lines` 策略识别到表格 |
| `BLOCK_OCR_TEXT` | `ocr_text` | 无文字层，OCR 成功 |
| `BLOCK_BLANK` | `blank_page` | 该页文本、表格、OCR 全空 |
| `BLOCK_ERROR` | `error` | PDF 打不开 / 字节缺失 / 文件过小 |
| `BLOCK_OCR_ERROR` | `ocr_error` | OCR 引擎自身抛异常（四级降级终点） |
| `BLOCK_TYPES` | 上述 6 值元组 | 供测试与观测面校验 |

**置信度常量**：`TEXT_CONFIDENCE` / `TABLE_CONFIDENCE` / `WINOCR_CONFIDENCE`
（蓝本写死 0.95 / 0.88，落地版本提为常量以便统一调整与测试引用）。

**公开 API（实测 `dir()` 名单，去掉标准库与内部名）**：

```
capability()                    parse_document()              parse_document_for_gateway()
parse_blocks()                  make_block()                  ocr_image()
normalize_ocr_text()            blocks_to_prompt()            blocks_to_omni_rows()
table_to_html()                 safe_read_path()              OMNI_COLUMNS
```

**`capability()` 的 12 键**：`success` / `checked_at` / `text_backend` /
`text_backend_version` / `table_backend` / `render_backend` / `ocr_engines` /
`ocr_ready` / `tesseract_cmd` / `winocr_lang` / `defaults`（6 子键：
`max_pages` / `ocr_lang` / `ocr_dpi` / `table_strategy` / `enable_ocr` / `hybrid_ocr`）/
`degraded`。

**关键设计决定**：

- **`file_too_small` 下限 1024B。** PDF 有固定文件头与最小交叉引用表，
  低于该值不可能是合法 PDF。裸最小 PDF 约 605B，所以 demo 的 `_minimal_pdf`
  必须用内容流里的 `%` 注释行把体积顶过 1024B —— 否则「无 fitz 环境的降级样本」
  会被判成坏文件，兜底反而变成假失败。
- **CJK 字体必须显式 `fontname="china-s"`。** pymupdf 2.x 下 `insert_text`
  默认字体 `helv` 是 Latin-1，中文会落成 `··`；写 `cjk` 则报
  `need font file or buffer`。这不是解析器缺陷，是夹具（造样本 PDF）的坑，
  但极易被误诊成「解析器吃掉了中文」。
- **`doc.tobytes()` 不能传 `"pdf"`。** pymupdf 2.x 首个位置参数是 `garbage:int`，
  传字符串直接 `TypeError(PdfWriteOptions_do_garbage_set)`。
- **表格用 `lines` 策略。** 蓝本生产化建议的 `vertical_strategy: lines,
  horizontal_strategy: lines` 已作为默认（`defaults.table_strategy="lines"`）。
  不画线的「表格」只是对齐文本，会被当纯文本块 —— 这是**正确行为**，
  demo 的 `_draw_table` 因此真的画线。
- **`safe_read_path`**：仓根 + 系统临时目录 + `DOCPARSE_ALLOW_ROOTS`，
  白名单外一律拒绝（安全硬规则禁止项⑧ 路径穿越）。视频侧**复用同一函数、
  不新建 env**，理由是「安全硬规则⑧ 只应有一个允许根清单」。

### 3.2 `video_preprocessor_service` — 视频核（478 行，Stage-3）

蓝本**没有** `video_preprocessor`，本服务按 document_parser 同构范式补齐。

**`video_parse` 六态（模块常量）**：

| 常量 | 值 | 含义 | 是否失败 |
|---|---|---|---|
| `VIDEO_NO_INPUT` | `NO_VIDEO` | 本次请求没带视频（**不是失败**） | 否 |
| `VIDEO_FRAMES_OK` | `FRAMES_EXTRACTED` | 至少抽到 1 帧 | 否 |
| `VIDEO_FAILED_NO_FRAMES` | `FAILED_NO_FRAMES` | 容器打得开但一帧都读不出 | ✅ |
| `VIDEO_FAILED_DECODE` | `FAILED_DECODE` | cv2 打不开（损坏 / 编码不支持） | ✅ |
| `VIDEO_FAILED_NO_DECODER` | `FAILED_NO_DECODER` | cv2 或 numpy 缺失，本层无解码能力 | ✅ |
| `VIDEO_PARSE_ERROR` | `VIDEO_ERROR` | 入参不合法（bytes 与 path 都没有 / 类型错 / 路径越界） | ✅ |

`VIDEO_PARSE_STATES` = 全 6 值；`VIDEO_FAILED` = 后 4 值（与 `ens.PARSE_FAILED` 同语义）。

**公开 API**：`capability()` / `decode_video()` / `empty_meta()` / `make_frame()` /
`frames_to_prompt()` / `video_summary_line()` + 上述常量 +
`DEFAULT_MAX_FRAMES=16` / `DEFAULT_STRIDE=0` / `DEFAULT_ENABLE_OCR=False`。

**`capability()` 的 15 键**：`success` / `checked_at` / `decode_backend` /
`decode_backend_version` / `numpy_version` / `ffmpeg_builtin` / `ffmpeg_cmd` /
`ffprobe_cmd` / `writer_backend` / `ocr_engine_source` / `ocr_engines` /
`ocr_ready` / `decode_ready` / `defaults`（4 子键）/ `degraded`。

- `decode_backend` / `writer_backend` = `"opencv" if cv2 is not None else ""`
- `ffmpeg_builtin` = `"FFMPEG" in cv2.getBuildInformation().upper()`
- `ffmpeg_cmd` / `ffprobe_cmd` 恒为空是**本机真值而非缺陷**：
  cv2 的内建 FFMPEG 后端不需要系统 ffmpeg 二进制
- `ocr_engine_source = "document_parser_service"`（明示 OCR 是委托的，不是自建链）

**`empty_meta()` 的 22 键**（键序即契约）：`success` → `video_id` → `source_uri` →
`source_id` → `tenant_id` → `video_parse` → `decode_backend` → `frame_count_total` →
`frames_scanned` → `frames_decoded` → `duration_sec` → `fps` → `width` → `height` →
`stride` → `ocr_engine` → `ocr_frames` → `confidence_min` → `errors` → `degraded` →
`elapsed_ms` → `parsed_at`。

> ⚠️ 反直觉但已实测：`decode_backend` **即使 `NO_VIDEO` 也是 `"opencv"`**。
> 它上报的是「本机有什么能力」，不是「这次用了什么」。把它写成空串会让
> capability 与 meta 对不齐。

**`make_frame()` 的 12 键**：`frame_id` / `index` / `sample_index` / `time_sec` /
`width` / `height` / `ocr_applied` / `ocr_engine` / `text` / `confidence` /
`source_uri` / `source_id`。**无像素字段。**

**三处刻意不照搬 document_parser**：

1. **不设 1024B 下限。** 视频容器没有等价的「最小合法体积」，
   一个 30 帧 64x48 的 mp4v 短片完全可能低于该值。设下限只会误判合法输入，
   故解码成败一律以 cv2 的嗅探结果为准。
2. **帧不携带像素二进制。** 与其靠 `scrub_payload` 事后脱敏，
   不如在类型上就不产出（红线①）。
3. **`VideoCapture` 只吃路径不吃 bytes。** bytes 入参先落系统临时目录
   （该目录本就在 `dps._allowed_roots` 白名单内），`finally` 里 unlink，不残留。

**类型闸门（fail-closed 的关键一处修复）**：

```python
if video_bytes is not None and not isinstance(video_bytes, (bytes, bytearray)):
    return _done([], VIDEO_PARSE_ERROR, success=False,
                 errors=["video_bytes_not_str_or_bytes"],
                 degraded=["no_video_payload"])
```

原先只判 `isinstance(video_bytes, str)`，`int`/`dict` 会一路落到 `tempfile` 的
`fh.write()` 抛 `TypeError`，违背「`decode_video` 永不抛异常」的承诺。
现改为「非 None 且非 bytes 家族即拒」，由 `test_video_stage_bad_bytes_type_fails_closed_instead_of_raising` 钉死。

**抽帧策略**：`_stride_of(total, max_frames, stride)` — 显式 stride 优先；
`total <= 0 or max_frames <= 0` → 1；否则 `max(1, ceil(total / max_frames))`。
`_scan` 全序读 + `idx % stride` 抽样，**不用** `cap.set(CAP_PROP_POS_FRAMES)`
（seek 在部分容器上不准，会给出错误的 `time_sec`）。

**Prompt 侧两个纯函数**：

- `video_summary_line(meta)` →
  `[视频·{video_parse}] {w}x{h}, {dur:.1f}s@{fps:.1f}fps, 总帧 {frame_count_total}, 抽帧 {frames_decoded}(步长 {stride})`
- `frames_to_prompt(frames, video_conf_min=0.25)` → 每帧
  `[第{index}帧·{ts:.1f}s·{ocr_engine}] {text}`，**过滤掉 `confidence < 0.25`
  与空文本的帧**（低置信度 OCR 结果进 Prompt 会污染回答，且调用方无从察觉）

### 3.3 `document_store_service` — 落库与台账（783 行，Stage-4）

**公开 API**：`init_db()` / `connect()` / `home()` / `db_path()` / `status()` /
`store_document()` / `mirror_rows()` / `normalize_row()` / `content_key()` /
`record_parse()` / `get_parse()` / `list_parses()` / `list_ledger()` / `ledger()` /
`list_knowledge()` / `knowledge_count()` / `knowledge_counts()` / `parse_stats()` /
`pg_capability()` / `write_pg()` + 常量。

**常量**：`DB_RELPATH`（`.trae/docparse.db`）、`PG_TABLE`、
`EVENT_PARSE` / `EVENT_MIRROR` / `EVENT_ERROR` / `EVENT_PG_WRITE` / `EVENT_PG_SKIP`、
`PG_OK` / `PG_SKIP` / `PG_ERROR` / `PG_UNAVAILABLE` / `PG_DISABLED`。

**env（3 个）**：`DOCPARSE_HOME`（库根目录）、`DOCPARSE_PG_ENABLED`、`DOCPARSE_PG_DSN`。

**两条设计铁律**：

1. **`ok` 与 `verdict` 不等价。** `store_enabled=False` 时干跑记
   `ok=True, verdict="unknown"`，`detail="store_disabled_by_caller"`。
   ⇒ 上层判 degraded **必须**用 `not s.get("ok", True)`，
   **不能**用 `verdict != "correct"`，否则调用方主动干跑会被误报成降级。
2. **PG 不可用不阻断本地落库。** `write_pg` 的失败只进 `store_ledger`
   （`PG_ERROR` / `PG_UNAVAILABLE`），SQLite 镜像照常写。
   蓝本的 `omni_knowledge` 映射是「后续接入向量库时可直接用」，
   不是「必须现在就有 PG」。

**测试夹具铁律**（p0/p1/p2 共用）：

- `DOCPARSE_PG_DSN` / `DOCPARSE_PG_ENABLED` **一律 `delenv`**，
  绝不 `setenv off` —— 设成 `off` 会走「显式关闭」分支，
  与「环境变量不存在」是两条不同代码路径，测试就再也覆盖不到默认行为。
- `DOCPARSE_HOME` → `tmp_path`，夹具内必须调 `store.init_db()`。
- p2 夹具额外 `delenv` vps 的 4 个 env（`_ENV_MAX_FRAMES` / `_ENV_STRIDE` /
  `_ENV_ENABLE_OCR` / `_ENV_OCR_LANG`），防止开发者 shell 里的残留值改变抽帧行为。

### 3.4 `document_ensemble_service` — 编排与契约（1251 行）

**段名常量**：`STAGE_ROUTER="modality_router"` / `STAGE_DOCUMENT="document_parser"` /
`STAGE_VIDEO="video_preprocessor"` / `STAGE_VISION="vision_encoder"` /
`STAGE_AUDIO="audio_preprocessor"` / `STAGE_STORE="knowledge_store"` /
`STAGE_FORMATTER="response_formatter"`；`STAGES` = 该 7 元组。
**枚举**：`NO_DOCUMENT` / `PARSE_FAILED`（3 值元组）；`GATEWAY_MAX_PAGES = 50`。

**公开 API**：`route_modalities()` / `run_document_stage()` / `run_video_stage()` /
`run_vision_stage()` / `run_audio_stage()` / `compose_prompt()` / `format_response()` /
`run_ensemble()` / `observe()` / `doc_audit()` / `video_audit()` / `image_audit()` /
`audio_audit()` / `degrade_prefix()` / `response_confidence()` / `ocr_conf_min()` /
`find_payload_paths()` / `scrub_payload()` / `public_stage_plan()`。

**`run_ensemble` 完整签名**：

```python
def run_ensemble(body: dict, *, evidence: list | None = None, answer_text: str = "",
                 source_type: str = "document", tenant_id: str = "",
                 store_enabled: bool = True, write_pg_enabled: bool = True,
                 max_pages: int | None = None, enable_ocr: bool | None = None,
                 hybrid_ocr: bool | None = None, model: str = "omni-1",
                 with_blocks: bool = True, observe_after: bool = True,
                 max_frames: int | None = None,
                 enable_video_ocr: bool | None = None,
                 feature_dim: int | None = None, max_side: int | None = None,
                 max_images: int | None = None, collect_stats: bool | None = None,
                 audio_model: str | None = None, audio_language: str | None = None,
                 max_segments: int | None = None,
                 enable_diarization: bool | None = None) -> dict:
```

全部 kw-only（`*` 之后），新增参数不破坏既有调用点。
P3 追加的 8 个 kw（`feature_dim` / `max_side` / `max_images` / `collect_stats` /
`audio_model` / `audio_language` / `max_segments` / `enable_diarization`）**一律
`None` 默认**，`None` 即「不覆盖，交给 `ves` / `aps` 各自的 `VISIONPARSE_*` /
`AUDIOPARSE_*` env」—— 沿用 `max_frames` / `enable_video_ocr` 的既有先例，
编排层本身仍然**零 env**。
`compose_prompt` 同理 —— 它的**唯一外部调用点在 p2 的 L320 附近**，
所以加 kw-only 参数是安全的（已实施）。

**`out` 的 19 键 + 1 条件键**（探针实测 `len(out) == 19`，键序即契约）：
`success` / `request_id` / `trace_id` / `parse_id` /
`verdict` / `stages` / `stage_plan`（已脱敏）/ `prompt` / `doc_blocks` /
`video_frames` / `video_meta` / `image_features` / `image_meta` / `audio_segments` /
`audio_meta` / `meta` / `store` / `response` / `elapsed_ms`
（+ `observe_after=True` 时的 `observation`）。
`image_features` / `audio_segments` 同受 `with_blocks` 控制（`False` 时裁空），
`image_meta` / `audio_meta` 恒为完整审计元数据。

**`video_audit(meta)` 的 19 键**（键序即契约）：`video_parse` / `decode_backend` /
`video_id` / `duration_sec` / `fps` / `width` / `height` / `frame_count_total` /
`frames_scanned` / `frames_decoded` / `stride` / `ocr_engine` / `ocr_frames` /
`confidence_min` / `video_frame_count` / `parse_error` / `degraded` / `errors` / `elapsed_ms`。

- `video_frame_count = len(frames)`（注意与 `frame_count_total` 不同：
  前者是抽出的帧数，后者是容器声明的总帧数）
- `parse_error = str(meta.get("error") or "; ".join(meta.get("errors") or []))[:300]`
  （截断 300 字符，防止异常文本把响应撑爆）

**Stage-3 的 `detail` 格式**（进 `stages[]`，红线② 的可读载体）：

```
video_parse={video_parse}; frames={len(frames)}; ocr_engine={ocr_engine or 'none'}; backend={decode_backend or 'none'}
```

**`response_confidence` 封顶逻辑**：

```python
base = min(0.99, 0.5 + 0.1 * len(evidence))
if 有块: return min(base, round(0.35 + 0.6 * conf_min, 2))
if 失败档: return min(base, 0.2)
```

⇒ 解析失败时置信度**最多 0.2**，调用方即使忽略 `degraded` 也能从分数上看出异常。

**`omni.stages` 恒 6 段的口径（易踩坑，必须写清）**：
`format_response` 被调用时已完成的是**前 6 段**（router / document / video /
vision / audio / store），第 7 段（response_formatter 自己）
由 `run_ensemble` 事后追加。所以：

- `len(response["omni"]["stages"]) == 6 == len(ens.STAGES) - 1`
- `len(out["stages"]) == 7`（顶层恒 7 段）
- 两者**互不别名**：L946 处写的是 `"stages": list(stages)`，显式拷贝。
  若写成 `"stages": stages`，事后 append 会让 `omni.stages` 也变成 7 段，
  契约断言当场挂。

附录 B 的 demo 输出实证：四档的 `stages=` 都恰好 6 段（含 `vision_encoder` /
`audio_preprocessor` 两条，且空模态时二者均为 `correct`）。

### 3.5 `document_parser_routes` — 观测面（200 行，9 个 GET，零写入端点）

| # | 方法 | 路径 | 用途 |
|---|---|---|---|
| 1 | GET | `/api/docparse/capability` | `dps.capability()` + `vps.capability()` 实况 |
| 2 | GET | `/api/docparse/status` | 模块总状态（后端可用性、降级项） |
| 3 | GET | `/api/docparse/pg` | PG 写路径能力与状态 |
| 4 | GET | `/api/docparse/stats` | `store.parse_stats()` 聚合 |
| 5 | GET | `/api/docparse/parses` | 解析事件列表 |
| 6 | GET | `/api/docparse/parses/{parse_id}` | 单次解析详情 |
| 7 | GET | `/api/docparse/knowledge` | `omni_knowledge` 镜像行 |
| 8 | GET | `/api/docparse/knowledge/counts` | 按类型/来源计数 |
| 9 | GET | `/api/docparse/ledger` | `store_ledger` 台账 |

**为什么全 GET、零写入**：解析是重活且要收文件字节，不能挂在只读观测面上。
由 `test_routes_expose_no_write_endpoints` 钉死，新增写端点即挂测试。
（对照：bugfix 模块是 10 个 GET，由 `test_routes_expose_no_decision_endpoints` 钉死 ——
**两个模块的端点数与测试名不同，不得混用。**）

装配点：`main.py` **L523-524**。

### 3.6 `omni_gateway_docparse_adapter` — 注入层（342 行）

见 §2.4。补充一条设计取舍：

**为什么用 monkey-patch 而不是继承/组合**：`omni_gateway` 的调用点分散在多个
路由处理函数里，改成组合需要动 gateway 本体（违背裁定①）。
`install`/`uninstall` + `_DOCPARSE_ADAPTER_BACKUP` 的组合让「装了但随时可拆」
成为可测试的性质，`verify_contract` 的 arity 校验则把「gateway 改了签名」
从运行时静默错乱提前到安装时显式失败。

---

## 4. 输出契约与 Prompt 工程化

### 4.1 `doc_blocks` JSON（蓝本要求的最终产物）

块 `type` 由 `document_parser_service` 的模块常量承载（probe 实测 11 个常量）：

| 常量 | 值语义 | 产生条件 |
|---|---|---|
| `BLOCK_TEXT` | 文字型 PDF 的文本块 | pymupdf 文字层非空 |
| `BLOCK_TABLE` | 表格块（含 `table_index`） | pdfplumber `lines` 策略识别到带线表 |
| `BLOCK_OCR_TEXT` | OCR 文本块 | 无文字层且 OCR 成功 |
| `BLOCK_BLANK` | 空白页 | 文字层 + 表格 + OCR 三路全空 |
| `BLOCK_ERROR` | 解析错误块 | 坏字节 / 超小文件 / 页数越界 |
| `BLOCK_OCR_ERROR` | OCR 失败终点块 | 四级降级链全部走完仍无文本 |

`BLOCK_TYPES` 为上述六者的元组，是「块类型只可能是这六种」的唯一真值来源。

**每块必带的审计字段**（对应蓝本生产化建议第 5 条「后续接入向量库时可直接映射到
`omni_knowledge` 表」）：`block_id`（uuid）、`page`、`content`、`confidence`、
`source_uri`、`source_id`；表格块额外带 `table_index`。

**confidence 常量**：`TEXT_CONFIDENCE`（文字层）、`TABLE_CONFIDENCE`（表格）、
`WINOCR_CONFIDENCE`（winsdk OCR）。蓝本把 0.95 / 0.88 直接写死在 dict 字面量里，
本仓提成常量 —— 理由是这三个值会同时被 `response_confidence` 的上限计算读取，
两处各写一遍必然漂移。

**`OMNI_COLUMNS`**：`blocks_to_omni_rows()` 输出的列清单，与
`store_document` 写入 `omni_knowledge` 的字段一一对应，是「块 → 行」的唯一映射契约。

### 4.2 六态 `doc_parse` × 六态 `video_parse` 对照

| `doc_parse`（dps） | 含义 | 触发降级前缀 | 对应 `video_parse`（vps 常量） |
|---|---|---|---|
| `TEXT_LAYER` | 文字层解析成功 | 否 | `VIDEO_FRAMES_OK` = `FRAMES_EXTRACTED` |
| `OCR_APPLIED` | 走 OCR 后成功 | 否 | `VIDEO_NO_INPUT` = `NO_VIDEO`（无视频，非失败） |
| `NO_DOCUMENT` | 本次请求没带文档 | 否 | `VIDEO_FAILED_NO_FRAMES` = `FAILED_NO_FRAMES` |
| `FAILED_NO_TEXT` | 有页无字且 OCR 未开 | **是** | `VIDEO_FAILED_DECODE` = `FAILED_DECODE` |
| `OCR_UNAVAILABLE` | OCR 引擎全缺 | **是** | `VIDEO_FAILED_NO_DECODER` = `FAILED_NO_DECODER` |
| `PARSE_ERROR` | 解析抛错 / 坏字节 | **是** | `VIDEO_PARSE_ERROR` = `VIDEO_ERROR` |

两侧的对称性来自同一套设计范式（`vps` 的模块 docstring 明写「按 document_parser
的同构范式补齐」），但有两处**刻意不对称**：

1. **`doc_parse` 的六值是字符串字面量，`dps` 没有导出 `DOC_PARSE_STATES` 之类的
   元组常量**；`video_parse` 的六值有 `VIDEO_PARSE_STATES`(6) 与 `VIDEO_FAILED`(后 4)
   两个元组。写测试时不要假设 dps 侧有同名常量可用。
2. **视频失败态不写 `degrade_prefix`**（见 §4.5 裁定④）。

`ens.NO_DOCUMENT` 与 `ens.PARSE_FAILED`（3 值元组
`("FAILED_NO_TEXT","OCR_UNAVAILABLE","PARSE_ERROR")`）在 ensemble 层有定义，
是 `run_cases` 期望档位的直接来源。

### 4.3 `blocks_to_prompt` 实证输出

以下为 demo（`scripts/document_ensemble_demo.py`，门 3）打印的 Prompt 前 400 字**原文**，
逐字未改：

```
【文档内容】
[第1页·文本] TABLE 采购合同关键条款
项目
金额
首付款
30%
尾款
70%
[第1页·表格 3x2] <table><thead><tr><th>项目</th><th>金额</th></tr></thead><tbody><tr><td>首付款</td><td>30%</td></tr><tr><td>尾款</td><td>70%</td></tr></tbody></table>
[第2页·文本] 第二条 交付与验收：乙方应于合同生效后30日内交付。

【问题】这份合同的尾款比例是多少？

请基于以上证据回答；如证据不足请明确说明。
```

可提炼的**四条格式契约**（均已被上表实证，非推断）：

- 结构固定为 `【文档内容】` → 每块一行 `[第N页·类型]` → `【问题】…` → 收尾指令句。
- 文本块标记 `[第N页·文本]`，表格块标记 `[第N页·表格 RxC]`（R=行数，C=列数）。
- 表格内容由 `table_to_html()` 转成语义化 `<table>`（`<thead>` / `<tbody>` / `<th>` / `<td>`），
  而不是蓝本的 `json.dumps(rows)`。**理由**：LLM 对 HTML 表格的列对齐理解显著优于
  嵌套 JSON 数组，且 `normalize_ocr_text` 之后的单元格文本能原样保留换行语义。
- 视频段由 `compose_prompt` 追加（L612-626），走 `vps.frames_to_prompt()`；
  `frames_to_prompt` 会**过滤低置信度与空文本帧**（p2 测试
  `test_frames_to_prompt_filters_low_confidence_and_empty_text` 钉死：conf 0.91 的
  「合同封面」保留、conf 0.10 的「模糊字幕」与空文本帧丢弃）。

**红线① 在 Prompt 层的结构性保证**：`compose_prompt` 只接受 `doc_blocks` 与 `frames`，
两者的字段类型都是标量字符串/数字，**二进制在类型上就进不去** —— 不依赖事后脱敏。

### 4.4 视图键清单（全部为 probe / 测试实测精确键数）

| 视图 | 键数 | 键名（逐字） |
|---|---|---|
| `stage_plan` | 19 | `audio, document, enable_audio, enable_document, enable_image, enable_retrieval, enable_video, images, modalities, query_text, reasoning_strength, request_id, routed_at, stream, tenant_id, tool_choice, tools, trace_id, video` |
| `stage_plan.document` | 8 | `source_id, uri, bytes, bytes_origin, origin, scene, max_pages, decode_error` |
| `stage_plan.video`（有视频） | 3 | `bytes, source_id, uri`（body 原样透传，`bytes` 仍是 base64 str） |
| `stage_plan.video`（无视频） | 0 | `{}` |
| `out`（`run_ensemble` 返回） | 20 (+1) | `success, request_id, trace_id, parse_id, verdict, stages, stage_plan, prompt, doc_blocks, video_frames, video_meta, image_features, image_meta, audio_segments, audio_meta, meta, store, response, elapsed_ms` + 条件键 `observation` |
| `response` 顶层 | 10 | `id, object, created, model, choices, usage, route, confidence, degraded, omni` |
| `response.omni` | 14 | 含 `stages`(6 段) / `doc` / `video` / `image` / `audio` |
| `omni.doc` | 18 | 块数字段名是 **`doc_block_count`**（不是 `block_count`） |
| `omni.video` | 19 | 帧数字段名是 **`video_frame_count`**（不是 `frame_count`）；见下方键序 |
| `omni.image` | 16 | 特征数字段名是 **`image_feature_count`**（不是 `feature_count`）；见下方键序 |
| `omni.audio` | 20 | 段数字段名是 **`segment_count_out`**（与 `segment_count` 并存，见下方键序） |

**`omni.video` 19 键键序**（`video_audit()`）：

```
video_parse, decode_backend, video_id, duration_sec, fps, width, height,
frame_count_total, frames_scanned, frames_decoded, stride, ocr_engine,
ocr_frames, confidence_min, video_frame_count, parse_error, degraded,
errors, elapsed_ms
```

**`omni.image` 16 键键序**（`image_audit()`，L736-769）：

```
image_parse, pixel_backend, encode_backend, model_ready, image_id,
images_total, images_decoded, images_encoded, feature_dim, feature_norm_min,
stats_collected, image_feature_count, parse_error, degraded, errors, elapsed_ms
```

- **不出完整向量**：语义向量是图片内容的可逆近似，整个塞进响应等于绕过红线①
  的精神。完整向量只由 `out["image_features"]` 交出（受 `with_blocks` 控制），
  不进 `response`。
- `image_feature_count` 与 `images_encoded` 分开报，理由同 `video_frame_count`
  与 `frames_decoded`：前者是实际交出去的条数，后者是编码器真产出的条数，
  两者不等即说明中间有人动了特征。
- `parse_error` 由 `meta["errors"]`（复数）拼成并截断 300 字符 ——
  `ves.empty_meta` **没有** vps 那个单数 `error` 键，故这里刻意不照抄
  `video_audit` 的 `meta.get("error") or ...`；读一个生产者从不写的键，
  只会让后来者以为存在这条通路。

**`omni.audio` 20 键键序**（`audio_audit()`，L772-805）：

```
audio_parse, probe_backend, asr_engine, diarization_engine, audio_id,
sample_rate, channels, sampwidth, duration_sec, frames_read, rms, peak,
transcribed, segment_count, segment_count_out, confidence_min, parse_error,
degraded, errors, elapsed_ms
```

- `transcribed` 与 `segment_count` 必须**同时**报：本机无 whisper 时 `parse_audio`
  走 `FAILED_NO_ASR` —— probe 真值齐全（采样率/时长/RMS 都是实测）但转写为零。
  只报 probe 数值会被读成「这段音频没人说话」，只报 `segment_count` 又看不出
  「到底读没读到音频」。这正是红线② 要消灭的静默失败。
- 红线③：`asr_engine` / `probe_backend` / `diarization_engine` 恒非空，
  无后端时是 `"none"`（`aps.empty_meta` 已填），这里再兜一次是为了 meta 缺键
  （如 Stage-5 崩溃后手搓）时也不留空串。

**`omni.stages` 恒 6 段 vs 顶层 `stages` 恒 7 段**（决定性口径，写错会挂测试）：
`format_response` 被调用时已完成的是前 6 段（router / document / video /
vision / audio / store），第 7 段 formatter 由 `run_ensemble` **事后追加**。故
`len(response["omni"]["stages"]) == 6 == len(ens.STAGES) - 1`，
而 `out["stages"]` 恒 7 段。两者**互不别名** —— L946 写的是 `"stages": list(stages)`
显式拷贝；若写成 `"stages": stages`，后续 append 会同时污染 `omni.stages`。

**正文位置**：`response["choices"][0]["message"]["content"]`。
**`response["answer"]` 不存在**，降级前缀是拼在这个 content 开头的。

**gateway 侧的精确键约束**：`parse_document` 返回值必须**精确 8 键**，
`_parse_meta` 必须**精确 6 键**（适配层 `_to_parsed` / `_parse_meta` 由
`verify_contract` 的 arity 校验看守）。

### 4.5 `confidence` 与 `degraded` 口径

**`response_confidence` 三段计算**（实证公式）：

```
base = min(0.99, 0.5 + 0.1 * len(evidence))
有块  → min(base, round(0.35 + 0.6 * conf_min, 2))
失败档 → min(base, 0.2)
```

demo 的两个活证据：

- `document_text_layer` 档 `evidence=[]` ⇒ `base = min(0.99, 0.5+0) = 0.5`，实测 `conf=0.5`。
- `bad_bytes` 档实测 `conf=0.2`，正是失败档封顶值。

**`degrade_prefix(meta)`** →
`f"【本地降级模式】文档解析失败({dp})，以下回答未采信文档原文。\n"`
（`dp` = 实际降级档位字符串）。

**用户裁定④原文**（逐字，本模块最高约束之一）：

> 「只把 response.degraded 置 True，让结构化字段诚实。前缀与 confidence 仍专属文档解析降级档（FAILED_NO_TEXT/OCR_UNAVAILABLE/PARSE_ERROR），避免把 router 故障混进文档语义。改动面最小，只动 format_response 的 degraded 计算 + 1 处测试断言。」

落地后果：**Stage-1 router 崩溃**与**视频失败**都只经 `stages[].ok=False` 点亮
`response.degraded`，**不动正文、不动 confidence**。红线② 要的「调用方看得见」
依然成立，只是载体从「正文前缀」换成「结构化字段 + `omni.video` 档位」。

**★ `ok` 与 `verdict` 不等价（最易写错的判据）**：

| 场景 | `ok` | `verdict` | `detail` |
|---|---|---|---|
| `store_enabled=False` 干跑 | **True** | `unknown` | `store_disabled_by_caller` |
| `bad_bytes`（demo 实测） | **True** | `incorrect` | 解析明确失败但 stage 未崩 |

⇒ **`degraded` 的判据必须用 `not s.get("ok", True)`，绝不能用 `verdict != "correct"`**，
否则调用方主动关落库会被误报成降级。

**「本模态无输入」的 verdict 先例 = `correct`**：`no_document` 档四段全 `correct`，
靠 `meta.degraded = ["no_document_in_request"]` 表达显式降级。视频侧同构为
`no_video_in_request`（p2 测试
`test_video_stage_without_video_is_correct_not_failure` 钉死）。

**顶层 `verdict` 归约规则**：全 correct → `correct`；任一 incorrect → `incorrect`；
否则 → `unknown`（fail-closed，校验不了绝不谎报 correct）。

---

## 5. 触发面：只有两条受控路径

| # | 路径 | 载体 | 用途 |
|---|---|---|---|
| ① | `omni_gateway` Stage-2 适配层 | `services/omni_gateway_docparse_adapter.py`（342 行，13 个函数） | **真生产入口** |
| ② | `scripts/document_ensemble_demo.py`（316 行） | 本机脚本，退出码 0/1 | 端到端门禁（门 3） |

**为什么没有第三条（HTTP 解析端点）**：观测面 9 个端点全为 GET，由
`test_routes_expose_no_write_endpoints` 钉死。解析要收文件字节且是重活，
挂在只读观测面上会同时破坏「只读声明」（安全硬规则强制项②）与
「重活不得阻塞事件循环」两条约束。

**适配层 13 个函数**（probe 实测，逐字）：

```
_arity, _backup, _check_symbol, _error_parsed, _parse_meta, _to_parsed,
build_prompt, capability, degrade_prefix, install, response_confidence,
uninstall, verify_contract
```

调用形态：`verify_contract(module)` 先行校验（arity + 符号存在），
通过后 `install(module)` 注入，`uninstall(module)` 还原
（备份挂在 `BACKUP_ATTR = "_DOCPARSE_ADAPTER_BACKUP"`）。
`verify_contract` 失败即显式抛错，**不做半安装**。

**demo 的四档用例与期望档位**（`run_cases`，逐字）：

| 档名 | `expect_doc_parse` | `expect_video_parse` |
|---|---|---|
| `document_text_layer` | `("TEXT_LAYER", "OCR_APPLIED")` | `(VIDEO_NO_INPUT,)` |
| `no_document` | `(ens.NO_DOCUMENT,)` | `(VIDEO_NO_INPUT,)` |
| `bad_bytes` | `ens.PARSE_FAILED`（3 值） | `(VIDEO_NO_INPUT,)` |
| `video_frames` | `(ens.NO_DOCUMENT,)` | `_video_expect(bool(video))` |

`_video_expect` **按 `vps.capability()["decode_backend"]` 三分档**（无后端 →
`FAILED_NO_DECODER`；有后端无字节 → `FAILED_DECODE`；有后端有字节 →
`FRAMES_EXTRACTED`）。**为什么不放宽成「任意档位都算过」**：红线② 要的是诚实
而不是恒成功，放宽等于亲手丢掉视频段的验收信号。**为什么也不写死
`FRAMES_EXTRACTED`**：那样 demo 在没装 cv2 的机器上恒红，门禁就不再可用。

**`main()` 的 PASS 判据**：`ok = all(r["doc_parse_ok"] and r["video_parse_ok"] for r in rows)`
—— 两道期望都过才 PASS，`return 0 if ok else 1`。
`--json` 输出含 `capability` + `video_capability`；`--home` 默认
`tempfile.mkdtemp(prefix="docparse-demo-")`。

---

## 6. 安全与合规

### 6.1 三条红线的落点（逐条可验证）

| 红线 | 落点 | 验证手段 |
|---|---|---|
| ① 原始二进制不进 Prompt、不出对外视图 | `_STRICT_BYTE_KEYS`(9 键) / `_LOOSE_BYTE_KEYS`(`data,raw,payload`) / `_BASE64_MIN_LEN=512` / `_MAX_DEPTH=16` / `_REDACTED_PREFIX="<redacted:"` | `find_payload_paths()` 返回空；视频侧更强：**帧对象只有 12 个标量字段，类型上不含像素** ⇒ `find_payload_paths(frames) == []` |
| ② 不允许静默失败 | 每 stage 记 `ok / verdict / elapsed_ms / detail` 进 `stages[]`；降级档位在 **四处**原样透出：`omni.doc.doc_parse` / `omni.video.video_parse` / `omni.image.image_parse` / `omni.audio.audio_parse`；**只有**文档失败档把 `degrade_prefix` 写进回答正文，视频/视觉/音频失败一律不写（用户裁定④：前缀与 confidence 惩罚专属文档语义） | demo 四档全部打印档位；p2 `test_run_ensemble_with_video_keeps_ledger_and_red_lines` / `..._with_image_and_audio_keeps_ledger_and_red_lines` |
| ③ 引擎字段任何路径非空 | 五组字段受此约束：`ocr_engine`（doc/video）、`encode_backend` + `pixel_backend`（image）、`asr_engine` + `probe_backend` + `diarization_engine`（audio）。无内容/无后端填 `"none"`，有则填真实名 | demo 输出四档 `ocr_engine=none` 全部非空；探针实测本机 `encode_backend=none` + `asr_engine=none`（缺口 G5 的可审计证据），而 `pixel_backend=opencv` + `probe_backend=wave` 非空 |

**`scrub_payload` 为什么保留占位符而不删键**：删掉之后「上游到底传没传 PDF」在响应里
就看不出来了，排障时无法区分「没传文档」和「传了但被脱敏」。占位符
`<redacted:bytes:N>` / `<redacted:b64:N>` / `<redacted:payload:N>` 既不泄漏内容，
又保住可观测性（安全硬规则强制项① 日志脱敏的同源思路）。

**`_is_redacted` 存在的必要性**（一个真实的假阳性陷阱）：`find_payload_paths` 对
`_STRICT_BYTE_KEYS` 只看「值非空」，而 `scrub_payload` 刻意保留占位符。两者相遇时，
一份已经脱敏干净的视图会被判成泄漏 ⇒ `format_response` 的红线① 自检把
response_formatter 记成 `incorrect`，顶层 `verdict` 跟着变 `incorrect` ——
真泄漏与假泄漏不可区分，自检原语就失去信号价值。故两个函数**共用**
`_REDACTED_PREFIX` 常量，杜绝各自写死字面量后漂移。

### 6.2 与 `security-hard-coded.md` 的逐条映射

| 硬规则 | 本模块落点 |
|---|---|
| 禁止① `eval/exec/compile` | 无。`stage_plan` 一律 `json.loads`，失败退化为 `{}` |
| 禁止② 硬编码密钥 | 无。PG DSN 走 `DOCPARSE_PG_DSN` 环境变量；测试夹具对其 `delenv` |
| 禁止③ `subprocess` 拼接 / `shell=True` | 无 subprocess。`DOCPARSE_TESSERACT_CMD` 只作为 **pytesseract 的可执行路径**传入，不进 shell；vps 侧 `shutil.which("ffmpeg"/"ffprobe")` 仅做**探测**，不执行 |
| 禁止④ 反序列化不可信数据 | 无 `pickle` / `yaml.load` / `marshal` |
| 禁止⑤ SQL 字符串拼接 | `document_store_service` 全部占位符 + 参数绑定；`PG_TABLE` 是常量而非拼接结果 |
| 禁止⑥ 弱哈希做安全用途 | `store.content_key` 用 `hashlib` 做**内容去重键**，非签名/口令用途（与 `bugfix_embed_service.hash_embed` 同类显式豁免） |
| 禁止⑦ `math.random` 生成安全随机数 | 无。标识符一律 `uuid.uuid4()` |
| 禁止⑧ 路径穿越 | `dps.safe_read_path()` = 仓根 + 系统临时目录 + `DOCPARSE_ALLOW_ROOTS` 白名单，`Path.resolve()` 后校验仍在允许根内。**vps 复用同一函数，不新建 env** —— 安全硬规则⑧ 只应有一个允许根清单 |
| 禁止⑨ 关闭 TLS 校验 / 关 SQLite 外键 | 无 `verify=False`，无 `PRAGMA foreign_keys=OFF` |
| 禁止⑩ 异常堆栈/内部路径/SQL 回客户端 | `parse_error` 截断 300 字（`str(meta.get("error") or "; ".join(meta.get("errors") or []))[:300]`）；错误只给档位码与人话原因（如 `video_bytes_missing`），堆栈进 logger |
| 强制① 日志脱敏 | 载荷进日志前一律过 `scrub_payload` |
| 强制② 鉴权前置 / 只读声明 | 观测面 **9 个端点全 GET**，由 `test_routes_expose_no_write_endpoints` 钉死 |
| 强制③ fail-closed | `dps.parse_document` / `vps.decode_video` **永不抛异常**；能力缺失即产显式失败态（`OCR_UNAVAILABLE` / `FAILED_NO_DECODER`）而非空结果假装成功；`capability()` 如实上报，`decode_ready=False` 时带视频请求必出 `FAILED_NO_DECODER` |
| 强制④ 备份先于写入 | 落库为**追加型**（`record_parse` / `store_document`），无覆盖式写盘；适配层 `install` 前先 `_backup` 原函数到 `_DOCPARSE_ADAPTER_BACKUP` |
| 强制⑤ 只读资源不得被自动化改写 | 本模块**不触碰** `security-hard-coded.md` / `.vscode/` / `.trae/mcp.json`；只写 `{DOCPARSE_HOME}\.trae\docparse.db` |

**★ 一条必须记住的门禁局限**：`ruff.toml` 的 `select` 是
`E9,F,UP,B,SIM,RUF012,RUF015,RUF100`，**不含 `S`（bandit 规则集）**。
⇒ **`ruff check` 全绿 ≠ 代码安全**，§6.2 的映射表是唯一的安全约束面，
不得因为「门 1 过了」就跳过安全复核。

### 6.3 视频侧的三处环境约束（不是缺陷，是事实）

1. **不设 1024B 下限**：`dps` 的 `file_too_small` 门槛来自 PDF 有固定文件头与最小
   交叉引用表；视频容器没有等价的「最小合法体积」，一个 30 帧 64x48 的 mp4v 短片
   完全可能低于该值。设下限只会把合法输入误判成 FAILED，故解码成败一律以 cv2 嗅探为准。
2. **`cv2.VideoCapture` 只吃文件路径不吃 bytes**：故 bytes 入参先落系统临时目录
   （该目录本就在 `dps._allowed_roots` 白名单内），`finally` 里 `unlink`，不残留。
3. **落盘后缀走白名单** `_KNOWN_SUFFIXES`（10 个），不在表内一律 `.mp4` ——
   容器判定实际由 cv2 嗅探内容完成，后缀只是提示；白名单的意义是
   **杜绝把外部字符串拼进文件名**（禁止⑧ 的同源防护）。

---

## 7. 生产部署

### 7.1 环境变量全集（27 个 = dps 9 + vps 4 + ves 5 + aps 6 + store 3；ensemble 0 个）

**`document_parser_service.py`（907 行，9 个 env）**

| env | 默认值（`capability().defaults` 实测） |
|---|---|
| `DOCPARSE_MAX_PAGES` | `200` |
| `DOCPARSE_OCR_LANG` | `chi_sim+eng` |
| `DOCPARSE_OCR_DPI` | `150` |
| `DOCPARSE_TABLE_STRATEGY` | `lines` |
| `DOCPARSE_ENABLE_OCR` | `true` |
| `DOCPARSE_HYBRID_OCR` | `false` |
| `DOCPARSE_TESSERACT_CMD` | `""`（本机 tesseract 缺失） |
| `DOCPARSE_WINOCR_LANG` | `zh-CN` |
| `DOCPARSE_ALLOW_ROOTS` | 附加路径白名单（默认空，即只有仓根 + 系统临时目录） |

**`video_preprocessor_service.py`（478 行，4 个 env）**

| env | 默认值 |
|---|---|
| `VIDEOPARSE_MAX_FRAMES` | `16`（`DEFAULT_MAX_FRAMES`） |
| `VIDEOPARSE_STRIDE` | `0`（`DEFAULT_STRIDE`；0 = 按 max_frames 自动均分，正整数 = 强制固定步长便于复现） |
| `VIDEOPARSE_ENABLE_OCR` | `False`（`DEFAULT_ENABLE_OCR`；逐帧 OCR 在 winsdk 上单帧数百毫秒，打开必须由调用方显式决定） |
| `VIDEOPARSE_OCR_LANG` | 同 `DOCPARSE_OCR_LANG` 口径 |

**`vision_encoder_service.py`（639 行，5 个 env；常量名在 ves L88-92）**

| env | 默认值（夹取区间） |
|---|---|
| `VISIONPARSE_MODEL_PATH` | `""`（ves L158 `dps._env_str(..., "")`；本机无权重 ⇒ `model_path_set=False`、`image_parse=FAILED_NO_WEIGHTS`） |
| `VISIONPARSE_MAX_SIDE` | `224`（`DEFAULT_MAX_SIDE`，夹取 16-4096；224 是 CLIP-ViT-L/14 与 SigLIP-Base 的共同输入边长） |
| `VISIONPARSE_MAX_IMAGES` | `16`（`DEFAULT_MAX_IMAGES`，夹取 1-128；与 `route_modalities` 的 `images[:16]` 同量级，再兜一道防绕过 router 直调） |
| `VISIONPARSE_FEATURE_DIM` | `0`（`DEFAULT_FEATURE_DIM`，夹取 0-65536；**0 = 未指定**，维度只能由接入方给定，服务侧绝不写死 1024） |
| `VISIONPARSE_COLLECT_STATS` | `True`（`DEFAULT_COLLECT_STATS`；关掉即 `stats_collected=0`，`image_features[i].stats` 为空 dict） |

> CLIP 归一化常量 `CLIP_MEAN` / `CLIP_STD`（ves L106-107）**刻意不做成 env**：它是权重训练时的固定契约，做成可调旋钮只会制造「改了预处理但没换权重」的静默错配。

**`audio_preprocessor_service.py`（638 行，6 个 env；常量名在 aps L99-104）**

| env | 默认值 |
|---|---|
| `AUDIOPARSE_MODEL` | `base`（`DEFAULT_MODEL`；不做默认 `tiny` 是因为中文短语音在 tiny 上错字率足以让转写失去取证价值） |
| `AUDIOPARSE_LANGUAGE` | `""`（`DEFAULT_LANGUAGE`；空串 = 交给 Whisper 自动检测语种，写死 `zh` 会把外语会议转成乱码中文） |
| `AUDIOPARSE_MAX_SEGMENTS` | `200`（`DEFAULT_MAX_SEGMENTS`） |
| `AUDIOPARSE_MAX_BYTES` | `67108864`（`DEFAULT_MAX_BYTES = 64 * 1024 * 1024`；超限 ⇒ `AUDIO_ERROR` + `audio_bytes_too_large:...`） |
| `AUDIOPARSE_MAX_DURATION` | `600`（`DEFAULT_MAX_DURATION`；probe 只读前 10 分钟算 RMS，防一条 3 小时会议录音吃满内存） |
| `AUDIOPARSE_ENABLE_DIARIZATION` | `False`（`DEFAULT_ENABLE_DIARIZATION`；pyannote 需 HF token 下载受限权重，本机不可达 ⇒ 只留接口位，请求开启而不可用时记 `degraded=no_diarization`，**不算失败**） |

**`document_store_service.py`（783 行，3 个 env）**

| env | 说明 |
|---|---|
| `DOCPARSE_HOME` | sqlite 镜像根；DB 落在 `{DOCPARSE_HOME}\.trae\docparse.db`（`DB_RELPATH`） |
| `DOCPARSE_PG_DSN` | PG 写路径 DSN；**测试夹具一律 `delenv`** |
| `DOCPARSE_PG_ENABLED` | PG 写开关；**测试夹具一律 `delenv`，绝不 `setenv off`**（setenv 会让「未配置」与「显式关闭」两种状态不可区分） |

**`document_ensemble_service.py`（1251 行）零 env** —— 编排层的所有可调参数
（`max_pages` / `enable_ocr` / `hybrid_ocr` / `max_frames` / `enable_video_ocr` /
`store_enabled` / `write_pg_enabled`，以及 P3 追加的 `feature_dim` / `max_side` /
`max_images` / `collect_stats` / `audio_model` / `audio_language` / `max_segments` /
`enable_diarization`）都是 `run_ensemble` 的**关键字参数**，由调用方显式传入，
且 P3 那 8 个**一律 `None` 默认**（None 即不覆盖，交给 ves / aps 各自的
`VISIONPARSE_*` / `AUDIOPARSE_*` env）。理由：编排层的成本闸门若走 env，就会出现
「env 与调用方参数谁赢」的二义性；集中在函数签名上，`GATEWAY_MAX_PAGES = 50` 与
dps 默认 200 的关系一目了然（调用方不传就用 dps 的 env 默认）。
**编排层本身仍然零 env** —— P3 新增的 5 + 6 = 11 个环境变量全部归属
`vision_encoder_service` / `audio_preprocessor_service` 两个服务文件，
不在编排层出现第二次。

### 7.2 成本闸门与并发建议

| 闸门 | 值 | 蓝本依据 / 本仓调整 |
|---|---|---|
| `max_pages` | 200（gateway 路径 50） | 蓝本生产化建议①「max_pages 建议默认 200，避免超大 PDF 阻塞」；gateway 侧另设 `GATEWAY_MAX_PAGES = 50`，因其注释记明「100 页扫描报告实测 ~14min」 |
| `max_frames` | 16 | 视频侧的等价闸门 —— **抽帧数直接决定 OCR 调用次数，是 vps 唯一的成本放大器**；16 与 `stage_plan` 的 `images[:16]` 同量级，也是主流 VLM 单请求帧上限 |
| `ocr_dpi` | 150 | 蓝本写死 `fitz.Matrix(2, 2)`；本仓改为 **`DOCPARSE_OCR_DPI` 驱动 pixmap 渲染**，理由见 §1.2 附④ |
| 实例数 / 并发 | 1-2 | 蓝本生产化建议②「Python Backend 的 OCR 较重，instance_group 不要开太多 CPU 实例，建议 1-2 个」。本仓无 Triton ⇒ 等价手段是**不给解析开多线程池**，`dps` 用 `concurrent` + `asyncio` 只做页级并发的受控调度 |

### 7.3 本机能力真值（`capability()` 实测，部署前必须复核）

```json
{"checked_at": "2026-11-04T23:46:18+00:00", "defaults": {"max_pages": 200, "ocr_lang": "chi_sim+eng", "ocr_dpi": 150, "table_strategy": "lines", "enable_ocr": true, "hybrid_ocr": false}, "degraded": [], "ocr_engines": ["winsdk"], "ocr_ready": true, "render_backend": "pymupdf", "success": true, "table_backend": "pdfplumber", "tesseract_cmd": "", "text_backend": "pymupdf", "text_backend_version": "2.1", "winocr_lang": "zh-CN"}
```

视频侧（`vps.capability()` 15 键）关键真值：
`decode_backend="opencv"`（cv2 5.0.0，`getBuildInformation()` 含 FFMPEG）、
`ffmpeg_builtin=True`、`writer_backend="opencv"`、`ffmpeg_cmd=""`、`ffprobe_cmd=""`、
`ocr_engine_source` 指向 dps（不另起 OCR 链）。

**`ffmpeg_cmd` / `ffprobe_cmd` 恒为空是本机真值而非缺陷**：cv2 的内建 FFMPEG 后端
不需要系统 ffmpeg 二进制。**缺失依赖清单**（全部 `ModuleNotFoundError`）：
`av` / `imageio` / `imageio_ffmpeg` / `pymediainfo` / `ffmpeg`(py) / `moviepy`；
`shutil.which("ffmpeg")` / `which("ffprobe")` 均 `None`
⇒ **cv2 内建后端是本机唯一真实可用解码路径**，换机器必须重新跑 `capability()`。

### 7.4 依赖安装

```bash
pip install pymupdf pdfplumber pytesseract Pillow     # 蓝本口径，本仓已装
pip install opencv-python numpy                        # vps 解码所需（本机 cv2 5.0.0）
# 系统层 OCR（蓝本口径，Linux 容器）：
apt-get update && apt-get install -y tesseract-ocr tesseract-ocr-chi-sim
```

**Windows 本机的实际形态**：tesseract 二进制缺失 ⇒ `ocr_engines=["winsdk"]`
（`winsdk` 的 `Windows.Media.Ocr`，`winocr_lang="zh-CN"`）作为二级兜底顶上了，
`ocr_ready` 仍为 `true`。**四级 OCR 降级链**：
tesseract → winsdk → （无引擎时）显式 `OCR_UNAVAILABLE` → 任何 OCR 抛错时
显式 `BLOCK_OCR_ERROR` 块（**四级降级终点，绝不静默返回空文本**）。

### 7.5 部署验收矩阵

| 项 | 判据 | 通过条件 |
|---|---|---|
| 能力面 | `GET /api/docparse/capability` | `success=true`、`text_backend` 非空、`table_backend="pdfplumber"`、`ocr_ready=true`、`degraded=[]` |
| 视频能力 | 同端点的 `video_capability` | `decode_backend` 非空；若为空则带视频请求必出 `FAILED_NO_DECODER`（不得静默返回空 frames） |
| 落库 | `GET /api/docparse/stats` + `/knowledge/counts` | 三张表 `omni_knowledge` / `parse_ledger` / `store_ledger` 均有行 |
| PG | `GET /api/docparse/pg` | 未配置时 `status ∈ {PG_DISABLED, PG_UNAVAILABLE}`，**不得报 `PG_OK`** |
| 端到端 | `python -X utf8 -u scripts/document_ensemble_demo.py` | `RESULT=PASS`，退出码 0 |
| 红线① | 任一响应的 `stage_plan` | `find_payload_paths(...) == []` |
| 红线③ | 任一响应 | `ocr_engine` / `encode_backend` / `pixel_backend` / `asr_engine` / `probe_backend` / `diarization_engine` 六字段全为非空串（无后端时为 `"none"`） |

---

## 8. 稳定性防线与可观测性

### 8.1 三门禁（本模块的验收定义，全部本机实测）

cwd = `d:\网站架构设计\zhuxiang-jiu\backend`。

| 门 | 命令 | 实测结果 |
|---|---|---|
| **门 1** scoped ruff | `python -m ruff check services/document_parser_service.py services/document_ensemble_service.py services/video_preprocessor_service.py services/vision_encoder_service.py services/audio_preprocessor_service.py test_document_parser_p2.py scripts/document_ensemble_demo.py` | **exit 0 · `All checks passed!`** |
| **门 2** pytest | `python -X utf8 -m pytest test_document_parser_p2.py -o addopts="" -q` | **exit 0 · `58 passed in 5.14s`** |
| **门 3** demo | `python -X utf8 -u scripts/document_ensemble_demo.py` | **exit 0 · `RESULT=PASS`** |

三条命令的写法约束（都是踩过的坑，不是风格偏好）：

- `-o addopts=""`：`pytest.ini` 的 `addopts=-v --tb=short --strict-markers -ra`
  会让 `-q` 失效（两者互斥时 `addopts` 后展开），必须显式清空。
- `-X utf8`：PowerShell 下中文输出会乱码。
- `-u`：`python script.py > file 2>&1` 时 **stdout 是块缓冲**，进程未退出前
  print 不落盘；重定向看输出必须加 `-u`。
- **只看 exit code**：PowerShell 会把任何 stderr WARNING
  （如 `JWT_SECRET 未注入——正使用开发回退密钥`、cv2 的 `moov atom not found`）
  渲染成红字 `NativeCommandError`。`moov atom not found` 尤其要注意：
  它是 `test_video_garbage_bytes_reports_failed_decode_not_empty_frames`
  **故意喂坏字节**时 cv2 内建 ffmpeg 的噪音，属预期输出。

**测试规模真值**（probe 实测）：p0 = 595 行 / 35 个 `test_` 定义；
p1 = 557 行 / 27 个；p2 = 1457 行 / 55 个定义，pytest 实跑 **58 passed**（含参数化展开）。
合计 117 个 `test_` 定义。

### 8.2 fail-closed 的三层落点

| 层 | 落点 | 形态 |
|---|---|---|
| 解析层 | `dps.parse_document` | **永不抛异常**。坏字节 → `PARSE_ERROR` + 一个 `BLOCK_ERROR` 块；OCR 引擎缺失 → `OCR_UNAVAILABLE`；OCR 自身抛错 → `BLOCK_OCR_ERROR` 块。任何分支都返回结构完整的 `doc_blocks` |
| 编排层 | `ens.run_video_stage` / `run_document_stage` | 入参类型闸门：`video_bytes` **非 None 且非 bytes 家族即拒**（`errors=["video_bytes_not_str_or_bytes"]`）。这条闸门是补出来的真实缺陷 —— 原先只判 `isinstance(str)`，int/dict 会一路漏到 `tempfile` 的 `fh.write()` 抛 `TypeError`，违背「永不抛异常」的承诺 |
| 格式化层 | `ens.format_response` | 外层 `try/except` 兜底：formatter 自身炸了也要返回带 `stages[]` 的响应，不能让整条链变成 HTTP 500（500 意味着调用方连「哪一段挂了」都看不到，比降级更糟） |

fail-closed 的口径（安全硬规则强制项③）：**校验不了 ⇒ `unknown`，绝不谎报 `correct`**。

- `store_enabled=False` 的干跑：记 `ok=True, verdict="unknown"`，
  `detail="store_disabled_by_caller"`。「没写库」不是失败，但也不能说校验过了。
- `bad_bytes` 档（demo 实测）：`ok=True, verdict=incorrect`。
  ⇒ **`ok` 与 `verdict` 不等价**，这是本模块最容易写错的判据，见 §4.5。

### 8.3 降级矩阵（唯一真值来源）

| 触发条件 | `doc_parse` / `video_parse` | degrade_prefix 进正文 | `response.degraded` | confidence 影响 |
|---|---|---|---|---|
| 文字层有内容 | `TEXT_LAYER` | 否 | 由 `meta.degraded` 决定 | `base = min(0.99, 0.5+0.1*len(evidence))`，有块再 `min(base, 0.35+0.6*conf_min)` |
| 走了 OCR 且出文本 | `OCR_APPLIED` | 否 | 同上 | 同上 |
| 请求无文档 | `NO_DOCUMENT` | 否 | 否（`meta.degraded=["no_document_in_request"]`） | `0.5`（demo 实测） |
| 有文档但取不到文本 | `FAILED_NO_TEXT` | **是** | 是 | `min(base, 0.2)` |
| OCR 引擎全缺 | `OCR_UNAVAILABLE` | **是** | 是 | `min(base, 0.2)` |
| PDF 打不开 / 坏字节 | `PARSE_ERROR` | **是** | 是 | `min(base, 0.2)`（demo 实测 `0.2`） |
| 请求无视频 | `NO_VIDEO` | 否 | 否（`degraded=["no_video_in_request"]`） | 无 |
| 声明了视频但缺 bytes | `VIDEO_ERROR` | **否** | 是（`errors=["video_bytes_missing"]`） | 无 |
| bytes 类型不对 | `VIDEO_ERROR` | **否** | 是（`degraded=["no_video_payload"]`） | 无 |
| 解码器不可用 | `FAILED_NO_DECODER` | **否** | 是 | 无 |
| 解码失败 / 零帧 | `FAILED_DECODE` / `FAILED_NO_FRAMES` | **否** | 是 | 无 |
| 解出帧 | `FRAMES_EXTRACTED` | 否 | 否 | 无 |

「视频档一律不写 degrade_prefix」不是遗漏，是用户裁定④的直接后果
（前缀与 confidence 专属文档解析降级档，避免把非文档故障混进文档语义）。

### 8.4 观测面（9 个 GET，零写入端点）

```
GET /api/docparse/capability      # dps + vps 能力真值（换机器必查）
GET /api/docparse/status          # 模块总体状态
GET /api/docparse/pg              # PG 写路径档位（PG_DISABLED / PG_UNAVAILABLE / PG_OK / PG_ERROR）
GET /api/docparse/stats           # parse_stats()
GET /api/docparse/parses          # 解析事件列表
GET /api/docparse/parses/{parse_id}
GET /api/docparse/knowledge       # omni_knowledge 镜像行
GET /api/docparse/knowledge/counts
GET /api/docparse/ledger          # 台账
```

`routes/document_parser_routes.py` = 200 行，装配点 `main.py` **L523-524**。
「零写入端点」由 `test_routes_expose_no_write_endpoints` 钉死。

⚠️ **不得与 bugfix 模块混用**：bugfix 是 **10 个 GET** + 测试名
`test_routes_expose_no_decision_endpoints`；本模块是 **9 个 GET** + 测试名
`test_routes_expose_no_write_endpoints`。端点数与测试名都不同。

**为什么解析不挂端点**：解析是重活且要收文件字节，挂在只读观测面上会同时破坏
「零写入」承诺和「GET 不带 body」的 HTTP 语义。真生产入口是
`omni_gateway` 的 Stage-2 适配层（见 §5）。

### 8.5 台账（`stages[]` 与三张表的关系）

`response.omni.stages` 恒 **6 段**（`format_response` 被调用时只完成前 6 段：
router / document / video / vision / audio / store），
顶层 `out["stages"]` 恒 **7 段**（第 7 段由 `run_ensemble` 事后 append）。
两者互不别名：`format_response` 返回处（生产代码 L946）写的是
`"stages": list(stages)`（显式拷贝）。
**写成 `stages` 会让 append 污染 `omni.stages`**，变成两处都是 7 段 —— 这个 bug
不会报错，只会让「omni 视图恒 6 段」的契约静默失效。

三张 SQLite 表（库文件 `{DOCPARSE_HOME}\.trae\docparse.db`）：

| 表 | 事件常量 | 写入时机 |
|---|---|---|
| `parse_ledger` | `EVENT_PARSE` / `EVENT_MIRROR` / `EVENT_ERROR` | Stage-4 `record_parse` |
| `store_ledger` | `EVENT_PG_WRITE` / `EVENT_PG_SKIP` / `EVENT_ERROR` | PG 写路径（默认关） |
| `omni_knowledge` | — | `blocks_to_omni_rows` → `mirror_rows` |

### 8.6 回滚黄金法则

三门禁任一不过 ⇒ **回滚，而不是改测试**。

- 严禁为过测试改生产代码。例外：发现的是**真实生产缺陷**（如 §8.2 的类型闸门缺失），
  必须修，且在 docstring / 注释里记明「为什么原来那样写是错的」。
- 严禁放宽 demo 的期望档位。`_video_expect` 按 `capability()["decode_backend"]`
  三分档已经是最宽的正确形态；再放宽就等于亲手丢掉视频段的验收信号。
- 交付文件的改动面取证用 **mtime 排序表**，不用 `git diff` ——
  本模块交付文件全是 untracked（`??`），`git diff` 对它们**无输出**。

---

## 9. 全站整合（Reuse-First）

一页纸裁决：**哪些复用、哪些新建、为什么新建的不是重复造轮子**。

| 资产 | 裁决 | 依据 |
|---|---|---|
| `services/document_store_service.py` 的 `omni_knowledge` 表 | **复用** | 蓝本的生产化建议原文就是「审计字段可直接映射到 omni_knowledge 表」，列名未改 |
| `document_store_service.py` 的 SQLite 范式（`init_db` / `home()` / `db_path()` / fail-closed） | **复用** | 与 bugfix 模块的 store 同构，同一套 `DOCPARSE_HOME` 定位逻辑 |
| `omni_gateway.py` 的 `parse_document` / `_parse_meta` 契约（8 键 / 6 键） | **复用且不破坏** | 适配层先 `verify_contract` 再 `install`，符号或元数对不上就**拒绝安装**，不做半安装 |
| `omni_gateway.py` 本体 | **不改** | 用户裁定①。改动面收敛到 `omni_gateway_docparse_adapter.py`（342 行 / 13 函数），`BACKUP_ATTR="_DOCPARSE_ADAPTER_BACKUP"` 保证 `uninstall()` 能原样还原 |
| `.trae/rules/security-hard-coded.md` | **只读遵守** | 强制项⑤：只读资源不得被自动化改写。§6.2 逐条映射 |
| `ruff.toml` | **复用** | 不为本模块开例外规则集 |
| bugfix 模块的 `bugfix_embed_service` / `bugfix_rules_service` | **不复用** | 领域不同（规则库 vs 文档证据），共享代码只会让两边的契约互相牵连 |
| `services/document_parser_service.py`（907 行） | **新建** | 全站原先只有 gateway 的粗提取，无结构化块、无表格分流、无 OCR（缺口 G1/G2） |
| `services/video_preprocessor_service.py`（478 行） | **新建** | 视频模态全站为零（缺口 G4），蓝本也没给 |
| `services/vision_encoder_service.py`（639 行） | **新建（P3）** | 蓝本 `vision_encoder` 的落地形态。本机无编码器权重 ⇒ 诚实失败态 `FAILED_NO_WEIGHTS`，只产客观像素 stats，**绝不伪造 embedding** |
| `services/audio_preprocessor_service.py`（638 行） | **新建（P3）** | 蓝本 `audio_preprocessor` 的落地形态。本机无 whisper ⇒ 诚实失败态 `FAILED_NO_ASR`，由 stdlib `wave` 探针给出时长/采样率/电平 |
| `services/document_ensemble_service.py`（1251 行） | **新建** | 蓝本的 `config.pbtxt` ensemble DAG 在本仓无载体，需要一个进程内编排层承载七段顺序 + 契约视图 + 红线① 脱敏 |
| `routes/document_parser_routes.py`（200 行） | **新建** | 全站无解析可观测面 |
| `scripts/document_ensemble_demo.py`（316 行） | **新建** | 蓝本要求的「整套 Ensemble 端到端调用示例」，同时充当门 3 |
| `test_document_parser_p0/_p1/_p2.py` | **新建** | 三门禁的门 2 |

**「新建 7 个文件」不算膨胀的理由**：5 个 service + routes + scripts 各自有独立契约面，
彼此只通过 dict 与常量耦合；没有任何一个文件是「为了分层而分层」的空壳 ——
最短的 `document_parser_routes.py` 也有 200 行 9 端点。

**跨模块的唯一共享点是 `dps`**：`vps` 的 OCR 链直接复用 `dps.ocr_image` /
`dps.normalize_ocr_text`，不另起一套（`vps.capability()["ocr_engine_source"]`
如实指回 dps）。这是刻意的：两套 OCR 降级链会产出两个互相矛盾的 `ocr_engine` 值，
红线③ 就废了。

---

## 10. 实施路线图与里程碑验收门

P0/P1/P2 已全部落地并通过三门禁；P3 的视觉编码与 ASR 两项（P3a/P3b）**已落地并通过三门禁**
（用户授权「要继续补这两个」），只有中文 OCR 升级（P3c，缺口 G6）仍未授权、未实现。

| 里程碑 | 范围 | 交付物（行数实测） | 验收门 | 状态 |
|---|---|---|---|---|
| **P0** | 解析核 + 落库范式 + 观测面 | `document_parser_service.py` 907 · `document_store_service.py` 783 · `routes/document_parser_routes.py` 200 · `test_document_parser_p0.py` 595（35 个 `test_` 定义） | scoped ruff 0 + pytest 0 + `main.py` L523-524 装配可见 | ✅ 完成 |
| **P1** | 契约面 + gateway 注入 + 六态口径 | `document_ensemble_service.py` 1252（P3 接线后行数）· `omni_gateway_docparse_adapter.py` 342（13 函数）· `test_document_parser_p1.py` 557（27 个 `test_` 定义） | scoped ruff 0 + pytest 0 + `verify_contract` 拒绝半安装可复现 | ✅ 完成 |
| **P2** | 视频模态 + 端到端示例 | `video_preprocessor_service.py` 478 · `scripts/document_ensemble_demo.py` 316 · `test_document_parser_p2.py` 1458（52 个 `test_` 定义 / 实跑 **58 passed**，含参数化） | **三门禁全绿**（见 §8.1 命令与结果） | ✅ 完成 |
| **P3a** | 真实视觉编码（蓝本 `vision_encoder`） | `vision_encoder_service.py` 640 · ensemble Stage-4 接线 · p2 多模态段 | scoped ruff 0 + pytest 58 passed + demo `RESULT=PASS`（见 §10.5） | ✅ 完成（本机档位恒 `FAILED_NO_WEIGHTS`） |
| **P3b** | 真实 ASR（蓝本 `audio_preprocessor`） | `audio_preprocessor_service.py` 639 · ensemble Stage-5 接线 · p2 多模态段 | 同上 + 全家族回归 **120 passed** | ✅ 完成（本机档位恒 `FAILED_NO_ASR`） |
| **P3c** | 中文 OCR 升级 | — | — | ⛔ **未授权、未实现**（缺口 G6） |

### 10.1 P0 验收门（已过的具体判据）

- `dps.capability()["success"] == True` 且 `degraded == []`（本机实测，§7.3）。
- 六态 `doc_parse` 全覆盖：TEXT_LAYER / OCR_APPLIED / FAILED_NO_TEXT /
  OCR_UNAVAILABLE / PARSE_ERROR / NO_DOCUMENT，每态至少一个测试。
- 观测面 9 端点**全 GET**，由 `test_routes_expose_no_write_endpoints` 钉死。
- 红线③：`ocr_engine` 任何路径非空（无文档填 `"none"`）。P3 后此约束扩为六字段五组
  （`encode_backend` / `pixel_backend` / `asr_engine` / `probe_backend` / `diarization_engine`），
  见 §10.5。

### 10.2 P1 验收门

- `stage_plan` **19 键**、`document` 子字典 **8 键**精确断言（多键少键都算挂）。
- gateway 契约：`parse_document` 8 键、`_parse_meta` 6 键，`install()` 后
  `uninstall()` 能原样还原（`BACKUP_ATTR="_DOCPARSE_ADAPTER_BACKUP"`）。
- 红线①：`find_payload_paths(public_stage_plan(plan)) == []`。
- 红线②：三个文档失败档都把 `degrade_prefix` 写进 `choices[0].message.content`。

### 10.3 P2 验收门（三门禁的最终形态）

- 视频六态 `video_parse` 全覆盖，`VIDEO_PARSE_STATES` 恰 6 值、`VIDEO_FAILED` 恰 4 值。
- 帧对象 **12 个标量字段**，`find_payload_paths(frames) == []`（像素在类型上就出不去）。
- `omni.video` **19 键**、`response` 顶层 **10 键**精确断言（P2 当时 `omni` 顶层 **12 键**，
  P3 追加 `image` / `audio` 后为 **14 键**）。
- `omni.stages` 恒 **4** 段、顶层 `stages` 恒 **5** 段，且两者互不别名（P3 后为 **6** / **7** 段）。
  两者的当前口径见 §10.5。
- demo 四档（`document_text_layer` / `no_document` / `bad_bytes` / `video_frames`）
  全部符合期望档位 ⇒ `RESULT=PASS`、exit 0。

### 10.4 P3 落地登记（视觉 + ASR 已实现，中文 OCR 仍开放）

用户授权「要继续补这两个」⇒ 蓝本的 `vision_encoder` 与 `audio_preprocessor` 已落地并通过
三门禁；第 3 件（中文 OCR 升级，缺口 G6）**仍未授权、未实现**。

1. **真实视觉编码**（蓝本 `vision_encoder`，CLIP-ViT-L/14 或 SigLIP）—— ✅ **已落地**
   `services/vision_encoder_service.py`（639 行）。接入位就是原来的 `stage_plan["images"]`，
   **路由层零改动**（这正是当初保留空壳字段的收益兑现）。
   维度约束按原设计执行：**不写死蓝本的 1024**，`feature_dim` 由 `VISIONPARSE_FEATURE_DIM`
   或调用方给定；不一致只记 `degraded=["feature_dim_mismatch"]`，绝不截断或补零。
   本机实况：无 torch / transformers / 编码器权重 ⇒ `encode_backend="none"`、
   `image_parse="FAILED_NO_WEIGHTS"`、`encoded=False`、`vector=[]`。
   **绝不伪造 embedding**：无权重时只产客观像素 stats
   （`brightness` / `channel_mean` / `channel_std` / `edge_density` / `aspect`，
   `pixel_backend="opencv"`）。这是**诚实失败态**，不是待修的 bug。
2. **真实 ASR**（蓝本 `audio_preprocessor`，Whisper-large-v3 / Paraformer / SenseVoice）—— ✅ **已落地**
   `services/audio_preprocessor_service.py`（638 行）。接入位 `stage_plan["audio"]`。
   后端探测顺序 whisper → faster_whisper；本机两者全缺 ⇒ `asr_engine="none"`、
   `audio_parse="FAILED_NO_ASR"`、`segments=[]`、
   `errors=["no_asr_backend: whisper_and_faster_whisper_missing"]`。
   零依赖兜底：stdlib `wave` 探针给出 `duration_sec` / `sample_rate` / `channels` /
   `sampwidth` / `frames_read` / `rms` / `peak`（`probe_backend="wave"`），
   使「有音频但没转写」与「没传音频」在审计面上可区分。
   说话人分离留了开关（`enable_diarization` / `AUDIOPARSE_ENABLE_DIARIZATION`，默认关），
   pyannote.audio 本机不可用 ⇒ `diarization_engine="none"`。
3. **中文 OCR 升级**（缺口 G6）—— ⛔ **仍未授权、未实现**
   接入位：`dps.ocr_image` 的四级降级链头部再加一级。
   约束：**必须同时更新 `ocr_engines` 上报值**，否则红线③ 的「如实上报实际引擎」失效。

**本轮刻意不做的两件事**：

- **不把视觉特征 / 转写落 `omni_knowledge`**。三段（video/vision/audio）排在 store 之前，
  就是为了让将来落库时 store 能在同一次调用里看见全部模态产出；但本轮只把特征摘要与
  转写段拼进 prompt + 进 `omni.image` / `omni.audio` 审计视图。理由：落库是**写路径**，
  需要 schema 与去重键的设计裁定，不该与读路径同批上线。
- **完整语义向量不进 response**。向量以 `list[float]` 出 stage，只落在
  `out["image_features"]`（受 `with_blocks` 控制）；`response.omni.image` 只报
  `image_feature_count` 与 `feature_dim`。语义向量是图片内容的可逆近似，
  出对外视图等于把原图的一部分交出去（红线① 的同源理由）。

**env 归属**：P3 新增 5 + 6 = 11 个环境变量全部落在两个服务文件里
（`VISIONPARSE_MODEL_PATH` / `_FEATURE_DIM` / `_MAX_SIDE` / `_MAX_IMAGES` / `_COLLECT_STATS`；
`AUDIOPARSE_MODEL` / `_LANGUAGE` / `_MAX_SEGMENTS` / `_MAX_BYTES` / `_MAX_DURATION` /
`_ENABLE_DIARIZATION`），**编排层仍然零 env**（见 §7.1）。
路径白名单复用 `dps.safe_read_path`，不新建 env（安全硬规则禁止项⑧）。

### 10.5 P3 验收门（实测判据，2026-11-06）

- 视觉六态 `image_parse` 全覆盖，`IMAGE_PARSE_STATES` 恰 6 值、`IMAGE_FAILED` 恰 4 值；
  `make_image_feature` **13 键**、`ves.empty_meta` **22 键**、`omni.image` **16 键**精确断言。
- 音频六态 `audio_parse` 全覆盖，`AUDIO_PARSE_STATES` 恰 6 值；
  `make_segment` **10 键**、`aps.empty_meta` **25 键**、`omni.audio` **20 键**精确断言。
- `omni` 顶层 **14 键**（追加 `image` / `audio`）、`response` 顶层仍 **10 键**（未扩）。
- `omni.stages` 恒 **6** 段、顶层 `stages` 恒 **7** 段，两者互不别名（`list(stages)` 显式拷贝）。
- 空模态路径必须 `ok=True` + `verdict="correct"`：`NO_IMAGE` / `NO_AUDIO` 不在各自 FAILED 元组里。
- 红线①：`find_payload_paths` 对 `response` / `image_features` / `audio_segments` /
  `stage_plan` 四处均返回 `[]`；prompt 里只出现 stats 摘要与「语义向量 未产出(no_encoder_weights)」。
- 红线②：视觉 / 音频失败**不写** `degrade_prefix`，只点亮 `response.degraded` 并在
  `omni.image.image_parse` / `omni.audio.audio_parse` 原样透出（用户裁定④）。
- 红线③：本机 `encode_backend="none"` + `asr_engine="none"`（缺口 G5 的可审计证据），
  而 `pixel_backend="opencv"` + `probe_backend="wave"` 非空 ⇒ 六字段无一为空串。
- 三门禁实测（cwd=`zhuxiang-jiu/backend`）：① scoped ruff 四文件 `All checks passed!` EXIT=0；
  ② `pytest -o addopts="" test_document_parser_p2.py` → **58 passed in 4.80s**
  （52 个 `test_` 定义，含参数化）EXIT=0；③ `python scripts/document_ensemble_demo.py`
  → `RESULT=PASS` EXIT=0。追加全家族回归 p0+p1+p2 → **120 passed in 13.63s** EXIT=0，
  **生产代码零改动**。

---

## 11. 风险登记册

风险等级 = 影响 × 概率；每条都给出**已落地的缓解**与**残余风险**，不写空话。

| # | 风险 | 等级 | 已落地缓解 | 残余风险 |
|---|---|---|---|---|
| R1 | **超大 PDF 阻塞进程**（蓝本生产化建议第 1 条） | 高 | `DOCPARSE_MAX_PAGES` 默认 **200**（蓝本口径，`capability()["defaults"]` 可见）；`<1024B` 直接判 `file_too_small` | 200 页扫描件仍可能长耗时；无超时中断，只有页数上限 |
| R2 | **OCR 引擎缺失导致扫描件静默空文本**（蓝本在本机会翻车的第③处） | 高 | 四级降级链 tesseract → winsdk → `ocr_error` 块 → `OCR_UNAVAILABLE` 档；`ocr_engine` 如实上报 | 本机 `tesseract_cmd=""`，中文 OCR 只剩 winsdk，精度低于 PaddleOCR（缺口 G6） |
| R3 | **原始二进制泄漏进 Prompt / 响应** | 高 | `_STRICT_BYTE_KEYS`(9) + `_LOOSE_BYTE_KEYS`(3) + `_BASE64_MIN_LEN=512` + `_MAX_DEPTH=16`；`find_payload_paths` 自检；视频帧类型上不含像素 | 深度 >16 的嵌套结构不被扫描；自定义键名（不在两张名单里）不被识别 |
| R4 | **视频解码依赖单一**（只有 cv2 内建 FFMPEG） | 中 | `capability()` 如实上报 `decode_backend` / `ffmpeg_builtin=True` / `ffmpeg_cmd=""`；demo 的 `_video_expect` 按真实后端三分档，缺库时诚实退化而非恒红 | 无系统 ffmpeg / 无 av / imageio / moviepy，容器换基镜像可能整段不可用 |
| R5 | **`VideoCapture` 只吃路径不吃 bytes** ⇒ 每次解析都落盘临时文件 | 中 | `tempfile` + `finally` 用 `contextlib.suppress(OSError)` unlink | 进程被强杀时临时文件残留 |
| R6 | **`store_enabled=False` 干跑被误读成「落库成功」** | 中 | 记 `ok=True, verdict="unknown"`, `detail="store_disabled_by_caller"`；`ok`≠`verdict` 有专测与文档口径（§4.5） | 调用方若只看 `ok` 仍会误判，degraded 判据必须用 `not s.get("ok", True)` |
| R7 | **`omni.stages` 被 Stage-7 的 append 污染** | 中 | `"stages": list(stages)` 显式拷贝（生产代码 L946）；顶层恒 **7** / omni 恒 **6** 各有断言，测试用 `[:-1]` 而非硬编码切片 | 这是**静默失效**类 bug：写错不报错，只让契约失真，靠测试兜 |
| R8 | **ruff `select` 不含 `S`（bandit）⇒ 全绿不等于安全** | 中 | `.trae/rules/security-hard-coded.md` 人工底线 10 禁止 + 5 强制，§6.2 逐条映射 | 无自动化安全门禁；新增代码的安全审查只能靠人 |
| R9 | **PowerShell 把 WARNING / `moov atom not found` 渲染成红字 `NativeCommandError`** | 低 | 三门禁**只看 exit code**，命令写法约束见 §8.1 | 人工看输出容易误判为失败 |
| R10 | **CJK 字体缺失让示例「看起来解析器吃掉了中文」** | 低 | demo 的 `insert_text(..., fontname="china-s")` 显式指定；`doc.tobytes()` **不能传 `"pdf"`**（pymupdf 2.x 首位置参数是 `garbage:int`） | 换 pymupdf 主版本需重新验证这两处 |
| R11 | **适配层半安装**（`install` 中途失败留下混合状态） | 低 | `verify_contract(module)` 先校验符号与元数，不通过**直接拒绝安装** | 校验通过但运行期契约漂移仍需 `uninstall()` 兜底 |
| R12 | **观测面被误加写端点** | 低 | 9 端点全 GET + `test_routes_expose_no_write_endpoints` 钉死；解析不挂端点（破坏「零写入」与「GET 不带 body」语义） | 与 bugfix 模块的 10 端点 / `test_routes_expose_no_decision_endpoints` **不同名不同数**，混用会写错断言 |
| R13 | **Stage-4/5 的诚实失败态被误读成「新写的代码有 bug」**（P3 新增） | 中 | 本机档位恒 `FAILED_NO_WEIGHTS` / `FAILED_NO_ASR`，`encode_backend=none` + `asr_engine=none` 如实上报（红线③）；`pixel_backend=opencv` + `probe_backend=wave` 证明链路本身通了；缺口登记见 §1.4 G5、限制见 §12.1 L4 | 装上真权重 / 真 whisper 后档位会翻，**附录 B 的实测输出必须同步重采**，否则文档与代码脱节 |
| R14 | **视觉 / 音频失败不写 `degrade_prefix`，调用方只看正文可能察觉不到降级**（P3 新增） | 中 | 用户裁定④：前缀与 `confidence` 惩罚专属文档降级档；三段故障改由 `response.degraded=True` + `omni.image.image_parse` / `omni.audio.audio_parse` 原样透出 | 若调用方只读 `content` 不读 `degraded`，视觉/音频缺失对它不可见 —— 这是刻意的语义分层，不是漏报 |

### 11.1 三条最高优先级风险的处置顺序

若后续只能修三件事，按此序：

1. **R2 / G6 中文 OCR**：直接影响扫描件可用性，是功能缺口不是健壮性问题。
   接入 PaddleOCR 时记得同步 `ocr_engines`（§10.4 第 3 条）。
2. **R1 超时中断**：页数上限挡不住「单页极复杂」的场景，需要 wall-clock 超时。
3. **R8 bandit 入 CI**：把安全约束从「人工底线」升级为「静态门禁」，
   这是 `security-hard-coded.md` 自己写明的前置条件（「在把 bandit 纳入 CI 之前」）。

---

## 12. 已知限制与设计决定

### 12.1 已知限制（全部为本机实测确认，不含推测）

| # | 限制 | 影响面 | 现状处置 |
|---|---|---|---|
| L1 | **无 wall-clock 超时中断**，只有 `DOCPARSE_MAX_PAGES` 页数上限 | 单页极复杂的 PDF 仍可长耗时 | 登记为 R1，处置顺序第 2 位（§11.1） |
| L2 | **脱敏扫描深度上限 `_MAX_DEPTH = 16`** | 深度 >16 的嵌套结构不被 `find_payload_paths` 扫描 | 登记为 R3 残余风险；本模块自产的视图深度远小于 16 |
| L3 | **脱敏靠键名名单**（`_STRICT_BYTE_KEYS` 9 + `_LOOSE_BYTE_KEYS` 3） | 上游自定义的载荷键名（如 `file_blob`）不被识别 | `_LOOSE_BYTE_KEYS` 下的值另有「bytes 家族 or ≥512 字符纯 base64 字符集」的内容判定作补充 |
| L4 | **无真实视觉编码 / 无真实 ASR**（缺口 G5） | Stage-4 / Stage-5 **链路已闭环**（接线、审计视图、脱敏、prompt 摘要全通），但本机产不出语义向量与转写文本 | 蓝本的 `vision_encoder` / `audio_preprocessor` **已授权、已实现**（`vision_encoder_service.py` 639 行 / `audio_preprocessor_service.py` 638 行）；缺的是**后端依赖**：无 torch/transformers/编码器权重 ⇒ 恒 `FAILED_NO_WEIGHTS`，无 whisper/faster_whisper ⇒ 恒 `FAILED_NO_ASR`。落地登记见 §10.4，验收门见 §10.5 |
| L5 | **中文 OCR 精度受限于 winsdk**（缺口 G6） | 本机 `tesseract_cmd=""`，`ocr_engines == ["winsdk"]`；印刷体可用，手写体/低质扫描件弱 | 升级路径 = 在 `dps.ocr_image` 降级链头部再加一级，并**同步 `ocr_engines` 上报值**（§10.4 第 3 条） |
| L6 | **视频解码路径单一**：只有 cv2 5.0.0 内建 FFMPEG | 无系统 ffmpeg / ffprobe（`shutil.which` 均 None），无 av / imageio / imageio_ffmpeg / pymediainfo / ffmpeg(py) / moviepy（全部 ModuleNotFoundError） | `capability()` 如实上报；demo 的 `_video_expect` 按真实后端三分档 |
| L7 | **`cv2.VideoCapture` 只吃文件路径不吃 bytes** | 每次视频解析都要 `tempfile` 落盘再读，进程被强杀时残留临时文件 | `finally` + `contextlib.suppress(OSError)` unlink（R5） |
| L8 | **无并发控制 / 无排队** | 蓝本靠 `config.pbtxt` 的 `instance_group`（生产化建议第 2 条：CPU 实例 1-2 个）限并发；进程内形态下**没有对应物** | 重活不挂观测面（9 端点全 GET），真入口由 omni_gateway 适配层承担，并发策略留给 gateway 侧 |
| L9 | **PostgreSQL 写路径默认关闭** | 需 `DOCPARSE_PG_ENABLED` + `DOCPARSE_PG_DSN` + psycopg；未配置时状态为 `PG_DISABLED` / `PG_UNAVAILABLE` | SQLite 本地镜像（`omni_knowledge` / `parse_ledger` / `store_ledger`）始终写，PG 只是可选外发 |
| L10 | **表格只按 `lines` 策略识别**（蓝本生产化建议第 3 条已按默认落地） | 无框线的「对齐文本伪表格」会被当纯文本块，不产 `table` 块 | `DOCPARSE_TABLE_STRATEGY` 可切；**本机未对 `text` 策略做效果验证**，故不在此宣称其可用 |
| L11 | **`store_enabled=False` 干跑不产 `correct`** | Stage-4 记 `ok=True, verdict="unknown"`, `detail="store_disabled_by_caller"` | fail-closed：校验不了就判 unknown，绝不谎报 correct（R6） |

### 12.2 四条「看起来像 bug，其实是设计决定」

骨架文档（bugfix 模块）此处是三条；本模块多一条，因为视频段是蓝本没有的新增面，
它的降级口径需要单独说明。

**① `no_document` / `no_video` 档的 `verdict` 是 `correct`，不是 `incorrect`。**

看起来像「没输入也算成功」的宽松判定。实际上「本模态无输入」不是故障：
一个纯文本问答请求本来就不该带 PDF，把它判成 `incorrect` 会让
`response.degraded` 对**每一个**纯文本请求恒为 True，降级信号的信噪比归零 ——
红线② 要的是「失败可见」，不是「一切皆失败」。显式降级改由
`meta.degraded = ["no_document_in_request"]` / `["no_video_in_request"]` 表达。
实证：demo 的 `no_document` 档四段全 `correct`，`video_frames` 档的
`document_parser` 段也是 `correct`（附录 B）。

**② `bad_bytes` 档 `ok=True` 而 `verdict=incorrect`。**

看起来自相矛盾。实际两个字段回答的是不同问题：

- `ok` = **这段有没有按预期跑完**（没有抛异常、没有绕过档位机制）；
- `verdict` = **这段的产出对不对**。

解析器遇到坏字节时的**预期行为**就是产出 1 个 `error` 块 + `PARSE_ERROR` 档，
它确实这么做了 ⇒ `ok=True`；但产出内容与调用方期望不符 ⇒ `verdict=incorrect`。
直接后果：**degraded 判据必须用 `not s.get("ok", True)`，不能用 `verdict != "correct"`**
（否则 L11 的干跑档会被误判成降级）。实证见附录 B `bad_bytes` 行：
`blocks=1 / conf=0.2 / verdict=incorrect / ok=True`。

**③ `omni.stages` 恒 6 段，顶层 `stages` 恒 7 段。**

看起来像漏了一段。实际 `format_response` 被调用时，**它自己那一段还没记完** ——
一个 stage 不能给自己写 verdict，那是自证。第 7 段（`response_formatter`）
由 `run_ensemble` 在 `format_response` 返回后追加到**顶层** `stages`。
两处刻意不别名：`format_response` 里写的是 `"stages": list(stages)`（显式拷贝，
生产代码 **L946**），若写成 `"stages": stages`，后续 append 会同时污染
`omni.stages`，**且不报错**（R7，静默失效类）。判据
`len(response["omni"]["stages"]) == 6 == len(ens.STAGES) - 1`。
测试一律用 `[:-1]` 取前 6 段而不是硬编码 `[:6]` —— 将来再插一段时，
硬编码切片会**静默**漏改，`[:-1]` 不会。

**④ 视频 / 视觉 / 音频解析失败都不写 `degrade_prefix`（用户裁定④）。**

看起来像文档段与另三段的降级处理不一致 = 遗漏。实际这是显式裁定：
前缀与 `confidence` 封顶**专属文档解析降级档**（`FAILED_NO_TEXT` /
`OCR_UNAVAILABLE` / `PARSE_ERROR`），避免把非文档故障混进文档语义。
三段失败只经 `stages[].ok=False` 点亮 `response.degraded`，
并在各自的 `omni.video.video_parse` / `omni.image.image_parse` /
`omni.audio.audio_parse` 里原样透出档位。裁定原文见 §4.5。

---

## 附录 A · 契约键全清单

> 本附录只列**已逐字取证**的键名与键数。标注「共 N 键，未在此逐字列全」的，
> 精确断言在对应测试文件里（多键少键都算挂），不以本附录为准。

### A.1 `stage_plan`（Stage-1 `route_modalities()` 产出，**19 键**）

```
audio, document, enable_audio, enable_document, enable_image, enable_retrieval,
enable_video, images, modalities, query_text, reasoning_strength, request_id,
routed_at, stream, tenant_id, tool_choice, tools, trace_id, video
```

- `document` 子字典 **8 键**：`source_id, uri, bytes, bytes_origin, origin, scene, max_pages, decode_error`
- `video` 子字典：**有视频时 3 键** `bytes, source_id, uri`（body 原样透传，`bytes` 仍是 base64 str）；**无视频时 `{}`**
- 键名 100% 沿用蓝本，便于上游若真接了 Triton 时平移（§1.2 ①）

### A.2 四个模态各自的六态（`doc_parse` / `video_parse` / `image_parse` / `audio_parse`）

| 面 | 六值 | 常量位置 |
|---|---|---|
| `doc_parse` | `TEXT_LAYER` / `OCR_APPLIED` / `FAILED_NO_TEXT` / `OCR_UNAVAILABLE` / `PARSE_ERROR` / `NO_DOCUMENT` | **字符串字面量，dps 无模块级元组常量**；ensemble 层有 `ens.NO_DOCUMENT` 与 `ens.PARSE_FAILED`（后 3 值元组） |
| `video_parse` | `NO_VIDEO` / `FRAMES_EXTRACTED` / `VIDEO_FAILED_NO_FRAMES` / `VIDEO_FAILED_DECODE` / `VIDEO_FAILED_NO_DECODER` / `VIDEO_ERROR` | vps 有模块常量：`VIDEO_NO_INPUT` / `VIDEO_FRAMES_OK` / `VIDEO_FAILED_NO_FRAMES` / `VIDEO_FAILED_DECODE` / `VIDEO_FAILED_NO_DECODER` / `VIDEO_PARSE_ERROR`；`VIDEO_PARSE_STATES`（恰 6 值）、`VIDEO_FAILED`（恰后 4 值） |
| `image_parse` | `NO_IMAGE` / `FEATURES_EXTRACTED` / `FAILED_NO_WEIGHTS` / `FAILED_DECODE` / `FAILED_NO_BACKEND` / `IMAGE_ERROR` | ves 有模块常量（L71-76）：`IMAGE_NO_INPUT` / `IMAGE_FEATURES_OK` / `IMAGE_FAILED_NO_WEIGHTS` / `IMAGE_FAILED_DECODE` / `IMAGE_FAILED_NO_BACKEND` / `IMAGE_PARSE_ERROR`；`IMAGE_PARSE_STATES`（恰 6 值）、`IMAGE_FAILED`（恰后 4 值） |
| `audio_parse` | `NO_AUDIO` / `TRANSCRIBED` / `FAILED_NO_SEGMENTS` / `FAILED_DECODE` / `FAILED_NO_ASR` / `AUDIO_ERROR` | aps 有模块常量（L82-87）：`AUDIO_NO_INPUT` / `AUDIO_TRANSCRIBED` / `AUDIO_FAILED_NO_SEGMENTS` / `AUDIO_FAILED_DECODE` / `AUDIO_FAILED_NO_ASR` / `AUDIO_PARSE_ERROR`；`AUDIO_PARSE_STATES`（恰 6 值）、`AUDIO_FAILED`（恰后 4 值，L93-96） |

两条读表须知：

- **`FAILED_DECODE` 在 image 与 audio 两面是同一个字符串字面量**，不冲突：
  档位一律在**各自的分面**透出（`omni.image.image_parse` / `omni.audio.audio_parse`），
  任何调用方都不应跨面比较档位字符串。
- **空模态路径（`NO_DOCUMENT` / `NO_VIDEO` / `NO_IMAGE` / `NO_AUDIO`）必须
  `ok=True` + `verdict="correct"`**：这四个值都不在各自的 `*_FAILED` 元组里，
  「没传这个模态」不是故障。误判成 incorrect 会让所有纯文本请求整体降级。

块类型常量（dps 模块级，6 个）：`BLOCK_TEXT` / `BLOCK_TABLE` / `BLOCK_OCR_TEXT` /
`BLOCK_BLANK` / `BLOCK_ERROR` / `BLOCK_OCR_ERROR`，聚合在 `BLOCK_TYPES`；
另有 `OMNI_COLUMNS`（落库列名）与 `TEXT_CONFIDENCE` / `TABLE_CONFIDENCE` / `WINOCR_CONFIDENCE`。

### A.3 视频帧（**12 个标量字段**，逐字，取自真 mp4 实测 FRAME0）

```
frame_id, index, sample_index, time_sec, width, height,
ocr_applied, ocr_engine, text, confidence, source_uri, source_id
```

**刻意不含任何像素字段** ⇒ `find_payload_paths(frames) == []`（红线① 的最强形态）。

### A.4 `omni.video` 视图（**19 键**，键序即 `video_audit()` 返回序）

```
video_parse, decode_backend, video_id, duration_sec, fps, width, height,
frame_count_total, frames_scanned, frames_decoded, stride, ocr_engine,
ocr_frames, confidence_min, video_frame_count, parse_error, degraded,
errors, elapsed_ms
```

`parse_error = str(meta.get("error") or "; ".join(meta.get("errors") or []))[:300]`。
帧数字段名是 **`video_frame_count`**（写成 `frame_count` 恒取 None，demo 里有注释钉住）。

### A.5 `omni.doc` 视图（**共 18 键**，未在此逐字列全）

已逐字取证的键：`doc_parse`、`ocr_engine`、**`doc_block_count`**（块数，
不是 `block_count`）、`table_count`。精确 18 键断言在 `test_document_parser_p1.py` /
`_p2.py`；键名口径与 `omni_gateway._parse_meta` 对齐。

### A.6 外层视图键数

| 视图 | 键数 | 已逐字取证的键 |
|---|---|---|
| `response` 顶层 | **10** | `id, object, created, model, choices, usage, route, confidence, degraded, omni`（**正文在 `response["choices"][0]["message"]["content"]`，不存在 `response["answer"]`**） |
| `response["omni"]` 顶层 | **14** | `request_id, trace_id, tenant_id, modalities, doc, video, image, audio, store, prompt_chars, evidence_count, stages, stage_plan, formatted_at`；其中 `stages` 是**6 段快照**（见 §12.2 设计决定③） |
| `run_ensemble()` 返回 `out` | **19**（+条件键 `observation`） | `success, request_id, trace_id, parse_id, verdict, stages, stage_plan, prompt, doc_blocks, video_frames, video_meta, image_features, image_meta, audio_segments, audio_meta, meta, store, response, elapsed_ms`；`out["stage_plan"]` **已脱敏**；顶层 `stages` **恒 7 段** |
| `omni.image`（`image_audit()`） | **16** | `image_parse, pixel_backend, encode_backend, model_ready, image_id, images_total, images_decoded, images_encoded, feature_dim, feature_norm_min, stats_collected, image_feature_count, parse_error, degraded, errors, elapsed_ms` |
| `omni.audio`（`audio_audit()`） | **20** | 键序已在 §4.4 逐字列出（生产 L772-805），此处不重复罗列 |
| vps 无视频 meta | **22** | `success, video_parse, decode_backend, ocr_engine, ocr_frames, confidence_min, degraded, errors, elapsed_ms, frame_count_total, frames_scanned, frames_decoded, width, height, stride, duration_sec, fps, tenant_id, source_uri, source_id`（余 2 键以测试断言为准） |
| ves 无图 meta（`empty_meta()`） | **22** | `success, image_id, source_uri, source_id, tenant_id, image_parse, pixel_backend, pixel_backend_version, encode_backend, encode_backend_version, model_path_set, model_ready, images_total, images_decoded, images_encoded, feature_dim, feature_norm_min, stats_collected, errors, degraded, elapsed_ms, parsed_at` |
| aps 无音频 meta（`empty_meta()`） | **25** | `success, audio_id, source_uri, source_id, tenant_id, audio_parse, asr_engine, asr_backend_version, diarization_engine, probe_backend, transcribed, sample_rate, channels, sampwidth, duration_sec, frames_read, rms, peak, segment_count, confidence_min, language, errors, degraded, elapsed_ms, parsed_at` |
| `image_features[i]`（`make_image_feature`） | **13** | `bytes_len, encoded, feature_dim, height, image_id, index, mode, source_id, source_uri, stats, vector, vector_norm, width`（见 §0.3 术语表；**无像素二进制**） |
| `audio_segments[i]`（`make_segment`） | **10** | 见 §0.3 术语表；只含文本与时间戳，采样点不落结构 |
| gateway `parse_document` | **8** | 精确断言在 p1 |
| gateway `_parse_meta` | **6** | 精确断言在 p1 |

`verdict` 汇总口径：全 `correct` → `correct`；任一 `incorrect` → `incorrect`；否则 `unknown`。

### A.7 环境变量（**27 个** = dps 9 + vps 4 + ves 5 + aps 6 + store 3；ensemble **0 个**）

| 模块 | 变量 |
|---|---|
| `document_parser_service`（9） | `DOCPARSE_ALLOW_ROOTS`, `DOCPARSE_ENABLE_OCR`, `DOCPARSE_HYBRID_OCR`, `DOCPARSE_MAX_PAGES`, `DOCPARSE_OCR_DPI`, `DOCPARSE_OCR_LANG`, `DOCPARSE_TABLE_STRATEGY`, `DOCPARSE_TESSERACT_CMD`, `DOCPARSE_WINOCR_LANG` |
| `video_preprocessor_service`（4） | `VIDEOPARSE_ENABLE_OCR`, `VIDEOPARSE_MAX_FRAMES`, `VIDEOPARSE_OCR_LANG`, `VIDEOPARSE_STRIDE` |
| `vision_encoder_service`（5） | `VISIONPARSE_COLLECT_STATS`, `VISIONPARSE_FEATURE_DIM`, `VISIONPARSE_MAX_IMAGES`, `VISIONPARSE_MAX_SIDE`, `VISIONPARSE_MODEL_PATH` |
| `audio_preprocessor_service`（6） | `AUDIOPARSE_ENABLE_DIARIZATION`, `AUDIOPARSE_LANGUAGE`, `AUDIOPARSE_MAX_BYTES`, `AUDIOPARSE_MAX_DURATION`, `AUDIOPARSE_MAX_SEGMENTS`, `AUDIOPARSE_MODEL` |
| `document_store_service`（3） | `DOCPARSE_HOME`, `DOCPARSE_PG_DSN`, `DOCPARSE_PG_ENABLED` |

默认值与夹取区间见 §7.1（同一份真值不在两处重复维护）。

夹具铁律：`DOCPARSE_PG_DSN` / `DOCPARSE_PG_ENABLED` 一律 **`delenv`**（绝不 `setenv off`，
否则「未配置」与「显式关闭」不可区分）；`DOCPARSE_HOME` → `tmp_path`；
夹具内必须调 `store.init_db()`；p2 夹具的 `delenv` 名单已覆盖 **vps 4 + ves 5 + aps 6 = 15 个** env。

### A.8 观测面（**9 个 GET，零写入端点**）

```
GET /api/docparse/capability
GET /api/docparse/status
GET /api/docparse/pg
GET /api/docparse/stats
GET /api/docparse/parses
GET /api/docparse/parses/{parse_id}
GET /api/docparse/knowledge
GET /api/docparse/knowledge/counts
GET /api/docparse/ledger
```

由 `test_routes_expose_no_write_endpoints` 钉死。**与 bugfix 模块的 10 端点 /
`test_routes_expose_no_decision_endpoints` 不同名不同数，不得混用**（R12）。
装配点：`main.py` L523-524。

### A.9 适配层符号（`omni_gateway_docparse_adapter.py`，342 行 **13 函数**）

```
_arity, _backup, _check_symbol, _error_parsed, _parse_meta, _to_parsed,
build_prompt, capability, degrade_prefix, install, response_confidence,
uninstall, verify_contract
```

`BACKUP_ATTR = "_DOCPARSE_ADAPTER_BACKUP"`；`verify_contract(module)` 不通过 ⇒ **拒绝安装**（R11）。

### A.10 落库（三张表）

`omni_knowledge`（块级知识镜像，列名 = `dps.OMNI_COLUMNS`）、
`parse_ledger`（`EVENT_PARSE` / `EVENT_MIRROR` / `EVENT_ERROR`）、
`store_ledger`（`EVENT_PG_WRITE` / `EVENT_PG_SKIP` / `EVENT_ERROR`）。
PG 侧状态枚举：`PG_OK` / `PG_DISABLED` / `PG_UNAVAILABLE` / `PG_ERROR`，表名 `PG_TABLE`。
库文件路径：`{DOCPARSE_HOME}\.trae\docparse.db`（`store.DB_RELPATH`）。

---

## 附录 B · 验收证据原文

> 本附录全部为本机实测输出的**逐字原文**，采集时间 2026-11-04，cwd = `d:\网站架构设计\zhuxiang-jiu\backend`。
> 任何后续改动若让本节数字发生变化，必须先改本文再改代码（§0.1 第 3 条）。

### B.1 三门禁结果

| 门 | 命令 | 结果 |
|---|---|---|
| 门 1 scoped ruff | `python -m ruff check services/document_parser_service.py services/document_ensemble_service.py services/video_preprocessor_service.py services/vision_encoder_service.py services/audio_preprocessor_service.py test_document_parser_p2.py scripts/document_ensemble_demo.py` | `All checks passed!` · **RUFF=0** |
| 门 2 pytest | `python -X utf8 -m pytest test_document_parser_p2.py -o addopts="" -q` | `58 passed in 5.14s` · **PYTEST=0** |
| 门 3 demo | `python -X utf8 -u scripts/document_ensemble_demo.py` | `RESULT=PASS` · **EXIT=0** |

三条 PowerShell 噪音（不影响 exit code，已在 §8.1 与 R9 记明）：
`JWT_SECRET 未注入——正使用开发回退密钥` 的 WARNING 被渲染成红字
`NativeCommandError`；`bad_bytes` 档故意喂坏字节时 cv2 内建 ffmpeg 会在 stderr 打
`moov atom not found`；长脚本不加 `-u` 会因 stdout 块缓冲看起来「卡住不落盘」。

### B.2 门 3 demo 全量输出

```
[docparse-demo] home=C:\Users\ccvcc\AppData\Local\Temp\docparse-demo-v2nismyo
[docparse-demo] db=C:\Users\ccvcc\AppData\Local\Temp\docparse-demo-v2nismyo\.trae\docparse.db
[docparse-demo] text_backend=pymupdf table_backend=pdfplumber ocr_engines=['winsdk']
[docparse-demo] decode_backend=opencv ffmpeg_builtin=True writer_backend=opencv
  - document_text_layer  doc_parse=TEXT_LAYER      ocr_engine=none       blocks=3 tables=1 conf=0.5 verdict=correct ok=True
      video_parse=NO_VIDEO           frames=0 decode_backend=opencv video_ok=True
      stages=[('modality_router', 'correct'), ('document_parser', 'correct'), ('video_preprocessor', 'correct'), ('vision_encoder', 'correct'), ('audio_preprocessor', 'correct'), ('knowledge_store', 'correct')]
  - no_document          doc_parse=NO_DOCUMENT     ocr_engine=none       blocks=0 tables=0 conf=0.5 verdict=correct ok=True
      video_parse=NO_VIDEO           frames=0 decode_backend=opencv video_ok=True
      stages=[('modality_router', 'correct'), ('document_parser', 'correct'), ('video_preprocessor', 'correct'), ('vision_encoder', 'correct'), ('audio_preprocessor', 'correct'), ('knowledge_store', 'correct')]
  - bad_bytes            doc_parse=PARSE_ERROR     ocr_engine=none       blocks=1 tables=0 conf=0.2 verdict=incorrect ok=True
      video_parse=NO_VIDEO           frames=0 decode_backend=opencv video_ok=True
      stages=[('modality_router', 'correct'), ('document_parser', 'incorrect'), ('video_preprocessor', 'correct'), ('vision_encoder', 'correct'), ('audio_preprocessor', 'correct'), ('knowledge_store', 'correct')]
  - video_frames         doc_parse=NO_DOCUMENT     ocr_engine=none       blocks=0 tables=0 conf=0.5 verdict=correct ok=True
      video_parse=FRAMES_EXTRACTED   frames=16 decode_backend=opencv video_ok=True
      stages=[('modality_router', 'correct'), ('document_parser', 'correct'), ('video_preprocessor', 'correct'), ('vision_encoder', 'correct'), ('audio_preprocessor', 'correct'), ('knowledge_store', 'correct')]
[docparse-demo] prompt 前 400 字:
【文档内容】
[第1页·文本] TABLE 采购合同关键条款
项目
金额
首付款
30%
尾款
70%
[第1页·表格 3x2] <table><thead><tr><th>项目</th><th>金额</th></tr></thead><tbody><tr><td>首付款</td><td>30%</td></tr><tr><td>尾款</td><td>70%</td></tr></tbody></table>
[第2页·文本] 第二条 交付与验收：乙方应于合同生效后30日内交付。

【问题】这份合同的尾款比例是多少？

请基于以上证据回答；如证据不足请明确说明。
[docparse-demo] RESULT=PASS
```

**从这份输出能读出的六条实证**（前文各处引用均指此）：

1. **红线③**：四档 `ocr_engine=` 全为 `none`、`decode_backend=` 全为 `opencv`，无一为空串。
   demo 只打印文档/视频两行摘要，视觉与音频四字段的折叠证据在 B.3。
2. **红线②**：`bad_bytes` 档 `doc_parse=PARSE_ERROR`、`conf=0.2`（失败档封顶）原样透出，
   且 `blocks=1` 是那一个 `error` 块 —— 解析器没有静默返回空。
3. **`ok` ≠ `verdict`**：`bad_bytes` 档 `verdict=incorrect` 但 `ok=True`
   （§12.2 第 2 条的活证据，也是 degraded 判据必须用 `not s.get("ok", True)` 的原因）。
4. **`omni.stages` 恒 6 段**：四档的 `stages=[...]` 都是 6 元组（router → document → video →
   vision → audio → store），`response_formatter` 那段不在其中（§12.2 第 3 条）——
   `format_response` 被调用时只拿得到前 6 段的快照副本（`list(stages)`，生产代码 L946）。
5. **`blocks=3` 的构成**：页1文本 + 页1表格 + 页2文本 ⇒ 文字层与表格**分流成块**，
   而不是把表格拍平进文本（G1 的验收形态）。
6. **`conf=0.5` 的来源**：`evidence=[]` ⇒ `base = min(0.99, 0.5 + 0.1*0) = 0.5`（§4.5）。

### B.3 `capability()` 实测

`dps.capability()` —— **12 键**，原文见 §1.4 的 JSON（键名逐字：
`checked_at, defaults, degraded, ocr_engines, ocr_ready, render_backend, success,
table_backend, tesseract_cmd, text_backend, text_backend_version, winocr_lang`）。

`vps.capability()` —— **15 键**：

```
checked_at, decode_backend, decode_backend_version, decode_ready, defaults,
degraded, ffmpeg_builtin, ffmpeg_cmd, ffprobe_cmd, numpy_version,
ocr_engine_source, ocr_engines, ocr_ready, success, writer_backend
```

本机值：`decode_backend="opencv"`（cv2 5.0.0）、`ffmpeg_builtin=True`、
`writer_backend="opencv"`、`ffmpeg_cmd=""`、`ffprobe_cmd=""`、`degraded=[]`。
缺失依赖真值：`av` / `imageio` / `imageio_ffmpeg` / `pymediainfo` / `ffmpeg`(py) /
`moviepy` 全部 `ModuleNotFoundError`；`shutil.which("ffmpeg")` 与 `which("ffprobe")`
均为 `None` ⇒ **cv2 内建后端是本机唯一真实可用的解码路径**（L6）。

`ves.capability()` —— **17 键**（采集于 2026-11-06T13:51:54+00:00）：

```
checked_at, defaults, degraded, encode_backend, encode_backend_version,
model_error, model_path_set, model_path_suffix_ok, model_ready, numpy_version,
pixel_backend, pixel_backend_version, pixel_ready, safetensors_available,
success, torch_available, transformers_available
```

本机值：`pixel_backend="opencv"`（cv2 5.0.0）、`pixel_ready=true`、`numpy_version="2.5.2"`、
`encode_backend=""`、`encode_backend_version=""`、`model_ready=false`、`model_path_set=false`、
`model_path_suffix_ok=false`、`model_error=""`、`torch_available=false`、
`transformers_available=false`、`safetensors_available=false`、`success=true`、
`degraded=["no_encode_backend"]`、
`defaults={"collect_stats": true, "feature_dim": 0, "max_images": 16, "max_side": 224}`。
⇒ **`pixel_ready=true` 而 `model_ready=false` 正是缺口 G5 的可审计证据**：像素预处理真跑得动、
语义编码跑不动，二者分开报才不至于把「解码失败」误读成「没权重」。
`encode_backend=""` 是**探测原值**，出 stage 时由 ensemble 折成 `"none"`（红线③，L103-107）。

`aps.capability()` —— **13 键**（同一次采集）：

```
asr_backend, asr_backend_version, asr_ready, checked_at, defaults, degraded,
diarization_available, diarization_backend, ffmpeg_cmd, ffprobe_cmd,
numpy_version, probe_backend, success
```

本机值：`probe_backend="wave"`、`asr_backend=""`、`asr_backend_version=""`、`asr_ready=false`、
`diarization_backend=""`、`diarization_available=false`、`ffmpeg_cmd=""`、`ffprobe_cmd=""`、
`numpy_version="2.5.2"`、`success=true`、
`degraded=["no_asr_backend", "no_diarization_backend", "no_ffmpeg_cmd"]`、
`defaults={"enable_diarization": false, "language": "", "max_bytes": 67108864,
"max_duration": 600, "max_segments": 200, "model": "base"}`。
⇒ **`probe_backend="wave"` 是 stdlib 兜底成立的证据**：无 ffmpeg、无 whisper 时仍能给出
时长/采样率/声道/位深/电平，使「有音频但没转写」与「没传音频」在审计面上可区分
（前者 `audio_parse=FAILED_NO_ASR`，后者 `NO_AUDIO`）。

### B.4 视频段专项实测（`video_frames` 档背后的真值）

样本 = `cv2.VideoWriter(path, fourcc("mp4v"), 8.0, (64,48))` 写 16 帧
`np.full((48,64,3), (i*15)%256, uint8)`，落盘后 `read_bytes()`，**RAW_LEN = 1690 字节**。
读回结果：`frame_count_total=16`、`fps=8.0`、`width=64`、`height=48`、
`duration_sec=2.0`、`stride=1`、`elapsed_ms=13`、`degraded=[]`、`errors=[]`、
`video_parse="FRAMES_EXTRACTED"`、`video_frame_count=16`、`parse_error=""`。

首帧 12 字段逐键：`frame_id`(uuid) / `index=0` / `sample_index=0` / `time_sec=0.0` /
`width=64` / `height=48` / `ocr_applied=False` / `ocr_engine="none"` / `text=""` /
`confidence=0.0` / `source_uri` / `source_id`。

两条 fail-closed 实证：
- `enable_video=True` 但 `video` 无 `bytes` ⇒ `success=false`、`video_parse="VIDEO_ERROR"`、
  `errors=["video_bytes_missing"]`、`degraded=["video_bytes_missing"]`，`source_uri`/`source_id` 仍如实回填。
- `video_bytes=12345`（int）⇒ `video_parse="VIDEO_ERROR"`、
  `errors=["video_bytes_not_str_or_bytes"]`、`degraded=["no_video_payload"]`，
  **不抛 TypeError**（§8.2 记录的真实缺陷修复）。

无视频档 meta 的 22 键中已逐字取证的 20 个：`success=true`、`video_parse="NO_VIDEO"`、
`decode_backend="opencv"`、`ocr_engine="none"`、`ocr_frames=0`、`confidence_min=null`、
`degraded=["no_video_in_request"]`、`errors=[]`、`elapsed_ms=0`、三计数=0、
`width/height/stride=0`、`duration_sec/fps=0.0`、`tenant_id="default"`、`source_uri=""`、
`source_id=""`（余 2 键以 p2 断言为准，见 A.6）。

### B.5 代码面取证（行数与符号，均由只读探针实测）

```
services/document_parser_service.py       907 行 · env 9 个
services/video_preprocessor_service.py    478 行 · env 4 个
services/vision_encoder_service.py        639 行 · env 5 个
services/audio_preprocessor_service.py    638 行 · env 6 个
services/document_store_service.py        783 行 · env 3 个
services/document_ensemble_service.py    1251 行 · env 0 个
services/omni_gateway_docparse_adapter.py 342 行 · 13 函数
routes/document_parser_routes.py          200 行 · 9 个 GET · 零写入端点
scripts/document_ensemble_demo.py         316 行
test_document_parser_p0.py                595 行 · 35 个 test_ 定义
test_document_parser_p1.py                557 行 · 27 个 test_ 定义
test_document_parser_p2.py               1457 行 · 55 个 test_ 定义
main.py L523-524  装配观测面
```

合计 **117 个 `test_` 定义**；p2 pytest 实跑 **58 passed**（差值来自参数化用例展开）。
store 三张表实测存在：`omni_knowledge` / `parse_ledger` / `store_ledger`。

> 探针 `_doc_probe.py` 与 `_vps_probe.py` 跑完即删（不进仓、不成为交付面），
> 本附录是其输出的留存副本。
