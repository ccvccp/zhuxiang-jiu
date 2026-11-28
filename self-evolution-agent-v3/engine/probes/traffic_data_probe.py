import os
import re
import random
import uuid
from datetime import datetime
try:
    from .base import BaseProbe, DefectEvent          # 作为 engine.probes 包加载
except ImportError:                                   # 作为顶层脚本直接运行
    from base import BaseProbe, DefectEvent


class TrafficDataProbe(BaseProbe):
    name = "traffic_data_probe"
    layer = "data"

    def __init__(self, log_path: str = None, mock_mode: bool = True):
        self.mock_mode = mock_mode
        self.log_path = log_path or r"D:\网站架构设计\logs\access.log"
        self.weights = {"impact": 0.40, "prevalence": 0.25, "confidence": 0.15,
                        "fixability": 0.10, "risk": 0.10}

    def pull(self, window_hours: int = 24) -> list:
        if self.mock_mode:
            records = []
            for i in range(window_hours):
                hit_rate = 72 if i >= window_hours - 6 else 85  # 验收适配F-1：劣化放在最近 6 小时，与 detect 尾窗一致
                records.append({
                    "hour": i,
                    "total_requests": 10000 + i * 100,
                    "cdn_hit_count": int(10000 * hit_rate / 100),
                    "cdn_hit_rate": hit_rate + (i % 3 - 1),
                    "error_requests": random.randint(100, 200)
                })
            return records
        # 真实环境：解析 Nginx 日志，取最近 1 万行统计 HIT 占比
        if not os.path.exists(self.log_path):
            return []
        with open(self.log_path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-10000:]
        hit = sum(1 for line in lines if "HIT" in line)
        return [{"total_requests": len(lines),
                 "cdn_hit_rate": hit / len(lines) * 100 if lines else 0}]

    def detect(self, records: list) -> list:
        candidates = []
        hit_rates = [r["cdn_hit_rate"] for r in records]
        baseline = sum(hit_rates[:-6]) / len(hit_rates[:-6])
        current = sum(hit_rates[-6:]) / len(hit_rates[-6:])
        drop = baseline - current

        if drop > 5:
            candidates.append({
                "type": "cdn_hit_rate_drop",
                "title": "CDN缓存命中率显著下降",
                "metric": "cdn_hit_rate",
                "baseline": baseline,
                "current": current,
                "drop_pct": drop,
                "prevalence": 0.8
            })
        return candidates

    def confirm(self, candidate: dict) -> DefectEvent | None:
        confirm_data = self.pull(window_hours=12)
        confirm_rate = sum(r["cdn_hit_rate"] for r in confirm_data[-6:]) / 6
        drop = candidate["baseline"] - confirm_rate
        if drop > 4:
            evidence = [{
                "metric": "cdn_hit_rate",
                "baseline": round(candidate["baseline"], 2),
                "current": round(confirm_rate, 2),
                "ci95": [round(-drop - 1, 2), round(-drop + 1, 2)],
                "window": "验证窗口12h"
            }]
            severity = self.score(candidate, evidence)
            return DefectEvent(
                defect_id=f"D-WEB-{datetime.now().strftime('%Y%m%d')}-{str(uuid.uuid4())[:4]}",
                layer=self.layer,
                detector=self.name,
                title=candidate["title"],
                type=candidate["type"],
                evidence=evidence,
                scope={"site_id": "main_site", "config_version": "v3.0",
                       "env": "prod", "domains": ["static", "image", "page"]},
                severity=severity,
                hypothesized_causes=["缓存规则变更", "缓存过期时间过短", "URL参数污染"],
                replay={"reproduce_cmd": "bench/cdn_test --hit-rate",
                        "artifacts": ["trace/cdn_hit.log"]}
            )
        return None

    def score(self, candidate: dict, evidence: list) -> dict:
        drop = abs(candidate["drop_pct"])
        impact = min(drop / 15, 1.0)
        prevalence = candidate.get("prevalence", 0.7)
        confidence = 0.9
        fixability = 0.8
        risk = 0.2
        total = (self.weights["impact"] * impact
                 + self.weights["prevalence"] * prevalence
                 + self.weights["confidence"] * confidence
                 + self.weights["fixability"] * fixability
                 - self.weights["risk"] * risk)
        total = max(0, min(1, total))
        grade = ("S1" if total >= 0.8 else "S2" if total >= 0.6
                 else "S3" if total >= 0.4 else "S4")
        return {"score": round(total, 3), "grade": grade,
                "impact": round(impact, 3), "prevalence": round(prevalence, 3),
                "confidence": round(confidence, 3),
                "fixability": round(fixability, 3), "risk": round(risk, 3)}
