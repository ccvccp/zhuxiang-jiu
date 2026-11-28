"""训练缺陷模式识别模型（受控缺陷注入语料）。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selfevo.experiments.workload import load_or_make
from selfevo.perception.pattern import train_pattern_model


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="artifacts/perception")
    parser.add_argument("--data", default="artifacts/data/workload.npz")
    parser.add_argument("--variants", type=int, default=3)
    parser.add_argument("--epochs", type=int, default=5)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    workload = load_or_make(args.data)
    t0 = time.perf_counter()
    result = train_pattern_model(
        workload,
        args.out,
        seed=args.seed,
        n_variants=args.variants,
        train_epochs=args.epochs,
        verbose=args.verbose,
    )
    print(json.dumps(
        {
            "seconds": round(time.perf_counter() - t0, 2),
            "eval": result["eval"].to_dict(),
            "train_size": result["train_size"],
            "test_size": result["test_size"],
        },
        ensure_ascii=False,
        indent=2,
    ))


if __name__ == "__main__":
    main()
