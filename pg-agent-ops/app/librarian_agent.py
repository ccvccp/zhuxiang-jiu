"""Librarian Agent 知识：入库（上限1000条）、检索（向量优先，文本降级，top-k<=4）。

- embedding 走 OpenAI 兼容接口（可选）；无凭据时 embedding=NULL，检索降级关键词匹配；
- 超上限拒收并告警日志（定期归档由人工执行，见开发文档）。
"""
from __future__ import annotations

import json
import logging

import requests

import db
from config import CFG

log = logging.getLogger("pg_agent.librarian")

VALID_CATEGORIES = {"fault_case", "tuning_case", "exec_history", "sql_template", "false_alert"}


def embed(text: str) -> list[float] | None:
    if not CFG.embedding_enabled():
        return None
    try:
        resp = requests.post(
            CFG.OPENAI_BASE_URL.rstrip("/") + "/embeddings",
            headers={"Authorization": f"Bearer {CFG.OPENAI_API_KEY}"},
            json={"model": CFG.OPENAI_EMBEDDING_MODEL, "input": text[:8000]},
            timeout=30)
        resp.raise_for_status()
        vec = resp.json()["data"][0]["embedding"]
        if len(vec) != 1024:
            log.warning("embedding 维度 %s != 1024，放弃向量入库", len(vec))
            return None
        return vec
    except Exception as e:
        log.warning("embedding 失败(降级文本检索): %s", db.mask(e))
        return None


def add_knowledge(title: str, category: str, content: str,
                  tags: list[str] | None = None, source: str = "manual") -> int | None:
    if category not in VALID_CATEGORIES:
        raise ValueError(f"非法知识分类: {category}")
    cnt = db.query("SELECT COUNT(*) AS n FROM ops_knowledge")[0]["n"]
    if cnt >= CFG.KNOWLEDGE_MAX_ROWS:
        log.warning("知识库已达上限 %s 条，拒收新知识（请先人工归档）", CFG.KNOWLEDGE_MAX_ROWS)
        return None
    vec = embed(f"{title}\n{content}")
    row = db.execute(
        """INSERT INTO ops_knowledge (title, category, content, tags, source, embedding)
           VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
        (title, category, content, tags or [], source,
         json.dumps(vec) if vec else None), returning=True)
    return int(row["id"])


def search(query_text: str, top_k: int | None = None,
           category: str | None = None) -> list[dict]:
    k = min(top_k or CFG.KNOWLEDGE_TOP_K, 4)
    vec = embed(query_text)
    if vec is not None:
        rows = db.query(
            """SELECT id, title, category, content, tags, source,
                      embedding <=> %s::vector AS distance
               FROM ops_knowledge
               WHERE embedding IS NOT NULL AND (%s::text IS NULL OR category = %s)
               ORDER BY embedding <=> %s::vector LIMIT %s""",
            (json.dumps(vec), category, category, json.dumps(vec), k))
        if rows:
            return rows
    # 文本降级：标题/内容/标签 ILIKE，标题命中优先
    like = f"%{query_text}%"
    return db.query(
        """SELECT id, title, category, content, tags, source
           FROM ops_knowledge
           WHERE (%s::text IS NULL OR category = %s)
             AND (title ILIKE %s OR content ILIKE %s OR array_to_string(tags, ',') ILIKE %s)
           ORDER BY (CASE WHEN title ILIKE %s THEN 0 ELSE 1 END), updated_at DESC
           LIMIT %s""",
        (category, category, like, like, like, like, k))


def archive_execution(audit: dict, result: dict) -> int | None:
    """执行结果自动归档为 exec_history 知识（闭环反哺）。"""
    title = f"{audit.get('action_key')} 执行{'成功' if result.get('success') else '失败'}"
    content = json.dumps({"audit_id": audit.get("id"), "params": audit.get("runbook_content"),
                          "result": result}, ensure_ascii=False, default=str)[:4000]
    return add_knowledge(title, "exec_history", content,
                         tags=[audit.get("action_key", ""), "auto"], source="executor")