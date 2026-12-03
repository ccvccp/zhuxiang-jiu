"""代码BUG及代码错误修复Agent · Diff 捕获与规则提炼(P0)

捕获三路信号(对齐设计蓝本文档影子学习层):
    1. explicit_reject —— 用户显式拒绝 AI 产出(最强负反馈, 无歧义)
    2. manual_edit     —— git 提交后对比 AI 快照与人工终稿(隐性修正, 最有价值的 RLHF 信号)
    3. gate_fail       —— ruff/pytest 门禁判错(机器裁决, 零歧义)

提炼层零 key 可跑:
    默认走确定性归因(纯标准库), 不需要任何 api_key、不需要本地 8000 端口的
    vLLM 服务。设置 BUGFIX_LLM_BASE 后才走蓝本文档的 LLM 提炼路径, 且任何异常
    都 fail-open 回确定性归因 —— 提炼器挂了不能让捕获链路一起挂。

粒度校验(蓝本风险②的补强):
    强制区分【全局项目规范】/【单文件临时逻辑】/【业务特例】。
    后两者不写入 .trae/rules/auto-learned.md, 只落库供 RAG 召回,
    防止一次性 hack 污染全局规则库。
"""
import hashlib
import json
import logging
import os
import re
import urllib.error
import urllib.request

from services import bugfix_embed_service as emb
from services import bugfix_store_service as store

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 提炼 Prompt(蓝本 L634-677 逐条对齐)
PROMPT_TEMPLATE = """# Role
你是一名严苛的代码审查专家与规则提炼师。你的任务是从 AI 生成的原始代码与人工修正后的代码对比中,
提炼出具备长期复用价值的编码规则。请只提取具备复用价值的规则; 单纯缩进、换行、变量重命名微调、
临时调试改动一律判定为无效修正。

# Input
[AI_Original]
{ai_code}

[Human_Correction]
{human_code}

[Context]
{context}

# Constraints
1. 忽略纯格式美化、空行、缩进、注释润色。
2. 区分一次性临时 hack 与全局长期规范, hack 不提炼。
3. 规则必须是祈使句, 可直接放进 .trae/rules。
4. 分类只能从枚举中选择: Security | Performance | Architecture | Business_Logic | Style。
5. 输出严格 JSON, 禁止额外解释、markdown、前后置文字。

# Output Schema
{{
  "is_valid_correction": boolean,
  "category": "Security|Performance|Architecture|Business_Logic|Style",
  "trigger_scenario": "AI 在什么场景容易犯这个错误",
  "bad_practice": "错误做法",
  "good_practice": "正确做法(精确到库、API、范式)",
  "rule_statement": "祈使句规则",
  "confidence": 0.0
}}
"""

CATEGORIES = store.CATEGORIES

# 候选规则晋升门槛: 蓝本风险①补强 —— 连续 2 次命中才晋升, 候选默认不注入 system prompt
PROMOTE_MIN_HITS = 2
PROMOTE_MIN_CONFIDENCE = 0.60

# 分类 → 优先级(供 AutoPruner.min_priority=3 天然滤掉 Style 噪声, 同时实现分层加载)
CATEGORY_PRIORITY = {
    "Security": 9,
    "Architecture": 7,
    "Business_Logic": 6,
    "Performance": 5,
    "Style": 2,
}

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUM = re.compile(r"\b\d+\b")
_WS_RUN = re.compile(r"[ \t]+")
_COMMENTISH = ("#", "//", "/*", "*", "*/", "--", ";")

