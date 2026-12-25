# Roadmap

What gets built next, in order. [PRODUCT.md](PRODUCT.md) says what works today; the [changelog](../CHANGELOG.md) says what changed.

| # | Milestone | Modules | Done when | Status |
|---|---|---|---|---|
| 0 | Clean codebase | – | One maintainer, one CI gate, no dead code | Done |
| 1 | Foundation | 1, 2, 8 | Postgres itself blocks cross-tenant reads, roles live in the database, slow work runs in a queue, free AI models work | Done |
| 2 | Public site and self-hosting | 7 | A public URL shows the real web app with recorded sample data; one command sets up ARC on any machine with Docker; a bad release rolls back and a backup has been restored once | In progress |
| 3 | Company Brain | 12 | A refund policy becomes a reviewed skill that an agent runs correctly, exceptions and approval included | Built; quality with real models not measured yet |
| 4 | Connectors and webhooks | 3, 6 | Salesforce, HubSpot, Slack and Google Workspace sync on a schedule and recover from errors | Planned |
| 5 | Enterprise trust | 2, 4, 8 | Sign-in through a real identity provider, users provisioned by SCIM, document permissions enforced in search | Planned |
| 6 | Commercial operations | 5, 9, 10, 11 | A new company signs up, is guided to a first answer, is metered, and is billed in Stripe test mode | Planned |
| 7 | Launch | 13 | The case study is published with measured numbers | Planned |

## Design decisions

- **Hosting.** The public site is static, on Cloudflare Pages: the real web app with recorded responses from sample companies, read-only and labelled as such. There is no hosted server. The working product is self-hosted with Docker, and can use Workers AI's free allowance for models.
- **Isolation.** Row-level security backs up the tenant filter that every query already has. With no tenant set, a query returns nothing.
- **Skills.** A skill is typed data: inputs, checks, decisions, tool calls, approvals and exceptions. Conditions are comparisons, never evaluated code. Every rule quotes its source.
- **Extraction proposes, a person publishes.** Nothing extracted from a document runs before somebody has reviewed it.

## Not planned

Kubernetes, separate services, several regions, a mobile app, and adapters for specific ERPs. Databases, ERPs and older systems come in through CSV upload and webhooks.
