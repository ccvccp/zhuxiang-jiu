"""仅对本次提交改动的后端 Python 文件运行 Ruff。"""

from __future__ import annotations

import os
import subprocess
import sys

BACKEND_PREFIX = "zhuxiang-jiu/backend/"


def changed_python_files(diff_output: str) -> list[str]:
    """把仓库级 diff 转为 backend 工作目录内的 Python 文件清单。"""
    return [
        path.removeprefix(BACKEND_PREFIX)
        for path in diff_output.splitlines()
        if path.startswith(BACKEND_PREFIX) and path.endswith(".py")
    ]


def diff_range(env) -> str:
    """按 GitHub 事件选择可复核的改动范围。"""
    event_name = env.get("GITHUB_EVENT_NAME", "")
    if event_name == "pull_request":
        base_ref = env.get("GITHUB_BASE_REF", "master")
        return f"origin/{base_ref}...HEAD"
    before = env.get("GITHUB_EVENT_BEFORE", "")
    if event_name == "push" and before and set(before) != {"0"}:
        return f"{before}...HEAD"
    return "HEAD^...HEAD"


def main() -> int:
    """没有 Python 改动时明确跳过；有改动时返回 Ruff 的真实结果。"""
    revision_range = diff_range(os.environ)
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", revision_range],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    files = changed_python_files(diff.stdout)
    if not files:
        print(f"本次改动没有后端 Python 文件（{revision_range}），无需运行 Ruff。")
        return 0
    print("增量 Ruff 检查：" + ", ".join(files))
    return subprocess.run(
        [sys.executable, "-m", "ruff", "check", *files],
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
