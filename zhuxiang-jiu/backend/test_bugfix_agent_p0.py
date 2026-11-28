"""代码BUG及代码错误修复Agent · P0 测试(捕获三路信号 / 确定性提炼 / 落库 / 零 key 向量封装)

运行方式(cwd 必须是 zhuxiang-jiu/backend):
    python -m pytest test_bugfix_agent_p0.py -q -o log_cli=false

验收口径(铁规则①「以正确为标准」): 本文件被 gate_check 的 module 作用域 glob
`test_bugfix*.py` 收进去, 与回路自有文件一起受 ruff 判罚 —— 测试自己写脏了,
发布就发不出去。这是刻意的: 门禁不能只判生产代码而放过验证代码。

隔离口径: BUGFIX_HOME 指向 tmp_path, DB / 规则目录 / 向量库全部落在临时目录,
绝不触碰仓库真实的 .trae/shadow-learn.db。memory.reset() 清模块级向量实例缓存。
"""
import pytest

import services.bugfix_capture_service as capture
import services.bugfix_embed_service as emb
import services.bugfix_memory_service as memory
import services.bugfix_store_service as store

# AI 原始产出 vs 人工终稿 —— 两组精确样本, 期望值全部手算(见各测试注释)
AI_SECURITY = "def load(name):\n    return eval(name)\n"
HUMAN_SECURITY = "def load(name):\n    import ast\n    return ast.literal_eval(name)\n"
AI_PERF = ("def list_orders(uid):\n    rows = []\n    for oid in order_ids(uid):\n"
           "        rows.append(db.query(oid))\n    return rows\n")
HUMAN_PERF = "def list_orders(uid):\n    return db.query_batch(order_ids(uid))\n"
HACK_CODE = "def f(a):\n    print(a)\n    return a\n"
SEC_FILE = "services/demo_loader.py"


@pytest.fixture()
def bugfix_home(tmp_path, monkeypatch):
    """硬隔离: 重定向工作区根, 并清掉一切会改变判定分支的 env"""
    monkeypatch.setenv("BUGFIX_HOME", str(tmp_path))
    monkeypatch.setenv("BUGFIX_VECTOR_BACKEND", "memory")
    for key in ("BUGFIX_LLM_BASE", "BUGFIX_EMBED_MODEL", "BUGFIX_VECTOR_URI",
                "BUGFIX_GATE_SKIP", "BUGFIX_GATE_PYTEST", "BUGFIX_GATE_SCOPE"):
        monkeypatch.delenv(key, raising=False)
    memory.reset()
    store.init_db()
    yield tmp_path
    memory.reset()


# =============================================================== 向量封装(零 key)
def test_hash_embed_is_deterministic_unit_and_right_dim():
    """hash-md5-1024 兜底后端: 同文同向量、维度对齐 EMBED_DIM、L2 归一"""
    text = "禁止使用 eval() 执行动态代码"
    vec_a, tag_a = emb.embed_text(text)
    vec_b, tag_b = emb.embed_text(text)
    assert tag_a == emb.HASH_BACKEND
    assert tag_b == emb.HASH_BACKEND
    assert vec_a == vec_b
    assert len(vec_a) == emb.EMBED_DIM == 1024
    # 逐维 round(6) 会引入 ~1e-5 量级误差, 故用 1e-2 容差而不是精确相等
    assert abs(sum(v * v for v in vec_a) - 1.0) < 1e-2
    assert emb.is_degraded(tag_a) is True
    assert emb.is_degraded(emb.FLAG_BACKEND) is False


def test_hash_embed_empty_text_returns_zero_vector_without_raising():
    """空文本 norm=0 => 返回未归一全零向量而非抛异常(降级路径必须 fail-open)"""
    vec = emb.hash_embed("")
    assert len(vec) == emb.EMBED_DIM
    assert all(v == 0.0 for v in vec)


def test_embedding_status_reports_degradation_warning():
    st = emb.embedding_status()
    assert st["backend"] == emb.HASH_BACKEND
    assert st["dim"] == emb.EMBED_DIM
    assert st["model_version"] == emb.EMBED_MODEL_VERSION
    assert st["degraded"] is True
    assert "hash-md5-1024" in st["warning"]


def test_llm_distill_fails_open_when_unavailable(monkeypatch):
    """未配 base 或端点不可达都必须返回 None, 让 distill 回落确定性归因"""
    monkeypatch.delenv("BUGFIX_LLM_BASE", raising=False)
    assert capture.llm_distill("a = 1", "a = 2", "") is None
    monkeypatch.setenv("BUGFIX_LLM_BASE", "http://127.0.0.1:1")
    assert capture.llm_distill("a = 1", "a = 2", "") is None


