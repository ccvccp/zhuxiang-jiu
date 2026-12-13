"""PG 运维自治回路 · HTTP 面 P0 测试(20 个 GET 观测面 + 2 个豁免写端点)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_routes_p0.py -q -o log_cli=false

本文件钉死的是**契约**而不是实现细节, 四组不可回退的承诺:
    ① 写面收口: 非 GET 路由集合与 routes.WRITE_EXEMPTIONS 逐字相等 —— 观测面
       不得夹带决策动作("谁看了谁就顺手执行了"会让审计链断掉)。
    ② fail-closed 出网: 服务层 ok=False ⇒ 503, 而不是"200 + 空 rows"。最典型的
       是 PGOPS_OPA_MODE=off 下的 /api/pgops/catalog —— 它返 503 才是**正确**
       形态, 返 200 空列表会被运维误读成"没有黑名单动作"。
    ③ 内部细节不出网: store.status() 的 db_path(部署机绝对路径)必须被改写成
       db_exists 布尔(安全硬规则禁止项⑩); 通知正文一律不出现在 /notify 列表
       (红线①: 正文可能带 SQL 片段与内部指标)。
    ④ 机器端点鉴权: /api/alert/webhook 的 Token 未配置即拒绝所有回调(安全硬规则
       强制项③), detail 先掩码后截断, 体积超限在读完之前就得断。

★ 为什么夹具用 PGOPS_OPA_MODE=off 而不是 eval
    eval 模式下每个含 catalog 的端点都会真跑一次 OPA 子进程(policy 侧**没有**
    catalog 缓存), 单是 /api/pgops/status 一条用例就要起约 3 个子进程。本文件验
    的是 HTTP 面的形状与错误映射, 不是 rego 结论 —— rego 的地面真相由
    test_pgops_policy_p0.py / test_pgops_review_p0.py 用真 OPA 覆盖。
    off 模式同时让 policy 自报 ok=False, 正好顺带钉住 status 的 degraded 档位。

★ 已知事实: run_review(persist=False) **不是**零写入
    它跳过 ops_report 落盘, 但仍写一条 store_ledger(review / review_skip)。
    故"零写入"只能断言 ops_report 行数不变(见 D 组两条相邻用例), 谁把它写成
    "零台账"都会得到一条假失败。
"""
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.pgops_routes as routes
from core import auth_middleware
from services import pgops_notify_service as notify
from services import pgops_planner_service as planner
from services import pgops_policy_service as policy
from services import pgops_review_service as review
from services import pgops_store_service as store

ADMIN = {"X-Role": "admin"}
MAIN_PY = Path(__file__).resolve().parent / "main.py"

# 路由表的**磁盘实况**(不是手抄清单): 新增/删改端点会自动改变这里的取值,
# 于是"写面收口"与"GET 数量"两条断言同时生效, 不必回来改测试常量。
_ROUTES = [(m, r.path) for r in routes.router.routes for m in sorted(r.methods)]
WRITE_PAIRS = tuple(p for p in _ROUTES if p[0] != "GET")
GET_PATHS = [p[1] for p in _ROUTES if p[0] == "GET"]
#: "空库应全 200 且带 {ok,...} 外壳"的端点集。排除两类:
#:   ① 带路径参的三条要先播种才有 200(F 组专项用例钉);
#:   ② 不套外壳的两个: /catalog 在 MODE_OFF 下 fail-closed 返 503(C 组钉),
#:      /gates 是纯常量回显、返 JSON 数组(C 组钉)。
PLAIN_GET_PATHS = [p for p in GET_PATHS if "{" not in p and p not in
                   ("/api/pgops/catalog", "/api/pgops/gates")]

#: count() 的表名白名单 —— 本文件不接受任何外部输入, 但仍不留 SQL 拼接口子
_TABLES = ("store_ledger", "ops_report", "ops_audit", "ops_knowledge",
           "notify_log")


