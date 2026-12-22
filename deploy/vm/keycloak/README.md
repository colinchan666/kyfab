# Keycloak M1 OIDC provider

This directory contains the native, non-Docker **Keycloak 26.8.3** provider used
to verify A-03's real OIDC Authorization Code + PKCE login in the M1 PoC. It
runs on the existing Ubuntu 24.04 VM with PostgreSQL and systemd.

This is a development-only setup: HTTP on the VM's private address, bootstrap
credentials in root-owned files, and realm `sslRequired=NONE`. Do not expose it
to untrusted networks or reuse its credentials for production. Production
should use the customer's OIDC IdP or a properly TLS-fronted deployment.

## Verified M1 state (2026-12-21)

- Keycloak `26.8.3`, OpenJDK `21.0.13.1+2`, PostgreSQL driver `42.7.15`.
- Keycloak URL: `http://10.10.0.1:8080` (VM private IP, HTTP).
- Management/health listener: `127.0.0.1:9002` (port 9000 is used by MinIO).
- Realm: `kyfab`; client: `kyfab-desktop` (confidential).
- Test user: `ada@example.com` (email verified).
- Seeded enterprise: `kyfab-dev`, allowed domain `example.com`, auto-provision on.
- A-03 login was verified end to end: Keycloak login form → authorization code
  → backend callback → one-time deep-link ticket → session exchange → `/me` →
  refresh rotation → logout.

Keycloak configuration is in `/etc/kyfab/keycloak.env` and the generated OIDC
client settings are in `/etc/kyfab/keycloak-app.env` on the VM. The service
environment file is `root:keycloak 0640` so the Keycloak process can read it;
the app env file is root-owned `0600`. No passwords are committed to the
repository.

## Provisioning

The repository root has a Make target that copies these files, installs or
updates Keycloak, and runs the idempotent M1 realm/client/user configuration:

```bash
make keycloak-provision \
  KYFAB_VM_SSH=root@<vm-ip> \
  KYFAB_VM_SSH_KEY=/path/to/private-key.pem
```

Requirements: Ubuntu 24.04 VM reachable over SSH, PostgreSQL running locally
in that VM, outbound Internet access, and root/sudo. The install script pulls
the Keycloak distribution from the Aliyun Maven mirror
(`keycloak-quarkus-dist` same SHA-1 as the GitHub release), installs Java 21
and the PostgreSQL JDBC driver, creates the `keycloak` database role/database,
installs `/etc/systemd/system/keycloak.service`, builds Keycloak, and starts it.

Secret overrides for the DB/admin/test-user passwords and OIDC client secret
must be non-empty URL-safe ASCII (`[A-Za-z0-9._~-]`). The scripts reject other
characters because these values are written into shell-sourced env files;
generated defaults already use random hex/URL-safe tokens.

Manual equivalent:

```bash
tar -C deploy/vm -cf - keycloak |
  ssh root@<vm-ip> 'rm -rf /tmp/kyfab-keycloak && mkdir -p /tmp/kyfab-keycloak && tar -C /tmp/kyfab-keycloak -xf -'
ssh root@<vm-ip> 'bash /tmp/kyfab-keycloak/keycloak/install-keycloak.sh'
ssh root@<vm-ip> 'bash /tmp/kyfab-keycloak/keycloak/configure-m1.sh'
```

The public Keycloak URL defaults to `http://<first-IP>:8080`. Override
`KEYCLOAK_PUBLIC_URL` / `KEYCLOAK_HTTP_HOST` when invoking the install script
directly if the VM address differs. The management port is fixed at 9002 to
avoid the MinIO ports already used by the development VM.

## Connect the control plane

The control-plane process runs on the developer host. The Keycloak URL is
directly reachable from that host, so it does not need the SSH tunnel used for
PostgreSQL, Redis, and MinIO. Start that tunnel with the alternate ports used
by `.env.m1` below:

```bash
make dev-vm-tunnel \
  KYFAB_VM_SSH=root@<vm-ip> \
  KYFAB_VM_SSH_KEY=/path/to/key.pem \
  KYFAB_TUNNEL_DB_PORT=15432 \
  KYFAB_TUNNEL_REDIS_PORT=16379 \
  KYFAB_TUNNEL_S3_PORT=19000 \
  KYFAB_TUNNEL_S3_CONSOLE_PORT=19001
```

Create an ignored local env file with the Keycloak app settings and the host
tunnel's local service URLs:

