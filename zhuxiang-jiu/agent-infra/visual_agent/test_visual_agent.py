"""visual_agent 测试: 契约校验 / 分级阈值 / 认知关联 / 感知指纹 / 管线端到端

运行: python -m pytest agent-infra/visual_agent/test_visual_agent.py -q
(或 cd agent-infra && python -m pytest visual_agent/ -q)
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # agent-infra/

from knowledge_query import EvolutionKnowledgeBase, Triple  # noqa: E402
from visual_agent import perception as perception_mod  # noqa: E402
from visual_agent.cognition import CognitionEngine  # noqa: E402
from visual_agent.contracts import (  # noqa: E402
    HUMAN_REVIEW_THRESHOLD,
    VisualAnalysisDecision,
    new_decision_id,
)
from visual_agent.decision import (  # noqa: E402
    build_decision,
    classify_action,
    compute_confidence,
    priority_of,
)
from visual_agent.pipeline import analyze  # noqa: E402


# ---------------- fixtures ----------------

def _triple(s: str, p: str, o: str, ts: str = "2026-10-19T12:00:00+08:00") -> Triple:
    return Triple(subject=s, predicate=p, object=o, confidence=1.0,
                  timestamp=datetime.fromisoformat(ts))


def _mini_kb() -> EvolutionKnowledgeBase:
    return EvolutionKnowledgeBase([
        _triple("mock_product_notfound", "fixApplied", "bundle_fallback_product"),
        _triple("zx45_missing_stock_key", "fixApplied", "dual_redis_key_addition"),
        _triple("product_inventory", "introducedRule", "stock_zero_hard_gate"),
        _triple("checkout_flow", "hasDefect", "totalqty_undefined"),
    ])


def _perc(ocr_text: str = "", ok: bool = True) -> dict:
    return {"image_path": "x.png", "image_sha256": "a" * 64, "phash": "0" * 16,
            "ocr_text": ocr_text, "ocr_ok": ok, "ocr_error": ""}


def _valid_kwargs(**over) -> dict:
    base = dict(
        id=new_decision_id(), scene="web-dev", type="CODE_FIX", priority="P1",
        evidence={"image_sha256": "a" * 64}, action={"level": "SUGGEST"},
        confidence=0.8, requires_human_review=False,
        created_at=datetime.now().isoformat(timespec="seconds"),
    )
    base.update(over)
    return base


# ---------------- 契约 ----------------

class TestContract:
    def test_valid_passes(self):
        VisualAnalysisDecision(**_valid_kwargs()).validate()

    @pytest.mark.parametrize("field,bad", [
        ("id", "bad-id"), ("scene", "unknown"), ("type", "DESCRIBE"),
        ("priority", "P9"), ("confidence", 1.5),
    ])
    def test_invalid_rejected(self, field, bad):
        with pytest.raises(ValueError):
            VisualAnalysisDecision(**_valid_kwargs(**{field: bad})).validate()

    def test_action_level_validated(self):
        with pytest.raises(ValueError):
            VisualAnalysisDecision(**_valid_kwargs(action={"level": "EXECUTE"})).validate()

    def test_low_confidence_must_require_review(self):
        with pytest.raises(ValueError):
            VisualAnalysisDecision(**_valid_kwargs(
                confidence=0.5, requires_human_review=False)).validate()

    def test_dict_roundtrip(self):
        d = VisualAnalysisDecision(**_valid_kwargs())
        assert VisualAnalysisDecision.from_dict(d.to_dict()) == d


# ---------------- 决策分级 ----------------

class TestDecision:
    def test_auto_requires_low_impact_and_code(self):
        assert classify_action(0.96, "LOW", True) == "AUTO"
        assert classify_action(0.96, "MEDIUM", True) == "SUGGEST"
        assert classify_action(0.96, "LOW", False) == "SUGGEST"

    def test_thresholds(self):
        assert classify_action(0.80) == "SUGGEST"
        assert classify_action(0.79) == "TICKET"
        assert classify_action(0.60) == "TICKET"
        assert classify_action(0.59) == "HUMAN_REVIEW_ONLY"

    def test_priority(self):
        assert priority_of(0.95) == "P0"
        assert priority_of(0.85, pii_hit=True) == "P0"   # PII 提权
        assert priority_of(0.85) == "P1"
        assert priority_of(0.55) == "P2"
        assert priority_of(0.3) == "P3"

    def test_confidence_model(self):
        base = _perc(ocr_text="x", ok=True)
        cog_empty = {"ocr_chars": 5, "error_keywords": [], "pii_hits": [],
                     "knowledge_hits": [], "severe_pii": []}
        assert compute_confidence(base, cog_empty) == 0.40  # 0.30+0.10
        cog_err = {**cog_empty, "error_keywords": [{"name": "nan_error"}]}
        assert compute_confidence(base, cog_err) == 0.65
        cog_full = {**cog_err, "knowledge_hits": [{"e": 1}, {"e": 2}], "pii_hits": [{"t": "phone"}]}
        assert compute_confidence(base, cog_full) == 0.95  # 封顶
        assert compute_confidence(_perc(ok=False), cog_empty) == pytest.approx(0.20)  # OCR 失败惩罚

    def test_severe_pii_escalates_security_alert(self):
        cog = {"ocr_chars": 20, "error_keywords": [], "pii_hits": [{"type": "id_card"}],
               "severe_pii": ["id_card"], "knowledge_hits": [], "kb_ok": True}
        d = build_decision("after-sales", _perc("身份证 370901199001011234"), cog)
        assert d.type == "SECURITY_ALERT"


# ---------------- 认知 ----------------

class TestCognition:
    def test_default_kb_load_no_crash(self):
        """回归红线: 零参数默认路径不崩溃(ECS 联调实锤教训)"""
        eng = CognitionEngine()
        assert isinstance(eng.kb_ok, bool)
        r = eng.analyze("任意文本")
        assert r["kb_ok"] == eng.kb_ok

    def test_error_text_links_kb(self):
        eng = CognitionEngine(_mini_kb())
        r = eng.analyze("支付截图显示 商品不存在: NaN, 订单 ZX1792408341209")
        names = [k["name"] for k in r["error_keywords"]]
        assert "nan_error" in names
        assert r["order_ids"] == ["ZX1792408341209"]
        ents = set(r["entities"])
        assert "mock_product_notfound" in ents and "checkout_flow" in ents
        assert any(h["entity"] == "mock_product_notfound"
                   and h["best_fix"] == "bundle_fallback_product"
                   for h in r["knowledge_hits"])

    def test_stock_zero_links_zx45(self):
        eng = CognitionEngine(_mini_kb())
        r = eng.analyze("45°经典 仅剩 0 瓶")
        assert "zx45_missing_stock_key" in r["entities"]
        assert any(h["best_fix"] == "dual_redis_key_addition"
                   for h in r["knowledge_hits"])

    def test_pii_masked_never_plaintext(self):
        eng = CognitionEngine(_mini_kb())
        r = eng.analyze("联系电话 13812345678 尾号单号 SF1234567890123")
        types = {p["type"] for p in r["pii_hits"]}
        assert {"phone", "tracking_no"} <= types
        blob = repr(r)
        assert "13812345678" not in blob and "SF1234567890123" not in blob
        assert any(p["masked"] == "138****5678" for p in r["pii_hits"])

    def test_order_id_not_misread_as_phone(self):
        """回归(真图实测): 订单号 ZX1792408341209 内嵌数字段不得判为手机号"""
        eng = CognitionEngine(_mini_kb())
        r = eng.analyze("订单 ZX1792408341209 电话 13812345678")
        phone = [p for p in r["pii_hits"] if p["type"] == "phone"]
        assert len(phone) == 1 and phone[0]["count"] == 1
        assert phone[0]["masked"] == "138****5678"

    def test_money_and_merchant(self):
        eng = CognitionEngine(_mini_kb())
        r = eng.analyze("实付 ¥299.00 收款方 泰安市元禾生物科技有限公司")
        assert r["money"] and r["merchant_found"] is True

    def test_spaced_cjk_ocr_artifact(self):
        """回归: WinRT OCR 中文带字间空格('支 付 方 式'), 必须仍可命中"""
        eng = CognitionEngine(_mini_kb())
        r = eng.analyze("支 付 方 式 顺丰快递 次 日 达 订 单 备 注")
        assert "checkout_flow" in r["entities"]
        r2 = eng.analyze("商 品 不 存 在 : NaN")
        assert any(k["name"] == "nan_error" for k in r2["error_keywords"])
        assert "mock_product_notfound" in r2["entities"]


# ---------------- 感知 ----------------

class TestPerception:
    def test_sha256_and_failsoft(self, tmp_path):
        f = tmp_path / "a.png"
        f.write_bytes(b"hello")
        p = perception_mod.perceive(str(f), run_ocr=False)
        assert p["image_sha256"] and not p["ocr_ok"] and p["ocr_error"] == "ocr_skipped"
        p2 = perception_mod.perceive(str(tmp_path / "nope.png"))
        assert p2["ocr_error"] == "file_not_found"

    def test_ocr_failsoft_missing_script(self, tmp_path):
        f = tmp_path / "a.png"
        f.write_bytes(b"x")
        assert perception_mod.ocr_image(str(f), ocr_script=str(tmp_path / "no.ps1")) == ""

    @pytest.mark.skipif(perception_mod.Image is None, reason="PIL 不可用")
    def test_dhash_similarity(self, tmp_path):
        # 纯色图 dHash 无梯度(全零指纹), 必须用渐变图验证相似度语义
        def _grad_png(path, invert: bool) -> None:
            im = perception_mod.Image.new("RGB", (64, 64))
            px = im.load()
            for y in range(64):
                for x in range(64):
                    v = 255 - x * 4 if invert else x * 4
                    px[x, y] = (v, 30, 30)
            im.save(path)

        p1, p2, p3 = (tmp_path / n for n in ("1.png", "2.png", "3.png"))
        _grad_png(p1, invert=False)
        _grad_png(p2, invert=False)   # 同图副本
        _grad_png(p3, invert=True)    # 反向梯度 -> 指纹近似全翻
        h1, h2, h3 = (perception_mod.dhash(p) for p in (p1, p2, p3))
        near = perception_mod.hamming_distance(h1, h2)
        far = perception_mod.hamming_distance(h1, h3)
        assert near == 0
        assert far > 32  # 64bit 中过半翻转才算"截异"
        assert perception_mod.hamming_distance(h1, "") is None


# ---------------- 管线端到端 ----------------

class TestPipeline:
    def test_scene_validated(self, tmp_path):
        with pytest.raises(ValueError):
            analyze(str(tmp_path / "x.png"), scene="ops")

    def test_end_to_end_mock_ocr(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            perception_mod, "ocr_image",
            lambda *a, **k: "商品不存在: NaN  仅剩 0 瓶  联系电话 13812345678")
        f = tmp_path / "shot.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        d = analyze(str(f), scene="web-dev", kb=_mini_kb())
        d.validate()
        assert d.type == "CODE_FIX"
        assert d.confidence >= 0.80 and d.priority in ("P0", "P1")
        assert not d.requires_human_review
        ents = {h["entity"] for h in d.evidence["knowledge_hits"]}
        assert "mock_product_notfound" in ents

    def test_low_signal_requires_review(self, tmp_path):
        f = tmp_path / "blank.png"
        f.write_bytes(b"\x89PNG fake")
        d = analyze(str(f), scene="web-dev", kb=_mini_kb(), run_ocr=False)
        d.validate()
        assert d.confidence < HUMAN_REVIEW_THRESHOLD
        assert d.requires_human_review is True
        assert d.action["level"] == "HUMAN_REVIEW_ONLY"

    def test_after_sales_scene_type(self, tmp_path, monkeypatch):
        from visual_agent.scenes import apply_scene
        monkeypatch.setattr(
            perception_mod, "ocr_image",
            lambda *a, **k: "实付 ¥299.00 收款方 泰安市元禾生物科技有限公司 订单 ZX1792408341209")
        f = tmp_path / "pay.png"
        f.write_bytes(b"\x89PNG fake")
        d = analyze(str(f), scene="after-sales", kb=_mini_kb())
        assert d.type == "COMPLIANCE_REVIEW"
        assert d.evidence["merchant_found"] is True
        d2 = apply_scene(d)  # 场景 SOP 引用自 P1 起由适配器提供
        assert any("支付截图操作指导" in s for s in d2.action["suggestions"])


# ---------------- 真实知识库(存在则跑) ----------------

REAL_KB = os.path.join(os.path.dirname(HERE), "evolution_log.json")


class TestWithRealKB:
    @pytest.mark.skipif(not os.path.isfile(REAL_KB), reason="evolution_log.json 不存在")
    def test_real_kb_links(self, tmp_path, monkeypatch):
        monkeypatch.setattr(perception_mod, "ocr_image",
                            lambda *a, **k: "商品不存在: NaN")
        f = tmp_path / "e.png"
        f.write_bytes(b"\x89PNG fake")
        d = analyze(str(f), scene="web-dev")
        assert d.evidence["kb_ok"]
        assert any(h["entity"] == "mock_product_notfound"
                   and h["best_fix"] == "bundle_fallback_product"
                   for h in d.evidence["knowledge_hits"])


# ---------------- P1: 安全(PII 区域定位 + 马赛克) ----------------

from visual_agent import security as security_mod  # noqa: E402


def _w(text, x, y, w=60, h=20):
    return {"text": text, "x": float(x), "y": float(y),
            "w": float(w), "h": float(h)}


class TestSecurity:
    def test_words_to_pii_regions_single_word(self):
        words = [_w("联系电话", 0, 0), _w("13812345678", 80, 0),
                 _w("金额", 0, 40), _w("299.00", 80, 40)]
        regions = security_mod.words_to_pii_regions(words)
        assert len(regions) == 1
        assert regions[0]["type"] == "phone"
        assert regions[0]["masked"] == "138****5678"
        assert regions[0]["box"][0] == 80  # 定位到号码词而非标签词

    def test_words_split_phone_joined(self):
        """OCR 把号码切成多词("138" "1234" "5678")时相邻拼接命中"""
        words = [_w("138", 0, 0, 30), _w("1234", 34, 0, 40),
                 _w("5678", 78, 0, 40)]
        regions = security_mod.words_to_pii_regions(words)
        assert len(regions) == 1 and regions[0]["type"] == "phone"
        assert regions[0]["box"][2] >= 110  # 覆盖三词联合宽度

    def test_no_pii_no_regions(self):
        assert security_mod.words_to_pii_regions(
            [_w("竹香酒", 0, 0), _w("经典款", 80, 0)]) == []

    def test_sanitize_image_mosaics_region(self, tmp_path, monkeypatch):
        """脱敏副本: 命中区域纹理被马赛克破坏, 其余区域不变"""
        monkeypatch.setattr(
            security_mod.perception_mod, "ocr_words",
            lambda *a, **k: [_w("13812345678", 40, 30, 120, 24)])
        im = perception_mod.Image.new("RGB", (300, 100), (255, 255, 255))
        px = im.load()
        for yy in range(30, 54):        # 号码区域画 3px 棋盘格(有纹理才可见马赛克)
            for xx in range(40, 160):
                px[xx, yy] = ((0, 0, 0) if (xx // 3 + yy // 3) % 2 == 0
                              else (255, 255, 255))
        for xx in range(0, 20):         # 左上角固定标记
            for yy in range(0, 20):
                px[xx, yy] = (255, 0, 0)
        src = tmp_path / "shot.png"
        im.save(src)
        res = security_mod.sanitize_image(str(src))
        assert res["sanitized"] is True
        dst = res["sanitized_path"]
        assert os.path.isfile(dst) and res["sanitized_sha256"]
        with perception_mod.Image.open(src) as base:
            bpx = base.load()
            with perception_mod.Image.open(dst) as out:
                opx = out.load()
                changed = sum(1 for yy in range(30, 54) for xx in range(40, 160)
                              if opx[xx, yy] != bpx[xx, yy])
                total = 24 * 120
                assert changed / total > 0.2            # 区域内纹理被块化改写
                assert opx[10, 10] == (255, 0, 0)       # 区域外原样

    def test_sanitize_failsoft(self, tmp_path, monkeypatch):
        monkeypatch.setattr(security_mod.perception_mod, "ocr_words",
                            lambda *a, **k: [])
        f = tmp_path / "x.png"
        f.write_bytes(b"fake")
        res = security_mod.sanitize_image(str(f))
        assert res["sanitized"] is False and res["reason"] == "ocr_empty"
        assert security_mod.sanitize_image(
            str(tmp_path / "nope.png"))["reason"] == "file_not_found"


# ---------------- P1: 场景适配器 ----------------

from visual_agent.scenes import apply_scene, create  # noqa: E402


class TestScenes:
    def test_factory_and_policies(self):
        assert create("web-dev").policy.allow_original_storage is True
        af = create("after-sales")
        assert af.policy.auto_sanitize is True
        assert af.policy.allow_original_storage is False
        assert create("product-search").policy.image_retention_days == 30
        with pytest.raises(ValueError):
            create("ops")

    def test_apply_scene_appends_sop(self, tmp_path, monkeypatch):
        monkeypatch.setattr(perception_mod, "ocr_image",
                            lambda *a, **k: "商品不存在: NaN 仅剩 0 瓶")
        f = tmp_path / "e.png"
        f.write_bytes(b"\x89PNG fake")
        d = analyze(str(f), scene="web-dev", kb=_mini_kb())
        d2 = apply_scene(d)
        d2.validate()
        sugs = " ".join(d2.action["suggestions"])
        assert "进化检查清单" in sugs and "库存巡检计划" in sugs  # 库存类实体触发 DRIFT SOP
        assert d2.evidence["scene_policy"]["image_retention_days"] == 30
        assert d2.id == d.id and d2.confidence == d.confidence   # 后处理不改判定

    def test_after_sales_auto_sanitize(self, tmp_path, monkeypatch):
        fake = {"sanitized": True, "sanitized_path": "Z:/san.png",
                "sanitized_sha256": "b" * 64,
                "regions": [{"type": "phone", "masked": "138****5678",
                             "box": [1, 2, 3, 4]}]}
        monkeypatch.setattr(security_mod, "sanitize_image",
                            lambda *a, **k: dict(fake))
        d = build_decision("after-sales", _perc("电话 13812345678"),
                           CognitionEngine(_mini_kb()).analyze("电话 13812345678"))
        d2 = apply_scene(d, image_path="x.png")
        assert d2.action["sanitized_path"] == "Z:/san.png"
        assert d2.evidence["sanitized_sha256"] == "b" * 64
        assert d2.evidence["pii_regions"][0]["masked"] == "138****5678"
        assert any("脱敏副本" in s for s in d2.action["suggestions"])

    def test_after_sales_no_pii_no_sanitize_call(self, monkeypatch):
        called = []
        monkeypatch.setattr(security_mod, "sanitize_image",
                            lambda *a, **k: called.append(1) or {"sanitized": False})
        d = build_decision("after-sales", _perc("实付 ¥299.00"),
                           CognitionEngine(_mini_kb()).analyze("实付 ¥299.00"))
        d2 = apply_scene(d, image_path="x.png")
        assert called == []  # 无 PII 不触发脱敏
        assert "sanitized_path" not in d2.action


# ---------------- P1: 审计 ----------------

from visual_agent import audit as audit_mod  # noqa: E402


class TestAudit:
    def test_record_writes_json(self, tmp_path):
        d = build_decision("web-dev", _perc("商品不存在"),
                           CognitionEngine(_mini_kb()).analyze("商品不存在"))
        path = audit_mod.record(d, audit_dir=str(tmp_path))
        assert os.path.isfile(path) and d.id in path
        import json as _json
        with open(path, encoding="utf-8") as fp:
            raw = _json.load(fp)
        assert raw["rule_version"] == audit_mod.RULE_VERSION
        assert raw["kb_candidate"] is audit_mod.kb_candidate(d)
        # 落盘件可逆向还原且契约合法(审计闭环)
        VisualAnalysisDecision.from_dict(
            {k: v for k, v in raw.items()
             if k in ("id", "scene", "type", "priority", "evidence",
                      "action", "confidence", "requires_human_review",
                      "created_at")}).validate()

    def test_kb_candidate_rules(self):
        hi = build_decision("web-dev", _perc("商品不存在 NaN 仅剩 0 电话13812345678"),
                            CognitionEngine(_mini_kb()).analyze(
                                "商品不存在 NaN 仅剩 0 电话13812345678"))
        assert audit_mod.kb_candidate(hi) is True  # conf>=0.9
        lo = VisualAnalysisDecision(**_valid_kwargs(confidence=0.5,
                                                    requires_human_review=True,
                                                    priority="P3"))
        assert audit_mod.kb_candidate(lo) is False


# ---------------- P2: 以图搜酒指纹库 ----------------

from visual_agent import fingerprint as fingerprint_mod  # noqa: E402


def _photo(path, seed: int, invert: bool = False,
           size: tuple[int, int] = (120, 160)):
    """生成结构化"商品图"(渐变+条纹, 保证 dHash 有区分度)"""
    w, h = size
    im = perception_mod.Image.new("RGB", (w, h))
    px = im.load()
    for y in range(h):
        for x in range(w):
            v = (x * 2 + seed * 17 + y) % 256
            if (x // 8 + seed) % 3 == 0:
                v = 255 - v if invert else v
            px[x, y] = (v, 40 + seed, 60)
    im.save(path)


class TestFingerprint:
    def test_family_of(self):
        assert fingerprint_mod.family_of("zx42-classic-front.jpg") == "ZX42"
        assert fingerprint_mod.family_of("zz-age10.png") == "ZZ"
        assert fingerprint_mod.family_of("plain.jpg") == "PLAIN"

    def test_build_db_and_search_self(self, tmp_path):
        lib = tmp_path / "products"
        lib.mkdir()
        _photo(lib / "zx42-classic-front.jpg", seed=1)
        _photo(lib / "zz-age10.jpg", seed=2)
        db = fingerprint_mod.build_db(str(lib), out_path=str(tmp_path / "db.json"))
        assert len(db["entries"]) == 2
        hits = fingerprint_mod.search(db, str(lib / "zz-age10.jpg"), top_k=2)
        assert hits[0]["matched"] and hits[0]["family"] == "ZZ"
        assert hits[0]["distance"] == 0
        # 库文件可回读(fail-soft 契约)
        reloaded = fingerprint_mod.load_db(str(tmp_path / "db.json"))
        assert reloaded and len(reloaded["entries"]) == 2

    def test_search_reencoded_variant_still_matches(self, tmp_path):
        """同图轻微重编码(98%缩放)必须仍命中(汉明距离小)"""
        lib = tmp_path / "products"
        lib.mkdir()
        _photo(lib / "zx52-front.jpg", seed=3)
        # 纪律: 测试绝不写默认库(曾把生产指纹库覆盖成合成图, 真图 qc 全 REJECT)
        db = fingerprint_mod.build_db(str(lib),
                                      out_path=str(tmp_path / "db.json"))
        var = tmp_path / "variant.jpg"
        with perception_mod.Image.open(lib / "zx52-front.jpg") as im:
            im.resize((int(im.width * 0.98), int(im.height * 0.98))).save(var)
        hits = fingerprint_mod.search(db, str(var), top_k=1)
        assert hits[0]["matched"] and hits[0]["family"] == "ZX52"

    def test_search_unrelated_no_match(self, tmp_path):
        lib = tmp_path / "products"
        lib.mkdir()
        _photo(lib / "zx42-front.jpg", seed=1)
        db = fingerprint_mod.build_db(str(lib),
                                      out_path=str(tmp_path / "db.json"))
        other = tmp_path / "other.jpg"
        _photo(other, seed=9, invert=True)
        hits = fingerprint_mod.search(db, str(other), top_k=1)
        assert hits[0]["matched"] is False

    def test_sha256_exact_beats_structure(self, tmp_path):
        """sha 精确层: 同字节文件直接 exact 命中(巡检/部署复用场景)"""
        lib = tmp_path / "products"
        lib.mkdir()
        _photo(lib / "zx42-front.jpg", seed=1)
        _photo(lib / "zz-age10.jpg", seed=2)
        db = fingerprint_mod.build_db(str(lib),
                                      out_path=str(tmp_path / "db.json"))
        import shutil
        copy = tmp_path / "uploaded.jpg"
        shutil.copy(lib / "zz-age10.jpg", copy)
        hits = fingerprint_mod.search(db, str(copy), top_k=1)
        assert hits[0]["exact"] is True and hits[0]["file"] == "zz-age10.jpg"

    def test_template_twins_flagged_ambiguous(self, tmp_path):
        """回归(真图实测): 同模板孪生图指纹全等, 必须报候选组不硬判

        查询用重编码变体(用户上传照片必经重压缩), 绕开 sha 精确层;
        库文件本体查询走精确层直接定 ID, 孪生不构成歧义(双语义都有测试)。
        """
        lib = tmp_path / "products"
        lib.mkdir()
        _photo(lib / "zz-a.jpg", seed=5)   # 模板图 A
        import shutil
        shutil.copy(lib / "zz-a.jpg", lib / "zz-b.jpg")  # 孪生(仅文件名异)
        _photo(lib / "zx-c.jpg", seed=1)   # 异族对照
        db = fingerprint_mod.build_db(str(lib),
                                      out_path=str(tmp_path / "db.json"))
        variant = tmp_path / "uploaded.jpg"
        with perception_mod.Image.open(lib / "zz-a.jpg") as im:
            im.resize((int(im.width * 0.95),
                       int(im.height * 0.95))).save(variant)
        hits = fingerprint_mod.search(db, str(variant), top_k=3)
        assert hits[0]["matched"]
        assert hits[0]["exact"] is False
        assert hits[0]["ambiguous"] is True
        assert "zz-b.jpg" in hits[0]["twins"]

    def test_color_hist_distance(self, tmp_path):
        _photo(tmp_path / "p1.jpg", seed=1)
        _photo(tmp_path / "p2.jpg", seed=1)   # 同图
        _photo(tmp_path / "p3.jpg", seed=2)   # 异图
        h1 = perception_mod.color_hist(tmp_path / "p1.jpg")
        assert perception_mod.color_distance(h1, h1) == 0.0
        h2 = perception_mod.color_hist(tmp_path / "p2.jpg")
        assert perception_mod.color_distance(h1, h2) <= 0.001
        h3 = perception_mod.color_hist(tmp_path / "p3.jpg")
        assert perception_mod.color_distance(h1, h3) > 0.01
        assert perception_mod.color_distance(h1, None) is None

    def test_load_db_failsoft(self, tmp_path):
        assert fingerprint_mod.load_db(str(tmp_path / "nope.json")) is None
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        assert fingerprint_mod.load_db(str(bad)) is None

    def test_diff_trees(self):
        base = {"a.jpg": "h1", "b.jpg": "h2", "c.jpg": "h3"}
        remote = {"a.jpg": "h1", "b.jpg": "CHANGED", "d.jpg": "h4"}
        d = fingerprint_mod.diff_trees(base, remote)
        assert d["missing"] == ["c.jpg"]
        assert d["changed"] == ["b.jpg"]
        assert d["extra"] == ["d.jpg"]
        assert d["drift"] == 2


# ---------------- P2: 商品图内容巡检 ----------------

from visual_agent import imgpatrol  # noqa: E402


class TestImgPatrol:
    def test_parse_sha_lines_mixed_noise(self):
        h1, h2 = "ab" * 32, "cd" * 32  # 精确 64 位十六进制
        text = (f"InvokeId: t-xyz\n"
                f"{h1}  a.jpg\n"
                f"some noise line\n"
                f"{h2.upper()}  b.png\n")
        tree = imgpatrol.parse_sha_lines(text)
        assert set(tree) == {"a.jpg", "b.png"}
        assert tree["b.png"].startswith("cdcd")

    def test_run_patrol_drift_math(self, monkeypatch):
        base = {"a.jpg": "h1", "b.jpg": "h2"}
        monkeypatch.setattr(fingerprint_mod, "local_tree", lambda *a, **k: dict(base))
        monkeypatch.setattr(imgpatrol, "collect_overseas",
                            lambda *a, **k: {"a.jpg": "h1", "b.jpg": "h2"})
        monkeypatch.setattr(imgpatrol, "collect_ecs",
                            lambda *a, **k: {"a.jpg": "XX", "c.jpg": "h3"})
        rep = imgpatrol.run_patrol()
        assert rep["sides"]["海外"]["drift"] == 0
        assert rep["sides"]["ECS"]["missing"] == ["b.jpg"]
        assert rep["sides"]["ECS"]["changed"] == ["a.jpg"]
        assert rep["drift"] == 2
        assert "DRIFT x2" in imgpatrol.format_report(rep)

    def test_collect_overseas_failsoft(self, monkeypatch):
        import subprocess as _sp
        def boom(*a, **k):
            raise _sp.TimeoutExpired(cmd="ssh", timeout=1)
        monkeypatch.setattr(imgpatrol.subprocess, "run", boom)
        assert imgpatrol.collect_overseas() == {}


# ---------------- P2: 场景以图搜酒接线 ----------------

class TestProductSearchScene:
    def test_apply_scene_matches_product(self, tmp_path, monkeypatch):
        lib = tmp_path / "products"
        lib.mkdir()
        _photo(lib / "zx42-front.jpg", seed=1)
        db = fingerprint_mod.build_db(str(lib),
                                      out_path=str(tmp_path / "db.json"))
        monkeypatch.setattr(fingerprint_mod, "DEFAULT_DB",
                            str(tmp_path / "db.json"))
        d = build_decision("product-search", _perc("竹香酒"),
                           CognitionEngine(_mini_kb()).analyze("竹香酒"))
        d2 = apply_scene(d, image_path=str(lib / "zx42-front.jpg"))
        pm = d2.evidence.get("product_match")
        assert pm and pm["family"] == "ZX42" and pm["distance"] == 0
        assert any("以图搜酒: 命中 ZX42" in s
                   for s in d2.action["suggestions"])

    def test_apply_scene_no_db_failsoft(self, monkeypatch):
        monkeypatch.setattr(fingerprint_mod, "DEFAULT_DB",
                            "Z:/no/such/db.json")
        d = build_decision("product-search", _perc("x"),
                           CognitionEngine(_mini_kb()).analyze("x"))
        d2 = apply_scene(d, image_path="whatever.jpg")
        assert d2.evidence.get("product_match") is None
        assert any("未命中" in s for s in d2.action["suggestions"])


# ---------------- 质检鉴定 P0: DefectStandard 规则引擎 ----------------

from visual_agent import qc as qc_mod  # noqa: E402
from visual_agent.contracts import VALID_TYPES  # noqa: E402


def _checker(path, cell=6, size=180):
    """高频棋盘格(高清晰度对照图)"""
    im = perception_mod.Image.new("RGB", (size, size))
    px = im.load()
    for y in range(size):
        for x in range(size):
            v = 235 if (x // cell + y // cell) % 2 == 0 else 20
            px[x, y] = (v, v, v)
    im.save(path)


class TestQC:
    def test_contract_accepts_qc(self):
        assert "QC_REVIEW" in VALID_TYPES
        d = VisualAnalysisDecision(**_valid_kwargs(
            scene="qc", type="QC_REVIEW", priority="P1"))
        d.validate()

    def test_load_standard_real(self):
        std = qc_mod.load_standard("product-image-v1")
        assert std["standard"] == "product-image-v1"
        assert len(std["items"]) == 5
        ids = {i["id"] for i in std["items"]}
        assert ids == set(qc_mod._RULES)

    def test_load_standard_missing_raises(self):
        with pytest.raises(Exception):
            qc_mod.load_standard("no-such-standard")

    def test_sharpness_sharp_vs_blurry(self, tmp_path):
        sharp = tmp_path / "sharp.png"
        _checker(sharp)
        blur = tmp_path / "blur.png"
        from PIL import ImageFilter
        with perception_mod.Image.open(sharp) as im:
            im.filter(ImageFilter.GaussianBlur(6)).save(blur)
        vs = qc_mod.sharpness_variance(str(sharp))
        vb = qc_mod.sharpness_variance(str(blur))
        assert vs and vb and vs > vb * 20
        assert vs > 2000 and vb < 500

    def test_rule_min_size(self, tmp_path):
        small = tmp_path / "s.png"
        perception_mod.Image.new("RGB", (200, 300), (9, 9, 9)).save(small)
        r, _ = qc_mod._rule_min_size(str(small), {"min_width": 400,
                                                  "min_height": 400})
        assert r == "REJECT"
        big = tmp_path / "b.png"
        perception_mod.Image.new("RGB", (600, 800), (9, 9, 9)).save(big)
        assert qc_mod._rule_min_size(str(big), {"min_width": 400,
                                                "min_height": 400})[0] == "PASS"

    def test_rule_golden_match(self, tmp_path):
        lib = tmp_path / "products"
        lib.mkdir()
        _photo(lib / "zx42-front.jpg", seed=1)
        qc_mod.fingerprint_mod.build_db(
            str(lib), out_path=str(tmp_path / "db.json"))
        import shutil
        up = tmp_path / "upload.jpg"
        shutil.copy(lib / "zx42-front.jpg", up)
        other = tmp_path / "other.jpg"
        _photo(other, seed=9, invert=True)
        monkey_db = str(tmp_path / "db.json")
        orig = qc_mod.fingerprint_mod.DEFAULT_DB
        qc_mod.fingerprint_mod.DEFAULT_DB = monkey_db
        try:
            r1, d1 = qc_mod._rule_golden_match(str(up), {})
            assert r1 == "PASS" and "精确" in d1
            r2, d2 = qc_mod._rule_golden_match(str(other),
                                                {"reject_unmatched": True})
            assert r2 == "REJECT" and "未命中" in d2
        finally:
            qc_mod.fingerprint_mod.DEFAULT_DB = orig

    def test_rule_label_readable(self, tmp_path, monkeypatch):
        f = tmp_path / "x.jpg"
        perception_mod.Image.new("RGB", (10, 10)).save(f)
        monkeypatch.setattr(
            qc_mod.perception_mod, "ocr_words",
            lambda *a, **k: [{"text": "竹香酒"}, {"text": "53度"},
                             {"text": "500ml"}])
        r, _ = qc_mod._rule_label_readable(
            str(f), {"any_keyword": ["竹香", "53", "ml"], "min_words": 2})
        assert r == "PASS"
        monkeypatch.setattr(qc_mod.perception_mod, "ocr_words",
                            lambda *a, **k: [{"text": "abc"}])
        r2, _ = qc_mod._rule_label_readable(
            str(f), {"any_keyword": ["竹香"], "min_words": 2})
        assert r2 == "REVIEW"

    def test_rule_no_pii(self, tmp_path, monkeypatch):
        f = tmp_path / "x.jpg"
        perception_mod.Image.new("RGB", (10, 10)).save(f)
        monkeypatch.setattr(
            qc_mod.perception_mod, "ocr_words",
            lambda *a, **k: [{"text": "联系"}, {"text": "13812345678"}])
        r, d = qc_mod._rule_no_pii(str(f), {})
        assert r == "REJECT" and "138****5678" in d and "13812345678" not in d
        monkeypatch.setattr(qc_mod.perception_mod, "ocr_words",
                            lambda *a, **k: [{"text": "竹香酒"}])
        assert qc_mod._rule_no_pii(str(f), {})[0] == "PASS"

    def test_run_qc_end_to_end(self, tmp_path, monkeypatch):
        lib = tmp_path / "products"
        lib.mkdir()
        _checker(lib / "zx42-front.jpg", cell=5, size=520)  # 高频纹理过大阈值
        qc_mod.fingerprint_mod.build_db(
            str(lib), out_path=str(tmp_path / "db.json"))
        monkeypatch.setattr(qc_mod.fingerprint_mod, "DEFAULT_DB",
                            str(tmp_path / "db.json"))
        monkeypatch.setattr(
            qc_mod.perception_mod, "ocr_words",
            lambda *a, **k: [{"text": "竹香酒"}, {"text": "53度"},
                             {"text": "500ml"}])
        import shutil
        up = tmp_path / "upload.jpg"
        shutil.copy(lib / "zx42-front.jpg", up)
        d = qc_mod.run_qc(str(up))
        d.validate()
        assert d.type == "QC_REVIEW" and d.scene == "qc"
        assert d.evidence["overall"] == "PASS"
        assert d.requires_human_review is False and d.priority == "P2"

    def test_run_qc_reject_requires_review(self, tmp_path, monkeypatch):
        monkeypatch.setattr(qc_mod.fingerprint_mod, "DEFAULT_DB",
                            "Z:/none.json")
        monkeypatch.setattr(qc_mod.perception_mod, "ocr_words",
                            lambda *a, **k: [])
        other = tmp_path / "notproduct.jpg"
        _photo(other, seed=7, invert=True)
        d = qc_mod.run_qc(str(other))
        d.validate()
        assert d.evidence["overall"] == "REJECT"
        assert d.requires_human_review is True and d.priority == "P0"
        assert d.action["level"] == "HUMAN_REVIEW_ONLY"  # 红线: 人工终审
        assert any("错图" in s or "黄金" in s
                   for s in d.action["suggestions"])

    def test_run_qc_missing_file(self):
        with pytest.raises(FileNotFoundError):
            qc_mod.run_qc("Z:/no/such/img.jpg")

    def test_unknown_standard_item_fallback(self, tmp_path, monkeypatch):
        std = qc_mod.load_standard("product-image-v1")
        std["items"] = [{"id": "future_rule_x", "severity": "review",
                         "rule": {}}]
        stdfile = tmp_path / "custom.yaml"
        import yaml as _yaml
        stdfile.write_text(_yaml.safe_dump(std, allow_unicode=True),
                           encoding="utf-8")
        monkeypatch.setattr(qc_mod.fingerprint_mod, "DEFAULT_DB", "Z:/x.json")
        monkeypatch.setattr(qc_mod.perception_mod, "ocr_words",
                            lambda *a, **k: [])
        f = tmp_path / "x.jpg"
        perception_mod.Image.new("RGB", (500, 500)).save(f)
        d = qc_mod.run_qc(str(f), standard=str(stdfile))
        item = next(i for i in d.evidence["items"]
                    if i["id"] == "future_rule_x")
        assert item["result"] == "REVIEW" and "未知标准项" in item["detail"]


# ---------------- 质检 P1: 客诉外观鉴定辅助 ----------------

from visual_agent import complaint as complaint_mod  # noqa: E402


def _blob(path, bg=200, blob=30, grid_xy=(2, 2), blob_blocks=(3, 3)):
    """浅底+暗斑图(模拟破损/漏液照片, 暗斑从网格块(grid_xy)起占 blob_blocks)"""
    im = perception_mod.Image.new("RGB", (256, 256), (bg, bg, bg))
    px = im.load()
    bw = 256 // 8
    x0, y0 = grid_xy[0] * bw, grid_xy[1] * bw
    for y in range(y0, min(256, y0 + blob_blocks[1] * bw)):
        for x in range(x0, min(256, x0 + blob_blocks[0] * bw)):
            px[x, y] = (blob, blob, blob)
    im.save(path)


class TestComplaint:
    def test_defect_keywords_hit_and_category(self):
        words = [_w("瓶身", 0, 0), _w("漏液", 60, 0), _w("严重", 130, 0)]
        hits = complaint_mod.defect_keywords(
            words, ["漏液", "破损", "异物"])
        assert len(hits) == 1
        assert hits[0]["word"] == "漏液" and hits[0]["category"] == "漏液"
        # 拼接语义: 框覆盖命中 span("瓶身"+"漏液" 联合区域)
        assert hits[0]["box"][0] == 0 and hits[0]["box"][2] >= 120
        # OCR 字间空格伪影("异 物")compact 兜底
        hits2 = complaint_mod.defect_keywords([_w("异 物", 0, 40)],
                                              ["异物"])
        assert hits2 and hits2[0]["category"] == "酒体异常"

    def test_defect_keywords_split_single_chars(self):
        """回归(真图实测): WinRT 中文切成单字词('瓶/身/破/损/漏/液'),
        相邻词拼接必须命中'破损'并取联合框"""
        words = [_w("瓶", 0, 0, 30), _w("身", 32, 0, 30), _w("破", 64, 0, 30),
                 _w("损", 96, 0, 30), _w("漏", 128, 0, 30), _w("液", 160, 0, 30),
                 _w("订单", 0, 40)]
        hits = complaint_mod.defect_keywords(words, ["破损", "漏液"])
        words_hit = {h["word"] for h in hits}
        assert words_hit == {"破损", "漏液"}
        box = next(h for h in hits if h["word"] == "破损")["box"]
        assert box[0] == 0 and box[2] >= 126  # 联合框覆盖'瓶身破损'

    def test_region_proposal_blob_detected(self, tmp_path):
        img = tmp_path / "blob.png"
        _blob(img)
        regions = complaint_mod.region_proposal(str(img))
        assert regions, "暗斑未被建议关注区域捕获"
        box = regions[0]["box"]
        # 暗斑位于网格(2,2)~(5,5)块 即 64..192 像素, 区域需与其有交集
        assert box[0] < 192 and box[0] + box[2] > 64

    def test_region_proposal_clean_image_quiet(self, tmp_path):
        img = tmp_path / "clean.png"
        perception_mod.Image.new("RGB", (256, 256), (200, 200, 200)).save(img)
        assert complaint_mod.region_proposal(str(img)) == []

    def test_run_complaint_full(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            complaint_mod.perception_mod, "ocr_words",
            lambda *a, **k: [_w("瓶身漏液", 10, 10), _w("订单", 10, 60),
                             _w("ZX1792408341209", 80, 60),
                             _w("13812345678", 10, 90)])
        fake_san = {"sanitized": True, "sanitized_path": "Z:/s.png",
                    "regions": [], "sanitized_sha256": "c" * 64}
        monkeypatch.setattr(complaint_mod.security_mod, "sanitize_image",
                            lambda *a, **k: dict(fake_san))
        img = tmp_path / "c.png"
        perception_mod.Image.new("RGB", (600, 800), (210, 210, 210)).save(img)
        d = complaint_mod.run_complaint(str(img))
        d.validate()
        assert d.type == "QC_REVIEW" and d.scene == "qc"
        assert d.action["level"] == "HUMAN_REVIEW_ONLY"  # 红线: 定性永远人工
        assert d.requires_human_review is True
        ev = d.evidence
        assert ev["defects"] and ev["defects"][0]["category"] == "漏液"
        assert ev["info_words"] == ["订单"]
        assert any(p["type"] == "phone" for p in ev["pii_hits"])
        tf = d.action["ticket_fields"]
        assert tf["现象"] == "漏液" and "换货" in tf["建议处置"] or \
            tf["建议处置"].startswith("建议退款")
        assert tf["对外附件"] == "Z:/s.png"  # PII -> 脱敏副本入工单
        assert any("qc-confirm" in s for s in d.action["suggestions"])

    def test_run_complaint_high_risk_p0(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            complaint_mod.perception_mod, "ocr_words",
            lambda *a, **k: [_w("酒里有异物", 10, 10)])
        img = tmp_path / "c2.png"
        perception_mod.Image.new("RGB", (600, 800), (210, 210, 210)).save(img)
        d = complaint_mod.run_complaint(str(img))
        assert d.priority == "P0"  # 食品安全红线
        assert any("直转人工" in s for s in d.action["suggestions"])

    def test_run_complaint_missing_file(self):
        with pytest.raises(FileNotFoundError):
            complaint_mod.run_complaint("Z:/no/img.jpg")

    def test_confirm_feedback_loop(self, tmp_path):
        d0 = VisualAnalysisDecision(**_valid_kwargs(
            scene="qc", type="QC_REVIEW", priority="P1"))
        path = audit_mod.record(d0, audit_dir=str(tmp_path))
        # 非法结论拒绝
        with pytest.raises(ValueError):
            complaint_mod.confirm(d0.id, "也许", audit_dir=str(tmp_path))
        # 成立 -> 回写 + 知识库候选
        raw = complaint_mod.confirm(d0.id, "成立", note="确认漏液",
                                    audit_dir=str(tmp_path))
        assert raw["human_confirm"]["verdict"] == "成立"
        assert raw["kb_candidate"] is True and "kb_hint" in raw
        # 不成立 -> 不标候选
        d1 = VisualAnalysisDecision(**_valid_kwargs(
            scene="qc", type="QC_REVIEW", priority="P2"))
        audit_mod.record(d1, audit_dir=str(tmp_path))
        raw1 = complaint_mod.confirm(d1.id, "不成立", note="运输外箱污渍",
                                     audit_dir=str(tmp_path))
        assert raw1["human_confirm"]["verdict"] == "不成立"
        assert raw1.get("kb_candidate") is False
        # 审计不存在
        with pytest.raises(FileNotFoundError):
            complaint_mod.confirm("vad-2099010100-0000", "成立",
                                  audit_dir=str(tmp_path))

    def _evidence_decision(self):
        d = VisualAnalysisDecision(**_valid_kwargs(
            scene="qc", type="QC_REVIEW", priority="P1"))
        d.evidence["defects"] = [{"word": "漏液", "category": "漏液",
                                  "box": [100, 50, 200, 40]}]
        d.evidence["regions"] = [{"box": [300, 200, 80, 80],
                                  "blocks": 4}]
        return d

    def test_annotate_draws_boxes_and_footer(self, tmp_path):
        img = tmp_path / "c.png"
        perception_mod.Image.new("RGB", (600, 400),
                                 (240, 240, 240)).save(img)
        res = complaint_mod.annotate(self._evidence_decision(), str(img))
        out = res["evidence_path"]
        assert out and os.path.isfile(out)
        with perception_mod.Image.open(img) as base, \
                perception_mod.Image.open(out) as ev:
            # 框边界出现红色描边(缺陷词框上边缘)
            border = [ev.getpixel((x, 50)) for x in range(100, 300, 10)]
            assert any(r > 170 and g < 100 and b < 100
                       for r, g, b in border)
            # 页脚条与底图不同(可追溯文本区)
            assert ev.getpixel((10, 395)) != base.getpixel((10, 395))
        # 措辞红线: 只允许 疑似/建议关注, 不得定性
        assert all(l.startswith(("疑似", "建议关注")) for l in res["labels"])
        assert len(res["labels"]) == 2

    def test_annotate_prefers_sanitized_base(self, tmp_path):
        san = tmp_path / "san.png"
        perception_mod.Image.new("RGB", (320, 200),
                                 (10, 200, 30)).save(san)
        d = self._evidence_decision()
        d.action["sanitized_path"] = str(san)
        img = tmp_path / "orig.png"
        perception_mod.Image.new("RGB", (600, 400),
                                 (240, 240, 240)).save(img)
        res = complaint_mod.annotate(d, str(img))
        assert res["base"] == str(san)
        with perception_mod.Image.open(res["evidence_path"]) as ev:
            assert ev.size == (320, 200)  # 底图=脱敏副本而非原图

    def test_annotate_failsoft_bad_base(self, tmp_path):
        d = self._evidence_decision()
        res = complaint_mod.annotate(d, str(tmp_path / "nope.png"))
        assert res["evidence_path"] == "" and res["reason"] == "base_open_fail"

    def test_run_complaint_makes_evidence(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            complaint_mod.perception_mod, "ocr_words",
            lambda *a, **k: [_w("瓶身漏液", 10, 10)])
        img = tmp_path / "c.png"
        perception_mod.Image.new("RGB", (600, 800),
                                 (210, 210, 210)).save(img)
        d = complaint_mod.run_complaint(str(img))
        ev_path = d.action["ticket_fields"].get("标注凭证图")
        assert ev_path and ev_path.endswith("_evidence.png")
        assert os.path.isfile(ev_path)
        assert all(l.startswith(("疑似", "建议关注"))
                   for l in d.evidence["evidence_labels"])
        d.validate()  # 增强后契约仍合法


# ---------------- 质检 P2: 防伪溯源核验 ----------------

from datetime import datetime as _dt  # noqa: E402

from schema_guarded_batch_id import zhu_xiang_batch_id  # noqa: E402
from visual_agent import antifake as antifake_mod  # noqa: E402


def _valid_batch(prefix: str = "ZX") -> str:
    r = zhu_xiang_batch_id({"prefix": prefix,
                            "timestamp": _dt(2026, 10, 19, 9, 30, 0)})
    assert r.ok, r.error
    return r.data


class TestAntifake:
    def test_verify_ok_and_traceability(self):
        bid = _valid_batch()
        v = antifake_mod.verify_batch_id(bid)
        assert v["verdict"] == "符合"
        assert v["format_ok"] and v["checksum_ok"]
        assert v["prefix"] == "ZX"
        assert v["produced_at"].startswith("2026-10-19T09:30:00")
        assert len(v["check_code"]) == 3

    def test_verify_tampered_timestamp(self):
        bid = _valid_batch()               # ZX-20261019093000-XXX
        bad = bid.replace("1019", "1119")  # 篡改月日位 -> 校验码必不一致
        assert bad != bid
        v = antifake_mod.verify_batch_id(bad)
        assert v["format_ok"] is True and v["checksum_ok"] is False
        assert v["verdict"] == "不符合"

    def test_verify_bad_format(self):
        v = antifake_mod.verify_batch_id("zx-2026-abc")
        assert v["format_ok"] is False and v["verdict"] == "不符合"

    def test_verify_year_out_of_window(self):
        v = antifake_mod.verify_batch_id("ZX-20190101000000-AAA")
        assert v["format_ok"] is True
        assert v["checksum_ok"] is False and v["verdict"] == "不符合"
        assert "合法窗" in v["reason"]

    def test_extract_split_words(self):
        bid = _valid_batch()
        # OCR 常把批次号切成多词; '-' 被读成汉字'一'(真图实测)也必须归一
        words = [_w("ZX", 0, 0, 40), _w("一", 44, 0, 12),
                 _w(bid.split("-")[1], 60, 0, 200), _w("-", 264, 0, 12),
                 _w(bid.split("-")[2], 280, 0, 60)]
        assert antifake_mod.extract_batch_ids(words) == [bid]

    def test_correct_ocr_misread_one_digit(self):
        """校验码当纠错码: 单字符误读(0->9)可爆破恢复"""
        bid = _valid_batch()          # ZX-20261019093000-VX9
        # 找一个可混淆位制造误读
        ts = bid.split("-")[1]
        pos = ts.index("0")
        misread = bid.replace(ts, ts[:pos] + "9" + ts[pos + 1:], 1)
        assert misread != bid
        fix = antifake_mod.correct_ocr_misread(misread)
        assert fix["corrected"] and fix["batch_id"] == bid

    def test_correct_ocr_misread_two_digits(self):
        bid = _valid_batch()
        ts = bid.split("-")[1]
        p1, p2 = ts.index("0"), ts.rindex("0")
        if p1 == p2:
            pytest.skip("时间戳仅一个 0, 用其他混淆位")
        mid = ts[:p1] + "9" + ts[p1 + 1:p2] + "9" + ts[p2 + 1:]
        misread = bid.replace(ts, mid, 1)
        fix = antifake_mod.correct_ocr_misread(misread)
        assert fix["corrected"] and fix["batch_id"] == bid

    def test_correct_ocr_misread_gives_up_beyond_noise(self):
        """3 位以上篡改不是 OCR 噪声, 不得'纠错'成合法(防伪不可放水)"""
        bid = _valid_batch()
        ts = bid.split("-")[1]
        # 构造 3 位替换
        zeros = [i for i, c in enumerate(ts) if c == "0"]
        if len(zeros) < 3:
            pytest.skip("时间戳 0 不足 3 个")
        for p in zeros[:3]:
            ts = ts[:p] + "9" + ts[p + 1:]
        bid2 = _valid_batch()
        misread = bid2.replace(bid2.split("-")[1], ts, 1)
        assert antifake_mod.correct_ocr_misread(
            misread, max_subs=2)["corrected"] is False

    def test_run_image_ocr_correction(self, tmp_path, monkeypatch):
        """图像通道: OCR 误读 -> 纠错恢复 -> 符合但强制人工复核"""
        bid = _valid_batch()
        ts = bid.split("-")[1]
        pos = ts.index("0")
        misread = bid.replace(ts, ts[:pos] + "9" + ts[pos + 1:], 1)
        parts = misread.split("-")
        monkeypatch.setattr(
            antifake_mod.perception_mod, "ocr_words",
            lambda *a, **k: [_w(parts[0], 0, 40), _w(parts[1], 40, 40, 200),
                             _w(parts[2], 244, 40, 60)])
        img = tmp_path / "ocr_bad.png"
        perception_mod.Image.new("RGB", (400, 300), (240, 240, 240)).save(img)
        d = antifake_mod.run_antifake(image=str(img))
        assert d.evidence["overall"] == "PASS"
        assert d.evidence["verify"]["verdict"] == "符合"
        assert d.evidence["ocr_corrected"]["to"] == bid
        assert d.requires_human_review is True  # 纠错恢复必须人工
        assert any("人工对照实物" in s for s in d.action["suggestions"])
        # 手输通道不纠错: 同样误读直接判不符合
        d2 = antifake_mod.run_antifake(batch_id=misread)
        assert d2.evidence["overall"] == "REJECT"

    def test_calibration_default_off(self):
        cal = antifake_mod.calibration_status()
        assert cal["texture_ready"] is False
        assert "门槛未满足" in cal["reason"]

    def test_run_batch_ok(self):
        bid = _valid_batch()
        d = antifake_mod.run_antifake(batch_id=bid)
        d.validate()
        assert d.type == "QC_REVIEW" and d.priority == "P2"
        assert d.evidence["overall"] == "PASS"
        assert d.requires_human_review is False
        assert d.action["public_statement"] == antifake_mod._PUBLIC_PASS
        assert "假" not in d.action["public_statement"]

    def test_run_batch_tampered_alert(self):
        bad = _valid_batch().replace("1019", "1119")
        d = antifake_mod.run_antifake(batch_id=bad)
        d.validate()
        assert d.type == "SECURITY_ALERT" and d.priority == "P0"
        assert d.requires_human_review is True
        # 法律红线: 对外话术绝无"真/假"定性
        assert d.action["public_statement"] == antifake_mod._PUBLIC_FAIL
        assert "假" not in d.action["public_statement"]
        assert "真" not in d.action["public_statement"]
        assert any("暂缓发货" in s for s in d.action["suggestions"])

    def test_run_image_mocked(self, tmp_path, monkeypatch):
        bid = _valid_batch()
        parts = bid.split("-")
        monkeypatch.setattr(
            antifake_mod.perception_mod, "ocr_words",
            lambda *a, **k: [_w("竹香酒防伪", 0, 0), _w(parts[0], 0, 40),
                             _w(parts[1], 40, 40, 200),
                             _w(parts[2], 244, 40, 60)])
        img = tmp_path / "af.png"
        perception_mod.Image.new("RGB", (400, 300), (240, 240, 240)).save(img)
        d = antifake_mod.run_antifake(image=str(img))
        assert d.evidence["batch_ids"] == [bid]
        assert d.evidence["overall"] == "PASS"
        # 未识别到批次号 -> REVIEW
        monkeypatch.setattr(antifake_mod.perception_mod, "ocr_words",
                            lambda *a, **k: [_w("竹香酒", 0, 0)])
        d2 = antifake_mod.run_antifake(image=str(img))
        assert d2.evidence["overall"] == "REVIEW"
        assert any("重拍" in s for s in d2.action["suggestions"])

    def test_run_requires_input(self):
        with pytest.raises(ValueError):
            antifake_mod.run_antifake()

    def test_run_missing_image(self):
        with pytest.raises(FileNotFoundError):
            antifake_mod.run_antifake(image="Z:/no/img.jpg")


# ---------------- 词典反馈闭环引擎 ----------------

from visual_agent import dict_feedback as df  # noqa: E402


class TestDictFeedback:
    @pytest.fixture()
    def env(self, tmp_path, monkeypatch):
        """隔离环境: 独立反馈池 + 临时审计 + 临时标准 YAML(带校准注释)"""
        monkeypatch.setattr(df, "STORE_PATH", str(tmp_path / "fb.json"))
        audit_dir = tmp_path / "audit"
        audit_dir.mkdir()
        std_dir = tmp_path / "std"
        std_dir.mkdir()
        src = os.path.join(os.path.dirname(qc_mod.STANDARDS_DIR),
                           "qc_standards", "product-image-v1.yaml")
        with open(src, encoding="utf-8") as fp:
            body = fp.read()
        with open(os.path.join(std_dir, "product-image-v1.yaml"), "w",
                  encoding="utf-8") as fp:
            fp.write("# 校准注释必须保留(marker-calib-2026)\n" + body)
        with open(os.path.join(std_dir, "complaint-appearance-v1.yaml"),
                  "w", encoding="utf-8") as fp:
            csrc = os.path.join(os.path.dirname(
                qc_mod.STANDARDS_DIR), "qc_standards",
                "complaint-appearance-v1.yaml")
            fp.write(open(csrc, encoding="utf-8").read())
        return {"audit": str(audit_dir), "std": str(std_dir),
                "qc_yaml": os.path.join(std_dir, "product-image-v1.yaml")}

    def _decisions(self, env, n=2):
        ids = []
        for i in range(n):
            d = VisualAnalysisDecision(**_valid_kwargs(
                scene="qc", type="QC_REVIEW", priority="P1"))
            audit_mod.record(d, audit_dir=env["audit"])
            ids.append(d.id)
        return ids

    def test_submit_validations(self, env):
        ids = self._decisions(env, 1)
        with pytest.raises(ValueError):
            df.submit(ids[0], "随便", word="x")
        with pytest.raises(ValueError):
            df.submit(ids[0], "漏报")                      # 缺 word
        with pytest.raises(ValueError):
            df.submit(ids[0], "漏报", word="跑酒", target="code-dict")
        with pytest.raises(FileNotFoundError):
            df.submit("vad-2099010100-0000", "漏报", word="跑酒",
                      audit_dir=env["audit"])              # 决策不存在
        fb = df.submit(ids[0], "漏报", word="跑酒", note="客诉常用词",
                       target="complaint-defect", audit_dir=env["audit"])
        assert fb["id"].startswith("fb-")

    def test_full_loop_add_word(self, env):
        # 演示词必须与生产词典状态解耦(2026-10-20 '跑酒'已真实合入,
        # 曾致 add 变 no-op; 此处断言防再撞车, 撞了就换新演示词)
        word = "少酒"
        assert "少酒" not in open(
            os.path.join(env["std"], "complaint-appearance-v1.yaml"),
            encoding="utf-8").read()
        ids = self._decisions(env, 2)
        for did in ids:
            df.submit(did, "漏报", word=word, target="complaint-defect",
                      audit_dir=env["audit"])
        rows = df.review()
        hit = next(r for r in rows if r["key"][2] == word)
        assert hit["count"] == 2 and hit["reached"]
        sug = df.suggestions("pending")[0]
        assert sug["action"] == "add_word" and sug["evidence"] == ids
        # 幂等: 重复 review 不重复建建议
        df.review()
        assert len(df.suggestions("pending")) == 1
        out = df.apply(sug["id"], standards_dir=env["std"])
        assert out["status"] == "applied"
        with open(os.path.join(env["std"], "complaint-appearance-v1.yaml"),
                  encoding="utf-8") as fp:
            body = fp.read()
        assert word in body
        import yaml as _y
        std = _y.safe_load(body)            # 合入后仍可解析
        words = next(i["rule"]["defect_words"] for i in std["items"]
                     if i["id"] == "complaint_keywords")
        assert word in words

    def test_below_threshold_no_suggestion(self, env):
        ids = self._decisions(env, 1)
        df.submit(ids[0], "漏报", word="孤词", audit_dir=env["audit"])
        rows = df.review()
        hit = next(r for r in rows if r["key"][2] == "孤词")
        assert hit["reached"] is False and hit["suggestion"] is None

    def test_false_positive_removes_word(self, env):
        ids = self._decisions(env, 2)
        for did in ids:
            df.submit(did, "误报", word="健康", target="qc-label",
                      note="装饰词误命中", audit_dir=env["audit"])
        df.review()
        sug = df.suggestions("pending")[0]
        assert sug["action"] == "remove_word"
        df.apply(sug["id"], standards_dir=env["std"])
        with open(env["qc_yaml"], encoding="utf-8") as fp:
            body = fp.read()
        assert "健康" not in body.split("any_keyword")[1].split("]")[0]
        assert "# 校准注释必须保留(marker-calib-2026)" in body  # 注释保留

    def test_wrong_label_manual_only(self, env):
        ids = self._decisions(env, 2)
        for did in ids:
            df.submit(did, "错标", word="漏液", note="实为破损",
                      target="complaint-defect", audit_dir=env["audit"])
        df.review()
        sug = df.suggestions("pending")[0]
        assert sug["action"] == "manual_review"
        out = df.apply(sug["id"], standards_dir=env["std"])
        assert out["status"] == "rejected"   # 不自动合入, 人工改

    def test_apply_state_guard(self, env):
        ids = self._decisions(env, 2)
        for did in ids:
            df.submit(did, "漏报", word="晃盖", target="complaint-defect",
                      audit_dir=env["audit"])
        df.review()
        sug = df.suggestions("pending")[0]
        df.apply(sug["id"], standards_dir=env["std"])
        with pytest.raises(ValueError):      # 已 applied 不可重复合入
            df.apply(sug["id"], standards_dir=env["std"])
        with pytest.raises(ValueError):
            df.apply("ds-999")
