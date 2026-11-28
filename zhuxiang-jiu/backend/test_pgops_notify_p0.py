"""PG 运维自治回路 · P0 测试(管理员通知模块: 台账真值 / 脱敏 / fail-closed / 补投)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_pgops_notify_p0.py -q -o addopts=""

钉死的五件事(每件都对应一个真实失效形态, 不是凑覆盖率)
------------------------------------------------------------------
① **台账先于投递**(用户裁定④)。任何降级路径下 notify_log 都必须恰好留一行:
   "发出去了但没记录" 与 "记录了但没发" 都得事后能查, 否则告警漏发无从追责。
② **投递参数缺失即降级, 绝不猜**(硬规则③ fail-closed)。`PGOPS_NOTIFY_ADMIN_ID`
   未配 ⇒ 不投递。运维正文含慢 SQL 片段与内部指标, 发给"随便某个 id=1 的注册用户"
   就是红线① 泄露 —— 宁可没人收到, 不能发错人。
③ **脱敏先于截断**。反过来会把一条凭据切成半截留在正文里(半截也是泄露)。
④ **分类只取不可退订项**。否则第 4 条告警起就被 message_service 的防骚扰限流
   (营销每日 3 / 每周 10)静默吃掉, 蓝本"钉钉发出去了但没人看见"原样重演。
⑤ **钉钉/SMTP 真的被取消了**。不是"代码里恰好没写", 而是三条源码级钉子:
   本模块只读 4 个 `PGOPS_NOTIFY_*` env、不 import 任何出网传输模块, 且已取消的
   凭据前缀只允许出现在 FORBIDDEN_ENV_PREFIXES(仅供观测面上报)那一行。

与生产代码同受 ruff 判罚(select=E9,F,UP,B,SIM,RUF012,RUF015,RUF100)。
测试里出现的连接串一律是**无凭据占位形态**(硬规则②: 禁止夹具出现口令),
需要验证凭据掩码时用 `placeholder-value` 这类一眼可辨的非真值。
"""
import asyncio
import builtins
import json
import os
import re
import sys
import types
from pathlib import Path

import pytest

import services.pgops_notify_service as svc
import services.pgops_store_service as store
from repositories import message_repository as mr


