"""PG 运维自治回路 · HTTP 面(20 个 GET 观测面 + 2 个豁免写端点)

对齐 routes/ab63_routes.py 的鉴权口径(X-Role: admin → 403)与
routes/document_parser_routes.py 的观测面范式(全路径无 prefix、同步 def、
末尾 register_pgops_routes(app) 供 main.py 装配)。

为什么是同步 def 而不是 async def
------------------------------------------------------------------
    pgops_* 服务全是同步实现(sqlite3 短连接 + subprocess 跑 OPA), 没有可
    await 的 IO。写成 async def 会把阻塞调用直接压在事件循环上; 同步 def 由
    FastAPI 自动丢进线程池, 这才是正确姿势。唯一的 async 端点是
    /api/alert/webhook —— 它要 await request.stream() 做体积上限。

端点清单(★ = 写端点, 全部豁免项见 WRITE_EXEMPTIONS)
------------------------------------------------------------------
    观测面(全 GET, 一律 X-Role: admin 前置鉴权):
        /api/pgops/status          八模块 status() 聚合(排障首站)
        /api/pgops/ledger          store_ledger 流水(任何降级都在这里有一条)
        /api/pgops/config          ops_config 白名单键(不含任何密钥)
        /api/pgops/catalog         OPA action_meta 全量(黑名单/档位天花板单一真值)
        /api/pgops/gates           L0→L1 / L1→L2 量化准入闸门现值
        /api/pgops/metrics         指标时序行            /metrics/stats 窗口聚合
        /api/pgops/slowsql         慢 SQL 快照           /slowsql/stats 窗口聚合
        /api/pgops/knowledge       知识库列表            /knowledge/{id} 单条全文
        /api/pgops/reports         报告列表              /reports/{id} 单条全文
        /api/pgops/audit           审批台账列表          /audit/stats 档位评审取数
                                   /audit/{identifier} 单条(audit_id 或 runbook_id)
        /api/pgops/notify          通知台账(不含正文)    /notify/stats 含积压计数
        /api/pgops/review          档位评审**预览**(persist=False, 零写入)
        /api/pgops/circuit         熔断窗口内失败计数
    ★ 写端点(有且只有这两个, 由 test_pgops_routes_p0.py 逐字钉死):
        POST /api/alert/webhook                     Alertmanager 回调(Bearer Token)
        POST /api/pgops/audit/{identifier}/decision L1 人工审批(X-Role: admin)

为什么 /api/alert/webhook 走 Bearer 而不是自定义头
------------------------------------------------------------------
    prometheus/alertmanager.yml L34-45 三个 receiver 早已指向本端点, 但仓内
    从来没有实现 ⇒ 那条链一直是死的(Alertmanager 侧只会看到 404)。要接活它,
    形态不由我们挑: Alertmanager 的 http_config **不支持自定义请求头**, 只认
    basic_auth 与 authorization 两种, 而 authorization 默认 type 就是 Bearer。
    Token 只从 env PGOPS_ALERT_TOKEN 取, 未配置即拒绝所有回调(fail-closed,
    安全硬规则强制项③), 代码里不写任何默认值(禁止项②)。

    运维接线(仓内不落任何密钥文件, 故不在 alertmanager.yml 里写死):
        ① 宿主机 .env 设 PGOPS_ALERT_TOKEN=<随机串>;
        ② alertmanager.yml 的每个 webhook_configs 项补:
               http_config:
                 authorization:
                   type: Bearer
                   credentials_file: /etc/alertmanager/pgops.token
        ③ docker-compose.monitoring.yml 的 alertmanager.volumes 挂进该文件(ro)。

    另需知悉: 本端点已加入 core/auth_middleware.PUBLIC_EXACT —— 否则
    JWTAuthMiddleware 会把这个 Bearer 当 JWT 校验并直接 401, 请求根本到不了
    路由。豁免的安全性由本模块的 Token 校验承担, 与支付/物流回调同一口径。

为什么 webhook 只落台账, 不落 ops_metrics、不同步触发回路
------------------------------------------------------------------
    ① 告警不是 PG 指标。硬塞进 ops_metrics 会让 Analyst 拿它算基线, 等于给
       根因分析喂幻觉数据。
    ② 安全边界: 能打到 webhook 的人, 绝不能因此让自治回路去执行动作。告警
       只留痕, 回路仍按自己的 tick 走 Sensor→Analyst→Planner→Executor。
    ③ 不能在 HTTP 请求里跑最长 900s 的 subprocess(Executor 的 timeout 上限)。
    同理不存 generatorURL / externalURL —— 那是攻击者可控的 URL, 落库即污染。

为什么 verdict 恒为 unknown
------------------------------------------------------------------
    store_ledger.verdict 的三值语义是**门禁裁决**(correct/incorrect/unknown)。
    收到一条告警既不是"正确"也不是"不正确", 伪造语义会直接污染
    recent_fail_count 的熔断计数与 Review 的准确率分母。

错误映射(fail-closed, 安全硬规则强制项③)
------------------------------------------------------------------
    ok=True            → 200, 服务层结果原样透出
    *_not_found        → 404
    其余 ok=False      → 503 + 服务层原始 body(ok/error/rows/count)
    枚举入参非法        → 400(与 document_parser_routes._check_enum 同口径)
    审批 decision 非法  → 409(ab63 的 ValueError→409 口径)
    "服务层说没查成"绝不回 200 —— 否则前端拿到的是一份"看起来正常但 rows 为空"
    的假数据, 那是比报错危险得多的失败模式。
"""

