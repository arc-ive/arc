# ARC

ARC gives a company an AI-accessible brain. It connects to the systems a company already uses, turns what it finds into cited answers and executable skills, and lets agents act on them inside strict tenant, permission and approval boundaries.

- [What ARC is and where it stands](docs/PRODUCT.md): the 13 modules and their status
- [How it works](docs/ARCHITECTURE.md): request path, isolation, AI boundaries, data
- [Security rules](SECURITY.md) and [working conventions](AGENTS.md)
- [Decisions](docs/decisions/README.md): why it is built this way

## Run it

Needs Docker and Node 22.19 or newer.

```bash
cp .env.example .env
docker compose up --build -d          # Postgres + API on http://localhost:8000
cd frontend && npm ci && npm run dev  # UI on http://localhost:5173
```

Open the UI and pick a demo person. `APP_ENV=development` creates four demo companies and allows sign-in without credentials, so never expose it beyond your machine.

Out of the box every AI provider is a local fake: the app works, but answers are placeholders. For real answers set these in `.env`:

| Setting | Value |
|---|---|
| `LLM_PROVIDER`, `LLM_MODEL`, `OPENROUTER_API_KEY` | `openrouter`, a model name, your key |
| `EMBEDDING_PROVIDER`, `OPENAI_API_KEY` | `openai`, your key |
| `CONNECTOR_PROVIDER_MODE`, `CONNECTOR_ENCRYPTION_KEY` | `live`, 32 random bytes in base64 |

Outside `APP_ENV=development` the app refuses to start on fake providers or the example JWT secret.

## Test it

```bash
docker compose --profile test run --rm arc-test                    # backend, real Postgres
cd frontend && npm run lint && npm test && npm run build           # frontend
cd frontend && npx playwright install chromium && npm run test:e2e # browser, needs the stack running
```

Backend tests drop and recreate their schema, so they only accept a database whose name ends in `_test`.

## Layout

```text
src/arc/api            HTTP routes, middleware, request schemas
src/arc/security       sign-in, sessions, roles, encryption
src/arc/services       business logic: knowledge, retrieval, agent, skills, tools, connectors, webhooks
src/arc/repositories   tenant-scoped SQL
src/arc/db/schema.sql  the whole database schema
frontend/              React app and browser tests
tests/                 backend tests; tests/evaluation measures AI behaviour
demo/                  sample company documents with known answers
```