# =============================================================== 夹具与假件
def _clear_notify_env(monkeypatch) -> None:
    """清掉本模块读的全部 env + 已取消的外部凭据 env。

    清后者不是洁癖: 若宿主机上真配着 `DING_WEBHOOK`, 而本模块某天被人改回读它,
    测试会在"碰巧配了"的机器上过、在干净机器上挂 —— 那种漂移最难查。
    """
    for key in (svc._ENV_ADMIN_ID, svc._ENV_CHANNEL,
                svc._ENV_FORWARD, svc._ENV_TIMEOUT):
        monkeypatch.delenv(key, raising=False)
    for prefix in svc.FORBIDDEN_ENV_PREFIXES:
        for key in [k for k in os.environ if k.upper().startswith(prefix)]:
            monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """硬隔离: DB 落 tmp_path, env 清零, 建表。

    teardown 里先 `flush` 再让 monkeypatch 撤销 —— 顺序是**安全约束**而非风格:
    转发线程收尾时会回写 notify_log, 若 `PGOPS_HOME` 已先被撤销, 那次回写就会落到
    真实仓库的 `.trae/pgops.db` 上(测试污染生产台账)。
    """
    monkeypatch.setenv(store._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(store._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(store._ENV_PG_ENABLED, raising=False)
    _clear_notify_env(monkeypatch)
    store.init_db()
    yield tmp_path
    svc.flush(5)
    with svc._lock:
        svc._inflight.clear()


@pytest.fixture()
def bare(tmp_path, monkeypatch):
    """未建表的空工作区: 验 notify() 在存储层坏掉时也不抛异常"""
    monkeypatch.setenv(store._ENV_HOME, str(tmp_path))
    monkeypatch.delenv(store._ENV_PG_DSN, raising=False)
    monkeypatch.delenv(store._ENV_PG_ENABLED, raising=False)
    _clear_notify_env(monkeypatch)
    return tmp_path


class _Recorder:
    """假 MessageService 的共享状态(调用留痕 + 可注入延迟/异常)"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.delay: float = 0.0
        self.error: Exception | None = None


_REC = _Recorder()


class _FakeMessageService:
    """只记录调用参数。签名必须能吃 `_send` 的位置参数 + category/priority 关键字。"""

    def __init__(self, repo: object = None) -> None:
        self.repo = repo

    async def send_message(self, user_id: int, channel: str, title: str, content: str,
                           category: str = "", template_id: int = 0,
                           jump_url: str = "", priority: str = "") -> dict:
        _REC.calls.append({"user_id": user_id, "channel": channel, "title": title,
                           "content": content, "category": category,
                           "template_id": template_id, "jump_url": jump_url,
                           "priority": priority})
        if _REC.delay:
            await asyncio.sleep(_REC.delay)
        if _REC.error is not None:
            raise _REC.error
        return {"id": len(_REC.calls), "userId": user_id, "channel": channel,
                "status": "sent"}


def install_fake(monkeypatch) -> _Recorder:
    """把假 MessageService 塞进 sys.modules。

    `_send` 用的是 `from services.message_service import MessageService`(函数内 import),
    所以替换 sys.modules 条目即可生效, 不需要动生产代码一行。
    """
    mod = types.ModuleType("services.message_service")
    mod.MessageService = _FakeMessageService
    monkeypatch.setitem(sys.modules, "services.message_service", mod)
    _REC.calls.clear()
    _REC.delay = 0.0
    _REC.error = None
    return _REC


def one(sql: str, params: tuple = ()) -> dict:
    """直读一行: 断言落库真值, 而不是断言 API 回显"""
    conn = store.connect()
    try:
        rows = store._rows(conn.execute(sql, params))
    finally:
        conn.close()
    return rows[0] if rows else {}


def notify_row(notify_id: str) -> dict:
    return one("SELECT * FROM notify_log WHERE notify_id=?", (notify_id,))


def ledger_where(**kv: str) -> list[dict]:
    """按列等值查台账(键只来自本模块常量 ⇒ 不构成 SQL 拼接注入面)"""
    conn = store.connect()
    try:
        if not kv:
            return store._rows(conn.execute("SELECT * FROM store_ledger ORDER BY id"))
        keys = list(kv)
        where = " AND ".join(f"{k}=?" for k in keys)
        return store._rows(conn.execute(
            f"SELECT * FROM store_ledger WHERE {where} ORDER BY id",
            tuple(kv[k] for k in keys)))
    finally:
        conn.close()


def count(sql: str, params: tuple = ()) -> int:
    return int(one(f"SELECT COUNT(*) AS n FROM ({sql})", params).get("n", 0))


# =============================================================== ① 脱敏(硬规则强制项①)
def test_mask_dsn_credentials_keeps_host_and_db():
    """连接串凭据整体吃掉, 但保留 host/db —— 排障要知道连的是哪台, 不需要知道口令"""
    raw = "postgresql://demo_user:placeholder-value@127.0.0.1:5432/opsdb"
    out = svc.mask_text(raw)
    assert out == "postgresql://***:***@127.0.0.1:5432/opsdb"
    assert "placeholder-value" not in out
    assert "demo_user" not in out


def test_mask_secret_key_value_pairs():
    """12 个密钥键名逐个覆盖: 漏一个就等于给它开了明文口子"""
    for key in svc._SECRET_KEYS:
        out = svc.mask_text(f"{key}=PLACEHOLDER-VALUE")
        assert "PLACEHOLDER-VALUE" not in out, key
        assert out == f"{key}=***", key
    # 分隔符形态(: 与 = 与多空格)都得吃
    assert svc.mask_text("token: abc123") == "token: ***"
    assert svc.mask_text("password  =  abc123") == "password  =  ***"


def test_mask_phone_keeps_prefix_and_suffix():
    """掩中段不掩首尾: 值班人要能认出"是哪个号"而不需要完整号"""
    assert svc.mask_text("联系 13812345678 处理") == "联系 138****5678 处理"


def test_mask_idcard_runs_before_phone():
    """18 位身份证里含 11 位数字子串; 顺序反了会被手机号规则撕成两半(半截也是泄露)"""
    out = svc.mask_text("身份证 11010119900307617X 已核验")
    assert out == "身份证 110101********X 已核验"
    assert "19900307" not in out


def test_mask_email_keeps_two_chars_and_domain():
    assert svc.mask_text("通知 zhangsan@example.com 抄送") == "通知 zh***@example.com 抄送"


def test_mask_chinese_address_key_value():
    out = svc.mask_text("收货地址: 北京市朝阳区某街道 1 号 3 单元")
    assert out == "收货地址: ***"
    assert "朝阳区" not in out


def test_mask_handles_none_and_empty():
    """红线③: 任何路径都返回 str, 不返回 None(下游要做字符串切片)"""
    assert svc.mask_text(None) == ""
    assert svc.mask_text("") == ""
    assert svc.mask_text(12345) == "12345"


def test_mask_is_idempotent():
    """幂等是"多掩一次不会毁掉已掩内容"的前提 —— retry_backlog 会对同一正文再掩一遍"""
    for raw in ("postgresql://demo_user:placeholder-value@127.0.0.1:5432/opsdb",
                "api_key=PLACEHOLDER-VALUE", "联系 13812345678",
                "收货地址: 北京市朝阳区某街道 1 号", "身份证 11010119900307617X"):
        once = svc.mask_text(raw)
        assert svc.mask_text(once) == once, raw


def test_clip_appends_marker_only_when_over_limit():
    assert svc._clip("abc", 10) == "abc"
    assert svc._clip("a" * 25, 20) == "a" * 20 + svc.TRUNCATED


def test_notify_masks_before_clipping_so_secret_never_survives(home):
    """**先掩码后截断**的判别性测试。

    密钥放在正文开头、总长远超 MAX_CONTENT: 若实现是"先截断后掩码", 截断后的前 4000
    字符里仍然完整含 `api_key=PLACEHOLDER-VALUE`(它在第 0~25 字符), 断言就会挂。
    """
    body = "api_key=PLACEHOLDER-VALUE " + "x" * (svc.MAX_CONTENT + 500)
    out = svc.notify("degraded", "t", body)
    row = notify_row(out["notify_id"])
    assert "PLACEHOLDER-VALUE" not in row["content"]
    assert row["content"].endswith(svc.TRUNCATED)
    assert len(row["content"]) == svc.MAX_CONTENT + len(svc.TRUNCATED)


def test_notify_clips_title_and_content_to_limits(home):
    out = svc.notify("alert_auto", "T" * 300, "c" * 5000)
    row = notify_row(out["notify_id"])
    assert len(row["title"]) == svc.MAX_TITLE + len(svc.TRUNCATED)
    assert len(row["content"]) == svc.MAX_CONTENT + len(svc.TRUNCATED)


def test_notify_masks_sensitive_fields_before_writing_row(home):
    """红线①: 落进 sqlite 的就已经是脱敏文本 —— 台账本身不能变成泄露面"""
    body = ("慢查询来自 13812345678, dsn 见运维群; "
            "收件 zhangsan@example.com; 收货地址: 北京市朝阳区某街道 1 号")
    out = svc.notify("degraded", "告警 13912345678", body)
    row = notify_row(out["notify_id"])
    for leaked in ("13812345678", "13912345678", "zhangsan@example.com", "朝阳区"):
        assert leaked not in row["title"], leaked
        assert leaked not in row["content"], leaked


def test_notify_falls_back_to_none_for_blank_title_and_content(home):
    """红线③: 关键字段任何路径非空。空标题会让观测面上出现一排看不出是什么的行"""
    out = svc.notify("alert_auto", "", "   ")
    row = notify_row(out["notify_id"])
    assert row["title"] == "none"
    assert row["content"] == "none"


# =============================================================== ② 路由与严重度(单一真值)
def test_route_covers_every_registered_type():
    for nt, (sev, label) in svc.NOTIFY_TYPES.items():
        assert svc.route(nt) == {"notify_type": nt, "severity": sev,
                                 "label": label, "known": True}
        assert sev in svc.SEVERITIES
        assert label


def test_route_unknown_type_defaults_but_is_not_dropped():
    """表外类型 known=False 却照样投递 —— 丢通知是红线② 最坏形态, 拼错类型不该静默"""
    out = svc.route("bogus_type")
    assert out == {"notify_type": "bogus_type", "severity": svc.DEFAULT_SEVERITY,
                   "label": "未登记类型", "known": False}


def test_route_blank_type_normalizes_to_empty_string():
    for raw in ("", None, "   "):
        out = svc.route(raw)
        assert out["notify_type"] == ""
        assert out["known"] is False
        assert out["severity"] == svc.DEFAULT_SEVERITY


def test_notify_type_table_is_the_single_source_of_truth():
    """8 类通知恰好覆盖六服务的出口; 少一类就意味着某个失效形态没人被叫醒"""
    assert set(svc.NOTIFY_TYPES) == {
        "alert_pending", "alert_auto", "execute_failed", "circuit_break",
        "emergency_lock", "degraded", "report_daily", "autonomy_review"}
    assert svc.NOTIFY_TYPES["execute_failed"][0] == svc.SEV_CRITICAL
    assert svc.NOTIFY_TYPES["circuit_break"][0] == svc.SEV_CRITICAL
    assert svc.NOTIFY_TYPES["emergency_lock"][0] == svc.SEV_CRITICAL
    assert svc.NOTIFY_TYPES["report_daily"][0] == svc.SEV_INFO
    assert svc.status()["types"] == sorted(svc.NOTIFY_TYPES)


def test_severity_override_raises_category_and_priority(home, monkeypatch):
    """显式 severity 覆盖表内默认: 日报里发现熔断时要能临时提到 P0"""
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    out = svc.notify("report_daily", "t", "c", severity=svc.SEV_CRITICAL)
    assert out["severity"] == svc.SEV_CRITICAL
    assert svc.flush(5)["ok"] is True
    call = rec.calls[0]
    assert call["category"] == mr.CATEGORY_SECURITY
    assert call["priority"] == mr.PRIORITY_P0


def test_severity_default_follows_type_table(home, monkeypatch):
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    svc.notify("report_daily", "t", "c")
    assert svc.flush(5)["ok"] is True
    assert rec.calls[0]["category"] == mr.CATEGORY_SYSTEM
    assert rec.calls[0]["priority"] == mr.PRIORITY_P2


def test_invalid_severity_ledgers_unknown_and_falls_back(home):
    """非法严重度不抛、不静默: 记一条 unknown 台账后回落类型表默认值"""
    out = svc.notify("report_daily", "t", "c", severity="panic")
    assert out["ok"] is True
    assert out["severity"] == svc.SEV_INFO
    hits = ledger_where(event=store.EVENT_NOTIFY, verdict="unknown",
                        scope="notify_severity_invalid")
    assert len(hits) == 1
    assert hits[0]["detail"] == "panic"


# =============================================================== ③ 投递参数解析
def test_forward_enabled_defaults_to_on(home):
    """默认开: 不配任何 env 时通知必须真的能发出去(蓝本的钉钉是配了才发)"""
    assert svc.forward_enabled() == (True, "")


def test_forward_enabled_only_explicit_off_switches(home, monkeypatch):
    """只有显式关才关。垃圾值按"开"处理 —— 手滑打错 env 不该让告警哑火"""
    for raw in ("off", "false", "0", "no", "OFF", "False", " No "):
        monkeypatch.setenv(svc._ENV_FORWARD, raw)
        assert svc.forward_enabled() == (False, "forward_off"), raw
    for raw in ("of", "disable", "", "  ", "maybe", "1", "on", "true"):
        monkeypatch.setenv(svc._ENV_FORWARD, raw)
        assert svc.forward_enabled() == (True, ""), raw


def test_admin_id_unset_is_not_defaulted_to_one(home, monkeypatch):
    """**判别性钉子**: 未配接收人绝不退化成 uid=1。

    运维正文含慢 SQL 片段与内部指标, 发给"随便某个 id=1 的注册用户"= 红线①。
    蓝本里钉钉 webhook 就是这种"配了才发"的隐式默认, 这里必须显式返回 0。
    """
    monkeypatch.delenv(svc._ENV_ADMIN_ID, raising=False)
    assert svc._admin_id() == (0, "admin_id_unset")


def test_admin_id_rejects_non_positive_and_garbage(home, monkeypatch):
    for raw in ("abc", "0", "-5", "1.5", "", "   "):
        monkeypatch.setenv(svc._ENV_ADMIN_ID, raw)
        uid, reason = svc._admin_id()
        assert uid == 0, raw
        assert reason in ("admin_id_invalid", "admin_id_unset"), raw


def test_admin_id_accepts_positive_int_with_padding(home, monkeypatch):
    monkeypatch.setenv(svc._ENV_ADMIN_ID, " 42 ")
    assert svc._admin_id() == (42, "")


def test_channel_defaults_to_inmail_and_validates_whitelist(home, monkeypatch):
    """渠道白名单取自 message_repository(单一真值), 本模块不带字符串副本"""
    monkeypatch.delenv(svc._ENV_CHANNEL, raising=False)
    assert svc._channel(mr) == (mr.CHANNEL_INMAIL, "")
    monkeypatch.setenv(svc._ENV_CHANNEL, mr.CHANNEL_POPUP)
    assert svc._channel(mr) == (mr.CHANNEL_POPUP, "")
    monkeypatch.setenv(svc._ENV_CHANNEL, "webhook")
    assert svc._channel(mr) == ("", "channel_invalid:webhook")


def test_channel_invalid_reason_is_masked(home, monkeypatch):
    """非法渠道值会进台账/降级原因 ⇒ 先脱敏再落, 否则 env 里的密钥会被抄进 sqlite"""
    monkeypatch.setenv(svc._ENV_CHANNEL, "token=PLACEHOLDER-VALUE")
    chan, reason = svc._channel(mr)
    assert chan == ""
    assert "PLACEHOLDER-VALUE" not in reason
    assert reason.startswith("channel_invalid:")


def test_timeout_defaults_and_parses_float(home, monkeypatch):
    monkeypatch.delenv(svc._ENV_TIMEOUT, raising=False)
    assert svc._timeout_seconds() == svc.DEFAULT_TIMEOUT == 10.0
    monkeypatch.setenv(svc._ENV_TIMEOUT, "5")
    assert svc._timeout_seconds() == 5.0
    monkeypatch.setenv(svc._ENV_TIMEOUT, "0.5")
    assert svc._timeout_seconds() == 0.5


def test_timeout_garbage_ledgers_unknown_and_falls_back(home, monkeypatch):
    monkeypatch.setenv(svc._ENV_TIMEOUT, "abc")
    assert svc._timeout_seconds() == svc.DEFAULT_TIMEOUT
    hits = ledger_where(event=store.EVENT_NOTIFY, verdict="unknown",
                        scope="notify_timeout_invalid")
    assert len(hits) == 1
    assert hits[0]["detail"] == "abc"


def test_timeout_out_of_range_ledgers_and_falls_back(home, monkeypatch):
    """上下界都要夹: 0.1s 会让每条告警都超时(假故障), 9999s 会让 daemon 线程堆积"""
    for raw in ("0.1", "9999", "-1"):
        monkeypatch.setenv(svc._ENV_TIMEOUT, raw)
        assert svc._timeout_seconds() == svc.DEFAULT_TIMEOUT, raw
    hits = ledger_where(event=store.EVENT_NOTIFY, verdict="unknown",
                        scope="notify_timeout_out_of_range")
    assert len(hits) == 3


def test_consts_exposes_real_message_repository(home):
    """常量可达性是投递前置条件之一; 拿到的必须是真模块而不是硬编码字符串"""
    got = svc._consts()
    assert got is not None
    for name in ("CHANNEL_INMAIL", "CHANNEL_POPUP", "CATEGORY_SECURITY",
                 "CATEGORY_SYSTEM", "PRIORITY_P0", "PRIORITY_P1", "PRIORITY_P2"):
        assert hasattr(got, name), name
    assert got.CHANNEL_INMAIL == mr.CHANNEL_INMAIL


def test_consts_swallows_import_failure_instead_of_raising(home, monkeypatch):
    """message 链路坏掉必须是"可降级事件", 不能是致命的导入期故障(见 _consts docstring)

    要同时掐掉两处才能真触发 ImportError: `repositories` 包对象上的属性(否则
    `from repositories import message_repository` 走 getattr 命中缓存直接返回)
    与 sys.modules 条目(置 None 会让子模块导入 halt)。
    """
    pkg = sys.modules["repositories"]
    monkeypatch.delattr(pkg, "message_repository", raising=False)
    monkeypatch.setitem(sys.modules, "repositories.message_repository", None)
    assert svc._consts() is None
    hits = ledger_where(event=store.EVENT_NOTIFY, verdict="unknown",
                        scope="message_import")
    assert len(hits) == 1
    # 不钉死具体类名(CPython 这里抛 ModuleNotFoundError, 它是 ImportError 子类);
    # 钉的是"记下来的确实是一次导入失败", 而不是某个被顺手吞掉的别的异常。
    err_cls = getattr(builtins, hits[0]["detail"], None)
    assert err_cls is not None and issubclass(err_cls, ImportError)


# =============================================================== ④ notify 降级路径
def test_forward_off_degrades_but_ledger_row_survives(home, monkeypatch):
    """红线②+用户裁定④: 不外发也必须留下台账行 —— "只落台账"是演练模式的语义"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    out = svc.notify("alert_auto", "t", "c")
    assert out["ok"] is True
    assert out["forward"] == "degraded"
    assert out["status"] == store.NOTIFY_DEGRADED
    assert out["degraded_reason"] == "forward_off"
    row = notify_row(out["notify_id"])
    assert row["status"] == store.NOTIFY_DEGRADED
    assert row["degraded_reason"] == "forward_off"
    assert count("SELECT notify_id FROM notify_log") == 1


def test_missing_admin_id_degrades_and_target_stays_bare(home, monkeypatch):
    """未配接收人 ⇒ 不投递, 且 target 不写成 `admin:0`(那会被误读成"发给了 0 号")"""
    out = svc.notify("circuit_break", "熔断", "连续失败 3 次")
    assert out["forward"] == "degraded"
    assert out["degraded_reason"] == "admin_id_unset"
    row = notify_row(out["notify_id"])
    assert row["target"] == "admin"
    assert row["channel"] == "admin"


def test_dispatch_check_order_forward_switch_wins(home, monkeypatch):
    """**顺序钉子**: 外发开关在接收人之前。

    顺序反了, 演练环境(显式关外发 + 没配 admin)会把降级原因报成 `admin_id_unset`,
    值班人会去查一个根本不存在的人员配置问题 —— 错误的原因比没有原因更贵。
    """
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    monkeypatch.delenv(svc._ENV_ADMIN_ID, raising=False)
    out = svc.notify("degraded", "t", "c")
    assert out["degraded_reason"] == "forward_off"


def test_invalid_channel_degrades_with_masked_reason(home, monkeypatch):
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    monkeypatch.setenv(svc._ENV_CHANNEL, "webhook")
    out = svc.notify("alert_pending", "t", "c")
    assert out["forward"] == "degraded"
    assert out["degraded_reason"] == "channel_invalid:webhook"
    assert notify_row(out["notify_id"])["status"] == store.NOTIFY_DEGRADED


def test_unreachable_message_consts_degrades_not_hardcodes(home, monkeypatch):
    """常量取不到 ⇒ 降级, 而不是退化成硬编码 "inmail"(见 _consts docstring)"""
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    monkeypatch.setattr(svc, "_consts", lambda **kw: None)
    out = svc.notify("alert_pending", "t", "c")
    assert out["forward"] == "degraded"
    assert out["degraded_reason"] == "message_service_unavailable"


def test_inflight_cap_degrades_with_queue_full(home, monkeypatch):
    """在飞上限是"下游卡死时不要把线程堆到 OOM"的闸; 触发时必须显式降级"""
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    install_fake(monkeypatch)
    monkeypatch.setattr(svc, "MAX_INFLIGHT", 0)
    out = svc.notify("alert_pending", "t", "c")
    assert out["forward"] == "degraded"
    assert out["degraded_reason"] == "queue_full"


def test_empty_notify_type_is_rejected_and_writes_no_row(home):
    """**唯一不落行的分支**: 没有类型就无法路由严重度, 落一条无法归类的行等于污染台账"""
    out = svc.notify("", "t", "c")
    assert out["ok"] is False
    assert out["error"] == "notify_type_required"
    assert out["forward"] == "skipped"
    assert out["notify_id"] == ""
    assert count("SELECT notify_id FROM notify_log") == 0
    hits = ledger_where(event=store.EVENT_NOTIFY, verdict="incorrect",
                        scope="notify_type_empty")
    assert len(hits) == 1


def test_unknown_notify_type_is_ledgered_but_still_delivered(home):
    """表外类型**照样投递**(丢通知 = 红线② 最坏形态), 但记 unknown 让拼写错误可见"""
    out = svc.notify("bogus_type", "t", "c")
    assert out["ok"] is True
    assert out["known_type"] is False
    assert out["label"] == "未登记类型"
    assert out["severity"] == svc.DEFAULT_SEVERITY
    assert notify_row(out["notify_id"])["notify_type"] == "bogus_type"
    hits = ledger_where(event=store.EVENT_NOTIFY, verdict="unknown",
                        scope="notify_type_unknown")
    assert len(hits) == 1
    assert hits[0]["detail"] == "bogus_type"


def test_record_failure_surfaces_error_not_empty_shell(home, monkeypatch):
    """sqlite 也坏了 ⇒ ok=False + 具体错误。绝不回一个"看起来成功"的空壳(docstring)"""
    monkeypatch.setattr(store, "record_notify",
                        lambda *a, **k: {"ok": False, "ids": [], "error": "disk_full"})
    out = svc.notify("execute_failed", "t", "c")
    assert out["ok"] is False
    assert out["error"] == "disk_full"
    assert out["forward"] == "skipped"


def test_notify_survives_missing_schema(bare):
    """建表都没跑过时不得抛异常 —— 通知模块常在 init_db 之前被别的链路拉起"""
    out = svc.notify("degraded", "t", "c")
    assert out["ok"] is False
    assert out["error"]


def test_runbook_id_round_trips_into_row(home):
    """runbook_id 是 L1 审批的关联键; 丢了就没法从通知回溯到「要执行什么」"""
    out = svc.notify("alert_pending", "待审批", "重建索引", runbook_id="rb-20261105-01")
    row = notify_row(out["notify_id"])
    assert row["runbook_id"] == "rb-20261105-01"
    assert store.list_notify(runbook_id="rb-20261105-01")["count"] == 1


def test_notify_id_follows_recipient(home, monkeypatch):
    """收件人不同即不同通知(刻意设计): 换管理员后旧行不会被新行覆盖掉"""
    ts = "2026-11-05T02:00:00+00:00"
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    a = svc.notify("alert_auto", "t", "c", created_at=ts)["notify_id"]
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "43")
    b = svc.notify("alert_auto", "t", "c", created_at=ts)["notify_id"]
    assert a != b
    assert a == store.content_key(ts, "alert_auto", "admin", "admin:42", "")
    assert b == store.content_key(ts, "alert_auto", "admin", "admin:43", "")
    assert count("SELECT notify_id FROM notify_log") == 2


def test_same_recipient_and_timestamp_is_idempotent(home, monkeypatch):
    """同一采集重跑不得刷出重复告警行(ON CONFLICT DO UPDATE), 否则日报数字全是水分"""
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    ts = "2026-11-05T02:00:00+00:00"
    first = svc.notify("alert_auto", "t", "c", created_at=ts)
    second = svc.notify("alert_auto", "t", "c", created_at=ts)
    assert first["notify_id"] == second["notify_id"]
    assert count("SELECT notify_id FROM notify_log") == 1


# =============================================================== ④ 转发终态
def test_forward_success_writes_forwarded_and_payload_matches(home, monkeypatch):
    """成功路径的**载荷**逐字段核对: 发错渠道/错分类/错优先级都是静默失效。

    category 必须是不可退订项(设计约束③), priority 必须由 severity 决定 ——
    execute_failed 是 critical ⇒ P0。写成 P2 不会报错, 只会让告警排在营销消息后面。
    """
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    out = svc.notify("execute_failed", "动作执行失败", "REINDEX CONCURRENTLY 超时")
    assert out["ok"] is True
    assert out["forward"] == "queued"
    assert out["status"] == store.NOTIFY_PENDING      # 落盘瞬间还没发出去
    assert svc.flush(5)["ok"] is True
    row = notify_row(out["notify_id"])
    assert row["status"] == store.NOTIFY_FORWARDED
    assert row["forwarded_at"]
    assert row["degraded_reason"] == ""
    assert len(rec.calls) == 1
    call = rec.calls[0]
    assert call["user_id"] == 42
    assert call["channel"] == mr.CHANNEL_INMAIL
    assert call["category"] == mr.CATEGORY_SECURITY
    assert call["priority"] == mr.PRIORITY_P0
    assert call["title"] == "动作执行失败"
    assert call["content"] == "REINDEX CONCURRENTLY 超时"
    assert ledger_where(event=store.EVENT_NOTIFY, verdict="correct",
                        scope="notify_forward", ref_id=out["notify_id"])


def test_forward_terminal_states_cover_all_three_severities(home, monkeypatch):
    """三档严重度 → (分类, 优先级) 全表核对; 漏一档就等于那档告警走错通道"""
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    expect = {"execute_failed": (mr.CATEGORY_SECURITY, mr.PRIORITY_P0),
              "alert_pending": (mr.CATEGORY_SECURITY, mr.PRIORITY_P1),
              "alert_auto": (mr.CATEGORY_SYSTEM, mr.PRIORITY_P2)}
    for nt in expect:
        svc.notify(nt, f"标题-{nt}", "正文")
    assert svc.flush(5)["ok"] is True
    got = {c["title"]: (c["category"], c["priority"]) for c in rec.calls}
    assert got == {f"标题-{nt}": v for nt, v in expect.items()}


def test_forward_timeout_degrades_and_keeps_audit_trail(home, monkeypatch):
    """超时 ⇒ degraded(不是 failed): 补投该管, 但不该占用"需要人看"的失败位。"""
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    monkeypatch.setenv(svc._ENV_TIMEOUT, "0.6")
    rec.delay = 3.0
    out = svc.notify("alert_auto", "t", "c")
    assert svc.flush(5)["ok"] is True
    row = notify_row(out["notify_id"])
    assert row["status"] == store.NOTIFY_DEGRADED
    assert row["degraded_reason"] == "forward_timeout"
    assert row["forwarded_at"]                        # degraded 也算"处理过了"
    assert ledger_where(event=store.EVENT_NOTIFY, verdict="unknown",
                        scope="notify_forward", ref_id=out["notify_id"])


def test_forward_error_marks_failed_and_masks_reason(home, monkeypatch):
    """message_service 抛错 ⇒ failed + reason, 且 reason 里的连接串凭据必须被掩掉。

    reason 会一路进 notify_log 与观测面 —— 硬规则⑩ 禁止把内部细节原样摊给客户端,
    硬规则强制项① 要求密钥掩码。这里用一眼可辨的占位值(硬规则②: 夹具禁真凭据)。
    """
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    rec.error = ValueError("发送被拦截: 超频, dsn=postgresql://demo_user:placeholder-value@127.0.0.1/db")
    out = svc.notify("circuit_break", "熔断", "连续失败 3 次")
    assert svc.flush(5)["ok"] is True
    row = notify_row(out["notify_id"])
    assert row["status"] == store.NOTIFY_FAILED
    assert row["degraded_reason"].startswith("forward_error:ValueError")
    assert "placeholder-value" not in row["degraded_reason"]
    assert "demo_user" not in row["degraded_reason"]
    assert svc.MASK in row["degraded_reason"]


def test_flush_reports_timeout_without_killing_worker(home, monkeypatch):
    """flush 超时只**报告**不杀线程(daemon 自生自灭), 随后仍能收尾成 forwarded。"""
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    monkeypatch.setenv(svc._ENV_TIMEOUT, "20")
    rec.delay = 1.5
    out = svc.notify("alert_auto", "t", "c")
    early = svc.flush(0.3)
    assert early["ok"] is False
    assert early["timeout"] is True
    assert early["inflight"] >= 1
    assert notify_row(out["notify_id"])["status"] == store.NOTIFY_PENDING
    assert svc.flush(5)["ok"] is True
    assert notify_row(out["notify_id"])["status"] == store.NOTIFY_FORWARDED


def test_worker_failure_never_escapes_into_caller(home, monkeypatch):
    """红线②: 下游投递炸了也不能让**告警产生方**(sensor/executor)跟着炸。"""
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    rec.error = RuntimeError("message_service boom")
    out = svc.notify("degraded", "t", "c")
    assert out["ok"] is True                          # 台账已落, 通知算产生了
    assert svc.flush(5)["ok"] is True
    assert notify_row(out["notify_id"])["status"] == store.NOTIFY_FAILED


# =============================================================== ⑤ notify_report
def test_notify_report_records_report_even_when_forward_is_off(home, monkeypatch):
    """日报正文与投递状态解耦: 外发关了也得留下「今天巡检过了」的证据。

    report_id = sha256(report_time) ⇒ 同一时刻重跑覆盖而不是堆行(蓝本的日报重跑
    会重复推送, 值班人看到两份互相矛盾的日报时无从判断哪份是真的)。
    """
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    ts = "2026-11-05T02:00:00+00:00"
    out = svc.notify_report("# 巡检日报\n无异常", report_time=ts)
    assert out["ok"] is True
    assert out["report_id"] == store.content_key(ts)
    assert out["forward"] == "degraded"
    assert out["degraded_reason"] == "forward_off"
    assert out["status"] == store.NOTIFY_DEGRADED
    rep = one("SELECT * FROM ops_report WHERE id=?", (out["report_id"],))
    assert rep["send_status"] == store.NOTIFY_DEGRADED
    assert rep["report_markdown"] == "# 巡检日报\n无异常"
    row = notify_row(out["notify_id"])
    assert row["notify_type"] == "report_daily"
    assert row["title"] == "PG 运维巡检日报 2026-11-05"


def test_notify_report_marks_report_forwarded_after_delivery(home, monkeypatch):
    """send_status 只有一个真相来源(_settle/_degrade), 不由调用方各写一次。"""
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    out = svc.notify_report("正文", report_time="2026-11-05T02:00:00+00:00")
    assert svc.flush(5)["ok"] is True
    rep = one("SELECT * FROM ops_report WHERE id=?", (out["report_id"],))
    assert rep["send_status"] == store.NOTIFY_FORWARDED
    assert rec.calls[0]["content"] == "正文"
    # report_daily 是 info 档 ⇒ 分类 SYSTEM(不可退订) + 优先级 P2
    assert rec.calls[0]["category"] == mr.CATEGORY_SYSTEM
    assert rec.calls[0]["priority"] == mr.PRIORITY_P2


def test_notify_report_blank_markdown_still_writes_non_empty(home, monkeypatch):
    """红线③: 关键字段任何路径非空(空日报在观测面上等于「今天没巡检」的假象)。"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    out = svc.notify_report("   ", report_time="2026-11-05T02:00:00+00:00")
    assert out["ok"] is True
    rep = one("SELECT * FROM ops_report WHERE id=?", (out["report_id"],))
    assert rep["report_markdown"] == "none"
    assert notify_row(out["notify_id"])["content"] == "none"


def test_notify_report_persists_risk_summary_json(home, monkeypatch):
    """风险摘要是档位评审(review)的输入, 丢了就没法回溯「当时判的是几档风险」。"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    out = svc.notify_report("# 日报", risk_summary={"high": 1, "medium": 2},
                            report_time="2026-11-05T02:00:00+00:00")
    rep = one("SELECT * FROM ops_report WHERE id=?", (out["report_id"],))
    assert json.loads(rep["risk_summary_json"]) == {"high": 1, "medium": 2}


