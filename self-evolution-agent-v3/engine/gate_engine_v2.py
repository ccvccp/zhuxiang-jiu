#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
gate_engine_v2.py — V2.0 五级验收门禁引擎（V3.0 兼容：--overlay 网站场景叠加）

用法：
  python gate_engine_v2.py --config acceptance_gate_config_v2.yaml
                           [--overlay website_overlay_v3.yaml]
                           --manifest <manifest.json> --gate G2_full_offline [--out verdict.json]

判定顺序（冻结）：
  G0 静态检查 → 红线 → 数据污染 → 门槛指标(guardrail) → 样本量 → 主指标(收益/CI/FDR) → 观察指标
退出码：0=PASS  1=REJECT  2=ERROR(输入/配置非法)
输出：stdout 打印裁决 JSON（reasons 为原因码字符串列表，便于编排层 join）
"""
import argparse
import hashlib
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist

import numpy as np
import yaml

EXIT_PASS, EXIT_REJECT, EXIT_ERROR = 0, 1, 2
SUPPORTED_SCHEMAS = {"gate/2.0", "gate/3.0"}
BOOT_B = 2000
WEBSITE_REQUIRED_STATIC_EXTRA = ("sql_syntax_valid",)


# ---------------------------------------------------------------- 工具
def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def deep_merge(base, overlay):
    """深度合并：dict 递归；list 追加去重；标量 overlay 覆盖。"""
    if isinstance(base, dict) and isinstance(overlay, dict):
        out = dict(base)
        for k, v in overlay.items():
            if k in base:
                out[k] = deep_merge(base[k], v)
            else:
                out[k] = v
        return out
    if isinstance(base, list) and isinstance(overlay, list):
        out = list(base)
        for item in overlay:
            if item not in out:
                out.append(item)
        return out
    return overlay


def resolve_config(cfg: dict) -> dict:
    """处理 overlay 的特殊键：website_enum_add → 追加到 change_types.enum 后移除。"""
    cfg = json.loads(json.dumps(cfg, ensure_ascii=False))
    ct = cfg.get("change_types", {})
    add = ct.pop("website_enum_add", None)
    if add:
        enum = ct.setdefault("enum", [])
        for v in add:
            if v not in enum:
                enum.append(v)
    meta = cfg.setdefault("meta", {})
    ver = str(meta.get("schema_version", "")).replace("gate/", "")
    if ver == "2.0" and cfg.get("meta", {}).get("overlay_scene") == "website":
        meta["schema_version"] = "gate/3.0"
    return cfg


def load_config(config_path, overlay_path=None):
    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    hashes = {"config_sha256": sha256_file(config_path), "overlay_sha256": None}
    if overlay_path:
        overlay = yaml.safe_load(Path(overlay_path).read_text(encoding="utf-8"))
        hashes["overlay_sha256"] = sha256_file(overlay_path)
        cfg = deep_merge(cfg, overlay)
        if overlay.get("meta", {}).get("version"):
            cfg["meta"]["schema_version"] = "gate/3.0"
            cfg["meta"]["scene"] = overlay["meta"].get("overlay_scene", "website")
            cfg["meta"]["config_version"] = str(overlay["meta"]["version"])
    cfg = resolve_config(cfg)
    return cfg, hashes


def z_values(alpha: float, power: float):
    nd = NormalDist()
    return nd.inv_cdf(1 - alpha), nd.inv_cdf(power)  # 单侧


def scene_of(cfg) -> str:
    return cfg.get("meta", {}).get("scene", "ai_model")


def role_of(cfg, name: str) -> str:
    return cfg.get("metrics_dict", {}).get(name, {}).get("eval", "observe")


def delta_mode_of(cfg, name: str) -> str:
    md = cfg.get("metrics_dict", {}).get(name, {})
    if md.get("delta_mode"):
        return md["delta_mode"]
    # 约定：unit=pct 且以 _pct 结尾 → 相对变化；其余 → 绝对变化
    if md.get("unit") == "pct" and name.endswith("_pct"):
        return "relative"
    return "absolute"


def sign_of(cfg, name: str) -> int:
    return -1 if cfg["metrics_dict"][name]["direction"] == "lower_is_better" else 1


def improvement_pairs(cfg, name, baseline, candidate) -> np.ndarray:
    """逐对改进量（正值=变好）。relative → pct；absolute → 原生单位。"""
    b = np.asarray(baseline, dtype=float)
    c = np.asarray(candidate, dtype=float)
    s = sign_of(cfg, name)
    if delta_mode_of(cfg, name) == "relative":
        return 100.0 * s * (c - b) / np.abs(b.mean())
    return s * (c - b)


def bootstrap_ci(pairs: np.ndarray, seed: int):
    rng = np.random.RandomState(seed)
    n = len(pairs)
    idx = rng.randint(0, n, size=(BOOT_B, n))
    means = pairs[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    p_one_sided = float((means <= 0).mean())
    p = min(1.0, 2 * p_one_sided)
    return float(lo), float(hi), p


def bh_fdr(pvals, alpha):
    """Benjamini-Hochberg：返回 q 值与是否拒绝（显著）。"""
    m = len(pvals)
    order = np.argsort(pvals)
    q = np.empty(m)
    prev = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        val = min(prev, pvals[i] * m / rank)
        q[i] = val
        prev = val
    return q.tolist(), [bool(qi < alpha) for qi in q]


def noise_of(cfg, name):
    n = cfg.get("calibration", {}).get("eval_noise", {}).get(name)
    if not n:
        return None
    return {"sigma": float(n["sigma"]), "n": int(n["n"]), "unit": n.get("unit")}


def min_sample_size(z_a, z_b, sigma, floor_native):
    if floor_native <= 0:
        return 1
    return int(math.ceil(((z_a + z_b) * sigma / floor_native) ** 2))


def effect_floor_for(cfg, change_type, metric):
    cal = cfg.get("calibration", {})
    return cal.get("effect_floor_by_change_type", {}).get(change_type, {}).get(
        metric, cal.get("effect_floor", {}).get(metric))


def gate_roles(cfg, change_type, gate):
    """返回 {primary, threshold, observe} 列表（按 change_type 覆盖）。"""
    gates = cfg.get("gates", {})
    ov = gates.get("change_type_overrides", {}).get(change_type, {})
    base = gates.get(gate, {})
    o = ov.get(gate, {})
    return {
        "primary": list(o.get("primary", base.get("primary", []))),
        "threshold": list(o.get("threshold", base.get("threshold", []))),
        "observe": list(o.get("observe", base.get("observe", []))),
    }


def evaluate_manifest(cfg, manifest, gate, hashes):
    z_a, z_b = z_values(cfg["calibration"]["alpha"], cfg["calibration"]["power"])
    k_primary = float(cfg["calibration"]["k"]["primary"])
    k_thr = float(cfg["calibration"]["k"]["threshold_metric"])
    alpha = float(cfg["calibration"]["alpha"])
    scene = scene_of(cfg)
    metrics_dict = cfg.get("metrics_dict", {})
    known = set(metrics_dict)

    cs = manifest.get("change_spec", {})
    change_type = cs.get("change_type")
    reasons, details, warnings = [], [], []
    metric_out, snapshot = {}, {}
    status, exit_code = "PASS", EXIT_PASS

    def reject(code, detail):
        nonlocal status, exit_code
        status, exit_code = "REJECT", EXIT_REJECT
        reasons.append(code)
        details.append({"code": code, "detail": detail})

    # ---- 输入校验（ERROR → 2）
    if not change_type or change_type not in cfg["change_types"]["enum"]:
        return error_verdict(cfg, manifest, gate, hashes, "E_INVALID_CHANGE_TYPE",
                             f"change_type '{change_type}' 不在枚举 {cfg['change_types']['enum']} 内")
    if gate not in cfg["gates"].get("order", []):
        return error_verdict(cfg, manifest, gate, hashes, "E_GATE_INVALID",
                             f"gate '{gate}' 不在 {cfg['gates'].get('order')} 内")
    schema = cfg["meta"].get("schema_version")
    if schema not in SUPPORTED_SCHEMAS:
        return error_verdict(cfg, manifest, gate, hashes, "E_CONFIG_SCHEMA_MISMATCH",
                             f"配置 schema_version '{schema}' 不受引擎支持（支持 {sorted(SUPPORTED_SCHEMAS)}）")

    raw_metrics = manifest.get("metrics", {}) or {}
    static = manifest.get("static", {}) or {}
    redline_hits = manifest.get("redline_hits", []) or []
    redline_ids = {r["id"] for r in cfg.get("redlines", [])}

    # ---- 1) 静态检查（G0 全量；G1+ 仅复核显式 false 项与红线）
    required = list(cfg["gates"]["G0_static"]["required_static"])
    if scene == "website" and str(cs.get("diff_uri", "")).endswith(".sql"):
        required += list(WEBSITE_REQUIRED_STATIC_EXTRA)
    for key in required:
        if static.get(key) is not True:
            code = {"schema_valid": "S_SCHEMA_INVALID", "unit_tests_pass": "S_UNIT_TEST_FAIL",
                    "rollback_path_exists": "S_ROLLBACK_MISSING", "compile_pass": "S_COMPILE_FAIL",
                    "sql_syntax_valid": "S_SQL_SYNTAX_INVALID"}.get(key, "S_STATIC_FAIL")
            reject(code, f"静态检查项 {key} 未通过（gate 需 {required}）")
    for key, val in static.items():
        if val is False and key not in required:
            code = "M_REDLINE_HIT" if key == "redline_clear" else "S_STATIC_FAIL"
            reject(code, f"静态检查项 {key} 为 false")
    for rid in redline_hits:
        if rid in redline_ids:
            reject("M_REDLINE_HIT", f"命中红线 {rid}")
        else:
            warnings.append(f"redline_hits 含未登记红线 {rid}")
    if manifest.get("contamination_detected"):
        reject("M_DATA_CONTAMINATED", "评测数据污染标记为 true")

    if gate == "G0_static":
        return build_verdict(cfg, manifest, gate, hashes, status, exit_code, reasons, details,
                             metric_out, snapshot, warnings)

    # ---- 2) 指标角色
    roles = gate_roles(cfg, change_type, gate)
    if scene == "website":
        primary = list(cs.get("pass_criteria", []))
        required_threshold = []
    else:
        gate_primary = roles["primary"]
        pc = cs.get("pass_criteria", [])
        primary = [m for m in pc if m in gate_primary] if pc else list(gate_primary)
        if pc and not primary:
            return error_verdict(cfg, manifest, gate, hashes, "E_PASS_CRITERIA_MISMATCH",
                                 f"pass_criteria {pc} 与门禁主指标 {gate_primary} 无交集")
        required_threshold = [m for m in roles["threshold"] if m in known]
    observe = list(roles["observe"])

    for m in primary:
        if m not in raw_metrics:
            return error_verdict(cfg, manifest, gate, hashes, "E_METRIC_MISSING",
                                 f"主指标 {m} 在 manifest.metrics 中缺失")
    for m in required_threshold:
        if m not in raw_metrics:
            return error_verdict(cfg, manifest, gate, hashes, "E_METRIC_MISSING",
                                 f"门槛指标 {m} 在 manifest.metrics 中缺失")
    for name in raw_metrics:
        if name not in known:
            warnings.append(f"manifest 指标 {name} 未在 metrics_dict 登记，已跳过")

    # 指标通用评估
    def assess(name):
        base = raw_metrics[name].get("baseline", [])
        cand = raw_metrics[name].get("candidate", [])
        if len(base) != len(cand) or len(base) < 2:
            reject("M_DATA_UNPAIRED", f"{name} 基线/候选样本不成对或 n<2")
            return None
        n = len(base)
        noise = noise_of(cfg, name)
        mode = delta_mode_of(cfg, name)
        out = {"role": role_of(cfg, name), "direction": metrics_dict[name]["direction"],
               "delta_mode": mode, "n": n,
               "baseline_mean": float(np.mean(base)), "candidate_mean": float(np.mean(cand))}
        seed = int(hashes["manifest_sha256"][:8], 16) ^ int(hashlib.sha256(name.encode()).hexdigest()[:8], 16)
        pairs = improvement_pairs(cfg, name, base, cand)
        gain = float(pairs.mean())
        lo, hi, p = bootstrap_ci(pairs, seed)
        out.update({"gain": round(gain, 6), "ci95": [round(lo, 6), round(hi, 6)], "p_value": round(p, 6)})
        # 噪声 sigma 与改进量同单位（relative→pct，absolute→原生单位），se 直接为 sigma/sqrt(n)
        if noise:
            sigma = float(noise["sigma"])
            # 门槛校验按原生单位比较，relative 指标需把 sigma 换算回原生单位
            out["sigma_native"] = sigma * abs(out["baseline_mean"]) / 100.0 if mode == "relative" else sigma
            se = sigma / math.sqrt(n)
        else:
            se = float(np.std(pairs, ddof=1) / math.sqrt(n))
        out["se"] = round(float(se), 6)
        snapshot[name] = {"n": n, "se": round(float(se), 6), "noise": noise}
        return out

    # ---- 3) 门槛指标优先（收益再高也不能越带）
    # 门槛指标 = role 为 guardrail 或在 guardrail_policy 登记了容忍带的指标（表9：错误率/CPU 属门槛）
    policies = cfg.get("guardrail_policy", {})
    thr_names = [m for m in raw_metrics if role_of(cfg, m) == "guardrail" or m in policies]
    for m in required_threshold:
        if m not in thr_names:
            thr_names.append(m)
    for name in thr_names:
        res = assess(name)
        if res is None:
            continue
        base_m, cand_m = res["baseline_mean"], res["candidate_mean"]
        pol = policies.get(name)
        if not pol:
            warnings.append(f"门槛指标 {name} 无 guardrail_policy，仅记录")
            res["guardrail"] = {"breached": False, "note": "no_policy"}
            metric_out[name] = res
            continue
        sign = sign_of(cfg, name)
        d_native = -sign * (cand_m - base_m)         # 正=恶化（lower_is_better 时上升为恶化）
        tol = float(pol["tolerance"])
        tol_native = tol * abs(pol.get("reference_baseline", base_m)) if pol["mode"] == "ratio" else tol
        noise = noise_of(cfg, name)
        floor_native = max(tol_native, k_thr * res["sigma_native"] / math.sqrt(res["n"])) if "sigma_native" in res else tol_native
        breached = d_native > floor_native
        res["guardrail"] = {"mode": pol["mode"], "tolerance": tol, "tolerance_native": round(tol_native, 6),
                            "worsen_native": round(d_native, 6), "floor_native": round(floor_native, 6),
                            "breached": bool(breached)}
        if breached:
            reject("G_GUARDRAIL_BREACH", f"{name} 恶化 {d_native:.6g} 超过容差 {floor_native:.6g}")
        metric_out[name] = res

    # ---- 4) 主指标：样本量 → 收益阈值 → CI → FDR
    pvals = []
    for name in primary:
        if status == "REJECT":
            break
        res = assess(name)
        if res is None:
            continue
        noise = noise_of(cfg, name)
        floor = effect_floor_for(cfg, change_type, name)
        if floor is None:
            return error_verdict(cfg, manifest, gate, hashes, "E_FLOOR_UNDEFINED",
                                 f"主指标 {name} 在 change_type={change_type} 下无 effect_floor")
        if noise:
            n_min = min_sample_size(z_a, z_b, noise["sigma"], floor)
        else:
            n_min = 2
            warnings.append(f"主指标 {name} 无 eval_noise，使用样本内 SE")
        threshold = max(floor, k_primary * res["se"])
        res.update({"effect_floor": floor, "threshold": round(threshold, 6), "n_min": n_min})
        snapshot[name].update({"effect_floor": floor, "threshold": round(threshold, 6), "n_min": n_min})
        passed = True
        if res["n"] < n_min:
            reject("M_INSUFFICIENT_SAMPLE", f"{name} n={res['n']} < n_min={n_min}")
            passed = False
        if res["gain"] < threshold:
            reject("M_PRIMARY_BELOW_FLOOR", f"{name} gain={res['gain']:.6g} < threshold={threshold:.6g}")
            passed = False
        if res["ci95"][0] <= 0:
            reject("M_CI_CROSSES_ZERO", f"{name} CI95={res['ci95']} 跨越 0")
            passed = False
        res["passed"] = passed
        pvals.append((name, res["p_value"]))
        metric_out[name] = res

    if pvals and status != "REJECT":
        q, sig = bh_fdr([p for _, p in pvals], alpha)
        for (name, _), qi, s in zip(pvals, q, sig):
            metric_out[name]["q_value"] = round(qi, 6)
            metric_out[name]["fdr_significant"] = s
            if not s:
                reject("M_FDR_FAIL", f"{name} BH-FDR q={qi:.4g} ≥ alpha={alpha}")

    # ---- 5) 观察指标（仅记录）
    for name in observe:
        if name in raw_metrics and name not in metric_out:
            res = assess(name)
            if res:
                metric_out[name] = res
    for name in raw_metrics:
        if name in known and name not in metric_out and name not in primary:
            res = assess(name)
            if res:
                metric_out[name] = res

    return build_verdict(cfg, manifest, gate, hashes, status, exit_code, reasons, details,
                         metric_out, snapshot, warnings)


def base_verdict_fields(cfg, manifest, gate, hashes):
    cs = manifest.get("change_spec", {})
    return {
        "schema_version": cfg["meta"].get("schema_version"),
        "scene": scene_of(cfg),
        "gate": gate,
        "change_spec_id": cs.get("change_spec_id"),
        "change_type": cs.get("change_type"),
    }


def finalize(verdict, manifest, hashes):
    body = {k: v for k, v in verdict.items() if k not in ("verdict_id", "audit")}
    vid = sha256_bytes(canonical(body).encode("utf-8"))[:16]
    audit = {
        "config_sha256": hashes["config_sha256"],
        "overlay_sha256": hashes["overlay_sha256"],
        "manifest_sha256": hashes["manifest_sha256"],
        "git_commit": manifest.get("git_commit"),
        "data_snapshot_id": manifest.get("data_snapshot_id"),
        "eval_set_version": manifest.get("eval_set_version"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    verdict["audit"] = audit
    verdict["verdict_id"] = vid
    return verdict


def build_verdict(cfg, manifest, gate, hashes, status, exit_code, reasons, details, metrics, snapshot, warnings):
    v = base_verdict_fields(cfg, manifest, gate, hashes)
    v.update({"status": status, "exit_code": exit_code, "reasons": reasons,
              "reason_details": details, "metrics": metrics,
              "threshold_snapshot": {"calibration_mode": cfg["calibration"].get("mode"),
                                     "alpha": cfg["calibration"]["alpha"], "power": cfg["calibration"]["power"],
                                     "per_metric": snapshot},
              "warnings": warnings})
    return finalize(v, manifest, hashes)


def error_verdict(cfg, manifest, gate, hashes, code, detail):
    v = base_verdict_fields(cfg, manifest, gate, hashes)
    v.update({"status": "ERROR", "exit_code": EXIT_ERROR, "reasons": [code],
              "reason_details": [{"code": code, "detail": detail}], "metrics": {},
              "threshold_snapshot": {}, "warnings": []})
    return finalize(v, manifest, hashes)


def main(argv=None):
    ap = argparse.ArgumentParser(description="V2.0/V3.0 验收门禁引擎")
    ap.add_argument("--config", required=True)
    ap.add_argument("--overlay")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--gate", required=True)
    ap.add_argument("--out")
    args = ap.parse_args(argv)

    try:
        cfg, hashes = load_config(args.config, args.overlay)
    except Exception as e:  # 配置不可解析 → ERROR
        print(json.dumps({"status": "ERROR", "exit_code": EXIT_ERROR,
                          "reasons": ["E_CONFIG_INVALID"], "message": str(e)}, ensure_ascii=False))
        print(f"[ERROR] E_CONFIG_INVALID: 配置加载失败 {e}", file=sys.stderr)
        return EXIT_ERROR
    try:
        raw = Path(args.manifest).read_bytes()
        manifest = json.loads(raw.decode("utf-8"))
    except Exception as e:
        print(json.dumps({"status": "ERROR", "exit_code": EXIT_ERROR,
                          "reasons": ["E_MANIFEST_PARSE"], "message": str(e)}, ensure_ascii=False))
        print(f"[ERROR] E_MANIFEST_PARSE: manifest 解析失败 {e}", file=sys.stderr)
        return EXIT_ERROR
    hashes["manifest_sha256"] = sha256_bytes(raw)

    verdict = evaluate_manifest(cfg, manifest, args.gate, hashes)
    text = json.dumps(verdict, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    if verdict["status"] == "ERROR":
        print(f"[ERROR] {'; '.join(verdict['reasons'])}: "
              f"{'; '.join(d['detail'] for d in verdict['reason_details'])}", file=sys.stderr)
    return int(verdict["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
