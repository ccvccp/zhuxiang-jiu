"""向量库阶段二单测(设计文档 §2.1/§2.3 Agent 层 + §4 阶段二验收标准)

被测三件套:
    core/vectordb/agents/quality_agent.py   数据质量 Agent(§2.1)
    core/vectordb/agents/orchestrator.py    资源编排 + 熔断 Agent(§2.3)
    services/vectordb_agent_scheduler.py    定时调度器(验收标准1 的驱动源)

★ 阶段三起调度器同时驱动第三个 Agent(模型进化 §2.2), 故本文件也把它拉进
  AST 白名单闸门与调度器摘要断言; 其业务逻辑用例在 test_vectordb_p3.py。

全离线: 不依赖真实 lancedb、pyarrow、阿里百炼、AutoDL GPU、Redis。
一切有副作用的落地动作(增强/归档/重微调/开机)都由用例注入替身回调,
额度真值一律走注入探针 —— 与阶段一同一条纪律: 纯代码, 不出网, 不开机。

两条验收标准的抓手:
    验收标准1(§4 阶段二): Agent 在下一个定时周期内识别孤立簇并输出
        含 cluster_id 的告警日志 -> test_acceptance_1_*
    验收标准2(§4 阶段二): 路由策略能根据额度动态调整, 额度降到阈值
        以下时出口从 ALI_API_FALLBACK 翻转为 FORCE_GPU
        -> test_acceptance_2_*

打桩策略:
    monkeypatch.setattr(oc, "read_quota", …)   额度采集崩掉的上游故障
    monkeypatch.setattr(oc, "SmartRouter", …)  run_cycle 的 error 分支
    monkeypatch.setattr(vs, "get_store", …)    fetch_rows 的默认取数路径
    monkeypatch.setattr(hrm81, "run_gated", …) 81号 HRM 批任务闸门
    sched.install_hooks(...)                   Agent 回调注入(唯一正道)

运行: pytest test_vectordb_p2.py
"""

import ast
import asyncio
import contextlib
import inspect
import json
import logging
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import core.metrics as cm
import core.vectordb.store as vs
import services.hrm81_service as hrm81
import services.vectordb_agent_scheduler as sched
from core.metrics import metrics_text, reset_metrics
from core.vectordb import quota_probe as qp
from core.vectordb import smart_router as sr
from core.vectordb.agents import evolution_agent as evo
from core.vectordb.agents import orchestrator as oc
from core.vectordb.agents import quality_agent as qa
from core.vectordb.schema import utcnow

MV = "bge-m3"                            # 测试统一模型版本

# 每用例清空的 env 键(四个模块的 *_ENV 常量 + 路由/调度两个字面键)
_ENV_KEYS = tuple(
    {v for mod in (qa, oc, evo, qp) for k, v in vars(mod).items()
     if k.endswith("_ENV") and isinstance(v, str)}
    | {"VECTORDB_QUOTA_SAFE_THRESHOLD", "VECTORDB_GPU_LOAD_CEILING",
       "VECTORDB_AGENT_AUTO", "VECTORDB_AGENT_INTERVAL_SECONDS"})


# ============================================================
#  替身与工具
# ============================================================

def _row(id_, vec=(1.0, 0.0), *, days=0.0, accessed_days=0.0,
         access_count=0, cluster_id=None, synthetic=False) -> dict:
    """造一行 store 记录(dict 口径, 不碰 pydantic / lancedb)

    days / accessed_days 分别控制 created_at / last_accessed 的"多少天
    前"。★ 测归档时刻意让 created_at 保持 now(只动 last_accessed),
    否则 P90 新鲜度会额外触发一条 stale_data, 断言就不干净了。
    """
    now = utcnow()
    return {
        "id": id_,
        "embedding": list(vec),
        "model_version": MV,
        "created_at": now - timedelta(days=days),
        "last_accessed": now - timedelta(days=accessed_days),
        "access_count": access_count,
        "cluster_id": cluster_id,
        "is_synthetic": synthetic,
    }


def _cfg(**kw) -> qa.QualityConfig:
    return qa.QualityConfig(**kw)


def _ocfg(**kw) -> oc.OrchestratorConfig:
    return oc.OrchestratorConfig(**kw)


def _probe(value=None, raises=False, calls=None):
    """阿里套餐真值探针替身(零网络)

    value=None  -> 文档化的"本次采不到"信号
    raises=True -> 探针崩, 验证 fail-open
    calls       -> 传入 list 可统计调用次数
    """

    def fn():
        if calls is not None:
            calls.append(1)
        if raises:
            raise RuntimeError("probe down")
        return value

    return fn


class _FakeStore:
    """store 单例替身: 只实现 fetch_rows 默认路径用到的 all_rows()"""

    def __init__(self, rows):
        self._rows = list(rows)

    def all_rows(self):
        return list(self._rows)


def _isolated_rows(big=999):
    """999 行大簇 + 1 行孤立簇(占比 0.001 < 默认阈值 0.005)"""
    return ([_row(f"big-{i}", cluster_id="big") for i in range(big)]
            + [_row("thin-0", cluster_id="thin")])


def _install_fake_gate(monkeypatch, *, defer=False, seen=None):
    """把 81号 HRM 批任务闸门换成零依赖替身

    defer=True 模拟"高水位暂缓本轮"(闸门返回 None, 不调 run)。
    ★ 必须打在 services.hrm81_service 模块属性上 —— _loop 是函数内
    import, 打 scheduler 的属性拦不住。
    """
    log = [] if seen is None else seen

    async def fake_run_gated(module_id, run):
        log.append((module_id, run))
        if defer:
            return None
        return await run()

    monkeypatch.setattr(hrm81, "run_gated", fake_run_gated)
    return log


@pytest.fixture(autouse=True)
def _clean_vdb_env(monkeypatch):
    """默认清空 VECTORDB_* 全部键(需要时用例内自行 setenv)"""
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


