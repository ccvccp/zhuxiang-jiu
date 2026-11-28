import json
import uuid
from pathlib import Path
from datetime import datetime
from knowledge_base import WebsiteKnowledgeBase

BASE_DIR = Path(r"D:\网站架构设计\self-evolution-agent-v3")
DEFECT_DIR = BASE_DIR / "output" / "defects"
HYPOTHESIS_DIR = BASE_DIR / "output" / "hypotheses"


class HypothesisGenerator:
    def __init__(self):
        self.kb = WebsiteKnowledgeBase()
        self.lambda_cost = 0.6
        self.mu_risk = 0.4
        self.beta_novelty = 0.5
        HYPOTHESIS_DIR.mkdir(parents=True, exist_ok=True)

    def generate_for_defect(self, defect_event: dict) -> list:
        patterns = self.kb.match_patterns(defect_event.get("type",
                                                            defect_event["title"]))
        if not patterns:
            patterns = self.kb.match_patterns("interface_latency_deterioration")

        hypotheses = []
        for pattern in patterns:
            severity_score = defect_event["severity"]["score"]
            expected_gain = pattern.expected_gain * severity_score
            success_prob = pattern.historical_success_rate
            cost = pattern.avg_cost
            risk = (0.2 if pattern.risk_level == "low"
                    else 0.5 if pattern.risk_level == "medium" else 0.8)
            novelty = 0.3

            score = (expected_gain * success_prob
                     - self.lambda_cost * cost
                     - self.mu_risk * risk
                     + self.beta_novelty * novelty)

            hypotheses.append({
                "hypothesis_id": (f"H-WEB-{datetime.now().strftime('%Y%m%d')}"
                                 f"-{str(uuid.uuid4())[:4]}"),
                "defect_id": defect_event["defect_id"],
                "claim": pattern.claim,
                "target_surface": pattern.target_surface,
                "change_type": pattern.change_type,
                "expected_gain": {
                    "metric": defect_event["evidence"][0]["metric"],
                    "delta": expected_gain,
                    "ci": [expected_gain * 0.7, expected_gain * 1.3]
                },
                "compute_unit": cost,
                "falsifier": pattern.falsifier_template,
                "pattern_id": pattern.pattern_id,
                "priority_score": round(score, 3),
                "risk_level": pattern.risk_level,
                "status": "pool",
                "created_at": datetime.now().isoformat()
            })

        hypotheses.sort(key=lambda x: x["priority_score"], reverse=True)
        return hypotheses

    def generate_all(self):
        all_hypotheses = []
        for defect_file in DEFECT_DIR.glob("*.json"):
            with open(defect_file, "r", encoding="utf-8") as f:
                defect = json.load(f)
            if defect["severity"]["grade"] in ["S1", "S2"]:
                all_hypotheses.extend(self.generate_for_defect(defect))

        all_hypotheses.sort(key=lambda x: x["priority_score"], reverse=True)
        for hypo in all_hypotheses:
            path = HYPOTHESIS_DIR / f"{hypo['hypothesis_id']}.json"
            with open(path, "w", encoding="utf-8") as f:
                json.dump(hypo, f, ensure_ascii=False, indent=2)

        print(f"生成优化假设 {len(all_hypotheses)} 个，已按优先级排序")
        return all_hypotheses


if __name__ == "__main__":
    HypothesisGenerator().generate_all()
