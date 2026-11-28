# -*- coding: utf-8 -*-
"""第 58/61 章黑板: 事件流 / 状态机 / 子任务互斥 / 绝对闸门账本。"""
from __future__ import annotations

import pytest

from hive import blackboard as bb
from hive.errors import ContractError, ErrorCode
from fake_redis import FakeRedis


@pytest.fixture
def redis_client() -> FakeRedis:
    return FakeRedis()


def test_transition_matrix():
    assert bb.can_transition("queued", "running") is True
    assert bb.can_transition("running", "reviewing") is True
    assert bb.can_transition("reviewing", "done") is True
    assert bb.can_transition("reviewing", "running") is True      # 返工
    assert bb.can_transition("done", "running") is False          # 终态不可复活
    assert bb.can_transition("aborted", "queued") is False
    assert bb.can_transition("queued", "done") is False           # 不可跳过执行


def test_publish_returns_event_id_and_history_reads_back(redis_client):
    event_id = bb.publish(redis_client, "task.created", task_id="t1", tenant="zxjiu", entry="trae-cn")
    assert isinstance(event_id, str) and event_id
    rows = bb.history(redis_client, count=10, task_id="t1")
    assert len(rows) == 1
    assert rows[0].get("task_id") == "t1"


def test_history_filters_by_task(redis_client):
    bb.publish(redis_client, "a", task_id="t1")
    bb.publish(redis_client, "b", task_id="t2")
    bb.publish(redis_client, "c", task_id="t1")
    assert len(bb.history(redis_client, count=10, task_id="t1")) == 2
    assert len(bb.history(redis_client, count=10)) == 3


def test_set_status_tracks_current_state(redis_client):
    bb.set_status(redis_client, "t1", "queued")
    assert bb.get_status(redis_client, "t1") is bb.TaskStatus.QUEUED
    bb.set_status(redis_client, "t1", "running")
    assert bb.get_status(redis_client, "t1") is bb.TaskStatus.RUNNING
    assert bb.get_status(redis_client, "nope") is None


def test_illegal_transition_raises(redis_client):
    bb.set_status(redis_client, "t1", "queued")
    bb.set_status(redis_client, "t1", "running")
    bb.set_status(redis_client, "t1", "reviewing")
    bb.set_status(redis_client, "t1", "done")
    with pytest.raises(ContractError) as exc:
        bb.set_status(redis_client, "t1", "running")
    assert exc.value.code is ErrorCode.E_STATUS_TRANSITION


def test_same_status_is_idempotent(redis_client):
    bb.set_status(redis_client, "t1", "queued")
    report = bb.set_status(redis_client, "t1", "queued")
    assert bb.get_status(redis_client, "t1") is bb.TaskStatus.QUEUED
    assert report.get("changed") is False


def test_claim_is_exclusive_then_released(redis_client):
    assert bb.claim(redis_client, "t1", "s1", owner="w1") is True
    assert bb.claim(redis_client, "t1", "s1", owner="w2") is False
    bb.release(redis_client, "t1", "s1")
    assert bb.claim(redis_client, "t1", "s1", owner="w2") is True


def test_ledger_accumulates(redis_client):
    bb.ledger_add(redis_client, "t1", token=100, calls=1, ms=500)
    bb.ledger_add(redis_client, "t1", token=50, calls=2, ms=250)
    ledger = bb.ledger_read(redis_client, "t1")
    assert (ledger.token, ledger.calls, ledger.ms) == (150, 3, 750)
    assert ledger.as_dict() == {"token": 150, "calls": 3, "ms": 750}


def test_absolute_gate_thresholds():
    assert bb.absolute_gate(0, 0) is bb.GateAction.CONTINUE
    assert bb.absolute_gate(720_000, 10) is bb.GateAction.WARN
    assert bb.absolute_gate(900_000, 0) is bb.GateAction.FUSE
    assert bb.absolute_gate(0, 80) is bb.GateAction.FUSE


def test_gate_report_uses_ledger(redis_client):
    bb.ledger_add(redis_client, "t1", token=900_000, calls=80)
    report = bb.gate_report(redis_client, "t1", token_cap=900_000, calls_cap=80)
    assert report["action"] == bb.GateAction.FUSE.value or report["action"] is bb.GateAction.FUSE
    assert report["token_used"] == 900_000
    assert report["calls_used"] == 80
