"""PG 运维自治回路 · 管理员通知模块(自建后端通道, 取代蓝本的钉钉/SMTP 外呼)

蓝本《将传统的 Postg...》的告警出口是钉钉机器人 webhook(+ SMTP 邮件兜底), 依赖
`DING_WEBHOOK` / `DING_SECRET` / `SMTP_*` / `RECEIVER_EMAIL` / `NOTIFY_TOKEN` 五个
外部凭据。用户裁定: **取消钉钉, 改自建后端管理员通知模块**。本模块即该裁定的落点,
出口是仓内既有的 `services/message_service.MessageService.send_message`(站内信/弹窗/
推送等六渠道, 落 message_repository), 全链路零外部凭据、零出网。

三条设计约束(每条都对应一个真实失效形态)
------------------------------------------------------------------
① **台账先于投递, 台账即真值**(用户裁定④)。
   `store.record_notify` 成功落盘 notify_log 之后才算"通知已产生", 之后的转发只是
   下游动作: 成功 ⇒ status=forwarded, 失败 ⇒ degraded/failed + degraded_reason。
   反向顺序(先发再记)在进程被杀时会留下"发过但没记录"或"记录了但没发"两种都无法
   事后追责的状态 —— 告警漏发恰恰是最需要追责的场景。

② **投递参数一律查白名单, 缺失即降级, 绝不猜**(硬规则③ fail-closed)。
   - 接收人 `PGOPS_NOTIFY_ADMIN_ID` 未配 ⇒ 不投递。**不给默认值 1**: 运维正文含慢
     SQL 片段与内部指标, 投给"随便某个 id=1 的注册用户"就是红线①(敏感数据出对外
     视图)。宁可没人收到, 不能发错人。
   - 渠道/分类/优先级常量全部取自 `repositories.message_repository`, 本模块不自带
     一份字符串副本 —— 蓝本 BUG#2 正是"两份黑名单改一处忘一处"造成的漂移。
   - 常量取不到(import 失败) ⇒ degraded, 而不是退化成硬编码 "inmail"。

③ **分类只取不可退订项(security/system)**。
   message_service 的防骚扰体系对营销分类限流(每日 3 / 每周 10)且尊重静默时段;
   若把运维告警塞进可退订分类, 第 4 条告警起就会被 `发送被拦截` 静默吃掉 ——
   "钉钉发出去了但没人看见"的蓝本失效形态会在站内信里原样重演。
   MANDATORY_CATEGORIES 强制投递 ⇒ 告警永不被限流/退订吃掉。

线程模型: 为什么是 daemon 线程而不是 ThreadPoolExecutor
------------------------------------------------------------------
executor 的 worker 是非 daemon 线程, 解释器退出时会 join 在跑的任务; 一旦
message_service 卡在某个 IO 上, 整个 backend 就关不掉。通知是"尽力而为的下游动作",
不该拥有否决进程退出的权力 —— 台账已落盘, 丢掉一次转发只降级, 补投由
`retry_backlog()` 兜(它读 status ∈ pending/degraded 的行, 语义 at-least-once)。

被取消的外部依赖(运行时钉子见 status()["forbidden_env"])
------------------------------------------------------------------
`DING_*` / `DINGTALK_*` / `SMTP_*` / `RECEIVER_EMAIL` / `NOTIFY_TOKEN` 本模块一个都
不读。status() 会扫描 os.environ 并**上报**这些键是否存在: 若有人为了"顺手"把它们
配回来, 观测面立刻看得见(且它们依旧不在任何执行路径上)。
"""

import asyncio
import contextlib
import logging
import os
import re
import threading
import time

from services import pgops_store_service as store

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ 环境变量
_ENV_ADMIN_ID = "PGOPS_NOTIFY_ADMIN_ID"
_ENV_CHANNEL = "PGOPS_NOTIFY_CHANNEL"
_ENV_FORWARD = "PGOPS_NOTIFY_FORWARD"        # off/false/0/no ⇒ 只落台账不外发
_ENV_TIMEOUT = "PGOPS_NOTIFY_TIMEOUT_SECONDS"

#: 已取消的外部通知凭据前缀。仅用于 status() 上报, **永不参与投递决策**。
FORBIDDEN_ENV_PREFIXES = ("DING_", "DINGTALK_", "SMTP_", "RECEIVER_EMAIL", "NOTIFY_TOKEN")

