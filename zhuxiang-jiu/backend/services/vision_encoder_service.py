"""多模态文档解析 · vision_encoder(Ensemble Stage-4)

蓝本来源与落地形态
------------------------------------------------------------------
蓝本 models/vision_encoder/1/model.py 是**桩实现**(TODO: 接入 CLIP-ViT-L/14 或
SigLIP), 且在 §1.4 缺口 G5 / §10.4 里程碑 P3 / §12.1 限制 L4 三处登记为
「未授权、未实现」。本服务把它补齐为**真预处理 + 真推理后端 + 诚实失败态**,
形态与 video_preprocessor(Stage-3) 逐段同构: 剥掉 Triton 外壳, 纯函数产出
features + meta, 由 ensemble 的 run_vision_stage 消费, 与 doc_blocks / video_frames
走同一条审计/降级/脱敏通道。

真实后端(与蓝本"占位实现"的关键差别)
------------------------------------------------------------------
    像素后端  cv2(OpenCV) 优先, Pillow 兜底。**本仓实测**: cv2 5.0.0 / PIL /
              numpy 均可用; 而 torch / transformers / timm / safetensors /
              huggingface_hub / sentence_transformers **全部缺失** ⇒ 无法加载
              任何 .pt / .bin / safetensors 权重, CLIP-ViT 与 SigLIP 在本机
              不可能真跑。
    推理后端  onnxruntime(实测可用)。**这是刻意选择而非将就**: 安全硬规则④ 禁
              反序列化不可信数据, torch 的 .pt/.bin 是 pickle 容器, 加载即违规;
              ONNX 是 protobuf, 天然不触该条。故本层只认 .onnx 权重。
    路径白名单 复用 dps.safe_read_path(仓根 + 系统临时目录 + DOCPARSE_ALLOW_ROOTS),
              不新建 env: 安全硬规则⑧ 只应有一个允许根清单。

三处刻意不照搬蓝本
------------------------------------------------------------------
    ① **不写死 1024 维**。蓝本 §10.4 明确要求「输出维度必须与下游 omni_llm_trtllm
       的 vision_features 对齐 —— 本仓无此模型, 所以维度只能由接入方给定」。故
       feature_dim 由 VISIONPARSE_FEATURE_DIM 声明(默认 0=未指定), 实际维度以
       ONNX 输出为准; 两者不一致只记 degraded=feature_dim_mismatch, **绝不截断
       或补零凑数** —— 截断后的向量与下游投影矩阵对不齐, 是静默错误。
    ② **绝不伪造 embedding**。无权重时 vector=[] 且 encoded=False, 同时如实产出
       客观统计特征 stats(尺寸/通道均值/边缘密度)。随机数、哈希、像素均值拼成的
       "向量" 会让下游把它当语义特征用, 直接违背硬规则强制项③(fail-closed)与
       红线②(不允许静默失败)。stats 是**可复现的客观量**, 不是语义描述, 故
       prompt 行只报事实、不编造画面内容。
    ③ 特征记录**不携带像素二进制**(红线① 在类型上就进不去), 与 make_frame 同理。

image_parse 六态(与 vps.video_parse / dps.doc_parse 同构, 但**不触发降级前缀**)
------------------------------------------------------------------
    NO_IMAGE             本次请求没带图片(不是失败)
    FEATURES_EXTRACTED   至少产出一条真语义向量(必须有真 ONNX 后端)
    FAILED_NO_WEIGHTS    预处理成功但无编码器权重 ⇒ 无语义向量(本机默认档)
    FAILED_DECODE        像素后端在但图片解不开(损坏 / 格式不支持)
    FAILED_NO_BACKEND    cv2 与 Pillow 都缺失, 本层无像素能力
    IMAGE_ERROR          入参不合法(既无 bytes 也无 uri / 路径越界)

为什么失败态不写 degrade_prefix: 沿用 Stage-3 的用户裁定「前缀与 confidence 专属
文档解析降级档」, 视觉故障只经 stages[].ok=False 点亮 response.degraded, 并在
omni.image 里原样透出档位。

fail-closed(安全硬规则强制项③): encode_images 永不抛异常, 编不出真向量就产显式
失败态而不是返回 stats 假装"这就是特征"; capability() 如实上报 model_ready。
"""

