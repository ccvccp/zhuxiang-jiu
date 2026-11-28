"""进化趋势预判：轨迹采集、LSTM+注意力模型、基线与可解释性。"""

from selfevo.prediction.explain import ACTION_NAMES, explain_action, pca, permutation_shapley
from selfevo.prediction.features import (
    ACTION_DIM,
    STATE_DIM,
    STEP_DIM,
    WINDOW,
    action_vector,
    pad_history,
    state_from_profile,
)
from selfevo.prediction.lstm import LSTMRegressor
from selfevo.prediction.trajectory import (
    Trajectory,
    collect_trajectory,
    generate_dataset,
    load_dataset,
    save_dataset,
)
from selfevo.prediction.trend import (
    EnsembleTrendModel,
    EvolutionTrendModel,
    PredictorMetrics,
    train_trend_model,
)

__all__ = [
    "ACTION_DIM",
    "STATE_DIM",
    "STEP_DIM",
    "WINDOW",
    "action_vector",
    "pad_history",
    "state_from_profile",
    "LSTMRegressor",
    "Trajectory",
    "collect_trajectory",
    "generate_dataset",
    "load_dataset",
    "save_dataset",
    "EvolutionTrendModel",
    "EnsembleTrendModel",
    "PredictorMetrics",
    "train_trend_model",
    "ACTION_NAMES",
    "explain_action",
    "pca",
    "permutation_shapley",
]
