#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
gate_threshold_calibration_v2.py — 噪声感知阈值标定与功效检查

用法：
  python gate_threshold_calibration_v2.py --config acceptance_gate_config_v2.yaml
        [--overlay website_overlay_v3.yaml] [--change-type T]
        [--noise metric=sigma,n ...] [--out resolved.yaml] [--check]

--check：输出各指标 MDE / n_min 报告；任一受检指标功效不足（MDE > 下限）→ 退出码 1
退出码：0=健康  1=功效不足  2=配置非法
"""
import argparse
import json
import math
import sys
from pathlib import Path

import yaml

from gate_engine_v2 import (EXIT_ERROR, EXIT_PASS, EXIT_REJECT, effect_floor_for, load_config,
                            min_sample_size, noise_of, role_of, gate_roles, z_values)


def calibrate(cfg, change_type=None, noise_overrides=None):
    alpha, power = cfg["calibration"]["alpha"], cfg["calibration"]["power"]
    z_a, z_b = z_values(alpha, power)
    noise_cfg = cfg["calibration"]["eval_noise"]
    noise_cfg = dict(noise_cfg)
    for item in noise_overrides or []:
        metric, rest = item.split("=", 1)
        sigma, n = rest.split(",")
        noise_cfg[metric] = {"sigma": float(sigma), "n": int(n), "unit": "override"}

    scope = []
    if change_type:
        roles = gate_roles(cfg, change_type, "G2_full_offline")
        scope += [m for m in roles["primary"] if m in noise_cfg]
        scope += [m for m in roles["threshold"] if m in noise_cfg]
        for m, pol in cfg.get("guardrail_policy", {}).items():
            if m in noise_cfg and m not in scope:
                scope.append(m)
    for item in noise_overrides or []:
        m = item.split("=", 1)[0]
        if m not in scope:
            scope.append(m)
    if not scope:
        scope = list(noise_cfg)

    report, underpowered = {}, []
    for m in scope:
        nz = noise_cfg[m]
        sigma, n = float(nz["sigma"]), int(nz["n"])
        mde = (z_a + z_b) * sigma / math.sqrt(n)
        if role_of(cfg, m) == "guardrail":
            pol = cfg["guardrail_policy"].get(m, {})
            floor = pol.get("tolerance")
            if pol.get("mode") == "ratio":
                floor = floor * pol.get("reference_baseline", 0) if floor is not None else None
        else:
            floor = cfg["calibration"].get("effect_floor", {}).get(m)
            if change_type:
                floor = effect_floor_for(cfg, change_type, m) or floor
        entry = {"sigma": sigma, "n": n, "mde": round(mde, 6), "floor": floor,
                 "role": role_of(cfg, m)}
        if floor and floor > 0:
            n_min = min_sample_size(z_a, z_b, sigma, floor)
            entry["n_min"] = n_min
            entry["powered"] = n >= n_min
            if not entry["powered"]:
                underpowered.append(f"{m}: MDE={mde:.4g} > floor={floor:g}, n={n} < n_min={n_min}")
        else:
            entry["powered"] = None
        report[m] = entry
    return {"change_type": change_type, "alpha": alpha, "power": power,
            "z_alpha": round(z_a, 4), "z_beta": round(z_b, 4),
            "metrics": report, "underpowered": underpowered}


def main(argv=None):
    ap = argparse.ArgumentParser(description="噪声感知阈值标定")
    ap.add_argument("--config", required=True)
    ap.add_argument("--overlay")
    ap.add_argument("--change-type")
    ap.add_argument("--noise", action="append", default=[])
    ap.add_argument("--out")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)

    try:
        cfg, _ = load_config(args.config, args.overlay)
    except Exception as e:
        print(f"[ERROR] E_CONFIG_INVALID: 配置加载失败 {e}", file=sys.stderr)
        return EXIT_ERROR
    if args.change_type and args.change_type not in cfg["change_types"]["enum"]:
        print(f"[ERROR] E_INVALID_CHANGE_TYPE: change_type '{args.change_type}' 不在枚举内",
              file=sys.stderr)
        return EXIT_ERROR
    try:
        noise_overrides = args.noise
    except Exception as e:
        print(f"[ERROR] E_NOISE_SPEC: --noise 解析失败 {e}", file=sys.stderr)
        return EXIT_ERROR

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
        print(f"[OK] 解析后配置已写入 {out}（schema {cfg['meta'].get('schema_version')}，"
              f"change_types={len(cfg['change_types']['enum'])} 项）")

    if not args.check:
        return EXIT_PASS
    rep = calibrate(cfg, args.change_type, noise_overrides)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if rep["underpowered"]:
        print("[功效不足] " + "; ".join(rep["underpowered"]), file=sys.stderr)
        return EXIT_REJECT
    print(f"[OK] 功效检查通过：{len(rep['metrics'])} 项指标均满足 alpha={rep['alpha']} power={rep['power']}")
    return EXIT_PASS


if __name__ == "__main__":
    sys.exit(main())
