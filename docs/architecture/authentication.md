# Desktop OIDC login and control-plane sessions

Status: A-03 v0.1 implementation (2026-12-21). This page describes the
authentication path used by the desktop client and the control-plane API.
Cross-role contract changes still follow the normal review process.
The machine-readable A slice is
[`packages/protocol/contracts/openapi/a-control-plane.yaml`](../../packages/protocol/contracts/openapi/a-control-plane.yaml).

## Scope and boundaries

- The desktop client authenticates in the system browser with
  **OIDC Authorization Code + PKCE (S256)**.
- The control plane is a confidential OIDC client. The browser only receives
  the provider authorization code and, after the backend callback, a one-time
  desktop login ticket. Provider tokens are never sent to the desktop.
- Users are enterprise-scoped. An OIDC `(issuer, subject)` is bound to a
  `iam.users` row inside exactly one enterprise per session; the same natural
  person may have an independent user in another enterprise.
- A-03 configures one deployment-wide OIDC provider through `KYFAB_OIDC_*`
  settings. Enterprise-specific IdP setup and SSO administration remain later
  enterprise-management work (A-04/A-14).
- No passwords are accepted or stored. The desktop stores its opaque control
  plane tokens in the OS Keychain/credential manager.

## Login flow

1. The desktop calls `POST /api/v1/auth/oidc/start` with `enterprise_slug` and
   a fresh opaque `client_state` (at least 16 characters).
2. The control plane creates a short-lived, single-use login transaction with
   a random `state`, `nonce`, and PKCE code verifier. Only the verifier's
   S256 challenge is sent to the provider; the verifier stays in the control
   plane.
3. The desktop opens `authorization_url` in the system browser. The provider
   authenticates the user and redirects the browser to
   `KYFAB_OIDC_REDIRECT_URI` (`/api/v1/auth/oidc/callback`).
4. The callback consumes the state, exchanges the code and verifier at the
   provider token endpoint, and validates the ID token signature and claims
   against the provider JWKS.
5. The identity is resolved to an active user in the selected enterprise.
   A new user may be auto-provisioned as `member` only when the provider marks
   the email as verified and the email domain is allowed by enterprise SSO
   settings. Otherwise the callback fails with `account_not_provisioned`.
6. The callback redirects the browser to the configured desktop deep link
   `KYFAB_OIDC_DESKTOP_REDIRECT_URI`, for example
   `kyfab://auth/callback?ticket=...&client_state=...`. The `ticket` is a
   one-time, 60-second credential, not an access token.
7. The desktop checks that `client_state` matches its pending login attempt,
   then calls `POST /api/v1/auth/session/exchange` with the ticket. The control
   plane returns an opaque access token and refresh token.
8. The desktop uses `Authorization: Bearer <access_token>` for API calls and
   `GET /api/v1/me` for the current user and enterprise summary.

The start, callback and token endpoints return `Cache-Control: no-store`.
The server keeps only SHA-256 hashes of access tokens, refresh tokens, login
tickets and login state.

## Endpoints

All paths below include the `/api/v1` prefix.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/auth/oidc/start` | Create a login transaction; return provider `authorization_url` and `expires_at` |
| `GET` | `/auth/oidc/callback` | Provider callback; consume state and redirect to the desktop deep link |
| `POST` | `/auth/session/exchange` | Exchange the one-time ticket for a token pair |
| `POST` | `/auth/session/refresh` | Rotate access and refresh tokens |
| `POST` | `/auth/logout` | Revoke the session authenticated by the Bearer token |
| `GET` | `/me` | Current user and enterprise summary for the session |

### Start

```http
POST /api/v1/auth/oidc/start
Content-Type: application/json

{"enterprise_slug": "acme", "client_state": "desktop-random-state-value"}
```

```json
{
  "authorization_url": "https://idp.example/authorize?...",
  "expires_at": "2026-12-21T08:10:00+00:00"
}
```

### Ticket exchange and refresh

```http
POST /api/v1/auth/session/exchange
Content-Type: application/json