import hmac
import importlib
import json
import logging
import os

from fastapi import (APIRouter, Depends, Header, HTTPException, Query,
                     Request)
from fastapi.responses import JSONResponse

from services import pgops_store_service as store

logger = logging.getLogger(__name__)
router = APIRouter(tags=["PG运维自治回路(观测面/告警回调/L1审批)"])

# ---------------------------------------------------------------- 告警回调常量
ENV_ALERT_TOKEN = "PGOPS_ALERT_TOKEN"
MAX_BODY_BYTES = 1 << 20   # 1 MiB: Alertmanager 单批告警实测远小于此
MAX_ALERTS = 50            # 单次回调最多逐条落库的告警数(告警风暴保护)
MAX_DETAIL = 400           # ledger.detail 上限(掩码**之后**再截断)

# 本模块**全部**写端点(有且只有这两个)。
# test_pgops_routes_p0.py 遍历 router.routes 断言非 GET 路由集合与此逐字相等,
# 新增任何写端点都会让该测试失败 —— 这是"观测面不得夹带决策动作"的机械保障。
WRITE_EXEMPTIONS = (
    ("POST", "/api/alert/webhook"),
    ("POST", "/api/pgops/audit/{identifier}/decision"),
)

# 审批写面刻意排除 pending: 经 HTTP 把已裁决行改回 pending, 等于绕过审批
# 让同一条 runbook 重新排队执行, 且会把 Review 的样本数灌水。
DECISION_WRITE = (store.DECISION_APPROVED, store.DECISION_REJECTED,
                  store.DECISION_FALSE_ALERT)

# status 聚合的八个模块(键名即响应里的 modules 键)
_STATUS_MODULES = (
    ("store", "pgops_store_service"),
    ("policy", "pgops_policy_service"),
    ("sensor", "pgops_sensor_service"),
    ("analyst", "pgops_analyst_service"),
    ("planner", "pgops_planner_service"),
    ("executor", "pgops_executor_service"),
    ("review", "pgops_review_service"),
    ("notify", "pgops_notify_service"),
)


