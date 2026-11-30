-- Rollback for 0001_knowledge_flow_observability.sql.
-- This drops observability records but preserves all source knowledge and jobs.
DROP TABLE IF EXISTS answer_traces;
ALTER TABLE processing_jobs DROP COLUMN IF EXISTS started_at;
ALTER TABLE processing_jobs DROP COLUMN IF EXISTS finished_at;
DELETE FROM app_schema_migrations WHERE version = '0001';
