import random
import uuid
from datetime import datetime
try:
    from .base import BaseProbe, DefectEvent          # 作为 engine.probes 包加载
except ImportError:                                   # 作为顶层脚本直接运行
    from base import BaseProbe, DefectEvent


class UserBehaviorProbe(BaseProbe):
    name = "user_behavior_probe"
    layer = "behavior"

    def __init__(self, mock_mode: bool = True):
        self.mock_mode = mock_mode
        self.weights = {"impact": 0.40, "prevalence": 0.25, "confidence": 0.15,
                        "fixability": 0.10, "risk": 0.10}

    def pull(self, window_hours: int = 24) -> list:
        if self.mock_mode:
            records = []
            for i in range(window_hours):
                white_rate = 0.08 if i >= window_hours - 8 else 0.02  # 验收适配F-1：白屏抬升放在最近 8 小时
                records.append({
                    "hour": i,
                    "pv": 50000,
                    "white_screen_count": int(50000 * white_rate),
                    "white_screen_rate": white_rate + random.uniform(-0.005, 0.005),
                    "conversion_rate": 0.12 if i > 8 else 0.08
                })
            return records
        return []

    def detect(self, records: list) -> list:
        candidates = []
        rates = [r["white_screen_rate"] for r in records]
        baseline = sum(rates[:-8]) / len(rates[:-8])
        current = sum(rates[-8:]) / len(rates[-8:])
        rise = current - baseline

        if rise > 0.02:
            candidates.append({
                "type": "white_screen_rise",
                "title": "页面白屏率显著上升",
                "metric": "white_screen_rate",
                "baseline": baseline,
                "current": current,
                "rise_abs": rise,
                "prevalence": 0.5,
                "affected_pages": ["首页", "商品详情页", "结算页"]
            })
        return candidates

    def confirm(self, candidate: dict) -> DefectEvent | None:
        confirm_data = self.pull(window_hours=12)
        confirm_rate = sum(r["white_screen_rate"] for r in confirm_data[-6:]) / 6
        rise = confirm_rate - candidate["baseline"]
        if rise > 0.015:
            evidence = [{
                "metric": "white_screen_rate",
                "baseline": round(candidate["baseline"], 4),
                "current": round(confirm_rate, 4),
                "ci95": [round(rise - 0.005, 4), round(rise + 0.005, 4)],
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
                       "env": "prod", "pages": candidate["affected_pages"]},
                severity=severity,
                hypothesized_causes=["前端资源加载失败", "JS执行报错", "接口超时"],
                replay={"reproduce_cmd": "e2e/run --pages checkout",
                        "artifacts": ["trace/white_screen_snapshot.tar"]}
            )
        return None

    def score(self, candidate: dict, evidence: list) -> dict:
        rise = candidate["rise_abs"]
        impact = min(rise / 0.05, 1.0)
        prevalence = len(candidate.get("affected_pages", [])) / 10
        confidence = 0.85
        fixability = 0.6
        risk = 0.4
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