import base64
import binascii
import contextlib
import logging
import math
import time
import uuid
from pathlib import Path
from typing import Any

import services.document_parser_service as dps

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- image_parse 枚举
IMAGE_NO_INPUT = "NO_IMAGE"
IMAGE_FEATURES_OK = "FEATURES_EXTRACTED"
IMAGE_FAILED_NO_WEIGHTS = "FAILED_NO_WEIGHTS"
IMAGE_FAILED_DECODE = "FAILED_DECODE"
IMAGE_FAILED_NO_BACKEND = "FAILED_NO_BACKEND"
IMAGE_PARSE_ERROR = "IMAGE_ERROR"
IMAGE_PARSE_STATES = (
    IMAGE_NO_INPUT, IMAGE_FEATURES_OK, IMAGE_FAILED_NO_WEIGHTS,
    IMAGE_FAILED_DECODE, IMAGE_FAILED_NO_BACKEND, IMAGE_PARSE_ERROR,
)
# 失败态集合(与 vps.VIDEO_FAILED 同语义: 用于判定 success=False)
IMAGE_FAILED = (
    IMAGE_FAILED_NO_WEIGHTS, IMAGE_FAILED_DECODE,
    IMAGE_FAILED_NO_BACKEND, IMAGE_PARSE_ERROR,
)

# ---------------------------------------------------------------- 配置(env 可调)
_ENV_MODEL_PATH = "VISIONPARSE_MODEL_PATH"
_ENV_FEATURE_DIM = "VISIONPARSE_FEATURE_DIM"
_ENV_MAX_SIDE = "VISIONPARSE_MAX_SIDE"
_ENV_MAX_IMAGES = "VISIONPARSE_MAX_IMAGES"
_ENV_COLLECT_STATS = "VISIONPARSE_COLLECT_STATS"

# 224 是 CLIP-ViT-L/14 与 SigLIP-Base 的共同输入边长; 不是"随便挑的默认值"。
DEFAULT_MAX_SIDE = 224
# 与 route_modalities 的 images[:16] 同量级(该处已做上限裁剪, 这里再兜一道,
# 防止调用方绕过 router 直接调 encode_images)。
DEFAULT_MAX_IMAGES = 16
# feature_dim 默认 0 = 未指定(蓝本 §10.4: 维度只能由接入方给定)。
DEFAULT_FEATURE_DIM = 0
DEFAULT_COLLECT_STATS = True

# CLIP 官方预处理常量(ViT-L/14 与 SigLIP 共用同一组归一化统计)。写死是因为它是
# 权重训练时的固定契约, 不是可调旋钮 —— 做成 env 只会制造"改了预处理但没换权重"
# 的静默错配。
CLIP_MEAN = (0.48145466, 0.4578275, 0.40821073)
CLIP_STD = (0.26862954, 0.26130258, 0.27577711)

# 落盘/读盘后缀白名单。与 vps._KNOWN_SUFFIXES 同理: 杜绝把外部字符串拼进文件名。
_KNOWN_SUFFIXES = frozenset({
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".ppm",
})
_DEFAULT_SUFFIX = ".png"


# ================================================================ 能力探测
def _cv2_np() -> tuple[Any, Any]:
    """惰性取 (cv2, numpy); 任一缺失返回 (None, None)

    必须成对判定(与 vps._cv2_np 同口径): cv2 的一切数组运算都返回 numpy.ndarray,
    缺 numpy 时归一化根本做不了。分开判会给出"pixel_backend=opencv 但一帧都
    编不出"的自相矛盾审计。
    """
    cv2 = dps._try_import("cv2")
    np = dps._try_import("numpy")
    if cv2 is None or np is None:
        return None, None
    return cv2, np


def _pil_np() -> tuple[Any, Any]:
    """Pillow 兜底路径的 (Image, numpy)"""
    pil = dps._try_import("PIL.Image")
    np = dps._try_import("numpy")
    if pil is None or np is None:
        return None, None
    return pil, np


