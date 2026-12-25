# Architecture

One FastAPI application, one Postgres database with pgvector, one React app. Modules are separated by package, not by network.

## A request

```text
rate limit -> CSRF -> telemetry -> sign-in (session cookie, else bearer JWT)
  -> tenant context (tenant active, user exists, membership exists)
  -> permission check -> service -> repository (SQL always filtered by tenant) -> Postgres
```

- `TenantContext` is built by the server from the membership table. A tenant id in a path must match it; one in a body is never trusted.
- Membership role (owner, member, viewer) and application role (what you may do) are separate. The application role is stored on each membership, so it differs per company; platform administrator is a flag on the user. Permissions live in `security/authorization.py` and deny by default.
- Services are wired by hand in `src/arc/app.py`. At start the app applies the files in `src/arc/db/migrations/` that a database does not have yet, each in its own transaction.

## From document to answer

```text
upload or sync -> extract text -> mask PII -> chunk -> embed -> store (one transaction)
question -> mask PII -> vector + full-text search, fused -> relevance floor -> ApprovedContext -> model -> cited answer
```

`ApprovedContext` is the only thing a model sees: masked content and citation references, no tenant ids, scores or permissions. With nothing relevant the model is not called.

A question and an agent goal are masked by the same guard as documents before a model or the embedder sees them; the person gets their own words back. Answers and embeddings come from one of: a local fake (development), Cloudflare Workers AI, or OpenRouter with OpenAI embeddings. Vectors have 1024 numbers. At start the app indexes any document that has no chunks from the current embedding model. A used-up AI allowance answers `429` with the reset time, and an agent run ends with `agent_ai_limit_reached`.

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
