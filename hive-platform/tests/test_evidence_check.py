# -*- coding: utf-8 -*-
"""W3 证据核验: 表 71-2 六项检查 + 表 71-3 抽检复现 + 表 71-5 审计报告。

复现率是本轮一等工作指标: 低于 98% 必须转人工, 不允许静默放行。
"""
from __future__ import annotations

import pytest

from hive.evidence_check import (
    DETERMINISTIC_KINDS,
    FULL_CHECK_BELOW,
    REPRODUCE_THRESHOLD,
    SAMPLE_RATIO,
    audit_report,
    pack_fingerprint,
    verify,
)

START = "2026-11-15T10:00:00+00:00"
FINISH = "2026-11-15T10:30:00+00:00"
HASH = "a" * 64


# ---------------------------------------------------------------- 夹具
class FakeStore:
    """最小对象存储: 只提供 can-HEAD 与 sha256 两个能力。"""

    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.mapping = dict(mapping or {})

    def exists(self, ref: str) -> bool:
        return ref in self.mapping

    def sha256(self, ref: str) -> str:
        return self.mapping[ref]


def item(**overrides) -> dict:
    base = {
        "id": "ev-1",
        "artifact": "s3://evidence/ev-1.json",
        "kind": "test_report",
        "hash": HASH,
        "producer": "worker-a",
        "created_at": "2026-11-15T10:05:00+00:00",
    }
    base.update(overrides)
    return base


def store_for(items: list[dict], *, hash_of=None) -> FakeStore:
    pick = hash_of or (lambda it: it["hash"])
    return FakeStore({str(it["artifact"]): str(pick(it)) for it in items})


def contract(**overrides) -> dict:
    base = {
        "contract_id": "c-20261115-0001",
        "tenant": "zxjiu",
        "entry": "trae-cn",
        "goal": "把首页首屏可交互时间压到 1.5 秒以内并留下测试报告",
        "deliverables": ["file:首页首屏改造"],
        "rubric": [
            {"id": "R01", "gate": "must", "evidence": ["test_report"]},
            {"id": "R02", "gate": "should", "evidence": ["diff"]},
        ],
        "allowed_producers": ["worker-a"],
        "started_at": START,
        "finished_at": FINISH,
    }
    base.update(overrides)
    return base


def ok_rerun(**kwargs) -> dict:
    return {"same_result": True}


def codes(result: dict) -> list[str]:
    return [p["code"] for p in result["problems"]]


def bulk(size: int) -> list[dict]:
    kinds = ("test_report", "diff", "metric")
    return [
        item(id=f"ev-{i:03d}", artifact=f"s3://evidence/{i}.json", kind=kinds[i % len(kinds)])
        for i in range(size)
    ]


def rerun_first(passes: int):
    """前 N 次复现一致, 其余不一致; 用于精确构造 98% / 96% 两条边界。"""
    state = {"calls": 0}

    def _rerun(**kwargs) -> dict:
        state["calls"] += 1
        return {"same_result": state["calls"] <= passes}

    return _rerun


# ---------------------------------------------------------------- 正确性
def test_all_good_pack_passes_with_full_rate():
    items = [item(id="ev-1"), item(id="ev-2", artifact="s3://evidence/ev-2.json", kind="diff")]
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)

    assert result["ok"] is True
    assert result["problems"] == []
    assert result["checked"] == 2
    assert result["reproduce_rate"] == 1.0
    assert result["needs_human"] is False
    assert result["seed"] == "hive-acceptance"


def test_missing_artifact_is_caught():
    items = [item(id="ev-1"), item(id="ev-2", artifact="s3://evidence/lost.json")]
    store = FakeStore({str(items[0]["artifact"]): HASH})
    result = verify({"items": items}, contract(), store=store, rerun=ok_rerun)

    assert result["ok"] is False
    assert codes(result) == ["E_MISSING_ARTIFACT"]
    assert result["checked"] == 1