def test_notify_report_surfaces_record_failure(home, monkeypatch):
    """报告写不进去时必须回 ok=False 且不留下半截通知(先记账后发信的顺序钉子)。"""
    monkeypatch.setattr(store, "record_report",
                        lambda *a, **k: {"ok": False, "ids": [], "error": "boom"})
    out = svc.notify_report("# 日报")
    assert out["ok"] is False
    assert out["error"] == "boom"
    assert out["report_id"] == ""
    assert out["notify_id"] == ""
    assert out["status"] == ""
    assert count("SELECT id FROM ops_report") == 0
    assert count("SELECT notify_id FROM notify_log") == 0


def test_notify_report_honours_custom_notify_type(home, monkeypatch):
    """评审结论复用日报管道但走 autonomy_review 类型 ⇒ 观测面能按类型分开统计。"""
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    out = svc.notify_report("评审结论: 维持 L1", notify_type="autonomy_review")
    assert out["ok"] is True
    assert svc.flush(5)["ok"] is True
    assert notify_row(out["notify_id"])["notify_type"] == "autonomy_review"
    assert rec.calls[0]["category"] == mr.CATEGORY_SYSTEM


# =============================================================== ⑥ 补投与内部读口
def test_pending_notify_exposes_content_but_list_notify_does_not(home, monkeypatch):
    """红线①: 观测面(对外)不摊开告警正文, 补投(内部)必须拿到正文才能重发。"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    out = svc.notify("degraded", "标题", "含慢SQL片段的正文")
    rows = store.pending_notify()["rows"]
    assert len(rows) == 1
    assert rows[0]["notify_id"] == out["notify_id"]
    assert "含慢SQL片段" in rows[0]["content"]
    assert "content" not in store.list_notify()["rows"][0]


def test_pending_notify_rejects_illegal_status_filter(home):
    """fail-closed: 非法过滤不得退化成「查全部」—— 那会把 forwarded 再发一遍。"""
    out = store.pending_notify(statuses=("forwarded",))
    assert out["ok"] is False
    assert out["rows"] == []
    assert out["error"] == "status_invalid: forwarded"
    assert out["status_invalid"] == "/".join(store.NOTIFY_STATUSES)
    assert store.pending_notify(statuses=())["error"] == "status_invalid: empty"
    assert "bogus" in store.pending_notify(statuses=("bogus",))["error"]


def test_pending_notify_orders_oldest_first_and_respects_limit(home, monkeypatch):
    """补投必须 FIFO: 后到的告警插队会让最早那条永远发不出去(饥饿)。"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    for i in range(3):
        svc.notify("degraded", f"t{i}", f"c{i}",
                   created_at=f"2026-11-05T02:0{i}:00+00:00")
    rows = store.pending_notify(limit=2)["rows"]
    assert [r["created_at"] for r in rows] == ["2026-11-05T02:00:00+00:00",
                                               "2026-11-05T02:01:00+00:00"]
    assert store.pending_notify()["count"] == 3


