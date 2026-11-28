"""py_ast_cache 单元测试: 双哈希语义 + L3 传播 + 三组基准(真实大文件)

运行: python -m pytest agent-infra/py_ast_cache/ -v
"""
import os
import sys
import time
from pathlib import Path

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # agent-infra/

from py_ast_cache.cache_keys import compute_cache_keys, extract_imports, extract_signature  # noqa: E402
from py_ast_cache.cache_manager import ASTCacheManager  # noqa: E402
from py_ast_cache.dependency_graph import DependencyGraph  # noqa: E402

SRC_V1 = '''"""模块文档"""
import os
from typing import Any


def add(a: int, b: int) -> int:
    """求和"""
    return a + b


class Parser:
    """解析器"""

    def parse(self, text: str) -> dict:
        return {"ok": True}


def _private_helper(x):
    return x * 2


VERSION = "1.0"
'''

# 仅函数体加注释/日志(签名应不变)
SRC_V2_BODY_ONLY = SRC_V1.replace(
    "return a + b",
    "import time as _t  # 内部改动\n    _t.time()\n    return a + b  # 注释润色",
)

# 修改导出函数签名(签名应变)
SRC_V3_SIG_CHANGED = SRC_V1.replace(
    "def add(a: int, b: int) -> int:",
    "def add(a: int, b: int, *, scale: float = 1.0) -> float:",
)


class TestDualHash:
    def test_content_hash_changes_on_any_edit(self):
        k1, k2 = compute_cache_keys(SRC_V1), compute_cache_keys(SRC_V2_BODY_ONLY)
        assert k1.content_hash != k2.content_hash

    def test_signature_hash_stable_on_body_only_change(self):
        """文档核心卖点的 Python 断言: 内部重构不失效下游"""
        k1, k2 = compute_cache_keys(SRC_V1), compute_cache_keys(SRC_V2_BODY_ONLY)
        assert k1.signature_hash == k2.signature_hash

    def test_signature_hash_changes_on_signature_edit(self):
        k1, k3 = compute_cache_keys(SRC_V1), compute_cache_keys(SRC_V3_SIG_CHANGED)
        assert k1.signature_hash != k3.signature_hash

    def test_private_symbol_not_in_signature(self):
        sig = extract_signature(SRC_V1)
        assert "_private_helper" not in sig["symbols"]
        assert set(sig["symbols"]) == {"add", "Parser"}
        assert sig["symbols"]["add"]["returns"] == "int"
        assert sig["symbols"]["Parser"]["public_methods"]["parse"]["params"] == ["self", "text:str"]

    def test_doc_first_line_captured(self):
        sig = extract_signature(SRC_V1)
        assert sig["symbols"]["add"]["doc"] == "求和"

    def test_deterministic_keys(self):
        assert compute_cache_keys(SRC_V1) == compute_cache_keys(SRC_V1)

    def test_extract_imports(self):
        assert extract_imports(SRC_V1) == {"os", "typing"}


class TestDependencyGraph:
    def test_signature_stable_no_propagation(self):
        """调用协议: update 返回 False(签名未变) -> 不触发传播, 下游不脏"""
        g = DependencyGraph()
        g.update("b.py", "S1", set())
        g.update("a.py", "S2", {"b.py"})
        changed = g.update("b.py", "S1", set())  # 同签名
        assert changed is False
        # 协议: 签名未变不调用 get_dirty_files; 即便查询 b 自身也不含 a
        assert g.dependents_of("b.py") == {"a.py"}
        assert g.get_dirty_files(["a.py"]) == {"a.py"}  # a 自身变更不反查上游

    def test_signature_change_propagates(self):
        g = DependencyGraph()
        g.update("c.py", "S1", set())
        g.update("b.py", "S2", {"c.py"})
        g.update("a.py", "S3", {"b.py"})
        assert g.update("c.py", "S1X", set()) is True
        assert g.get_dirty_files(["c.py"]) == {"c.py", "b.py", "a.py"}  # 级联

    def test_dependents_of(self):
        g = DependencyGraph()
        g.update("b.py", "S2", {"c.py"})
        g.update("a.py", "S3", {"b.py"})
        assert g.dependents_of("c.py") == {"b.py"}


