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

apt-get update
apt-get install -y \
  ca-certificates \
  curl \
  gnupg \
  lsb-release \
  openssh-server

install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
  | gpg --dearmor --yes -o /etc/apt/keyrings/postgresql.gpg
echo "deb [signed-by=/etc/apt/keyrings/postgresql.gpg] https://apt.postgresql.org/pub/repos/apt noble-pgdg main" \
  > /etc/apt/sources.list.d/pgdg.list
apt-get update
apt-get install -y \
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
  x86_64) minio_arch="amd64" ;;
  aarch64 | arm64) minio_arch="arm64" ;;
  *)
    echo "Unsupported architecture: $(uname -m)" >&2
    exit 1
    ;;
esac

curl -fsSL "https://dl.min.io/server/minio/release/linux-${minio_arch}/minio" \
  -o /usr/local/bin/minio
curl -fsSL "https://dl.min.io/client/mc/release/linux-${minio_arch}/mc" \
  -o /usr/local/bin/mc
chmod 0755 /usr/local/bin/minio /usr/local/bin/mc

if ! id -u kyfab >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/kyfab --shell /usr/sbin/nologin kyfab
fi
install -d -m 0750 -o kyfab -g kyfab /var/lib/kyfab/minio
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
