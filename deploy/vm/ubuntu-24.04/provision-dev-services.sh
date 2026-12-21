#!/usr/bin/env bash
# Provision the Kyfab development dependencies inside an existing Ubuntu 24.04 VM.
# Services listen on the VM loopback interface; connect from the host through SSH
# port forwarding (see deploy/vm/README.md).
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

# shellcheck disable=SC1091
source /etc/os-release
if [[ "${ID:-}" != "ubuntu" || "${VERSION_CODENAME:-}" != "noble" ]]; then
  echo "This bootstrap targets Ubuntu 24.04 LTS (noble)." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
# Domestic mirror for the PostgreSQL PGDG repository. Override when needed:
#   PGDG_MIRROR=https://mirrors.example.org/postgresql/repos/apt sudo -E bash ...
PGDG_MIRROR="${PGDG_MIRROR:-https://mirrors.aliyun.com/postgresql/repos/apt}"
MINIO_RELEASE="${MINIO_RELEASE:-RELEASE.2025-09-07T16-13-09Z}"
MC_RELEASE="${MC_RELEASE:-RELEASE.2025-08-13T08-35-41Z}"
GITHUB_RELEASE_PREFIX="${GITHUB_RELEASE_PREFIX:-}"

wait_for_apt() {
  local i
  for i in $(seq 1 360); do
    if ! pgrep -x apt-get >/dev/null 2>&1 \
      && ! pgrep -x apt >/dev/null 2>&1 \
      && ! pgrep -f '/usr/lib/apt/apt.systemd.daily' >/dev/null 2>&1 \
      && ! pgrep -f '/usr/bin/unattended-upgrade' >/dev/null 2>&1 \
      && ! fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock \
        /var/lib/apt/lists/lock /var/cache/apt/archives/lock >/dev/null 2>&1; then
      return 0
    fi
    sleep 5
  done
  echo "Timed out waiting for other apt/dpkg processes" >&2
  return 1
}

wait_for_apt

# Remove a stale pgdg source from an interrupted earlier run; the Ubuntu
# mirrors are enough for the prerequisite packages below.
rm -f /etc/apt/sources.list.d/pgdg.list

apt-get update
apt-get -o DPkg::Lock::Timeout=300 install -y \
  ca-certificates \
  curl \
  gnupg \
  lsb-release \
  openssh-server

install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
  | gpg --dearmor --yes -o /etc/apt/keyrings/postgresql.gpg
echo "deb [signed-by=/etc/apt/keyrings/postgresql.gpg] ${PGDG_MIRROR} noble-pgdg main" \
  > /etc/apt/sources.list.d/pgdg.list
apt-get update
apt-get -o DPkg::Lock::Timeout=300 install -y \
  postgresql-17 \
  postgresql-17-pgvector \
  postgresql-client-17 \
  redis-server

systemctl enable --now postgresql
systemctl enable --now redis-server

if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_roles WHERE rolname = 'kyfab'" | grep -q 1; then
  runuser -u postgres -- psql -v ON_ERROR_STOP=1 \
    -c "CREATE ROLE kyfab LOGIN PASSWORD 'kyfab';"
fi
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname = 'kyfab'" | grep -q 1; then
  runuser -u postgres -- createdb -O kyfab kyfab
fi
runuser -u postgres -- psql -d kyfab -v ON_ERROR_STOP=1 \
  -c "CREATE EXTENSION IF NOT EXISTS vector;"

case "$(uname -m)" in
  x86_64)
    minio_arch="amd64"
    minio_sha256="7c5bd8512c6e966455b1d198209358b2d191c77a83ab377c4073281065fb855f"
    mc_sha256="01f866e9c5f9b87c2b09116fa5d7c06695b106242d829a8bb32990c00312e891"
    ;;
  aarch64 | arm64)
    minio_arch="arm64"
    minio_sha256="5c83cd2cf151717ba0243f73e1c7802ff36e272b67144bdd7f1f7d684fd6f03d"
    mc_sha256="14c8c9616cfce4636add161304353244e8de383b2e2752c0e9dad01d4c27c12c"
    ;;
  *)
    echo "Unsupported architecture: $(uname -m)" >&2
    exit 1
    ;;
esac

# dl.min.io convenience URLs for community binaries return HTTP 410. Pin the
# last community GitHub release assets for this local-development service.
# GITHUB_RELEASE_PREFIX can point binary downloads at a domestic GitHub release
# mirror; the pinned SHA-256 below is always verified.
tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

download_asset() {
  local url="$1"
  local expected="$2"
  local output="$3"
  local actual

  curl -fsSL --retry 3 "$url" -o "$output"
  actual="$(sha256sum "$output" | awk '{print $1}')"
  if [[ "$expected" != "$actual" ]]; then
    echo "Checksum verification failed for $output" >&2
    exit 1
  fi
}

if [[ -n "$GITHUB_RELEASE_PREFIX" && "$GITHUB_RELEASE_PREFIX" != */ ]]; then
  GITHUB_RELEASE_PREFIX="${GITHUB_RELEASE_PREFIX}/"
fi

minio_asset="minio.linux-${minio_arch}.${MINIO_RELEASE}"
minio_url="https://github.com/minio/minio/releases/download/${MINIO_RELEASE}/${minio_asset}"
download_asset "${GITHUB_RELEASE_PREFIX}${minio_url}" "$minio_sha256" "${tmpdir}/minio"

mc_asset="mc.linux-${minio_arch}.${MC_RELEASE}"
mc_url="https://github.com/minio/mc/releases/download/${MC_RELEASE}/${mc_asset}"
download_asset "${GITHUB_RELEASE_PREFIX}${mc_url}" "$mc_sha256" "${tmpdir}/mc"

install -m 0755 "${tmpdir}/minio" /usr/local/bin/minio
install -m 0755 "${tmpdir}/mc" /usr/local/bin/mc

if ! id -u kyfab-minio >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/kyfab-minio --shell /usr/sbin/nologin kyfab-minio
fi
install -d -m 0750 -o kyfab-minio -g kyfab-minio /var/lib/kyfab-minio
install -d -m 0750 -o kyfab-minio -g kyfab-minio /var/lib/kyfab-minio/data
install -d -m 0750 /etc/kyfab
cat > /etc/kyfab/minio.env <<'EOF'
MINIO_ROOT_USER=kyfab
MINIO_ROOT_PASSWORD=kyfab-local-secret
EOF
chmod 0600 /etc/kyfab/minio.env

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
install -m 0644 "${script_dir}/kyfab-minio.service" /etc/systemd/system/kyfab-minio.service
systemctl daemon-reload
systemctl enable kyfab-minio
systemctl restart kyfab-minio

for _ in {1..30}; do
  if curl -fsS http://127.0.0.1:9000/minio/health/live >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS http://127.0.0.1:9000/minio/health/live >/dev/null

/usr/local/bin/mc alias set local http://127.0.0.1:9000 kyfab kyfab-local-secret >/dev/null
/usr/local/bin/mc mb --ignore-existing local/kyfab-local >/dev/null

systemctl enable --now ssh

echo "Kyfab development services are ready in this VM."
echo "From the host, forward ports 5432, 6379, 9000, and 9001 over SSH."
