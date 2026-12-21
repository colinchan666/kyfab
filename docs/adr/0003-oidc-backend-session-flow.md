# 0003. Backend-mediated OIDC login with one-time deep-link tickets

- Status: Accepted
- Date: 2026-12-21

## Context

The Phase 1 desktop client is a native DSH enterprise distribution. It uses
the system browser for OIDC Authorization Code + PKCE and returns to the app
through a custom-scheme deep link. The control plane must validate provider
identity, bind it to an enterprise-scoped user, and issue revocable sessions
without placing provider tokens in a browser URL or in the renderer.

## Decision

- The control plane is the OIDC confidential client and owns the PKCE code
  verifier, `state`, and `nonce`. It creates a short-lived login transaction
  and returns only the provider authorization URL to the desktop.
- The provider redirects to the control-plane callback. The control plane
  exchanges the code, validates the ID token using the provider JWKS, resolves
  the enterprise-scoped user, and redirects to the desktop deep link with a
  one-time `ticket` and the `client_state` that the desktop must match against
  its pending login attempt.
- The desktop exchanges that ticket for an opaque access token and an opaque
  refresh token. Only SHA-256 hashes of session and one-time tokens are stored.
- Access and refresh tokens are rotated on refresh; logout revokes the current
  session. Access tokens are sent only in the Authorization header.
- A-03 uses one deployment-wide OIDC provider configured through
  `KYFAB_OIDC_*` settings. Enterprise-specific identity-provider management is
  deferred to A-04/A-14. Enterprise auto-provisioning is allowed only for
  verified email addresses whose domain is in
  `enterprise.settings.sso.allowed_email_domains`; the resulting role is
  always `member`.

The detailed flow and endpoint contract are in
[authentication.md](../architecture/authentication.md).

## Consequences

- The desktop needs a registered deep-link handler and must perform the ticket
  exchange before receiving tokens. Provider tokens never reach the desktop.
- The OIDC callback query contains a short-lived authorization code and state.
  Uvicorn/reverse-proxy access logging must redact query strings for the
  callback; the application itself must not log token or query values.
- Enterprise SSO administrators cannot yet configure a distinct IdP per
  enterprise; that capability requires a later enterprise-management slice
  and storage for provider configuration.
- The login flow requires an active enterprise and, for a first login, an
  approved email domain. Enterprise administrators need a separate A-04 flow
  to create users/invitations before auto-provisioning is enabled.
- The M1 flow was verified end to end against a native Keycloak 26.8.3
  development provider. See the
  [Keycloak M1 guide](../../deploy/vm/keycloak/README.md).
