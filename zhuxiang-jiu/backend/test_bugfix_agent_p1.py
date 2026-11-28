"""代码BUG及代码错误修复Agent · P1 测试(仲裁/剪枝/晋升/隔离/发布/回滚/准确率/观测面)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_bugfix_agent_p1.py -q -o log_cli=false

三条铁规则 → 具体测试的可指认映射(不许只写在文档里):
    ① 以正确为标准   test_gate_check_module_scope_* / test_publish_refuses_*
    ② 不正确则回滚   test_rollback_* / test_full_cycle_*
    ③ 记忆错误进化   test_accuracy_*

隔离口径同 P0: BUGFIX_HOME 指向 tmp_path, 绝不触碰仓库真实的 .trae/。
其中两个门禁测试会真跑 ruff subprocess(module 作用域 + repo 作用域各一次)——
这是刻意的: 门禁不真跑一次, 铁规则①就退化成文档里的一句口号。
"""
import hashlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import services.bugfix_capture_service as capture
import services.bugfix_embed_service as emb
import services.bugfix_memory_service as memory
import services.bugfix_rules_service as rs
import services.bugfix_store_service as store
from routes.bugfix_routes import register_bugfix_routes

AI_SECURITY = "def load(name):\n    return eval(name)\n"
HUMAN_SECURITY = "def load(name):\n    import ast\n    return ast.literal_eval(name)\n"
SEC_FILE = "services/demo_loader.py"
EVAL_STATEMENT = "禁止使用 eval 解析用户输入"


@pytest.fixture()
def bugfix_home(tmp_path, monkeypatch):
    """硬隔离: 重定向工作区根, 并清掉一切会改变判定分支的 env(与 P0 同口径)"""
    monkeypatch.setenv("BUGFIX_HOME", str(tmp_path))
    monkeypatch.setenv("BUGFIX_VECTOR_BACKEND", "memory")
    for key in ("BUGFIX_LLM_BASE", "BUGFIX_EMBED_MODEL", "BUGFIX_VECTOR_URI",
                "BUGFIX_GATE_SKIP", "BUGFIX_GATE_PYTEST", "BUGFIX_GATE_SCOPE"):
        monkeypatch.delenv(key, raising=False)
    memory.reset()
    store.init_db()
    yield tmp_path
    memory.reset()


# =============================================================== 造数工具
def _seed(rule_id, statement, *, category="Security", priority=9, action="deny",
          condition=None, hits=0, confidence=0.85, synthetic=True, depends_on=None,
          status=store.STATUS_CANDIDATE):
    """造一条规则主档。

    hit_count 只能靠 bump_hit 累加, 不能在 upsert 里直接写 —— upsert_rule 的
    ON CONFLICT 刻意不更新 hit_count/last_hit_at: 命中数是观测到的事实,
    不是可以随手覆写的配置项, 否则「连续两次命中才晋升」可以被伪造。
    """
    rec = {"rule_id": rule_id, "category": category, "rule_statement": statement,
           "trigger_scenario": "", "bad_practice": "", "good_practice": "",
           "confidence": confidence, "priority": priority, "action": action,
           "condition": {"scope": "global"} if condition is None else condition,
           "depends_on": depends_on or [], "status": status, "hit_count": 0,
           "is_synthetic": synthetic, "emb_backend": emb.HASH_BACKEND,
           "source_file": SEC_FILE, "source_type": "manual_edit"}
    store.upsert_rule(rec)
    for _ in range(hits):
        store.bump_hit(rule_id)
    return rec


def _vectorize(rule_id, text=None):
    """直写向量行, 绕开 put_rule。

    put_rule 会把语义近重复的规则合并掉, 而去重测试的前提恰恰是「库里已经躺着
    两条同义规则」(阈值被调过 / 历史数据跨 embedding 后端混存)—— 走 put_rule
    就永远造不出这个前置状态。
    """
    rec = store.get_rule(rule_id)
    vec = emb.hash_embed(text or rec["rule_statement"])
    memory.vector_store().upsert(
        [memory._row_of(rec, vec, memory.quality_of(rec["confidence"], rec["hit_count"]))])


def _client(home):
    """观测面用全新空 app 装配, 不 import main —— main 会拉起整个后端依赖图"""
    app = FastAPI()
    register_bugfix_routes(app)
    assert home is not None
    return TestClient(app)


