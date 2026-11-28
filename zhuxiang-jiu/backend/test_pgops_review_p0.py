"""PG 运维自治回路 · P0 测试(Review: 量化准入 / 两道硬闸 / 三分 verdict / 只出建议不写回)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_review_p0.py -q -o addopts=""

本文件钉死的是**契约**, 每条断言都对应一条红线、一条安全硬规则或一处蓝本已踩过的坑:

    ① 量化准入表的唯一真值是 `review.GATES`, 运行期不可改: 阈值**刻意不在**
       ops_config 里(否则"把门槛调成 0 然后自动升档"就是一条提权通道), `gates()`
       返回的是副本。把 ops_config 全部旋钮改成 0, 门槛必须一动不动。
    ② 两道硬闸 + 不跳级: black 永不升级; L2 仅 `risk == "low"`; 请求的 gate 必须
       满足 `ceiling ∈ {from, to}`, 否则拒审。跳级申请(L0 直接要 L2)判 incorrect。
    ③ 蓝本 BUG#2(两份黑名单): 本模块**不得自带**动作黑名单。"删表永不自动执行"
       的落地方式是"OPA catalog 说它是 black", 而不是在 Python 里再抄一份名单。
    ④ 三分 verdict 与 fail-closed 的分野(硬规则强制项③):
         - 闸门正常拦下(black / 未登记 / L2 非 low)⇒ **correct** + blocked。
           这是"安全闸起作用了", 不是故障; 判 incorrect 会让生产 `review_all`
           恒为 incorrect, 于是通知天天报"出错了"(狼来了)。
         - OPA 数据自相矛盾(risk=black/medium 却给到 L1/L2 天花板)⇒ **incorrect**,
           理由串 `REASON_CEILING_CONFLICT` 直指 autonomy_shared.rego 被改坏。
         - catalog 不可用 / audit_stats 返回 ok=False ⇒ **unknown**(数据不完整
           不敢报 correct), `ok` 仍为 True。
         - 空 action_key / 非法 gate / 跳级 / 取数抛异常 ⇒ **incorrect**, `ok=False`。
       恒等式: `ok is (verdict != "incorrect")`。
    ⑤ None 一律读成 False, **绝不读成 0%**: 纯 L0 动作的建议永远停在 pending ⇒
       `decided=0` ⇒ 三项比率全 None。若把 None 当 0, `误报率 0% <= 15%` 就会
       判"通过", 于是"没有任何人工裁决记录"被读成"零误报"—— 蓝本 L931-945 的
       量化准入正是这样被架空的。这也是"为什么 L0 也需人工裁决过才谈升档"。
    ⑥ 样本闸**先于**质量闸: `decided < min_samples` 时直接早返回 hold, 不看比率。
       否则 3 条样本 100% 正确率就能升档。
    ⑦ 门槛是闭区间: 正确率恰好 85.0 / 误报率恰好 15.0 必须**通过**(>= 与 <=)。
       偷偷加严会让挣来的档位永远挣不到。
    ⑧ 红线②(不允许静默失败): 每一次降级都进 `degraded` 列表 + logger +
       `store_ledger`, 三件套缺一不可。
    ⑨ 红线③(关键字段任何路径非空): `evaluate_action` 恒返回 ACTION_RESULT_KEYS
       的 19 键, `review_all`/`run_review` 恒返回 14/20 键, `status()` 恒返回
       17 键; `checks` 的 7 个键恒为 bool、无 None; 门槛没解析出来时 `gate` 回显
       "none"、`mode` 回显哨兵 "none"(不是空串)。
    ⑩ Review **不写回任何档位状态**: `status()` 用 `writes_route_state=False` +
       `llm_used=False` 钉死; 报告正文写明升降档都要人工改 rego 后重跑。
    ⑪ 通知只在**有行动价值**时发: `actionable = 有升档/降档 or verdict==incorrect`。
       把 blocked 也算 actionable 会让通知永远发(black 恒 blocked), 真出事时没人看。
    ⑫ 裁定④(台账即真值): `PGOPS_NOTIFY_FORWARD=off` 时 `notify_log.status`
       是 **degraded** 而不是 pending —— 转发只是尽力而为, 台账不许悬空。
    ⑬ 红线⑩: 降级详情只给"类名: 文本", 不外泄堆栈/内部绝对路径/SQL/DSN。

真跑 OPA 子进程的用例只有两条(标 `needs_opa`, 二进制缺失即跳), 其余全部用
假 catalog + 假 stats 离线跑, 因此本文件整体很快。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100)。
"""
import json
import logging
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

import services.pgops_notify_service as notify
import services.pgops_planner_service as planner
import services.pgops_policy_service as policy
import services.pgops_review_service as review
import services.pgops_store_service as store

#: OPA 真二进制在仓内的位置(= store.home()/.tools/opa/opa.exe, 与 backend 同级)。
REAL_OPA = Path(__file__).resolve().parents[2].joinpath(*policy.OPA_RELPATH)

needs_opa = pytest.mark.skipif(
    not REAL_OPA.is_file(), reason=f"OPA 二进制缺失: {REAL_OPA.name}")

#: 固定评审时刻(带 tzinfo ⇒ `_stamp` 走 isoformat(timespec="seconds") 分支)。
#: 写死 UTC 让 `report_id = content_key(review_time)` 可复现, 与机器时区无关。
NOW = datetime(2026, 11, 6, 19, 0, 0, tzinfo=UTC)
NOW_TEXT = "2026-11-06T19:00:00+00:00"

#: rego `action_meta` 里的三个 black 动作(仅用于断言"本模块不自己抄这份名单")。
REAL_BLACK = ("drop_table", "alter_role", "delete_data")

HEX64 = re.compile(r"[0-9a-f]{64}")


# =============================================================== 构造助手
def meta(risk: str = "low", ceiling: str = "L0") -> dict:
    """一条 OPA catalog 动作元数据的最小形状(与 autonomy_shared.rego 同口径)。

    `allow_l2` 由 ceiling 推出: rego 里 L2 准入要求 `allow_l2 == true`, 二者
    不可能一个说 L2 一个说 false(那种自相矛盾由 `REASON_CEILING_CONFLICT` 兜)。
    """
    return {"risk": risk, "max_autonomy": ceiling,
            "allow_l2": ceiling == policy.L2, "registered": True}


def cat_of(**entries: dict) -> dict:
    """假 catalog。键必须是 `policy._norm_action_key` 归一后的形态(小写、无空格)。

    注意 `policy._actions_of` **只看 `actions` 是不是 dict、不看 `ok`** ⇒
    要造"catalog 不可用"的场景必须显式给 `actions: {}`(见 `CAT_DOWN`)。
    """
    return {"ok": True, "engine": policy.ENGINE_EVAL, "actions": dict(entries)}


#: catalog 不可用(OPA 挂了 / mode=off)。动作全集此时只剩 planner 的 5 个键。
CAT_DOWN = {"ok": False, "actions": {}}

#: 只有一个 low/L0 动作的常态 catalog(大多数用例的默认背景)。
CAT_L0 = cat_of(disk_usage_review=meta())


def stats_of(decided: int = 10, acc=100.0, false_rate=0.0, approve=None,
             **extra) -> dict:
    """假 `store.audit_stats` 返回。判定只看这 5 个键, 其余键缺失时 `metrics`
    取 None(不影响结论, 只影响回显)。"""
    out = {"ok": True, "decided": decided, "high_conf_accuracy": acc,
           "false_alert_rate": false_rate, "approve_rate": approve}
    out.update(extra)
    return out


