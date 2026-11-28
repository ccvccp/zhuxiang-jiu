-- sql/002_add_acceptance.sql
-- 第 71 章表 71-1 步骤 9 的落库面: 验收结论 + 接口幂等兜底。
-- 与 001 保持同样的幂等纪律: 全部 IF NOT EXISTS, 可重复执行。
--
-- 为什么单独一张 acceptance 而不是塞进 task_trace:
--   task_trace 是"执行轨迹"(计量 + 状态), acceptance 是"判定轨迹"(结论 + 理由),
--   两者生命周期不同 —— 同一个 task 可以因返工产生多条验收记录, 只留最后一条为准。

-- ---------------------------------------------------------------- 验收结论(一任务多轮)
CREATE TABLE IF NOT EXISTS acceptance (
    id              bigserial    PRIMARY KEY,
    contract_id     varchar(24)  NOT NULL,
    task_id         varchar(32)  NOT NULL,
    verdict         varchar(16)  NOT NULL,                      -- pass | fail | conditional
    reason          text         NOT NULL DEFAULT '',
    must_ok         boolean      NOT NULL DEFAULT false,
    verification_ok boolean      NOT NULL DEFAULT false,
    needs_human     boolean      NOT NULL DEFAULT false,
    should_score    numeric(5,4),                               -- must 未全过时为 NULL
    payload         jsonb        NOT NULL DEFAULT '{}'::jsonb,  -- 完整判定记录(含 scores / rework)
    created_at      timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_acceptance_contract ON acceptance (contract_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_acceptance_task     ON acceptance (task_id, created_at DESC);

-- ---------------------------------------------------------------- 接口幂等(Redis 不可用时的兜底)
CREATE TABLE IF NOT EXISTS idempotency (
    id         bigserial    PRIMARY KEY,
    tenant     varchar(64)  NOT NULL,
    idem_key   varchar(128) NOT NULL,
    created_at timestamptz  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_idempotency_tenant_key ON idempotency (tenant, idem_key);
