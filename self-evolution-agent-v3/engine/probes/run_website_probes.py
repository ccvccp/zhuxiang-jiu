import os
import sys
from pathlib import Path

# 兼容直接运行（python run_website_probes.py）与包内运行两种方式
sys.path.insert(0, str(Path(__file__).resolve().parent))
from structure_resource_probe import StructureResourceProbe
from traffic_data_probe import TrafficDataProbe
from user_behavior_probe import UserBehaviorProbe

BASE_DIR = Path(r"D:\网站架构设计\self-evolution-agent-v3")
OUTPUT_DIR = BASE_DIR / "output" / "defects"


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    probes = [
        StructureResourceProbe(mock_mode=True),
        TrafficDataProbe(mock_mode=True),
        UserBehaviorProbe(mock_mode=True),
    ]

    all_defects = []
    for probe in probes:
        print(f"[运行探针] {probe.name}")
        records = probe.pull(window_hours=24)
        candidates = probe.detect(records)
        print(f"  发现候选缺陷: {len(candidates)} 个")
        for cand in candidates:
            event = probe.confirm(cand)
            if event:
                all_defects.append(event)
                print(f"  确认缺陷: {event.title}  严重度: {event.severity['grade']}")
            else:
                print(f"  复现失败，已归档: {cand['title']}")

    for defect in all_defects:
        path = OUTPUT_DIR / f"{defect.defect_id}.json"
        with open(path, "w", encoding="utf-8") as f:
            f.write(defect.to_json())

    print(f"探针执行完成，共生成有效缺陷事件 {len(all_defects)} 个")
    return all_defects


if __name__ == "__main__":
    main()
