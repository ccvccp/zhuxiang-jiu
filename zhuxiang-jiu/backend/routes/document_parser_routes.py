"""多模态文档解析 · 观测面(全 GET, 无写端点)

对齐 routes/bugfix_routes.py 的观测面范式: GET 公开、只读聚合、模块级 _handle
统一 500、末尾 register_document_parser_routes(app) 供 main.py 装配。

为什么刻意不做 POST /parse
------------------------------------------------------------------
    解析一份 200 页扫描件要跑 OCR, 实测单页 ~0.6s(winsdk) 到数秒(tesseract),
    整份可达分钟级。把它做成匿名可达的 HTTP 端点等于送出一个免费的 CPU/IO
    放大器 —— 任何人循环 POST 就能把线程池打满, 拖垮同一个 app 上的主服务。
    解析只由两条受控路径触发:
        ① omni_gateway Stage-2 适配层(进程内直调 parse_document);
        ② Ensemble 端到端示例脚本(本机执行, 不进 HTTP 面)。
    这里只暴露「解析完留下了什么」的观测口径, 不暴露「去解析」的决策口径。

为什么端点是同步 def 而不是 async def
------------------------------------------------------------------
    document_store_service 是同步实现(sqlite3 短连接), 没有可 await 的 IO。
    写成 async def 会把阻塞调用直接压在事件循环上; 同步 def 由 FastAPI 自动
    丢进线程池执行, 这才是正确姿势。也正因如此, 服务层每次新开短连接
    (sqlite3 默认 check_same_thread=True, 跨 worker 复用连接会直接抛错)。

安全硬规则强制项②: 本模块 9 个端点**全为 GET**, 由
    test_document_parser_p1.py::test_routes_expose_no_write_endpoints 钉死,
    不得新增写端点。
"""
import logging

from fastapi import APIRouter, HTTPException, Path, Query

import services.document_parser_service as dps
import services.document_store_service as store

logger = logging.getLogger(__name__)
router = APIRouter(tags=["文档解析观测面(能力探测/解析台账/知识镜像/落库降级)"])

# 五级降级枚举与事件枚举在响应里原样透出, 此处只做入参白名单校验,
# 拒绝任意字符串直接进 SQL 拼接路径(服务层已是占位符绑定, 这里是第二道闸)。
_DOC_PARSE_VALUES = ("TEXT_LAYER", "OCR_APPLIED", "FAILED_NO_TEXT",
                     "OCR_UNAVAILABLE", "PARSE_ERROR")
_EVENT_VALUES = ("parse", "mirror", "pg_write", "pg_skip", "error")


def _handle(e: Exception):
    logger.error("docparse_routes_error: %s", e, exc_info=True)
    raise HTTPException(500, str(e)[:200] or e.__class__.__name__)


def _check_enum(value: str, allowed: tuple[str, ...], field: str) -> None:
    if value and value not in allowed:
        raise HTTPException(400, f"{field}_invalid: {'/'.join(allowed)}")


@router.get("/api/docparse/capability")
def get_capability():
    """解析后端真实能力: 文字层/表格/渲染/OCR 引擎 + 降级项

    fail-closed 口径: 缺 pdfplumber 就报 degraded=["no_table_backend"],
    缺 OCR 引擎就报 ocr_ready=false —— 绝不谎报可用(安全硬规则强制项③)。
    """
    try:
        return dps.capability()
    except Exception as e:
        _handle(e)


@router.get("/api/docparse/status")
def get_status():
    """一页看全: 解析能力 + 落库现状 + PG 写路径可用性(排障首站)"""
    try:
        cap = dps.capability()
        st = store.status()
        return {
            "success": True,
            "checked_at": st.get("checked_at", ""),
            "parser": {k: cap.get(k) for k in (
                "text_backend", "text_backend_version", "table_backend",
                "render_backend", "ocr_engines", "ocr_ready", "tesseract_cmd",
                "winocr_lang", "degraded", "defaults")},
            "store": st,
            "pg": store.pg_capability(),
        }
    except Exception as e:
        _handle(e)


@router.get("/api/docparse/pg")
def get_pg():
    """PG 写路径能力自检: 驱动是否可用 / DSN 是否配置 / 状态机落点

    state=disabled 是常态(未配 DSN)而不是故障; unavailable 才是配了连不上。
    """
    try:
        return {"success": True, "data": store.pg_capability()}
    except Exception as e:
        _handle(e)