def test_retry_backlog_redelivers_pending_and_degraded_only(home, monkeypatch):
    """at-least-once 补投, 但**已终结行(forwarded/failed)绝不重放**。

    重放 forwarded = 重复告警把值班人注意力耗光; 重放 failed = 对已知坏掉的下游
    无限重试。两者都会让「告警」这个词贬值。
    """
    rec = install_fake(monkeypatch)
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    ids = [svc.notify("degraded", f"t{i}", f"c{i}",
                      created_at=f"2026-11-05T02:0{i}:00+00:00")["notify_id"]
           for i in range(4)]
    store.update_notify_status(ids[2], store.NOTIFY_FORWARDED)
    store.update_notify_status(ids[3], store.NOTIFY_FAILED,
                               degraded_reason="forward_error:boom")
    before = notify_row(ids[2])["forwarded_at"]
    monkeypatch.delenv(svc._ENV_FORWARD, raising=False)   # 配置修好了
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    res = svc.retry_backlog()
    assert (res["ok"], res["scanned"], res["queued"], res["degraded"]) == (True, 2, 2, 0)
    assert svc.flush(5)["ok"] is True
    assert sorted(c["title"] for c in rec.calls) == ["t0", "t1"]
    assert notify_row(ids[2])["forwarded_at"] == before    # 未被触碰
    assert notify_row(ids[3])["status"] == store.NOTIFY_FAILED
    for nid in ids[:2]:
        assert notify_row(nid)["status"] == store.NOTIFY_FORWARDED


