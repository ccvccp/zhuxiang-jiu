# -*- coding: utf-8 -*-
"""租户注册表 + 双入口配额(第 56 章表 56-1 / 56-2, 第 63 章七动词)。

方案给的硬指标:
- 入口 A(trae-cn):  4 QPS / 300 万 Token 每日
- 入口 B(site-backend): 20 QPS / 2000 万 Token 每日

三条纪律:
1. 未注册的 (tenant, entry) 一律 E_UNKNOWN_TENANT, 不给"默认配额"；
2. 计数放 Redis 而非进程内存, 多 worker 才能共享同一份配额；
3. Redis 不可用时抛异常而非放行 —— 配额无法验证就等于没有配额(fail-closed)。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone

from hive.errors import ContractError, ErrorCode

QPS_KEY = "hive:qps:{tenant}:{entry}:{bucket}"
TOKEN_KEY = "hive:tok:{tenant}:{entry}:{day}"

# 日计数留一点余量, 避免跨日边界瞬间丢计数
DAY_TTL = 90_000


@dataclass(frozen=True)
class EntryQuota:
    """一个租户在某入口上的配额。"""

    tenant: str
    entry: str
    qps: int
    daily_tokens: int


# 表 56-2: 两入口的配额基线(trae-cn 面向单用户, site-backend 面向站点后端)
DEFAULT_QUOTAS: tuple[EntryQuota, ...] = (
    EntryQuota("zxjiu", "trae-cn", qps=4, daily_tokens=3_000_000),
    EntryQuota("zxjiu", "site-backend", qps=20, daily_tokens=20_000_000),
)


class TenantRegistry:
    """只读注册表: 启动即可用, 不在运行期动态加租户(避免越权面)。"""

    def __init__(self, quotas: tuple[EntryQuota, ...] = DEFAULT_QUOTAS) -> None:
        self._by_key = {(q.tenant, q.entry): q for q in quotas}
        self._tenants = {q.tenant for q in quotas}

    # ------------------------------------------------------------ 查询
    def known(self, tenant: str, entry: str) -> bool:
        return (tenant, entry) in self._by_key

    def quota(self, tenant: str, entry: str) -> EntryQuota:
        found = self._by_key.get((tenant, entry))
        if found is None:
            raise ContractError(
                ErrorCode.E_UNKNOWN_TENANT, "租户在该入口未注册或配额未配置", field="tenant"
            )
        return found

    def rule(self, tenant: str, entry: str) -> dict[str, object]:
        """给 validator.validate() 用的租户规则。"""
        quota = self.quota(tenant, entry)
        return {"tenant": quota.tenant, "daily_tokens": quota.daily_tokens}

    def tenants(self) -> tuple[str, ...]:
        return tuple(sorted(self._tenants))

    def entries_of(self, tenant: str) -> tuple[str, ...]:
        return tuple(sorted(e for (t, e) in self._by_key if t == tenant))


# ---------------------------------------------------------------- 计数
def _day(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%d")


def _bucket(now: datetime) -> int:
    return int(now.timestamp())


def take_qps_slot(redis_client, tenant: str, entry: str, *, now: datetime | None = None) -> int:
    """占用一个 QPS 名额; 超限抛 E_RATE_LIMIT。返回本秒剩余名额。"""
    quota = TenantRegistry().quota(tenant, entry)
    ref = now or datetime.now(timezone.utc)
    key = QPS_KEY.format(tenant=tenant, entry=entry, bucket=_bucket(ref))
    used = int(redis_client.incr(key))
    if used == 1:
        redis_client.expire(key, 2)
    if used > quota.qps:
        raise ContractError(
            ErrorCode.E_RATE_LIMIT, f"超过 {entry} 入口 QPS 上限({quota.qps})", field="qps"
        )
    return quota.qps - used


def charge_tokens(
    redis_client, tenant: str, entry: str, tokens: int, *, now: datetime | None = None
) -> dict[str, int]:
    """累加当日 Token 用量; 超配额抛 E_QUOTA_EXCEED。返回 used/limit/remaining。"""
    quota = TenantRegistry().quota(tenant, entry)
    amount = max(0, int(tokens))
    ref = now or datetime.now(timezone.utc)
    key = TOKEN_KEY.format(tenant=tenant, entry=entry, day=_day(ref))
    used = int(redis_client.incrby(key, amount))
    if amount and used == amount:
        redis_client.expire(key, DAY_TTL)
    if used > quota.daily_tokens:
        raise ContractError(
            ErrorCode.E_QUOTA_EXCEED,
            f"当日已用 {used} Token, 超出配额 {quota.daily_tokens}",
            field="budget",
        )
    return {"used": used, "limit": quota.daily_tokens, "remaining": quota.daily_tokens - used}


def read_tokens(redis_client, tenant: str, entry: str, *, now: datetime | None = None) -> int:
    ref = now or datetime.now(timezone.utc)
    key = TOKEN_KEY.format(tenant=tenant, entry=entry, day=_day(ref))
    return int(redis_client.get(key) or 0)


def admit(
    redis_client,
    tenant: str,
    entry: str,
    *,
    tokens: int = 0,
    now: datetime | None = None,
) -> dict[str, int]:
    """入口统一准入: 先限流, 再记预算。"""
    left = take_qps_slot(redis_client, tenant, entry, now=now)
    charged = charge_tokens(redis_client, tenant, entry, tokens, now=now)
    charged["qps_left"] = left
    charged["at"] = int(time.time()) if now is None else int(now.timestamp())
    return charged
