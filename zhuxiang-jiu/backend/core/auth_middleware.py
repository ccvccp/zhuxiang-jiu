"""JWT 认证中间件(全局路由保护)

职责:
    1. 校验 Authorization: Bearer <accessToken>(JWT)
    2. 校验通过 → 注入 x-member-id / x-role 请求头(移除客户端伪造值)
    3. AUTH_MODE 控制无 Token 请求的处理策略

设计原则(遵循项目约定):
    - 纯 ASGI 中间件, 全 async/await
    - 纯 Python 标准库实现(与 core/auth.py 一致, 不依赖 starlette),
      可脱离 FastAPI 独立单元测试
    - 不修改任何路由文件: 现有 _require_member/_require_admin
      通过注入的 x-member-id / x-role 头自动生效
    - AUTH_MODE 运行时动态读取(不在模块级冻结)

请求处理流程:
    非 /api 路径(docs/openapi) ──────────────→ 放行
    OPTIONS 预检请求 ────────────────────────→ 放行(交给 CORS)
    公开路径白名单(登录/注册/健康检查/浏览) ──→ 放行
    携带 Authorization 头:
        Bearer Token 校验失败 ───────────────→ 401
        校验成功 → 注入身份头(覆盖伪造值) ──→ 放行
    无 Authorization 头:
        AUTH_MODE=compat(默认) ─────────────→ 放行(旧 X-Member-Id/X-Role 兼容)
        AUTH_MODE=strict ──────────────────→ 401

安全要点:
    - Token 有效时, 客户端自带的 X-Member-Id/X-Role 头会被移除并以
      JWT 声明为准, 杜绝伪造身份头绕过
    - Token 角色为 member 时访问管理接口, 注入的 x-role=member
      会被路由层 _require_admin 拒绝(403)
"""

import json
import logging
import os
import re

logger = logging.getLogger(__name__)


# ============================================================
# 路径保护策略
# ============================================================