def test_retry_backlog_degrades_when_config_still_broken(home, monkeypatch):
    """补投时配置仍缺 ⇒ 原地降级并**刷新原因**(旧原因 forward_off 会误导排障)。"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    nid = svc.notify("degraded", "t", "c")["notify_id"]
    assert notify_row(nid)["degraded_reason"] == "forward_off"
    monkeypatch.delenv(svc._ENV_FORWARD, raising=False)   # 开关开了, 收件人仍没配
    res = svc.retry_backlog()
    assert (res["ok"], res["scanned"], res["queued"], res["degraded"]) == (True, 1, 0, 1)
    assert notify_row(nid)["degraded_reason"] == "admin_id_unset"
    assert notify_row(nid)["status"] == store.NOTIFY_DEGRADED


def test_retry_backlog_respects_limit(home, monkeypatch):
    """limit 是背压阀: 积压 500 条时一次性起 500 个线程会把 backend 打死。"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    for i in range(3):
        svc.notify("degraded", f"t{i}", "c",
                   created_at=f"2026-11-05T02:0{i}:00+00:00")
    res = svc.retry_backlog(limit=2)
    assert res["scanned"] == 2
    assert res["degraded"] == 2
    assert res["queued"] == 0


# =============================================================== ⑦ status() 观测面
def test_status_not_ready_when_admin_unset(home):
    """未配收件人 ⇒ ok=False 且 reason 说人话。默认值不该是「猜一个 uid」。"""
    st = svc.status()
    assert st["ok"] is False
    assert st["admin_id_set"] is False
    assert st["forward_enabled"] is True
    assert st["reason"] == "admin_id_unset"
    assert st["error"] == ""
    # 渠道即便没配收件人也要报出白名单默认值, 否则观测面看不出「配置缺哪一项」
    assert st["channel"] == mr.CHANNEL_INMAIL
    assert st["default_channel"] == svc.DEFAULT_CHANNEL == mr.CHANNEL_INMAIL
    assert st["message_service"] == "ok"


