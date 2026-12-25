-- A skill is now an executable definition with numbered versions.
CREATE TABLE skill_versions (
    tenant_id VARCHAR(255) NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    skill_id VARCHAR(255) NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    -- Copied to the skill when published, so an unreviewed draft cannot rename what runs.
    name VARCHAR(255) NOT NULL,
    purpose TEXT NOT NULL,
    definition JSONB NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'published', 'rejected', 'superseded')),
    origin VARCHAR(20) NOT NULL CHECK (origin IN ('person', 'extracted')),
    created_by VARCHAR(255) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    reviewed_by VARCHAR(255),
    reviewed_at TIMESTAMPTZ,
    note TEXT,
    PRIMARY KEY (skill_id, version)
);
CREATE UNIQUE INDEX skill_versions_one_draft ON skill_versions (skill_id) WHERE status = 'draft';
CREATE UNIQUE INDEX skill_versions_one_published ON skill_versions (skill_id)
    WHERE status = 'published';
CREATE INDEX skill_versions_tenant ON skill_versions (tenant_id);
SELECT arc_enable_tenant_rls('skill_versions');

-- {reason, document_id, since}, and who dismissed it with which note.
ALTER TABLE skills ADD COLUMN review JSONB;
ALTER TABLE skills ALTER COLUMN definition SET DEFAULT '{}';
-- The old free-text skills cannot run. They stay readable by name until somebody writes them anew.
UPDATE skills SET status = 'archived';

ALTER TABLE skill_execution_records ADD COLUMN steps JSONB NOT NULL DEFAULT '[]';
-- Which values the run used, with personal data masked.
ALTER TABLE skill_execution_records ADD COLUMN inputs JSONB NOT NULL DEFAULT '{}';
ALTER TABLE skill_execution_records ADD COLUMN outputs JSONB NOT NULL DEFAULT '{}';
ALTER TABLE skill_execution_records DROP CONSTRAINT ck_skill_execution_records_status;
ALTER TABLE skill_execution_records ADD CONSTRAINT ck_skill_execution_records_status CHECK (
    status IN ('succeeded', 'refused', 'failed', 'precondition_failed', 'approval_required', 'denied')
);
UPDATE skill_execution_records SET status = 'refused' WHERE status = 'precondition_failed';
-- A run paused in the old format has no version to continue with.
UPDATE skill_execution_records SET status = 'failed', failure_code = 'interrupted'
    WHERE status = 'approval_required';
CREATE INDEX skill_execution_records_recent ON skill_execution_records (tenant_id, created_at DESC);

-- A repeated webhook must see what the first attempt returned, not only that it happened.
ALTER TABLE tool_execution_records ADD COLUMN encrypted_output BYTEA;

-- An agent run can wait for an answer or an approval. What it needs to go on is encrypted.
ALTER TABLE agent_run_records ADD COLUMN encrypted_state BYTEA;
ALTER TABLE agent_run_records DROP CONSTRAINT ck_agent_run_records_status;
ALTER TABLE agent_run_records ADD CONSTRAINT ck_agent_run_records_status CHECK (
    status IN ('succeeded', 'refused', 'failed', 'approval_required', 'needs_input',
               'max_steps_reached')
);