# =============================================================== SQLite 底座
def test_store_home_follows_bugfix_home_env(bugfix_home):
    assert store.home() == bugfix_home
    assert store.db_path().is_file()
    assert store.db_path() == bugfix_home / ".trae" / "shadow-learn.db"
    assert store.rules_dir() == bugfix_home / ".trae" / "rules"


def test_store_init_db_is_idempotent(bugfix_home):
    first = store.init_db()
    second = store.init_db()
    assert first == second
    assert store.pending_counts() == {"total": 0}


def test_insert_pending_is_fully_parameterized(bugfix_home):
    """蓝本 hook 把 $DIFF 直接拼进 SQL 是注入面; 这里验证恶意 diff 只当数据存"""
    evil = "x = 1'); DROP TABLE pending_learnings; --"
    pid = store.insert_pending("s1", "a.py", "manual_edit", evil, evil, evil)
    assert pid == 1
    rows = store.list_pending("pending", 10)
    assert len(rows) == 1
    assert rows[0]["ai_code"] == evil
    assert store.pending_counts()["pending"] == 1


# =============================================================== 无效修正判定
def test_is_meaningless_edit_rejects_format_comment_and_rename():
    """蓝本约束①②: 纯格式 / 纯注释 / 纯重命名一律判无效, 不进学习队列"""
    assert capture.is_meaningless_edit("x = 1\n", "x  =  1\n") == (True, "format_or_comment_only")
    assert capture.is_meaningless_edit("x = 1\n", "# 润色注释\nx = 1\n") == (True, "format_or_comment_only")
    assert capture.is_meaningless_edit("total = 1\n", "amount = 1\n") == (True, "rename_only")
    assert capture.is_meaningless_edit("", "   \n") == (True, "both_empty")
    # 真修正必须放行: eval -> ast.literal_eval 结构不同, 不落入任何无效档
    assert capture.is_meaningless_edit("x = eval(s)\n", "x = ast.literal_eval(s)\n") == (False, "")


# =============================================================== 确定性归因
def test_classify_routes_security_hack_and_business_to_right_scope():
    """scope 三档决定能否进全局规则库(蓝本风险②补强)"""
    assert capture.classify(AI_SECURITY, HUMAN_SECURITY)[0] == "Security"
    assert capture.classify(AI_SECURITY, HUMAN_SECURITY)[1] == "global"

    hack_cat, hack_scope, hack_evi = capture.classify(HACK_CODE, "")
    assert (hack_cat, hack_scope) == ("Style", "file")
    assert hack_evi[0].startswith("hack:")

    perf_cat, perf_scope, _ = capture.classify(AI_PERF, HUMAN_PERF)
    assert (perf_cat, perf_scope) == ("Performance", "global")


def test_classify_business_special_case_stays_out_of_global_rules():
    """业务特例只落库供 RAG 召回, 绝不写进 auto-learned.md"""
    ai = "def coupon_price(order_id):\n    return 100\n"
    human = "def coupon_price(order_id):\n    return query_coupon(order_id)\n"
    category, scope, evidence = capture.classify(ai, human)
    assert scope == "business"
    assert category == "Business_Logic"
    assert evidence[0].startswith("business:")


def test_distill_security_manual_edit_matches_hand_computed_values():
    """手算校验: changed_lines=3, conf = 0.45 +0.15(<=20行) +0.15(Security) +0.10(global)"""
    rule = capture.distill(AI_SECURITY, HUMAN_SECURITY, "post-commit", SEC_FILE, "manual_edit")
    assert rule["is_valid_correction"] is True
    assert rule["category"] == "Security"
    assert rule["_scope"] == "global"
    assert rule["_distiller"] == "deterministic"
    assert rule["_changed_lines"] == 3
    assert rule["confidence"] == 0.85
    assert rule["priority"] == 9
    assert rule["action"] == "block"          # Security 用 block, 其余用 deny
    assert rule["bad_practice"] == "return eval(name)"
    assert rule["good_practice"] == "import ast; return ast.literal_eval(name)"
    assert rule["condition"] == {"scope": "global", "category": "Security",
                                 "language": "py", "layer": "services"}
    assert rule["rule_id"] == capture.rule_id_of(rule["rule_statement"])
    assert "security:eval(" in rule["trigger_scenario"]


