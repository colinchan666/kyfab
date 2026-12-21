# Protocol contract changelog

## 0.1.0-w2-draft — 2026-12-21

- Add the A-owned first contract slice: shared error envelope, OIDC/session and
  `/me` endpoints, enterprise/team/member APIs, audit-event reads, and the
  common domain-event/outbox schemas.
- Extend A-04 with the enterprise user directory, enterprise-user role/status
  update, and team name/status update endpoints.
- Add the A-05 permission-query endpoint with its query and decision schemas,
  fixtures, mock behavior, and the initial role/action semantics.
- Add deterministic JSON Schema bundles, TypeScript generation, fixtures, a
  stateful mock server, and CI freshness checks.
- Clarify that the deep link carries a one-time ticket plus the echoed,
  desktop-verified `client_state`, and add the `403` enterprise-disabled
  response to `/api/v1/auth/oidc/start`.
- Add the `429 rate_limited` response to `/api/v1/auth/oidc/start`.
- A-06, A-07, A-09, B-19 and C-16 slices are not yet merged; the complete W2
  contract cut is still pending.