def _pixel_backend() -> tuple[str, Any, Any]:
    """选像素后端: opencv 优先, pillow 兜底, 都没有 ⇒ ("", None, None)

    优先 cv2 的理由: 它同时提供 Canny(真边缘检测), 使 stats.edge_density 是
    经过非极大值抑制与双阈值的客观量; Pillow 侧只能用梯度幅值近似。两者都在时
    口径应统一, 否则不同机器上的 edge_density 不可比。
    """
    cv2, np = _cv2_np()
    if cv2 is not None:
        return "opencv", cv2, np
    pil, np2 = _pil_np()
    if pil is not None:
        return "pillow", pil, np2
    return "", None, None


def _model_path() -> str:
    """编码器权重路径(必须是 .onnx, 见模块 docstring 的硬规则④ 理由)"""
    return dps._env_str(_ENV_MODEL_PATH, "")


def _load_session(path: str) -> tuple[Any, str, str]:
    """加载 ONNX 会话 → (session, ort_version, error)

    三道闸门按序: onnxruntime 缺失 / 路径未过白名单 / 加载崩溃。每一道都返回
    显式 error 而不是 (None, "", "") —— 调用方要靠 error 文案区分
    "没配权重"与"配了但加载失败", 两者的排障方向完全不同。
    """
    ort = dps._try_import("onnxruntime")
    if ort is None:
        return None, "", "no_onnxruntime"
    try:
        target = dps.safe_read_path(path)
    except ValueError:
        return None, str(getattr(ort, "__version__", "")), "model_path_rejected"
    except OSError as e:
        return None, str(getattr(ort, "__version__", "")), f"model_path_unreadable: {e.__class__.__name__}"
    try:
        sess = ort.InferenceSession(str(target), providers=["CPUExecutionProvider"])
    except Exception as e:  # onnxruntime 的 C++ 层异常类型不稳定, 只能兜 Exception
        return None, str(getattr(ort, "__version__", "")), f"model_load_failed: {e.__class__.__name__}"
    return sess, str(getattr(ort, "__version__", "")), ""


def capability() -> dict:
    """如实上报视觉编码能力(fail-closed: 不谎报可用)

    encode_ready=False 时, 任何带图片的请求必出 FAILED_NO_WEIGHTS / FAILED_NO_BACKEND
    而不是空 vector 假装"这张图没有特征"。
    torch/transformers 缺失是**本机真值**而非缺陷: 报出来是为了让排障者知道
    "换权重格式也没用, 得先装依赖", 同时钉死本层只走 ONNX 的合规路径。
    """
    backend, mod, _ = _pixel_backend()
    version = ""
    if backend == "opencv":
        version = str(getattr(mod, "__version__", ""))
    elif backend == "pillow":
        with contextlib.suppress(Exception):
            version = str(mod.Image.__version__) if hasattr(mod, "Image") else ""
    mpath = _model_path()
    sess, ort_ver, err = (None, "", "") if not mpath else _load_session(mpath)
    np = dps._try_import("numpy")

    return {
        "success": True,
        "checked_at": dps._now(),
        "pixel_backend": backend,
        "pixel_backend_version": version,
        "numpy_version": str(getattr(np, "__version__", "")) if np else "",
        "encode_backend": "onnxruntime" if sess is not None else "",
        "encode_backend_version": ort_ver,
        "model_path_set": bool(mpath),
        "model_path_suffix_ok": bool(mpath) and Path(mpath).suffix.lower() == ".onnx",
        "model_ready": sess is not None,
        "model_error": err,
        "pixel_ready": backend != "",
        # 显式列出本层**不**支持的权重形态, 免得后来者以为"装个 torch 就能用"。
        "torch_available": dps._try_import("torch") is not None,
        "transformers_available": dps._try_import("transformers") is not None,
        "safetensors_available": dps._try_import("safetensors") is not None,
        "defaults": {
            "max_side": dps._env_int(_ENV_MAX_SIDE, DEFAULT_MAX_SIDE, 16, 4096),
            "max_images": dps._env_int(_ENV_MAX_IMAGES, DEFAULT_MAX_IMAGES, 1, 128),
            "feature_dim": dps._env_int(_ENV_FEATURE_DIM, DEFAULT_FEATURE_DIM, 0, 65536),
            "collect_stats": dps._env_bool(_ENV_COLLECT_STATS, DEFAULT_COLLECT_STATS),
        },
        "degraded": [d for d in (
            "" if backend else "no_pixel_backend",
            "" if sess is not None else "no_encode_backend",
            "" if (sess is not None or not mpath) else f"model_unavailable:{err}",
        ) if d],
    }