def test_status_ready_when_admin_set(home, monkeypatch):
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    st = svc.status()
    assert st["ok"] is True
    assert st["admin_id_set"] is True
    assert st["reason"] == ""
    assert st["categories"] == {svc.SEV_CRITICAL: mr.CATEGORY_SECURITY,
                                svc.SEV_WARNING: mr.CATEGORY_SECURITY,
                                svc.SEV_INFO: mr.CATEGORY_SYSTEM}
    assert st["max_inflight"] == svc.MAX_INFLIGHT
    assert st["timeout_seconds"] == svc.DEFAULT_TIMEOUT


def test_status_reason_priority_forward_off_beats_admin_unset(home, monkeypatch):
    """reason 走 or 短路: 总开关关了就是关了, 别再报「收件人没配」误导排障。"""
    monkeypatch.setenv(svc._ENV_FORWARD, "off")
    st = svc.status()
    assert st["ok"] is False
    assert st["forward_enabled"] is False
    assert st["reason"] == "forward_off"


def test_status_reports_invalid_channel(home, monkeypatch):
    """非法渠道值必须在观测面上可见(而不是静默回落到 inmail 后没人知道配错了)。"""
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    monkeypatch.setenv(svc._ENV_CHANNEL, "webhook")     # 钉钉时代的渠道名, 已取消
    st = svc.status()
    assert st["ok"] is False
    assert st["channel"] == "none"
    assert st["reason"] == "channel_invalid:webhook"


