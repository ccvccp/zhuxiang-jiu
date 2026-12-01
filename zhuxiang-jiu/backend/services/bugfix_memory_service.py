"""代码BUG及代码错误修复Agent · 错误记忆向量库(铁规则③「记忆错误以进化准确率」的语义底座)

三层职责边界(不得互相侵入):
    bugfix_store_service    SQLite 规则主档 —— 真源, 可查可审可回滚
    bugfix_memory_service   向量层 —— 语义去重 + 召回, 以 rule_id 与主档对齐
    bugfix_capture_service  捕获/提炼 —— 产出候选规则, 调本模块入库

为什么必须有向量层: 同一条教训换个措辞就会被再学一遍(Diff 文本不同但语义
相同)。没有语义去重, 规则库会随提交次数线性膨胀 → 注入 prompt 的 Token 开销
失控(设计蓝本风险④)。合并策略是「权重累加」而不是「新增一条」: 同一教训被
独立命中 N 次, 置信度随之上升 —— 这正是「连续 2 次命中才晋升」的计数来源。

两条铁律:
    ① 表隔离 —— 必须 open_store(table="bugfix_rule_vector") 自建实例并自持
       模块级缓存, 绝不复用 core.vectordb.store.get_store(): 那个全局单例
       绑死 product_vector 表(商品语义), 混写会污染商品召回且不可逆。
    ② 降级隔离 —— hash-md5-1024 兜底向量与真模型向量不在同一语义空间,
       比对时用 is_synthetic 分区, 否则会产生大面积伪去重(把毫不相干的规则
       合并掉), 属于静默数据损坏, 比不去重严重得多。
"""
from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

from core.vectordb import store as vstore
from services import bugfix_embed_service as emb
from services import bugfix_store_service as store

logger = logging.getLogger(__name__)

TABLE = "bugfix_rule_vector"
DEDUP_MIN_SCORE = 0.92      # 蓝本 ArbiterRequest.dedup_sim_threshold
RECALL_MIN_SCORE = 0.55     # 召回门槛: 低于此相似度视为无关, 不注入 prompt
HIT_QUALITY_STEP = 0.05     # 每次独立命中的置信增量(权重累加, 不新增档)
PRUNE_STALE_DAYS = 90       # 蓝本运维口径: 90 天未命中即剪枝
_PRUNABLE = (store.STATUS_CANDIDATE, store.STATUS_PROMOTED)

_store = None


# =============================================================== 存储实例(表隔离铁律)
def _default_uri() -> str:
    return str(store.home() / ".trae" / "vectordb")


def vector_store():
    """本模块专属向量表实例(懒加载 + 模块级缓存)

    backend 默认 memory: 零第三方依赖即可跑通全链路(与全仓「零新增依赖」
    裁定一致)。装了 lancedb 的机器可设 BUGFIX_VECTOR_BACKEND=lance 获得
    跨进程持久化; open_store 自身对缺依赖 fail-open 回退内存。
    """
    global _store  # 模块级单例缓存, 与 core.vectordb.store.get_store 同口径
    if _store is None:
        _store = vstore.open_store(
            backend=os.environ.get("BUGFIX_VECTOR_BACKEND", "memory"),
            uri=os.environ.get("BUGFIX_VECTOR_URI", "") or _default_uri(),
            table=TABLE,
            dim=emb.EMBED_DIM,
            model_version=emb.EMBED_MODEL_VERSION)
        logger.info("bugfix_vector_store_opened table=%s backend=%s dim=%s",
                    TABLE, getattr(_store, "backend", "?"), _store.dim)
    return _store


def reset() -> None:
    """丢弃缓存实例(测试隔离 / 维度或 backend 变更后重建)"""
    global _store
    _store = None


# =============================================================== 权重与向量档
def quality_of(confidence: float, hit_count: int) -> float:
    """置信度 + 命中次数 → 向量档权重(累加封顶 1.0)

    语义: 一条规则被独立复现得越多, 它越可能是真规律而不是偶发改法。
    """
    base = min(1.0, max(0.0, float(confidence or 0.0)))
    return round(min(1.0, base + HIT_QUALITY_STEP * max(0, int(hit_count or 0))), 4)