# ================================================================ meta / feature 构造
def empty_meta(*, tenant_id: str = "default", source_uri: str = "", source_id: str = "",
               image_parse: str = IMAGE_NO_INPUT, success: bool = True,
               errors: list[str] | None = None, degraded: list[str] | None = None) -> dict:
    """22 键 meta 骨架(与 vps.empty_meta 同构, 键序刻意对齐便于并排比对)

    键序: 标识 → 后端 → 计数 → 特征 → 错误 → 耗时 → 时间戳。
    model_ready 恒如实反映"这台机器上能不能产真向量", 不受本次入参影响 ——
    它是环境事实, 不是请求结果。
    """
    backend, mod, _ = _pixel_backend()
    version = ""
    if backend == "opencv":
        version = str(getattr(mod, "__version__", ""))
    mpath = _model_path()
    sess, ort_ver, _err = (None, "", "") if not mpath else _load_session(mpath)

    return {
        "success": bool(success),
        "image_id": str(uuid.uuid4()),
        "source_uri": source_uri,
        "source_id": source_id,
        "tenant_id": tenant_id or "default",
        "image_parse": image_parse,
        "pixel_backend": backend,
        "pixel_backend_version": version,
        "encode_backend": "onnxruntime" if sess is not None else "",
        "encode_backend_version": ort_ver,
        "model_path_set": bool(mpath),
        "model_ready": sess is not None,
        "images_total": 0,
        "images_decoded": 0,
        "images_encoded": 0,
        "feature_dim": 0,
        "feature_norm_min": None,
        "stats_collected": 0,
        "errors": list(errors or []),
        "degraded": list(degraded or []),
        "elapsed_ms": 0,
        "parsed_at": dps._now(),
    }


def make_image_feature(*, index: int, width: int, height: int, mode: str = "RGB",
                       bytes_len: int = 0, vector: list[float] | None = None,
                       stats: dict | None = None, encoded: bool = False,
                       source_uri: str = "", source_id: str = "") -> dict:
    """13 键图片特征记录。**不含任何像素二进制**(红线① 在类型上就进不去)

    vector 是 list[float] 而不是 bytes/base64 串: ensemble.find_payload_paths 只认
    bytes 家族与 >=512 字符的纯 base64 串, 浮点列表不命中任何一条, 故不需要靠
    scrub_payload 事后脱敏。键名也刻意避开 data/raw/payload(_LOOSE_BYTE_KEYS)。

    encoded=False 时 vector 必为空 —— 这条不变量由测试钉死: 它是"绝不伪造
    embedding"在数据结构上的唯一可验证表达。vector_norm 只在有真向量时非 None。
    """
    vec = [float(x) for x in (vector or [])]
    norm = math.sqrt(sum(x * x for x in vec)) if vec else None
    return {
        "image_id": str(uuid.uuid4()),
        "index": int(index),
        "width": int(width),
        "height": int(height),
        "mode": mode or "RGB",
        "bytes_len": int(bytes_len),
        "encoded": bool(encoded),
        "vector": vec,
        "feature_dim": len(vec),
        "vector_norm": round(norm, 6) if norm is not None else None,
        "stats": dict(stats or {}),
        "source_uri": source_uri,
        "source_id": source_id,
    }


# ================================================================ 像素处理内部件
def _suffix_for(uri: str) -> str:
    """从 uri 猜图片后缀, 不在白名单内一律 .png(杜绝外部字符串进文件名)"""
    ext = Path(str(uri or "")).suffix.lower()
    return ext if ext in _KNOWN_SUFFIXES else _DEFAULT_SUFFIX


