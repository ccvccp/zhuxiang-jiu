"""Python 源码双哈希缓存键提取器(P1 · 方案文档"签名哈希分离"的 Python 落地)

# [进化 2026-10-19] 源自 Agent 基建方案文档第一命题(AST 提取器缓存):
# 单一内容哈希粒度太粗——改一行注释导致整文件及下游全部失效。
# 双哈希分离:
#   content_hash  = sha256(全文)            -> 控制 L1(语法树/全文解析结果)
#   signature_hash = sha256(导出符号签名)    -> 控制 L2(规则结果)与 L3(跨文件依赖)
# 语义: 函数体内部重构/注释润色/私有变量改名 -> 签名不变 -> 下游 L3 全命中。

签名提取范围(仅"影响外部消费者"的符号, 语义对齐文档"导出符号+类型签名+JSDoc"):
    - 模块级 def/async def: 名称/参数与注解/返回注解/decorator 名/docstring 首行
    - 模块级 class: 名称/基类/公开方法签名(同上粒度)
    - 模块级赋值的目标名(不含值)
    - 排除下划线开头的私有符号; 全部按名称排序保证规范化

纯标准库(ast/hashlib/json), @pure @deterministic。
"""
from __future__ import annotations

import ast
import hashlib
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class CacheKeys:
    content_hash: str
    signature_hash: str


def _first_doc_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node)
    return doc.strip().splitlines()[0] if doc else ""


def _ann(n: ast.expr | None) -> str:
    return ast.unparse(n) if n is not None else ""


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> list[str]:
    out = []
    for d in node.decorator_list:
        if isinstance(d, ast.Name):
            out.append(d.id)
        elif isinstance(d, ast.Attribute):
            out.append(d.attr)
        elif isinstance(d, ast.Call):
            inner = d.func
            out.append(getattr(inner, "attr", None) or getattr(inner, "id", "") or "call")
    return sorted(out)


def _func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict:
    args = node.args
    pos = [a.arg + (":" + _ann(a.annotation) if a.annotation else "")
           for a in args.posonlyargs + args.args]
    kw = [a.arg + (":" + _ann(a.annotation) if a.annotation else "")
          for a in args.kwonlyargs]
    return {
        "kind": "asyncdef" if isinstance(node, ast.AsyncFunctionDef) else "def",
        "params": pos + (["*" + (args.vararg.arg if args.vararg else "")] if args.vararg or args.kwonlyargs else []) + kw,
        "defaults": len(args.defaults),
        "returns": _ann(node.returns),
        "decorators": _decorator_names(node),
        "doc": _first_doc_line(node),
    }


def _class_sig(node: ast.ClassDef) -> dict:
    methods = {}
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and not item.name.startswith("_"):
            methods[item.name] = _func_sig(item)
    return {"bases": sorted(_ann(b) for b in node.bases),
            "decorators": _decorator_names(node),
            "doc": _first_doc_line(node),
            "public_methods": methods}


def extract_signature(source: str) -> dict:
    """提取模块导出符号的规范化签名(排序稳定, 可直接 JSON 序列化)"""
    tree = ast.parse(source)
    exports: dict[str, dict] = {}
    top_level_names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                exports[node.name] = _func_sig(node)
        elif isinstance(node, ast.ClassDef):
            if not node.name.startswith("_"):
                exports[node.name] = _class_sig(node)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and not t.id.startswith("_"):
                    top_level_names.append(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if not node.target.id.startswith("_"):
                top_level_names.append(node.target.id + ":" + _ann(node.annotation))
    return {"__all__": sorted(top_level_names), "symbols": exports}


def content_hash_of(source: str) -> str:
    """L1 键: 仅 O(n) 哈希, 零解析(热路径必须先走此键, 语义见 cache_manager)"""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def signature_hash_of(source: str) -> str:
    """L2/L3 键: 需一次 ast.parse(仅在 L1 miss 后计算)"""
    sig = extract_signature(source)
    return hashlib.sha256(
        json.dumps(sig, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def compute_cache_keys(source: str) -> CacheKeys:
    """双哈希组合(L1 miss 场景一次性取两键; 热路径请用 content_hash_of 先行)"""
    return CacheKeys(content_hash=content_hash_of(source),
                     signature_hash=signature_hash_of(source))


def extract_imports(source: str) -> set[str]:
    """提取 import 的模块名(依赖图边; from X import y 取 X)"""
    tree = ast.parse(source)
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.add(a.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.level == 0:
                mods.add(node.module)
    return mods