def test_status_reports_message_service_unavailable(home, monkeypatch):
    """常量层不可达 ⇒ 降级可见, 且三档分类全部退成 none(不硬编码兜底字符串)。"""
    monkeypatch.setenv(svc._ENV_ADMIN_ID, "42")
    monkeypatch.setattr(svc, "_consts", lambda **k: None)
    st = svc.status()
    assert st["ok"] is False
    assert st["message_service"] == "unavailable"
    assert st["channel"] == "none"
    assert st["categories"] == {svc.SEV_CRITICAL: "none",
                                svc.SEV_WARNING: "none", svc.SEV_INFO: "none"}
    assert st["reason"] == "message_service_unavailable"


def test_status_lists_every_registered_notify_type(home):
    """观测面要能回答「这个模块一共会发哪几种通知」, 表外类型不该在这里出现。"""
    assert svc.status()["types"] == sorted(svc.NOTIFY_TYPES)


def test_categories_are_all_mandatory_so_alerts_cannot_be_muted(home):
    """设计约束③的运行时钉子: 三档分类全部落在不可退订集合内。

    若哪天有人把 info 档改成 CATEGORY_CONTENT(可退订营销分类), 第 4 条告警起就会被
    message_service 的防骚扰限流静默吃掉 —— 蓝本「钉钉发出去了但没人看见」原样重演。
    """
    from services.message_service import MANDATORY_CATEGORIES
    for sev in svc.SEVERITIES:
        category, priority = svc._category_priority(mr, sev)
        assert category in MANDATORY_CATEGORIES, sev
        assert priority in {mr.PRIORITY_P0, mr.PRIORITY_P1, mr.PRIORITY_P2}, sev


