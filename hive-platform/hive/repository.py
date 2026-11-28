# -*- coding: utf-8 -*-
"""第 58/71 章持久层: 契约 / 任务 / 计量 / 黑板 / 验收 的 PostgreSQL 写入面。

四条纪律:
1. 全部占位符 + 参数绑定(安全硬规则第 5 条), 本模块不出现任何 SQL 字符串拼接;
2. 连接由调用方注入(psycopg 连接, row_factory=dict_row), 本模块不建池、不读环境变量;
3. 只承担"落库", 业务判断留在 validator / acceptance / evidence_check;
4. jsonb 统一 json.dumps(ensure_ascii=False) 后绑定, 不让驱动猜类型。

契约编号铸造用事务级 advisory lock + 当日计数, 避免并发下重号。
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from typing import Any, Protocol

from hive.errors import ContractError, ErrorCode

# 表 69-1: 契约编号 c-YYYYMMDD-NNNN
_ID_PREFIX = "c-"
_ID_LOCK_NS = "hive:contract-seq"


class Cursor(Protocol):
    def execute(self, sql: str, params: Sequence[Any] | None = ...) -> Any: ...

    def fetchone(self) -> Any: ...

    def fetchall(self) -> Any: ...


class Connection(Protocol):
    def cursor(self) -> Any: ...

    def commit(self) -> None: ...


class Repository:
    """所有写入都走这里, 便于统一审计与替换存储。"""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------ 契约
    def alloc_contract_id(self, day: date | None = None) -> str:
        """当日序号铸造; 事务级锁保证并发不重号。"""
        stamp = (day or datetime.now(timezone.utc).date()).strftime("%Y%m%d")
        with self.conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_ID_LOCK_NS + stamp,))
            cur.execute(
                "SELECT count(*) AS n FROM contract WHERE contract_id LIKE %s",
                (f"{_ID_PREFIX}{stamp}-%",),
            )
            row = cur.fetchone() or {}
            used = int(row.get("n") or 0)
        return f"{_ID_PREFIX}{stamp}-{used + 1:04d}"

    def insert_contract(self, contract: Mapping[str, Any]) -> None:
        budget = contract.get("budget") or {}
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO contract (
                    contract_id, tenant, entry, goal, deliverables, rubric, constraints,
                    budget_token, budget_calls, budget_minutes, deadline, max_rounds,
                    approvals, signature, signed_at, schema_version, status
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
                ON CONFLICT (contract_id) DO NOTHING
                """,
                (
                    contract["contract_id"],
                    contract["tenant"],
                    contract["entry"],
                    contract["goal"],
                    _json(contract.get("deliverables")),
                    _json(contract.get("rubric")),
                    _json(contract.get("constraints")),
                    int(budget.get("token") or 0),
                    int(budget.get("calls") or 0),
                    int(budget.get("minutes") or 0),
                    contract["deadline"],
                    int(contract.get("max_rounds") or 2),
                    _json(contract.get("approvals")),
                    contract["signature"],
                    contract["signed_at"],
                    contract.get("schema_version") or "1.0",
                    "accepted",
                ),
            )
        self.conn.commit()

    def fetch_contract(self, contract_id: str) -> dict[str, Any] | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM contract WHERE contract_id = %s", (contract_id,))
            row = cur.fetchone()
        return dict(row) if row else None

    def set_contract_status(self, contract_id: str, status: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE contract SET status = %s, updated_at = now() WHERE contract_id = %s",
                (status, contract_id),
            )
        self.conn.commit()

    def update_contract(self, contract: Mapping[str, Any]) -> None:
        """amend 落库: 只覆盖可变更字段, 编号/租户/入口/目标保持原值。"""
        budget = contract.get("budget") or {}
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE contract
                   SET deliverables = %s,
                       rubric = %s,
                       constraints = %s,
                       budget_token = %s,
                       budget_calls = %s,
                       budget_minutes = %s,
                       deadline = %s,
                       max_rounds = %s,
                       approvals = %s,
                       signature = %s,
                       signed_at = %s,
                       updated_at = now()
                 WHERE contract_id = %s
                """,
                (
                    _json(contract.get("deliverables")),
                    _json(contract.get("rubric")),
                    _json(contract.get("constraints")),
                    int(budget.get("token") or 0),
                    int(budget.get("calls") or 0),
                    int(budget.get("minutes") or 0),
                    contract["deadline"],
                    int(contract.get("max_rounds") or 2),
                    _json(contract.get("approvals")),
                    contract["signature"],
                    contract["signed_at"],
                    contract["contract_id"],
                ),
            )
        self.conn.commit()

    # ------------------------------------------------------------ 任务轨迹
    def insert_task(
        self,
        task_id: str,
        contract_id: str,
        *,
        tenant: str,
        entry: str,
        sla_level: str = "P2",
    ) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO task_trace (task_id, contract_id, tenant, entry, status, sla_level)
                VALUES (%s, %s, %s, %s, 'queued', %s)
                ON CONFLICT (task_id) DO NOTHING
                """,
                (task_id, contract_id, tenant, entry, sla_level),
            )
        self.conn.commit()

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
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE task_trace
                   SET status = %s,
                       total_tokens = total_tokens + %s,
                       elapsed_ms = elapsed_ms + %s,
                       degrade_count = degrade_count + %s,
                       finished_at = CASE WHEN %s THEN now() ELSE finished_at END
                 WHERE task_id = %s
                """,
                (status, int(tokens), int(elapsed_ms), int(degrade_delta), bool(finished), task_id),
            )
        self.conn.commit()

    def fetch_task(self, task_id: str) -> dict[str, Any] | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM task_trace WHERE task_id = %s", (task_id,))
            row = cur.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ 计量
    def insert_llm_call(
        self,
        task_id: str,
        model: str,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cache_hit: bool = False,
        cache_hit_token: int = 0,
        cache_reason: str | None = None,
        route_tier: str | None = None,
        route_conf: float | None = None,
        route_reason: str | None = None,
        retry_count: int = 0,
    ) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO llm_call (
                    task_id, model, prompt_tokens, completion_tokens, cache_hit_token,
                    cache_hit, cache_reason, route_tier, route_conf, route_reason, retry_count
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    task_id,
                    model,
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(cache_hit_token),
                    bool(cache_hit),
                    cache_reason,
                    route_tier,
                    route_conf,
                    route_reason,
                    int(retry_count),
                ),
            )
        self.conn.commit()

    # ------------------------------------------------------------ 黑板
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
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO blackboard (task_id, tenant, entry, subtask_id, status, doc, output_ref)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (task_id, tenant, entry, subtask_id, status, _json(doc or {}), output_ref),
            )
        self.conn.commit()

    # ------------------------------------------------------------ 验收(表 71-1 步骤 9)
    def save(self, record: Mapping[str, Any]) -> None:
        """实现 acceptance.Repo: 落验收结论 + 逐条 rubric 指标, 同一事务。"""
        scores = list(record.get("scores") or [])
        task_id = str(record.get("task_id") or record.get("contract_id") or "")
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO acceptance (
                    contract_id, task_id, verdict, reason, must_ok, verification_ok,
                    needs_human, should_score, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    record.get("contract_id"),
                    task_id,
                    record.get("verdict"),
                    record.get("reason"),
                    bool(record.get("must_ok")),
                    bool(record.get("verification_ok")),
                    bool(record.get("needs_human")),
                    record.get("should_score"),
                    _json(dict(record)),
                ),
            )
            for score in scores:
                cur.execute(
                    """
                    INSERT INTO review_metric (task_id, rule_id, judge, gate, weight, passed, score, evidence_gap)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        task_id,
                        str(score.get("id") or ""),
                        str(score.get("judge") or "review"),
                        str(score.get("gate") or "should"),
                        float(score.get("weight") or 1.0),
                        str(score.get("result")) == "pass",
                        score.get("score"),
                        bool(score.get("evidence_gap")),
                    ),
                )
        self.conn.commit()

    def fetch_acceptance(self, contract_id: str) -> dict[str, Any] | None:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM acceptance WHERE contract_id = %s ORDER BY created_at DESC LIMIT 1",
                (contract_id,),
            )
            row = cur.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ 幂等
    def claim_idempotency(self, tenant: str, key: str) -> bool:
        """唯一索引冲突即"已处理过", 用于不带 Redis 的兜底幂等。"""
        if not key:
            raise ContractError(ErrorCode.E_IDEMPOTENT_REPLAY, "幂等键不能为空", field="idempotency")
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO idempotency (tenant, idem_key) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING id",
                    (tenant, key),
                )
                row = cur.fetchone()
        except Exception:  # noqa: BLE001 - 驱动异常不外泄细节
            raise ContractError(ErrorCode.E_IDEMPOTENT_REPLAY, "幂等键写入失败") from None
        self.conn.commit()
        return bool(row)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def rows(result: Any) -> list[dict[str, Any]]:
    """把 fetchall 结果统一成 dict 列表(供上层拼装看板)。"""
    return [dict(r) for r in (result or [])]