@router.get("/api/docparse/stats")
def get_stats():
    """解析质量聚合: 五级降级分布 / OCR 引擎分布 / 表格产出 / 失败清单

    「文档解析到底靠不靠谱」的唯一 SQL 口径 —— doc_parse 分布能直接看出
    多少文档走了 OCR、多少彻底失败(FAILED_NO_TEXT/OCR_UNAVAILABLE/PARSE_ERROR)。
    """
    try:
        return {"success": True, "data": store.parse_stats()}
    except Exception as e:
        _handle(e)


@router.get("/api/docparse/parses")
def get_parses(
    doc_parse: str = Query("", max_length=32, description="五级降级枚举过滤, 空=全部"),
    success: int | None = Query(None, ge=0, le=1, description="1=成功 0=失败, 空=全部"),
    tenant_id: str = Query("", max_length=64, description="租户过滤, 空=全部"),
    limit: int = Query(50, ge=1, le=1000, description="返回条数(新→旧)"),
    with_meta: bool = Query(False, description="是否带 meta_json 全量(响应会显著变大)"),
):
    """解析台账清单: 每次 parse 的 parse_id/降级档位/OCR 引擎/块数/落库行数"""
    _check_enum(doc_parse, _DOC_PARSE_VALUES, "doc_parse")
    try:
        rows = store.list_parses(doc_parse=doc_parse, success=success,
                                 tenant_id=tenant_id, limit=limit, with_meta=with_meta)
        return {"success": True, "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


@router.get("/api/docparse/parses/{parse_id}")
def get_parse_detail(
    parse_id: str = Path(..., min_length=1, max_length=64, description="解析批次 ID"),
):
    """单次解析全貌: meta 24 键原样 + 该批次落进知识镜像的行(块级溯源 G3)"""
    try:
        row = store.get_parse(parse_id)
    except Exception as e:
        _handle(e)
    if row is None:
        raise HTTPException(404, "parse_not_found")
    return {"success": True, "data": row}


@router.get("/api/docparse/knowledge")
def get_knowledge(
    tenant_id: str = Query("", max_length=64, description="租户过滤, 空=全部"),
    source_type: str = Query("", max_length=32, description="document/document_ocr/document_table"),
    source_id: str = Query("", max_length=128, description="源文档业务 ID"),
    parse_id: str = Query("", max_length=64, description="按解析批次过滤"),
    min_page: int | None = Query(None, ge=1, description="起始页(含)"),
    limit: int = Query(100, ge=1, le=2000, description="返回条数"),
    offset: int = Query(0, ge=0, le=100000, description="翻页偏移"),
    with_content: bool = Query(True, description="false=截断正文, 避免整页文本灌爆响应"),
):
    """知识镜像行(omni.omni_knowledge 的本地 sqlite 镜像)"""
    try:
        rows = store.list_knowledge(tenant_id=tenant_id, source_type=source_type,
                                    source_id=source_id, parse_id=parse_id,
                                    min_page=min_page, limit=limit, offset=offset,
                                    with_content=with_content)
        return {"success": True, "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


@router.get("/api/docparse/knowledge/counts")
def get_knowledge_counts(
    tenant_id: str = Query("", max_length=64, description="租户过滤, 空=全部"),
):
    """知识镜像聚合: source_type/modality 分布 + PG 同步态 + 页分布"""
    try:
        return {"success": True, "data": store.knowledge_counts(tenant_id=tenant_id)}
    except Exception as e:
        _handle(e)


@router.get("/api/docparse/ledger")
def get_ledger(
    event: str = Query("", max_length=32, description="parse/mirror/pg_write/pg_skip/error, 空=全部"),
    parse_id: str = Query("", max_length=64, description="按解析批次过滤"),
    limit: int = Query(200, ge=1, le=5000, description="返回条数"),
):
    """落库流水: 一切降级都在此留痕(红线②不允许静默失败的存储侧证据链)"""
    _check_enum(event, _EVENT_VALUES, "event")
    try:
        rows = store.list_ledger(event=event, parse_id=parse_id, limit=limit)
        return {"success": True, "data": rows, "count": len(rows)}
    except Exception as e:
        _handle(e)


def register_document_parser_routes(app) -> None:
    # 建表放在装配期而不是每个请求里: 幂等且只做一次, 避免首个 GET 因
    # "no such table" 直接 500。建表失败不阻断 app 启动 —— 观测面挂了不该
    # 连累主服务, 真正的错误会在首次请求时经 _handle 暴露出来。
    try:
        store.init_db()
    except Exception as e:
        logger.error("docparse_init_db_failed(观测面将在请求期报错): %s", e)
    app.include_router(router)