_SECURITY_KEYS = (
    "eval(", "exec(", "os.system", "subprocess", "shell=true", "pickle.load", "yaml.load(",
    "md5", "sha1", "math.random", "api_key", "apikey", "secret", "password", "passwd", "token",
    "private_key", "../", "send_file", "innerHTML", "dangerouslysetinnerhtml", "sql", "select *",
    "权限", "越权", "注入", "加密", "明文", "脱敏", "鉴权", "认证", "路径穿越", "反序列化", "硬编码密钥",
)
_PERF_KEYS = (
    "n+1", "for ", "while ", "index", "索引", "cache", "缓存", "sleep", "全表", "limit",
    "batch", "批量", "asyncio.gather", "await ", "lru_cache", "count(*)", "内存", "慢查询", "分页",
)
_ARCH_KEYS = (
    "import ", "循环依赖", "分层", "routes", "services", "repositories", "耦合", "单例",
    "依赖注入", "抽象", "接口", "目录结构", "register_", "middleware", "生命周期", "lifecycle",
)
_STYLE_KEYS = (
    "命名", "注释", "docstring", "空行", "缩进", "type hint", "类型注解", "格式", "lint",
    "ruff", "pep8", "驼峰", "下划线", "变量名",
)
_HACK_KEYS = (
    "todo", "fixme", "hack", "xxx", "临时", "调试", "debug", "print(", "console.log",
    "暂时", "先这样", "magic", "硬编码测试",
)
_BUSINESS_KEYS = (
    "订单", "会员", "积分", "优惠券", "钱包", "分销", "拼团", "门店", "酒水", "溯源",
    "工单", "开票", "代驾", "order_", "member_", "points_", "coupon_", "wallet_",
)

MAX_DIFF_LINES = 400        # 超过则判定为大改, 归因不可靠 → 置信度重罚
BIG_DIFF_LINES = 200


# =============================================================== 文本工具
def _lines(code: str) -> list[str]:
    return (code or "").splitlines()


def _semantic_lines(code: str) -> list[str]:
    """去空行 / 去行首尾空白 / 去纯注释行 —— 用于"纯格式美化"判定(约束①)

    刻意保留行内空白与相对缩进: 本函数结果同时供 bad_practice/good_practice
    证据抽取使用, 折叠空白会让代码片段失去可读性。空白归一交给 _ws_norm。
    """
    out = []
    for ln in _lines(code):
        s = ln.strip()
        if not s or s.startswith(_COMMENTISH):
            continue
        out.append(s)
    return out


def _ws_norm(lines: list[str]) -> list[str]:
    """折叠行内连续空白 —— 仅用于等值比较, 不用于证据抽取

    为什么必须单独一层: strip() 只去掉行首尾空白, 挡不住 `x = 1` → `x  =  1`
    这类纯空格重排。不归一就会把格式化器的输出误学成一条"规则", 直接违反
    蓝本约束①(忽略纯格式美化/空行/缩进), 且污染候选区挤占晋升名额。

    已知取舍: 折叠会掩盖字符串字面量内的空白变化(如 "a  b" → "a b")。
    这是漏学不是错学, 方向符合蓝本风险①的「宁可漏学不可错学」。
    """
    return [_WS_RUN.sub(" ", ln).strip() for ln in lines]


def _structural_lines(code: str) -> list[str]:
    """标识符与数字折叠 —— 用于"纯变量重命名"判定(蓝本: 重命名微调为无效修正)"""
    out = []
    for ln in _semantic_lines(code):
        s = _IDENT.sub("<I>", ln)
        s = _NUM.sub("<N>", s)
        out.append(s)
    return out


def _hit_keys(text: str, keys: tuple[str, ...]) -> list[str]:
    low = (text or "").lower()
    return [k for k in keys if k in low]


def _added_removed(ai_code: str, human_code: str) -> tuple[list[str], list[str]]:
    """按行集合差算增删(零依赖, 不引 difflib 的 O(n²) 开销)

    以空白归一后的行作比较键, 但返回原始行 —— 纯空格重排不计入 delta
    (否则 changed_lines 被灌水, 连带把 confidence 的 <=20/>200/>400 分档判错),
    同时 bad_practice/good_practice 仍保留原缩进可读。
    """
    a = _semantic_lines(ai_code)
    h = _semantic_lines(human_code)
    na = dict(zip(_ws_norm(a), a, strict=True))
    nh = dict(zip(_ws_norm(h), h, strict=True))
    added = [nh[k] for k in nh.keys() - na.keys()]
    removed = [na[k] for k in na.keys() - nh.keys()]
    return sorted(added), sorted(removed)