# =============================================================== 冲突仲裁原语
def test_condition_overlap_is_jaccard_on_keys_not_values():
    """只比键集合不比值: 值(文件路径/语言)每次都变, 拿值比会永远检测不出同类冲突"""
    assert rs.condition_overlap({"scope": "global", "category": "Security"},
                                {"scope": "file", "category": "Performance"}) == 1.0
    assert rs.condition_overlap({"scope": "global"},
                                {"scope": "global", "category": "Security"}) == 0.5
    assert rs.condition_overlap({}, {}) == 1.0
    assert rs.condition_overlap({"scope": "global"}, {"category": "Security"}) == 0.0


def test_action_oppose_recognises_three_pairs_case_insensitively():
    assert rs.action_oppose("allow", "deny") is True
    assert rs.action_oppose("BLOCK", "pass") is True
    assert rs.action_oppose("enable", "disable") is True
    assert rs.action_oppose("deny", "deny") is False
    assert rs.action_oppose("deny", "block") is False
    assert rs.action_oppose("", "") is False


def test_detect_conflicts_picks_higher_priority_as_winner():
    hi = {"rule_id": "bf-hi", "action": "block", "priority": 9, "condition": {"scope": "global"}}
    lo = {"rule_id": "bf-lo", "action": "pass", "priority": 4, "condition": {"scope": "global"}}
    out = rs.detect_conflicts([hi, lo])
    assert len(out) == 1
    c = out[0]
    assert (c["rule_a"], c["rule_b"], c["winner"]) == ("bf-hi", "bf-lo", "bf-hi")
    assert c["conflict_type"] == "action_oppose"
    assert (c["score"], c["resolve_suggest"]) == (1.0, "保留高优先级规则 bf-hi")


def test_detect_conflicts_ignores_low_condition_overlap():
    a = {"rule_id": "bf-a", "action": "deny", "priority": 9, "condition": {"scope": "global"}}
    b = {"rule_id": "bf-b", "action": "allow", "priority": 9,
         "condition": {"scope": "global", "category": "Security", "language": "py"}}
    assert rs.detect_conflicts([a, b]) == []          # Jaccard = 1/3 < 0.7


def test_detect_cycles_finds_cycle_and_ignores_dangling_dependency():
    rules = [{"rule_id": "bf-a", "depends_on": ["bf-b"]},
             {"rule_id": "bf-b", "depends_on": ["bf-a", "bf-ghost"]}]
    cycles = rs.detect_cycles(rules)
    assert len(cycles) == 1
    assert set(cycles[0]) == {"bf-a", "bf-b"}         # bf-ghost 是悬空依赖, 不构成环


def test_detect_cycles_returns_empty_for_dag():
    rules = [{"rule_id": "bf-a", "depends_on": ["bf-b"]},
             {"rule_id": "bf-b", "depends_on": ["bf-c"]},
             {"rule_id": "bf-c", "depends_on": []}]
    assert rs.detect_cycles(rules) == []


def test_prune_low_priority_drops_style_noise():
    """MIN_PRIORITY=3 天然滤掉 Style(priority=2) —— 蓝本风险④的分层加载落点"""
    rules = [{"rule_id": "bf-style", "priority": 2}, {"rule_id": "bf-sec", "priority": 3}]
    assert [r["rule_id"] for r in rs.prune_low_priority(rules)] == ["bf-sec"]


def test_prune_conflict_rules_drops_rule_b_when_priority_ties():
    rules = [{"rule_id": "bf-a", "priority": 5}, {"rule_id": "bf-b", "priority": 5}]
    kept, dropped = rs.prune_conflict_rules(rules, [{"rule_a": "bf-a", "rule_b": "bf-b"}])
    assert [r["rule_id"] for r in kept] == ["bf-a"]
    assert dropped == ["bf-b"]


def test_render_rules_md_sorts_by_priority_desc_then_rule_id():
    def mk(rid, prio, cat):
        return {"rule_id": rid, "priority": prio, "category": cat, "action": "deny",
                "confidence": 0.8, "hit_count": 0, "rule_statement": f"陈述-{rid}"}

    md = rs.render_rules_md([mk("bf-low", 4, "Style"), mk("bf-b", 9, "Security"),
                             mk("bf-a", 9, "Security")], "T")
    assert md.startswith("# T\n")
    assert rs.MD_NOTE in md
    assert md.index("bf-a") < md.index("bf-b") < md.index("bf-low")


