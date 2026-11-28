# -*- coding: utf-8 -*-
"""第 63 章表 63-1: 七动词 MCP 工具层。

七个动词: hive_plan / hive_submit / hive_status / hive_evidence / hive_verdict /
hive_amend / hive_escalate。

四条纪律:
1. 统一外形 {ok, error, message, field, data}: 调用方永远拿得到可判定的结论,
   异常不穿透到 MCP 传输层(传输层只管协议, 不管业务);
2. 平台重算: 验收结论由平台按 rubric + 证据现算, 客户端自报的 verdict 只作对照
   记录(client_verdict / verdict_mismatch), 不参与判定;
3. 人类保留点: submit / amend 必须有 human_confirmed=true, 否则 PermissionError,
   危险动作缺审批一律 E_DANGER_UNAPPROVED(守卫先于落库);
4. 不泄露内部: 契约不属于本租户与契约不存在返回同一个 E_NOT_FOUND, 未预期异常
   只回 E_INTERNAL + 契约编号, 堆栈进日志。

本模块只依赖注入的 redis / repo / store / callback, 不建连接池、不读环境变量。
"""
from __future__ import annotations

import functools
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from hive import acceptance, blackboard, drafting, evidence_check
from hive.artifacts import ArtifactError
from hive.errors import ContractError, ErrorCode
from hive.guard import contract_guard
from hive.tenants import TenantRegistry, read_tokens, take_qps_slot
from hive.validator import ROUNDS_MIN, sign, validate

logger = logging.getLogger("hive.mcp_tools")

ENTRY_TRAE = "trae-cn"
ENTRY_SITE = "site-backend"

# amend 白名单: 目标/交付物/验收规则不可改(改了就是另一个契约, 应重新走 plan)
AMEND_ALLOWED: frozenset[str] = frozenset({"constraints", "deadline", "max_rounds", "budget"})
BUDGET_KEYS = ("token", "calls", "minutes")

# ErrorCode 之外的两个传输级结论(内部错误/未找到不属于契约语义)
CODE_NOT_FOUND = "E_NOT_FOUND"
CODE_INTERNAL = "E_INTERNAL"
CODE_UNKNOWN_TOOL = "E_UNKNOWN_TOOL"

# 证据包就绪的任务状态
EVIDENCE_READY = frozenset({"reviewing", "done"})

_VERDICT_TO_STEPS: dict[str, tuple[str, ...]] = {
    "pass": ("reviewing", "done"),
    "fail": ("failed",),
    "conditional": ("reviewing",),
}
_VERDICT_TO_CONTRACT: dict[str, str] = {
    "pass": "done",
    "fail": "failed",
    "conditional": "running",
}


