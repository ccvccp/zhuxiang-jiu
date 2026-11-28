# -*- coding: utf-8 -*-
"""结构层(pydantic): 只认字段与类型, 不做业务判断。

业务判断(区间/前缀/唯一性/冲突/配额/签名)全部在 validator.py,
原因是要给出表 69-1 规定的精确错误码, 而 pydantic 的结构报错无法区分语义原因。
"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class RubricItem(BaseModel):
    """一条验收规则(表 69-2 的一行)。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str                                   # R01 / R02 ... 契约内唯一
    requirement: str = ""                     # 检查项文字
    gate: str = "should"                      # must | should
    judge: str = "review"                     # deterministic | review
    evidence: list[str] = Field(default_factory=list)   # 证据类型: test_report/diff/scan/metric/review_report
    deliverable: str | None = None            # 必须命中 deliverables 中的一项
    threshold: str | float | int | None = None          # must -> "all"; should -> "ratio>=x" / "score>=x"
    weight: float = 1.0                       # only should 计分时参与


class Budget(BaseModel):
    """预算三元组: Token / 调用次数 / 墙钟分钟。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    token: int = 200_000
    calls: int = 40
    minutes: int = 60

    def as_fuse_budget(self, max_rounds: int) -> dict[str, int]:
        """转成 budget_fuse 需要的时间单位(ms)与轮次上限。"""
        return {"token": self.token, "round": max_rounds, "ms": self.minutes * 60_000}


class Contract(BaseModel):
    """任务契约(表 69-1 全字段)。"""

    model_config = ConfigDict(extra="forbid")

    contract_id: str | None = None            # 平台铸造; 客户端可省略
    tenant: str
    entry: str = "trae-cn"                    # trae-cn | site-backend
    goal: str
    deliverables: list[str] = Field(default_factory=list)
    rubric: list[RubricItem] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    budget: Budget = Field(default_factory=Budget)
    deadline: datetime
    max_rounds: int = 2
    approvals: list[str] = Field(default_factory=list)
    signature: str = ""
    signed_at: datetime
    schema_version: str = "1.0"               # 仅允许 1.0, 由语义层判 E_SCHEMA_VERSION

    # 平台侧补齐字段(证据核验用, 不属于客户端输入)
    allowed_producers: list[str] = Field(default_factory=list)
    started_at: datetime | None = None
    finished_at: datetime | None = None
