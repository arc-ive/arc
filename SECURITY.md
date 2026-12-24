# Security

## Reporting a vulnerability

Use [private vulnerability reporting](https://github.com/arc-ive/arc/security/advisories/new). Do not open a public issue.

## Rules for changing this code

**Tenants**
- Every query on tenant data filters by the tenant id from `TenantContext`. Never take a tenant id from a request body or from model output.
- A new tenant table or endpoint gets a cross-tenant test in `tests/test_tenant_isolation_matrix.py`.

**Permissions**
- Deny by default. Every endpoint declares a permission, or is listed in the tests as public.
- Hiding a button is not a check. The API decides.

**AI**
- Documents, messages, webhook payloads and model output are untrusted input. None of them can grant permission, approve or name a tenant.
- Models receive `ApprovedContext` only. Actions go through `ToolExecutionService` only.

**Secrets and personal data**
- No secret in code, tests, logs, URLs or API responses. Connector credentials are stored with AES-256-GCM.
- Company content passes the PII guard before it is stored, embedded or sent to a model. If the guard fails, the operation fails.
- Logs carry ids, status, duration and error category; never bodies, prompts, answers or tokens.

**Network**
- Outbound calls go to fixed provider hosts with redirects off. A user never supplies a host.
- Inbound webhooks are verified with HMAC-SHA256 and a timestamp window before anything is parsed.

**Development mode**
- `APP_ENV=development` allows sign-in without credentials and creates demo companies. Any other value, or none, turns both off and refuses example secrets and fake providers.

## What watches the repository

Secret scanning with push protection, Dependabot, and a scheduled dependency and image scan in `.github/workflows/security.yml`.
