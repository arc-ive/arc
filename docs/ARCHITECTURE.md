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
- Postgres repeats the tenant check. The app connects as the role `arc_app`, and row-level security shows it the rows of one tenant, every tenant (platform scope: platform routes, sign-in, startup, the job worker) or, by default, none. The scope lives in `db/scope.py` and is applied each time a connection leaves the pool. Migrations run as the table owner, which is not restricted.
- Services are wired by hand in `src/arc/app.py`. At start the app applies the files in `src/arc/db/migrations/` that a database does not have yet, each in its own transaction.

## From document to answer

```text
upload or sync -> extract text -> mask PII -> chunk -> embed -> store (one transaction)
question -> mask PII -> vector + full-text search, fused -> relevance floor -> ApprovedContext -> model -> cited answer
```

`ApprovedContext` is the only thing a model sees: masked content and citation references, no tenant ids, scores or permissions. With nothing relevant the model is not called.

A question and an agent goal are masked by the same guard as documents before a model or the embedder sees them; the person gets their own words back. Answers and embeddings come from one of: a local fake (development), Cloudflare Workers AI, or OpenRouter with OpenAI embeddings. Vectors have 1024 numbers. A job that runs at start and every hour indexes any document that has no chunks from the current embedding model. A used-up AI allowance answers `429` with the reset time, and an agent run ends with `agent_ai_limit_reached`.

## From document to skill

```text
document ids -> job -> split at headings -> model: which procedures? -> model: rules of one procedure (simple JSON)
  -> code: check every quote, compile to SkillDefinition -> draft -> compare with other skills and documents
```

- The document and the model are both untrusted. The model only fills in data; the company, the tool catalog and publishing are outside its reach. All prompts are in `services/skill_extraction_prompts.py`.
- `services/skill_compiler.py` turns the simple JSON into the skill format. A reply that does not fit gets one repair with the error.
- A rule whose quote is not in the stored text (only whitespace may differ) is dropped and counted, never repaired. If other rules need it, if nothing is left, or if an action would lose its check or approval, no draft is saved and the job result says why (`problems`).
- Tickets and messages are read as one set. A pattern needs quotes from three of them, and its title says it was observed, not written.
- An existing skill with the same name or mostly the same quotes gets a new draft version. A person's draft is never overwritten. Document versions already read are skipped, so asking again is free, and a job that hits the daily AI limit goes on where it stopped.
- `KnowledgeService` is the one place that notices a source change: before a document changes, is archived or is deleted, it flags each skill whose quoted words disappear. The earlier text stays in `knowledge_document_versions`.
- Contradictions: a cheap check (shared words, different numbers or a "not") picks at most eight pairs, one model call judges them, and `skill_conflicts` keeps both quotes until a person resolves it.

## From intent to action

```text
Agent (at most 3 steps) -> SkillExecutionService -> ToolExecutionService -> tool
```

- The agent masks the goal, shows the model each runnable skill with its inputs, and gets back a skill with values, a question or "finished". Code checks that text and numbers stand in the person's words or an earlier result; a date, a choice or a yes needs words quoted from there. What is missing is asked, never guessed. Real values replace the placeholders only in the inputs of a skill.
- `SkillExecutionService` runs the published version step by step: it compares values and fills texts, and never evaluates code. The run is stored as failed before the first step, so a crash never looks like success.
- A run that waits for a person keeps its values encrypted, and exactly one request can continue it.

`ToolExecutionService` is the only place an action happens. It checks permission, policy, approval and input, then executes and writes the audit record. An approval is bound to a digest of the exact arguments, needs a second person and works once. See [capabilities](capabilities/).

## Work outside a request

Slow and scheduled work is a row in the `jobs` table, run by one worker loop inside the app process (`services/jobs.py`).

```text
request: permission check -> enqueue -> 202 {job_id}
worker:  claim (FOR UPDATE SKIP LOCKED) -> run_handler(tenant_id, ...) -> succeeded | retry later | failed
```