{"ticket": "kft_..."}
```

```json
{
  "access_token": "kfa_...",
  "refresh_token": "kfr_...",
  "token_type": "Bearer",
  "expires_in": 900,
  "refresh_expires_in": 2592000
}
```

`POST /auth/session/refresh` takes `{"refresh_token": "kfr_..."}` and returns
the same token response shape. Refresh rotates both tokens; the previous
access and refresh values are invalid after the successful response.

`POST /auth/logout` has no body and requires the current Bearer access token.
It returns `204` and revokes only that session.

### Current user

```http
GET /api/v1/me
Authorization: Bearer kfa_...
```

```json
{
  "user": {
    "id": "...",
    "enterprise_id": "...",
    "email": "ada@acme.example",
    "display_name": "Ada Lovelace",
    "enterprise_role": "member"
  },
  "enterprise": {"id": "...", "name": "Acme", "slug": "acme"}
}
```

A-03 returns the user and enterprise sections. Team and visible-project
summaries are added by A-04.

## Provisioning rules

The selected enterprise is fixed by the login transaction and cannot be
changed by the callback or token exchange. An identity is first matched by
`(enterprise_id, oidc_issuer, oidc_subject)`.

For a first login without a bound user, the control plane requires:

1. `email` present and `email_verified` is boolean `true`;
2. enterprise `settings.sso.auto_provision` is not `false` (default `true`);
3. the email domain is present in
   `enterprise.settings.sso.allowed_email_domains`.

The provisioned role is always `member`. An existing bound user keeps the role
and enterprise assigned by enterprise administration. The same OIDC subject
entering another enterprise must satisfy that enterprise's provisioning
rules; otherwise the callback is rejected.

## Settings

| Setting | Default | Purpose |
|---|---|---|
| `KYFAB_OIDC_ISSUER` | empty | Exact provider `iss`; empty keeps login disabled |
| `KYFAB_OIDC_CLIENT_ID` | empty | OIDC client identifier |
| `KYFAB_OIDC_CLIENT_SECRET` | empty | Confidential-client secret; environment only |
| `KYFAB_OIDC_SCOPES` | `openid email profile` | Requested scopes |
| `KYFAB_OIDC_REDIRECT_URI` | local control-plane callback | Provider callback URL |
| `KYFAB_OIDC_DESKTOP_REDIRECT_URI` | `kyfab://auth/callback` | Desktop custom-scheme deep link |
| `KYFAB_OIDC_DISCOVERY_URL` | issuer + `/.well-known/openid-configuration` | Discovery override |
| `KYFAB_OIDC_METADATA_CACHE_TTL_SECONDS` | `300` | Discovery cache TTL; `0` disables caching |
| `KYFAB_OIDC_JWKS_CACHE_TTL_SECONDS` | `300` | JWKS cache TTL; `0` disables caching |
| `KYFAB_AUTH_LOGIN_START_RATE_LIMIT` | `30` | Login-start attempts per client IP + enterprise slug per window |
| `KYFAB_AUTH_LOGIN_START_RATE_WINDOW_SECONDS` | `60` | Rate-limit fixed-window length |
| `KYFAB_AUTH_LOGIN_TRANSACTION_TTL_SECONDS` | `600` | Login transaction lifetime |
| `KYFAB_AUTH_LOGIN_TICKET_TTL_SECONDS` | `60` | Deep-link ticket lifetime |
| `KYFAB_AUTH_ACCESS_TOKEN_TTL_SECONDS` | `900` | Access-token lifetime |
| `KYFAB_AUTH_REFRESH_TOKEN_TTL_SECONDS` | `2592000` | Refresh-token lifetime |

`KYFAB_OIDC_ISSUER`, `KYFAB_OIDC_CLIENT_ID`, `KYFAB_OIDC_CLIENT_SECRET`, the
provider callback URI, and the desktop redirect URI must all be configured for
login to be enabled. The control plane is treated as a confidential client;
the secret is required.

Login start is rate-limited in Redis per client IP and enterprise slug
(default 30 attempts per 60 seconds). Exceeding it returns `429 rate_limited`;
a Redis failure fails closed with `503 dependency_unavailable`. Expired login
transactions and tickets, revoked sessions, and fully expired sessions are
purged opportunistically when a new login starts. Discovery and JWKS responses
are TTL-cached; an unknown key id forces one JWKS refresh. The configured
issuer must exactly match the provider's discovery issuer, including a trailing
slash if the provider advertises one.

The OIDC discovery document must advertise `code` authorization and PKCE
`S256`; ID tokens must be asymmetrically signed and carry matching `iss`,
`aud`, `nonce`, `iat`, `exp` and `sub` claims. The server rejects `none` and
HMAC ID-token algorithms.

## Error codes used by these endpoints

| HTTP | Code | Meaning |
|---|---|---|
| 400 | `invalid_oidc_callback` | Callback missing `code` or `state` |
| 400 | `oidc_authorization_denied` | Provider returned an authorization error |
| 400 | `invalid_login_state` | State is unknown, expired, or already used |
| 400 | `invalid_login_ticket` | Deep-link ticket is unknown, expired, or already used |
| 401 | `oidc_token_invalid` | Provider ID-token validation failed |
| 401 | `unauthenticated` | Missing/invalid bearer token or refresh token |
| 403 | `account_not_provisioned` | No bound account and auto-provisioning is not allowed |
| 403 | `account_disabled` | Bound user is not active |
| 403 | `account_unavailable` | Session's user or enterprise is not active |
| 403 | `enterprise_disabled` | Enterprise is not active |
| 404 | `enterprise_not_found` | Unknown enterprise slug |
| 429 | `rate_limited` | Login-start rate limit exceeded |
| 500 | `oidc_configuration_invalid` | Desktop redirect URI has no valid scheme |
| 503 | `dependency_unavailable` | Login rate limiter is unavailable |
| 503 | `oidc_not_configured` | OIDC settings are not configured |
| 503 | `oidc_unavailable` | Discovery, JWKS, or token endpoint failed |