# 完全公开(任何方法): 登录/注册/令牌管理/健康检查
PUBLIC_EXACT = {
    # 用户认证模块(JWT)
    "/api/auth/register",
    "/api/auth/login",
    # v116 语音观测埋点(83号): 断网/打断/按钮拦截诊断数据——
    # 前端已改匿名上报(v115), token 过期即全量 401(双机 8+ 连
    # 实证)故障期恰好最需要数据; 端点只写事件计数无敏感读,
    # 类型白名单+TTL 由路由层自限
    "/api/voice83/events",
    # 网站Agent中枢(75号 RA-P1): 共鸣行为采集——beacon 无登录态,
    # 端点自身带白名单/正则/限流/COLLECT kill 五层闸(auth_middleware
    # 仅免登录, 不豁免路由层校验)
    "/api/v1/resonance/collect",
    "/api/auth/login/sms",       # P1-1 验证码登录
    "/api/auth/refresh",
    "/api/auth/logout",
    # 短信验证码(P1-1)
    "/api/sms/send",
    "/api/sms/verify",
    # 三方快捷登录(P1-2): 授权/回调/绑定手机号(携带票据与验证码自证)
    "/api/auth/oauth/wechat/url",
    "/api/auth/oauth/wechat/callback",
    "/api/auth/oauth/alipay/url",
    "/api/auth/oauth/alipay/callback",
    "/api/auth/oauth/qq/url",
    "/api/auth/oauth/qq/callback",
    "/api/auth/oauth/bind-phone",
    # 旧版登录/注册(存量前端兼容)
    "/api/member/login",
    "/api/member/register",
    "/api/member/login/bonus",
    # 合规引流钩子Agent(86号): 匿名访客面(小程序竹香酒馆 webview 内
    # H5)——chat 意图对话/lead 留资本身无敏感读操作, 路由层自带
    # 合规闸(输入/输出双向)+手机号校验+24h≤2次频控; 恶意刷量由
    # 前置 security_gateway 威胁闸兜底(chat 为纯规则引擎, 零 LLM)
    "/api/hook86/chat",
    "/api/hook86/lead",
    # 86号 B批(智能活动 Agent): 匿名活动报名=带活动标签的留资,
    # 同样自带合规闸+频控+TTL 治理
    "/api/hook86/activity/signup",
    # 后台管理登录
    "/api/admin/login",
    # AI智能网站入口管理模块(39号): 入口预判/统一登录/注册/
    # step_up/扫码全协议/注册归并(登录注册前的入口面, 全公开)
    "/api/entry/recognize",
    "/api/entry/login",
    "/api/entry/register",
    "/api/entry/step-up/verify",
    "/api/entry/qr/create",
    # 39号扫码 scan/exchange/cancel 原为无参 EXACT 死条目——实际路由
    # 为 /{qr_id}/ 形态永不匹配(竹盾 2026-10-21 发现的阻断性漂移:
    # exchange 是 PC 未登录态用一次性 loginTicket 换 JWT 的最后一步,
    # 被拦=扫码登录链路断裂), 已迁至下方 PUBLIC_POST_PATTERNS;
    # confirm 仍登录态(设计内: X-Member-Id 由 JWT 注入)
    "/api/entry/registration-merge",
    # 39号 P1: 生物凭证挑战/验证(登录前, 凭一次性 challenge)
    "/api/entry/bio/challenge",
    "/api/entry/bio/verify",
    # 39号刷脸云端辅助核验轨(2026-09-29 补齐: 凭一次性
    # challenge+vision 判照, 人脸图不落库)
    "/api/entry/bio/cloud-verify",
    # 39号 §2.5 角色落地页(登录成功后消费; 无敏感数据——
    # chips/streak 欢迎语, 前端同时携带 Bearer)
    "/api/entry/landing",
    # 39号 WebAuthn 真实轨登录通道(2026-09-30 P2 落地: 挑战/断言
    # 自带 CTAP2 密码学验证——fido2 验签即身份证明, 无需 JWT;
    # 注册两端点仍须登录态)
    "/api/entry/webauthn/login/begin",
    "/api/entry/webauthn/login/complete",
    # 第三方服务器回调(微信/支付宝/物流平台服务器发起, 无本站 JWT;
    # 安全性由各回调自有验签保障: 微信APIv3 / 支付宝RSA2 /
    # 物流渠道签名, 详见 payment_routes._verify_callback 族)
    "/api/payment/callback/pay",      # 支付回调(资金链路)
    "/api/payment/callback/refund",   # 退款回调
    "/api/payment/callback/payout",   # 付款回调
    "/api/payment/return",            # 支付宝同步回跳结果页(浏览器
                                      # 跳转无 JWT; 安全性由 RSA2 验签
                                      # + 服务端查询确认, 2026-10-17)
    "/api/logistics/callback/track",  # 物流轨迹回调
    # 健康检查探针: decision/health 为真存活探针(路由无门控, 匿名 200)
    # 注意: monitor/maintenance 两端点系"AI监控/维护模块"的管理员业务
    # 端点撞名 health(路由层 _require_admin)——PUBLIC_EXACT 仅免登录
    # 不豁免角色, 匿名 403 属预期; 外部探针请一律用 decision/health
    # (2026-10-03 首夜巡检澄清项, 勿误判为故障)
    "/api/decision/health",
    "/api/monitor/health",
    "/api/maintenance/health",
    # 心境·酒签(首页 Agent AI 模块①): 游客首屏 RAG 入口——无会话
    # 无身份, 单端点精确放行; 限流在 routes/mood_routes(进程内
    # 按 IP 滑动窗), 不放宽 /api/mood/ 前缀
    "/api/mood/wine",
    # 一句话开店向导(同盟商城 Agent 方案): 游客生成开店方案——
    # 纯规则零外呼不落库; 限流同 mood 范式(进程内 IP 滑动窗)
    "/api/store/wizard",
    # 开店申请城市/区县选择数据源(游客浏览申请页所需——344 市/3028 区县
    # 区划册只读; 时空情景感知 scene.html 切换城市同源)
    "/api/citystore/cities/available",
    "/api/citystore/districts/available",
    # 智搜·AI智能搜索引擎(全站统一智能入口: 游客可用; 登录态经
    # 中间件注入头增强角色化答案, 观测/控制面仍由路由层 admin 拦)
    "/api/search-ai/query",
    # 智搜显式反馈(P1): 游客也可反馈; 绑定 decisionId, 合规拦截
    # 决策不参与进化(服务层红线), 无越权面
    "/api/search-ai/feedback",
    # 智搜隐式转化回流(P2): 动作卡点击正样本, 红线同上
    "/api/search-ai/action-click",
    # 竹智·Arch-Agent 架构大脑观测面(态势+竹林隐喻态, 游客可查——
    # 对齐 zyh/synapse/zjian 公开 GET 范式; admin 详情仍走 JWT)
    "/api/arch/observe",
    # Alertmanager 告警回调(routes/pgops_routes.py)。POST 只查 PUBLIC_EXACT
    # 与 PUBLIC_POST_PATTERNS, 不加这条则 JWTAuthMiddleware 会把回调带的
    # Authorization: Bearer <PGOPS_ALERT_TOKEN> 当成 JWT 校验并直接 401,
    # 请求根本到不了路由(prometheus/alertmanager.yml L34-45 的链一直是死的)。
    # 豁免不等于无鉴权: 安全由路由层的 Token 校验承担, 未配置 env 即拒绝所有
    # 回调(fail-closed), 与支付/物流回调同一口径。
    "/api/alert/webhook",
}

