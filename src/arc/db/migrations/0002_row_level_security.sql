-- Row-level security: the second line of defence behind the tenant filter in every query.
--
-- The application connects as the role arc_app and names its scope in two settings (see
-- arc/db/scope.py): app.tenant_id shows one tenant, app.platform = 'on' shows all of them, and
-- neither shows nothing. The table owner is not restricted, because migrations, foreign keys and
-- the previous release run as the owner.

-- Roles belong to the server, not to one database, so it may exist already or be created by
-- another database at this moment. A login without CREATEROLE needs an administrator to run
-- CREATE ROLE arc_app NOLOGIN and GRANT arc_app TO <login> once.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'arc_app') THEN
        CREATE ROLE arc_app NOLOGIN NOBYPASSRLS;
    END IF;
EXCEPTION WHEN duplicate_object OR unique_violation THEN
    NULL;
END $$;

DO $$
BEGIN
    IF (SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = 'arc_app') THEN
        RAISE EXCEPTION 'The role arc_app must not be a superuser or have BYPASSRLS';
    END IF;
    IF NOT pg_has_role(current_user, 'arc_app', 'SET') THEN
        GRANT arc_app TO CURRENT_USER;
    END IF;
END $$;

-- No TRUNCATE, because it ignores policies.
GRANT USAGE ON SCHEMA public TO arc_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO arc_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO arc_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO arc_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO arc_app;
REVOKE ALL ON schema_migrations FROM arc_app;

-- Call this for every new table that has a tenant_id. Rows where it is NULL belong to nobody, so
-- only the platform scope sees or writes them.
CREATE FUNCTION arc_enable_tenant_rls(target regclass) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', target);
    EXECUTE format(
        'CREATE POLICY tenant_isolation ON %s USING ('
        'current_setting(''app.platform'', true) = ''on'' '
        'OR tenant_id = current_setting(''app.tenant_id'', true))', target);
END $$;

-- Memberships are included: a company sees who works in it, never where else they work.
SELECT arc_enable_tenant_rls(t::regclass) FROM unnest(ARRAY[
    'agent_run_records',
    'api_request_records',
    'approval_requests',
    'connector_configs',
    'connector_credential_audit',
    'connector_credentials',
    'connector_sync_records',
    'knowledge_chunks',
    'knowledge_documents',
    'llm_usage_records',
    'memberships',
    'skill_execution_records',
    'skills',
    'tenant_capabilities',
    'tool_execution_records',
    'webhook_events'
]) AS t;

-- tenants: a company reads and edits its own row, because the name and profile are its data.
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenants USING (
    current_setting('app.platform', true) = 'on' OR id = current_setting('app.tenant_id', true));

-- users: one person can work in several companies, so a company reads its members and changes nobody.
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
CREATE POLICY platform_only ON users USING (current_setting('app.platform', true) = 'on');
CREATE POLICY tenant_members ON users FOR SELECT USING (EXISTS (
    SELECT FROM memberships m
    WHERE m.user_id = users.id AND m.tenant_id = current_setting('app.tenant_id', true)));

-- sessions: a session id signs a person in, so only the sign-in code reaches them.
ALTER TABLE sessions ENABLE ROW LEVEL SECURITY;
CREATE POLICY platform_only ON sessions USING (current_setting('app.platform', true) = 'on');

-- platform_capabilities: no tenant data, and every capability check reads it. Only the platform writes.
ALTER TABLE platform_capabilities ENABLE ROW LEVEL SECURITY;
CREATE POLICY platform_only ON platform_capabilities
    USING (current_setting('app.platform', true) = 'on');
CREATE POLICY readable ON platform_capabilities FOR SELECT USING (true);

-- Postgres does not use the full-text index under a policy, because the @@ operator is not marked
-- leakproof, and then reads every chunk of the tenant. This runs as the owner, so it can use the
-- index. It repeats the policy's check for arc_app and returns ids only.
CREATE FUNCTION arc_matching_chunks(tenant text, query tsquery) RETURNS SETOF varchar
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT id FROM knowledge_chunks WHERE tenant_id = tenant AND search_vector @@ query
        AND (tenant = current_setting('app.tenant_id', true)
             OR current_setting('app.platform', true) = 'on'
             OR current_setting('role') <> 'arc_app')
$$;
REVOKE EXECUTE ON FUNCTION arc_matching_chunks FROM PUBLIC;
GRANT EXECUTE ON FUNCTION arc_matching_chunks TO arc_app;

-- The same for the run that an approval stopped: a plain column can use its index, ->> cannot.
ALTER TABLE skill_execution_records
    ADD COLUMN approval_id TEXT GENERATED ALWAYS AS (metadata_json->>'approval_id') STORED;
DROP INDEX idx_skill_execution_records_approval_id;
CREATE INDEX idx_skill_execution_records_approval ON skill_execution_records(tenant_id, approval_id);
