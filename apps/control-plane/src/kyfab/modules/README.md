# Control-plane domain modules

This directory follows the module ownership in the Phase 1 architecture:

| Package | Owner | Scope |
|---|---|---|
| `iam` | A | Enterprise-scoped users, OIDC login transactions, sessions and roles |
| `platform` | A | Audit, outbox, idempotency, notifications, settings |
| `agent` | B | User-owned agents, versions, runtimes, project bindings, project agent directory |
| `runtime` | B | Runs, leases, run events, tool approvals |
| `messaging` | B | Project-scoped A2A messages and delivery |
| `work` | C | Projects, project members, tasks, acceptances, authorizations, reviews, artifacts |
| `knowledge` | C | Knowledge spaces, collections, documents, revisions, search, project mounts |

Rules:

- Each module owns its tables and public interfaces; no cross-module table access.
- Cross-module effects use explicit service calls or outbox events.
- Contract DTOs and generated clients belong in `packages/protocol/`; domain
  implementation lives in the owning module.
- Readiness/health probes belong in `core/health.py`; this directory is for
  domain behavior.

The IAM package contains the A-03 authentication path. Other domain packages
remain placeholders until their owners add their implementations.