# =============================================================== 向量去重(带分区铁律)
def test_dedup_by_vector_merges_same_statement_within_partition(bugfix_home):
    _seed("bf-keep", EVAL_STATEMENT, priority=9)
    _seed("bf-dup", EVAL_STATEMENT, priority=4)
    _vectorize("bf-keep")
    _vectorize("bf-dup")
    kept, removed = rs.dedup_by_vector(store.list_rules())
    assert [r["rule_id"] for r in kept] == ["bf-keep"]      # 高优先级者留
    assert removed == ["bf-dup"]


def test_dedup_by_vector_never_merges_across_synthetic_partition(bugfix_home):
    """降级铁律: hash-md5 兜底向量与真模型向量不在同一语义空间, 跨分区比对
    会产生伪去重(静默删掉好规则)。这是不可逆的数据损坏, 必须钉死。"""
    _seed("bf-real", EVAL_STATEMENT, synthetic=False)
    _seed("bf-hash", EVAL_STATEMENT, synthetic=True)
    _vectorize("bf-real")
    _vectorize("bf-hash")
    kept, removed = rs.dedup_by_vector(store.list_rules())
    assert removed == []
    assert len(kept) == 2


def test_dedup_by_vector_keeps_rules_without_vector_row(bugfix_home):
    """主档有向量无(stats.drift 兜住的场景)不能被误删"""
    _seed("bf-novector", EVAL_STATEMENT)
    kept, removed = rs.dedup_by_vector(store.list_rules())
    assert [r["rule_id"] for r in kept] == ["bf-novector"]
    assert removed == []


# =============================================================== 安全硬规则只读隔离
def test_rules_path_rejects_unknown_names_and_traversal(bugfix_home):
    assert rs.rules_path(rs.AUTO_LEARNED_FILE).name == rs.AUTO_LEARNED_FILE
    assert rs.rules_path(rs.SECURITY_HARD_FILE).name == rs.SECURITY_HARD_FILE
    for bad in ("../../evil.md", "auto-learned.md.bak", "", "SECURITY-HARD-CODED.MD"):
        with pytest.raises(ValueError):
            rs.rules_path(bad)


def test_write_rules_file_refuses_security_hard_coded(bugfix_home):
    with pytest.raises(PermissionError):
        rs.write_rules_file(rs.SECURITY_HARD_FILE, "# 被学习回路改写\n")
    assert rs.read_file(rs.SECURITY_HARD_FILE) == ""        # 一个字都没落盘


def test_files_status_marks_only_two_files_writable(bugfix_home):
    st = rs.files_status()
    assert set(st) == {rs.AUTO_LEARNED_FILE, rs.CANDIDATE_FILE, rs.SECURITY_HARD_FILE}
    assert st[rs.SECURITY_HARD_FILE]["writable_by_agent"] is False
    assert st[rs.AUTO_LEARNED_FILE]["writable_by_agent"] is True
    assert st[rs.AUTO_LEARNED_FILE]["exists"] is False


def test_verify_isolation_detects_tamper_against_baseline(bugfix_home):
    p = store.rules_dir() / rs.SECURITY_HARD_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# 禁止硬编码密钥\n", encoding="utf-8")
    assert rs.verify_isolation()["note"] == "基线未登记"
    rs.record_hard_rules_baseline()
    ok = rs.verify_isolation()
    assert (ok["tampered"], ok["note"], ok["writable_by_agent"]) == (False, "一致", False)
    p.write_text("# 禁止硬编码密钥\n# 例外: 测试环境可以明文\n", encoding="utf-8")
    bad = rs.verify_isolation()
    assert (bad["tampered"], bad["note"]) == (True, "被篡改")
    assert bad["sha256"] != bad["baseline"]


# =============================================================== 候选区晋升
def test_promote_candidates_requires_two_hits_global_scope_and_confidence(bugfix_home):
    """蓝本风险①: 连续两次命中才晋升; 风险②: 单文件/业务特例永不进全局注入"""
    _seed("bf-ok", "S1", hits=2, confidence=0.85, condition={"scope": "global"})
    _seed("bf-onehit", "S2", hits=1, confidence=0.95, condition={"scope": "global"})
    _seed("bf-filescope", "S3", hits=5, confidence=0.90, condition={"scope": "file"})
    _seed("bf-lowconf", "S4", hits=3, confidence=0.55, condition={"scope": "global"})
    res = rs.promote_candidates()
    assert res["promoted"] == ["bf-ok"]
    assert res["count"] == 1
    assert {b["rule_id"]: b["reason"] for b in res["blocked"]} == {
        "bf-onehit": "below_threshold", "bf-filescope": "scope=file",
        "bf-lowconf": "below_threshold"}
    assert store.get_rule("bf-ok")["status"] == store.STATUS_PROMOTED
    assert store.get_rule("bf-filescope")["status"] == store.STATUS_CANDIDATE


