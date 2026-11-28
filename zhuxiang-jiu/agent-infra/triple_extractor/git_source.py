"""git log 真实数据源采集(三元组抽取的进料口)

# [进化 2026-10-19] 方案文档要求"导入真实历史数据(>=20条PR/Issue)";
# 本项目最真实变更史就是 git log——直接作为抽取源, 无需虚构样本。
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GitEntry:
    hash: str
    date: str        # ISO8601
    subject: str
    body: str

    @property
    def text(self) -> str:
        return f"{self.subject}\n{self.body}".strip()


def collect_git_log(repo: Path, limit: int = 30) -> list[GitEntry]:
    """最近 N 条提交(含正文), 失败返回空列表(fail-soft, 由调用方决定降级)"""
    fmt = "%H%x1f%ad%x1f%s%x1f%b%x1e"
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "log", f"--pretty=format:{fmt}",
             "--date=iso", f"-{limit}"],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
            check=True).stdout
    except (subprocess.SubprocessError, OSError):
        return []
    entries = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if not record.strip():
            continue
        parts = record.split("\x1f")
        if len(parts) != 4:
            continue
        h, d, s, b = (p.strip() for p in parts)
        entries.append(GitEntry(hash=h[:8], date=d, subject=s, body=b))
    return entries
