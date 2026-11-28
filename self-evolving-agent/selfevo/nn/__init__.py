"""纯 NumPy 神经网络内核。"""

from selfevo.nn.model import LayerSpec, MLP
from selfevo.nn.optim import AdamW
from selfevo.nn.train import TrainConfig, TrainResult, evaluate, measure_latency, train_model

__all__ = [
    "MLP",
    "LayerSpec",
    "AdamW",
    "TrainConfig",
    "TrainResult",
    "train_model",
    "evaluate",
    "measure_latency",
]
