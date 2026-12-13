"""策略引擎全分支测试：判定优先级 紧急锁>黑名单>上限>置信>窗口>熔断>资源。"""
import copy

from policy import engine

# 北京时间 02:30 = UTC 18:30（前一日）；15:00 = 07:00Z；21:00 = 13:00Z
TS_MAINTAIN = "2026-11-23T18:30:00Z"
TS_DAY = "2026-11-24T07:00:00Z"
TS_PEAK = "2026-11-24T13:00:00Z"


def reg(upper="L2", allow_l2=True, risk="low"):
    return {"actions": {"test_action": {
        "action_name": "测试动作", "risk": risk, "max_autonomy": upper,
        "allow_l2": allow_l2, "params_schema": {}}}}


def ev(**kw):
    base = dict(action_key="test_action", confidence=85, ts=TS_MAINTAIN,
                recent_fail_count=0, is_maintain_override=False,
                resource_ok=True, emergency_lock=False, registry=reg())
    base.update(kw)
    return engine.evaluate(**base)


def test_emergency_lock_overrides_everything():
    r = ev(emergency_lock=True, confidence=99)
    assert r["route"] == "L0"
    assert "紧急锁" in r["route_reason"]


def test_unknown_action_fail_closed():
    r = ev(action_key="not_registered")
    assert r["route"] == "L0"
    assert "未注册" in r["route_reason"]


def test_black_action_always_l0():
    r = ev(registry=reg(upper="L2", risk="black"), confidence=99)
    assert r["route"] == "L0"
    assert "黑名单" in r["route_reason"]


def test_upper_l0_blocks_even_high_confidence():
    r = ev(registry=reg(upper="L0"), confidence=99)
    assert r["route"] == "L0"
    assert "上限为 L0" in r["route_reason"]


def test_l2_all_pass():
    r = ev()
    assert r["route"] == "L2"
    assert r["checks"]["is_maintain_window"] is True


def test_l2_requires_window():
    r = ev(ts=TS_DAY)
    assert r["route"] == "L1"
    assert "维护窗口" in r["route_reason"]


def test_peak_blocks_l2_even_with_override():
    r = ev(ts=TS_PEAK, is_maintain_override=True)
    assert r["route"] == "L1"
    assert "高峰" in r["route_reason"]


def test_circuit_breaker_downgrades():
    r = ev(recent_fail_count=2)
    assert r["route"] == "L1"
    assert "熔断" in r["route_reason"]


def test_confidence_between_thresholds():
    r = ev(confidence=75)
    assert r["route"] == "L1"
    assert "阈值之间" in r["route_reason"]


def test_confidence_too_low():
    r = ev(confidence=50)
    assert r["route"] == "L0"
    assert "置信过低" in r["route_reason"]


def test_resource_gate_downgrades():
    r = ev(resource_ok=False)
    assert r["route"] == "L1"
    assert "水位" in r["route_reason"]


def test_medium_risk_max_l1():
    r = ev(registry=reg(upper="L1", allow_l2=False, risk="medium"), confidence=80)
    assert r["route"] == "L1"
    r2 = ev(registry=reg(upper="L1", allow_l2=False, risk="medium"), confidence=60)
    assert r2["route"] == "L0"


def test_allow_l2_but_upper_l1_never_l2():
    """加固：max_autonomy 是硬上限，rego 原文漏洞已封堵。"""
    r = ev(registry=reg(upper="L1", allow_l2=True), confidence=95)
    assert r["route"] == "L1"


def test_maintain_override_allows_l2_outside_window():
    r = ev(ts=TS_DAY, is_maintain_override=True)
    assert r["route"] == "L2"


def test_production_registry_all_l0():
    """生产初始注册表：任何动作任何置信都只到 L0。"""
    real = engine.load_registry()
    for key in real["actions"]:
        r = engine.evaluate(action_key=key, confidence=99, ts=TS_MAINTAIN,
                            registry=real)
        assert r["route"] == "L0", key


def test_registry_upgradable_after_review():
    real = copy.deepcopy(engine.load_registry())
    real["actions"]["clean_pg_log"]["max_autonomy"] = "L2"
    r = engine.evaluate(action_key="clean_pg_log", confidence=85, ts=TS_MAINTAIN,
                        registry=real)
    assert r["route"] == "L2"


def test_checks_fields_present():
    r = ev()
    for k in ("is_peak_window", "is_maintain_window", "is_circuit_tripped",
              "conf_ok_l2", "conf_ok_l1", "resource_ok"):
        assert k in r["checks"]