from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
import json


@dataclass
class DefectEvent:
    defect_id: str
    layer: str
    detector: str
    title: str
    evidence: list
    scope: dict
    severity: dict
    hypothesized_causes: list
    replay: dict
    status: str = "open"
    false_positive_history: int = 0
    scene: str = "website"
    type: str = ""  # 验收适配F-2：事件携带缺陷类型，供假设生成器匹配知识库模式

    def to_json(self):
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


class BaseProbe(ABC):
    name: str
    layer: str
    required_labels = ("site_id", "config_version", "env")

    @abstractmethod
    def pull(self, window_hours: int = 24) -> list:
        """拉取指定时间窗口的原始指标数据"""
        pass

    @abstractmethod
    def detect(self, records: list) -> list:
        """检测候选缺陷，返回候选列表"""
        pass

    @abstractmethod
    def confirm(self, candidate: dict) -> DefectEvent | None:
        """独立窗口复现验证，失败返回 None"""
        pass

    @abstractmethod
    def score(self, candidate: dict, evidence: list) -> dict:
        """计算严重度评分"""
        pass
