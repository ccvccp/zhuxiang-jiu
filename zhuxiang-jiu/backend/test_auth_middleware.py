"""JWT 认证中间件单元测试(Mock ASGI 应用直调, 无需 fastapi)

验证 core/auth_middleware.py 的完整行为:
    1. 路径策略(6):        公开精确/公开GET前缀/POST非公开/非API路径/OPTIONS预检/受保护路径
    2. JWT 校验与注入(6):  身份头注入/伪造头覆盖/无重复头/admin角色注入/兼容旧头透传
    3. 无效 Token 拒绝(6): 乱码/过期/黑名单/refresh冒用/格式错误/会员不存在
    4. 账号状态(1):        禁用账号 token 拒绝
    5. strict 模式(4):     无token 401/公开路径放行/有效token放行/恢复compat
    6. 纯净性(2):          中间件模块零第三方依赖/错误响应JSON格式

运行(无需 fastapi, 纯标准库):
    $env:LOCK_MODE="asyncio"; $env:STORE_MODE="asyncio"
    python test_auth_middleware.py
"""
# ---------------------------------------------------------------------------
# [SCRIPT-STYLE TEST | 脚本式测试]  pytest 收集为 0 属预期（IMP-12 台账文件）。
#   运行方式 : python test_auth_middleware.py        （cwd 必须是 zhuxiang-jiu/backend）
#   结果判定 : 看脚本尾部打印的 pass/fail 计数，不要看 pytest 输出。
#   勿误判   : pytest --collect-only 对本文件收集 0 条并以退出码 5
#              「no tests collected」结束——这是本文件的正常形态。
#              禁止据此判定测试损坏，禁止把退出码 5 当失败上报。
#   成因     : 用例以 record()/模块级计数函数组织，或 Test* 类内方法未命名
#              为 test_*，不满足 pytest.ini 的 python_functions=test_* 规则。
#   台账     : backend/scriptstyle_tests_manifest.json（机器可读）
#   闸门     : backend/test_scriptstyle_gate.py 校验清单一致性与 banner 存在性
# ---------------------------------------------------------------------------


import asyncio
import json
import os
import sys

# 确保使用内存模式(必须在导入服务层之前设置)
os.environ["LOCK_MODE"] = "asyncio"
os.environ["STORE_MODE"] = "asyncio"
os.environ["AUTH_MODE"] = "compat"
# 本脚本专门覆盖旧客户端头透传；生产默认仍剥离伪造身份头。
os.environ["AUTH_COMPAT_TRUST_HEADERS"] = "1"

from core.auth import create_token
from core.auth_middleware import (
    JWTAuthMiddleware, is_public_path, get_auth_mode,
    inject_identity, PUBLIC_EXACT, PUBLIC_GET_PREFIXES,
)
from services.auth_service import AuthService
from repositories.store import _mock_store, reset_store as _reset_store_impl

# 测试结果收集
PASS = 0
FAIL = 0
RESULTS = []


def record(name, passed, detail=""):
    global PASS, FAIL
    if passed:
        PASS += 1
        RESULTS.append(f"  \u2713 {name}")
    else:
        FAIL += 1
        RESULTS.append(f"  \u2717 {name} \u2014 {detail}")


def reset_store():
    _reset_store_impl()


# ============================================================
# Mock ASGI 应用与调用工具
# ============================================================

class MockASGIApp:
    """记录 scope 的模拟内层应用(模拟真实路由层)"""

    def __init__(self):
        self.last_scope = None
        self.call_count = 0

    async def __call__(self, scope, receive, send):
        self.last_scope = dict(scope)  # 快照(防止后续修改影响断言)
        self.last_scope["headers"] = list(scope.get("headers", []))
        self.call_count += 1
        body = b'{"success": true}'
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": body})


def make_scope(method, path, headers=None):
    """构建 ASGI http scope"""
    raw = [
        (k.lower().encode("latin-1"), str(v).encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 12345),
        "root_path": "",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": raw,
    }