def test_distill_confidence_ranks_by_evidence_strength():
    """同一份 diff, 证据强度决定置信度: 机器裁决 > 显式拒绝 > 隐性修正"""
    args = (AI_PERF, HUMAN_PERF, "", "services/order_repo.py")
    manual = capture.deterministic_distill(*args, "manual_edit")
    reject = capture.deterministic_distill(*args, "explicit_reject")
    gate = capture.deterministic_distill(*args, "gate_fail")
    assert (manual["confidence"], reject["confidence"], gate["confidence"]) == (0.70, 0.80, 0.85)
    assert manual["category"] == "Performance"
    assert manual["_scope"] == "global"
    assert manual["_changed_lines"] == 5


def test_deterministic_distill_rejects_meaningless_and_single_file_hack():
    fmt = capture.deterministic_distill("x = 1\n", "x  =  1\n", "", "a.py")
    assert fmt["is_valid_correction"] is False
    assert fmt["_reject_reason"] == "format_or_comment_only"
    assert fmt["confidence"] == 0.0
    assert fmt["rule_statement"] == ""

    hack = capture.deterministic_distill("def f(a):\n    return a + 1\n",
                                         "def f(a):\n    # TODO 临时调试\n    print(a)\n"
                                         "    return a + 2\n", "", "a.py")
    assert hack["is_valid_correction"] is False
    assert hack["_scope"] == "file"
    assert hack["_reject_reason"] == "single_file_hack"
    assert hack["category"] == "Style"


def test_distill_output_schema_covers_blueprint_contract():
    """蓝本 Output Schema 7 键 + 路由 7 键, 一个都不能少"""
    rule = capture.distill(AI_SECURITY, HUMAN_SECURITY, "", SEC_FILE)
    for key in ("is_valid_correction", "category", "trigger_scenario", "bad_practice",
                "good_practice", "rule_statement", "confidence"):
        assert key in rule
    for key in ("rule_id", "priority", "action", "condition", "depends_on",
                "source_file", "source_type"):
        assert key in rule
    assert rule["depends_on"] == []
    assert rule["source_file"] == SEC_FILE
    assert rule["source_type"] == "manual_edit"
    assert rule["_scope"] == "global"


def test_rule_id_is_deterministic_so_redistill_is_idempotent():
    r1 = capture.distill(AI_SECURITY, HUMAN_SECURITY, "", SEC_FILE)
    r2 = capture.distill(AI_SECURITY, HUMAN_SECURITY, "", SEC_FILE)
    assert r1["rule_id"] == r2["rule_id"]
    assert r1["rule_id"].startswith("bf-")
    assert len(r1["rule_id"]) == 15


# =============================================================== 捕获三路信号
def test_log_ai_generation_then_latest_snapshot_roundtrip(bugfix_home):
    sid = capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY, "会话上下文")["snapshot_id"]
    assert sid == 1
    snap = capture.latest_snapshot(SEC_FILE)
    assert snap["original_code"] == AI_SECURITY
    assert snap["session_id"] == "s1"
    assert capture.latest_snapshot("never_seen.py") is None


def test_capture_file_diff_refuses_to_learn_without_snapshot(bugfix_home):
    """无 AI 快照就跳过并留痕 —— 硬造 ai_code 会制造蓝本风险①(Diff 误判)"""
    res = capture.capture_file_diff("unknown.py", HUMAN_SECURITY)
    assert res == {"success": False, "skipped": True, "reason": "no_ai_snapshot",
                   "file_path": "unknown.py"}
    assert store.list_pending("pending", 10) == []
    rows = store.list_ledger(event="capture_skip", limit=10)
    assert len(rows) == 1
    assert "no_ai_snapshot" in rows[0]["detail"]


def test_capture_file_diff_skips_meaningless_correction(bugfix_home):
    capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY)
    res = capture.capture_file_diff(SEC_FILE, "def load(name):\n    return  eval(name)\n")
    assert res["success"] is False
    assert res["skipped"] is True
    assert res["reason"] == "format_or_comment_only"
    assert store.pending_counts() == {"total": 0}


def test_capture_file_diff_accepts_real_correction(bugfix_home):
    capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY)
    res = capture.capture_file_diff(SEC_FILE, HUMAN_SECURITY, "s9")
    assert res["success"] is True
    assert res["type"] == "manual_edit"
    assert res["pending_id"] == 1
    row = store.list_pending("pending", 10)[0]
    assert row["ai_code"] == AI_SECURITY              # 取自快照, 不是调用方传的
    assert row["human_correction"] == HUMAN_SECURITY
    assert row["session_id"] == "s9"