class TestCacheManager:
    def _mgr(self):
        return ASTCacheManager()

    def test_l1_hit_on_identical_source(self):
        m = self._mgr()
        calls = []

        def compute(src):
            calls.append(1)
            return {"symbols": len(extract_signature(src)["symbols"])}

        r1 = m.get_or_compute("m.py", SRC_V1, compute)
        r2 = m.get_or_compute("m.py", SRC_V1, compute)
        assert (r1.cache_hit, r2.cache_hit) == ("miss", "l1")
        assert len(calls) == 1 and r1.result == r2.result

    def test_l2_hit_on_body_only_change(self):
        """增量场景: 改函数体不重算(文档实测收益 +35% 命中率的机制)"""
        m = self._mgr()
        calls = []

        def compute(src):
            calls.append(1)
            return {"n": len(src)}

        m.get_or_compute("m.py", SRC_V1, compute)
        r = m.get_or_compute("m.py", SRC_V2_BODY_ONLY, compute)
        assert r.cache_hit == "l2"
        assert len(calls) == 1

    def test_miss_on_signature_change(self):
        m = self._mgr()
        calls = []

        def compute(src):
            calls.append(1)
            return src[:8]

        m.get_or_compute("m.py", SRC_V1, compute)
        r = m.get_or_compute("m.py", SRC_V3_SIG_CHANGED, compute)
        assert r.cache_hit == "miss" and len(calls) == 2

    def test_stats_hit_rate(self):
        m = self._mgr()
        compute = lambda s: len(s)  # noqa: E731
        m.get_or_compute("a.py", SRC_V1, compute)
        m.get_or_compute("a.py", SRC_V1, compute)      # l1
        m.get_or_compute("a.py", SRC_V2_BODY_ONLY, compute)  # l2
        assert m.stats == {"l1": 1, "l2": 1, "miss": 1}


# ============================================================
# 三组基准(方案文档方法论: 冷启动/热运行/签名未变 必须分开报告)
# fixture: backend/repositories/product_repository.py(1600+ 行真实文件)
# ============================================================

FIXTURE = Path(HERE).parents[1] / "backend" / "repositories" / "product_repository.py"


@pytest.mark.skipif(not FIXTURE.exists(), reason="fixture 不存在")
class TestBenchmarkThreeGroups:
    SRC = FIXTURE.read_text(encoding="utf-8")

    def bench(self, fn, *, iterations: int) -> float:
        best = float("inf")
        for _ in range(iterations):
            t0 = time.perf_counter()
            fn()
            best = min(best, time.perf_counter() - t0)
        return best * 1000  # ms

    def test_cold_warm_signature_bench(self):
        """三组基准; L1 必须显著快于冷路径(零解析), L2 不慢于冷路径(免业务重算)"""
        src = self.SRC
        cold = self.bench(lambda: extract_signature(src), iterations=5)
        m = ASTCacheManager()
        m.get_or_compute("f.py", src, lambda s: extract_signature(s))
        warm = self.bench(
            lambda: m.get_or_compute("f.py", src, lambda s: extract_signature(s)),
            iterations=50)
        body_changed = src.replace("# 初始产品清单", "# 初始产品清单(注释润色)")
        assert compute_cache_keys(src).signature_hash == \
            compute_cache_keys(body_changed).signature_hash
        sig_hit = self.bench(
            lambda: m.get_or_compute("f.py", body_changed,
                                     lambda s: extract_signature(s)),
            iterations=50)
        print(f"\n[基准] 冷启动={cold:.2f}ms 热L1={warm:.3f}ms 签名未变L2={sig_hit:.3f}ms")
        assert warm < cold * 0.2, "L1 命中必须零解析级(显著快)"
        assert sig_hit <= cold * 1.1, "L2 命中不应慢于冷路径"