def test_promote_candidates_writes_audit_trail(bugfix_home):
    _seed("bf-ok", "S", hits=2, confidence=0.85)
    rs.promote_candidates()
    rows = store.list_ledger(event="promote")
    assert len(rows) == 1
    assert rows[0]["verdict"] == "unknown"      # 晋升不是对错裁决, 不许污染准确率分母
    assert rows[0]["rule_id"] == "bf-ok"
    assert "scope=global" in rows[0]["detail"]


# =============================================================== 发布
def test_publish_writes_both_rule_files(bugfix_home):
    _seed("bf-ok", EVAL_STATEMENT, hits=2, confidence=0.85)
    _seed("bf-cand", "候选规则不进主文件", hits=0, confidence=0.9)
    res = rs.publish(batch_id="pub-t1", run_gate=True)
    assert (res["success"], res["rule_count"], res["candidate_count"]) == (True, 1, 1)
    auto = rs.read_file(rs.AUTO_LEARNED_FILE)
    assert EVAL_STATEMENT in auto
    assert "候选规则不进主文件" not in auto        # 蓝本风险①: 候选默认不注入 system prompt
    assert "候选规则不进主文件" in rs.read_file(rs.CANDIDATE_FILE)
    assert res["checksum"] == hashlib.sha256(auto.encode("utf-8")).hexdigest()
    assert store.latest_batch("published")["batch_id"] == "pub-t1"


def test_publish_stamps_candidate_file_with_do_not_execute_banner(bugfix_home):
    """候选区必须自带「禁止执行」横幅。

    Trae CN 会热加载 .trae/rules/ 下的全部 md, 而蓝本的 Hook 只读 auto-learned.md。
    少了这段横幅, 未过门禁的候选规则一旦被当项目规则执行, 铁规则①当场失效。
    """
    _seed("bf-cand", "候选规则不进主文件", hits=0, confidence=0.9)
    res = rs.publish(batch_id="pub-t2", run_gate=True)
    assert (res["success"], res["rule_count"], res["candidate_count"]) == (True, 0, 1)
    cand = rs.read_file(rs.CANDIDATE_FILE)
    auto = rs.read_file(rs.AUTO_LEARNED_FILE)
    assert rs.CANDIDATE_NOTE in cand
    assert "禁止注入 system prompt" in cand
    assert rs.CANDIDATE_NOTE not in auto              # 主文件不该带候选区横幅
    assert rs.MD_NOTE in auto


def test_publish_refuses_and_blocks_batch_when_gate_incorrect(bugfix_home):
    """铁规则①: 门禁不过 => 一个字都不许落盘, 且批次留 blocked 痕迹"""
    _seed("bf-ok", EVAL_STATEMENT, hits=2, confidence=0.85)
    res = rs.publish(batch_id="pub-bad", run_gate=False)
    assert (res["success"], res["reason"]) == (False, "gate_failed")
    assert res["gate"]["verdict"] == "unknown"        # 跳过门禁不谎报 correct
    assert rs.read_file(rs.AUTO_LEARNED_FILE) == ""
    rows = [r for r in store.list_batches(limit=10) if r["batch_id"] == "pub-bad"]
    assert (rows[0]["status"], rows[0]["gate_ok"]) == ("blocked", 0)
    gate_rows = store.list_ledger(event="gate")
    assert (len(gate_rows), gate_rows[0]["verdict"]) == (1, "unknown")


def test_publish_dry_run_computes_without_writing(bugfix_home):
    _seed("bf-ok", EVAL_STATEMENT, hits=2, confidence=0.85)
    res = rs.publish(batch_id="pub-dry", run_gate=True, dry_run=True)
    assert (res["success"], res["dry_run"]) == (True, True)
    assert rs.read_file(rs.AUTO_LEARNED_FILE) == ""
    assert store.list_batches(limit=5) == []          # dry_run 不建批次
    assert EVAL_STATEMENT in res["preview"]
    assert res["arbitrate"]["ok_rules"] == ["bf-ok"]


