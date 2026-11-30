"""把 pytest JUnit 失败详情写入 GitHub Actions 摘要与错误注释。"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def read_failures(xml_path: Path) -> list[tuple[str, str]]:
    """读取失败和收集错误，不掩盖 pytest 原来的退出码。"""
    if not xml_path.is_file():
        return []
    root = ET.parse(xml_path).getroot()
    failures = []
    for case in root.iter("testcase"):
        name = f"{case.get('classname', '')}.{case.get('name', '')}".strip(".")
        for child in case:
            if child.tag in {"failure", "error"}:
                detail = (child.text or child.get("message") or child.tag).strip()
                failures.append((name, detail))
    return failures


def _annotation_text(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    xml_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("test-results.xml")
    try:
        failures = read_failures(xml_path)
    except (ET.ParseError, OSError) as exc:
        print(f"无法解析 pytest JUnit：{exc}")
        return 0

    lines = ["## Pytest 失败摘要", ""]
    if not failures:
        lines.append(f"未在 `{xml_path}` 中找到失败详情。")
    else:
        for name, detail in failures[:20]:
            lines.extend([f"### `{name}`", "", "```text", detail[-5000:], "```", ""])
            annotation = _annotation_text(f"{name}: {detail[-800:]}")
            print(f"::error::{annotation}")
    report = "\n".join(lines) + "\n"
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