def test_hash_mismatch_is_caught():
    items = [item(id="ev-1"), item(id="ev-2", artifact="s3://evidence/ev-2.json")]
    store = store_for(items, hash_of=lambda it: "b" * 64 if it["id"] == "ev-2" else it["hash"])
    result = verify({"items": items}, contract(), store=store, rerun=ok_rerun)

    assert "E_HASH_MISMATCH" in codes(result)
    assert result["checked"] == 1


def test_bad_producer_is_caught():
    items = [item(id="ev-1"), item(id="ev-2", artifact="s3://evidence/ev-2.json", producer="worker-x")]
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)

    assert "E_BAD_PRODUCER" in codes(result)


@pytest.mark.parametrize(
    "created_at",
    ["2026-11-15T09:59:59+00:00", "2026-11-15T10:30:01+00:00", "not-a-time"],
)
def test_time_out_of_window_is_caught(created_at):
    items = [item(id="ev-1", created_at=created_at)]
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)

    assert "E_TIME_OUT_OF_WINDOW" in codes(result)
    assert result["checked"] == 0


def test_evidence_gap_when_must_type_absent():
    # must 要求 test_report, 包里只有人工记录 -> 类型覆盖不成立, 且无确定性证据可复现
    items = [item(id="ev-1", kind="human_note")]
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)

    assert "E_EVIDENCE_GAP" in codes(result)
    assert "E_NOT_REPRODUCIBLE" in codes(result)
    assert result["needs_human"] is True


def test_not_reproducible_goes_to_human():
    items = [item(id="ev-1"), item(id="ev-2", artifact="s3://evidence/ev-2.json", kind="diff")]
    result = verify(
        {"items": items},
        contract(),
        store=store_for(items),
        rerun=lambda **kwargs: {"same_result": False},
    )

    assert "E_NOT_REPRODUCIBLE" in codes(result)
    assert result["reproduce_rate"] == 0.0
    assert result["needs_human"] is True


# ---------------------------------------------------------------- 抽样
def test_small_pack_is_fully_checked():
    items = bulk(FULL_CHECK_BELOW - 2)
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)

    assert result["checked"] == FULL_CHECK_BELOW - 2
    assert result["sample"] == result["checked"]
    assert result["reproduce_rate"] == 1.0


def test_sample_ratio_is_ten_percent():
    items = bulk(20)
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)

    assert result["sample"] == round(20 * SAMPLE_RATIO) == 2
    assert len(result["sample_ids"]) == 2


def test_sampling_is_recomputable_with_same_seed():
    items = bulk(40)
    first = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun, seed="audit")
    second = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun, seed="audit")

    assert first["sample_ids"] == second["sample_ids"]
    assert first["seed"] == "audit"


def test_human_note_never_enters_sample():
    items = [item(id="ev-note", kind="human_note"), item(id="ev-test")]
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)

    assert result["sample_ids"] == ["ev-test"]
    assert set(DETERMINISTIC_KINDS) == {"test_report", "diff", "scan", "trace", "metric"}


def test_rate_boundary_98_percent_passes():
    items = bulk(500)
    result = verify({"items": items}, contract(), store=store_for(items), rerun=rerun_first(49))

    assert result["sample"] == 50
    assert result["reproduced"] == 49
    assert result["reproduce_rate"] == pytest.approx(REPRODUCE_THRESHOLD)
    assert result["problems"] == []
    assert result["needs_human"] is False


def test_rate_boundary_96_percent_fails():
    items = bulk(500)
    result = verify({"items": items}, contract(), store=store_for(items), rerun=rerun_first(48))

    assert result["sample"] == 50
    assert result["reproduce_rate"] == pytest.approx(0.96)
    assert "E_NOT_REPRODUCIBLE" in codes(result)
    assert result["needs_human"] is True


# ---------------------------------------------------------------- fail-closed
def test_missing_reruner_is_not_a_pass():
    items = [item(id="ev-1")]
    result = verify({"items": items}, contract(), store=store_for(items))

    assert "E_NOT_REPRODUCIBLE" in codes(result)
    assert any("未提供复现器" in p["detail"] for p in result["problems"])
    assert result["needs_human"] is True


