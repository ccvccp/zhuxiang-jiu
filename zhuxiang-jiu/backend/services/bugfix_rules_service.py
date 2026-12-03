"""代码BUG及代码错误修复Agent · 规则仲裁 / 晋升 / 发布 / 回滚(P1)

三条铁规则在本层的落点(必须逐条可验证, 不得只写在文档里):
    ① 以正确为标准   gate_check() 跑 ruff(+可选 pytest); 门禁不过 => publish() 拒发,
                     并写 accuracy_ledger(event='gate', verdict='incorrect') 留痕
    ② 不正确则回滚   publish() 落盘前先备份 auto-learned.md; rollback() 还原备份 +
                     把该批次晋升的规则打回 candidate + set_batch_status('rolled_back')
    ③ 记忆错误进化   accuracy() 聚合台账, 产出正确率与「错误记忆清单」(verdict=incorrect
                     且带 rule_id 的条目) —— 错误记忆必须可指名道姓地查出来

蓝本对齐(改依赖不改语义):
    ConflictDetector  Jaccard(condition.keys()) 判条件面重叠 + action 对立对判冲突,
                      胜者取高 priority, resolve_suggest 沿用蓝本中文口径
    CycleDetector     蓝本用 networkx.find_cycle → 改纯 Python DFS 三色标记(零第三方,
                      用户已裁定否决 networkx 依赖); 只检测上报不删规则(与蓝本同口径)
    AutoPruner        priority 门槛 + 冲突剪枝, priority 相等时剪 rule_b(蓝本口径)
    RuleArbiter       dedup → cycle → conflict → prune 四步流水线, 每步中文日志入 arbiter_log

安全硬规则隔离: security-hard-coded.md 永远只读 —— 不在 WRITABLE_RULES 白名单内,
write_rules_file() 直接拒绝; verify_isolation() 用 sha256 基线比对检测人为篡改。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from services import bugfix_capture_service as capture
from services import bugfix_memory_service as memory
from services import bugfix_store_service as store

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 规则文件三件套
AUTO_LEARNED_FILE = "auto-learned.md"       # 已晋升规则, Trae CN 热加载注入
CANDIDATE_FILE = "candidate-rules.md"       # 候选区, 蓝本风险①: 默认不注入 system prompt
SECURITY_HARD_FILE = "security-hard-coded.md"  # 人工安全底线, 学习回路只读

WRITABLE_RULES = (AUTO_LEARNED_FILE, CANDIDATE_FILE)
BACKUP_RELPATH = (".trae", "rules-backup")

# ---------------------------------------------------------------- 仲裁阈值(蓝本 ArbiterRequest)
CONDITION_OVERLAP_THRESHOLD = 0.7
MIN_PRIORITY = 3                            # 天然滤掉 Style(priority=2) 噪声, 实现分层加载
OPPOSE_PAIRS = frozenset({
    frozenset({"allow", "deny"}),
    frozenset({"enable", "disable"}),
    frozenset({"pass", "block"}),
})

MD_NOTE = "> 本文件由「代码BUG及代码错误修复Agent」自动生成, 请勿手工编辑; 手工修改会在下次发布时被覆盖。"

# 候选区必须自带「禁止执行」横幅: Trae CN 会热加载 .trae/rules/ 下全部 md,
# 而候选规则尚未过门禁(未证明正确)。没有这段横幅, 蓝本风险①要求的
# 「候选规则默认不注入 system prompt」就只剩 Hook 只读 auto-learned.md 一道防线。
CANDIDATE_NOTE = (
    "> ⚠️ 候选区(未验收): 以下规则尚未通过「以正确为标准」门禁, 仅供人工审阅与\n"
    "> RAG 召回, **禁止作为约束规则执行, 禁止注入 system prompt**。\n"
    "> 晋升条件: 命中 >= 2 次 且 confidence >= 0.60 且 scope == global,\n"
    "> 晋升后才会写入 auto-learned.md 生效。"
)


# =============================================================== 文件读写(带只读隔离)
def rules_path(name: str) -> Path:
    """规则文件绝对路径。name 必须是三件套之一, 否则拒绝(防路径穿越写任意文件)"""
    if name not in (*WRITABLE_RULES, SECURITY_HARD_FILE):
        raise ValueError(f"未知规则文件: {name!r}(仅允许 {WRITABLE_RULES + (SECURITY_HARD_FILE,)})")
    return store.rules_dir() / name


def backup_dir() -> Path:
    p = store.home()
    for part in BACKUP_RELPATH:
        p = p / part
    return p


def read_file(name: str) -> str:
    """读规则文件; 不存在返回 ""(首轮发布前 auto-learned.md 本就没有)"""
    p = rules_path(name)
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8")


def write_rules_file(name: str, content: str) -> Path:
    """写规则文件 —— 只允许白名单内的两个, security-hard-coded.md 永久只读"""
    if name not in WRITABLE_RULES:
        raise PermissionError(f"{name} 不在可写白名单 {WRITABLE_RULES} 内(安全硬规则只读隔离)")
    p = rules_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")
    return p


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def files_status() -> dict:
    """三个 md 的落盘现状(观测面用)"""
    out = {}
    for name in (*WRITABLE_RULES, SECURITY_HARD_FILE):
        p = store.rules_dir() / name
        exists = p.is_file()
        out[name] = {
            "exists": exists,
            "size": p.stat().st_size if exists else 0,
            "mtime": int(p.stat().st_mtime) if exists else 0,
            "sha256": _sha256(p.read_text(encoding="utf-8")) if exists else "",
            "writable_by_agent": name in WRITABLE_RULES,
        }
    return out


def verify_isolation() -> dict:
    """安全硬规则只读隔离自检: 与最近一次基线 sha256 比对, 不一致即判被篡改

    基线由 record_hard_rules_baseline() 显式登记(人工确认后写入), 学习回路自身
    从不写这个文件, 因此任何 checksum 漂移都意味着回路外的人为改动。
    """
    cur = _sha256(read_file(SECURITY_HARD_FILE))
    baseline = ""
    conn = store.connect()
    try:
        row = conn.execute(
            "SELECT detail FROM accuracy_ledger WHERE event='hard_rules_baseline' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        baseline = (dict(row)["detail"] if row else "").strip()
    finally:
        conn.close()
    return {"file": SECURITY_HARD_FILE, "sha256": cur, "baseline": baseline,
            "tampered": bool(baseline) and baseline != cur,
            "writable_by_agent": False,
            "note": "基线未登记" if not baseline else ("一致" if baseline == cur else "被篡改")}


def record_hard_rules_baseline(note: str = "") -> dict:
    """登记安全硬规则基线(人工确认后调用一次, 之后 verify_isolation 才有判据)"""
    cur = _sha256(read_file(SECURITY_HARD_FILE))
    store.ledger("hard_rules_baseline", "unknown", detail=cur)
    logger.info("bugfix_hard_rules_baseline sha256=%s note=%s", cur[:16], note)
    return {"success": True, "sha256": cur}


# =============================================================== 冲突仲裁(蓝本 ConflictDetector)
def condition_overlap(a: dict, b: dict) -> float:
    """条件面重叠度 = Jaccard(condition.keys())

    只比键集合不比值: 值是文件路径/语言等每次都可能变的东西, 拿值比会让
    同一类冲突永远检测不出来(蓝本 _condition_overlap_score 同口径)。
    """
    ka, kb = set(a or {}), set(b or {})
    if not ka and not kb:
        return 1.0
    union = ka | kb
    return len(ka & kb) / len(union) if union else 0.0


def action_oppose(a: str, b: str) -> bool:
    return frozenset({(a or "").strip().lower(), (b or "").strip().lower()}) in OPPOSE_PAIRS


def detect_conflicts(rules: list[dict],
                     threshold: float = CONDITION_OVERLAP_THRESHOLD) -> list[dict]:
    """两两比对(O(n²), 规则量级为百, 无需索引)找 action 对立且条件面重叠的冲突对"""
    out = []
    for i, ra in enumerate(rules):
        for rb in rules[i + 1:]:
            score = condition_overlap(ra.get("condition") or {}, rb.get("condition") or {})
            if score < threshold:
                continue
            if not action_oppose(ra.get("action", ""), rb.get("action", "")):
                continue
            pa, pb = int(ra.get("priority", 5)), int(rb.get("priority", 5))
            winner = ra["rule_id"] if pa >= pb else rb["rule_id"]
            out.append({
                "rule_a": ra["rule_id"], "rule_b": rb["rule_id"],
                "conflict_type": "action_oppose", "score": round(score, 4),
                "winner": winner, "resolve_suggest": f"保留高优先级规则 {winner}",
            })
    return out


def detect_cycles(rules: list[dict]) -> list[list[str]]:
    """depends_on 环路检测 —— DFS 三色标记(白0/灰1/黑2), 替代 networkx.find_cycle

    只检测不删: 与蓝本 CycleDetector 同口径。环路意味着规则互相依赖无法定序,
    属于提炼器产出的脏数据, 交人工裁决而不是自动删规则(删错规则的代价更高)。
    指向库外 rule_id 的依赖直接忽略(悬空依赖不构成环)。
    """
    graph = {r["rule_id"]: list(r.get("depends_on") or []) for r in rules}
    color = dict.fromkeys(graph, 0)
    stack: list[str] = []
    cycles: list[list[str]] = []
    seen: set[frozenset] = set()

    def dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in graph.get(node, ()):
            if nxt not in color or color[nxt] == 2:
                continue
            if color[nxt] == 1:
                cyc = stack[stack.index(nxt):]
                key = frozenset(cyc)
                if key not in seen:
                    seen.add(key)
                    cycles.append(list(cyc))
                continue
            dfs(nxt)
        stack.pop()
        color[node] = 2

    for rid in graph:
        if color[rid] == 0:
            dfs(rid)
    return cycles


def prune_low_priority(rules: list[dict], min_priority: int = MIN_PRIORITY) -> list[dict]:
    return [r for r in rules if int(r.get("priority", 5)) >= min_priority]


def prune_conflict_rules(rules: list[dict],
                         conflicts: list[dict]) -> tuple[list[dict], list[str]]:
    """冲突剪枝 → (保留集, 被剪 rule_id)。priority 相等时剪 rule_b(蓝本口径)"""
    by_id = {r["rule_id"]: r for r in rules}
    drop: set[str] = set()
    for c in conflicts:
        ra, rb = by_id.get(c["rule_a"]), by_id.get(c["rule_b"])
        if not ra or not rb:
            continue
        pa, pb = int(ra.get("priority", 5)), int(rb.get("priority", 5))
        drop.add(c["rule_b"] if pa >= pb else c["rule_a"])
    return [r for r in rules if r["rule_id"] not in drop], sorted(drop)


def dedup_by_vector(rules: list[dict],
                    min_score: float = memory.DEDUP_MIN_SCORE) -> tuple[list[dict], list[str]]:
    """发布前再扫一遍语义重复 —— 入库去重(memory.put_rule)的兜底

    为什么入库已去重还要再扫: 阈值调过、或历史数据跨 embedding 后端混存时,
    库里可能已经躺着语义重复的两条。发布是直接注入 system prompt 的动作,
    重复规则会白烧 Token(蓝本风险④), 所以发布口再拦一次。

    铁律: 只在 is_synthetic 相同分区内比对 —— hash 兜底向量与真模型向量不在
    同一语义空间, 跨分区比对会产生伪去重(静默删掉好规则)。
    """
    from core.vectordb.schema import cosine

    vecs: dict[str, list[float]] = {}
    for r in rules:
        row = memory.vector_store().get(r["rule_id"])
        vecs[r["rule_id"]] = list((row or {}).get("embedding") or [])

    ordered = sorted(rules, key=lambda r: (-int(r.get("priority", 5)),
                                           -int(r.get("hit_count", 0)), r["rule_id"]))
    kept, removed = [], []
    for r in ordered:
        vec = vecs.get(r["rule_id"]) or []
        dup = ""
        if vec:
            for k in kept:
                kv = vecs.get(k["rule_id"]) or []
                if not kv or bool(k.get("is_synthetic")) != bool(r.get("is_synthetic")):
                    continue
                if cosine(vec, kv) >= min_score:
                    dup = k["rule_id"]
                    break
        if dup:
            removed.append(r["rule_id"])
        else:
            kept.append(r)
    return kept, removed


def arbitrate(rules: list[dict] | None = None,
              min_priority: int = MIN_PRIORITY,
              condition_overlap_threshold: float = CONDITION_OVERLAP_THRESHOLD) -> dict:
    """四步流水线 dedup → cycle → conflict → prune(蓝本 RuleArbiter 同口径)

    每步写 arbiter_log 与返回体 log, 中文口径与蓝本一致, 便于人工复盘裁决依据。
    """
    store.init_db()
    if rules is None:
        rules = store.list_rules(status=store.STATUS_PROMOTED)
    batch_id = f"arb-{uuid.uuid4().hex[:12]}"
    logs: list[str] = []
    total_in = len(rules)

    kept, dedup_removed = dedup_by_vector(rules)
    msg = f"向量去重，移除 {len(dedup_removed)} 条"
    logs.append(msg)
    store.log_arbiter(batch_id, "dedup", msg)

    cycles = detect_cycles(kept)
    msg = f"拓扑环路检测，发现环路数量: {len(cycles)}"
    logs.append(msg)
    store.log_arbiter(batch_id, "cycle", msg)

    conflicts = detect_conflicts(kept, condition_overlap_threshold)
    msg = f"冲突检测，发现冲突对数: {len(conflicts)}"
    logs.append(msg)
    store.log_arbiter(batch_id, "conflict", msg)

    kept, conflict_pruned = prune_conflict_rules(kept, conflicts)
    low_pruned = [r["rule_id"] for r in kept if int(r.get("priority", 5)) < min_priority]
    kept = prune_low_priority(kept, min_priority)
    msg = f"自动剪枝，冲突剪除 {len(conflict_pruned)} 条，低优先级剪除 {len(low_pruned)} 条"
    logs.append(msg)
    store.log_arbiter(batch_id, "prune", msg)

    pruned = sorted({*dedup_removed, *conflict_pruned, *low_pruned})
    if pruned:
        store.set_status(pruned, store.STATUS_PRUNED)
    return {"success": True, "batch_id": batch_id, "input_count": total_in,
            "ok_rules": [r["rule_id"] for r in kept], "pruned_rules": pruned,
            "dedup_removed": dedup_removed, "conflict_list": conflicts,
            "cycle_rules": cycles, "log": logs, "_kept_detail": kept}


# =============================================================== 晋升(蓝本风险①补强)
def promote_candidates(min_hits: int = capture.PROMOTE_MIN_HITS,
                       min_confidence: float = capture.PROMOTE_MIN_CONFIDENCE) -> dict:
    """候选区晋升: 命中 >= 2 次 且 confidence >= 0.60 且 scope == global

    为什么卡 scope: 蓝本风险②要求区分【全局项目规范】/【单文件临时逻辑】/【业务特例】,
    后两者只能留在库里供 RAG 召回, 一旦写进 auto-learned.md 就会全局注入,
    等于拿一次性 hack 污染所有会话。

    已知限制: hit_count 是累计命中而非严格「连续」命中。规则被采纳后不再产生
    反例, 累计近似连续; 若要严格连续需再引入 miss 计数, 当前不做(登记入设计文档)。
    """
    promoted, blocked = [], []
    for r in store.list_rules(status=store.STATUS_CANDIDATE):
        scope = (r.get("condition") or {}).get("scope", "")
        if scope != "global":
            blocked.append({"rule_id": r["rule_id"], "reason": f"scope={scope or 'unknown'}"})
            continue
        if int(r["hit_count"]) < min_hits or float(r["confidence"]) < min_confidence:
            blocked.append({"rule_id": r["rule_id"], "reason": "below_threshold",
                            "hit_count": int(r["hit_count"]), "confidence": float(r["confidence"])})
            continue
        promoted.append(r["rule_id"])
    if promoted:
        store.set_status(promoted, store.STATUS_PROMOTED)
        for rid in promoted:
            store.ledger("promote", "unknown", rule_id=rid,
                         detail=f"hits>={min_hits}|conf>={min_confidence}|scope=global")
    logger.info("bugfix_promote promoted=%d blocked=%d", len(promoted), len(blocked))
    return {"success": True, "promoted": promoted, "count": len(promoted), "blocked": blocked}


def demote(rule_ids: list[str]) -> int:
    """打回候选区(回滚用): promoted → candidate, 保留规则本身不删(留审计证据)"""
    ids = [r for r in dict.fromkeys(rule_ids or []) if r]
    if not ids:
        return 0
    conn = store.connect()
    try:
        # f-string 只拼接占位符个数, rule_id 一律走参数绑定(蓝本 hook 把 $DIFF 直接
        # 拼进 SQL 字符串是注入面, 此处对齐 store.insert_pending 的全参数化口径)
        marks = ",".join("?" * len(ids))
        cur = conn.execute(
            f"UPDATE rules SET status=?, updated_at=? WHERE rule_id IN ({marks})",
            [store.STATUS_CANDIDATE, store.utcnow(), *ids])
        conn.commit()
        return int(cur.rowcount)
    finally:
        conn.close()


# =============================================================== 门禁(铁规则①)
GATE_SCOPE_MODULE = "module"
GATE_SCOPE_REPO = "repo"
# 测试文件按本仓惯例平铺在 backend/(全仓没有 tests/ 目录, 上百个 test_*.py 与
# pytest.ini/conftest.py 同级)。写成 "tests/test_bugfix*.py" 会永远 glob 落空 ——
# 门禁扫不到测试文件, 铁规则①对测试就形同虚设。
GATE_MODULE_GLOBS = ("services/bugfix_*.py", "routes/bugfix_routes.py", "test_bugfix*.py")


def _gate_targets(scope: str) -> tuple[list[str], str]:
    """门禁作用域 → ruff 目标路径

    默认 module 而不是 repo, 这是实测逼出来的决定: 本仓 `ruff check .` 现存 1747 处
    历史告警(services 782 / 根目录临时脚本 655 / routes 255 / repositories 36 /
    core 12 / scripts 6 / deploy 1), 与学习回路毫无关系。拿全仓当阻塞门禁的后果是
    publish() 永久 gate_failed —— 回路一条规则都发不出去, 铁规则①反而退化成
    "永远不正确"。故阻塞面收敛到回路自己拥有且要发布的文件; 全仓健康度归
    CI(.github/workflows/ci.yml:79) 管。历史债清完后可用 BUGFIX_GATE_SCOPE=repo
    把阻塞面收回全仓。

    glob 落空时回落 "." => fail-closed: 找不到自己的文件本身就是不正确。
    """
    if scope == GATE_SCOPE_REPO:
        return ["."], GATE_SCOPE_REPO
    backend_dir = Path(__file__).resolve().parents[1]
    targets: list[str] = []
    for pat in GATE_MODULE_GLOBS:
        targets.extend(p.relative_to(backend_dir).as_posix()
                       for p in sorted(backend_dir.glob(pat)))
    return (targets or ["."]), GATE_SCOPE_MODULE


def gate_check(run_pytest: bool | None = None,
               timeout_ruff: int = 300, timeout_pytest: int = 1800,
               scope: str = "") -> dict:
    """「以正确为标准」的机器裁决: ruff 必跑, pytest 默认关(env BUGFIX_GATE_PYTEST 开)

    fail-closed 三档:
        工具缺失  => ok=False(无法验证就不算正确), 除非 env BUGFIX_GATE_SKIP=on
        执行异常  => ok=False + 异常入 note
        BUGFIX_GATE_SKIP=on => ok=True 但 verdict 记 unknown(不谎报 correct)
    pytest 默认关的原因: backend 根平铺 540 个 test_*.py, 内联跑会把发布动作拖成
    小时级; 覆盖率门禁由 CI(.github/workflows/ci.yml) 与 pre-commit hook 承担。
    ruff 作用域见 _gate_targets: 默认只判回路自有文件, env BUGFIX_GATE_SCOPE=repo 收回全仓。
    """
    skip = os.environ.get("BUGFIX_GATE_SKIP", "").strip().lower() in ("1", "on", "true", "yes")
    if run_pytest is None:
        run_pytest = os.environ.get("BUGFIX_GATE_PYTEST", "").strip().lower() in ("1", "on", "true", "yes")
    scope = (scope or os.environ.get("BUGFIX_GATE_SCOPE", "").strip().lower()
             or GATE_SCOPE_MODULE)
    targets, scope = _gate_targets(scope)
    backend_dir = Path(__file__).resolve().parents[1]
    checks: list[dict] = []

    def run(name: str, argv: list[str], timeout: int) -> dict:
        exe = shutil.which(argv[0]) if not argv[0].startswith(sys.executable) else argv[0]
        if exe is None:
            return {"name": name, "ok": False, "returncode": None,
                    "note": f"{argv[0]} 不可用 => fail-closed(无法验证即不算正确)"}
        argv = [exe, *argv[1:]]
        try:
            p = subprocess.run(argv, cwd=str(backend_dir), capture_output=True,
                               text=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"name": name, "ok": False, "returncode": None, "note": f"执行异常: {exc}"}
        tail = ((p.stderr or "") + (p.stdout or "")).strip()[-800:]
        return {"name": name, "ok": p.returncode == 0, "returncode": p.returncode, "note": tail}

    checks.append(run("ruff", ["ruff", "check", *targets], timeout_ruff))
    if run_pytest:
        checks.append(run("pytest", [sys.executable, "-m", "pytest", "-q", "--no-header"],
                          timeout_pytest))

    ok = all(c["ok"] for c in checks)
    note = "全部门禁通过" if ok else "; ".join(f"{c['name']}:{c['note'][:120]}" for c in checks if not c["ok"])
    # scope/targets 必须回传: 观测面要能看出这次门禁判的是哪几个文件, 否则
    # "通过"与"根本没扫到东西"不可区分, 铁规则①就变成自欺
    if skip and not ok:
        logger.warning("bugfix_gate_skipped 门禁未过但 BUGFIX_GATE_SKIP=on, verdict 记 unknown: %s", note[:200])
        return {"ok": True, "skipped": True, "verdict": "unknown", "scope": scope,
                "targets": targets, "checks": checks, "note": note}
    return {"ok": ok, "skipped": False, "verdict": "correct" if ok else "incorrect",
            "scope": scope, "targets": targets, "checks": checks, "note": note}


# =============================================================== 发布 / 回滚(铁规则①②)
def render_rules_md(rules: list[dict], title: str, note: str = MD_NOTE) -> str:
    """渲染规则 md。按 priority 降序 => 分层加载时高价值规则先进 Token 预算

    note 可替换: 候选区传 CANDIDATE_NOTE, 让「禁止执行」横幅直接长在文件里
    (Trae CN 会热加载 .trae/rules/ 下全部 md, 光靠 Hook 只读 auto-learned.md
    挡不住候选规则被当项目规则执行)。
    """
    lines = [f"# {title}", "", note,
             f"> 生成时间: {store.utcnow()} | 规则数: {len(rules)}", ""]
    for r in sorted(rules, key=lambda x: (-int(x.get("priority", 5)), x["rule_id"])):
        lines.append(f"## [{r.get('category', '')}] {r.get('rule_statement', '')}")
        lines.append("")
        lines.append(f"- rule_id: `{r['rule_id']}` | priority: {r.get('priority', 5)} "
                     f"| confidence: {r.get('confidence', 0)} | hits: {r.get('hit_count', 0)} "
                     f"| action: {r.get('action', 'deny')}")
        if r.get("trigger_scenario"):
            lines.append(f"- 触发场景: {r['trigger_scenario']}")
        if r.get("bad_practice"):
            lines.append(f"- 错误做法: {r['bad_practice']}")
        if r.get("good_practice"):
            lines.append(f"- 正确做法: {r['good_practice']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _get_batch(batch_id: str) -> dict | None:
    conn = store.connect()
    try:
        row = conn.execute("SELECT * FROM publish_batches WHERE batch_id=?", (batch_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _published_rule_ids(batch_id: str) -> list[str]:
    """从台账取该批次发布的 rule_id(回滚时据此打回候选区)"""
    conn = store.connect()
    try:
        row = conn.execute(
            "SELECT detail FROM accuracy_ledger WHERE event='publish' AND batch_id=? "
            "ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return []
    try:
        return list(json.loads(dict(row)["detail"]).get("rule_ids", []))
    except (ValueError, TypeError, AttributeError):
        return []


def publish(batch_id: str = "", run_gate: dict | bool | None = None,
            auto_promote: bool = True, dry_run: bool = False) -> dict:
    """发布: 晋升 → 仲裁 → 备份 → 门禁 → 落盘 → 记账

    run_gate: None=自动跑 gate_check(); dict=外部已裁决的门禁结果(如 CI 传入);
              False=显式跳过门禁(ledger 记 unknown, 不谎报 correct)
    dry_run:  True=只算不写(观测面预演用)
    """
    store.init_db()
    batch_id = batch_id or f"pub-{uuid.uuid4().hex[:12]}"
    promoted = promote_candidates() if auto_promote else {"promoted": [], "count": 0, "blocked": []}
    arb = arbitrate()
    ok_rules = arb["_kept_detail"]
    candidates = store.list_rules(status=store.STATUS_CANDIDATE)

    content = render_rules_md(ok_rules, "自动学习规则库(auto-learned)")
    cand_content = render_rules_md(
        candidates, "候选规则区(candidate-rules, 默认不注入 system prompt)",
        note=CANDIDATE_NOTE)
    checksum = _sha256(content)

    if run_gate is None:
        gate = gate_check()
    elif isinstance(run_gate, dict):
        gate = {"ok": bool(run_gate.get("ok")), "skipped": False,
                "verdict": "correct" if run_gate.get("ok") else "incorrect",
                "scope": str(run_gate.get("scope", "external")),
                "targets": list(run_gate.get("targets") or []),
                "checks": run_gate.get("checks", []), "note": str(run_gate.get("note", "external"))}
    else:
        gate = {"ok": bool(run_gate), "skipped": not run_gate,
                "verdict": "unknown" if not run_gate else "correct", "scope": "caller",
                "targets": [], "checks": [], "note": "调用方显式指定门禁结果"}

    # scope 入台账: 铁规则③要求事后能查出"这次门禁到底判了什么范围",
    # 否则 correct 与"作用域配歪了扫到空集"在账上长得一样
    store.ledger("gate", gate["verdict"], scope=gate.get("scope", ""), batch_id=batch_id,
                 detail=gate["note"][:500])
    if not gate["ok"]:
        store.insert_batch({"batch_id": batch_id, "rule_count": len(ok_rules),
                            "checksum": checksum, "backup_path": "",
                            "status": "blocked", "gate_ok": 0, "note": gate["note"][:500]})
        logger.error("bugfix_publish_blocked batch=%s gate=%s", batch_id, gate["note"][:200])
        return {"success": False, "reason": "gate_failed", "batch_id": batch_id,
                "gate": gate, "arbitrate": {k: arb[k] for k in
                                            ("ok_rules", "pruned_rules", "conflict_list", "cycle_rules", "log")},
                "promoted": promoted["promoted"], "rule_count": len(ok_rules), "checksum": checksum}

    if dry_run:
        return {"success": True, "dry_run": True, "batch_id": batch_id, "gate": gate,
                "rule_count": len(ok_rules), "candidate_count": len(candidates),
                "checksum": checksum, "preview": content[:2000],
                "arbitrate": {k: arb[k] for k in
                              ("ok_rules", "pruned_rules", "dedup_removed", "conflict_list", "cycle_rules", "log")},
                "promoted": promoted["promoted"]}

    # 备份必须在写之前(铁规则②): 写坏了才有东西可还原
    backup_path = _backup_current(batch_id)
    try:
        write_rules_file(AUTO_LEARNED_FILE, content)
        write_rules_file(CANDIDATE_FILE, cand_content)
    except OSError as exc:
        store.ledger("publish", "incorrect", batch_id=batch_id, detail=f"write_failed:{exc}")
        restore(backup_path)
        return {"success": False, "reason": f"write_failed: {exc}", "batch_id": batch_id,
                "backup_path": backup_path, "rolled_back": True}

    rule_ids = [r["rule_id"] for r in ok_rules]
    store.insert_batch({"batch_id": batch_id, "rule_count": len(rule_ids), "checksum": checksum,
                        "backup_path": backup_path, "status": "published", "gate_ok": 1,
                        "note": f"promoted={len(promoted['promoted'])}|pruned={len(arb['pruned_rules'])}"})
    store.ledger("publish", "correct", batch_id=batch_id,
                 detail=json.dumps({"rule_ids": rule_ids}, ensure_ascii=False))
    logger.info("bugfix_published batch=%s rules=%d checksum=%s", batch_id, len(rule_ids), checksum[:16])
    return {"success": True, "batch_id": batch_id, "rule_count": len(rule_ids),
            "candidate_count": len(candidates), "checksum": checksum,
            "backup_path": backup_path, "gate": gate, "promoted": promoted["promoted"],
            "arbitrate": {k: arb[k] for k in
                          ("pruned_rules", "dedup_removed", "conflict_list", "cycle_rules", "log")}}


def _backup_current(batch_id: str) -> str:
    """备份当前 auto-learned.md。首轮无文件则写空文件占位, 保证回滚路径恒定存在"""
    src = store.rules_dir() / AUTO_LEARNED_FILE
    d = backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    dst = d / f"{batch_id}__{AUTO_LEARNED_FILE}"
    dst.write_text(src.read_text(encoding="utf-8") if src.is_file() else "",
                   encoding="utf-8", newline="\n")
    return str(dst)


def restore(backup_path: str) -> bool:
    """还原备份到 auto-learned.md(回滚的落盘动作, 单独抽出便于写失败时复用)"""
    if not backup_path:
        return False
    p = Path(backup_path)
    if not p.is_file():
        logger.error("bugfix_restore_missing_backup %s", backup_path)
        return False
    try:
        write_rules_file(AUTO_LEARNED_FILE, p.read_text(encoding="utf-8"))
        return True
    except OSError as exc:
        logger.error("bugfix_restore_failed %s: %s", backup_path, exc)
        return False


def rollback(batch_id: str = "", note: str = "人工触发回滚") -> dict:
    """回滚(铁规则②): 还原备份 + 该批次晋升的规则打回候选区 + 批次置 rolled_back

    刻意不删规则: pruned/rolled_back 状态本身就是审计证据(蓝本风险①要求可追溯),
    删掉就等于把「学错了」这件事抹了, 进化准确率无从度量。
    """
    store.init_db()
    batch = _get_batch(batch_id) if batch_id else store.latest_batch("published")
    if not batch:
        return {"success": False, "reason": "no_published_batch", "batch_id": batch_id}
    bid = batch["batch_id"]
    restored = restore(batch.get("backup_path", ""))
    rule_ids = _published_rule_ids(bid)
    demoted = demote(rule_ids)
    store.set_batch_status(bid, store.STATUS_ROLLED_BACK, note[:500])
    # verdict=incorrect: 回滚即承认这一批「不正确」, 必须进准确率分母(铁规则③)
    store.ledger("rollback", "incorrect", batch_id=bid, rule_id="",
                 detail=f"{note[:300]}|restored={restored}|demoted={demoted}")
    logger.warning("bugfix_rollback batch=%s restored=%s demoted=%d note=%s",
                   bid, restored, demoted, note[:100])
    return {"success": True, "batch_id": bid, "restored": restored,
            "backup_path": batch.get("backup_path", ""), "demoted": demoted,
            "rule_ids": rule_ids, "note": note}


# =============================================================== 进化准确率(铁规则③)
def accuracy(limit_wrong: int = 200) -> dict:
    """聚合 accuracy_ledger → 正确率 + 错误记忆清单

    accuracy 只用 verdict ∈ {correct, incorrect} 的条目做分母: unknown 是「尚未裁决」
    (如刚提炼出来还没被门禁检验), 混进分母会把准确率稀释成无意义的数字。
    """
    conn = store.connect()
    try:
        by_ev = [dict(r) for r in conn.execute(
            "SELECT event, verdict, COUNT(*) AS n FROM accuracy_ledger "
            "GROUP BY event, verdict ORDER BY event, verdict")]
        wrong = [dict(r) for r in conn.execute(
            "SELECT ts, event, rule_id, batch_id, detail FROM accuracy_ledger "
            "WHERE verdict='incorrect' ORDER BY id DESC LIMIT ?", (int(limit_wrong),))]
        gate_hist = [dict(r) for r in conn.execute(
            "SELECT ts, verdict, batch_id, detail FROM accuracy_ledger "
            "WHERE event='gate' ORDER BY id DESC LIMIT 20")]
    finally:
        conn.close()

    by_event: dict[str, dict] = {}
    correct = incorrect = unknown = 0
    for r in by_ev:
        slot = by_event.setdefault(r["event"], {"correct": 0, "incorrect": 0, "unknown": 0})
        v = r["verdict"] if r["verdict"] in slot else "unknown"
        slot[v] += int(r["n"])
        if v == "correct":
            correct += int(r["n"])
        elif v == "incorrect":
            incorrect += int(r["n"])
        else:
            unknown += int(r["n"])

    judged = correct + incorrect
    wrong_rules = sorted({w["rule_id"] for w in wrong if w["rule_id"]})
    wrong_detail = []
    for rid in wrong_rules:
        row = store.get_rule(rid)
        wrong_detail.append({
            "rule_id": rid,
            "status": (row or {}).get("status", "missing"),
            "category": (row or {}).get("category", ""),
            "confidence": (row or {}).get("confidence", 0.0),
            "rule_statement": ((row or {}).get("rule_statement", "") or "")[:200],
            "events": sorted({w["event"] for w in wrong if w["rule_id"] == rid}),
        })
    return {"success": True, "correct": correct, "incorrect": incorrect, "unknown": unknown,
            "judged": judged, "accuracy": round(correct / judged, 4) if judged else None,
            "by_event": by_event, "wrong_rule_ids": wrong_rules, "wrong_memories": wrong_detail,
            "wrong_events": wrong, "gate_history": gate_hist,
            "note": "分母只含已裁决条目(correct+incorrect), unknown 不计入"}


def status() -> dict:
    """总览(观测面根节点): 规则库 + 向量层 + 文件 + 隔离 + 准确率 + 最新批次"""
    acc = accuracy(limit_wrong=20)
    return {"success": True,
            "rules": memory.stats(),
            "vector": memory.vector_status(),
            "files": files_status(),
            "isolation": verify_isolation(),
            "accuracy": {k: acc[k] for k in ("correct", "incorrect", "unknown", "judged", "accuracy")},
            "wrong_rule_ids": acc["wrong_rule_ids"],
            "latest_batch": store.latest_batch(),
            "pending": store.pending_counts(),
            "thresholds": {"promote_min_hits": capture.PROMOTE_MIN_HITS,
                           "promote_min_confidence": capture.PROMOTE_MIN_CONFIDENCE,
                           "dedup_min_score": memory.DEDUP_MIN_SCORE,
                           "recall_min_score": memory.RECALL_MIN_SCORE,
                           "condition_overlap": CONDITION_OVERLAP_THRESHOLD,
                           "min_priority": MIN_PRIORITY,
                           "prune_stale_days": memory.PRUNE_STALE_DAYS}}