# =================================================================== 夹具与工具
def _isolate(tmp_path, monkeypatch) -> None:
    """硬隔离: DB 落 tmp_path, 策略引擎显式停用, 通知转发强制关闭

    不设 store._ENV_HOME 会写进 d:\\网站架构设计\\.trae\\pgops.db(store.home()
    回落到 repo 上上级), 测试跑一次就污染工作区一次。
    notify._ENV_FORWARD=off 是硬要求: 测试绝不能真往企微/邮件投消息。
    """
    monkeypatch.setenv(store._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(store._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(store._ENV_PG_ENABLED, raising=False)
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_OFF)
    monkeypatch.delenv(policy._ENV_OPA_BIN, raising=False)
    monkeypatch.delenv(policy._ENV_OPA_URL, raising=False)
    monkeypatch.delenv(policy._ENV_TZ_OFFSET, raising=False)
    monkeypatch.delenv(policy._ENV_POLICY_DIR, raising=False)
    monkeypatch.delenv(policy._ENV_OPA_TIMEOUT, raising=False)
    monkeypatch.delenv(planner._ENV_MAX_RUNBOOKS, raising=False)
    monkeypatch.delenv(planner._ENV_MAINTAIN_OVERRIDE, raising=False)
    monkeypatch.delenv(planner._ENV_NOTIFY, raising=False)
    monkeypatch.setenv(notify._ENV_FORWARD, "off")
    monkeypatch.delenv(notify._ENV_ADMIN_ID, raising=False)
    monkeypatch.delenv(notify._ENV_CHANNEL, raising=False)
    monkeypatch.delenv(notify._ENV_TIMEOUT, raising=False)
    monkeypatch.delenv(review._ENV_NOTIFY, raising=False)
    # 未配置即拒绝所有回调(fail-closed), 需要 Token 的用例自行 _arm_token
    monkeypatch.delenv(routes.ENV_ALERT_TOKEN, raising=False)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """只装配 pgops 路由的空 app: 不 import main, 避免把整个后端拖进测试

    register_pgops_routes 内部已调 store.init_db(), 故建表在这里一并完成。
    """
    _isolate(tmp_path, monkeypatch)
    app = FastAPI()
    routes.register_pgops_routes(app)
    with TestClient(app) as c:
        yield c


def rows(sql: str, params: tuple = ()) -> list[dict]:
    conn = store.connect()
    try:
        return store._rows(conn.execute(sql, params))
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def count(table: str) -> int:
    assert table in _TABLES, f"表名必须取自白名单常量: {table}"
    return len(rows("SELECT * FROM " + table))


def ledger(event: str, scope: str = "") -> list[dict]:
    sql = "SELECT * FROM store_ledger WHERE event=?"
    params: tuple = (event,)
    if scope:
        sql = sql + " AND scope=?"
        params = params + (scope,)
    return rows(sql + " ORDER BY id", params)


def url(path: str, ident: str = "nope") -> str:
    """把路由模板里的 {identifier} 之类替换成实参, 避免测试里手写第二份路径"""
    return re.sub(r"\{[^}]+\}", ident, path)


def arm_token(monkeypatch, token: str = "s3cr3t-token") -> str:
    monkeypatch.setenv(routes.ENV_ALERT_TOKEN, token)
    return token


def bearer(token: str) -> dict:
    return {"authorization": f"Bearer {token}"}


def alert(name: str = "PgConnectionsHigh", *, fingerprint: str = "fp-1",
          severity: str = "critical", status: str = "firing",
          summary: str = "") -> dict:
    """一条 Alertmanager 告警的最小合法形状(prometheus/alertmanager.yml 实发形态)"""
    out = {"status": status, "fingerprint": fingerprint,
           "labels": {"alertname": name, "severity": severity}}
    if summary:
        out["annotations"] = {"summary": summary}
    return out


def seed_audit(runbook_id: str, action_key: str = "pg_reload_conf") -> str:
    """播种一行待审批台账, 返回 audit_id(= sha256(runbook_id) 内容键)"""
    out = store.record_audit(runbook_id, action_key, action_name="重载配置",
                             confidence=91.0, risk_level="low",
                             autonomy_upper="L1", suggestion_text="建议执行")
    assert out["ok"], out
    return str(out["ids"][0])


# ============================================== A 组: 写面收口(观测面不得夹带决策)
def test_non_get_routes_are_exactly_the_two_write_exemptions():
    """★ 本文件的头号契约: 非 GET 路由集合与 WRITE_EXEMPTIONS **逐字**相等

    新增任何写端点(尤其"顺手加个 POST /execute")都会让这条失败。这不是形式主义:
    Executor 按自己的 tick 读已批准行, 而"批准"与"执行"合成一个 HTTP 动作会让
    ops_audit 的审计链断掉 —— 谁批准的、谁执行的、隔了多久, 全部查不出来。
    """
    assert WRITE_PAIRS == routes.WRITE_EXEMPTIONS
    assert {m for m, _ in WRITE_PAIRS} == {"POST"}


def test_observation_surface_exposes_twenty_get_routes():
    assert len(GET_PATHS) == 20
    assert all(p.startswith("/api/pgops/") for p in GET_PATHS)
    assert len(set(GET_PATHS)) == len(GET_PATHS), "GET 路径不得重复"


@pytest.mark.parametrize("path", GET_PATHS)
def test_every_get_route_declares_admin_dependency(path):
    """鉴权必须挂在**每条**路由上, 不能靠 APIRouter(dependencies=[...]) 全局挂

    全局挂会把 /api/alert/webhook 一起锁死(机器端点没有 X-Role 头), 于是当年
    为了"少写几遍 Depends"省事的做法反而会让告警链再次变死链。逐条声明 +
    本用例遍历, 才是两头都不漏的形态。
    """
    route = next(r for r in routes.router.routes if r.path == path)
    calls = [getattr(d, "dependency", None) for d in route.dependencies]
    assert routes._require_admin in calls, f"{path} 缺 _require_admin 前置鉴权"


def test_webhook_is_jwt_exempt_but_observation_surface_is_not():
    """机器回调仅按方法豁免(webhook 只放 POST), 观测面不得进豁免名单

    不放行 webhook ⇒ JWTAuthMiddleware 会把它的 Bearer 当 JWT 校验并 401, 请求
    根本到不了路由(等于回到死链); 但豁免不等于无鉴权, Token 校验由路由层承担。
    反过来, 任何 /api/pgops/* 进了 PUBLIC_EXACT 就是匿名可读运维内部状态。
    """
    assert auth_middleware.is_public_path("/api/alert/webhook", "POST")  # 仅 POST 豁免
    leaked = [p for p in auth_middleware.PUBLIC_EXACT if p.startswith("/api/pgops/")]
    assert leaked == [], f"观测面不得匿名可达: {leaked}"


def test_main_py_registers_pgops_routes():
    """装配点钉死: 路由文件写得再全, main.py 不 include 就等于没有这个 HTTP 面"""
    text = MAIN_PY.read_text(encoding="utf-8")
    assert "register_pgops_routes(app)" in text
    assert "from routes.pgops_routes import register_pgops_routes" in text


# ================================================== B 组: /api/pgops/status 聚合
def test_status_buckets_are_mutually_exclusive_and_cover_all_modules(client):
    """四档必须互斥且并集 == 八个模块键 —— 否则"某个模块从状态面消失"无人察觉

    整体 ok 的语义是**聚合本身有没有炸**(failed 为空), 不是"八个模块都自报 ok"。
    后者在正常生产配置下恒为 False(sensor/analyst/planner/review 的 status() 压根
    没有 ok 键; notify 转发关闭时自报 ok=False; policy 在 off 模式自报 ok=False),
    于是端点恒 503 —— 观测面在最需要看降级的那一刻失声(违反红线②)。
    """
    resp = client.get("/api/pgops/status", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["module_count"] == 8
    assert set(body["modules"]) == {k for k, _ in routes._STATUS_MODULES}
    buckets = ("healthy", "degraded", "unreported", "failed")
    seen: list[str] = []
    for name in buckets:
        assert isinstance(body[name], list)
        seen.extend(body[name])
    assert len(seen) == len(set(seen)) == 8, f"四档必须互斥且全覆盖: {seen}"
    assert body["failed"] == []
    assert body["ok"] is True
    assert body["error"] == ""


def test_status_masks_absolute_db_path(client, tmp_path):
    """硬规则禁止项⑩: 部署机绝对路径不得出网, 改写成 *_exists 布尔

    运维真正要知道的是"库文件在不在", 不是它在哪。用后缀改写而不是
    `if key == "store"` 的逐模块分支: 将来任何模块的 status() 新增 *_path /
    *_file 字段都会被同一道闸挡住, 不必"记得回来改路由"。
    """
    resp = client.get("/api/pgops/status", headers=ADMIN)
    assert resp.status_code == 200
    text = resp.text
    assert "db_path" not in text
    assert str(tmp_path) not in text, "响应里出现了部署机绝对路径"
    st = resp.json()["modules"]["store"]
    assert st["db_exists"] is True


def test_status_reports_degraded_modules_without_failing_the_endpoint(client):
    """off 模式 + 转发关闭 ⇒ policy/notify 自报 ok=False, 但那是**常态降级**

    它们必须落进 degraded 而不是 failed: fail-closed 生效与"运维没配转发"都不是
    观测面自己的故障, 把两者混为一谈会让 /status 永远红, 红灯看多了就没人看了。
    """
    body = client.get("/api/pgops/status", headers=ADMIN).json()
    for key in ("policy", "notify"):
        assert body["modules"][key]["ok"] is False
        assert key in body["degraded"]
        assert key not in body["failed"]
    assert body["ok"] is True


# ============================== C 组: fail-closed 出网(catalog 503 / gates 副本)
def test_catalog_returns_503_when_policy_engine_is_off(client):
    """★ 这条断言的是 503, 不是 200 —— 写反了就是把 fail-closed 改成 fail-open

    policy.catalog() 在 off 模式下 actions 恒为 {} ⇒ ok = bool(actions) = False
    ⇒ _respond 走 503。若这里返 200 + 空列表, 运维会读成"当前没有任何黑名单
    动作", 于是 drop_table / alter_role / delete_data 看起来是"被允许的"。
    """
    resp = client.get("/api/pgops/catalog", headers=ADMIN)
    assert resp.status_code == 503
    body = resp.json()
    assert body["ok"] is False
    assert body["count"] == 0
    assert body["actions"] == {}
    assert policy.REASON_MODE_OFF in body["degraded"]


def test_gates_returns_copies_not_references_to_the_source_of_truth(client):
    """闸门现值可读, 但改不动生产常量: gates() 返 [dict(GATES[n]) ...] 拷贝列表

    "升档门槛"一旦被运行期可改, 就等于开出一条"把门槛调成 0 然后自动升档"的
    提权通道。gates() 不走 _respond 是刻意的: 它是纯常量回显, 没有降级形态,
    故响应体是 JSON **数组**而非 {ok,...} 外壳(本用例即钉住这一契约)。
    门槛值全是标量(int/float/bool/str), 浅拷贝 dict() 已足够隔离顶层键。
    """
    resp = client.get("/api/pgops/gates", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list)
    assert len(body) == len(review.GATES) == 2
    assert [g["gate"] for g in body] == list(review.GATE_ORDER)
    assert body == [dict(review.GATES[n]) for n in review.GATE_ORDER]

    before = dict(review.GATES[review.GATE_L0_L1])
    body[0]["min_samples"] = 0
    body[0].clear()
    assert review.gates()[0] == before, "gates() 必须返回拷贝"
    assert review.GATES[review.GATE_L0_L1] == before, "生产常量不得被响应体改动"


def test_circuit_reports_zero_failures_on_empty_ledger(client):
    """count=0 是"窗口内没失败过", count=-1 才是"查询本身失败"—— 二者不得混淆"""
    resp = client.get("/api/pgops/circuit", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["count"] == 0
    assert body["window_minutes"] == 30


# ======================================= D 组: /api/pgops/review 预览(零报告落盘)
def test_review_preview_returns_200_and_writes_no_report_row(client):
    """GET 语义成立的前提: persist=False ⇒ ops_report 行数一条都不增

    off 模式下 catalog 掉线 ⇒ catalog_ok=False, 但 planner 仍会现算出 runbook 集
    ⇒ 评审照跑, 每行各记一条 unknown 降级。这不是"故障被吞掉": catalog_ok 仍如实
    回显 False, 运维看得到评审是在没有动作目录的前提下跑的。
    """
    before = count("ops_report")
    resp = client.get("/api/pgops/review", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["catalog_ok"] is False
    # ★ action_count = len(rows)(review_all L792), rows 是**逐 runbook 的评审行**,
    # 由 planner 现算得出, 与 catalog 是否可用无关 ⇒ MODE_OFF 下依然非零。catalog
    # 掉线只让每行各记一条 verdict=unknown 的降级台账, 不会让评审"看起来没跑"。
    assert body["action_count"] == len(body["rows"]) > 0
    # ★ 汇总 verdict 取**最坏值**(review_all L778-782: incorrect > unknown > correct)。
    # catalog 掉线时 evaluate_action 对每个动作判的都是 unknown ⇒ 汇总必然是 unknown,
    # **不是** correct。200 的依据是恒等式 ok is (verdict != incorrect): unknown 属于
    # "数据不完整, 不敢下结论"的 fail-closed 形态, 不是故障 ⇒ 不该把端点打成 503。
    assert body["verdict"] == review.V_UNKNOWN
    assert body["ok"] is True
    assert {r["verdict"] for r in body["rows"]} == {review.V_UNKNOWN}
    assert body["report_id"] == ""
    assert count("ops_report") == before, "persist=False 不得落 ops_report"


def test_review_preview_still_leaves_a_ledger_row(client):
    """★ 钉住事实: persist=False **不等于**零写入, store_ledger 仍有一条

    红线②要求一切降级都进台账, 评审跑空恰恰是最该留痕的时刻。谁把上一条用例
    的"零写入"理解成"零台账", 这条会立刻拦住他。
    """
    before = count("store_ledger")
    resp = client.get("/api/pgops/review", headers=ADMIN)
    assert resp.status_code == 200
    assert count("store_ledger") > before
    events = {r["event"] for r in rows(
        "SELECT event FROM store_ledger WHERE event IN (?,?)",
        (review.EVENT_REVIEW, review.EVENT_REVIEW_SKIP))}
    assert events <= {review.EVENT_REVIEW, review.EVENT_REVIEW_SKIP}
    assert events, "评审必须留下 review / review_skip 之一"


# ==================================================== E 组: 鉴权(403 优先于 422)
@pytest.mark.parametrize("path", GET_PATHS)
def test_observation_endpoints_reject_missing_role_header(client, path):
    resp = client.get(url(path))
    assert resp.status_code == 403, f"{path} 缺 X-Role 必须 403"
    assert "X-Role" in resp.json()["detail"]


@pytest.mark.parametrize("path", GET_PATHS)
def test_observation_endpoints_reject_non_admin_role(client, path):
    assert client.get(url(path),
                      headers={"X-Role": "viewer"}).status_code == 403


def test_auth_check_runs_before_query_validation(client):
    """FastAPI 先解析子依赖(_require_admin)再校验本路由 query ⇒ 403 压过 422

    顺序反了就会变成"未鉴权的调用方能通过 422 响应体摸出参数名与取值范围",
    那是一份免费的接口探测清单。
    """
    resp = client.get("/api/pgops/ledger?limit=0&event=x")
    assert resp.status_code == 403
    assert "detail" in resp.json()


# ============================================ F 组: 只读端点的响应外壳与参数边界
@pytest.mark.parametrize("path", PLAIN_GET_PATHS)
def test_plain_observation_endpoints_return_200_on_empty_db(client, path):
    """空库(刚 init_db)下除 catalog 外全部 200 —— 没数据不是故障

    _read_result 的 ok = not err, 空 rows 且无 SQL 错误 ⇒ ok=True。若哪个端点在
    这里返 503, 说明它把"没数据"错当成了"没查成"。
    """
    resp = client.get(path, headers=ADMIN)
    assert resp.status_code == 200, f"{path} → {resp.status_code} {resp.text[:200]}"
    assert resp.json()["ok"] is True


def test_audit_stats_is_not_swallowed_by_identifier_route(client):
    """/audit/stats 必须声明在 /audit/{identifier} 之前, 否则 "stats" 被当 id

    被吞掉的症状非常隐蔽: 返 404 audit_not_found, 看起来像"没有这条审计",
    而真相是量化准入的唯一取数口整个没了。
    """
    resp = client.get("/api/pgops/audit/stats", headers=ADMIN)
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


@pytest.mark.parametrize("path,expected", (
    ("/api/pgops/knowledge/{knowledge_id}", "knowledge_not_found"),
    ("/api/pgops/reports/{report_id}", "report_not_found"),
    ("/api/pgops/audit/{identifier}", "audit_not_found"),
))
def test_single_getters_return_typed_404(client, path, expected):
    """三个单条 getter 的 not_found 前缀是契约: 404 而不是 503

    没有这道映射, "查不到"会退化成 503 —— 前端会当成服务故障去重试, 而正确
    行为是提示"这条不存在"。
    """
    resp = client.get(url(path, "does-not-exist"), headers=ADMIN)
    assert resp.status_code == 404
    assert resp.json()["detail"].startswith(expected)


def test_single_getters_return_200_after_seeding(client):
    kid = store.upsert_knowledge("连接池打满处置", "先看 pg_stat_activity",
                                 category="runbook")
    assert kid["ok"], kid
    rid = store.record_report("# 巡检\n无异常", risk_summary={"level": "low"})
    assert rid["ok"], rid
    aid = seed_audit("rb-2026-1106-01")

    knowledge_id = rows("SELECT id FROM ops_knowledge")[0]["id"]
    report_id = rows("SELECT id FROM ops_report")[0]["id"]

    one = client.get(f"/api/pgops/knowledge/{knowledge_id}", headers=ADMIN)
    assert one.status_code == 200
    row = one.json()["row"]
    assert row["title"] == "连接池打满处置"
    assert "embed_json" not in row, "store 层应已把 embed_json 还原成 vector"
    assert isinstance(row["vector"], list)

    two = client.get(f"/api/pgops/reports/{report_id}", headers=ADMIN)
    assert two.status_code == 200
    assert two.json()["row"]["report_markdown"].startswith("# 巡检")

    three = client.get(f"/api/pgops/audit/{aid}", headers=ADMIN)
    assert three.status_code == 200
    assert three.json()["row"]["human_decision"] == store.DECISION_PENDING
    # audit_id 与 runbook_id 都能命中同一行(get_audit 的 WHERE 是 OR)
    by_rb = client.get(url("/api/pgops/audit/{identifier}", "rb-2026-1106-01"),
                       headers=ADMIN)
    assert by_rb.status_code == 200
    assert by_rb.json()["row"]["audit_id"] == aid


def test_audit_list_rejects_unknown_human_decision(client):
    """枚举白名单在路由层提前到 400(store 层还有一道, 返 503)

    400 是"你传错了", 503 是"我查不动了"—— 二者混淆会让调用方去重试一个永远
    不可能成功的请求。
    """
    resp = client.get("/api/pgops/audit?human_decision=bogus", headers=ADMIN)
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail.startswith("human_decision_invalid:")
    assert store.DECISION_APPROVED in detail


def test_notify_list_rejects_unknown_status(client):
    resp = client.get("/api/pgops/notify?status=bogus", headers=ADMIN)
    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("status_invalid:")


def test_reports_send_status_deliberately_has_no_whitelist(client):
    """钉住现状: send_status **不过** _check_enum ⇒ 非法值返 200 + 空 rows

    全文件只有两处 _check_enum(human_decision / status)。send_status 刻意不在
    其中: 通知状态机将来可能扩展(如 queued), 白名单会让"新增状态"在观测面上
    静默变成 400。这条用例不是赞美现状, 而是防止有人"顺手补齐白名单"却不改
    store 层 —— 那会造成路由 400 / 服务层 503 的双口径。
    """
    resp = client.get("/api/pgops/reports?send_status=bogus", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["count"] == 0


@pytest.mark.parametrize("query", (
    "/api/pgops/ledger?limit=0",
    "/api/pgops/ledger?limit=501",
    "/api/pgops/metrics?limit=0",
    "/api/pgops/metrics/stats?window_hours=0",
    "/api/pgops/metrics/stats?window_hours=8761",
    "/api/pgops/slowsql?min_mean_time=-1",
    "/api/pgops/slowsql/stats?limit=201",
    "/api/pgops/audit?window_days=-1",
    "/api/pgops/audit/stats?window_days=0",
    "/api/pgops/notify/stats?window_days=0",
    "/api/pgops/circuit?window_minutes=0",
    "/api/pgops/circuit?window_minutes=43201",
))
def test_query_bounds_reject_out_of_range_values(client, query):
    """边界一律 Query(ge/gt/le) 声明式校验 ⇒ 422, 不在函数体里手写 if

    limit=0 尤其不能放过: 它会退化成"查全表", 而观测面是被人和前端反复刷的。
    """
    resp = client.get(query, headers=ADMIN)
    assert resp.status_code == 422, f"{query} → {resp.status_code}"


def test_notify_list_never_exposes_content(client):
    """红线①: 通知正文可能带 SQL 片段与内部指标, 列表面一律不出 content

    生产代码的落点是 list_notify 的 SELECT 列清单里根本没有 content 列(不是
    "查出来再删"), 所以这条断言同时钉住了服务层与路由层两侧。
    """
    secret = "api_key=sk-LIVE-abc123 收货地址=北京市朝阳区某小区 3 号楼"
    out = store.record_notify("autonomy_review", "评审报告", secret,
                              runbook_id="rb-x")
    assert out["ok"], out
    resp = client.get("/api/pgops/notify", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    assert "content" not in body["rows"][0]
    assert "sk-LIVE-abc123" not in resp.text
    assert secret not in resp.text
    # 但审计必需的非正文字段必须齐(裁定④: 台账即真值)
    row = body["rows"][0]
    assert row["status"] in store.NOTIFY_STATUSES
    assert row["notify_type"] == "autonomy_review"


def test_notify_stats_includes_full_table_backlog(client):
    """pending_backlog 走全表不按窗口(积压是存量概念), 故无需再调含正文的
    pending_notify 补计数 —— 那会把正文重新带回观测面。"""
    resp = client.get("/api/pgops/notify/stats", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert "pending_backlog" in body
    assert body["pending_backlog"] >= 0


# ================================================ G 组: /api/alert/webhook(写端点)
def test_webhook_rejects_everything_when_token_is_not_configured(client):
    """env 未配置 ⇒ 拒绝所有回调(fail-closed), 代码里不写任何默认 Token"""
    resp = client.post("/api/alert/webhook", json={"alerts": [alert()]})
    assert resp.status_code == 403
    assert routes.ENV_ALERT_TOKEN in resp.json()["detail"]
    assert ledger(store.EVENT_ALERT) == [], "鉴权失败不得留业务台账"


def test_webhook_rejects_wrong_token(client, monkeypatch):
    arm_token(monkeypatch, "s3cr3t-token")
    resp = client.post("/api/alert/webhook", json={"alerts": [alert()]},
                       headers=bearer("wrong-token"))
    assert resp.status_code == 403
    assert ledger(store.EVENT_ALERT) == []


def test_webhook_rejects_token_without_bearer_prefix(client, monkeypatch):
    """只认 `Bearer <token>`: Alertmanager 的 http_config.authorization 默认
    type 就是 Bearer, 放宽成"裸 token 也行"等于多一条可被日志抓到的形态。"""
    token = arm_token(monkeypatch)
    resp = client.post("/api/alert/webhook", json={"alerts": [alert()]},
                       headers={"authorization": token})
    assert resp.status_code == 403


def test_webhook_accepts_lowercase_bearer_scheme(client, monkeypatch):
    """scheme 大小写不敏感(HTTP 规范), 但 Token 本体必须逐字节相等"""
    token = arm_token(monkeypatch)
    resp = client.post("/api/alert/webhook", json={"alerts": [alert()]},
                       headers={"authorization": f"bearer {token}"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "received": 1, "recorded": 1,
                           "event": store.EVENT_ALERT}


def test_webhook_records_one_ledger_row_per_alert(client, monkeypatch):
    """verdict 恒为 unknown: 收到告警既不是"正确"也不是"不正确", 伪造门禁语义
    会同时污染 recent_fail_count 的熔断计数与 Review 的准确率分母。"""
    arm_token(monkeypatch)
    payload = {"status": "firing", "receiver": "critical-alerts",
               "alerts": [alert("PgDown", fingerprint="fp-a"),
                          alert("PgReplicaLag", fingerprint="fp-b",
                                severity="warning")]}
    resp = client.post("/api/alert/webhook", json=payload,
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 200
    assert resp.json()["received"] == 2
    assert resp.json()["recorded"] == 2
    got = ledger(store.EVENT_ALERT)
    assert len(got) == 2
    assert {r["scope"] for r in got} == {"PgDown", "PgReplicaLag"}
    assert {r["ref_id"] for r in got} == {"fp-a", "fp-b"}
    assert all(r["verdict"] == "unknown" for r in got)
    assert all("critical-alerts" in r["detail"] for r in got)


def test_webhook_masks_secret_before_truncating_detail(client, monkeypatch):
    """★ 先掩码后截断: 反过来会把一条密钥切成半截留在正文里(半截也是泄露)"""
    arm_token(monkeypatch)
    payload = {"alerts": [alert("Leaky", fingerprint="fp-s",
                                summary="连接串 "
                                        "postgresql://ops:pw123@db:5432/prod "
                                        "api_key=sk-LIVE-abc123")]}
    client.post("/api/alert/webhook", json=payload,
                headers=bearer("s3cr3t-token"))
    detail = ledger(store.EVENT_ALERT, "Leaky")[0]["detail"]
    assert f"api_key={notify.MASK}" in detail
    assert "sk-LIVE-abc123" not in detail
    assert "pw123" not in detail
    assert len(detail) <= routes.MAX_DETAIL


def test_webhook_clips_oversized_summary_to_max_detail(client, monkeypatch):
    arm_token(monkeypatch)
    payload = {"alerts": [alert("Chatty", fingerprint="fp-long",
                                summary="慢" * (routes.MAX_DETAIL * 3))]}
    client.post("/api/alert/webhook", json=payload,
                headers=bearer("s3cr3t-token"))
    detail = ledger(store.EVENT_ALERT, "Chatty")[0]["detail"]
    assert len(detail) <= routes.MAX_DETAIL


def test_webhook_records_alert_empty_row_when_no_alerts(client, monkeypatch):
    """空批次也要留一条: 否则"Alertmanager 在发但发的是空的"与"根本没发"
    在台账上无法区分, 而这两者的排障方向完全相反。"""
    arm_token(monkeypatch)
    resp = client.post("/api/alert/webhook",
                       json={"status": "resolved", "receiver": "default",
                             "alerts": []},
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 200
    assert resp.json()["received"] == 0
    assert resp.json()["recorded"] == 0
    got = ledger(store.EVENT_ALERT, "alert_empty")
    assert len(got) == 1
    assert "alerts=0" in got[0]["detail"]
    assert "resolved" in got[0]["detail"]


def test_webhook_treats_missing_alerts_key_as_empty(client, monkeypatch):
    """alerts 缺失或不是 list 一律按空批次处理, 不猜结构、不抛 500"""
    arm_token(monkeypatch)
    resp = client.post("/api/alert/webhook", json={"status": "firing"},
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 200
    assert resp.json()["recorded"] == 0
    assert len(ledger(store.EVENT_ALERT, "alert_empty")) == 1


def test_webhook_rejects_invalid_json(client, monkeypatch):
    arm_token(monkeypatch)
    resp = client.post("/api/alert/webhook", content=b"{not json at all",
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 400
    assert resp.json()["detail"] == "alert_payload_invalid_json"


def test_webhook_rejects_non_object_payload(client, monkeypatch):
    arm_token(monkeypatch)
    resp = client.post("/api/alert/webhook", content=b"[1,2,3]",
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 400
    assert resp.json()["detail"] == "alert_payload_not_object"


def test_webhook_skips_non_dict_alert_entries(client, monkeypatch):
    """畸形条目跳过而不是整批失败: 告警风暴里混进一条脏数据不该让其余全丢"""
    arm_token(monkeypatch)
    payload = {"alerts": ["junk", 42, alert("Good", fingerprint="fp-g")]}
    resp = client.post("/api/alert/webhook", json=payload,
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["received"] == 3
    assert body["recorded"] == 1
    assert [r["scope"] for r in ledger(store.EVENT_ALERT)] == ["Good"]


def test_webhook_caps_alert_count_and_leaves_truncation_row(client, monkeypatch):
    """告警风暴保护: 只逐条落前 MAX_ALERTS 条, 且**必须**留一条截断台账

    静默丢弃是红线②明令禁止的 —— 运维看到 50 条会以为"就这么多", 而真相是
    来了 60 条。received 与 recorded 的差值 + alert_truncated 行一起把话说清。
    """
    arm_token(monkeypatch)
    total = routes.MAX_ALERTS + 10
    payload = {"alerts": [alert(f"A{i}", fingerprint=f"fp-{i}")
                          for i in range(total)]}
    resp = client.post("/api/alert/webhook", json=payload,
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["received"] == total
    assert body["recorded"] == routes.MAX_ALERTS
    named = ledger(store.EVENT_ALERT)
    assert len([r for r in named if r["scope"] != "alert_truncated"]) == \
        routes.MAX_ALERTS
    trunc = ledger(store.EVENT_ALERT, "alert_truncated")
    assert len(trunc) == 1
    assert f"received={total}" in trunc[0]["detail"]


def test_webhook_rejects_oversized_body_before_buffering_it_all(client,
                                                               monkeypatch):
    """413 必须在**流式读的过程中**触发, 不能先 await request.body() 再判长度

    后者等于没有上限: 攻击者发 10 GiB, 进程先被 OOM 打死, 再"温柔地"回一个 413。
    """
    arm_token(monkeypatch)
    oversized = b"{" + b" " * (routes.MAX_BODY_BYTES + 64)
    resp = client.post("/api/alert/webhook", content=oversized,
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 413
    assert str(routes.MAX_BODY_BYTES) in resp.json()["detail"]
    assert ledger(store.EVENT_ALERT) == []


def test_webhook_falls_back_to_batch_status_and_none_labels(client, monkeypatch):
    """单条告警没有 status 就继承批次 status; 没有 labels 就落 "none"

    硬规则强制项③(关键字段任何路径非空): scope 为空会让台账按 alertname 检索
    时整批失踪, 而 "none" 至少是一个可被 WHERE 命中的确定值。
    """
    arm_token(monkeypatch)
    payload = {"status": "resolved", "receiver": "warning-alerts",
               "alerts": [{"fingerprint": "fp-nolabel"}]}
    resp = client.post("/api/alert/webhook", json=payload,
                       headers=bearer("s3cr3t-token"))
    assert resp.status_code == 200
    assert resp.json()["recorded"] == 1
    row = ledger(store.EVENT_ALERT, "none")[0]
    assert row["ref_id"] == "fp-nolabel"
    assert row["detail"].startswith("resolved")
    assert "severity=none" in row["detail"]


def test_webhook_ignores_generator_url(client, monkeypatch):
    """刻意不存 generatorURL / externalURL: 那是攻击者可控的 URL, 落库即污染

    观测面一旦把它渲染成可点链接, 就等于给钓鱼站发了一枚来自内部系统的图钉。
    """
    arm_token(monkeypatch)
    payload = {"alerts": [dict(alert("WithUrl", fingerprint="fp-u"),
                               generatorURL="http://evil.example/graph",
                               externalURL="http://evil.example/am")]}
    client.post("/api/alert/webhook", json=payload,
                headers=bearer("s3cr3t-token"))
    row = ledger(store.EVENT_ALERT, "WithUrl")[0]
    assert "evil.example" not in row["detail"]
    assert "http" not in row["detail"]


# ================================ H 组: POST /api/pgops/audit/{identifier}/decision
def test_decision_requires_admin(client):
    """403 优先于 422(子依赖先解析)⇒ 匿名调用方连"缺哪些字段"都问不出来"""
    resp = client.post(url("/api/pgops/audit/{identifier}/decision", "rb-1"))
    assert resp.status_code == 403


def test_decision_rejects_missing_body(client):
    """body: dict 无默认值 ⇒ 缺 body 是 422(参数校验), 不是 409(值非法)"""
    resp = client.post(url("/api/pgops/audit/{identifier}/decision", "rb-1"),
                       headers=ADMIN)
    assert resp.status_code == 422


@pytest.mark.parametrize("decision", ("pending", "bogus", "", "APPROVED"))
def test_decision_rejects_values_outside_the_write_whitelist(client, decision):
    """★ 刻意排除 pending: 经 HTTP 把已裁决行改回 pending, 等于绕过审批让同一条
    runbook 重新排队执行, 且会把 Review 的样本数灌水(样本数是升档门槛的分母)。
    "APPROVED" 也要拒: 大小写归一化会让台账里出现两种拼法, 统计口径立刻裂开。"""
    seed_audit("rb-2026-1106-02")
    resp = client.post(url("/api/pgops/audit/{identifier}/decision",
                           "rb-2026-1106-02"),
                       json={"decision": decision}, headers=ADMIN)
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail.startswith("decision_invalid:")
    assert store.DECISION_PENDING not in detail.split(": ")[1]
    assert rows("SELECT human_decision FROM ops_audit WHERE runbook_id=?",
                ("rb-2026-1106-02",))[0]["human_decision"] == \
        store.DECISION_PENDING, "409 不得留下任何写入"


def test_decision_returns_404_for_unknown_identifier(client):
    seed_audit("rb-2026-1106-03")
    resp = client.post(url("/api/pgops/audit/{identifier}/decision", "rb-missing"),
                       json={"decision": store.DECISION_APPROVED}, headers=ADMIN)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "audit_not_found"
    # 没匹配上也要留一条台账(decide_no_match), 否则"批了个空气"查无实据
    assert ledger(store.EVENT_AUDIT, "decide_no_match")


def test_decision_approved_writes_through_to_the_audit_row(client):
    aid = seed_audit("rb-2026-1106-04")
    resp = client.post(f"/api/pgops/audit/{aid}/decision",
                       json={"decision": store.DECISION_APPROVED,
                             "execute_result": "已排入下一个维护窗"},
                       headers=ADMIN)
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    row = store.get_audit("rb-2026-1106-04")["row"]
    assert row["human_decision"] == store.DECISION_APPROVED
    assert row["execute_result"] == "已排入下一个维护窗"
    assert row["is_false_alert"] == 0
    assert row["audit_time"], "裁决时刻必须落盘(量化准入按它开时间窗)"


def test_decision_false_alert_sets_the_flag(client):
    """误报标记是 Review 误报率分母的来源, 必须与 human_decision 同步落盘"""
    seed_audit("rb-2026-1106-05")
    resp = client.post(url("/api/pgops/audit/{identifier}/decision",
                           "rb-2026-1106-05"),
                       json={"decision": store.DECISION_FALSE_ALERT},
                       headers=ADMIN)
    assert resp.status_code == 200
    row = store.get_audit("rb-2026-1106-05")["row"]
    assert row["human_decision"] == store.DECISION_FALSE_ALERT
    assert row["is_false_alert"] == 1


def test_decision_leaves_an_audit_ledger_row(client):
    """红线②: 谁在什么时候把哪条建议批准了, 台账里必须查得到

    ★ 成功路径的台账由 store._exec_batch 落(store L594):
        ledger(scope, verdict="correct", scope=scope, detail=f"rows={n}")
    ⇒ event == scope == "audit", **不带 ref_id**(只有命中 0 行的 decide_no_match
    降级台账才带 ident)。seed_audit 自己也会落一条同形台账, 故按自增 id 卡在
    播种之后, 否则断言会被播种那条"顶包"而形同虚设。
    """
    seed_audit("rb-2026-1106-06")
    before = count("store_ledger")
    last_id = max((r["id"] for r in rows("SELECT id FROM store_ledger")), default=0)
    resp = client.post(url("/api/pgops/audit/{identifier}/decision",
                           "rb-2026-1106-06"),
                       json={"decision": store.DECISION_REJECTED}, headers=ADMIN)
    assert resp.status_code == 200
    assert count("store_ledger") > before
    got = [r for r in ledger(store.EVENT_AUDIT, "audit")
           if r["detail"] == "rows=1" and r["id"] > last_id]
    assert got, "裁决必须留下 event=audit/scope=audit 的台账行"
    assert got[0]["verdict"] == "correct"
    assert got[0]["ref_id"] == ""


def test_decision_does_not_trigger_execution(client):
    """★ 只记录裁决, 不触发执行: 响应体与库里都不得出现"已执行"的痕迹

    Executor 按自己的 tick 读已批准行。把执行塞进审批请求里会造成两个后果:
    HTTP 请求里跑最长 900s 的 subprocess(必然超时), 以及"批准"与"执行"变成
    同一个动作 ⇒ 审计上再也分不清是谁让这条 SQL 真跑起来的。
    """
    seed_audit("rb-2026-1106-07", action_key="pg_reload_conf")
    resp = client.post(url("/api/pgops/audit/{identifier}/decision",
                           "rb-2026-1106-07"),
                       json={"decision": store.DECISION_APPROVED}, headers=ADMIN)
    assert resp.status_code == 200
    assert set(resp.json()) <= {"ok", "rows", "ids", "error", "matched"}
    row = store.get_audit("rb-2026-1106-07")["row"]
    assert row["human_decision"] == store.DECISION_APPROVED
    assert row["execute_result"] == "", "审批端点不得代填执行结果"
    assert ledger(store.EVENT_EXECUTE) == [], "审批不得触发 Executor"
