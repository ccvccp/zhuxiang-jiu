"""plugin_kit 规范校验器单测(对应文档表 4-4 的 R1~R18)。"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

from plugin_kit.validator import discover, package_digest, validate_plugin

REGISTRY = {"product.price", "product.new", "zs.search"}

SKILL = """---
name: {name}
description: 演示技能
metadata:
  display_name: 演示技能
  display_description: 仅用于单测的技能描述
---

# 演示技能

## 触发
用户询价时触发。

## 工具调用
调用 product.price。

## 参数
product_id 必填。

## 默认
缺省取最新版本。

## 失败
工具报错时提示稍后再试。
"""


def _png(width: int = 512, height: int = 512) -> bytes:
    """生成纯黑 RGB PNG(仅用于尺寸校验)。"""
    raw = b"".join(b"\x00" + b"\x00" * (width * 3)
                   for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def _make_pkg(root: Path, name: str = "demo-plugin") -> Path:
    """构造一个规范齐全的插件包。"""
    pkg = root / name
    (pkg / "skills" / name).mkdir(parents=True)
    (pkg / "assets").mkdir()
    (pkg / "com.doubao" / "app" / "src").mkdir(parents=True)

    (pkg / "assets" / "icon.png").write_bytes(_png())
    (pkg / "plugin.json").write_text(json.dumps({
        "name": name,
        "version": "1.0.0",
        "description": "演示插件",
        "extensions": {"com.doubao": {
            "display": {"zh": {"name": "演示", "description": "演示插件"}},
            "icon": "./assets/icon.png",
            "mcp_servers": ["demo"],
        }},
        "tools": [{"name": "product.price", "status": "implemented"}],
    }, ensure_ascii=False), encoding="utf-8")
    (pkg / "mcp.json").write_text(json.dumps({
        "mcpServers": {"demo": {
            "url": "https://zyjiu.com/mcp",
            "headers": {"Authorization": "Bearer ${MCP_GATEWAY_TOKEN}"},
        }},
    }), encoding="utf-8")
    (pkg / "skills" / name / "SKILL.md").write_text(
        SKILL.format(name=name), encoding="utf-8")
    (pkg / "com.doubao" / "app" / "manifest.yaml").write_text(
        'schema_version: "2.0"\n'
        "entities:\n"
        "  price_card:\n"
        "    tool_card_binding: price_card\n"
        "    schema:\n"
        "      price_id:\n"
        "        type: string\n"
        "        is_entity_id: true\n",
        encoding="utf-8")
    (pkg / "com.doubao" / "app" / "src" / "app.config.ts").write_text(
        'export const widgets = [\n'
        '  { id: "price_card", entity: "price_card" },\n'
        "];\n", encoding="utf-8")
    return pkg


def _errors(report) -> list[str]:
    return [i.rule for i in report.issues if i.level == "error"]


def test_valid_package_passes(tmp_path: Path) -> None:
    pkg = _make_pkg(tmp_path)
    report = validate_plugin(pkg, REGISTRY)
    assert report.ok, report.to_dict()
    assert report.name == "demo-plugin"
    assert len(package_digest(pkg)) == 64


def test_report_json_shape(tmp_path: Path) -> None:
    payload = validate_plugin(_make_pkg(tmp_path), REGISTRY).to_dict()
    assert set(payload) >= {"path", "name", "ok", "errors", "warnings"}
    assert payload["ok"] is True


def test_name_must_equal_directory(tmp_path: Path) -> None:
    pkg = _make_pkg(tmp_path)
    data = json.loads((pkg / "plugin.json").read_text(encoding="utf-8"))
    data["name"] = "other-name"
    (pkg / "plugin.json").write_text(json.dumps(data), encoding="utf-8")
    assert "R2" in _errors(validate_plugin(pkg, REGISTRY))


def test_loopback_url_and_plaintext_token_rejected(tmp_path: Path) -> None:
    pkg = _make_pkg(tmp_path)
    (pkg / "mcp.json").write_text(json.dumps({
        "mcpServers": {"demo": {
            "url": "http://127.0.0.1:8000/mcp",
            "headers": {"Authorization": "Bearer sk-live-abcdef0123456789"},
        }},
    }), encoding="utf-8")
    rules = _errors(validate_plugin(pkg, REGISTRY))
    assert "R5" in rules
    assert "R7" in rules


def test_planned_tool_must_not_enter_steps(tmp_path: Path) -> None:
    pkg = _make_pkg(tmp_path)
    data = json.loads((pkg / "plugin.json").read_text(encoding="utf-8"))
    data["tools"].append({"name": "order.create", "status": "planned"})
    (pkg / "plugin.json").write_text(json.dumps(data), encoding="utf-8")
    skill = pkg / "skills" / "demo-plugin" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8").replace(
        "## 工具调用\n调用 product.price。",
        "## 工具调用\n先 product.price, 再 order.create。"),
        encoding="utf-8")
    assert "R14" in _errors(validate_plugin(pkg, REGISTRY))


def test_icon_size_enforced(tmp_path: Path) -> None:
    pkg = _make_pkg(tmp_path)
    (pkg / "assets" / "icon.png").write_bytes(_png(256, 256))
    assert "R12" in _errors(validate_plugin(pkg, REGISTRY))


def test_implemented_tool_must_exist_in_registry(tmp_path: Path) -> None:
    pkg = _make_pkg(tmp_path)
    data = json.loads((pkg / "plugin.json").read_text(encoding="utf-8"))
    data["tools"] = [{"name": "ghost.tool", "status": "implemented"}]
    (pkg / "plugin.json").write_text(json.dumps(data), encoding="utf-8")
    assert "R14" in _errors(validate_plugin(pkg, {"product.price"}))


def test_discover_finds_packages(tmp_path: Path) -> None:
    _make_pkg(tmp_path, "demo-plugin")
    _make_pkg(tmp_path, "second-plugin")
    assert [p.name for p in discover(tmp_path)] == [
        "demo-plugin", "second-plugin"]