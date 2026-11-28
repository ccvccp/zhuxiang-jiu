"""向量库阶段三单测(设计文档 §2.2 模型进化闭环 + §4 阶段三验收标准)

被测两件套:
    core/vectordb/agents/evolution_agent.py   模型进化 Agent(§2.2 四步)
    services/vectordb_agent_scheduler.py      定时调度器(闭环的驱动源)

三条验收标准的抓手(§4 阶段三):
    验收标准1(线上日志采样 -> 教师标注 -> LoRA 微调 -> 新 model_version
        入库, 全链路无人工介入) -> test_acceptance_1_*
    验收标准2(A/B 按流量比例分流, 指标未达标时自动拒绝全量替换并保留
        旧版本) -> test_acceptance_2_*
    验收标准3(召回率与多样性双指标"同时达标"才允许上线, §5 风险4)
        -> test_acceptance_3_*

全离线: 不调阿里百炼教师模型、不开 AutoDL GPU、不碰 lancedb、不写库。
五类落地动作(teacher/general/train/promote/reject)一律由用例注入替身;
未注入时 Agent 必须只埋 result=noop —— 这是全包纪律, 也是本文件反复
敲打的一条断言。

打桩策略:
    ModelEvolutionAgent(teacher=…, train=…)   回调注入(唯一正道)
    ModelEvolutionAgent(config=EvolutionConfig(…))
        ★ run_cycle 没有 config 形参!阈值只能经构造器或 env 注入。
          忘记传 config 会静默回落到 env 默认 train_min_samples=2000,
          于是永远走 deferred 分支且看不出原因 —— 见
          test_run_cycle_signature_has_no_config_parameter。
    monkeypatch.setenv(evo.*_ENV, …)          每轮重读 env 的热调能力
    monkeypatch.setattr(vs, "get_store", …)   默认取数路径(fetch_samples
        / fetch_baseline 都是函数内 import, 打在 store 模块上才拦得住)

运行: pytest test_vectordb_p3.py
"""

import ast
import asyncio
import dataclasses
import inspect
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import core.metrics as cm
import core.vectordb.store as vs
import services.vectordb_agent_scheduler as sched
from core.metrics import metrics_text, reset_metrics
from core.vectordb import quota_probe as qp
from core.vectordb.agents import evolution_agent as evo

MV = "bge-m3"                       # 基线(线上)模型版本
CV = "bge-m3-lora-v2"               # 候选(本轮 LoRA 微调产出)版本

# 每用例清空的 env 键: 进化 Agent 的 14 个 *_ENV 常量(7 EVO + 7 AB)
_ENV_KEYS = tuple(sorted(
    v for k, v in vars(evo).items()
    if k.endswith("_ENV") and isinstance(v, str)))


# ============================================================
#  替身与工具
# ============================================================

class _FakeStore:
    """store 单例替身: 只实现默认取数路径用到的 all_rows()/model_version"""

    def __init__(self, rows, model_version=""):
        self._rows = list(rows)
        self.model_version = model_version

    def all_rows(self):
        return list(self._rows)


def _cfg(**kw) -> evo.EvolutionConfig:
    return evo.EvolutionConfig(**kw)


def _vm(recall, diversity, version=MV) -> evo.VariantMetrics:
    return evo.VariantMetrics(model_version=version, evaluated=1,
                              recall=recall, diversity=diversity)


def _ls(query, *, score=0.9, label=None, doc_ids=(), freq=1):
    """一条已标注样本(教师打分 0.9 默认记正样本)"""
    return evo.LabeledSample(query=query, doc_ids=doc_ids, score=score,
                             label=label or evo.LABEL_POSITIVE, freq=freq)


def _real_queries(n):
    """n 条真实用户验证查询(§5.1 规则3: A/B 验证集必须全部真实)"""
    return [{"query": f"真实用户查询-{i}", "doc_ids": [f"d{i}"]}
            for i in range(n)]


def _cand_hits(i):
    """候选模型的"好结果": 命中相关文档且分散在三个簇上"""
    return [{"id": f"d{i}", "cluster_id": "c0"},
            {"id": f"x{i}", "cluster_id": "c1"},
            {"id": f"y{i}", "cluster_id": "c2"}]


def _base_hits(i):
    """基线模型的"差结果": 一条都没命中, 但结果尚有 2/3 的簇多样性"""
    return [{"id": "b0", "cluster_id": "c0"},
            {"id": "b1", "cluster_id": "c0"},
            {"id": "b2", "cluster_id": "c1"}]


def _overfit_hits(i):
    """★ §5 风险4 描述的过拟合形态: 召回率满分, 但结果全挤在一个热门簇上

    只看召回率的闸门会放行这种模型 —— 它把检索结果收敛到少数几个
    高频簇, 用户体验上是"翻来覆去就那几篇", 故多样性是硬指标。
    """
    return [{"id": f"d{i}", "cluster_id": "hot"},
            {"id": "h1", "cluster_id": "hot"},
            {"id": "h2", "cluster_id": "hot"}]


def _retrieve_by(table):
    """按 model_version 选命中表;查询尾号决定返回哪一组结果

    ★ 基线与候选必须在"同一批查询"上取数, 否则 A/B 结论不可比。
    """
    def retrieve(query, version):
        fn = table.get(version)
        if fn is None:
            return []
        return fn(int(query.rsplit("-", 1)[-1]))

    return retrieve


_GOOD_TABLE = {MV: _base_hits, CV: _cand_hits}
_OVERFIT_TABLE = {MV: _base_hits, CV: _overfit_hits}

# 一轮进化的输入: 30 条高频真实查询 + 1 条高频合成查询(必须被排除)
_SRC = ([{"query": f"训练查询-{i}", "freq": 3, "doc_ids": [f"d{i}"]}
         for i in range(30)]
        + [{"query": "合成查询", "freq": 9, "is_synthetic": True}])

# 全链路用例的统一配置: 把 train_min_samples 压到 10 让 30 条样本够训,
# traffic_ratio=0.25 让 400 条验证查询分出 84 条候选桶(>= ab_min_samples)
_FULL_CFG = evo.EvolutionConfig(sample_rows=100, sample_min_freq=2,
                                train_min_samples=10, general_ratio=0.05,
                                traffic_ratio=0.25, ab_min_samples=50,
                                ab_top_k=3)


class _Recorder:
    """记录五类落地动作的调用参数(三条验收标准的直接证据)"""

    def __init__(self, table=None, *, train_version=CV, teacher_score=0.9,
                 general_ok=True):
        self.table = dict(_GOOD_TABLE if table is None else table)
        self.train_version = train_version
        self.teacher_score = teacher_score
        self.general_ok = general_ok
        self.general = []
        self.train = []
        self.promote = []
        self.reject = []

    def teacher(self, queries):
        return [self.teacher_score] * len(queries)

    def general_corpus(self, n):
        self.general.append(n)
        if not self.general_ok:
            return []
        return [{"query": "通用语料"}] * n

    def do_train(self, domain, padded):
        self.train.append((domain, padded))
        return self.train_version

    def retrieve_for(self, query, version):
        fn = self.table.get(version)
        return [] if fn is None else fn(int(query.rsplit("-", 1)[-1]))

    def do_promote(self, version):
        self.promote.append(version)

    def do_reject(self, version, reasons):
        self.reject.append((version, list(reasons)))

    def agent(self, cfg=None, **kw):
        hooks = {"samples": lambda: list(_SRC), "teacher": self.teacher,
                 "general": self.general_corpus, "train": self.do_train,
                 "retrieve": self.retrieve_for,
                 "promote": self.do_promote, "reject": self.do_reject,
                 "baseline": lambda: MV}
        hooks.update(kw)
        return evo.ModelEvolutionAgent(config=cfg, **hooks)


@pytest.fixture(autouse=True)
def _clean_evo_env(monkeypatch):
    """默认清空进化 Agent 的 14 个 env 键(需要时用例内自行 setenv)"""
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


@pytest.fixture(autouse=True)
def _clean_evo_state():
    """指标容器 + 额度探针 + 调度器状态三重隔离

    ★ 进化 Agent 刻意不做跨轮单例(阈值每轮从 env 重读), 但调度器缓存了
    _evo/_hooks/_last_cycle, 不清会让上一个用例注入的回调漏进下一个。
    """
    reset_metrics()
    qp.reset_quota_probe()
    sched._hooks.clear()
    sched._last_cycle.clear()
    sched.stop_scheduler()
    sched.reset_agents()
    yield
    sched.stop_scheduler()
    sched._hooks.clear()
    sched._last_cycle.clear()
    sched.reset_agents()
    reset_metrics()
    qp.reset_quota_probe()


# ============================================================
#  一、配置与 env 解析(阈值热调能力)
# ============================================================

def test_config_from_env_defaults_match_design_doc():
    """默认值必须与设计文档 §2.2/§5 的阈值原文逐字一致"""
    cfg = evo.config_from_env()
    assert cfg == evo.EvolutionConfig()
    assert cfg.sample_rows == evo.DEFAULT_SAMPLE_ROWS == 500
    assert cfg.sample_min_freq == evo.DEFAULT_SAMPLE_MIN_FREQ == 2
    assert cfg.label_batch == evo.DEFAULT_LABEL_BATCH == 32
    assert cfg.label_positive == evo.DEFAULT_LABEL_POSITIVE == 0.7
    assert cfg.train_min_samples == evo.DEFAULT_TRAIN_MIN_SAMPLES == 2000
    assert cfg.general_ratio == evo.DEFAULT_GENERAL_RATIO == 0.05
    assert cfg.baseline_version == ""
    assert cfg.traffic_ratio == evo.DEFAULT_AB_TRAFFIC_RATIO == 0.10
    assert cfg.ab_min_samples == evo.DEFAULT_AB_MIN_SAMPLES == 100
    assert cfg.ab_top_k == evo.DEFAULT_AB_TOP_K == 10
    assert cfg.recall_min == evo.DEFAULT_AB_RECALL_MIN == 0.85
    assert cfg.recall_gain == evo.DEFAULT_AB_RECALL_GAIN == 0.0
    assert cfg.diversity_min == evo.DEFAULT_AB_DIVERSITY_MIN == 0.60
    assert cfg.diversity_gain == evo.DEFAULT_AB_DIVERSITY_GAIN == 0.0


def test_env_key_names_follow_vectordb_prefix_rule():
    """常量名以 AB_ 开头 -> 键名以 VECTORDB_AB_ 开头;否则 VECTORDB_EVO_

    钉住这条命名规则: 运维按前缀批量搜配置, 新增阈值时键名跑偏就等于
    这条阈值在生产上永远调不到。
    """
    assert len(_ENV_KEYS) == 14
    for name, key in vars(evo).items():
        if not (name.endswith("_ENV") and isinstance(key, str)):
            continue
        want = ("VECTORDB_AB_" if name.startswith("AB_")
                else "VECTORDB_EVO_")
        assert key.startswith(want), (name, key)


def test_config_from_env_clamps_ratios_and_hard_caps(monkeypatch):
    """误配不得放大成本: 比例夹 [0,1], 行数/批量/阈值夹到硬上限"""
    monkeypatch.setenv(evo.SAMPLE_ROWS_ENV, "99999999")
    monkeypatch.setenv(evo.SAMPLE_MIN_FREQ_ENV, "0")
    monkeypatch.setenv(evo.LABEL_BATCH_ENV, "-5")
    monkeypatch.setenv(evo.LABEL_POSITIVE_ENV, "3")
    monkeypatch.setenv(evo.TRAIN_MIN_SAMPLES_ENV, "99999999")
    monkeypatch.setenv(evo.GENERAL_RATIO_ENV, "0.9")
    monkeypatch.setenv(evo.AB_TRAFFIC_RATIO_ENV, "5")
    monkeypatch.setenv(evo.AB_MIN_SAMPLES_ENV, "0")
    monkeypatch.setenv(evo.AB_TOP_K_ENV, "9999")
    monkeypatch.setenv(evo.AB_RECALL_MIN_ENV, "-1")
    monkeypatch.setenv(evo.AB_DIVERSITY_GAIN_ENV, "2")
    cfg = evo.config_from_env()
    assert cfg.sample_rows == evo.HARD_SAMPLE_CAP
    assert cfg.sample_min_freq == 1
    assert cfg.label_batch == 1
    assert cfg.label_positive == 1.0
    assert cfg.train_min_samples == evo.HARD_TRAIN_MIN_CAP
    assert cfg.general_ratio == evo.HARD_GENERAL_RATIO_CAP
    assert cfg.traffic_ratio == evo.HARD_TRAFFIC_CAP
    assert cfg.ab_min_samples == 1
    assert cfg.ab_top_k == evo.HARD_TOP_K_CAP
    assert cfg.recall_min == 0.0
    assert cfg.diversity_gain == 1.0


def test_config_from_env_bad_values_fall_back_with_warning(monkeypatch,
                                                            caplog):
    """非法值回退默认 + 告警: 静默回退会让"配了但没生效"无从排查"""
    monkeypatch.setenv(evo.SAMPLE_ROWS_ENV, "abc")
    monkeypatch.setenv(evo.AB_RECALL_MIN_ENV, "not-a-number")
    with caplog.at_level(logging.WARNING):
        cfg = evo.config_from_env()
    assert cfg.sample_rows == evo.DEFAULT_SAMPLE_ROWS
    assert cfg.recall_min == evo.DEFAULT_AB_RECALL_MIN
    assert caplog.text.count("vectordb_evo_bad_env") == 2


def test_env_value_with_surrounding_spaces_is_tolerated(monkeypatch):
    monkeypatch.setenv(evo.SAMPLE_ROWS_ENV, "  7 ")
    monkeypatch.setenv(evo.BASELINE_VERSION_ENV, "  bge-m3  ")
    cfg = evo.config_from_env()
    assert cfg.sample_rows == 7
    assert cfg.baseline_version == MV


def test_resolve_config_prefers_injected_over_env(monkeypatch):
    monkeypatch.setenv(evo.SAMPLE_ROWS_ENV, "7")
    injected = _cfg(sample_rows=3)
    assert evo.ModelEvolutionAgent(config=injected).resolve_config() \
        is injected
    assert evo.ModelEvolutionAgent().resolve_config().sample_rows == 7