def _decode_cv2(cv2: Any, np: Any, raw: bytes) -> tuple[Any, str, str]:
    """cv2 解码 → (RGB uint8 HWC ndarray, mode, error)

    IMREAD_COLOR 强制三通道: 编码器要的是 RGB 平面, alpha 通道对 CLIP/SigLIP 无
    语义(训练时就没有), 保留它只会让归一化多算一路无效数据。
    """
    try:
        arr = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception as e:  # cv2 的 C++ 层异常类型不稳定, 只能兜 Exception
        return None, "", f"image_decode_crash: {e.__class__.__name__}"
    if img is None:
        return None, "", "image_decode_failed"
    return cv2.cvtColor(img, cv2.COLOR_BGR2RGB), "RGB", ""


def _decode_pil(pil: Any, np: Any, raw: bytes) -> tuple[Any, str, str]:
    """Pillow 兜底解码 → (RGB uint8 HWC ndarray, mode, error)

    mode 记的是**转换前**的原始模式: 它是"这张图本来是 RGBA/P 还是 RGB"的唯一
    审计痕迹, 转换后就再也取不到了, 而它对排查"透明背景被填成黑底"这类问题必需。
    """
    from io import BytesIO

    try:
        im = pil.open(BytesIO(raw))
        im.load()
        mode = str(im.mode or "")
        arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
    except Exception as e:  # Pillow 对损坏文件抛的类型五花八门, 只能兜 Exception
        return None, "", f"image_decode_crash: {e.__class__.__name__}"
    if arr.ndim != 3 or arr.shape[0] == 0 or arr.shape[1] == 0:
        return None, mode, "image_decode_failed"
    return arr, mode or "RGB", ""