def patch_stats(monkeypatch, payload):
    """把 `store.audit_stats` 换成固定返回/固定抛错, 并回传调用参数列表。

    review 内部是 `store.audit_stats(...)` 运行期取属性 ⇒ setattr 生效。
    """
    calls: list = []

    def fake(**kwargs):
        calls.append(kwargs)
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setattr(store, "audit_stats", fake)
    return calls


def patch_stats_by_key(monkeypatch, mapping: dict) -> None:
    """按 action_key 分别给 stats(用于 review_all 的排序/分布用例)。"""

    def fake(**kwargs):
        return mapping.get(kwargs.get("action_key"), stats_of(decided=0, acc=None,
                                                             false_rate=None))

    monkeypatch.setattr(store, "audit_stats", fake)


# =============================================================== 取值助手
def rows(sql: str, params: tuple = ()) -> list[dict]:
    """裸查询。只拼占位符, 值一律走 params(硬规则⑤)。"""
    conn = store.connect()
    try:
        return store._rows(conn.execute(sql, params))
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def raw_exec(sql: str, params: tuple = ()) -> None:
    conn = store.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def ledger_rows(event: str = "", verdict: str = "") -> list[dict]:
    """按 event/verdict 取台账。**必须按 event 过滤**: `store.record_report` /
    `decide_audit` 自己也会写台账, 不过滤就会把副作用算进"评审写了几条台账"。"""
    sql = "SELECT * FROM store_ledger WHERE 1=1"
    params: list = []
    if event:
        sql = f"{sql} AND event=?"
        params.append(event)
    if verdict:
        sql = f"{sql} AND verdict=?"
        params.append(verdict)
    return rows(f"{sql} ORDER BY id", tuple(params))


def seed_decided(action_key: str, n_decided: int, *, approved: int = 0,
                 false_alert: int = 0, confidence: float = 90.0,
                 autonomy_upper: str = "L0") -> None:
    """往真 `ops_audit` 播种人工裁决记录(量化准入的唯一取数源)。

    `decide_audit` 把 `audit_time` 写成 `utcnow()` ⇒ 播种行恒在时间窗内,
    不必伪造时间。`runbook_id` UNIQUE ⇒ 一行一个 rb, 否则样本数会被灌水。
    """
    for i in range(n_decided):
        rb = f"rb-{action_key}-{i}"
        out = store.record_audit(rb, action_key, confidence=confidence,
                                 autonomy_upper=autonomy_upper)
        assert out["ok"]
        if i < approved:
            dec = store.DECISION_APPROVED
        elif i < approved + false_alert:
            dec = store.DECISION_FALSE_ALERT
        else:
            dec = None
        if dec is not None:
            done = store.decide_audit(rb, dec)
            assert done["ok"] and done["matched"]