def test_forbidden_env_is_reported_but_never_reaches_delivery(home, monkeypatch):
    """钉钉/SMTP 凭据被配回来时: 观测面看得见, 投递路径依旧完全不读它。

    这是「取消钉钉」的可执行证明 —— 不是删掉代码就完事, 而是即便环境变量还在,
    它也无法影响任何一次投递决策(投递仍因 admin 未配而降级)。
    """
    monkeypatch.setenv("DING_WEBHOOK", "https://example.invalid/robot")
    monkeypatch.setenv("DING_SECRET", "PLACEHOLDER-VALUE")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.invalid")
    st = svc.status()
    assert set(st["forbidden_env"]) == {"DING_WEBHOOK", "DING_SECRET", "SMTP_HOST"}
    assert st["ok"] is False
    out = svc.notify("circuit_break", "熔断", "连续失败 3 次")
    assert out["forward"] == "degraded"
    assert out["degraded_reason"] == "admin_id_unset"


def test_forbidden_env_empty_on_clean_environment(home):
    assert svc.status()["forbidden_env"] == []


# =============================================================== ⑧ 源码级钉子(取消钉钉)
_SRC = Path(svc.__file__).read_text(encoding="utf-8")


def test_source_reads_only_four_pgops_notify_env_vars():
    """只允许读 4 个 `PGOPS_NOTIFY_*`。

    正则抓的是**标识符**而不是字面量: 生产码写的是 `os.environ.get(_ENV_FORWARD, "")`,
    所以必须顺着变量名去核对常量值。任何新增的 env 读取(比如有人把 DING_WEBHOOK
    加回来)都会让这条挂掉, 而不需要人去 review diff。
    """
    names = set(re.findall(r"os\.environ(?:\.get\(|\[)\s*([A-Za-z_][A-Za-z0-9_]*)", _SRC))
    assert names == {"_ENV_ADMIN_ID", "_ENV_CHANNEL", "_ENV_FORWARD", "_ENV_TIMEOUT"}
    for name in sorted(names):
        assert getattr(svc, name).startswith("PGOPS_NOTIFY_"), name


def test_source_imports_no_outbound_transport():
    """零出网: 不 import 任何传输层模块 ⇒ 结构上不可能再发钉钉/邮件/HTTP 回调。"""
    for mod in ("smtplib", "requests", "httpx", "urllib", "aiohttp",
                "socket", "http.client"):
        assert not re.search(rf"^\s*(?:import|from)\s+{re.escape(mod)}\b", _SRC, re.M), mod


def test_source_never_reads_forbidden_env_prefixes_in_executable_code():
    """禁止项②的反向钉子: 这些前缀只允许出现在**可执行代码里的
    FORBIDDEN_ENV_PREFIXES 那一行**(它在那里是为了上报其存在, 属显式豁免)。

    扫之前先剥掉模块 docstring 与注释行: 说明文字里写「`DING_*` 一个都不读」是
    本模块的设计交代, 不是把凭据接回执行路径 —— 不剥会把文档判成违规, 于是
    真正的钉子只能靠删注释来过, 那比没有钉子更糟。
    """
    body = _SRC.replace(svc.__doc__ or "", "", 1)
    hits = []
    for ln in body.splitlines():
        s = ln.strip()
        if s.startswith("#") or "FORBIDDEN_ENV_PREFIXES" in s:
            continue
        if any(p in s for p in svc.FORBIDDEN_ENV_PREFIXES):
            hits.append(s)
    assert hits == [], hits