def _resize_crop_cv2(cv2: Any, rgb: Any, size: int) -> Any:
    """短边缩放到 size 后中心裁剪。INTER_AREA 用于缩小(抗混叠), 放大时退化到 CUBIC"""
    h, w = rgb.shape[:2]
    scale = size / float(min(h, w))
    nh, nw = max(size, int(round(h * scale))), max(size, int(round(w * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    out = cv2.resize(rgb, (nw, nh), interpolation=interp)
    y, x = (nh - size) // 2, (nw - size) // 2
    return out[y:y + size, x:x + size]


def _resize_crop_pil(pil: Any, np: Any, rgb: Any, size: int) -> Any:
    """Pillow 版短边缩放 + 中心裁剪(与 cv2 版口径一致: 都是 BICUBIC 族)"""
    from io import BytesIO

    h, w = rgb.shape[:2]
    scale = size / float(min(h, w))
    nh, nw = max(size, int(round(h * scale))), max(size, int(round(w * scale)))
    im = pil.fromarray(rgb).resize((nw, nh), pil.BICUBIC)
    y, x = (nh - size) // 2, (nw - size) // 2
    im = im.crop((x, y, x + size, y + size))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return np.asarray(pil.open(buf).convert("RGB"), dtype=np.uint8)


def _normalize(np: Any, crop_u8: Any) -> Any:
    """uint8 HWC RGB → float32 CHW, 走 CLIP 官方 mean/std(训练时契约, 不可调)"""
    x = crop_u8.astype(np.float32) / 255.0
    mean = np.array(CLIP_MEAN, dtype=np.float32).reshape(1, 1, 3)
    std = np.array(CLIP_STD, dtype=np.float32).reshape(1, 1, 3)
    x = (x - mean) / std
    return np.ascontiguousarray(x.transpose(2, 0, 1))[None, ...]


def _stats(cv2: Any, np: Any, backend: str, rgb: Any) -> dict:
    """客观统计特征(可复现、不含语义判断)

    为什么值得产: 无权重时它是本层唯一能给出的**真值信号**, 且是客观量而非猜测。
    edge_density 用 cv2.Canny(真边缘检测: 高斯降噪 + 梯度 + 非极大值抑制 + 双阈值);
    无 cv2 时用相邻像素梯度幅值 >0.15 的占比近似, 并在 degraded 里标
    stats_edge_approximated —— 两套口径不可比, 必须让审计面看得见。
    """
    arr = rgb.astype(np.float32) / 255.0
    gray = arr.mean(axis=2)
    ch_mean = [round(float(v), 4) for v in arr.reshape(-1, 3).mean(axis=0)]
    ch_std = [round(float(v), 4) for v in arr.reshape(-1, 3).std(axis=0)]
    if cv2 is not None:
        edges = cv2.Canny(rgb, 100, 200)
        edge_density = round(float((edges > 0).mean()), 4)
    else:
        gx = np.abs(np.diff(gray, axis=1))
        gy = np.abs(np.diff(gray, axis=0))
        edge_density = round(float(((gx > 0.15).mean() + (gy > 0.15).mean()) / 2.0), 4)
    h, w = rgb.shape[:2]
    return {
        "brightness": round(float(gray.mean()), 4),
        "channel_mean": ch_mean,
        "channel_std": ch_std,
        "edge_density": edge_density,
        "aspect": round(w / h, 3) if h else 0.0,
    }


# ================================================================ 主入口
def encode_images(images: list, *, uri: str = "", source_id: str = "",
                  tenant_id: str = "default", feature_dim: int | None = None,
                  max_side: int | None = None, max_images: int | None = None,
                  collect_stats: bool | None = None) -> dict:
    """图片列表 → {"features", "meta"}。永不抛异常(fail-closed, 硬规则强制项③)

    入参形态与 route_modalities 产出的 stage_plan["images"] 对齐: 每项是
    {"bytes": <bytes|b64str>, "bytes_origin": ..., "origin": ..., 可选 "uri"/"source_id"}。
    也接受调用方直接传 bytes 列表。

    闸门顺序(刻意如此, 与 vps.decode_video 同构):
        ① 入参闸门: 一张都没有 ⇒ NO_IMAGE(success=True, 这不是失败)
        ② 能力闸门: 像素后端缺失 ⇒ FAILED_NO_BACKEND —— 早于任何解码尝试,
           否则会把"没有 cv2/PIL"报成"图片损坏", 排障方向全错。
        ③ 逐图解码 → 预处理 → 归一化 → (有真后端时)ONNX 推理
    类型闸门必须早于任何文件落盘: 走到这里的 int/dict 都属上游契约破损, 少了这道
    闸门就会抛 TypeError 穿透到调用方, 直接违背"永不抛异常"的承诺。
    """
    t_start = time.perf_counter()
    f_dim = feature_dim if feature_dim is not None else dps._env_int(
        _ENV_FEATURE_DIM, DEFAULT_FEATURE_DIM, 0, 65536)
    side = max_side if max_side is not None else dps._env_int(
        _ENV_MAX_SIDE, DEFAULT_MAX_SIDE, 16, 4096)
    limit = max_images if max_images is not None else dps._env_int(
        _ENV_MAX_IMAGES, DEFAULT_MAX_IMAGES, 1, 128)
    do_stats = collect_stats if collect_stats is not None else dps._env_bool(
        _ENV_COLLECT_STATS, DEFAULT_COLLECT_STATS)

    meta = empty_meta(tenant_id=tenant_id, source_uri=uri, source_id=source_id)
    errors: list[str] = []
    degraded: list[str] = []

    def _done(features: list, image_parse: str, *, success: bool) -> dict:
        """统一出口: 回填计数/档位/耗时, 保证任何一条返回路径的 meta 都是完整的"""
        dims = [int(f["feature_dim"]) for f in features if f.get("encoded")]
        norms = [float(f["vector_norm"]) for f in features
                 if f.get("encoded") and f.get("vector_norm") is not None]
        meta.update(
            success=bool(success),
            image_parse=image_parse,
            images_total=int(meta.get("images_total") or 0),
            images_decoded=len(features),
            images_encoded=len(dims),
            feature_dim=(dims[0] if dims else 0),
            feature_norm_min=(round(min(norms), 6) if norms else None),
            stats_collected=sum(1 for f in features if f.get("stats")),
            errors=errors[:20],
            degraded=degraded,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            parsed_at=dps._now(),
        )
        return {"features": features, "meta": meta}

    items = [x for x in (images or []) if x is not None]
    meta["images_total"] = len(items)
    if not items:
        degraded.append("no_image_in_request")
        return _done([], IMAGE_NO_INPUT, success=True)
    if len(items) > limit:
        degraded.append("images_capped")
        items = items[:limit]
        meta["images_total"] = len(items)

    backend, mod, np = _pixel_backend()
    if backend == "" or np is None:
        errors.append("no_pixel_backend: cv2_and_pillow_missing")
        return _done([], IMAGE_FAILED_NO_BACKEND, success=False)

    cv2 = mod if backend == "opencv" else None
    pil = mod if backend == "pillow" else None
    sess, _ort_ver, model_err = (None, "", "model_path_unset")
    mpath = _model_path()
    if mpath:
        sess, _ort_ver, model_err = _load_session(mpath)
        if sess is None:
            errors.append(model_err)
            degraded.append("encode_backend_unavailable")

    features: list[dict] = []
    decode_failed = 0
    for i, item in enumerate(items):
        raw = item.get("bytes") if isinstance(item, dict) else item
        item_uri = str((item or {}).get("uri") or uri) if isinstance(item, dict) else uri
        item_sid = str((item or {}).get("source_id") or source_id) if isinstance(item, dict) else source_id
        if isinstance(raw, str) and raw.strip():
            try:
                raw = base64.b64decode(raw.strip(), validate=False)
            except (binascii.Error, ValueError):
                raw = None
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            # 上游契约破损(base64 解不开 / 传了 int/dict): 显式记错, 不静默跳过。
            # 静默跳过会让 images_total 与 images_decoded 的差值无从解释。
            decode_failed += 1
            errors.append(f"image[{i}]_bytes_missing")
            continue

        if backend == "opencv":
            rgb, mode, err = _decode_cv2(cv2, np, bytes(raw))
        else:
            rgb, mode, err = _decode_pil(pil, np, bytes(raw))
        if rgb is None:
            decode_failed += 1
            errors.append(f"image[{i}]_{err or 'image_decode_failed'}")
            continue

        h, w = rgb.shape[:2]
        stats = _stats(cv2, np, backend, rgb) if do_stats else {}
        if do_stats and cv2 is None and "stats_edge_approximated" not in degraded:
            degraded.append("stats_edge_approximated")

        vector: list[float] = []
        if sess is not None:
            vector, verr = _onnx_encode(sess, np, cv2, pil, backend, rgb, side)
            if verr:
                errors.append(f"image[{i}]_{verr}")
                vector = []

        features.append(make_image_feature(
            index=i, width=int(w), height=int(h), mode=mode, bytes_len=len(raw),
            vector=vector, stats=stats, encoded=bool(vector),
            source_uri=item_uri, source_id=item_sid,
        ))

    dims = {int(f["feature_dim"]) for f in features if f.get("encoded")}
    if f_dim and dims and dims != {int(f_dim)}:
        # 蓝本 §10.4 的对齐要求。不截断不补零: 只把不一致如实报出去。
        degraded.append("feature_dim_mismatch")
        errors.append(f"feature_dim_expected_{int(f_dim)}_got_{'_'.join(str(d) for d in sorted(dims))}")
    if len(features) > 1 and len(dims) > 1:
        degraded.append("feature_dim_inconsistent")

    if not features:
        return _done([], IMAGE_FAILED_DECODE, success=False)

    encoded = [f for f in features if f.get("encoded")]
    if encoded:
        return _done(features, IMAGE_FEATURES_OK, success=True)

    # 到这里: 预处理全部成功但一条真向量都没有。分两种因, 必须区分:
    #   无权重/后端不可用 ⇒ FAILED_NO_WEIGHTS(本机默认档, 环境事实)
    #   有权重但每张都推理失败 ⇒ 错误已在 errors 里, 仍归 FAILED_NO_WEIGHTS 会与
    #   "根本没配权重"混淆, 故记 FAILED_DECODE 让档位指向"编不出"而非"没得编"。
    if sess is None:
        if not mpath:
            degraded.append("no_encoder_weights")
        return _done(features, IMAGE_FAILED_NO_WEIGHTS, success=False)
    if decode_failed:
        degraded.append("partial_decode_failed")
    return _done(features, IMAGE_FAILED_DECODE, success=False)


def _onnx_encode(sess: Any, np: Any, cv2: Any, pil: Any, backend: str,
                 rgb: Any, side: int) -> tuple[list[float], str]:
    """单图 → (向量, 错误)。**逐张推理而不 batch**: batch 需要所有图等尺寸且要处理
    输出轴的 batch 维歧义(有的导出把 image_embeds 放 [B,D], 有的放 [B,1,D]),
    猜错就会把两张图的向量交错拼在一起 —— 那是静默错误, 比慢更糟。
    """
    try:
        crop = (_resize_crop_cv2(cv2, rgb, side) if backend == "opencv"
                else _resize_crop_pil(pil, np, rgb, side))
        chw = _normalize(np, crop)
        name = sess.get_inputs()[0].name
        outs = sess.run(None, {name: chw})
        arr = np.asarray(outs[0]).reshape(-1)
    except Exception as e:  # onnxruntime 推理期的 C++ 异常类型不稳定, 只能兜 Exception
        return [], f"encode_crash: {e.__class__.__name__}"
    if arr.size == 0:
        return [], "encode_empty_output"
    if not bool(np.isfinite(arr).all()):
        # NaN/Inf 向量会让下游投影彻底失效, 且 norm 会算出 nan 污染审计。
        return [], "encode_non_finite_vector"
    return [round(float(x), 6) for x in arr.tolist()], ""


# ================================================================ 出口(与 vps 同构)
def image_summary_line(meta: dict) -> str:
    """视觉整体信息行。与 video_summary_line 同构: meta 就是可进 Prompt 的结构化事实"""
    m = meta or {}
    enc = m.get("encode_backend") or "none"
    return (f"[图片·{m.get('image_parse') or IMAGE_NO_INPUT}] "
            f"收 {int(m.get('images_total') or 0)} 张, 解码 {int(m.get('images_decoded') or 0)}, "
            f"真语义向量 {int(m.get('images_encoded') or 0)}"
            f"({enc} {int(m.get('feature_dim') or 0)} 维), "
            f"像素后端 {m.get('pixel_backend') or 'none'}")


def features_to_prompt(features: list[dict], meta: dict | None = None) -> list[str]:
    """图片特征 → Prompt 行。与 vps.frames_to_prompt / dps.blocks_to_prompt 同构

    **只报客观事实, 不编造画面内容**: 本层没有语义模型时(本机常态), 能给的只有
    尺寸/模式/亮度/边缘密度这类可复现量; 有真向量时补一句维度与模长。绝不输出
    "图里有一只猫"这种没有取证来源的描述 —— 那是红线② 的静默失败换了个马甲。
    向量数值本身不进 Prompt: 几百个浮点数对语言模型是纯噪声, 只占 token。
    """
    parts: list[str] = []
    for f in features or []:
        if not isinstance(f, dict):
            continue
        st = f.get("stats") or {}
        if not st and not f.get("encoded"):
            continue
        head = (f"[图片{int(f.get('index') or 0)}·"
                f"{int(f.get('width') or 0)}x{int(f.get('height') or 0)}·{f.get('mode') or 'RGB'}]")
        facts = []
        if st:
            facts.append(f"亮度 {st.get('brightness')}")
            facts.append(f"通道均值 {st.get('channel_mean')}")
            facts.append(f"边缘密度 {st.get('edge_density')}")
        if f.get("encoded"):
            facts.append(f"语义向量 {int(f.get('feature_dim') or 0)} 维·模长 {f.get('vector_norm')}")
        else:
            facts.append("语义向量 未产出(no_encoder_weights)")
        parts.append(f"{head} {'; '.join(facts)}")
    return parts


__all__ = [
    "IMAGE_NO_INPUT", "IMAGE_FEATURES_OK", "IMAGE_FAILED_NO_WEIGHTS",
    "IMAGE_FAILED_DECODE", "IMAGE_FAILED_NO_BACKEND", "IMAGE_PARSE_ERROR",
    "IMAGE_PARSE_STATES", "IMAGE_FAILED", "CLIP_MEAN", "CLIP_STD",
    "capability", "empty_meta", "make_image_feature",
    "encode_images", "image_summary_line", "features_to_prompt",
]