def classify(ai_code: str, human_code: str) -> tuple[str, str, list[str]]:
    """归因分类 → (category, scope, evidence)

    scope ∈ {global, file, business}:
        global   全局项目规范 → 可进 .trae/rules/auto-learned.md
        file     单文件临时逻辑(hack/调试) → 不提炼
        business 业务特例 → 只落库供 RAG 召回, 不进全局规则库
    """
    added, removed = _added_removed(ai_code, human_code)
    changed = "\n".join([*added, *removed])
    blob = "\n".join([changed, human_code or ""]).lower()

    hack_evi = _hit_keys(blob, _HACK_KEYS)
    if hack_evi:
        return "Style", "file", [f"hack:{','.join(hack_evi[:3])}"]

    sec = _hit_keys(blob, _SECURITY_KEYS)
    if sec:
        return "Security", "global", [f"security:{','.join(sec[:3])}"]

    arch = _hit_keys(blob, _ARCH_KEYS)
    perf = _hit_keys(blob, _PERF_KEYS)
    biz = _hit_keys(blob, _BUSINESS_KEYS)
    style = _hit_keys(blob, _STYLE_KEYS)

    if biz and not (arch or perf):
        return "Business_Logic", "business", [f"business:{','.join(biz[:3])}"]
    if arch:
        return "Architecture", "global", [f"arch:{','.join(arch[:3])}"]
    if perf:
        return "Performance", "global", [f"perf:{','.join(perf[:3])}"]
    if biz:
        return "Business_Logic", "business", [f"business:{','.join(biz[:3])}"]
    if style:
        return "Style", "global", [f"style:{','.join(style[:3])}"]
    return "Business_Logic", "global", ["no_keyword_signal"]


def is_meaningless_edit(ai_code: str, human_code: str) -> tuple[bool, str]:
    """无效修正判定(约束①②): 纯格式 / 纯空行 / 纯缩进 / 纯注释 / 纯重命名"""
    if not (ai_code or "").strip() and not (human_code or "").strip():
        return True, "both_empty"
    if _ws_norm(_semantic_lines(ai_code)) == _ws_norm(_semantic_lines(human_code)):
        return True, "format_or_comment_only"
    if _ws_norm(_structural_lines(ai_code)) == _ws_norm(_structural_lines(human_code)):
        return True, "rename_only"
    added, removed = _added_removed(ai_code, human_code)
    if not added and not removed:
        return True, "no_semantic_delta"
    return False, ""


def rule_id_of(rule_statement: str) -> str:
    """确定性 rule_id: 同一句规则恒同一 id → 重复提炼天然幂等, 不产生影子重复档"""
    digest = hashlib.sha1((rule_statement or "").strip().encode("utf-8")).hexdigest()
    return f"bf-{digest[:12]}"


def condition_of(file_path: str, scope: str, category: str) -> dict:
    """冲突检测的条件面 —— ConflictDetector 用 Jaccard(condition.keys()) 判重叠,
    因此键集合必须稳定可比较, 不能塞每次都变的值当键。"""
    cond = {"scope": scope, "category": category}
    fp = (file_path or "").replace("\\", "/")
    if fp:
        ext = fp.rsplit(".", 1)[-1].lower() if "." in fp else ""
        if ext:
            cond["language"] = ext
        parts = [p for p in fp.split("/") if p]
        if len(parts) >= 2:
            cond["layer"] = parts[-2]
    return cond


