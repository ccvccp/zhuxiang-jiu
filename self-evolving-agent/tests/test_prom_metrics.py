# -*- coding: utf-8 -*-
"""prom_metrics 导出器测试 (P1-8): 标签强制/文本格式/bench 适配/HTTP 冒烟。"""
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from http.server import ThreadingHTTPServer

from selfevo.observability.prom_metrics import (
    MetricsRegistry,
    MissingLabelsError,
    load_bench_windows,
)

import pytest

META = {"model_version": "m-1", "data_version": "dv001", "config_hash": "abc",
        "seed": "7", "hardware_topology": "4090D", "path_scope": "e2e-tunnel"}


def _reg(tmp_path=None):
    return MetricsRegistry(raw_log_path=tmp_path / "raw.jsonl" if tmp_path else None)


def test_missing_labels_rejected(tmp_path):
    reg = _reg(tmp_path)
    reg.set_meta(model_version="m-1")          # 只给一个 → 六缺五
    with pytest.raises(MissingLabelsError):
        reg.add("ubts_ttft_p95_seconds", 0.42)


def test_render_text_format(tmp_path):
    reg = _reg(tmp_path)
    reg.set_meta(**META)
    reg.add("ubts_ttft_p95_seconds", 0.42, help="TTFT P95", extra_labels={"window": "m1"})
    reg.add("ubts_ttft_p95_seconds", 0.55, extra_labels={"window": "m2"})
    text = reg.render()
    assert "# HELP ubts_ttft_p95_seconds TTFT P95" in text
    assert "# TYPE ubts_ttft_p95_seconds gauge" in text
    assert 'config_hash="abc"' in text and 'path_scope="e2e-tunnel"' in text
    assert 'window="m1"} 0.42' in text and 'window="m2"} 0.55' in text
    # HELP/TYPE 只出现一次(两条同名样本)
    assert text.count("# TYPE ubts_ttft_p95_seconds") == 1


def test_raw_log_dual_channel(tmp_path):
    reg = _reg(tmp_path)
    reg.set_meta(**META)
    reg.add("ubts_throughput_tokens_per_second", 41.2)
    lines = (tmp_path / "raw.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["name"] == "ubts_throughput_tokens_per_second"
    assert rec["labels"]["model_version"] == "m-1"


def test_load_bench_windows(tmp_path):
    reg = _reg(tmp_path)
    reg.set_meta(**META)
    records = [
        {"window": 1, "ttft_p95": 0.31, "decode_avg": 41.2, "agg_tok_s": 620.5, "err": 0, "req": 60},
        {"window": 2, "ttft_p95": 0.29, "decode_avg": None},        # 缺字段跳过该指标
    ]
    n = load_bench_windows(records, reg, {})
    assert n == 5      # w1: 4 项 + w2: 1 项
    text = reg.render()
    assert "ubts_request_error_ratio" in text
    assert "ubts_decode_tokens_per_second" in text


def test_http_endpoint_smoke(tmp_path):
    reg = _reg(tmp_path)
    reg.set_meta(**META)
    reg.add("ubts_ttft_p95_seconds", 0.4)

    from scripts.metrics_exporter import make_handler
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(reg))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/metrics" % port, timeout=5) as r:
            assert r.status == 200
            body = r.read().decode("utf-8")
        assert "ubts_ttft_p95_seconds" in body and 'seed="7"' in body
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/other" % port, timeout=5)
            raise AssertionError("404 expected")
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