# ---------------------------------------------------------------- 公共工具
async def _require_admin(
        x_role: str | None = Header(default=None, alias="X-Role")) -> str:
    """观测面与审批面的统一鉴权(安全硬规则强制项②: 先鉴权再执行)

    X-Role 由 JWTAuthMiddleware 校验 Bearer 后注入; compat 模式下无 token 时
    中间件会剥离客户端伪造的身份头 ⇒ 这里拿不到 admin 就是真的不是 admin。
    """
    if x_role != "admin":
        raise HTTPException(403, "需要 X-Role: admin")
    return "admin"


def _respond(out: dict, *, not_found: str = ""):
    """服务层结果 → HTTP: ok 决定状态码, body 原样透出(见模块 docstring)"""
    if out.get("ok"):
        return out
    err = str(out.get("error") or "unknown")[:200]
    if not_found and err.startswith(not_found):
        raise HTTPException(404, err)
    return JSONResponse(out, status_code=503)


def _check_enum(value: str, allowed: tuple, field: str) -> None:
    """枚举入参白名单(服务层已是占位符绑定, 这里是第二道闸 + 更早的报错)"""
    if value and value not in allowed:
        raise HTTPException(400, f"{field}_invalid: {'/'.join(allowed)}")


def _clip(value: object, limit: int) -> str:
    return str(value or "").strip()[:limit]


#: `store.status()` 回显 db_path(部署机绝对路径), 硬规则⑩ 禁止内部路径出网。
#: 用「后缀改写」而不是 `if key == "store"` 的逐模块分支: 将来任何模块的 status()
#: 新增 *_path / *_file 字段都会被同一道闸挡住, 不必"记得回来改路由"。
#: 改写成 *_exists 布尔: 运维真正要知道的是"库文件在不在", 不是它在哪。
_PATH_SUFFIXES = ("_path", "_file")


def _mask_paths(out: dict) -> dict:
    for key in [k for k in out if k.endswith(_PATH_SUFFIXES)]:
        new_key = key.removesuffix("_path").removesuffix("_file") + "_exists"
        out[new_key] = bool(out.pop(key))
    return out


# ================================================================ 观测面(全 GET)
@router.get("/api/pgops/status", dependencies=[Depends(_require_admin)])
def get_status():
    """八模块 status() 聚合(排障首站)

    整体 ok = **聚合本身有没有炸**, 而不是"八个模块都自报 ok"。理由是实测:
        · sensor / analyst / planner / review 的 status() 压根没有 ok 键;
        · notify 在转发关闭时自报 ok=False(常态 —— 裁定④: 台账即真值);
        · policy 在 OPA 不可信或被显式停用时自报 ok=False(fail-closed 生效)。
      三者叠加会让 `all(...)` 在**正常生产配置下恒 False** ⇒ 端点恒 503,
      即观测面在最需要看降级的那一刻失声(违反红线②)。
    故健康度分四档回显, HTTP 状态码只表达"观测面自己坏没坏":
        healthy    模块自报 ok=True
        degraded   模块自报 ok=False(含 fail-closed 生效与转发关闭两种常态)
        unreported 模块没有 ok 键 —— 缺 ok 不等于不健康, 不能读成 False
        failed     import/调用抛异常, 或返回的不是 dict ⇒ 计入整体 ok=False
    单模块异常只回 {"ok": False, "error": "<异常类名>"} —— **不带异常消息**,
    因为消息里可能有 DSN / 绝对路径 / SQL 片段(安全硬规则禁止项⑩)。

    开销提示: pgops_policy_service **没有 catalog 缓存**(每次真跑一次 OPA
    子进程), 故本端点会触发约 3 次 OPA 调用(policy/review/analyst 各一次)。
    刻意不做缓存: 缓存会让"改了 rego 但状态面还是旧结论"这种漂移更难查。
    """
    modules: dict = {}
    buckets: dict = {"healthy": [], "degraded": [], "unreported": [],
                     "failed": []}
    for key, name in _STATUS_MODULES:
        try:
            out = importlib.import_module(f"services.{name}").status()
        except Exception as e:
            logger.error("pgops_status_module_failed(%s): %s", key, e,
                         exc_info=True)
            modules[key] = {"ok": False, "error": e.__class__.__name__}
            buckets["failed"].append(key)
            continue
        if not isinstance(out, dict):
            logger.error("pgops_status_not_dict(%s): %s", key,
                         out.__class__.__name__)
            modules[key] = {"ok": False, "error": "status_not_dict"}
            buckets["failed"].append(key)
            continue
        modules[key] = _mask_paths(out)
        flag = modules[key].get("ok")
        if flag is True:
            buckets["healthy"].append(key)
        elif flag is False:
            buckets["degraded"].append(key)
        else:
            buckets["unreported"].append(key)
    failed = buckets["failed"]
    return {"ok": not failed, "modules": modules, **buckets,
            "module_count": len(_STATUS_MODULES),
            "checked_at": store.utcnow(),
            "error": ",".join(failed)[:200]}


