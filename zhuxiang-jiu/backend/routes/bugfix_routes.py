"""代码BUG及代码错误修复Agent · 观测面(全 GET, 无决策端点)

对齐 routes/evolution_routes.py 的观测面范式: GET 公开、只读聚合、
模块级 _handle 统一 500、末尾 register_bugfix_routes(app) 供 main.py 装配。

为什么刻意不做 POST /publish、POST /rollback:
    发布(写 .trae/rules/auto-learned.md)与回滚都是「会改变 AI 下次行为」的
    决策动作。把它们做成匿名可达的 HTTP 端点, 等于让任何能访问 8000 端口的人
    都能改写规则库 —— 这与铁规则②要求的可审计回滚相冲突。决策面只由
    本机脚本 / 计划任务触发(留 accuracy_ledger 全量痕迹), 这里只暴露「看清
    回路学到了什么、学错了什么」的观测口径。

为什么端点是同步 def 而不是 async def:
    bugfix_* 服务层是同步实现(sqlite3 短连接 + subprocess 门禁), 没有可 await
    的 IO。写成 async def 会把阻塞调用直接压在事件循环上, 拖垮整个 app;
    同步 def 由 FastAPI 自动丢进线程池执行, 这才是正确姿势。
"""
import logging

from fastapi import APIRouter, Query

import services.bugfix_embed_service as emb
import services.bugfix_memory_service as mem
import services.bugfix_rules_service as rs
import services.bugfix_store_service as store

logger = logging.getLogger(__name__)
router = APIRouter(tags=["代码BUG修复Agent观测面(学习回路/准确率/回滚)"])


def _handle(e: Exception):
    logger.error("bugfix_routes_error: %s", e, exc_info=True)
    from fastapi import HTTPException
    detail = str(e)[:200] or e.__class__.__name__
    raise HTTPException(500, detail)


@router.get("/api/bugfix/status")
def get_status():
    """学习回路总览: 规则库 / 向量层 / 规则文件 / 安全隔离 / 准确率 / 最新批次"""
    try:
        return rs.status()
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/accuracy")
def get_accuracy(
    limit_wrong: int = Query(200, ge=1, le=2000, description="错误记忆清单返回条数"),
):
    """进化准确率(铁规则③): 正确率 + 错误记忆清单(可指名道姓查出学错的规则)

    分母只含已裁决条目(correct+incorrect), verdict=unknown 是「尚未裁决」不计入,
    否则准确率会被稀释成无意义的数字。
    """
    try:
        return rs.accuracy(limit_wrong=limit_wrong)
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/rules")
def get_rules(
    status: str = Query("", max_length=32, description="candidate/promoted/pruned/rolled_back, 空=全部"),
    category: str = Query("", max_length=32, description="Security/Performance/Architecture/Business_Logic/Style"),
    limit: int = Query(500, ge=1, le=5000, description="返回条数"),
):
    """规则主档(SQLite), 按 priority DESC, hit_count DESC 排序"""
    try:
        rows = store.list_rules(status=status, category=category, limit=limit)
        return {"success": True, "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/batches")
def get_batches(
    limit: int = Query(50, ge=1, le=1000, description="返回条数(新→旧)"),
):
    """发布批次台账: published / blocked(门禁拒发) / rolled_back(铁规则②)"""
    try:
        rows = store.list_batches(limit=limit)
        return {"success": True, "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/ledger")
def get_ledger(
    event: str = Query("", max_length=32, description="gate/publish/rollback/hit/promote/distill/…, 空=全部"),
    limit: int = Query(200, ge=1, le=5000, description="返回条数"),
):
    """准确率台账原始流水(一切对/错判定的留痕, 铁规则③的证据链)"""
    try:
        rows = store.list_ledger(event=event, limit=limit)
        return {"success": True, "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/arbiter-log")
def get_arbiter_log(
    batch_id: str = Query("", max_length=64, description="按批次过滤, 空=全部"),
    limit: int = Query(200, ge=1, le=5000, description="返回条数"),
):
    """仲裁流水线日志(去重 → 环路 → 冲突 → 剪枝, 每步中文口径)"""
    try:
        rows = store.list_arbiter_log(batch_id=batch_id, limit=limit)
        return {"success": True, "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/files")
def get_files():
    """规则文件三件套落盘现状 + 安全硬规则只读隔离自检(篡改检测)"""
    try:
        return {"success": True, "files": rs.files_status(), "isolation": rs.verify_isolation()}
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/pending")
def get_pending(
    status: str = Query("pending", max_length=32, description="pending/done/invalid/fail, 传 all 看全部"),
    limit: int = Query(50, ge=1, le=1000, description="返回条数"),
):
    """待学习队列(影子学习层任务池): counts 是全量口径, data 按 status 过滤"""
    try:
        rows = store.list_pending(status="" if status == "all" else status, limit=limit)
        return {"success": True, "counts": store.pending_counts(), "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/recall")
def get_recall(
    text: str = Query(..., min_length=1, max_length=4000, description="当前代码片段或问题描述"),
    k: int = Query(5, ge=1, le=50, description="召回条数"),
    category: str = Query("", max_length=32, description="分类过滤, 空=不限"),
    min_score: float = Query(0.0, ge=0.0, le=1.0, description="余弦阈值, 0=用服务层默认"),
):
    """按语义召回历史教训(RAG 口径, 不写入全局规则文件)

    注意降级后端(hash-md5-1024)的固有局限: 英文查询对中文规则文本 token 零重叠,
    召回可能为空 —— 这是 embedding 后端语义能力问题, 不是查询接口故障。
    真实后端状态见 /api/bugfix/embedding。
    """
    try:
        kwargs = {"k": k, "category": category}
        if min_score > 0:
            kwargs["min_score"] = min_score
        rows = mem.recall(text, **kwargs)
        return {"success": True, "data": rows, "count": len(rows),
                "embedding": emb.embedding_status()}
    except Exception as e:
        _handle(e)


@router.get("/api/bugfix/embedding")
def get_embedding():
    """向量后端自检: 真模型(FlagEmbedding) 还是 hash 降级, 维度与模型版本"""
    try:
        return {"success": True, "data": emb.embedding_status()}
    except Exception as e:
        _handle(e)


def register_bugfix_routes(app) -> None:
    # 建表放在装配期而不是每个请求里: 幂等且只做一次, 避免首个 GET 因
    # "no such table" 直接 500。建表失败不阻断 app 启动 —— 观测面挂了不该
    # 连累主服务, 真正的错误会在首次请求时经 _handle 暴露出来。
    try:
        store.init_db()
    except Exception as e:
        logger.error("bugfix_init_db_failed(观测面将在请求期报错): %s", e)
    app.include_router(router)
