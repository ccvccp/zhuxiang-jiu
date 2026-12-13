-- 竹香酒 PostgreSQL 智能群 Agent 自治运维系统 · 运维库 pg_agent_ops
-- 依据《设计部署方案》V1.0 §3.2/§3.3；在 pg_agent_ops 库内执行（幂等）
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

-- 1. 时序指标（宽表形态：一行一次采集，便于阈值判定与聚合；raw_json 保留原始明细）
CREATE TABLE IF NOT EXISTS ops_metrics (
    id             BIGSERIAL PRIMARY KEY,
    ts             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cpu_pct        REAL,
    mem_pct        REAL,
    disk_pct       REAL,
    connections    INT,
    active_queries INT,
    cache_hit_pct  REAL,
    deadlocks      BIGINT,
    temp_files     BIGINT,
    raw_json       JSONB
);
CREATE INDEX IF NOT EXISTS idx_metrics_ts ON ops_metrics(ts);

-- 2. 慢查询快照
CREATE TABLE IF NOT EXISTS ops_slow_sql (
    id            BIGSERIAL PRIMARY KEY,
    captured_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    queryid       BIGINT,
    db_name       TEXT,
    username      TEXT,
    query_text    TEXT,
    calls         BIGINT,
    mean_exec_ms  REAL,
    total_exec_ms REAL,
    rows_avg      REAL,
    diagnosis     TEXT,
    suggestion    TEXT
);
CREATE INDEX IF NOT EXISTS idx_slow_captured ON ops_slow_sql(captured_at);

-- 3. 运维知识库（pgvector，维度 1024，可空：无 embedding 凭据时降级文本检索）
CREATE TABLE IF NOT EXISTS ops_knowledge (
    id         BIGSERIAL PRIMARY KEY,
    title      TEXT NOT NULL,
    category   TEXT NOT NULL,          -- fault_case / tuning_case / exec_history / sql_template / false_alert
    content    TEXT NOT NULL,
    tags       TEXT[],
    source     TEXT,
    embedding  vector(1024),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_knowledge_category ON ops_knowledge(category);

-- 4. 日报与诊断报告
CREATE TABLE IF NOT EXISTS ops_report (
    id           BIGSERIAL PRIMARY KEY,
    report_date  DATE NOT NULL UNIQUE,
    report_type  TEXT NOT NULL DEFAULT 'daily',   -- daily / weekly
    content_md   TEXT NOT NULL,
    metrics_json JSONB,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_report_date ON ops_report(report_date);

-- 5. 全链路审计（§3.3 原文字段）
CREATE TABLE IF NOT EXISTS ops_audit (
    id             BIGSERIAL PRIMARY KEY,
    audit_time     TIMESTAMPTZ DEFAULT NOW(),
    action_key     TEXT NOT NULL,
    action_name    TEXT NOT NULL,
    risk_level     TEXT NOT NULL,       -- low / medium / high / black
    autonomy_upper TEXT NOT NULL,       -- L0 / L1 / L2
    confidence     INT,
    runbook_content TEXT,
    route_result   TEXT,
    human_decision TEXT,                -- approve / reject / none
    reject_reason  TEXT,
    execute_result TEXT,                -- success / fail / skip
    is_false_alert BOOLEAN,
    tags           JSONB
);
CREATE INDEX IF NOT EXISTS idx_audit_action_time ON ops_audit(action_key, audit_time);

-- 6. 通知记录（§3.3 原文字段）
CREATE TABLE IF NOT EXISTS notify_log (
    id           BIGSERIAL PRIMARY KEY,
    notify_type  VARCHAR(64) NOT NULL,  -- L2_SUCCESS / L2_FAIL / EMERGENCY_LOCK / CIRCUIT_ALERT / DAILY_REPORT / L1_TICKET / L0_ADVICE
    target_group VARCHAR(64) NOT NULL,
    runbook_id   VARCHAR(256),
    title        TEXT,
    content      TEXT,
    send_status  VARCHAR(32) NOT NULL,  -- pending / success / failed
    err_msg      TEXT,
    created_at   TIMESTAMP DEFAULT NOW(),
    sent_at      TIMESTAMP NULL
);
CREATE INDEX IF NOT EXISTS idx_notify_created ON notify_log(created_at);

-- 7. 全局配置（§3.3 原文字段；紧急锁当前态存 key='emergency_lock'）
CREATE TABLE IF NOT EXISTS ops_config (
    key        VARCHAR(128) PRIMARY KEY,
    value      TEXT NOT NULL,
    remark     TEXT,
    updated_at TIMESTAMP DEFAULT NOW(),
    updated_by VARCHAR(64) NOT NULL
);

-- 8. 紧急锁变更历史（§3.2：每次变更一行，留痕审计）
CREATE TABLE IF NOT EXISTS ops_emergency_lock (
    id           BIGSERIAL PRIMARY KEY,
    lock_enabled BOOLEAN NOT NULL,
    operator     VARCHAR(64) NOT NULL,
    reason       TEXT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 种子：紧急锁初始关闭（幂等）
INSERT INTO ops_config (key, value, remark, updated_by)
SELECT 'emergency_lock', 'false', '全局紧急锁当前态：true=全部动作强制L0', 'system'
WHERE NOT EXISTS (SELECT 1 FROM ops_config WHERE key = 'emergency_lock');

INSERT INTO ops_emergency_lock (lock_enabled, operator, reason)
SELECT FALSE, 'system', '初始化：紧急锁默认关闭'
WHERE NOT EXISTS (SELECT 1 FROM ops_emergency_lock);