def test_vocabulary_constants_are_stable():
    """阶段/动作/结果词表被 Grafana 面板与 .env.example 注释引用,
    改词等于改仪表盘契约 —— 用断言把它钉住。"""
    assert evo.STAGES == ("sample", "teacher_label", "student_train",
                          "ab_test")
    assert evo.STAGES == tuple(getattr(evo, f"STAGE_{n}")
                              for n in ("SAMPLE", "LABEL", "TRAIN", "AB"))
    assert evo.AGENT_NAME == "evolution"
    assert (evo.ACT_PROMOTE, evo.ACT_REJECT, evo.ACT_SKIPPED) == (
        "promote", "reject", "skipped")
    assert (evo.RESULT_OK, evo.RESULT_NOOP, evo.RESULT_BLOCKED,
            evo.RESULT_ERROR, evo.RESULT_EMPTY) == (
        "ok", "noop", "blocked", "error", "empty")
    assert (evo.VARIANT_BASELINE, evo.VARIANT_CANDIDATE) == (
        "baseline", "candidate")
    assert (evo.LABEL_POSITIVE, evo.LABEL_NEGATIVE) == (
        "positive", "negative")
    assert evo.UNKNOWN == -1.0
    assert evo.REASON_UNDETERMINED == "undetermined"


# ============================================================
#  二、采样与分桶纯函数(§5.1 规则1 / 验收标准2 的数学底座)
# ============================================================

_MIXED_ROWS = [
    {"query": "a", "freq": 5, "doc_ids": ["d1", "d1", "d2"]},
    {"query": "b", "freq": 9, "doc_ids": "d3"},
    {"query": "c", "freq": 1},
    {"query": "d", "access_count": 7, "doc_ids": {"k": "v"}},
    {"query": "a", "freq": 4},
    {"query": "  e  ", "freq": 3},
    {"query": "s", "freq": 8, "is_synthetic": True},
    {"query": "", "freq": 8},
    "not-a-dict",
    {"query": 12, "freq": 6, "doc_ids": (None, "", "x")},
]


def test_select_samples_orders_by_freq_then_query_and_truncates():
    """§2.2 步骤①: 取"高频、高价值"的查询-文档对, 排序确定性可复现"""
    picked, excluded = evo.select_samples(
        _MIXED_ROWS, _cfg(sample_rows=3, sample_min_freq=2))
    assert excluded == 1
    assert picked == [
        {"query": "b", "doc_ids": ("d3",), "freq": 9},
        {"query": "d", "doc_ids": (), "freq": 7},
        {"query": "12", "doc_ids": ("x",), "freq": 6},
    ]


def test_select_samples_excludes_synthetic_rows():
    """★ §5.1 规则1: is_synthetic 行绝不进教师标注

    合成数据自我强化闭环的源头就在这里 —— 让模型学自己生成的数据,
    几轮之后线上分布会被彻底带偏且不可逆。
    """
    picked, excluded = evo.select_samples(
        [{"query": "real", "freq": 1},
         {"query": "fake", "freq": 99, "is_synthetic": True}],
        _cfg(sample_rows=10, sample_min_freq=1))
    assert excluded == 1
    assert [p["query"] for p in picked] == ["real"]


def test_select_samples_keeps_higher_freq_duplicate_query():
    picked, _ = evo.select_samples(
        [{"query": "a", "freq": 4, "doc_ids": ["d1"]},
         {"query": "a", "freq": 9, "doc_ids": ["d2"]}],
        _cfg(sample_rows=10, sample_min_freq=1))
    assert picked == [{"query": "a", "doc_ids": ("d2",), "freq": 9}]


def test_select_samples_tie_keeps_first_occurrence():
    """并列频次保留先出现者: 去重判定是"严格大于", 不允许因 dict
    迭代顺序变化而抖动(同一份日志两次采样必须得到同一批样本)"""
    picked, _ = evo.select_samples(
        [{"query": "a", "freq": 5, "doc_ids": ["first"]},
         {"query": "a", "freq": 5, "doc_ids": ["second"]}],
        _cfg(sample_rows=10, sample_min_freq=1))
    assert picked[0]["doc_ids"] == ("first",)


def test_select_samples_min_freq_boundary_is_inclusive():
    picked, _ = evo.select_samples(
        [{"query": "lo", "freq": 2}, {"query": "eq", "freq": 3}],
        _cfg(sample_rows=10, sample_min_freq=3))
    assert [p["query"] for p in picked] == ["eq"]


def test_select_samples_zero_rows_cap_yields_nothing():
    cfg = _cfg(sample_rows=0, sample_min_freq=1)
    assert evo.select_samples([{"query": "a", "freq": 3}], cfg) == ([], 0)
    assert evo.select_samples([], cfg) == ([], 0)


def test_split_traffic_boundaries_and_ratio_accuracy():
    """§4 验收标准2 的"按流量比例分流": 边界确定 + 实际比例贴近配置"""
    queries = [f"q{i}" for i in range(4000)]
    assert not any(evo.split_traffic(q, 0.0) for q in queries)
    assert all(evo.split_traffic(q, 1.0) for q in queries)
    hit10 = sum(1 for q in queries if evo.split_traffic(q, 0.10))
    hit30 = sum(1 for q in queries if evo.split_traffic(q, 0.30))
    assert hit10 == 408
    assert hit30 == 1257
    assert abs(hit10 / 4000 - 0.10) < 0.01
    assert abs(hit30 / 4000 - 0.30) < 0.02


def test_split_traffic_is_stable_and_monotonic():
    """crc32 而非内置 hash(): 跨重启稳定 + 阈值单调(可增量放量)

    ★ 内置 hash() 对 str 加盐, 重启后同一 query 换桶, 上一轮候选桶的
    数据与这一轮不可比; 非单调则从 10% 放量到 30% 时会把部分原候选
    查询踢回基线, 累积的 A/B 结论直接作废。
    """
    queries = [f"q{i}" for i in range(4000)]
    b10 = {q for q in queries if evo.split_traffic(q, 0.10)}
    b30 = {q for q in queries if evo.split_traffic(q, 0.30)}
    assert b10 <= b30
    assert all(evo.split_traffic(q, 0.1) == evo.split_traffic(q, 0.1)
               for q in queries[:50])


def test_split_traffic_negative_ratio_treated_as_zero():
    assert evo.split_traffic("q", -1.0) is False


# ============================================================
#  三、双指标纯函数(召回率 / 多样性 / 均值 / 通用配额)
# ============================================================

_HITS = [{"id": "d1", "cluster_id": "c1"},
         {"id": "d2", "category": "c2"},
         {"id": "d3"}]


def test_result_recall_is_hit_over_relevant():
    assert evo.result_recall(_HITS, ["d1", "d2", "d9"]) == 2 / 3
    assert evo.result_recall(_HITS, ["d1", "d1"]) == 1.0
    assert evo.result_recall([], ["d1"]) == 0.0


def test_result_recall_unknown_when_relevant_empty():
    """相关集为空 -> 不可判定(哨兵), 而不是"0 分"或"满分"

    ★ 记 0 分会让一条脏日志把候选模型的平均召回率拖下水; 记满分则
    等于放行。两种都比"这轮不算"更糟。
    """
    assert evo.result_recall(_HITS, []) == evo.UNKNOWN
    assert evo.result_recall(_HITS, None) == evo.UNKNOWN
    assert evo.result_recall(_HITS, [None, ""]) == evo.UNKNOWN


def test_result_recall_ignores_rows_without_usable_id():
    hits = [{"id": None}, {"id": ""}, "not-a-dict", {"cluster_id": "c"}]
    assert evo.result_recall(hits, ["d1"]) == 0.0


def test_result_diversity_uses_cluster_then_category():
    assert evo.result_diversity(_HITS, 2) == 1.0
    assert evo.result_diversity(_HITS, 3) == 2 / 3


def test_result_diversity_never_falls_back_to_id():
    """★ 回落到 id 会让多样性恒为 1.0, §5 风险4 的闸门被静默绕过。
    宁可返回"不可判定"也不能给出一个假的满分。"""
    assert evo.result_diversity([{"id": "x"}, {"id": "y"}], 3) \
        == evo.UNKNOWN
    assert evo.result_diversity([], 3) == evo.UNKNOWN
    assert evo.result_diversity(None, 3) == evo.UNKNOWN


def test_result_diversity_window_is_top_k_bounded():
    spread = [{"id": f"d{i}", "cluster_id": f"c{i}"} for i in range(10)]
    dup = [{"id": f"d{i}", "cluster_id": "same"} for i in range(10)]
    assert evo.result_diversity(spread, 3) == 1.0
    assert evo.result_diversity(dup, 4) == 0.25
    assert evo.result_diversity(spread, 0) == 1.0     # top_k<=0 收敛到 1


def test_mean_skips_sentinel_and_returns_unknown_when_all_unknown():
    assert evo._mean([-1.0, -1.0]) == evo.UNKNOWN
    assert evo._mean([1.0, -1.0, 0.0]) == 0.5
    assert evo._mean([]) == evo.UNKNOWN


@pytest.mark.parametrize("domain,ratio,expected", [
    (100, 0.05, 6), (20, 0.05, 2), (0, 0.05, 0), (100, 0.0, 0),
    (100, 1.0, 100), (1000, 0.3, 429), (1, 0.5, 1), (-5, 0.05, 0),
])
def test_general_required_formula(domain, ratio, expected):
    """§5 风险4: G >= D * r / (1 - r) —— r 是"通用数据占训练集总量"比"""
    assert evo.general_required(domain, ratio) == expected


def test_general_required_never_underestimates():
    """向上取整必须真的够: G/(D+G) >= r, 且少一条就掉到阈值以下"""
    for domain in (1, 7, 19, 20, 100, 999):
        for ratio in (0.05, 0.1, 0.3):
            need = evo.general_required(domain, ratio)
            assert need / (domain + need) >= ratio - 1e-9
            if need > 1:
                assert (need - 1) / (domain + need - 1) < ratio


# ============================================================
#  四、归一化边界(_score / _clean_query / _doc_ids)
# ============================================================

@pytest.mark.parametrize("raw,expected", [
    (0.5, 0.5), ("0.8", 0.8), (2.0, 1.0), (-3.0, 0.0), (0, 0.0),
    (1, 1.0),
])
def test_score_clamps_parsable_teacher_output(raw, expected):
    assert evo._score(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", [
    None, [], {}, float("nan"), float("inf"), "abc", "timeout",
])
def test_score_marks_unparsable_as_unknown(raw):
    """★ 不可解析的教师打分绝不能当成"低分负样本"喂进训练集 ——
    那会把一次 API 抖动变成有监督的错误信号, 且无法回溯。"""
    assert evo._score(raw) == evo.UNKNOWN
    assert evo._score(raw) < 0.0


@pytest.mark.parametrize("raw,expected", [
    ("  a  ", "a"), (None, ""), ("", ""), (12, "12"), ("\n\t", ""),
])
def test_clean_query_strips_and_stringifies(raw, expected):
    assert evo._clean_query(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    (["a", "a", "b"], ("a", "b")), ("solo", ("solo",)), ("", ()),
    (None, ()), ((None, "", "x"), ("x",)), ({"k": "v"}, ()),
    (7, ()), (b"bytes", ("b'bytes'",)), ([1, 2], ("1", "2")),
])
def test_doc_ids_dedups_and_preserves_order(raw, expected):
    assert evo._doc_ids(raw) == expected


# ============================================================
#  五、A/B 门禁(gate_ab): 双指标同时达标才放行
# ============================================================

_BASE_UNDET = f"{evo.VARIANT_BASELINE}_{evo.REASON_UNDETERMINED}"
_CAND_UNDET = f"{evo.VARIANT_CANDIDATE}_{evo.REASON_UNDETERMINED}"


def test_gate_ab_requires_both_variant_metrics():
    """任一侧没评出指标 -> 直接拒, 不做"缺省当达标"的乐观假设"""
    cfg = _cfg()
    assert evo.gate_ab(cfg, None, None) == (
        False, (evo.REASON_NO_METRICS,))
    assert evo.gate_ab(cfg, _vm(0.9, 0.9), None) == (
        False, (evo.REASON_NO_METRICS,))


def test_gate_ab_short_circuits_on_undetermined_sentinel():
    """哨兵 -1.0 意为"根本没评出来", 必须先短路, 不能拿去比阈值

    否则一次索引故障会让候选的 -1.0 被判成"召回率极差"而误拒。
    """
    cfg = _cfg()
    assert evo.gate_ab(cfg, _vm(evo.UNKNOWN, evo.UNKNOWN),
                       _vm(evo.UNKNOWN, evo.UNKNOWN)) == (
        False, (_BASE_UNDET, _CAND_UNDET))
    assert evo.gate_ab(cfg, _vm(evo.UNKNOWN, 0.9),
                       _vm(0.9, 0.9)) == (False, (_BASE_UNDET,))
    assert evo.gate_ab(cfg, _vm(0.9, 0.9),
                       _vm(0.9, evo.UNKNOWN)) == (False, (_CAND_UNDET,))


def test_gate_ab_passes_at_exact_thresholds():
    """边界: recall_min=0.85 / diversity_min=0.60 恰好相等即放行"""
    assert evo.gate_ab(_cfg(), _vm(0.85, 0.60),
                       _vm(0.85, 0.60)) == (True, ())


@pytest.mark.parametrize("cand,reasons", [
    (_vm(0.84, 0.9), (evo.REASON_RECALL_MIN,)),
    (_vm(0.9, 0.59), (evo.REASON_DIVERSITY_MIN,)),
])
def test_gate_ab_rejects_single_metric_below_min(cand, reasons):
    """★ 验收标准3: 召回率与多样性必须"同时"达标, 缺一即拒"""
    assert evo.gate_ab(_cfg(), _vm(0.5, 0.3), cand) == (False, reasons)


def test_gate_ab_collects_all_four_reasons_without_short_circuit():
    """四条规则全不满足时一次报全, 便于运维定位而非逐轮试错"""
    assert evo.gate_ab(_cfg(), _vm(0.99, 0.99), _vm(0.1, 0.1)) == (
        False, (evo.REASON_RECALL_MIN, evo.REASON_RECALL_GAIN,
                evo.REASON_DIVERSITY_MIN, evo.REASON_DIVERSITY_GAIN))


def test_gate_ab_gain_thresholds_are_configurable():
    """默认 gain=0.0 表示"不退步即可"; 配成 0.05 就要求净提升"""
    cfg = _cfg(recall_gain=0.05, diversity_gain=0.05)
    base = _vm(0.90, 0.90)
    assert evo.gate_ab(cfg, base, _vm(0.92, 0.99)) == (
        False, (evo.REASON_RECALL_GAIN,))
    assert evo.gate_ab(cfg, base, _vm(0.99, 0.92)) == (
        False, (evo.REASON_DIVERSITY_GAIN,))
    assert evo.gate_ab(cfg, base, _vm(0.96, 0.96)) == (True, ())


def test_gate_ab_zero_gain_never_rejects_equal_metrics():
    """gain=0.0 时 x < x + 0.0 恒为 False —— 持平不该被判"无提升" """
    assert evo.gate_ab(_cfg(recall_gain=0.0, diversity_gain=0.0),
                       _vm(0.9, 0.9), _vm(0.9, 0.9)) == (True, ())


