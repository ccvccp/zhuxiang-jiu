"""知识库初始化：导入内置故障案例/调优案例/SQL模板（幂等：同标题跳过）。"""
from __future__ import annotations

import logging

import db
from app import librarian_agent

log = logging.getLogger("pg_agent.knowledge_init")

SEEDS = [
    ("缓存命中率持续低于95%的处置", "tuning_case",
     "现象：pg_stat_database 命中率连续多个窗口<95%。处置：1) 先 VACUUM ANALYZE 刷新统计信息；"
     "2) 核对 shared_buffers（建议物理内存25%）；3) 定位全表扫描大表，评审并发索引。",
     ["cache_hit", "shared_buffers", "vacuum"]),
    ("慢SQL均值超500ms的诊断路径", "fault_case",
     "从 pg_stat_statements 按 total_exec_time 降序取 Top20；EXPLAIN (ANALYZE, BUFFERS) 复核；"
     "常见根因：缺索引、统计信息过期、隐式类型转换、Nested Loop 行数误估。"
     "修复优先 CONCURRENTLY 建索引，低峰执行。",
     ["slow_sql", "index", "explain"]),
    ("死锁增量的定位方法", "fault_case",
     "pg_stat_database.deadlocks 为累计值，只看窗口增量。增量>0 时到 PG 日志搜 'deadlock detected'，"
     "取事务对与加锁顺序，业务侧统一按主键升序加锁。",
     ["deadlock", "lock_order"]),
    ("临时文件暴增与 work_mem", "tuning_case",
     "temp_files 增长说明排序/哈希溢出磁盘。定位相关慢SQL后评审会话级 work_mem 提升"
     "（ALTER ROLE ... SET work_mem），禁止全局盲目调大。",
     ["temp_files", "work_mem"]),
    ("磁盘水位超85%的清理顺序", "fault_case",
     "先清 PG 过期日志（保留>=7天，clean_pg_log），再核对 WAL 归档与备份保留策略；"
     "数据本体增长走扩容评审，禁止自动删除数据文件。",
     ["disk", "pg_log", "retention"]),
    ("VACUUM ANALYZE 标准模板", "sql_template",
     "VACUUM (ANALYZE, VERBOSE) <table>; 全库：VACUUM ANALYZE; 注意：不可在事务块内执行；"
     "高峰 20:00-23:00 禁止；执行前后对比 pg_stat_user_tables.last_analyze。",
     ["vacuum", "template"]),
    ("并发索引创建标准模板", "sql_template",
     "CREATE INDEX CONCURRENTLY idx_<table>_<col> ON <table> (<col>); 失败会留下 INVALID 索引，"
     "需 DROP INDEX CONCURRENTLY 后重建；执行前核对 pg_indexes 防重复。",
     ["index", "concurrently", "template"]),
    ("连接数逼近 max_connections", "fault_case",
     "active 连接持续高位先查 pg_stat_activity 的 wait_event 与 idle in transaction；"
     "评审连接池（pgbouncer）而不是直接调大 max_connections。",
     ["connections", "pgbouncer"]),
    ("ESSD IOPS 打满的判定", "tuning_case",
     "云监控磁盘 IOPS 使用率持续>90% 且 pg 慢SQL集中于顺序扫描时，评审 essd_modify_iops 弹性上调；"
     "同盘 30 分钟冷却；属中风险 L1 人工审批动作。",
     ["essd", "iops"]),
    ("误报案例：死锁累计值被当增量告警", "false_alert",
     "早期脚本把 deadlocks 累计值>0 当新发死锁告警造成误报。正确口径：只比较窗口两端差值。"
     "本系统 diagnose 已按增量判定。",
     ["false_alert", "deadlock"]),
]


def init_knowledge() -> dict:
    added, skipped = 0, 0
    for title, category, content, tags in SEEDS:
        exists = db.query("SELECT id FROM ops_knowledge WHERE title = %s", (title,))
        if exists:
            skipped += 1
            continue
        kid = librarian_agent.add_knowledge(title, category, content, tags, source="seed")
        if kid:
            added += 1
    result = {"added": added, "skipped": skipped, "total_seeds": len(SEEDS)}
    log.info("知识库初始化: %s", result)
    return result


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(init_knowledge())