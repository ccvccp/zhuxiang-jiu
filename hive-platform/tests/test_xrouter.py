"""代码 29-3 路由: 规则优先、分类器三档、切档样本落库用参数绑定。"""
from __future__ import annotations

from hive.xrouter import RouteInput, Tier, decide, record


class FakeCursor:
    def __init__(self, sink: list) -> None:
        self.sink = sink
        self.rowcount = 1

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def execute(self, sql: str, params: tuple) -> None:
        self.sink.append((sql, params))


class FakeConn:
    def __init__(self) -> None:
        self.rows: list = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.rows)


def test_short_question_goes_small():
    assert decide(RouteInput(task="这个函数干什么用的")).tier == Tier.SMALL


def test_code_task_goes_large_by_rule():
    route = decide(RouteInput(task="修复这个空指针", has_code=True))
    assert route.tier == Tier.LARGE
    assert route.rule == "code_or_refactor"


def test_long_context_goes_large_by_rule():
    route = decide(RouteInput(task="总结", context_tokens=6001))
    assert route.tier == Tier.LARGE
    assert route.rule == "long_context"


def test_tool_needed_marks_uncertain():
    route = decide(RouteInput(task="查一下昨天的日志", needs_tools=True))
    assert route.tier == Tier.LARGE_UNCERTAIN
    assert route.rule == "tool_call"


def test_classifier_small_threshold():
    route = decide(RouteInput(task="x" * 200), small_prob=0.75)
    assert route.tier == Tier.SMALL
    assert route.confidence == 0.75


def test_classifier_uncertain_band():
    assert decide(RouteInput(task="x" * 200), small_prob=0.5).tier == Tier.LARGE_UNCERTAIN


def test_classifier_fallback_to_large():
    route = decide(RouteInput(task="x" * 200), small_prob=0.49)
    assert route.tier == Tier.LARGE
    assert route.reason == "classifier:fallback"


def test_no_classifier_is_fail_safe_large():
    route = decide(RouteInput(task="x" * 200))
    assert route.tier == Tier.LARGE
    assert route.reason == "no-classifier:fallback"


def test_record_uses_bound_parameters():
    conn = FakeConn()
    item = RouteInput(task="修复空指针", has_code=True)
    assert record(conn, item, decide(item), label="large") == 1
    sql, params = conn.rows[0]
    assert "%s" in sql and "router_dataset" in sql
    assert len(params) == 3
    assert params[1] == "large"
    assert '"has_code": true' in params[0]
