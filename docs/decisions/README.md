# Decisions

Records of why ARC is built the way it is. They are history: older ones mention documents and a team that no longer exist. [PRODUCT.md](../PRODUCT.md) and the code win over any of them.

**V2-ADR-001 to 028** are in [V2-ADR.md](V2-ADR.md). They are a separate series from ADR-001 to 014.

| Record | Decision |
|---|---|
| [001](ADR-001-arc-unified-intelligence-architecture.md) | One application, one intelligence layer |
| [002](ADR-002-connector-provider-selection.md) | GitHub, Slack and Linear first |
| [003](ADR-003-company-brain-document-identity-and-re-ingestion.md) | A document is (tenant, source, external id); changed content makes a new version |
| [004](ADR-004-unified-intelligence-tool-calling-execution-contract.md) | The model proposes, the application executes |
| [005](ADR-005-human-intervention-approval-gate.md) | Human approval for risky tools |
| [006](ADR-006-agent-skill-orchestration.md) | The agent only acts through skills, in bounded steps |
| [007](ADR-007-production-embedding-provider-and-vector-representation.md) | OpenAI `text-embedding-3-small`, 1536 dimensions (now 1024, see below) |
| [008](ADR-008-tenant-membership-and-application-rbac-roles.md) | Membership roles and application roles are independent |
| [009](ADR-009-tenant-scoped-membership-administration.md) | Company admins manage their own members |
| [010](ADR-010-platform-observability-tenant-attribution.md) | Platform metrics may name a tenant, never show its content |
| [011](ADR-011-tenant-lifecycle-and-suspension.md) | Suspend tenants, never hard-delete |
| [012](ADR-012-self-scoped-approval-read.md) | A requester can always read their own approvals |
| [013](ADR-013-external-actions-through-the-connector-architecture.md) | External actions use separate "act" credentials |
| [014](ADR-014-optical-character-recognition-provider.md) | OCR runs locally and is off by default |

## Overturned by the current product

| Record | Said | Now |
|---|---|---|
| ADR-002 | Three connectors are enough | Salesforce, HubSpot and Google Workspace join them |
| ADR-008 | One global application role per user, set in the environment | The role is stored on each membership; platform administrator is a flag on the user, first set by `PLATFORM_ADMIN_EMAIL` |
| ADR-009 | Only the platform changes what someone may do | A company administrator also sets their members' roles, never platform administrator |
| V2-ADR-021 | No incident entity | Incidents are module 9 |
| The old product specs (deleted) | Row-level security, enterprise SSO and billing are out of scope | All three are core: modules 1, 2 and 10 |
| ADR-007 | OpenAI embeddings at 1536 dimensions | 1024 dimensions: `bge-m3` on Cloudflare Workers AI, or OpenAI asked for 1024 |
| V2-ADR-027 | Team pull-request rules | One maintainer, see [AGENTS.md](../../AGENTS.md) |
