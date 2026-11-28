"""W1 测试夹具: 统一时钟、租户规则、合法契约与签名工具。"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("HIVE_CONTRACT_SECRET", "test-secret-hive")

from hive.validator import sign  # noqa: E402

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def now() -> datetime:
    return NOW


@pytest.fixture
def tenant_rule() -> dict:
    return {"tenant": "zxjiu", "daily_tokens": 2_000_000}


@pytest.fixture
def make_contract():
    """返回构建"合法契约"的工厂; 用例只覆写需要破坏的那一个字段。"""

    def _make(**overrides) -> dict:
        raw = {
            "tenant": "zxjiu",
            "entry": "trae-cn",
            "goal": "把站点首页首屏可交互时间从 3.2 秒优化到 1.5 秒以内",
            "deliverables": ["file:web/index.html"],
            "rubric": [
                {
                    "id": "R1",
                    "requirement": "首页首屏可交互时间 ≤1.5 秒",
                    "gate": "must",
                    "judge": "deterministic",
                    "evidence": ["lighthouse.json"],
                    "deliverable": "file:web/index.html",
                    "threshold": "all",
                },
                {
                    "id": "R2",
                    "requirement": "无新增控制台报错",
                    "gate": "should",
                    "judge": "review",
                    "weight": 2.0,
                    "threshold": "ratio>=0.9",
                },
            ],
            "constraints": ["不得修改生产数据库"],
            "budget": {"token": 120000, "calls": 30, "minutes": 45},
            "deadline": (NOW + timedelta(hours=2)).isoformat(),
            "max_rounds": 2,
            "approvals": [],
            "signed_at": NOW.isoformat(),
        }
        raw.update(overrides)
        return raw

    return _make


@pytest.fixture
def signed(make_contract):
    """签名后的契约; 只有需要走到签名环节的用例才用它。"""

    def _signed(**overrides) -> dict:
        raw = make_contract(**overrides)
        raw["signature"] = sign(raw)
        return raw

    return _signed