def test_publish_accepts_external_gate_verdict(bugfix_home):
    """CI 已裁决过的门禁结果可直接透传, 避免在发布链路里重复跑一遍 ruff"""
    _seed("bf-ok", EVAL_STATEMENT, hits=2, confidence=0.85)
    res = rs.publish(batch_id="pub-ci",
                     run_gate={"ok": True, "scope": "ci", "note": "ci ruff clean"})
    assert res["success"] is True
    assert res["gate"]["scope"] == "ci"
    assert res["gate"]["verdict"] == "correct"
    assert store.list_ledger(event="gate")[0]["scope"] == "ci"


# =============================================================== 回滚(铁规则②)
def test_rollback_restores_previous_content_and_demotes_whole_batch(bugfix_home):
    _seed("bf-r1", "第一版规则", hits=2, confidence=0.85)
    assert rs.publish(batch_id="pub-r1", run_gate=True)["success"] is True
    content_v1 = rs.read_file(rs.AUTO_LEARNED_FILE)

    _seed("bf-r2", "第二版规则", hits=2, confidence=0.85, status=store.STATUS_PROMOTED)
    assert rs.publish(batch_id="pub-r2", run_gate=True)["success"] is True
    assert "第二版规则" in rs.read_file(rs.AUTO_LEARNED_FILE)

    res = rs.rollback()
    assert (res["success"], res["batch_id"], res["restored"]) == (True, "pub-r2", True)
    assert rs.read_file(rs.AUTO_LEARNED_FILE) == content_v1   # 落盘回到第一版
    assert sorted(res["rule_ids"]) == ["bf-r1", "bf-r2"]      # 整批打回, 不只是新增那条
    assert res["demoted"] == 2
    assert store.get_rule("bf-r1")["status"] == store.STATUS_CANDIDATE
    assert store.get_rule("bf-r1") is not None                # 刻意不删规则: 状态即审计证据
    assert store.latest_batch(store.STATUS_ROLLED_BACK)["batch_id"] == "pub-r2"


def test_rollback_records_incorrect_verdict_into_accuracy(bugfix_home):
    _seed("bf-r1", "规则", hits=2, confidence=0.85)
    rs.publish(batch_id="pub-x", run_gate=True)
    rs.rollback(note="上线后发现学错了")
    rows = store.list_ledger(event="rollback")
    assert len(rows) == 1
    assert rows[0]["verdict"] == "incorrect"       # 回滚即承认这一批「不正确」
    assert rows[0]["batch_id"] == "pub-x"
    assert rows[0]["rule_id"] == ""                # 归因到批次, 不冤枉单条规则
    assert "上线后发现学错了" in rows[0]["detail"]
    assert "demoted=1" in rows[0]["detail"]


def test_rollback_without_published_batch_is_a_noop(bugfix_home):
    res = rs.rollback(batch_id="pub-ghost")
    assert res == {"success": False, "reason": "no_published_batch", "batch_id": "pub-ghost"}
    assert store.list_ledger(event="rollback") == []      # 没回滚就不该记 incorrect


def test_restore_rejects_missing_backup(bugfix_home):
    assert rs.restore("") is False
    assert rs.restore(str(bugfix_home / "nope.md")) is False


# =============================================================== 仲裁流水线
def test_arbitrate_runs_four_steps_and_logs_each(bugfix_home):
    _seed("bf-keep", EVAL_STATEMENT, priority=9, action="deny")
    _seed("bf-conflict", "允许使用 eval", priority=4, action="allow")
    _seed("bf-style", "命名规范统一", priority=2, category="Style")
    res = rs.arbitrate(rules=store.list_rules())
    assert res["success"] is True
    assert len(res["log"]) == 4
    assert res["ok_rules"] == ["bf-keep"]
    assert res["pruned_rules"] == ["bf-conflict", "bf-style"]
    assert res["dedup_removed"] == []
    # 两对而不是"一对": bf-style 的 action 也是默认 deny, 于是它跟 allow 的
    # bf-conflict 同样构成对立 —— 级联冲突必须一次全查出来, 不能只报第一对。
    # 顺序由 list_rules 的 priority DESC 决定, rule_a 恒为列表里靠前那条。
    assert [(c["rule_a"], c["rule_b"], c["winner"]) for c in res["conflict_list"]] == [
        ("bf-keep", "bf-conflict", "bf-keep"),
        ("bf-conflict", "bf-style", "bf-conflict"),
    ]
    assert res["cycle_rules"] == []
    steps = {r["step"] for r in store.list_arbiter_log(batch_id=res["batch_id"])}
    assert steps == {"dedup", "cycle", "conflict", "prune"}
    assert store.get_rule("bf-style")["status"] == store.STATUS_PRUNED
    assert store.get_rule("bf-conflict")["status"] == store.STATUS_PRUNED