@router.get("/api/pgops/ledger", dependencies=[Depends(_require_admin)])
def get_ledger(
        event: str = "", scope: str = "", ref_id: str = "",
        verdict: str = "",
        limit: int = Query(default=200, ge=1, le=500)):
    """store_ledger 流水(倒序)。红线②的落地口: 任何降级都在这里有一条。

    event 不做白名单: 服务层是占位符绑定(无注入面), 而白名单会让"新增事件名"
    在观测面上静默变成 400 —— 那是维护陷阱, 不是安全收益。
    """
    return _respond(store.list_ledger(
        event=event, scope=scope, ref_id=ref_id, verdict=verdict,
        limit=limit))


@router.get("/api/pgops/config", dependencies=[Depends(_require_admin)])
def get_config():
    """ops_config 全量(白名单键, 不含任何密钥; 密钥一律只走环境变量)"""
    return _respond(store.list_config())


@router.get("/api/pgops/catalog", dependencies=[Depends(_require_admin)])
def get_catalog():
    """OPA action_meta 全量 —— 黑名单与档位天花板的**单一真值**"""
    from services import pgops_policy_service as policy
    return _respond(policy.catalog())


@router.get("/api/pgops/gates", dependencies=[Depends(_require_admin)])
def get_gates():
    """L0→L1 / L1→L2 量化准入闸门现值(返回副本, 改不动生产常量)"""
    from services import pgops_review_service as review
    return review.gates()


@router.get("/api/pgops/metrics", dependencies=[Depends(_require_admin)])
def get_metrics(
        metric_name: str = "", source: str = "",
        limit: int = Query(default=100, ge=1, le=500)):
    """指标时序行(倒序, tags_json 已还原成 tags 字典)"""
    return _respond(store.list_metrics(
        metric_name, source=source, limit=limit))


@router.get("/api/pgops/metrics/stats", dependencies=[Depends(_require_admin)])
def get_metrics_stats(
        metric_name: str = "",
        window_hours: float = Query(default=24.0, gt=0, le=8760.0)):
    """窗口内按 metric_name 聚合 n/min/max/avg/sum/last"""
    return _respond(store.metrics_stats(
        metric_name, window_hours=window_hours))


@router.get("/api/pgops/slowsql", dependencies=[Depends(_require_admin)])
def get_slow_sql(
        db_name: str = "", queryid: str = "",
        min_mean_time: float = Query(default=0.0, ge=0),
        limit: int = Query(default=50, ge=1, le=500)):
    """慢 SQL 快照(文本已在入库前经 redact_query 截断 + 字面量掩码)"""
    return _respond(store.list_slow_sql(
        db_name=db_name, queryid=queryid, min_mean_time=min_mean_time,
        limit=limit))


@router.get("/api/pgops/slowsql/stats", dependencies=[Depends(_require_admin)])
def get_slow_sql_stats(
        window_hours: float = Query(default=24.0, gt=0, le=8760.0),
        limit: int = Query(default=20, ge=1, le=200)):
    """窗口内慢 SQL 聚合(按 queryid 归并)"""
    return _respond(store.slow_sql_stats(window_hours=window_hours,
                                        limit=limit))


