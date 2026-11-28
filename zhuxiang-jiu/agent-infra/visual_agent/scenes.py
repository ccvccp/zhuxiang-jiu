"""场景适配器(P1)——场景专属安全策略 + 决策后处理(原方案 SceneAdapter 本站版)

场景与策略(对照原方案 security-policies.yaml 思想, 按本站风险定级):
    web-dev         开发诊断图: 可留原图(本地), 30 天, 不强制脱敏
    after-sales     凭证/客诉图: 原图不留档(只存哈希), 7 天, 命中 PII 必须脱敏副本
    product-search  商品图: 无 PII 预期, 30 天(P2 指纹库建设中)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from visual_agent import security as security_mod
from visual_agent.contracts import VALID_SCENES, VisualAnalysisDecision


@dataclass(frozen=True)
class SecurityPolicy:
    image_retention_days: int
    allow_original_storage: bool
    auto_sanitize: bool
    scene_note: str = ""


class _BaseAdapter:
    name: str = ""
    policy: SecurityPolicy = SecurityPolicy(0, False, False)

    def suggestions(self, decision: VisualAnalysisDecision) -> list[str]:
        raise NotImplementedError


class WebDevAdapter(_BaseAdapter):
    name = "web-dev"
    policy = SecurityPolicy(30, True, False, "开发诊断图, 本地留存")

    def suggestions(self, decision: VisualAnalysisDecision) -> list[str]:
        out = ["处置对照: docs/进化检查清单.md A-F 组逐项核对",
               "SPA bundle 热修遵循规范 B1(v= 升位)与 D1(选择器通配)"]
        ents = {h["entity"] for h in decision.evidence.get("knowledge_hits", [])}
        if ents & {"product_inventory", "zx45_missing_stock_key"}:
            out.append("库存类命中: 按 docs/库存巡检计划.md DRIFT SOP 处置"
                       "(全量盘点 -> 双端同写 -> seed 补键)")
        return out


class AfterSalesAdapter(_BaseAdapter):
    name = "after-sales"
    policy = SecurityPolicy(7, False, True, "凭证图不留原图, 命中 PII 必须脱敏副本")

    def suggestions(self, decision: VisualAnalysisDecision) -> list[str]:
        out = ["凭证四要素核对: 收款主体(泰安市元禾生物科技有限公司)/金额/订单号(ZX前缀)/时间",
               "审查对照: D:/注册用文件/备案信息/支付截图操作指导.docx"]
        if decision.evidence.get("pii_hits"):
            out.append("含 PII: 对外提交前必须使用 *_sanitized.png 脱敏副本")
        return out


class ProductSearchAdapter(_BaseAdapter):
    name = "product-search"
    policy = SecurityPolicy(30, True, False, "商品图, 指纹库已建成(P2)")

    def suggestions(self, decision: VisualAnalysisDecision) -> list[str]:
        ph = decision.evidence.get("phash") or ""
        out = [f"商品图指纹 phash={ph}, 匹配明细见 evidence.product_match"]
        pm = decision.evidence.get("product_match") or {}
        if pm:
            base = (f"以图搜酒: 命中 {pm.get('family')} / {pm.get('file')} "
                    f"(汉明距离 {pm.get('distance')}, "
                    f"颜色距离 {pm.get('color_distance')})")
            if pm.get("exact"):
                base += " [sha256 精确命中]"
            out.append(base)
            if pm.get("ambiguous"):
                out.append(f"模板孪生 {len(pm.get('twins', []))} 张不可分: "
                           f"{', '.join(pm.get('twins', []))} —— 全局指纹极限, "
                           "需结合图上文字(年份/度数)人工区分")
        else:
            out.append("以图搜酒: 未命中指纹库(非商品图或库待重建 build-db)")
        return out


_ADAPTERS = {a.name: a for a in (WebDevAdapter(), AfterSalesAdapter(),
                                 ProductSearchAdapter())}


def _dedupe(items: list[str]) -> list[str]:
    """保序去重(基础建议与场景建议可能重述同一 SOP)"""
    seen: set[str] = set()
    out = []
    for s in items:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def create(scene: str) -> _BaseAdapter:
    if scene not in _ADAPTERS:  # qc 等无适配器场景不可走 apply_scene
        raise ValueError(f"scene 无适配器: {scene!r} (支持 {tuple(_ADAPTERS)})")
    return _ADAPTERS[scene]


def apply_scene(decision: VisualAnalysisDecision, image_path: str | None = None,
                ocr_script: str | None = None) -> VisualAnalysisDecision:
    """场景后处理: 策略入证据 + 场景建议 + 按场景触发脱敏/以图搜酒(返回新对象)"""
    from visual_agent import fingerprint as fingerprint_mod

    adapter = create(decision.scene)
    ev = dict(decision.evidence)
    ev["scene_policy"] = asdict(adapter.policy)
    action = dict(decision.action)

    if decision.scene == "product-search" and image_path:
        # 以图搜酒(P2): 先算命中写入证据, 适配器建议才能引用(库缺失 fail-soft)
        try:
            hit = fingerprint_mod.match_default(image_path)
        except Exception:
            hit = None
        ev["product_match"] = hit or None
        probe = VisualAnalysisDecision(
            id=decision.id, scene=decision.scene, type=decision.type,
            priority=decision.priority, evidence=ev,
            action={"level": decision.action.get("level", "SUGGEST")},
            confidence=decision.confidence,
            requires_human_review=decision.requires_human_review,
            created_at=decision.created_at)
        decision = probe  # 供 adapter.suggestions 读取最新证据

    sugs = list(action.get("suggestions", [])) + adapter.suggestions(decision)

    if (adapter.policy.auto_sanitize and ev.get("pii_hits") and image_path):
        res = security_mod.sanitize_image(image_path, ocr_script=ocr_script)
        if res.get("sanitized"):
            action["sanitized_path"] = res["sanitized_path"]
            ev["sanitized_sha256"] = res.get("sanitized_sha256", "")
            ev["pii_regions"] = res.get("regions", [])
        else:
            action["sanitize_note"] = f"脱敏未生成({res.get('reason')})"

    action["suggestions"] = _dedupe(sugs)[:8]
    new = VisualAnalysisDecision(
        id=decision.id, scene=decision.scene, type=decision.type,
        priority=decision.priority, evidence=ev, action=action,
        confidence=decision.confidence,
        requires_human_review=decision.requires_human_review,
        created_at=decision.created_at,
    )
    new.validate()
    return new