def test_gate_ab_rejects_overfit_shape_by_diversity():
    """★ §5 风险4 复现: 召回率满分但多样性掉到 1/3 -> 拒"""
    assert evo.gate_ab(_cfg(), _vm(0.0, 2 / 3),
                       _vm(1.0, 1 / 3, CV)) == (
        False, (evo.REASON_DIVERSITY_MIN, evo.REASON_DIVERSITY_GAIN))


# ============================================================
#  六、教师标注阶段(_label_stage)
# ============================================================

_S1 = [{"query": "q1", "doc_ids": ("d1",), "freq": 3}]


def _label(samples, cfg=None, **hooks):
    return evo.ModelEvolutionAgent(**hooks)._label_stage(
        samples, cfg or _cfg())


def _stage_snap():
    return sorted(cm.vectordb_evo_stage_total.snapshot().items())


def test_label_stage_empty_samples_is_empty_result():
    """空样本先判: 不能把"没数据"误报成"教师挂了" """
    assert _label([], teacher=lambda qs: [0.9] * len(qs)) == (
        [], 0, evo.RESULT_EMPTY)
    assert _stage_snap() == [((evo.STAGE_LABEL, evo.RESULT_EMPTY), 1.0)]


def test_label_stage_without_teacher_hook_is_noop():
    """★ 硬约束: 未注入回调只埋 noop + 告警, 绝不自己拉外部依赖"""
    assert _label(_S1) == ([], 0, evo.RESULT_NOOP)
    assert _stage_snap() == [((evo.STAGE_LABEL, evo.RESULT_NOOP), 1.0)]


def test_label_stage_happy_path_keeps_query_doc_ids_and_freq():
    labeled, errors, result = _label(
        _S1, teacher=lambda qs: [0.9] * len(qs))
    assert errors == 0
    assert result == evo.RESULT_OK
    assert labeled == [_ls("q1", score=0.9, doc_ids=("d1",), freq=3)]
    assert _stage_snap() == [((evo.STAGE_LABEL, evo.RESULT_OK), 1.0)]


@pytest.mark.parametrize("teacher", [
    lambda qs: None,
    lambda qs: [0.9, 0.9],
    lambda qs: ["nan"] * len(qs),
])
def test_label_stage_bad_teacher_output_counts_as_error(teacher):
    """★ 返回 None / 条数对不上 / 不可解析 —— 一律计 error 且不入训练集

    若把 NaN 当 0 分收下, 一次 API 抖动就会变成有监督的错误标签,
    而且事后无法从训练集里回溯剔除。
    """
    labeled, errors, result = _label(_S1, teacher=teacher)
    assert labeled == []
    assert errors == 1
    assert result == evo.RESULT_ERROR
    assert _stage_snap() == [((evo.STAGE_LABEL, evo.RESULT_ERROR), 1.0)]


def test_label_stage_teacher_exception_is_contained():
    """包月 API 抖动只影响本批, 不把整轮进化打崩"""
    def boom(qs):
        raise RuntimeError("教师 API 超时")

    assert _label(_S1, teacher=boom) == ([], 1, evo.RESULT_ERROR)


def test_label_stage_batches_by_label_batch():
    """5 条 / label_batch=2 -> 三批(2+2+1), 全部标注成功"""
    seen = []

    def teacher(qs):
        seen.append(len(qs))
        return [0.9] * len(qs)

    rows = [{"query": f"q{i}", "doc_ids": (), "freq": 3}
            for i in range(5)]
    labeled, errors, result = _label(rows, cfg=_cfg(label_batch=2),
                                     teacher=teacher)
    assert seen == [2, 2, 1]
    assert (len(labeled), errors, result) == (5, 0, evo.RESULT_OK)


def test_label_stage_one_bad_batch_does_not_sink_the_others():
    """中间批被限流 -> errors=1, 其余两批照常产出, 整阶段仍记 ok"""
    calls = []

    def teacher(qs):
        calls.append(len(qs))
        if len(calls) == 2:
            raise RuntimeError("限流")
        return [0.9] * len(qs)

    rows = [{"query": f"q{i}", "doc_ids": (), "freq": 3}
            for i in range(5)]
    labeled, errors, result = _label(rows, cfg=_cfg(label_batch=2),
                                     teacher=teacher)
    assert calls == [2, 2, 1]
    assert (len(labeled), errors, result) == (3, 1, evo.RESULT_OK)


@pytest.mark.parametrize("score,label", [
    (0.7, evo.LABEL_POSITIVE),
    (0.69, evo.LABEL_NEGATIVE),
])
def test_label_positive_threshold_is_inclusive(score, label):
    labeled, _, _ = _label(_S1, teacher=lambda qs: [score] * len(qs))
    assert labeled[0].label == label
    assert labeled[0].score == pytest.approx(score)


def test_label_positive_threshold_is_configurable():
    labeled, _, _ = _label(_S1, cfg=_cfg(label_positive=0.8),
                           teacher=lambda qs: [0.7] * len(qs))
    assert labeled[0].label == evo.LABEL_NEGATIVE


# ============================================================
#  七、学生训练阶段(_train_stage): §5 风险4 的通用数据正则化
# ============================================================

_POS30 = [_ls(f"q{i}") for i in range(30)]
_OK10 = _cfg(train_min_samples=10)


def _train(positives, cfg=None, **hooks):
    return evo.ModelEvolutionAgent(**hooks)._train_stage(
        positives, cfg or _cfg())


def test_train_stage_defers_below_min_samples_without_touching_gpu():
    """样本不够就延后: 绝不为凑一轮去开 AutoDL(开机即真实按量计费)"""
    assert _train(_POS30[:5], train=lambda d, p: CV,
                  general=lambda n: [{}] * n) == (
        "", evo.RESULT_EMPTY, 5, 0)
    assert _stage_snap() == [((evo.STAGE_TRAIN, evo.RESULT_EMPTY), 1.0)]


def test_train_stage_without_train_hook_is_noop():
    """★ 硬约束: 未注入 train 回调只埋 noop, core 层绝不 import autodl_pool"""
    assert _train(_POS30, cfg=_OK10) == (
        "", evo.RESULT_NOOP, 30, 0)
    assert _stage_snap() == [((evo.STAGE_TRAIN, evo.RESULT_NOOP), 1.0)]


def test_train_stage_pads_general_corpus_to_five_percent():
    """★ §5 风险4: 30 条领域样本必须配 2 条通用数据(向上取整)"""
    seen = {}

    def general(n):
        seen["n"] = n
        return [{}] * n

    assert _train(_POS30, cfg=_OK10, train=lambda d, p: CV,
                  general=general) == (CV, evo.RESULT_OK, 30, 2)
    assert seen["n"] == 2 == evo.general_required(30, 0.05)
    assert _stage_snap() == [((evo.STAGE_TRAIN, evo.RESULT_OK), 1.0)]


@pytest.mark.parametrize("hooks,padded", [
    ({"train": lambda d, p: CV}, 0),
    ({"train": lambda d, p: CV, "general": lambda n: [{}]}, 1),
    ({"train": lambda d, p: CV, "general": lambda n: 7}, 0),
])
def test_train_stage_blocks_when_general_corpus_short(hooks, padded):
    """通用语料缺失/不足/类型不对 -> blocked: 宁可不训也不训出过拟合"""
    assert _train(_POS30, cfg=_OK10, **hooks) == (
        "", evo.RESULT_BLOCKED, 30, padded)
    assert _stage_snap() == [((evo.STAGE_TRAIN, evo.RESULT_BLOCKED), 1.0)]


def test_train_stage_general_hook_exception_degrades_to_blocked():
    def boom(n):
        raise RuntimeError("语料库不可达")

    assert _train(_POS30, cfg=_OK10, train=lambda d, p: CV,
                  general=boom) == ("", evo.RESULT_BLOCKED, 30, 0)


def test_train_stage_zero_ratio_skips_padding():
    """general_ratio=0 是显式关闭正则化(仅调试), 不该反过来阻塞训练"""
    assert _train(_POS30,
                  cfg=_cfg(train_min_samples=10, general_ratio=0.0),
                  train=lambda d, p: CV) == (CV, evo.RESULT_OK, 30, 0)


def test_train_stage_train_hook_exception_is_error():
    def boom(d, p):
        raise RuntimeError("AutoDL 余额不足")

    assert _train(_POS30, cfg=_OK10, train=boom,
                  general=lambda n: [{}] * n) == (
        "", evo.RESULT_ERROR, 30, 2)


@pytest.mark.parametrize("version", ["  ", None])
def test_train_stage_blank_version_is_error(version):
    """微调跑完却没拿到 model_version -> error

    空版本号会污染 §3.4 的双版本索引(新 model_version 必然产生新表),
    下游 A/B 也无从区分基线与候选, 故宁可判失败。
    """
    assert _train(_POS30, cfg=_OK10, train=lambda d, p: version,
                  general=lambda n: [{}] * n) == (
        "", evo.RESULT_ERROR, 30, 2)


def test_train_stage_min_samples_boundary_is_inclusive():
    """domain == train_min_samples 恰好够训(10 条配 1 条通用数据)"""
    assert _train(_POS30[:10], cfg=_OK10, train=lambda d, p: CV,
                  general=lambda n: [{}] * n) == (
        CV, evo.RESULT_OK, 10, 1)


def test_train_stage_empty_positives_is_empty_result():
    assert _train([], cfg=_OK10, train=lambda d, p: CV) == (
        "", evo.RESULT_EMPTY, 0, 0)


# ============================================================
#  八、A/B 分流与配对评估(evaluate_ab): 验收标准2 的抓手
# ============================================================

# 400 条真实用户查询 + 1 条脏合成(§5.1 规则3 必须在分流前就剔掉)
_VAL401 = _real_queries(400) + [
    {"query": "脏合成", "doc_ids": ["d1"], "is_synthetic": True}]

# 两侧都不可判定时的 Gauge 期望值(哨兵 -1 也照写, 见本节末尾说明)
_UNK_GAUGE = [((evo.VARIANT_BASELINE,), evo.UNKNOWN),
              ((evo.VARIANT_CANDIDATE,), evo.UNKNOWN)]


def _ab(validation, *, baseline=MV, candidate=CV, cfg=None, **hooks):
    return evo.ModelEvolutionAgent(**hooks).evaluate_ab(
        validation, baseline_version=baseline, candidate_version=candidate,
        config=cfg if cfg is not None else _FULL_CFG)


def _gauge_snap():
    return (sorted(cm.vectordb_ab_recall.snapshot().items()),
            sorted(cm.vectordb_ab_diversity.snapshot().items()))


def _traffic_snap():
    return sorted(cm.vectordb_ab_traffic_total.snapshot().items())


def test_ab_splits_by_traffic_ratio_and_only_evaluates_candidate_bucket():
    """★ 验收标准2: A/B 测试真的按流量比例分流

    候选桶 84 条 = 参与配对评估的部分;基线桶 316 条仍由旧模型正常服务
    (只计数不评估), 二者之和恰为过滤掉合成后的真实条数 400。
    """
    rep = _ab(_VAL401, retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.traffic_ratio == 0.25
    assert rep.bucket_total == 400
    assert rep.bucket_candidate == rep.evaluated == 84
    assert rep.bucket_baseline == 316
    assert rep.synthetic_excluded == 1
    assert rep.passed is True and rep.reasons == ()
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 316.0),
                               ((evo.VARIANT_CANDIDATE,), 84.0)]
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_OK), 1.0)]


def test_ab_measures_both_variants_on_the_same_query_set():
    """§2.2「对比效果」的前提: 基线与候选必须在同一批查询上配对取数

    分开取数的两个指标在统计上不可比, 那样得出的"提升"没有意义。
    """
    seen: dict[str, list] = {}

    def spy(query, version):
        seen.setdefault(version, []).append(query)
        return _retrieve_by(_GOOD_TABLE)(query, version)

    rep = _ab(_VAL401, retrieve=spy)
    assert seen[MV] == seen[CV] and len(seen[CV]) == 84
    assert rep.baseline == evo.VariantMetrics(
        model_version=MV, evaluated=84, recall=0.0, diversity=2 / 3)
    assert rep.candidate == evo.VariantMetrics(
        model_version=CV, evaluated=84, recall=1.0, diversity=1.0,
        synthetic_queries=1)


def test_ab_all_synthetic_validation_is_blocked_not_empty():
    """验证集被合成数据全量污染 -> 判 blocked(护栏拦下), 不做上线决策"""
    rows = [{"query": f"合成-{i}", "is_synthetic": True} for i in range(2)]
    rep = _ab(rows, retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.bucket_total == rep.evaluated == 0
    assert rep.synthetic_excluded == 2
    assert rep.passed is False
    assert rep.reasons == (evo.REASON_SYNTHETIC,)
    assert rep.baseline.synthetic_queries == 0   # 污染计数只记候选侧
    assert rep.candidate.synthetic_queries == 2
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_BLOCKED), 1.0)]
    assert _traffic_snap() == []     # ★ 早退分支不写分流计数
    assert _gauge_snap() == (_UNK_GAUGE, _UNK_GAUGE)


def test_ab_empty_validation_is_empty_result():
    """本轮根本没有验证查询 -> empty(无对象可处置), 与 blocked 区分开"""
    rep = _ab([], retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.reasons == (evo.REASON_INSUFFICIENT,)
    assert rep.bucket_total == rep.synthetic_excluded == 0
    assert rep.passed is False
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_EMPTY), 1.0)]
    assert _traffic_snap() == []


def test_ab_filters_non_dict_and_blank_query_rows():
    rows = _real_queries(60) + ["not-a-dict", {"query": "  "},
                                {"query": None}]
    rep = _ab(rows, retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.bucket_total == 60
    assert rep.bucket_candidate == rep.evaluated == 10
    assert rep.bucket_baseline == 50


def test_ab_accepts_text_key_as_query_alias():
    """A/B 侧同时认 query 与 text(fetch_samples 只认 text)

    直接把日志源喂给 evaluate_ab 是合法用法(evaluate 在 validation=None
    时就这么做), 两个键都得认, 否则整轮会被判成"无真实验证查询"。
    """
    rows = [{"text": f"日志行查询-{i}", "doc_ids": [f"d{i}"]}
            for i in range(60)]
    rep = _ab(rows, retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.bucket_total == 60 and rep.evaluated > 0


def test_ab_below_min_samples_stays_undetermined_but_still_counts_traffic():
    """样本不足时双指标保持哨兵 -1: 宁可标"不可判定"也不给假结论

    ★ 分流计数照写(分流本身已经发生), 但 stage result 是 empty 而非
    blocked —— 这是"没数据"而不是"护栏拦下"。
    """
    rep = _ab(_real_queries(10), cfg=_cfg(),
              retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.bucket_total == 10
    assert rep.bucket_candidate == rep.evaluated == 1
    assert rep.bucket_baseline == 9
    assert rep.passed is False
    assert rep.reasons == (evo.REASON_INSUFFICIENT, _BASE_UNDET, _CAND_UNDET)
    assert rep.baseline == evo.VariantMetrics(model_version=MV)
    assert rep.candidate.model_version == CV
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_EMPTY), 1.0)]
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 9.0),
                               ((evo.VARIANT_CANDIDATE,), 1.0)]
    assert _gauge_snap() == (_UNK_GAUGE, _UNK_GAUGE)


