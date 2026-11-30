"""脚本式测试不得破坏 pytest 的全局输出捕获。"""

from __future__ import annotations

import subprocess
import sys


def test_drama85_preflight_collection_preserves_pytest_capture():
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "test_drama85_preflight.py"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    assert completed.returncode == 5, (
        "脚本式文件应正常完成收集并返回 no-tests=5，而不是关闭捕获流：\n"
        + completed.stdout[-1200:]
        + completed.stderr[-1200:]
    )