# =============================================================== 夹具
def _isolate(tmp_path, monkeypatch) -> None:
    """把一切会影响判定的 env 钉死(与 test_pgops_executor_p0._isolate 同口径)。

    `PGOPS_HOME` 必须指到 tmp_path: `_degrade` **必然写 SQLite ledger**, 不隔离
    就会往仓内真库写测试数据。`PGOPS_NOTIFY_FORWARD=off` 是硬要求: 测试不得真给
    管理员投消息(台账仍必须写满, 见裁定④的用例)。
    """
    monkeypatch.setenv(store._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(store._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(store._ENV_PG_ENABLED, raising=False)
    monkeypatch.setenv(policy._ENV_OPA_MODE, policy.MODE_EVAL)
    monkeypatch.setenv(policy._ENV_OPA_BIN, str(REAL_OPA))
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


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离工作区 + 已建表播种(常态)"""
    _isolate(tmp_path, monkeypatch)
    store.init_db()
    return tmp_path


# =============================================================== 契约①: 键集恒定
def test_result_keys_are_fixed_on_every_path(env):
    """红线③: 四条完全不同的早退路径都必须回显 ACTION_RESULT_KEYS 全 19 键。"""
    paths = (
        review.evaluate_action("", now=NOW),
        review.evaluate_action("disk_usage_review", cat=CAT_DOWN, now=NOW),
        review.evaluate_action("disk_usage_review", cat=CAT_L0, gate="L0->L2",
                               now=NOW),
        review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW),
    )
    for res in paths:
        assert set(res) == set(review.ACTION_RESULT_KEYS)
        assert res["verdict"] in (review.V_CORRECT, review.V_INCORRECT,
                                  review.V_UNKNOWN)
        assert res["mode"] in review.MODES
        assert res["recommended"] in review.RECOMMENDATIONS
        assert res["action_key"]
        assert isinstance(res["elapsed_ms"], int)
        assert res["evaluated_at"] == NOW_TEXT


# =============================================================== 契约②: 空 key
def test_empty_action_key_is_incorrect(env):
    """action_key 为空 ⇒ fail-closed 判 incorrect, 且台账留痕(红线②)。"""
    res = review.evaluate_action("", now=NOW)
    assert res["verdict"] == review.V_INCORRECT
    assert res["ok"] is False
    assert res["reasons"] == [review.REASON_KEY_REQUIRED]
    assert res["action_key"] == review.UNKNOWN
    assert res["gate"] == review.UNKNOWN
    assert res["mode"] == review.MODE_NONE
    assert res["metrics"] == {}
    assert res["degraded"] and res["degraded"][0] == review.REASON_KEY_REQUIRED

    led = ledger_rows(review.EVENT_REVIEW_SKIP, review.V_INCORRECT)
    assert len(led) == 1
    assert led[0]["scope"] == review.SCOPE
    assert led[0]["ref_id"] == review.UNKNOWN
    assert led[0]["detail"] == review.REASON_KEY_REQUIRED


# =============================================================== 契约③: 门槛解析
def test_gate_unknown_is_incorrect(env):
    """非法门槛名 ⇒ incorrect, 但 ① 段已执行 ⇒ 档位/风险字段仍已回显。"""
    res = review.evaluate_action("disk_usage_review", gate="L0->L2", cat=CAT_L0,
                                 now=NOW)
    assert res["verdict"] == review.V_INCORRECT
    assert res["ok"] is False
    assert res["reasons"] == [review.REASON_GATE_UNKNOWN]
    assert res["gate"] == review.UNKNOWN
    assert res["mode"] == review.MODE_NONE
    assert res["metrics"] == {}
    assert res["window_days"] == 0
    assert res["recommended"] == review.REC_BLOCKED
    assert res["current_route"] == policy.L0
    assert res["risk_level"] == "low"
    assert res["registered"] is True
    assert res["blacklisted"] is False
    assert res["checks"]["registered"] is True
    assert res["checks"]["not_black"] is True
    # risk_ok 在 ③ 段才置, 早退路径保持 _base 的 False(不许渲染成"通过")
    assert res["checks"]["risk_ok"] is False
    assert res["degraded"]


def test_gate_skip_is_incorrect(env):
    """ceiling=L0 却请求 L1->L2 ⇒ 跳级, incorrect(绕过 10 样本门槛的企图)。"""
    res = review.evaluate_action("disk_usage_review", gate=review.GATE_L1_L2,
                                 cat=CAT_L0, now=NOW)
    assert res["verdict"] == review.V_INCORRECT
    assert res["ok"] is False
    assert res["reasons"] == [review.REASON_GATE_SKIP]
    assert res["gate"] == review.UNKNOWN
    assert res["mode"] == review.MODE_NONE
    assert res["recommended"] == review.REC_BLOCKED
    assert res["current_route"] == policy.L0


def test_gate_of_route_and_resolve_are_pure(env):
    """门槛路由表与解析器是纯函数: 不改 GATES, 空串回落默认门槛。"""
    assert review.gate_of(policy.L0) == review.GATE_L0_L1
    assert review.gate_of(policy.L1) == review.GATE_L1_L2
    assert review.gate_of(policy.L2) == review.GATE_L1_L2
    assert review.gate_of("L9") == review.GATE_L0_L1
    assert review._resolve_gate("", policy.L1) == (review.GATE_L1_L2, "")
    assert review._resolve_gate("nope", policy.L0) == ("", review.REASON_GATE_UNKNOWN)
    assert review._resolve_gate(review.GATE_L1_L2, policy.L0) == (
        "", review.REASON_GATE_SKIP)
    assert review._resolve_gate(review.GATE_L0_L1, policy.L0) == (
        review.GATE_L0_L1, "")


# =============================================================== 契约④: catalog down
def test_catalog_down_is_unknown_not_incorrect(env):
    """OPA 目录不可用 ⇒ unknown(数据不完整不敢报 correct), 绝不 incorrect。"""
    res = review.evaluate_action("disk_usage_review", cat=CAT_DOWN, now=NOW)
    assert res["verdict"] == review.V_UNKNOWN
    assert res["ok"] is True
    assert res["recommended"] == review.REC_HOLD
    assert res["reasons"] == [review.REASON_CATALOG_DOWN]
    assert res["degraded"]
    assert res["current_route"] == policy.L0
    assert res["risk_level"] == review.RISK_BLACK
    assert res["registered"] is False
    assert res["metrics"] == {}
    assert ledger_rows(review.EVENT_REVIEW_SKIP, review.V_UNKNOWN)


# =============================================================== 契约⑤: 两道硬闸
def test_unregistered_action_never_upgrades(env, monkeypatch):
    """未在 OPA 登记 ⇒ risk_of 回落 ("black", False) ⇒ 永不升档。"""
    calls = patch_stats(monkeypatch, stats_of(decided=999, acc=100.0))
    res = review.evaluate_action("ghost_action", cat=CAT_L0, now=NOW)
    assert res["registered"] is False
    assert res["blacklisted"] is True
    assert res["risk_level"] == review.RISK_BLACK
    assert res["current_route"] == policy.L0
    assert res["upgrade_allowed"] is False
    assert res["recommended"] == review.REC_BLOCKED
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["reasons"] == [review.REASON_UNREGISTERED, review.REASON_BLACK]
    assert calls == []


def test_blacklist_is_absolute(env, monkeypatch):
    """black 永不升级: 历史样本再漂亮也 blocked, 且根本不取数。"""
    calls = patch_stats(monkeypatch, stats_of(decided=999, acc=100.0,
                                              false_rate=0.0, approve=100.0))
    cat = cat_of(drop_table=meta(risk="black", ceiling=policy.L0))
    res = review.evaluate_action("drop_table", cat=cat, now=NOW)
    assert res["blacklisted"] is True
    assert res["registered"] is True
    assert res["recommended"] == review.REC_BLOCKED
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["reasons"] == [review.REASON_BLACK]
    assert res["mode"] == review.MODE_PROMOTION
    assert res["checks"]["risk_ok"] is True
    assert calls == []


def test_black_at_l1_is_contradiction(env):
    """risk=black 却给到 L1 ⇒ OPA 数据自相矛盾(疑似 rego 被改坏) ⇒ incorrect。"""
    cat = cat_of(drop_table=meta(risk="black", ceiling=policy.L1))
    res = review.evaluate_action("drop_table", gate=review.GATE_L1_L2, cat=cat,
                                 now=NOW)
    assert res["verdict"] == review.V_INCORRECT
    assert res["ok"] is False
    assert res["recommended"] == review.REC_BLOCKED
    assert res["mode"] == review.MODE_PROMOTION
    assert res["checks"]["risk_ok"] is False
    assert res["reasons"] == [
        review.REASON_CEILING_CONFLICT.format(risk="black", cur=policy.L1),
        review.REASON_BLACK,
    ]


def test_l2_requires_low_risk(env):
    """闸门正常干活(correct+blocked) vs 策略被改坏(incorrect) 必须分开。"""
    # medium 且 ceiling=L1 ⇒ 申请 L2 被"L2 仅 low"拦下, 这是闸门在干活
    res = review.evaluate_action("pg_backup_dump", gate=review.GATE_L1_L2,
                                 cat=cat_of(pg_backup_dump=meta(
                                     risk="medium", ceiling=policy.L1)), now=NOW)
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["recommended"] == review.REC_BLOCKED
    assert res["mode"] == review.MODE_PROMOTION
    assert res["reasons"] == [review.REASON_L2_NOT_LOW]

    # medium 却已在 L2 ⇒ 矛盾
    res2 = review.evaluate_action("pg_backup_dump",
                                  cat=cat_of(pg_backup_dump=meta(
                                      risk="medium", ceiling=policy.L2)), now=NOW)
    assert res2["verdict"] == review.V_INCORRECT
    assert res2["ok"] is False
    assert res2["mode"] == review.MODE_RETENTION
    assert res2["reasons"] == [review.REASON_CEILING_CONFLICT.format(
        risk="medium", cur=policy.L2)]


# =============================================================== 契约⑥: 取数降级
def test_stats_exception_is_incorrect(env, monkeypatch):
    """audit_stats 抛异常 ⇒ incorrect(真故障), 且只回显类名+文本(红线⑩)。"""
    patch_stats(monkeypatch, RuntimeError("boom"))
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert res["verdict"] == review.V_INCORRECT
    assert res["ok"] is False
    assert res["recommended"] == review.REC_BLOCKED
    assert res["reasons"] == [review.REASON_STATS_DOWN]
    assert res["degraded"] == ["RuntimeError: boom"]
    assert "Traceback" not in res["degraded"][0]
    assert res["metrics"] == {}
    assert ledger_rows(review.EVENT_REVIEW_SKIP, review.V_INCORRECT)


def test_stats_not_ok_is_unknown(env, monkeypatch):
    """audit_stats 自报 ok=False ⇒ unknown(SQL 侧已留痕), 不当作 0 样本继续算。"""
    patch_stats(monkeypatch, {"ok": False})
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert res["verdict"] == review.V_UNKNOWN
    assert res["ok"] is True
    assert res["recommended"] == review.REC_HOLD
    assert res["reasons"] == [review.REASON_STATS_DOWN]
    assert res["degraded"]
    assert res["metrics"] == {}
    assert ledger_rows(review.EVENT_REVIEW_SKIP, review.V_UNKNOWN)


def test_stats_call_carries_gate_window_and_route(env, monkeypatch):
    """取数口径必须来自门槛表: window_days / action_key / autonomy_upper。"""
    calls = patch_stats(monkeypatch, stats_of(decided=10, acc=100.0))
    review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert calls == [{"window_days": 7.0, "action_key": "disk_usage_review",
                      "autonomy_upper": policy.L0}]

    calls2 = patch_stats(monkeypatch, stats_of(decided=20, acc=100.0, approve=100.0))
    review.evaluate_action("disk_usage_review", gate=review.GATE_L1_L2,
                           cat=cat_of(disk_usage_review=meta(
                               ceiling=policy.L1)), now=NOW)
    assert calls2 == [{"window_days": 30.0, "action_key": "disk_usage_review",
                       "autonomy_upper": policy.L1}]


# =============================================================== 契约⑦: None ≠ 0
def test_none_metrics_read_as_false_not_zero(env, monkeypatch):
    """比率分母为 0 ⇒ store 返回 None ⇒ 一律读成 False, 绝不读成 0%。"""
    patch_stats(monkeypatch, stats_of(decided=0, acc=None, false_rate=None,
                                      approve=None))
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert res["checks"]["sample_ok"] is False
    assert res["checks"]["accuracy_ok"] is False
    assert res["checks"]["false_alert_ok"] is False
    # L0->L1 的 approve_rate_applies=False ⇒ 该项恒 True(门槛不适用, 不是没过)
    assert res["checks"]["approve_ok"] is True
    assert res["recommended"] == review.REC_HOLD
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["reasons"] == [review.REASON_SAMPLES.format(got=0, need=10, days=7)]
    assert "0.00%" not in " ".join(res["reasons"])


def test_sample_gate_precedes_quality(env, monkeypatch):
    """样本不足优先于质量: 9/10 即便比率完美也只说"继续攒样本"。"""
    patch_stats(monkeypatch, stats_of(decided=9, acc=100.0, false_rate=0.0,
                                      approve=100.0))
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert res["recommended"] == review.REC_HOLD
    assert res["checks"]["sample_ok"] is False
    assert res["checks"]["accuracy_ok"] is True
    assert res["checks"]["false_alert_ok"] is True
    assert res["reasons"] == [review.REASON_SAMPLES.format(got=9, need=10, days=7)]


# =============================================================== 契约⑧: 达标升档
def test_all_pass_recommends_upgrade(env, monkeypatch):
    """量化准入全过 ⇒ upgrade(仍只是建议, 不写回任何档位)。"""
    patch_stats(monkeypatch, stats_of(decided=10, acc=100.0, false_rate=0.0))
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert res["recommended"] == review.REC_UPGRADE
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["upgrade_allowed"] is True
    assert res["reasons"] == [review.REASON_PASS.format(cur=policy.L0,
                                                        tgt=policy.L1)]
    assert res["mode"] == review.MODE_PROMOTION
    assert res["gate"] == review.GATE_L0_L1
    assert res["window_days"] == 7
    assert res["target_route"] == policy.L1
    assert set(res["metrics"]) == set(review._METRIC_KEYS)
    assert res["metrics"]["decided"] == 10
    assert res["degraded"] == []


def test_thresholds_are_inclusive(env, monkeypatch):
    """门槛是闭区间: 恰好 85.00% / 15.00% 都算达标。"""
    patch_stats(monkeypatch, stats_of(decided=10, acc=85.0, false_rate=15.0))
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert res["checks"]["accuracy_ok"] is True
    assert res["checks"]["false_alert_ok"] is True
    assert res["recommended"] == review.REC_UPGRADE


def test_approve_rate_not_applied_on_l0_l1(env, monkeypatch):
    """L0->L1 不设批准率门槛: approve=None 也照样升档(否则 L0 永无出路)。"""
    patch_stats(monkeypatch, stats_of(decided=10, acc=100.0, false_rate=0.0,
                                      approve=None))
    res = review.evaluate_action("disk_usage_review", gate=review.GATE_L0_L1,
                                 cat=CAT_L0, now=NOW)
    assert res["checks"]["approve_ok"] is True
    assert res["recommended"] == review.REC_UPGRADE


# =============================================================== 契约⑨: 不达标
def test_quality_drop_recommends_downgrade(env, monkeypatch):
    """样本够但三项质量全跌破 ⇒ downgrade, 且逐条给出缺口(人要去改 rego)。"""
    patch_stats(monkeypatch, stats_of(decided=20, acc=80.0, false_rate=20.0,
                                      approve=50.0))
    res = review.evaluate_action("disk_usage_review", gate=review.GATE_L1_L2,
                                 cat=cat_of(disk_usage_review=meta(
                                     ceiling=policy.L1)), now=NOW)
    assert res["recommended"] == review.REC_DOWNGRADE
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["reasons"] == [
        review.REASON_QUALITY_DROP.format(cur=policy.L1),
        review.REASON_ACCURACY.format(got="80.00", need=92.0),
        review.REASON_FALSE_ALERT.format(got="20.00", need=8.0),
        review.REASON_APPROVE.format(got="50.00", need=90.0),
    ]


def test_l0_quality_drop_holds(env, monkeypatch):
    """现档已是 L0 ⇒ 无处可降, 只能 hold(不许谎报 downgrade)。"""
    patch_stats(monkeypatch, stats_of(decided=10, acc=10.0, false_rate=0.0))
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)
    assert res["recommended"] == review.REC_HOLD
    assert res["verdict"] == review.V_CORRECT
    assert res["reasons"][0] == review.REASON_HOLD_L0
    assert res["reasons"][1] == review.REASON_ACCURACY.format(got="10.00", need=85.0)
    assert len(res["reasons"]) == 2


def test_retention_mode_at_l2(env, monkeypatch):
    """已站上 L2 ⇒ retention 复检: 用同一把尺子, 结论词是"维持"不是"升档"。"""
    patch_stats(monkeypatch, stats_of(decided=20, acc=100.0, false_rate=0.0,
                                      approve=100.0))
    res = review.evaluate_action("disk_clean_logs", gate=review.GATE_L1_L2,
                                 cat=cat_of(disk_clean_logs=meta(
                                     ceiling=policy.L2)), now=NOW)
    assert res["mode"] == review.MODE_RETENTION
    assert res["gate"] == review.GATE_L1_L2
    assert res["window_days"] == 30
    assert res["current_route"] == policy.L2
    assert res["target_route"] == policy.L2
    assert res["recommended"] == review.REC_HOLD
    assert res["reasons"] == [review.REASON_RETAIN.format(cur=policy.L2, n=20,
                                                          acc="100.00")]


def test_retention_quality_drop_at_l2(env, monkeypatch):
    """L2 复检不达标 ⇒ downgrade(自动执行的动作质量滑坡必须能被压回 L0)。"""
    patch_stats(monkeypatch, stats_of(decided=20, acc=50.0, false_rate=40.0,
                                      approve=10.0))
    res = review.evaluate_action("disk_clean_logs", gate=review.GATE_L1_L2,
                                 cat=cat_of(disk_clean_logs=meta(
                                     ceiling=policy.L2)), now=NOW)
    assert res["recommended"] == review.REC_DOWNGRADE
    assert res["mode"] == review.MODE_RETENTION
    assert res["reasons"][0] == review.REASON_QUALITY_DROP.format(cur=policy.L2)


# =============================================================== 契约⑩: checks 恒 bool
def test_checks_are_all_bool_no_none(env, monkeypatch):
    """红线③: checks 七键恒为 bool, 没有 None —— "没跑"与"没过"长得一样。"""
    patch_stats(monkeypatch, stats_of(decided=0, acc=None, false_rate=None))
    paths = (
        review.evaluate_action(""),
        review.evaluate_action("disk_usage_review", cat=CAT_DOWN),
        review.evaluate_action("disk_usage_review", cat=CAT_L0, gate="L0->L2"),
        review.evaluate_action("disk_usage_review", cat=cat_of(
            drop_table=meta(risk="black", ceiling=policy.L0))),
        review.evaluate_action("disk_usage_review", cat=CAT_L0),
    )
    for res in paths:
        assert set(res["checks"]) == set(review.CHECK_KEYS)
        for key, value in res["checks"].items():
            assert isinstance(value, bool), f"{key} 不是 bool"


# =============================================================== 契约④: 综合 verdict
def test_review_all_verdict_is_worst_of_rows(env, monkeypatch):
    """综合 verdict = 所有行里最差的那个(incorrect > unknown > correct)。

    这是"不允许静默失败"的聚合形态: 一行判 incorrect, 整份报告就不许说自己 ok。
    恒等式 `ok is (verdict != incorrect)` 在聚合层同样成立。
    """
    patch_stats_by_key(monkeypatch, {
        "disk_clean_logs": stats_of(decided=0),      # 样本不足 ⇒ hold ⇒ correct
        "cache_hit_review": {"ok": False},           # 取数不可用 ⇒ unknown
    })
    actions = {"disk_clean_logs": meta(ceiling=policy.L0),
               "cache_hit_review": meta(ceiling=policy.L0)}

    res_unknown = review.review_all(cat=cat_of(**actions), now=NOW)
    assert res_unknown["verdict"] == review.V_UNKNOWN
    assert res_unknown["ok"] is True

    res_correct = review.review_all(cat=cat_of(disk_clean_logs=meta(
        ceiling=policy.L0)), now=NOW)
    assert res_correct["verdict"] == review.V_CORRECT
    assert res_correct["ok"] is True

    # rego 被改坏(black 却给到 L1)⇒ 单行 incorrect ⇒ 整份报告 incorrect + ok=False
    bad = dict(actions)
    bad["drop_table"] = meta(risk="black", ceiling=policy.L1)
    res_bad = review.review_all(cat=cat_of(**bad), now=NOW)
    assert res_bad["verdict"] == review.V_INCORRECT
    assert res_bad["ok"] is False
    assert "drop_table" in res_bad["blocked"]

    for res in (res_unknown, res_correct, res_bad):
        assert set(res) == set(review.REVIEW_KEYS)
        assert res["ok"] is (res["verdict"] != review.V_INCORRECT)
        assert res["action_count"] == len(res["rows"])
        assert res["review_time"] == NOW_TEXT
        assert sum(res["counts"].values()) == res["action_count"]


def test_review_all_catalog_down_is_unknown(env, monkeypatch):
    """OPA 挂了 ⇒ 整份报告 unknown(不是 incorrect), 且**一次取数都不发**。

    判 incorrect 会让"策略引擎不可用"和"策略被改坏"在通知里长得一样; 而继续调
    audit_stats 则是拿着一份不知道天花板的动作表去算正确率 —— 结论没有意义。
    """
    calls = patch_stats(monkeypatch, stats_of(decided=999, acc=100.0))
    res = review.review_all(cat=CAT_DOWN, now=NOW)

    assert res["catalog_ok"] is False
    assert res["verdict"] == review.V_UNKNOWN
    assert res["ok"] is True
    # CAT_DOWN 没有 engine 键 ⇒ 回落 none(不许谎报"用了 eval")
    assert res["engine"] == policy.ENGINE_NONE
    # 动作全集退化成 planner 的 5 个键(catalog 一个都给不出)
    assert res["action_count"] == len(planner.PLAYBOOK_BY_KEY)
    assert all(r["verdict"] == review.V_UNKNOWN for r in res["rows"])
    assert all(r["recommended"] == review.REC_HOLD for r in res["rows"])
    assert res["counts"][review.REC_HOLD] == res["action_count"]
    # 一个都不敢升、不敢降、也没资格判 blocked(black 名单本身来自 catalog)
    assert res["upgrades"] == []
    assert res["downgrades"] == []
    assert res["blocked"] == []
    assert review.REASON_CATALOG_DOWN in res["degraded"]
    assert calls == []
    # 红线②: 降级必须落台账
    assert ledger_rows(review.EVENT_REVIEW_SKIP, review.V_UNKNOWN)


# =============================================================== 契约⑪: 动作全集
def test_action_universe_merges_playbook(env, monkeypatch):
    """评审覆盖面 = OPA catalog ∪ planner 剧本键, 去空、排序、截到 MAX_ROWS。

    并集是必需的: catalog 里有而剧本没有的动作说明 rego 多登记了(该被看见),
    剧本里有而 catalog 没有的动作说明**没登记就想跑**(必须评出 unregistered)。
    """
    playbook = set(planner.PLAYBOOK_BY_KEY)
    assert review.action_universe(cat_of(alpha_one=meta())) == sorted(
        {"alpha_one", *playbook})
    # catalog 不可用 ⇒ 只剩剧本键
    assert review.action_universe(CAT_DOWN) == sorted(playbook)
    # 空键不进全集(与 policy._norm_action_key 归一后丢弃同口径)
    blank = cat_of(alpha_one=meta())
    blank["actions"][""] = meta()
    assert "" not in review.action_universe(blank)
    # 上限生效: catalog 撑到 200 行时评审不许无界膨胀
    monkeypatch.setattr(review, "MAX_ROWS", 3)
    assert len(review.action_universe(cat_of(alpha_one=meta()))) == 3


def test_rows_sorted_actionable_first(env, monkeypatch):
    """排序权重 (_REC_PRIORITY, action_key): 该动手的排最前, hold 排最后。

    这不是排版偏好 —— 报告超长时**从尾部截断**(见 render_report), 排序反了就会
    把唯一有行动价值的 upgrade/downgrade 截掉, 只剩一堆"什么都不用做"。
    """
    patch_stats_by_key(monkeypatch, {
        "disk_clean_logs": stats_of(decided=10, acc=100.0, false_rate=0.0),
        "cache_hit_review": stats_of(decided=10, acc=10.0, false_rate=80.0),
    })
    cat = cat_of(disk_clean_logs=meta(ceiling=policy.L0),
                 cache_hit_review=meta(ceiling=policy.L0),
                 drop_table=meta(risk="black", ceiling=policy.L0))
    res = review.review_all(cat=cat, now=NOW)

    order = [r["recommended"] for r in res["rows"]]
    assert order == sorted(order, key=review._REC_PRIORITY.__getitem__)
    assert res["rows"][0]["recommended"] == review.REC_UPGRADE
    assert res["rows"][0]["action_key"] == "disk_clean_logs"
    assert res["upgrades"] == ["disk_clean_logs"]
    # 三个分类列表都在排序之后 append ⇒ 天然按 action_key 有序
    assert res["blocked"] == sorted(res["blocked"])
    assert res["downgrades"] == sorted(res["downgrades"])
    hold = [r["action_key"] for r in res["rows"]
            if r["recommended"] == review.REC_HOLD]
    assert hold == sorted(hold)
    # blocked 里既有 black(drop_table)也有未登记的剧本键, 两者都不许出现在 upgrades
    assert "drop_table" in res["blocked"]
    assert not (set(res["blocked"]) & set(res["upgrades"]))


# =============================================================== 契约⑩: 报告正文
def test_report_contains_gate_table_verbatim(env, monkeypatch):
    """阈值只活在代码里, 报告是运维唯一能看见"按哪把尺子量"的地方。

    门槛表两行**逐字**钉死: 看不见尺子的评审结论无法被复核, 而"偷偷把 85% 改成
    60%"这类改动必须让报告文本一起变(于是 diff 里看得见)。
    """
    patch_stats_by_key(monkeypatch, {})
    res = review.review_all(cat=CAT_L0, now=NOW)
    md = res["report_markdown"]

    assert md.startswith("# PG 运维自治档位评审报告")
    assert "| L0->L1 | 7 天 | 10 | ≥ 85.00% | ≤ 15.00% | 不适用 |" in md
    assert "| L1->L2 | 30 天 | 20 | ≥ 92.00% | ≤ 8.00% | ≥ 90.00% |" in md
    assert f"- 评审时间: {NOW_TEXT}" in md
    assert f"- 综合结论: {res['verdict']} (ok={res['ok']})" in md
    assert f"- 策略引擎: {res['engine']} / catalog_ok=True" in md
    # 契约⑩: 报告正文自己写明"不写回任何档位状态"
    assert "只出建议, 不写回任何档位状态" in md
    assert "`policy/autonomy_shared.rego` 的 ceiling 后重跑评审" in md
    header = ("| 动作 | 门槛 | 模式 | 档位 | 风险 | 样本 | 正确率 | 误报率 "
              "| 批准率 | 建议 |")
    assert header in md
    for row in res["rows"]:
        assert review.render_action_row(row) in md


def test_report_truncates_from_tail(env, monkeypatch):
    """超长从**尾部**砍 + 明确写出截断事实(不许悄悄少几行)。"""
    patch_stats_by_key(monkeypatch, {})
    full = review.review_all(cat=CAT_L0, now=NOW)["report_markdown"]
    assert len(full) > 300

    monkeypatch.setattr(review, "MAX_REPORT", 300)
    md = review.review_all(cat=CAT_L0, now=NOW)["report_markdown"]
    tail = "\n...(报告超上限 300 字符, 已截断)"
    assert len(md) == 300
    assert md.endswith(tail)
    # 被砍掉的是尾部, 前面(含 upgrade/downgrade 段)原样保留
    assert full.startswith(md[:300 - len(tail)])


def test_render_report_does_not_read_its_own_output(env, monkeypatch):
    """`render_report` 不读 `res["report_markdown"]`。

    否则会形成"报告里套上一版报告"的自引用: review_all 先渲染再塞回同一个键,
    第二次调用就会把旧正文当输入 —— 报告长度随重跑次数单调膨胀。
    """
    patch_stats_by_key(monkeypatch, {})
    res = review.review_all(cat=CAT_L0, now=NOW)
    slim = {k: v for k, v in res.items() if k != "report_markdown"}
    assert "report_markdown" not in slim
    assert review.render_report(slim) == res["report_markdown"]


# =============================================================== 契约⑩: 报告落盘
def test_run_review_persists_report(env, monkeypatch):
    """`run_review` 把报告写进 ops_report, 且 risk_summary 与返回体逐字段一致。

    `report_id` 是 `content_key(review_time)` 而不是自增 id: 同一次评审时刻重跑
    只刷新一行(ON CONFLICT DO UPDATE), 于是"跑十遍评审"不会产出十份互相矛盾的
    历史。摘要里的 upgrades/downgrades/blocked_count 是**给人看的行动清单**,
    必须与内存返回体一字不差, 否则观测面读库和 API 读内存会各说一套。
    """
    patch_stats_by_key(monkeypatch, {})
    res = review.run_review(cat=CAT_L0, now=NOW)

    assert set(res) == set(review.REVIEW_KEYS) | set(review.RUN_EXTRA_KEYS)
    rid = res["report_id"]
    assert HEX64.fullmatch(rid)
    assert rid == store.content_key(NOW_TEXT)

    saved = rows("SELECT * FROM ops_report")
    assert len(saved) == 1
    row = saved[0]
    assert row["id"] == rid
    assert row["report_time"] == NOW_TEXT
    assert row["report_markdown"] == res["report_markdown"]
    # 非 actionable ⇒ 根本没进通知路径 ⇒ 发送状态仍是初始 pending
    assert row["send_status"] == store.NOTIFY_PENDING

    summary = json.loads(row["risk_summary_json"])
    assert summary["verdict"] == res["verdict"]
    assert summary["engine"] == res["engine"]
    assert summary["catalog_ok"] is True
    assert summary["counts"] == res["counts"]
    assert summary["upgrades"] == []
    assert summary["downgrades"] == []
    assert summary["blocked_count"] == len(res["blocked"])
    assert summary["degraded_count"] == len(res["degraded"])
    assert res["notify_enabled"] is True
    assert res["notify_id"] == ""
    assert res["notify_status"] == ""


def test_report_id_is_idempotent_per_review_time(env, monkeypatch):
    """同一评审时刻重跑 ⇒ 同一 report_id ⇒ 库里仍是一行; 换时刻 ⇒ 新的一行。"""
    patch_stats_by_key(monkeypatch, {})
    first = review.run_review(cat=CAT_L0, now=NOW)
    second = review.run_review(cat=CAT_L0, now=NOW)
    assert first["report_id"] == second["report_id"] == store.content_key(NOW_TEXT)
    assert len(rows("SELECT * FROM ops_report")) == 1

    third = review.run_review(
        cat=CAT_L0, now=datetime(2026, 11, 7, 3, 0, tzinfo=UTC))
    assert third["report_id"] != first["report_id"]
    assert len(rows("SELECT * FROM ops_report")) == 2


def test_run_review_ledger_scope_is_review_all(env, monkeypatch):
    """台账按 actionable 分流: 有行动价值写 `review`, 否则写 `review_skip`。

    scope 恒为字面量 "review_all"(不是 SCOPE="review"), 于是运维能从台账里区分
    "整体评审跑了一趟"与"单动作评审被拦下"。detail 里的 actionable 标记是事后
    追认"当时到底该不该发通知"的唯一依据。
    """
    patch_stats_by_key(monkeypatch, {
        "disk_clean_logs": stats_of(decided=10, acc=100.0, false_rate=0.0)})
    res = review.run_review(
        cat=cat_of(disk_clean_logs=meta(ceiling=policy.L0)), now=NOW)
    assert res["upgrades"] == ["disk_clean_logs"]

    hit = ledger_rows(review.EVENT_REVIEW)
    assert len(hit) == 1
    assert hit[0]["scope"] == "review_all"
    assert hit[0]["ref_id"] == res["report_id"]
    assert hit[0]["verdict"] == res["verdict"]
    assert "actionable=True" in hit[0]["detail"]

    patch_stats_by_key(monkeypatch, {})
    res2 = review.run_review(cat=CAT_L0, now=NOW)
    assert res2["upgrades"] == []
    assert res2["downgrades"] == []
    assert res2["verdict"] != review.V_INCORRECT
    skip = ledger_rows(review.EVENT_REVIEW_SKIP)
    assert len(skip) == 1
    assert skip[0]["scope"] == "review_all"
    assert "actionable=False" in skip[0]["detail"]


# =============================================================== 契约⑪⑫: 通知
def test_notify_only_when_actionable(env, monkeypatch):
    """只在有行动价值时通知; 转发关闭 ⇒ 台账 degraded(裁定④), 报告状态跟着翻。

    把 blocked 也算 actionable 会让通知**永远**发(black 恒 blocked), 真出事时
    没人再看 —— 这正是契约⑪要拦的失效形态。
    """
    patch_stats_by_key(monkeypatch, {})
    quiet = review.run_review(cat=CAT_L0, now=NOW)
    assert quiet["notify_id"] == ""
    assert quiet["notify_status"] == ""
    assert quiet["notify_forward"] == ""
    assert rows("SELECT * FROM notify_log") == []

    patch_stats_by_key(monkeypatch, {
        "disk_clean_logs": stats_of(decided=10, acc=100.0, false_rate=0.0)})
    res = review.run_review(
        cat=cat_of(disk_clean_logs=meta(ceiling=policy.L0)), now=NOW)
    assert res["upgrades"] == ["disk_clean_logs"]

    assert HEX64.fullmatch(res["notify_id"])
    # 裁定④: 台账即真值, 转发只是尽力而为 ⇒ degraded 而不是悬在 pending
    assert res["notify_status"] == store.NOTIFY_DEGRADED
    assert res["notify_forward"] == "degraded"
    assert res["notify_error"] == ""
    logged = rows("SELECT * FROM notify_log")
    assert len(logged) == 1
    assert logged[0]["notify_id"] == res["notify_id"]
    assert logged[0]["notify_type"] == "autonomy_review"
    assert logged[0]["status"] == store.NOTIFY_DEGRADED
    assert logged[0]["degraded_reason"] == "forward_off"
    # run_review 不传 runbook_id: 评审结论不绑定任何单条 runbook
    assert logged[0]["runbook_id"] == ""
    # 转发关闭是**预期降级**而非投递失败 ⇒ 不许污染 degraded 列表
    assert not any("notify_failed" in note for note in res["degraded"])
    rep = rows("SELECT send_status FROM ops_report WHERE id=?",
               (res["report_id"],))
    assert rep[0]["send_status"] == store.NOTIFY_DEGRADED


@pytest.mark.parametrize("raw", [*review._FALSEY, " OFF "])
def test_notify_switch_off(env, monkeypatch, raw):
    """通知开关的假值集合与首尾空格容错(与 planner/notify 同口径)。"""
    monkeypatch.setenv(review._ENV_NOTIFY, raw)
    assert review.notify_enabled() is False


@pytest.mark.parametrize("raw", ["", "on", "true", "1", "yes"])
def test_notify_switch_on(env, monkeypatch, raw):
    """未设置 / 空串 / 任意非假值 ⇒ 默认**开**(告警宁可多发, 不可静默)。"""
    monkeypatch.setenv(review._ENV_NOTIFY, raw)
    assert review.notify_enabled() is True


def test_notify_disabled_skips_forward(env, monkeypatch):
    """关掉通知 ⇒ 一行 notify_log 都不写, 但**报告照落库、台账照写**。

    通知开关只关"打扰人"这一环, 绝不能顺手关掉留痕 —— 否则"我没收到告警"
    与"评审根本没跑"在事后无法区分。
    """
    monkeypatch.setenv(review._ENV_NOTIFY, "off")
    patch_stats_by_key(monkeypatch, {
        "disk_clean_logs": stats_of(decided=10, acc=100.0, false_rate=0.0)})
    res = review.run_review(
        cat=cat_of(disk_clean_logs=meta(ceiling=policy.L0)), now=NOW)

    assert res["notify_enabled"] is False
    assert res["upgrades"] == ["disk_clean_logs"]
    assert res["notify_id"] == ""
    assert rows("SELECT * FROM notify_log") == []
    assert len(rows("SELECT * FROM ops_report")) == 1
    assert ledger_rows(review.EVENT_REVIEW)


# =============================================================== 契约⑩: 观测面
def _fake_status(payload: dict):
    """把 `policy.status` 换成固定返回(每次给新 dict, 防被测函数就地改)。"""

    def _inner() -> dict:
        return dict(payload)

    return _inner


def test_status_is_readonly_and_llm_free(env, monkeypatch):
    """`status()` 三条引擎分支 + 两条"不许写回"的自证字段。

    `llm_used=False` / `writes_route_state=False` 不是注释, 是**可被观测面读到的
    事实**: 评审若哪天开始写档位或调 LLM, 这两个字段就必须一起改成 True —— 于是
    越权在 diff 里可见。engine 由 policy.status 的三个字段推出, 顺序有意义:
    配了 URL 就是 http(即使本机也有二进制), 都没配就是 none(绝不谎报 eval)。
    """
    monkeypatch.setattr(policy, "known_actions",
                        lambda cat=None: ["alpha_one", "beta_two"])
    common = {"locked": False, "lock_reason": policy.LOCK_NONE,
              "blacklist": list(REAL_BLACK), "catalog_ok": True,
              "catalog_count": 12, "mode": policy.MODE_AUTO,
              "degraded": ["x", "x", "y"]}
    branches = (
        {**common, "opa_url_masked": "http://opa:8181", "opa_binary_found": True},
        {**common, "opa_url_masked": "", "opa_binary_found": True},
        {**common, "opa_url_masked": "", "opa_binary_found": False},
    )
    expect = (policy.ENGINE_HTTP, policy.ENGINE_EVAL, policy.ENGINE_NONE)
    universe = sorted({"alpha_one", "beta_two", *planner.PLAYBOOK_BY_KEY})

    for payload, engine in zip(branches, expect, strict=True):
        monkeypatch.setattr(policy, "status", _fake_status(payload))
        st = review.status()
        assert set(st) == set(review.STATUS_KEYS)
        assert st["llm_used"] is False
        assert st["writes_route_state"] is False
        assert st["engine"] == engine
        assert st["gate_count"] == 2
        assert st["gates"] == review.gates()
        assert st["max_rows"] == review.MAX_ROWS
        assert st["notify_enabled"] is True
        assert st["action_universe"] == universe
        assert st["blacklist_count"] == len(REAL_BLACK)
        assert st["catalog_count"] == 12
        assert st["catalog_ok"] is True
        assert st["config_locked"] is False
        assert st["lock_reason"] == policy.LOCK_NONE
        assert st["mode"] == policy.MODE_AUTO
        # 降级项去重且保序(重复条目只噪音, 不增加信息)
        assert st["degraded"] == ["x", "y"]
        assert st["checked_at"]
        assert isinstance(st["elapsed_ms"], int)


# =============================================================== 契约①: 门槛不可运行期改
def test_gate_thresholds_are_not_runtime_knobs(env):
    """把 ops_config 的**每一个**旋钮都改成 0, 门槛必须一动不动。

    这是"Agent 不能自己给自己提权"最硬的一条钉子: 阈值一旦进了 ops_config,
    就存在一条"调门槛 → 重跑评审 → 自动升档"的通路, 而 ops_config 是运行期可写的。
    改门槛只能改代码 + 过测试 + 人工评审。
    """
    knobs = {r["key"] for r in rows("SELECT key FROM ops_config")}
    assert knobs
    forbidden = {"gate", "window_days", "min_samples", "min_high_conf_accuracy",
                 "max_false_alert_rate", "min_approve_rate", "approve_rate_applies"}
    assert not (knobs & forbidden)

    before = review.gates()
    for key in sorted(knobs):
        raw_exec("UPDATE ops_config SET value=? WHERE key=?", ("0", key))
    assert review.gates() == before
    assert review.GATES[review.GATE_L0_L1]["min_samples"] == 10
    assert review.GATES[review.GATE_L1_L2]["min_high_conf_accuracy"] == 92.0


def test_gates_returns_copies(env):
    """`gates()` 回副本: 调用方(报告渲染、观测面)改不动真值, 也加不出第三道门槛。"""
    snapshot = [dict(review.GATES[name]) for name in review.GATE_ORDER]
    got = review.gates()
    assert got == snapshot

    got[0]["min_samples"] = 0
    got[0]["gate"] = "hacked"
    got.append({"gate": "L2->L3"})

    assert review.gates() == snapshot
    assert review.GATES[review.GATE_L0_L1]["min_samples"] == 10
    assert review.gate_of(policy.L0) == review.GATE_L0_L1


# =============================================================== 契约③: 不自带黑名单
def test_module_carries_no_own_action_blacklist(env):
    """蓝本 BUG#2(两份黑名单): review 里**任何**容器都不得出现 black 动作名。

    黑名单唯一真值是 OPA catalog(源头是 autonomy_shared.rego 的 action_meta)。
    在 Python 里再抄一份的失效形态是: 改了 rego 忘了改副本, 于是"删表"在评审里
    看着是被拦的、在执行链上却已经放行。
    """
    for name in dir(review):
        if name.startswith("__"):
            continue
        value = getattr(review, name)
        if isinstance(value, (set, frozenset, tuple, list, dict)):
            for bad in REAL_BLACK:
                assert bad not in value, f"review.{name} 自带黑名单"


# =============================================================== 真 store 端到端
def test_real_store_seeding_feeds_quantitative_gate(env):
    """不 patch stats: 真 ops_audit 播种 10 条已批准 ⇒ 真过 L0->L1 门槛。

    这条用例是"门槛字段名与 audit_stats 返回键一一对上"的唯一端到端证据。若
    GATES 里写错一个键名(如 min_accuracy), 前面所有假 stats 用例照样全绿, 只有
    这里会露馅 —— 因为真取数给出的键不会被假 payload 掩盖。
    """
    seed_decided("disk_usage_review", 10, approved=10)
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)

    assert res["verdict"] == review.V_CORRECT
    assert res["recommended"] == review.REC_UPGRADE
    assert res["mode"] == review.MODE_PROMOTION
    assert res["gate"] == review.GATE_L0_L1
    assert res["metrics"]["decided"] == 10
    assert res["metrics"]["high_conf_accuracy"] == 100.0
    assert res["metrics"]["false_alert_rate"] == 0.0
    assert res["metrics"]["approve_rate"] == 100.0
    assert res["checks"] == {k: True for k in review.CHECK_KEYS}
    assert res["reasons"] == [
        review.REASON_PASS.format(cur=policy.L0, tgt=policy.L1)]


def test_real_store_sample_gate_holds(env):
    """真 store 上差一条样本 ⇒ hold 而不是 upgrade(样本闸先于质量闸)。"""
    seed_decided("disk_usage_review", 9, approved=9)
    res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)

    assert res["verdict"] == review.V_CORRECT
    assert res["recommended"] == review.REC_HOLD
    assert res["checks"]["sample_ok"] is False
    assert res["reasons"] == [
        review.REASON_SAMPLES.format(got=9, need=10, days=7)]


# =============================================== 契约⑧+⑬: 降级三件套与不外泄
def test_degraded_note_is_class_and_truncated_text(env, monkeypatch, caplog):
    """取数抛异常 ⇒ incorrect + 降级三件套齐备, 且对外只给人话常量(红线②⑩)。

    `_safe_err` 的实现是 `_clip(f"{cls}: {exc}", MAX_DETAIL)`: **只截断不掩码**
    (掩码是 `notify.mask_text` 的单一职责, review 侧不做第二份脱敏实现, 否则
    两份规则会各自漂移 —— 蓝本 BUG#2 的形态)。所以这里钉的是"不外泄堆栈帧 +
    长度有上限 + 异常原文只进 degraded/日志/台账", 不是"note 里没有敏感串"。
    """
    boom = "x" * 600
    patch_stats(monkeypatch, RuntimeError(boom))

    with caplog.at_level(logging.WARNING):
        res = review.evaluate_action("disk_usage_review", cat=CAT_L0, now=NOW)

    assert res["verdict"] == review.V_INCORRECT
    assert res["ok"] is False
    assert res["recommended"] == review.REC_BLOCKED
    # 对外 reasons 只给人话常量: 异常原文一个字都不进结论面
    assert res["reasons"] == [review.REASON_STATS_DOWN]

    # 腿一: degraded 列表(类名 + 截断, 614 > MAX_DETAIL ⇒ 截断真生效)
    assert len(res["degraded"]) == 1
    note = res["degraded"][0]
    assert note.startswith("RuntimeError: ")
    assert len(note) == review.MAX_DETAIL
    assert "Traceback" not in note
    assert 'File "' not in note

    # 腿三: store_ledger(store.ledger 只截到 2000, 故与 note 逐字相同)
    hit = ledger_rows(review.EVENT_REVIEW_SKIP, review.V_INCORRECT)
    assert len(hit) == 1
    assert hit[0]["scope"] == review.SCOPE
    assert hit[0]["ref_id"] == "disk_usage_review"
    assert hit[0]["detail"] == note

    # 腿二: logger
    assert note in caplog.text


# ===================================== 契约②④: L2 非 low 是闸门工作, 不是矛盾
def test_l2_not_low_is_blocked_not_contradiction(env):
    """ceiling=L1 + risk=medium ⇒ correct/blocked(闸门在干活), 不是 incorrect。

    rego **有意**把 pg_backup_dump 标成 medium/L1(见 autonomy_shared.rego L35):
    备份导出会落一份含业务数据的文件, 不该让 Agent 无人值守地自动跑。若这里判
    incorrect, 生产 `review_all` 的 verdict 取最差行 ⇒ 每轮评审都"出错了",
    通知天天报警(狼来了), 真出事时没人看。
    """
    cat = cat_of(pg_backup_dump=meta(risk="medium", ceiling=policy.L1))

    res = review.evaluate_action("pg_backup_dump", cat=cat, now=NOW)

    assert res["current_route"] == policy.L1
    assert res["risk_level"] == "medium"
    assert res["registered"] is True
    assert res["blacklisted"] is False
    assert res["gate"] == review.GATE_L1_L2
    assert res["target_route"] == policy.L2
    assert res["mode"] == review.MODE_PROMOTION
    assert res["window_days"] == 30
    assert res["checks"]["registered"] is True
    assert res["checks"]["not_black"] is True
    assert res["checks"]["risk_ok"] is False
    assert res["upgrade_allowed"] is False
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["recommended"] == review.REC_BLOCKED
    assert res["reasons"] == [review.REASON_L2_NOT_LOW]
    # 闸门路径早返回, 根本没去取数 ⇒ metrics 空、degraded 空(不是静默失败)
    assert res["metrics"] == {}
    assert res["degraded"] == []

    # 显式请求同一道门槛必须与"按现档推导"逐字同结论(除耗时)。
    # 若二者不一致, 说明 `_resolve_gate` 的缺省推导与显式请求走了两套逻辑。
    explicit = review.evaluate_action("pg_backup_dump", cat=cat,
                                      gate=review.GATE_L1_L2, now=NOW)
    drop = "elapsed_ms"
    assert {k: v for k, v in explicit.items() if k != drop} == {
        k: v for k, v in res.items() if k != drop}


# ============================================ 真 OPA: rego 事实即评审结论
@needs_opa
def test_real_opa_pg_backup_dump_is_gate_not_conflict(env):
    """真 OPA 子进程 + 真 rego: medium/L1 ⇒ correct + blocked + L2_NOT_LOW。

    这条用例把"闸门正常工作 vs 策略被改坏"的分野钉在**真策略文件**上: 假 catalog
    能造出的形状, 真 rego 也必须给出同样的结论, 否则说明 `policy.max_autonomy` /
    `policy.risk_of` 的取数口径与评审侧的假设不一致。
    """
    cat = policy.catalog()
    assert cat["ok"] is True
    assert cat["engine"] != policy.ENGINE_NONE

    res = review.evaluate_action("pg_backup_dump", cat=cat, now=NOW)

    assert res["risk_level"] == "medium"
    assert res["current_route"] == policy.L1
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["recommended"] == review.REC_BLOCKED
    assert res["reasons"] == [review.REASON_L2_NOT_LOW]


@needs_opa
def test_real_opa_black_action_never_upgrades(env):
    """真 rego L39: drop_table = black/L0 ⇒ 永不升档, 且**不是**矛盾。

    `contradiction` 的第一支要求 `RANK[current] > RANK[L0]`, 而 rego 给 black 动作
    的天花板本就是 L0 ⇒ 数据自洽, 判 correct。只有"risk=black 却给到 L1/L2"才是
    rego 被改坏, 那才该判 incorrect(见 test_black_at_l1_is_contradiction)。
    """
    cat = policy.catalog()

    res = review.evaluate_action("drop_table", cat=cat, now=NOW)

    assert res["risk_level"] == "black"
    assert res["blacklisted"] is True
    assert res["current_route"] == policy.L0
    assert res["checks"]["not_black"] is False
    assert res["upgrade_allowed"] is False
    assert res["verdict"] == review.V_CORRECT
    assert res["ok"] is True
    assert res["recommended"] == review.REC_BLOCKED
    assert res["reasons"] == [review.REASON_BLACK]
    assert res["degraded"] == []
