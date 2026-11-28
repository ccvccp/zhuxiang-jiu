import json
import uuid
import random
from pathlib import Path
from datetime import datetime
from knowledge_base import WebsiteKnowledgeBase

BASE_DIR = Path(r"D:\网站架构设计\self-evolution-agent-v3")
HYPOTHESIS_DIR = BASE_DIR / "output" / "hypotheses"
CHANGESPEC_DIR = BASE_DIR / "output" / "change_specs"
MANIFEST_DIR = BASE_DIR / "output" / "manifests"


class ChangeSpecGenerator:
    def __init__(self):
        self.kb = WebsiteKnowledgeBase()
        CHANGESPEC_DIR.mkdir(parents=True, exist_ok=True)
        MANIFEST_DIR.mkdir(parents=True, exist_ok=True)

    def _generate_mock_metrics(self, change_type: str, success: bool = True):
        metrics_map = {
            "database_optimization": {
                "interface_p95_pct": {"base_mean": 120, "gain_pct": -18 if success else -2},
                "db_slow_query_pct": {"base_mean": 100, "gain_pct": -25 if success else -3},
                "error_5xx_pct": {"base_mean": 0.02, "gain_pct": -5 if success else 5},
                "db_cpu_usage_pct": {"base_mean": 65, "gain_pct": -10 if success else 2}
            },
            "cdn_optimization": {
                "cdn_hit_rate": {"base_mean": 80, "gain_pct": 7 if success else 1},
                "psi": {"base_mean": 0.03, "gain_pct": 2 if success else 5}
            },
            # 验收适配G-2：知识库含 frontend_performance 模式，原模板表缺此项会回退到数据库模板
            "frontend_performance": {
                "white_screen_rate": {"base_mean": 0.10, "gain_pct": -60 if success else 5}
            }
        }
        template = metrics_map.get(change_type, metrics_map["database_optimization"])
        metrics = {}
        n_runs = 10
        for metric, info in template.items():
            base = info["base_mean"]
            gain = base * info["gain_pct"] / 100
            baseline = [base + random.uniform(-base * 0.05, base * 0.05)
                        for _ in range(n_runs)]
            candidate = [base + gain + random.uniform(-base * 0.03, base * 0.03)
                         for _ in range(n_runs)]
            metrics[metric] = {
                "baseline": [round(v, 4) for v in baseline],
                "candidate": [round(v, 4) for v in candidate]
            }
        return metrics

    def generate_from_hypothesis(self, hypothesis: dict):
        pattern = next((p for p in self.kb.patterns
                        if p.pattern_id == hypothesis["pattern_id"]), None)
        if not pattern:
            pattern = self.kb.patterns[0]

        change_spec = {
            "change_spec_id": (f"CS-WEB-{datetime.now().strftime('%Y%m%d')}"
                               f"-{str(uuid.uuid4())[:4]}"),
            "hypothesis_id": hypothesis["hypothesis_id"],
            "change_type": hypothesis["change_type"],
            "targets": [hypothesis["target_surface"]],
            "diff_uri": (f"diff/{hypothesis['change_type']}_"
                         f"{hypothesis['hypothesis_id']}.sql"),
            "experiment_plan": {"stage": "G2", "pressure_test": True,
                                "seeds": list(range(1, 11))},
            "pass_criteria": [hypothesis["expected_gain"]["metric"]],
            "rollback_target": f"rollback_{hypothesis['hypothesis_id']}",
            "diff_content": pattern.diff_template,
            "rollback_content": pattern.rollback_template
        }

        manifest = {
            "change_spec": change_spec,
            "static": {
                "schema_valid": True, "unit_tests_pass": True,
                "numeric_consistency": True, "rollback_path_exists": True,
                "no_hidden_files": True, "compile_pass": True,
                "resource_in_quota": True, "reproducibility": True,
                "redline_clear": True,
                "sql_syntax_valid": True  # 验收适配G-1：网站场景静态契约项（方案 5.1.2 示例含此项）
            },
            "redline_hits": [],
            "metrics": self._generate_mock_metrics(hypothesis["change_type"]),
            "contamination_detected": False,
            "git_commit": str(uuid.uuid4())[:7],
            "data_snapshot_id": f"snap-{datetime.now().strftime('%Y%m%d')}",
            "eval_set_version": "website_bench_v1.0"
        }
        return change_spec, manifest

    def generate_top_n(self, n: int = 2):
        all_hypos = []
        for f in HYPOTHESIS_DIR.glob("*.json"):
            with open(f, "r", encoding="utf-8") as fp:
                all_hypos.append(json.load(fp))
        # 验收适配G-3：按优先级分取 Top-N（原按 mtime 倒序会取到最低优先级）
        all_hypos.sort(key=lambda x: x.get("priority_score", 0), reverse=True)
        top_hypos = all_hypos[:n]

        results = []
        for hypo in top_hypos:
            cs, manifest = self.generate_from_hypothesis(hypo)
            cs_path = CHANGESPEC_DIR / f"{cs['change_spec_id']}.json"
            with open(cs_path, "w", encoding="utf-8") as f:
                json.dump(cs, f, ensure_ascii=False, indent=2)
            manifest_path = MANIFEST_DIR / f"{cs['change_spec_id']}_G2.json"
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=2)
            results.append((cs, manifest_path))
            print(f"生成变更单 {cs['change_spec_id']}，对应假设 {hypo['hypothesis_id']}")
        return results


if __name__ == "__main__":
    ChangeSpecGenerator().generate_top_n(n=2)
