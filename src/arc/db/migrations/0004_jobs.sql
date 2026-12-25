-- Work that runs outside the request that asked for it.
CREATE TABLE jobs (
    id VARCHAR(255) PRIMARY KEY,
    -- NULL only for platform jobs (sweeps across companies).
    tenant_id VARCHAR(255) REFERENCES tenants(id) ON DELETE CASCADE,
    kind VARCHAR(100) NOT NULL,
    -- Ids only: never content or secrets.
    payload JSONB NOT NULL DEFAULT '{}',
    result JSONB,
    status VARCHAR(20) NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    run_at TIMESTAMPTZ NOT NULL,
    locked_until TIMESTAMPTZ,
    lock_token VARCHAR(64),
    started_at TIMESTAMPTZ,
    error_kind VARCHAR(100),
    unique_key VARCHAR(255),
    repeat_seconds INTEGER CHECK (repeat_seconds > 0),
    created_by VARCHAR(255),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    CHECK (repeat_seconds IS NULL OR unique_key IS NOT NULL)
);

-- One waiting job per key; a recurring job keeps its key while it runs.
CREATE UNIQUE INDEX jobs_unique_key ON jobs (COALESCE(tenant_id, ''), unique_key)
    WHERE status = 'queued' OR repeat_seconds IS NOT NULL;
CREATE INDEX jobs_claim ON jobs (run_at) WHERE status IN ('queued', 'running');
CREATE INDEX jobs_last_served ON jobs ((COALESCE(tenant_id, '')), started_at);
CREATE INDEX jobs_tenant_recent ON jobs (tenant_id, created_at DESC);

-- The file of a queued upload, deleted when its job ends.
CREATE TABLE job_uploads (
    job_id VARCHAR(255) PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    tenant_id VARCHAR(255) NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    data BYTEA NOT NULL,
    filename TEXT,
    source VARCHAR(50) NOT NULL,
    provenance TEXT NOT NULL,
    external_id TEXT
);
