# -*- coding: utf-8 -*-
"""Hive 平台(W1 地基)。

模块边界:
- errors      错误码体系(表 69-1 / 代码 71-1), 对外只暴露 码 + 人话提示
- schema      结构层(pydantic), 只认字段与类型
- validator   语义层, 输出精确错误码(代码 69-1 的完整版)
- scoring     表 69-3 计分与边界规则
- budget_fuse / prompt_prefix / xrouter / compress  四机制纯函数(代码 29-1~29-4)
"""
from __future__ import annotations

__version__ = "0.1.0"
