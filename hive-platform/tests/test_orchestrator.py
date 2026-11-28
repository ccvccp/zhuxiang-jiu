# -*- coding: utf-8 -*-
"""第 58 章代码 58-2 编排层测试: DAG 分层 / 重试阶梯 / 预算熔断 / 层内并发。"""
from __future__ import annotations

import threading

import pytest

from hive import orchestrator as orch
from hive.orchestrator import (
    BUDGET_SPLIT,
    FUSED_REASON,
    MAX_RETRY,
    Subtask,
    aggregate,
    budget_split,
    escalate_human,
    parse_subtasks,
    refine,
    route_worker,
    run,
    share_budget,
    topo_layers,
)


def _st(sid: str, deps: tuple[str, ...] = (), verify: str = "pytest -q 退出码为 0") -> dict:
    return {"id": sid, "goal": f"完成 {sid}", "verify": verify, "deps": list(deps)}


def _ok(st, budget):  # noqa: ANN001 - 测试替身
    return {"ok": True, "tokens": 5}


def _verifier(st, out):  # noqa: ANN001 - 测试替身
    return {"ok": bool(out.get("ok")), "reason": str(out.get("reason") or "")}


# ---------------------------------------------------------------- 解析
def test_parse_rejects_missing_verify():
    with pytest.raises(ValueError) as exc:
        parse_subtasks([{"id": "s1", "goal": "做事"}])
    assert "subtask without verify: s1" in str(exc.value)


def test_parse_rejects_blank_id():
    with pytest.raises(ValueError) as exc:
        parse_subtasks([{"id": "  ", "goal": "做事", "verify": "v"}])
    assert "缺少 id" in str(exc.value)


def test_parse_rejects_duplicate_id():
    with pytest.raises(ValueError) as exc:
        parse_subtasks([_st("s1"), _st("s1")])
    assert "duplicate subtask id: s1" in str(exc.value)


def test_parse_accepts_objects_and_string_deps():
    items = parse_subtasks(
        [Subtask(id="s1", goal="a", verify="v"), {"id": "s2", "goal": "b", "verify": "v", "deps": "s1"}]
    )
    assert [st.id for st in items] == ["s1", "s2"]
    assert items[1].deps == ("s1",)
    assert items[1].schema == "" and items[1].tests == ()


# ---------------------------------------------------------------- DAG
def test_topo_independent_share_one_layer():
    layers = topo_layers([_st("s1"), _st("s2"), _st("s3")])
    assert [[st.id for st in layer] for layer in layers] == [["s1", "s2", "s3"]]


def test_topo_chain_becomes_layers():
    layers = topo_layers([_st("s1"), _st("s2", ("s1",)), _st("s3", ("s2",))])
    assert [[st.id for st in layer] for layer in layers] == [["s1"], ["s2"], ["s3"]]


def test_topo_keeps_input_order_within_layer():
    layers = topo_layers([_st("b"), _st("a"), _st("c")])
    assert [st.id for st in layers[0]] == ["b", "a", "c"]


def test_topo_unknown_dependency():
    with pytest.raises(ValueError) as exc:
        topo_layers([_st("s1", ("ghost",))])
    assert "unknown dependency: ghost" in str(exc.value)


def test_topo_cycle_is_rejected():
    with pytest.raises(ValueError) as exc:
        topo_layers([_st("s1", ("s2",)), _st("s2", ("s1",))])
    assert "dependency cycle" in str(exc.value)


def test_topo_self_dependency_is_rejected():
    with pytest.raises(ValueError) as exc:
        topo_layers([_st("s1", ("s1",))])
    assert "depends on itself" in str(exc.value)


# ---------------------------------------------------------------- 预算
def test_budget_split_shares_sum_to_total():
    assert budget_split(1_000) == {"execute": 700, "accept": 200, "retry": 100}
    assert sum(budget_split(999).values()) == 999
    assert BUDGET_SPLIT["execute"] == 0.70


def test_budget_split_zero_stays_zero():
    assert budget_split(0) == {"execute": 0, "accept": 0, "retry": 0}
    assert budget_split(-5) == {"execute": 0, "accept": 0, "retry": 0}


def test_share_budget_assigns_remainder_to_front():
    shares = share_budget([_st("s1"), _st("s2"), _st("s3")], 700)
    assert shares == {"s1": 234, "s2": 233, "s3": 233}
    assert sum(shares.values()) == 700


def test_share_budget_empty_cases():
    assert share_budget([], 700) == {}
    assert share_budget([_st("s1")], 0) == {}


