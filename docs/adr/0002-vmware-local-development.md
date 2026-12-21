# 0002. Use a VMware Ubuntu VM for local development dependencies

- Status: Accepted
- Date: 2026-12-21

## Context

A-01/A-02 initially included a Docker Compose development stack for
PostgreSQL/pgvector, Redis, and MinIO. The development environment supports
VMware instead and must not depend on Docker for local development.

Docker Compose remains an allowed test/deployment path in the Phase 1 plan; this
decision scopes only the local development environment.

## Decision

Local development uses an existing **Ubuntu 24.04 LTS** virtual machine in
VMware Fusion/Workstation:

- PostgreSQL 17 with pgvector, Redis, and MinIO run as native systemd services.
- Services listen on the VM loopback interface.
- A host-side control plane reaches them through an SSH tunnel (the same
  localhost defaults as `.env.example`); running the control plane inside the
  VM uses localhost directly.
- `deploy/vm/ubuntu-24.04/provision-dev-services.sh` bootstraps an existing VM;
  `deploy/vm/README.md` documents access and verification.
- Local development does not require Docker Desktop, Compose, or a container
  runtime.
- MinIO community convenience downloads are retired (`dl.min.io` returns 410);
  local provisioning pins community GitHub release binaries with checksum
  verification. Production should use managed S3 or another supported
  S3-compatible service.

## Consequences

- The development Compose file and the Docker Compose CI check are removed from
  the A-01/A-02 bootstrap.
- The integration test still runs against real PostgreSQL, Redis, and MinIO;
  it now requires the VM services and, on the host, the SSH tunnel.
- Docker deployment assets remain A-10 scope and are not part of local
  development.
- Declaring `KYFAB_VM_SSH` is required for VM provisioning/tunneling; the VM
  user must authenticate with SSH and be able to use `sudo`.