def test_report_rejection_and_gate_failure_enter_queue(bugfix_home):
    """第二路(显性拒绝)与第四路(门禁判错)无需 git 提交即可学习"""
    rej = capture.report_rejection("s1", "a.py", HACK_CODE, "调试残留")
    assert (rej["success"], rej["type"]) == (True, "explicit_reject")
    gate = capture.capture_gate_failure("b.py", "F401 'os' imported but unused", "s2")
    assert (gate["success"], gate["type"]) == (True, "gate_fail")
    rows = {r["type"] for r in store.list_pending("pending", 10)}
    assert rows == {"explicit_reject", "gate_fail"}
    # list_pending(status) 是 ORDER BY id ASC, [0] 是先入队的显性拒绝。
    # reason 落在 context 列而不是 human_correction 列 —— 显性拒绝没有「人工终稿」可学,
    # 只有「为什么被拒」。把 reason 塞进 human_correction 会让提炼器拿拒绝理由当正确代码。
    first = store.list_pending("pending", 10)[0]
    assert first["type"] == "explicit_reject"
    assert first["human_correction"] == ""
    assert first["context"] == "调试残留"
    second = store.list_pending("pending", 10)[1]
    assert second["type"] == "gate_fail"
    assert second["ai_code"] == ""                    # 门禁失败没有 AI 原稿, 只有裁决输出
    assert second["human_correction"] == "F401 'os' imported but unused"


def test_capture_commit_aggregates_captured_and_skipped(bugfix_home):
    capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY)
    res = capture.capture_commit({SEC_FILE: HUMAN_SECURITY, "never_seen.py": "x = 1\n"})
    assert res["success"] is True
    assert (res["files"], res["captured"], res["skipped"]) == (2, 1, 1)
    assert len(res["detail"]) == 2


# =============================================================== 提炼队列
def test_run_once_distills_valid_and_rejects_hack(bugfix_home):
    capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY)
    capture.capture_file_diff(SEC_FILE, HUMAN_SECURITY, "s1")
    capture.report_rejection("s2", "scratch.py", HACK_CODE, "调试残留")

    res = capture.run_once(limit=10)
    assert res["success"] is True
    assert (res["scanned"], res["distilled"], res["invalid"], res["failed"]) == (2, 1, 1, 0)

    counts = store.pending_counts()
    assert counts["done"] == 1
    assert counts["invalid"] == 1
    assert counts.get("pending", 0) == 0

    rules = store.list_rules()
    assert len(rules) == 1
    rule = rules[0]
    assert rule["category"] == "Security"
    assert rule["status"] == store.STATUS_CANDIDATE   # 一律先入候选区, 不直接注入
    assert rule["hit_count"] == 0
    assert rule["confidence"] == 0.85
    assert rule["priority"] == 9
    assert rule["action"] == "block"
    assert rule["is_synthetic"] is True
    assert rule["emb_backend"] == emb.HASH_BACKEND
    assert rule["source_file"] == SEC_FILE
    assert rule["source_type"] == "manual_edit"
    assert rule["condition"]["scope"] == "global"

    # 向量库与主档必须同步落地(以 rule_id 对齐)
    assert memory.vector_store().count() == 1
    assert memory.vector_store().get(rule["rule_id"]) is not None


def test_run_once_leaves_audit_trail_for_both_verdicts(bugfix_home):
    """铁规则③: 学到东西与拒绝学习都必须留痕, 否则准确率无从度量"""
    capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY)
    capture.capture_file_diff(SEC_FILE, HUMAN_SECURITY, "s1")
    capture.report_rejection("s2", "scratch.py", HACK_CODE, "调试残留")
    capture.run_once(limit=10)

    rows = store.list_ledger(event="distill", limit=10)
    assert len(rows) == 2
    verdicts = {r["verdict"] for r in rows}
    assert verdicts == {"correct", "unknown"}        # 拒绝学习记 correct, 新规则未裁决记 unknown
    assert any("rejected:single_file_hack" in r["detail"] for r in rows)
    assert any("dedup=inserted" in r["detail"] for r in rows)


def test_run_once_is_idempotent_on_same_correction(bugfix_home):
    """同一份修正重复入队 => 同 rule_id 覆盖写, 不产生影子重复档"""
    capture.log_ai_generation("s1", SEC_FILE, AI_SECURITY)
    capture.capture_file_diff(SEC_FILE, HUMAN_SECURITY, "s1")
    capture.run_once(limit=10)
    capture.log_ai_generation("s2", SEC_FILE, AI_SECURITY)
    capture.capture_file_diff(SEC_FILE, HUMAN_SECURITY, "s2")
    capture.run_once(limit=10)

    assert len(store.list_rules()) == 1
    assert store.pending_counts()["done"] == 2
    # 第二次命中同 rule_id: 主档 upsert 覆盖, 向量层不新增条目
    assert memory.vector_store().count() == 1