@router.get("/api/pgops/knowledge", dependencies=[Depends(_require_admin)])
def get_knowledge_list(
        category: str = "", keyword: str = "",
        limit: int = Query(default=50, ge=1, le=500)):
    """知识库列表(不含向量正文)"""
    return _respond(store.list_knowledge(
        category=category, keyword=keyword, limit=limit))


@router.get("/api/pgops/knowledge/{knowledge_id}",
            dependencies=[Depends(_require_admin)])
def get_knowledge_one(knowledge_id: str):
    """单条知识全文(含 hash_embed 向量与 backend 标记)"""
    return _respond(store.get_knowledge(knowledge_id),
                    not_found="knowledge_not_found")


@router.get("/api/pgops/reports", dependencies=[Depends(_require_admin)])
def get_reports(
        send_status: str = "",
        limit: int = Query(default=20, ge=1, le=200)):
    """巡检/日报列表(不含 markdown 全文)"""
    return _respond(store.list_reports(send_status=send_status, limit=limit))


@router.get("/api/pgops/reports/{report_id}",
            dependencies=[Depends(_require_admin)])
def get_report_one(report_id: str):
    """单条报告全文(report_markdown + risk_summary)"""
    return _respond(store.get_report(report_id),
                    not_found="report_not_found")


@router.get("/api/pgops/audit", dependencies=[Depends(_require_admin)])
def get_audit_list(
        human_decision: str = "", action_key: str = "",
        risk_level: str = "", autonomy_upper: str = "",
        window_days: float = Query(default=0.0, ge=0, le=3650.0),
        limit: int = Query(default=100, ge=1, le=500)):
    """人工审批台账列表(human_decision 走 store.DECISIONS 白名单)"""
    _check_enum(human_decision, store.DECISIONS, "human_decision")
    return _respond(store.list_audit(
        human_decision=human_decision, action_key=action_key,
        risk_level=risk_level, autonomy_upper=autonomy_upper,
        window_days=window_days, limit=limit))


# 必须声明在 /api/pgops/audit/{identifier} 之前, 否则 "stats" 会被路径参数吞掉
@router.get("/api/pgops/audit/stats", dependencies=[Depends(_require_admin)])
def get_audit_stats(
        window_days: float = Query(default=30.0, gt=0, le=3650.0),
        action_key: str = "", autonomy_upper: str = ""):
    """量化准入的**唯一取数口**(Review 也走这里, 二者不会漂移)"""
    return _respond(store.audit_stats(
        window_days=window_days, action_key=action_key,
        autonomy_upper=autonomy_upper))


@router.get("/api/pgops/audit/{identifier}",
            dependencies=[Depends(_require_admin)])
def get_audit_one(identifier: str):
    """单条审批行(吃 audit_id 或 runbook_id, 含 suggestion_text 全文)"""
    return _respond(store.get_audit(identifier),
                    not_found="audit_not_found")


@router.get("/api/pgops/notify", dependencies=[Depends(_require_admin)])
def get_notify_list(
        status: str = "", notify_type: str = "", runbook_id: str = "",
        limit: int = Query(default=50, ge=1, le=500)):
    """通知台账(status 走 store.NOTIFY_STATUSES 白名单)

    刻意**不**暴露 store.pending_notify: 它的 SELECT 含 content 正文, 而告警
    正文可能带 SQL 片段与内部指标(红线①: 敏感数据不出对外视图)。
    """
    _check_enum(status, store.NOTIFY_STATUSES, "status")
    return _respond(store.list_notify(
        status=status, notify_type=notify_type, runbook_id=runbook_id,
        limit=limit))


@router.get("/api/pgops/notify/stats", dependencies=[Depends(_require_admin)])
def get_notify_stats(
        window_days: float = Query(default=7.0, gt=0, le=3650.0)):
    """通知投递统计: by_status + degraded_reasons + pending_backlog

    pending_backlog 走**全表**不按窗口(积压是存量概念), 故观测面无需再调
    pending_notify 补计数。裁定④: 台账即真值, 转发关闭时 status=degraded。
    """
    return _respond(store.notify_stats(window_days=window_days))


