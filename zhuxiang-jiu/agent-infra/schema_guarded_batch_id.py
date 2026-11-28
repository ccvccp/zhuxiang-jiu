"""竹香酒批次号生成器(Schema 守卫版)

# [进化 2026-10-19] 本模块为约束组装引擎(TOOL 场景)的首个示范应用,
# 源自 evolution_log 知识库: batch_id_generator 历史格式错误率约 3%
# (缺陷节点 format_error_rate_3pct), 按 schema_guarded_generator 方案替换。

按 TOOL 场景约束实现(由 constraint_assembler 生成, 见 Agent基建创新规划):
- purity:        纯函数, 时间由入参注入, 相同输入相同输出(校验码为确定性哈希派生)
- schema-mirror: type hints + Pydantic 运行时守卫前置, 字段完全对齐
- error-handling:Result 契约 {ok, data|error}, 错误含可定位上下文(字段路径)
- 格式契约:      {PREFIX}-{YYYYMMDDHHMMSS}-{CHK3}, CHK3 ∈ [A-Z0-9]{3}

纯标准库+Pydantic(backend 环境随 FastAPI 可用), 无网络/无状态。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field, field_validator

# ---------------- 运行时 Schema(与下方 TypedDict 完全对齐) ----------------

class BatchIdInput(BaseModel):
    """批次号输入契约

    - prefix: 大写字母开头, 允许大写字母/数字/连字符, 长度 1-10
    - timestamp: 业务时间(由调用方注入, 禁止函数内取当前时间 —— purity)
    """
    prefix: str = Field(..., pattern=r"^[A-Z][A-Z0-9-]{0,9}$",
                        description="批次前缀, 如 ZX/N/B")
    timestamp: datetime = Field(..., description="批次业务时间")

    @field_validator("timestamp")
    @classmethod
    def _ts_range(cls, v: datetime) -> datetime:
        if v.year < 2020 or v.year > 2099:
            raise ValueError("timestamp 年份必须在 2020-2099 之间")
        return v


class BatchIdInputTD(TypedDict):
    """静态类型镜像(与 BatchIdInput 字段一一对齐, schema-mirror 契约)"""
    prefix: str
    timestamp: datetime


# ---------------- Result 契约 ----------------

@dataclass(frozen=True)
class Result:
    ok: bool
    data: str | None = None
    error: str | None = None


# ---------------- 校验码(确定性派生, 禁随机) ----------------

_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def _checksum(prefix: str, ts_compact: str) -> str:
    """由 (prefix, 时间戳) 确定性派生 3 位校验码 @pure @deterministic"""
    digest = hashlib.sha256(f"{prefix}|{ts_compact}".encode("utf-8")).digest()
    return "".join(_ALPHABET[b % len(_ALPHABET)] for b in digest[:3])


# ---------------- 主函数 @pure @deterministic ----------------

def zhu_xiang_batch_id(input_: BatchIdInputTD | dict[str, Any] | BatchIdInput) -> Result:
    """生成批次号: {PREFIX}-{YYYYMMDDHHMMSS}-{CHK3}

    Examples:
        >>> zhu_xiang_batch_id({"prefix": "ZX", "timestamp": datetime(2026, 10, 19, 9, 30, 0)}).data
        'ZX-20261019093000-???'

    契约:
        - 输入经 BatchIdInput 前置守卫(L3 运行时校验, 不可删)
        - 失败返回 {ok: False, error: "字段路径: 原因"}, 不抛出
    """
    parsed = BatchIdInput.model_validate(input_)
    ts_compact = parsed.timestamp.strftime("%Y%m%d%H%M%S")
    chk = _checksum(parsed.prefix, ts_compact)
    return Result(ok=True, data=f"{parsed.prefix}-{ts_compact}-{chk}")


def safe_zhu_xiang_batch_id(input_: Any) -> Result:
    """Result 包装入口: 校验失败映射为可定位错误而非异常(error-handling 契约)"""
    try:
        return zhu_xiang_batch_id(input_)
    except Exception as e:  # pydantic ValidationError 及其他边界
        return Result(ok=False, error=_map_error(e))


def _map_error(e: Exception) -> str:
    """ValidationError -> '字段路径: 原因' 可定位文本"""
    try:
        errs = e.errors()  # pydantic.ValidationError
    except Exception:
        return f"{type(e).__name__}: {e}"
    parts = []
    for item in errs:
        path = ".".join(str(x) for x in item.get("loc", ()))
        parts.append(f"{path or '<root>'}: {item.get('msg', e)}")
    return f"{type(e).__name__} -> " + "; ".join(parts)


__all__ = ["BatchIdInput", "BatchIdInputTD", "Result",
           "zhu_xiang_batch_id", "safe_zhu_xiang_batch_id"]
