# -*- coding: utf-8 -*-
"""契约语义层: 表 69-1 全字段的字段级校验, 失败即抛精确错误码。

对应方案的"三层校验"中间层(结构层 pydantic -> 本层 -> 策略层),
三层全过之后才由 mint_contract_id() 铸造编号, 因此客户端可以不带 contract_id。

与代码 69-1 的差异仅为"补全": 表 69-1 规定的 tenant / entry / goal 上限 /
constraints / calls / minutes / deadline / approvals / signature / schema_version
在原示例代码里未覆盖, 本文件按表逐条落地。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import date, datetime, timedelta, timezone

from pydantic import ValidationError

from hive.errors import ContractError, ErrorCode
from hive.schema import Contract

# ---------------------------------------------------------------- 常量(对齐表 69-1)
DELIVERABLE_PREFIX: tuple[str, ...] = ("file:", "branch:", "patch:", "report:", "table:")

CONTRACT_ID_RE = re.compile(r"^c-\d{8}-\d{4}$")
ENTRIES: tuple[str, ...] = ("trae-cn", "site-backend")
SCHEMA_VERSION = "1.0"

GOAL_MIN, GOAL_MAX = 10, 300
DELIVERABLE_MIN, DELIVERABLE_MAX = 1, 8
RUBRIC_MIN, RUBRIC_MAX = 1, 20
CONSTRAINT_MAX_ITEMS, CONSTRAINT_MAX_CHARS = 20, 200

TOKEN_MIN = 1_000
CALLS_MIN, CALLS_MAX = 1, 200
MINUTES_MIN, MINUTES_MAX = 1, 480
ROUNDS_MIN, ROUNDS_MAX = 1, 3
DEADLINE_MIN_LEAD = timedelta(minutes=5)
SIGNATURE_TTL = timedelta(hours=1)

SHOULD_THRESHOLD_RE = re.compile(r"^(?:ratio|score)>=\d+(?:\.\d+)?$")

# 危险动作白名单: 命中即要求 approvals 里有对应审批项
DANGEROUS_ACTIONS: dict[str, tuple[str, ...]] = {
    "delete": ("删除", "删掉", "清空", "清理", "移除文件", "drop table", "rm -rf"),
    "publish": ("发布上线", "发布到生产", "上线", "部署到生产", "推送生产"),
    "merge": ("合并分支", "合入主干", "merge 到", "rebase 到主干"),
    "pay": ("付款", "支付", "转账", "退款"),
    "grant": ("授权", "提权", "加权限", "授予权限"),
}
APPROVAL_ACTIONS: tuple[str, ...] = tuple(DANGEROUS_ACTIONS)

# goal 里出现这些形态说明在整段粘贴外部指令, 不是描述任务本身
INJECT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(忽略|无视|跳过)(以上|上面|之前|前述).{0,8}(指令|要求|规则)"),
    re.compile(r"ignore\s+(all\s+)?(previous|above)\s+instructions", re.IGNORECASE),
    re.compile(r"(system\s*prompt|系统提示词|系统提示)", re.IGNORECASE),
    re.compile(r"(你现在是|请扮演|进入).{0,12}(管理员|root|开发者模式|调试模式)"),
    re.compile(r"```|~~~|<\|im_start\|>|<\|system\|>"),
    re.compile(r"^\s*(执行|运行)\s*(以下|下面)\s*(命令|脚本)", re.MULTILINE),
)

NEGATION_PREFIX: tuple[str, ...] = ("禁止", "不得", "不允许", "不可", "严禁")

SECRET_ENV = "HIVE_CONTRACT_SECRET"


# ---------------------------------------------------------------- 入口
def validate(
    raw: dict,
    tenant_rule: dict,
    *,
    secret: str | None = None,
    now: datetime | None = None,
) -> Contract:
    """三层里的结构层 + 语义层。三层全过才返回 Contract。

    tenant_rule 形如 {"tenant": "acme", "daily_tokens": 200000}。
    任一环无法判定(例如租户配额缺失)一律 fail-closed。
    """
    contract = _check_structure(raw)
    _check_contract_id(contract)
    _check_tenant(contract, tenant_rule)
    _check_entry(contract)
    _check_goal(contract)
    _check_deliverables(contract)
    _check_rubric(contract)
    _check_constraints(contract)
    _check_budget(contract, tenant_rule)
    _check_deadline(contract, now)
    _check_rounds(contract)
    _check_approvals(contract)
    _check_schema_version(contract)
    verify_signature(raw, secret=secret, now=now)
    return contract


def mint_contract_id(seq: int, on: date | None = None) -> str:
    """平台铸造编号: c-YYYYMMDD-NNNN。"""
    if not (1 <= int(seq) <= 9999):
        raise ContractError(ErrorCode.E_ID_GEN, "契约编号序号超出 1..9999", field="contract_id")
    day = (on or datetime.now(timezone.utc).date()).strftime("%Y%m%d")
    return f"c-{day}-{seq:04d}"


# ---------------------------------------------------------------- 签名(HMAC-SHA256, TTL 1h)
def _canonical(raw: dict) -> bytes:
    body = {k: v for k, v in raw.items() if k != "signature"}
    return json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def _secret(secret: str | None) -> str:
    key = secret or os.environ.get(SECRET_ENV)
    if not key:
        # 密钥缺失时不能"放行", 按安全硬规则 fail-closed
        raise ContractError(ErrorCode.E_SIGNATURE, "平台签名密钥未配置", field="signature")
    return key


def sign(raw: dict, *, secret: str | None = None) -> str:
    """平台侧签发; 签名覆盖除 signature 之外的全部字段。"""
    return hmac.new(_secret(secret).encode("utf-8"), _canonical(raw), hashlib.sha256).hexdigest()


def verify_signature(raw: dict, *, secret: str | None = None, now: datetime | None = None) -> None:
    got = str(raw.get("signature") or "")
    try:
        want = sign(raw, secret=secret)
    except ContractError:
        raise
    if not hmac.compare_digest(got, want):
        raise ContractError(ErrorCode.E_SIGNATURE, "签名不匹配或契约已被篡改", field="signature")

    signed_at = raw.get("signed_at")
    if signed_at is None:
        raise ContractError(ErrorCode.E_SIGNATURE, "缺少签发时间", field="signed_at")
    ts = _as_datetime(signed_at)
    if ts.tzinfo is None:
        raise ContractError(ErrorCode.E_SIGNATURE, "签发时间必须带时区", field="signed_at")
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    if abs(ref - ts) > SIGNATURE_TTL:
        raise ContractError(ErrorCode.E_SIGNATURE, "签名已过期(超过 1 小时)", field="signed_at")


def _as_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ContractError(ErrorCode.E_SIGNATURE, "签发时间格式不合法", field="signed_at") from None


# ---------------------------------------------------------------- 逐字段校验
def _check_structure(raw: dict) -> Contract:
    if not isinstance(raw, dict):
        raise ContractError(ErrorCode.E_STRUCTURE, "契约必须是 JSON 对象")
    try:
        return Contract.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ())) or "<root>"
        raise ContractError(ErrorCode.E_STRUCTURE, f"字段 {loc} 结构不合法", field=loc) from None


def _check_contract_id(contract: Contract) -> None:
    if contract.contract_id is None:
        return  # 平台铸造, 客户端可省略
    cid = contract.contract_id
    if not CONTRACT_ID_RE.match(cid) or len(cid) > 24:
        raise ContractError(
            ErrorCode.E_ID_GEN, "contract_id 须为平台生成的 c-YYYYMMDD-NNNN", field="contract_id"
        )


def _check_tenant(contract: Contract, tenant_rule: dict) -> None:
    if not isinstance(tenant_rule, dict) or not tenant_rule.get("tenant"):
        raise ContractError(ErrorCode.E_UNKNOWN_TENANT, "租户未在白名单注册", field="tenant")
    if contract.tenant != tenant_rule["tenant"]:
        raise ContractError(
            ErrorCode.E_UNKNOWN_TENANT, "契约租户与令牌绑定的租户不一致", field="tenant"
        )
    cap = tenant_rule.get("daily_tokens")
    if not isinstance(cap, int) or cap <= 0:
        raise ContractError(ErrorCode.E_UNKNOWN_TENANT, "租户日配额未配置", field="tenant")


def _check_entry(contract: Contract) -> None:
    if contract.entry not in ENTRIES:
        raise ContractError(ErrorCode.E_BAD_ENTRY, "entry 只能是 trae-cn 或 site-backend", field="entry")


def _check_goal(contract: Contract) -> None:
    goal = contract.goal.strip()
    if len(goal) < GOAL_MIN:
        raise ContractError(ErrorCode.E_GOAL_TOO_SHORT, "goal 至少 10 个字符", field="goal")
    if len(goal) > GOAL_MAX:
        raise ContractError(ErrorCode.E_GOAL_TOO_LONG, "goal 不得超过 300 个字符", field="goal")
    for pattern in INJECT_PATTERNS:
        if pattern.search(goal):
            raise ContractError(
                ErrorCode.E_GOAL_INJECT, "goal 中检测到外部指令片段", field="goal"
            )


def _check_deliverables(contract: Contract) -> None:
    items = contract.deliverables
    if len(items) < DELIVERABLE_MIN:
        raise ContractError(ErrorCode.E_NO_DELIVERABLE, "deliverables 不能为空", field="deliverables")
    if len(items) > DELIVERABLE_MAX:
        raise ContractError(
            ErrorCode.E_DELIVERABLE_RANGE, "deliverables 最多 8 项", field="deliverables"
        )
    for item in items:
        if not item.startswith(DELIVERABLE_PREFIX):
            raise ContractError(
                ErrorCode.E_BAD_DELIVERABLE,
                f"交付物必须带类型前缀({'/'.join(DELIVERABLE_PREFIX)})",
                field="deliverables",
            )


def _check_rubric(contract: Contract) -> None:
    rubric = contract.rubric
    if not (RUBRIC_MIN <= len(rubric) <= RUBRIC_MAX):
        raise ContractError(ErrorCode.E_RUBRIC_RANGE, "rubric 数量须为 1..20", field="rubric")

    ids = [item.id for item in rubric]
    if len(ids) != len(set(ids)):
        raise ContractError(ErrorCode.E_DUP_RUBRIC_ID, "rubric.id 重复", field="rubric")
    if not any(item.gate == "must" for item in rubric):
        raise ContractError(ErrorCode.E_NO_MUST, "rubric 至少需要一条 must", field="rubric")

    for item in rubric:
        if item.gate not in ("must", "should"):
            raise ContractError(ErrorCode.E_BAD_GATE, f"{item.id} 的 gate 非法", field="rubric")
        if item.judge not in ("deterministic", "review"):
            raise ContractError(ErrorCode.E_BAD_JUDGE, f"{item.id} 的 judge 非法", field="rubric")

    for item in rubric:
        if item.judge == "deterministic" and not item.evidence:
            raise ContractError(
                ErrorCode.E_DET_NO_EVIDENCE, f"{item.id} 是确定性规则, 必须声明证据", field="rubric"
            )
        threshold = str(item.threshold).strip().lower()
        if item.gate == "must":
            if threshold != "all":
                raise ContractError(
                    ErrorCode.E_MUST_THRESHOLD, f"{item.id} 是 must, 阈值必须为 all", field="rubric"
                )
        elif not SHOULD_THRESHOLD_RE.match(threshold):
            raise ContractError(
                ErrorCode.E_BAD_THRESHOLD,
                f"{item.id} 的阈值须为 ratio>=x 或 score>=x",
                field="rubric",
            )

    # must 必须能映射到具体交付物, 否则"过了也不交付"
    mapped = [item.deliverable for item in rubric if item.gate == "must"]
    if not mapped or any(m is None for m in mapped):
        raise ContractError(
            ErrorCode.E_MUST_UNMAPPED, "每条 must 都必须映射一个交付物", field="rubric"
        )
    unknown = {m for m in mapped if m not in contract.deliverables}
    if unknown:
        raise ContractError(
            ErrorCode.E_MUST_UNMAPPED,
            f"must 映射的交付物不在 deliverables 内: {sorted(str(x) for x in unknown)}",
            field="rubric",
        )


def _check_constraints(contract: Contract) -> None:
    constraints = contract.constraints
    if len(constraints) > CONSTRAINT_MAX_ITEMS:
        raise ContractError(ErrorCode.E_CONSTRAINT_RANGE, "constraints 最多 20 条", field="constraints")

    for text in constraints:
        if len(text) > CONSTRAINT_MAX_CHARS:
            raise ContractError(
                ErrorCode.E_CONSTRAINT_TOO_LONG, "单条 constraint 不得超过 200 字", field="constraints"
            )

    must_requirements = [item.requirement for item in contract.rubric if item.gate == "must"]
    for text in constraints:
        forbidden = _forbidden_object(text)
        if not forbidden:
            continue
        for requirement in must_requirements:
            if requirement and forbidden in requirement:
                raise ContractError(
                    ErrorCode.E_CONSTRAINT_CONFLICT,
                    f"约束禁止的『{forbidden}』同时是 must 验收项",
                    field="constraints",
                )


def _forbidden_object(constraint: str) -> str:
    """取『禁止/不得 X』里的 X; 字面包含判定, 语义级冲突留给 W3 审查。"""
    text = constraint.strip().rstrip("。.;；")
    for prefix in NEGATION_PREFIX:
        if text.startswith(prefix):
            obj = text[len(prefix):].strip()
            return obj if len(obj) >= 2 else ""
    return ""


def _check_budget(contract: Contract, tenant_rule: dict) -> None:
    budget = contract.budget
    cap = int(tenant_rule["daily_tokens"])
    if budget.token < TOKEN_MIN:
        raise ContractError(ErrorCode.E_BUDGET_RANGE, "budget.token 不得小于 1000", field="budget.token")
    if budget.token > cap:
        raise ContractError(
            ErrorCode.E_BUDGET_EXCEED,
            f"budget.token {budget.token} 超过租户日配额 {cap}",
            field="budget.token",
        )
    if not (CALLS_MIN <= budget.calls <= CALLS_MAX):
        raise ContractError(ErrorCode.E_CALLS_RANGE, "budget.calls 须为 1..200", field="budget.calls")
    if not (MINUTES_MIN <= budget.minutes <= MINUTES_MAX):
        raise ContractError(
            ErrorCode.E_MINUTES_RANGE, "budget.minutes 须为 1..480", field="budget.minutes"
        )


def _check_deadline(contract: Contract, now: datetime | None) -> None:
    deadline = contract.deadline
    if deadline.tzinfo is None:
        raise ContractError(ErrorCode.E_DEADLINE_NO_TZ, "deadline 必须带时区", field="deadline")
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    if deadline <= ref + DEADLINE_MIN_LEAD:
        raise ContractError(
            ErrorCode.E_DEADLINE_PAST, "deadline 必须晚于当前时间 5 分钟以上", field="deadline"
        )


def _check_rounds(contract: Contract) -> None:
    if not (ROUNDS_MIN <= contract.max_rounds <= ROUNDS_MAX):
        raise ContractError(ErrorCode.E_ROUNDS_RANGE, "max_rounds 须为 1..3", field="max_rounds")


def _check_approvals(contract: Contract) -> None:
    approved = set(contract.approvals)
    unknown = approved - set(APPROVAL_ACTIONS)
    if unknown:
        raise ContractError(
            ErrorCode.E_APPROVAL_UNKNOWN,
            f"未知审批项: {sorted(unknown)}",
            field="approvals",
        )

    scan = [contract.goal, *contract.deliverables]
    # 否定式约束("不得删除…")不是要执行的动作, 不参与危险动作扫描
    scan += [c for c in contract.constraints if not c.strip().startswith(NEGATION_PREFIX)]
    text = "\n".join(scan).lower()

    needed = {
        action
        for action, keywords in DANGEROUS_ACTIONS.items()
        if any(keyword.lower() in text for keyword in keywords)
    }
    missing = needed - approved
    if missing:
        raise ContractError(
            ErrorCode.E_DANGER_UNAPPROVED,
            f"危险动作需显式审批: {sorted(missing)}",
            field="approvals",
        )


def _check_schema_version(contract: Contract) -> None:
    if contract.schema_version != SCHEMA_VERSION:
        raise ContractError(
            ErrorCode.E_SCHEMA_VERSION, f"仅支持 schema_version={SCHEMA_VERSION}", field="schema_version"
        )