@router.get("/api/pgops/review", dependencies=[Depends(_require_admin)])
def get_review():
    """档位评审**预览**(persist=False ⇒ 零写入, 不落 ops_report)

    run_review 的 docstring 明写 "persist=False 只出结论不落 ops_report
    (供测试与观测面预览用)" ⇒ GET 语义成立。要看历史评审落盘结果走
    /api/pgops/reports。
    """
    from services import pgops_review_service as review
    return _respond(review.run_review(persist=False))


@router.get("/api/pgops/circuit", dependencies=[Depends(_require_admin)])
def get_circuit(
        window_minutes: int = Query(default=30, ge=1, le=43200),
        action_key: str = ""):
    """熔断计数: 窗口内 event='execute' 且 verdict='incorrect' 的台账条数

    窗口默认值刻意**不**在本模块写死第二份真值 —— 阈值真值在
    policy.FAIL_WINDOW_MINUTES, 这里只是查询入参的默认值, 传 0/负数会被
    Query(ge=1) 挡成 422。count 为 **-1** 表示查询本身失败(不是"没失败过"),
    调用方必须当已熔断处理。
    """
    return _respond(store.recent_fail_count(
        window_minutes=window_minutes, action_key=action_key))


# ================================================================ 写端点(豁免)
@router.post("/api/alert/webhook")
async def alert_webhook(request: Request):
    """Alertmanager 告警回调(接活 prometheus/alertmanager.yml L34-45 死链)

    只做一件事: 把每条告警落成一条 store_ledger(event='alert',
    verdict='unknown')。不落 ops_metrics、不同步触发回路、不存外部 URL ——
    理由见模块 docstring。

    恒返 ok=True(除鉴权/体积/解析失败): store.ledger **自身永不抛异常**
    (首次失败补建表重试一次, 仍失败只写日志), 降级在台账与日志里可见;
    Alertmanager 只关心 2xx, 回 5xx 会让它反复重投同一批告警。
    """
    # ① 鉴权在读 body 之前(安全硬规则强制项②): 未授权请求不该消耗解析成本,
    #    更不该让它的字节进我们的内存与台账。
    _check_alert_token(request.headers.get("authorization", ""))

    # ② 边流式读边卡上限: 用 await request.body() 会先把整个 body 拉进内存
    #    再判断大小, 那等于没有上限。
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise HTTPException(
                413, f"告警体超过上限 {MAX_BODY_BYTES} 字节")
        chunks.append(chunk)

    # ③ 解析(真实外部边界: Alertmanager 恒发合法 JSON 对象, 但端口一旦可达
    #    就可能被别的东西打, 故 400 是必要而非多余的防御)
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "alert_payload_invalid_json") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "alert_payload_not_object")

    from services import pgops_notify_service as notify

    alerts = payload.get("alerts")
    alerts = alerts if isinstance(alerts, list) else []
    batch_status = _clip(payload.get("status"), 20)
    receiver = _clip(payload.get("receiver"), 120)

    if not alerts:
        # 空回调也要留痕: 零痕迹的回调就是静默失败(红线②)
        store.ledger(store.EVENT_ALERT, verdict="unknown",
                     scope="alert_empty", ref_id="",
                     detail=notify.mask_text(
                         f"{batch_status} receiver={receiver} alerts=0"
                     )[:MAX_DETAIL])
        return {"ok": True, "received": 0, "recorded": 0,
                "event": store.EVENT_ALERT}

    recorded = 0
    for alert in alerts[:MAX_ALERTS]:
        if not isinstance(alert, dict):
            continue
        labels = alert.get("labels")
        labels = labels if isinstance(labels, dict) else {}
        annots = alert.get("annotations")
        annots = annots if isinstance(annots, dict) else {}
        alertname = _clip(labels.get("alertname"), 120) or "none"
        severity = _clip(labels.get("severity"), 20) or "none"
        fingerprint = _clip(alert.get("fingerprint"), 64)
        a_status = _clip(alert.get("status"), 20) or batch_status
        summary = _clip(annots.get("summary") or annots.get("description"),
                        MAX_DETAIL)
        # **先掩码后截断**: 反过来会把一条密钥切成半截留在正文里
        detail = notify.mask_text(
            f"{a_status} severity={severity} receiver={receiver} "
            f"summary={summary}")[:MAX_DETAIL]
        store.ledger(store.EVENT_ALERT, verdict="unknown",
                     scope=alertname, ref_id=fingerprint, detail=detail)
        recorded += 1

    if len(alerts) > MAX_ALERTS:
        # 超出部分不逐条落库(告警风暴保护), 但必须留一条"我截断了"的痕迹,
        # 否则事后看台账会以为只收到了 MAX_ALERTS 条。
        store.ledger(store.EVENT_ALERT, verdict="unknown",
                     scope="alert_truncated", ref_id="",
                     detail=f"received={len(alerts)} recorded={recorded}")

    return {"ok": True, "received": len(alerts), "recorded": recorded,
            "event": store.EVENT_ALERT}