## Security notes

- Every authorization request uses PKCE S256, `state`, and `nonce`.
- The desktop must generate a fresh high-entropy `client_state` for every login
  attempt and reject a deep link whose `client_state` does not match a pending
  login. This prevents an unsolicited deep link from signing the user into an
  attacker-initiated session (login CSRF). The backend only echoes this value;
  it cannot verify the desktop's pending state.
- Only asymmetric ID-token signatures are accepted; the issuer, audience,
  nonce, `azp`, expiry and issued-at claims are validated. The server never
  returns the provider access token or ID token to the desktop.
- Authorization codes, state, login tickets, access tokens, refresh tokens,
  and client secrets must not appear in logs. The application installs a
  Uvicorn access-log filter that replaces the OIDC callback query with
  `?<redacted>`. Reverse-proxy/load-balancer access logs are outside that
  filter and must also suppress or redact the callback query; A-10 owns that
  deployment logging configuration.
- The provider callback path is GET as required by OIDC; it carries a
  short-lived authorization code and state in the query string. PKCE and
  one-time state limit replay if the query is observed.
- Sessions are opaque and revocable. Logout revokes the current session;
  refresh rotates both tokens. A future A-08/A-03 hardening task may add
  refresh-token reuse detection and audit events.

## Accepted decisions (2026-12-21)

- Refresh lifetime is sliding: every rotation resets `refresh_expires_at` to
  the configured refresh TTL. There is no absolute session lifetime for now.
- Refresh-token reuse detection remains in the A-08/A-03 hardening backlog at
  its existing priority; it is not pulled forward as an immediate gate.
- A duplicate-account / account-linking policy is required for a verified
  email that maps to a different OIDC subject. A-03's identity key remains
  `(enterprise_id, oidc_issuer, oidc_subject)` and does not auto-link by email.
- OAuth `state` is single-use. The callback commits `consumed_at` before the
  provider token exchange, so a failed exchange or callback requires a fresh
  login attempt; this tradeoff is accepted for now.

## Verification

`tests/test_oidc.py` covers PKCE/state/nonce parameters, discovery checks, and
real RSA/JWKS ID-token validation. `tests/integration/test_auth_flow.py` covers
the full flow against real PostgreSQL, including first-login provisioning,
single-use state/ticket rejection, refresh rotation, logout, and
cross-enterprise rejection of an unprovisioned identity. These integration
tests are opt-in locally with `KYFAB_RUN_INTEGRATION=1` (or
`make control-integration`); CI runs them in an `integration` job with
PostgreSQL, Redis, and MinIO services.

### M1 real-provider verification

On 2026-12-21, the flow was also verified end to end against a real
**Keycloak 26.8.3** provider running natively on the Ubuntu development VM
(OpenJDK 21.0.13.1, PostgreSQL, systemd). The verified path was: Keycloak login
form → Authorization Code callback → PKCE exchange → ID-token validation → JIT
enterprise user provisioning → one-time deep-link ticket → session exchange →
`/me` → refresh rotation → logout.

See the [Keycloak M1 guide](../../deploy/vm/keycloak/README.md) for the provider
configuration, seeded enterprise, ignored `.env.m1` setup, and the
`deploy/vm/keycloak/m1_smoke.py` smoke test. This is a development-only
provider, separate from production customer IdPs.

### Provider compatibility checklist

Keycloak 26.8.3 is the currently verified provider. A provider should be tested
against this checklist before onboarding:

- OIDC discovery at `<issuer>/.well-known/openid-configuration` (or an explicit
  `KYFAB_OIDC_DISCOVERY_URL`);
- Authorization Code flow with PKCE S256 advertised;
- asymmetric ID-token signing (RS/PS/ES/EdDSA) and a reachable JWKS URI;
- token endpoint client authentication compatible with the configured client
  secret (current Authlib default: `client_secret_basic`);
- `email` and `email_verified` claims in the ID token for first-login automatic
  provisioning (otherwise the user must already be bound to the enterprise);
- the exact registered callback URI
  (`KYFAB_OIDC_REDIRECT_URI`).

The current implementation does not call a UserInfo endpoint, so a provider
that exposes email only through UserInfo needs an adapter or an explicitly
provisioned user. Per-enterprise IdP configuration, SCIM, SAML, and LDAP remain
outside A-03.
