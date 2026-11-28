"""商品图内容巡检(P2)——双端 images/products 逐文件 sha256 对比本地基准

计数巡检(consistency-check 的 imgs/api_ext)只能发现"数量/外链"漂移;
本模块做内容级校验: 图片被替换/损坏/丢失即时 DRIFT, 可挂每日巡检。

通道复用: 海外 ssh(BatchMode) + ECS 阿里云云助手(deploy/imgprobe-ecs.ps1)。
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any

from visual_agent import fingerprint

# DEPRECATED(2026-10-27): 跨境新加坡服务器已废弃, 迁移过渡期暂留 IP; 国内迁移完成确认无依赖后整行移除
OVERSEAS_HOST = "root@47.236.61.117"
OVERSEAS_DIR = "/var/www/zxjiu/dist/images/products"
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))  # zhuxiang-jiu/
RPC_HELPER = os.path.join(_REPO, "deploy", "aliyun-ecs-rpc.ps1")
IMGPROBE_ECS = os.path.join(_REPO, "deploy", "imgprobe-ecs.ps1")

_SHA_LINE = re.compile(r"^\s*([0-9a-f]{64})\s{2,}(\S+)\s*$", re.IGNORECASE)


def parse_sha_lines(text: str) -> dict[str, str]:
    """sha256sum / Get-FileHash 混合输出 -> {文件名: sha}(噪声行自动跳过)"""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        m = _SHA_LINE.match(line)
        if m:
            out[m.group(2)] = m.group(1).lower()
    return out


def collect_overseas(host: str = OVERSEAS_HOST,
                     remote_dir: str = OVERSEAS_DIR,
                     timeout: int = 60) -> dict[str, str]:
    """海外: ssh 远程 sha256sum(fail-soft 返回 {} 由 drift 判定兜底)"""
    cmd = (f"cd {remote_dir} 2>/dev/null && sha256sum * 2>/dev/null")
    try:
        r = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
             host, cmd],
            capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if r.returncode != 0:
        return {}
    return parse_sha_lines(r.stdout.decode("utf-8", errors="replace"))


def _run_rpc(args: list[str], timeout: int = 120) -> str:
    """云助手 helper 封装: 从用户级环境变量注入 AK(照抄 consistency-check)"""
    ps = ("$env:ALIYUN_AK_ID=[Environment]::GetEnvironmentVariable("
          "'ALIYUN_AK_ID','User'); "
          "$env:ALIYUN_AK_SECRET=[Environment]::GetEnvironmentVariable("
          "'ALIYUN_AK_SECRET','User'); "
          f"& '{RPC_HELPER}' {' '.join(args)}")
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-Command", ps],
        capture_output=True, timeout=timeout)
    return r.stdout.decode("utf-8", errors="replace")


def collect_ecs(timeout: int = 180) -> dict[str, str]:
    """ECS: 云助手跑 imgprobe-ecs.ps1(InvokeId 必须从 Send 输出实取, 禁止臆造)"""
    if not os.path.isfile(RPC_HELPER) or not os.path.isfile(IMGPROBE_ECS):
        return {}
    send = _run_rpc(["Send", "-CommandFile", f"'{IMGPROBE_ECS}'",
                     "-CommandName", "imgprobe"], timeout=timeout)
    m = re.search(r"InvokeId:\s*(t-\S+)", send)
    if not m:
        return {}
    # 云助手异步执行: 轮询取回
    import time
    for _ in range(6):
        time.sleep(15)
        inv = _run_rpc(["Invoke", "-InvokeId", m.group(1)], timeout=timeout)
        tree = parse_sha_lines(inv)
        if tree or "Running" not in inv:
            return tree
    return {}


def run_patrol(library_dir: str | None = None) -> dict[str, Any]:
    """双端内容巡检: 返回报告(drift>0 即 DRIFT, 处置对照库存巡检 SOP)"""
    baseline = fingerprint.local_tree(library_dir)
    report: dict[str, Any] = {
        "baseline_count": len(baseline),
        "sides": {},
        "drift": 0,
    }
    for side, tree in (("海外", collect_overseas()),
                       ("ECS", collect_ecs())):
        d = fingerprint.diff_trees(baseline, tree)
        report["sides"][side] = {
            "files": len(tree),
            "missing": d["missing"], "changed": d["changed"],
            "extra": d["extra"], "drift": d["drift"],
        }
        report["drift"] += d["drift"]
    return report


def format_report(report: dict[str, Any]) -> str:
    lines = ["===== 商品图内容巡检(P2) ====="]
    for side, s in report.get("sides", {}).items():
        tag = "PASS" if s["drift"] == 0 else "DRIFT"
        lines.append(f"  [{tag}] {side}: 线上 {s['files']} 张 "
                     f"(基线 {report['baseline_count']}) "
                     f"丢失 {len(s['missing'])} 被改 {len(s['changed'])} "
                     f"多余 {len(s['extra'])}")
        if s["missing"]:
            lines.append("    丢失: " + ", ".join(s["missing"]))
        if s["changed"]:
            lines.append("    被改: " + ", ".join(s["changed"]))
    total = report.get("drift", 0)
    if total == 0:
        lines.append("RESULT: PASS 双端商品图与基准一致")
    else:
        lines.append(f"RESULT: DRIFT x{total} 按 docs/库存巡检计划.md 处置"
                     "(被改/丢失图需重传, 先查 git/部署记录)")
    return "\n".join(lines)
