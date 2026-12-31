# VMware development VM

Kyfab local development uses an existing **Ubuntu 24.04 LTS (noble)** virtual
machine in VMware Fusion/Workstation. PostgreSQL 17 + pgvector, Redis, and MinIO
run as native VM services managed by systemd. **Local development does not use
Docker.**

Docker Compose remains a supported Phase 1 deployment option, but its assets
are A-10 scope; they are not required for the local development workflow.

An optional native **Keycloak 26.8.3** provider is available for the M1 real
OIDC login verification. It listens on the VM private IP port 8080 and is not
part of the core dev-service tunnel; its management/health port is 9002 to avoid
MinIO's 9000. See the [Keycloak M1 OIDC provider guide](keycloak/README.md).

## Current VM shape

- Ubuntu 24.04 LTS, reachable over SSH
- PostgreSQL 17 + pgvector, Redis, and MinIO installed as native packages/services
- Services listen on the VM loopback interface only
- Host-side control plane uses an SSH tunnel to reach them on localhost
- Development credentials match `apps/control-plane/.env.example`

The control plane can also run inside the VM; in that case skip the SSH tunnel
and use the same localhost URLs.

## Provision an existing VM

The repository includes an idempotent Ubuntu 24.04 bootstrap:

```bash
make dev-vm-provision \
  KYFAB_VM_SSH=root@<vm-ip> \
  KYFAB_VM_SSH_KEY=/path/to/private-key.pem
```

Run this from the repository root.

`KYFAB_VM_SSH` must name a user that can run `sudo` and sign in with SSH.
`KYFAB_VM_SSH_KEY` is optional when the key is already configured in SSH config
or an agent. The target uses root directly when logged in as root, otherwise
it uses `sudo`.
The script installs and starts:

- PostgreSQL 17 with the `vector` extension and database/role `kyfab`
- Redis 7 as `redis-server`
- MinIO as `kyfab-minio.service`
- the `kyfab-local` bucket in MinIO

The PostgreSQL packages come from the Aliyun PGDG mirror by default to avoid
slow downloads from `apt.postgresql.org`. Override the mirror inside the VM
with `PGDG_MIRROR=https://mirror.example/postgresql/repos/apt` when needed.

MinIO's old convenience download endpoints (`dl.min.io`) return HTTP 410.
The bootstrap pins community release assets from GitHub
(`MINIO_RELEASE=RELEASE.2025-09-07T16-13-09Z`,
`MC_RELEASE=RELEASE.2025-08-13T08-35-41Z`) and verifies their SHA-256 files.
These are local-development binaries only; use managed S3 or another supported
S3-compatible service for production.

If access to GitHub release assets is slow, pass a GitHub release mirror prefix
to the bootstrap, including the trailing slash:

```bash
make dev-vm-provision \
  KYFAB_VM_SSH=root@<vm-ip> \
  KYFAB_VM_SSH_KEY=/path/to/private-key.pem \
  KYFAB_GITHUB_RELEASE_PREFIX=https://gh-proxy.com/
```

The script always verifies the pinned release SHA-256 after downloading from
the mirror, so a mirror cannot substitute the binary.

If you prefer to run it manually:

```bash
tar -C deploy/vm -cf - ubuntu-24.04 \
  | ssh user@<vm-ip> 'rm -rf /tmp/kyfab-vm-bootstrap && mkdir -p /tmp/kyfab-vm-bootstrap && tar -C /tmp/kyfab-vm-bootstrap -xf -'
ssh -t user@<vm-ip> 'if [ "$(id -u)" -eq 0 ]; then bash /tmp/kyfab-vm-bootstrap/ubuntu-24.04/provision-dev-services.sh; else sudo bash /tmp/kyfab-vm-bootstrap/ubuntu-24.04/provision-dev-services.sh; fi'
```

The bootstrap writes development-only credentials to
`/etc/kyfab/minio.env` and creates the `kyfab` PostgreSQL role. It is intended
for an isolated development VM, not production.

## Connect from the host

Start the SSH tunnel in a separate terminal:

```bash
make dev-vm-tunnel KYFAB_VM_SSH=user@<vm-ip> KYFAB_VM_SSH_KEY=/path/to/key.pem
```

Run this from the repository root in a separate terminal.

This forwards host ports `5432`, `6379`, `9000`, and `9001` to the VM loopback
services. Keep the tunnel running while the control plane is running.

If these host ports are already in use, override them and update the URLs in
`apps/control-plane/.env`:

```bash
make dev-vm-tunnel \
  KYFAB_VM_SSH=user@<vm-ip> \
  KYFAB_VM_SSH_KEY=/path/to/key.pem \
  KYFAB_TUNNEL_DB_PORT=15432 \
  KYFAB_TUNNEL_REDIS_PORT=16379 \
  KYFAB_TUNNEL_S3_PORT=19000 \
  KYFAB_TUNNEL_S3_CONSOLE_PORT=19001
```

## Verify

From the host:

```bash
cd apps/control-plane
uv run python ../../deploy/migrations/preflight_work_projects.py
uv run alembic upgrade head
curl http://127.0.0.1:8000/health/ready
```

Before upgrading an existing database, follow the
[control-plane migration runbook](../migrations/README.md) for revision
inventory and the legacy-task preflight gate.

The last command requires the API process to be running, for example:

```bash
cd apps/control-plane
uv run uvicorn kyfab.api.app:create_app --factory --reload
```

Or run the integration test:

```bash
make control-integration
```

## Troubleshooting

- **Connection refused**: confirm the VM is running, the SSH tunnel is active,
  and `systemctl status postgresql redis-server kyfab-minio` is healthy in the VM.
- **MinIO readiness fails**: confirm the `kyfab-local` bucket exists:
  `/usr/local/bin/mc ls local/kyfab-local`.
- **Host port conflict**: use different local ports in `ssh -L` and update the
  URLs in `apps/control-plane/.env`.
- **SSH/sudo failure**: the `KYFAB_VM_SSH` user must be able to authenticate with
  a key and run `sudo` non-interactively enough to execute the bootstrap.
