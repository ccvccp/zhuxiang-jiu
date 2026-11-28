"""插件包规范校验器(R1~R18 的机器可检子集)。

定位: 文档表 4-4 的落地检查器, 补齐仓库内原缺失的 `dbx check` 等价物。
零新依赖: 仅标准库; Manifest 若存在且环境已有 PyYAML 则复用。

设计约束:
    - 每条规则独立取证, 输出定位到文件与字段, 失败即阻断(exit 1);
    - 只做静态可判定项; R6(对外鉴权形态)/R15(运行期契约)只记 skip;
    - 不读取、不回显任何凭据真实值, 命中密钥只报规则与文件。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

NAME_RE = re.compile(r"^(?=.{1,64}$)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
SEMVER_RE = re.compile(
    r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
LANG_RE = re.compile(r"^[a-z]{2}$")
SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:sk|rk)-[a-z0-9]{16,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(?:password|passwd|secret|token|api_key|apikey)"
        r"\s*[:=]\s*[\"']?[^\s\"'${}]{8,}"),
)
TEXT_SUFFIXES = {
    ".json", ".md", ".yaml", ".yml", ".ts", ".js", ".txt", ".py",
}
CRED_HEADERS = {"authorization", "x-api-key", "x-mcp-token", "api-key"}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"}
SCHEME_PLACEHOLDER_RE = re.compile(
    r"^(?:(?:Bearer|Basic) )?\$\{[A-Z0-9_]+\}$")
SKILL_SECTIONS = ("触发", "工具", "参数", "默认", "失败")


def _is_placeholder_value(value: str) -> bool:
    """凭据值是否为 ${ENV_VAR} 占位(允许 Bearer/Basic 前缀)。"""
    return bool(SCHEME_PLACEHOLDER_RE.match(value.strip()))


@dataclass(frozen=True)
class Issue:
    """单条检查结论(level: error / warn / skip)。"""

    rule: str
    level: str
    file: str
    message: str


@dataclass
class Report:
    """单插件包检查报告。"""

    path: str
    name: str = ""
    issues: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(i.level == "error" for i in self.issues)

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "name": self.name,
            "ok": self.ok,
            "errors": sum(1 for i in self.issues if i.level == "error"),
            "warnings": sum(1 for i in self.issues if i.level == "warn"),
            "issues": [
                {"rule": i.rule, "level": i.level,
                 "file": i.file, "message": i.message}
                for i in self.issues
            ],
        }


def _read_json(path: Path) -> tuple[object | None, str]:
    """读 JSON, 返回 (对象, 错误说明)。"""
    try:
        return json.loads(path.read_text(encoding="utf-8")), ""
    except FileNotFoundError:
        return None, "文件不存在"
    except (ValueError, OSError) as exc:
        return None, f"JSON 解析失败: {exc}"


def _parse_frontmatter(text: str) -> tuple[dict, list[str], str]:
    """解析 SKILL.md frontmatter(仅 key/value 两级), 检测重复键。

    返回 (数据, 错误列表, 正文)。
    """
    errors: list[str] = []
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, ["缺少 frontmatter 起始 ---"], text
    try:
        end = next(i for i in range(1, len(lines))
                   if lines[i].strip() == "---")
    except StopIteration:
        return {}, ["frontmatter 未闭合(缺少结束 ---)"], text

    data: dict = {}
    stack: list[tuple[int, dict]] = [(0, data)]
    for raw in lines[1:end]:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, sep, value = raw.strip().partition(":")
        if not sep:
            errors.append(f"frontmatter 行无法解析: {raw.strip()}")
            continue
        key = key.strip()
        while len(stack) > 1 and indent < stack[-1][0]:
            stack.pop()
        current = stack[-1][1]
        if value.strip():
            if key in current:
                errors.append(f"frontmatter 重复键: {key}")
            current[key] = value.strip().strip("\"'")
        elif key in current and isinstance(current[key], dict):
            stack.append((indent, current[key]))
        else:
            child: dict = {}
            if key in current:
                errors.append(f"frontmatter 重复键: {key}")
            current[key] = child
            stack.append((indent, child))
    return data, errors, "\n".join(lines[end + 1:])


def _png_size(path: Path) -> tuple[int, int] | None:
    """读取 PNG IHDR 宽高; 非 PNG 返回 None。"""
    try:
        head = path.read_bytes()[:24]
    except OSError:
        return None
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    width = int.from_bytes(head[16:20], "big")
    height = int.from_bytes(head[20:24], "big")
    return width, height


def _dup_yaml_keys(text: str) -> list[str]:
    """粗检 YAML 同一映射块内重复键(Manifest 禁止重复键)。

    以缩进栈还原映射块边界: 同缩进的相邻兄弟字段可能重名
    (如两个 schema 字段都有 `type`), 只有同一块内重复才算错。
    """
    stack: list[tuple[int, dict[str, int]]] = []
    dups: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.lstrip().startswith("- "):
            continue
        if ":" not in raw:
            continue
        key = raw.strip().split(":", 1)[0].strip()
        if not key:
            continue
        indent = len(raw) - len(raw.lstrip())
        while stack and stack[-1][0] > indent:
            stack.pop()
        if stack and stack[-1][0] == indent:
            block = stack[-1][1]
        else:
            block = {}
            stack.append((indent, block))
        if key in block:
            dups.append(f"重复键 {key} @行{lineno}(首见行{block[key]})")
        else:
            block[key] = lineno
    return dups


def _is_https_absolute(url: str) -> tuple[bool, str]:
    """R5: HTTPS 绝对地址, 非回环, 无凭据/片段。"""
    if not isinstance(url, str) or not url:
        return False, "url 为空"
    parts = urlsplit(url)
    if parts.scheme != "https":
        return False, f"scheme={parts.scheme or '(空)'}, 必须 https"
    if not parts.hostname:
        return False, "缺少主机名"
    if parts.hostname.lower() in LOOPBACK_HOSTS:
        return False, f"回环/本地地址不允许: {parts.hostname}"
    if parts.username or parts.password:
        return False, "url 不得包含用户名或口令"
    if parts.fragment:
        return False, "url 不得包含片段标识"
    return True, ""


def _check_icon(report: Report, pkg: Path, base: Path,
                icon: str, source: str) -> None:
    """R12: 图标 ./ 开头、包内、PNG 512x512、≤500KiB。"""
    if not icon.startswith("./"):
        report.issues.append(Issue(
            "R12", "error", source, "icon 路径必须以 ./ 开头"))
        return
    target = (base / icon).resolve()
    try:
        target.relative_to(pkg.resolve())
    except ValueError:
        report.issues.append(Issue(
            "R12", "error", source, "icon 不得指向包外"))
        return
    if not target.is_file():
        report.issues.append(Issue(
            "R12", "error", source, f"icon 不存在: {icon}"))
        return
    if target.stat().st_size > 500 * 1024:
        report.issues.append(Issue(
            "R12", "error", source, "icon 超过 500 KiB"))
    size = _png_size(target)
    if size != (512, 512):
        report.issues.append(Issue(
            "R12", "error", source, f"icon 必须是 512x512 PNG, 实际 {size}"))


def _check_tools(report: Report, plugin: dict,
                 registry: set[str] | None, body: str) -> None:
    """R14: 已实现工具必须存在于注册表; 规划工具不得写入执行步骤。"""
    tools = plugin.get("tools")
    if not isinstance(tools, list) or not tools:
        report.issues.append(Issue(
            "R14", "error", "plugin.json", "tools 必须是非空数组"))
        return
    implemented: set[str] = set()
    planned: set[str] = set()
    for item in tools:
        if not isinstance(item, dict):
            report.issues.append(Issue(
                "R14", "error", "plugin.json", "tools 条目必须是对象"))
            continue
        name = str(item.get("name", "")).strip()
        status = item.get("status")
        if not name:
            report.issues.append(Issue(
                "R14", "error", "plugin.json", "tools 条目缺少 name"))
            continue
        if status not in {"implemented", "planned"}:
            report.issues.append(Issue(
                "R14", "error", "plugin.json",
                f"{name}: status 必须是 implemented 或 planned"))
            continue
        if status == "implemented":
            implemented.add(name)
            if registry is not None and name not in registry:
                report.issues.append(Issue(
                    "R14", "error", "plugin.json",
                    f"{name}: 标记 implemented 但不在 MCP 工具注册表"))
        else:
            planned.add(name)

    executable = body.split("## 规划能力", 1)[0]
    for name in sorted(planned):
        if re.search(rf"\b{re.escape(name)}\b", executable):
            report.issues.append(Issue(
                "R14", "error", "skills/SKILL.md",
                f"{name}: 规划中工具不得写入执行步骤(移入「## 规划能力」)"))
    report.issues.append(Issue(
        "R14", "skip", "",
        f"implemented={len(implemented)} planned={len(planned)}"))


def _check_manifest(report: Report, pkg: Path) -> None:
    """R16/R17: Manifest V2 实体与卡片绑定一致性。"""
    app_dir = pkg / "com.doubao" / "app"
    manifest = app_dir / "manifest.yaml"
    if not manifest.exists():
        report.issues.append(Issue(
            "R16", "skip", "", "无 com.doubao/app, 不适用"))
        return
    text = manifest.read_text(encoding="utf-8", errors="replace")
    for dup in _dup_yaml_keys(text):
        report.issues.append(Issue(
            "R16", "error", "com.doubao/app/manifest.yaml", dup))
    try:
        import yaml
    except ImportError:
        report.issues.append(Issue(
            "R16", "warn", "com.doubao/app/manifest.yaml",
            "PyYAML 不可用, 仅做重复键与文本检查"))
        return
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        report.issues.append(Issue(
            "R16", "error", "com.doubao/app/manifest.yaml",
            f"YAML 解析失败: {exc}"))
        return
    if not isinstance(doc, dict):
        report.issues.append(Issue(
            "R16", "error", "com.doubao/app/manifest.yaml",
            "顶层必须是单个对象"))
        return

    entities = doc.get("entities")
    if not isinstance(entities, dict) or not entities:
        report.issues.append(Issue(
            "R16", "error", "com.doubao/app/manifest.yaml",
            "entities 缺失或为空"))
        return
    config = app_dir / "src" / "app.config.ts"
    widgets_src = (config.read_text(encoding="utf-8", errors="replace")
                   if config.is_file() else None)
    for entity_name, entity in entities.items():
        if not isinstance(entity, dict):
            report.issues.append(Issue(
                "R16", "error", "com.doubao/app/manifest.yaml",
                f"{entity_name}: 实体必须是对象"))
            continue
        schema = entity.get("schema")
        if not isinstance(schema, dict) or not schema:
            report.issues.append(Issue(
                "R16", "error", "com.doubao/app/manifest.yaml",
                f"{entity_name}: schema 缺失或为空"))
            continue
        has_id = any(
            isinstance(v, dict) and v.get("is_entity_id") is True
            for v in schema.values())
        if not has_id:
            report.issues.append(Issue(
                "R16", "error", "com.doubao/app/manifest.yaml",
                f"{entity_name}: schema 缺少 is_entity_id: true 的主键字段"))
        binding = entity.get("tool_card_binding")
        if not isinstance(binding, str) or not binding.strip():
            report.issues.append(Issue(
                "R17", "error", "com.doubao/app/manifest.yaml",
                f"{entity_name}: 缺少 tool_card_binding"))
        elif widgets_src is None:
            report.issues.append(Issue(
                "R17", "error", "com.doubao/app/src/app.config.ts",
                f"{binding}: 缺少 app.config.ts, 卡片未注册"))
        elif not re.search(rf"[\"']{re.escape(binding)}[\"']", widgets_src):
            report.issues.append(Issue(
                "R17", "error", "com.doubao/app/src/app.config.ts",
                f"{binding}: 未在 widgets 中注册"))


def _check_skill(report: Report, pkg: Path, name: str) -> str:
    """R9/R10/R11/R13: SKILL.md 位置、frontmatter、元数据长度、五要素。

    返回正文(供 R14 判断规划工具是否混入执行步骤)。
    """
    skill = pkg / "skills" / name / "SKILL.md"
    if not skill.is_file():
        report.issues.append(Issue(
            "R9", "error", "skills", f"缺少 skills/{name}/SKILL.md"))
        return ""
    data, errors, body = _parse_frontmatter(
        skill.read_text(encoding="utf-8", errors="replace"))
    for err in errors:
        report.issues.append(Issue(
            "R10", "error", f"skills/{name}/SKILL.md", err))
    if data:
        fm_name = str(data.get("name", "")).strip()
        if fm_name != name:
            report.issues.append(Issue(
                "R10", "error", f"skills/{name}/SKILL.md",
                f"frontmatter.name={fm_name or '(空)'} 必须等于目录名 {name}"))
    meta = data.get("metadata") or {}
    display_name = str(meta.get("display_name", "")).strip() \
        if isinstance(meta, dict) else ""
    display_desc = str(meta.get("display_description", "")).strip() \
        if isinstance(meta, dict) else ""
    if not display_name:
        report.issues.append(Issue(
            "R11", "error", f"skills/{name}/SKILL.md",
            "缺少 metadata.display_name"))
    elif len(display_name) > 128:
        report.issues.append(Issue(
            "R11", "error", f"skills/{name}/SKILL.md",
            "metadata.display_name 超过 128 字符"))
    if not display_desc:
        report.issues.append(Issue(
            "R11", "error", f"skills/{name}/SKILL.md",
            "缺少 metadata.display_description"))
    elif len(display_desc) > 1024:
        report.issues.append(Issue(
            "R11", "error", f"skills/{name}/SKILL.md",
            "metadata.display_description 超过 1024 字符"))
    headings = "\n".join(
        line.strip() for line in body.splitlines()
        if line.strip().startswith("#"))
    missing = [s for s in SKILL_SECTIONS if s not in headings]
    if missing:
        report.issues.append(Issue(
            "R13", "error", f"skills/{name}/SKILL.md",
            f"SKILL 五要素缺失: {', '.join(missing)}"))
    return body


def _check_mcp(report: Report, pkg: Path, plugin: dict) -> None:
    """R4/R5/R7/R8: mcp.json 服务键、URL、凭据位置与占位形态。"""
    ext = (plugin.get("extensions") or {}).get("com.doubao") or {}
    declared = ext.get("mcp_servers")
    if declared is None:
        declared = []
    if not isinstance(declared, list):
        report.issues.append(Issue(
            "R4", "error", "plugin.json",
            "extensions.com.doubao.mcp_servers 必须是数组"))
        declared = []

    data, err = _read_json(pkg / "mcp.json")
    if data is None:
        report.issues.append(Issue(
            "R4", "error", "mcp.json", err or "mcp.json 缺失"))
        return
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        report.issues.append(Issue(
            "R4", "error", "mcp.json", "缺少 mcpServers 对象"))
        return
    if set(servers) != {str(x) for x in declared}:
        report.issues.append(Issue(
            "R4", "error", "mcp.json",
            f"mcpServers 键 {sorted(servers)} 与 mcp_servers "
            f"{sorted(str(x) for x in declared)} 不一致"))

    for key, cfg in servers.items():
        if not isinstance(cfg, dict):
            report.issues.append(Issue(
                "R5", "error", "mcp.json", f"{key}: 配置必须是对象"))
            continue
        ok, why = _is_https_absolute(cfg.get("url", ""))
        if not ok:
            report.issues.append(Issue(
                "R5", "error", "mcp.json", f"{key}: {why}"))
        elif urlsplit(cfg["url"]).query:
            report.issues.append(Issue(
                "R8", "error", "mcp.json",
                f"{key}: url 不得携带查询串(凭据/参数走 header)"))

        headers = cfg.get("headers")
        if isinstance(headers, dict):
            for hname, hvalue in headers.items():
                lower = str(hname).lower()
                text = str(hvalue)
                if lower in CRED_HEADERS and not _is_placeholder_value(text):
                    report.issues.append(Issue(
                        "R7", "error", "mcp.json",
                        f"{key}: header {hname} 必须使用 ${{ENV_VAR}} 占位"))
        elif headers is not None:
            report.issues.append(Issue(
                "R7", "error", "mcp.json", f"{key}: headers 必须是对象"))

        env = cfg.get("env")
        if isinstance(env, dict):
            for ename, evalue in env.items():
                if re.search(r"(?i)(token|key|secret|password)", str(ename)) \
                        and not _is_placeholder_value(str(evalue)):
                    report.issues.append(Issue(
                        "R8", "error", "mcp.json",
                        f"{key}: env {ename} 不得承载明文凭据"))


def _scan_secrets(report: Report, pkg: Path) -> None:
    """R18: 包内文本文件不得出现明文密钥/私钥。"""
    for path in sorted(pkg.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern in SECRET_PATTERNS:
            if pattern.search(text):
                report.issues.append(Issue(
                    "R18", "error", str(path.relative_to(pkg)),
                    "疑似明文密钥/私钥(值已隐去)"))
                break


def validate_plugin(pkg: Path, registry: set[str] | None = None) -> Report:
    """校验单个插件包目录, 返回 Report(R1~R18 静态子集)。"""
    pkg = Path(pkg)
    report = Report(path=str(pkg))

    data, err = _read_json(pkg / "plugin.json")
    if data is None:
        report.issues.append(Issue(
            "R1", "error", "plugin.json", err or "plugin.json 缺失"))
        return report
    if not isinstance(data, dict):
        report.issues.append(Issue(
            "R1", "error", "plugin.json", "顶层必须是对象"))
        return report

    name = str(data.get("name", "")).strip()
    report.name = name
    if not name:
        report.issues.append(Issue(
            "R1", "error", "plugin.json", "缺少 name"))
    elif not NAME_RE.match(name):
        report.issues.append(Issue(
            "R2", "error", "plugin.json",
            "name 只允许小写字母数字 . -, 且首尾为字母数字"))
    elif name != pkg.name:
        report.issues.append(Issue(
            "R2", "error", "plugin.json",
            f"name={name} 必须等于目录名 {pkg.name}"))

    version = str(data.get("version", "")).strip()
    if not SEMVER_RE.match(version):
        report.issues.append(Issue(
            "R1", "error", "plugin.json",
            f"version={version or '(空)'} 必须为语义化版本"))
    if not str(data.get("description", "")).strip():
        report.issues.append(Issue(
            "R1", "error", "plugin.json", "缺少 description"))

    extensions = data.get("extensions")
    ext = extensions.get("com.doubao") if isinstance(extensions, dict) else None
    if not isinstance(ext, dict):
        report.issues.append(Issue(
            "R3", "error", "plugin.json",
            "缺少 extensions.com.doubao"))
        ext = {}
    display = ext.get("display")
    if not isinstance(display, dict) or not display:
        report.issues.append(Issue(
            "R3", "error", "plugin.json",
            "extensions.com.doubao.display 缺失或为空"))
    else:
        for lang, entry in display.items():
            if not LANG_RE.match(str(lang)):
                report.issues.append(Issue(
                    "R3", "error", "plugin.json",
                    f"display 语言键 {lang} 必须是小写两字母"))
            if not isinstance(entry, dict) or \
                    not str(entry.get("name", "")).strip():
                report.issues.append(Issue(
                    "R3", "error", "plugin.json",
                    f"display.{lang} 缺少 name"))
        if "zh" not in display:
            report.issues.append(Issue(
                "R3", "error", "plugin.json",
                "display 必须包含 zh 语言键"))

    icon = ext.get("icon")
    if not isinstance(icon, str) or not icon:
        report.issues.append(Issue(
            "R12", "error", "plugin.json", "缺少 extensions.com.doubao.icon"))
    else:
        _check_icon(report, pkg, pkg, icon, "plugin.json")

    _check_mcp(report, pkg, data)
    body = _check_skill(report, pkg, name)
    _check_tools(report, data, registry, body)
    _check_manifest(report, pkg)
    _scan_secrets(report, pkg)
    report.issues.append(Issue(
        "R6", "skip", "",
        "对外鉴权形态(仅 OAuth)需人工确认, 静态不可判定"))
    report.issues.append(Issue(
        "R15", "skip", "",
        "运行期契约由验收 runner 的 L2(MCP 协议面)覆盖"))
    return report


def package_digest(pkg: Path) -> str:
    """包内容摘要(相对路径 + 内容, 忽略 __pycache__)。"""
    pkg = Path(pkg)
    digest = hashlib.sha256()
    for path in sorted(pkg.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        digest.update(str(path.relative_to(pkg)).replace("\\", "/").encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def discover(root: Path) -> list[Path]:
    """发现插件包目录(含 plugin.json 的一级目录或根本身)。"""
    root = Path(root)
    if (root / "plugin.json").is_file():
        return [root]
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir()
                  if p.is_dir() and (p / "plugin.json").is_file())