DEFAULT_CHANNEL = "inmail"
DEFAULT_TIMEOUT = 10.0
MIN_TIMEOUT = 0.5
MAX_TIMEOUT = 300.0
MAX_INFLIGHT = 16
MAX_TITLE = 200
MAX_CONTENT = 4000
TRUNCATED = "...[truncated]"
MASK = "***"

# ------------------------------------------------------------------ 类型与严重度
SEV_INFO = "info"
SEV_WARNING = "warning"
SEV_CRITICAL = "critical"
SEVERITIES = (SEV_INFO, SEV_WARNING, SEV_CRITICAL)

#: notify_type → (severity, 中文说明)。**全仓唯一的通知类型真值**: 调用方不得自带
#: 严重度映射(理由同 FORBIDDEN_ENV_PREFIXES 的单一真值原则)。表外类型不丢弃
#: (丢通知 = 红线② 最坏形态), 但记一条 unknown 台账让拼写错误可见。
NOTIFY_TYPES = {
    "alert_pending": (SEV_WARNING, "L1 动作待人工审批"),
    "alert_auto": (SEV_INFO, "L2 维护窗内自动执行完成"),
    "execute_failed": (SEV_CRITICAL, "动作执行失败"),
    "circuit_break": (SEV_CRITICAL, "连续失败触发熔断"),
    "emergency_lock": (SEV_CRITICAL, "急停闸状态变更"),
    "degraded": (SEV_WARNING, "链路降级(PG/OPA/嵌入等)"),
    "report_daily": (SEV_INFO, "巡检日报"),
    "autonomy_review": (SEV_INFO, "自治档位评审结论"),
}
DEFAULT_SEVERITY = SEV_WARNING

# ------------------------------------------------------------------ 脱敏(硬规则强制项①)
_SECRET_KEYS = ("api_key", "apikey", "app_secret", "secret", "password", "passwd",
                "pwd", "token", "private_key", "access_key", "accesskey", "dsn")
_RE_DSN_CRED = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^/\s@]*)@")
_RE_SECRET_KV = re.compile(r"(?i)\b(" + "|".join(_SECRET_KEYS) + r")\b(\s*[:=]\s*)(\S+)")
_RE_ADDR_KV = re.compile(r"(?i)\b(address|addr|shipping_address|收货地址|联系地址|地址)"
                         r"\b(\s*[:=]\s*)([^,;\n\r]{1,120})")
_RE_IDCARD = re.compile(r"(?<!\d)(\d{6})(\d{8})(\d{3}[0-9Xx])(?!\d)")
_RE_PHONE = re.compile(r"(?<!\d)(1[3-9]\d)(\d{4})(\d{4})(?!\d)")
_RE_EMAIL = re.compile(r"\b([A-Za-z0-9._%+\-]{1,2})[A-Za-z0-9._%+\-]*@"
                       r"([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")

_inflight: set[threading.Thread] = set()
_lock = threading.Lock()


def mask_text(text: object) -> str:
    """掩码手机号/身份证/邮箱/地址/密钥与连接串凭据。

    顺序有意义: 先吃 `scheme://user:pass@`(否则 KV 规则会把整串当值掩掉, 裸 DSN 里的
    口令反而漏网), 再吃 `key=value`, 身份证在手机号之前(18 位串里的 11 位子串会被
    手机号规则误伤, 故用前后 `(?<!\\d)/(?!\\d)` 断言 + 先长后短双重保险)。
    只做**收敛**不做还原: 任何一条规则漏判的后果是"多留了一点原文", 而错误顺序的
    后果是"看起来掩了其实没掩" —— 后者才是不可接受的。
    """
    raw = "" if text is None else str(text)
    if not raw:
        return ""
    out = _RE_DSN_CRED.sub(lambda m: f"{m.group(1)}{MASK}:{MASK}@", raw)
    out = _RE_SECRET_KV.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", out)
    out = _RE_ADDR_KV.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", out)
    out = _RE_IDCARD.sub(lambda m: f"{m.group(1)}********{m.group(3)[-1]}", out)
    out = _RE_PHONE.sub(lambda m: f"{m.group(1)}****{m.group(3)}", out)
    return _RE_EMAIL.sub(lambda m: f"{m.group(1)}{MASK}@{m.group(2)}", out)


