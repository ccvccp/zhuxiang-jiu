#!/usr/bin/env python3
# gate_threshold_calibration.py
# 用团队"实测评测噪声"重新标定 acceptance_gate_config.yaml 的通过阈值区间。
#
# 数学: se = sigma / sqrt(n)
#       主指标(primary)   通过阈值 = max(effect_floor, k_primary   * se)   (k=1.65, ~95%单侧)
#       门槛指标(threshold)通过阈值 = max(effect_floor, k_threshold * se)   (k=2.33, ~99%单侧)
# 含义: sigma 越大或重复次数 n 越少 -> 需要更大的改进才能"确信不是噪声", 阈值自动抬高。
#
# 用法:
#   1) 只算示例(用配置里的保守 sigma):  python3 gate_threshold_calibration.py
#   2) 用实测噪声覆盖(sigma,n 逗号分隔, 单位同 config):
#       python3 gate_threshold_calibration.py --noise "ttft_pct=0.9,3 decode_pct=0.6,5 throughput_pct=1.1,3 pass_at_1=0.008,5 psi=0.02,3"
#   3) 把标定结果写回一个 overlay 配置:  python3 gate_threshold_calibration.py --out recalibrated.yaml
import argparse, math
try:
    import yaml
except ImportError:
    yaml = None

DEFAULT_CONFIG = "acceptance_gate_config.yaml"

def se(sigma, n):
    n = max(int(n), 1)
    return sigma / math.sqrt(n)

def recalibrate(cfg, noise_override):
    cal = cfg["calibration"]
    kp = cal["k"]["primary"]
    kt = cal["k"]["threshold_metric"]
    floor = cal["effect_floor"]
    # 生效噪声 = 覆盖值 或 配置值
    noise = {m: dict(v) for m, v in cal["eval_noise"].items()}
    for m, (s, n) in noise_override.items():
        noise[m] = {"sigma": s, "n": n, "unit": noise.get(m, {}).get("unit", "pct")}
    # 指标 -> floor 的取值名 (pct 类与 abs 类字段名不同)
    floor_key = {"ttft_pct": "ttft_pct", "decode_pct": "decode_pct",
                 "throughput_pct": "throughput_pct", "pass_at_1": "pass_at_1_abs",
                 "psi": "psi_abs"}
    rows = []
    for m, info in noise.items():
        s, n = info["sigma"], info["n"]
        unit = info.get("unit", "pct")
        fl = floor.get(floor_key.get(m, m), 0.0)
        se_m = se(s, n)
        thr_p = max(fl, kp * se_m)
        thr_t = max(fl, kt * se_m)
        rows.append((m, unit, s, n, round(se_m, 4), round(fl, 4), round(thr_p, 4), round(thr_t, 4)))
    return rows

def build_overlay(cfg, rows):
    ov = {"# 由 gate_threshold_calibration.py 生成; 覆盖到 config 的 noise_aware 阈值": ""}
    cal = ov["calibration"] = {"mode": "noise_aware", "recalibrated_threshold": {}}
    m2f = {"ttft_pct": "ttft_pct", "decode_pct": "decode_pct", "throughput_pct": "throughput_pct",
           "pass_at_1": "pass_at_1", "psi": "psi"}
    for (m, unit, s, n, se_m, fl, tp, tt) in rows:
        key = m2f.get(m, m)
        cal["recalibrated_threshold"][key] = {
            "primary_pass": (tp if m != "psi" else None),
            "threshold_pass_max": (tt if m == "psi" else None),
            "se": se_m, "unit": unit, "sigma": s, "n": n,
        }
    return ov

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--noise", default="", help="如 ttft_pct=0.9,3 decode_pct=0.6,5")
    ap.add_argument("--out", default="", help="写出 overlay yaml 的路径")
    a = ap.parse_args()

    if yaml is None:
        print("需要 PyYAML: pip install pyyaml"); return
    with open(a.config, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    override = {}
    if a.noise:
        for tok in a.noise.split():
            name, val = tok.split("=")
            s, n = val.split(",")
            override[name] = (float(s), int(n))

    rows = recalibrate(cfg, override)
    hdr = f"{'metric':<16}{'unit':<6}{'sigma':>8}{'n':>4}{'se':>9}{'floor':>9}{'primary':>10}{'thresh':>9}"
    print("noise_aware 重标定结果 (阈值 = max(effect_floor, k*se))")
    print(hdr); print("-" * len(hdr))
    for (m, unit, s, n, se_m, fl, tp, tt) in rows:
        print(f"{m:<16}{unit:<6}{s:>8}{n:>4}{se_m:>9}{fl:>9}{tp:>10}{tt:>9}")
    print("\n列义: primary=主指标最小可感知增益(达到才算有效); thresh=门槛指标(PSI为漂移上限).")
    print("提示: sigma 是同一评测集重复评测的标准差; 增大 n 或降低 sigma 可放宽(降低)通过阈值.")

    if a.out:
        ov = build_overlay(cfg, rows)
        with open(a.out, "w", encoding="utf-8") as f:
            yaml.safe_dump(ov, f, allow_unicode=True, sort_keys=False)
        print("\noverlay written:", a.out)

if __name__ == "__main__":
    main()
