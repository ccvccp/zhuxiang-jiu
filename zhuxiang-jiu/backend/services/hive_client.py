"""第 57 章 代码 57-2: 站点后端 ↔ Hive 平台 的签名客户端与回调验签

定位(V9.0 §57 表 57-1 / 57-2):
    站点侧接入只做三件事——加一个路由文件、加一个回调白名单、
    加一个客户端封装。本文件即第三件: 所有出站调用统一走这里,
    业务代码禁止直接拼 httpx。

铁律(对齐项目纪律):
    - 零新依赖: 只用 httpx + 标准库
    - 密钥只存服务端: 读 HIVE_SHARED_SECRET(兼容 HIVE_SITE_SECRET),
      未配置 → 所有出站调用 fail-closed 抛 E_NOT_CONFIGURED
    - 签名统一: sign(body, ts) = HMAC-SHA256(secret, ts + b"." + body),
      与平台 hive/server.py 的 sign_backend() 是同一份算法(代码 57-2)
    - 时间戳 300 秒: 出入双向都校验, 防重放
    - 超时/重试按表 57-2 固定档位(审查 60s/0、任务 30s/2、摘要 20s/1)
    - 不泄露内部: 对外只给 code + 人话, 堆栈与响应体只进日志
"""

import hashlib
import hmac
import json
import logging
import os
import time

logger = logging.getLogger("hive_client")

# 灰度开关取值(表 57-1); 非法取值的处理是 fail-closed 落到 off
MODES_REVIEW = ("off", "observe", "enforce")
MODES_TASK = ("off", "assist", "full")
MODES_SUMMARY = ("off", "on")

# 表 57-2 超时秒数 / 重试次数
TIMEOUTS = {
    "review": (60.0, 0),
    "task": (30.0, 2),
    "summarize": (20.0, 1),
    "arch": (20.0, 1),
}

SKEW_SECONDS = 300
DIFF_MAX_CHARS = 1_000_000

ENV_MODES = {
    "review": ("HIVE_REVIEW_MODE", MODES_REVIEW),
    "task": ("HIVE_TASK_MODE", MODES_TASK),
    "summary": ("HIVE_SUMMARY_MODE", MODES_SUMMARY),
}


class HiveError(Exception):
    """出站失败: code 给机器判, message 给人看(不含密钥与堆栈)。"""

    def __init__(self, code: str, message: str, *, status: int = 0):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.status = int(status or 0)


# ---------------------------------------------------------------- 配置
def base_url() -> str:
    """平台地址: 生产 https://hive.zxjiu.com, 联调可指内网。"""
    return (os.environ.get("HIVE_BASE_URL") or "https://hive.zxjiu.com").rstrip("/")


def shared_secret() -> str:
    """双方共享密钥; 缺失即抛(E_NOT_CONFIGURED), 不降级为无签名。"""
    secret = os.environ.get("HIVE_SHARED_SECRET") or os.environ.get("HIVE_SITE_SECRET") or ""
    if not secret.strip():
        raise HiveError("E_NOT_CONFIGURED", "未配置 HIVE_SHARED_SECRET, 已拒绝出站调用")
    return secret.strip()


def tenant() -> str:
    return (os.environ.get("HIVE_SITE_TENANT") or "zxjiu").strip()


def entry() -> str:
    return (os.environ.get("HIVE_SITE_ENTRY") or "site-backend").strip()


def mode(kind: str) -> str:
    """读灰度开关; 未配置或取值非法一律按 off(新能力 off 默认)。"""
    env_name, allowed = ENV_MODES[kind]
    raw = (os.environ.get(env_name) or "off").strip().lower()
    if raw not in allowed:
        logger.warning("%s=%s 非法, 按 off 处理", env_name, raw)
        return "off"
    return raw


# ---------------------------------------------------------------- 签名
def sign(secret: str, body: bytes, ts: str) -> str:
    """代码 57-2 原式; 与平台侧同一算法, 两侧改动必须同步。"""
    return hmac.new(
        secret.encode("utf-8"), ts.encode("utf-8") + b"." + body, hashlib.sha256
    ).hexdigest()


def idem_key(scope: str, body: bytes) -> str:
    """幂等键 = 业务标识 + 请求体哈希前 16 位(24 小时内同键返回首次结果)。"""
    return f"{scope}:{hashlib.sha256(body).hexdigest()[:16]}"


def verify_callback_headers(headers, body: bytes, *, now: int | None = None) -> dict:
    """平台 → 站点回调双向验签(表 57-2 回调行)。

    headers 支持 dict 或 Starlette Headers(均可用 .get, 大小写不敏感)。
    """
    ts = str((headers.get("x-hive-ts") or headers.get("X-Hive-Ts") or "")).strip()
    sig = str((headers.get("x-hive-sign") or headers.get("X-Hive-Sign") or "")).strip()
    if not ts or not sig:
        raise HiveError("E_SIGNATURE", "回调缺少签名头", status=401)
    try:
        stamp = int(ts)
    except ValueError:
        raise HiveError("E_SIGNATURE", "回调时间戳不是整数", status=401) from None
    current = int(time.time()) if now is None else int(now)
    if abs(current - stamp) > SKEW_SECONDS:
        raise HiveError("E_SIGNATURE", "回调时间戳偏差超过允许范围", status=401)
    expected = sign(shared_secret(), body, ts)
    if not hmac.compare_digest(expected, sig):
        raise HiveError("E_SIGNATURE", "回调签名不匹配", status=401)
    try:
        payload = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HiveError("E_STRUCTURE", "回调体不是合法 JSON", status=400) from None
    if not isinstance(payload, dict):
        raise HiveError("E_STRUCTURE", "回调体必须是 JSON 对象", status=400)
    return payload