def test_ab_unknown_candidate_version_is_undetermined_not_rejected():
    """候选版本查不到任何命中 -> 判不可判定, 而不是判它"效果差" """
    rep = _ab(_VAL401, candidate="unknown-version",
              retrieve=_retrieve_by({MV: _base_hits}))
    assert rep.reasons == (_CAND_UNDET,)     # ★ undetermined 会短路
    assert rep.candidate.model_version == "unknown-version"
    assert rep.candidate.evaluated == 84
    assert rep.candidate.recall == 0.0
    assert rep.candidate.diversity == evo.UNKNOWN
    assert rep.passed is False
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_BLOCKED), 1.0)]


def test_ab_missing_baseline_version_is_undetermined():
    rep = _ab(_VAL401, baseline="", retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.reasons == (_BASE_UNDET,)
    assert rep.baseline == evo.VariantMetrics(model_version="")
    assert rep.baseline.evaluated == 0
    assert rep.passed is False


def test_ab_retrieve_exception_degrades_to_undetermined_not_crash():
    """单条检索失败只跳过该条: 不让一次 503 废掉整轮评估"""
    def boom(query, version):
        raise RuntimeError("检索服务 503")

    rep = _ab(_VAL401, retrieve=boom)
    assert rep.evaluated == 84       # 分流照做, 只是每条都取不到数
    assert rep.baseline.recall == evo.UNKNOWN
    assert rep.passed is False
    assert rep.reasons == (_BASE_UNDET, _CAND_UNDET)
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_BLOCKED), 1.0)]


def test_ab_without_retrieve_hook_is_noop_and_never_touches_lancedb():
    """★ 硬约束: 未注入检索回调只埋不可判定, 绝不自己去查库"""
    rep = _ab(_VAL401)
    assert rep.baseline.evaluated == 0
    assert rep.baseline.recall == evo.UNKNOWN
    assert rep.evaluated == 84
    assert rep.passed is False


def test_ab_zero_traffic_ratio_routes_everything_to_baseline():
    """traffic_ratio=0 是显式关闭放量(灰度回退开关), 不该报错"""
    rep = _ab(_VAL401, cfg=_cfg(traffic_ratio=0.0, ab_min_samples=1,
                                ab_top_k=3),
              retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.bucket_candidate == rep.evaluated == 0
    assert rep.bucket_baseline == 400
    assert rep.reasons[0] == evo.REASON_INSUFFICIENT
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 400.0)]


def test_write_ab_gauges_is_static_and_writes_sentinel_too():
    """哨兵 -1 也照写: 不写会让面板停在上一轮的旧值, 那比"不可判定"更危险"""
    evo.ModelEvolutionAgent._write_ab_gauges(_vm(0.9, 0.7), _vm(0.95, 0.8))
    recall, diversity = _gauge_snap()
    assert recall == [((evo.VARIANT_BASELINE,), 0.9),
                      ((evo.VARIANT_CANDIDATE,), 0.95)]
    assert diversity == [((evo.VARIANT_BASELINE,), 0.7),
                         ((evo.VARIANT_CANDIDATE,), 0.8)]
    evo.ModelEvolutionAgent._write_ab_gauges(
        evo.VariantMetrics(model_version=MV),
        evo.VariantMetrics(model_version=CV))
    assert _gauge_snap() == (_UNK_GAUGE, _UNK_GAUGE)


# ============================================================
#  九、默认取数路径(resolve_config / fetch_samples / fetch_baseline)
#      未注入回调时 Agent 自己去哪儿拿数据: 日志表 + model_version
# ============================================================

_ROWS = [
    {"id": "r1", "text": "查询甲", "access_count": 4, "is_synthetic": False},
    {"id": None, "text": "查询乙", "access_count": 0},
    {"id": "r3", "text": "", "access_count": 9},
    {"id": "r4", "text": "查询丙"},
]


def _use_store(monkeypatch, store):
    """fetch_* 内部是函数级 import get_store, 打在 store 模块上才拦得住"""
    monkeypatch.setattr(vs, "get_store", lambda: store)


def _boom_store(monkeypatch, exc):
    def get_store():
        raise exc

    monkeypatch.setattr(vs, "get_store", get_store)


def test_resolve_config_returns_injected_config_or_env():
    cfg = _cfg(sample_rows=7)
    assert evo.ModelEvolutionAgent(config=cfg).resolve_config() is cfg
    assert evo.ModelEvolutionAgent().resolve_config() == evo.EvolutionConfig()


def test_fetch_samples_maps_store_rows_to_agent_shape(monkeypatch):
    """★ 只认 text 键; id 缺失 -> doc_ids 空; 计数与合成标记缺省补 0/False"""
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))
    assert evo.ModelEvolutionAgent().fetch_samples() == [
        {"query": "查询甲", "doc_ids": ("r1",), "freq": 4,
         "is_synthetic": False},
        {"query": "查询乙", "doc_ids": (), "freq": 0, "is_synthetic": False},
        {"query": "", "doc_ids": ("r3",), "freq": 9, "is_synthetic": False},
        {"query": "查询丙", "doc_ids": ("r4",), "freq": 0,
         "is_synthetic": False},
    ]


def test_injected_samples_hook_wins_over_store(monkeypatch):
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))
    got = evo.ModelEvolutionAgent(
        samples=lambda: [{"query": "z", "freq": 9}]).fetch_samples()
    assert got == [{"query": "z", "freq": 9}]


def test_samples_hook_returning_none_degrades_to_empty(monkeypatch):
    """回调返回 None 是「这轮没数据」, 不是「去查库」—— 不许 fall through"""
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))
    assert evo.ModelEvolutionAgent(samples=lambda: None).fetch_samples() == []


def test_fetch_samples_store_exception_propagates(monkeypatch):
    """取数炸了不在这里吞: 吞了会让上层误判成「零样本的正常轮」"""
    _boom_store(monkeypatch, RuntimeError("lancedb 未挂载"))
    with pytest.raises(RuntimeError, match="lancedb"):
        evo.ModelEvolutionAgent().fetch_samples()


def test_fetch_baseline_prefers_store_model_version(monkeypatch):
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))
    assert evo.ModelEvolutionAgent().fetch_baseline() == MV


def test_fetch_baseline_hook_wins_and_is_stripped(monkeypatch):
    _use_store(monkeypatch, _FakeStore(_ROWS, "store-version"))
    got = evo.ModelEvolutionAgent(baseline=lambda: "  cb  ").fetch_baseline()
    assert got == "cb"


def test_fetch_baseline_blank_hook_does_not_fall_through(monkeypatch):
    """★ 易错点: 回调返回空白串是「线上没有基线版本」的明确答复, strip
    后直接返回空, 不再退回 store —— 退回会拿错版本去做 A/B 对照"""
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))
    agent = evo.ModelEvolutionAgent(baseline=lambda: "   ")
    assert agent.fetch_baseline() == ""


def test_fetch_baseline_hook_exception_falls_through_to_store(
        monkeypatch, caplog):
    """只有抛异常才算回调不可用, 此时退回 store 并留痕"""
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))

    def boom():
        raise RuntimeError("配置中心超时")

    with caplog.at_level(logging.WARNING):
        got = evo.ModelEvolutionAgent(baseline=boom).fetch_baseline()
    assert got == MV
    assert "vectordb_evo_baseline_error" in caplog.text


def test_fetch_baseline_config_beats_store(monkeypatch):
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))
    agent = evo.ModelEvolutionAgent(config=_cfg(baseline_version="from-env"))
    assert agent.fetch_baseline() == "from-env"


def test_fetch_baseline_reads_env_each_round(monkeypatch):
    """阈值热调: 每轮重读 env 且不缓存 —— 改完不必重启进程"""
    _use_store(monkeypatch, _FakeStore(_ROWS, MV))
    agent = evo.ModelEvolutionAgent()
    monkeypatch.setenv(evo.BASELINE_VERSION_ENV, "v-first")
    assert agent.fetch_baseline() == "v-first"
    monkeypatch.setenv(evo.BASELINE_VERSION_ENV, "v-second")
    assert agent.fetch_baseline() == "v-second"


def test_fetch_baseline_without_model_version_is_empty(monkeypatch):
    _use_store(monkeypatch, object())
    assert evo.ModelEvolutionAgent().fetch_baseline() == ""


def test_fetch_baseline_store_exception_is_swallowed(monkeypatch, caplog):
    """基线取不到只降级成空串: A/B 自会判 undetermined, 不该炸整轮"""
    _boom_store(monkeypatch, RuntimeError("库只读挂载失败"))
    with caplog.at_level(logging.WARNING):
        got = evo.ModelEvolutionAgent().fetch_baseline()
    assert got == ""
    assert "vectordb_evo_baseline_store_error" in caplog.text


# ============================================================
#  十、四步闭环编排(evaluate / apply / _fire / run_cycle)
#      evaluate 只评不落, apply 只落不评, run_cycle 才是「一轮」
# ============================================================

def _action_snap():
    return sorted(cm.vectordb_agent_action_total.snapshot().items())


def _run_snap():
    return sorted(cm.vectordb_agent_runs_total.snapshot().items())


def test_run_cycle_signature_has_no_config_parameter():
    """★ docstring 点名的坑: run_cycle 只吃 source/validation, 阈值必须经
    构造器 config= 或 env 注入。写成 run_cycle(config=…) 直接 TypeError,
    而忘了写只会静默回落 env 默认 train_min_samples=2000 —— 于是每轮都
    deferred 且看不出原因。把签名钉死, 让它既改不了也忘不掉。"""
    params = inspect.signature(evo.ModelEvolutionAgent.run_cycle).parameters
    assert list(params) == ["self", "source", "validation"]
    assert params["source"].kind is inspect.Parameter.KEYWORD_ONLY
    # 只有 evaluate / evaluate_ab 收 config
    assert "config" in inspect.signature(
        evo.ModelEvolutionAgent.evaluate).parameters
    assert "config" in inspect.signature(
        evo.ModelEvolutionAgent.evaluate_ab).parameters


def test_evaluate_runs_four_stages_and_records_no_action():
    rec = _Recorder()
    rep = rec.agent(cfg=_FULL_CFG).evaluate(_SRC, validation=_VAL401)
    assert (rep.total, rep.sampled, rep.synthetic_excluded) == (31, 30, 1)
    assert (rep.labeled, rep.positives, rep.label_errors) == (30, 30, 0)
    assert (rep.general_required, rep.general_padded) == (2, 2)
    assert (rep.train_result, rep.train_samples) == (evo.RESULT_OK, 30)
    assert rep.candidate_version == CV
    assert rep.baseline_version == MV
    assert rep.config is _FULL_CFG
    assert rep.reasons == ()
    assert rep.ab.passed is True
    # ★ evaluate 是「只评不落」: 不 promote、不计时、不记 action/runs
    assert rep.promoted_version == ""
    assert rep.elapsed_seconds == 0.0
    assert rec.promote == [] and rec.reject == []
    assert _action_snap() == [] and _run_snap() == []


def test_evaluate_without_validation_falls_back_to_log_source():
    """★ 不传 validation 就拿训练日志自评(会高估召回率), 所以调度侧必须
    显式传一批与训练集不重叠的真实查询 —— 这里钉住回落行为本身: 30 条
    远不够 ab_min_samples=50, 于是判 insufficient 而不是给出虚高结论"""
    rep = _Recorder().agent(cfg=_FULL_CFG).evaluate(_SRC)
    assert rep.ab.bucket_total == 30
    assert rep.ab.reasons == (evo.REASON_INSUFFICIENT,
                              _BASE_UNDET, _CAND_UNDET)
    assert rep.ab.passed is False


def test_evaluate_overfit_candidate_is_not_promoted():
    """§5 风险4: 召回率满分但结果挤在同一个簇 -> 多样性拦下"""
    rec = _Recorder(table=_OVERFIT_TABLE)
    agent = rec.agent(cfg=_FULL_CFG)
    rep = agent.evaluate(_SRC, validation=_VAL401)
    assert rep.ab.candidate.recall == 1.0
    assert rep.ab.candidate.diversity < rep.ab.baseline.diversity
    assert rep.ab.passed is False
    assert rep.reasons == (evo.REASON_DIVERSITY_MIN, evo.REASON_DIVERSITY_GAIN)
    assert rec.promote == [] and rec.reject == []       # evaluate 不落地
    assert agent.apply(rep) == [(evo.ACT_REJECT, evo.RESULT_OK)]
    assert rec.reject == [(CV, list(rep.reasons))]
    assert _action_snap() == [((evo.ACT_REJECT, evo.RESULT_OK), 1.0)]


def test_apply_error_report_skips_everything():
    rep = evo.EvolutionReport(error="Boom: x")
    got = _Recorder().agent().apply(rep)
    assert got == [(evo.ACT_SKIPPED, evo.RESULT_ERROR)]


def test_apply_without_candidate_maps_train_result_to_skipped():
    """★ 没有候选版本时, skipped 的 result 要如实反映上一阶段为什么没
    产出: blocked/noop/error 原样透传, 其余(含空串与 ok)统一记 empty。
    全记成 empty 会让「护栏拦下」和「样本不够」在面板上无法区分。"""
    agent = _Recorder().agent()
    for train_result, want in (
            (evo.RESULT_BLOCKED, evo.RESULT_BLOCKED),
            (evo.RESULT_NOOP, evo.RESULT_NOOP),
            (evo.RESULT_ERROR, evo.RESULT_ERROR),
            (evo.RESULT_OK, evo.RESULT_EMPTY),
            ("", evo.RESULT_EMPTY)):
        reset_metrics()
        rep = evo.EvolutionReport(train_result=train_result)
        assert agent.apply(rep) == [(evo.ACT_SKIPPED, want)], train_result
        assert _action_snap() == [((evo.ACT_SKIPPED, want), 1.0)]


def test_apply_candidate_without_ab_is_skipped_empty():
    rep = evo.EvolutionReport(candidate_version=CV, ab=None)
    got = _Recorder().agent().apply(rep)
    assert got == [(evo.ACT_SKIPPED, evo.RESULT_EMPTY)]


def test_fire_promote_without_callback_is_noop():
    """全包纪律: 未注入 promote 回调只告警不落地, 绝不偷偷改线上版本"""
    rec = _Recorder()
    agent = rec.agent(cfg=_FULL_CFG, promote=None)
    rep = agent.evaluate(_SRC, validation=_VAL401)
    assert rep.ab.passed is True
    assert agent.apply(rep) == [(evo.ACT_PROMOTE, evo.RESULT_NOOP)]
    assert rec.promote == []
    assert _action_snap() == [((evo.ACT_PROMOTE, evo.RESULT_NOOP), 1.0)]


