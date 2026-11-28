import json
from pathlib import Path
from dataclasses import dataclass, asdict

BASE_DIR = Path(r"D:\网站架构设计\self-evolution-agent-v3")
KB_PATH = BASE_DIR / "data" / "website_knowledge_base.json"


@dataclass
class OptimizationPattern:
    pattern_id: str
    defect_type: str
    change_type: str
    claim: str
    target_surface: str
    expected_gain: float
    historical_success_rate: float
    avg_cost: float
    risk_level: str
    falsifier_template: str
    diff_template: str
    rollback_template: str


class WebsiteKnowledgeBase:
    def __init__(self):
        KB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.patterns = self._load_init_kb()

    def _load_init_kb(self) -> list:
        if KB_PATH.exists():
            with open(KB_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return [OptimizationPattern(**item) for item in data]
        return self._init_default_kb()

    def _init_default_kb(self) -> list:
        default_patterns = [
            OptimizationPattern(
                pattern_id="PAT-WEB-001",
                defect_type="interface_latency_deterioration",
                change_type="database_optimization",
                claim="新增联合索引可降低接口P95响应时间15%以上",
                target_surface="mysql_index",
                expected_gain=18.0,
                historical_success_rate=0.75,
                avg_cost=2.0,
                risk_level="low",
                falsifier_template="优化后接口P95下降幅度<5%则假设不成立",
                diff_template=("ALTER TABLE {table} ADD INDEX "
                               "idx_{col1}_{col2} ({col1}, {col2});"),
                rollback_template=("ALTER TABLE {table} "
                                   "DROP INDEX idx_{col1}_{col2};")
            ),
            OptimizationPattern(
                pattern_id="PAT-WEB-002",
                defect_type="cdn_hit_rate_drop",
                change_type="cdn_optimization",
                claim="调整缓存过期时间与压缩规则可提升CDN命中率5%以上",
                target_surface="cdn_cache_rule",
                expected_gain=6.0,
                historical_success_rate=0.82,
                avg_cost=1.0,
                risk_level="low",
                falsifier_template="优化后CDN命中率提升<2%则假设不成立",
                diff_template="location ~* \\.(js|css|png)$ { expires 7d; gzip on; }",
                rollback_template="恢复原缓存配置版本"
            ),
            OptimizationPattern(
                pattern_id="PAT-WEB-003",
                defect_type="white_screen_rise",
                change_type="frontend_performance",
                claim="资源懒加载与分包优化可降低白屏率20%以上",
                target_surface="frontend_asset",
                expected_gain=25.0,
                historical_success_rate=0.68,
                avg_cost=3.0,
                risk_level="medium",
                falsifier_template="优化后白屏率下降<10%则假设不成立",
                diff_template="启用路由懒加载，拆分主包体积",
                rollback_template="回退到前端版本v{prev_version}"
            )
        ]
        self._save_kb(default_patterns)
        return default_patterns

    def _save_kb(self, patterns: list):
        with open(KB_PATH, "w", encoding="utf-8") as f:
            json.dump([asdict(p) for p in patterns], f, ensure_ascii=False, indent=2)

    def match_patterns(self, defect_type: str, top_k: int = 3) -> list:
        matched = [p for p in self.patterns if p.defect_type == defect_type]
        matched.sort(key=lambda x: x.historical_success_rate, reverse=True)
        return matched[:top_k]

    def update_pattern_success(self, pattern_id: str, success: bool, actual_gain: float):
        for p in self.patterns:
            if p.pattern_id == pattern_id:
                total = p.historical_success_rate * 100
                new_total = total + 1 if success else total
                p.historical_success_rate = round(new_total / 101, 3)
                break
        self._save_kb(self.patterns)
