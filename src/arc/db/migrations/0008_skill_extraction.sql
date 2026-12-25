-- Every text a document has had, once it changed. Already masked, like the document itself.
-- shortcut: versions are kept as long as the document; add a limit if synced records change hourly.
CREATE TABLE knowledge_document_versions (
    document_id VARCHAR(255) NOT NULL REFERENCES knowledge_documents(id) ON DELETE CASCADE,
    tenant_id VARCHAR(255) NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    changed_at TIMESTAMPTZ NOT NULL,
    changed_by VARCHAR(255),
    PRIMARY KEY (document_id, version)
);
CREATE INDEX knowledge_document_versions_tenant ON knowledge_document_versions (tenant_id);

-- What was already read, so unchanged documents cost nothing and a postponed job goes on where it stopped.
CREATE TABLE skill_extraction_runs (
    tenant_id VARCHAR(255) NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    -- Digest of the document ids and versions that were read together.
    source_key VARCHAR(64) NOT NULL,
    job_id VARCHAR(255) NOT NULL,
    result JSONB NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source_key)
);

CREATE TABLE skill_conflicts (
    id VARCHAR(255) PRIMARY KEY,
    tenant_id VARCHAR(255) NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    topic VARCHAR(200) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    skill_id VARCHAR(255),
    -- [{document_id, title, quote}], always two.
    sides JSONB NOT NULL,
    -- Digest of both sides: a contradiction a person resolved is not reported again.
    fingerprint VARCHAR(64) NOT NULL,
    found_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ,
    resolved_by VARCHAR(255),
    note TEXT,
    UNIQUE (tenant_id, fingerprint)
);

SELECT arc_enable_tenant_rls('knowledge_document_versions');
SELECT arc_enable_tenant_rls('skill_extraction_runs');
SELECT arc_enable_tenant_rls('skill_conflicts');

ALTER TABLE llm_usage_records DROP CONSTRAINT ck_llm_usage_records_call_type;
ALTER TABLE llm_usage_records ADD CONSTRAINT ck_llm_usage_records_call_type
    CHECK (call_type IN ('complete', 'propose_tool', 'propose_skill', 'extract_skill'));