# ---------------------------------------------------------------- 重试阶梯
def test_route_worker_climbs_and_saturates():
    st = Subtask(id="s1", goal="a", verify="v")
    assert route_worker(st, 0) == "small"
    assert route_worker(st, 1) == "large"
    assert route_worker(st, 2) == "large-strong"
    assert route_worker(st, 9) == "large-strong"
    assert route_worker(st, -3) == "small"


def test_route_worker_with_custom_ladder():
    st = Subtask(id="s1", goal="a", verify="v")
    assert route_worker(st, 5, ladder=("only",)) == "only"
    with pytest.raises(ValueError):
        route_worker(st, 0, ladder=())


def test_refine_keeps_verify_and_annotates_goal():
    st = Subtask(id="s1", goal="写接口", verify="pytest -q")
    out = refine(st, {"reason": "缺少错误码"}, 0)
    assert out.verify == "pytest -q"
    assert out.goal == "写接口（第 1 次返工：缺少错误码）"
    assert refine(st, {}, 1).goal.endswith("第 2 次返工：未通过校验）")


def test_escalate_marks_human_and_keeps_context():
    st = Subtask(id="s1", goal="写接口", verify="pytest -q")
    rec = escalate_human(st, attempts=3, reason="三测不过", output={"log": "x"})
    assert rec["needs_human"] is True
    assert rec["status"] == "escalated"
    assert rec["attempts"] == 3
    assert rec["verify"] == "pytest -q"
    assert rec["output"] == {"log": "x"}
    assert escalate_human(st, attempts=0)["reason"] == "重试耗尽仍未通过校验"


# ---------------------------------------------------------------- 汇总
def test_aggregate_counts():
    summary = aggregate(
        {"task_id": "t-1", "goal": "g"},
        [
            {"subtask_id": "s1", "status": "passed", "tokens": 10},
            {"subtask_id": "s2", "status": "escalated", "tokens": 4},
            {"subtask_id": "s3", "status": "aborted", "tokens": 0},
        ],
    )
    assert summary["status"] == "failed"
    assert (summary["total"], summary["passed"], summary["failed"], summary["aborted"]) == (3, 1, 1, 1)
    assert summary["tokens_used"] == 14
    assert summary["rework"] == ["s2"]


def test_aggregate_all_passed_is_done():
    summary = aggregate({"task_id": "t-1"}, [{"subtask_id": "s1", "status": "passed", "tokens": 0}])
    assert summary["status"] == "done" and summary["rework"] == []


# ---------------------------------------------------------------- 主流程
def test_run_passes_on_first_attempt():
    seen: list[tuple[str, int]] = []

    def worker(st, budget):  # noqa: ANN001
        seen.append((st.id, budget))
        return {"ok": True, "tokens": 7}

    out = run(
        {"task_id": "t-1", "goal": "g", "subtasks": [_st("s1")], "budget": {"token": 1000}},
        workers={"small": worker},
        verifier=_verifier,
    )
    assert out["status"] == "done"
    assert out["layers"] == [["s1"]]
    assert out["subtasks"][0]["tier"] == "small"
    assert out["subtasks"][0]["attempts"] == 1
    assert out["tokens_spent"] == 7
    assert out["exec_budget"] == 700
    assert seen == [("s1", 700)]


def test_run_retries_with_stronger_tier():
    tiers: list[str] = []

    def small(st, budget):  # noqa: ANN001
        tiers.append("small")
        return {"ok": False, "tokens": 10, "reason": "首版不合格"}

    def large(st, budget):  # noqa: ANN001
        tiers.append("large")
        return {"ok": True, "tokens": 20}

    out = run(
        {"subtasks": [_st("s1")]},
        workers={"small": small, "large": large},
        verifier=_verifier,
    )
    assert tiers == ["small", "large"]
    record = out["subtasks"][0]
    assert record["status"] == "passed"
    assert record["attempts"] == 2
    assert record["tier"] == "large"
    assert record["tokens"] == 30
    assert out["status"] == "done"


def test_run_escalates_after_retries_exhausted():
    def worker(st, budget):  # noqa: ANN001
        return {"ok": False, "tokens": 3, "reason": "始终不过"}

    out = run({"subtasks": [_st("s1")]}, workers={"small": worker}, verifier=_verifier)
    record = out["subtasks"][0]
    assert record["status"] == "escalated"
    assert record["needs_human"] is True
    assert record["attempts"] == MAX_RETRY
    assert record["tier"] == "large-strong"
    assert "始终不过" in record["reason"]
    assert out["status"] == "failed" and out["rework"] == ["s1"]