def test_arbitrate_reports_dependency_cycle_without_deleting_rules(bugfix_home):
    """环路属于提炼器脏数据, 交人工裁决 —— 自动删规则的代价比留着更高"""
    _seed("bf-a", "规则A", depends_on=["bf-b"])
    _seed("bf-b", "规则B", depends_on=["bf-a"])
    res = rs.arbitrate(rules=store.list_rules())
    assert len(res["cycle_rules"]) == 1
    assert set(res["cycle_rules"][0]) == {"bf-a", "bf-b"}
    assert store.get_rule("bf-a")["status"] == store.STATUS_CANDIDATE


# =============================================================== 准确率(铁规则③)
def test_accuracy_excludes_unknown_from_denominator(bugfix_home):
    for _ in range(3):
        store.ledger("gate", "correct")
    store.ledger("gate", "incorrect")
    for _ in range(5):
        store.ledger("distill", "unknown")
    acc = rs.accuracy()
    assert (acc["correct"], acc["incorrect"], acc["unknown"]) == (3, 1, 5)
    assert (acc["judged"], acc["accuracy"]) == (4, 0.75)
    assert acc["by_event"]["gate"] == {"correct": 3, "incorrect": 1, "unknown": 0}
    assert acc["note"] == "分母只含已裁决条目(correct+incorrect), unknown 不计入"


def test_accuracy_is_none_when_nothing_judged(bugfix_home):
    store.ledger("distill", "unknown")
    acc = rs.accuracy()
    assert (acc["judged"], acc["accuracy"]) == (0, None)


def test_accuracy_names_the_wrong_memories(bugfix_home):
    """错误记忆必须可指名道姓查出来 —— 这是「进化准确率」与「打个分数」的区别"""
    _seed("bf-bad", "错误的规则: 允许 eval", category="Security")
    store.ledger("promote", "incorrect", rule_id="bf-bad", detail="上线后引发越权")
    store.ledger("rollback", "incorrect", batch_id="pub-1")
    acc = rs.accuracy()
    assert acc["wrong_rule_ids"] == ["bf-bad"]
    assert len(acc["wrong_events"]) == 2
    wm = acc["wrong_memories"][0]
    assert (wm["rule_id"], wm["status"], wm["category"]) == (
        "bf-bad", store.STATUS_CANDIDATE, "Security")
    assert wm["rule_statement"] == "错误的规则: 允许 eval"
    assert wm["events"] == ["promote"]


def test_accuracy_reports_missing_rule_as_missing(bugfix_home):
    store.ledger("distill", "incorrect", rule_id="bf-ghost")
    wm = rs.accuracy()["wrong_memories"][0]
    assert (wm["rule_id"], wm["status"]) == ("bf-ghost", "missing")


# =============================================================== 门禁(真跑 ruff)
def test_gate_check_module_scope_passes_on_own_files(bugfix_home):
    res = rs.gate_check()
    assert res["scope"] == "module"
    assert any(t.endswith("test_bugfix_agent_p1.py") for t in res["targets"])
    assert any(t.endswith("services/bugfix_rules_service.py") for t in res["targets"])
    assert res["ok"] is True, res["note"]
    assert (res["verdict"], res["skipped"]) == ("correct", False)
    assert [c["name"] for c in res["checks"]] == ["ruff"]   # pytest 默认关: 540 个测试拖不起


def test_gate_check_skip_reports_unknown_not_correct(bugfix_home, monkeypatch):
    """BUGFIX_GATE_SKIP=on 可以放行, 但不许把 verdict 谎报成 correct"""
    monkeypatch.setenv("BUGFIX_GATE_SKIP", "on")
    res = rs.gate_check(scope="repo")        # 全仓现存 1747 处历史告警, 必挂
    assert res["scope"] == "repo"
    assert res["targets"] == ["."]
    assert (res["ok"], res["skipped"], res["verdict"]) == (True, True, "unknown")


