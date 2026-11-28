"""进化轨迹采集：在自建任务上执行随机架构编辑，记录“状态-动作-结果”序列。

轨迹用于训练 LSTM 趋势模型。为了让 1~2 个 epoch 的短步长仍有区分度，采集时
使用权重移植（warm-start），模拟真实自进化系统的增量适应过程。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from selfevo.experiments.workload import Workload
from selfevo.model.genome import Genome
from selfevo.model.transplant import build_model, transplant_weights
from selfevo.model.zoo import flawed_baseline
from selfevo.nn.train import TrainConfig, train_model
from selfevo.perception.profile import PerceptionConfig
from selfevo.prediction.features import (
    ACTION_DIM,
    STATE_DIM,
    STEP_DIM,
    WINDOW,
    action_vector,
    pad_history,
    state_vector,
    zero_action,
)
from selfevo.utils import make_rng


@dataclass
class Trajectory:
    states: list[np.ndarray]
    actions: list[np.ndarray]
    val_accs: list[float]
    genomes: list[dict[str, Any]]


def _eval_val(model, workload: Workload) -> tuple[float, float]:
    probs = model.predict_proba(workload.val.x)
    acc = float((probs.argmax(axis=1) == workload.val.y).mean())
    from selfevo.nn.metrics import cross_entropy_loss

    logits, _ = model.forward(workload.val.x, train=False)
    loss, _ = cross_entropy_loss(logits, workload.val.y, 0.0)
    return acc, float(loss)


def collect_trajectory(
    workload: Workload,
    *,
    seed: int,
    steps: int,
    train_samples: int,
    warm_epochs: int,
    step_epochs: int,
    config: PerceptionConfig,
    max_params: int = 300_000,
) -> Trajectory:
    rng = make_rng(seed)
    genome = flawed_baseline().mutate(rng)
    subset = workload.train.take(train_samples, seed=seed)
    model = build_model(genome, workload.input_dim, workload.num_classes, seed=seed)
    warm = train_model(
        model,
        subset.x,
        subset.y,
        workload.val.x,
        workload.val.y,
        TrainConfig(epochs=warm_epochs, batch_size=512, lr=genome.lr, patience=99, seed=seed, restore_best=False),
    )
    val_acc, val_loss = _eval_val(model, workload)
    grad_mean = float(np.mean(warm.grad_norms)) if warm.grad_norms else 0.0
    state = state_vector(
        val_accuracy=val_acc,
        train_accuracy=warm.history[-1].train_acc,
        val_loss=val_loss,
        grad_norm=grad_mean,
        genome=genome,
        params=model.param_count(),
        flops=model.flops_per_sample(),
        config=config,
    )
    states = [state]
    actions: list[np.ndarray] = []
    val_accs = [val_acc]
    genomes = [genome.to_dict()]

    for step in range(steps):
        candidate = None
        for _ in range(12):
            trial = genome.mutate(rng)
            if trial.uid == genome.uid:
                continue
            if trial.param_count(workload.input_dim, workload.num_classes) > max_params:
                continue
            candidate = trial
            break
        if candidate is None:
            break
        act = action_vector(genome, candidate, workload.input_dim, workload.num_classes)
        new_model = build_model(candidate, workload.input_dim, workload.num_classes, seed=seed + step + 1)
        transplant_weights(model, new_model)
        result = train_model(
            new_model,
            subset.x,
            subset.y,
            workload.val.x,
            workload.val.y,
            TrainConfig(
                epochs=step_epochs,
                batch_size=512,
                lr=float(np.clip(candidate.lr * 1.1, 1e-5, 0.03)),
                weight_decay=candidate.weight_decay,
                label_smoothing=candidate.label_smoothing,
                patience=99,
                seed=seed + step + 1,
                restore_best=False,
            ),
            init_params=False,
        )
        val_acc, val_loss = _eval_val(new_model, workload)
        next_state = state_vector(
            val_accuracy=val_acc,
            train_accuracy=result.history[-1].train_acc,
            val_loss=val_loss,
            grad_norm=float(np.mean(result.grad_norms)) if result.grad_norms else 0.0,
            genome=candidate,
            params=new_model.param_count(),
            flops=new_model.flops_per_sample(),
            config=config,
        )
        actions.append(act)
        states.append(next_state)
        val_accs.append(val_acc)
        genomes.append(candidate.to_dict())
        model, genome = new_model, candidate
    return Trajectory(states=states, actions=actions, val_accs=val_accs, genomes=genomes)


def build_sequences(trajectory: Trajectory, window: int = WINDOW) -> tuple[np.ndarray, np.ndarray]:
    """每条轨迹生成 (T, window, STEP_DIM) 的输入与下一状态验证精度目标。"""
    seqs: list[np.ndarray] = []
    targets: list[float] = []
    n = len(trajectory.actions)
    for t in range(n):
        pairs = [
            np.concatenate([trajectory.states[s], trajectory.actions[s]])
            for s in range(max(0, t - window + 1), t + 1)
        ]
        seq = pad_history(pairs, window)
        seqs.append(seq)
        targets.append(trajectory.val_accs[t + 1])
    return np.stack(seqs, axis=0), np.asarray(targets, dtype=np.float64)


def generate_dataset(
    workload: Workload,
    *,
    n_trajectories: int = 64,
    steps: int = 6,
    train_samples: int = 2000,
    warm_epochs: int = 2,
    step_epochs: int = 1,
    seed: int = 0,
    config: PerceptionConfig | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    cfg = config or PerceptionConfig()
    X: list[np.ndarray] = []
    y: list[float] = []
    groups: list[int] = []
    trajectories: list[dict[str, Any]] = []
    for i in range(n_trajectories):
        traj = collect_trajectory(
            workload,
            seed=seed + i * 101,
            steps=steps,
            train_samples=train_samples,
            warm_epochs=warm_epochs,
            step_epochs=step_epochs,
            config=cfg,
        )
        seq, target = build_sequences(traj)
        for s, t in zip(seq, target):
            X.append(s)
            y.append(float(t))
            groups.append(i)
        trajectories.append(
            {
                "index": i,
                "start_val": traj.val_accs[0],
                "end_val": traj.val_accs[-1],
                "steps": len(traj.actions),
                "genomes": traj.genomes,
            }
        )
        if verbose:
            print(f"  trajectory {i + 1:3d}/{n_trajectories}: "
                  f"{traj.val_accs[0]:.3f} -> {traj.val_accs[-1]:.3f} ({len(traj.actions)} steps)")
    return {
        "X": np.stack(X, axis=0),
        "y": np.asarray(y, dtype=np.float64),
        "groups": np.asarray(groups, dtype=np.int64),
        "trajectories": trajectories,
        "meta": {
            "n_trajectories": n_trajectories,
            "steps": steps,
            "train_samples": train_samples,
            "warm_epochs": warm_epochs,
            "step_epochs": step_epochs,
            "window": WINDOW,
            "state_dim": STATE_DIM,
            "action_dim": ACTION_DIM,
            "step_dim": STEP_DIM,
            "seed": seed,
        },
    }


def save_dataset(path: str | Path, data: dict[str, Any]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        p,
        X=data["X"],
        y=data["y"],
        groups=data["groups"],
        meta=np.array(json.dumps(data["meta"], ensure_ascii=False)),
        trajectories=np.array(json.dumps(data["trajectories"], ensure_ascii=False)),
    )
    return p


def load_dataset(path: str | Path) -> dict[str, Any]:
    with np.load(Path(path)) as d:
        return {
            "X": d["X"].copy(),
            "y": d["y"].copy(),
            "groups": d["groups"].copy(),
            "meta": json.loads(str(d["meta"])),
            "trajectories": json.loads(str(d["trajectories"])),
        }