def test_fire_swallows_promote_exception_and_marks_error():
    """★ 单动作失败不中断整轮: 回调抛异常只记 result=error + 告警"""
    def boom(_version):
        raise RuntimeError("模型仓库 500")

    rec = _Recorder()
    agent = rec.agent(cfg=_FULL_CFG, promote=boom)
    rep = agent.evaluate(_SRC, validation=_VAL401)
    assert agent.apply(rep) == [(evo.ACT_PROMOTE, evo.RESULT_ERROR)]
    assert rec.promote == []


def test_fire_swallows_reject_exception_and_marks_error():
    def boom(_version, _reasons):
        raise RuntimeError("归档失败")

    rec = _Recorder(table=_OVERFIT_TABLE)
    agent = rec.agent(cfg=_FULL_CFG, reject=boom)
    rep = agent.evaluate(_SRC, validation=_VAL401)
    assert agent.apply(rep) == [(evo.ACT_REJECT, evo.RESULT_ERROR)]
    assert rec.reject == []


def test_run_cycle_promotes_and_counts_a_successful_round():
    rec = _Recorder()
    rep = rec.agent(cfg=_FULL_CFG).run_cycle(source=_SRC, validation=_VAL401)
    assert rep.promoted_version == CV
    assert rep.ab.bucket_total == 400        # validation 确实透传给了 A/B
    assert rep.error == ""
    assert rep.config is _FULL_CFG
    assert rep.elapsed_seconds >= 0.0        # 只有 run_cycle 计时
    assert rec.promote == [CV] and rec.reject == []
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0)]
    assert _action_snap() == [((evo.ACT_PROMOTE, evo.RESULT_OK), 1.0)]
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_OK), 1.0),
                             ((evo.STAGE_SAMPLE, evo.RESULT_OK), 1.0),
                             ((evo.STAGE_TRAIN, evo.RESULT_OK), 1.0),
                             ((evo.STAGE_LABEL, evo.RESULT_OK), 1.0)]


def test_run_cycle_overfit_keeps_old_version_and_rejects():
    rec = _Recorder(table=_OVERFIT_TABLE)
    rep = rec.agent(cfg=_FULL_CFG).run_cycle(source=_SRC, validation=_VAL401)
    assert rep.promoted_version == ""        # ★ noop/reject 都不算上线
    assert rep.reasons == (evo.REASON_DIVERSITY_MIN, evo.REASON_DIVERSITY_GAIN)
    assert rec.promote == []
    assert rec.reject == [(CV, list(rep.reasons))]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0)]
    assert _action_snap() == [((evo.ACT_REJECT, evo.RESULT_OK), 1.0)]


def test_run_cycle_without_callbacks_is_a_clean_noop_round():
    """只注 samples/baseline: 没教师没训练 -> 无候选 -> skipped/empty,
    但整轮必须记 ok(调度循环不许因缺回调而报错), 且全程不碰 lancedb"""
    agent = evo.ModelEvolutionAgent(samples=lambda: list(_SRC),
                                    baseline=lambda: MV, config=_FULL_CFG)
    rep = agent.run_cycle()
    assert rep.baseline_version == MV
    assert rep.candidate_version == ""
    assert rep.train_result == evo.RESULT_EMPTY
    assert rep.reasons == (evo.REASON_NO_CANDIDATE,)
    assert rep.promoted_version == ""
    assert rep.ab is None
    assert _stage_snap() == [((evo.STAGE_SAMPLE, evo.RESULT_OK), 1.0),
                             ((evo.STAGE_TRAIN, evo.RESULT_EMPTY), 1.0),
                             ((evo.STAGE_LABEL, evo.RESULT_NOOP), 1.0)]
    assert _action_snap() == [((evo.ACT_SKIPPED, evo.RESULT_EMPTY), 1.0)]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0)]


def test_run_cycle_swallows_exception_and_counts_error_run():
    """★ Agent 必须自吞异常: 调度循环不可因单轮失败退出(§2.2 可用性底线),
    崩了只能靠 vectordb_agent_runs_total{result="error"} 反查"""
    def boom():
        raise RuntimeError("取数炸了")

    rep = evo.ModelEvolutionAgent(samples=boom, config=_FULL_CFG).run_cycle()
    assert rep.error == "RuntimeError: 取数炸了"
    assert rep.candidate_version == ""
    assert rep.config is None                # 异常路径不回填 config
    assert rep.elapsed_seconds >= 0.0
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_ERROR), 1.0)]
    assert _action_snap() == []


def test_promote_log_states_that_old_version_is_kept_for_rollback(caplog):
    """§5 风险2: 上线日志必须写明旧版本保留可一键回滚, 否则出事没人敢退"""
    rec = _Recorder()
    agent = rec.agent(cfg=_FULL_CFG)
    rep = agent.evaluate(_SRC, validation=_VAL401)
    with caplog.at_level(logging.INFO):
        agent.apply(rep)
    assert "vectordb_evo_promote" in caplog.text
    assert "回滚" in caplog.text
    assert MV in caplog.text


def test_reject_log_carries_reasons(caplog):
    rec = _Recorder(table=_OVERFIT_TABLE)
    agent = rec.agent(cfg=_FULL_CFG)
    rep = agent.evaluate(_SRC, validation=_VAL401)
    with caplog.at_level(logging.INFO):
        agent.apply(rep)
    assert "vectordb_evo_reject" in caplog.text
    assert evo.REASON_DIVERSITY_MIN in caplog.text


# ============================================================
#  十一、指标注册与渲染(阶段三新增 4 个指标的可观测性)
# ============================================================

_NEW_METRICS = ("app_vectordb_evo_stage_total",
                "app_vectordb_ab_traffic_total",
                "app_vectordb_ab_recall", "app_vectordb_ab_diversity")


def _lines() -> list[str]:
    return metrics_text().splitlines()


def _data_lines(lines, name):
    return [x for x in lines if x.startswith(name + "{")]


def test_headers_render_even_before_the_first_evolution_round():
    """空态也要渲染 # HELP/# TYPE 头, 否则面板在首轮之前查不到指标名

    Prometheus 靠 # TYPE 行发现指标; 若指标名只在跑过一轮后才出现,
    新部署的 Grafana 面板会一直显示 no data 而不是 0, 无法区分
    "还没跑过" 和 "面板配错了"。
    """
    lines = _lines()
    kinds = {"app_vectordb_evo_stage_total": "counter",
             "app_vectordb_ab_traffic_total": "counter",
             "app_vectordb_ab_recall": "gauge",
             "app_vectordb_ab_diversity": "gauge"}
    assert sorted(kinds) == sorted(_NEW_METRICS)
    for name in _NEW_METRICS:
        assert f"# TYPE {name} {kinds[name]}" in lines, name
        assert _data_lines(lines, name) == [], name


def test_help_texts_explain_what_each_metric_is_for():
    lines = _lines()
    assert ("# HELP app_vectordb_evo_stage_total "
            "向量库进化流水线阶段计数") in lines
    assert ("# HELP app_vectordb_ab_traffic_total "
            "向量库 A/B 分流查询数") in lines
    assert "# HELP app_vectordb_ab_recall 向量库 A/B 召回率" in lines
    assert ("# HELP app_vectordb_ab_diversity "
            "向量库 A/B 结果多样性") in lines


def test_label_names_are_pinned():
    """标签名一旦上线就是契约: 改名会让既有面板与告警规则同时失效"""
    assert cm.vectordb_evo_stage_total.label_names == ("stage", "result")
    assert cm.vectordb_ab_traffic_total.label_names == ("variant",)
    assert cm.vectordb_ab_recall.label_names == ("variant",)
    assert cm.vectordb_ab_diversity.label_names == ("variant",)
    for name, metric in (("app_vectordb_evo_stage_total",
                          cm.vectordb_evo_stage_total),
                         ("app_vectordb_ab_traffic_total",
                          cm.vectordb_ab_traffic_total),
                         ("app_vectordb_ab_recall", cm.vectordb_ab_recall),
                         ("app_vectordb_ab_diversity",
                          cm.vectordb_ab_diversity)):
        assert metric.name == name


def test_counter_inc_with_zero_amount_creates_no_series():
    """inc(..., 0) 必须是 no-op: 否则空标签维度会凭空多出一条 0 值曲线"""
    cm.vectordb_evo_stage_total.inc({"stage": evo.STAGE_SAMPLE,
                                     "result": evo.RESULT_OK}, 0)
    cm.vectordb_ab_traffic_total.inc({"variant": evo.VARIANT_BASELINE}, 0)
    assert cm.vectordb_evo_stage_total.snapshot() == {}
    assert cm.vectordb_ab_traffic_total.snapshot() == {}


def test_gauge_set_overwrites_instead_of_accumulating():
    """Gauge 语义 = 覆盖: 每轮 A/B 结果都要顶掉上一轮, 不能累加"""
    cm.vectordb_ab_recall.set(0.5, {"variant": evo.VARIANT_BASELINE})
    cm.vectordb_ab_recall.set(0.9, {"variant": evo.VARIANT_BASELINE})
    assert cm.vectordb_ab_recall.snapshot() == {
        (evo.VARIANT_BASELINE,): 0.9}


def test_gauge_renders_the_sentinel_for_undetermined_variants():
    """★ 哨兵 -1.0 照写(不跳过), 面板侧过滤 < 0 的点即可

    跳过写入会让面板停在上一轮的旧值 —— 那比 no data 更危险, 因为它
    看起来像"这轮也达标了"。
    """
    cm.vectordb_ab_recall.set(evo.UNKNOWN, {"variant": evo.VARIANT_BASELINE})
    assert (f'app_vectordb_ab_recall{{variant="{evo.VARIANT_BASELINE}"}} '
            f"{evo.UNKNOWN}") in _lines()


def test_reset_metrics_clears_all_four_new_metrics():
    for metric, labels in ((cm.vectordb_evo_stage_total,
                            {"stage": evo.STAGE_AB, "result": "ok"}),
                           (cm.vectordb_ab_traffic_total,
                            {"variant": evo.VARIANT_CANDIDATE})):
        metric.inc(labels)
    cm.vectordb_ab_recall.set(1.0, {"variant": evo.VARIANT_CANDIDATE})
    cm.vectordb_ab_diversity.set(1.0, {"variant": evo.VARIANT_CANDIDATE})
    assert all(m.snapshot() for m in (cm.vectordb_evo_stage_total,
                                      cm.vectordb_ab_traffic_total,
                                      cm.vectordb_ab_recall,
                                      cm.vectordb_ab_diversity))
    reset_metrics()
    assert all(m.snapshot() == {} for m in (cm.vectordb_evo_stage_total,
                                            cm.vectordb_ab_traffic_total,
                                            cm.vectordb_ab_recall,
                                            cm.vectordb_ab_diversity))


def test_traffic_counter_matches_ab_report_buckets():
    """★ 验收标准2 的可观测面: 计数器两侧之比就是实际分流比

    面板上 baseline/candidate 两条曲线的比值应约等于
    VECTORDB_AB_TRAFFIC_RATIO; 偏差过大说明哈希分桶不均, 必须能查。
    """
    rep = _ab(_VAL401, retrieve=_retrieve_by(_GOOD_TABLE))
    snap = dict(_traffic_snap())
    assert snap[(evo.VARIANT_BASELINE,)] == rep.bucket_baseline == 316.0
    assert snap[(evo.VARIANT_CANDIDATE,)] == rep.bucket_candidate == 84.0
    assert rep.bucket_total == 400


def test_full_round_renders_stage_action_and_run_lines():
    """一轮完整闭环后, /metrics 应能直接读出四步全绿 + 已上线"""
    rec = _Recorder()
    rep = rec.agent(cfg=_FULL_CFG).run_cycle(source=_SRC, validation=_VAL401)
    ab = rep.ab
    assert ab is not None and ab.passed is True
    assert rep.promoted_version == CV
    lines = _lines()
    for stage in evo.STAGES:
        assert (f'app_vectordb_evo_stage_total{{stage="{stage}",'
                f'result="{evo.RESULT_OK}"}} 1.0') in lines, stage
    assert ('app_vectordb_ab_traffic_total{variant="baseline"} 316.0'
            in lines)
    assert ('app_vectordb_ab_traffic_total{variant="candidate"} 84.0'
            in lines)
    assert (f'app_vectordb_ab_recall{{variant="{evo.VARIANT_CANDIDATE}"}} '
            f"{ab.candidate.recall}") in lines
    assert (f'app_vectordb_ab_diversity'
            f'{{variant="{evo.VARIANT_BASELINE}"}} '
            f"{ab.baseline.diversity}") in lines
    assert ('app_vectordb_agent_action_total{action="promote",'
            'result="ok"} 1.0') in lines
    assert ('app_vectordb_agent_runs_total{agent="evolution",'
            'result="ok"} 1.0') in lines


def test_counters_accumulate_across_rounds():
    """计数器是累计量: 连跑两轮应看到 2.0, 而不是被第二轮覆盖成 1.0"""
    agent = _Recorder().agent(cfg=_FULL_CFG)
    agent.run_cycle(source=_SRC, validation=_VAL401)
    agent.run_cycle(source=_SRC, validation=_VAL401)
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_OK), 2.0),
                             ((evo.STAGE_SAMPLE, evo.RESULT_OK), 2.0),
                             ((evo.STAGE_TRAIN, evo.RESULT_OK), 2.0),
                             ((evo.STAGE_LABEL, evo.RESULT_OK), 2.0)]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 2.0)]
    assert _action_snap() == [((evo.ACT_PROMOTE, evo.RESULT_OK), 2.0)]


def test_undetermined_round_writes_sentinels_and_no_traffic():
    """验证集全是合成数据时: 双指标写哨兵、分流计数器一条不写、阶段记 blocked

    没有真实查询就没有分流, 记 0 会让面板算出"分流比 = 0"这种假结论。
    """
    synthetic = [{"query": f"合成-{i}", "doc_ids": ["d"],
                  "is_synthetic": True} for i in range(2)]
    rep = _ab(synthetic, retrieve=_retrieve_by(_GOOD_TABLE))
    assert rep.reasons == (evo.REASON_SYNTHETIC,)
    assert rep.bucket_total == 0 and rep.evaluated == 0
    assert _traffic_snap() == []
    assert _gauge_snap() == (_UNK_GAUGE, _UNK_GAUGE)
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_BLOCKED), 1.0)]


# ============================================================
#  十二、硬约束闸门(AST 白名单 / 分桶可复现 / 导出面 / hook 契约)
# ============================================================

