#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自进化指标抓取端点 (P1-8): 起 /metrics HTTP 端点供 Prometheus 抓取。

用法:
  python scripts/metrics_exporter.py --port 18100 \
      --model-version m-2026-10-28 --config-hash 9f31ac \
      --hardware-topology 4090D-single --path-scope e2e-tunnel \
      --bench-json <bench 窗口 json>

统一标签六元组按 metrics_caliber.v1.yaml 强制(data_version/seed 可用 --data-version/--seed 覆写)。
"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from selfevo.observability.prom_metrics import MetricsRegistry, load_bench_windows  # noqa: E402


def _safe_resolve(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def build_registry(args) -> MetricsRegistry:
    raw_log = ROOT / "artifacts" / "metrics_raw.jsonl"
    reg = MetricsRegistry(raw_log_path=raw_log)
    reg.set_meta(model_version=args.model_version, data_version=args.data_version,
                 config_hash=args.config_hash, seed=args.seed,
                 hardware_topology=args.hardware_topology, path_scope=args.path_scope)
    if args.bench_json:
        records = json.loads(Path(args.bench_json).read_text(encoding="utf-8"))
        n = load_bench_windows(records if isinstance(records, list) else records.get("windows", []),
                               reg, {})
        print("loaded %d samples from %s" % (n, args.bench_json))
    return reg


def make_handler(reg: MetricsRegistry):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.rstrip("/") != "/metrics":
                self.send_response(404)
                self.end_headers()
                return
            body = reg.render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *a):  # 静默访问日志
            pass

    return Handler


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=18100)
    ap.add_argument("--model-version", default="unknown")
    ap.add_argument("--data-version", default="dv001")
    ap.add_argument("--config-hash", default="unknown")
    ap.add_argument("--seed", default="na")
    ap.add_argument("--hardware-topology", default="4090D-single")
    ap.add_argument("--path-scope", default="e2e-tunnel", choices=["e2e-tunnel", "bare-metal"])
    ap.add_argument("--bench-json", default="")
    args = ap.parse_args(argv)

    reg = build_registry(args)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(reg))
    print("metrics endpoint on http://127.0.0.1:%d/metrics (raw -> artifacts/metrics_raw.jsonl)"
          % args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
