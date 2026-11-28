"""L3 性能压测:/mcp 只读协议面 + /api 业务只读端点。

定位:给「插件化平台部署验收」补 L3 取证缺口的**可重复**压测脚本。
约束:
- 只用标准库(生产 ECS 的 C:\\Python312 无需装包),线程复用长连接,分位数自己算。
- **只读**:默认只打 initialize / tools/list;tools/call 必须显式 --tool 指定,
  且应只选只读工具(白名单见 mcp_server_service.MCP_TOOL_WHITELIST);
  `--get` 模式打业务 GET 端点,请只选匿名只读端点(无写库/无外部付费调用)。
- **令牌不落盘、不回显**:--token-file 读 dotenv 形态文件,只取 MCP_SERVER_TOKEN 的值,
  输出里不出现 Token 原文;--get 模式通常不需要 Token。
- 默认小流量(200 请求 / 并发 8),先当冒烟基线;压测生产前先跑默认档看错误率。

用法(在生产 ECS 本机,避免公网抖动):
    C:\\Python312\\python.exe C:\\backend\\l3_loadtest.py --url http://127.0.0.1:8000/mcp ^
        --token-file C:\\backend\\.env --requests 200 --concurrency 8
    C:\\Python312\\python.exe C:\\backend\\l3_loadtest.py --url http://127.0.0.1/mcp ^
        --host-header zyjiu.com --token-file C:\\backend\\.env
    # tools/call 业务路径(先单次探测确认 isError=false,再压测):
    C:\\Python312\\python.exe C:\\backend\\l3_loadtest.py --url http://127.0.0.1:8000/mcp ^
        --token-file C:\\backend\\.env --tool product.price --print-body --requests 1 --concurrency 1
    # /api 真实业务只读端点(GET,通常无需 Token):
    C:\\Python312\\python.exe C:\\backend\\l3_loadtest.py --url "http://127.0.0.1:8000/api/product/list?page=1&page_size=12" ^
        --get --print-body --requests 1 --concurrency 1

退出码: 0 = PASS(p95 ≤ 阈值、错误率 0);1 = FAIL。
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import statistics
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

_local = threading.local()


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="l3_loadtest")
    p.add_argument("--url", default="http://127.0.0.1:8000/mcp")
    p.add_argument("--host-header", default="", help="覆盖 Host(测 nginx 80 端口时传 zyjiu.com)")
    p.add_argument("--token-file", default="", help="dotenv 文件,取 MCP_SERVER_TOKEN= 行")
    p.add_argument("--token", default="", help="直接给 Token(仅一次性调试,勿写进命令行历史)")
    p.add_argument("--requests", type=int, default=200)
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--mix", default="initialize:40,tools_list:60",
                   help="请求配比,如 initialize:40,tools_list:60")
    p.add_argument("--tool", default="", help="启用 tools/call 时指定只读工具名")
    p.add_argument("--tool-args", default="{}", help="tools/call 的 arguments(JSON)")
    p.add_argument("--p95-ms", type=float, default=800.0, help="PASS 阈值(毫秒)")
    p.add_argument("--label", default="", help="报告标签,如 direct-8000 / via-nginx")
    p.add_argument("--print-body", action="store_true",
                   help="先发 1 次单请求并打印响应体(探测参数/确认 isError=false)")
    p.add_argument("--get", action="store_true",
                   help="GET 模式:压 --url 指定的匿名只读业务端点(无 JSON-RPC 载荷)")
    return p.parse_args(argv)


def load_token(args) -> str:
    if args.token:
        return args.token
    if args.token_file:
        for line in Path(args.token_file).read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith("MCP_SERVER_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def parse_mix(spec: str) -> list[tuple[str, int]]:
    out = []
    for part in spec.split(","):
        name, _, weight = part.partition(":")
        out.append((name.strip(), int(weight or 1)))
    total = sum(w for _, w in out) or 1
    # 展开成确定性序列,避免每个线程各自随机导致配比漂移
    seq = []
    for name, weight in out:
        seq.extend([name] * max(1, round(weight / total * 100)))
    return seq


def payload(kind: str, req_id: int, tool: str, tool_args: dict) -> bytes:
    if kind == "initialize":
        body = {"jsonrpc": "2.0", "id": req_id, "method": "initialize", "params": {}}
    elif kind == "tools_list":
        body = {"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}}
    else:
        body = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                "params": {"name": tool, "arguments": tool_args}}
    return json.dumps(body).encode("utf-8")


def get_conn(scheme: str, host: str, port: int, timeout: float):
    conn = getattr(_local, "conn", None)
    if conn is None:
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port, timeout=timeout)
        _local.conn = conn
    return conn


def one_request(url: str, token: str, host_header: str, body: bytes, timeout: float,
                method: str = "POST") -> tuple[float, int, str]:
    parts = urlsplit(url)
    scheme = parts.scheme or "http"
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    headers = {"Connection": "keep-alive"}
    if method != "GET":
        headers["Content-Type"] = "application/json"
    if host_header:
        headers["Host"] = host_header
    if token:
        headers["X-MCP-Token"] = token

    started = time.perf_counter()
    for attempt in (1, 2):
        try:
            conn = get_conn(scheme, host, port, timeout)
            conn.request(method, path, body=None if method == "GET" else body, headers=headers)
            resp = conn.getresponse()
            text = resp.read(2000).decode("utf-8", "replace")
            elapsed = (time.perf_counter() - started) * 1000
            status = resp.status
            if method != "GET" and status == 200 and ('"error"' in text or '"isError": true' in text):
                status = 299  # JSON-RPC 层错误或工具执行异常(isError)也算失败,单独标注
            return elapsed, status, text
        except Exception as exc:  # 连接被复用断开时重建一次,仍失败才算错误
            with contextlib.suppress(Exception):
                _local.conn.close()
            _local.conn = None
            if attempt == 2:
                return (time.perf_counter() - started) * 1000, -1, f"{type(exc).__name__}: {exc}"
    return 0.0, -1, "unreachable"


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    k = min(len(values) - 1, max(0, round(q * (len(values) - 1))))
    return sorted(values)[k]


def main(argv=None) -> int:
    # Windows 控制台默认 GBK,响应体含非 GBK 字符时 print 会崩;统一转 UTF-8 并容错
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    token = load_token(args)
    seq = parse_mix(args.mix)
    tool_args = json.loads(args.tool_args)
    if args.tool:
        seq = ["tools_call"] * len(seq)
    if not token and not args.get:
        print("WARN: 无 Token,/mcp 请求预期 403;本档仅用于脚本自检", flush=True)
    if args.print_body:
        if args.get:
            kind, probe = "GET", b""
            elapsed, status, text = one_request(
                args.url, token, args.host_header, probe, args.timeout, "GET")
        else:
            kind = "tools_call" if args.tool else seq[0]
            probe = payload(kind, 1, args.tool, tool_args)
            elapsed, status, text = one_request(
                args.url, token, args.host_header, probe, args.timeout)
        print(f"PROBE kind={kind} status={status} latency_ms={round(elapsed, 2)}", flush=True)
        print("PROBE_BODY " + text, flush=True)

    lat: list[float] = []
    statuses: dict[int, int] = {}
    lock = threading.Lock()
    started = time.perf_counter()

    def worker(idx: int):
        local_lat, local_status = [], {}
        for i in range(idx, args.requests, args.concurrency):
            if args.get:
                body = b""
                elapsed, status, _ = one_request(
                    args.url, token, args.host_header, body, args.timeout, "GET")
            else:
                kind = seq[i % len(seq)]
                body = payload(kind, i + 1, args.tool, tool_args)
                elapsed, status, _ = one_request(
                    args.url, token, args.host_header, body, args.timeout)
            local_lat.append(elapsed)
            local_status[status] = local_status.get(status, 0) + 1
        with lock:
            lat.extend(local_lat)
            for k, v in local_status.items():
                statuses[k] = statuses.get(k, 0) + v

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(args.concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - started

    ok_200 = statuses.get(200, 0)
    ok_2xx = sum(v for s, v in statuses.items() if 200 <= s < 300)
    ok = ok_2xx if args.get else ok_200
    errors = args.requests - ok
    p95 = pct(lat, 0.95)
    verdict = "PASS" if errors == 0 and p95 <= args.p95_ms else "FAIL"
    mcp_mix = f"tools/call {args.tool}" if args.tool else args.mix
    mix = f"GET {urlsplit(args.url).path}" if args.get else mcp_mix
    summary = {
        "label": args.label or args.url,
        "url": args.url,
        "requests": args.requests,
        "concurrency": args.concurrency,
        "mix": mix,
        "wall_s": round(wall, 3),
        "rps": round(args.requests / wall, 2) if wall else 0,
        "ok": ok,
        "errors": errors,
        "status_counts": {str(k): v for k, v in sorted(statuses.items())},
        "latency_ms": {
            "p50": round(pct(lat, 0.50), 2),
            "p90": round(pct(lat, 0.90), 2),
            "p95": round(p95, 2),
            "p99": round(pct(lat, 0.99), 2),
            "max": round(max(lat), 2) if lat else 0,
            "mean": round(statistics.fmean(lat), 2) if lat else 0,
        },
        "threshold_p95_ms": args.p95_ms,
        "verdict": verdict,
    }
    print("L3_RESULT " + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())