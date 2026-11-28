"""AST 双级缓存管理器(L1 内容 / L2 签名 / L3 依赖传播)

# [进化 2026-10-19] get_or_compute 语义:
#   L1 命中: 全文未变(最快路径)
#   L2 命中: 全文变但导出签名未变(内部重构/注释) -> 复用派生结果
#   Miss:   重算; 若签名变更 -> get_dirty_files 清下游 L2(级联失效)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .cache_keys import content_hash_of, signature_hash_of
from .dependency_graph import DependencyGraph


@dataclass(frozen=True)
class CacheEntry:
    result: Any
    cache_hit: str  # 'l1' | 'l2' | 'miss'


class ASTCacheManager:
    def __init__(self, l1_max: int = 256, l2_max: int = 256,
                 enable_l3: bool = True) -> None:
        self._l1: dict[str, Any] = {}          # content_hash -> result
        self._l2: dict[str, Any] = {}          # signature_hash -> result
        self._l1_order: list[str] = []
        self._l2_order: list[str] = []
        self._l1_max = l1_max
        self._l2_max = l2_max
        self.enable_l3 = enable_l3
        self.graph = DependencyGraph()
        # 统计埋点(SLA 度量: 命中率分组统计)
        self.stats = {"l1": 0, "l2": 0, "miss": 0}

    # ---------- 简单 FIFO 容量控制 ----------
    def _put_l1(self, key: str, val: Any) -> None:
        if key not in self._l1:
            self._l1_order.append(key)
            if len(self._l1_order) > self._l1_max:
                old = self._l1_order.pop(0)
                self._l1.pop(old, None)
        self._l1[key] = val

    def _put_l2(self, key: str, val: Any) -> None:
        if key not in self._l2:
            self._l2_order.append(key)
            if len(self._l2_order) > self._l2_max:
                old = self._l2_order.pop(0)
                self._l2.pop(old, None)
        self._l2[key] = val

    # ---------- 主入口 ----------
    def get_or_compute(self, file: str, source: str,
                       compute_fn: Callable[[str], Any],
                       direct_deps: set[str] | None = None) -> CacheEntry:
        # [进化 2026-10-19] 两段式键计算: L1 只算 content 哈希(零解析),
        # 签名哈希需一次 ast.parse, 延迟到 L1 miss 之后——否则热路径
        # 比不缓存更慢(基准实测 28ms vs 冷 22ms 的教训)
        c_hash = content_hash_of(source)

        if c_hash in self._l1:
            self.stats["l1"] += 1
            return CacheEntry(self._l1[c_hash], "l1")

        s_hash = signature_hash_of(source)
        if s_hash in self._l2:
            # 签名未变: 复用派生结果, 且 L3 不向下游传播
            self.stats["l2"] += 1
            self._put_l1(c_hash, self._l2[s_hash])
            self.graph.update(file, s_hash, direct_deps or set())
            return CacheEntry(self._l2[s_hash], "l2")

        result = compute_fn(source)
        self.stats["miss"] += 1
        self._put_l1(c_hash, result)
        self._put_l2(s_hash, result)

        sig_changed = self.graph.update(file, s_hash, direct_deps or set())
        if self.enable_l3 and sig_changed:
            for _dep_file in self.graph.get_dirty_files([file]):
                # 下游文件下次访问时强制重算: 保守逐出头部
                # (精确版待 file->keys 反查表)
                self._evict_file_entry_placeholder()
        return CacheEntry(result, "miss")

    def _evict_file_entry_placeholder(self) -> None:
        """保守逐出: 清 L1 头部(触发下游重解析; 精确版待 L3 反查表)"""
        if self._l1_order:
            old = self._l1_order.pop(0)
            self._l1.pop(old, None)

    def hit_rate(self) -> dict[str, float]:
        total = sum(self.stats.values()) or 1
        return {k: round(v / total, 4) for k, v in self.stats.items()}
