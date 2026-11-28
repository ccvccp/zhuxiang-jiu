# -*- coding: utf-8 -*-
"""Prometheus 指标导出 (P1-8, 方案 §六「指标口径唯一文件」采集三条要求)。

三条要求落地:
  ① 统一标签 —— 六元组(model_version/data_version/config_hash/seed/hardware_topology/
     path_scope)在注册时强制缺失即拒(与 metrics_caliber.v1.yaml collection_rules 对齐)
  ② 双通道冗余 —— render() 出文本供时序库抓取; 原始记录经 record_json() 落 artifacts
  ③ 不可变快照 —— 每次注册带 config_hash 标签, 禁止「改配置不记录」

导出为 Prometheus 文本展示格式(纯 stdlib); 抓取端点用 scripts/metrics_exporter.py 起。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

# metrics_caliber.v1.yaml collection_rules.labels_mandatory 的唯一实现源
REQUIRED_LABELS = ("model_version", "data_version", "config_hash",
                   "seed", "hardware_topology", "path_scope")


class MissingLabelsError(ValueError):
    pass


def _fmt_label_value(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


@dataclass
class Sample:
    name: str
    value: float
    labels: dict[str, str]
    ts: float
    kind: str = "gauge"          # gauge | counter
    help: str = ""


class MetricsRegistry:
    """线程安全的样本注册 + 文本渲染 + 原始留痕。"""

    def __init__(self, raw_log_path: Path | None = None):
        self._lock = threading.Lock()
        self._samples: list[Sample] = []
        self._raw_log = Path(raw_log_path) if raw_log_path else None
        self._meta: dict[str, str] = {}

    def set_meta(self, **labels: str) -> None:
        """登记本轮统一标签默认值(可被单条样本覆盖)。"""
        self._meta.update({k: str(v) for k, v in labels.items()})

    def add(self, name: str, value: float, kind: str = "gauge",
            help: str = "", extra_labels: dict[str, str] | None = None) -> Sample:
        labels = {**self._meta, **{k: str(v) for k, v in (extra_labels or {}).items()}}
        missing = [k for k in REQUIRED_LABELS if not labels.get(k)]
        if missing:
            raise MissingLabelsError(
                "指标缺统一标签(安全硬规则: 改配置不记录=禁): %s 缺 %s" % (name, ",".join(missing)))
        s = Sample(name, float(value), labels, time.time(), kind, help)
        with self._lock:
            self._samples.append(s)
            if self._raw_log is not None:
                self._raw_log.parent.mkdir(parents=True, exist_ok=True)
                with self._raw_log.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(s.__dict__, ensure_ascii=False) + "\n")
        return s

    def render(self) -> str:
        """Prometheus 文本展示格式(0.0.4)。同名指标 HELP/TYPE 只输出一次。"""
        with self._lock:
            samples = list(self._samples)
        lines: list[str] = []
        seen: set[str] = set()
        for s in samples:
            if s.name not in seen:
                seen.add(s.name)
                if s.help:
                    lines.append("# HELP %s %s" % (s.name, s.help))
                lines.append("# TYPE %s %s" % (s.name, s.kind))
            label_str = ",".join('%s="%s"' % (k, _fmt_label_value(v))
                                 for k, v in sorted(s.labels.items()))
            lines.append("%s{%s} %s" % (s.name, label_str, repr(s.value) if s.value != int(s.value) else str(int(s.value))))
        return "\n".join(lines) + ("\n" if lines else "")


# ---------------------------------------------------------------- bench 结果适配
def load_bench_windows(records: list[dict], registry: MetricsRegistry,
                       defaults: dict[str, str]) -> int:
    """把压测窗口记录灌入注册表(每窗口一组指标)。

    record 字段(与 bench_4090d 窗口聚合对齐, 缺字段跳过该指标):
      window | ttft_p95 | ttft_avg | decode_avg | agg_tok_s | err | req
    返回写入的样本数。
    """
    n = 0
    for i, r in enumerate(records):
        extra = {"window": str(r.get("window", i))}
        if r.get("ttft_p95") is not None:
            registry.add("ubts_ttft_p95_seconds", float(r["ttft_p95"]),
                         help="TTFT P95 (caliber: 首个含 delta.content 的 chunk)",
                         extra_labels=extra)
            n += 1
        if r.get("decode_avg") is not None:
            registry.add("ubts_decode_tokens_per_second", float(r["decode_avg"]),
                         help="解码速度(剔除首token, 服务端usage)", extra_labels=extra)
            n += 1
        if r.get("agg_tok_s") is not None:
            registry.add("ubts_throughput_tokens_per_second", float(r["agg_tok_s"]),
                         help="窗口聚合吞吐(端到端含隧道)", extra_labels=extra)
            n += 1
        if r.get("err") is not None and r.get("req"):
            registry.add("ubts_request_error_ratio", float(r["err"]) / float(r["req"]),
                         help="窗口错误率", extra_labels=extra)
            n += 1
    return n
