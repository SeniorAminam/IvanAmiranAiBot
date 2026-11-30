-- Additive observability fields for existing ingestion jobs.
ALTER TABLE processing_jobs
    ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ;

ALTER TABLE processing_jobs
    ADD COLUMN IF NOT EXISTS finished_at TIMESTAMPTZ;

-- The table is also declared in SQLAlchemy metadata for fresh databases.
CREATE TABLE IF NOT EXISTS answer_traces (
    id UUID PRIMARY KEY,
    user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    conversation_id UUID REFERENCES conversations(id) ON DELETE SET NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    status VARCHAR(24) NOT NULL DEFAULT 'started',
    question TEXT NOT NULL,
    llm_model VARCHAR(200) NOT NULL DEFAULT '',
    embedding_model VARCHAR(300) NOT NULL DEFAULT '',
    retrieval_count INTEGER NOT NULL DEFAULT 0,
    retrieved JSONB NOT NULL DEFAULT '[]'::jsonb,
    context_text TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    user_prompt TEXT NOT NULL DEFAULT '',
    answer TEXT NOT NULL DEFAULT '',
    timings_ms JSONB NOT NULL DEFAULT '{}'::jsonb,
    error TEXT
);

CREATE INDEX IF NOT EXISTS ix_answer_traces_user_id ON answer_traces(user_id);
CREATE INDEX IF NOT EXISTS ix_answer_traces_conversation_id ON answer_traces(conversation_id);
CREATE INDEX IF NOT EXISTS ix_answer_traces_status ON answer_traces(status);
CREATE INDEX IF NOT EXISTS ix_answer_traces_received_at ON answer_traces(received_at);