def _clip(text: str, limit: int) -> str:
    """**先掩码后截断**: 反过来会把一条密钥切成半截留在正文里(半截也是泄露)。"""
    return text if len(text) <= limit else text[:limit] + TRUNCATED


# ------------------------------------------------------------------ 路由(单一真值)
def route(notify_type: str) -> dict:
    """类型 → 严重度/中文说明/是否已登记。表外类型 known=False 但**照样投递**。"""
    nt = str(notify_type or "").strip()
    hit = NOTIFY_TYPES.get(nt)
    if hit is None:
        return {"notify_type": nt, "severity": DEFAULT_SEVERITY,
                "label": "未登记类型", "known": False}
    return {"notify_type": nt, "severity": hit[0], "label": hit[1], "known": True}


def _severity(text: str, default: str) -> str:
    """显式 severity 覆盖表内默认值; 非法值记 unknown 台账后回落默认(不抛, 不静默)。"""
    sev = str(text or "").strip().lower()
    if not sev:
        return default
    if sev not in SEVERITIES:
        store.ledger(store.EVENT_NOTIFY, verdict="unknown", scope="notify_severity_invalid",
                     detail=mask_text(sev)[:60])
        return default
    return sev


def _category_priority(mr, severity: str) -> tuple[str, str]:
    """严重度 → (分类, 优先级)。分类只在 **不可退订** 的两个里取(见模块 docstring ③)。"""
    if severity == SEV_CRITICAL:
        return mr.CATEGORY_SECURITY, mr.PRIORITY_P0
    if severity == SEV_WARNING:
        return mr.CATEGORY_SECURITY, mr.PRIORITY_P1
    return mr.CATEGORY_SYSTEM, mr.PRIORITY_P2


# ------------------------------------------------------------------ 投递参数解析
def forward_enabled() -> tuple[bool, str]:
    """全局外发开关。默认开; 只有显式写 off/false/0/no 才关(演练/离线环境用)。"""
    raw = str(os.environ.get(_ENV_FORWARD, "") or "").strip().lower()
    if raw in ("off", "false", "0", "no"):
        return False, "forward_off"
    return True, ""


def _admin_id() -> tuple[int, str]:
    """管理员接收人 uid。<=0 或未配 ⇒ (0, reason) ⇒ 不投递(理由见模块 docstring ②)。"""
    raw = str(os.environ.get(_ENV_ADMIN_ID, "") or "").strip()
    if not raw:
        return 0, "admin_id_unset"
    try:
        uid = int(raw)
    except ValueError:
        return 0, "admin_id_invalid"
    if uid <= 0:
        return 0, "admin_id_invalid"
    return uid, ""


def _consts(*, ledger_on_fail: bool = True):
    """message 侧常量(渠道/分类/优先级)的唯一来源。

    不在模块顶层 import: 该链路会拉起 core.auth 等重依赖, 一旦它坏了, 整个 pgops
    通知模块连 import 都过不去 —— "通知发不出去"必须是可降级事件, 不能是致命的
    导入期故障。取不到 ⇒ None ⇒ 降级(不退化成硬编码字符串)。
    """
    try:
        from repositories import message_repository as mr
    except Exception as e:
        if ledger_on_fail:
            store.ledger(store.EVENT_NOTIFY, verdict="unknown", scope="message_import",
                         detail=f"{e.__class__.__name__}"[:120])
        return None
    return mr


def _channel(mr) -> tuple[str, str]:
    """渠道白名单校验。非法值 ⇒ ("", reason), 由调用方降级(硬规则③)。"""
    raw = str(os.environ.get(_ENV_CHANNEL, "") or "").strip() or DEFAULT_CHANNEL
    allowed = {mr.CHANNEL_INMAIL, mr.CHANNEL_SMS, mr.CHANNEL_EMAIL,
               mr.CHANNEL_MINIAPP, mr.CHANNEL_POPUP, mr.CHANNEL_PUSH}
    if raw not in allowed:
        return "", f"channel_invalid:{mask_text(raw)[:40]}"
    return raw, ""


