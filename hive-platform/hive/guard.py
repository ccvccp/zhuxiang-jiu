# -*- coding: utf-8 -*-
"""人工保留点守卫(第 66 章表 66-1, 代码 66-1 guard.py)。

validator 只在"契约文本"层面要求 approvals 里有对应字样; 本模块负责
"动作真正被执行前"的最后一道拦截, 两者职责不重叠:

- validator: 契约里写了危险动作却没写审批 → 拒绝受理(受理期);
- guard:     执行期按动作分类, 危险动作必须有**人类签名**的审批记录,
             且签名 15 分钟内有效、动作/契约/审批人三者绑定。

不可委托原则: 七类动作无论 agent 多确信, 都必须人类签名, 不允许"自动批准"。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from hive.errors import ContractError, ErrorCode
from hive.validator import APPROVAL_ACTIONS, SECRET_ENV

# 与 validator.DANGEROUS_ACTIONS 同名, 另加两类执行期才看得见的动作
GUARDED_ACTIONS: dict[str, tuple[str, ...]] = {
    "delete": ("删除", "删掉", "清空", "drop table", "rm -rf", "delete file"),
    "publish": ("发布上线", "发布到生产", "上线", "部署到生产", "推送生产"),
    "merge": ("合并分支", "合入主干", "merge 到", "rebase 到主干"),
    "pay": ("付款", "支付", "转账", "退款"),
    "grant": ("授权", "提权", "加权限", "授予权限"),
    "send_external": ("外发", "发送给外部", "群发邮件", "推送到外部", "webhook 外发"),
    "modify_prod_config": ("改生产配置", "修改线上参数", "调整生产环境变量", "改 nginx 生产"),
}

APPROVAL_TTL = timedelta(minutes=15)
SIGNED_FIELDS: tuple[str, ...] = ("action", "contract_id", "approver", "approved_at")


class GuardVerdict(StrEnum):
    ALLOW = "allow"            # 普通动作, 直接放行
    NEED_HUMAN = "need_human"  # 危险动作, 缺人类签名
    DENY = "deny"              # 动作本身不被允许执行


def guarded_actions() -> tuple[str, ...]:
    return tuple(GUARDED_ACTIONS)


def classify(action: str) -> GuardVerdict:
    """未知动作按普通动作处理; 危险动作一律 NEED_HUMAN。"""
    return GuardVerdict.NEED_HUMAN if str(action) in GUARDED_ACTIONS else GuardVerdict.ALLOW


def scan(text: str) -> tuple[str, ...]:
    """从自然语言里识别危险动作, 按动作固定顺序返回(去重且稳定)。"""
    body = str(text or "")
    hits = [
        action
        for action, words in GUARDED_ACTIONS.items()
        if any(word in body for word in words)
    ]
    return tuple(hits)


def scan_contract(contract: dict) -> tuple[str, ...]:
    """契约文本 + 约束一起扫, 避免"正文说不要删, 约束里写删"。"""
    parts = [str(contract.get("goal") or "")]
    parts.extend(str(x) for x in (contract.get("constraints") or []))
    return scan("\n".join(parts))


def missing_approvals(contract: dict) -> tuple[str, ...]:
    """契约里出现了危险动作但 approvals 未覆盖 → 返回缺口动作。"""
    approvals = {str(x) for x in (contract.get("approvals") or [])}
    return tuple(a for a in scan_contract(contract) if a not in approvals)


# ---------------------------------------------------------------- 人类签名
def _canonical(payload: dict) -> bytes:
    body = {k: payload.get(k) for k in SIGNED_FIELDS}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _secret(secret: str | None) -> str:
    return secret or _load_env_secret()


def _load_env_secret() -> str:
    value = os.environ.get(SECRET_ENV, "")
    if not value:
        raise ContractError(ErrorCode.E_SIGNATURE, "审批签名密钥未配置", field="signature")
    return value


def human_sign(
    action: str,
    contract_id: str,
    approver: str,
    *,
    secret: str | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """人类审批留痕: 返回可直接入库的签名记录。"""
    if str(action) not in GUARDED_ACTIONS:
        raise ContractError(ErrorCode.E_APPROVAL_UNKNOWN, f"动作 {action} 不在守卫白名单", field="approvals")
    who = str(approver or "").strip()
    if not who:
        raise ContractError(ErrorCode.E_DANGER_UNAPPROVED, "审批人不能为空", field="approvals")

    ref = now or datetime.now(timezone.utc)
    payload = {
        "action": str(action),
        "contract_id": str(contract_id or ""),
        "approver": who,
        "approved_at": ref.astimezone(timezone.utc).isoformat(),
    }
    key = _secret(secret)
    digest = hmac.new(key.encode("utf-8"), _canonical(payload), hashlib.sha256).hexdigest()
    return {**payload, "signature": digest}


def verify_human(
    record: dict,
    *,
    secret: str | None = None,
    now: datetime | None = None,
) -> None:
    """校验人类审批签名: 绑定动作 + 契约 + 审批人, 且 15 分钟内有效。"""
    got = str((record or {}).get("signature") or "")
    if not got:
        raise ContractError(ErrorCode.E_DANGER_UNAPPROVED, "缺少人类审批签名", field="approvals")

    key = _secret(secret)
    want = hmac.new(key.encode("utf-8"), _canonical(record or {}), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(got, want):
        raise ContractError(ErrorCode.E_DANGER_UNAPPROVED, "人类审批签名不匹配", field="approvals")

    approved_at = record.get("approved_at")
    try:
        ts = datetime.fromisoformat(str(approved_at).replace("Z", "+00:00"))
    except ValueError:
        raise ContractError(ErrorCode.E_DANGER_UNAPPROVED, "审批时间格式非法", field="approvals") from None
    if ts.tzinfo is None:
        raise ContractError(ErrorCode.E_DANGER_UNAPPROVED, "审批时间必须带时区", field="approvals")
    ref = now or datetime.now(timezone.utc)
    if abs(ref - ts) > APPROVAL_TTL:
        raise ContractError(ErrorCode.E_DANGER_UNAPPROVED, "人类审批已过期(超过 15 分钟)", field="approvals")


def require_human(action: str, *, approvals: list[dict] | None, contract_id: str = "",
                  secret: str | None = None, now: datetime | None = None) -> dict:
    """执行期总闸: 普通动作直接放行, 危险动作必须命中一条有效人类签名。

    返回 evidence 供审计(谁批的、什么时候、批的哪条契约)。
    """
    verdict = classify(action)
    if verdict is GuardVerdict.ALLOW:
        return {"action": str(action), "verdict": verdict.value, "approval": None}

    for record in approvals or []:
        if str(record.get("action") or "") != str(action):
            continue
        if str(record.get("contract_id") or "") != str(contract_id or ""):
            continue
        verify_human(record, secret=secret, now=now)
        return {"action": str(action), "verdict": "approved", "approval": record}

    raise ContractError(
        ErrorCode.E_DANGER_UNAPPROVED,
        f"动作 {action} 需人类签名审批, 当前无有效签名",
        field="approvals",
    )


def contract_guard(contract: dict) -> dict:
    """受理期快检: 契约内的危险动作是否都被 approvals 覆盖(不验签)。"""
    gaps = missing_approvals(contract)
    return {
        "contract_id": str(contract.get("contract_id") or ""),
        "actions": list(scan_contract(contract)),
        "missing": list(gaps),
        "ok": not gaps,
    }


def vocabulary_ok() -> bool:
    """自查: validator 的审批白名单必须是守卫白名单的子集。"""
    return set(APPROVAL_ACTIONS) <= set(GUARDED_ACTIONS)