- Delivery is at least once, so every handler must be idempotent.
- A claimed job holds a lock that the worker renews. If the process dies, the lock expires and the job is taken over. Shutdown waits a few seconds, then hands unfinished jobs back.
- Failures retry with exponential backoff and jitter. A handler raises `DoNotRetry` when another attempt cannot help. Only an error category is stored.
- The company served longest ago is claimed first, so one long queue does not starve the others.
- A recurring job is the same row queued again after each run: approval expiry and webhook retries. There is no cron syntax.
- The payload holds ids only. An uploaded file waits in `job_uploads` and is deleted when its job ends; its text passes the PII guard before anything is stored.
- A job asked for by a person checks again, when it runs, that they are still a member with the permission.
- Connector syncs and file uploads are jobs. Agent runs and documents created as JSON still happen inside the request.
- `GET /tenants/{id}/jobs` shows a person their own jobs, or all of the company's with `observability:read`.

Model, embedding, PII and key-fetch calls are blocking libraries, so they always run in a worker thread (`call_llm`, `run_in_threadpool`).

## Public demo

A static site on Cloudflare Pages: a front page that explains ARC, and a read-only copy of the web app behind it. No server
and no database.

- `npm run build:demo` writes `frontend/dist-demo`. The one switch is the `demo-mode` alias in `vite.config.js`: the API
  client gets an adapter that answers from `frontend/demo/data/`, and the sign-in page becomes a choice of person. The
  normal build contains none of it, and `demo/check.mjs` fails the build if it does or if the site holds anything secret.
- `src/demo/on/entry.jsx` is the site's entry. `/` loads only the front page (`src/demo/on/site/`), every other path only the
  app, so neither pays for the other. The palette and its meaning are in `src/demo/on/fonts.css`: each marker colour stands
  for one kind of skill step.
- The scene on the front page is a function of the scroll position (`site/timeline.js`); `site/scene.js` puts it on the page.
  With reduced motion, in a very low window or after an error the page shows the same story standing still.
- The module list and the quickstart commands on the front page are read from `README.md` during the build
  (`demo/readme.mjs`). Change the README, not the page.
- The picture that links show is `demo/social.png`. After changing the first screen, run `npm run build:demo` and
  `npm run social:demo`. Its address is `SITE` in `vite.config.js`.
- `npm run test:demo` checks the front page and opens every page as every person. It fails on a blank page, an error or a
  request that was not recorded.
- Recorded timestamps move forward by the whole days since the recording (`src/demo/shiftTimes.js`).
- Answers from the fake model are never stored; the site then hides the question box.
- Pages that call nothing new are picked up by the recorder from the app's navigation, links and buttons. Search is not
  recorded. A new page needs a new recording.

**Record again** (start ARC and load the demo knowledge as in the [Quickstart](../README.md#quickstart); set a real
`LLM_PROVIDER` and `LLM_MODEL` in `.env` to record answers), then commit `frontend/demo/data/`:

```bash
cd frontend && npm run record:demo   # ARC_API_URL if the API is not on http://localhost:8000
```

It runs three demo skills if none ran yet (one done, one refused, one waiting for a person), signs in as each person in
`demo/people.json`, asks the questions in `demo/questions.json`, then builds the site and fails if a page or button leads to
something that was not recorded.

**Publish.** Create the Pages project once (`npx wrangler pages project create arc-company-brain --production-branch main`) and set
the repository secrets `CLOUDFLARE_API_TOKEN` (permission: Cloudflare Pages, Edit) and `CLOUDFLARE_ACCOUNT_ID`.
`.github/workflows/demo-site.yml` then deploys every push to `main`. Pages serves `index.html` for unknown paths because
the site has no `404.html`, so deep links survive a reload.

## Known limits

- Under row-level security Postgres filters with an index only for leakproof operators such as `=` and `<`, not `@@` or `->>`. Migration 0002 shows two ways around it.
- Row-level security catches a query that forgot its tenant filter. It does not contain SQL injection, because the connection that runs a query can also change its scope.
- The scope belongs to a database session, so a connection pooler in front of Postgres must use session mode.
- Rate limits are counted per process, so run one API process until that changes.
