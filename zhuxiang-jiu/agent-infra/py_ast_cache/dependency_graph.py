"""L3 跨文件依赖图与失效传播(P1 · 方案文档 DependencyGraph 的 Python 落地)

# [进化 2026-10-19] 核心语义: 签名哈希未变 -> 不向下游传播失效(避免级联重算);
# 签名变更 -> 沿依赖闭包标记 dirty。edges 记录 file -> 其依赖的直接文件集。
"""
from __future__ import annotations


class DependencyGraph:
    """file -> direct_deps 有向图; 反向查询依赖闭包(谁直接/间接依赖我)"""

    def __init__(self) -> None:
        self._deps: dict[str, set[str]] = {}          # file -> 其依赖
        self._signature: dict[str, str] = {}          # file -> 上次签名哈希

    def update(self, file: str, signature_hash: str,
               direct_deps: set[str]) -> bool:
        """更新文件的依赖边与签名; 返回签名是否发生变化"""
        prev = self._signature.get(file)
        self._signature[file] = signature_hash
        self._deps[file] = set(direct_deps)
        return prev is not None and prev != signature_hash

    def signature_changed(self, file: str) -> bool | None:
        """文件签名是否曾被记录(首次登记返回 None)"""
        return file in self._signature

    def get_dirty_files(self, changed_files: list[str]) -> set[str]:
        """变更集 -> 需重算的依赖闭包(BFS 反向传播)

        调用协议: 仅将 update() 返回 True(签名确已变更)的文件传入;
        签名未变的文件不应出现在 changed_files 中(否则会误伤下游)。
        """
        dirty = set(changed_files)
        queue = list(changed_files)
        while queue:
            cur = queue.pop(0)
            for file, deps in self._deps.items():
                if cur in deps and file not in dirty:
                    dirty.add(file)
                    queue.append(file)
        return dirty

    def dependents_of(self, file: str) -> set[str]:
        """直接依赖 file 的文件集"""
        return {f for f, deps in self._deps.items() if file in deps}