def _tags_of(record: dict) -> list[str]:
    raw = [str(record.get("rule_id", "")), str(record.get("action", "")),
           f"emb:{record.get('emb_backend', '')}", f"st:{record.get('status', '')}"]
    return [t for t in raw if t and t not in ("emb:", "st:")]


def _row_of(record: dict, vec: list[float], quality: float) -> dict:
    """规则主档 → ProductVector 13 列口径(access/created 交给模型默认值)"""
    return {
        "id": record["rule_id"],
        "text": record.get("rule_statement", ""),
        "modality": "text",
        "embedding": vec,
        "quality_score": quality,
        "model_version": emb.EMBED_MODEL_VERSION,
        "is_synthetic": bool(record.get("is_synthetic")),
        "cluster_id": record.get("category") or None,
        "category": record.get("category", ""),
        "tags": _tags_of(record),
    }


def _refresh_quality(rule_id: str, quality: float) -> None:
    st = vector_store()
    row = st.get(rule_id)
    if row is None:
        logger.warning("bugfix_vector_missing rule_id=%s(主档有向量无, 见 stats.drift)", rule_id)
        return
    row["quality_score"] = quality
    st.upsert([row])


# =============================================================== 去重与入库
def find_duplicate(vec: list[float], is_synthetic: bool = False,
                   min_score: float = DEDUP_MIN_SCORE) -> dict | None:
    """语义近重复检测(替代蓝本 faiss_deduper: 不引 faiss-cpu, 走 store 余弦)

    只与同一 embedding 性质的档比对(铁律②), 返回 {rule_id, score} 或 None。
    """
    for hit in vector_store().search(vec, k=5, min_score=min_score):
        if bool(hit.record.get("is_synthetic")) == bool(is_synthetic):
            return {"rule_id": hit.id, "score": round(float(hit.score), 4)}
    return None


def put_rule(record: dict, vec: list[float]) -> dict:
    """候选规则入向量库: 语义重复则权重累加合并, 否则新插一条

    返回 dict 含 action ∈ {merged, inserted} / rule_id / hit_count / status,
    由 capture_service.process_one 写回 SQLite 主档。
    """
    rule_id = record["rule_id"]
    synthetic = bool(record.get("is_synthetic"))
    twin = find_duplicate(vec, synthetic)
    if twin is not None:
        hit_count = store.bump_hit(twin["rule_id"])
        merged = store.get_rule(twin["rule_id"]) or {}
        status = merged.get("status") or record.get("status", store.STATUS_CANDIDATE)
        _refresh_quality(twin["rule_id"],
                         quality_of(merged.get("confidence", record.get("confidence", 0.5)),
                                    hit_count))
        store.ledger("dedup", "unknown", scope=record.get("category", ""),
                     rule_id=twin["rule_id"],
                     detail=f"merged_from={rule_id}|score={twin['score']}"
                            f"|synthetic={synthetic}|hits={hit_count}")
        logger.info("bugfix_rule_merged %s -> %s score=%s", rule_id, twin["rule_id"], twin["score"])
        return {"action": "merged", "rule_id": twin["rule_id"], "hit_count": hit_count,
                "status": status, "score": twin["score"]}

    vector_store().upsert([_row_of(record, vec, quality_of(record.get("confidence", 0.5), 0))])
    return {"action": "inserted", "rule_id": rule_id, "hit_count": 0,
            "status": record.get("status", store.STATUS_CANDIDATE), "score": 0.0}


def record_hit(rule_id: str) -> int:
    """规则被命中一次: 主档计数 + 向量热度打点 + 权重累加 + 留痕"""
    hit_count = store.bump_hit(rule_id)
    rule = store.get_rule(rule_id) or {}
    vector_store().touch([rule_id])
    if rule:
        _refresh_quality(rule_id, quality_of(rule.get("confidence", 0.5), hit_count))
        store.ledger("hit", "unknown", scope=rule.get("category", ""), rule_id=rule_id,
                     detail=f"hit_count={hit_count}|status={rule.get('status', '')}")
    return hit_count