async def invoke(middleware, scope):
    """调用中间件, 返回 (状态码, 响应体dict, 是否到达内层应用)"""
    response = {"status": 0, "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            response["status"] = message["status"]
        elif message["type"] == "http.response.body":
            response["body"] += message.get("body", b"")

    reached = await middleware._call_and_track(scope, receive, send)
    try:
        parsed = json.loads(response["body"].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        parsed = response["body"].decode("utf-8", errors="replace")
    return response["status"], parsed, reached


def _scope_headers(scope_snapshot):
    """把 scope 快照头列表转为小写键字典(重复键记录为列表)"""
    result = {}
    for key, value in scope_snapshot.get("headers", []):
        k = key.decode("latin-1")
        v = value.decode("latin-1")
        result.setdefault(k, []).append(v)
    return {k: (v[0] if len(v) == 1 else v) for k, v in result.items()}


def build_middleware():
    """构建中间件实例(包一层以便追踪是否到达内层)"""
    mock = MockASGIApp()
    mw = JWTAuthMiddleware(mock)

    async def call_and_track(scope, receive, send):
        before = mock.call_count
        await mw(scope, receive, send)
        return mock.call_count > before

    mw._call_and_track = call_and_track
    return mw, mock


async def login_token(phone, password):
    """通过服务层登录获取 access token"""
    result = await AuthService().login(phone, password)
    return result["accessToken"]


# ============================================================
# 1. 路径保护策略
# ============================================================

class TestPathPolicy:
    async def run(self):
        mw, _mock = build_middleware()

        # test 1: 公开精确路径(登录接口, POST 无 token 放行)
        status, _, reached = await invoke(
            mw, make_scope("POST", "/api/auth/login"))
        record("test_01_public_exact_login",
               reached and status == 200,
               f"reached={reached}, status={status}")

        # test 2: 公开 GET 前缀(产品浏览放行)
        status, _, reached = await invoke(
            mw, make_scope("GET", "/api/product/list"))
        record("test_02_public_get_product_list",
               reached and status == 200,
               f"reached={reached}, status={status}")

        # test 3: 同前缀 POST 非公开(产品评价提交需登录, compat 下放行但会走旧头校验)
        #         公开策略只对 GET 生效
        record("test_03_post_not_public",
               not is_public_path("/api/product/1/reviews", "POST"),
               "POST /api/product/1/reviews 被误判为公开")

        # test 4: 非 /api 路径放行(docs/openapi)
        status, _, reached = await invoke(mw, make_scope("GET", "/docs"))
        record("test_04_non_api_path_passes",
               reached and status == 200,
               f"reached={reached}")

        # test 5: OPTIONS 预检请求放行(CORS 处理)
        _status, _, reached = await invoke(
            mw, make_scope("OPTIONS", "/api/order/my"))
        record("test_05_options_preflight_passes",
               reached, f"reached={reached}")

        # test 6: 受保护路径无 token compat 模式放行(旧头兼容)
        status, _, reached = await invoke(
            mw, make_scope("GET", "/api/order/my",
                           headers={"X-Member-Id": "1"}))
        record("test_06_compat_protected_path_legacy_header",
               reached and status == 200,
               f"reached={reached}, status={status}")

        # test 7: 公开路径清单覆盖健康检查
        record("test_07_health_endpoints_public",
               all(p in PUBLIC_EXACT for p in (
                   "/api/decision/health", "/api/monitor/health",
                   "/api/maintenance/health")),
               "健康检查端点未全部列入公开清单")

        # test 8: 活动详情 GET 动态路径公开(C端活动详情页游客可浏览)
        status, _, reached = await invoke(
            mw, make_scope("GET", "/api/activity/5"))
        record("test_08_public_get_activity_detail",
               reached and status == 200,
               f"reached={reached}, status={status}")

        # test 9: 奖品池公示 GET 公开(概率公示合规要求; POST draw 不公开)
        record("test_09_public_get_lottery_prizes",
               is_public_path("/api/activity/lottery/3/prizes", "GET")
               and not is_public_path("/api/activity/lottery/draw", "POST"),
               "奖品池 GET 应公开, 抽奖 POST 应鉴权")

        # test 10: 会员私有 GET 端点不可公开(防伪造 X-Member-Id 越权)
        record("test_10_member_private_get_not_public",
               not is_public_path("/api/activity/my-registrations", "GET")
               and not is_public_path("/api/activity/prizes/mine", "GET"),
               "my-registrations/prizes-mine 被误判为公开")


# ============================================================
# 2. JWT 校验与身份注入
# ============================================================

class TestJwtInjection:
    async def run(self):
        reset_store()
        token = await login_token("13800000001", "test123456")

        # test 8: 有效 token → 注入 x-member-id / x-role
        mw, mock = build_middleware()
        _status, _, reached = await invoke(
            mw, make_scope("GET", "/api/order/my",
                           headers={"Authorization": f"Bearer {token}"}))
        headers = _scope_headers(mock.last_scope)
        record("test_08_identity_injected",
               reached and headers.get("x-member-id") == "1"
               and headers.get("x-role") == "member",
               f"headers={headers}")

        # test 9: 伪造头覆盖(X-Member-Id/X-Role 被 JWT 声明替换)
        mw, mock = build_middleware()
        _status, _, reached = await invoke(
            mw, make_scope("GET", "/api/order/my",
                           headers={
                               "Authorization": f"Bearer {token}",
                               "X-Member-Id": "99999",
                               "X-Role": "admin",
                           }))
        headers = _scope_headers(mock.last_scope)
        record("test_09_forged_headers_overridden",
               reached and headers.get("x-member-id") == "1"
               and headers.get("x-role") == "member",
               f"headers={headers}")

        # test 10: 注入头无重复(重复会变 "99999, 1" 破坏 int 解析)
        record("test_10_no_duplicate_headers",
               isinstance(headers.get("x-member-id"), str)
               and "," not in str(headers.get("x-member-id")),
               f"x-member-id={headers.get('x-member-id')!r}")

        # test 11: admin 角色注入(admin token → x-role=admin)
        _mock_store["members"][1]["role"] = "admin"
        admin_token = await login_token("13800000001", "test123456")
        mw, mock = build_middleware()
        _status, _, reached = await invoke(
            mw, make_scope("GET", "/api/order/admin/list",
                           headers={"Authorization": f"Bearer {admin_token}"}))
        headers = _scope_headers(mock.last_scope)
        record("test_11_admin_role_injected",
               reached and headers.get("x-role") == "admin",
               f"headers={headers}")
        _mock_store["members"][1]["role"] = "member"

        # test 12: token 角色与存储不一致时以存储为准(角色变更即时生效)
        mw, mock = build_middleware()
        _status, _, reached = await invoke(
            mw, make_scope("GET", "/api/order/my",
                           headers={"Authorization": f"Bearer {admin_token}"}))
        headers = _scope_headers(mock.last_scope)
        record("test_12_role_from_storage_not_token",
               reached and headers.get("x-role") == "member",
               f"headers={headers}")

        # test 13: compat 模式无 token 时旧头原样透传(不移除)
        mw, mock = build_middleware()
        _status, _, reached = await invoke(
            mw, make_scope("GET", "/api/member/profile",
                           headers={"X-Member-Id": "1", "X-Role": "admin"}))
        headers = _scope_headers(mock.last_scope)
        record("test_13_compat_legacy_headers_passthrough",
               reached and headers.get("x-member-id") == "1"
               and headers.get("x-role") == "admin",
               f"headers={headers}")


# ============================================================
# 3. 无效 Token 拒绝
# ============================================================

class TestInvalidToken:
    async def run(self):
        reset_store()
        mw, _mock = build_middleware()
        protected = "/api/order/my"

        # test 14: 乱码 token → 401, 不到达内层
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization":
                                    "Bearer not.a.valid.jwt"}))
        record("test_14_garbage_token_rejected",
               status == 401 and not reached,
               f"status={status}, reached={reached}, body={body}")

        # test 15: 过期 token → 401
        expired = create_token(1, "member", "access", ttl=-60)
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization": f"Bearer {expired}"}))
        record("test_15_expired_token_rejected",
               status == 401 and not reached,
               f"status={status}, body={body}")

        # test 16: 登出后 token 进黑名单 → 401
        svc = AuthService()
        pair = await svc.login("13800000001", "test123456")
        await svc.logout(pair["accessToken"], pair["refreshToken"])
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization":
                                    f"Bearer {pair['accessToken']}"}))
        record("test_16_revoked_token_rejected",
               status == 401 and not reached,
               f"status={status}, body={body}")

        # test 17: refresh token 冒充 access token → 401
        pair2 = await svc.login("13800000001", "test123456")
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization":
                                    f"Bearer {pair2['refreshToken']}"}))
        record("test_17_refresh_as_access_rejected",
               status == 401 and not reached,
               f"status={status}, body={body}")

        # test 18: 非 Bearer 格式(Basic) → 401
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization": "Basic dXNlcjpwYXNz"}))
        record("test_18_non_bearer_scheme_rejected",
               status == 401 and not reached,
               f"status={status}, body={body}")

        # test 19: Bearer 后为空 → 401
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization": "Bearer "}))
        record("test_19_empty_bearer_rejected",
               status == 401 and not reached,
               f"status={status}")

        # test 20: Token 有效但会员不存在 → 401
        ghost = create_token(99999, "member", "access")
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization": f"Bearer {ghost}"}))
        record("test_20_ghost_member_token_rejected",
               status == 401 and not reached,
               f"status={status}, body={body}")

        # test 21: 被禁用账号 token → 401(先登录拿 token, 再禁用账号)
        pair3 = await svc.login("13800000001", "test123456")
        _mock_store["members"][1]["status"] = 0
        status, body, reached = await invoke(
            mw, make_scope("GET", protected,
                           headers={"Authorization":
                                    f"Bearer {pair3['accessToken']}"}))
        record("test_21_disabled_member_token_rejected",
               status == 401 and not reached,
               f"status={status}, body={body}")


