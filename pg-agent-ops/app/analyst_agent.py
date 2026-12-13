"""Analyst Agent 分析：规则诊断为主，LLM（OpenAI 兼容，可选）增强。

- 无模型凭据时降级纯规则诊断，并在结果中如实记录 llm_used=false；
- 诊断产出 {issues:[{action_key,confidence,title,diagnosis,suggestion,params,evidence}], ...}
- 日报六板块（§5.6），落 ops_report + 通知/邮件双通道。
"""
from __future__ import annotations

import json
import logging
from datetime import date

import requests

import db
from config import CFG

log = logging.getLogger("pg_agent.analyst")


def diagnose(metrics_rows: list[dict], slow_rows: list[dict]) -> dict:
    """纯规则诊断（可单测）。metrics_rows 按 ts 升序，取最近窗口。

    防抖：阈值类异常要求最近 >=2 个连续采样超标才立案（§11.2）。
    置信分 = 基础分 + 证据加成，上限 95（纯规则不自诩满分）。
    """
    issues: list[dict] = []
    recent = metrics_rows[-5:]

    def consecutive(field: str, limit: float, below: bool = False) -> int:
        n = 0
        for r in reversed(recent):
            v = r.get(field)
            if v is None:
                break
            bad = (v < limit) if below else (v > limit)
            if not bad:
                break
            n += 1
        return n

    if recent:
        last = recent[-1]
        n = consecutive("cache_hit_pct", 95.0, below=True)
        if n >= 2:
            conf = min(70 + 5 * n, 95)
            issues.append({
                "action_key": "vacuum_analyze", "confidence": conf,
                "title": "缓存命中率偏低",
                "diagnosis": f"命中率连续{n}次低于95%（最新 {last.get('cache_hit_pct')}%），疑似统计信息过期或 shared_buffers 不足",
                "suggestion": "维护窗口执行 VACUUM ANALYZE 刷新统计信息；持续偏低则评审 shared_buffers",
                "params": {"db_name": CFG.PG_BUSY_DB},
                "evidence": {"cache_hit_pct": last.get("cache_hit_pct"), "consecutive": n},
            })
        n = consecutive("cpu_pct", CFG.CPU_HEAVY_LIMIT)
        if n >= 2:
            issues.append({
                "action_key": None, "confidence": min(65 + 5 * n, 95),
                "title": "CPU 持续高位",
                "diagnosis": f"CPU 连续{n}次超过{CFG.CPU_HEAVY_LIMIT}%（最新 {last.get('cpu_pct')}%）",
                "suggestion": "结合慢SQL定位高耗语句；禁止在高峰执行重型动作",
                "params": {}, "evidence": {"cpu_pct": last.get("cpu_pct"), "consecutive": n},
            })
        n = consecutive("mem_pct", CFG.MEM_HEAVY_LIMIT)
        if n >= 2:
            issues.append({
                "action_key": None, "confidence": min(65 + 5 * n, 95),
                "title": "内存水位超限",
                "diagnosis": f"内存连续{n}次超过{CFG.MEM_HEAVY_LIMIT}%（最新 {last.get('mem_pct')}%）",
                "suggestion": "检查 work_mem/连接数；人工评审扩容",
                "params": {}, "evidence": {"mem_pct": last.get("mem_pct"), "consecutive": n},
            })
        n = consecutive("disk_pct", 85.0)
        if n >= 2:
            issues.append({
                "action_key": "clean_pg_log", "confidence": min(70 + 5 * n, 95),
                "title": "磁盘使用率偏高",
                "diagnosis": f"磁盘连续{n}次超过85%（最新 {last.get('disk_pct')}%）",
                "suggestion": "清理过期 PG 日志（保留>=7天）；数据盘增长则评审扩容",
                "params": {"retention_days": 14},
                "evidence": {"disk_pct": last.get("disk_pct"), "consecutive": n},
            })
        # 死锁为累计值：窗口内增量>0 才告警
        dl = [r.get("deadlocks") for r in recent if r.get("deadlocks") is not None]
        if len(dl) >= 2 and dl[-1] > dl[0]:
            issues.append({
                "action_key": None, "confidence": 85,
                "title": "窗口内出现死锁",
                "diagnosis": f"死锁计数由 {dl[0]} 增至 {dl[-1]}",
                "suggestion": "按 pg 日志定位死锁事务对，评审加锁顺序",
                "params": {}, "evidence": {"deadlocks_delta": dl[-1] - dl[0]},
            })

    for r in slow_rows[:5]:
        mean_ms = r.get("mean_exec_ms") or 0
        conf = 85 if mean_ms > 2000 else 72
        issues.append({
            "action_key": "create_concurrent_index", "confidence": conf,
            "title": f"慢SQL均值 {mean_ms:.0f}ms",
            "diagnosis": (r.get("query_text") or "")[:300],
            "suggestion": "评审 WHERE/JOIN 列的并发索引（CONCURRENTLY，低峰执行）；先核对现有索引避免重复",
            "params": {},  # 索引参数需人工确认列名，不自动臆造
            "evidence": {"queryid": r.get("queryid"), "mean_exec_ms": mean_ms,
                         "calls": r.get("calls"), "total_exec_ms": r.get("total_exec_ms")},
        })
    return {"issues": issues, "llm_used": False, "engine": "rules"}


