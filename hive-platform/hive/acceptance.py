# -*- coding: utf-8 -*-
"""第 71 章 表 71-1 第 4~9 步: 验收判定闭环 + 表 71-4 争议仲裁。

分工必须分清, 否则"核验"与"判定"会被混成一层:
- evidence_check.verify() 只做第 2~3 步(拉证据 / 校验哈希)与表 71-2 六项检查;
- 本模块做第 4~8 步(逐项判定 / must 汇总 / should 计分 / 引用核验 / 生成 verdict);
- 第 9 步落库与回调只依赖两个注入点(repo.save / callback), 不绑定具体存储。

三条纪律:
1. 无法判定一律记"证据不足"并判 fail, 不把"没证据"当"没问题";
2. must 不全过时跳过 should 计分(返回 None), 不给出漂亮但无意义的分数;
3. verdict 规则不符直接 ValueError 拒绝入库(表 71-1 步骤 8), 不静默降级。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from typing import Any, Protocol

from hive.errors import ErrorCode

# P1457: 验收 Token ≤ 任务总预算 15%, 验收并发上限与执行并发分开配置
ACCEPTANCE_BUDGET_SHARE = 0.15
# 表 71-1 步骤 9: 回调失败重试 3 次
CALLBACK_RETRIES = 3

VERDICTS: tuple[str, ...] = ("pass", "fail", "conditional")

# 证据项自报的失败结论: 只有显式失败才算不通过, 缺省/未知结论不据此判负
_FAILED_OUTCOMES: frozenset[str] = frozenset({"fail", "failed"})


class Repo(Protocol):
    """验收结果落库的最小写入面(对应 acceptance 表)。"""

    def save(self, record: Mapping[str, Any]) -> None: ...


# ---------------------------------------------------------------- 第 4~8 步
def judge_scores(contract: dict, pack: dict, *, verified: Iterable[str] | None = None) -> list[dict]:
    """表 71-1 步骤 4: 按 rubric 顺序逐条判定, 每条给结论与引用。

    判定只认"已核验证据"(verified 为 evidence_check.verify 通过项 ID):
    - 没有 kind 匹配的已核验证据 → fail, 理由"证据不足";
    - 匹配证据里有一条显式失败 → fail, 引用失败项;
    - 其余 → pass, 引用全部匹配项。
    """
    rules = _rubric_of(contract)
    items = _items_of(pack)
    allowed = {str(x) for x in verified} if verified is not None else {str(it.get("id")) for it in items}
    judged = [it for it in items if str(it.get("id")) in allowed]

    scores: list[dict] = []
    for rule in rules:
        required = {str(k) for k in (rule.get("evidence") or [])}
        matched = [it for it in judged if required and str(it.get("kind")) in required]
        if not matched:
            scores.append(_score(rule, "fail", "证据不足"))
            continue
        failed = [it for it in matched if str(it.get("outcome") or "").lower() in _FAILED_OUTCOMES]
        if failed:
            scores.append(_score(rule, "fail", "证据结论为失败", failed))
            continue
        scores.append(_score(rule, "pass", "证据支持", matched))
    return scores


def score_should(contract: dict, scores: list[dict]) -> float | None:
    """表 71-1 步骤 6: Σ通过权重 ÷ Σ权重; 缺项按未通过计入分母。

    must 未全过时直接返回 None —— 步骤 5 规定"不过 → fail(跳过 should)"。
    """
    results = _results_of(scores)
    must = [r for r in _rubric_of(contract) if str(r.get("gate")) == "must"]
    if any(results.get(str(r.get("id"))) != "pass" for r in must):
        return None

    should = [r for r in _rubric_of(contract) if str(r.get("gate")) == "should"]
    total = sum(_weight(r) for r in should)
    if not should or total <= 0:
        return None
    got = sum(_weight(r) for r in should if results.get(str(r.get("id"))) == "pass")
    return round(got / total, 4)


def verify_refs(scores: list[dict], verified_ids: Iterable[str]) -> list[dict]:
    """表 71-1 步骤 7: evidence_refs 必须真实存在; 悬空 → 判不通过。"""
    known = {str(x) for x in verified_ids}
    problems: list[dict] = []
    for score in scores:
        for ref in score.get("evidence_refs") or []:
            if str(ref) not in known:
                problems.append(
                    {
                        "id": str(score.get("id")),
                        "code": ErrorCode.E_EVIDENCE_GAP.value,
                        "detail": f"引用不存在: {ref}",
                    }
                )
    return problems


def make_verdict(
    contract: dict,
    verification: dict,
    scores: list[dict],
    *,
    should_score: float | None = None,
    ref_problems: list[dict] | None = None,
) -> dict:
    """表 71-1 步骤 8: pass / fail / conditional + 理由 + 返工单。

    判定顺序: 核验未过 / 引用悬空 / must 未过 → fail; 需人工复核 → conditional; 否则 pass。
    返回的记录可直接写 acceptance 表; 规则不符时抛 ValueError(拒绝入库)。
    """
    rules = _rubric_of(contract)
    verification = verification or {}
    ref_problems = ref_problems or []
    results = _results_of(scores or [])

    failed_must = [str(r.get("id")) for r in rules if str(r.get("gate")) == "must"
                   and results.get(str(r.get("id"))) != "pass"]
    failed_should = [str(r.get("id")) for r in rules if str(r.get("gate")) == "should"
                     and results.get(str(r.get("id"))) != "pass"]
    must_ok = not failed_must
    verification_ok = bool(verification.get("ok"))
    needs_human = bool(verification.get("needs_human"))

    reasons: list[str] = []
    if not verification_ok:
        reasons.append("证据核验未通过")
    if ref_problems:
        reasons.append(f"引用核验发现 {len(ref_problems)} 处悬空引用")
    if failed_must:
        reasons.append("must 未全过: " + "、".join(failed_must))

    if not verification_ok or ref_problems or not must_ok:
        verdict = "fail"
    elif needs_human:
        verdict = "conditional"
    else:
        verdict = "pass"
    if not reasons:
        reasons.append("must 全过且证据核验通过")

    record = {
        "contract_id": str(contract.get("contract_id") or ""),
        "verdict": verdict,
        "reason": "；".join(reasons),
        "reasons": reasons,
        "must_ok": must_ok,
        "verification_ok": verification_ok,
        "needs_human": needs_human,
        "should_score": should_score,
        "failed_must": failed_must,
        "failed_should": failed_should,
        "scores": list(scores or []),
        "ref_problems": list(ref_problems),
        "rework": _rework_of(scores or []) if verdict != "pass" else [],
    }
    _validate_verdict(record)
    return record


# ---------------------------------------------------------------- 第 9 步
def dispatch(
    record: dict,
    *,
    repo: Repo,
    callback: Callable[[dict], None] | None = None,
    retries: int = CALLBACK_RETRIES,
) -> dict:
    """表 71-1 步骤 9: 先落库再回调入口; 回调失败重试 ≤3 次且不阻塞入库。"""
    _validate_verdict(record)
    repo.save(record)
    if callback is None:
        return {"saved": True, "notified": False, "attempts": 0, "error": "未配置回调"}

    attempts = 0
    error = ""
    for _ in range(max(1, int(retries))):
        attempts += 1
        try:
            callback(record)
        except Exception as exc:  # noqa: BLE001 - 回调异常只记录, 不改写验收结论
            error = f"{type(exc).__name__}: {exc}"
            continue
        return {"saved": True, "notified": True, "attempts": attempts, "error": ""}
    return {"saved": True, "notified": False, "attempts": attempts, "error": error}


# ---------------------------------------------------------------- 预算与仲裁
def acceptance_budget(contract: dict, *, share: float = ACCEPTANCE_BUDGET_SHARE) -> int:
    """P1457: 验收 Token 上限 = 任务总预算 × 15%。"""
    budget = contract.get("budget") if isinstance(contract, dict) else None
    total = int((budget or {}).get("token") or 0) if isinstance(budget, dict) else 0
    if total <= 0:
        raise ValueError("契约缺少 token 预算, 无法计算验收预算")
    return int(total * share)


def check_acceptance_budget(contract: dict, used: int) -> dict[str, Any]:
    """超 15% 即须告警(验收只读证据, 不应重跑全量生成)。"""
    limit = acceptance_budget(contract)
    used = int(used)
    return {"limit": limit, "used": used, "over": used > limit}


class ArbitrationKind(StrEnum):
    """表 71-4 四情形。"""

    EXECUTOR_DISPUTE = "executor_dispute"       # TRAE 判 fail, 执行方认为误判
    HUMAN_OVERRIDE = "human_override"           # 人类推翻 TRAE 的 pass
    NOT_REPRODUCIBLE = "not_reproducible"       # 证据不可复现
    UNDECIDABLE_STANDARD = "undecidable_standard"  # 契约标准本身不可判定


ARBITRATION_RULES: dict[ArbitrationKind, dict[str, Any]] = {
    ArbitrationKind.EXECUTOR_DISPUTE: {
        "path": "平台复核证据 → 仍不通过则人工终裁",
        "deadline_hours": 4,
        "immediate": False,
        "ledger": "arbitration",
        "status": "reviewing",
    },
    ArbitrationKind.HUMAN_OVERRIDE: {
        "path": "人工 override(需原因 + 补偿措施)",
        "deadline_hours": 0,
        "immediate": True,
        "ledger": "override",
        "status": "overridden",
    },
    ArbitrationKind.NOT_REPRODUCIBLE: {
        "path": "暂停自动验收 → 人工复跑",
        "deadline_hours": 24,
        "immediate": False,
        "ledger": "defect",
        "status": "suspended",
    },
    ArbitrationKind.UNDECIDABLE_STANDARD: {
        "path": "回退契约段修正 rubric, 本轮作废",
        "deadline_hours": 0,
        "immediate": True,
        "ledger": "contract_fix",
        "status": "void",
    },
}


def arbitrate(
    kind: ArbitrationKind | str,
    *,
    reason: str = "",
    compensation: str = "",
    rule_id: str = "",
    recheck: bool | None = None,
) -> dict[str, Any]:
    """表 71-4: 只产出可入库的仲裁记录, 从不改写历史验收数据。

    - 执行方异议: recheck=True 表示复核后仍不通过 → 人工终裁; False → 推翻原判;
    - 人工 override: 必须同时写原因与补偿措施, 否则拒绝(第 8 条强制项);
    - 不可复现: 暂停自动验收, 挂缺陷单, 24 小时内人工复跑;
    - 标准不可判定: 必须指明 rule_id, 本轮作废并回退契约段修正 rubric。
    """
    try:
        kind = ArbitrationKind(kind)
    except ValueError:
        raise ValueError(f"未知仲裁情形: {kind}") from None

    rule = ARBITRATION_RULES[kind]
    record: dict[str, Any] = {
        "kind": kind.value,
        "path": rule["path"],
        "deadline_hours": rule["deadline_hours"],
        "immediate": rule["immediate"],
        "ledger": rule["ledger"],
        "status": rule["status"],
        "reason": str(reason or "").strip(),
        "compensation": str(compensation or "").strip(),
        "rule_id": str(rule_id or "").strip(),
    }

    if kind is ArbitrationKind.HUMAN_OVERRIDE:
        if not record["reason"] or not record["compensation"]:
            raise ValueError("人工 override 必须写原因与补偿措施")
        record["from_verdict"], record["to_verdict"] = "pass", "fail"
    elif kind is ArbitrationKind.EXECUTOR_DISPUTE:
        if recheck is True:
            record["status"], record["from_verdict"] = "human_final", "fail"
        elif recheck is False:
            record["status"], record["from_verdict"] = "overturned", "fail"
            record["to_verdict"] = "pass"
        else:
            record["status"] = "reviewing"
    elif kind is ArbitrationKind.UNDECIDABLE_STANDARD:
        if not record["rule_id"]:
            raise ValueError("契约标准不可判定必须指明 rule_id 以便回退修正")
        record["to_verdict"] = "void"
    else:  # NOT_REPRODUCIBLE
        record["to_verdict"] = "suspended"
    return record


# ---------------------------------------------------------------- 内部
def _validate_verdict(record: Mapping[str, Any]) -> None:
    """表 71-1 步骤 8「规则不符 → 拒绝入库」。"""
    verdict = str(record.get("verdict") or "")
    if verdict not in VERDICTS:
        raise ValueError(f"verdict 不合法: {verdict or '(空)'}")
    if verdict == "pass" and (
        not record.get("must_ok") or not record.get("verification_ok") or record.get("needs_human")
    ):
        raise ValueError("pass 必须同时满足 must 全过 + 证据核验通过 + 无需人工复核")


def _score(rule: dict, result: str, reason: str, evidence: list[dict] | None = None) -> dict:
    return {
        "id": str(rule.get("id") or ""),
        "requirement": str(rule.get("requirement") or ""),
        "gate": str(rule.get("gate") or ""),
        "judge": str(rule.get("judge") or ""),
        "result": result,
        "reason": reason,
        "evidence_refs": [str(it.get("id")) for it in (evidence or [])],
        "weight": _weight(rule),
    }


def _rework_of(scores: list[dict]) -> list[dict]:
    return [
        {
            "id": str(s.get("id") or ""),
            "requirement": str(s.get("requirement") or ""),
            "reason": str(s.get("reason") or ""),
        }
        for s in scores
        if str(s.get("result")) != "pass"
    ]


def _results_of(scores: list[dict]) -> dict[str, str]:
    return {str(s.get("id")): str(s.get("result") or "") for s in scores if isinstance(s, dict)}


def _weight(rule: Mapping[str, Any]) -> float:
    value = rule.get("weight", 1.0)
    try:
        return float(value) if value is not None else 1.0
    except (TypeError, ValueError):
        raise ValueError(f"weight 不合法: {value}") from None


def _rubric_of(contract: dict) -> list[dict]:
    if not isinstance(contract, dict):
        raise ValueError("契约必须是 JSON 对象")
    rubric = contract.get("rubric")
    if not isinstance(rubric, list) or not rubric:
        raise ValueError("契约 rubric 不能为空")
    rules = [r for r in rubric if isinstance(r, dict)]
    if len(rules) != len(rubric):
        raise ValueError("rubric 每一条都必须是 JSON 对象")
    return rules


def _items_of(pack: dict) -> list[dict]:
    if not isinstance(pack, dict):
        raise ValueError("证据包必须是 JSON 对象")
    items = pack.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("证据包 items 不能为空")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("证据项必须是 JSON 对象")
    return items
