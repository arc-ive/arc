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

## Public demo

A static, read-only copy of the web app on Cloudflare Pages. No server and no database.

- `npm run build:demo` writes `frontend/dist-demo`. The one switch is the `demo-mode` alias in `vite.config.js`: the API
  client gets an adapter that answers from `frontend/demo/data/`, and the sign-in page becomes a choice of person. The
  normal build contains neither, and `demo/check.mjs` fails the build if it does or if the site holds anything secret.
- Recorded timestamps move forward by the whole days since the recording (`src/demo/shiftTimes.js`).
- Answers from the fake model are never stored; the site then hides the question box.
- Pages that call nothing new are picked up by the recorder from the app's navigation, links and buttons. Search is not
  recorded. A new page needs a new recording.

**Record again** (start ARC and load the demo knowledge as in the [Quickstart](../README.md#quickstart); set a real
`LLM_PROVIDER` and `LLM_MODEL` in `.env` to record answers), then commit `frontend/demo/data/`:

```bash
cd frontend && npm run record:demo   # ARC_API_URL if the API is not on http://localhost:8000
```

It signs in as each person in `demo/people.json`, asks the questions in `demo/questions.json`, then builds the site and
fails if a page or button leads to something that was not recorded.

**Publish.** Create the Pages project once (`npx wrangler pages project create arc-demo --production-branch main`) and set
the repository secrets `CLOUDFLARE_API_TOKEN` (permission: Cloudflare Pages, Edit) and `CLOUDFLARE_ACCOUNT_ID`.
`.github/workflows/demo-site.yml` then deploys every push to `main`. Pages serves `index.html` for unknown paths because
the site has no `404.html`, so deep links survive a reload.

## Known limits

- Isolation is enforced by application code only; Postgres row-level security is not on yet.
- Rate limits are counted per process, so run one API process until that changes.