def llm_enrich(result: dict) -> dict:
    """可选 LLM 增强：失败不影响规则结论，如实记录。"""
    if not CFG.llm_enabled() or not result.get("issues"):
        return result
    try:
        resp = requests.post(
            CFG.OPENAI_BASE_URL.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {CFG.OPENAI_API_KEY}"},
            json={"model": CFG.OPENAI_MODEL, "temperature": 0.2,
                  "messages": [
                      {"role": "system", "content": "你是PostgreSQL资深DBA，基于给定诊断补充根因与修复建议，中文简洁输出。"},
                      {"role": "user", "content": json.dumps(result["issues"], ensure_ascii=False, default=str)[:6000]},
                  ]},
            timeout=30,
        )
        resp.raise_for_status()
        result["llm_comment"] = resp.json()["choices"][0]["message"]["content"]
        result["llm_used"] = True
    except Exception as e:
        log.warning("LLM增强失败(保持纯规则结论): %s", db.mask(e))
        result["llm_error"] = db.mask(str(e))[:200]
    return result


def analyze_once() -> dict:
    metrics = db.query(
        "SELECT * FROM ops_metrics WHERE ts >= NOW() - interval '30 minutes' ORDER BY ts ASC")
    slow = db.query(
        "SELECT * FROM ops_slow_sql WHERE captured_at >= NOW() - interval '30 minutes' "
        "ORDER BY total_exec_ms DESC LIMIT 20")
    result = diagnose(metrics, slow)
    result = llm_enrich(result)
    # 诊断结论回写慢SQL表
    for issue in result["issues"]:
        qid = issue.get("evidence", {}).get("queryid")
        if qid is not None:
            db.execute(
                "UPDATE ops_slow_sql SET diagnosis = %s, suggestion = %s "
                "WHERE queryid = %s AND diagnosis IS NULL",
                (issue["title"], issue["suggestion"], qid))
    return result


def _fmt_metrics(rows: list[dict]) -> dict:
    def agg(field):
        vals = [r[field] for r in rows if r.get(field) is not None]
        if not vals:
            return None
        return {"avg": round(sum(vals) / len(vals), 2), "max": max(vals), "min": min(vals)}
    return {f: agg(f) for f in ("cpu_pct", "mem_pct", "disk_pct", "connections",
                                "active_queries", "cache_hit_pct")}