def test_run_fuses_budget_and_aborts_remaining_layers():
    def worker(st, budget):  # noqa: ANN001
        return {"ok": False, "tokens": 100, "reason": "烧光了"}

    out = run(
        {"subtasks": [_st("s1"), _st("s2", ("s1",))]},
        workers={"small": worker},
        verifier=_verifier,
        budget_token=100,  # 执行段 70, 一次就用超
    )
    first, second = out["subtasks"]
    assert first["status"] == "failed"
    assert first["reason"] == FUSED_REASON
    assert first["attempts"] == 1
    assert second["status"] == "aborted" and second["reason"] == FUSED_REASON
    assert out["status"] == "failed"


def test_run_runs_same_layer_concurrently():
    barrier = threading.Barrier(3, timeout=2)

    def worker(st, budget):  # noqa: ANN001
        barrier.wait()  # 顺序执行会在这里超时, 并发才能一起过闸
        return {"ok": True, "tokens": 1}

    out = run(
        {"subtasks": [_st("s1"), _st("s2"), _st("s3")]},
        workers={"small": worker},
        verifier=_verifier,
    )
    assert out["status"] == "done"
    assert out["total"] == 3


def test_run_respects_dependency_order():
    order: list[str] = []

    def worker(st, budget):  # noqa: ANN001
        order.append(st.id)
        return {"ok": True, "tokens": 0}

    out = run(
        {"subtasks": [_st("s2", ("s1",)), _st("s1")]},
        workers={"small": worker},
        verifier=_verifier,
    )
    assert order == ["s1", "s2"]
    assert out["layers"] == [["s1"], ["s2"]]


def test_run_max_parallel_one_forces_sequence():
    order: list[str] = []

    def worker(st, budget):  # noqa: ANN001
        order.append(st.id)
        return {"ok": True, "tokens": 0}

    run(
        {"subtasks": [_st("s1"), _st("s2")]},
        workers={"small": worker},
        verifier=_verifier,
        max_parallel=1,
    )
    assert order == ["s1", "s2"]


def test_run_missing_worker_raises():
    with pytest.raises(ValueError) as exc:
        run(
            {"subtasks": [_st("s1")]},
            workers={"small": _ok},
            verifier=_verifier,
            ladder=("large",),
        )
    assert "no worker for tier" in str(exc.value)


def test_run_verifier_exception_is_fail_closed():
    out = run(
        {"subtasks": [_st("s1")]},
        workers={"small": _ok},
        verifier=lambda st, o: (_ for _ in ()).throw(RuntimeError("校验器炸了")),
        max_retry=1,
    )
    record = out["subtasks"][0]
    assert record["status"] == "escalated"
    assert "verifier_RuntimeError" in record["reason"]
    assert out["status"] == "failed"


def test_run_worker_exception_counts_as_failed_attempt():
    def worker(st, budget):  # noqa: ANN001
        raise TimeoutError("upstream timeout")

    out = run({"subtasks": [_st("s1")]}, workers={"small": worker}, verifier=_verifier, max_retry=1)
    record = out["subtasks"][0]
    assert record["status"] == "escalated"
    assert record["reason"] == "TimeoutError"


def test_run_reports_tokens_to_ledger():
    calls: list[tuple[str, int]] = []

    out = run(
        {"subtasks": [_st("s1")]},
        workers={"small": lambda st, b: {"ok": True, "tokens": 42}},
        verifier=_verifier,
        ledger=lambda sid, tokens: calls.append((sid, tokens)),
    )
    assert calls == [("s1", 42)]
    assert out["tokens_spent"] == 42


def test_run_ledger_failure_does_not_block():
    def broken_ledger(sid, tokens):  # noqa: ANN001
        raise RuntimeError("计量后端不可用")

    out = run(
        {"subtasks": [_st("s1")]},
        workers={"small": lambda st, b: {"ok": True, "tokens": 1}},
        verifier=_verifier,
        ledger=broken_ledger,
    )
    assert out["status"] == "done"


def test_run_empty_plan_is_failed_not_done():
    out = run({"subtasks": []}, workers={"small": _ok}, verifier=_verifier)
    assert out["status"] == "failed"
    assert out["total"] == 0 and out["layers"] == []


def test_module_defaults_match_chapter_58():
    assert MAX_RETRY == 3
    assert orch.TIER_LADDER == ("small", "large", "large-strong")
