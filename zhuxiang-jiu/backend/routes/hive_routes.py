"""第 57 章 表 57-1: 站点侧 Hive 接入路由

端点(5):
    - GET  /api/hive/health          自检(灰度开关 + 出站配置是否就位, 不回显密钥)
    - POST /api/hive/review          发布前整体性审查(HIVE_REVIEW_MODE=off/observe/enforce)
    - POST /api/hive/task            后台任务编排(HIVE_TASK_MODE=off/assist/full)
    - POST /api/hive/summarize       客服与运营摘要(HIVE_SUMMARY_MODE=off/on)
    - POST /api/hive/callback/{kind} 平台→站点回调(kind∈review/task, 双向 HMAC 验签)

三条纪律(对齐 §57 挂载要求):
1. 不改主流程: 本文件只在 main.py 追加一行 register_hive_routes(app);
2. 回调靠 HMAC 不靠 JWT: 回调路径已加入 core/auth_middleware 的
   PUBLIC_POST_PATTERNS(platform 侧不带用户身份, 伪造者无共享密钥即 401);
3. 回调只落状态与摘要, 不回显任何敏感数据; 出站一律走 services.hive_client。
"""

import json
import logging
import os
from collections import OrderedDict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from services import hive_client as hive

logger = logging.getLogger(__name__)

router = APIRouter()

# 回调滚动日志(进程内, 仅用于排障与观测); 权威状态仍以平台 hive_status 为准
CALLBACK_LOG_MAX = 500
_callback_log: "OrderedDict[str, dict]" = OrderedDict()

CALLBACK_KINDS = ("review", "task")


def _ok(data, status: int = 200) -> JSONResponse:
    return JSONResponse({"success": True, "data": data}, status_code=status)


def _err(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"success": False, "error": code, "message": message}, status_code=status
    )


def _fail(exc: hive.HiveError) -> JSONResponse:
    """出站/验签失败 → 统一外形; 4xx 原样透出状态码, 其余按 502 收口。"""
    status = exc.status if 400 <= exc.status < 600 else 502
    return _err(exc.code, exc.message, status)


async def _json(request: Request) -> dict:
    """只接受 JSON 对象; 空体/非对象/非法 JSON 一律 400。"""
    raw = await request.body()
    if not raw:
        raise hive.HiveError("E_STRUCTURE", "请求体不能为空", status=400)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise hive.HiveError("E_STRUCTURE", "请求体不是合法 JSON", status=400) from None
    if not isinstance(data, dict):
        raise hive.HiveError("E_STRUCTURE", "请求体必须是 JSON 对象", status=400)
    return data


def _callback_base(request: Request) -> str:
    """回调基址: 优先 HIVE_SITE_BASE_URL(反代后 scheme 会被改成 http)。"""
    fixed = (os.environ.get("HIVE_SITE_BASE_URL") or "").strip().rstrip("/")
    if fixed:
        return fixed
    return str(request.base_url).rstrip("/")


def _record(kind: str, task_id: str, payload: dict) -> None:
    """滚动记录回调(有界, 超限淘汰最旧)。"""
    _callback_log[f"{kind}:{task_id or '-'}"] = {"kind": kind, "payload": payload}
    while len(_callback_log) > CALLBACK_LOG_MAX:
        _callback_log.popitem(last=False)


# ---------------------------------------------------------------- 自检
@router.get("/api/hive/health", tags=["Hive任务平台接入"])
async def hive_health():
    """自检: 灰度开关 + 配置就位情况; 不收发任何业务数据。"""
    secret = (
        os.environ.get("HIVE_SHARED_SECRET") or os.environ.get("HIVE_SITE_SECRET") or ""
    ).strip()
    return _ok(
        {
            "modes": {
                "review": hive.mode("review"),
                "task": hive.mode("task"),
                "summary": hive.mode("summary"),
            },
            "base_url": hive.base_url(),
            "tenant": hive.tenant(),
            "entry": hive.entry(),
            "secret_configured": bool(secret),
            "callbacks_seen": len(_callback_log),
        }
    )


