"""代码BUG及代码错误修复Agent · 零 key 向量封装(P0)

设计取舍(用户裁定: 复用 backend/core/vectordb + 自建零 key 封装):
    - 不用 core.llm_client.embed: 需 LLM_API_KEY 且 KNOWLEDGE_EMBEDDING=on,
      默认 embedding-3 为 2048 维, 与 vectordb DEFAULT_DIM=1024(bge-m3) 不对齐,
      写入即触发 DimensionMismatch。
    - 不整包 import deploy/tmp/agent_ops/rag/rag_lib.py: 该模块硬编码
      D:/PostgreSQL/18/bin/psql.exe 并走 subprocess psql, 整包 import 会把
      ECS 路径假设带进生产进程。本文件只移植其中不依赖 psql 的
      hash_embed / local_embed 纯函数逻辑。
    - 不引入 faiss-cpu: 全仓零第三方新增依赖(用户裁定)。

降级铁律:
    权重缺失回落 hash 时 **必须显式回传 backend tag**, 不得静默。
    调用方据 is_synthetic 标记把 hash 向量与真模型向量隔离比对 ——
    两者不在同一语义空间, 跨空间算余弦是伪去重。
"""
import hashlib
import logging
import math
import os
import re

logger = logging.getLogger(__name__)

EMBED_DIM = 1024                      # 对齐 core/vectordb/schema.py KNOWN_MODEL_DIMS["bge-m3"]
EMBED_MODEL_VERSION = "bge-m3"        # 向量表锁死的 model_version(换维度必须换表)
HASH_BACKEND = "hash-md5-1024"        # 降级后端 tag
FLAG_BACKEND = "flag-embedding"       # 真模型后端 tag

_ASCII_TOKEN = re.compile(r"[a-z_][a-z0-9_]*|\d+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")

_model = None
_model_dir_used = ""


def tokenize(text: str) -> list[str]:
    """切词: ASCII 标识符/数字整取, 中文连续段取二元组(bigram)

    中文规则语句(如"禁止在订单时间上使用本地时区")若按单字切,
    语义区分度极低, 去重会大面积误合; bigram 是零依赖下的最小可用粒度。
    """
    low = (text or "").lower()
    toks = _ASCII_TOKEN.findall(low)
    for run in _CJK_RUN.findall(low):
        if len(run) == 1:
            toks.append(run)
        else:
            toks.extend(run[i:i + 2] for i in range(len(run) - 1))
    return toks


def hash_embed(text: str, dim: int = EMBED_DIM) -> list[float]:
    """确定性散列向量(符号散列 + L2 归一), 零依赖、可复现、跨进程稳定

    同词恒映射同槽位, 词频累加; 符号位取 md5 第 5 字节奇偶, 降低碰撞系统性偏置。
    输出保留 6 位小数, 与 schema.quantize(VEC_NDIGITS=6) 同口径。
    """
    vec = [0.0] * dim
    for tok in tokenize(text):
        # md5 在此仅作散列分桶, 不承担任何安全语义
        digest = hashlib.md5(tok.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dim
        vec[idx] += 1.0 if digest[4] & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        return vec
    return [round(v / norm, 6) for v in vec]


def _flag_embed(text: str) -> list[float] | None:
    """本地 FlagEmbedding(bge-m3) 推理; 权重目录缺失或依赖未装则返回 None

    模型路径来自 env BUGFIX_EMBED_MODEL(参考配置 E:/agent_ops/models/bge-m3)。
    本机无 E: 盘 —— 因此路径判断只用 os.path.isdir, 绝不用 Join-Path/Resolve-Path
    一类会抛 DriveNotFoundException 的调用。
    """
    global _model, _model_dir_used
    model_dir = os.environ.get("BUGFIX_EMBED_MODEL", "").strip()
    if not model_dir or not os.path.isdir(model_dir):
        return None
    try:
        if _model is None or _model_dir_used != model_dir:
            from FlagEmbedding import BGEM3FlagModel  # 懒加载: 未安装不影响 CI
            _model = BGEM3FlagModel(model_dir, use_fp16=False)
            _model_dir_used = model_dir
        out = _model.encode([text], return_dense=True)
        dense = out["dense_vecs"][0] if isinstance(out, dict) else out[0]
        vec = [float(x) for x in dense]
        if len(vec) != EMBED_DIM:
            logger.warning("bugfix_embed_dim_mismatch(got=%d want=%d, 回落 hash)", len(vec), EMBED_DIM)
            return None
        norm = math.sqrt(sum(v * v for v in vec))
        if norm <= 0.0:
            return None
        return [round(v / norm, 6) for v in vec]
    except Exception as exc:  # fail-open: 任何异常都回落 hash, 但必须留痕
        logger.warning("bugfix_flag_embed_unavailable(回落 hash): %s", exc)
        return None


def embed_text(text: str) -> tuple[list[float], str]:
    """文本 → (向量, backend_tag)

    backend_tag ∈ {flag-embedding, hash-md5-1024}。调用方必须把它落库/回显,
    这是"降级不静默"的唯一抓手。
    """
    vec = _flag_embed(text)
    if vec is not None:
        return vec, FLAG_BACKEND
    return hash_embed(text), HASH_BACKEND


def is_degraded(backend_tag: str) -> bool:
    """该 backend 产出的向量是否为降级(合成)向量"""
    return backend_tag != FLAG_BACKEND


def embedding_status() -> dict:
    """自检面: 供 GET /api/bugfix/embedding 回显, 让降级状态可见"""
    model_dir = os.environ.get("BUGFIX_EMBED_MODEL", "").strip()
    dir_exists = bool(model_dir) and os.path.isdir(model_dir)
    probe_vec, probe_backend = embed_text("健康检查探针 embedding probe")
    return {
        "dim": EMBED_DIM,
        "model_version": EMBED_MODEL_VERSION,
        "backend": probe_backend,
        "degraded": is_degraded(probe_backend),
        "configured_model_dir": model_dir,
        "model_dir_exists": dir_exists,
        "model_loaded": _model is not None,
        "warning": ("" if probe_backend == FLAG_BACKEND
                    else "向量后端已降级为确定性散列(hash-md5-1024): 语义去重仅在"
                         "同 backend 内有效, 且召回质量低于 bge-m3。设置 "
                         "BUGFIX_EMBED_MODEL 指向本地 bge-m3 权重目录可恢复。"),
    }
