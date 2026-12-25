-- Platform jobs have no tenant_id, so only the worker sees them.
SELECT arc_enable_tenant_rls('jobs');
SELECT arc_enable_tenant_rls('job_uploads');
