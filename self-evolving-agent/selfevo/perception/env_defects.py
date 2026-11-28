# -*- coding: utf-8 -*-
"""环境缺陷事件层: DefectEvent 契约 + JSONL 存储 + sentinel _env_patches 导入器。

依据: docs/自进化AI系统全项目部署与接入方案.md §4.2 (P1-6 交付物)。
定位: L2 感知层把「自由文本运维知识」结构化为可检索缺陷事件的第一步——
      使假设生成器(L3)能按 defect_id/scope/severity 检索既有事实。

与 perception.defects.Defect 的关系: 那是研究原型侧(表格基准 NN 剖面)的缺陷模型;
本模块是生产/基础设施侧的事件契约(带 scope 版本三元组与 replay), 两者不得混用
(口径分栏纪律, 见 acceptance/metrics_caliber.v1.yaml meta.forbidden_crossover)。
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# 严重度评分权重 (方案 §4.1 蓝图逐字)
SEVERITY_WEIGHTS = {"impact": 0.35, "prevalence": 0.2, "confidence": 0.2,
                    "fixability": 0.15, "risk": 0.1}

# 事件 7 天去重窗口 (探针工程纪律: 同一 title+scope 7 天内只保留一条并累加证据)
DEDUP_WINDOW_DAYS = 7

_SECRET_PATTERNS = (re.compile(r"password=\S+", re.I), re.compile(r"pg_dsn.{0,40}password", re.I | re.S))


@dataclass
class DefectEvent:
    """生产/基础设施缺陷事件 (方案 §4.2 JSON 契约的最小可用实现)。"""
    defect_id: str
    layer: str                    # structure | data | behavior | governance
    detector: str
    title: str
    evidence: list[dict] = field(default_factory=list)
    scope: dict = field(default_factory=dict)
    severity: dict = field(default_factory=dict)   # {score, grade, impact, prevalence, confidence, fixability, risk}
    hypothesized_causes: list[str] = field(default_factory=list)
    replay: dict = field(default_factory=dict)     # {reproduce_cmd, artifacts, note}
    status: str = "open"                            # open | promoted | rejected | archived
    false_positive_history: int = 0
    created_at: str = ""
    evidence_basis: str = ""                        # 如 "direct_observation_no_ci" — 诚实标注证据形态

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def compute_severity(impact: float, prevalence: float, confidence: float,
                         fixability: float, risk: float) -> dict:
        w = SEVERITY_WEIGHTS
        score = (w["impact"] * impact + w["prevalence"] * prevalence
                 + w["confidence"] * confidence + w["fixability"] * fixability
                 - w["risk"] * risk)
        score = round(min(1.0, max(0.0, score)), 4)
        # 等级: 小样本导入期用固定映射; 探针舰队上线后按滚动窗口分位数动态定级(P1-7)
        grade = "S2" if score >= 0.55 else ("S3" if score >= 0.35 else "S4")
        return {"score": score, "grade": grade, "impact": round(impact, 2),
                "prevalence": round(prevalence, 2), "confidence": round(confidence, 2),
                "fixability": round(fixability, 2), "risk": round(risk, 2)}


class DefectEventStore:
    """JSONL 追加式存储; 按 title+scope 去重(7 天窗口内累加出现次数)。"""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> list[dict]:
        if not self.path.exists():
            return []
        events = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
        return events

    def upsert(self, event: DefectEvent) -> str:
        """插入或去重(单个)。返回 'inserted' | 'deduped'。"""
        stats = self.batch_upsert([event])
        return "inserted" if stats["inserted"] else "deduped"

    def batch_upsert(self, new_events: list[DefectEvent]) -> dict:
        """批量插入/去重: 整个过程只在开头读一次、结尾写一次。
        (WinFsp 网络卷存在读后写陈旧, 逐事件 read-modify-write 会放大丢失更新)"""
        stats = {"inserted": 0, "deduped": 0}
        events = self.load()
        now = datetime.now(timezone.utc)
        for event in new_events:
            for pat in _SECRET_PATTERNS:
                if pat.search(json.dumps(event.to_dict(), ensure_ascii=False)):
                    raise ValueError("DefectEvent 含疑似口令字段, 拒绝入库 (安全硬规则禁止项2)")
            hit = False
            for ev in events:
                if ev["title"] == event.title and ev.get("scope") == event.scope:
                    age_days = 99.0
                    try:
                        created = datetime.strptime(ev["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                        age_days = (now - created).total_seconds() / 86400.0
                    except ValueError:
                        pass
                    if age_days <= DEDUP_WINDOW_DAYS:
                        ev["occurrences"] = int(ev.get("occurrences", 1)) + 1
                        stats["deduped"] += 1
                        hit = True
                    break
            if not hit:
                events.append({**event.to_dict(), "occurrences": 1})
                stats["inserted"] += 1
        if stats["inserted"] or stats["deduped"]:
            self._rewrite(events)
        return stats

    def _rewrite(self, events: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        blob = "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"
        tmp = self.path.with_suffix(".tmp")
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        try:
            tmp.write_text(blob, encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            # WinFsp/rclone 卷上 rename/unlink 语义残缺(实测 FileExistsError/Errno17):
            # 兜底为直接覆写目标文件, 保证存储可用性优先
            self.path.write_text(blob, encoding="utf-8")

    def query(self, *, layer: str | None = None, status: str | None = None,
              min_score: float = 0.0) -> list[dict]:
        out = []
        for ev in self.load():
            if layer and ev.get("layer") != layer:
                continue
            if status and ev.get("status") != status:
                continue
            if float(ev.get("severity", {}).get("score", 0.0)) < min_score:
                continue
            out.append(ev)
        return sorted(out, key=lambda e: float(e.get("severity", {}).get("score", 0.0)), reverse=True)


# ---------------------------------------------------------------------------
# sentinel_config.json _env_patches -> DefectEvent 导入
# 五组条目的子评分依据各条目原文事实; 证据形态均为直接观测(无统计 CI), 如实标注。
# ---------------------------------------------------------------------------

def _e(metric: str, fact: str) -> dict:
    return {"metric": metric, "fact": fact, "ci95": None}


def build_events_from_env_patches(patches: dict) -> list[DefectEvent]:
    events: list[DefectEvent] = []
    p4090 = patches.get("4090D") or []
    if isinstance(p4090, list) and p4090:
        events.append(DefectEvent(
            defect_id="D-ENV-4090D-KERNELWARMUP",
            layer="structure",
            detector="env_patch_importer",
            title="vllm 0.31.0 kernel_warmup.py 无守卫 import 导致 AttributeError",
            evidence=[_e("startup_crash", "triton 3.7.1 re.search 返回 None, minimax_m3_msa_warmup import 即崩; "
                                          "已打 try/except 降级 no-op 补丁(备份 kernel_warmup.py.bak)"),
                      _e("patch_fragility", "pip 升级 vllm 会覆盖 site-packages 直接编辑的补丁, 需重打")],
            scope={"hardware": "4090D", "sw": "vllm 0.31.0 / triton 3.7.1"},
            severity=DefectEvent.compute_severity(impact=0.8, prevalence=0.9, confidence=0.95, fixability=0.8, risk=0.2),
            hypothesized_causes=["kernel_warmup 对新版 triton 正则返回 None 未判空"],
            replay={"reproduce_cmd": "grep -n 'minimax_m3_msa_warmup' <gpu机>/site-packages/vllm/kernel_warmup.py",
                    "artifacts": ["D:/ubts/sentinel_config.json#_env_patches.4090D[0]"]},
            status="open",
            evidence_basis="direct_observation_no_ci",
        ))
    if isinstance(p4090, list) and len(p4090) > 1:
        events.append(DefectEvent(
            defect_id="D-ENV-4090D-FLASHINFER",
            layer="structure",
            detector="env_patch_importer",
            title="nvcc 过旧致 flashinfer sampler JIT 必挂, 需注入 VLLM_USE_FLASHINFER_SAMPLER=0 回退原生 sampler",
            evidence=[_e("startup_crash", "nvcc 不认 --compress-mode=size, flashinfer 0.7.0.post1 ninja JIT 编译必挂 "
                                          "(nvcc fatal: Unknown option)"),
                      _e("mitigation", "env 前缀已内嵌 vllm_start_cmd, 回落 vLLM 原生 top-k/top-p sampler"),
                      _e("latent_gain", "升级 GPU 机 nvcc 后可恢复 flashinfer sampler(假设池 H-04)")],
            scope={"hardware": "4090D(同类镜像未实测)", "sw": "flashinfer 0.7.0.post1 / nvcc(旧)"},
            severity=DefectEvent.compute_severity(impact=0.6, prevalence=0.8, confidence=0.9, fixability=0.5, risk=0.3),
            hypothesized_causes=["AutoDL 镜像 nvcc 版本落后于 flashinfer 要求"],
            replay={"reproduce_cmd": "/usr/local/cuda/bin/nvcc --version; python -c \"import flashinfer\"",
                    "artifacts": ["D:/ubts/sentinel_config.json#_env_patches.4090D[1]"]},
            status="open",
            evidence_basis="direct_observation_no_ci",
        ))
    bj = patches.get("BJ6000") or []
    if isinstance(bj, list) and bj:
        events.append(DefectEvent(
            defect_id="D-ENV-BJ6000-ED25519-FALSEOK",
            layer="behavior",
            detector="env_patch_importer",
            title="BJ6000 缺 omni_ed25519 致 fallback 假成功, 600s 才暴露",
            evidence=[_e("failure_latency", "vllm_start_cmd 为 nohup...& echo VLLM-SPAWNED 形态, 模型路径不存在也正常返回; "
                                            "vllm_ok=True 只代表 SSH 派发成功"),
                      _e("exposure_delay", "隧道拉不起来要等 600s 端口轮询才暴露(wake_chain 出口④)"),
                      _e("mitigation", "兜底=giveup_stall() power_off + 120min 熔断冷却; 前置断言方案见假设池 H-07")],
            scope={"hardware": "BJ6000 (tier=40, 当前无库存不可开机)", "sw": "gpu_sentinel wake_chain"},
            severity=DefectEvent.compute_severity(impact=0.7, prevalence=0.6, confidence=0.9, fixability=0.9, risk=0.2),
            hypothesized_causes=["SSH 派发与进程就态之间缺少前置断言"],
            replay={"reproduce_cmd": "模拟缺密钥路径的 vllm_start_cmd 派发并计时端口轮询暴露时延",
                    "artifacts": ["D:/ubts/sentinel_config.json#_env_patches.BJ6000[2]"]},
            status="open",
            evidence_basis="direct_observation_no_ci",
        ))
        events.append(DefectEvent(
            defect_id="D-ENV-BJ6000-UNKNOWNSTATE",
            layer="structure",
            detector="env_patch_importer",
            title="BJ6000 关机态四项关键状态未知(模型/密钥/autossh/vllm), 只读 API 已到极限",
            evidence=[_e("observability_gap", "data_disk_used 恒 0, /root/autodl-tmp 用量不报; root_fs_used 不能当模型判据"),
                      _e("unknowns", "①模型是否已下载 ②omni_ed25519 是否存在且已进 ECS authorized_keys "
                                     "③autossh 是否已装 ④vllm 是否已装/版本")],
            scope={"hardware": "BJ6000"},
            severity=DefectEvent.compute_severity(impact=0.5, prevalence=0.4, confidence=1.0, fixability=0.4, risk=0.4),
            hypothesized_causes=["AutoDL 关机态 API 不暴露磁盘/软件清单"],
            replay={"reproduce_cmd": "开机后跑 r8p2_healthcheck.py A~I 九段(需明示开机授权)",
                    "artifacts": ["zhuxiang-jiu/deploy/tmp/r8p2_healthcheck.py"]},
            status="open",
            evidence_basis="direct_observation_no_ci",
        ))
    if "role_vs_tier" in patches:
        events.append(DefectEvent(
            defect_id="D-ENV-SEMANTIC-ROLE-TIER",
            layer="governance",
            detector="env_patch_importer",
            title="role/tier 解耦语义(tier-05 起): role 管电源策略, tier 管流量优先级",
            evidence=[_e("semantics", "route_candidates() 按 tier 升序; baseline 可成 reconcile_endpoint 目标; "
                                      "未声明 tier 告警并落 default_tier=900, 不静默猜测")],
            scope={"sw": "gpu_sentinel.py tier-05+"},
            severity=DefectEvent.compute_severity(impact=0.3, prevalence=0.3, confidence=1.0, fixability=1.0, risk=0.0),
            hypothesized_causes=[],
            replay={"reproduce_cmd": "python -c \"import json;print(json.load(open('D:/ubts/sentinel_config.json'))['_env_patches']['role_vs_tier'])\"",
                    "artifacts": []},
            status="archived",     # 语义知识, 非待处置缺陷
            evidence_basis="direct_observation_no_ci",
        ))
    if "role_baseline" in patches:
        events.append(DefectEvent(
            defect_id="D-ENV-SEMANTIC-BASELINE",
            layer="governance",
            detector="env_patch_importer",
            title="role=baseline 语义: 只探测记账不进电源决策, pin=true 为第二道闸门",
            evidence=[_e("semantics", "baseline 实例被 tick() 探测+记账, 不进 handle_primary/failover/backup_idle 决策")],
            scope={"sw": "gpu_sentinel.py"},
            severity=DefectEvent.compute_severity(impact=0.3, prevalence=0.3, confidence=1.0, fixability=1.0, risk=0.0),
            hypothesized_causes=[],
            replay={"reproduce_cmd": "python -c \"import json;print(json.load(open('D:/ubts/sentinel_config.json'))['_env_patches']['role_baseline'])\"",
                    "artifacts": []},
            status="archived",
            evidence_basis="direct_observation_no_ci",
        ))
    return events


def import_env_patches(config_path: Path, store: DefectEventStore) -> dict:
    """从 sentinel_config.json 读 _env_patches 并入库(单次读写)。返回 {inserted, deduped} 计数。"""
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    patches = cfg.get("_env_patches") or {}
    return store.batch_upsert(build_events_from_env_patches(patches))