# 公开前缀(仅 GET): 游客浏览类接口
# 注: GET 前缀公开后, 管理类子路径(如 site-theme/admin/*)仍由
# 路由层 _require_admin 拦截(无注入头 → 403), 安全性不降级
PUBLIC_GET_PREFIXES = (
    "/api/product",                 # 产品列表/详情/搜索/评价查看
    "/api/v1/dramas",               # 76号短剧引流: 剧集/分集/解锁态
                                    # (游客浏览面, 组剧 POST 走路由层
                                    # _require_admin——同 site-theme 口径)
    "/api/v1/memberships/plans",    # 76号: 超级会员套餐表(GET 公开;
                                    # grant/revoke POST 走登录+admin)
    "/api/activity/list",           # 活动列表
    "/api/hook86/status",           # 86号: 模块诊断(无敏感数据;
                                    # /leads /channels 走登录+admin)
    "/api/hook86/activities",       # 86号 B批: 活动卡片(bridge 既有
                                    # 活动模块安全投影, 无 PII)
    "/api/hook86/activity/invite",  # 86号 B批: 老带新邀请函(确定性
                                    # 哈希归因码, 无状态无 PII)
    "/api/activity/stats/",         # 活动统计
    "/api/activity/leaderboard/",   # 擂台榜单
    "/api/promo-cover/",            # 36号笔记封面品牌卡片(确定性
                                    # Pillow 渲染——封面即发布
                                    # 内容, RPA 下载上传; 独立前缀
                                    # 不触及 admin 清单端点)
    "/api/ads",                     # 广告展示
    "/api/agreements",              # 条款协议查阅
    "/api/groupbuy/products",       # 团购商品
    "/api/groupbuy/tiers",          # 团购阶梯
    "/api/payment/channels/active", # 可用支付方式
    "/api/entry/qr/",               # 39号: 扫码状态轮询(GET, qrId 段)
    # strict 切换后 nginx 401 实证补录(2026-09-18, 游客浏览面):
    "/api/site-theme/",             # C端运行时换肤(active/icons/themes)
                                    # ——换肤铁律: 永不关停
    "/api/venue/partners",          # 酒店酒吧合作商列表(C端合作页浏览)
    "/api/venue/venues",           # 合作场地列表(C端浏览)
    "/api/location/stores",        # 附近门店/门店详情(C端浏览,
                                    # 401 日志持续新增实证 2026-09-18)
    "/api/zyh/",                  # 竹韵·智衡观测面 GET(75号知识内核
                                    # 公开事实锚点: 工艺宪法/图谱/守门
                                    # 规则——工艺科普游客可查; POST
                                    # 决策面仍 JWT+门控)
    "/api/evolution/",            # 进化观测面 GET(编年史/陈酿指数/Elo
                                    # 角斗场——只读聚合, 事件 summary 由
                                    # 埋点方控制; 无 POST 决策面)
    "/api/scene/",                # 时空情景感知(P0: IP 城市解析+天气+
                                    # 代理权益+情景问候——游客可用,
                                    # 仅城市级粒度, IP 不落库)
    "/api/synapse/",              # 织智观测面 GET(76号人格经线/
                                    # 路由规则/指标/日记——品牌资产
                                    # 公示游客可查; POST 决策面
                                    # 仍 JWT+门控)
    "/api/zjian/",                # 竹鉴观测面 GET(77号质检典藏
                                    # 报告/指标目录——检测数据
                                    # 公示游客可查; POST 决策面
                                    # 仍 JWT+门控)
    "/api/activity/lottery/",     # 奖品池概率公示 GET(合规要求:
                                    # §3.3.3 游客可查; POST /draw
                                    # 抽奖不受 GET 前缀影响)
    "/api/alliance/products",     # 37号同盟商品公开浏览 GET(首页同盟
                                    # 臻选商城区块游客可见; POST 上下架
                                    # 决策面仍鉴权——仅 GET 公开)
    "/api/alliance/shops",        # 37号同盟商城 C 端商户目录 GET
                                    # (alliance-mall.html 门面: 店徽/
                                    # 店名/评分; 安全字段白名单口径,
                                    # 与管理面 /merchants 隔离)
)