def _timeout_seconds() -> float:
    """单次转发超时。夹在 [0.5, 300]; 非法值记台账后回落默认(不静默)。"""
    raw = str(os.environ.get(_ENV_TIMEOUT, "") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        val = float(raw)
    except ValueError:
        store.ledger(store.EVENT_NOTIFY, verdict="unknown", scope="notify_timeout_invalid",
                     detail=mask_text(raw)[:60])
        return DEFAULT_TIMEOUT
    if not MIN_TIMEOUT <= val <= MAX_TIMEOUT:
        store.ledger(store.EVENT_NOTIFY, verdict="unknown", scope="notify_timeout_out_of_range",
                     detail=f"{val}")
        return DEFAULT_TIMEOUT
    return val


# ------------------------------------------------------------------ 转发执行
async def _send(job: dict) -> object:
    """真正的投递动作(在 daemon 线程的新事件循环里跑)。"""
    from services.message_service import MessageService
    svc = MessageService()
    return await asyncio.wait_for(
        svc.send_message(job["uid"], job["channel"], job["title"], job["content"],
                         category=job["category"], priority=job["priority"]),
        timeout=job["timeout"])


def _settle(job: dict, status: str, reason: str) -> None:
    """把转发终态回写 notify_log(+ ops_report.send_status), 并留一条台账。

    报告状态回写只发生在 _settle / _degrade 两处 ⇒ "日报到底发出去了没有"
    永远只有一个真相来源, 不会出现调用方与线程各写一次的竞态。
    """
    nid = job["notify_id"]
    store.update_notify_status(nid, status, degraded_reason=reason)
    rid = str(job.get("report_id", "") or "")
    if rid:
        store.mark_report_sent(rid, status)
    verdict = "correct" if status == store.NOTIFY_FORWARDED else "unknown"
    store.ledger(store.EVENT_NOTIFY, verdict=verdict, scope="notify_forward", ref_id=nid,
                 detail=mask_text(f"status={status} target={job.get('target', '')} "
                                  f"reason={reason}")[:300])


def _forward_worker(job: dict) -> None:
    """线程体: 唯一职责是把结果回写成状态, 任何异常都不得外泄到调用方。

    超时单独判 degraded(可补投), 其余异常判 failed(需人工看) —— 两者在观测面上
    分开统计, 否则"网络卡了一下"和"代码炸了"会混成同一个数字。
    """
    nid = job["notify_id"]
    try:
        asyncio.run(_send(job))
    except TimeoutError:
        _settle(job, store.NOTIFY_DEGRADED, "forward_timeout")
        return
    except Exception as e:
        detail = mask_text(f"{e.__class__.__name__}: {e}")[:200]
        logger.warning("pgops 通知转发失败 notify_id=%s err=%s", nid, detail)
        _settle(job, store.NOTIFY_FAILED, f"forward_error:{detail}")
        return
    _settle(job, store.NOTIFY_FORWARDED, "")


def _spawn(job: dict) -> bool:
    """起一条 daemon 线程做转发。在飞数量超上限 ⇒ False(调用方降级 queue_full)。"""
    def _body() -> None:
        try:
            _forward_worker(job)
        finally:
            with _lock:
                _inflight.discard(worker)

    worker = threading.Thread(target=_body, name="pgops-notify", daemon=True)
    with _lock:
        if len(_inflight) >= MAX_INFLIGHT:
            return False
        _inflight.add(worker)
    try:
        worker.start()
    except RuntimeError as e:
        with _lock:
            _inflight.discard(worker)
        store.ledger(store.EVENT_NOTIFY, verdict="unknown", scope="notify_spawn",
                     detail=mask_text(str(e))[:200])
        return False
    return True


def _degrade(nid: str, reason: str, report_id: str = "") -> tuple[str, str]:
    """统一降级出口: 回写 degraded + 原因, 顺带回写报告状态。

    状态必须写成 degraded 而不是留在 pending —— pending 在观测面上的含义是"还在
    飞", 拿它表示"根本没打算发"会让积压量变成假数(红线②: 降级必须看得见)。
    """
    why = mask_text(reason or "forward_unresolved")[:300]
    store.update_notify_status(nid, store.NOTIFY_DEGRADED, degraded_reason=why)
    if report_id:
        store.mark_report_sent(report_id, store.NOTIFY_DEGRADED)
    return "degraded", why


def _dispatch(nid: str, notify_type: str, title: str, content: str, *,
              severity: str = "", report_id: str = "") -> tuple[str, str]:
    """解析投递参数并起线程。返回 ("queued", "") 或 ("degraded", reason)。

    notify() 与 retry_backlog() 共用本函数 ⇒ 两条路径的降级语义完全一致, 不会出现
    "一条记得写 degraded, 另一条忘了"的漂移(蓝本钉钉链路正是发送与重试各写一套)。
    检查顺序即优先级: 外发开关 → 接收人 → 常量可达性 → 渠道白名单。
    """
    ok, reason = forward_enabled()
    if not ok:
        return _degrade(nid, reason, report_id)
    uid, reason = _admin_id()
    if uid <= 0:
        return _degrade(nid, reason, report_id)
    mr = _consts()
    if mr is None:
        return _degrade(nid, "message_service_unavailable", report_id)
    chan, reason = _channel(mr)
    if not chan:
        return _degrade(nid, reason, report_id)
    category, priority = _category_priority(mr, severity or route(notify_type)["severity"])
    job = {"notify_id": nid, "uid": uid, "channel": chan, "category": category,
           "priority": priority, "title": title, "content": content,
           "target": f"admin:{uid}", "report_id": report_id,
           "timeout": _timeout_seconds()}
    if not _spawn(job):
        return _degrade(nid, "queue_full", report_id)
    return "queued", ""


# ------------------------------------------------------------------ 对外 API
def notify(notify_type: str, title: str, content: str, *, runbook_id: str = "",
           severity: str = "", report_id: str = "", created_at: str = "") -> dict:
    """发一条管理员通知: **先落台账(不可丢), 再异步转发(失败只降级)**。

    返回 dict 永不抛异常; ok=False 只有两种成因: notify_type 为空、台账写不进去
    (后者意味着 sqlite 也坏了 —— 此时"通知"这件事本身不可信, 必须让调用方知道,
    而不是回一个看起来成功的空壳)。
    """
    info = route(notify_type)
    nt = info["notify_type"]
    sev = _severity(severity, info["severity"])
    base = {"ok": False, "notify_id": "", "status": "", "severity": sev,
            "known_type": info["known"], "label": info["label"],
            "forward": "skipped", "degraded_reason": "", "error": ""}
    if not nt:
        store.ledger(store.EVENT_NOTIFY, verdict="incorrect", scope="notify_type_empty",
                     detail="notify_type_required")
        return {**base, "error": "notify_type_required"}
    if not info["known"]:
        store.ledger(store.EVENT_NOTIFY, verdict="unknown", scope="notify_type_unknown",
                     detail=mask_text(nt)[:120])
    safe_title = _clip(mask_text(title), MAX_TITLE) or "none"
    safe_body = _clip(mask_text(content), MAX_CONTENT) or "none"
    uid, _ = _admin_id()
    # target 落"逻辑收件人 + 实际 uid": 审计要能回答"这条到底发给了谁", 而 uid 变更
    # 会改变 notify_id(收件人不同即不同通知), 这是刻意的而非副作用。
    out = store.record_notify(nt, safe_title, safe_body, channel="admin",
                              target=f"admin:{uid}" if uid else "admin",
                              runbook_id=runbook_id, created_at=created_at)
    if not out.get("ok"):
        return {**base, "error": str(out.get("error", "")) or "record_notify_failed"}
    nid = str(next(iter(out.get("ids") or []), ""))
    state, reason = _dispatch(nid, nt, safe_title, safe_body, severity=sev,
                              report_id=str(report_id or ""))
    return {**base, "ok": True, "notify_id": nid,
            "status": store.NOTIFY_PENDING if state == "queued" else store.NOTIFY_DEGRADED,
            "forward": state, "degraded_reason": reason}


def notify_report(report_markdown: str, *, risk_summary: dict | None = None,
                  report_time: str = "", notify_type: str = "report_daily") -> dict:
    """日报: 落 ops_report(真值) → 投管理员 → 终态回写 ops_report.send_status。

    严重度固定走类型表(report_daily=info/P2): 日报是**汇总**, 真正的紧急事件由
    planner/executor 单独发 circuit_break / execute_failed(P0) —— 把日报整体提到 P0
    等于天天狼来了, 值班人会学会忽略所有通知。
    """
    ts = report_time or store.utcnow()
    rep = store.record_report(report_markdown, risk_summary=risk_summary, report_time=ts)
    if not rep.get("ok"):
        return {"ok": False, "report_id": "", "notify_id": "", "status": "",
                "error": str(rep.get("error", "")) or "record_report_failed"}
    rid = str(next(iter(rep.get("ids") or []), ""))
    md = str(report_markdown or "").strip() or "none"
    out = notify(notify_type, f"PG 运维巡检日报 {ts[:10]}", md,
                 report_id=rid, created_at=ts)
    return {"ok": bool(out.get("ok")), "report_id": rid,
            "notify_id": str(out.get("notify_id", "")),
            "status": str(out.get("status", "")),
            "forward": str(out.get("forward", "")),
            "degraded_reason": str(out.get("degraded_reason", "")),
            "error": str(out.get("error", ""))}


def retry_backlog(*, limit: int = 20) -> dict:
    """补投 status ∈ (pending, degraded) 的台账行。

    两个真实场景: ① 进程在 record_notify 之后、转发线程收尾之前被杀 ⇒ 行永远停在
    pending; ② admin_id/渠道配错 ⇒ 攒了一批 degraded, 修好配置后重投而不必重放告警。
    语义是 **at-least-once**: 若上次其实已送达只是状态没写回, 补投会重复一次 ——
    对运维告警, 重复一条远比漏掉一条便宜。failed 不在此列(那是需要人看的异常)。
    """
    res = store.pending_notify(limit=limit)
    if not res.get("ok"):
        return {"ok": False, "queued": 0, "degraded": 0, "scanned": 0,
                "error": str(res.get("error", ""))}
    queued = degraded = 0
    for row in res.get("rows", []):
        nid = str(row.get("notify_id", ""))
        if not nid:
            continue
        state, _ = _dispatch(nid, str(row.get("notify_type", "")),
                             str(row.get("title", "")), str(row.get("content", "")))
        if state == "queued":
            queued += 1
        else:
            degraded += 1
    return {"ok": True, "queued": queued, "degraded": degraded,
            "scanned": len(res.get("rows", [])), "error": ""}


def flush(timeout: float = DEFAULT_TIMEOUT) -> dict:
    """阻塞等待在飞转发收尾。测试与优雅停机用; 超时不杀线程(daemon 自生自灭)。"""
    deadline = time.monotonic() + max(MIN_TIMEOUT, float(timeout or DEFAULT_TIMEOUT))
    with _lock:
        threads = list(_inflight)
    for worker in threads:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        with contextlib.suppress(RuntimeError):
            worker.join(left)
    with _lock:
        remain = len(_inflight)
    return {"ok": remain == 0, "waited": len(threads), "inflight": remain,
            "timeout": remain > 0}


def status() -> dict:
    """观测面: 通知链路自身健康度 + 已取消凭据的运行时钉子。

    ok=True 的含义是"现在发得出去"(开关开 + 收件人已配 + 渠道合法 + 常量可达),
    **不是**"历史上都发成功了" —— 后者看 store.notify_stats() 的 by_status。
    """
    enabled, off_reason = forward_enabled()
    uid, uid_reason = _admin_id()
    mr = _consts(ledger_on_fail=False)
    chan, chan_reason = ("", "message_service_unavailable")
    if mr is not None:
        chan, chan_reason = _channel(mr)
    cats = {SEV_CRITICAL: "none", SEV_WARNING: "none", SEV_INFO: "none"}
    if mr is not None:
        for sev in SEVERITIES:
            cats[sev] = _category_priority(mr, sev)[0]
    forbidden = sorted({k for k in os.environ
                        for p in FORBIDDEN_ENV_PREFIXES if k.upper().startswith(p)})
    with _lock:
        inflight = len(_inflight)
    ready = bool(enabled and uid > 0 and chan)
    return {
        "ok": ready,
        "forward_enabled": enabled,
        "admin_id_set": uid > 0,
        "channel": chan or "none",
        "default_channel": DEFAULT_CHANNEL,
        "message_service": "ok" if mr is not None else "unavailable",
        "categories": cats,
        "inflight": inflight,
        "max_inflight": MAX_INFLIGHT,
        "timeout_seconds": _timeout_seconds(),
        "forbidden_env": forbidden,
        "types": sorted(NOTIFY_TYPES),
        "reason": "" if ready else (off_reason or uid_reason or chan_reason),
        "error": "",
    }