# ---------------------------------------------------------------- 出站
async def _request(
    method: str,
    path: str,
    payload: dict | None = None,
    *,
    kind: str,
    idem: str = "",
) -> dict:
    """统一出站: 签名 + 幂等键 + 超时重试; 失败转 HiveError。"""
    timeout, retries = TIMEOUTS[kind]
    body = b"" if payload is None else json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    secret = shared_secret()
    url = f"{base_url()}{path}"

    import httpx  # 延迟导入: 本模块被 import 时不引入网络栈

    last: HiveError | None = None
    for attempt in range(retries + 1):
        ts = str(int(time.time()))
        headers = {
            "X-Hive-Ts": ts,
            "X-Hive-Sign": sign(secret, body, ts),
            "X-Hive-Tenant": tenant(),
            "X-Hive-Entry": entry(),
        }
        if idem:
            headers["X-Idempotency-Key"] = idem
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.request(method, url, content=body, headers=headers)
        except Exception:  # noqa: BLE001 - 网络异常只记日志, 不外泄
            logger.warning("hive 出站网络异常 path=%s attempt=%s", path, attempt)
            last = HiveError("E_UPSTREAM", "平台不可达, 请稍后重试", status=502)
        else:
            if resp.status_code < 400:
                try:
                    data = resp.json()
                except ValueError:
                    raise HiveError("E_UPSTREAM", "平台响应不是 JSON", status=502) from None
                if not isinstance(data, dict):
                    raise HiveError("E_UPSTREAM", "平台响应格式异常", status=502)
                return data
            code = "E_UPSTREAM"
            message = "平台拒绝了本次请求"
            try:
                err = resp.json()
                if isinstance(err, dict):
                    code = str(err.get("error") or code)
                    message = str(err.get("message") or message)
            except ValueError:
                pass
            logger.warning("hive 出站失败 path=%s status=%s code=%s", path, resp.status_code, code)
            last = HiveError(code, message, status=resp.status_code)
            if resp.status_code < 500 and resp.status_code != 429:
                raise last  # 4xx 重试无意义(幂等键已由平台侧兜底)
        if attempt < retries:
            time.sleep(0.3 * (attempt + 1))
    raise last or HiveError("E_UPSTREAM", "平台不可达, 请稍后重试", status=502)


async def review(diff: str, *, pr_id: str, repo: str = "", rules=None) -> dict:
    """发布前整体性审查(表 57-2 R1): 60s / 0 重试 / 幂等键防重。"""
    if not isinstance(diff, str) or not diff.strip():
        raise HiveError("E_STRUCTURE", "diff 不能为空", status=400)
    if len(diff) > DIFF_MAX_CHARS:
        raise HiveError("E_STRUCTURE", f"diff 超过 {DIFF_MAX_CHARS} 字符上限", status=400)
    payload = {"diff": diff, "pr_id": str(pr_id or ""), "repo": str(repo or "")}
    if rules:
        payload["rules"] = list(rules)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return await _request(
        "POST",
        "/v1/entry/backend/review",
        payload,
        kind="review",
        idem=idem_key(str(pr_id or "review"), body),
    )


async def task(goal: str, *, priority: str = "normal", callback_url: str = "") -> dict:
    """后台任务编排(表 57-2 R2): 30s / 2 重试。"""
    if not isinstance(goal, str) or not goal.strip():
        raise HiveError("E_STRUCTURE", "goal 不能为空", status=400)
    if priority not in ("high", "normal", "low"):
        raise HiveError("E_STRUCTURE", "priority 只能是 high/normal/low", status=400)
    payload = {"goal": goal.strip(), "priority": priority, "entry": entry()}
    if callback_url:
        payload["callback_url"] = callback_url
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return await _request(
        "POST",
        "/v1/entry/backend/task",
        payload,
        kind="task",
        idem=idem_key(f"task:{payload['goal'][:64]}", body),
    )


async def summarize(text: str, *, max_tokens: int = 800, persona: str = "") -> dict:
    """客服与运营摘要(表 57-2 R3): 20s / 1 重试。"""
    if not isinstance(text, str) or not text.strip():
        raise HiveError("E_STRUCTURE", "text 不能为空", status=400)
    payload = {"text": text, "max_tokens": int(max_tokens), "persona": str(persona or "")}
    return await _request("POST", "/v1/entry/backend/summarize", payload, kind="summarize")


async def arch_query(question: str, *, path: str = "") -> dict:
    """架构查询(表 57-2 R6): GET, 超时 20s / 1 重试, 空体签名。"""
    if not isinstance(question, str) or not question.strip():
        raise HiveError("E_STRUCTURE", "question 不能为空", status=400)
    query = f"?question={_quote(question)}" + (f"&path={_quote(path)}" if path else "")
    return await _request("GET", f"/v1/arch/query{query}", None, kind="arch")


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(str(value), safe="")