def generate_daily_report(report_day: date | None = None, weekly: bool = False) -> dict:
    """日报六板块（§5.6）。weekly=True 时追加本周汇总板块（周一）。"""
    day = report_day or date.today()
    metrics = db.query(
        "SELECT * FROM ops_metrics WHERE ts::date = %s ORDER BY ts ASC", (day,))
    slow = db.query(
        "SELECT db_name, username, query_text, calls, mean_exec_ms, total_exec_ms "
        "FROM ops_slow_sql WHERE captured_at::date = %s "
        "ORDER BY total_exec_ms DESC LIMIT 10", (day,))
    audits = db.query(
        "SELECT route_result, execute_result, action_key, COUNT(*) AS n FROM ops_audit "
        "WHERE audit_time::date = %s GROUP BY 1,2,3", (day,))
    agg = _fmt_metrics(metrics)
    n_exec = sum(a["n"] for a in audits if a["execute_result"] in ("success", "fail"))
    n_fail = sum(a["n"] for a in audits if a["execute_result"] == "fail")
    success_rate = round(100.0 * (n_exec - n_fail) / n_exec, 1) if n_exec else None

    lines = [f"# 竹香酒 PG 运维日报 {day.isoformat()}", ""]
    lines += ["## 1. 24小时核心指标概览",
              f"- 采样 {len(metrics)} 次；CPU/内存/磁盘/连接/命中率聚合：",
              "```json", json.dumps(agg, ensure_ascii=False, default=str), "```", ""]
    lines += ["## 2. 异常事件汇总"]
    if audits:
        for a in audits:
            lines.append(f"- {a['action_key']} route={a['route_result']} exec={a['execute_result']} ×{a['n']}")
    else:
        lines.append("- 无")
    lines.append("")
    lines += ["## 3. 慢SQL Top10 与优化建议"]
    if slow:
        for i, s in enumerate(slow, 1):
            lines.append(f"{i}. [{s['db_name']}] 均值 {s['mean_exec_ms']:.0f}ms ×{s['calls']}：`{(s['query_text'] or '')[:160]}`")
    else:
        lines.append("- 无超阈值慢SQL")
    lines.append("")
    lines += ["## 4. 自治动作执行记录与成功率",
              f"- 执行 {n_exec} 次，失败 {n_fail} 次，成功率 {success_rate if success_rate is not None else 'N/A'}%", ""]
    lines += ["## 5. 待审批工单与人工操作记录"]
    pending = db.query(
        "SELECT id, action_key, confidence FROM ops_audit "
        "WHERE route_result = 'L1' AND human_decision = 'none' ORDER BY id DESC LIMIT 20")
    lines += [f"- 待审批 audit#{p['id']} {p['action_key']} conf={p['confidence']}" for p in pending] or ["- 无"]
    lines.append("")
    lines += ["## 6. 次日优化建议与风险提示",
              "- 生产初始全动作 L0：所有建议需人工确认后执行",
              "- 高峰 20:00-23:00 禁止变更；维护窗口 02:00-04:00",
              "- 紧急锁开启时一切自治停止，仅保留只读采集"]
    if weekly:
        wk = db.query(
            "SELECT route_result, COUNT(*) AS n FROM ops_audit "
            "WHERE audit_time >= NOW() - interval '7 days' GROUP BY 1")
        lines += ["", "## 7. 本周汇总（周报）"]
        lines += [f"- route={w['route_result']} ×{w['n']}" for w in wk] or ["- 本周无动作记录"]
    content = "\n".join(lines)
    metrics_json = {"agg": agg, "samples": len(metrics), "exec": n_exec,
                    "fail": n_fail, "success_rate": success_rate}
    db.execute(
        """INSERT INTO ops_report (report_date, report_type, content_md, metrics_json)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (report_date) DO UPDATE
             SET content_md = EXCLUDED.content_md,
                 report_type = EXCLUDED.report_type,
                 metrics_json = EXCLUDED.metrics_json""",
        (day, "weekly" if weekly else "daily", content, json.dumps(metrics_json, ensure_ascii=False, default=str)))
    return {"report_date": day.isoformat(), "content_md": content, "metrics_json": metrics_json}