# 公开 GET 正则(动态路径, 无法用前缀表达)
# 活动详情 GET /api/activity/{id}——C端活动详情页游客可浏览
# 注意: 不能放宽为前缀 /api/activity/——那会把 my-registrations/
# prizes/mine 变为中间件层公开, 其路由层仅校验头存在性(无 JWT
# 注入对照), 存在伪造 X-Member-Id 越权读取的风险
PUBLIC_GET_PATTERNS = (
    re.compile(r"^/api/activity/\d+$"),
    # 站内内容社区 C端浏览面 GET(蓝图近期项③): feed/已过审帖子
    # 游客可看(news.html 无 Token fetch); 精确到两路径——pending
    # 待审列表为 admin 端点, 不能落公开前缀(公开面会剥离身份头,
    # 改由 JWT strict/compat 门控 + 路由层 _require_admin 兜底)
    re.compile(r"^/api/community/(feed|posts)$"),
)

# 公开 POST 正则(动态路径)——39号扫码协议带 qr_id 段(2026-10-21
# 竹盾 R2 修复: 原 EXACT 无参死条目永不匹配 {qr_id} 路由致链路断裂):
#   scan=手机扫码动作(无身份依赖, 真实身份在 confirm 步核验)
#   exchange=PC 未登录态用一次性 loginTicket(60s 防重放)换 JWT
#   cancel=取消会话(幂等, 发起方可为未登录端)
# confirm 不在其中——设计内登录态(X-Member-Id 由 JWT 注入)
PUBLIC_POST_PATTERNS = (
    re.compile(r"^/api/entry/qr/[^/]+/(scan|exchange|cancel)$"),
    # Hive 任务平台回调(57章 表 57-2): 平台侧不带用户 JWT, 靠
    # X-Hive-Ts + X-Hive-Sign 双向 HMAC 验签(密钥 HIVE_SHARED_SECRET,
    # 未配置时路由层 fail-closed 401)。与支付/物流/告警回调同一口径。
    re.compile(r"^/api/hive/callback/(review|task)$"),
)


def is_public_path(path: str, method: str) -> bool:
    """判断路径是否公开(无需登录)"""
    if path in PUBLIC_EXACT:
        return True
    if method == "GET":
        if any(path.startswith(prefix) for prefix in PUBLIC_GET_PREFIXES):
            return True
        return any(p.match(path) for p in PUBLIC_GET_PATTERNS)
    if method == "POST":
        return any(p.match(path) for p in PUBLIC_POST_PATTERNS)
    return False


def get_auth_mode() -> str:
    """读取认证模式: compat(默认, 兼容旧头) / strict(强制 JWT)"""
    return os.environ.get("AUTH_MODE", "compat").lower()


# ============================================================
# ASGI 头工具
# ============================================================

def _get_header(scope: dict, name: str) -> str:
    """从 ASGI scope 读取请求头(大小写不敏感)"""
    for key, value in scope.get("headers", []):
        if key.decode("latin-1").lower() == name:
            return value.decode("latin-1")
    return ""


def _extract_bearer(authorization: str) -> str:
    """提取 Bearer Token, 格式错误返回空串"""
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return ""
    return parts[1].strip()


def inject_identity(scope: dict, member: dict) -> None:
    """注入 x-member-id / x-role 头(安全关键: 先移除客户端伪造的同名头)

    ASGI scope 中同名头重复时 Starlette 会用逗号拼接,
    必须移除旧值后追加, 否则 X-Member-Id 会变成 "99999, 1" 破坏解析。
    """
    headers = [
        (key, value)
        for key, value in scope.get("headers", [])
        if key.decode("latin-1").lower() not in ("x-member-id", "x-role")
    ]
    headers.append((b"x-member-id", str(member["memberId"]).encode("latin-1")))
    headers.append((b"x-role", str(member.get("role", "member")).encode("latin-1")))
    scope["headers"] = headers