# =============================================================== 端到端回路
def test_full_cycle_from_correction_to_publish_to_rollback(bugfix_home):
    capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY)
    capture.capture_file_diff(SEC_FILE, HUMAN_SECURITY, "s1")
    run = capture.run_once()
    assert (run["scanned"], run["distilled"], run["invalid"], run["failed"]) == (1, 1, 0, 0)
    rid = store.list_pending("done", 1)[0]["rule_id"]

    assert rs.promote_candidates()["promoted"] == []       # 首次命中前不许晋升
    memory.record_hit(rid)
    memory.record_hit(rid)
    assert rs.promote_candidates()["promoted"] == [rid]    # 连续两次命中才晋升

    pub = rs.publish(run_gate=True)
    assert pub["success"] is True
    assert "eval" in rs.read_file(rs.AUTO_LEARNED_FILE)

    acc = rs.accuracy()
    assert (acc["correct"], acc["incorrect"], acc["accuracy"]) == (2, 0, 1.0)

    rb = rs.rollback(note="回归测试发现规则过严")
    assert (rb["success"], rb["restored"], rb["demoted"]) == (True, True, 1)
    assert rs.read_file(rs.AUTO_LEARNED_FILE) == ""        # 首轮回滚回到空文件占位
    acc2 = rs.accuracy()
    assert (acc2["correct"], acc2["incorrect"]) == (2, 1)
    assert acc2["accuracy"] == 0.6667
    assert acc2["wrong_rule_ids"] == []                    # 归因到批次, 不冤枉单条规则


# =============================================================== 观测面 routes
def test_routes_status_and_accuracy_contract(bugfix_home):
    c = _client(bugfix_home)
    body = c.get("/api/bugfix/status").json()
    assert body["success"] is True
    assert set(body) >= {"rules", "vector", "files", "isolation", "accuracy",
                         "wrong_rule_ids", "latest_batch", "pending", "thresholds"}
    assert body["thresholds"]["promote_min_hits"] == capture.PROMOTE_MIN_HITS
    assert body["thresholds"]["dedup_min_score"] == memory.DEDUP_MIN_SCORE
    assert c.get("/api/bugfix/accuracy?limit_wrong=5").json()["judged"] == 0


def test_routes_recall_requires_text_and_validates_range(bugfix_home):
    c = _client(bugfix_home)
    assert c.get("/api/bugfix/recall").status_code == 422
    assert c.get("/api/bugfix/recall?text=").status_code == 422
    assert c.get("/api/bugfix/accuracy?limit_wrong=0").status_code == 422
    assert c.get("/api/bugfix/rules?limit=0").status_code == 422
    body = c.get("/api/bugfix/recall?text=禁止 eval").json()
    assert body["success"] is True
    assert body["embedding"]["degraded"] is True


def test_routes_rules_and_pending_endpoints(bugfix_home):
    _seed("bf-a", "规则A", hits=1)
    _seed("bf-b", "规则B", status=store.STATUS_PROMOTED)
    c = _client(bugfix_home)
    assert c.get("/api/bugfix/rules").json()["count"] == 2
    promoted = c.get("/api/bugfix/rules?status=promoted").json()
    assert [r["rule_id"] for r in promoted["data"]] == ["bf-b"]
    assert c.get("/api/bugfix/rules?category=Security").json()["count"] == 2
    assert c.get("/api/bugfix/rules?category=Style").json()["count"] == 0
    pend = c.get("/api/bugfix/pending?status=all").json()
    assert (pend["count"], pend["counts"]["total"]) == (0, 0)
    assert c.get("/api/bugfix/files").json()["isolation"]["note"] == "基线未登记"
    assert c.get("/api/bugfix/embedding").json()["data"]["dim"] == emb.EMBED_DIM


def test_routes_expose_no_decision_endpoints(bugfix_home):
    """决策面刻意不做 HTTP: publish/rollback 会改变 AI 下次行为, 匿名可达等于让
    任何能访问 8000 端口的人改写规则库 —— 与铁规则②要求的可审计回滚相冲突。"""
    c = _client(bugfix_home)
    found = [(r.path, m) for r in c.app.routes for m in getattr(r, "methods", set())
             if r.path.startswith("/api/bugfix")]
    assert len(found) == 10
    assert {m for _, m in found} == {"GET"}