```bash
ssh root@<vm-ip> 'cat /etc/kyfab/keycloak-app.env' > apps/control-plane/.env.m1
cat >> apps/control-plane/.env.m1 <<'EOF'
KYFAB_DATABASE_URL=postgresql+asyncpg://kyfab:kyfab@127.0.0.1:15432/kyfab
KYFAB_REDIS_URL=redis://127.0.0.1:16379/0
KYFAB_S3_ENDPOINT_URL=http://127.0.0.1:19000
KYFAB_S3_ACCESS_KEY_ID=kyfab
KYFAB_S3_SECRET_ACCESS_KEY=kyfab-local-secret
KYFAB_S3_BUCKET=kyfab-local
KYFAB_S3_REGION=us-east-1
EOF
chmod 600 apps/control-plane/.env.m1
```

The database/Redis/S3 URLs use the alternate local tunnel ports used on the
developer host. Adjust them if the tunnel ports differ.

Apply migrations with the M1 env file before seeding the M1 enterprise:

```bash
cd apps/control-plane
set -a && source .env.m1 && set +a
uv run alembic upgrade head
cd ../..
```

Seed the M1 enterprise (idempotent):

```bash
make keycloak-seed
```

Start the control plane with the M1 env file and run the smoke test in another
terminal:

```bash
cd apps/control-plane
set -a && source .env.m1 && set +a
uv run uvicorn kyfab.api.app:create_app --factory --host 127.0.0.1 --port 8000
```

```bash
make keycloak-smoke
```

The smoke test simulates the browser login form, then exercises ticket
exchange, `/me`, refresh rotation, and logout. It prints only a summary and
does not print tokens or passwords.

## Login entry points (read this first)

The Keycloak admin console URL `/admin/` authenticates in the **master** realm.
`ada@example.com` is a normal user in the **kyfab** realm, not a master
administrator, so trying `ada` or `ada@example.com` there reports
"Invalid username or password". That is expected and is not a bad test-user
password.

- **Normal test-user login**: use the app-initiated OIDC flow (or run
  `make keycloak-smoke`). Both use the `kyfab` realm. The committed smoke
  submits `KYFAB_M1_USER_USERNAME` (`ada`); email-as-identifier login
  (`KYFAB_M1_USER_USERNAME=ada@example.com`) was also verified manually.
- **User account console**: `http://<vm-ip>:8080/realms/kyfab/account/`.
- **Keycloak administration**: `http://<vm-ip>:8080/admin/`, username `admin`.
  Read the generated bootstrap password on the VM:

  ```bash
  ssh root@<vm-ip> 'grep -E "^KC_BOOTSTRAP_ADMIN_(USERNAME|PASSWORD)=" /etc/kyfab/keycloak.env'
  ```

  The admin console always authenticates against the master realm; a
  `kyfab` realm user is not an admin account.

## Inspecting the provider

```bash
ssh root@<vm-ip> 'systemctl status keycloak'
ssh root@<vm-ip> 'journalctl -u keycloak -n 100 --no-pager'
ssh root@<vm-ip> 'curl -fsS http://127.0.0.1:9002/health/ready'
```

Discovery (from the host):

```bash
curl -fsS http://10.10.0.1:8080/realms/kyfab/.well-known/openid-configuration
```

The Keycloak admin console is at `http://<vm-ip>:8080/admin/`; use the master
realm bootstrap admin described above. Admin and test-user credentials are in
`/etc/kyfab/keycloak.env` on the VM; the OIDC client secret is in
`/etc/kyfab/keycloak-app.env`.

## Files

- `install-keycloak.sh` — idempotent native install/update; Java, PostgreSQL
  driver, DB, systemd unit, Keycloak build/start.
- `keycloak.service` — systemd unit installed to `/etc/systemd/system/`.
- `configure-m1.sh` — idempotent realm, client and test-user creation.
- `seed-dev-enterprise.py` — seeds/updates the `kyfab-dev` enterprise from the
  M1 email domain; run through the control-plane environment.
- `m1_smoke.py` — host-side browser simulation and A-03 session smoke test.

## Notes and boundaries

- Keycloak is an optional M1 development IdP, not a new production dependency.
- The current A-03 code is provider-agnostic OIDC and uses Authlib's default
  confidential-client token auth (`client_secret_basic`).
- Auto-provisioning requires `email` and `email_verified=true`; the seeded M1
  realm/test user satisfy that requirement.
- Per-enterprise IdP configuration remains product work (A-04/A-14); this
  deployment has one realm/provider for the M1 verification.
- Keycloak management/health is loopback-only; the admin/public HTTP port is
  bound to the VM private IP. Do not expose it to the public Internet.
