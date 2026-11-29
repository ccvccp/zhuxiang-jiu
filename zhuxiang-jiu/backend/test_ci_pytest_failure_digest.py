"""CI pytest 失败摘要脚本回归测试。"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "scripts" / "ci_pytest_failure_digest.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("ci_pytest_failure_digest", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reads_failure_and_collection_error(tmp_path):
    module = _load_module()
    report = tmp_path / "pytest.xml"
    report.write_text(
        """<testsuite><testcase classname="pkg.test_demo" name="test_value">
        <failure>assert 1 == 2</failure></testcase>
        <testcase classname="pkg" name="test_import"><error>missing dependency</error>
        </testcase><testcase classname="pkg.test_demo" name="test_ok" /></testsuite>""",
        encoding="utf-8",
    )

    assert module.read_failures(report) == [
        ("pkg.test_demo.test_value", "assert 1 == 2"),
        ("pkg.test_import", "missing dependency"),
    ]


def test_missing_report_is_non_masking(tmp_path):
    module = _load_module()

    assert module.read_failures(tmp_path / "missing.xml") == []


def test_main_supports_chinese_on_windows_console(tmp_path, monkeypatch):
    module = _load_module()
    report = tmp_path / "pytest.xml"
    report.write_text(
        """<testsuite><testcase classname="pkg.test_demo" name="test_value">
        <failure>断言失败：预期相等</failure></testcase></testsuite>""",
        encoding="utf-8",
    )
    output = io.BytesIO()
    console = io.TextIOWrapper(output, encoding="cp1252")
    monkeypatch.setattr(module.sys, "stdout", console)
    monkeypatch.setattr(module.sys, "argv", [str(SCRIPT), str(report)])

    assert module.main() == 0
    console.flush()
    assert "断言失败：预期相等" in output.getvalue().decode("utf-8")
