-- sql/001_init.sql
-- Hive 平台独立库(PostgreSQL 15+ / pgvector). 与站点 drama85(MySQL) 物理隔离,
-- 只允许经 HTTPS + HMAC 的 API 交互, 不共用 Redis 键空间。
-- 幂等: 全部 IF NOT EXISTS, 可重复执行。
--
-- 字段补齐依据(方案第 473 行 "五类字段: 主键 + 关联键 + 状态 + 计量 + 治理"):
--   task_trace      + sla_level / degrade_count
--   llm_call        + cache_hit / cache_reason / retry_of
--   review_candidate+ candidate_fingerprint / severity / scenario_id
--   review_finding  + meta_check_state / evidence_ref / waiver_id
--   model_version   + gray_stage / rollback_reason
--   sop_entry       + stale_flag / last_hit_at
-- 黑板只存指针: 正文落对象存储, blackboard 只保留 output_ref 与 jsonb 元数据。

CREATE EXTENSION IF NOT EXISTS vector;

-- ---------------------------------------------------------------- 契约(入口一次校验)
CREATE TABLE IF NOT EXISTS contract (
    contract_id     varchar(24)  PRIMARY KEY,                 -- c-YYYYMMDD-NNNN, 平台铸造
    tenant          varchar(64)  NOT NULL,
    entry           varchar(32)  NOT NULL,                    -- trae-cn | site-backend
    goal            text         NOT NULL,                    -- 10..300 字
    deliverables    jsonb        NOT NULL DEFAULT '[]'::jsonb,-- 带类型前缀 file:/branch:/patch:/report:/table:
    rubric          jsonb        NOT NULL DEFAULT '[]'::jsonb,-- 含至少 1 条 must
    constraints     jsonb        NOT NULL DEFAULT '[]'::jsonb,
    budget_token    integer      NOT NULL,
    budget_calls    integer      NOT NULL,
    budget_minutes  integer      NOT NULL,
    deadline        timestamptz  NOT NULL,
    max_rounds      smallint     NOT NULL DEFAULT 2,
    approvals       jsonb        NOT NULL DEFAULT '[]'::jsonb,-- delete/publish/merge/pay/grant
    signature       varchar(128) NOT NULL,                    -- HMAC-SHA256, TTL 1h
    signed_at       timestamptz  NOT NULL,
    schema_version  varchar(8)   NOT NULL DEFAULT '1.0',
    status          varchar(16)  NOT NULL DEFAULT 'accepted', -- accepted|running|done|failed|aborted
    created_at      timestamptz  NOT NULL DEFAULT now(),
    updated_at      timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_contract_tenant_created ON contract (tenant, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_contract_status         ON contract (status);

-- ---------------------------------------------------------------- 任务轨迹(计量 + 治理)
CREATE TABLE IF NOT EXISTS task_trace (
    task_id        varchar(32) PRIMARY KEY,
    contract_id    varchar(24) NOT NULL REFERENCES contract (contract_id) ON DELETE RESTRICT,
    tenant         varchar(64) NOT NULL,
    entry          varchar(32) NOT NULL,
    status         varchar(16) NOT NULL DEFAULT 'queued',     -- queued|running|reviewing|done|failed|aborted
    total_tokens   integer     NOT NULL DEFAULT 0,
    elapsed_ms     integer     NOT NULL DEFAULT 0,
    sla_level      varchar(8)  NOT NULL DEFAULT 'P2',
    degrade_count  smallint    NOT NULL DEFAULT 0,
    created_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz
);
CREATE INDEX IF NOT EXISTS idx_task_trace_contract ON task_trace (contract_id);
CREATE INDEX IF NOT EXISTS idx_task_trace_status   ON task_trace (status, created_at DESC);

-- ---------------------------------------------------------------- 单次模型调用(缓存/路由/重试)
CREATE TABLE IF NOT EXISTS llm_call (
    id                bigserial    PRIMARY KEY,
    task_id           varchar(32)  NOT NULL,
    model             varchar(64)  NOT NULL,
    prompt_tokens     integer      NOT NULL DEFAULT 0,
    completion_tokens integer      NOT NULL DEFAULT 0,
    cache_hit_token   integer      NOT NULL DEFAULT 0,
    cache_hit         boolean      NOT NULL DEFAULT false,
    cache_reason      varchar(64),
    route_tier        varchar(8),                              -- small | large | external
    route_conf        numeric(5,4),
    route_reason      varchar(64),
    retry_count       smallint     NOT NULL DEFAULT 0,
    retry_of          bigint REFERENCES llm_call (id) ON DELETE SET NULL,
    created_at        timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_llm_call_task   ON llm_call (task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_llm_call_route  ON llm_call (route_tier, route_conf);

-- ---------------------------------------------------------------- 共享黑板(只有指针)
CREATE TABLE IF NOT EXISTS blackboard (
    id          bigserial    PRIMARY KEY,
    task_id     varchar(32)  NOT NULL,
    tenant      varchar(64)  NOT NULL,
    entry       varchar(32)  NOT NULL,
    subtask_id  varchar(32),
    status      varchar(16)  NOT NULL,                         -- queued|running|done|failed
    doc         jsonb        NOT NULL DEFAULT '{}'::jsonb,     -- 元数据: 子任务状态/预算/摘要指针
    output_ref  varchar(512),                                  -- 对象存储 key, 正文外置
    created_at  timestamptz  NOT NULL DEFAULT now(),
    updated_at  timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_blackboard_task ON blackboard (task_id, id);
COMMENT ON TABLE blackboard IS '共享黑板: 只存指针与元数据, Redis Stream 通道 hive:blackboard';

-- ---------------------------------------------------------------- 审查: 候选 / 判定 / 指标
CREATE TABLE IF NOT EXISTS review_candidate (
    id                    bigserial    PRIMARY KEY,
    task_id               varchar(32)  NOT NULL,
    candidate_fingerprint varchar(64)  NOT NULL,               -- 去重指纹(rule|file|line|evidence)
    severity              varchar(8)   NOT NULL DEFAULT 'info',-- blocker|major|minor|info
    scenario_id           varchar(32),
    rule                  varchar(16)  NOT NULL,               -- A1..A10 / R01.. / HW-1..
    file                  varchar(512) NOT NULL,
    line                  integer      NOT NULL DEFAULT 0,
    evidence              text         NOT NULL,
    created_at            timestamptz  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_review_candidate_fp
    ON review_candidate (task_id, candidate_fingerprint);

CREATE TABLE IF NOT EXISTS review_finding (
    id                bigserial    PRIMARY KEY,
    candidate_id      bigint       NOT NULL REFERENCES review_candidate (id) ON DELETE CASCADE,
    task_id           varchar(32)  NOT NULL,
    verdict           varchar(16)  NOT NULL,                   -- confirmed|rejected|uncertain
    meta_check_state  varchar(16)  NOT NULL DEFAULT 'pending', -- pending|pass|fail
    evidence_ref      varchar(512),
    waiver_id         varchar(32),
    reason            text,
    created_at        timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_review_finding_task ON review_finding (task_id, verdict);

CREATE TABLE IF NOT EXISTS review_metric (
    id            bigserial    PRIMARY KEY,
    task_id       varchar(32)  NOT NULL,
    rule_id       varchar(16)  NOT NULL,
    judge         varchar(16)  NOT NULL,                       -- deterministic|review
    gate          varchar(8)   NOT NULL,                       -- must|should
    weight        numeric(5,3) NOT NULL DEFAULT 1.0,
    passed        boolean,
    score         numeric(5,4),
    evidence_gap  boolean      NOT NULL DEFAULT false,
    created_at    timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_review_metric_task ON review_metric (task_id);

-- ---------------------------------------------------------------- SOP 置信度(退场/回归)
CREATE TABLE IF NOT EXISTS sop_entry (
    id           bigserial    PRIMARY KEY,
    sop_key      varchar(128) NOT NULL,
    family       varchar(64)  NOT NULL,
    confidence   numeric(5,4) NOT NULL DEFAULT 0.0,
    hits         integer      NOT NULL DEFAULT 0,
    fails        integer      NOT NULL DEFAULT 0,
    stale_flag   boolean      NOT NULL DEFAULT false,
    last_hit_at  timestamptz,
    updated_at   timestamptz  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sop_entry_key ON sop_entry (sop_key);

-- ---------------------------------------------------------------- 模型版本与灰度
CREATE TABLE IF NOT EXISTS model_version (
    id              bigserial    PRIMARY KEY,
    model_name      varchar(64)  NOT NULL,
    version         varchar(32)  NOT NULL,
    gray_stage      varchar(16)  NOT NULL DEFAULT 'shadow',    -- shadow|canary|partial|full
    rollback_reason varchar(128),
    metric_snapshot jsonb        NOT NULL DEFAULT '{}'::jsonb,
    created_at      timestamptz  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_model_version ON model_version (model_name, version);

-- ---------------------------------------------------------------- 路由样本(分类器训练/回流)
CREATE TABLE IF NOT EXISTS router_dataset (
    id          bigserial    PRIMARY KEY,
    task_id     varchar(32),
    features    jsonb        NOT NULL DEFAULT '{}'::jsonb,
    label       varchar(8)   NOT NULL,                          -- small | large
    source      varchar(32)  NOT NULL DEFAULT 'online',         -- online | replay | manual
    embedding   vector(1024),
    created_at  timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_router_dataset_label ON router_dataset (label, created_at DESC);

-- ---------------------------------------------------------------- 微调语料(教师-学生分歧)
CREATE TABLE IF NOT EXISTS finetune_corpus (
    id             bigserial   PRIMARY KEY,
    model_version  varchar(32) NOT NULL,
    prompt         text        NOT NULL,
    chosen         text        NOT NULL,
    rejected       text,
    disagreement   numeric(5,4),
    source         varchar(32) NOT NULL DEFAULT 'distill',
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_finetune_corpus_version ON finetune_corpus (model_version, created_at DESC);
