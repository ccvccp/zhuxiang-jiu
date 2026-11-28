# -*- coding: utf-8 -*-
"""第 56 章双入口配额: QPS 限流 / 当日 Token 记账 / 未注册租户拒绝。"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from hive.errors import ContractError, ErrorCode
from hive.tenants import (
    DEFAULT_QUOTAS,
    TenantRegistry,
    admit,
    charge_tokens,
    read_tokens,
    take_qps_slot,
)
from fake_redis import FakeRedis

NOW = datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc)


@pytest.fixture
def redis_client() -> FakeRedis:
    return FakeRedis()


def test_two_entries_are_registered():
    reg = TenantRegistry()
    assert reg.known("zxjiu", "trae-cn") is True
    assert reg.known("zxjiu", "site-backend") is True
    assert reg.known("zxjiu", "unknown-entry") is False
    assert reg.tenants() == ("zxjiu",)
    assert reg.entries_of("zxjiu") == ("site-backend", "trae-cn")


def test_quota_matches_design_table():
    reg = TenantRegistry()
    assert reg.quota("zxjiu", "trae-cn") == next(q for q in DEFAULT_QUOTAS if q.entry == "trae-cn")
    assert reg.rule("zxjiu", "site-backend") == {"tenant": "zxjiu", "daily_tokens": 20_000_000}


def test_unknown_tenant_is_rejected():
    with pytest.raises(ContractError) as exc:
        TenantRegistry().quota("ghost", "trae-cn")
    assert exc.value.code is ErrorCode.E_UNKNOWN_TENANT


def test_qps_slot_blocks_above_limit(redis_client):
    left = [take_qps_slot(redis_client, "zxjiu", "trae-cn", now=NOW) for _ in range(4)]
    assert left == [3, 2, 1, 0]
    with pytest.raises(ContractError) as exc:
        take_qps_slot(redis_client, "zxjiu", "trae-cn", now=NOW)
    assert exc.value.code is ErrorCode.E_RATE_LIMIT


def test_qps_window_rolls_over(redis_client):
    for _ in range(4):
        take_qps_slot(redis_client, "zxjiu", "trae-cn", now=NOW)
    # 下一秒是新桶, 重新可用
    later = NOW.replace(second=NOW.second + 1)
    assert take_qps_slot(redis_client, "zxjiu", "trae-cn", now=later) == 3


def test_charge_tokens_accumulates(redis_client):
    first = charge_tokens(redis_client, "zxjiu", "trae-cn", 1_000, now=NOW)
    assert first == {"used": 1_000, "limit": 3_000_000, "remaining": 2_999_000}
    second = charge_tokens(redis_client, "zxjiu", "trae-cn", 500, now=NOW)
    assert second["used"] == 1_500
    assert read_tokens(redis_client, "zxjiu", "trae-cn", now=NOW) == 1_500


def test_charge_tokens_over_quota_fails(redis_client):
    charge_tokens(redis_client, "zxjiu", "trae-cn", 3_000_000, now=NOW)
    with pytest.raises(ContractError) as exc:
        charge_tokens(redis_client, "zxjiu", "trae-cn", 1, now=NOW)
    assert exc.value.code is ErrorCode.E_QUOTA_EXCEED


def test_token_budget_is_per_day(redis_client):
    charge_tokens(redis_client, "zxjiu", "trae-cn", 100, now=NOW)
    tomorrow = datetime(2026, 11, 16, 2, 0, tzinfo=timezone.utc)
    assert read_tokens(redis_client, "zxjiu", "trae-cn", now=tomorrow) == 0


def test_admit_checks_rate_then_budget(redis_client):
    got = admit(redis_client, "zxjiu", "site-backend", tokens=2_000, now=NOW)
    assert got["used"] == 2_000
    assert got["qps_left"] == 19
    assert got["at"] == int(NOW.timestamp())


def test_admit_rejects_when_rate_limited(redis_client):
    for _ in range(20):
        admit(redis_client, "zxjiu", "site-backend", now=NOW)
    with pytest.raises(ContractError) as exc:
        admit(redis_client, "zxjiu", "site-backend", now=NOW)
    assert exc.value.code is ErrorCode.E_RATE_LIMIT
    # 限流发生在记账之前, 被拒的请求不消耗当日预算
    assert read_tokens(redis_client, "zxjiu", "site-backend", now=NOW) == 0