class NotFound(Exception):
    """契约不存在或不属于本租户(两者同一结论, 不泄露存在性)。"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Context:
    """一次工具调用的外部依赖集合(测试可整体替换为假实现)。"""

    registry: TenantRegistry
    repo: Any
    redis: Any = None
    store: Any = None
    callback: Callable[[dict], None] | None = None
    secret: str | None = None
    pack_loader: Callable[[str], dict | None] | None = None
    drafter: Callable[[str], dict | str] | None = None
    clock: Callable[[], datetime] = _utcnow
    packs: dict[str, dict] = field(default_factory=dict)
    default_tenant: str = "zxjiu"
    allowed_producers: tuple[str, ...] = ("hive-executor",)


# ---------------------------------------------------------------- 统一外形
def _ok(data: Mapping[str, Any]) -> dict[str, Any]:
    return {"ok": True, "error": "", "message": "", "field": None, "data": dict(data)}


def _fail(code: str, message: str, field: str | None = None) -> dict[str, Any]:
    return {"ok": False, "error": str(code), "message": str(message), "field": field, "data": {}}


def _wrap(name: str):
    """异常 → 统一外形。映射顺序不可乱: ArtifactError 是 ValueError 的子类。"""

    def decorator(func: Callable[[Context, dict], dict]):
        @functools.wraps(func)
        def inner(ctx: Context, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
            try:
                return _ok(func(ctx, dict(params or {})))
            except ContractError as exc:
                return _fail(exc.code.value, exc.message, exc.field)
            except PermissionError as exc:
                return _fail(ErrorCode.E_DANGER_UNAPPROVED.value, str(exc) or "需人类确认", "human_confirmed")
            except ArtifactError as exc:
                return _fail(ErrorCode.E_MISSING_ARTIFACT.value, str(exc) or "产物无法解析", "evidence")
            except NotFound as exc:
                return _fail(CODE_NOT_FOUND, str(exc), "contract_id")
            except (KeyError, TypeError, ValueError):
                return _fail(ErrorCode.E_STRUCTURE.value, "输入结构不合法", None)
            except Exception:  # noqa: BLE001 - 兜底, 堆栈只进日志
                logger.exception("hive tool %s 未预期失败", name)
                return _fail(CODE_INTERNAL, "内部错误, 请联系管理员并提供 contract_id", None)

        return inner

    return decorator


# ---------------------------------------------------------------- 小工具
def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        ref = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return ref.isoformat()
    return str(value)


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _task_id(contract_id: str) -> str:
    """task_id 与 contract_id 一一对应: c-YYYYMMDD-NNNN -> t-YYYYMMDD-NNNN。"""
    cid = str(contract_id or "")
    return f"t-{cid[2:]}" if cid.startswith("c-") else f"t-{cid}"


def _tenant_entry(ctx: Context, params: Mapping[str, Any], draft: Mapping[str, Any] | None = None) -> tuple[str, str]:
    tenant = str(params.get("tenant") or (draft or {}).get("tenant") or ctx.default_tenant)
    entry = str(params.get("entry") or (draft or {}).get("entry") or ENTRY_TRAE)
    ctx.registry.quota(tenant, entry)  # 未注册直接 E_UNKNOWN_TENANT
    return tenant, entry


def _owned(ctx: Context, contract_id: Any, tenant: str = "") -> dict[str, Any]:
    cid = str(contract_id or "").strip()
    if not cid:
        raise ContractError(ErrorCode.E_STRUCTURE, "contract_id 必填", field="contract_id")
    row = ctx.repo.fetch_contract(cid)
    if row is None or (tenant and str(row.get("tenant")) != tenant):
        raise NotFound("契约不存在或不属于本租户")
    return row


def _budget_of(row: Mapping[str, Any]) -> dict[str, int]:
    return {
        "token": _as_int(row.get("budget_token")),
        "calls": _as_int(row.get("budget_calls")),
        "minutes": _as_int(row.get("budget_minutes")),
    }


def _contract_view(ctx: Context, row: Mapping[str, Any]) -> dict[str, Any]:
    """DB 行 → 契约视图。补齐 DB 不存的三个键(证据核验强制要求)。"""
    return {
        "contract_id": str(row.get("contract_id") or ""),
        "tenant": str(row.get("tenant") or ""),
        "entry": str(row.get("entry") or ENTRY_TRAE),
        "goal": str(row.get("goal") or ""),
        "deliverables": list(row.get("deliverables") or []),
        "rubric": [x for x in (row.get("rubric") or []) if isinstance(x, dict)],
        "constraints": list(row.get("constraints") or []),
        "budget": _budget_of(row),
        "deadline": _iso(row.get("deadline")),
        "max_rounds": _as_int(row.get("max_rounds"), 2),
        "approvals": list(row.get("approvals") or []),
        "signature": str(row.get("signature") or ""),
        "signed_at": _iso(row.get("signed_at")),
        "schema_version": str(row.get("schema_version") or "1.0"),
        # 证据核验要的三项: DB 无对应列, 由平台侧补齐
        "allowed_producers": list(ctx.allowed_producers),
        "started_at": _iso(row.get("created_at") or row.get("signed_at")) or ctx.clock().isoformat(),
        "finished_at": ctx.clock().isoformat(),
    }


def _load_pack(ctx: Context, contract_id: str) -> dict[str, Any]:
    """证据包三来源: 内存缓存 → 注入 loader → 对象存储 file:evidence/<cid>.json。"""
    cached = ctx.packs.get(contract_id)
    if isinstance(cached, dict):
        return cached
    if ctx.pack_loader is not None:
        loaded = ctx.pack_loader(contract_id)
        if isinstance(loaded, dict):
            return loaded
    if ctx.store is None:
        raise ContractError(ErrorCode.E_EVIDENCE_GAP, "未配置对象存储, 无法读取证据包", field="evidence")
    ref = f"file:evidence/{contract_id}.json"
    try:
        raw = ctx.store.read(ref)
    except (ArtifactError, FileNotFoundError, OSError):
        raise ContractError(ErrorCode.E_EVIDENCE_GAP, "证据包尚未就绪", field="evidence") from None
    try:
        pack = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ContractError(ErrorCode.E_EVIDENCE_GAP, "证据包格式不合法", field="evidence") from None
    if not isinstance(pack, dict):
        raise ContractError(ErrorCode.E_EVIDENCE_GAP, "证据包必须是 JSON 对象", field="evidence")
    return pack


def _safe_status(
    ctx: Context,
    task_id: str,
    status: blackboard.TaskStatus | str,
    *,
    tenant: str,
    entry: str,
    reason: str = "",
) -> bool:
    """状态推进失败(非法边/无 Redis)不算硬错, 交由 task_trace 兜底。"""
    if ctx.redis is None:
        return False
    try:
        changed = blackboard.set_status(ctx.redis, task_id, status, tenant=tenant, entry=entry, reason=reason)
    except ContractError:
        return False
    return bool(changed.get("changed"))


def _contract_hash(view: Mapping[str, Any]) -> str:
    """变更审计指纹: 只取语义字段, 与时间戳无关。"""
    payload = {
        "deliverables": view.get("deliverables") or [],
        "rubric": view.get("rubric") or [],
        "constraints": view.get("constraints") or [],
        "budget": view.get("budget") or {},
        "deadline": view.get("deadline") or "",
        "max_rounds": view.get("max_rounds") or 0,
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 1. hive_plan
@_wrap("hive_plan")
def hive_plan(ctx: Context, params: dict) -> dict:
    """意图预演: 草案归一化 + 澄清判定 + 确认卡 + 预算/配额预估(只读)。"""
    intent = str(params.get("intent") or "").strip()
    if not intent:
        raise ContractError(ErrorCode.E_STRUCTURE, "intent 必填", field="intent")
    tenant, entry = _tenant_entry(ctx, params)
    rule = ctx.registry.rule(tenant, entry)

    draft: dict = {"goal": intent}
    if ctx.drafter is not None:
        produced = ctx.drafter(intent)
        if isinstance(produced, str):
            draft = drafting.parse_draft_json(produced)
        elif isinstance(produced, dict) and produced:
            draft = dict(produced)
        draft.setdefault("goal", intent)

    normalized = drafting.normalize_draft(draft)
    decision = drafting.decide(normalized, round_no=_as_int(params.get("round_no")))
    body = dict(decision.draft or normalized)

    return {
        "tenant": tenant,
        "entry": entry,
        "action": decision.action.value,
        "reason": decision.reason,
        "draft": normalized,
        "clarifications": [item.to_dict() for item in decision.clarifications],
        "card": "" if decision.action is drafting.Action.ASK else drafting.confirm_card(body),
        "parts": len(drafting.split_plan(body)),
        "budget": normalized["budget"],
        "quota": _quota(ctx, tenant, entry, rule),
        "next": "把 card 交人类确认; 确认后调用 hive_submit(contract=草案, human_confirmed=true)",
    }


def _quota(ctx: Context, tenant: str, entry: str, rule: Mapping[str, Any]) -> dict[str, Any]:
    limit = _as_int(rule.get("daily_tokens"))
    if ctx.redis is None:
        return {"used": None, "limit": limit, "remaining": None, "note": "未接 Redis, 用量未知"}
    used = read_tokens(ctx.redis, tenant, entry, now=ctx.clock())
    return {"used": used, "limit": limit, "remaining": max(0, limit - used)}


# ---------------------------------------------------------------- 2. hive_submit
@_wrap("hive_submit")
def hive_submit(ctx: Context, params: dict) -> dict:
    """提交已确认契约: 限流 → 配额预检 → 铸号 → 补签 → 守卫 → 落库 → 建任务。"""
    if params.get("human_confirmed") is not True:
        raise PermissionError("契约需在对话窗口经人类确认后才可提交")
    draft = params.get("contract") or params.get("contract_json")
    if not isinstance(draft, dict):
        raise ContractError(ErrorCode.E_STRUCTURE, "contract 必须是 JSON 对象", field="contract")
    tenant, entry = _tenant_entry(ctx, params, draft)
    rule = ctx.registry.rule(tenant, entry)
    ref = ctx.clock()

    if ctx.redis is None:
        raise ContractError(ErrorCode.E_RATE_LIMIT, "入口未接 Redis, 无法限流, 拒绝受理", field="redis")

    take_qps_slot(ctx.redis, tenant, entry, now=ref)
    quota = ctx.registry.quota(tenant, entry)
    used = read_tokens(ctx.redis, tenant, entry, now=ref)
    estimate = _as_int((draft.get("budget") or {}).get("token")) if isinstance(draft.get("budget"), dict) else 0
    if estimate and used + estimate > quota.daily_tokens:
        raise ContractError(
            ErrorCode.E_QUOTA_EXCEED,
            f"当日已用 {used} Token, 本次预估 {estimate}, 超出配额 {quota.daily_tokens}",
            field="budget",
        )

    cid = str(ctx.repo.alloc_contract_id(day=ref.date()))
    seq = _as_int(cid.rsplit("-", 1)[-1])
    raw = drafting.finalize(draft, rule, seq=seq, now=ref, entry=entry, secret=ctx.secret)

    guard = contract_guard(raw)
    if not guard.get("ok"):
        raise ContractError(
            ErrorCode.E_DANGER_UNAPPROVED,
            f"危险动作未获审批: {', '.join(guard.get('missing') or [])}",
            field="approvals",
        )

    idem = str(params.get("idempotency_key") or "").strip()
    if idem and not ctx.repo.claim_idempotency(tenant, idem):
        raise ContractError(ErrorCode.E_IDEMPOTENT_REPLAY, "重复提交: 该幂等键已处理", field="idempotency")

    ctx.repo.insert_contract(raw)
    task_id = _task_id(raw["contract_id"])
    ctx.repo.insert_task(task_id, raw["contract_id"], tenant=tenant, entry=entry)
    _safe_status(ctx, task_id, blackboard.TaskStatus.RUNNING, tenant=tenant, entry=entry, reason="contract accepted")
    ctx.repo.set_contract_status(raw["contract_id"], "running")

    return {
        "contract_id": raw["contract_id"],
        "task_id": task_id,
        "tenant": tenant,
        "entry": entry,
        "deadline": raw["deadline"],
        "budget": raw["budget"],
        "max_rounds": raw["max_rounds"],
        "approvals": raw["approvals"],
        "signature": raw["signature"],
        "guard": guard,
        "contract": raw,
    }


# ---------------------------------------------------------------- 3. hive_status
@_wrap("hive_status")
def hive_status(ctx: Context, params: dict) -> dict:
    """查询状态 / 用量 / 闸门 / 是否需人类动作。"""
    tenant, _ = _tenant_entry(ctx, params)
    row = _owned(ctx, params.get("contract_id"), tenant)
    cid = str(row["contract_id"])
    task_id = str(params.get("task_id") or _task_id(cid))
    task = ctx.repo.fetch_task(task_id) or {}
    status = str(task.get("status") or "queued")

    ledger = blackboard.ledger_read(ctx.redis, task_id) if ctx.redis is not None else blackboard.Ledger()
    gate = blackboard.absolute_gate(ledger.token, ledger.calls)
    budget = _budget_of(row)
    deadline = _parse_dt(row.get("deadline"))

    needs_human: list[str] = []
    if gate is blackboard.GateAction.FUSE:
        needs_human.append("已达熔断上限, 需人工裁决是否继续")
    if status not in {"done", "failed", "aborted"} and deadline and ctx.clock() > deadline:
        needs_human.append("已超过截止时间, 需人工裁决")
    missing = contract_guard(_contract_view(ctx, row)).get("missing") or []
    if missing:
        needs_human.append(f"危险动作待审批: {', '.join(missing)}")

    record = ctx.repo.fetch_acceptance(cid)
    return {
        "contract_id": cid,
        "task_id": task_id,
        "contract_status": str(row.get("status") or ""),
        "task_status": status,
        "budget": {
            **budget,
            "token_used": ledger.token,
            "calls_used": ledger.calls,
            "ms": ledger.ms,
        },
        "deadline": _iso(row.get("deadline")),
        "gate": {"action": gate.value, "token_used": ledger.token, "calls_used": ledger.calls},
        "needs_human": needs_human,
        "acceptance": ({"verdict": record.get("verdict"), "reason": record.get("reason")} if record else None),
    }


# ---------------------------------------------------------------- 4. hive_evidence
@_wrap("hive_evidence")
def hive_evidence(ctx: Context, params: dict) -> dict:
    """拉取证据包(产物、测试、审查、指标、trace, 含哈希)。"""
    tenant, _ = _tenant_entry(ctx, params)
    row = _owned(ctx, params.get("contract_id"), tenant)
    cid = str(row["contract_id"])
    task = ctx.repo.fetch_task(str(params.get("task_id") or _task_id(cid))) or {}
    status = str(task.get("status") or "")
    if status not in EVIDENCE_READY:
        raise ContractError(
            ErrorCode.E_STATUS_TRANSITION,
            f"证据包尚未就绪: 任务状态为 {status or 'queued'}, 需进入 reviewing",
            field="status",
        )

    pack = _load_pack(ctx, cid)
    items = [x for x in (pack.get("items") or []) if isinstance(x, dict)]
    return {
        "contract_id": cid,
        "status": status,
        "ref": f"file:evidence/{cid}.json",
        "item_count": len(items),
        "kinds": sorted({str(x.get("kind")) for x in items if x.get("kind")}),
        "items": items,
        "rubric": [x for x in (row.get("rubric") or []) if isinstance(x, dict)],
    }


# ---------------------------------------------------------------- 5. hive_verdict
@_wrap("hive_verdict")
def hive_verdict(ctx: Context, params: dict) -> dict:
    """回写验收结论: 平台按证据现算 verdict, 客户端自报结论只作对照。"""
    tenant, entry = _tenant_entry(ctx, params)
    row = _owned(ctx, params.get("contract_id"), tenant)
    cid = str(row["contract_id"])
    if ctx.store is None and ctx.pack_loader is None and cid not in ctx.packs:
        raise ContractError(ErrorCode.E_EVIDENCE_GAP, "未配置对象存储, 无法核验证据", field="store")

    view = _contract_view(ctx, row)
    pack = _load_pack(ctx, cid)
    verification = evidence_check.verify(pack, view, store=ctx.store)

    ids = [str(x.get("id")) for x in (pack.get("items") or []) if isinstance(x, dict)]
    bad = {str(p.get("id")) for p in (verification.get("problems") or []) if p.get("id")}
    verified = [item for item in ids if item and item not in bad]

    scores = acceptance.judge_scores(view, pack, verified=verified)
    ref_problems = acceptance.verify_refs(scores, verified)
    should = acceptance.score_should(view, scores)
    record = acceptance.make_verdict(view, verification, scores, should_score=should, ref_problems=ref_problems)

    task_id = str(params.get("task_id") or _task_id(cid))
    record["task_id"] = task_id
    client_verdict = str(params.get("verdict") or "").strip()
    record["client_verdict"] = client_verdict
    record["client_reason"] = str(params.get("reasons") or params.get("reason") or "")
    record["client_evidence_refs"] = [str(x) for x in _as_list(params.get("evidence_refs"))]
    record["verdict_mismatch"] = bool(client_verdict and client_verdict != str(record.get("verdict")))

    dispatched = acceptance.dispatch(record, repo=ctx.repo, callback=ctx.callback)
    status_change = _advance(ctx, task_id, str(record.get("verdict")), tenant=tenant, entry=entry)

    budget = None
    if params.get("acceptance_tokens") is not None:
        budget = acceptance.check_acceptance_budget(view, _as_int(params.get("acceptance_tokens")))

    return {
        "contract_id": cid,
        "task_id": task_id,
        "verdict": record.get("verdict"),
        "reason": record.get("reason"),
        "must_ok": bool(record.get("must_ok")),
        "verification_ok": bool(record.get("verification_ok")),
        "needs_human": bool(record.get("needs_human")),
        "should_score": record.get("should_score"),
        "scores": scores,
        "verification": verification,
        "client_verdict": client_verdict,
        "verdict_mismatch": record["verdict_mismatch"],
        "dispatch": dispatched,
        "status_change": status_change,
        "acceptance_budget": budget,
    }


def _advance(ctx: Context, task_id: str, verdict: str, *, tenant: str, entry: str) -> dict[str, Any]:
    """按 verdict 推进任务状态机与契约状态; 状态机拒绝不影响验收落库结果。"""
    steps = _VERDICT_TO_STEPS.get(verdict, ())
    reached: list[str] = []
    for step in steps:
        if _safe_status(ctx, task_id, step, tenant=tenant, entry=entry, reason=f"verdict:{verdict}"):
            reached.append(step)
    final = reached[-1] if reached else (steps[-1] if steps else "")
    if final:
        try:
            ctx.repo.update_task(task_id, final, finished=final in {"done", "failed"})
        except Exception:  # noqa: BLE001 - 轨迹更新失败不阻断验收
            logger.exception("task_trace 更新失败: %s", task_id)
    contract_status = _VERDICT_TO_CONTRACT.get(verdict)
    if contract_status:
        try:
            ctx.repo.set_contract_status(str(ctx.repo.fetch_task(task_id).get("contract_id")), contract_status) \
                if ctx.repo.fetch_task(task_id) else None
        except Exception:  # noqa: BLE001
            logger.exception("契约状态更新失败: %s", task_id)
    return {"steps": reached, "final": final, "contract_status": contract_status or ""}


# ---------------------------------------------------------------- 6. hive_amend
@_wrap("hive_amend")
def hive_amend(ctx: Context, params: dict) -> dict:
    """契约变更: 只允许追加约束 / 下调预算 / 提前截止 / 减少返工轮次, 且需重新签名。"""
    if params.get("human_confirmed") is not True:
        raise PermissionError("契约变更需人类在对话窗口确认")
    tenant, _ = _tenant_entry(ctx, params)
    row = _owned(ctx, params.get("contract_id"), tenant)
    cid = str(row["contract_id"])
    if str(row.get("status")) in {"done", "failed", "aborted"}:
        raise ContractError(
            ErrorCode.E_STATUS_TRANSITION, f"契约已处于 {row.get('status')}, 不可变更", field="status"
        )

    patch = params.get("patch")
    if not isinstance(patch, dict) or not patch:
        raise ContractError(ErrorCode.E_STRUCTURE, "patch 必须是非空对象", field="patch")
    illegal = sorted(set(patch) - AMEND_ALLOWED)
    if illegal:
        raise ContractError(
            ErrorCode.E_STRUCTURE,
            f"仅允许变更 {sorted(AMEND_ALLOWED)}, 拒绝: {illegal}",
            field="patch",
        )

    current = _contract_view(ctx, row)
    merged = _merge_patch(current, patch)
    ref = ctx.clock()

    raw = {
        "contract_id": cid,
        "tenant": current["tenant"],
        "entry": current["entry"],
        "goal": current["goal"],
        "deliverables": current["deliverables"],
        "rubric": current["rubric"],
        "constraints": merged.get("constraints", current["constraints"]),
        "budget": merged.get("budget", current["budget"]),
        "deadline": merged.get("deadline", current["deadline"]),
        "max_rounds": merged.get("max_rounds", current["max_rounds"]),
        "approvals": current["approvals"],
        "signature": "",
        "signed_at": ref.isoformat(),
        "schema_version": current["schema_version"],
    }
    raw["signature"] = sign(raw, secret=ctx.secret)
    validate(raw, ctx.registry.rule(tenant, current["entry"]), secret=ctx.secret, now=ref)

    before = _contract_hash(current)
    ctx.repo.update_contract(raw)
    after = _contract_hash(raw)

    task_id = _task_id(cid)
    ok = _safe_status(ctx, task_id, blackboard.TaskStatus.RUNNING, tenant=tenant, entry=current["entry"], reason="amended")
    try:
        ctx.repo.append_blackboard(
            task_id,
            tenant=tenant,
            entry=current["entry"],
            status="amended",
            doc={"changed": sorted(patch), "hash_before": before, "hash_after": after},
        )
    except Exception:  # noqa: BLE001 - 审计旁路失败不影响变更
        logger.exception("amend 审计写入失败: %s", cid)

    return {
        "contract_id": cid,
        "task_id": task_id,
        "changed": sorted(patch),
        "constraints": raw["constraints"],
        "budget": raw["budget"],
        "deadline": raw["deadline"],
        "max_rounds": raw["max_rounds"],
        "signature": raw["signature"],
        "contract_hash_before": before,
        "contract_hash_after": after,
        "status_changed": ok,
    }


def _merge_patch(current: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """收紧校验: 约束只许追加, 预算/轮次只许下调, 截止只许提前。"""
    out: dict[str, Any] = {}

    if "constraints" in patch:
        new = [str(x).strip() for x in _as_list(patch.get("constraints")) if str(x).strip()]
        dropped = [c for c in (current.get("constraints") or []) if c not in new]
        if dropped:
            raise ContractError(
                ErrorCode.E_CONSTRAINT_CONFLICT, f"约束只允许追加, 不允许删除: {dropped[:3]}", field="constraints"
            )
        out["constraints"] = list(current.get("constraints") or []) + [c for c in new if c not in (current.get("constraints") or [])]

    if "budget" in patch:
        given = patch.get("budget")
        given = given if isinstance(given, dict) else {}
        budget = dict(current.get("budget") or {})
        for key in BUDGET_KEYS:
            if key not in given:
                continue
            value = _as_int(given.get(key))
            if value <= 0:
                raise ContractError(ErrorCode.E_STRUCTURE, f"budget.{key} 必须为正整数", field="budget")
            if value > _as_int(budget.get(key)):
                raise ContractError(
                    ErrorCode.E_CONSTRAINT_CONFLICT,
                    f"预算只允许下调: {key} {budget.get(key)} -> {value}",
                    field="budget",
                )
            budget[key] = value
        out["budget"] = budget

    if "deadline" in patch:
        new_dt = _parse_dt(patch.get("deadline"))
        if new_dt is None:
            raise ContractError(ErrorCode.E_STRUCTURE, "deadline 必须是带时区的 ISO 时间", field="deadline")
        old_dt = _parse_dt(current.get("deadline"))
        if old_dt is not None and new_dt > old_dt:
            raise ContractError(ErrorCode.E_CONSTRAINT_CONFLICT, "截止时间只允许提前", field="deadline")
        out["deadline"] = new_dt.isoformat()

    if "max_rounds" in patch:
        value = _as_int(patch.get("max_rounds"))
        if value < ROUNDS_MIN or value > _as_int(current.get("max_rounds")):
            raise ContractError(
                ErrorCode.E_CONSTRAINT_CONFLICT,
                f"返工轮次只允许下调({current.get('max_rounds')} -> {value})",
                field="max_rounds",
            )
        out["max_rounds"] = value

    return out


# ---------------------------------------------------------------- 7. hive_escalate
@_wrap("hive_escalate")
def hive_escalate(ctx: Context, params: dict) -> dict:
    """转人工终裁(争议/超轮次/超预算/合规), 理由必填。"""
    reason = str(params.get("reason") or "").strip()
    if not reason:
        raise ContractError(ErrorCode.E_STRUCTURE, "转人工必须填写理由", field="reason")
    tenant, entry = _tenant_entry(ctx, params)
    row = _owned(ctx, params.get("contract_id"), tenant)
    cid = str(row["contract_id"])
    kind = str(params.get("kind") or acceptance.ArbitrationKind.EXECUTOR_DISPUTE.value)

    arbitration = acceptance.arbitrate(
        kind,
        reason=reason,
        compensation=str(params.get("compensation") or ""),
        rule_id=str(params.get("rule_id") or ""),
        recheck=params.get("recheck"),
    )

    task_id = _task_id(cid)
    try:
        ctx.repo.append_blackboard(
            task_id,
            tenant=tenant,
            entry=entry,
            status="escalated",
            doc={"kind": kind, "reason": reason, "arbitration": arbitration},
        )
    except Exception:  # noqa: BLE001
        logger.exception("escalate 审计写入失败: %s", cid)

    changed = _safe_status(ctx, task_id, blackboard.TaskStatus.REVIEWING, tenant=tenant, entry=entry, reason=reason)
    return {
        "contract_id": cid,
        "task_id": task_id,
        "kind": kind,
        "arbitration": arbitration,
        "status_changed": changed,
    }


# ---------------------------------------------------------------- 派发
TOOLS: dict[str, Callable[[Context, dict], dict]] = {
    "hive_plan": hive_plan,
    "hive_submit": hive_submit,
    "hive_status": hive_status,
    "hive_evidence": hive_evidence,
    "hive_verdict": hive_verdict,
    "hive_amend": hive_amend,
    "hive_escalate": hive_escalate,
}

TOOL_NAMES: tuple[str, ...] = tuple(TOOLS)


def dispatch_tool(ctx: Context, name: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """按工具名派发; 未知工具返回 E_UNKNOWN_TOOL 而非抛异常。"""
    func = TOOLS.get(str(name or ""))
    if func is None:
        return _fail(CODE_UNKNOWN_TOOL, f"未知工具: {name}", "tool")
    return func(ctx, params)
