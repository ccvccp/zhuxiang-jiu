import json
import subprocess
import sys
from pathlib import Path
from datetime import datetime

BASE_DIR = Path(r"D:\网站架构设计\self-evolution-agent-v3")
ENGINE_PATH = BASE_DIR / "engine" / "gate_engine_v2.py"
CONFIG_PATH = BASE_DIR / "config" / "acceptance_gate_config_v2.yaml"
OVERLAY_PATH = BASE_DIR / "config" / "website_overlay_v3.yaml"
RESULT_DIR = BASE_DIR / "output" / "verdicts"
REPORT_DIR = BASE_DIR / "output" / "reports"

sys.path.insert(0, str(BASE_DIR / "engine" / "probes"))
sys.path.insert(0, str(BASE_DIR / "engine" / "automation"))

from run_website_probes import main as run_probes
from hypothesis_generator import HypothesisGenerator
from change_spec_generator import ChangeSpecGenerator
from knowledge_base import WebsiteKnowledgeBase

# 无控制台化：在非交互会话（计划任务/服务）下调用 python 子进程时不弹出控制台窗口
CREATE_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class ClosedLoopOrchestrator:
    def __init__(self, auto_approve_low_risk: bool = True):
        self.auto_approve_low_risk = auto_approve_low_risk
        self.kb = WebsiteKnowledgeBase()
        RESULT_DIR.mkdir(parents=True, exist_ok=True)
        REPORT_DIR.mkdir(parents=True, exist_ok=True)

    def step1_probe_detect(self):
        print("阶段1：缺陷感知探针执行")
        return run_probes()

    def step2_hypothesis_generate(self):
        print("阶段2：优化假设生成与排序")
        return HypothesisGenerator().generate_all()

    def step3_change_spec_generate(self, top_n: int = 2):
        print("阶段3：变更单自动合成")
        return ChangeSpecGenerator().generate_top_n(n=top_n)

    def step4_gate_verify(self, manifest_path: Path):
        cmd = ["python", str(ENGINE_PATH),
               "--config", str(CONFIG_PATH),
               "--overlay", str(OVERLAY_PATH),
               "--manifest", str(manifest_path),
               "--gate", "G2_full_offline"]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                creationflags=CREATE_FLAGS)
        verdict = (json.loads(result.stdout) if result.returncode in [0, 1]
                   else {"status": "ERROR", "reasons": [result.stderr[-400:]]})

        verdict_path = RESULT_DIR / f"{manifest_path.stem}_verdict.json"
        with open(verdict_path, "w", encoding="utf-8") as f:
            json.dump(verdict, f, ensure_ascii=False, indent=2)

        print(f"  裁决结果: {verdict.get('status')}")
        if verdict.get("reasons"):
            print(f"  原因码: {', '.join(verdict['reasons'])}")
        return verdict

    def step5_knowledge_update(self, pattern_id: str, verdict: dict):
        success = verdict["status"] == "PASS"
        self.kb.update_pattern_success(pattern_id, success, 0)
        print(f"  知识库已更新: 模式 {pattern_id} 结果 {'成功' if success else '失败'}")

    def run_full_cycle(self):
        start_time = datetime.now()
        defects = self.step1_probe_detect()
        if not defects:
            print("未发现有效缺陷，本轮闭环结束")
            return
        hypotheses = self.step2_hypothesis_generate()
        if not hypotheses:
            print("未生成有效优化假设，本轮闭环结束")
            return
        changes = self.step3_change_spec_generate(top_n=2)
        if not changes:
            print("未生成有效变更单，本轮闭环结束")
            return

        passed = 0
        for cs, manifest_path in changes:
            verdict = self.step4_gate_verify(manifest_path)
            pattern_id = next((h["pattern_id"] for h in hypotheses
                               if h["hypothesis_id"] == cs["hypothesis_id"]),
                              "PAT-WEB-001")
            self.step5_knowledge_update(pattern_id, verdict)
            if verdict["status"] == "PASS":
                passed += 1

        end_time = datetime.now()
        report = {
            "cycle_start": start_time.isoformat(),
            "cycle_end": end_time.isoformat(),
            "duration_seconds": round((end_time - start_time).total_seconds(), 2),
            "defects_found": len(defects),
            "hypotheses_generated": len(hypotheses),
            "changes_verified": len(changes),
            "changes_passed": passed,
            "auto_approved": self.auto_approve_low_risk
        }
        report_path = REPORT_DIR / f"cycle_{start_time.strftime('%Y%m%d_%H%M%S')}.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        print(f"本轮闭环完成：缺陷 {len(defects)}，假设 {len(hypotheses)}，"
              f"通过 {passed}/{len(changes)}，报告 {report_path}")


if __name__ == "__main__":
    ClosedLoopOrchestrator(auto_approve_low_risk=True).run_full_cycle()