def test_only_human_notes_is_not_a_pass():
    items = [item(id="ev-1", kind="human_note")]
    result = verify(
        {"items": items},
        contract(rubric=[{"id": "R01", "gate": "must", "evidence": ["human_note"]}]),
        store=store_for(items),
        rerun=ok_rerun,
    )

    assert "E_NOT_REPRODUCIBLE" in codes(result)
    assert any("没有可复现的确定性证据" in p["detail"] for p in result["problems"])


def test_rerun_exception_counts_as_not_reproduced():
    items = [item(id="ev-1"), item(id="ev-2", artifact="s3://evidence/ev-2.json", kind="diff")]

    def boom(**kwargs):
        raise RuntimeError("复现器崩溃")

    result = verify({"items": items}, contract(), store=store_for(items), rerun=boom)

    assert result["reproduced"] == 0
    assert "E_NOT_REPRODUCIBLE" in codes(result)


@pytest.mark.parametrize(
    "pack",
    [
        {"items": []},
        {"items": [{"id": "ev-1", "kind": "unknown_kind"}]},
        {"items": ["不是对象"]},
        ["不是对象"],
    ],
)
def test_bad_pack_fails_loudly(pack):
    with pytest.raises(ValueError):
        verify(pack, contract(), store=FakeStore(), rerun=ok_rerun)


def test_bad_contract_fails_loudly():
    items = [item(id="ev-1")]
    store = store_for(items)

    with pytest.raises(ValueError):
        verify({"items": items}, contract(allowed_producers=[]), store=store, rerun=ok_rerun)
    with pytest.raises(ValueError):
        verify({"items": items}, contract(started_at=FINISH, finished_at=START), store=store, rerun=ok_rerun)
    with pytest.raises(ValueError):
        verify({"items": items}, contract(finished_at=None), store=store, rerun=ok_rerun)


# ---------------------------------------------------------------- 审计报告
def test_audit_report_has_six_sections():
    items = [item(id="ev-1")]
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)
    text = audit_report(contract(), result)

    for heading in (
        "## 一、契约摘要",
        "## 二、执行过程",
        "## 三、证据清单",
        "## 四、验收结论",
        "## 五、返工记录",
        "## 六、成本与异常",
    ):
        assert heading in text
    assert "c-20261115-0001" in text
    assert "1.5 秒" in text
    assert "98%" in text
    assert "verdict：pass" in text
    assert "复现率与验收误判率是一等指标" in text


def test_audit_report_marks_conditional_when_human_needed():
    items = [item(id="ev-1")]
    result = verify({"items": items}, contract(), store=FakeStore(), rerun=ok_rerun)
    text = audit_report(contract(), result)

    assert "verdict：conditional" in text
    assert "E_MISSING_ARTIFACT" in text


def test_audit_report_renders_rework_and_cost():
    items = [item(id="ev-1")]
    result = verify({"items": items}, contract(), store=store_for(items), rerun=ok_rerun)
    text = audit_report(
        contract(),
        result,
        execution={"workers": "worker-a×1", "duration_minutes": 12, "token": 54_000, "retries": 1},
        rework=[{"round": 1, "failed": "R01", "evidence": "s3://evidence/r01.json"}],
        cost={"token": 54_000, "budget": 120_000, "over_budget": False, "fuse": "未触发", "degrade": "无"},
    )

    assert "第 1 轮：R01" in text
    assert "超预算：False" in text


# ---------------------------------------------------------------- 证据包指纹
def test_pack_fingerprint_is_stable_and_content_sensitive():
    one = {"items": [{"id": "ev-1", "hash": HASH}]}
    fingerprint = pack_fingerprint(one)

    assert len(fingerprint) == 64
    assert set(fingerprint) <= set("0123456789abcdef")
    assert pack_fingerprint(dict(one)) == fingerprint
    assert pack_fingerprint({"items": [{"id": "ev-2", "hash": HASH}]}) != fingerprint
