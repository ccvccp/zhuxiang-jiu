"""插件包工具链 CLI(文档 5.3 的 `dbx check/build` 等价物)。

用法:
    python -m plugin_kit check <包目录...> [--registry <json|逗号串>] [--json]
    python -m plugin_kit build <包目录>

退出码: 0 全部通过; 1 存在 error。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from plugin_kit.validator import (
    discover, package_digest, validate_plugin,
)


def _load_registry(raw: str | None) -> set[str] | None:
    """注册表参数: 支持 JSON 数组/对象文件路径, 或逗号分隔串。"""
    if not raw:
        return None
    text = raw.strip()
    candidate = Path(text)
    if candidate.is_file():
        payload = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            payload = payload.get("tools", list(payload))
        return {str(x) for x in payload}
    if text.startswith("["):
        return {str(x) for x in json.loads(text)}
    return {x.strip() for x in text.split(",") if x.strip()}


def _cmd_check(args) -> int:
    registry = _load_registry(args.registry)
    packages: list[Path] = []
    for target in args.paths:
        packages.extend(discover(Path(target)))
    if not packages:
        print("未发现任何插件包(缺 plugin.json)", file=sys.stderr)
        return 1

    reports = [validate_plugin(p, registry) for p in packages]
    if args.json:
        print(json.dumps([r.to_dict() for r in reports],
                         ensure_ascii=False, indent=2))
    else:
        for report in reports:
            state = "PASS" if report.ok else "FAIL"
            errors = sum(1 for i in report.issues if i.level == "error")
            warns = sum(1 for i in report.issues if i.level == "warn")
            print(f"[{state}] {report.name or report.path} "
                  f"errors={errors} warnings={warns}")
            for issue in report.issues:
                if issue.level == "skip":
                    continue
                print(f"  - {issue.rule}/{issue.level} {issue.file}: "
                      f"{issue.message}")
    return 0 if all(r.ok for r in reports) else 1


def _cmd_build(args) -> int:
    pkg = Path(args.path)
    report = validate_plugin(pkg)
    if not report.ok:
        for issue in report.issues:
            if issue.level == "error":
                print(f"{issue.rule} {issue.file}: {issue.message}",
                      file=sys.stderr)
        return 1
    payload = json.loads((pkg / "plugin.json").read_text(encoding="utf-8"))
    print(json.dumps({
        "name": payload["name"],
        "version": payload["version"],
        "digest_sha256": package_digest(pkg),
        "version_tag": f"{payload['name']}-v{payload['version']}",
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="plugin_kit")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="静态规范校验(R1~R18 可检子集)")
    check.add_argument("paths", nargs="+", help="插件包目录或插件根目录")
    check.add_argument("--registry", default=None,
                       help="MCP 工具注册表(JSON 文件/数组/逗号串)")
    check.add_argument("--json", action="store_true", help="JSON 输出")
    check.set_defaults(func=_cmd_check)

    build = sub.add_parser("build", help="校验并输出包摘要")
    build.add_argument("path", help="插件包目录")
    build.set_defaults(func=_cmd_build)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())