@pytest.fixture(autouse=True)
def _clean_agent_state():
    """三重隔离: 指标容器 + 额度边沿告警 + Agent/路由单例与调度器状态

    ★ reset_metrics 与 reset_quota_probe 必须成对(前者不能反向 import
    quota_probe, 会成 import 环); sched.reset_agents() 连带清 orchestrator
    与 router 单例, 且把 _hooks/_last_cycle 一起归零。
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
#  一、quality_agent 纯函数(§2.1 判定指标的数学底座)
# ============================================================

def test_config_from_env_defaults_match_design_doc():
    """默认值必须与设计文档 §2.1 表格原文逐字一致"""
    cfg = qa.config_from_env()
    assert cfg == qa.QualityConfig()
    assert cfg.isolated_ratio == 0.005
    assert cfg.stale_days == 90.0
    assert cfg.archive_days == 60.0
    assert cfg.archive_tail == 0.20
    assert cfg.drift_distance == 0.15
    assert cfg.synthetic_cap == 0.30
    assert cfg.scan_rows == 1000
    assert cfg.clusters == 8
    assert cfg.kmeans_enabled is True
    assert cfg.kmeans_rows == 500
    assert cfg.kmeans_iters == 4


def test_config_from_env_clamps_ratios_and_hard_caps(monkeypatch):
    """误配不得放大成本: 比例夹 [0,1], 行数/簇数/迭代夹到硬上限"""
    monkeypatch.setenv(qa.ISOLATED_RATIO_ENV, "5")
    monkeypatch.setenv(qa.SYNTHETIC_CAP_ENV, "-1")
    monkeypatch.setenv(qa.SCAN_ROWS_ENV, "99999999")
    monkeypatch.setenv(qa.CLUSTERS_ENV, "0")
    monkeypatch.setenv(qa.KMEANS_ROWS_ENV, "1")
    monkeypatch.setenv(qa.KMEANS_ITERS_ENV, "99")
    cfg = qa.config_from_env()
    assert cfg.isolated_ratio == 1.0
    assert cfg.synthetic_cap == 0.0
    assert cfg.scan_rows == qa.HARD_SCAN_CAP
    assert cfg.clusters == 1
    assert cfg.kmeans_rows == 2
    assert cfg.kmeans_iters == qa.KMEANS_MAX_ITERS


def test_config_from_env_floors_negative_days(monkeypatch):
    monkeypatch.setenv(qa.STALE_DAYS_ENV, "-5")
    monkeypatch.setenv(qa.DRIFT_DISTANCE_ENV, "-0.5")
    cfg = qa.config_from_env()
    assert cfg.stale_days == 0.0
    assert cfg.drift_distance == 0.0


def test_kmeans_switch_only_off_disables(monkeypatch):
    """空串/大小写混写都算开(与全站 *_AUTO 惯例同口径)"""
    monkeypatch.setenv(qa.KMEANS_ENV, "off")
    assert qa.config_from_env().kmeans_enabled is False
    monkeypatch.setenv(qa.KMEANS_ENV, "OFF")
    assert qa.config_from_env().kmeans_enabled is False
    monkeypatch.setenv(qa.KMEANS_ENV, "  ")
    assert qa.config_from_env().kmeans_enabled is True


def test_quality_bad_env_warns_and_falls_back(monkeypatch, caplog):
    """阈值写错不能让整轮体检崩 —— 告警 + 用默认值"""
    monkeypatch.setenv(qa.STALE_DAYS_ENV, "九十")
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        assert qa.config_from_env().stale_days == 90.0
    assert "vectordb_quality_bad_env" in caplog.text


def test_vec_of_tolerates_garbage_embedding():
    assert qa._vec_of({"embedding": [1, "0.5"]}) == [1.0, 0.5]
    assert qa._vec_of({"embedding": None}) == []
    assert qa._vec_of({}) == []
    assert qa._vec_of({"embedding": "abc"}) == []


def test_as_utc_rejects_non_datetime():
    assert qa._as_utc("2026-01-01") is None
    assert qa._as_utc(None) is None
    assert qa._as_utc(1700000000) is None


def test_as_utc_attaches_utc_to_naive():
    assert qa._as_utc(datetime(2026, 1, 1)).tzinfo == UTC


def test_age_days_clamps_future_to_zero():
    """时钟漂移(写入端时间超前)不得算出负年龄污染 P90"""
    now = utcnow()
    assert qa._age_days(now + timedelta(days=5), now) == 0.0
    assert qa._age_days(now - timedelta(days=2), now) == pytest.approx(2.0)
    assert qa._age_days("nope", now) is None


@pytest.mark.parametrize("raw, default, want", [
    ("12", 0, 12), (None, 0, 0), ("x", 7, 7), (3.9, 0, 3), (True, 0, 1)])
def test_as_int_falls_back(raw, default, want):
    assert qa._as_int(raw, default) == want


def test_sample_is_bounded_and_equidistant():
    rows = [{"id": i} for i in range(10)]
    assert [r["id"] for r in qa._sample(rows, 4)] == [0, 2, 5, 7]
    assert qa._sample(rows, 100) == rows          # n <= limit 原样返回
    assert qa._sample(rows, 0) == rows            # limit<=0 = 不抽样


def test_percentile_interpolates_and_clamps_q():
    assert qa._percentile([], 0.9) == 0.0
    assert qa._percentile([7.0], 0.9) == 7.0
    assert qa._percentile([0.0, 10.0], 0.5) == 5.0
    assert qa._percentile([1.0, 2.0, 3.0, 4.0],
                          0.9) == pytest.approx(3.7)
    assert qa._percentile([1.0, 2.0, 3.0, 4.0], 2.0) == 4.0
    assert qa._percentile([1.0, 2.0, 3.0, 4.0], -1.0) == 1.0


def test_unit_returns_none_for_zero_vector():
    assert qa._unit([0.0, 0.0]) is None
    assert qa._unit([3.0, 4.0]) == pytest.approx([0.6, 0.8])


def test_dot_requires_equal_length():
    """zip(strict=True) -> 维度不齐抛 ValueError(不是 TypeError)"""
    assert qa._dot([1.0, 0.0], [1.0, 0.0]) == 1.0
    with pytest.raises(ValueError):
        qa._dot([1.0, 0.0], [1.0, 0.0, 0.0])


def test_centroid_ignores_only_truly_empty_vectors():
    """★ [0.0, 0.0] 是非空 list -> truthy, 会被计入质心"""
    assert qa._centroid([]) == []
    assert qa._centroid([[], []]) == []
    assert qa._centroid([[0.0, 0.0]]) == [0.0, 0.0]
    assert qa._centroid([[1.0, 0.0], [0.0, 1.0]]) == [0.5, 0.5]


def test_centroid_returns_empty_on_dim_mismatch():
    assert qa._centroid([[1.0, 0.0], [1.0, 0.0, 0.0]]) == []


def test_split_by_dim_keeps_mode_and_warns(caplog):
    rows = [_row("a"), _row("b"), _row("c", vec=(1.0, 0.0, 0.0))]
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        kept, dim = qa._split_by_dim(rows)
    assert dim == 2
    assert [r["id"] for r in kept] == ["a", "b"]
    assert "vectordb_quality_dim_outlier dropped=1" in caplog.text


def test_split_by_dim_tie_prefers_smaller_dim():
    """平票取维度小者(key=(count, -dim)) —— 结论必须可复现"""
    rows = [_row("a", vec=(1.0, 0.0)), _row("b", vec=(1.0, 0.0, 0.0))]
    kept, dim = qa._split_by_dim(rows)
    assert dim == 2
    assert [r["id"] for r in kept] == ["a"]


def test_split_by_dim_all_empty_returns_zero_dim():
    assert qa._split_by_dim([_row("a", vec=())]) == ([], 0)


def test_group_by_cluster_id_skips_blank():
    rows = [_row("a", cluster_id="x"), _row("b", cluster_id="  "),
            _row("c", cluster_id=None), _row("d", cluster_id="x")]
    groups = qa._group_by_cluster_id(rows)
    assert set(groups) == {"x"}
    assert [r["id"] for r in groups["x"]] == ["a", "d"]


def test_kmeans_collapses_identical_vectors_to_one_cluster():
    """全同向量 -> 点积全等 -> 严格 > 永不成立 -> 单簇且首轮即收敛"""
    vecs = [[1.0, 0.0]] * 6
    assert qa._kmeans(vecs, 3, 4) == [0] * 6


def test_kmeans_separates_orthogonal_directions():
    vecs = [[1.0, 0.0], [1.0, 0.0], [0.0, 1.0], [0.0, 1.0]]
    assert qa._kmeans(vecs, 2, 4) == [0, 0, 1, 1]


def test_kmeans_groups_needs_at_least_two_vectors():
    assert qa._kmeans_groups([_row("a")], 8, 500, 4) == {}
    assert qa._kmeans_groups([_row("a", vec=())], 8, 500, 4) == {}


def test_kmeans_groups_prefixes_cluster_ids():
    rows = [_row(f"a{i}") for i in range(3)] + \
        [_row(f"b{i}", vec=(0.0, 1.0)) for i in range(3)]
    groups = qa._kmeans_groups(rows, 2, 500, 4)
    assert set(groups) == {"kmeans-0", "kmeans-1"}
    assert sorted(len(v) for v in groups.values()) == [3, 3]


def test_drift_distance_degenerate_inputs_are_unknown(caplog):
    """哨兵 -1.0 = 不可判定, 绝不能当成 1.0 的真告警"""
    assert qa._drift_distance([], [1.0, 0.0]) == qa.UNKNOWN
    assert qa._drift_distance([1.0, 0.0], []) == qa.UNKNOWN
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        assert qa._drift_distance([1.0, 0.0],
                                  [1.0, 0.0, 0.0]) == qa.UNKNOWN
        assert qa._drift_distance([0.0, 0.0], [1.0, 0.0]) == qa.UNKNOWN
    assert "vectordb_quality_drift_dim_mismatch" in caplog.text
    assert "vectordb_quality_drift_zero_centroid" in caplog.text


def test_drift_distance_matches_cosine_geometry():
    assert qa._drift_distance([1.0, 0.0], [1.0, 0.0]) == 0.0
    assert qa._drift_distance([1.0, 0.0],
                              [0.0, 1.0]) == pytest.approx(1.0)
    assert qa._drift_distance([1.0, 0.0],
                              [-1.0, 0.0]) == pytest.approx(2.0)


def test_split_centroids_needs_min_rows(caplog):
    rows = [_row(f"r{i}", days=30 - i) for i in range(qa.MIN_DRIFT_ROWS - 1)]
    with caplog.at_level(logging.INFO, logger="vectordb"):
        assert qa._split_centroids(rows) == ([], [])
    assert "vectordb_quality_drift_insufficient" in caplog.text


def test_split_centroids_oldest_half_is_old():
    """★ 升序排序 -> 前半是 created_at 更早(=年龄更大)的那批"""
    rows = ([_row(f"o{i}", days=30) for i in range(4)]
            + [_row(f"n{i}", vec=(0.0, 1.0), days=1) for i in range(4)])
    old, new = qa._split_centroids(rows)
    assert old == [1.0, 0.0]
    assert new == [0.0, 1.0]


# ============================================================
#  二、DataQualityAgent.evaluate(§2.1 三类判定)
# ============================================================

def test_evaluate_empty_store_sets_sentinel_gauges():
    """空库不是错误: 两个 Gauge 照写哨兵 -1.0(跳过会让面板停在旧值)"""
    report = qa.DataQualityAgent(rows=lambda: []).run_cycle()
    assert report.total == 0 and report.scanned == 0
    assert report.cluster_source == qa.CLUSTER_NONE
    assert report.min_cluster_ratio == qa.UNKNOWN
    assert report.drift_distance == qa.UNKNOWN
    assert report.findings == ()
    assert report.error == ""
    assert cm.vectordb_cluster_min_ratio.snapshot()[()] == qa.UNKNOWN
    assert cm.vectordb_drift_distance.snapshot()[()] == qa.UNKNOWN


def test_evaluate_counts_rows_before_sampling():
    rows = [_row(f"r{i}") for i in range(30)]
    report = qa.DataQualityAgent(
        rows=lambda: rows, config=_cfg(scan_rows=10)).evaluate(rows)
    assert report.total == 30 and report.scanned == 10


def test_cluster_ratio_denominator_is_clustered_not_scanned():
    """★ .env.example 明写的口径: 分母是"实际被聚类的行数"。
    用抽样行数当分母会在部分行缺 cluster_id 时稀释所有簇占比,
    直接造出成片假孤立簇告警。"""
    rows = ([_row(f"a{i}", cluster_id="x") for i in range(3)]
            + [_row(f"b{i}") for i in range(7)])
    report = qa.DataQualityAgent(
        rows=lambda: rows, config=_cfg(kmeans_enabled=False)).run_cycle()
    assert report.scanned == 10 and report.clustered == 3
    assert report.cluster_source == qa.CLUSTER_STORED
    assert report.clusters[0].ratio == pytest.approx(1.0)
    assert report.min_cluster_ratio == pytest.approx(1.0)


def test_density_unavailable_when_no_cluster_id_and_kmeans_off():
    rows = [_row(f"r{i}") for i in range(4)]
    report = qa.DataQualityAgent(
        rows=lambda: rows, config=_cfg(kmeans_enabled=False)).run_cycle()
    assert report.cluster_source == qa.CLUSTER_NONE
    assert report.clusters == ()
    assert report.min_cluster_ratio == qa.UNKNOWN


def test_kmeans_fallback_kicks_in_without_cluster_id():
    rows = ([_row(f"a{i}") for i in range(4)]
            + [_row(f"b{i}", vec=(0.0, 1.0)) for i in range(4)])
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert report.cluster_source == qa.CLUSTER_KMEANS
    assert report.clustered == 8
    # ★ 8 行 → k=min(8,8)=8, centers 取 vecs[i*n/k]=vecs[i](i=0..7);
    #   严格 ">" 择优 → 前 4 行归 vecs[0] 方向, 后 4 行归 vecs[4] 方向
    assert {c.cluster_id for c in report.clusters} \
        == {"kmeans-0", "kmeans-4"}


def test_isolated_cluster_finding_carries_cluster_id():
    """§4 阶段二验收标准1 的数据面: detail 必须含 cluster_id"""
    report = qa.DataQualityAgent(rows=_isolated_rows).run_cycle()
    assert [f.kind for f in report.findings] == [qa.KIND_ISOLATED]
    f = report.findings[0]
    assert f.detail["cluster_id"] == "thin"
    assert f.detail["size"] == 1
    assert f.detail["clustered"] == 1000
    assert f.detail["ratio"] == pytest.approx(0.001)
    assert f.detail["threshold"] == 0.005
    # ★ sample_ids / ids 都是 tuple(ClusterStat.ids 本身是 tuple)
    assert f.detail["sample_ids"] == ("thin-0",)
    assert f.ids == ("thin-0",)
    assert report.min_cluster_ratio == pytest.approx(0.001)


def test_cluster_ids_truncated_to_max_detail_ids():
    """81 行场景: thin 占比 1/81 ≈ 0.0123 > 0.005, 刻意不触发孤立簇"""
    rows = ([_row(f"b{i}", cluster_id="big") for i in range(80)]
            + [_row("t0", cluster_id="thin")])
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert report.clustered == 81
    assert report.findings == ()
    big = next(c for c in report.clusters if c.cluster_id == "big")
    thin = next(c for c in report.clusters if c.cluster_id == "thin")
    assert big.size == 80
    assert len(big.ids) == qa.MAX_DETAIL_IDS      # 截断到 50, 免日志爆量
    assert big.ratio == pytest.approx(80 / 81)
    assert thin.ids == ("t0",)
    assert qa.DEFAULT_ISOLATED_RATIO < 1 / 81


def test_synthetic_over_cap_finding():
    """§5.1 护栏: 单簇合成占比硬上限 30%"""
    rows = [_row(f"s{i}", cluster_id="s", synthetic=(i < 4))
            for i in range(10)]
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert [f.kind for f in report.findings] == [qa.KIND_SYNTHETIC_CAP]
    assert report.synthetic_rows == 4
    assert report.synthetic_ratio == pytest.approx(0.4)
    assert report.findings[0].detail == {
        "cluster_id": "s", "size": 10, "synthetic": 4,
        "synthetic_ratio": 0.4, "cap": 0.30}


def test_stale_finding_uses_p90_not_mean():
    rows = [_row(f"r{i}", days=100) for i in range(10)]
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert report.stale_p90_days == pytest.approx(100.0)
    assert [f.kind for f in report.findings] == [qa.KIND_STALE]
    assert report.findings[0].detail == {
        "p90_days": 100.0, "threshold": 90.0, "scanned": 10}


def test_stale_threshold_is_strictly_greater(monkeypatch):
    """P90 刚好压在阈值上不告警(实现是严格 >, 不是 >=)

    ★ 必须冻结时钟: _row 造行与 evaluate 内部各调一次 utcnow(),
    微秒级时差就会让年龄变成 90.0000001 > 90.0, 边界断言直接假阳性。
    """
    rows = [_row(f"r{i}", days=90) for i in range(10)]
    frozen = rows[0]["created_at"] + timedelta(days=90)
    monkeypatch.setattr(qa, "utcnow", lambda: frozen)
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert report.stale_p90_days == pytest.approx(90.0)
    assert report.findings == ()


def test_archive_needs_both_cold_tail_and_idle_days():
    """归档候选 = access_count 落在尾部分位 **且** last_accessed 超期"""
    rows = [_row("hot", access_count=100, accessed_days=200),
            _row("cold", access_count=0, accessed_days=200),
            _row("fresh", access_count=0, accessed_days=1)]
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert report.archive_ids == ("cold",)
    assert report.archive_cut == 0.0
    assert [f.kind for f in report.findings] == [qa.KIND_ARCHIVE]
    assert report.findings[0].detail == {
        "count": 1, "access_cut": 0.0, "idle_days": 60.0, "ids": ["cold"]}
    # 只有 3 行 -> 漂移不可判定, 不得混进 findings
    assert report.drift_distance == qa.UNKNOWN


def test_drift_finding_from_injected_baseline():
    rows = [_row(f"r{i}") for i in range(3)]
    report = qa.DataQualityAgent(
        rows=lambda: rows).run_cycle(baseline=[0.0, 1.0])
    assert report.drift_distance == pytest.approx(1.0)
    assert [f.kind for f in report.findings] == [qa.KIND_DRIFT]
    assert report.findings[0].detail == {"distance": 1.0, "threshold": 0.15}


def test_drift_from_split_centroids_when_no_baseline():
    rows = ([_row(f"o{i}", days=30) for i in range(4)]
            + [_row(f"n{i}", vec=(0.0, 1.0), days=1) for i in range(4)])
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert report.drift_distance == pytest.approx(1.0)
    assert qa.KIND_DRIFT in [f.kind for f in report.findings]


def test_findings_order_is_fixed():
    """五类发现的书写顺序即优先级(孤立簇 -> 合成超限 -> 过时 -> 归档 -> 漂移)"""
    rows = ([_row(f"big-{i}", cluster_id="big", days=100, accessed_days=200)
             for i in range(999)]
            + [_row("thin-0", cluster_id="thin", synthetic=True, days=100,
                    accessed_days=200)])
    report = qa.DataQualityAgent(rows=lambda: rows).run_cycle(
        baseline=[0.0, 1.0])
    kinds = [f.kind for f in report.findings]
    assert kinds == [qa.KIND_ISOLATED, qa.KIND_SYNTHETIC_CAP, qa.KIND_STALE,
                     qa.KIND_ARCHIVE, qa.KIND_DRIFT]


def test_gauges_track_latest_round():
    rows = [_row(f"r{i}", cluster_id="x") for i in range(4)]
    qa.DataQualityAgent(rows=lambda: rows).run_cycle()
    assert cm.vectordb_cluster_min_ratio.snapshot()[()] == pytest.approx(1.0)
    assert cm.vectordb_drift_distance.snapshot()[()] == qa.UNKNOWN
    qa.DataQualityAgent(rows=lambda: rows).run_cycle(baseline=[0.0, 1.0])
    assert cm.vectordb_drift_distance.snapshot()[()] == pytest.approx(1.0)


def test_findings_counter_bumped_per_kind():
    qa.DataQualityAgent(rows=_isolated_rows).run_cycle()
    snap = cm.vectordb_quality_findings_total.snapshot()
    assert snap[(qa.KIND_ISOLATED,)] == 1.0
    assert (qa.KIND_STALE,) not in snap


# ============================================================
#  三、DataQualityAgent.apply(处置动作: 只请求, 不自己落地)
# ============================================================

def test_apply_skips_empty_store():
    agent = qa.DataQualityAgent(rows=lambda: [])
    report = agent.run_cycle()
    assert agent.apply(report) == [(qa.ACT_SKIPPED, qa.RESULT_EMPTY)]


def test_apply_blocked_when_density_unavailable(caplog):
    rows = [_row(f"r{i}") for i in range(4)]
    agent = qa.DataQualityAgent(rows=lambda: rows,
                                config=_cfg(kmeans_enabled=False))
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert agent.apply(report) == [(qa.ACT_SKIPPED, qa.RESULT_BLOCKED)]
    assert "vectordb_quality_density_unavailable" in caplog.text


def test_apply_skips_errored_report():
    agent = qa.DataQualityAgent(rows=lambda: [])
    report = qa.QualityReport(error="RuntimeError: boom")
    assert agent.apply(report) == [(qa.ACT_SKIPPED, qa.RESULT_ERROR)]


def test_apply_fires_augment_for_isolated_cluster():
    fired = []
    agent = qa.DataQualityAgent(
        rows=_isolated_rows,
        augment=lambda cid, ids: fired.append((cid, tuple(ids))))
    agent.run_cycle()
    assert fired == [("thin", ("thin-0",))]
    assert cm.vectordb_agent_action_total.snapshot()[
        (qa.ACT_AUGMENT, qa.RESULT_OK)] == 1.0


def test_apply_without_callbacks_is_noop_but_still_alerts(caplog):
    """未注入回调 = 只告警不落地(全包纪律: Agent 绝不自己改数据)"""
    with caplog.at_level(logging.INFO, logger="vectordb"):
        qa.DataQualityAgent(rows=_isolated_rows).run_cycle()
    assert cm.vectordb_agent_action_total.snapshot()[
        (qa.ACT_AUGMENT, qa.RESULT_NOOP)] == 1.0
    assert "未注入回调" in caplog.text


def test_synthetic_over_cap_blocks_augment(caplog):
    """§5.1 护栏落地: 合成占比超限的簇停止增强, 需人工介入"""
    fired = []
    rows = [_row(f"s{i}", cluster_id="s", synthetic=(i < 4))
            for i in range(10)]
    agent = qa.DataQualityAgent(rows=lambda: rows,
                                augment=lambda *a: fired.append(a))
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        agent.run_cycle()
    assert fired == []
    assert cm.vectordb_agent_action_total.snapshot()[
        (qa.ACT_AUGMENT, qa.RESULT_BLOCKED)] == 1.0
    assert "vectordb_quality_augment_blocked" in caplog.text


def test_apply_fires_archive_and_retrain_hint():
    archived, hinted = [], []
    rows = [_row(f"r{i}", accessed_days=200) for i in range(3)]
    agent = qa.DataQualityAgent(
        rows=lambda: rows,
        archive=lambda ids: archived.append(tuple(ids)),
        retrain=hinted.append)
    report = agent.run_cycle(baseline=[0.0, 1.0])
    assert archived == [("r0", "r1", "r2")]
    assert hinted == [pytest.approx(1.0)]
    snap = cm.vectordb_agent_action_total.snapshot()
    assert snap[(qa.ACT_ARCHIVE, qa.RESULT_OK)] == 1.0
    assert snap[(qa.ACT_RETRAIN, qa.RESULT_OK)] == 1.0
    assert {f.kind for f in report.findings} \
        == {qa.KIND_ARCHIVE, qa.KIND_DRIFT}


def test_retrain_not_hinted_on_sentinel_drift():
    """drift = -1.0(不可判定)绝不能触发重微调提示"""
    hinted = []
    rows = [_row(f"r{i}") for i in range(3)]
    agent = qa.DataQualityAgent(rows=lambda: rows, retrain=hinted.append)
    report = agent.run_cycle()
    assert report.drift_distance == qa.UNKNOWN
    assert hinted == []
    assert (qa.ACT_RETRAIN, qa.RESULT_OK) \
        not in cm.vectordb_agent_action_total.snapshot()


def test_fire_swallows_callback_error(caplog):
    """单动作失败不中断整轮(Agent 必须自吞)"""
    def boom(cid, ids):
        raise RuntimeError("augment down")

    agent = qa.DataQualityAgent(rows=_isolated_rows, augment=boom)
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert report.error == ""
    assert cm.vectordb_agent_action_total.snapshot()[
        (qa.ACT_AUGMENT, qa.RESULT_ERROR)] == 1.0
    assert "vectordb_quality_augment_error" in caplog.text


# ============================================================
#  四、DataQualityAgent 取数与 run_cycle 外壳
# ============================================================

def test_fetch_rows_uses_injected_hook():
    rows = [_row("a")]
    agent = qa.DataQualityAgent(rows=lambda: rows)
    assert agent.fetch_rows() is not rows          # 返回副本
    assert [r["id"] for r in agent.fetch_rows()] == ["a"]


def test_fetch_rows_treats_none_hook_result_as_empty():
    assert qa.DataQualityAgent(rows=lambda: None).fetch_rows() == []


def test_fetch_rows_defaults_to_store_singleton(monkeypatch):
    """未注入 rows 时走 store 单例(★ 会触真实 lancedb, 故打桩)"""
    rows = [_row("a"), _row("b")]
    monkeypatch.setattr(vs, "get_store", lambda: _FakeStore(rows))
    got = qa.DataQualityAgent().fetch_rows()
    assert [r["id"] for r in got] == ["a", "b"]


def test_run_cycle_rows_argument_overrides_hook():
    hook_rows = [_row(f"h{i}") for i in range(5)]
    inline_rows = [_row("x")]
    agent = qa.DataQualityAgent(rows=lambda: hook_rows)
    report = agent.run_cycle(rows=inline_rows)
    assert report.total == 1 and report.scanned == 1


def test_run_cycle_self_swallows_exception(caplog):
    def bad():
        raise RuntimeError("store down")

    agent = qa.DataQualityAgent(rows=bad)
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert report.error == "RuntimeError: store down"
    assert cm.vectordb_agent_runs_total.snapshot()[
        (qa.AGENT_NAME, qa.RESULT_ERROR)] == 1.0
    assert "vectordb_quality_cycle_error" in caplog.text


def test_run_cycle_sets_elapsed_and_ok_counter(caplog):
    """evaluate 本身不写 elapsed_seconds, 由 run_cycle 的 replace 补"""
    agent = qa.DataQualityAgent(rows=lambda: [_row("a")])
    assert agent.evaluate([_row("a")]).elapsed_seconds == 0.0
    with caplog.at_level(logging.INFO, logger="vectordb"):
        report = agent.run_cycle()
    assert report.elapsed_seconds > 0.0
    assert cm.vectordb_agent_runs_total.snapshot()[
        (qa.AGENT_NAME, qa.RESULT_OK)] == 1.0
    assert "vectordb_quality_cycle_done" in caplog.text


def test_resolve_config_prefers_injected():
    cfg = _cfg(scan_rows=7)
    assert qa.DataQualityAgent(config=cfg).resolve_config() is cfg
    assert qa.DataQualityAgent().resolve_config() == qa.QualityConfig()


def test_quality_agent_exports_are_stable():
    """★ 类名是 Finding 不是 QualityFinding; __all__ 是对外契约"""
    assert "Finding" in qa.__all__
    assert "QualityFinding" not in qa.__all__
    assert not hasattr(qa, "QualityFinding")
    for name in qa.__all__:
        assert hasattr(qa, name)


# ============================================================
#  五、orchestrator 配置与额度/GPU 探测(§2.3)
# ============================================================

def test_orch_config_defaults_and_env_clamps(monkeypatch):
    assert oc.config_from_env() == oc.OrchestratorConfig(60.0, 3, 300.0)
    monkeypatch.setenv(oc.TTL_ENV, "999999")
    monkeypatch.setenv(oc.BREAKER_FAILS_ENV, "0")
    monkeypatch.setenv(oc.BREAKER_COOLDOWN_ENV, "-5")
    cfg = oc.config_from_env()
    assert cfg.ttl_seconds == oc.TTL_MAX_SECONDS       # 告警最多滞后 1 小时
    assert cfg.breaker_fails == 1
    assert cfg.breaker_cooldown == 0.0


def test_orch_breaker_fails_upper_bound(monkeypatch):
    monkeypatch.setenv(oc.BREAKER_FAILS_ENV, "99999")
    assert oc.config_from_env().breaker_fails == oc.BREAKER_FAILS_MAX


def test_orch_bad_env_warns_and_falls_back(monkeypatch, caplog):
    monkeypatch.setenv(oc.TTL_ENV, "六十")
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        assert oc.config_from_env().ttl_seconds == oc.DEFAULT_TTL_SECONDS
    assert "vectordb_orch_bad_env" in caplog.text


def test_observe_caches_probe_within_ttl():
    """observe() 在 embed 热路径上, 无缓存会把慢探测放大到每次检索"""
    calls = []
    agent = oc.ResourceOrchestrator(probe=_probe(0.9, calls=calls),
                                    config=_ocfg(ttl_seconds=3600))
    agent._cached_at = -1e9          # 强制首轮必刷(免依赖机器 uptime)
    s1 = agent.observe()
    s2 = agent.observe()
    assert len(calls) == 1
    assert s1.quota.remaining_ratio == 0.9
    assert s2.quota.remaining_ratio == 0.9
    assert s1.gpu.ready is False and s1.gpu.load == 1.0
    assert cm.vectordb_agent_action_total.snapshot()[
        (oc.ACT_OBSERVE, oc.RESULT_OK)] == 1.0


def test_observe_refreshes_every_round_when_ttl_zero():
    calls = []
    agent = oc.ResourceOrchestrator(probe=_probe(0.5, calls=calls),
                                    config=_ocfg(ttl_seconds=0))
    agent.observe()
    agent.observe()
    assert len(calls) == 2
    assert cm.vectordb_agent_action_total.snapshot()[
        (oc.ACT_OBSERVE, oc.RESULT_OK)] == 2.0


def test_observe_reports_unknown_when_probe_wired_but_blind():
    """探针接线却采不到 -> unknown=True: 路由侧告警但按充足处理"""
    agent = oc.ResourceOrchestrator(probe=_probe(None), config=_ocfg())
    agent._cached_at = -1e9
    state = agent.observe()
    assert state.quota.unknown is True
    assert cm.vectordb_agent_action_total.snapshot()[
        (oc.ACT_OBSERVE, oc.RESULT_UNKNOWN)] == 1.0


def test_observe_without_probe_is_disabled_source():
    agent = oc.ResourceOrchestrator(config=_ocfg())
    agent._cached_at = -1e9
    state = agent.observe()
    assert state.quota.unknown is False
    assert state.quota.remaining_ratio == 1.0
    assert agent.run_cycle().source == qp.SOURCE_DISABLED


def test_gpu_probe_absent_defaults_to_unavailable():
    """探测缺失 -> ready=False/load=1.0(满载), 绝不会被误判为空闲"""
    agent = oc.ResourceOrchestrator(probe=_probe(0.9), config=_ocfg())
    report = agent.run_cycle()
    assert report.gpu_probed is False
    assert report.gpu_ready is False
    assert report.gpu_load == 1.0


def test_gpu_probe_wired_and_idle_enables_local_track():
    agent = oc.ResourceOrchestrator(probe=_probe(0.9),
                                    gpu_probe=lambda: sr.GpuState(True, 0.1),
                                    config=_ocfg())
    report = agent.run_cycle()
    assert report.gpu_probed is True
    assert report.gpu_ready is True and report.gpu_load == 0.1
    assert report.route == sr.LOCAL_GPU
    assert report.reason == "gpu_idle"


@pytest.mark.parametrize("bad", [None, "ready", 1, sr.RouterState()])
def test_gpu_probe_bad_payload_is_neutralised(caplog, bad):
    agent = oc.ResourceOrchestrator(gpu_probe=lambda: bad, config=_ocfg())
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert report.gpu_ready is False and report.gpu_load == 1.0
    if bad is None:
        assert "vectordb_orch_gpu_probe_bad_type" not in caplog.text
    else:
        assert "vectordb_orch_gpu_probe_bad_type" in caplog.text


def test_gpu_probe_exception_is_contained(caplog):
    def boom():
        raise RuntimeError("nvidia-smi down")

    agent = oc.ResourceOrchestrator(gpu_probe=boom, config=_ocfg())
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert report.gpu_ready is False
    assert report.error == ""
    assert "vectordb_orch_gpu_probe_error" in caplog.text


# ============================================================
#  六、GPU 轨熔断(§4 阶段一验收标准2: 劣化 < 200ms 的机制面)
# ============================================================

def test_breaker_ignores_non_gpu_routes():
    """★ 只熔断 GPU 轨: ALI 是决策树终极兜底, 熔断它会双轨全瘫"""
    agent = oc.ResourceOrchestrator(config=_ocfg(breaker_fails=1))
    for _ in range(5):
        assert agent.record_result(sr.ALI_API_FALLBACK, False) \
            == oc.BREAKER_CLOSED
    assert agent._gpu_fails == 0
    assert (oc.ACT_BREAKER, oc.BREAKER_OPEN) \
        not in cm.vectordb_agent_action_total.snapshot()


def test_breaker_opens_after_configured_failures():
    agent = oc.ResourceOrchestrator(config=_ocfg(breaker_fails=2,
                                                 breaker_cooldown=300))
    assert agent.record_result(sr.LOCAL_GPU, False) == oc.BREAKER_CLOSED
    assert agent.record_result(sr.FORCE_GPU, False) == oc.BREAKER_OPEN
    assert agent._gpu_fails == 2
    assert cm.vectordb_agent_action_total.snapshot()[
        (oc.ACT_BREAKER, oc.BREAKER_OPEN)] == 1.0


def test_breaker_open_is_not_re_alerted_during_cooldown(caplog):
    agent = oc.ResourceOrchestrator(config=_ocfg(breaker_fails=1))
    agent.record_result(sr.GPU_BATCH, False)
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        for _ in range(3):
            assert agent.record_result(sr.GPU_BATCH, False) \
                == oc.BREAKER_OPEN
    assert cm.vectordb_agent_action_total.snapshot()[
        (oc.ACT_BREAKER, oc.BREAKER_OPEN)] == 1.0      # 只告警一次
    assert caplog.text.count("vectordb_orch_breaker_open") == 1


def test_breaker_closes_immediately_on_gpu_success(caplog):
    """ok=True 立即闭合 —— 比等冷却期更快恢复零边际成本的本地轨"""
    agent = oc.ResourceOrchestrator(config=_ocfg(breaker_fails=1))
    agent.record_result(sr.LOCAL_GPU, False)
    with caplog.at_level(logging.INFO, logger="vectordb"):
        assert agent.record_result(sr.LOCAL_GPU, True) == oc.BREAKER_CLOSED
    assert agent._gpu_fails == 0
    assert cm.vectordb_agent_action_total.snapshot()[
        (oc.ACT_BREAKER, oc.BREAKER_CLOSED)] == 1.0
    assert "vectordb_orch_breaker_close" in caplog.text


def test_breaker_shields_gpu_during_cooldown_then_recovers():
    agent = oc.ResourceOrchestrator(
        gpu_probe=lambda: sr.GpuState(True, 0.1),
        config=_ocfg(ttl_seconds=0, breaker_cooldown=300))
    agent.observe()
    agent._breaker = oc.BREAKER_OPEN
    agent._opened_at = time.monotonic()
    assert agent.observe().gpu.ready is False        # 冷却中: 屏蔽 GPU 轨
    assert (oc.ACT_BREAKER, oc.BREAKER_CLOSED) \
        not in cm.vectordb_agent_action_total.snapshot()

    agent._opened_at -= 1000                         # 冷却期已满
    state = agent.observe()
    assert state.gpu.ready is True and state.gpu.load == 0.1
    assert agent._breaker == oc.BREAKER_CLOSED
    assert agent._gpu_fails == 0
    assert cm.vectordb_agent_action_total.snapshot()[
        (oc.ACT_BREAKER, oc.BREAKER_CLOSED)] == 1.0


def test_breaker_override_bypasses_probe_cache():
    """熔断覆写每轮生效, 不受 TTL 影响(否则冷却期内还会继续撞 GPU)"""
    agent = oc.ResourceOrchestrator(gpu_probe=lambda: sr.GpuState(True, 0.1),
                                    config=_ocfg(ttl_seconds=3600))
    agent._cached_at = -1e9
    assert agent.observe().gpu.ready is True
    agent._breaker = oc.BREAKER_OPEN
    agent._opened_at = time.monotonic()
    assert agent.observe().gpu.ready is False        # 命中缓存仍被覆写


def test_reset_clears_cache_breaker_and_reading():
    agent = oc.ResourceOrchestrator(probe=_probe(0.5),
                                    config=_ocfg(breaker_fails=1,
                                                 ttl_seconds=3600))
    agent._cached_at = -1e9
    agent.observe()
    agent.record_result(sr.LOCAL_GPU, False)
    assert agent._breaker == oc.BREAKER_OPEN
    agent.reset()
    assert agent._breaker == oc.BREAKER_CLOSED
    assert agent._gpu_fails == 0
    assert agent._cached_at == -1.0
    assert agent._opened_at == 0.0
    assert agent._reading == qp.QuotaReading()
    assert agent._gpu == sr.GpuState()


# ============================================================
#  七、供给决策(§5 风险1「已用 80% 即预警切 GPU」)
# ============================================================

def test_supply_not_counted_when_quota_ok():
    """level=ok 时刻意不计数, 免淹没真信号"""
    agent = oc.ResourceOrchestrator(probe=_probe(0.9), config=_ocfg())
    report = agent.run_cycle()
    assert report.level == qp.LEVEL_OK
    assert oc.ACT_SUPPLY not in {a for a, _ in report.actions}


@pytest.mark.parametrize("ratio, level", [(0.1, qp.LEVEL_WARN),
                                          (0.01, qp.LEVEL_CRITICAL)])
def test_supply_noop_without_callback(ratio, level, caplog):
    """★ 硬约束: 未注入 gpu_supply 只告警不开机(开机 = 真实按量计费)"""
    agent = oc.ResourceOrchestrator(probe=_probe(ratio), config=_ocfg())
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert report.level == level
    assert (oc.ACT_SUPPLY, oc.RESULT_NOOP) in report.actions
    assert "vectordb_orch_supply_noop" in caplog.text


def test_supply_unneeded_when_gpu_already_ready(caplog):
    agent = oc.ResourceOrchestrator(probe=_probe(0.1),
                                    gpu_probe=lambda: sr.GpuState(True, 0.2),
                                    config=_ocfg())
    with caplog.at_level(logging.INFO, logger="vectordb"):
        report = agent.run_cycle()
    assert report.gpu_ready is True
    assert (oc.ACT_SUPPLY, oc.RESULT_EMPTY) in report.actions
    assert "vectordb_orch_supply_unneeded" in caplog.text


def test_supply_callback_receives_level():
    seen = []
    agent = oc.ResourceOrchestrator(probe=_probe(0.1),
                                    gpu_supply=seen.append,
                                    config=_ocfg())
    report = agent.run_cycle()
    assert seen == [qp.LEVEL_WARN]
    assert (oc.ACT_SUPPLY, oc.RESULT_OK) in report.actions


def test_supply_callback_error_is_contained(caplog):
    """开机失败不能让本轮 Agent 挂掉(调度循环因此可无条件继续)"""
    def boom(level):
        raise RuntimeError("autodl 503")

    agent = oc.ResourceOrchestrator(probe=_probe(0.01), gpu_supply=boom,
                                    config=_ocfg())
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert report.error == ""
    assert (oc.ACT_SUPPLY, oc.RESULT_ERROR) in report.actions
    assert "vectordb_orch_supply_error" in caplog.text


def test_local_quota_estimate_drives_level(monkeypatch):
    """未接探针时退化为本地 embed 批次推算(source=local)"""
    monkeypatch.setenv(qp.MONTHLY_CALLS_ENV, "100")
    cm._llm_daily[time.strftime("%Y%m%d")][qp.EMBED_METHOD] = {
        "ok": 90, "error": 0}
    agent = oc.ResourceOrchestrator(config=_ocfg())
    report = agent.run_cycle()
    assert report.source == qp.SOURCE_LOCAL
    assert report.used == 90 and report.total == 100
    assert report.remaining_ratio == pytest.approx(0.1)
    assert report.level == qp.LEVEL_WARN


# ============================================================
#  八、路由自检 / 接线 / run_cycle 外壳
# ============================================================

def test_acceptance_2_route_flips_when_quota_drops():
    """★ §4 阶段二验收标准2: 路由策略能根据额度动态调整

    额度充足 -> ALI_API_FALLBACK(默认兜底轨);
    额度降到 VECTORDB_QUOTA_SAFE_THRESHOLD(0.2) 以下 -> FORCE_GPU。
    """
    ratio = [0.9]
    agent = oc.ResourceOrchestrator(probe=lambda: ratio[0],
                                    config=_ocfg(ttl_seconds=0))
    ok = agent.decide()
    assert (ok.route, ok.reason) == (sr.ALI_API_FALLBACK, "gpu_not_ready")
    assert ok.uses_gpu is False

    ratio[0] = 0.1                      # 已用 90%, §5 风险1 预警线
    low = agent.decide()
    assert (low.route, low.reason) == (sr.FORCE_GPU, "quota_low")
    assert low.uses_gpu is True

    snap = cm.vectordb_route_total.snapshot()
    assert snap[(sr.ALI_API_FALLBACK, "gpu_not_ready")] == 1.0
    assert snap[(sr.FORCE_GPU, "quota_low")] == 1.0


def test_decide_does_not_touch_global_router_singleton():
    before = sr.get_router()
    oc.ResourceOrchestrator(probe=_probe(0.9), config=_ocfg()).decide()
    assert sr.get_router() is before


def test_bind_router_replaces_global_singleton():
    """★ 必须重建单例: get_router 对已存在实例传 state= 会被静默忽略"""
    agent = oc.ResourceOrchestrator(probe=_probe(0.9),
                                    config=_ocfg(ttl_seconds=0))
    before = sr.get_router()
    router = agent.bind_router()
    assert router is not before
    assert sr.get_router() is router
    assert router.decide().route == sr.ALI_API_FALLBACK


def test_bind_router_accepts_custom_embedders():
    agent = oc.ResourceOrchestrator(probe=_probe(0.9),
                                    config=_ocfg(ttl_seconds=0))
    router = agent.bind_router(ali_embed=lambda texts: [[1.0]] * len(texts),
                               gpu_embed=None)
    vecs, decided = router.embed(["连衣裙"])
    assert vecs == [[1.0]]
    assert decided.route == sr.ALI_API_FALLBACK


def test_run_cycle_forces_probe_refresh_ignoring_ttl():
    """run_cycle 是调度器的周期预热, 无条件强刷(不吃 observe 的 TTL)"""
    calls = []
    agent = oc.ResourceOrchestrator(probe=_probe(0.9, calls=calls),
                                    config=_ocfg(ttl_seconds=3600))
    agent.run_cycle()
    agent.run_cycle()
    assert len(calls) == 2


def test_run_cycle_report_is_complete_and_ok_counted(caplog):
    agent = oc.ResourceOrchestrator(probe=_probe(0.9),
                                    gpu_probe=lambda: sr.GpuState(True, 0.2),
                                    config=_ocfg())
    with caplog.at_level(logging.INFO, logger="vectordb"):
        report = agent.run_cycle()
    assert report.error == ""
    assert report.elapsed_seconds > 0.0
    assert report.source == qp.SOURCE_PROBE
    assert report.breaker == oc.BREAKER_CLOSED and report.gpu_fails == 0
    assert report.route == sr.LOCAL_GPU
    assert (oc.ACT_OBSERVE, oc.RESULT_OK) in report.actions
    assert cm.vectordb_agent_runs_total.snapshot()[
        (oc.AGENT_NAME, oc.RESULT_OK)] == 1.0
    assert "vectordb_orch_cycle_done" in caplog.text


def test_run_cycle_month_argument_is_honoured(monkeypatch):
    monkeypatch.setenv(qp.MONTHLY_CALLS_ENV, "100")
    cm._llm_daily["20260101"][qp.EMBED_METHOD] = {"ok": 40, "error": 0}
    cm._llm_daily[time.strftime("%Y%m%d")][qp.EMBED_METHOD] = {
        "ok": 10, "error": 0}
    report = oc.ResourceOrchestrator(config=_ocfg()).run_cycle(month="202601")
    assert report.used == 40
    assert report.remaining_ratio == pytest.approx(0.6)


def test_run_cycle_error_branch_is_self_swallowed(monkeypatch, caplog):
    """★ run_cycle 的 error 分支只能从锁外的 decide() 触发 ——
    _refresh_locked 自己吞了 read_quota 的异常。"""
    class _BadRouter:
        def __init__(self, *a, **kw):
            pass

        def decide(self, query=None):
            raise RuntimeError("router down")

    monkeypatch.setattr(oc, "SmartRouter", _BadRouter)
    agent = oc.ResourceOrchestrator(probe=_probe(0.9), config=_ocfg())
    with caplog.at_level(logging.WARNING, logger="vectordb"):
        report = agent.run_cycle()
    assert report.error.startswith("RuntimeError:")
    assert report.route == ""
    assert (oc.ACT_OBSERVE, oc.RESULT_OK) in report.actions
    assert cm.vectordb_agent_runs_total.snapshot()[
        (oc.AGENT_NAME, oc.RESULT_ERROR)] == 1.0
    assert "vectordb_orch_cycle_error" in caplog.text


def test_quota_probe_error_is_contained_and_retried_next_round(
        monkeypatch, caplog):
    """额度采集崩了不能拖垮检索链路, 且**不写缓存** -> 下一轮必重试

    ★ 不能断言 calls == [1, 1]: _refresh_locked 的 except 分支在
    self._cached_at = now 之前 return, 缓存时间戳保持 -1.0, 于是同一轮
    内 decide()->observe() 会再探一次。用增量断言才稳。
    """
    calls: list[int] = []

    def bad_read(probe=None, *, month=None):
        calls.append(1)
        raise RuntimeError("read_quota down")

    monkeypatch.setattr(oc, "read_quota", bad_read)
    agent = oc.ResourceOrchestrator(probe=_probe(0.5),
                                    config=_ocfg(ttl_seconds=3600))
    with caplog.at_level(logging.INFO, logger="vectordb"):
        r1 = agent.run_cycle()
        seen = len(calls)
        assert seen >= 1
        r2 = agent.run_cycle()
    assert len(calls) > seen
    assert (oc.ACT_OBSERVE, oc.RESULT_ERROR) in r1.actions
    assert r1.error == "" and r2.error == ""
    assert cm.vectordb_agent_runs_total.snapshot()[
        (oc.AGENT_NAME, oc.RESULT_OK)] == 2.0
    assert "vectordb_orch_quota_error" in caplog.text


def test_get_orchestrator_is_lazy_singleton():
    """熔断计数与额度缓存都是实例级的, 多实例会让熔断态分裂"""
    a = oc.get_orchestrator(probe=_probe(0.5))
    b = oc.get_orchestrator(probe=_probe(0.1))     # kwargs 被静默忽略
    assert a is b
    assert a._probe is b._probe
    oc.reset_orchestrator()
    c = oc.get_orchestrator()
    assert c is not a and c._probe is None


def test_reset_orchestrator_also_resets_router():
    """已绑定的 SmartRouter 持有旧实例的 observe, 不清会留幽灵"""
    agent = oc.get_orchestrator(probe=_probe(0.9))
    bound = agent.bind_router()
    oc.reset_orchestrator()
    assert sr.get_router() is not bound


def test_orchestrator_exports_are_stable():
    for name in oc.__all__:
        assert hasattr(oc, name)
    assert "ResourceOrchestrator" in oc.__all__
    assert oc.SUPPLY_LEVELS == (qp.LEVEL_WARN, qp.LEVEL_CRITICAL)


# ============================================================
#  九、调度器(验收标准1 的驱动源)
# ============================================================

def test_scheduler_enabled_defaults_on(monkeypatch):
    assert sched.scheduler_enabled() is True
    monkeypatch.setenv("VECTORDB_AGENT_AUTO", "on")
    assert sched.scheduler_enabled() is True
    for off in ("off", "OFF", " off "):
        monkeypatch.setenv("VECTORDB_AGENT_AUTO", off)
        assert sched.scheduler_enabled() is False


def test_interval_seconds_defaults_and_floor(monkeypatch):
    assert sched.interval_seconds() == sched.DEFAULT_INTERVAL == 86400
    monkeypatch.setenv("VECTORDB_AGENT_INTERVAL_SECONDS", "120")
    assert sched.interval_seconds() == 120
    monkeypatch.setenv("VECTORDB_AGENT_INTERVAL_SECONDS", "1")
    assert sched.interval_seconds() == sched.MIN_INTERVAL      # 防忙循环
    monkeypatch.setenv("VECTORDB_AGENT_INTERVAL_SECONDS", "-5")
    assert sched.interval_seconds() == sched.MIN_INTERVAL


@pytest.mark.parametrize("raw", ["abc", "60.5", ""])
def test_interval_seconds_bad_value_falls_back(monkeypatch, raw):
    monkeypatch.setenv("VECTORDB_AGENT_INTERVAL_SECONDS", raw)
    assert sched.interval_seconds() == sched.DEFAULT_INTERVAL


def test_install_hooks_rejects_unknown_key():
    """拼错键名必须当场炸, 不能静默丢弃(否则"以为注入了其实没有")"""
    with pytest.raises(TypeError) as ei:
        sched.install_hooks(nope=1, rows=lambda: [])
    assert "nope" in str(ei.value)
    assert sched._hooks == {}              # ★ 先校验后写入, 不污染


def test_hook_keys_match_agent_constructors():
    """hook 键名与各 Agent __init__ 逐字对齐"""
    qparams = set(inspect.signature(qa.DataQualityAgent.__init__).parameters)
    oparams = set(inspect.signature(
        oc.ResourceOrchestrator.__init__).parameters)
    eparams = set(inspect.signature(
        evo.ModelEvolutionAgent.__init__).parameters)
    assert set(sched._QUALITY_HOOKS) <= qparams - {"self", "config"}
    assert set(sched._ORCH_HOOKS) <= oparams - {"self", "config"}
    assert set(sched._EVOLUTION_HOOKS) <= eparams - {"self", "config"}
    assert set(sched.HOOK_KEYS) \
        == (set(sched._QUALITY_HOOKS) | set(sched._ORCH_HOOKS)
            | set(sched._EVOLUTION_HOOKS))
    assert len(sched.HOOK_KEYS) == len(set(sched.HOOK_KEYS))


def test_install_hooks_rebuilds_agents():
    """install_hooks 连带清空实例: "旧熔断态 + 新探针"比干净重建更危险"""
    sched.install_hooks(rows=lambda: [])
    first = sched.get_quality_agent()
    sched.install_hooks(rows=lambda: [])
    assert sched.get_quality_agent() is not first


def test_hooks_are_routed_to_the_right_agent():
    def rows():
        return []

    def supply(level):
        return None

    probe = _probe(0.5)
    sched.install_hooks(rows=rows, probe=probe, gpu_supply=supply)

    quality = sched.get_quality_agent()
    assert quality._rows is rows
    assert quality._augment is None and quality._retrain is None

    orch = sched.get_resource_agent()
    assert orch._probe is probe
    assert orch._gpu_supply is supply
    assert orch._gpu_probe is None


def test_get_resource_agent_returns_global_singleton():
    sched.install_hooks(probe=_probe(0.5))
    assert sched.get_resource_agent() is oc.get_orchestrator()
    assert sched.get_resource_agent() is sched.get_resource_agent()


def test_agents_are_built_lazily():
    assert sched._quality is None and sched._orch is None
    sched.get_quality_agent()
    assert sched._quality is not None and sched._orch is None


def test_quality_summary_is_json_safe_and_ids_are_counted():
    report = qa.QualityReport(
        total=5, scanned=5, clustered=4, cluster_source=qa.CLUSTER_KMEANS,
        findings=(qa.Finding(qa.KIND_STALE, {"p90_days": 120.0}),),
        min_cluster_ratio=0.25, drift_distance=qa.UNKNOWN,
        stale_p90_days=120.5, synthetic_ratio=1 / 3,
        archive_ids=tuple(f"id-{i}" for i in range(60)), error="",
        elapsed_seconds=0.12345)
    s = sched._quality_summary(report)
    json.dumps(s)                            # 摘要必须可 JSON 化
    assert s["findings"] == [qa.KIND_STALE]   # 只留 kind, 不留 detail
    assert s["archive_ids"] == 60             # ★ 只留条数, 避免日志爆量
    assert s["min_cluster_ratio"] == 0.25
    assert s["drift_distance"] == qa.UNKNOWN
    assert s["stale_p90_days"] == 120.5
    assert s["synthetic_ratio"] == round(1 / 3, 6)
    assert s["elapsed_seconds"] == 0.123
    assert set(s) == {"total", "scanned", "clustered", "cluster_source",
                      "findings", "min_cluster_ratio", "drift_distance",
                      "stale_p90_days", "synthetic_ratio", "archive_ids",
                      "error", "elapsed_seconds"}


def test_orch_summary_compresses_actions():
    report = oc.OrchestratorReport(
        remaining_ratio=0.1234567, source=qp.SOURCE_PROBE,
        level=qp.LEVEL_WARN, gpu_ready=True, gpu_load=0.5, gpu_probed=True,
        breaker=oc.BREAKER_CLOSED, gpu_fails=0, route=sr.FORCE_GPU,
        reason="quota_low",
        actions=((oc.ACT_OBSERVE, oc.RESULT_OK),
                 (oc.ACT_SUPPLY, oc.RESULT_NOOP)),
        error="", elapsed_seconds=0.5)
    s = sched._orch_summary(report)
    json.dumps(s)
    assert s["remaining_ratio"] == 0.123457
    assert s["gpu_load"] == 0.5
    assert s["actions"] == ["observe:ok", "supply:noop"]
    assert s["route"] == sr.FORCE_GPU and s["reason"] == "quota_low"


def test_run_sync_cycle_reports_all_agents():
    """三个 Agent 一轮体检的摘要都必须落账(阶段三新增 evolution 段)"""
    sched.install_hooks(rows=lambda: [_row("a")], probe=_probe(0.9))
    s = sched._run_sync_cycle()
    assert set(s) == {"scanned_at", "quality", "orchestrator", "evolution"}
    assert s["quality"]["total"] == 1
    assert s["orchestrator"]["source"] == qp.SOURCE_PROBE
    # ★ 未注入任何进化回调: 必须是"什么都没落地"而不是"假装上线了"
    assert s["evolution"]["promoted_version"] == ""
    assert s["evolution"]["train_result"] in {"", evo.RESULT_NOOP,
                                              evo.RESULT_EMPTY}
    datetime.fromisoformat(s["scanned_at"])       # 必须是合法 ISO8601


def test_run_agent_cycle_caches_summary():
    sched.install_hooks(rows=lambda: [_row("a")], probe=_probe(0.9))
    assert sched.last_cycle() == {}
    summary = asyncio.run(sched.run_agent_cycle())
    assert sched.last_cycle() is summary
    json.dumps(summary)
    snap = cm.vectordb_agent_runs_total.snapshot()
    assert snap[(qa.AGENT_NAME, qa.RESULT_OK)] == 1.0
    assert snap[(oc.AGENT_NAME, qa.RESULT_OK)] == 1.0


def test_run_agent_cycle_logs_one_line(caplog):
    """一轮体检只打一行汇总(不留 N 行刷屏, 便于 Grafana Loki 检索)"""
    sched.install_hooks(rows=lambda: [_row("a")], probe=_probe(0.9))
    with caplog.at_level(logging.INFO):
        asyncio.run(sched.run_agent_cycle())
    assert "vectordb_agent_cycle_done" in caplog.text
    assert "scanned=1" in caplog.text


def test_loop_runs_first_round_then_waits(monkeypatch):
    """启动即首轮, 之后按 interval 休眠(不空转烧 CPU)"""
    monkeypatch.setenv("VECTORDB_AGENT_INTERVAL_SECONDS", "3600")
    gate = _install_fake_gate(monkeypatch)
    sched.install_hooks(rows=lambda: [_row("a")])

    async def scenario():
        task = asyncio.get_running_loop().create_task(sched._loop())
        await asyncio.sleep(0.05)
        assert len(gate) == 1                       # 只跑了一轮就睡了
        assert gate[0][0] == sched.MODULE_ID
        assert gate[0][1] is sched.run_agent_cycle
        assert not task.done()
        assert sched.last_cycle()["quality"]["total"] == 1
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_loop_keeps_running_after_a_failed_round(monkeypatch, caplog):
    """fail-soft: 闸门自身崩掉只告警不退出循环(第二道保险)"""
    monkeypatch.setenv("VECTORDB_AGENT_INTERVAL_SECONDS", "3600")
    sched.install_hooks(rows=lambda: [])
    seen = []

    async def boom(module_id, run):
        seen.append(module_id)
        raise RuntimeError("hrm gate down")

    monkeypatch.setattr(hrm81, "run_gated", boom)

    async def scenario():
        task = asyncio.get_running_loop().create_task(sched._loop())
        await asyncio.sleep(0.05)
        assert not task.done()                      # ★ 异常没把循环带崩
        assert seen == [sched.MODULE_ID]
        assert sched.last_cycle() == {}             # 本轮无产出
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "向量库 Agent 体检异常" in caplog.text


def test_loop_tolerates_deferred_round(monkeypatch):
    """81号 HRM 高水位暂缓: 闸门返回 None, 本轮不体检且不留半截状态"""
    monkeypatch.setenv("VECTORDB_AGENT_INTERVAL_SECONDS", "3600")
    gate = _install_fake_gate(monkeypatch, defer=True)
    sched.install_hooks(rows=lambda: [_row("a")])

    async def scenario():
        task = asyncio.get_running_loop().create_task(sched._loop())
        await asyncio.sleep(0.05)
        assert [g[0] for g in gate] == [sched.MODULE_ID]
        assert sched.last_cycle() == {}             # ★ 暂缓 == 什么都没发生
        assert not task.done()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_start_scheduler_needs_running_loop(caplog):
    """无事件循环时只告警返回 False(不抛异常拖垮 lifespan 启动)"""
    with caplog.at_level(logging.WARNING):
        assert sched.start_scheduler() is False
    assert "无运行中事件循环" in caplog.text
    assert sched.scheduler_running() is False


def test_start_scheduler_respects_auto_off(monkeypatch, caplog):
    monkeypatch.setenv("VECTORDB_AGENT_AUTO", "off")
    with caplog.at_level(logging.INFO):
        assert sched.start_scheduler() is False
    assert "disabled" in caplog.text


def test_start_stop_scheduler_is_idempotent(monkeypatch):
    _install_fake_gate(monkeypatch)
    sched.install_hooks(rows=lambda: [_row("a")])

    async def scenario():
        assert sched.start_scheduler() is True
        task = sched._task                       # ★ stop 会置 None, 先存
        assert sched.scheduler_running() is True
        assert sched.start_scheduler() is True   # 重复启动不新建任务
        assert sched._task is task
        sched.stop_scheduler()
        assert sched._task is None
        assert sched.scheduler_running() is False
        sched.stop_scheduler()                   # 重复停止安全
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


# ============================================================
#  十、硬约束闸门与两条验收标准(§4 阶段二 / §5 风险1)
# ============================================================

# ★ AST 白名单闸门(.env.example L429 明写"AST 白名单闸门见
#   test_vectordb_p2.py"): Agent 层只许依赖标准库 + 本仓已知模块。
#   任何新增 import 都会让下面两个用例直接红灯, 而不是等上线才发现
#   Agent 偷偷把 AutoDL 开机链拉进了 import 图。
_AGENT_IMPORT_WHITELIST = {
    qa: {"__future__", "collections", "collections.abc", "core.metrics",
         "core.vectordb.schema", "core.vectordb.store", "dataclasses",
         "datetime", "logging", "math", "os", "time"},
    oc: {"__future__", "collections.abc", "core.metrics", "dataclasses",
         "logging", "os", "threading", "time",
         "core.vectordb.quota_probe", "core.vectordb.smart_router"},
    # ★ 阶段三: zlib 是刻意的(crc32 做确定性 A/B 分桶, 内置 hash() 受
    #   PYTHONHASHSEED 影响会让同一 query 重启后换桶, 分流失去可比性)
    evo: {"__future__", "collections.abc", "core.metrics", "dataclasses",
          "logging", "math", "os", "time", "zlib",
          "core.vectordb.store"},
    sched: {"asyncio", "datetime", "logging", "os", "typing",
            "core.vectordb.agents.evolution_agent",
            "core.vectordb.agents.orchestrator",
            "core.vectordb.agents.quality_agent", "services.hrm81_service"},
}

# 代码节点里绝不允许出现的名字(docstring 里的说明文字是 Constant, 不计)
_AGENT_BANNED_IDS = {
    "AutoDLPool", "autodl_pool", "pool", "compute", "acquire", "release",
    "adh_power", "paramiko", "subprocess", "socket", "urllib", "requests",
    "httpx",
}


def _module_imports(mod) -> set[str]:
    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def _module_code_ids(mod) -> set[str]:
    """收集模块源码里的全部标识符与属性名(跳过字符串常量)"""
    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    ids: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            ids.add(node.id)
        elif isinstance(node, ast.Attribute):
            ids.add(node.attr)
    return ids


@pytest.mark.parametrize("mod", [qa, oc, evo, sched])
def test_agent_imports_stay_within_whitelist(mod):
    got = _module_imports(mod)
    assert got <= _AGENT_IMPORT_WHITELIST[mod], got - _AGENT_IMPORT_WHITELIST[mod]


@pytest.mark.parametrize("mod", [qa, oc, evo, sched])
def test_agent_never_touches_gpu_pool(mod):
    """★ .env.example L428 硬约束: Agent 只做"判定 + 请求",
    绝不 import core.compute.autodl_pool —— 那会真实开机并按量计费。"""
    assert not (_module_code_ids(mod) & _AGENT_BANNED_IDS)


def test_module_id_is_not_hrm_gated():
    """vectordb_agent 未登记进 81号 BATCH_GATED 名单

    ★ 刻意如此: 它是纯本地空扫(不开机/不出网/不删数据), 没有理由
    在系统高水位时被暂缓。真接入了才会被闸门误伤 —— 这条断言把
    "不接入"这个决定钉住, 防止后人顺手加进名单。
    """
    assert sched.MODULE_ID not in hrm81.BATCH_GATED
    assert not hrm81.MODULE_REGISTRY.get(sched.MODULE_ID)


def test_acceptance_1_isolated_cluster_alerted_in_one_cycle(caplog):
    """★ §4 阶段二验收标准1: 下一个定时周期内输出含 cluster_id 的告警

    走完整调度链路(hooks 注入 -> run_agent_cycle), 而不是直接调
    Agent —— 验收标准考核的是"定时周期"这个整体行为。
    """
    sched.install_hooks(rows=_isolated_rows, probe=_probe(0.9))
    with caplog.at_level(logging.WARNING):
        summary = asyncio.run(sched.run_agent_cycle())

    assert summary["quality"]["findings"] == [qa.KIND_ISOLATED]
    assert "vectordb_quality_finding" in caplog.text
    assert qa.KIND_ISOLATED in caplog.text
    assert "'cluster_id': 'thin'" in caplog.text      # ★ 必须含 cluster_id
    # 未注入 augment 回调 -> 只告警不落地(全包纪律)
    actions = cm.vectordb_agent_action_total.snapshot()
    assert actions[(qa.ACT_AUGMENT, qa.RESULT_NOOP)] == 1.0


def test_all_agent_env_keys_are_documented():
    """三模块的 *_ENV 常量必须逐个出现在 .env.example(防漏配)"""
    text = (Path(__file__).parent / ".env.example").read_text("utf-8")
    for key in sorted(_ENV_KEYS):
        assert key in text, key


def test_metrics_text_exposes_agent_observability():
    """.env.example L488-495 登记的四个可观测面必须真的渲染出来"""
    qa.DataQualityAgent(rows=_isolated_rows).run_cycle()
    oc.ResourceOrchestrator(probe=_probe(0.9)).run_cycle()
    text = metrics_text()
    for name in ("app_vectordb_agent_runs_total",
                 "app_vectordb_agent_action_total",
                 "app_vectordb_quality_findings_total",
                 "app_vectordb_cluster_min_ratio",
                 "app_vectordb_drift_distance"):
        assert f"# TYPE {name} " in text
    assert ('app_vectordb_quality_findings_total'
            f'{{kind="{qa.KIND_ISOLATED}"}} 1.0') in text
    assert f"app_vectordb_cluster_min_ratio {0.001}" in text