# ★ 与 test_vectordb_p2.py 第十节同源但独立成表: p2 钉的是阶段二那两个
#   Agent, 本表钉的是阶段三新增的 evolution_agent 与改造后的调度器。
#   两份表刻意不互相 import —— 任一文件单独跑都必须能自己亮红灯。
_IMPORT_WHITELIST = {
    # zlib 是刻意的: crc32 做确定性 A/B 分桶(见下面那条用例)
    evo: {"__future__", "collections.abc", "core.metrics", "dataclasses",
          "logging", "math", "os", "time", "zlib",
          "core.vectordb.store"},
    sched: {"asyncio", "datetime", "logging", "os", "typing",
            "core.vectordb.agents.evolution_agent",
            "core.vectordb.agents.orchestrator",
            "core.vectordb.agents.quality_agent", "services.hrm81_service"},
}

# 代码节点里绝不允许出现的名字(docstring 里的说明文字是 Constant, 不计)
_BANNED_IDS = {
    "AutoDLPool", "autodl_pool", "pool", "compute", "acquire", "release",
    "adh_power", "paramiko", "subprocess", "socket", "urllib", "requests",
    "httpx",
}

_VOCAB_PREFIXES = ("REASON_", "RESULT_", "STAGE_", "ACT_", "VARIANT_")


def _imports(mod) -> set[str]:
    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def _code_ids(mod) -> set[str]:
    """收集模块源码里的全部标识符与属性名(跳过字符串常量)"""
    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    ids: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            ids.add(node.id)
        elif isinstance(node, ast.Attribute):
            ids.add(node.attr)
    return ids


@pytest.mark.parametrize("mod", [evo, sched])
def test_imports_stay_within_whitelist(mod):
    got = _imports(mod)
    assert got <= _IMPORT_WHITELIST[mod], got - _IMPORT_WHITELIST[mod]


@pytest.mark.parametrize("mod", [evo, sched])
def test_never_touches_gpu_pool(mod):
    """★ 硬约束: 进化 Agent 只做「判定 + 请求」, 绝不 import autodl_pool

    微调确实要开机, 但开机必须由外部注入的 train 回调完成。Agent 自己
    把池子拉进 import 图, 一轮定时体检就可能真实开机并按量计费。
    """
    assert not (_code_ids(mod) & _BANNED_IDS)


def test_ab_bucketing_uses_crc32_and_never_builtin_hash():
    """split_traffic 只许用 zlib.crc32

    内置 hash() 受 PYTHONHASHSEED 影响: 同一 query 重启后就换桶, 用户会
    在两个模型间反复横跳, A/B 对照彻底失去可比性(验收标准 2 的地基)。
    """
    src = Path(evo.__file__).read_text(encoding="utf-8")
    assert "zlib.crc32(" in src
    fn = next(n for n in ast.parse(src).body
              if isinstance(n, ast.FunctionDef)
              and n.name == "split_traffic")
    # callee 名: Name 形式(int/round)与 Attribute 形式(zlib.crc32/str.encode)
    # 都要收 —— 只收 Name 会把 zlib.crc32 整个漏掉, 断言恒假。
    calls: list[str] = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            calls.append(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            calls.append(node.func.attr)
    assert "crc32" in calls, calls
    assert "hash" not in calls, calls


def test_all_evo_env_keys_are_documented():
    """14 个 *_ENV 常量必须逐个出现在 .env.example(防漏配)"""
    text = (Path(__file__).parent / ".env.example").read_text("utf-8")
    assert len(_ENV_KEYS) == 14, _ENV_KEYS
    for key in _ENV_KEYS:
        assert key in text, key


def test_metrics_text_exposes_evolution_observability():
    """.env.example「七之四」节登记的四个阶段三指标必须真的渲染出来"""
    text = metrics_text()
    for name in _NEW_METRICS:
        assert f"# TYPE {name} " in text, name
        assert f"# HELP {name} " in text, name


def test_exported_surface_covers_every_vocabulary_constant():
    """词表常量必须全部导出

    调度器与 Grafana 面板都要按字面值比对 reason/stage/action, 漏导出
    一个就会退化成各处硬编码字符串, 改词表时静默失配。
    """
    exported = set(evo.__all__)
    assert len(evo.__all__) == len(exported), "__all__ 有重复项"
    for name in evo.__all__:
        assert hasattr(evo, name), name
    vocab = {k for k, v in vars(evo).items()
             if k.startswith(_VOCAB_PREFIXES) and isinstance(v, str)}
    assert vocab, "词表常量一个都没扫到 —— 本用例已失效"
    assert vocab <= exported, vocab - exported
    # 标注词表刻意不导出: 外部只该消费 reasons, 不该依赖 label 字面值
    assert "LABEL_POSITIVE" not in exported
    assert "LABEL_NEGATIVE" not in exported
    for name in ("AGENT_NAME", "UNKNOWN", "STAGES", "ABReport",
                 "EvolutionConfig", "EvolutionReport", "VariantMetrics",
                 "ModelEvolutionAgent", "config_from_env", "gate_ab",
                 "general_required", "result_diversity", "result_recall",
                 "select_samples", "split_traffic"):
        assert name in exported, name


def test_scheduler_hook_keys_match_agent_init_parameters():
    """★ sched._EVOLUTION_HOOKS 必须与 Agent.__init__ 形参逐字对齐

    install_hooks 是按键名过滤后 **kwargs 展开的: 键名拼错不报错, 只会
    让那个回调静默丢失, 表现为「训练永远不触发」这类最难查的故障。
    """
    params = inspect.signature(evo.ModelEvolutionAgent.__init__).parameters
    kinds = {n: p.kind for n, p in params.items()}
    for key in sched._EVOLUTION_HOOKS:
        assert key in kinds, key
        assert kinds[key] is inspect.Parameter.KEYWORD_ONLY, key
    assert set(sched._EVOLUTION_HOOKS) == set(kinds) - {"self", "config"}
    assert set(sched._EVOLUTION_HOOKS) <= set(sched.HOOK_KEYS)
    # config 不是 hook: 阈值每轮从 env 重读, 注入进去就丧失了热调能力
    assert "config" not in sched._EVOLUTION_HOOKS


def test_hard_caps_and_bucketing_constants_are_pinned():
    """硬上限是采样/送标规模的最后兜底, 改值必须同时改这条断言"""
    assert evo.HARD_SAMPLE_CAP == 10_000
    assert evo.HARD_MIN_FREQ_CAP == 1_000
    assert evo.HARD_LABEL_BATCH_CAP == 256
    assert evo.HARD_TRAIN_MIN_CAP == 1_000_000
    assert evo.HARD_GENERAL_RATIO_CAP == 0.5
    assert evo.HARD_TRAFFIC_CAP == 0.5
    assert evo.HARD_AB_MIN_CAP == 100_000
    assert evo.HARD_TOP_K_CAP == 100
    assert evo.BUCKETS == 10_000 and evo.MAX_DETAIL_IDS == 50
    assert evo.UNKNOWN == -1.0


# ============================================================
#  十三、调度器接入(evolution 段): 闭环的驱动源
# ============================================================
#
# ★ 本节与生产同构 —— 三个 Agent 一起跑, 所以 action/runs 计数器里必然
#   混进 quality 的 ('skipped','empty') 与 orchestrator 的
#   ('observe','unknown')。对这两个键一律断言"存在"而非"相等", 否则本节
#   会与前两个 Agent 的词表耦死, 它们改一个字这里就红。
#   进化段独占的 stage/traffic/gauge 计数器则可以精确断言。

_GO_ENV = {evo.TRAIN_MIN_SAMPLES_ENV: "10", evo.AB_MIN_SAMPLES_ENV: "10",
           evo.AB_TRAFFIC_RATIO_ENV: "0.5", evo.AB_TOP_K_ENV: "3"}


def _env(monkeypatch, base=None, **extra):
    """注入「本轮真能跑完整条流水线」的阈值

    ★ 不注入就等于吃默认 train_min_samples=2000 / ab_min_samples=100:
      30 条样本永远停在 deferred 与 insufficient 分支, 什么都验不到,
      而且看不出原因 —— 这是本文件最容易被后来人踩的一个坑。
    """
    for key, value in {**(_GO_ENV if base is None else base),
                       **extra}.items():
        monkeypatch.setenv(key, value)


def _wire(rec=None, **extra):
    """把三个 Agent 的落地动作全部换成离线替身

    quality 吃 rows=lambda: [] 走 empty_store 分支; orchestrator 吃
    probe=lambda: None 让额度判为"未知按充足处理"(remaining=1.0)。
    两者都不碰 lancedb、不碰阿里百炼、不碰 GPU 池。
    """
    hooks = {"rows": lambda: [], "probe": lambda: None}
    if rec is not None:
        hooks.update({
            "samples": lambda: list(_SRC), "teacher": rec.teacher,
            "general": rec.general_corpus, "train": rec.do_train,
            "retrieve": rec.retrieve_for, "promote": rec.do_promote,
            "reject": rec.do_reject, "baseline": lambda: MV})
    hooks.update(extra)
    sched.install_hooks(**hooks)


def _cycle(monkeypatch, rec, **extra_env):
    """装阈值 -> 装替身 -> 同步跑一轮, 返回 (完整摘要, evolution 段)"""
    _env(monkeypatch, **extra_env)
    _wire(rec)
    summary = sched._run_sync_cycle()
    return summary, summary["evolution"]


def test_evolution_summary_has_twenty_json_safe_fields(monkeypatch):
    """摘要是 /metrics 之外唯一的运维出口: 键集与可 JSON 化都要钉住"""
    summary, sm = _cycle(monkeypatch, _Recorder())
    assert set(summary) == {"scanned_at", "quality", "orchestrator",
                            "evolution"}
    assert summary["scanned_at"]
    assert len(sm) == 20
    assert sorted(sm) == [
        "ab_diversity", "ab_evaluated", "ab_passed", "ab_recall",
        "ab_traffic_ratio", "baseline_version", "candidate_version",
        "elapsed_seconds", "error", "general_padded", "general_required",
        "label_errors", "labeled", "positives", "promoted_version",
        "reasons", "sampled", "synthetic_excluded", "total",
        "train_result"]
    assert json.loads(json.dumps(summary))["evolution"] == sm


def test_scheduler_runs_full_loop_and_promotes(monkeypatch):
    """调度器裸跑 run_cycle() 就能走完整条流水线并自动 promote"""
    rec = _Recorder()
    _, sm = _cycle(monkeypatch, rec)
    assert (sm["total"], sm["sampled"]) == (31, 30)
    assert sm["synthetic_excluded"] == 1          # §5.1 规则1
    assert (sm["labeled"], sm["positives"]) == (30, 30)
    assert sm["label_errors"] == 0
    assert (sm["general_required"], sm["general_padded"]) == (2, 2)
    assert sm["train_result"] == evo.RESULT_OK
    assert sm["candidate_version"] == CV
    assert sm["baseline_version"] == MV
    assert sm["promoted_version"] == CV
    assert sm["reasons"] == [] and sm["error"] == ""
    assert sm["ab_passed"] is True and sm["ab_evaluated"] == 19
    assert sm["ab_traffic_ratio"] == 0.5
    assert sm["ab_recall"] == {"baseline": 0.0, "candidate": 1.0}
    assert sm["ab_diversity"]["candidate"] == 1.0
    assert sm["ab_diversity"]["baseline"] == pytest.approx(2 / 3)
    assert sm["elapsed_seconds"] >= 0.0
    # 五类落地动作里, 这一轮只该动 train/general/promote
    assert rec.promote == [CV] and rec.reject == []
    assert rec.train == [(30, 2)] and rec.general == [2]


def test_scheduler_counters_separate_evolution_from_other_agents(monkeypatch):
    """四阶段计数器全 ok; runs 三个 Agent 各记一次; 分桶 19/11"""
    _cycle(monkeypatch, _Recorder())
    # _stage_snap 按字符串字典序: ab_test < sample < student_train
    # < teacher_label —— 与 evo.STAGES 的语义顺序无关, 别写错。
    assert _stage_snap() == [((evo.STAGE_AB, evo.RESULT_OK), 1.0),
                             ((evo.STAGE_SAMPLE, evo.RESULT_OK), 1.0),
                             ((evo.STAGE_TRAIN, evo.RESULT_OK), 1.0),
                             ((evo.STAGE_LABEL, evo.RESULT_OK), 1.0)]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0),
                           (("orchestrator", evo.RESULT_OK), 1.0),
                           (("quality", evo.RESULT_OK), 1.0)]
    actions = dict(_action_snap())
    assert actions[(evo.ACT_PROMOTE, evo.RESULT_OK)] == 1.0
    assert ("skipped", "empty") in actions          # quality 的贡献
    assert ("observe", "unknown") in actions        # orchestrator 的贡献
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 11.0),
                               ((evo.VARIANT_CANDIDATE,), 19.0)]
    recall, div = _gauge_snap()
    assert recall == [((evo.VARIANT_BASELINE,), 0.0),
                      ((evo.VARIANT_CANDIDATE,), 1.0)]
    assert [k for k, _ in div] == [(evo.VARIANT_BASELINE,),
                                   (evo.VARIANT_CANDIDATE,)]
    assert div[0][1] == pytest.approx(2 / 3) and div[1][1] == 1.0


def test_scheduler_rejects_overfit_candidate(monkeypatch):
    """§5 风险4 在调度器层面复现: 召回满分但挤在同簇 -> reject"""
    rec = _Recorder(table=_OVERFIT_TABLE)
    _, sm = _cycle(monkeypatch, rec)
    assert sm["ab_recall"]["candidate"] == 1.0
    assert sm["ab_diversity"]["candidate"] == pytest.approx(1 / 3)
    assert sm["ab_passed"] is False
    assert sm["reasons"] == [evo.REASON_DIVERSITY_MIN,
                             evo.REASON_DIVERSITY_GAIN]
    assert sm["promoted_version"] == ""
    assert rec.promote == []
    assert rec.reject == [(CV, list(sm["reasons"]))]
    assert ((evo.STAGE_AB, evo.RESULT_BLOCKED), 1.0) in _stage_snap()
    assert ((evo.ACT_REJECT, evo.RESULT_OK), 1.0) in _action_snap()


