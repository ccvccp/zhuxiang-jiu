# -*- coding: utf-8 -*-
"""第 66 章人工保留点: 动作分类 / 契约扫描 / 人类签名绑定与时效。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from hive.errors import ContractError, ErrorCode
from hive.guard import (
    GUARDED_ACTIONS,
    GuardVerdict,
    classify,
    contract_guard,
    guarded_actions,
    human_sign,
    missing_approvals,
    require_human,
    scan,
    scan_contract,
    verify_human,
    vocabulary_ok,
)
from hive.validator import APPROVAL_ACTIONS

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
SECRET = "guard-test-secret"


def test_guard_covers_validator_vocabulary():
    assert vocabulary_ok() is True
    assert set(APPROVAL_ACTIONS) <= set(GUARDED_ACTIONS)
    assert len(guarded_actions()) == 7


def test_classify_guard_and_plain_actions():
    assert classify("delete") is GuardVerdict.NEED_HUMAN
    assert classify("read_file") is GuardVerdict.ALLOW


def test_scan_finds_actions_in_stable_order():
    text = "先支付尾款, 然后删除临时目录, 最后合并分支"
    assert scan(text) == ("delete", "merge", "pay")
    assert scan("普通文案") == ()


def test_scan_contract_includes_constraints():
    contract = {"goal": "整理文档", "constraints": ["发布上线前需双人复核"]}
    assert scan_contract(contract) == ("publish",)


def test_missing_approvals_reports_gaps():
    contract = {"goal": "删除旧备份并发布上线", "constraints": [], "approvals": ["delete"]}
    assert missing_approvals(contract) == ("publish",)


def test_contract_guard_ok_when_covered():
    covered = {"contract_id": "c-20261115-0001", "goal": "删除旧备份", "approvals": ["delete"]}
    report = contract_guard(covered)
    assert report["ok"] is True
    assert report["actions"] == ["delete"]
    assert report["missing"] == []


def test_human_sign_and_verify_roundtrip():
    record = human_sign("delete", "c-20261115-0001", "owner", secret=SECRET, now=NOW)
    assert record["action"] == "delete"
    assert record["approver"] == "owner"
    assert len(record["signature"]) == 64
    verify_human(record, secret=SECRET, now=NOW)


def test_signature_is_bound_to_approver():
    record = human_sign("delete", "c-20261115-0001", "owner", secret=SECRET, now=NOW)
    tampered = {**record, "approver": "intruder"}
    with pytest.raises(ContractError) as exc:
        verify_human(tampered, secret=SECRET, now=NOW)
    assert exc.value.code is ErrorCode.E_DANGER_UNAPPROVED


def test_signature_expires_after_15_minutes():
    record = human_sign("publish", "c-20261115-0002", "owner", secret=SECRET, now=NOW)
    verify_human(record, secret=SECRET, now=NOW + timedelta(minutes=14))
    with pytest.raises(ContractError):
        verify_human(record, secret=SECRET, now=NOW + timedelta(minutes=16))


def test_sign_requires_known_action_and_approver():
    with pytest.raises(ContractError) as exc:
        human_sign("read", "c-20261115-0003", "owner", secret=SECRET, now=NOW)
    assert exc.value.code is ErrorCode.E_APPROVAL_UNKNOWN

    with pytest.raises(ContractError) as exc2:
        human_sign("delete", "c-20261115-0003", "  ", secret=SECRET, now=NOW)
    assert exc2.value.code is ErrorCode.E_DANGER_UNAPPROVED


def test_verify_rejects_missing_or_malformed_signature():
    with pytest.raises(ContractError):
        verify_human({}, secret=SECRET, now=NOW)
    with pytest.raises(ContractError):
        verify_human({"signature": "x", "approved_at": "not-a-time"}, secret=SECRET, now=NOW)


def test_require_human_allows_plain_action():
    got = require_human("read_file", approvals=None, contract_id="c-1", secret=SECRET, now=NOW)
    assert got["verdict"] == GuardVerdict.ALLOW.value
    assert got["approval"] is None


def test_require_human_denies_without_approval():
    with pytest.raises(ContractError) as exc:
        require_human("delete", approvals=[], contract_id="c-1", secret=SECRET, now=NOW)
    assert exc.value.code is ErrorCode.E_DANGER_UNAPPROVED


def test_require_human_accepts_valid_approval():
    record = human_sign("delete", "c-1", "owner", secret=SECRET, now=NOW)
    got = require_human("delete", approvals=[record], contract_id="c-1", secret=SECRET, now=NOW)
    assert got["verdict"] == "approved"
    assert got["approval"]["approver"] == "owner"


def test_require_human_rejects_approval_for_other_contract():
    record = human_sign("delete", "c-OTHER", "owner", secret=SECRET, now=NOW)
    with pytest.raises(ContractError):
        require_human("delete", approvals=[record], contract_id="c-1", secret=SECRET, now=NOW)
