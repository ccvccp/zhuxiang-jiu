# -*- coding: utf-8 -*-
"""Redis 黑板与事件流(第 58 章代码 58-1, 第 61 章表 61-3 状态机)。

三件事:
1. 事件流: 所有子任务状态变化写一条 `hive:blackboard` 流, 消费者按 ID 续读;
2. 状态机: 非法流转直接抛 E_STATUS_TRANSITION, 不允许"跳着走";
3. 双闸门: 单任务绝对上限(默认 90 万 Token / 80 次调用)与契约比例熔断叠加,
   谁先到谁先断。

约定: 本模块只依赖传入的 redis 客户端(便于测试注入假实现),
不自己建连接池, 也不读环境变量。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from hive.errors import ContractError, ErrorCode

STREAM_KEY = "hive:blackboard"
STREAM_MAXLEN = 5_000

STATUS_KEY = "hive:status:{task_id}"
LEDGER_KEY = "hive:ledger:{task_id}"
CLAIM_KEY = "hive:claim:{task_id}:{subtask}"

DEFAULT_CLAIM_TTL = 600
DEFAULT_TOKEN_CAP = 900_000
DEFAULT_CALLS_CAP = 80


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    REVIEWING = "reviewing"
    DONE = "done"
    FAILED = "failed"
    ABORTED = "aborted"


TERMINAL: frozenset[TaskStatus] = frozenset({TaskStatus.DONE, TaskStatus.ABORTED})

# 表 61-3: 只允许这些边; failed -> running 用于返工重试
TRANSITIONS: dict[TaskStatus, tuple[TaskStatus, ...]] = {
    TaskStatus.QUEUED: (TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.ABORTED),
    TaskStatus.RUNNING: (TaskStatus.REVIEWING, TaskStatus.FAILED, TaskStatus.ABORTED),
    TaskStatus.REVIEWING: (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.RUNNING),
    TaskStatus.DONE: (),
    TaskStatus.FAILED: (TaskStatus.RUNNING, TaskStatus.ABORTED),
    TaskStatus.ABORTED: (),
}


class GateAction(StrEnum):
    CONTINUE = "continue"
    WARN = "warn"
    FUSE = "fuse"


@dataclass(frozen=True)
class Ledger:
    token: int = 0
    calls: int = 0
    ms: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"token": self.token, "calls": self.calls, "ms": self.ms}


# ---------------------------------------------------------------- 状态机
def can_transition(src: TaskStatus | str, dst: TaskStatus | str) -> bool:
    try:
        return TaskStatus(dst) in TRANSITIONS[TaskStatus(src)]
    except (ValueError, KeyError):
        return False


def _decode(raw: dict) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else str(k)): (
            v.decode() if isinstance(v, bytes) else str(v)
        )
        for k, v in (raw or {}).items()
    }


def publish(
    redis_client,
    event: str,
    *,
    task_id: str,
    tenant: str = "",
    entry: str = "",
    subtask: str = "",
    **fields: Any,
) -> str:
    """追加一条事件; 返回事件 ID(供消费者续读)。"""
    payload: dict[str, str] = {
        "event": str(event),
        "task_id": str(task_id),
        "tenant": str(tenant),
        "entry": str(entry),
        "subtask": str(subtask),
    }
    payload.update({str(k): str(v) for k, v in fields.items() if v is not None})
    return str(
        redis_client.xadd(STREAM_KEY, payload, maxlen=STREAM_MAXLEN, approximate=True)
    )


def history(redis_client, *, count: int = 100, task_id: str = "") -> list[dict[str, str]]:
    """倒序读最近事件; 给定 task_id 时只保留该任务(小流量下够用)。"""
    rows = redis_client.xrevrange(STREAM_KEY, count=max(1, int(count)))
    out: list[dict[str, str]] = []
    for event_id, raw in rows:
        item = _decode(raw)
        item["id"] = event_id.decode() if isinstance(event_id, bytes) else str(event_id)
        if task_id and item.get("task_id") != task_id:
            continue
        out.append(item)
    return out


def set_status(
    redis_client,
    task_id: str,
    status: TaskStatus | str,
    *,
    reason: str = "",
    tenant: str = "",
    entry: str = "",
) -> dict[str, str]:
    """带校验的状态推进: 先读旧值 → 校验边 → 写新值 → 发事件。"""
    target = TaskStatus(status)
    key = STATUS_KEY.format(task_id=task_id)
    previous = redis_client.get(key)
    prev = TaskStatus(previous.decode() if isinstance(previous, bytes) else previous) if previous else None

    if prev is not None and prev == target:
        return {"task_id": task_id, "from": prev.value, "to": target.value, "changed": False}
    if prev is not None and not can_transition(prev, target):
        raise ContractError(
            ErrorCode.E_STATUS_TRANSITION,
            f"任务状态不允许从 {prev.value} 变为 {target.value}",
            field="status",
        )

    redis_client.set(key, target.value)
    publish(
        redis_client,
        "status",
        task_id=task_id,
        tenant=tenant,
        entry=entry,
        status=target.value,
        from_status=(prev.value if prev else ""),
        reason=reason,
    )
    return {
        "task_id": task_id,
        "from": prev.value if prev else "",
        "to": target.value,
        "changed": True,
    }


def get_status(redis_client, task_id: str) -> TaskStatus | None:
    raw = redis_client.get(STATUS_KEY.format(task_id=task_id))
    if raw is None:
        return None
    return TaskStatus(raw.decode() if isinstance(raw, bytes) else raw)


# ---------------------------------------------------------------- 抢占(防重复执行)
def claim(redis_client, task_id: str, subtask: str, *, owner: str = "", ttl: int = DEFAULT_CLAIM_TTL) -> bool:
    """SET NX 抢占子任务; 抢到返回 True, 已被别人持有返回 False。"""
    key = CLAIM_KEY.format(task_id=task_id, subtask=subtask)
    got = redis_client.set(key, owner or "worker", nx=True, ex=int(ttl))
    return bool(got)


def release(redis_client, task_id: str, subtask: str) -> None:
    redis_client.delete(CLAIM_KEY.format(task_id=task_id, subtask=subtask))


# ---------------------------------------------------------------- 用量账本
def ledger_add(
    redis_client, task_id: str, *, token: int = 0, calls: int = 0, ms: int = 0
) -> Ledger:
    key = LEDGER_KEY.format(task_id=task_id)
    if token:
        redis_client.hincrby(key, "token", int(token))
    if calls:
        redis_client.hincrby(key, "calls", int(calls))
    if ms:
        redis_client.hincrby(key, "ms", int(ms))
    return ledger_read(redis_client, task_id)


def ledger_read(redis_client, task_id: str) -> Ledger:
    raw = _decode(redis_client.hgetall(LEDGER_KEY.format(task_id=task_id)))
    return Ledger(
        token=int(raw.get("token", 0) or 0),
        calls=int(raw.get("calls", 0) or 0),
        ms=int(raw.get("ms", 0) or 0),
    )


# ---------------------------------------------------------------- 双闸门
def absolute_gate(
    token_used: int,
    calls_used: int,
    *,
    token_cap: int = DEFAULT_TOKEN_CAP,
    calls_cap: int = DEFAULT_CALLS_CAP,
    warn_ratio: float = 0.8,
) -> GateAction:
    """绝对上限: 到 100% 断, 到 80% 告警。"""
    token_ratio = (token_used / token_cap) if token_cap > 0 else 0.0
    calls_ratio = (calls_used / calls_cap) if calls_cap > 0 else 0.0
    if token_ratio >= 1.0 or calls_ratio >= 1.0:
        return GateAction.FUSE
    if token_ratio >= warn_ratio or calls_ratio >= warn_ratio:
        return GateAction.WARN
    return GateAction.CONTINUE


def gate_report(
    redis_client,
    task_id: str,
    *,
    token_cap: int = DEFAULT_TOKEN_CAP,
    calls_cap: int = DEFAULT_CALLS_CAP,
) -> dict[str, Any]:
    """给状态查询端点用的闸门快照。"""
    led = ledger_read(redis_client, task_id)
    action = absolute_gate(led.token, led.calls, token_cap=token_cap, calls_cap=calls_cap)
    return {
        "task_id": task_id,
        "status": (get_status(redis_client, task_id) or "").__str__(),
        "token_used": led.token,
        "token_cap": token_cap,
        "calls_used": led.calls,
        "calls_cap": calls_cap,
        "action": action.value,
    }
