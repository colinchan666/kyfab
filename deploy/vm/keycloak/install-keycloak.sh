#!/usr/bin/env bash
# Install and start the native Keycloak M1 provider inside the Ubuntu 24.04 VM.
#
# Run as root on the VM. It is safe to rerun: existing admin/database/test-user
# passwords in /etc/kyfab/keycloak.env are preserved.
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

# shellcheck disable=SC1091
source /etc/os-release
if [[ "${ID:-}" != "ubuntu" || "${VERSION_CODENAME:-}" != "noble" ]]; then
  echo "This script targets Ubuntu 24.04 LTS (noble)." >&2
  exit 1
fi

KEYCLOAK_VERSION="${KEYCLOAK_VERSION:-26.8.3}"
KEYCLOAK_SHA1="${KEYCLOAK_SHA1:-00a56ebe059cfc5dd829131b717f43ab3f867c2e}"
KEYCLOAK_ARCHIVE_URL="${KEYCLOAK_ARCHIVE_URL:-https://maven.aliyun.com/repository/public/org/keycloak/keycloak-quarkus-dist/${KEYCLOAK_VERSION}/keycloak-quarkus-dist-${KEYCLOAK_VERSION}.tar.gz}"
ENV_FILE="/etc/kyfab/keycloak.env"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

KEYCLOAK_HTTP_HOST="${KEYCLOAK_HTTP_HOST:-${KC_HTTP_HOST:-$(hostname -I | awk '{print $1}')}}"
KEYCLOAK_PUBLIC_URL="${KEYCLOAK_PUBLIC_URL:-${KC_HOSTNAME:-http://${KEYCLOAK_HTTP_HOST}:8080}}"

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

KC_DB_PASSWORD="${KC_DB_PASSWORD:-$(random_hex 24)}"
KC_BOOTSTRAP_ADMIN_PASSWORD="${KC_BOOTSTRAP_ADMIN_PASSWORD:-$(random_hex 16)}"
KYFAB_KEYCLOAK_TEST_USER_PASSWORD="${KYFAB_KEYCLOAK_TEST_USER_PASSWORD:-$(random_hex 18)}"
validate_secret KC_DB_PASSWORD "$KC_DB_PASSWORD"
validate_secret KC_BOOTSTRAP_ADMIN_PASSWORD "$KC_BOOTSTRAP_ADMIN_PASSWORD"
validate_secret KYFAB_KEYCLOAK_TEST_USER_PASSWORD "$KYFAB_KEYCLOAK_TEST_USER_PASSWORD"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -o DPkg::Lock::Timeout=300 install -y \
  openjdk-21-jre-headless \
  libpostgresql-jdbc-java \
  ca-certificates \
  curl

if [[ ! -f /usr/share/java/postgresql.jar ]]; then
  echo "PostgreSQL JDBC driver was not installed by apt." >&2
  exit 1
fi

if ! id -u keycloak >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/keycloak --shell /usr/sbin/nologin keycloak
fi
install -d -m 0750 -o keycloak -g keycloak /var/lib/keycloak
install -d -m 0750 -g keycloak /etc/kyfab
install -d -m 0755 /opt

archive="/tmp/keycloak-${KEYCLOAK_VERSION}.tar.gz"
if [[ ! -f "$archive" || "$(sha1sum "$archive" | awk '{print $1}')" != "$KEYCLOAK_SHA1" ]]; then
  rm -f "$archive"
  curl -fsSL --retry 3 "$KEYCLOAK_ARCHIVE_URL" -o "$archive"
fi
echo "$KEYCLOAK_SHA1  $archive" | sha1sum -c -

keycloak_dir="/opt/keycloak-${KEYCLOAK_VERSION}"
if [[ ! -x "${keycloak_dir}/bin/kc.sh" ]]; then
  rm -rf "$keycloak_dir"
  tar -xzf "$archive" -C /opt
fi
ln -sfn "$keycloak_dir" /opt/keycloak
install -m 0644 /usr/share/java/postgresql.jar "${keycloak_dir}/providers/postgresql.jar"
chown -R keycloak:keycloak "$keycloak_dir"

cat > "$ENV_FILE" <<EOF
KC_DB=postgres
KC_DB_URL=jdbc:postgresql://127.0.0.1:5432/keycloak
KC_DB_USERNAME=keycloak
KC_DB_PASSWORD=$KC_DB_PASSWORD
KC_HTTP_ENABLED=true
KC_HTTP_HOST=$KEYCLOAK_HTTP_HOST
KC_HTTP_PORT=8080
KC_HOSTNAME=$KEYCLOAK_PUBLIC_URL
KC_HOSTNAME_STRICT=false
KC_HTTP_MANAGEMENT_HOST=127.0.0.1
KC_HTTP_MANAGEMENT_PORT=9002
KC_HEALTH_ENABLED=true
KC_BOOTSTRAP_ADMIN_USERNAME=admin
KC_BOOTSTRAP_ADMIN_PASSWORD=$KC_BOOTSTRAP_ADMIN_PASSWORD
JAVA_OPTS_APPEND="-Xms128m -Xmx768m"
KYFAB_KEYCLOAK_TEST_USER_USERNAME=ada
KYFAB_KEYCLOAK_TEST_USER_EMAIL=ada@example.com
KYFAB_KEYCLOAK_TEST_USER_PASSWORD=$KYFAB_KEYCLOAK_TEST_USER_PASSWORD
EOF
chown root:keycloak "$ENV_FILE"
chmod 0640 "$ENV_FILE"

if ! systemctl is-active --quiet postgresql; then
  echo "PostgreSQL must be running before installing Keycloak." >&2
  exit 1
fi
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_roles WHERE rolname = 'keycloak'" | grep -q 1; then
  runuser -u postgres -- psql -v ON_ERROR_STOP=1 -c "CREATE ROLE keycloak LOGIN PASSWORD '$KC_DB_PASSWORD';"
else
  runuser -u postgres -- psql -v ON_ERROR_STOP=1 -c "ALTER ROLE keycloak WITH LOGIN PASSWORD '$KC_DB_PASSWORD';"
fi
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname = 'keycloak'" | grep -q 1; then
  runuser -u postgres -- createdb -O keycloak keycloak
fi
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -c "ALTER DATABASE keycloak OWNER TO keycloak;"

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
install -m 0644 "${script_dir}/keycloak.service" /etc/systemd/system/keycloak.service

runuser -u keycloak -- bash -c \
  'set -a; . /etc/kyfab/keycloak.env; set +a; cd /opt/keycloak && /opt/keycloak/bin/kc.sh build'

systemctl daemon-reload
systemctl enable keycloak
systemctl restart keycloak

for _ in $(seq 1 90); do
  if curl -fsS http://127.0.0.1:9002/health/ready >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS http://127.0.0.1:9002/health/ready >/dev/null

echo "Keycloak ${KEYCLOAK_VERSION} is running."
echo "Public URL: ${KEYCLOAK_PUBLIC_URL}"
echo "Realm/client/user setup: run configure-m1.sh on this VM."