def _strip_identity_headers(scope: dict) -> None:
    """剥离客户端伪造的身份头(compat 无 token 放行时调用)

    身份头只能来自中间件校验通过后的 inject_identity——
    无 token 即 guest, 客户端直传 X-Role: admin 不构成身份。
    旧客户端头信任须显式设 AUTH_COMPAT_TRUST_HEADERS=1(应急回滚用)。
    """
    scope["headers"] = [
        (key, value)
        for key, value in scope.get("headers", [])
        if key.decode("latin-1").lower() not in ("x-member-id", "x-role")
    ]


async def _send_json_error(send, status: int, detail: str):
    """以 JSON 响应终止请求(格式与 FastAPI HTTPException 一致)

    手工构建 ASGI 消息, 不依赖 starlette。
    """
    body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("latin-1")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


# ============================================================
# 中间件主体
# ============================================================

class JWTAuthMiddleware:
    """JWT 认证中间件(纯 ASGI)

    挂载方式(main.py, 须先于 CORSMiddleware 添加, 使 CORS 位于外层):
        app.add_middleware(JWTAuthMiddleware)
        app.add_middleware(CORSMiddleware, ...)
    """

    def __init__(self, app):
        self.app = app
        # 延迟导入避免循环依赖(services 层依赖 core)
        from services.auth_service import AuthService
        self._service = AuthService()

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()

        # 非 API 路径与 CORS 预检请求直接放行
        if not path.startswith("/api") or method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        if is_public_path(path, method):
            # 公开路径可选身份(2026-10-06 DP4 实测发现): 公开 GET 前缀下
            # 存在登录态端点(/dramas/{id}/episodes/me)——携带合法 Bearer
            # 仍注入身份头; 无/无效 token 按游客放行(过期 token 不挡公开
            # 浏览), 伪造身份头照旧剥离(公开面零信任不变)
            await self._try_identity(scope)
            await self.app(scope, receive, send)
            return

        authorization = _get_header(scope, "authorization")
        if authorization:
            token = _extract_bearer(authorization)
            if not token:
                await _send_json_error(
                    send, 401, "Authorization 头格式错误(须为 Bearer <token>)")
                return

            member = await self._validate(send, token)
            if member is None:
                return  # 已发送错误响应
            inject_identity(scope, member)
        elif get_auth_mode() == "strict":
            await _send_json_error(
                send, 401, "未登录: 请提供 Authorization: Bearer <token>")
            return
        else:
            # compat 无 token 放行: 默认剥离伪造身份头(防 X-Role: admin 越权);
            # 旧头信任须显式 AUTH_COMPAT_TRUST_HEADERS=1(应急回滚/测试用)
            _trust = os.environ.get("AUTH_COMPAT_TRUST_HEADERS", "")
            if _trust.lower() not in ("1", "true", "yes"):
                _strip_identity_headers(scope)

        await self.app(scope, receive, send)

    async def _try_identity(self, scope: dict) -> None:
        """公开路径可选身份注入(不阻断, 不发错误响应)

        合法 Bearer → 注入真实身份头(先剥伪造值);
        无/格式错/过期/无效 token → 剥离身份头按游客放行。
        """
        authorization = _get_header(scope, "authorization")
        token = _extract_bearer(authorization) if authorization else ""
        if token:
            try:
                member = await self._service.get_current_member(token)
                inject_identity(scope, member)
                return
            except Exception as exc:   # 公开面宽容: 坏 token=游客
                logger.info("public_path_token_invalid guest_fallback "
                            "path=%s token_len=%d err=%s",
                            scope.get("path"), len(token), exc)
        else:
            logger.info("public_path_no_token path=%s auth_header=%d",
                        scope.get("path"), len(authorization))
        _strip_identity_headers(scope)

    async def _validate(self, send, token: str):
        """校验 Token, 失败时发送错误响应并返回 None"""
        from core.auth import AuthError, TokenExpiredError

        try:
            return await self._service.get_current_member(token)
        except TokenExpiredError as exc:
            await _send_json_error(
                send, 401, f"登录已过期, 请刷新令牌: {exc}")
            return None
        except AuthError as exc:
            await _send_json_error(send, 401, str(exc))
            return None
        except KeyError:
            # Token 签名有效但会员不存在(已注销)
            await _send_json_error(send, 401, "Token 无效: 会员不存在")
            return None
        except Exception as exc:  # 存储异常等系统错误
            logger.exception("auth_middleware_internal_error: %s", exc)
            await _send_json_error(send, 500, "认证服务内部错误")
            return None
