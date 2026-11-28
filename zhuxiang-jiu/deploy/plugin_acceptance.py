"""插件化平台部署验收 runner(L1 规范 / L2 MCP 协议面 / L4 安全基线 / L5 发布门禁)。

设计约束(2026-11-25 起):
- **可重复执行**:报告落 deploy/reports/,不再依赖一次性临时脚本。
- **令牌不离机**:带 Token 的探测只在持有 .env 的主机(生产 ECS)上做,
  结果以不含密钥的 JSON(--l2-evidence)回传;本脚本本地只做匿名探测。
- **双卷铁律**:脚本与报告都写在权威卷 J:\\zhuxiang-jiu\\ 下,D: 为镜像。

用法:
    python deploy/plugin_acceptance.py
    python deploy/plugin_acceptance.py --l2-evidence %TEMP%\\l2.json
    python deploy/plugin_acceptance.py --token-env MCP_SERVER_TOKEN   # 本地直连(仅调试)

退出码: 0 = L1/L2/L4 全 PASS;1 = 任一 FAIL。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_PLUGINS = REPO / "plugins"
NGINX_CONF = REPO / "deploy" / "nginx-zxjiu.conf"
REPORTS = REPO / "deploy" / "reports"
MCP_SERVICE = REPO / "backend" / "services" / "mcp_server_service.py"
ENDPOINT = "https://zyjiu.com/mcp"
STATUS_URL = "https://zyjiu.com/api/mcp/status"

TEXT_SUFFIXES = {".json", ".md", ".yaml", ".yml", ".ts", ".js", ".txt"}
SECRET_RE = re.compile(
    r"""(?i)\b(api[_-]?key|secret|password|passwd|token)\b\s*[:=]\s*["']([^"']{8,})["']"""
)
PLACEHOLDER = ("${", "$(", "{{", "<", "env.", "os.environ")


def load_registry() -> list[str]:
    """从后端白名单常量取工具名,避免在验收脚本里复制第二份 12 工具清单。"""
    text = MCP_SERVICE.read_text(encoding="utf-8")
    start = text.find("MCP_TOOL_WHITELIST")
    if start < 0:
        return []
    block = text[start:]
    end = block.find("\n)")
    if end > 0:
        block = block[:end]
    return sorted(set(re.findall(r'"([a-z0-9_]+\.[a-z0-9_]+)"', block)))


def run_l1(plugins: Path, registry: list[str]) -> dict:
    sys.path.insert(0, str(REPO / "backend"))
    from plugin_kit.validator import (
        discover, package_digest, validate_plugin,
    )

    reg = set(registry)
    packages = discover(plugins)
    rows = []
    for pkg in packages:
        rep = validate_plugin(pkg, reg)
        rows.append({
            "name": rep.name or pkg.name,
            "ok": rep.ok,
            "errors": [f"{i.rule} {i.file}: {i.message}"
                       for i in rep.issues if i.level == "error"],
            "digest": package_digest(pkg)[:16],
        })
    passed = [r for r in rows if r["ok"]]
    return {
        "summary": {
            "packages": len(rows),
            "passed": len(passed),
            "failed": [r["name"] for r in rows if not r["ok"]],
            "registry_size": len(reg),
        },
        "packages": sorted(rows, key=lambda r: r["name"]),
        "verdict": "PASS" if rows and len(passed) == len(rows) else "FAIL",
    }


def http_probe(url: str, payload: dict, token: str = "", timeout: int = 15) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(
            {"X-MCP-Token": token} if token else {}
        )},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"status": resp.status, "body": resp.read(4000).decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        body = exc.read(2000).decode("utf-8", "replace")
        return {"status": exc.code, "body": body}
    except Exception as exc:  # 探测失败要留证据, 不能静默
        return {"status": -1, "body": f"{type(exc).__name__}: {exc}"}


def count_tools(body: str) -> int:
    try:
        data = json.loads(body)
    except ValueError:
        return 0
    return len(data.get("result", {}).get("tools") or [])


def run_l2(endpoint: str, registry: list[str], evidence: dict | None,
           token: str) -> dict:
    anon = http_probe(endpoint, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    info = {"endpoint": endpoint, "anonymous_status": anon["status"]}
    if evidence:
        info.update({
            "initialize_status": evidence.get("initialize_status"),
            "tools_list_status": evidence.get("tools_list_status"),
            "tool_count": evidence.get("tool_count"),
            "source": evidence.get("source", "server-side evidence"),
        })
    elif token:
        init = http_probe(endpoint, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, token)
        lst = http_probe(endpoint, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, token)
        info.update({
            "initialize_status": init["status"],
            "tools_list_status": lst["status"],
            "tool_count": count_tools(lst["body"]),
            "source": "local token probe",
        })
    else:
        info.update({
            "initialize_status": None,
            "tools_list_status": None,
            "tool_count": 0,
            "source": "missing(未提供 --token-env 或 --l2-evidence)",
        })

    live = (
        info.get("initialize_status") == 200
        and info.get("tools_list_status") == 200
        and (info.get("tool_count") or 0) >= len(registry) > 0
        and info["anonymous_status"] in (401, 403)
    )
    info["live"] = live
    info["verdict"] = "PASS" if live else "FAIL"
    return info


def run_l4(plugins: Path) -> dict:
    hits = []
    for path in plugins.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for no, line in enumerate(lines, 1):
            for match in SECRET_RE.finditer(line):
                value = match.group(2).strip()
                if value.startswith(PLACEHOLDER) or value.lower() in {"true", "false", "null"}:
                    continue
                hits.append(f"{path.relative_to(plugins)}:{no}")
    conf = NGINX_CONF.read_text(encoding="utf-8") if NGINX_CONF.is_file() else ""
    has_loc = bool(re.search(r"location\s*=\s*/mcp\b", conf))
    probe = urllib.request.Request(STATUS_URL, method="GET")
    try:
        with urllib.request.urlopen(probe, timeout=15) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except Exception:
        status = -1
    ok = not hits and has_loc and status in (401, 403)
    return {
        "secret_scan_hits": hits,
        "nginx_template_mcp_location": has_loc,
        "status_endpoint_no_role": status,
        "verdict": "PASS" if ok else "FAIL",
    }


def run_l5(plugins: Path, live: bool) -> list[dict]:
    rows = []
    for pkg in sorted(p for p in plugins.iterdir() if (p / "plugin.json").is_file()):
        data = json.loads((pkg / "plugin.json").read_text(encoding="utf-8"))
        tools = data.get("tools") or []
        implemented = [t["name"] for t in tools if t.get("status") == "implemented"]
        planned = [t["name"] for t in tools if t.get("status") != "implemented"]
        tool_ready = bool(implemented)
        if not tool_ready:
            gate, reason = "BLOCKED", "无已实现工具(全部 planned)"
        elif not live:
            gate, reason = "BLOCKED", "MCP 端点未通过 L2 运行期验收"
        else:
            gate, reason = "READY", "工具就绪且 /mcp 公网可用"
        rows.append({
            "name": data.get("name", pkg.name),
            "implemented": implemented,
            "planned": planned,
            "tool_ready": tool_ready,
            "gate": gate,
            "reason": reason,
        })
    return rows


def render_md(result: dict) -> str:
    l1, l2, l4, l5 = result["l1"], result["l2"], result["l4"], result["l5"]
    lines = [f"# 插件化平台验收报告 {result['generated_at']}", ""]

    lines += ["## L1 规范符合性(R1~R18 静态子集)",
              f"- 插件包: {l1['summary']['packages']} 个, 通过 {l1['summary']['passed']} 个, "
              f"注册表工具 {l1['summary']['registry_size']} 个",
              f"- 结论: {l1['verdict']}", ""]
    for row in l1["packages"]:
        state = "PASS" if row["ok"] else "FAIL"
        lines.append(f"  - {state} {row['name']} (digest {row['digest']})")
        for err in row["errors"]:
            lines.append(f"    - {err}")
    lines.append("")

    lines += ["## L2 MCP 协议面",
              f"- 端点: {l2['endpoint']}(取证来源: {l2['source']})",
              f"- 带 Token initialize → {l2['initialize_status']}",
              f"- 带 Token tools/list → {l2['tools_list_status']} / 工具数 {l2['tool_count']}",
              f"- 无 Token initialize → {l2['anonymous_status']}(期望 401/403)",
              f"- 结论: {l2['verdict']}", ""]

    lines += ["## L4 安全基线",
              f"- 密钥扫描命中: {'无' if not l4['secret_scan_hits'] else ', '.join(l4['secret_scan_hits'])}",
              f"- nginx 模板含 /mcp 反代: {l4['nginx_template_mcp_location']}",
              f"- 管理面 /api/mcp/status 无角色 → {l4['status_endpoint_no_role']}(期望 401/403)",
              f"- 结论: {l4['verdict']}", ""]

    ready = sum(1 for r in l5 if r["gate"] == "READY")
    blocked = len(l5) - ready
    lines += ["## L5 发布门禁",
              f"- READY={ready} BLOCKED={blocked}",
              "| 插件 | 已实现工具 | 规划工具 | 工具就绪 | 上线门禁 | 原因 |",
              "| --- | --- | --- | --- | --- | --- |"]
    for row in l5:
        impl = ", ".join(row["implemented"]) or "-"
        plan = ", ".join(row["planned"]) or "-"
        lines.append(f"| {row['name']} | {impl} | {plan} | "
                     f"{'是' if row['tool_ready'] else '否'} | {row['gate']} | {row['reason']} |")
    lines += ["", "## 结论", result["verdict"], ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="plugin_acceptance")
    parser.add_argument("--plugins", default=str(DEFAULT_PLUGINS))
    parser.add_argument("--endpoint", default=ENDPOINT)
    parser.add_argument("--l2-evidence", default="",
                        help="服务端取证 JSON(不含密钥): initialize_status/tools_list_status/tool_count")
    parser.add_argument("--token-env", default="",
                        help="本地直连调试用: 从该环境变量取 X-MCP-Token(生产勿用)")
    parser.add_argument("--out-dir", default=str(REPORTS))
    args = parser.parse_args(argv)

    plugins = Path(args.plugins)
    registry = load_registry()
    evidence = None
    if args.l2_evidence:
        evidence = json.loads(Path(args.l2_evidence).read_text(encoding="utf-8"))
    token = os.environ.get(args.token_env, "") if args.token_env else ""

    l1 = run_l1(plugins, registry)
    l2 = run_l2(args.endpoint, registry, evidence, token)
    l4 = run_l4(plugins)
    l5 = run_l5(plugins, l2["live"])

    verdict = (f"L1 {l1['verdict']}; L2 {l2['verdict']}; L4 {l4['verdict']}; "
               f"L5 READY={sum(1 for r in l5 if r['gate'] == 'READY')} "
               f"BLOCKED={sum(1 for r in l5 if r['gate'] != 'READY')}")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    result = {
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "l1": l1, "l2": l2, "l4": l4, "l5": l5, "verdict": verdict,
    }

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"plugin-acceptance-{ts}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    md = render_md(result)
    (out_dir / f"plugin-acceptance-{ts}.md").write_text(md, encoding="utf-8")
    print(md)
    return 0 if l1["verdict"] == l2["verdict"] == l4["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())