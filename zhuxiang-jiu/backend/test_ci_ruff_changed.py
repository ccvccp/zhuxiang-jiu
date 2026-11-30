"""CI 增量 Ruff 门禁回归测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "scripts" / "ci_ruff_changed.py"


def _load_module():
    assert SCRIPT.is_file(), "缺少增量 Ruff 门禁脚本"
    spec = importlib.util.spec_from_file_location("ci_ruff_changed", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_selects_only_changed_backend_python_files():
    module = _load_module()
    diff = "\n".join(
        [
            "zhuxiang-jiu/backend/main.py",
            "zhuxiang-jiu/backend/services/demo.py",
            "zhuxiang-jiu/backend/README.md",
            "zhuxiang-jiu/agent-infra/zhuchuang/cli.py",
            "docs/design.md",
        ]
    )

    assert module.changed_python_files(diff) == ["main.py", "services/demo.py"]


def test_pull_request_compares_with_remote_base():
    module = _load_module()
    env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_BASE_REF": "master"}

    assert module.diff_range(env) == "origin/master...HEAD"


def test_push_compares_with_previous_commit():
    module = _load_module()
    env = {"GITHUB_EVENT_NAME": "push", "GITHUB_EVENT_BEFORE": "abc123"}

    assert module.diff_range(env) == "abc123...HEAD"


def test_manual_run_compares_with_parent_commit():
    module = _load_module()

    assert module.diff_range({"GITHUB_EVENT_NAME": "workflow_dispatch"}) == "HEAD^...HEAD"
