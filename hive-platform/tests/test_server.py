# -*- coding: utf-8 -*-
"""第 56 / 57 章: 双入口服务层(server.py)用例。

覆盖范围:
- 健康检查放行; 入口 A Bearer(缺失/错误/租户白名单); 入口 B HMAC(缺失/偏移/错签);
- MCP JSON-RPC: initialize / 通知 202 / tools/list / tools/call / 未知工具 / 租户不可伪造;
- 入口 B: review(命中判 block、幂等重放、rules 非法)、task(202 + t- 前缀、回调防 SSRF)、
  summarize(计费)、arch(未配置 503 / 配置后命中)。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from starlette.testclient import TestClient

from hive import mcp_tools
from hive.docindex import ArchIndex
from hive.server import EntryAuth, create_app, sign_backend
from hive.settings import Settings
from test_mcp_tools import make_ctx

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
TOKEN = "t" * 32
SECRET = "s" * 32

DIFF_EVAL = (
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,2 +1,3 @@\n"
    " def f(x):\n"
    "+    return eval(x)\n"
)


def _app(tmp_path, *, docs_root: str = "", docs: ArchIndex | None = None, **ctx_kw) -> TestClient:
    """每个用例一份全新 ctx(独立 FakeRedis), 避免 QPS 计数互相影响。"""
    settings = Settings(env="dev", docs_root=docs_root)
    app = create_app(
        settings,
        ctx=make_ctx(**ctx_kw),
        auth=EntryAuth(cn_token=TOKEN, site_secret=SECRET),
        docs=docs,
        clock=lambda: NOW,
    )
    return TestClient(app, raise_server_exceptions=False)


def _bearer(**extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    headers.update(extra)
    return headers


def _signed(body: bytes, *, ts: str | None = None, secret: str = SECRET) -> dict[str, str]:
    stamp = ts or str(int(NOW.timestamp()))
    return {
        "X-Hive-Ts": stamp,
        "X-Hive-Sign": sign_backend(secret, body, stamp),
        "Content-Type": "application/json",
    }


def _post(client: TestClient, path: str, payload: dict, *, ts=None, secret=SECRET, headers=None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    merged = _signed(body, ts=ts, secret=secret)
    merged.update(headers or {})
    return client.post(path, content=body, headers=merged)


def _rpc(client: TestClient, method: str, params: dict | None = None, *, rid=1, headers=None):
    payload: dict = {"jsonrpc": "2.0", "method": method}
    if rid is not None:
        payload["id"] = rid
    if params is not None:
        payload["params"] = params
    return client.post("/mcp", json=payload, headers=headers or _bearer())


# ---------------------------------------------------------------- 观测面
def test_health_无需鉴权(tmp_path):
    resp = _app(tmp_path).get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["tools"] == len(mcp_tools.TOOL_NAMES) == 7


# ---------------------------------------------------------------- 入口 A
def test_mcp_缺少令牌返回401(tmp_path):
    resp = _rpc(_app(tmp_path), "initialize", headers={"Content-Type": "application/json"})
    assert resp.status_code == 401
    assert resp.json()["error"] == "E_SIGNATURE"


def test_mcp_令牌错误返回401(tmp_path):
    resp = _rpc(_app(tmp_path), "initialize", headers={"Authorization": "Bearer " + "x" * 32})
    assert resp.status_code == 401


def test_mcp_租户不在白名单返回401(tmp_path):
    resp = _rpc(_app(tmp_path), "initialize", headers=_bearer(**{"X-Hive-Tenant": "other"}))
    assert resp.status_code == 401


def test_initialize_返回协议版本并由服务端标注租户(tmp_path):
    resp = _rpc(_app(tmp_path), "initialize")
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["protocolVersion"]
    assert result["serverInfo"]["name"] == "hive-mcp"
    assert resp.headers["x-hive-tenant"] == "zxjiu"


def test_通知请求返回202(tmp_path):
    resp = _rpc(_app(tmp_path), "notifications/initialized", rid=None)
    assert resp.status_code == 202


def test_tools_list_返回七个动词且带输入模式(tmp_path):
    resp = _rpc(_app(tmp_path), "tools/list")
    tools = resp.json()["result"]["tools"]
    names = [item["name"] for item in tools]
    assert names == list(mcp_tools.TOOL_NAMES)
    assert all(item["inputSchema"]["type"] == "object" for item in tools)


def test_tools_call_未知工具返回E_UNKNOWN_TOOL(tmp_path):
    resp = _rpc(_app(tmp_path), "tools/call", {"name": "hive_nope", "arguments": {}})
    result = resp.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "E_UNKNOWN_TOOL"


def test_tools_call_hive_plan_正常返回(tmp_path):
    resp = _rpc(
        _app(tmp_path),
        "tools/call",
        {"name": "hive_plan", "arguments": {"intent": "把 README 里的一处错字改正并给出验收证据"}},
    )
    result = resp.json()["result"]
    assert result["isError"] is False
    data = result["structuredContent"]["data"]
    assert data["tenant"] == "zxjiu" and data["entry"] == "trae-cn"
    assert data["action"] in {"ACCEPT", "ASK", "MINIMAL", "ESCALATE"}


def test_tools_call_客户端伪造租户被服务端覆盖(tmp_path):
    resp = _rpc(
        _app(tmp_path),
        "tools/call",
        {
            "name": "hive_plan",
            "arguments": {
                "intent": "把 README 里的一处错字改正并给出验收证据",
                "tenant": "evil",
                "entry": "site-backend",
            },
        },
    )
    assert resp.status_code == 200
    assert resp.headers["x-hive-tenant"] == "zxjiu"
    data = resp.json()["result"]["structuredContent"]["data"]
    assert data["tenant"] == "zxjiu" and data["entry"] == "trae-cn"


# ---------------------------------------------------------------- 入口 B: 鉴权
def test_backend_缺少签名头返回401(tmp_path):
    client = _app(tmp_path)
    resp = client.post("/v1/entry/backend/review", json={"diff": ""})
    assert resp.status_code == 401
    assert resp.json()["error"] == "E_SIGNATURE"


def test_backend_时间戳偏移超限返回401(tmp_path):
    client = _app(tmp_path)
    stale = str(int(NOW.timestamp()) - 400)
    resp = _post(client, "/v1/entry/backend/review", {"diff": ""}, ts=stale)
    assert resp.status_code == 401


def test_backend_签名错误返回401(tmp_path):
    client = _app(tmp_path)
    resp = _post(client, "/v1/entry/backend/review", {"diff": ""}, secret="w" * 32)
    assert resp.status_code == 401


# ---------------------------------------------------------------- 入口 B: review
def test_review_命中eval判block(tmp_path):
    client = _app(tmp_path)
    resp = _post(client, "/v1/entry/backend/review", {"diff": DIFF_EVAL, "repo": "zxjiu", "pr_id": "12"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["conclusion"] == "block"
    assert body["candidate_count"] >= 1
    assert body["findings"][0]["code"].startswith("HIVE")
    assert body["repo"] == "zxjiu" and body["pr_id"] == "12"


def test_review_幂等重放带复算标记(tmp_path):
    client = _app(tmp_path)
    payload = {"diff": DIFF_EVAL}
    extra = {"X-Idempotency-Key": "k-1"}
    first = _post(client, "/v1/entry/backend/review", payload, headers=extra)
    second = _post(client, "/v1/entry/backend/review", payload, headers=extra)
    assert first.status_code == second.status_code == 200
    assert "x-hive-replay" not in first.headers
    assert second.headers["x-hive-replay"] == "1"
    assert second.json()["conclusion"] == first.json()["conclusion"]


def test_review_rules非法返回400(tmp_path):
    client = _app(tmp_path)
    resp = _post(client, "/v1/entry/backend/review", {"diff": DIFF_EVAL, "rules": ["HIVE999"]})
    assert resp.status_code == 400
    assert resp.json()["field"] == "rules"


def test_review_diff类型错返回400(tmp_path):
    client = _app(tmp_path)
    resp = _post(client, "/v1/entry/backend/review", {"diff": 123})
    assert resp.status_code == 400
    assert resp.json()["field"] == "diff"


# ---------------------------------------------------------------- 入口 B: task
def test_task_返回202与task_id前缀(tmp_path):
    client = _app(tmp_path)
    resp = _post(
        client,
        "/v1/entry/backend/task",
        {"goal": "把站点首页的一处错字改正, 并附上测试报告与执行证据", "priority": "normal"},
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["task_id"].startswith("t-")
    assert body["contract_id"].startswith("c-")


def test_task_callback_url内网被拒(tmp_path):
    client = _app(tmp_path)
    resp = _post(
        client,
        "/v1/entry/backend/task",
        {"goal": "把站点首页的一处错字改正, 并附上测试报告与执行证据", "callback_url": "http://127.0.0.1/cb"},
    )
    assert resp.status_code == 400
    assert resp.json()["field"] == "callback_url"


def test_task_异步回调带双向验签头(tmp_path, monkeypatch):
    """57章 P1206: 平台回调须带 X-Hive-Ts / X-Hive-Sign, 站点侧可复算。"""
    import httpx

    calls: list[tuple] = []

    def _fake_post(url, *, content=b"", headers=None, timeout=None):  # noqa: ANN001
        calls.append((url, content, headers, timeout))
        return httpx.Response(200)

    monkeypatch.setattr(httpx, "post", _fake_post)
    client = _app(tmp_path)
    resp = _post(
        client,
        "/v1/entry/backend/task",
        {
            "goal": "把站点首页的一处错字改正, 并附上测试报告与执行证据",
            "callback_url": "https://example.com/api/hive/callback/task",
        },
    )
    assert resp.status_code == 202
    assert calls, "回调未被触发"
    url, content, headers, _timeout = calls[0]
    assert url == "https://example.com/api/hive/callback/task"
    ts = headers["X-Hive-Ts"]
    assert ts.isdigit()
    assert headers["X-Hive-Sign"] == sign_backend(SECRET, content, ts)


def test_task_priority非法返回400(tmp_path):
    client = _app(tmp_path)
    resp = _post(client, "/v1/entry/backend/task", {"goal": "把站点首页的错字改正", "priority": "urgent"})
    assert resp.status_code == 400
    assert resp.json()["field"] == "priority"


# ---------------------------------------------------------------- 入口 B: summarize
def test_summarize_返回摘要并计入配额(tmp_path):
    client = _app(tmp_path)
    text = "入口 A 使用 Bearer 令牌鉴权。入口 B 使用 HMAC 签名与时间戳防重放。配额按日累计并在超限时拒绝。"
    resp = _post(client, "/v1/entry/backend/summarize", {"text": text, "max_tokens": 200})
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]
    assert body["tokens_used"] > 0
    assert body["quota"]["used"] == body["tokens_used"]


# ---------------------------------------------------------------- 第 57 章: arch
def test_arch_未配置语料返回503(tmp_path):
    client = _app(tmp_path)
    resp = client.get("/v1/arch/query", params={"question": "入口 A 怎么鉴权"}, headers=_signed(b""))
    assert resp.status_code == 503
    assert resp.json()["error"] == "E_NOT_CONFIGURED"


def test_arch_配置语料后命中(tmp_path):
    (tmp_path / "架构说明.md").write_text(
        "入口 A 使用 Bearer 令牌鉴权, 租户固定为 zxjiu。\n\n入口 B 使用 HMAC 签名与时间戳防重放。",
        encoding="utf-8",
    )
    client = _app(tmp_path, docs=ArchIndex(tmp_path))
    resp = client.get("/v1/arch/query", params={"question": "Bearer 令牌"}, headers=_signed(b""))
    assert resp.status_code == 200
    body = resp.json()
    assert body["answer"]
    assert body["refs"]
