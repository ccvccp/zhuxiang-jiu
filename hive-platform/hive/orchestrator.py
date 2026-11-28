# -*- coding: utf-8 -*-
"""第 58 章代码 58-2: 执行编排(纯 Python 版, 不引入 asyncio 依赖)。

三件事:
1. DAG 分层: 无依赖的子任务压在同一层并发跑, 有依赖的按层串行(铁律 A8);
2. 重试阶梯: 每次失败先细化描述再换更强工人, 最多 3 次, 耗尽转人工(表 58-3);
3. 预算预分配: 执行 70% + 验收 20% + 重试 10%, 执行段花完即熔断不再起新尝试。

两条纪律:
- 每个子任务必须声明 verify, 缺失直接拒绝执行(铁律 A7), 不允许"先跑完再想怎么验";
- 编排层只依赖注入的 workers / verifier, 不自己发请求、不读环境变量、不落库。
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from typing import Any, Protocol

# 表 58-3: 同一子任务最多 3 次尝试, 之后转人工并保留现场
MAX_RETRY = 3
# P1231: 预算按「执行 70% + 验收 20% + 重试 10%」预分配
BUDGET_SPLIT: dict[str, float] = {"execute": 0.70, "accept": 0.20, "retry": 0.10}
# 重试阶梯: 第 1 次用默认档, 之后逐级上探到更强档
TIER_LADDER: tuple[str, ...] = ("small", "large", "large-strong")

FUSED_REASON = "budget_fused"


class Worker(Protocol):
    """执行方最小接口: 吃子任务与本次可花预算, 吐输出(含 tokens 用量)。"""

    def __call__(self, subtask: "Subtask", budget: int) -> dict[str, Any]: ...


class Verifier(Protocol):
    """校验方最小接口: 吐 {"ok": bool, "reason": str}。"""

    def __call__(self, subtask: "Subtask", output: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Subtask:
    """一个可独立执行与独立验收的最小单元。"""

    id: str
    goal: str
    verify: str
    deps: tuple[str, ...] = ()
    budget_token: int = 0
    schema: str = ""
    tests: tuple[str, ...] = ()


# ---------------------------------------------------------------- 解析
def _as_subtask(item: Subtask | Mapping[str, Any]) -> Subtask:
    if isinstance(item, Subtask):
        return item
    if not isinstance(item, Mapping):
        raise ValueError(f"子任务必须是对象: {type(item).__name__}")
    sid = str(item.get("id") or "").strip()
    if not sid:
        raise ValueError("子任务缺少 id")
    verify = str(item.get("verify") or "").strip()
    # 铁律 A7: 不可验证的子任务不进编排
    if not verify:
        raise ValueError(f"subtask without verify: {sid}")
    deps = item.get("deps") or ()
    if isinstance(deps, str):
        deps = (deps,)
    tests = item.get("tests") or ()
    if isinstance(tests, str):
        tests = (tests,)
    return Subtask(
        id=sid,
        goal=str(item.get("goal") or "").strip(),
        verify=verify,
        deps=tuple(str(d).strip() for d in deps if str(d).strip()),
        budget_token=int(item.get("budget_token") or 0),
        schema=str(item.get("schema") or ""),
        tests=tuple(str(t) for t in tests),
    )


def parse_subtasks(items: Iterable[Subtask | Mapping[str, Any]]) -> list[Subtask]:
    """统一成 Subtask 列表; 空 id / 缺 verify / 重复 id 一律拒绝。"""
    parsed: list[Subtask] = []
    seen: set[str] = set()
    for item in items or ():
        st = _as_subtask(item)
        if st.id in seen:
            raise ValueError(f"duplicate subtask id: {st.id}")
        seen.add(st.id)
        parsed.append(st)
    return parsed


# ---------------------------------------------------------------- DAG
def topo_layers(subtasks: Sequence[Subtask | Mapping[str, Any]]) -> list[list[Subtask]]:
    """按依赖分层; 层内互不依赖(可并发), 层间串行。

    未知依赖与依赖环都在这里暴露, 不把死锁留到运行时。
    """
    items = parse_subtasks(subtasks)
    known = {st.id for st in items}
    for st in items:
        for dep in st.deps:
            if dep not in known:
                raise ValueError(f"unknown dependency: {dep} (subtask {st.id})")
        if st.id in st.deps:
            raise ValueError(f"subtask depends on itself: {st.id}")

    layers: list[list[Subtask]] = []
    done: set[str] = set()
    pending = list(items)
    while pending:
        layer = [st for st in pending if all(dep in done for dep in st.deps)]
        if not layer:
            stuck = ", ".join(sorted(st.id for st in pending))
            raise ValueError(f"subtask dependency cycle: {stuck}")
        layers.append(layer)
        done.update(st.id for st in layer)
        pending = [st for st in pending if st.id not in done]
    return layers


# ---------------------------------------------------------------- 预算
def budget_split(total: int) -> dict[str, int]:
    """总预算切成执行 / 验收 / 重试三段; 余数归重试段, 保证三段相加等于总额。"""
    total = max(0, int(total))
    execute = int(total * BUDGET_SPLIT["execute"])
    accept = int(total * BUDGET_SPLIT["accept"])
    return {"execute": execute, "accept": accept, "retry": total - execute - accept}


def share_budget(
    subtasks: Sequence[Subtask | Mapping[str, Any]], execute_tokens: int
) -> dict[str, int]:
    """执行段预算均摊到子任务; 余数从前向后分配, 合计严格等于执行段。"""
    items = parse_subtasks(subtasks)
    if not items or int(execute_tokens) <= 0:
        return {}
    base, extra = divmod(int(execute_tokens), len(items))
    return {st.id: base + (1 if i < extra else 0) for i, st in enumerate(items)}


# ---------------------------------------------------------------- 重试阶梯
def route_worker(
    subtask: Subtask, attempt: int, *, ladder: Sequence[str] = TIER_LADDER
) -> str:
    """第 attempt 次尝试用哪一档工人: 越往后越强, 到顶就停在最强档。"""
    if not ladder:
        raise ValueError("工人档位阶梯为空")
    return ladder[min(max(0, int(attempt)), len(ladder) - 1)]


def refine(subtask: Subtask, outcome: Mapping[str, Any], attempt: int) -> Subtask:
    """把失败原因写回目标描述再交给下一档工人, 不丢掉原有 verify。"""
    reason = str((outcome or {}).get("reason") or "").strip() or "未通过校验"
    goal = f"{subtask.goal}（第 {int(attempt) + 1} 次返工：{reason}）"
    return replace(subtask, goal=goal)


def escalate_human(
    subtask: Subtask, *, attempts: int, reason: str = "", output: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """表 58-3 末级: 转人工并保留现场(目标 / 校验口径 / 最后一次输出)。"""
    return {
        "subtask_id": subtask.id,
        "status": "escalated",
        "needs_human": True,
        "attempts": int(attempts),
        "reason": str(reason or "").strip() or "重试耗尽仍未通过校验",
        "goal": subtask.goal,
        "verify": subtask.verify,
        "output": dict(output or {}),
        "tokens": 0,
    }


# ---------------------------------------------------------------- 汇总
def aggregate(task: Mapping[str, Any], results: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """全部通过才算 done; 有任何未通过即 failed, 并把返工单带回调用方。"""
    rows = [dict(r) for r in results or ()]
    passed = [r for r in rows if r.get("status") == "passed"]
    failed = [r for r in rows if r.get("status") in {"failed", "escalated"}]
    aborted = [r for r in rows if r.get("status") == "aborted"]
    return {
        "task_id": str((task or {}).get("task_id") or ""),
        "goal": str((task or {}).get("goal") or ""),
        "status": "done" if rows and len(passed) == len(rows) else "failed",
        "total": len(rows),
        "passed": len(passed),
        "failed": len(failed),
        "aborted": len(aborted),
        "tokens_used": sum(int(r.get("tokens") or 0) for r in rows),
        "rework": [r.get("subtask_id") for r in failed],
    }


def _pick_worker(workers: Mapping[str, Worker], tier: str, ladder: Sequence[str]) -> Worker:
    """档位缺失时向下取最强可用档; 一档都没有就报错(不静默降级)。"""
    if tier in workers:
        return workers[tier]
    for name in reversed(list(ladder)):
        if name in workers:
            return workers[name]
    raise ValueError(f"no worker for tier: {tier}")


# ---------------------------------------------------------------- 主编排
def run(
    task: Mapping[str, Any],
    *,
    workers: Mapping[str, Worker],
    verifier: Verifier,
    ladder: Sequence[str] = TIER_LADDER,
    max_retry: int = MAX_RETRY,
    budget_token: int | None = None,
    ledger: Callable[[str, int], None] | None = None,
    max_parallel: int | None = None,
) -> dict[str, Any]:
    """按 DAG 分层跑完整任务; 返回 aggregate 结论 + 逐子任务明细。

    - 层内并发用线程池, 层间串行, 保证依赖顺序；
    - 每次尝试前查执行段预算, 花完即把该子任务判 budget_fused 并跳过后继层；
    - worker / verifier 抛异常按「本次尝试未通过」处理, 只记异常类型不记堆栈。
    """
    data = dict(task or {})
    subtasks = parse_subtasks(data.get("subtasks") or [])
    layers = topo_layers(subtasks)

    total = int(budget_token if budget_token is not None else (data.get("budget") or {}).get("token") or 0)
    exec_tokens = budget_split(total)["execute"] if total > 0 else 0
    shares = share_budget(subtasks, exec_tokens)

    spent = [0]
    lock = threading.Lock()
    results: dict[str, dict[str, Any]] = {}

    def fused() -> bool:
        with lock:
            return exec_tokens > 0 and spent[0] >= exec_tokens

    def run_one(st: Subtask) -> dict[str, Any]:
        attempts = 0
        used = 0
        last: dict[str, Any] = {}
        for attempt in range(max(1, int(max_retry))):
            if fused():
                return {
                    "subtask_id": st.id,
                    "status": "failed",
                    "needs_human": True,
                    "attempts": attempts,
                    "reason": FUSED_REASON,
                    "tier": "",
                    "tokens": used,
                    "output": last,
                }
            tier = route_worker(st, attempt, ladder=ladder)
            worker = _pick_worker(workers, tier, ladder)
            attempts += 1
            try:
                out = dict(worker(st, int(shares.get(st.id, 0))) or {})
            except Exception as exc:  # noqa: BLE001 - 工人崩了算本次未通过, 不进堆栈
                out = {"ok": False, "reason": f"{type(exc).__name__}"}

            tokens = int(out.get("tokens") or 0)
            used += tokens
            with lock:
                spent[0] += tokens
            if ledger is not None:
                try:
                    ledger(st.id, tokens)
                except Exception:  # noqa: BLE001 - 计量失败不阻断执行
                    pass

            try:
                verdict = dict(verifier(st, out) or {})
            except Exception as exc:  # noqa: BLE001 - 校验器异常按未通过(fail-closed)
                verdict = {"ok": False, "reason": f"verifier_{type(exc).__name__}"}

            if verdict.get("ok"):
                return {
                    "subtask_id": st.id,
                    "status": "passed",
                    "needs_human": False,
                    "attempts": attempts,
                    "reason": str(verdict.get("reason") or ""),
                    "tier": tier,
                    "tokens": used,
                    "output": out,
                }

            last = dict(out)
            last["reason"] = str(verdict.get("reason") or out.get("reason") or "")
            if attempt + 1 < int(max_retry):
                st = refine(st, verdict, attempt)

        record = escalate_human(st, attempts=attempts, reason=str(last.get("reason") or ""), output=last)
        record.update({"tier": route_worker(st, attempts - 1, ladder=ladder), "tokens": used})
        return record

    for index, layer in enumerate(layers):
        if len(layer) == 1 or (max_parallel is not None and int(max_parallel) <= 1):
            for st in layer:
                results[st.id] = run_one(st)
        else:
            limit = len(layer) if max_parallel is None else max(1, min(int(max_parallel), len(layer)))
            with ThreadPoolExecutor(max_workers=limit) as pool:
                futures = {pool.submit(run_one, st): st for st in layer}
                for future in as_completed(futures):
                    results[futures[future].id] = future.result()

        if any(r.get("reason") == FUSED_REASON for r in results.values()):
            # 熔断直接终止: 未开始的层不再起跑, 统一记 aborted 待人工
            for rest in layers[index + 1 :]:
                for st in rest:
                    results[st.id] = {
                        "subtask_id": st.id,
                        "status": "aborted",
                        "needs_human": True,
                        "attempts": 0,
                        "reason": FUSED_REASON,
                        "tier": "",
                        "tokens": 0,
                        "output": {},
                    }
            break

    ordered = [results[st.id] for st in subtasks if st.id in results]
    summary = aggregate(data, ordered)
    summary.update(
        {
            "layers": [[st.id for st in layer] for layer in layers],
            "subtasks": ordered,
            "exec_budget": exec_tokens,
            "tokens_spent": spent[0],
        }
    )
    return summary
