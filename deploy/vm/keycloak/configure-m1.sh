#!/usr/bin/env bash
# Create the Kyfab M1 Keycloak realm, confidential desktop client and test user.
# Run as root on the VM after install-keycloak.sh.
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

ENV_FILE="/etc/kyfab/keycloak.env"
APP_ENV_FILE="/etc/kyfab/keycloak-app.env"
KCADM="/opt/keycloak/bin/kcadm.sh"
REALM="kyfab"
CLIENT_ID="kyfab-desktop"

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

random_hex() {
  python3 -c 'import secrets, sys; print(secrets.token_hex(int(sys.argv[1])))' "$1"
}

validate_secret() {
  local name="$1"
  local value="$2"
  if [[ ! "$value" =~ ^[A-Za-z0-9._~-]+$ ]]; then
    echo "$name must be non-empty and contain only URL-safe ASCII [A-Za-z0-9._~-]." >&2
    exit 1
  fi
}

KC_SERVER="${KC_HOSTNAME%/}"
USERNAME="${KYFAB_KEYCLOAK_TEST_USER_USERNAME:-ada}"
EMAIL="${KYFAB_KEYCLOAK_TEST_USER_EMAIL:-ada@example.com}"
USER_PASSWORD="${KYFAB_KEYCLOAK_TEST_USER_PASSWORD:?missing test user password}"
CONTROL_PLANE_BASE_URL="${CONTROL_PLANE_BASE_URL:-http://localhost:8000}"
CONTROL_PLANE_BASE_URL="${CONTROL_PLANE_BASE_URL%/}"

if [[ -f "$APP_ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$APP_ENV_FILE"
  set +a
fi
CLIENT_SECRET="${KYFAB_OIDC_CLIENT_SECRET:-$(random_hex 32)}"
validate_secret USER_PASSWORD "$USER_PASSWORD"
validate_secret CLIENT_SECRET "$CLIENT_SECRET"

"$KCADM" config credentials \
  --server "$KC_SERVER" \
  --realm master \
  --user "${KC_BOOTSTRAP_ADMIN_USERNAME:-admin}" \
  --password "$KC_BOOTSTRAP_ADMIN_PASSWORD" >/dev/null

if ! "$KCADM" get "realms/${REALM}" >/dev/null 2>&1; then
  "$KCADM" create realms \
    -s "realm=${REALM}" \
    -s enabled=true \
    -s sslRequired=NONE \
    -s verifyEmail=false \
    -s registrationAllowed=false \
    -s loginWithEmailAllowed=true >/dev/null
else
  "$KCADM" update "realms/${REALM}" \
    -s sslRequired=NONE \
    -s verifyEmail=false \
    -s registrationAllowed=false \
    -s loginWithEmailAllowed=true >/dev/null
fi

redirect_uris="[\"${CONTROL_PLANE_BASE_URL}/api/v1/auth/oidc/callback\",\"http://127.0.0.1:8000/api/v1/auth/oidc/callback\"]"
client_id="$("$KCADM" get clients -r "$REALM" -q "clientId=${CLIENT_ID}" --fields id --format csv --noquotes | head -1 | tr -d '\r')"
if [[ -z "$client_id" ]]; then
  "$KCADM" create clients -r "$REALM" \
    -s "clientId=${CLIENT_ID}" \
    -s "name=Kyfab desktop" \
    -s enabled=true \
    -s protocol=openid-connect \
    -s publicClient=false \
    -s clientAuthenticatorType=client-secret \
    -s "secret=${CLIENT_SECRET}" \
    -s standardFlowEnabled=true \
    -s implicitFlowEnabled=false \
    -s directAccessGrantsEnabled=false \
    -s serviceAccountsEnabled=false \
    -s "redirectUris=${redirect_uris}" \
    -s webOrigins='[]' \
    -s 'attributes={"pkce.code.challenge.method":"S256"}' >/dev/null
else
  "$KCADM" update "clients/${client_id}" -r "$REALM" \
    -s "secret=${CLIENT_SECRET}" \
    -s standardFlowEnabled=true \
    -s implicitFlowEnabled=false \
    -s directAccessGrantsEnabled=false \
    -s serviceAccountsEnabled=false \
    -s "redirectUris=${redirect_uris}" \
    -s webOrigins='[]' \
    -s 'attributes={"pkce.code.challenge.method":"S256"}' >/dev/null
fi

user_id="$("$KCADM" get users -r "$REALM" -q "username=${USERNAME}" --fields id --format csv --noquotes | head -1 | tr -d '\r')"
if [[ -z "$user_id" ]]; then
  "$KCADM" create users -r "$REALM" \
    -s "username=${USERNAME}" \
    -s "email=${EMAIL}" \
    -s emailVerified=true \
    -s enabled=true \
    -s firstName=Ada \
    -s lastName=Lovelace >/dev/null
else
  "$KCADM" update "users/${user_id}" -r "$REALM" \
    -s "email=${EMAIL}" \
    -s emailVerified=true \
    -s enabled=true >/dev/null
fi
"$KCADM" set-password -r "$REALM" \
  --username "$USERNAME" \
  --new-password "$USER_PASSWORD" \
  --temporary=false >/dev/null

cat > "$APP_ENV_FILE" <<EOF
KYFAB_OIDC_ISSUER=${KC_SERVER}/realms/${REALM}
KYFAB_OIDC_CLIENT_ID=${CLIENT_ID}
KYFAB_OIDC_CLIENT_SECRET=${CLIENT_SECRET}
KYFAB_OIDC_REDIRECT_URI=${CONTROL_PLANE_BASE_URL}/api/v1/auth/oidc/callback
KYFAB_OIDC_DESKTOP_REDIRECT_URI=kyfab://auth/callback
KYFAB_OIDC_SCOPES="openid email profile"
KYFAB_M1_ENTERPRISE_SLUG=kyfab-dev
KYFAB_M1_USER_EMAIL=${EMAIL}
KYFAB_M1_USER_USERNAME=${USERNAME}
KYFAB_M1_USER_PASSWORD=${USER_PASSWORD}
KYFAB_KEYCLOAK_REALM=${REALM}
KYFAB_KEYCLOAK_BASE_URL=${KC_SERVER}
EOF
chmod 0600 "$APP_ENV_FILE"

echo "Keycloak M1 realm and client configured."
echo "Realm: ${REALM}; client: ${CLIENT_ID}; test user: ${USERNAME}"
echo "OIDC settings written to ${APP_ENV_FILE} (root-only)."
