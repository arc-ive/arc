export const queryKeys = {
  health: ['health'],
  me: (userId) => ['auth', 'me', userId],
  platformUsers: () => ['platform', 'users'],
  platformTenants: () => ['platform', 'tenants'],
  userTenants: (userId) => ['users', userId, 'tenants'],
  tenant: (tenantId) => ['tenants', tenantId],
  tenantUsers: (tenantId) => ['tenants', tenantId, 'users'],
  knowledge: (tenantId) => ['tenants', tenantId, 'knowledge'],
  knowledgeDocument: (tenantId, documentId) => [
    'tenants',
    tenantId,
    'knowledge',
    documentId,
  ],
  knowledgeSearch: (tenantId, query, limit) => [
    'tenants',
    tenantId,
    'knowledge',
    'search',
    query,
    limit,
  ],
  skills: (tenantId) => ['tenants', tenantId, 'skills'],
  skill: (tenantId, skillId) => ['tenants', tenantId, 'skills', skillId],
  skillVersions: (tenantId, skillId) => ['tenants', tenantId, 'skills', skillId, 'versions'],
  skillRuns: (tenantId, skillId) => ['tenants', tenantId, 'skill-runs', skillId ?? 'all'],
  skillRun: (tenantId, runId) => ['tenants', tenantId, 'skill-runs', 'detail', runId],
  skillConflicts: (tenantId) => ['tenants', tenantId, 'skill-conflicts'],
  documentVersions: (tenantId, documentId) => [
    'tenants',
    tenantId,
    'knowledge',
    documentId,
    'versions',
  ],
  tools: (tenantId) => ['tenants', tenantId, 'tools'],
  connectors: (tenantId) => ['tenants', tenantId, 'connectors'],
  job: (tenantId, jobId) => ['tenants', tenantId, 'jobs', jobId],
  webhookEvents: (tenantId) => ['tenants', tenantId, 'webhooks', 'events'],
  observabilityTenant: (tenantId, hours) => [
    'tenants',
    tenantId,
    'observability',
    'usage-summary',
    hours,
  ],
  observabilityPlatform: () => ['observability', 'platform', 'summary'],
  healthComponents: () => ['observability', 'health'],
  agentRuns: (tenantId) => ['tenants', tenantId, 'agent-runs'],
  agentRun: (tenantId, runId) => ['tenants', tenantId, 'agent-runs', 'detail', runId],
  approvals: (tenantId) => ['tenants', tenantId, 'approvals'],
  // The status filter is part of the key: the server filters, so two
  // filters are two different results and must not share a cache entry.
  // Keeping the prefix above unchanged means invalidating `approvals`
  // still refreshes every status variant after a decision.
  approvalsList: (tenantId, status) => [
    'tenants',
    tenantId,
    'approvals',
    'list',
    status ?? 'all',
  ],
}

export default queryKeys
