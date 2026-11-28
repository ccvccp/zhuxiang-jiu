# -*- coding: utf-8 -*-
"""证据产物存储(第 71 章表 71-2 第 1~2 项的可落地实现)。

evidence_check 里 ArtifactStore 只是 Protocol(只要 exists / sha256),
本模块给出本地文件系统的真实实现, 并承担安全硬规则第 8 条(防路径穿越):

- 任何以外部输入拼出的路径, 先 Path.resolve() 再校验仍在根目录内;
- 引用前缀只认 file:, 其它前缀一律拒绝(不做"猜路径");
- 指纹用 sha256, 不用 md5(安全硬规则第 6 条)。
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path

FILE_PREFIX = "file:"
CHUNK = 1 << 20


class ArtifactError(ValueError):
    """证据引用不合法(越界 / 前缀不支持 / 空引用)。"""


def normalize_ref(ref: str) -> str:
    """把 file:xxx 统一成相对路径; 其它前缀直接拒绝。"""
    raw = str(ref or "").strip()
    if not raw:
        raise ArtifactError("证据引用为空")
    if ":" in raw:
        prefix, _, rest = raw.partition(":")
        if prefix != FILE_PREFIX.rstrip(":"):
            raise ArtifactError(f"不支持的证据引用类型: {prefix}")
        raw = rest.strip()
    if not raw:
        raise ArtifactError("证据引用缺少路径")
    return raw.replace("\\", "/")


class LocalArtifactStore:
    """根目录内的文件型证据库; 同时满足 evidence_check.ArtifactStore。"""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        base = Path(root).expanduser().resolve()
        if not base.is_dir():
            raise ArtifactError(f"证据根目录不存在: {base}")
        self._root = base

    @property
    def root(self) -> Path:
        return self._root

    # ------------------------------------------------------------ 解析
    def resolve(self, ref: str) -> Path:
        rel = normalize_ref(ref)
        target = (self._root / rel).resolve()
        if target != self._root and self._root not in target.parents:
            raise ArtifactError("证据引用越出允许根目录")
        return target

    def to_ref(self, path: str | os.PathLike[str]) -> str:
        """反向: 绝对路径 -> file:相对引用(越界即拒绝)。"""
        target = Path(path).expanduser().resolve()
        if target != self._root and self._root not in target.parents:
            raise ArtifactError("路径不在证据根目录内")
        return FILE_PREFIX + target.relative_to(self._root).as_posix()

    # ------------------------------------------------------------ 读
    def exists(self, ref: str) -> bool:
        try:
            return self.resolve(ref).is_file()
        except ArtifactError:
            return False  # 越界引用按"不存在"处理, 不向外泄露根路径

    def sha256(self, ref: str) -> str:
        path = self.resolve(ref)
        digest = hashlib.sha256()
        try:
            with path.open("rb") as fh:
                for block in iter(lambda: fh.read(CHUNK), b""):
                    digest.update(block)
        except OSError:
            raise ArtifactError("证据文件无法读取") from None
        return digest.hexdigest()

    def size(self, ref: str) -> int:
        path = self.resolve(ref)
        try:
            return path.stat().st_size
        except OSError:
            raise ArtifactError("证据文件无法读取") from None

    def mtime(self, ref: str) -> datetime:
        path = self.resolve(ref)
        try:
            return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            raise ArtifactError("证据文件无法读取") from None

    def read(self, ref: str) -> bytes:
        path = self.resolve(ref)
        try:
            return path.read_bytes()
        except OSError:
            raise ArtifactError("证据文件无法读取") from None

    # ------------------------------------------------------------ 写
    def write(self, ref: str, data: bytes) -> dict[str, object]:
        """落盘并返回入库所需的元数据(引用 / 指纹 / 大小 / 时间)。"""
        path = self.resolve(ref)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)  # 原子替换, 避免半截文件被核验
        return {
            "artifact": FILE_PREFIX + path.relative_to(self._root).as_posix(),
            "hash": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "created_at": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(),
        }

    def scan(self, prefix: str = "") -> list[str]:
        """列根目录下(或指定子目录下)全部文件引用, 供审计报告统计覆盖。"""
        base = self.resolve(prefix) if prefix else self._root
        if not base.exists():
            return []
        return [
            FILE_PREFIX + p.relative_to(self._root).as_posix()
            for p in sorted(base.rglob("*"))
            if p.is_file()
        ]