def _check_alert_token(authorization: str) -> None:
    """Bearer Token 校验(fail-closed, 复刻 mcp_server_service.check_token 口径)

    - env 未配置 ⇒ 拒绝所有回调(不是"放行", 安全硬规则强制项③);
    - hmac.compare_digest 走 utf-8 bytes 面: 既防时序侧信道, 也防 str 比对
      在含非 ASCII 时抛 TypeError。
    """
    expected = os.environ.get(ENV_ALERT_TOKEN, "").strip()
    if not expected:
        raise HTTPException(
            403, f"{ENV_ALERT_TOKEN} 未配置——拒绝所有告警回调"
                 f"(配置后重启生效)")
    value = (authorization or "").strip()
    token = value[7:].strip() if value[:7].lower() == "bearer " else ""
    if not token or not hmac.compare_digest(token.encode("utf-8"),
                                            expected.encode("utf-8")):
        raise HTTPException(403, "告警回调 Token 无效或缺失")


@router.post("/api/pgops/audit/{identifier}/decision",
             dependencies=[Depends(_require_admin)])
def post_decision(identifier: str, body: dict):
    """L1 人工审批: 把一条 pending 的审计行裁成 approved/rejected/false_alert

    Body: {"decision": "approved|rejected|false_alert", "execute_result"?: ""}

    **只记录裁决, 不触发执行** —— Executor 按自己的 tick 读已批准行, 审批
    端点里同步跑 subprocess 等于把最长 900s 的重活压在 HTTP 请求上, 且会让
    "谁批准了谁就顺手执行了"这条审计链断掉。
    """
    decision = str((body or {}).get("decision") or "").strip()
    if decision not in DECISION_WRITE:
        raise HTTPException(409, f"decision_invalid: {'/'.join(DECISION_WRITE)}")
    out = store.decide_audit(
        identifier, decision,
        execute_result=str((body or {}).get("execute_result") or ""))
    if out.get("ok") and out.get("matched") is False:
        raise HTTPException(404, "audit_not_found")
    return _respond(out)


def register_pgops_routes(app) -> None:
    """装配到 FastAPI 应用(main.py 调用)"""
    # 建表放在装配期而不是每个请求里: 幂等且只做一次, 避免首个 GET 因
    # "no such table" 直接 503。建表失败不阻断 app 启动 —— 观测面挂了不该
    # 连累主服务, 真正的错误会在首次请求时经 _respond 暴露出来。
    try:
        store.init_db()
    except Exception as e:
        logger.error("pgops_init_db_failed(观测面将在请求期报错): %s", e)
    app.include_router(router)
