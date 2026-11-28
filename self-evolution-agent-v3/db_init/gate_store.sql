-- =============================================================================
-- gate_store.sql   V2.0 门禁库初始化 DDL（PostgreSQL 15+）
-- 说明：V3.0 方案附录 B 的 upgrade_v2_to_v3.sql 以本文件为升级基线，
--       表名 / 枚举 / 字段名与升级脚本严格对应。
-- 1. 重建：DROP SCHEMA IF EXISTS gate CASCADE;
-- 2. 升级到 V3.0：执行 upgrade_v2_to_v3.sql；回退：rollback_v3_to_v2.sql
-- =============================================================================
CREATE SCHEMA IF NOT EXISTS gate;

CREATE TABLE IF NOT EXISTS gate.schema_version (
    version         text PRIMARY KEY,
    applied_at      timestamptz NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
                   WHERE t.typname = 'change_type' AND n.nspname = 'gate') THEN
        CREATE TYPE gate.change_type AS ENUM (
            'inference_kernel', 'training_infra', 'data_recipe',
            'hyperparam', 'architecture', 'serving_config'
        );
    END IF;
END$$;

CREATE TABLE IF NOT EXISTS gate.defect_event (
    event_id        text PRIMARY KEY,
    model_id        text NOT NULL,
    defect_type     text NOT NULL,
    severity_score   numeric(5,4) NOT NULL,
    evidence        jsonb NOT NULL DEFAULT '{}'::jsonb,
    detected_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS gate.hypothesis (
    hypothesis_id   text PRIMARY KEY,
    defect_event_id text NOT NULL REFERENCES gate.defect_event(event_id),
    change_type     gate.change_type NOT NULL,
    direction       text NOT NULL,
    rationale       text NOT NULL,
    status          text NOT NULL DEFAULT 'proposed',
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS gate.change_spec (
    change_spec_id  text PRIMARY KEY,
    hypothesis_id   text NOT NULL REFERENCES gate.hypothesis(hypothesis_id),
    change_type     gate.change_type NOT NULL,
    targets         text[] NOT NULL DEFAULT '{}',
    diff_uri        text NOT NULL,
    experiment_plan jsonb NOT NULL DEFAULT '{}'::jsonb,
    pass_criteria   text[] NOT NULL DEFAULT '{}',
    rollback_target text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS gate.gate_verdict (
    verdict_id        text PRIMARY KEY,
    change_spec_id    text NOT NULL REFERENCES gate.change_spec(change_spec_id),
    gate              text NOT NULL,
    status            text NOT NULL,
    reasons           jsonb NOT NULL DEFAULT '[]'::jsonb,
    metrics           jsonb NOT NULL DEFAULT '{}'::jsonb,
    threshold_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb,
    config_hash       text NOT NULL,
    exit_code         integer NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS gate.threshold_overlay (
    overlay_id     text PRIMARY KEY,
    change_type    gate.change_type NOT NULL,
    metric         text NOT NULL,
    effect_floor   numeric,
    k              numeric,
    sigma          numeric,
    n              integer,
    reason         text,
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS gate.audit_log (
    audit_id       bigserial PRIMARY KEY,
    verdict_id     text REFERENCES gate.gate_verdict(verdict_id),
    action         text NOT NULL,
    actor          text NOT NULL,
    payload_hash   text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_defect_event_type     ON gate.defect_event(defect_type);
CREATE INDEX IF NOT EXISTS idx_hypothesis_defect     ON gate.hypothesis(defect_event_id);
CREATE INDEX IF NOT EXISTS idx_change_spec_hypothesis ON gate.change_spec(hypothesis_id);
CREATE INDEX IF NOT EXISTS idx_verdict_spec          ON gate.gate_verdict(change_spec_id);

INSERT INTO gate.schema_version(version) VALUES ('2.0')
ON CONFLICT (version) DO NOTHING;
