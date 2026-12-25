# Contributing to ARC

Thank you for your interest in improving ARC. This guide covers the development setup, the checks a pull request must
pass, and the rules that keep tenants safe. Please also read the [Code of Conduct](CODE_OF_CONDUCT.md).

## Ways to contribute

- **Report a bug:** open an issue with the bug template.
- **Propose a feature:** open an issue with the feature template first, so the design can be agreed before code is
  written. [`docs/PRODUCT.md`](docs/PRODUCT.md) says what ARC is meant to become.
- **Improve the documentation:** corrections and clarifications are always welcome.
- **Security issues** go through private reporting, never public issues: see [`SECURITY.md`](SECURITY.md).

## Development setup

Start the stack as described in the [Quickstart](README.md#quickstart). [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
explains how the parts fit together.

## Checks

Run these before opening a pull request. CI runs them all, plus Playwright browser tests against the production image.

```bash
pip install "$(grep -o 'ruff==[0-9.]*' pyproject.toml)"
ruff check . && ruff format --check .
docker compose --profile test run --rm arc-test
(cd frontend && npm run lint && npm test && npm run build)
```

The backend tests drop and recreate their schema, so they only accept a database whose name ends in `_test`.

## Rules that keep tenants safe

Pull requests that break these rules are not merged.

1. **Every query on tenant data filters by the tenant id from `TenantContext`.** Never take a tenant id from a request body
   or from model output. A new tenant table or endpoint gets a cross-tenant test in
   `tests/test_tenant_isolation_matrix.py`. Its migration calls `SELECT arc_enable_tenant_rls('table_name');`.
   Work outside a tenant request names its scope with `tenant_scope` or `platform_scope` from `arc.db.scope`, or it sees no rows.
2. **Deny by default.** Every endpoint declares a permission, or the tests list it as public. Hiding a button is not a
   check.
3. **Actions run only through `ToolExecutionService`, and models see only `ApprovedContext`.** Documents, messages, webhook
   payloads and model output are untrusted: none of them can grant permission, approve an action or name a tenant.
4. **Company content passes the PII guard** before it is stored, embedded or sent to a model as context. If the guard
   fails, the operation fails.
5. **No secrets or content in code, tests, logs, URLs or API responses.** Logs carry ids, status, duration and error
   category.
6. **Outbound calls go to fixed provider hosts, with redirects off.** A user never supplies a host.

## Code conventions

- Python 3.14 and Ruff. SQL lives in `repositories/`, decisions in `services/`, HTTP in `api/`.
- Never call a blocking library from async code: use `call_llm` for models and `run_in_threadpool` for the rest.
- A schema change is a new file in `src/arc/db/migrations/`, numbered after the last one. It runs once, never changes after it
  is merged, and must keep the previous release working, because a rollback does not roll back the database.
- The web app uses plain React, the shared components in `components/ui`, TanStack Query with keys from
  `api/queryKeys.js`, and colours only through the tokens in `index.css`.
- Comments explain a reason that the code cannot show.
- A new setting goes in `.env.example` with a safe default, and a bad value stops the app.

## Pull requests

- Branch from `main` and keep each pull request focused on one change.
- Write commit messages that say what changed and why.
- Fix a bug at its cause, with a test that fails without the fix.
- Update the documentation a change affects, and `CHANGELOG.md` for user-visible changes.
- `main` is protected: a pull request merges once the `ci` check passes.
- Record a decision in [`docs/decisions/`](docs/decisions/README.md) only when it is hard to reverse.

## License of contributions

By contributing, you agree that your contributions are licensed under [Apache-2.0](LICENSE).
