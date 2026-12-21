# VMware development VM

Kyfab local development uses an existing **Ubuntu 24.04 LTS (noble)** virtual
machine in VMware Fusion/Workstation. PostgreSQL 17 + pgvector, Redis, and MinIO
run as native VM services managed by systemd. **Local development does not use
Docker.**

Docker Compose remains a supported Phase 1 deployment option, but its assets
are A-10 scope; they are not required for the local development workflow.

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
make dev-vm-provision KYFAB_VM_SSH=kyfab@<vm-ip>
```

Run this from the repository root.

`KYFAB_VM_SSH` must name a user that can use `sudo` and sign in with an SSH key.
The script installs and starts:

- PostgreSQL 17 with the `vector` extension and database/role `kyfab`
- Redis 7 as `redis-server`
- MinIO as `kyfab-minio.service`
- the `kyfab-local` bucket in MinIO

If you prefer to run it manually:

```bash
tar -C deploy/vm -cf - ubuntu-24.04 \
  | ssh kyfab@<vm-ip> 'rm -rf /tmp/kyfab-vm-bootstrap && mkdir -p /tmp/kyfab-vm-bootstrap && tar -C /tmp/kyfab-vm-bootstrap -xf -'
ssh -t kyfab@<vm-ip> 'sudo bash /tmp/kyfab-vm-bootstrap/ubuntu-24.04/provision-dev-services.sh'
```

The bootstrap writes development-only credentials to
`/etc/kyfab/minio.env` and creates the `kyfab` PostgreSQL role. It is intended
for an isolated development VM, not production.

## Connect from the host

Start the SSH tunnel in a separate terminal:

```bash
make dev-vm-tunnel KYFAB_VM_SSH=kyfab@<vm-ip>
```

Run this from the repository root in a separate terminal.

This forwards host ports `5432`, `6379`, `9000`, and `9001` to the VM loopback
services. Keep the tunnel running while the control plane is running.

If these host ports are already in use, choose different local ports in the
`ssh -L` command and update `apps/control-plane/.env` accordingly.

## Verify

From the host:

```bash
cd apps/control-plane
uv run alembic upgrade head
curl http://127.0.0.1:8000/health/ready
```

The last command requires the API process to be running, for example:

```bash
cd apps/control-plane
uv run uvicorn kyfab.api.app:app --reload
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
