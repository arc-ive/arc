# Working on ARC

For the developer and for AI assistants. ARC has one owner and maintainer. What the product must become is in [docs/PRODUCT.md](docs/PRODUCT.md); how it works is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). If a document and the code disagree, the code is what runs: fix the document in the same change.

## Before changing code

- Read the code you touch and find its callers. Reuse what exists before adding anything.
- Fix a bug at its shared cause, with a test that fails without the fix.
- Read [SECURITY.md](SECURITY.md) before touching sign-in, tenants, permissions, approvals, connectors, webhooks or prompts.

## Conventions

- Python 3.14, Ruff (pinned in `pyproject.toml`). SQL lives in `repositories/`, decisions in `services/`, HTTP in `api/`.
- Never call a blocking library from async code: use `call_llm` for models and `run_in_threadpool` for the rest.
- `schema.sql` runs at every start: write idempotent statements that accept existing rows in every state.
- Frontend: plain React, shared components in `components/ui`, server state in TanStack Query with keys from `api/queryKeys.js`, colours only through the tokens in `index.css`.
- Comments explain a reason the code cannot show. No ticket numbers.
- New settings go in `.env.example` with a safe default, and a bad value stops the app.

## Shipping

1. Branch from `main`, open a pull request, let the `ci` check pass, merge. No second reviewer is required.
2. Run what you touched locally first (see [README](README.md#test-it)).
3. Record a decision in [docs/decisions](docs/decisions/README.md) only when it is hard to reverse.

## Ask the owner first

Deleting or migrating customer data, weakening a security rule, adding a paid service, publishing or deploying, and rewriting git history.
