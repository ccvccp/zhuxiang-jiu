# -*- coding: utf-8 -*-
"""第 70 章: 模型草案 -> 归一化 -> 澄清判定 -> 拆分 -> 计划确认卡 -> 平台补签。

为什么需要这一层:
- 模型输出不可信(可能漏前缀、把 judge 写成 human、缺 must 证据、夹带注入片段),
  先 normalize_draft() 收敛到"能过 W1 三层校验"的形态, 再交 validator 终审;
- 平台字段(tenant/entry/deadline/signed_at/contract_id/signature)永远由 finalize() 补齐,
  顺序固定为 mint -> 补字段 -> sign -> validate, 反序会签名失效或必然校验失败;
- detect() 只判"能否确定性验收", 不猜用户真实意图(表 70-2 五类澄清)。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from hive.contract_prompt import (
    EVIDENCE_TYPES,
    JUDGE_VALUES,
    MAX_CLARIFY_QUESTIONS,
    MAX_CLARIFY_ROUNDS,
)
from hive.errors import ContractError, ErrorCode
from hive.validator import (
    APPROVAL_ACTIONS,
    CALLS_MAX,
    CALLS_MIN,
    CONSTRAINT_MAX_CHARS,
    CONSTRAINT_MAX_ITEMS,
    DANGEROUS_ACTIONS,
    DEADLINE_MIN_LEAD,
    DELIVERABLE_MAX,
    DELIVERABLE_PREFIX,
    GOAL_MAX,
    GOAL_MIN,
    INJECT_PATTERNS,
    MINUTES_MAX,
    MINUTES_MIN,
    NEGATION_PREFIX,
    ROUNDS_MAX,
    ROUNDS_MIN,
    RUBRIC_MAX,
    SHOULD_THRESHOLD_RE,
    TOKEN_MIN,
    _forbidden_object,
    mint_contract_id,
    sign,
    validate,
)

DEFAULT_BUDGET: dict[str, int] = {"token": 120_000, "calls": 30, "minutes": 45}
DEFAULT_SHARE_THRESHOLD = "ratio>=0.8"
DEFAULT_DEADLINE_MINUTES = 15
# 表 70-2「范围过大」的判定线, 与 split_plan() 的默认块大小同源
SCOPE_SPLIT_SIZE = 3

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_WS_RE = re.compile(r"\s{2,}")


class ClarifyKind(StrEnum):
    """表 70-2 五类澄清。"""

    TARGET_VAGUE = "TARGET_VAGUE"
    SCOPE_TOO_LARGE = "SCOPE_TOO_LARGE"
    NO_STANDARD = "NO_STANDARD"
    CONSTRAINT_CONFLICT = "CONSTRAINT_CONFLICT"
    NO_PERMISSION = "NO_PERMISSION"


CLARIFY_QUESTION: dict[ClarifyKind, str] = {
    ClarifyKind.TARGET_VAGUE: "能再具体一点吗: 要改哪里、改成什么、什么算做完?",
    ClarifyKind.SCOPE_TOO_LARGE: f"一次做不完, 先锁定其中 {SCOPE_SPLIT_SIZE} 项以内的交付物可以吗?",
    ClarifyKind.NO_STANDARD: "这条任务用什么判定算做完? 请给一条可验证的硬标准。",
    ClarifyKind.CONSTRAINT_CONFLICT: "约束和验收标准互相矛盾, 以哪一条为准?",
    ClarifyKind.NO_PERMISSION: "该动作需要审批, 请确认由谁授权后我再继续。",
}


@dataclass(frozen=True)
class Clarify:
    kind: ClarifyKind
    detail: str

    @property
    def question(self) -> str:
        return CLARIFY_QUESTION[self.kind]

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind.value, "detail": self.detail, "question": self.question}


class Action(StrEnum):
    ACCEPT = "ACCEPT"
    ASK = "ASK"
    MINIMAL = "MINIMAL"
    ESCALATE = "ESCALATE"


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    clarifications: tuple[Clarify, ...] = ()
    draft: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 解析
def parse_draft_json(text: str) -> dict:
    """解析模型输出; 只接受 JSON 字面量(禁用 eval/exec, 见安全硬规则第 1 条)。"""
    if not isinstance(text, str) or not text.strip():
        raise ContractError(ErrorCode.E_STRUCTURE, "模型未返回任何内容", field="draft")
    body = _FENCE_RE.sub("", text.strip())
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise ContractError(ErrorCode.E_STRUCTURE, "模型输出不是合法 JSON", field="draft") from None
    if not isinstance(data, dict):
        raise ContractError(ErrorCode.E_STRUCTURE, "模型输出必须是 JSON 对象", field="draft")
    return data


# ---------------------------------------------------------------- 归一化
def normalize_draft(draft: dict) -> dict:
    """把模型草案收敛成"能过 W1 三层校验"的形态; 所有改写都记 notes 供审计。"""
    if not isinstance(draft, dict):
        raise ContractError(ErrorCode.E_STRUCTURE, "草案必须是 JSON 对象", field="draft")

    notes: list[str] = []
    goal = _strip_inject(str(draft.get("goal") or ""), notes, "goal")
    deliverables = _normalize_deliverables(draft.get("deliverables"), notes)
    rubric = _normalize_rubric(draft.get("rubric"), deliverables, notes)

    return {
        "goal": goal,
        "deliverables": deliverables,
        "rubric": rubric,
        "constraints": _normalize_constraints(draft.get("constraints"), notes),
        "budget": _normalize_budget(draft.get("budget"), notes),
        "deadline": draft.get("deadline"),
        "max_rounds": _clamp_int(draft.get("max_rounds"), ROUNDS_MIN, ROUNDS_MAX, 2),
        "approvals": _normalize_approvals(draft.get("approvals"), notes),
        "clarifications": [str(x).strip() for x in _as_list(draft.get("clarifications")) if str(x).strip()][
            :MAX_CLARIFY_QUESTIONS
        ],
        "notes": notes,
    }


def _as_list(value: object) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _strip_inject(text: str, notes: list[str], where: str) -> str:
    cleaned = text
    for pattern in INJECT_PATTERNS:
        hit = pattern.search(cleaned)
        if hit:
            notes.append(f"{where} 命中注入特征已剥离: {hit.group(0)[:20]}")
            cleaned = pattern.sub("", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def _normalize_deliverables(value: object, notes: list[str]) -> list[str]:
    out: list[str] = []
    for raw in _as_list(value):
        item = _strip_inject(str(raw), notes, "deliverables")
        if not item:
            continue
        if not item.startswith(DELIVERABLE_PREFIX):
            notes.append(f"交付物补默认前缀 file: (原文 {item})")
            item = f"file:{item}"
        if item not in out:
            out.append(item)
    if len(out) > DELIVERABLE_MAX:
        notes.append(f"交付物超过 {DELIVERABLE_MAX} 项已截断, 建议拆分契约")
        out = out[:DELIVERABLE_MAX]
    return out


def _normalize_rubric(value: object, deliverables: list[str], notes: list[str]) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()

    for index, raw in enumerate(_as_list(value), start=1):
        item = raw if isinstance(raw, dict) else {"requirement": str(raw)}
        requirement = _strip_inject(str(item.get("requirement") or item.get("desc") or ""), notes, "rubric")
        if not requirement:
            continue

        gate = str(item.get("gate") or "should").strip().lower()
        if gate not in ("must", "should"):
            notes.append(f"第 {index} 条 gate 非法({gate}), 已按 should 处理")
            gate = "should"

        judge, evidence = _normalize_judge(item, index, notes)

        entry: dict = {
            "id": _unique_id(str(item.get("id") or f"R{index:02d}"), seen),
            "requirement": requirement,
            "gate": gate,
            "judge": judge,
            "evidence": evidence,
            "deliverable": _map_deliverable(item.get("deliverable"), deliverables, gate),
            "threshold": DEFAULT_SHARE_THRESHOLD,
            "weight": _clamp_weight(item.get("weight")),
        }
        _apply_threshold(entry, item, gate, notes)
        out.append(entry)

    if len(out) > RUBRIC_MAX:
        notes.append(f"验收规则超过 {RUBRIC_MAX} 条已截断")
        out = out[:RUBRIC_MAX]
    return out


def _normalize_judge(item: dict, index: int, notes: list[str]) -> tuple[str, list[str]]:
    judge = str(item.get("judge") or "review").strip().lower()
    if judge == "human":
        # 代码 70-1 允许 human, 但校验器只认 deterministic/review
        notes.append(f"第 {index} 条 judge=human 已归一为 review + human_note")
        judge = "review"
    elif judge not in JUDGE_VALUES:
        notes.append(f"第 {index} 条 judge 非法({judge}) 已归一为 review")
        judge = "review"

    raw_evidence = [str(x).strip() for x in _as_list(item.get("evidence")) if str(x).strip()]
    kept = [x for x in raw_evidence if x in EVIDENCE_TYPES]
    dropped = [x for x in raw_evidence if x not in EVIDENCE_TYPES]
    if dropped:
        notes.append(f"第 {index} 条证据类型非法已丢弃: {dropped}")
    if kept:
        return judge, kept
    return judge, ["test_report"] if judge == "deterministic" else ["human_note"]


def _map_deliverable(value: object, deliverables: list[str], gate: str) -> str | None:
    target = value if isinstance(value, str) and value in deliverables else None
    if gate == "must" and target is None:
        return deliverables[0] if deliverables else None
    return target


def _apply_threshold(entry: dict, item: dict, gate: str, notes: list[str]) -> None:
    given = str(item.get("threshold") or "").strip().lower()
    if gate == "must":
        if given and given != "all":
            notes.append(f"{entry['id']} 是 must, 阈值 {given} 已强制为 all")
        entry["threshold"] = "all"
        return
    if given and SHOULD_THRESHOLD_RE.match(given):
        entry["threshold"] = given


def _unique_id(candidate: str, seen: set[str]) -> str:
    base = candidate.strip() or "R01"
    name = base
    suffix = 2
    while name in seen:
        name = f"{base}-{suffix}"
        suffix += 1
    seen.add(name)
    return name


def _clamp_weight(value: object) -> float:
    try:
        weight = float(value)
    except (TypeError, ValueError):
        return 1.0
    return float(min(max(weight, 1.0), 10.0))


def _clamp_int(value: object, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(number, low), high)


def _normalize_constraints(value: object, notes: list[str]) -> list[str]:
    out: list[str] = []
    for raw in _as_list(value):
        text = _strip_inject(str(raw), notes, "constraints").rstrip("。.;；")
        if not text:
            continue
        if len(text) > CONSTRAINT_MAX_CHARS:
            notes.append(f"约束超过 {CONSTRAINT_MAX_CHARS} 字已丢弃: {text[:16]}…")
            continue
        if text not in out:
            out.append(text)
    if len(out) > CONSTRAINT_MAX_ITEMS:
        notes.append(f"约束超过 {CONSTRAINT_MAX_ITEMS} 条已截断")
        out = out[:CONSTRAINT_MAX_ITEMS]
    return out


def _normalize_budget(value: object, notes: list[str]) -> dict[str, int]:
    raw = value if isinstance(value, dict) else {}
    token = _clamp_int(raw.get("token"), TOKEN_MIN, 2**31 - 1, DEFAULT_BUDGET["token"])
    calls = _clamp_int(raw.get("calls"), CALLS_MIN, CALLS_MAX, DEFAULT_BUDGET["calls"])
    minutes = _clamp_int(raw.get("minutes"), MINUTES_MIN, MINUTES_MAX, DEFAULT_BUDGET["minutes"])
    budget = {"token": token, "calls": calls, "minutes": minutes}
    if budget != {
        "token": raw.get("token"),
        "calls": raw.get("calls"),
        "minutes": raw.get("minutes"),
    }:
        notes.append(f"预算已收敛到合法区间: {budget}")
    return budget


def _normalize_approvals(value: object, notes: list[str]) -> list[str]:
    out: list[str] = []
    for raw in _as_list(value):
        action = str(raw).strip().lower()
        if action in APPROVAL_ACTIONS and action not in out:
            out.append(action)
        elif action:
            notes.append(f"未知审批项已丢弃: {action}")
    return out


# ---------------------------------------------------------------- 澄清判定
def detect(d: dict) -> list[Clarify]:
    """输入须为 normalize_draft() 的产物; 只判"能否确定性验收"。"""
    problems: list[Clarify] = []
    goal = str(d.get("goal") or "")
    deliverables = list(d.get("deliverables") or [])
    rubric = list(d.get("rubric") or [])
    musts = [r for r in rubric if r.get("gate") == "must"]

    if len(goal) < GOAL_MIN:
        problems.append(Clarify(ClarifyKind.TARGET_VAGUE, f"目标只有 {len(goal)} 字, 少于 {GOAL_MIN} 字"))
    elif not rubric:
        problems.append(Clarify(ClarifyKind.TARGET_VAGUE, "没有给出任何验收规则"))

    if len(deliverables) > SCOPE_SPLIT_SIZE:
        problems.append(
            Clarify(ClarifyKind.SCOPE_TOO_LARGE, f"{len(deliverables)} 个交付物超过单契约 {SCOPE_SPLIT_SIZE} 项")
        )

    if rubric and not musts:
        problems.append(Clarify(ClarifyKind.NO_STANDARD, "验收规则里没有 must, 无法二值判定"))

    requirements = "\n".join(str(r.get("requirement") or "") for r in musts)
    for constraint in d.get("constraints") or []:
        forbidden = _forbidden_object(str(constraint))
        if forbidden and forbidden in requirements:
            problems.append(Clarify(ClarifyKind.CONSTRAINT_CONFLICT, f"约束「{constraint}」与 must 规则冲突"))
            break

    missing = _missing_approvals(d)
    if missing:
        problems.append(Clarify(ClarifyKind.NO_PERMISSION, f"危险动作未获审批: {missing}"))

    return problems[:MAX_CLARIFY_QUESTIONS]


def _missing_approvals(d: dict) -> list[str]:
    scan = [str(d.get("goal") or ""), *[str(x) for x in d.get("deliverables") or []]]
    # 否定式约束("不得删除…")不是要执行的动作, 与 validator 同口径
    scan += [str(c) for c in d.get("constraints") or [] if not str(c).strip().startswith(NEGATION_PREFIX)]
    text = "\n".join(scan).lower()
    needed = {
        action
        for action, keywords in DANGEROUS_ACTIONS.items()
        if any(keyword.lower() in text for keyword in keywords)
    }
    return sorted(needed - set(d.get("approvals") or []))


def decide(d: dict, *, round_no: int = 0) -> Decision:
    """澄清决策: 权限不足不可降级; 轮次用尽转最小可行契约。"""
    problems = detect(d)
    if any(item.kind is ClarifyKind.NO_PERMISSION for item in problems):
        return Decision(Action.ESCALATE, "权限不足, 需人工授权后重提", tuple(problems), dict(d))
    if not problems:
        return Decision(Action.ACCEPT, "契约可直接确认", (), dict(d))
    if round_no >= MAX_CLARIFY_ROUNDS:
        return Decision(
            Action.MINIMAL,
            f"已澄清 {round_no} 轮仍未收敛, 降级为最小可行契约",
            tuple(problems),
            minimal_viable(d),
        )
    return Decision(Action.ASK, f"需澄清 {len(problems)} 项", tuple(problems), dict(d))


def minimal_viable(d: dict) -> dict:
    """最小可行契约: 1 个交付物 + 1 条 must, 其余等确认后补。"""
    notes = list(d.get("notes") or [])
    deliverables = list(d.get("deliverables") or [])[:1]
    musts = [r for r in d.get("rubric") or [] if r.get("gate") == "must"][:1]
    if not musts:
        musts = [_synthetic_must(deliverables[0] if deliverables else "", None)]

    rubric: list[dict] = []
    for item in musts:
        entry = dict(item)
        entry["id"] = f"R{len(rubric) + 1:02d}"
        entry["gate"] = "must"
        entry["threshold"] = "all"
        entry["requirement"] = str(entry.get("requirement") or "交付物满足目标且可复现验收")
        entry["weight"] = _clamp_weight(entry.get("weight"))
        entry["deliverable"] = _map_deliverable(entry.get("deliverable"), deliverables, "must")
        evidence = [x for x in _as_list(entry.get("evidence")) if x in EVIDENCE_TYPES]
        if not evidence:
            judge = str(entry.get("judge") or "review")
            entry["judge"] = judge if judge in JUDGE_VALUES else "review"
            evidence = ["test_report"] if entry["judge"] == "deterministic" else ["human_note"]
        entry["evidence"] = evidence
        rubric.append(entry)

    notes.append("已降级为最小可行契约: 1 个交付物 + 1 条 must, 其余待确认后补")
    out = dict(d)
    out.update(
        {
            "deliverables": deliverables,
            "rubric": rubric,
            "constraints": list(d.get("constraints") or [])[:3],
            "max_rounds": 1,
            "notes": notes,
        }
    )
    return out


def _synthetic_must(deliverable: str, base: dict | None) -> dict:
    source = base or {}
    return {
        "id": "R01",
        "requirement": str(source.get("requirement") or "交付物满足目标且可复现验收"),
        "gate": "must",
        "judge": "review",
        "evidence": ["human_note"],
        "deliverable": deliverable or None,
        "threshold": "all",
        "weight": 1.0,
    }


# ---------------------------------------------------------------- 拆分
def split_plan(d: dict, *, size: int = SCOPE_SPLIT_SIZE) -> list[dict]:
    """按交付物切块, 每契约 <=size 个交付物且各自带 must(表 70-2 范围过大的出口)。"""
    step = max(1, min(int(size), SCOPE_SPLIT_SIZE))
    deliverables = list(d.get("deliverables") or [])
    if not deliverables:
        return [dict(d)]

    chunks = [deliverables[i : i + step] for i in range(0, len(deliverables), step)]
    musts = [r for r in d.get("rubric") or [] if r.get("gate") == "must"]
    shoulds = [r for r in d.get("rubric") or [] if r.get("gate") != "must"]
    passthrough = {k: v for k, v in d.items() if k not in {"goal", "deliverables", "rubric"}}

    plans: list[dict] = []
    total = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        local_must = [r for r in musts if r.get("deliverable") in chunk] or []
        if not local_must:
            local_must = [_synthetic_must(chunk[0], musts[0] if musts else None)]
        # deliverable 为 None 的 should 视作整体规则, 每个分片都带
        local_should = [r for r in shoulds if r.get("deliverable") in chunk or r.get("deliverable") is None]

        rubric: list[dict] = []
        for item in local_must:
            rubric.append(_reid(dict(item), len(rubric) + 1, "must", chunk))
        for item in local_should[: max(0, RUBRIC_MAX - len(rubric))]:
            rubric.append(_reid(dict(item), len(rubric) + 1, "should", chunk))

        plans.append(
            {
                **passthrough,
                "goal": _part_goal(str(d.get("goal") or ""), index, total, chunk[0]),
                "deliverables": chunk,
                "rubric": rubric,
            }
        )
    return plans


def _reid(item: dict, number: int, gate: str, chunk: list[str]) -> dict:
    item["id"] = f"R{number:02d}"
    item["gate"] = gate
    item["requirement"] = str(item.get("requirement") or "交付物满足目标且可复现验收")
    item["weight"] = _clamp_weight(item.get("weight"))

    threshold = str(item.get("threshold") or "").strip().lower()
    if gate == "must":
        item["threshold"] = "all"
    else:
        item["threshold"] = threshold if SHOULD_THRESHOLD_RE.match(threshold) else DEFAULT_SHARE_THRESHOLD

    evidence = [x for x in _as_list(item.get("evidence")) if x in EVIDENCE_TYPES]
    if not evidence:
        judge = str(item.get("judge") or "review")
        item["judge"] = judge if judge in JUDGE_VALUES else "review"
        evidence = ["test_report"] if item["judge"] == "deterministic" else ["human_note"]
    item["evidence"] = evidence

    if gate == "must":
        item["deliverable"] = item.get("deliverable") if item.get("deliverable") in chunk else chunk[0]
    elif item.get("deliverable") not in chunk:
        item["deliverable"] = None
    return item


def _part_goal(goal: str, index: int, total: int, first: str) -> str:
    label = first.split(":", 1)[-1]
    tail = f"（第 {index}/{total} 部分：{label}）"
    room = max(GOAL_MAX - len(tail), GOAL_MIN)
    return f"{goal[:room]}{tail}"[:GOAL_MAX]


# ---------------------------------------------------------------- 计划确认卡
def confirm_card(d: dict) -> str:
    """表 70-3 第 3 轮的计划确认卡文案(纯 Markdown, 可直接贴进对话)。"""
    lines = ["## 计划确认卡", "", f"**目标**：{d.get('goal') or '（待补充）'}", "", "**交付物**"]
    deliverables = list(d.get("deliverables") or [])
    lines += [f"- {item}" for item in deliverables] or ["- （待补充）"]

    lines += ["", "**验收规则**"]
    rubric = list(d.get("rubric") or [])
    for item in rubric:
        tag = "[必过]" if item.get("gate") == "must" else "[计分]"
        evidence = "/".join(str(x) for x in item.get("evidence") or []) or "—"
        lines.append(
            f"- {tag} {item.get('id')} {item.get('requirement')}"
            f" · 判定 {item.get('judge')} · 证据 {evidence} · 阈值 {item.get('threshold')}"
        )
    if not rubric:
        lines.append("- （待补充）")

    budget = d.get("budget") or {}
    lines += [
        "",
        f"**预算**：Token {budget.get('token')} · 调用 {budget.get('calls')} 次 · 时长 {budget.get('minutes')} 分钟",
        f"**返工上限**：{d.get('max_rounds')} 轮",
        f"**危险动作审批**：{'、'.join(d.get('approvals') or []) or '无'}",
    ]

    clarifications = list(d.get("clarifications") or [])
    if clarifications:
        lines += ["", "**待澄清**"] + [f"- {q}" for q in clarifications]

    lines += ["", "确认无误请回复「确认」，需要调整请直接说明改动点。"]
    return "\n".join(lines)


# ---------------------------------------------------------------- 平台补签
def finalize(
    draft: dict,
    tenant_rule: dict,
    *,
    seq: int,
    now: datetime | None = None,
    entry: str = "trae-cn",
    secret: str | None = None,
) -> dict:
    """补齐平台字段并终审: normalize -> mint -> 补字段 -> sign -> validate。"""
    tenant = tenant_rule.get("tenant") if isinstance(tenant_rule, dict) else None
    if not tenant:
        raise ContractError(ErrorCode.E_UNKNOWN_TENANT, "租户未在白名单注册", field="tenant")

    normalized = normalize_draft(draft)
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    raw: dict = {
        "contract_id": mint_contract_id(seq, on=ref.date()),
        "tenant": tenant,
        "entry": entry,
        "goal": normalized["goal"],
        "deliverables": normalized["deliverables"],
        "rubric": normalized["rubric"],
        "constraints": normalized["constraints"],
        "budget": normalized["budget"],
        "deadline": _deadline(normalized.get("deadline"), normalized["budget"], ref),
        "max_rounds": normalized["max_rounds"],
        "approvals": normalized["approvals"],
        "signature": "",
        "signed_at": ref.isoformat(),
        "schema_version": "1.0",
    }
    raw["signature"] = sign(raw, secret=secret)
    validate(raw, tenant_rule, secret=secret, now=ref)
    return raw


def _deadline(value: object, budget: dict, ref: datetime) -> str:
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed > ref + DEADLINE_MIN_LEAD:
                return parsed.isoformat()
    minutes = max(int(budget["minutes"]), DEFAULT_DEADLINE_MINUTES)
    return (ref + timedelta(minutes=minutes)).isoformat()
