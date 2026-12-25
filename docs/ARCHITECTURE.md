# Architecture

One FastAPI application, one Postgres database with pgvector, one React app. Modules are separated by package, not by network.

## A request

```text
rate limit -> CSRF -> telemetry -> sign-in (session cookie, else bearer JWT)
  -> tenant context (tenant active, user exists, membership exists)
  -> permission check -> service -> repository (SQL always filtered by tenant) -> Postgres
```

- `TenantContext` is built by the server from the membership table. A tenant id in a path must match it; one in a body is never trusted.
- Membership role (owner, member, viewer) and application role (what you may do) are separate. Permissions live in `security/authorization.py` and deny by default.
- Services are wired by hand in `src/arc/app.py`. `src/arc/db/schema.sql` runs in full at every start, so each statement must be idempotent and must accept rows in every state.

## From document to answer

```text
upload or sync -> extract text -> mask PII -> chunk -> embed -> store (one transaction)
question -> vector + full-text search, fused -> relevance floor -> ApprovedContext -> model -> cited answer
```

`ApprovedContext` is the only thing a model sees: masked content and citation references, no tenant ids, scores or permissions. With nothing relevant the model is not called.

## From intent to action

```text
Agent (at most 3 steps) -> SkillExecutionService -> ToolExecutionService -> tool
```

`ToolExecutionService` is the only place an action happens. It checks permission, policy, approval and input, then executes and writes the audit record. An approval is bound to a digest of the exact arguments, needs a second person and works once. See [capabilities](capabilities/).

## Work outside a request

Two loops inside the app process: approval expiry and webhook retries. Syncs, uploads and agent runs still happen inside the request that starts them. Model, embedding, PII and key-fetch calls are blocking libraries, so they always run in a worker thread (`call_llm`, `run_in_threadpool`).

## Known limits

- Isolation is enforced by application code only; Postgres row-level security is not on yet.
- Rate limits are counted per process, so run one API process until that changes.
- There is no migration tool: a schema change must be expressible as idempotent SQL.