# ============================================================
# 4. strict 模式
# ============================================================

class TestStrictMode:
    async def run(self):
        reset_store()
        token = await login_token("13800000001", "test123456")
        try:
            os.environ["AUTH_MODE"] = "strict"
            mw, _mock = build_middleware()

            # test 22: 无 token 受保护路径 → 401, 不到达内层
            status, body, reached = await invoke(
                mw, make_scope("GET", "/api/order/my"))
            record("test_22_strict_no_token_rejected",
                   status == 401 and not reached
                   and "Bearer" in str(body.get("detail", "")),
                   f"status={status}, reached={reached}, body={body}")

            # test 23: 无 token 公开路径 → 放行
            status, _, reached = await invoke(
                mw, make_scope("GET", "/api/product/list"))
            record("test_23_strict_public_path_allowed",
                   reached and status == 200,
                   f"reached={reached}")

            # test 24: 有效 token 受保护路径 → 放行
            status, _, reached = await invoke(
                mw, make_scope("GET", "/api/order/my",
                               headers={"Authorization":
                                        f"Bearer {token}"}))
            record("test_24_strict_valid_token_allowed",
                   reached and status == 200,
                   f"reached={reached}, status={status}")

            # test 25: strict 下旧 X-Member-Id 头被拒(不能绕过)
            status, body, reached = await invoke(
                mw, make_scope("GET", "/api/member/profile",
                               headers={"X-Member-Id": "1"}))
            record("test_25_strict_legacy_header_rejected",
                   status == 401 and not reached,
                   f"status={status}, reached={reached}")

            # test 25b: strict 下第三方回调端点放行(微信/支付宝/物流
            # 服务器回调无本站 JWT, 安全性由自有验签保障)
            for cb_path in ("/api/payment/callback/pay",
                            "/api/payment/callback/refund",
                            "/api/payment/callback/payout",
                            "/api/logistics/callback/track"):
                status, _, reached = await invoke(
                    mw, make_scope("POST", cb_path))
                record(f"test_25b_strict_callback_allowed({cb_path})",
                       reached and status == 200,
                       f"reached={reached}, status={status}")
        finally:
            os.environ["AUTH_MODE"] = "compat"

        # test 26: 恢复 compat 后旧头重新生效
        mw, _mock = build_middleware()
        status, _, reached = await invoke(
            mw, make_scope("GET", "/api/member/profile",
                           headers={"X-Member-Id": "1"}))
        record("test_26_restore_compat_legacy_header_works",
               reached and status == 200,
               f"reached={reached}, status={status}")


