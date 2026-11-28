"""训练进化趋势预测模型（采集轨迹 + 拟合 LSTM + 评估 + 保存）。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.experiments.workload import load_or_make
from selfevo.prediction.trend import train_trend_model


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="artifacts/prediction")
    parser.add_argument("--data", default="artifacts/data/workload.npz")
    parser.add_argument("--trajectories", type=int, default=48)
    parser.add_argument("--steps", type=int, default=6)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--epochs", type=int, default=500)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    workload = load_or_make(args.data)
    t0 = time.perf_counter()
    result = train_trend_model(
        workload,
        args.out,
        n_trajectories=args.trajectories,
        steps=args.steps,
        seed=args.seed,
        epochs=args.epochs,
        verbose=args.verbose,
    )
    print(json.dumps(
        {
            "seconds": round(time.perf_counter() - t0, 2),
            "test": result["test_metrics"].to_dict(),
            "train": result["train_metrics"].to_dict(),
            "n_samples": int(len(result["data"]["y"])),
        },
        ensure_ascii=False,
        indent=2,
    ))


if __name__ == "__main__":
    main()
