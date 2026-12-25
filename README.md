<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/arc-title-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/arc-title-light.svg" />
  <img alt="ARC Company Brain" src="docs/assets/arc-title-light.svg" />
</picture>

**An AI-accessible brain for a company: it turns scattered knowledge into cited answers and skills that agents can run,
inside strict tenant, permission and approval boundaries.**

[![CI](https://github.com/crystalknife/arc/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/crystalknife/arc/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![React](https://img.shields.io/badge/react-19-149ECA?logo=react&logoColor=white)](frontend/package.json)
[![PostgreSQL](https://img.shields.io/badge/postgresql-17%20%2B%20pgvector-4169E1?logo=postgresql&logoColor=white)](docker-compose.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](#license)

[Demo](#public-demo) ·
[Quickstart](#quickstart) ·
[The 13 modules](#the-13-modules) ·
[How it works](#how-it-works) ·
[Evaluation](#evaluation) ·
[Documentation](#documentation) ·
[Project status](#project-status) ·
[Contributing](CONTRIBUTING.md)

</div>

---

Companies cannot automate with AI because models do not know how the company works. That knowledge is spread over chat,
documents, tickets and CRMs; much of it is unwritten, contradictory or out of date. A document chatbot can retrieve text.
It cannot tell an agent how a refund is decided, who must approve it and what the exceptions are.

ARC is a multi-tenant platform built around that gap. It has two halves:

- **The Company Brain** connects to a company's systems and turns what it finds into answers with sources and into
  **skills**: procedures with inputs, rules, approvals and checks that an agent can execute.
- **The platform around it** makes that safe to run for many companies at once: tenant isolation, sign-in and roles,
  connectors, webhooks, PII redaction, approvals, audit and usage records.

> [!NOTE]
> ARC is under active development and is not hosted publicly yet. It drafts skills from documents, and a person reviews and
> publishes them; how well free models do that is not measured yet. [The 13 modules](#the-13-modules) says what works now
> and what does not.

## Highlights

| | |
|---|---|
| **Rules that keep their source** | Every rule extracted from a document quotes its exact words. A rule whose quote is not in the document is dropped, and when quoted words change, the skill is marked for review. |
| **Nothing runs unreviewed** | Extraction writes drafts. A person sees each rule next to its source and publishes exactly the version they read. |
| **The agent asks instead of guessing** | A value must stand in the request or in an earlier result; otherwise the agent asks. It continues the same run after an answer or an approval. |
| **Tenant isolation** | The server builds the tenant context from the membership table and every query filters by it. A test matrix attacks one tenant from another across direct access, lists and search. |
| **The model proposes, code authorizes** | Model output is never permission. Every action passes one gate that checks permission, policy, approval and input before anything runs, and writes an audit record. |
| **Approvals that cannot be reused** | An approval is bound to a digest of the exact arguments, needs a second person and works once. |
| **Answers with sources** | Vector and full-text search are fused, and an answer cites the documents it used. When nothing relevant is found, the model is not called. |
| **PII masked before storage** | Names, emails, phone numbers, card numbers, credentials and more are masked before text is stored, embedded or put in a prompt, and in questions before a model sees them. If masking fails, the operation fails. |
| **Reliable webhooks** | HMAC signatures with a replay window, idempotency, retries with exponential backoff, and a dead-letter state. |
| **Fails closed** | Outside development, ARC refuses to start on fake AI providers or the example secrets. |
| **Runs offline** | The whole stack starts on a laptop with local stand-ins for the AI providers: no key and no network. |

## Public demo

[Look around ARC in your browser][demo] without installing anything. It is the real web app answering from a recording of a
running ARC with fictional companies: choose who to be, open pages and documents, change nothing. How it is built and
re-recorded: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md#public-demo).

<!-- When the site is live, replace this one address. -->
[demo]: #public-demo

## Quickstart

Requires Docker, and Node.js 22.19 or newer for the web app.

**Start ARC** (Postgres and the API on <http://localhost:8000>, the web app on <http://localhost:5173>):

```bash
git clone https://github.com/crystalknife/arc.git
cd arc
cp .env.example .env
docker compose up --build -d
cd frontend && npm ci && npm run dev
```

The first build downloads a language model of about 400 MB. Open the web app and pick a demo person: development mode
creates four demo companies and signs you in without a password, so never expose it beyond your own machine.

**Run a procedure.** Acme Technologies starts with five published skills: hardware refund, pricing exception, client
escalation, employee onboarding and engineering incident. Open Skills, or read their rules in
[`demo/knowledge`](demo/knowledge).

**Give a demo company something to know** (seven policies and guides; needs Python 3.10+, no packages):

```bash
python demo/load_knowledge.py --tenant ref-acme-technologies --user ref-acme-technologies-company-admin
```

[`EXPECTED_ANSWERS.md`](demo/knowledge/EXPECTED_ANSWERS.md) lists questions about these documents, each with its correct
answer and the document it must cite.

**Get real answers.** The stand-ins return placeholder text. Set these in `.env`, then run `docker compose up -d` again:

| Setting | Value |
|---|---|
| `LLM_PROVIDER`, `EMBEDDING_PROVIDER` | `workers_ai` for both: Cloudflare's free allowance |
| `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_AI_TOKEN` | your account id and a Workers AI token |
| or `LLM_PROVIDER`, `LLM_MODEL`, `OPENROUTER_API_KEY` | `openrouter`, a model name, your key |
| and `EMBEDDING_PROVIDER`, `OPENAI_API_KEY` | `openai`, your key |
| `CONNECTOR_PROVIDER_MODE`, `CONNECTOR_ENCRYPTION_KEY` | `live`, 32 random bytes in base64 |

[`.env.example`](.env.example) documents every setting.

**Use the API.** Interactive documentation is at <http://localhost:8000/docs>. Sign in as a demo person and ask who you are:

```bash
curl -s -c cookies.txt -X POST http://localhost:8000/internal/dev/auth/login \
    -H "Content-Type: application/json" -d '{"user_id": "ref-acme-technologies-company-admin"}'
curl -s -b cookies.txt http://localhost:8000/auth/me
```

**Run the tests:**

```bash
docker compose --profile test run --rm arc-test            # backend, against its own throwaway Postgres
cd frontend && npm run lint && npm test && npm run build   # web app
npx playwright install chromium && npm run test:e2e        # browser tests; the stack must be running
```

## The 13 modules

ARC is planned as one product of thirteen modules. The status describes the code today, not the plan.

| # | Module | Status | Works today | Still missing |
|---:|---|---|---|---|
| 1 | Multi-tenant platform | Partial | Tenants, memberships, isolation in every query and again in Postgres, usage per tenant | Billing |
| 2 | Enterprise SSO | Partial | Google sign-in, sessions, five roles stored per tenant | SAML, generic OIDC, SCIM |
| 3 | Connector pack | Partial | GitHub, Slack and Linear read sync; posting to Slack | Salesforce, HubSpot, Google Workspace; scheduled sync |
| 4 | Secure RAG | Partial | PDF, Word and text ingestion, hybrid search, citations, tenant filter | Permissions per document, audit log of questions |
| 5 | Customer health dashboard | Early | Usage summary, component health | Adoption, SLA targets, alerts |
| 6 | Webhook engine | Partial | Signatures, idempotency, retries, dead letters | Payload reaches the skill, outbound webhooks |
| 7 | One-click deployment | Early | Container image | Hosting, provisioning, migrations, backups, rollback |
| 8 | PII redaction | Partial | Masking before storage and of questions | Compliance log, export and erasure |
| 9 | Incident response | Early | Structured logs with request ids | Tracing, incidents, post-mortems, customer messages |
| 10 | Metering and billing | Early | API and model usage recorded per tenant | Metered features, Stripe |
| 11 | Onboarding | Planned | | Self-serve setup, checklist, time to first value |
| 12 | **Company Brain** | Partial | Draft skills extracted with exact quotes, review, versions, runs with checks, exceptions and approvals, an agent that asks, conflict and staleness detection | Measured quality with real models, more sources |
| 13 | Public case study | Planned | | Runbook: architecture, integrations, failures, lessons, metrics |

The product, its users and the rules that do not bend are described in [`docs/PRODUCT.md`](docs/PRODUCT.md).

## How it works

```text
connect or upload ─► mask PII ─► chunk + embed ─► store ─► hybrid search ─► approved context ─► cited answer

documents ─► draft skill, every rule with its quote ─► a person reviews and publishes ─► skill

request ─► agent (at most 3 steps) ─► skill ─► tool gate ─► tool ─► audit record
                                                  │
                                                  └─► needs approval ─► a second person decides ─► runs once
```

The backend is one FastAPI application on Postgres with pgvector, and the web app is React. A skill can call three tools
today. `post_channel_message` really posts to Slack; `grant_temporary_access` and `check_service_health` are simulated,
and exist to exercise the approval path. A development start adds a simulated `open_task` for the demo skills.
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) describes the request path, the AI boundaries and the known limits.

## Evaluation

- **Security boundaries:** the suite in [`tests/evaluation`](tests/evaluation) covers prompt injection, data exfiltration,
  cross-tenant retrieval, unauthorized execution, citations and refusal when nothing matches. It runs on every pull
  request with scripted models, so it tests ARC's boundaries and not a model's judgement.
- **PII detection:** the shipped language model found 79 of 80 names (98.8%) in ten names across eight sentence patterns.
  A model 430 MB smaller found 77 and was rejected ([report](docs/evaluation/PII_SPACY_MODEL.md)).
- **Retrieval thresholds:** ARC ships no default relevance floor, because a good value depends on the documents
  ([how to measure yours](docs/evaluation/RELEVANCE_FLOOR.md)).
- **Procedures:** 21 cases check what the five demo skills decide: done, refused with the right reason, approval needed,
  exception applied. The same cases as plain sentences run against a real model with
  `CLOUDFLARE_ACCOUNT_ID=... CLOUDFLARE_AI_TOKEN=... pytest -s tests/evaluation/test_demo_skills.py`.
- **Not measured yet:** the quality of answers and agent decisions with a real language model. No claim is made about it.

## Repository layout

```text
src/arc/
├── api/              HTTP routes, middleware and request schemas
├── security/         Sign-in, sessions, roles and encryption
├── services/         Knowledge, retrieval, agent, skills, tools, approvals, connectors, webhooks
├── repositories/     Tenant-scoped SQL
└── db/migrations/    The database schema, one numbered file per change
frontend/             The web app and its browser tests (React, Vite, Tailwind, Playwright)
tests/                Backend tests; tests/evaluation covers AI behaviour
demo/                 Documents of a fictional company, with questions and expected answers
docs/                 Product, architecture, capabilities, evaluation and decisions
scripts/              Measurement scripts
```

## Documentation

| Topic | Where |
|---|---|
| Product: problem, users, modules, rules | [`docs/PRODUCT.md`](docs/PRODUCT.md) |
| What gets built next | [`docs/ROADMAP.md`](docs/ROADMAP.md) |
| Architecture, AI boundaries and known limits | [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) |
| Asking questions, skills, agent tools, approvals | [`ASK_ARC.md`](docs/capabilities/ASK_ARC.md), [`SKILLS.md`](docs/capabilities/SKILLS.md), [`AGENT_TOOLS.md`](docs/capabilities/AGENT_TOOLS.md), [`APPROVALS.md`](docs/capabilities/APPROVALS.md) |
| Measurements | [`PII_SPACY_MODEL.md`](docs/evaluation/PII_SPACY_MODEL.md), [`RELEVANCE_FLOOR.md`](docs/evaluation/RELEVANCE_FLOOR.md) |
| Decision records | [`docs/decisions/`](docs/decisions/README.md) |
| Security policy | [`SECURITY.md`](SECURITY.md) |
| Changes | [`CHANGELOG.md`](CHANGELOG.md) |
| Full index | [`docs/README.md`](docs/README.md) |

## Project status

ARC began as a four-person project. Since December 2026 it has one maintainer, who has cleaned up the repository and set
its direction around the thirteen modules. The foundation works: tenants isolated by the database itself, roles,
knowledge, cited answers, skills drafted from documents and run by an agent, approvals, webhooks and usage records. What ARC still lacks is what makes it a product:

- a hosted version, with migrations, backups and rollback;
- enterprise sign-in and permissions per document;
- connectors for the systems companies use most, and measured results with real models.

## Contributing

Contributions are welcome. Read [`CONTRIBUTING.md`](CONTRIBUTING.md) for the development setup, the checks a pull request
must pass and the rules that keep tenants safe, and follow the [Code of Conduct](CODE_OF_CONDUCT.md). Report security issues
privately as described in [`SECURITY.md`](SECURITY.md).

## License

ARC is licensed under [Apache-2.0](LICENSE). Third-party packages keep their own licences.

## Acknowledgements

ARC builds on [FastAPI](https://fastapi.tiangolo.com/), [pgvector](https://github.com/pgvector/pgvector),
[Presidio](https://github.com/microsoft/presidio), [spaCy](https://spacy.io/) and [React](https://react.dev/). Thanks to
[everyone who contributed](https://github.com/crystalknife/arc/graphs/contributors) to its first version. Maintained by
Balasubrahmanya A G ([@crystalknife](https://github.com/crystalknife)).
