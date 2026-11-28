# -*- coding: utf-8 -*-
"""第 71 章: 证据核验与抽检复现(代码 71-1 的补全版)。

相对原示例的五处补全:
1. 抽样改为「证据 ID 哈希 + 公开种子」排序, 可用同一 seed 复算(表 71-3 要求);
   原示例 random.sample 无种子, 事后无法复核抽了哪些。
2. 分层抽样: 测试 / 审查 / 指标各占一份, 证据项 <10 时全检(表 71-3)。
3. 复现率低于 98% 记 E_NOT_REPRODUCIBLE 并转人工(表 71-2 第 6 项)。
4. 缺少可复现的确定性证据时 fail-closed, 不把"没东西可抽"当成 100% 通过。
5. 审计报告按表 71-5 六段落地, 每个契约一份。

仍然只做"核验", 不做判定: verdict 由验收段(表 71-1 第 4~8 步)产出。
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Protocol

from hive.contract_prompt import EVIDENCE_TYPES
from hive.errors import ErrorCode

# 表 71-3: 抽检比例 10%, 证据项 <10 时全检
SAMPLE_RATIO = 0.10
FULL_CHECK_BELOW = 10
# 表 71-2: 一致率 <98% → 升级人工
REPRODUCE_THRESHOLD = 0.98

# human_note 是人工复核记录, 不可重跑, 不进复现抽样(表 71-3「确定性证据优先复现」)
DETERMINISTIC_KINDS: frozenset[str] = frozenset(EVIDENCE_TYPES) - {"human_note"}

# 表 71-3 分层: 测试 / 审查 / 指标
_STRATA: tuple[tuple[str, ...], ...] = (
    ("test_report",),
    ("diff", "scan", "trace"),
    ("metric",),
)


class ArtifactStore(Protocol):
    """对象存储的最小读写面: 只要 can-HEAD 与 sha256 两个能力。"""

    def exists(self, ref: str) -> bool: ...

    def sha256(self, ref: str) -> str: ...


def verify(
    pack: dict,
    contract: dict,
    *,
    store: ArtifactStore,
    rerun: Callable[..., dict] | None = None,
    seed: str = "hive-acceptance",
) -> dict:
    """按表 71-2 六项检查 + 表 71-3 抽样复现。

    返回 ok / problems / checked / sample / reproduced / reproduce_rate / needs_human。
    任一环无法判定时按 fail-closed 处理(记问题并转人工), 不静默放行。
    """
    items = _items_of(pack)
    producers = _producers_of(contract)
    start, finish = _window_of(contract)

    problems: list[dict[str, str]] = []
    checked: list[dict] = []

    for item in items:
        item_id = str(item.get("id") or "")
        # 1) 存在性: 指针可解析
        if not store.exists(str(item.get("artifact") or "")):
            problems.append(_problem(item_id, ErrorCode.E_MISSING_ARTIFACT, "产物无法解析"))
            continue
        # 2) 完整性: sha256 与生产时记录一致
        actual = str(store.sha256(str(item["artifact"]))).lower()
        if actual != str(item.get("hash") or "").lower():
            problems.append(_problem(item_id, ErrorCode.E_HASH_MISMATCH, "指纹不一致, 视为篡改"))
            continue
        # 3) 生成者: 必须在本契约允许的执行者内
        if str(item.get("producer") or "") not in producers:
            problems.append(_problem(item_id, ErrorCode.E_BAD_PRODUCER, "越权产出"))
            continue
        # 4) 时间窗: 不允许事后补造
        created = _as_dt(item.get("created_at"))
        if created is None or not (start <= created <= finish):
            problems.append(
                _problem(item_id, ErrorCode.E_TIME_OUT_OF_WINDOW, "生成时间不在执行窗口内")
            )
            continue
        checked.append(item)

    # 5) 类型覆盖: must 要求的证据类型必须真实出现
    have = {str(it.get("kind")) for it in checked}
    for rule in _rubric_of(contract):
        if str(rule.get("gate")) != "must":
            continue
        required = {str(k) for k in (rule.get("evidence") or [])}
        if not (required & have):
            problems.append(
                _problem(str(rule.get("id") or ""), ErrorCode.E_EVIDENCE_GAP, "缺该 must 所需证据类型")
            )

    # 6) 抽检复现
    report = _reproduce(checked, contract, rerun=rerun, seed=seed)
    if report["failure"]:
        problems.append(_problem("", ErrorCode.E_NOT_REPRODUCIBLE, report["failure"]))

    needs_human = bool(problems) or report["rate"] < REPRODUCE_THRESHOLD
    return {
        "ok": not problems,
        "problems": problems,
        "checked": len(checked),
        "sample": report["sample"],
        "reproduced": report["reproduced"],
        "reproduce_rate": report["rate"],
        "sample_ids": report["ids"],
        "seed": seed,
        "needs_human": needs_human,
    }


def audit_report(
    contract: dict,
    result: dict,
    *,
    execution: Mapping[str, Any] | None = None,
    scores: list[dict] | None = None,
    rework: list[dict] | None = None,
    cost: Mapping[str, Any] | None = None,
) -> str:
    """按表 71-5 生成审计报告(每个契约一份), 全程只引用可复算字段。"""
    execution = execution or {}
    cost = cost or {}
    scores = scores or []

    must = [r for r in _rubric_of(contract) if str(r.get("gate")) == "must"]
    should = [r for r in _rubric_of(contract) if str(r.get("gate")) == "should"]
    must_ok = all(str(s.get("result")) == "pass" for s in scores if s.get("id") in _ids(must))
    # 验收段(表 71-1 第 4~8 步)给出 verdict 时以它为准, 否则按核验结果回退,
    # 避免同一份契约在审计报告与 acceptance 表里出现两种结论。
    explicit = str(result.get("verdict") or "")
    verdict = explicit or ("pass" if result.get("ok") and must_ok else "fail")
    if not explicit and result.get("needs_human"):
        verdict = "conditional"

    lines = [
        f"# 验收审计报告 {contract.get('contract_id') or '-'}",
        "",
        "## 一、契约摘要",
        f"- 租户 / 入口：{contract.get('tenant')} / {contract.get('entry')}",
        f"- 目标：{contract.get('goal')}",
        f"- 交付物（{len(contract.get('deliverables') or [])}）："
        + "、".join(str(d) for d in (contract.get("deliverables") or [])),
        f"- 验收规则：must {len(must)} 条 / should {len(should)} 条",
        "",
        "## 二、执行过程",
        f"- 子任务与工人：{execution.get('workers') or '-'}",
        f"- 耗时：{execution.get('duration_minutes', '-')} 分钟",
        f"- Token：{execution.get('token', '-')}",
        f"- 重试次数：{execution.get('retries', 0)}",
        "",
        "## 三、证据清单",
        f"- 通过核验：{result.get('checked', 0)} 项；问题：{len(result.get('problems') or [])} 项",
        f"- 抽检：{result.get('sample', 0)} 项（种子 {result.get('seed')}）",
        f"- 复现率：{result.get('reproduce_rate', 0):.2%}"
        f"（阈值 {REPRODUCE_THRESHOLD:.0%}）",
        "",
        "## 四、验收结论",
        f"- must 汇总：{'全过' if must_ok else '存在未通过项'}",
        f"- should 得分：{result.get('should_score', '-')}",
        f"- verdict：{verdict}",
    ]
    for problem in result.get("problems") or []:
        lines.append(f"- 问题 {problem.get('id') or '-'}：{problem.get('code')}（{problem.get('detail')}）")

    lines += ["", "## 五、返工记录"]
    if rework:
        for row in rework:
            lines.append(
                f"- 第 {row.get('round', '-')} 轮：{row.get('failed')} → 修复证据 {row.get('evidence', '-')}"
            )
    else:
        lines.append("- 无")

    lines += [
        "",
        "## 六、成本与异常",
        f"- 总 Token：{cost.get('token', '-')}（预算 {cost.get('budget', '-')}）",
        f"- 超预算：{cost.get('over_budget', False)}",
        f"- 熔断 / 降级：{cost.get('fuse', '-')} / {cost.get('degrade', '-')}",
        "",
        f"> 复现率与验收误判率是一等指标：低于 {REPRODUCE_THRESHOLD:.0%} 一律转人工复核。",
    ]
    return "\n".join(lines)


def pack_fingerprint(pack: dict) -> str:
    """证据包指纹: 用于确认"冻结后未被改写"(表 71-1 步骤 1)。"""
    import json

    body = json.dumps(pack, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 内部
def _reproduce(
    checked: list[dict],
    contract: dict,
    *,
    rerun: Callable[..., dict] | None,
    seed: str,
) -> dict:
    pool = [it for it in checked if str(it.get("kind")) in DETERMINISTIC_KINDS]
    if not pool:
        # fail-closed: 没有可复现证据 ≠ 100% 可信
        return {"sample": 0, "reproduced": 0, "rate": 0.0, "ids": [],
                "failure": "没有可复现的确定性证据"}

    picked = _sample(pool, len(checked), seed)
    if rerun is None:
        return {"sample": len(picked), "reproduced": 0, "rate": 0.0,
                "ids": [str(it.get("id")) for it in picked], "failure": "未提供复现器"}

    reproduced = 0
    for item in picked:
        try:
            outcome = rerun(item=item, contract=contract)
        except Exception:  # noqa: BLE001 - 复现器异常即视为不可复现, 不掩盖
            continue
        if isinstance(outcome, dict) and outcome.get("same_result") is True:
            reproduced += 1

    rate = reproduced / len(picked)
    failure = "" if rate >= REPRODUCE_THRESHOLD else f"复现率 {rate:.2%} 低于 {REPRODUCE_THRESHOLD:.0%}"
    return {
        "sample": len(picked),
        "reproduced": reproduced,
        "rate": rate,
        "ids": [str(it.get("id")) for it in picked],
        "failure": failure,
    }


def _sample(pool: list[dict], checked_total: int, seed: str) -> list[dict]:
    """哈希排序 + 分层取样的确定性抽样。"""
    ordered = sorted(pool, key=lambda it: _order_key(str(it.get("id")), seed))
    if checked_total < FULL_CHECK_BELOW:
        return ordered

    target = max(1, round(checked_total * SAMPLE_RATIO))
    picked: list[dict] = []
    for kinds in _STRATA:
        quota = max(1, round(target / len(_STRATA)))
        for item in ordered:
            if len(picked) >= target or quota <= 0:
                break
            if str(item.get("kind")) in kinds and item not in picked:
                picked.append(item)
                quota -= 1
    for item in ordered:  # 某一层不足时用其余同序补齐
        if len(picked) >= target:
            break
        if item not in picked:
            picked.append(item)
    return picked


def _order_key(item_id: str, seed: str) -> str:
    return hashlib.sha256(f"{seed}:{item_id}".encode("utf-8")).hexdigest()


def _problem(item_id: str, code: ErrorCode, detail: str) -> dict[str, str]:
    return {"id": item_id, "code": code.value, "detail": detail}


def _items_of(pack: dict) -> list[dict]:
    if not isinstance(pack, dict):
        raise ValueError("证据包必须是 JSON 对象")
    items = pack.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("证据包 items 不能为空")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("证据项必须是 JSON 对象")
        if str(item.get("kind")) not in EVIDENCE_TYPES:
            raise ValueError(f"证据类型未知: {item.get('kind')}")
    return items


def _producers_of(contract: dict) -> set[str]:
    if not isinstance(contract, dict):
        raise ValueError("契约必须是 JSON 对象")
    producers = contract.get("allowed_producers")
    if not isinstance(producers, list) or not producers:
        # 没有允许集合就无法判断越权, 按 fail-closed 直接拒绝核验
        raise ValueError("契约缺少 allowed_producers")
    return {str(p) for p in producers}


def _window_of(contract: dict) -> tuple[datetime, datetime]:
    start = _as_dt(contract.get("started_at"))
    finish = _as_dt(contract.get("finished_at"))
    if start is None or finish is None or start > finish:
        raise ValueError("契约执行窗口缺失或非法")
    return start, finish


def _rubric_of(contract: dict) -> list[dict]:
    rubric = contract.get("rubric")
    return [r for r in rubric if isinstance(r, dict)] if isinstance(rubric, list) else []


def _ids(rules: list[dict]) -> set[str]:
    return {str(r.get("id")) for r in rules}


def _as_dt(value: object) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
