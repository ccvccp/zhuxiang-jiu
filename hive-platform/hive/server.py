# -*- coding: utf-8 -*-
"""第 56 / 57 章双入口服务层: MCP Server(入口 A) + 站点后端 REST(入口 B)。

入口 A: ``POST /mcp`` —— Streamable HTTP 上的 MCP JSON-RPC, 承载表 63-1 七动词。
       鉴权: ``Authorization: Bearer <HIVE_CN_TOKEN>`` + ``X-Hive-Tenant`` + ``X-Hive-Client``。
入口 B: ``/v1/entry/backend/{review,task,summarize}`` 与 ``GET /v1/arch/query``。
       鉴权: ``X-Hive-Ts`` + ``X-Hive-Sign`` HMAC-SHA256(代码 57-2), 偏差 > 300s 拒绝。

与代码 57-1 的一致与偏离:
- 一致: 鉴权前置、租户由服务端解析后写回响应头、未注册租户 403、配额超限 429;
- 偏离(有意): 中间件**不做限流**。``hive_submit`` 内部已 ``take_qps_slot``,
  中间件再扣一次会让 4 QPS 实际只剩 2。改为各路由显式限流, ``/mcp`` 里除
  ``hive_submit`` 外的工具单独补扣。

纪律: 对外只回错误码 + 人话提示; 堆栈/路径/SQL 只进日志(安全硬规则第 10 条)。
"""
from __future__ import annotations

import functools
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from hive import diffscan, docindex, mcp_tools
from hive.errors import HUMAN_MESSAGE, ContractError, ErrorCode
from hive.mcp_tools import Context
from hive.settings import ConfigError, Settings
from hive.tenants import TenantRegistry, take_qps_slot

logger = logging.getLogger("hive.server")

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "hive-mcp"
SERVER_VERSION = "1.0"

MAX_BODY_BYTES = 4 * 1024 * 1024
IDEM_TTL = 86_400
IDEM_KEY = "hive:idem:{tenant}:{key}"

SUMMARIZE_MIN_TOKENS, SUMMARIZE_MAX_TOKENS = 50, 2_000

# 表 57-2 的优先级 → 预算映射(站点后端不传预算, 由服务端定档)
PRIORITY_BUDGET: dict[str, dict[str, int]] = {
    "high": {"token": 200_000, "calls": 60, "minutes": 90},
    "normal": {"token": 120_000, "calls": 30, "minutes": 45},
    "low": {"token": 60_000, "calls": 15, "minutes": 30},
}

# 错误码 → HTTP 状态; 未列出的按 400(契约问题一律视为请求方错误)
STATUS_BY_CODE: dict[ErrorCode, int] = {
    ErrorCode.E_SIGNATURE: 401,
    ErrorCode.E_UNKNOWN_TENANT: 403,
    ErrorCode.E_DANGER_UNAPPROVED: 403,
    ErrorCode.E_QUOTA_EXCEED: 429,
    ErrorCode.E_RATE_LIMIT: 429,
    ErrorCode.E_STATUS_TRANSITION: 409,
    ErrorCode.E_IDEMPOTENT_REPLAY: 409,
    ErrorCode.E_MISSING_ARTIFACT: 422,
    ErrorCode.E_HASH_MISMATCH: 422,
    ErrorCode.E_BAD_PRODUCER: 422,
    ErrorCode.E_TIME_OUT_OF_WINDOW: 422,
    ErrorCode.E_EVIDENCE_GAP: 422,
    ErrorCode.E_NOT_REPRODUCIBLE: 422,
}

