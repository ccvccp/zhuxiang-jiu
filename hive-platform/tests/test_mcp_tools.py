# -*- coding: utf-8 -*-
"""表 63-1 七动词工具层用例。

覆盖四类纪律:
1. 统一外形: 任何失败都回 ok=False + 精确 error/field, 异常不穿透;
2. 平台重算: 客户端自报 verdict 只作对照, 不改变平台结论;
3. 人类保留点: submit/amend 需 human_confirmed, 危险动作需审批;
4. 不泄露内部: 不存在与越权同一结论。

夹具全为内存实现(FakeRepo / FakeStore / FakeRedis), 不连真实 PG/Redis/OSS。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

import pytest

from fake_redis import FakeRedis
from hive import blackboard, mcp_tools
from hive.mcp_tools import Context
from hive.tenants import TenantRegistry, charge_tokens

from test_drafting import GOAL, draft

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------- 夹具
def _plain(value: Any) -> Any:
    """把 pydantic 模型/映射统一压平为 dict, 其余原样返回。"""
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, Mapping):
        return dict(value)
    return value


class FakeRepo:
    """repository.Repository 的内存替身, 只实现 mcp_tools 用到的 12 个方法。"""

    def __init__(self) -> None:
        self.contracts: dict[str, dict] = {}
        self.tasks: dict[str, dict] = {}
        self.blackboard: list[dict] = []
        self.saved: list[dict] = []
        self.acceptances: dict[str, dict] = {}
        self.idem: dict[str, set[str]] = {}
        self._seq = 0

    # -------------------------------------------------- 契约
    def alloc_contract_id(self, day=None) -> str:
        self._seq += 1
        ref = day or NOW.date()
        return f"c-{ref:%Y%m%d}-{self._seq:04d}"

    def insert_contract(self, contract: Mapping[str, Any]) -> None:
        cid = str(contract["contract_id"])
        if cid in self.contracts:
            return
        budget = contract.get("budget") or {}
        self.contracts[cid] = {
            "contract_id": cid,
            "tenant": contract["tenant"],
            "entry": contract["entry"],
            "goal": contract["goal"],
            "deliverables": list(contract.get("deliverables") or []),
            "rubric": [_plain(x) for x in (contract.get("rubric") or [])],
            "constraints": list(contract.get("constraints") or []),
            "budget_token": int(budget.get("token") or 0),
            "budget_calls": int(budget.get("calls") or 0),
            "budget_minutes": int(budget.get("minutes") or 0),
            "deadline": contract["deadline"],
            "max_rounds": int(contract.get("max_rounds") or 2),
            "approvals": list(contract.get("approvals") or []),
            "signature": contract["signature"],
            "signed_at": contract["signed_at"],
            "schema_version": contract.get("schema_version") or "1.0",
            "status": "accepted",
            "created_at": NOW,
        }

    def fetch_contract(self, contract_id: str) -> dict | None:
        row = self.contracts.get(str(contract_id))
        return dict(row) if row else None

    def set_contract_status(self, contract_id: str, status: str) -> None:
        row = self.contracts.get(str(contract_id))
        if row:
            row["status"] = str(status)

    def update_contract(self, contract: Mapping[str, Any]) -> None:
        row = self.contracts.get(str(contract["contract_id"]))
        if not row:
            return
        budget = contract.get("budget") or {}
        row["constraints"] = list(contract.get("constraints") or [])
        row["budget_token"] = int(budget.get("token") or 0)
        row["budget_calls"] = int(budget.get("calls") or 0)
        row["budget_minutes"] = int(budget.get("minutes") or 0)
        row["deadline"] = contract.get("deadline") or row["deadline"]
        row["max_rounds"] = int(contract.get("max_rounds") or row["max_rounds"])
        row["signature"] = str(contract.get("signature") or "")
        row["signed_at"] = str(contract.get("signed_at") or "")

    # -------------------------------------------------- 任务
    def insert_task(self, task_id: str, contract_id: str, *, tenant: str, entry: str, sla_level: str = "P2") -> None:
        if task_id in self.tasks:
            return
        self.tasks[task_id] = {
            "task_id": task_id,
            "contract_id": contract_id,
            "tenant": tenant,
            "entry": entry,
            "status": "queued",
            "sla_level": sla_level,
            "total_tokens": 0,
            "elapsed_ms": 0,
            "degrade_count": 0,
        }

    def update_task(
        self,
        task_id: str,
        status: str,
        *,
        tokens: int = 0,
        elapsed_ms: int = 0,
        degrade_delta: int = 0,
        finished: bool = False,
    ) -> None:
        row = self.tasks.setdefault(str(task_id), {"task_id": str(task_id)})
        row["status"] = str(status)
        row["total_tokens"] = int(row.get("total_tokens") or 0) + int(tokens)
        row["elapsed_ms"] = int(row.get("elapsed_ms") or 0) + int(elapsed_ms)
        row["degrade_count"] = int(row.get("degrade_count") or 0) + int(degrade_delta)
        if finished:
            row["finished_at"] = NOW.isoformat()

    def fetch_task(self, task_id: str) -> dict | None:
        row = self.tasks.get(str(task_id))
        return dict(row) if row else None

    # -------------------------------------------------- 黑板
    def append_blackboard(
        self,
        task_id: str,
        *,
        tenant: str,
        entry: str,
        status: str,
        doc: Mapping[str, Any] | None = None,
        subtask_id: str | None = None,
        output_ref: str | None = None,
    ) -> None:
        self.blackboard.append(
            {
                "task_id": task_id,
                "tenant": tenant,
                "entry": entry,
                "subtask_id": subtask_id,
                "status": status,
                "doc": dict(doc or {}),
                "output_ref": output_ref,
            }
        )

    # -------------------------------------------------- 验收
    def save(self, record: Mapping[str, Any]) -> None:
        body = dict(record)
        self.saved.append(body)
        self.acceptances[str(body.get("contract_id"))] = body

    def fetch_acceptance(self, contract_id: str) -> dict | None:
        return self.acceptances.get(str(contract_id))

    # -------------------------------------------------- 幂等
    def claim_idempotency(self, tenant: str, key: str) -> bool:
        bucket = self.idem.setdefault(str(tenant), set())
        if str(key) in bucket:
            return False
        bucket.add(str(key))
        return True


class FakeStore:
    """对象存储最小面: exists / sha256 / read / put。"""

    def __init__(self, files: Mapping[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})

    def exists(self, ref: str) -> bool:
        return str(ref) in self.files

    def sha256(self, ref: str) -> str:
        return hashlib.sha256(self.files[str(ref)]).hexdigest()

    def read(self, ref: str) -> bytes:
        return self.files[str(ref)]

    def put(self, ref: str, body: bytes) -> str:
        self.files[str(ref)] = body
        return self.sha256(ref)


def make_ctx(**overrides) -> Context:
    kwargs: dict[str, Any] = {
        "registry": TenantRegistry(),
        "repo": FakeRepo(),
        "redis": FakeRedis(),
        "store": None,
        "secret": "test-secret-hive",
        "clock": lambda: NOW,
    }
    kwargs.update(overrides)
    return Context(**kwargs)


def _submitted(**overrides) -> tuple[Context, str, str]:
    """提交一份合法契约, 返回 (ctx, contract_id, task_id)。"""
    ctx = make_ctx(**overrides)
    res = mcp_tools.hive_submit(ctx, {"contract": draft(), "human_confirmed": True})
    assert res["ok"], res
    return ctx, res["data"]["contract_id"], res["data"]["task_id"]


def _pack_with_store(cid: str, *, kind: str = "test_report", outcome: str = "pass") -> tuple[dict, FakeStore]:
    ref = f"file:evidence/{cid}-run1.json"
    store = FakeStore({ref: b'{"ok": true}'})
    item = {
        "id": "E1",
        "artifact": ref,
        "hash": store.sha256(ref),
        "producer": "hive-executor",
        "created_at": NOW.isoformat(),
        "kind": kind,
        "outcome": outcome,
    }
    return {"items": [item]}, store


# ---------------------------------------------------------------- 派发
def test_dispatch_unknown_tool_is_reported_not_raised() -> None:
    out = mcp_tools.dispatch_tool(make_ctx(), "hive_nope")
    assert out["ok"] is False
    assert out["error"] == "E_UNKNOWN_TOOL"
    assert out["field"] == "tool"


def test_tool_names_are_the_seven_verbs() -> None:
    assert mcp_tools.TOOL_NAMES == (
        "hive_plan",
        "hive_submit",
        "hive_status",
        "hive_evidence",
        "hive_verdict",
        "hive_amend",
        "hive_escalate",
    )


# ---------------------------------------------------------------- 1. hive_plan
def test_plan_without_drafter_asks_for_clarification() -> None:
    out = mcp_tools.hive_plan(make_ctx(), {"intent": "优化一下首页"})
    assert out["ok"] is True
    assert out["data"]["action"] == "ASK"
    assert out["data"]["card"] == ""
    assert out["data"]["clarifications"]
    assert out["data"]["quota"]["limit"] == 3_000_000


def test_plan_requires_intent() -> None:
    out = mcp_tools.hive_plan(make_ctx(), {})
    assert out["ok"] is False
    assert out["error"] == "E_STRUCTURE"
    assert out["field"] == "intent"


def test_plan_rejects_unknown_tenant() -> None:
    out = mcp_tools.hive_plan(make_ctx(), {"intent": "优化一下首页", "tenant": "ghost"})
    assert out["ok"] is False
    assert out["error"] == "E_UNKNOWN_TENANT"
    assert out["field"] == "tenant"


def test_plan_quota_reflects_redis_usage() -> None:
    ctx = make_ctx()
    charge_tokens(ctx.redis, "zxjiu", "trae-cn", 500, now=NOW)
    out = mcp_tools.hive_plan(ctx, {"intent": "优化一下首页"})
    assert out["data"]["quota"]["used"] == 500
    assert out["data"]["quota"]["remaining"] == 2_999_500


def test_plan_quota_unknown_without_redis() -> None:
    out = mcp_tools.hive_plan(make_ctx(redis=None), {"intent": "优化一下首页"})
    assert out["data"]["quota"]["used"] is None
    assert "未接 Redis" in out["data"]["quota"]["note"]


def test_plan_accepts_drafter_dict() -> None:
    ctx = make_ctx(drafter=lambda intent: draft())
    out = mcp_tools.hive_plan(ctx, {"intent": GOAL})
    assert out["ok"] is True
    assert out["data"]["action"] == "ACCEPT"
    assert "## 计划确认卡" in out["data"]["card"]
    assert out["data"]["parts"] >= 1
    assert out["data"]["draft"]["rubric"][0]["threshold"] == "all"


def test_plan_accepts_drafter_json() -> None:
    ctx = make_ctx(drafter=lambda intent: json.dumps(draft(), ensure_ascii=False))
    out = mcp_tools.hive_plan(ctx, {"intent": GOAL})
    assert out["data"]["action"] == "ACCEPT"
    assert out["data"]["draft"]["deliverables"] == ["file:web/index.html"]


# ---------------------------------------------------------------- 2. hive_submit
def test_submit_creates_contract_and_task() -> None:
    ctx, cid, task_id = _submitted()
    assert cid.startswith("c-20261115-")
    assert task_id == f"t-{cid[2:]}"
    assert ctx.redis.get(f"hive:status:{task_id}") == "running"
    assert ctx.repo.contracts[cid]["status"] == "running"
    assert ctx.repo.tasks[task_id]["status"] == "queued"


def test_submit_success_payload_shape() -> None:
    ctx = make_ctx()
    out = mcp_tools.hive_submit(ctx, {"contract": draft(), "human_confirmed": True})
    assert out["ok"] is True
    data = out["data"]
    assert data["guard"]["ok"] is True
    assert data["budget"]["token"] == 120_000
    assert data["max_rounds"] == 2
    assert data["signature"]


def test_submit_idempotency_replay() -> None:
    ctx = make_ctx()
    params = {"contract": draft(), "human_confirmed": True, "idempotency_key": "k-1"}
    assert mcp_tools.hive_submit(ctx, params)["ok"] is True
    again = mcp_tools.hive_submit(ctx, params)
    assert again["ok"] is False
    assert again["error"] == "E_IDEMPOTENT_REPLAY"
    assert again["field"] == "idempotency"


def test_submit_dangerous_goal_without_approval() -> None:
    ctx = make_ctx()
    out = mcp_tools.hive_submit(
        ctx, {"contract": draft(goal="删除生产数据库里的全部用户数据"), "human_confirmed": True}
    )
    assert out["ok"] is False
    assert out["error"] == "E_DANGER_UNAPPROVED"
    assert out["field"] == "approvals"


def test_submit_requires_redis() -> None:
    out = mcp_tools.hive_submit(make_ctx(redis=None), {"contract": draft(), "human_confirmed": True})
    assert out["ok"] is False
    assert out["error"] == "E_RATE_LIMIT"
    assert out["field"] == "redis"


def test_submit_requires_human_confirmation() -> None:
    out = mcp_tools.hive_submit(make_ctx(), {"contract": draft()})
    assert out["ok"] is False
    assert out["error"] == "E_DANGER_UNAPPROVED"
    assert out["field"] == "human_confirmed"


def test_submit_rejects_non_object_contract() -> None:
    out = mcp_tools.hive_submit(make_ctx(), {"contract": "not-a-dict", "human_confirmed": True})
    assert out["ok"] is False
    assert out["error"] == "E_STRUCTURE"
    assert out["field"] == "contract"


def test_submit_rejects_when_daily_quota_exhausted() -> None:
    ctx = make_ctx()
    charge_tokens(ctx.redis, "zxjiu", "trae-cn", 3_000_000, now=NOW)
    out = mcp_tools.hive_submit(ctx, {"contract": draft(), "human_confirmed": True})
    assert out["ok"] is False
    assert out["error"] == "E_QUOTA_EXCEED"
    assert out["field"] == "budget"


# ---------------------------------------------------------------- 3. hive_status
def test_status_reports_budget_and_gate() -> None:
    ctx, cid, task_id = _submitted()
    out = mcp_tools.hive_status(ctx, {"contract_id": cid})
    assert out["ok"] is True
    data = out["data"]
    assert data["contract_id"] == cid
    assert data["task_id"] == task_id
    assert data["contract_status"] == "running"
    assert data["budget"]["token"] == 120_000
    assert data["gate"]["action"] == "continue"
    assert data["needs_human"] == []
    assert data["acceptance"] is None


def test_status_fuses_when_token_cap_reached() -> None:
    ctx, cid, task_id = _submitted()
    blackboard.ledger_add(ctx.redis, task_id, token=900_000)
    out = mcp_tools.hive_status(ctx, {"contract_id": cid})
    assert out["data"]["gate"]["action"] == "fuse"
    assert any("熔断" in item for item in out["data"]["needs_human"])


def test_status_flags_deadline_exceeded() -> None:
    ctx, cid, _ = _submitted()
    ctx.clock = lambda: NOW + timedelta(hours=3)
    out = mcp_tools.hive_status(ctx, {"contract_id": cid})
    assert any("截止时间" in item for item in out["data"]["needs_human"])


def test_status_unknown_contract_is_not_found() -> None:
    out = mcp_tools.hive_status(make_ctx(), {"contract_id": "c-19700101-0001"})
    assert out["ok"] is False
    assert out["error"] == "E_NOT_FOUND"
    assert out["field"] == "contract_id"


def test_status_hides_other_tenant_contract() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_status(ctx, {"contract_id": cid, "tenant": "other"})
    assert out["ok"] is False
    assert out["error"] == "E_UNKNOWN_TENANT"


# ---------------------------------------------------------------- 4. hive_evidence
def test_evidence_requires_reviewing_status() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_evidence(ctx, {"contract_id": cid})
    assert out["ok"] is False
    assert out["error"] == "E_STATUS_TRANSITION"
    assert out["field"] == "status"


def test_evidence_returns_pack_summary() -> None:
    ctx, cid, task_id = _submitted()
    pack, _ = _pack_with_store(cid)
    ctx.packs[cid] = pack
    ctx.repo.update_task(task_id, "reviewing")
    out = mcp_tools.hive_evidence(ctx, {"contract_id": cid})
    assert out["ok"] is True
    data = out["data"]
    assert data["status"] == "reviewing"
    assert data["item_count"] == 1
    assert data["kinds"] == ["test_report"]
    assert data["ref"] == f"file:evidence/{cid}.json"
    assert data["items"][0]["id"] == "E1"


# ---------------------------------------------------------------- 5. hive_verdict
def test_verdict_requires_store_when_no_pack() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_verdict(ctx, {"contract_id": cid})
    assert out["ok"] is False
    assert out["error"] == "E_EVIDENCE_GAP"
    assert out["field"] == "store"


def test_verdict_fails_without_reproducer_even_if_must_passes() -> None:
    ctx, cid, task_id = _submitted()
    pack, store = _pack_with_store(cid)
    ctx.store = store
    ctx.packs[cid] = pack
    out = mcp_tools.hive_verdict(ctx, {"contract_id": cid})
    assert out["ok"] is True
    data = out["data"]
    assert data["verdict"] == "fail"
    assert data["must_ok"] is True
    assert data["verification_ok"] is False
    assert data["needs_human"] is True
    assert data["verification"]["problems"][-1]["code"] == "E_NOT_REPRODUCIBLE"
    assert data["dispatch"]["saved"] is True
    assert data["dispatch"]["notified"] is False
    assert data["status_change"]["final"] == "failed"
    assert ctx.repo.saved[-1]["contract_id"] == cid
    assert ctx.repo.contracts[cid]["status"] == "failed"


def test_verdict_records_client_mismatch() -> None:
    ctx, cid, _ = _submitted()
    pack, store = _pack_with_store(cid)
    ctx.store = store
    ctx.packs[cid] = pack
    out = mcp_tools.hive_verdict(ctx, {"contract_id": cid, "verdict": "pass", "reason": "我认为通过了"})
    data = out["data"]
    assert data["client_verdict"] == "pass"
    assert data["verdict"] == "fail"
    assert data["verdict_mismatch"] is True


def test_verdict_acceptance_budget_over() -> None:
    ctx, cid, _ = _submitted()
    pack, store = _pack_with_store(cid)
    ctx.store = store
    ctx.packs[cid] = pack
    out = mcp_tools.hive_verdict(ctx, {"contract_id": cid, "acceptance_tokens": 30_000})
    budget = out["data"]["acceptance_budget"]
    assert budget["limit"] == 18_000  # 120_000 的 15%
    assert budget["used"] == 30_000
    assert budget["over"] is True


# ---------------------------------------------------------------- 6. hive_amend
def test_amend_cannot_drop_constraint() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_amend(ctx, {"contract_id": cid, "patch": {"constraints": []}, "human_confirmed": True})
    assert out["ok"] is False
    assert out["error"] == "E_CONSTRAINT_CONFLICT"
    assert out["field"] == "constraints"


def test_amend_cannot_raise_budget() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_amend(
        ctx, {"contract_id": cid, "patch": {"budget": {"token": 200_000}}, "human_confirmed": True}
    )
    assert out["ok"] is False
    assert out["error"] == "E_CONSTRAINT_CONFLICT"
    assert out["field"] == "budget"


def test_amend_cannot_postpone_deadline() -> None:
    ctx, cid, _ = _submitted()
    later = (NOW + timedelta(hours=5)).isoformat()
    out = mcp_tools.hive_amend(ctx, {"contract_id": cid, "patch": {"deadline": later}, "human_confirmed": True})
    assert out["ok"] is False
    assert out["error"] == "E_CONSTRAINT_CONFLICT"
    assert out["field"] == "deadline"


def test_amend_rejects_illegal_patch_key() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_amend(ctx, {"contract_id": cid, "patch": {"rubric": []}, "human_confirmed": True})
    assert out["ok"] is False
    assert out["error"] == "E_STRUCTURE"
    assert out["field"] == "patch"


def test_amend_requires_human_confirmation() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_amend(ctx, {"contract_id": cid, "patch": {"constraints": ["新约束"]}})
    assert out["ok"] is False
    assert out["error"] == "E_DANGER_UNAPPROVED"
    assert out["field"] == "human_confirmed"


def test_amend_tightens_and_resigns() -> None:
    ctx, cid, _ = _submitted()
    patch = {"constraints": ["不得修改生产数据库", "新增约束A"], "budget": {"token": 100_000}}
    out = mcp_tools.hive_amend(ctx, {"contract_id": cid, "patch": patch, "human_confirmed": True})
    assert out["ok"] is True
    data = out["data"]
    assert data["changed"] == ["budget", "constraints"]
    assert data["contract_hash_before"] != data["contract_hash_after"]
    assert data["constraints"] == ["不得修改生产数据库", "新增约束A"]
    assert data["budget"]["token"] == 100_000
    assert data["max_rounds"] == 2
    assert ctx.repo.contracts[cid]["budget_token"] == 100_000
    assert any(x["status"] == "amended" for x in ctx.repo.blackboard)


def test_amend_forbidden_after_done() -> None:
    ctx, cid, _ = _submitted()
    ctx.repo.contracts[cid]["status"] = "done"
    out = mcp_tools.hive_amend(
        ctx, {"contract_id": cid, "patch": {"constraints": ["不得修改生产数据库"]}, "human_confirmed": True}
    )
    assert out["ok"] is False
    assert out["error"] == "E_STATUS_TRANSITION"
    assert out["field"] == "status"


# ---------------------------------------------------------------- 7. hive_escalate
def test_escalate_requires_reason() -> None:
    out = mcp_tools.hive_escalate(make_ctx(), {"reason": "   "})
    assert out["ok"] is False
    assert out["error"] == "E_STRUCTURE"
    assert out["field"] == "reason"


def test_escalate_human_override_needs_compensation() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_escalate(ctx, {"contract_id": cid, "reason": "标准不可判定", "kind": "human_override"})
    assert out["ok"] is False
    assert out["error"] == "E_STRUCTURE"
    assert out["field"] is None


def test_escalate_default_enters_reviewing() -> None:
    ctx, cid, task_id = _submitted()
    out = mcp_tools.hive_escalate(ctx, {"contract_id": cid, "reason": "预算争议"})
    assert out["ok"] is True
    assert out["data"]["arbitration"]["status"] == "reviewing"
    assert ctx.repo.blackboard[-1]["status"] == "escalated"
    assert ctx.redis.get(f"hive:status:{task_id}") == "reviewing"


def test_escalate_unknown_kind_is_structure_error() -> None:
    ctx, cid, _ = _submitted()
    out = mcp_tools.hive_escalate(ctx, {"contract_id": cid, "reason": "随便", "kind": "no_such_kind"})
    assert out["ok"] is False
    assert out["error"] == "E_STRUCTURE"