# =============================================================== 确定性提炼器
def deterministic_distill(ai_code: str, human_code: str, context: str,
                          file_path: str = "", source_type: str = "manual_edit") -> dict:
    """零 key 确定性归因, 严格产出蓝本 Output Schema 的 7 个键"""
    added, removed = _added_removed(ai_code, human_code)
    meaningless, reason = is_meaningless_edit(ai_code, human_code)
    category, scope, evidence = classify(ai_code, human_code)

    if meaningless or scope == "file":
        return {
            "is_valid_correction": False,
            "category": category,
            "trigger_scenario": "",
            "bad_practice": "",
            "good_practice": "",
            "rule_statement": "",
            "confidence": 0.0,
            "_reject_reason": reason or "single_file_hack",
            "_scope": scope,
            "_evidence": evidence,
            "_distiller": "deterministic",
        }

    changed_lines = len(added) + len(removed)
    bad = "; ".join(removed[:3])[:400]
    good = "; ".join(added[:3])[:400]
    fp = file_path or "(未知文件)"

    statement = (
        f"在 {scope_label(scope)} 修改 {fp} 一类代码时, 禁止{bad[:120] or '沿用 AI 原始写法'}, "
        f"必须改为{good[:120] or '人工修正后的写法'}。"
    ) if (bad or good) else f"修改 {fp} 时必须遵循人工修正后的实现范式。"

    confidence = 0.45
    if changed_lines <= 20:
        confidence += 0.15
    if category == "Security":
        confidence += 0.15
    if scope == "global":
        confidence += 0.10
    if source_type == "explicit_reject":
        confidence += 0.10      # 显式拒绝是零歧义负反馈
    if source_type == "gate_fail":
        confidence += 0.15      # 机器裁决, 最强证据
    if added and not removed:
        confidence += 0.05      # 纯补全(如漏加校验)比大段替换更易归因
    if changed_lines > BIG_DIFF_LINES:
        confidence -= 0.20
    if changed_lines > MAX_DIFF_LINES:
        confidence -= 0.25
    confidence = round(max(0.0, min(0.95, confidence)), 4)

    return {
        "is_valid_correction": True,
        "category": category,
        "trigger_scenario": f"AI 在生成/修改 {fp} 时容易{('遗漏' if added and not removed else '写错')}"
                            f"{'必要实现' if added and not removed else '关键实现'}"
                            f"(证据: {','.join(evidence[:2])})",
        "bad_practice": bad or "(无明显错误行, 属结构性缺失)",
        "good_practice": good or "(人工终稿)",
        "rule_statement": statement,
        "confidence": confidence,
        "_scope": scope,
        "_evidence": evidence,
        "_changed_lines": changed_lines,
        "_distiller": "deterministic",
    }


def scope_label(scope: str) -> str:
    return {"global": "全局项目规范", "file": "单文件临时逻辑",
            "business": "业务特例"}.get(scope, scope)


# =============================================================== LLM 提炼(可选)
def llm_distill(ai_code: str, human_code: str, context: str) -> dict | None:
    """蓝本 daemon 的 LLM 路径; 未配 BUGFIX_LLM_BASE 或任何异常 → 返回 None(fail-open)

    用 urllib 而非 requests: 全仓零第三方新增依赖。
    """
    base = os.environ.get("BUGFIX_LLM_BASE", "").strip().rstrip("/")
    if not base:
        return None
    payload = {
        "model": os.environ.get("BUGFIX_LLM_MODEL", "qwen2.5-coder-7b"),
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": PROMPT_TEMPLATE.split("# Input")[0].strip()},
            {"role": "user", "content": PROMPT_TEMPLATE.split("# Input", 1)[1]
                .split("# Constraints")[0].format(ai_code=ai_code[:8000],
                                                  human_code=human_code[:8000],
                                                  context=context[:1000])},
        ],
    }
    # base 来自运维显式配置的 env, 非用户可控输入(未配置时上面已直接 return None)
    req = urllib.request.Request(
        f"{base}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        raw = body["choices"][0]["message"]["content"].strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        rule = json.loads(raw)
        if not isinstance(rule, dict) or "rule_statement" not in rule:
            logger.warning("bugfix_llm_distill_bad_schema: keys=%s", list(rule)[:8])
            return None
        rule["_distiller"] = "llm"
        return rule
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TimeoutError) as exc:
        logger.warning("bugfix_llm_distill_unavailable(回落确定性归因): %s", exc)
        return None


