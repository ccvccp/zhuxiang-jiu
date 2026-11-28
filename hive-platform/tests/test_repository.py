"""第 58/71 章持久层: 契约铸造 / 任务轨迹 / 计量 / 黑板 / 验收 / 幂等。

用 FakeConn 记录每条 SQL 与参数, 重点断言三件事:
1. 全部值走参数绑定, SQL 文本里不出现外部数据(安全硬规则第 5 条);
2. jsonb 字段统一序列化后再绑定, 不让驱动猜类型;
3. save() 在同一事务里先写 acceptance 再逐条写 review_metric。
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from hive.errors import ContractError, ErrorCode
from hive.repository import Repository, rows

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)


class FakeCursor:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn
        self._rows: list[dict] = []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, sql: str, params=None):
        if self.conn.raise_on_execute:
            raise RuntimeError("driver exploded")
        self.conn.calls.append((sql, params))
        self._rows = self.conn.results.pop(0) if self.conn.results else []
        return None

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    """results: 按 execute 顺序依次出队的结果集, 每个元素是一次 fetchall/fetchone 的行列表。"""

    def __init__(self, results: list[list[dict]] | None = None) -> None:
        self.results = list(results or [])
        self.calls: list[tuple[str, object]] = []
        self.commits = 0
        self.raise_on_execute = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1


def _contract(**kw) -> dict:
    base = {
        "contract_id": "c-20261115-0001",
        "tenant": "zxjiu",
        "entry": "site-backend",
        "goal": "把站点评论接口的分页改成游标式",
        "deliverables": ["file:services/comment_service.py"],
        "rubric": [{"id": "R1", "gate": "must", "requirement": "分页正确"}],
        "constraints": ["不改数据库表结构"],
        "budget": {"token": 900_000, "calls": 80, "minutes": 30},
        "deadline": NOW,
        "max_rounds": 2,
        "approvals": [],
        "signature": "a" * 64,
        "signed_at": NOW,
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------- 契约
def test_alloc_contract_id_uses_advisory_lock_then_count():
    conn = FakeConn(results=[[], [{"n": 0}]])
    assert Repository(conn).alloc_contract_id(date(2026, 11, 15)) == "c-20261115-0001"
    lock_sql, lock_params = conn.calls[0]
    assert "pg_advisory_xact_lock" in lock_sql
    assert lock_params == ("hive:contract-seq20261115",)
    count_sql, count_params = conn.calls[1]
    assert "LIKE %s" in count_sql
    assert count_params == ("c-20261115-%",)


def test_alloc_contract_id_increments_within_day():
    conn = FakeConn(results=[[], [{"n": 3}]])
    assert Repository(conn).alloc_contract_id(date(2026, 11, 15)) == "c-20261115-0004"


def test_alloc_contract_id_missing_count_row_falls_back_to_first():
    conn = FakeConn(results=[[], []])
    assert Repository(conn).alloc_contract_id(date(2026, 11, 15)) == "c-20261115-0001"


def test_insert_contract_binds_json_and_commits():
    conn = FakeConn()
    Repository(conn).insert_contract(_contract())
    sql, params = conn.calls[0]
    assert "INSERT INTO contract" in sql
    assert "ON CONFLICT (contract_id) DO NOTHING" in sql
    assert "把站点评论接口的分页改成游标式" not in sql  # 目标不拼进 SQL
    assert params[0] == "c-20261115-0001"
    assert json.loads(params[4]) == ["file:services/comment_service.py"]
    assert json.loads(params[5])[0]["id"] == "R1"
    assert params[7:10] == (900_000, 80, 30)
    assert params[12] == "[]"
    assert params[16] == "accepted"
    assert conn.commits == 1


def test_insert_contract_defaults_max_rounds_and_schema_version():
    conn = FakeConn()
    data = _contract()
    data.pop("max_rounds")
    data.pop("budget")
    Repository(conn).insert_contract(data)
    params = conn.calls[0][1]
    assert params[7:10] == (0, 0, 0)
    assert params[11] == 2
    assert params[15] == "1.0"


def test_fetch_contract_returns_dict_or_none():
    conn = FakeConn(results=[[{"contract_id": "c-1", "status": "running"}]])
    got = Repository(conn).fetch_contract("c-1")
    assert got == {"contract_id": "c-1", "status": "running"}
    assert conn.calls[0][1] == ("c-1",)

    conn2 = FakeConn(results=[[]])
    assert Repository(conn2).fetch_contract("nope") is None


def test_set_contract_status():
    conn = FakeConn()
    Repository(conn).set_contract_status("c-1", "done")
    sql, params = conn.calls[0]
    assert "UPDATE contract SET status = %s" in sql
    assert params == ("done", "c-1")
    assert conn.commits == 1


# ---------------------------------------------------------------- 任务轨迹
def test_insert_task_defaults_to_queued():
    conn = FakeConn()
    Repository(conn).insert_task("t-1", "c-1", tenant="zxjiu", entry="trae-cn")
    sql, params = conn.calls[0]
    assert "INSERT INTO task_trace" in sql
    assert "'queued'" in sql
    assert params == ("t-1", "c-1", "zxjiu", "trae-cn", "P2")
    assert conn.commits == 1


def test_update_task_accumulates_and_marks_finished():
    conn = FakeConn()
    Repository(conn).update_task("t-1", "done", tokens=120, elapsed_ms=800, degrade_delta=1, finished=True)
    sql, params = conn.calls[0]
    assert "total_tokens = total_tokens + %s" in sql
    assert "CASE WHEN %s THEN now()" in sql
    assert params == ("done", 120, 800, 1, True, "t-1")


def test_fetch_task_none_when_absent():
    conn = FakeConn(results=[[]])
    assert Repository(conn).fetch_task("t-x") is None


# ---------------------------------------------------------------- 计量
def test_insert_llm_call_passes_all_route_fields():
    conn = FakeConn()
    Repository(conn).insert_llm_call(
        "t-1",
        "qwen-max",
        prompt_tokens=100,
        completion_tokens=40,
        cache_hit=True,
        cache_hit_token=88,
        cache_reason="exact",
        route_tier="small",
        route_conf=0.91,
        route_reason="short_prompt",
        retry_count=1,
    )
    sql, params = conn.calls[0]
    assert "INSERT INTO llm_call" in sql
    assert params == ("t-1", "qwen-max", 100, 40, 88, True, "exact", "small", 0.91, "short_prompt", 1)


# ---------------------------------------------------------------- 黑板
def test_append_blackboard_serializes_doc():
    conn = FakeConn()
    Repository(conn).append_blackboard(
        "t-1", tenant="zxjiu", entry="site-backend", status="running",
        doc={"subtasks": 3}, subtask_id="s-1", output_ref="file:reports/a.md",
    )
    sql, params = conn.calls[0]
    assert "INSERT INTO blackboard" in sql
    assert params == ("t-1", "zxjiu", "site-backend", "s-1", "running", '{"subtasks": 3}', "file:reports/a.md")


def test_append_blackboard_defaults_empty_doc():
    conn = FakeConn()
    Repository(conn).append_blackboard("t-1", tenant="zxjiu", entry="trae-cn", status="queued")
    assert conn.calls[0][1][5] == "{}"


# ---------------------------------------------------------------- 验收
def test_save_writes_acceptance_then_each_metric_in_one_commit():
    conn = FakeConn()
    record = {
        "contract_id": "c-1",
        "task_id": "t-1",
        "verdict": "conditional",
        "reason": "需人工复核",
        "must_ok": True,
        "verification_ok": True,
        "needs_human": True,
        "should_score": 0.75,
        "scores": [
            {"id": "R1", "judge": "deterministic", "gate": "must", "weight": 1.0,
             "result": "pass", "score": 1.0, "evidence_gap": False},
            {"id": "R2", "judge": "review", "gate": "should", "weight": 2.0,
             "result": "fail", "score": 0.0, "evidence_gap": True},
        ],
    }
    Repository(conn).save(record)

    assert len(conn.calls) == 3
    acc_sql, acc_params = conn.calls[0]
    assert "INSERT INTO acceptance" in acc_sql
    assert acc_params[:8] == ("c-1", "t-1", "conditional", "需人工复核", True, True, True, 0.75)
    assert json.loads(acc_params[8])["verdict"] == "conditional"
    assert json.loads(acc_params[8])["scores"][1]["id"] == "R2"

    metric_sql, metric_params = conn.calls[1]
    assert "INSERT INTO review_metric" in metric_sql
    assert metric_params == ("t-1", "R1", "deterministic", "must", 1.0, True, 1.0, False)
    assert conn.calls[2][1] == ("t-1", "R2", "review", "should", 2.0, False, 0.0, True)

    assert conn.commits == 1  # 同一事务


def test_save_without_scores_still_writes_acceptance():
    conn = FakeConn()
    Repository(conn).save({"contract_id": "c-1", "task_id": "t-1", "verdict": "pass",
                           "must_ok": True, "verification_ok": True})
    assert len(conn.calls) == 1
    assert conn.calls[0][1][3] is None  # 未提供 reason 时按 NULL 落库


def test_save_falls_back_to_contract_id_as_task_id():
    conn = FakeConn()
    Repository(conn).save({"contract_id": "c-9", "verdict": "fail"})
    assert conn.calls[0][1][1] == "c-9"


def test_fetch_acceptance_returns_latest():
    conn = FakeConn(results=[[{"contract_id": "c-1", "verdict": "pass"}]])
    got = Repository(conn).fetch_acceptance("c-1")
    assert got == {"contract_id": "c-1", "verdict": "pass"}
    sql, params = conn.calls[0]
    assert "ORDER BY created_at DESC LIMIT 1" in sql
    assert params == ("c-1",)


# ---------------------------------------------------------------- 幂等
def test_claim_idempotency_true_when_inserted():
    conn = FakeConn(results=[[{"id": 1}]])
    assert Repository(conn).claim_idempotency("zxjiu", "k-1") is True
    sql, params = conn.calls[0]
    assert "ON CONFLICT DO NOTHING RETURNING id" in sql
    assert params == ("zxjiu", "k-1")
    assert conn.commits == 1


def test_claim_idempotency_false_on_conflict():
    conn = FakeConn(results=[[]])
    assert Repository(conn).claim_idempotency("zxjiu", "k-1") is False


def test_claim_idempotency_rejects_empty_key():
    conn = FakeConn()
    with pytest.raises(ContractError) as err:
        Repository(conn).claim_idempotency("zxjiu", "")
    assert err.value.code == ErrorCode.E_IDEMPOTENT_REPLAY
    assert conn.calls == []


def test_claim_idempotency_wraps_driver_error():
    conn = FakeConn()
    conn.raise_on_execute = True
    with pytest.raises(ContractError) as err:
        Repository(conn).claim_idempotency("zxjiu", "k-1")
    assert err.value.code == ErrorCode.E_IDEMPOTENT_REPLAY
    assert "driver exploded" not in str(err.value)


# ---------------------------------------------------------------- 工具
def test_rows_normalizes_to_dict_list():
    assert rows([{"a": 1}, {"a": 2}]) == [{"a": 1}, {"a": 2}]
    assert rows(None) == []
