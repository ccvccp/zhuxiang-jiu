-- =============================================================================
-- upgrade_v2_to_v3.sql   V2.0 到 V3.0 数据库增量升级脚本
-- 操作：仅追加字段、扩展枚举，零修改原有表结构与数据
-- 回滚：配套 rollback_v3_to_v2.sql 可一键还原
-- =============================================================================
BEGIN;

-- 1. 扩展 change_type 枚举，追加网站场景六类变更
ALTER TYPE gate.change_type ADD VALUE IF NOT EXISTS 'cdn_optimization';
ALTER TYPE gate.change_type ADD VALUE IF NOT EXISTS 'database_optimization';
ALTER TYPE gate.change_type ADD VALUE IF NOT EXISTS 'cache_optimization';
ALTER TYPE gate.change_type ADD VALUE IF NOT EXISTS 'service_capacity';
ALTER TYPE gate.change_type ADD VALUE IF NOT EXISTS 'frontend_performance';
ALTER TYPE gate.change_type ADD VALUE IF NOT EXISTS 'stability_optimization';

-- 2. 缺陷事件表：新增场景字段与网站专属定位字段（全可空，默认模型场景）
ALTER TABLE gate.defect_event
    ADD COLUMN IF NOT EXISTS scene text NOT NULL DEFAULT 'ai_model',
    ADD COLUMN IF NOT EXISTS site_id text,
    ADD COLUMN IF NOT EXISTS page_path text,
    ADD COLUMN IF NOT EXISTS interface_path text;

-- 3. 假设表：新增场景字段与优化域字段
ALTER TABLE gate.hypothesis
    ADD COLUMN IF NOT EXISTS scene text NOT NULL DEFAULT 'ai_model',
    ADD COLUMN IF NOT EXISTS optimization_domain text;

-- 4. 变更单表：新增场景字段
ALTER TABLE gate.change_spec
    ADD COLUMN IF NOT EXISTS scene text NOT NULL DEFAULT 'ai_model';

-- 5. 裁决表：新增场景字段
ALTER TABLE gate.gate_verdict
    ADD COLUMN IF NOT EXISTS scene text NOT NULL DEFAULT 'ai_model';

-- 6. 阈值叠加表：新增场景字段
ALTER TABLE gate.threshold_overlay
    ADD COLUMN IF NOT EXISTS scene text NOT NULL DEFAULT 'ai_model';

-- 7. 网站场景优化知识库：独立表，不侵入原有结构
CREATE TABLE IF NOT EXISTS gate.website_optimization_kb (
    kb_id text PRIMARY KEY,
    defect_type text NOT NULL,
    optimization_pattern text NOT NULL,
    change_type gate.change_type NOT NULL,
    historical_success_rate numeric(4,3),
    avg_gain numeric,
    avg_cost numeric,
    risk_level text,
    tags text[],
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE gate.website_optimization_kb
    IS '网站架构优化知识库，与模型知识库物理隔离';

INSERT INTO gate.schema_version(version) VALUES ('3.0')
ON CONFLICT (version) DO NOTHING;

COMMIT;