def distill(ai_code: str, human_code: str, context: str = "", file_path: str = "",
            source_type: str = "manual_edit") -> dict:
    """提炼入口: LLM 优先(若配置), 失败/未配置回落确定性归因

    LLM 输出也必须过粒度校验 —— 蓝本风险②: 提炼 LLM 不稳定,
    不能因为它说 is_valid_correction=true 就直接进全局规则库。
    """
    rule = llm_distill(ai_code, human_code, context)
    if rule is None:
        rule = deterministic_distill(ai_code, human_code, context, file_path, source_type)
    else:
        meaningless, reason = is_meaningless_edit(ai_code, human_code)
        cat = rule.get("category")
        if cat not in CATEGORIES:
            rule["category"] = "Business_Logic"
        if meaningless:
            rule["is_valid_correction"] = False
            rule["_reject_reason"] = reason
        rule.setdefault("_distiller", "llm")
        rule.setdefault("confidence", 0.5)

    rule.setdefault("_scope", "global")
    rule["rule_id"] = rule_id_of(rule.get("rule_statement") or "")
    rule["priority"] = CATEGORY_PRIORITY.get(rule.get("category", "Business_Logic"), 5)
    rule["action"] = "block" if rule.get("category") == "Security" else "deny"
    rule["condition"] = condition_of(file_path, rule.get("_scope", "global"),
                                     rule.get("category", "Business_Logic"))
    rule["depends_on"] = []
    rule["source_file"] = file_path
    rule["source_type"] = source_type
    return rule


# =============================================================== 捕获 API
def log_ai_generation(session_id: str, file_path: str, original_code: str,
                      context: str = "") -> dict:
    """记录 AI 产出快照(影子学习第一路, 对应 MCP log_ai_generation)"""
    store.init_db()
    sid = store.insert_snapshot(session_id, file_path, original_code, context)
    return {"success": True, "snapshot_id": sid, "file_path": file_path}


def latest_snapshot(file_path: str) -> dict | None:
    conn = store.connect()
    try:
        cur = conn.execute(
            "SELECT * FROM ai_snapshots WHERE file_path=? ORDER BY id DESC LIMIT 1", (file_path,))
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def report_rejection(session_id: str, file_path: str, ai_code: str,
                     reason: str = "") -> dict:
    """显性拒绝(第二路): 无歧义负反馈, 不需要 git 提交就能学习"""
    store.init_db()
    pid = store.insert_pending(session_id, file_path, "explicit_reject", ai_code,
                               "", reason or "user_rejected")
    return {"success": True, "pending_id": pid, "type": "explicit_reject"}


def capture_file_diff(file_path: str, human_code: str, session_id: str = "",
                      context: str = "git post-commit diff") -> dict:
    """隐性人工修正(第三路): 对比 AI 快照与提交终稿

    无快照则跳过并留痕 —— 没有 AI 原始产出就无法归因, 硬造 ai_code
    会制造蓝本风险①(Diff 误判), 宁可漏学不可错学。
    """
    store.init_db()
    snap = latest_snapshot(file_path)
    if snap is None:
        store.ledger("capture_skip", "unknown", scope=file_path,
                     detail="no_ai_snapshot: 无 AI 产出快照, 拒绝无依据归因")
        return {"success": False, "skipped": True, "reason": "no_ai_snapshot",
                "file_path": file_path}
    ai_code = snap.get("original_code", "")
    meaningless, reason = is_meaningless_edit(ai_code, human_code)
    if meaningless:
        store.ledger("capture_skip", "unknown", scope=file_path,
                     detail=f"meaningless_edit:{reason}")
        return {"success": False, "skipped": True, "reason": reason, "file_path": file_path}
    pid = store.insert_pending(session_id or snap.get("session_id", ""), file_path,
                               "manual_edit", ai_code, human_code, context)
    return {"success": True, "pending_id": pid, "type": "manual_edit", "file_path": file_path}


def capture_commit(files: dict[str, str], session_id: str = "") -> dict:
    """批量捕获一次提交: files = {file_path: 提交后终稿全文}"""
    results = [capture_file_diff(fp, code, session_id) for fp, code in files.items()]
    captured = sum(1 for r in results if r.get("pending_id"))
    return {"success": True, "files": len(results), "captured": captured,
            "skipped": len(results) - captured, "detail": results}


def capture_gate_failure(file_path: str, gate_output: str, session_id: str = "") -> dict:
    """门禁判错(第四路): ruff/pytest 失败即"不正确", 直接进学习队列"""
    store.init_db()
    pid = store.insert_pending(session_id, file_path, "gate_fail", "", gate_output,
                               "ruff/pytest gate failure")
    return {"success": True, "pending_id": pid, "type": "gate_fail"}