# ---------------------------------------------------------------- 发布前审查
@router.post("/api/hive/review", tags=["Hive任务平台接入"])
async def hive_review(request: Request):
    """整体性审查(表 57-1 R1)。

    off      → 403(新能力 off 默认, 与 MCP_SERVER_MODE 同口径)
    observe  → 照常调用并把结论记下来, 但**不阻断**(enforced=false)
    enforce  → conclusion=block 时回 409, 由发布链路据此阻断
    """
    mode = hive.mode("review")
    if mode == "off":
        return _err("E_MODE_OFF", "Hive 审查未启用(HIVE_REVIEW_MODE=off)", 403)
    try:
        body = await _json(request)
        result = await hive.review(
            body.get("diff", ""),
            pr_id=str(body.get("pr_id") or ""),
            repo=str(body.get("repo") or ""),
            rules=body.get("rules") or None,
        )
    except hive.HiveError as exc:
        return _fail(exc)

    enforced = mode == "enforce"
    conclusion = str(result.get("conclusion") or "")
    if enforced and conclusion == "block":
        return JSONResponse(
            {
                "success": False,
                "error": "E_REVIEW_BLOCK",
                "message": "整体性审查未通过, 已阻断发布",
                "data": {**result, "mode": mode, "enforced": True},
            },
            status_code=409,
        )
    return _ok({**result, "mode": mode, "enforced": enforced})


# ---------------------------------------------------------------- 后台任务编排
@router.post("/api/hive/task", tags=["Hive任务平台接入"])
async def hive_task(request: Request):
    """任务编排(表 57-1 R2): off 拒绝; assist 只提交不落地; full 允许按回调执行。"""
    mode = hive.mode("task")
    if mode == "off":
        return _err("E_MODE_OFF", "Hive 任务编排未启用(HIVE_TASK_MODE=off)", 403)
    try:
        body = await _json(request)
        callback_url = str(body.get("callback_url") or "").strip()
        if not callback_url:
            callback_url = f"{_callback_base(request)}/api/hive/callback/task"
        result = await hive.task(
            body.get("goal", ""),
            priority=str(body.get("priority") or "normal"),
            callback_url=callback_url,
        )
    except hive.HiveError as exc:
        return _fail(exc)
    return _ok({**result, "mode": mode, "enforced": mode == "full"})


# ---------------------------------------------------------------- 摘要
@router.post("/api/hive/summarize", tags=["Hive任务平台接入"])
async def hive_summarize(request: Request):
    """客服与运营摘要(表 57-1 R3): 同步返回, 不做回调。"""
    if hive.mode("summary") != "on":
        return _err("E_MODE_OFF", "Hive 摘要未启用(HIVE_SUMMARY_MODE=off)", 403)
    try:
        body = await _json(request)
        result = await hive.summarize(
            body.get("text", ""),
            max_tokens=int(body.get("max_tokens") or 800),
            persona=str(body.get("persona") or ""),
        )
    except (hive.HiveError, TypeError, ValueError) as exc:
        if isinstance(exc, hive.HiveError):
            return _fail(exc)
        return _err("E_STRUCTURE", "max_tokens 必须是整数", 400)
    return _ok(result)


# ---------------------------------------------------------------- 平台回调
@router.post("/api/hive/callback/{kind}", tags=["Hive任务平台接入"])
async def hive_callback(kind: str, request: Request):
    """平台 → 站点回调(表 57-2 回调行): HMAC 双向验签, 失败即 401。"""
    if kind not in CALLBACK_KINDS:
        return _err("E_NOT_FOUND", "未知回调类型", 404)
    raw = await request.body()
    try:
        payload = hive.verify_callback_headers(request.headers, raw)
    except hive.HiveError as exc:
        logger.warning("hive 回调验签失败 kind=%s code=%s", kind, exc.code)
        return _fail(exc)
    task_id = str(payload.get("task_id") or payload.get("contract_id") or "")
    _record(kind, task_id, payload)
    logger.info("hive 回调已接收 kind=%s task_id=%s", kind, task_id)
    return _ok({"ack": "ok", "kind": kind, "task_id": task_id})


def register_hive_routes(app):
    """注册 Hive 接入路由到 FastAPI app(§57 挂载要求: 一行追加)。"""
    app.include_router(router)