# 表 63-1 七动词的对外描述; inputSchema 只给客户端填参用, 语义层仍由 validator 兜底
_TOOL_DOCS: dict[str, tuple[str, dict[str, Any]]] = {
    "hive_plan": (
        "把一句话意图收敛成可确认的契约草案(含澄清项与当日配额)。",
        {
            "type": "object",
            "properties": {
                "intent": {"type": "string", "description": "一句话目标"},
                "round_no": {"type": "integer", "description": "已澄清轮次"},
                "tenant": {"type": "string"},
                "entry": {"type": "string"},
            },
            "required": ["intent"],
        },
    ),
    "hive_submit": (
        "提交已在对话窗口由人类确认过的契约; human_confirmed 必须为 true。",
        {
            "type": "object",
            "properties": {
                "contract": {"type": "object", "description": "草案或完整契约"},
                "human_confirmed": {"type": "boolean"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["contract", "human_confirmed"],
        },
    ),
    "hive_status": (
        "查询任务状态 / 用量 / 闸门 / 是否需人类动作。",
        {
            "type": "object",
            "properties": {"contract_id": {"type": "string"}, "task_id": {"type": "string"}},
            "required": ["contract_id"],
        },
    ),
    "hive_evidence": (
        "拉取证据包(产物 / 测试 / 审查 / 指标 / trace, 均含哈希)。",
        {
            "type": "object",
            "properties": {"contract_id": {"type": "string"}, "task_id": {"type": "string"}},
            "required": ["contract_id"],
        },
    ),
    "hive_verdict": (
        "回写验收结论; 平台按证据现算, 客户端自报 verdict 只作对照。",
        {
            "type": "object",
            "properties": {
                "contract_id": {"type": "string"},
                "verdict": {"type": "string"},
                "reasons": {"type": "string"},
                "evidence_refs": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["contract_id", "verdict"],
        },
    ),
    "hive_amend": (
        "按补丁修订已提交契约(需 human_confirmed); 预算只可下调。",
        {
            "type": "object",
            "properties": {
                "contract_id": {"type": "string"},
                "patch": {"type": "object"},
                "human_confirmed": {"type": "boolean"},
            },
            "required": ["contract_id", "patch", "human_confirmed"],
        },
    ),
    "hive_escalate": (
        "升级人工仲裁(执行方争议 / 证据不足)。",
        {
            "type": "object",
            "properties": {
                "contract_id": {"type": "string"},
                "reason": {"type": "string"},
                "kind": {"type": "string"},
                "rule_id": {"type": "string"},
                "compensation": {"type": "string"},
            },
            "required": ["contract_id", "reason"],
        },
    ),
}

INSTRUCTIONS = (
    "Hive 任务平台: 异步提交 + 轮询为主、通知为辅。"
    "hive_plan 收敛意图 → 对话窗口人类确认 → hive_submit(human_confirmed=true) 拿到 contract_id;"
    "每 5—15 秒 hive_status 轮询, 断线退避至 60 秒; needs_human 时交回对话窗口;"
    "终端态为 done / failed / closed。危险动作(删除/发布/合并/付款/授权)需契约 approvals 显式审批。"
)


# ---------------------------------------------------------------- 鉴权(表 56-1 / 代码 57-2)
@dataclass(frozen=True)
class EntryAuth:
    """双入口凭据; 空串表示该入口未配置, 一律拒绝(fail-closed)。"""

    cn_token: str = ""
    site_secret: str = ""
    skew_seconds: int = 300
    cn_tenant: str = "zxjiu"
    cn_entry: str = "trae-cn"
    site_tenant: str = "zxjiu"
    site_entry: str = "site-backend"
    cn_clients: tuple[str, ...] = ("trae-cn",)

    @classmethod
    def from_env(cls, settings: Settings | None = None) -> EntryAuth:
        """读环境变量; 缺失不抛异常, 只让对应入口全部 401(健康检查仍可用)。"""
        st = settings or Settings.from_env()
        try:
            cn = st.cn_token()
        except ConfigError:
            cn = ""
            logger.warning("未配置 %s, 入口 A 将全部拒绝", "HIVE_CN_TOKEN")
        try:
            secret = st.site_secret()
        except ConfigError:
            secret = ""
            logger.warning("未配置 %s, 入口 B 将全部拒绝", "HIVE_SITE_SECRET")
        return cls(cn_token=cn, site_secret=secret)

    def check_bearer(self, headers: Mapping[str, str]) -> tuple[bool, str]:
        """入口 A: 返回 (是否通过, 失败原因)。租户只能等于白名单值。"""
        if not self.cn_token:
            return False, "入口 A 未配置令牌"
        raw = (headers.get("authorization") or "").strip()
        if not raw.lower().startswith("bearer "):
            return False, "缺少 Bearer 令牌"
        presented = raw[7:].strip()
        if not hmac.compare_digest(presented, self.cn_token):
            return False, "令牌不匹配"
        tenant = (headers.get("x-hive-tenant") or self.cn_tenant).strip()
        if tenant != self.cn_tenant:
            return False, "租户不在入口 A 白名单"
        client = (headers.get("x-hive-client") or "").strip()
        if client and client not in self.cn_clients:
            return False, "客户端不在白名单"
        return True, ""

    def check_hmac(self, headers: Mapping[str, str], body: bytes, *, now_ts: int) -> tuple[bool, str]:
        """入口 B: HMAC-SHA256(ts + b'.' + body), 时间戳偏差 > skew 即拒。"""
        if not self.site_secret:
            return False, "入口 B 未配置共享密钥"
        ts = (headers.get("x-hive-ts") or "").strip()
        sig = (headers.get("x-hive-sign") or "").strip()
        if not ts or not sig:
            return False, "缺少签名头"
        try:
            stamp = int(ts)
        except ValueError:
            return False, "时间戳不是整数"
        if abs(int(now_ts) - stamp) > self.skew_seconds:
            return False, "时间戳偏差超过允许范围"
        expected = hmac.new(
            self.site_secret.encode("utf-8"), ts.encode("utf-8") + b"." + body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return False, "签名不匹配"
        return True, ""


def sign_backend(secret: str, body: bytes, ts: str) -> str:
    """代码 57-2 的签名实现, 供站点侧与用例共用同一份算法。"""
    return hmac.new(secret.encode("utf-8"), ts.encode("utf-8") + b"." + body, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- 纯 ASGI 中间件
def _headers(raw: Any) -> dict[str, str]:
    """ASGI headers(字节对列表) → 小写键 dict; 重复键按逗号拼接。"""
    out: dict[str, str] = {}
    for pair in raw or []:
        try:
            key = pair[0].decode("latin-1").lower()
            value = pair[1].decode("latin-1")
        except Exception:
            continue
        out[key] = f"{out[key]},{value}" if key in out else value
    return out


async def _drain(receive: Callable) -> tuple[bytes, Callable]:
    """把请求体一次性读完, 返回 (原文, 可重放的 receive)。HMAC 必须验原文。"""
    body = b""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        body += message.get("body", b"")
        if len(body) > MAX_BODY_BYTES:
            break
        if not message.get("more_body"):
            break
    replayed = False

    async def replay() -> dict[str, Any]:
        nonlocal replayed
        if replayed:
            return {"type": "http.disconnect"}
        replayed = True
        return {"type": "http.request", "body": body, "more_body": False}

    return body, replay


def _stamp_tenant(send: Callable, tenant: str) -> Callable:
    """把服务端解析出的租户写回响应头, 客户端无法伪造。"""

    async def wrapper(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            kept = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-hive-tenant"]
            kept.append((b"x-hive-tenant", tenant.encode("latin-1")))
            message = dict(message)
            message["headers"] = kept
        await send(message)

    return wrapper


async def _reject(send: Callable, status: int, code: ErrorCode, reason: str) -> None:
    """鉴权失败统一出口: 细节只进日志, 对外只给人话提示。"""
    logger.warning("入口鉴权失败: %s", reason)
    payload = json.dumps(
        {"error": code.value, "message": HUMAN_MESSAGE.get(code, "鉴权失败"), "field": "auth"},
        ensure_ascii=False,
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("latin-1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


class EntryGate:
    """纯 ASGI 鉴权闸门(代码 57-1): 只解析租户与入口, 不做限流。"""

    def __init__(self, app: Callable, auth: EntryAuth, clock: Callable[[], datetime]) -> None:
        self.app = app
        self.auth = auth
        self.clock = clock

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "") or ""
        if path == "/health" or path.startswith("/health/"):
            await self.app(scope, receive, send)
            return

        headers = _headers(scope.get("headers"))

        if path == "/mcp" or path.startswith("/mcp/"):
            ok, reason = self.auth.check_bearer(headers)
            if not ok:
                await _reject(send, 401, ErrorCode.E_SIGNATURE, reason)
                return
            inner = dict(scope)
            inner["hive.tenant"] = self.auth.cn_tenant
            inner["hive.entry"] = self.auth.cn_entry
            await self.app(inner, receive, _stamp_tenant(send, self.auth.cn_tenant))
            return

        if path.startswith("/v1/entry/backend") or path.startswith("/v1/arch"):
            body, replay = await _drain(receive)
            now_ts = int(self.clock().timestamp())
            ok, reason = self.auth.check_hmac(headers, body, now_ts=now_ts)
            if not ok:
                await _reject(send, 401, ErrorCode.E_SIGNATURE, reason)
                return
            inner = dict(scope)
            inner["hive.tenant"] = self.auth.site_tenant
            inner["hive.entry"] = self.auth.site_entry
            await self.app(inner, replay, _stamp_tenant(send, self.auth.site_tenant))
            return

        await self.app(scope, receive, send)


# ---------------------------------------------------------------- 依赖装配
class _RepoProxy:
    """psycopg 连接不可跨线程复用: 每次方法调用开一条新连接, 退出即提交。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("__"):
            raise AttributeError(name)

        def call(*args: Any, **kwargs: Any) -> Any:
            import psycopg  # 延迟 import: 测试环境不装 psycopg 也能跑
            from psycopg.rows import dict_row

            from hive.repository import Repository

            with psycopg.connect(self._settings.require_pg(), row_factory=dict_row) as conn:
                return getattr(Repository(conn), name)(*args, **kwargs)

        return call


def _default_context(st: Settings, *, clock: Callable[[], datetime]) -> Context:
    """生产装配: Redis + PG 代理 + 本地证据库; 任一不可用则对应能力 fail-closed。"""
    redis_client: Any = None
    try:
        import redis as redis_lib

        redis_client = redis_lib.Redis.from_url(st.redis_url, decode_responses=True)
    except Exception:
        logger.warning("Redis 初始化失败, 入口将全部 fail-closed")

    store: Any = None
    if st.artifact_root:
        try:
            from hive.artifacts import LocalArtifactStore

            store = LocalArtifactStore(st.require_artifact_root())
        except Exception:
            logger.warning("证据目录不可用, store 置空")

    secret: str | None = None
    try:
        secret = st.secret()
    except ConfigError:
        logger.warning("未配置契约签名密钥, hive_submit 将失败")

    return Context(
        registry=TenantRegistry(),
        repo=_RepoProxy(st),
        redis=redis_client,
        store=store,
        secret=secret,
        clock=clock,
    )


# ---------------------------------------------------------------- 小工具
async def _body(request: Request) -> dict[str, Any]:
    """请求体必须是 JSON 对象; 其余形态一律 E_STRUCTURE。"""
    try:
        payload = await request.json()
    except Exception:
        raise ContractError(ErrorCode.E_STRUCTURE, "请求体不是合法 JSON", field="body") from None
    if not isinstance(payload, dict):
        raise ContractError(ErrorCode.E_STRUCTURE, "请求体必须是 JSON 对象", field="body")
    return payload


def _bad(message: str, field: str) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={"error": ErrorCode.E_STRUCTURE.value, "message": message, "field": field},
    )


async def _rate(ctx: Context, tenant: str, entry: str, now: datetime) -> None:
    """显式限流(见模块 docstring: 中间件不扣, 由各路由扣)。"""
    if ctx.redis is None:
        raise ContractError(ErrorCode.E_RATE_LIMIT, "入口未接 Redis, 无法限流, 拒绝受理", field="redis")
    await run_in_threadpool(functools.partial(take_qps_slot, ctx.redis, tenant, entry, now=now))


def _idem_get(redis_client: Any, key: str) -> dict | None:
    if redis_client is None:
        return None
    try:
        raw = redis_client.get(key)
    except Exception:
        logger.warning("幂等键读取失败, 按首次请求处理")
        return None
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _idem_put(redis_client: Any, key: str, value: Mapping[str, Any]) -> None:
    if redis_client is None:
        return
    try:
        redis_client.set(key, json.dumps(value, ensure_ascii=False, default=str), ex=IDEM_TTL)
    except Exception:
        logger.warning("幂等键写入失败, 下次同键将重新计算")


# 172.16.0.0/12 覆盖 172.16..172.31: 必须逐段列全, 用 "172.2" 这种前缀会误伤公网 172.2xx
_PRIVATE_PREFIXES: tuple[str, ...] = (
    "127.",
    "10.",
    "192.168.",
    "169.254.",
    "0.",
    *(f"172.{n}." for n in range(16, 32)),
)


def _check_callback_url(url: str, *, allow_http: bool) -> str:
    """回调地址防 SSRF: 只允许公网 https(dev 可放宽 http)。"""
    text = (url or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    schemes = {"https", "http"} if allow_http else {"https"}
    if parsed.scheme.lower() not in schemes:
        raise ContractError(ErrorCode.E_STRUCTURE, "回调地址必须为 https", field="callback_url")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ContractError(ErrorCode.E_STRUCTURE, "回调地址缺少主机名", field="callback_url")
    if host in {"localhost", "::1", "[::1]"} or host.startswith(_PRIVATE_PREFIXES):
        raise ContractError(ErrorCode.E_STRUCTURE, "回调地址不得指向内网或回环", field="callback_url")
    return text


def _make_callback(url: str, timeout_s: int, secret: str = "") -> Callable[[dict], None] | None:
    """构造异步回调闭包; 失败只记日志, 绝不反向阻塞主流程。

    57章 P1206「回调同样双向验签」: 配置了密钥则按代码 57-2 同款算法
    对 (ts + "." + body) 做 HMAC-SHA256, 站点侧用 X-Hive-Ts /
    X-Hive-Sign 复算, 防止伪造回调改写任务状态。
    """
    if not url:
        return None

    def _cb(payload: dict) -> None:
        try:
            import httpx

            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if secret:
                ts = str(int(time.time()))
                headers["X-Hive-Ts"] = ts
                headers["X-Hive-Sign"] = sign_backend(secret, body, ts)
            httpx.post(url, content=body, headers=headers, timeout=timeout_s)
        except Exception:
            logger.warning("任务回调失败, 已忽略")

    return _cb


def _estimate_tokens(text: str) -> int:
    """中文场景粗估: 2 字符 ≈ 1 Token, 至少 1。"""
    return max(1, len(text) // 2)


_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;\n])")


def _summarize(text: str, *, max_tokens: int) -> str:
    """确定性抽取式摘要: 打分选句 + 保持原文顺序, 不调模型。"""
    sentences = [item.strip() for item in _SENTENCE_RE.split(text) if item.strip()]
    if not sentences:
        return ""
    scored: list[tuple[float, int, str]] = []
    for index, sentence in enumerate(sentences):
        score = 0.0
        if 20 <= len(sentence) <= 160:
            score += 2.0
        if re.search(r"\d", sentence):
            score += 1.0
        if index < 3:
            score += 1.0
        scored.append((score, index, sentence))
    chosen: list[tuple[int, str]] = []
    used = 0
    for _, index, sentence in sorted(scored, key=lambda item: (-item[0], item[1])):
        cost = _estimate_tokens(sentence)
        if used + cost > max_tokens and chosen:
            continue
        chosen.append((index, sentence))
        used += cost
        if used >= max_tokens:
            break
    chosen.sort(key=lambda item: item[0])
    return "".join(sentence for _, sentence in chosen).strip()


def _backend_draft(goal: str, priority: str) -> dict[str, Any]:
    """站点后端任务 → 最小可行契约草案(单必须项 + 单交付物)。"""
    deliverable = "report:task-result.md"
    return {
        "goal": goal,
        "deliverables": [deliverable],
        "rubric": [
            {
                "id": "R1",
                "requirement": goal[:200] or "任务目标达成且可复现验收",
                "gate": "must",
                "judge": "review",
                "threshold": "all",
                "evidence": ["human_note"],
                "deliverable": deliverable,
            }
        ],
        "constraints": [],
        "budget": dict(PRIORITY_BUDGET[priority]),
        "max_rounds": 1,
        "approvals": [],
    }


# ---------------------------------------------------------------- JSON-RPC
def _rpc_error(rid: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})


def _rpc_result(rid: Any, result: Mapping[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": dict(result)})


def _tool_text(out: Mapping[str, Any]) -> list[dict[str, str]]:
    return [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}]


def _call_tool_payload(out: Mapping[str, Any]) -> dict[str, Any]:
    """表 63-1 的统一外形: content 给人读, structuredContent 给机读。"""
    return {
        "content": _tool_text(out),
        "structuredContent": dict(out),
        "isError": not bool(out.get("ok")),
    }


# ---------------------------------------------------------------- 应用装配
def create_app(
    settings: Settings | None = None,
    *,
    ctx: Context | None = None,
    auth: EntryAuth | None = None,
    docs: docindex.ArchIndex | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """装配 FastAPI 应用。不建模块级 app: import 期不读环境变量。"""
    st = settings or Settings.from_env()
    _clock = clock or (lambda: datetime.now(timezone.utc))
    _auth = auth or EntryAuth.from_env(st)

    app = FastAPI(
        title="hive-mcp",
        version=SERVER_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = st
    app.state.auth = _auth
    app.state.clock = _clock
    app.state.ctx = ctx or _default_context(st, clock=_clock)
    app.state.docs = docs

    app.add_middleware(EntryGate, auth=_auth, clock=_clock)

    # ------------------------------------------------------------ 观测面
    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "tools": len(mcp_tools.TOOL_NAMES), **st.public_dict()}

    # ------------------------------------------------------------ 入口 A: MCP
    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        try:
            payload = await request.json()
        except Exception:
            return _rpc_error(None, -32700, "请求体不是合法 JSON")
        if not isinstance(payload, dict):
            return _rpc_error(None, -32600, "JSON-RPC 请求必须是对象")

        method = str(payload.get("method") or "")
        rid = payload.get("id")
        # 无 id 即通知(如 notifications/initialized): HTTP 层只回 202
        if "id" not in payload:
            return Response(status_code=202)

        if method == "initialize":
            return _rpc_result(
                rid,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": INSTRUCTIONS,
                },
            )
        if method == "ping":
            return _rpc_result(rid, {})
        if method == "tools/list":
            tools = [
                {
                    "name": name,
                    "description": _TOOL_DOCS.get(name, ("", {}))[0],
                    "inputSchema": _TOOL_DOCS.get(name, ("", {"type": "object", "properties": {}}))[1],
                }
                for name in mcp_tools.TOOL_NAMES
            ]
            return _rpc_result(rid, {"tools": tools})
        if method != "tools/call":
            return _rpc_error(rid, -32601, f"未知方法: {method}")

        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return _rpc_error(rid, -32602, "params 必须是对象")
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}

        tenant = str(request.scope.get("hive.tenant") or _auth.cn_tenant)
        entry = str(request.scope.get("hive.entry") or _auth.cn_entry)
        call_ctx: Context = request.app.state.ctx
        call_args = dict(args)
        # 租户/入口只认服务端写入的 scope, 客户端传的一律覆盖(表 56-1 不可伪造)
        call_args["tenant"] = tenant
        call_args["entry"] = entry

        # hive_submit 内部已扣 QPS; 其余工具在此补扣, 避免一次请求两次计数
        if name != "hive_submit" and name in mcp_tools.TOOLS:
            try:
                await _rate(call_ctx, tenant, entry, _clock())
            except ContractError as exc:
                return _rpc_result(rid, _call_tool_payload(exc.to_dict() | {"ok": False}))

        out = await run_in_threadpool(mcp_tools.dispatch_tool, call_ctx, name, call_args)
        return _rpc_result(rid, _call_tool_payload(out))

    # ------------------------------------------------------------ 入口 B: review
    @app.post("/v1/entry/backend/review")
    async def review(request: Request) -> Response:
        body = await _body(request)
        diff = body.get("diff")
        if not isinstance(diff, str):
            return _bad("diff 必须是字符串", "diff")
        try:
            rules = diffscan.select_rules(body.get("rules"))
        except ValueError as exc:
            return _bad(str(exc), "rules")

        call_ctx: Context = request.app.state.ctx
        tenant = str(request.scope.get("hive.tenant") or _auth.site_tenant)
        entry = str(request.scope.get("hive.entry") or _auth.site_entry)

        key = (request.headers.get("x-idempotency-key") or "").strip()
        slot = IDEM_KEY.format(tenant=tenant, key=key) if key else ""
        if slot:
            cached = _idem_get(call_ctx.redis, slot)
            if cached is not None:
                return JSONResponse(cached, headers={"X-Hive-Replay": "1"})

        await _rate(call_ctx, tenant, entry, _clock())
        outcome = await run_in_threadpool(diffscan.scan, diff, [rule.code for rule in rules])
        result: dict[str, Any] = {
            "repo": str(body.get("repo") or ""),
            "pr_id": str(body.get("pr_id") or ""),
            **outcome,
        }
        if slot:
            _idem_put(call_ctx.redis, slot, result)
        return JSONResponse(result)

    # ------------------------------------------------------------ 入口 B: task
    @app.post("/v1/entry/backend/task")
    async def task(request: Request) -> Response:
        body = await _body(request)
        goal = body.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            return _bad("goal 必填且必须为字符串", "goal")
        priority = str(body.get("priority") or "normal").strip().lower()
        if priority not in PRIORITY_BUDGET:
            return _bad("priority 只能是 high / normal / low", "priority")
        callback_url = _check_callback_url(
            str(body.get("callback_url") or ""), allow_http=not st.is_prod
        )

        call_ctx: Context = request.app.state.ctx
        tenant = _auth.site_tenant
        entry = _auth.site_entry
        if callback_url:
            call_ctx = replace(
                call_ctx, callback=_make_callback(callback_url, st.callback_timeout_s, _auth.site_secret)
            )

        params = {
            "contract": _backend_draft(goal.strip(), priority),
            "human_confirmed": True,
            "tenant": tenant,
            "entry": entry,
            "idempotency_key": (request.headers.get("x-idempotency-key") or "").strip(),
        }
        out = await run_in_threadpool(mcp_tools.hive_submit, call_ctx, params)
        if not out.get("ok"):
            code = str(out.get("error") or "")
            status = STATUS_BY_CODE.get(ErrorCode(code), 400) if code in ErrorCode._value2member_map_ else 400
            return JSONResponse(
                status_code=status,
                content={"error": code, "message": out.get("message"), "field": out.get("field")},
            )
        data = out.get("data") or {}
        # 受理即回调一次(表 57-2 /api/hive/callback/task: task_id + status);
        # 后续状态变更由 hive_verdict 的 ctx.callback 承担。
        if call_ctx.callback is not None:
            await run_in_threadpool(
                call_ctx.callback,
                {"task_id": data.get("task_id"), "status": "accepted", "output_ref": ""},
            )
        return JSONResponse(
            status_code=202,
            content={
                "task_id": data.get("task_id"),
                "contract_id": data.get("contract_id"),
                "accepted_at": _clock().isoformat(),
                "callback_url": callback_url,
            },
        )

    # ------------------------------------------------------------ 入口 B: summarize
    @app.post("/v1/entry/backend/summarize")
    async def summarize(request: Request) -> Response:
        body = await _body(request)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return _bad("text 必填且必须为字符串", "text")
        raw_max = body.get("max_tokens", 300)
        try:
            max_tokens = int(raw_max)
        except (TypeError, ValueError):
            return _bad("max_tokens 必须是整数", "max_tokens")
        if not (SUMMARIZE_MIN_TOKENS <= max_tokens <= SUMMARIZE_MAX_TOKENS):
            return _bad(
                f"max_tokens 需在 {SUMMARIZE_MIN_TOKENS}..{SUMMARIZE_MAX_TOKENS} 之间", "max_tokens"
            )

        summary = _summarize(text, max_tokens=max_tokens)
        tokens_used = _estimate_tokens(text) + _estimate_tokens(summary)

        call_ctx: Context = request.app.state.ctx
        tenant = str(request.scope.get("hive.tenant") or _auth.site_tenant)
        entry = str(request.scope.get("hive.entry") or _auth.site_entry)
        if call_ctx.redis is None:
            raise ContractError(ErrorCode.E_RATE_LIMIT, "入口未接 Redis, 无法计费, 拒绝受理", field="redis")
        from hive.tenants import admit

        quota = await run_in_threadpool(
            functools.partial(
                admit, call_ctx.redis, tenant, entry, tokens=tokens_used, now=_clock()
            )
        )
        return JSONResponse(
            {
                "summary": summary,
                "tokens_used": tokens_used,
                "persona": str(body.get("persona") or ""),
                "quota": quota,
            }
        )

    # ------------------------------------------------------------ 第 57 章: 架构问答
    @app.get("/v1/arch/query")
    async def arch(request: Request) -> Response:
        question = (request.query_params.get("question") or "").strip()
        if not question:
            return _bad("question 必填", "question")
        path = (request.query_params.get("path") or "").strip() or None

        call_ctx: Context = request.app.state.ctx
        tenant = str(request.scope.get("hive.tenant") or _auth.site_tenant)
        entry = str(request.scope.get("hive.entry") or _auth.site_entry)
        await _rate(call_ctx, tenant, entry, _clock())

        index: docindex.ArchIndex | None = request.app.state.docs
        if index is None:
            try:
                index = docindex.ArchIndex(st.require_docs_root())
            except (ConfigError, ValueError):
                logger.warning("架构问答语料未配置或不可用")
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "E_NOT_CONFIGURED",
                        "message": "架构问答语料未配置, 请设置 HIVE_DOCS_ROOT",
                        "field": "docs_root",
                    },
                )
            request.app.state.docs = index

        try:
            result = await run_in_threadpool(
                functools.partial(index.query, question, path=path, limit=3)
            )
        except ValueError as exc:
            return _bad(str(exc), "question")
        return JSONResponse(result)

    # ------------------------------------------------------------ 错误出口
    @app.exception_handler(ContractError)
    async def _on_contract_error(request: Request, exc: ContractError) -> JSONResponse:
        return JSONResponse(
            status_code=STATUS_BY_CODE.get(exc.code, 400), content=exc.to_dict()
        )

    @app.exception_handler(Exception)
    async def _on_unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未捕获异常: %s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={"error": "E_INTERNAL", "message": "服务内部错误", "field": None},
        )

    return app


def main() -> None:
    """本地直跑: ``python -m hive.server``; 生产用 ``uvicorn hive.server:create_app --factory``。"""
    import uvicorn

    st = Settings.from_env()
    logging.basicConfig(level=getattr(logging, st.log_level, logging.INFO))
    uvicorn.run(create_app(st), host=st.mcp_host, port=st.mcp_port)


if __name__ == "__main__":
    main()
