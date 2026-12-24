# Changelog

## Unreleased

ARC moves from a team project to a single maintainer.

### Security

- ARC refuses to start outside development with fake AI providers, simulated connectors or the example JWT secret. Demo
  companies are created only in development.

### Fixed

- Model, embedding, PII and sign-in key calls no longer block other requests while they run.
- A dead-lettered webhook event no longer stops the application from starting.
- Approvals: the status filter and count cover every request, an expired request no longer blocks a new one, two people can
  ask for the same action, and a run paused on an approval resumes where the server recorded it.
- Employees can use the agent's low-risk tools. Gated tools still need the full permission.
- The language model is loaded once per process instead of once per service.
- Web app: dialogs keep focus while typing, lists load past the first page, buttons follow the caller's permissions, and
  creating a skill, searching and suspending a tenant give clear feedback.

### Changed

- New README, contributor guide, code of conduct, security policy and documentation. They replace the team-era documents.
- Outdated frontend packages with known vulnerabilities are updated.
