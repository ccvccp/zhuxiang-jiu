# -*- coding: utf-8 -*-
"""错误码体系(表 69-1 契约字段级规则 + 代码 71-1 证据核验)。

纪律(安全硬规则第 10 条):
- 对外只给「错误码 + 人话提示」, 不外泄堆栈 / 内部路径 / SQL 语句;
- 一个错误码只对应一个可判定的失败原因, W3 仲裁与误报统计直接按码聚合。
"""
from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """契约校验(E_ 前缀) + 证据核验错误码。"""

    # ---- 结构层 / 标识
    E_STRUCTURE = "E_STRUCTURE"
    E_ID_GEN = "E_ID_GEN"
    E_SCHEMA_VERSION = "E_SCHEMA_VERSION"

    # ---- 租户 / 入口
    E_UNKNOWN_TENANT = "E_UNKNOWN_TENANT"
    E_BAD_ENTRY = "E_BAD_ENTRY"

    # ---- 目标
    E_GOAL_TOO_SHORT = "E_GOAL_TOO_SHORT"
    E_GOAL_TOO_LONG = "E_GOAL_TOO_LONG"
    E_GOAL_INJECT = "E_GOAL_INJECT"

    # ---- 交付物
    E_NO_DELIVERABLE = "E_NO_DELIVERABLE"
    E_BAD_DELIVERABLE = "E_BAD_DELIVERABLE"
    E_DELIVERABLE_RANGE = "E_DELIVERABLE_RANGE"

    # ---- 验收规则(rubric)
    E_RUBRIC_RANGE = "E_RUBRIC_RANGE"
    E_DUP_RUBRIC_ID = "E_DUP_RUBRIC_ID"
    E_NO_MUST = "E_NO_MUST"
    E_BAD_GATE = "E_BAD_GATE"
    E_BAD_JUDGE = "E_BAD_JUDGE"
    E_DET_NO_EVIDENCE = "E_DET_NO_EVIDENCE"
    E_MUST_THRESHOLD = "E_MUST_THRESHOLD"
    E_BAD_THRESHOLD = "E_BAD_THRESHOLD"
    E_MUST_UNMAPPED = "E_MUST_UNMAPPED"

    # ---- 约束
    E_CONSTRAINT_RANGE = "E_CONSTRAINT_RANGE"
    E_CONSTRAINT_TOO_LONG = "E_CONSTRAINT_TOO_LONG"
    E_CONSTRAINT_CONFLICT = "E_CONSTRAINT_CONFLICT"

    # ---- 预算 / 时限 / 轮次
    E_BUDGET_RANGE = "E_BUDGET_RANGE"
    E_BUDGET_EXCEED = "E_BUDGET_EXCEED"
    E_CALLS_RANGE = "E_CALLS_RANGE"
    E_MINUTES_RANGE = "E_MINUTES_RANGE"
    E_DEADLINE_PAST = "E_DEADLINE_PAST"
    E_DEADLINE_NO_TZ = "E_DEADLINE_NO_TZ"
    E_ROUNDS_RANGE = "E_ROUNDS_RANGE"

    # ---- 审批 / 签名
    E_DANGER_UNAPPROVED = "E_DANGER_UNAPPROVED"
    E_APPROVAL_UNKNOWN = "E_APPROVAL_UNKNOWN"
    E_SIGNATURE = "E_SIGNATURE"

    # ---- 服务层(配额 / 限流 / 状态机 / 幂等)
    E_QUOTA_EXCEED = "E_QUOTA_EXCEED"
    E_RATE_LIMIT = "E_RATE_LIMIT"
    E_STATUS_TRANSITION = "E_STATUS_TRANSITION"
    E_IDEMPOTENT_REPLAY = "E_IDEMPOTENT_REPLAY"

    # ---- 证据核验(代码 71-1, W3 使用)
    E_MISSING_ARTIFACT = "E_MISSING_ARTIFACT"
    E_HASH_MISMATCH = "E_HASH_MISMATCH"
    E_BAD_PRODUCER = "E_BAD_PRODUCER"
    E_TIME_OUT_OF_WINDOW = "E_TIME_OUT_OF_WINDOW"
    E_EVIDENCE_GAP = "E_EVIDENCE_GAP"
    E_NOT_REPRODUCIBLE = "E_NOT_REPRODUCIBLE"


EVIDENCE_CODES: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.E_MISSING_ARTIFACT,
        ErrorCode.E_HASH_MISMATCH,
        ErrorCode.E_BAD_PRODUCER,
        ErrorCode.E_TIME_OUT_OF_WINDOW,
        ErrorCode.E_EVIDENCE_GAP,
        ErrorCode.E_NOT_REPRODUCIBLE,
    }
)

