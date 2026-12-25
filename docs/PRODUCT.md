# Product

## The problem

Companies cannot automate with AI because models do not know how the company works. That knowledge is scattered over chat, documents, tickets and CRMs, much of it unwritten, contradictory or out of date. Search and document chatbots can retrieve text; they cannot tell an agent how a refund is decided, who must approve it and what the exceptions are.

## The product

ARC is a multi-tenant SaaS platform whose centre is the **Company Brain** (module 12). It connects to a company's systems, extracts how the company actually operates, and turns that into versioned, source-attributed **skills** an agent can execute: inputs, decision logic, business rules, approvals, exceptions and checks. Everything else exists to make that safe to sell and run.

## Who uses it

| Person | Job |
|---|---|
| Employee | Ask questions, start allowed workflows |
| Operations user | Run skills and tools, watch syncs and webhooks |
| Company administrator | People, connectors, skills, approvals, billing for one company |
| Platform administrator | Runs ARC itself. Gets no automatic access to customer content |

## The 13 modules

Status is what the code does today, not what is planned.

| # | Module | Today | Missing |
|---|---|---|---|
| 1 | Multi-tenant platform | Tenants, memberships, isolation in every query and again in Postgres (row-level security), usage per tenant | Billing |
| 2 | Enterprise SSO | Google sign-in, sessions, five roles stored per tenant | SAML, generic OIDC, SCIM |
| 3 | Connector pack | GitHub, Slack and Linear read sync; Slack posting | Salesforce, HubSpot, Google Workspace, scheduled and incremental sync |
| 4 | Secure RAG | Upload, hybrid search, citations, tenant filter | Permissions per document, audit log of questions, measured quality with real models |
| 5 | Customer health dashboard | Usage summary, component health | Adoption, SLA targets, alerts |
| 6 | Webhook engine | Signature check, retries with backoff, dead letters, idempotency | Payload reaches the skill, outbound webhooks, endpoint setup in the UI |
| 7 | One-click deployment | Container image | Serving the UI, provisioning, migrations, backups, rollback |
| 8 | PII redaction | Detection and masking before storage and of questions; the agent's model sees placeholders | Compliance log, export and erasure |
| 9 | Incident response | Structured logs with request ids | Tracing, incidents, post-mortems, customer messages |
| 10 | Metering and billing | API and model usage recorded per tenant | Metered features, Stripe |
| 11 | Onboarding | Nothing | Self-serve setup, checklist, time to first value |
| 12 | Company Brain | Document knowledge and its versions; draft skills extracted with exact quotes; review and publishing; runs with checks, decisions, exceptions and approvals; an agent that asks for what is missing; conflict and staleness detection | Measured extraction quality with real models, knowledge from more systems (modules 3 and 6) |
| 13 | Public case study | Nothing | Runbook: architecture, integrations, failures, lessons, metrics |

## Rules that do not bend

1. A tenant never sees another tenant's data.
2. The model proposes; code authorizes. Model output is never permission.
3. Risky actions need a second person, once, for exactly the approved arguments.
4. Every answer and every skill can show its source.
5. A missing setting stops the app; it never degrades quietly to fake results.
