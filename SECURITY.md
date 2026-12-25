# Security policy

## Supported versions

ARC has no release yet. Security fixes are made on `main`.

## Reporting a vulnerability

Please **do not** open a public issue for a security problem. Report it privately through GitHub:
**Security → Report a vulnerability** on this repository (<https://github.com/crystalknife/arc/security/advisories/new>).

Include what you found, how to reproduce it, and its impact. You can expect an acknowledgement within a few days and an
assessment, with a fix plan where needed, after that. Please give us reasonable time to fix the issue before disclosing it
publicly; we will credit you in the advisory unless you prefer otherwise.

## Scope

In scope:

- The API under `src/arc/`: tenant isolation, sign-in and sessions, permissions, approvals, the agent and its tools,
  connectors, webhooks and PII masking.
- The web app under `frontend/`.
- The CI workflows and the Docker image.

Out of scope: development mode (`APP_ENV=development`), which signs people in without a password by design and must never be
exposed, and findings that need an attacker who already controls the server or the repository.

## Design notes

- The server derives the tenant from the membership table, never from what a caller or a model says.
- Every query filters by tenant, and Postgres row-level security refuses other tenants' rows if a query forgets.
- Permissions deny by default. Model output is never permission.
- A risky action needs a second person's approval, bound to the exact arguments and usable once.
- Connector credentials are encrypted with AES-256-GCM and never returned by the API.
- Inbound webhooks are verified with HMAC-SHA256 and a timestamp window before anything is parsed.
- Company content is masked for personal data before it is stored or embedded, and questions and agent goals before a model
  sees them.
- Outside development, ARC refuses to start on fake providers or the example JWT secret.

**Known limits:** masking finds names with a language model and can miss some. Row-level security catches a forgotten tenant
filter, not SQL injection.

Secret scanning with push protection, Dependabot, and a scheduled dependency and image scan watch the repository. The rules
for changing security-relevant code are in [`CONTRIBUTING.md`](CONTRIBUTING.md#rules-that-keep-tenants-safe).