# ============================================================
# 5. 纯净性与错误响应格式
# ============================================================

class TestPurity:
    async def run(self):
        # test 27: 模块零第三方依赖(子进程隔离验证)
        #   注: 不能直接查当前进程 sys.modules —— 与其他 import fastapi 的
        #   测试文件同处一个 pytest 会话时会误报
        import subprocess
        code = (
            "import sys, os; "
            "os.environ['LOCK_MODE']='asyncio'; "
            "os.environ['STORE_MODE']='asyncio'; "
            "import core.auth_middleware; "
            "print(','.join(m for m in sys.modules "
            "if m.split('.')[0] in ('fastapi','starlette')))"
        )
        backend_dir = os.path.dirname(os.path.abspath(__file__))
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=backend_dir,
        )
        record("test_27_no_fastapi_dependency",
               proc.returncode == 0 and not proc.stdout.strip(),
               f"rc={proc.returncode}, loaded={proc.stdout.strip()!r}, "
               f"err={proc.stderr.strip()[:120]}")

        # test 28: 401 响应为合法 JSON 且含 detail 字段(与 FastAPI 异常格式一致)
        mw, _mock = build_middleware()
        status, body, _reached = await invoke(
            mw, make_scope("GET", "/api/order/my",
                           headers={"Authorization": "Bearer bad.token"}))
        record("test_28_error_response_json_format",
               status == 401 and isinstance(body, dict)
               and "detail" in body,
               f"status={status}, body={body}")


# ============================================================
# 主流程
# ============================================================

async def main():
    print("=" * 60)
    print("JWT 认证中间件单元测试(28 项, 无需 fastapi)")
    print("=" * 60)

    reset_store()
    for test_cls in (TestPathPolicy, TestJwtInjection, TestInvalidToken,
                     TestStrictMode, TestPurity):
        print(f"\n[{test_cls.__name__}]")
        await test_cls().run()

    print("\n" + "=" * 60)
    print(f"通过: {PASS} / {PASS + FAIL}")
    if FAIL:
        print("失败项:")
        for line in RESULTS:
            if "\u2717" in line:
                print(line)
        sys.exit(1)
    print("全部通过 \u2713")
    sys.exit(0)


if __name__ == "__main__":
    asyncio.run(main())