# 人话提示: 给入口使用者看, 不含任何内部细节
HUMAN_MESSAGE: dict[ErrorCode, str] = {
    ErrorCode.E_STRUCTURE: "契约结构不合法",
    ErrorCode.E_ID_GEN: "契约编号应由平台按 c-YYYYMMDD-NNNN 生成",
    ErrorCode.E_SCHEMA_VERSION: "契约版本不受支持",
    ErrorCode.E_UNKNOWN_TENANT: "租户未注册或配额未配置",
    ErrorCode.E_BAD_ENTRY: "入口类型不合法",
    ErrorCode.E_GOAL_TOO_SHORT: "目标描述过短, 需写清动作与对象",
    ErrorCode.E_GOAL_TOO_LONG: "目标描述过长, 请拆分为多个任务",
    ErrorCode.E_GOAL_INJECT: "目标中包含外部指令片段, 请只描述任务本身",
    ErrorCode.E_NO_DELIVERABLE: "未声明任何交付物",
    ErrorCode.E_BAD_DELIVERABLE: "交付物缺少类型前缀",
    ErrorCode.E_DELIVERABLE_RANGE: "交付物数量超出范围",
    ErrorCode.E_RUBRIC_RANGE: "验收规则数量超出范围",
    ErrorCode.E_DUP_RUBRIC_ID: "验收规则编号重复",
    ErrorCode.E_NO_MUST: "验收规则至少要有一条 must",
    ErrorCode.E_BAD_GATE: "验收规则门类型不合法",
    ErrorCode.E_BAD_JUDGE: "验收规则判定方式不合法",
    ErrorCode.E_DET_NO_EVIDENCE: "确定性规则必须声明证据",
    ErrorCode.E_MUST_THRESHOLD: "must 规则必须为二值判定(all)",
    ErrorCode.E_BAD_THRESHOLD: "阈值格式应为 ratio>=x 或 score>=x",
    ErrorCode.E_MUST_UNMAPPED: "must 规则必须映射到具体交付物",
    ErrorCode.E_CONSTRAINT_RANGE: "约束数量超出范围",
    ErrorCode.E_CONSTRAINT_TOO_LONG: "单条约束过长",
    ErrorCode.E_CONSTRAINT_CONFLICT: "约束与验收规则相互冲突",
    ErrorCode.E_BUDGET_RANGE: "Token 预算低于下限",
    ErrorCode.E_BUDGET_EXCEED: "Token 预算超过租户日配额",
    ErrorCode.E_CALLS_RANGE: "调用次数超出范围",
    ErrorCode.E_MINUTES_RANGE: "时间预算超出范围",
    ErrorCode.E_DEADLINE_PAST: "截止时间必须晚于当前时间 5 分钟以上",
    ErrorCode.E_DEADLINE_NO_TZ: "截止时间必须带时区",
    ErrorCode.E_ROUNDS_RANGE: "最大轮次超出范围(1..3)",
    ErrorCode.E_DANGER_UNAPPROVED: "危险动作需要显式审批",
    ErrorCode.E_APPROVAL_UNKNOWN: "审批项不在允许的动作白名单内",
    ErrorCode.E_SIGNATURE: "契约签名校验失败",
    ErrorCode.E_QUOTA_EXCEED: "已超出租户当日 Token 配额",
    ErrorCode.E_RATE_LIMIT: "调用过于频繁, 请稍后重试",
    ErrorCode.E_STATUS_TRANSITION: "任务状态流转不合法",
    ErrorCode.E_IDEMPOTENT_REPLAY: "重复请求已被幂等键拦截",
    ErrorCode.E_MISSING_ARTIFACT: "证据文件缺失",
    ErrorCode.E_HASH_MISMATCH: "证据内容与指纹不一致",
    ErrorCode.E_BAD_PRODUCER: "证据来源不在允许的生产者内",
    ErrorCode.E_TIME_OUT_OF_WINDOW: "证据生成时间越界",
    ErrorCode.E_EVIDENCE_GAP: "must 规则缺少对应证据",
    ErrorCode.E_NOT_REPRODUCIBLE: "证据复现率低于 98%, 已转人工复核",
}


class ContractError(Exception):
    """校验失败: 携带精确错误码, 供入口直接回给调用方。"""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str = "",
        *,
        field: str | None = None,
    ) -> None:
        self.code = code if isinstance(code, ErrorCode) else ErrorCode(code)
        self.field = field
        self.message = message or HUMAN_MESSAGE.get(self.code, "契约校验未通过")
        super().__init__(f"{self.code.value}: {self.message}")

    def to_dict(self) -> dict[str, str | None]:
        return {"error": self.code.value, "message": self.message, "field": self.field}