def delete(rule_ids: list[str]) -> int:
    ids = [r for r in dict.fromkeys(rule_ids) if r]
    return vector_store().delete(ids) if ids else 0


# =============================================================== 召回
def recall(text: str, k: int = 5, min_score: float = RECALL_MIN_SCORE,
           category: str = "") -> list[dict]:
    """按当前代码/问题描述召回相关教训(供 RAG 侧注入, 不进全局规则文件)

    向量档只存语义索引, 展示字段一律回主档取 —— 保证「主档是唯一真源」。
    """
    vec, backend_tag = emb.embed_text(text or "")
    st = vector_store()
    out = []
    for hit in st.search(vec, k=k, category=category, min_score=min_score):
        rule = store.get_rule(hit.id) or {}
        out.append({
            "rule_id": hit.id,
            "score": round(float(hit.score), 4),
            "statement": rule.get("rule_statement") or hit.record.get("text", ""),
            "category": rule.get("category") or hit.record.get("category", ""),
            "action": rule.get("action", ""),
            "priority": int(rule.get("priority", 5) or 5),
            "status": rule.get("status", ""),
            "hit_count": int(rule.get("hit_count", 0) or 0),
            "is_synthetic": bool(hit.record.get("is_synthetic")),
            "emb_backend": backend_tag,
        })
    st.touch([o["rule_id"] for o in out])
    return out


# =============================================================== 剪枝
def _age_days(ts: object) -> float:
    if not ts:
        return float("inf")
    try:
        dt = datetime.fromisoformat(str(ts))
    except ValueError:
        return float("inf")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (datetime.now(UTC) - dt).total_seconds() / 86400.0


def prune_stale(days: int = PRUNE_STALE_DAYS) -> dict:
    """90 天未命中的规则自动剪枝(蓝本运维口径): 主档降级 + 向量删除 + 留痕

    只剪 candidate/promoted; 已是 pruned/rolled_back 的档保留作审计证据
    (铁规则③要求错误记忆可追溯, 不做物理删除)。
    """
    stale = []
    for rule in store.list_rules(limit=100000):
        if rule.get("status") not in _PRUNABLE:
            continue
        ref = rule.get("last_hit_at") or rule.get("updated_at") or rule.get("created_at")
        if _age_days(ref) > days:
            stale.append(rule["rule_id"])
    if stale:
        store.set_status(stale, store.STATUS_PRUNED)
        delete(stale)
        store.ledger("prune", "unknown",
                     detail=f"stale>{days}d|count={len(stale)}|ids={','.join(stale[:20])}")
    return {"success": True, "days": days, "pruned": len(stale), "rule_ids": stale}


# =============================================================== 自检面
def vector_status() -> dict:
    st = vector_store()
    return {
        "table": TABLE,
        "backend": getattr(st, "backend", "unknown"),
        "uri": getattr(st, "uri", ""),
        "dim": st.dim,
        "model_version": st.model_version,
        "count": st.count(),
        "checksum": st.checksum(),
        "dedup_min_score": DEDUP_MIN_SCORE,
        "recall_min_score": RECALL_MIN_SCORE,
        "hit_quality_step": HIT_QUALITY_STEP,
        "prune_stale_days": PRUNE_STALE_DAYS,
        "embedding": emb.embedding_status(),
    }


def stats() -> dict:
    """主档 × 向量库一致性自检(drift=True 说明两边失配, 必须排查而非忽略)"""
    data = store.rule_stats()
    st = vector_store()
    by_status = data.get("by_status") or {}
    active = sum(int(v) for k, v in by_status.items() if k in _PRUNABLE)
    data["active_rules"] = active
    data["vector_count"] = st.count()
    data["vector_checksum"] = st.checksum()
    data["drift"] = st.count() != active
    return data