# =============================================================== 提炼队列消费
def _to_rule_record(distilled: dict, task: dict, backend_tag: str) -> dict:
    vec_text = distilled.get("rule_statement") or ""
    return {
        "rule_id": distilled["rule_id"],
        "category": distilled.get("category", "Business_Logic"),
        "trigger_scenario": distilled.get("trigger_scenario", ""),
        "bad_practice": distilled.get("bad_practice", ""),
        "good_practice": distilled.get("good_practice", ""),
        "rule_statement": vec_text,
        "confidence": float(distilled.get("confidence", 0.5)),
        "priority": int(distilled.get("priority", 5)),
        "action": distilled.get("action", "deny"),
        "condition": distilled.get("condition") or {},
        "depends_on": distilled.get("depends_on") or [],
        # 一律先入候选区: 蓝本风险① —— 连续 2 次命中才晋升, 候选不注入 system prompt
        "status": store.STATUS_CANDIDATE,
        "hit_count": 0,
        "source_file": task.get("file_path", ""),
        "source_type": task.get("type", ""),
        "emb_backend": backend_tag,
        "is_synthetic": emb.is_degraded(backend_tag),
    }


def process_one(task: dict) -> dict:
    """消费一条 pending_learnings: 提炼 → 落库 → 入向量库(去重在 memory 层做)"""
    from services import bugfix_memory_service as memory

    rule = distill(task.get("ai_code", ""), task.get("human_correction", ""),
                   task.get("context", ""), task.get("file_path", ""),
                   task.get("type", "manual_edit"))
    if not rule.get("is_valid_correction") or not rule.get("rule_statement"):
        store.mark_pending(task["id"], "invalid",
                           error=str(rule.get("_reject_reason", "invalid_correction")))
        store.ledger("distill", "correct", scope=rule.get("category", ""),
                     detail=f"rejected:{rule.get('_reject_reason', 'invalid')}"
                            f"|file={task.get('file_path', '')}")
        return {"pending_id": task["id"], "status": "invalid",
                "reason": rule.get("_reject_reason", "invalid_correction")}

    vec, backend_tag = emb.embed_text(rule["rule_statement"])
    record = _to_rule_record(rule, task, backend_tag)
    dedup = memory.put_rule(record, vec)
    store.upsert_rule({**record, "hit_count": dedup.get("hit_count", 0),
                       "status": dedup.get("status", record["status"])})
    store.mark_pending(task["id"], "done", rule_id=dedup["rule_id"])
    store.ledger("distill", "unknown", scope=record["category"],
                 rule_id=dedup["rule_id"],
                 detail=f"distiller={rule.get('_distiller')}|backend={backend_tag}"
                        f"|conf={record['confidence']}|dedup={dedup['action']}"
                        f"|scope={rule.get('_scope')}")
    return {"pending_id": task["id"], "status": "done", "rule_id": dedup["rule_id"],
            "dedup": dedup["action"], "distiller": rule.get("_distiller"),
            "backend": backend_tag, "confidence": record["confidence"]}


def run_once(limit: int = 20) -> dict:
    """跑一轮提炼队列(对应蓝本 daemon 的单次循环体, 轮询交给外部调度)"""
    store.init_db()
    tasks = store.list_pending("pending", limit)
    done, invalid, failed = [], [], []
    for task in tasks:
        try:
            res = process_one(task)
            (done if res["status"] == "done" else invalid).append(res)
        except Exception as exc:  # 单条失败不阻断整批(蓝本 daemon 同口径)
            logger.error("bugfix_distill_failed id=%s: %s", task.get("id"), exc, exc_info=True)
            store.mark_pending(task["id"], "fail", error=str(exc))
            store.ledger("distill", "incorrect", detail=f"exception:{exc}"[:500])
            failed.append({"pending_id": task["id"], "error": str(exc)[:200]})
    return {"success": True, "scanned": len(tasks), "distilled": len(done),
            "invalid": len(invalid), "failed": len(failed),
            "detail": [*done, *invalid, *failed]}
