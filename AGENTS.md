# Instructions for AI assistants

Follow [`CONTRIBUTING.md`](CONTRIBUTING.md): its conventions, checks and tenant-safety rules apply to you too.
[`docs/PRODUCT.md`](docs/PRODUCT.md) says what ARC must become and [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) how it
works. If a document and the code disagree, the code is what runs: fix the document in the same change.

- Read the code you touch and find its callers. Reuse what exists before adding anything.
- Run what you touched before calling it done, and report failures as they are.

**Ask the maintainer first** before deleting or migrating customer data, weakening a security rule, adding a paid service,
publishing or deploying, or rewriting git history.
