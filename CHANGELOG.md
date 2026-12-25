# Changelog

## Unreleased

ARC moves from a team project to a single maintainer.

### Added

- A public demo build of the web app: recorded from a running ARC, read-only, hosted as static files.
- A front page for the public site: a scroll-driven refund procedure, safety rules to try, and the module status read from
  the README.

### Security

- ARC refuses to start outside development with fake AI providers, simulated connectors or the example secrets. Demo
  companies are created only in development.
- Questions in Ask Arc and agent goals are masked before a model or the embedder sees them.
- `pypdf` 7 fixes a crafted PDF using excessive memory during upload (CVE-2026-150312).
- Postgres row-level security backs up the tenant filter in every query. The first start creates the database role `arc_app`; a
  database login that may not create roles needs an administrator to run `CREATE ROLE arc_app NOLOGIN` and
  `GRANT arc_app TO <login>` once. The same applies before restoring a backup on a new server.
- Presidio no longer writes the text it is cleaning into the log when `LOG_LEVEL` is `DEBUG`.

### Added

- Skills are typed data that ARC runs itself: inputs, checks, decisions, approvals, tool calls, outputs and final conditions.
  Before, a caller had to send the tool calls and vouch for the preconditions.
- Five demo skills with their source documents in a development start, and an evaluation of what they decide.
- A run and each step of an agent run show the input values that were used, with personal data masked in the stored copy.
- Skills have versions, a draft and a published one. A waiting run continues with the version it started with.
- The agent asks for a missing value instead of guessing, and continues after an answer or an approval. Its model sees
  placeholders instead of personal data.
- Web screens for procedures: review each rule next to its source, publish, write and run without JSON, draft from documents,
  settle conflicts and read earlier document versions.
- Draft skills from documents, tickets and messages (`POST /tenants/{id}/skill-extractions`). Every rule carries the exact words
  it came from, and a person publishes or rejects the draft.
- A changed document keeps its earlier versions, and a skill that quotes words no longer in a document is flagged for review.
- Contradictions between documents are listed until a person resolves them with a note.
- Cloudflare Workers AI for answers and embeddings (`workers_ai`), within its free daily allowance.
- A used-up AI allowance gives a clear message and `429` instead of a failure without a reason. An upload that meets it
  continues after the reset.

### Breaking

- Embeddings have 1024 dimensions. Stored chunks are dropped and rebuilt from the documents in the background.
  Going back to the previous release needs a database backup: it cannot write to the new column.
- `OMNIROUTE_BASE_URL` is now `LLM_BASE_URL` and `EMBEDDING_BASE_URL`. `EMBEDDING_DIMENSION` is gone.

- Skills use a new format and new routes (`/skills/{id}/draft`, `/versions/{n}/publish`, `/runs`; `/skill-runs/{id}/resume`).
  Skills in the old free-text format are archived and cannot run; the app shows only their name, and their text stays in the
  database column `skills.definition`. Write them again, or draft them from the document they came from. `POST .../skills/{id}/execute` is gone.
- A webhook action has `inputs` for its skill in place of tool calls.

### Changed: roles

- Roles are stored per company and changed on the People screen. `APPLICATION_ROLE_ASSIGNMENTS` is gone: set
  `PLATFORM_ADMIN_EMAIL` for the first platform administrator. After upgrading, every existing member other than the demo
  people is an employee until someone sets their role.

### Fixed

- AI usage records are stored again: each one was dropped because it had no time.
- A Skill title is no longer masked as if it were a person's name.
- Ask Arc names the documents it used by their title. Uploaded documents showed a generated id.
- Model, embedding, PII and sign-in key calls no longer block other requests while they run.
- A dead-lettered webhook event no longer stops the application from starting.
- Approvals: the status filter and count cover every request, an expired request no longer blocks a new one, two people can
  ask for the same action, and a run paused on an approval resumes where the server recorded it.
- Employees can use the agent's low-risk tools. Gated tools still need the full permission.
- The language model is loaded once per process instead of once per service.
- Connectors: one bad record no longer stops a sync, issues of two GitHub repositories no longer overwrite each other, Slack
  finds channels past the first page, and the Linear query is valid. GitHub issues get a new id on
  the next sync, and the copy under the old id is archived.
- Knowledge: two people editing a document at once no longer lose a change, and search fills its result limit in small tenants.
- Webhooks: events stuck in `received` are recovered, failures a retry cannot fix go straight to `dead_letter`, and an operator
  can replay them.
- Web app: one crashed page no longer blanks the whole app, document lists show readable text instead of Markdown, and the
  header shows a name instead of a user id.
- Web app: dialogs keep focus while typing, lists load past the first page, buttons follow the caller's permissions, and
  creating a skill, searching and suspending a tenant give clear feedback.

### Changed

- Connector syncs and file uploads run in the background and survive a restart. Both now answer `202` with a `job_id`
  instead of the result; follow it at `GET /tenants/{id}/jobs/{job_id}`. The web app shows progress, the last sync and why
  something failed.
- New README, contributor guide, code of conduct, security policy and documentation. They replace the team-era documents.
- API code is split into one module per area under `src/arc/api/routes/`. No endpoint changed.
- The observability summaries no longer return `webhooks.available` and `webhook_source_available`. They were always true.
- `python -m arc.setup.init` is gone. The app creates its own schema when it starts.
- Outdated frontend packages with known vulnerabilities are updated.