def test_scheduler_default_traffic_ratio_is_ten_percent(monkeypatch):
    """不配 VECTORDB_AB_TRAFFIC_RATIO -> §4 验收标准2 的 10% 灰度

    此时 evaluated=3 < 默认 ab_min_samples=100 -> 双指标保持哨兵值而
    不是被四舍五入成 0, 且流量计数器照记(分流确实发生了)。
    """
    rec = _Recorder()
    _env(monkeypatch, base={evo.TRAIN_MIN_SAMPLES_ENV: "10",
                            evo.AB_TOP_K_ENV: "3"})
    _wire(rec)
    sm = sched._run_sync_cycle()["evolution"]
    assert sm["ab_traffic_ratio"] == evo.DEFAULT_AB_TRAFFIC_RATIO == 0.10
    assert sm["ab_evaluated"] == 3
    assert sm["ab_passed"] is False
    assert sm["reasons"] == [evo.REASON_INSUFFICIENT, _BASE_UNDET,
                             _CAND_UNDET]
    assert sm["ab_recall"] == {"baseline": evo.UNKNOWN,
                               "candidate": evo.UNKNOWN}
    assert sm["ab_diversity"] == {"baseline": evo.UNKNOWN,
                                  "candidate": evo.UNKNOWN}
    assert sm["promoted_version"] == "" and rec.promote == []
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 27.0),
                               ((evo.VARIANT_CANDIDATE,), 3.0)]


def test_scheduler_traffic_ratio_is_hard_capped_at_half(monkeypatch):
    """误配 100% 流量 -> 夹到 HARD_TRAFFIC_CAP(超一半就不叫 A/B 了)"""
    rec = _Recorder()
    _env(monkeypatch, **{evo.AB_TRAFFIC_RATIO_ENV: "1.0"})
    _wire(rec)
    sm = sched._run_sync_cycle()["evolution"]
    assert sm["ab_traffic_ratio"] == evo.HARD_TRAFFIC_CAP == 0.5
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 11.0),
                               ((evo.VARIANT_CANDIDATE,), 19.0)]


def test_missing_teacher_hook_degrades_to_none_not_zero(monkeypatch):
    """漏装 teacher 回调 -> 全链路优雅降级, 且 A/B 键是 None 而非 0

    None 与 0 的区别是运维能不能看出"根本没评": 摘要里 5 个 ab 键全部
    置 None, stage 计数器只记到 student_train 为止(ab_test 没跑)。
    """
    rec = _Recorder()
    _env(monkeypatch)
    _wire(samples=lambda: list(_SRC), general=rec.general_corpus,
          train=rec.do_train, retrieve=rec.retrieve_for,
          promote=rec.do_promote, reject=rec.do_reject,
          baseline=lambda: MV)
    sm = sched._run_sync_cycle()["evolution"]
    assert sm["labeled"] == 0 and sm["positives"] == 0
    assert sm["train_result"] == evo.RESULT_EMPTY
    assert sm["candidate_version"] == "" and sm["promoted_version"] == ""
    assert sm["reasons"] == [evo.REASON_NO_CANDIDATE]
    for key in ("ab_traffic_ratio", "ab_evaluated", "ab_passed"):
        assert sm[key] is None, key
    assert sm["ab_recall"] == {"baseline": None, "candidate": None}
    assert sm["ab_diversity"] == {"baseline": None, "candidate": None}
    assert rec.promote == [] and rec.reject == [] and rec.train == []
    assert ((evo.STAGE_LABEL, evo.RESULT_NOOP), 1.0) in _stage_snap()
    assert ((evo.STAGE_TRAIN, evo.RESULT_EMPTY), 1.0) in _stage_snap()
    assert evo.STAGE_AB not in {s for s, _ in _stage_snap()}
    assert _traffic_snap() == [] and _gauge_snap() == ([], [])


def test_short_general_corpus_blocks_training_in_scheduler(monkeypatch):
    """§5 风险4 的正则化配额拿不满 -> blocked, 绝不带着裸领域数据微调"""
    rec = _Recorder(general_ok=False)
    _, sm = _cycle(monkeypatch, rec)
    assert sm["train_result"] == evo.RESULT_BLOCKED
    assert (sm["general_required"], sm["general_padded"]) == (2, 0)
    assert sm["candidate_version"] == "" and sm["promoted_version"] == ""
    assert sm["reasons"] == [evo.REASON_NO_CANDIDATE]
    assert rec.train == [] and rec.promote == [] and rec.reject == []
    assert ((evo.STAGE_TRAIN, evo.RESULT_BLOCKED), 1.0) in _stage_snap()
    assert ((evo.ACT_SKIPPED, evo.RESULT_BLOCKED), 1.0) in _action_snap()


def test_every_evolution_hook_reaches_the_agent_instance():
    """八个 hook 逐个落到 Agent 的 _<key> 属性上, 且实例被缓存复用

    install_hooks 是"按键名过滤 + **kwargs 展开", 键名拼错不会报错, 只会
    让那个回调静默消失 —— 表现为"训练永远不触发"这类最难查的故障。
    """
    sentinels = {k: (lambda *a, **kw: None) for k in sched._EVOLUTION_HOOKS}
    _wire(**sentinels)
    agent = sched.get_evolution_agent()
    for key, fn in sentinels.items():
        assert getattr(agent, f"_{key}") is fn, key
    assert sched.get_evolution_agent() is agent


def test_config_cannot_be_installed_as_a_hook():
    """阈值只能走 env: 注入 config 会永久冻结阈值, 丧失每轮热调能力"""
    with pytest.raises(TypeError) as ei:
        sched.install_hooks(config=evo.EvolutionConfig())
    assert "config" in str(ei.value)
    assert sched._hooks == {}          # 先校验后写入, 不留半成品状态


def test_traffic_split_is_stable_across_cycles(monkeypatch):
    """crc32 分桶与进程随机种子无关: 同一条查询跨轮永远落同一侧

    这是 A/B 结论可信的前提 —— 若分桶每轮漂移, 同一用户会一会儿走新模型
    一会儿走旧模型, 指标差异里就混进了人群差异。
    """
    runs = []
    for _ in range(2):
        reset_metrics()
        rec = _Recorder()
        _env(monkeypatch)
        _wire(rec)
        sched._run_sync_cycle()
        runs.append(_traffic_snap())
    want = [((evo.VARIANT_BASELINE,), 11.0), ((evo.VARIANT_CANDIDATE,), 19.0)]
    assert runs[0] == runs[1] == want
    buckets = [evo.split_traffic(f"训练查询-{i}", 0.5) for i in range(30)]
    assert len(buckets) == 30 and sum(buckets) == 19
    assert buckets == [evo.split_traffic(f"训练查询-{i}", 0.5)
                       for i in range(30)]


def test_run_agent_cycle_logs_evolution_fields(monkeypatch, caplog):
    """一行汇总日志必须带上进化段的关键字段(排障时不看 /metrics 也能定位)"""
    rec = _Recorder()
    _env(monkeypatch)
    _wire(rec)
    with caplog.at_level(logging.INFO):
        asyncio.run(sched.run_agent_cycle())
    by_name: dict[str, list[str]] = {}
    for record in caplog.records:
        by_name.setdefault(record.name, []).append(record.getMessage())
    done = [x for x in by_name["vectordb_agent_scheduler"]
            if x.startswith("vectordb_agent_cycle_done")]
    assert len(done) == 1, done
    for frag in ("scanned=0", "evo_sampled=30", "positives=30",
                 f"candidate={CV}", "ab_passed=True", f"promoted={CV}",
                 "evo_reasons=-", "e_err=-"):
        assert frag in done[0], frag
    for frag in ("vectordb_evo_sample_done", "vectordb_evo_label_done",
                 "vectordb_evo_train_done", "vectordb_evo_ab_done",
                 "vectordb_evo_promote", "vectordb_evo_cycle_done"):
        assert any(x.startswith(frag) for x in by_name["vectordb"]), frag
    assert sched.last_cycle()["evolution"]["promoted_version"] == CV


# ============================================================================
# 十四、三条验收标准(§4 阶段三): 端到端闭环行为
# ============================================================================
#
# 前面十三节把四步闭环拆成零件逐个敲打, 本节反过来: 直驱 run_cycle() 跑完
# 整一轮, 只看"验收标准写了什么、闭环就必须给出什么"。
#
# ★ 本节一律不经调度器 —— 直驱时 action/runs 计数器只由进化 Agent 写入,
#   可以精确相等断言; 经调度器时 quality/orchestrator 会掺入
#   ('skipped','empty') 与 ('observe','unknown')(见第十三节)。


def _noid_hits(i):
    """召回 0 / 多样性 1.0: 分属三簇, 但没有一条是标注文档"""
    return [{"id": "z0", "cluster_id": "c0"},
            {"id": "z1", "cluster_id": "c1"},
            {"id": "z2", "cluster_id": "c2"}]


def _miss_hits(i):
    """召回 0 / 多样性 1/3: 既没命中又全挤在同一簇(四项判定全炸)"""
    return [{"id": "m0", "cluster_id": "hot"},
            {"id": "m1", "cluster_id": "hot"},
            {"id": "m2", "cluster_id": "hot"}]


_LOW_TABLE = {MV: _base_hits, CV: _noid_hits}
_FLAT_TABLE = {MV: _cand_hits, CV: _cand_hits}
_BOTH_BAD_TABLE = {MV: _cand_hits, CV: _miss_hits}
_GAIN_CFG = _cfg(sample_rows=100, sample_min_freq=2, train_min_samples=10,
                 general_ratio=0.05, traffic_ratio=0.25, ab_min_samples=50,
                 ab_top_k=3, recall_gain=0.05, diversity_gain=0.05)
_STARVE_CFG = _cfg(sample_rows=100, sample_min_freq=2,
                   train_min_samples=10, general_ratio=0.05,
                   traffic_ratio=0.25, ab_min_samples=5000, ab_top_k=3)
_ALL_OK_STAGES = [
    ((evo.STAGE_AB, evo.RESULT_OK), 1.0),
    ((evo.STAGE_SAMPLE, evo.RESULT_OK), 1.0),
    ((evo.STAGE_TRAIN, evo.RESULT_OK), 1.0),
    ((evo.STAGE_LABEL, evo.RESULT_OK), 1.0),
]


def _ratio_cfg(ratio: float) -> evo.EvolutionConfig:
    """只改分流比例, 其余与 _FULL_CFG 同口径"""
    return dataclasses.replace(_FULL_CFG, traffic_ratio=ratio)


def _drive(cfg=_FULL_CFG, table=None, **hooks):
    """直驱一轮完整闭环(不经调度器), 返回 (report, recorder)"""
    rec = _Recorder(table=table)
    rep = rec.agent(cfg=cfg, **hooks).run_cycle(source=_SRC,
                                                validation=_VAL401)
    return rep, rec


# --- 验收标准 1: 采样 -> 教师标注 -> 微调 -> 新版本入库, 全链路无人工介入 ---


def test_acceptance_1_full_chain_promotes_a_new_model_version():
    """一轮闭环跑通四步, 产出并上线一个新 model_version"""
    rep, rec = _drive()
    # ① 线上日志采样: 31 条源里剔掉 1 条合成 -> 30 条高频真实查询
    assert (rep.total, rep.sampled, rep.synthetic_excluded) == (31, 30, 1)
    # ② 教师标注: 30 条全部拿到分且过阈值, 零错误
    assert (rep.labeled, rep.positives, rep.label_errors) == (30, 30, 0)
    # ③ 学生微调: 通用数据按 5% 补齐(30 -> 2 条)后才开训(§5 风险 4)
    assert (rep.general_required, rep.general_padded) == (2, 2)
    assert rep.train_result == evo.RESULT_OK and rep.train_samples == 30
    assert rec.train == [(30, 2)] and rec.general == [2]
    # ④ A/B 双指标达标 -> 新版本入库
    assert rep.candidate_version == CV and rep.baseline_version == MV
    assert rep.ab.passed is True and rep.reasons == ()
    assert rep.promoted_version == CV and rec.promote == [CV]
    assert rep.error == "" and rep.config is _FULL_CFG
    assert rep.elapsed_seconds >= 0.0   # run_cycle 计时; evaluate 不计时


def test_acceptance_1_chain_runs_without_any_human_step():
    """"无人工介入"的可观测证据: 四阶段各记一次且全 ok

    任何一步需要人点一下确认, stage 指标就会露出 blocked/noop; 四个
    result=ok 连成一串, 才叫闭环。落地动作(promote)恰好一次。
    """
    rep, rec = _drive()
    assert rep.promoted_version == CV
    assert _stage_snap() == _ALL_OK_STAGES
    assert _action_snap() == [((evo.ACT_PROMOTE, evo.RESULT_OK), 1.0)]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0)]
    assert rec.reject == [] and len(rec.train) == 1


def test_acceptance_1_teacher_only_ever_sees_real_user_queries():
    """§5.1 规则 1: 合成查询不进教师标注(否则模型学会自己编的答案)"""
    batches: list[list[str]] = []

    def spy(queries):
        batches.append(list(queries))
        return [0.9] * len(queries)

    rep, _ = _drive(teacher=spy)
    assert rep.positives == 30
    assert [len(b) for b in batches] == [30]   # LABEL_BATCH 默认 32 -> 一批
    flat = [q for b in batches for q in b]
    assert len(flat) == 30
    assert all(q.startswith("训练查询-") for q in flat)
    assert not any("合成" in q for q in flat)


def test_acceptance_1_teacher_batches_follow_label_batch():
    """70 条正样本按 LABEL_BATCH=32 切成 32/32/6(教师 API 有 QPS 上限)"""
    src = [{"query": f"训练查询-{i}", "freq": 3, "doc_ids": [f"d{i}"]}
           for i in range(70)]
    batches: list[int] = []

    def spy(queries):
        batches.append(len(queries))
        return [0.9] * len(queries)

    rec = _Recorder()
    rep = rec.agent(cfg=_FULL_CFG, samples=lambda: list(src),
                    teacher=spy).run_cycle(source=src, validation=_VAL401)
    assert batches == [32, 32, 6]
    assert (rep.total, rep.sampled, rep.positives) == (70, 70, 70)
    assert rep.promoted_version == CV


def test_acceptance_1_without_promote_hook_never_fakes_a_release():
    """没注入入库回调时 promoted_version 必须留空(全包纪律)"""
    rep, rec = _drive(promote=None)
    assert rep.ab.passed is True              # 评估结论不受影响
    assert rep.promoted_version == ""         # 但绝不谎称已上线
    assert rec.promote == []
    assert _action_snap() == [((evo.ACT_PROMOTE, evo.RESULT_NOOP), 1.0)]
    assert _stage_snap() == _ALL_OK_STAGES    # 四步本身仍全部跑完


def test_acceptance_1_writes_both_gauges_and_traffic_counters():
    """面板要能同时看到双指标与分流计数(验收标准 2/3 的可观测面)"""
    _drive()
    assert _gauge_snap() == (
        [((evo.VARIANT_BASELINE,), 0.0), ((evo.VARIANT_CANDIDATE,), 1.0)],
        [((evo.VARIANT_BASELINE,), 2 / 3),
         ((evo.VARIANT_CANDIDATE,), 1.0)])
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 316.0),
                               ((evo.VARIANT_CANDIDATE,), 84.0)]


