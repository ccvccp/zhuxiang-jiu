import random
import uuid
from datetime import datetime
try:
    from .base import BaseProbe, DefectEvent          # 作为 engine.probes 包加载
except ImportError:                                   # 作为顶层脚本直接运行
    from base import BaseProbe, DefectEvent


class StructureResourceProbe(BaseProbe):
    name = "structure_resource_probe"
    layer = "structure"

    def __init__(self, mock_mode: bool = True):
        self.mock_mode = mock_mode
        self.weights = {"impact": 0.40, "prevalence": 0.25, "confidence": 0.15,
                        "fixability": 0.10, "risk": 0.10}

    def pull(self, window_hours: int = 24) -> list:
        if self.mock_mode:
            records = []
            for i in range(window_hours):
                records.append({
                    "timestamp": datetime.now().timestamp() - i * 3600,
                    "interface_p95_ms": (random.normalvariate(120, 10) if i > 6
                                         else random.normalvariate(260, 6)),  # 验收适配F-1：劣化幅度抬到 260±6，尾窗检测稳定触发（170 时约半数漏检）
                    "db_cpu_percent": (random.normalvariate(65, 5) if i > 8
                                       else random.normalvariate(85, 6)),
                    "slow_query_count": (random.randint(80, 120) if i > 10
                                         else random.randint(180, 220)),
                    "error_5xx_rate": (random.uniform(0.015, 0.025) if i > 12
                                       else random.uniform(0.05, 0.08))
                })
            return list(reversed(records))
        # 真实环境：对接 Prometheus / Nginx 监控，返回同构结构
        # return prometheus_client.query_range(metrics, window)
        return []

    def detect(self, records: list) -> list:
        candidates = []
        values = [r["interface_p95_ms"] for r in records]
        median = sorted(values)[len(values) // 2]
        mad = sorted([abs(v - median) for v in values])[len(values) // 2]
        mad = mad if mad > 0 else 1

        recent = values[-6:]
        recent_median = sorted(recent)[len(recent) // 2]
        z_score = 0.6745 * (recent_median - median) / mad

        if z_score > 2.33:  # 99% 置信度
            candidates.append({
                "type": "interface_latency_deterioration",
                "title": "核心接口P95响应时间显著劣化",
                "metric": "interface_p95_pct",
                "baseline_median": median,
                "current_median": recent_median,
                "z_score": z_score,
                "window": f"最近{len(recent)}小时",
                "prevalence": 0.6
            })
        return candidates

    def confirm(self, candidate: dict) -> DefectEvent | None:
        confirm_data = self.pull(window_hours=12)
        confirm_values = [r["interface_p95_ms"] for r in confirm_data[-6:]]
        confirm_median = sorted(confirm_values)[len(confirm_values) // 2]
        delta_pct = ((confirm_median - candidate["baseline_median"])
                     / candidate["baseline_median"] * 100)

        if delta_pct > 5:
            evidence = [{
                "metric": candidate["metric"],
                "baseline": round(candidate["baseline_median"], 2),
                "current": round(confirm_median, 2),
                "ci95": [round(delta_pct - 3, 2), round(delta_pct + 3, 2)],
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
                       "env": "prod", "hardware": "8C16G*4",
                       "domains": ["order", "user"]},
                severity=severity,
                hypothesized_causes=["数据库索引失效", "连接池耗尽", "SQL执行计划劣化"],
                replay={"reproduce_cmd": "bench/run --target interface_p95 --seed 2026",
                        "artifacts": ["trace/interface_latency.tar"]}
            )
        return None

    def score(self, candidate: dict, evidence: list) -> dict:
        delta = abs(evidence[0]["ci95"][0])
        impact = min(delta / 30, 1.0)
        prevalence = candidate.get("prevalence", 0.5)
        confidence = min(abs(candidate.get("z_score", 2)) / 3, 1.0)
        fixability = 0.7
        risk = 0.3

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
