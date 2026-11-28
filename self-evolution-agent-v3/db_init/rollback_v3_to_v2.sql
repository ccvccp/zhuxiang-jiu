-- =============================================================================
-- rollback_v3_to_v2.sql   V3.0 到 V2.0 回滚脚本（与 upgrade_v2_to_v3.sql 一一对应）
-- 回滚后需：① 配置引用切回 V2.0（引擎按 gate/2.0 加载）；② 重跑 V2.0 冒烟确认还原
-- =============================================================================
BEGIN;
-- 回滚新增表
DROP TABLE IF EXISTS gate.website_optimization_kb;

-- 回滚新增字段
ALTER TABLE gate.threshold_overlay DROP COLUMN IF EXISTS scene;
ALTER TABLE gate.gate_verdict     DROP COLUMN IF EXISTS scene;
ALTER TABLE gate.change_spec      DROP COLUMN IF EXISTS scene;
ALTER TABLE gate.hypothesis
    DROP COLUMN IF EXISTS scene,
    DROP COLUMN IF EXISTS optimization_domain;
ALTER TABLE gate.defect_event
    DROP COLUMN IF EXISTS scene,
    DROP COLUMN IF EXISTS site_id,
    DROP COLUMN IF EXISTS page_path,
    DROP COLUMN IF EXISTS interface_path;

DELETE FROM gate.schema_version WHERE version = '3.0';

-- 说明：PostgreSQL 枚举值无法直接删除，回滚时通过配置控制不再使用新枚举即可
COMMIT;