def test_acceptance_1_synthetic_rows_never_reach_the_training_set():
    """合成行既不进采样也不进验证集(两处各自计数, 互不掩盖)"""
    rep, _ = _drive()
    assert rep.synthetic_excluded == 1        # 采样侧(§5.1 规则 1)
    assert rep.ab.synthetic_excluded == 1     # 验证侧(§5.1 规则 3)
    assert rep.ab.bucket_total == 400         # 401 条源 - 1 条合成
    assert rep.ab.candidate.synthetic_queries == 1
    assert rep.ab.baseline.synthetic_queries == 0


# --- 验收标准 2: A/B 按流量比例分流; 未达标时自动拒绝全量替换并保留旧版本 ---

# (分流比例, 候选桶条数, 基线桶条数) —— 401 条源剔 1 条合成后按 crc32 分桶
_RATIO_CASES = [
    (0.0, 0, 400), (0.05, 22, 378), (0.1, 39, 361), (0.25, 84, 316),
    (0.5, 176, 224), (0.75, 299, 101), (1.0, 400, 0)]


@pytest.mark.parametrize("ratio,cand,base", _RATIO_CASES)
def test_acceptance_2_traffic_split_follows_the_configured_ratio(
        ratio, cand, base):
    """分流比例完全由配置决定, 且"候选桶条数 == 参与评估条数"

    ★ Counter.inc(labels, 0) 是 no-op: 某一侧为 0 条时, 流量快照里连
      标签键都不会出现。断言必须写成"只有另一侧一个键", 写成
      `.get(k, 0.0) == 0.0` 会把"没分流"和"分了 0 条"混为一谈。
    """
    rep, _ = _drive(cfg=_ratio_cfg(ratio))
    ab = rep.ab
    assert ab.traffic_ratio == ratio
    assert (ab.bucket_total, ab.bucket_candidate, ab.bucket_baseline) == (
        400, cand, base)
    assert cand + base == ab.bucket_total
    assert ab.evaluated == cand               # 只有候选桶需要真跑检索
    want = {}
    if cand:
        want[(evo.VARIANT_CANDIDATE,)] = float(cand)
    if base:
        want[(evo.VARIANT_BASELINE,)] = float(base)
    assert _traffic_snap() == sorted(want.items())
    # 够样本量才可能给出通过结论; 不够一律 False(绝不含糊放行)
    assert ab.passed is (cand >= _FULL_CFG.ab_min_samples)
    if ab.passed:
        want_stage = evo.RESULT_OK
    elif cand < _FULL_CFG.ab_min_samples:
        want_stage = evo.RESULT_EMPTY
    else:
        want_stage = evo.RESULT_BLOCKED
    assert ((evo.STAGE_AB, want_stage), 1.0) in _stage_snap()


def test_acceptance_2_rejected_candidate_keeps_the_old_version_online():
    """候选多样性塌了 -> 自动拒绝全量替换, 旧版本原地不动"""
    rep, rec = _drive(table=_OVERFIT_TABLE)
    assert rep.ab.candidate.recall == 1.0     # 召回率满分也救不回来
    assert rep.ab.candidate.diversity == 1 / 3
    assert rep.ab.passed is False
    assert rep.reasons == (evo.REASON_DIVERSITY_MIN, evo.REASON_DIVERSITY_GAIN)
    # "拒绝全量替换": promote 一次都不许发生, 报告里也不许谎称已上线
    assert rep.promoted_version == "" and rec.promote == []
    assert rec.reject == [(CV, list(rep.reasons))]
    # "保留旧版本": 基线版本号仍是线上现役, 且被同口径完整评估过
    assert rep.baseline_version == MV
    assert rep.ab.baseline.model_version == MV
    assert rep.ab.baseline.evaluated == rep.ab.candidate.evaluated == 84
    assert _action_snap() == [((evo.ACT_REJECT, evo.RESULT_OK), 1.0)]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0)]


def test_acceptance_2_zero_ratio_leaves_every_query_on_the_old_model():
    """ratio=0 是一条合法的"只观测不分流"配置(灰度前的空跑)"""
    rep, rec = _drive(cfg=_ratio_cfg(0.0))
    assert _traffic_snap() == [((evo.VARIANT_BASELINE,), 400.0)]
    assert rep.ab.bucket_candidate == 0 and rep.ab.evaluated == 0
    assert rep.ab.passed is False
    assert rep.reasons == (evo.REASON_INSUFFICIENT, _BASE_UNDET, _CAND_UNDET)
    assert rep.promoted_version == "" and rec.promote == []
    assert rec.reject == [(CV, list(rep.reasons))]


def test_acceptance_2_insufficient_samples_never_buys_a_promotion():
    """评估查询数低于 ab_min_samples -> 双指标一律"不可判定"

    不可判定既不是 0 分也不是及格: 闸门必须拒发, 而且连一次向量检索
    都不该发生(省下真金白银的 lancedb / API 调用)。
    """
    calls: list[tuple[str, str]] = []

    def spy(query, version):
        calls.append((query, version))
        return _cand_hits(int(query.rsplit("-", 1)[-1]))

    rep, rec = _drive(cfg=_STARVE_CFG, retrieve=spy)
    assert calls == []                        # 一次检索都没发生
    assert rep.ab.bucket_candidate == 84      # 桶照分(流量计数仍有意义)
    assert rep.ab.candidate.evaluated == 0
    assert (rep.ab.candidate.recall, rep.ab.candidate.diversity) == (
        evo.UNKNOWN, evo.UNKNOWN)
    assert (rep.ab.baseline.recall, rep.ab.baseline.diversity) == (
        evo.UNKNOWN, evo.UNKNOWN)
    assert rep.reasons == (evo.REASON_INSUFFICIENT, _BASE_UNDET, _CAND_UNDET)
    assert rep.promoted_version == "" and rec.promote == []
    assert _gauge_snap() == (_UNK_GAUGE, _UNK_GAUGE)


def test_acceptance_2_both_variants_are_scored_on_identical_queries():
    """配对评估: 同一批查询分别喂给新旧两个版本(否则两者不可比)"""
    seen: list[tuple[str, str]] = []

    def spy(query, version):
        seen.append((query, version))
        fn = _GOOD_TABLE.get(version)
        return [] if fn is None else fn(int(query.rsplit("-", 1)[-1]))

    rep, _ = _drive(retrieve=spy)
    assert rep.ab.passed is True
    assert len(seen) == 168                   # 84 条候选查询 × 2 个版本
    queries = {q for q, _ in seen}
    assert len(queries) == rep.ab.bucket_candidate == 84
    assert {v for _, v in seen} == {MV, CV}
    # 每条查询都恰好被两个版本各评一次 -> 严格配对, 没有缺角
    assert {sum(1 for q, _ in seen if q == x) for x in queries} == {2}
    # 基线桶的 316 条只计流量, 绝不进检索
    assert (rep.ab.bucket_baseline, rep.ab.bucket_total) == (316, 400)


def test_acceptance_2_reject_callback_is_neither_required_nor_fatal():
    """拒绝动作没回调时只埋 noop; 回调抛异常时只埋 error 且不外泄"""
    rep, rec = _drive(table=_OVERFIT_TABLE, reject=None)
    assert rep.ab.passed is False and rep.promoted_version == ""
    assert rec.reject == [] and rep.error == ""
    assert _action_snap() == [((evo.ACT_REJECT, evo.RESULT_NOOP), 1.0)]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0)]

    def boom(version, reasons):
        raise RuntimeError("回滚失败")

    reset_metrics()
    rep, rec = _drive(table=_OVERFIT_TABLE, reject=boom)
    assert rec.reject == [] and rep.promoted_version == ""
    assert rep.error == ""            # 异常被 Agent 自吞, 不炸调度器
    assert _action_snap() == [((evo.ACT_REJECT, evo.RESULT_ERROR), 1.0)]
    assert _run_snap() == [((evo.AGENT_NAME, evo.RESULT_OK), 1.0)]


def test_acceptance_2_traffic_ratio_is_hot_tunable_via_env(monkeypatch):
    """运维改 env 就能调分流比例, 无需重启进程

    run_cycle() 没有 config 形参(见第十节), 线上唯一的热调通道就是
    env —— 每轮都重读 config_from_env(), 改完下一轮立即生效。

    ★ 走 env 就得把"一整组"阈值都摆好, 不能只设关心的那一个: 漏掉
      train_min_samples 会回落默认 2000, 训练直接 deferred -> 没有候选
      版本 -> report.ab 是 None。那种失败长得像"分流不工作", 实际根因
      在上一阶段, 极难从断言现场看出来。
    """
    agent = _Recorder().agent()               # 不传 cfg -> 每轮读 env
    monkeypatch.setenv(evo.TRAIN_MIN_SAMPLES_ENV, "10")
    monkeypatch.setenv(evo.AB_TRAFFIC_RATIO_ENV, "0.5")
    monkeypatch.setenv(evo.AB_MIN_SAMPLES_ENV, "10")
    first = agent.run_cycle(source=_SRC, validation=_VAL401)
    assert first.ab is not None               # 训练没被 defer 才有 A/B
    assert first.config.traffic_ratio == 0.5
    assert (first.ab.bucket_candidate, first.ab.bucket_baseline) == (176, 224)
    assert first.ab.passed is True and first.promoted_version == CV

    monkeypatch.setenv(evo.AB_TRAFFIC_RATIO_ENV, "0.25")
    reset_metrics()
    second = agent.run_cycle(source=_SRC, validation=_VAL401)
    assert second.config.traffic_ratio == 0.25
    assert (second.ab.bucket_candidate, second.ab.bucket_baseline) == (84, 316)
    assert second.promoted_version == CV


# --- 验收标准 3: 召回率与多样性双指标"同时达标"才允许上线(§5 风险 4) ---

# (召回表, 配置, 是否放行, 拒绝理由) —— 四种指标形状各占一格
_GATE_CASES = [
    (None, _FULL_CFG, True, ()),
    (_LOW_TABLE, _FULL_CFG, False, (evo.REASON_RECALL_MIN,)),
    (_OVERFIT_TABLE, _FULL_CFG, False,
     (evo.REASON_DIVERSITY_MIN, evo.REASON_DIVERSITY_GAIN)),
    (_FLAT_TABLE, _GAIN_CFG, False,
     (evo.REASON_RECALL_GAIN, evo.REASON_DIVERSITY_GAIN)),
]


@pytest.mark.parametrize("table,cfg,passed,reasons", _GATE_CASES)
def test_acceptance_3_gate_matrix_only_one_shape_gets_promoted(
        table, cfg, passed, reasons):
    """闸门矩阵: 四格形状里只有"双指标同时达标"那一格放行"""
    rep, rec = _drive(cfg=cfg, table=table)
    assert rep.ab.passed is passed
    assert rep.reasons == reasons             # 顺序即闸门检查顺序
    assert (rep.promoted_version == CV) is passed
    assert rec.promote == ([CV] if passed else [])
    if passed:
        assert rec.reject == []
    else:
        assert rec.reject == [(CV, list(reasons))]
    want = evo.RESULT_OK if passed else evo.RESULT_BLOCKED
    assert ((evo.STAGE_AB, want), 1.0) in _stage_snap()


def test_acceptance_3_a_perfect_single_metric_never_opens_the_gate():
    """召回满分/多样性塌陷 与 召回塌陷/多样性满分 都必须被拦下

    §5 风险 4 的原话是"同时达标"。任何"一项满分就上线"的实现, 要么
    在过拟合上翻车(结果全挤在一个簇), 要么在空召回上翻车(什么都不
    返回, 簇自然"很多样")。
    """
    overfit, _ = _drive(table=_OVERFIT_TABLE)
    assert (overfit.ab.candidate.recall,
            overfit.ab.candidate.diversity) == (1.0, 1 / 3)
    assert overfit.ab.passed is False and overfit.promoted_version == ""

    low, _ = _drive(table=_LOW_TABLE)
    assert (low.ab.candidate.recall, low.ab.candidate.diversity) == (0.0, 1.0)
    assert low.ab.passed is False and low.promoted_version == ""

    both, _ = _drive(table=_BOTH_BAD_TABLE)
    assert (both.ab.candidate.recall,
            both.ab.candidate.diversity) == (0.0, 1 / 3)
    assert both.ab.passed is False
    assert both.reasons == (evo.REASON_RECALL_MIN, evo.REASON_RECALL_GAIN,
                            evo.REASON_DIVERSITY_MIN, evo.REASON_DIVERSITY_GAIN)


def test_acceptance_3_undetermined_is_reported_as_sentinel_not_zero():
    """"没评出来"必须与"真的 0 分"在面板上长得不同

    哨兵 -1.0 照写进 Gauge: 跳过写入会让面板停在上一轮的旧值, 那看
    起来像"这轮也达标了", 比 no data 危险得多。运维侧过滤 < 0 即可。
    """
    rep, _ = _drive(cfg=_STARVE_CFG)
    assert evo.UNKNOWN == -1.0
    assert rep.ab.candidate.recall == evo.UNKNOWN
    assert _gauge_snap() == (_UNK_GAUGE, _UNK_GAUGE)
    lines = _lines()
    for name in ("app_vectordb_ab_recall", "app_vectordb_ab_diversity"):
        for variant in (evo.VARIANT_BASELINE, evo.VARIANT_CANDIDATE):
            assert f'{name}{{variant="{variant}"}} -1.0' in lines

    low, _ = _drive(table=_LOW_TABLE)       # 对照: 真 0 分渲染成 0.0
    assert low.ab.candidate.recall == 0.0
    assert 'app_vectordb_ab_recall{variant="candidate"} 0.0' in _lines()


def test_acceptance_3_gain_thresholds_reject_a_tie():
    """双指标只是"追平"基线时, 抬高 gain 阈值就必须拦下

    默认 gain=0.0 时持平即可通过; 运维把 gain 抬到 0.05 后, 打平的
    候选(白付一轮微调成本、毫无收益)必须被拒 —— 阈值是配置项, 不是
    硬编码在闸门里的魔数。
    """
    flat_default, _ = _drive(table=_FLAT_TABLE)
    assert flat_default.ab.passed is True   # gain=0.0: 持平放行

    flat_gain, rec = _drive(table=_FLAT_TABLE, cfg=_GAIN_CFG)
    assert flat_gain.ab.baseline.recall == flat_gain.ab.candidate.recall == 1.0
    assert (flat_gain.ab.baseline.diversity
            == flat_gain.ab.candidate.diversity == 1.0)
    assert flat_gain.ab.passed is False and flat_gain.promoted_version == ""
    assert flat_gain.reasons == (evo.REASON_RECALL_GAIN,
                                 evo.REASON_DIVERSITY_GAIN)
    assert rec.promote == [] and rec.reject == [(CV,
                                                 list(flat_gain.reasons))]
    ones = [((evo.VARIANT_BASELINE,), 1.0), ((evo.VARIANT_CANDIDATE,), 1.0)]
    assert _gauge_snap() == (ones, ones)
