# Control-plane migration runbook (A-10)

## 1. Inventory and release gate

Record the release SHA, database, revision(s), task count and owner sign-off for
**each** environment. Use the matching release checkout, not an older migration
graph. Stop writers and take a verified backup before upgrading a persistent DB.

Read-only inventory, 2026-12-31 (local Git tracking refs, not a remote release audit):

| Target | Observed state | Decision |
|---|---|---|
| Local `kyfab` and `kyfab_c02_test` on localhost:5432 | Both `0016_messaging_minimal`; each has 0 `work.tasks`, 0 `work.projects`, 0 `platform.idempotency_keys` | Project migration already applied. Never point the older A checkout at these DBs for upgrades. |
| A `origin/main` at `b9e42db` | Single head `0012_platform_outbox_actor` | No project FK in this target. |
| C `origin/main` at `0820085` | Includes `0012_work_projects_members` (`6532dc9`), `0013_work_project_state_version`, `0014_merge_actor_and_c02`, through `0016_messaging_minimal` | Shared history: preserve both 0012 IDs and the existing merge. |
| CI integration | Fresh job-local PostgreSQL service per workflow; not a persistent upgrade target | Test clean install and upgrade separately. |
| VM/demo/staging/production and distributed release packages | Not independently verified | Block rollout until each owner records revision, counts and release history or confirms not applicable. |

Run these read-only queries on each target. Check `to_regclass` first and skip
counts for absent tables. Record absent separately from zero.

```sql
SELECT to_regclass('alembic_version'), to_regclass('work.tasks'),
       to_regclass('work.projects'), to_regclass('platform.idempotency_keys');
SELECT version_num FROM alembic_version;
SELECT count(*) FROM work.tasks;
SELECT count(*) FROM work.projects;
SELECT count(*) FROM platform.idempotency_keys;
```

Drain old writers before switching fingerprint versions. For requests with a
body, old keys will conflict until maintenance purges expired rows. Reconcile
the original result before retrying; never delete live keys to bypass conflicts.

## 2. Preflight

From the release root:

```bash
(cd apps/control-plane && uv run alembic current && uv run alembic heads)
(cd apps/control-plane && uv run python ../../deploy/migrations/preflight_work_projects.py)
```

The preflight rejects multiple script heads, multiple DB revisions and unknown
or unrelated revisions. An unversioned fresh database is allowed. The task
check runs only if `0012_work_projects_members` is in the target ancestry but
not the current ancestry, including sibling branches of an Alembic merge.
A plain Outbox upgrade or an already-applied FK does not scan tasks.

When crossing the FK, block if tasks exist without a projects table or a task
lacks a matching project. Keep writers stopped throughout preflight and upgrade:
these are separate transactions. Direct `alembic upgrade` bypasses the gate.

Do not renumber or rewrite shared migrations, stamp revisions, create a projects
table manually, or drop data to force an upgrade. A later revision cannot repair
a failing earlier FK. For blocked persistent data, stop and follow C's reviewed
pre-FK mapping/import procedure in
[LEGACY_PROJECT_MAPPING.md](LEGACY_PROJECT_MAPPING.md): prepare a reviewed
mapping file, validate it on a restored copy (`KYFAB_LEGACY_PROJECT_MAP=...`),
and rerun the gate before upgrading. Recreating a disposable test DB requires
the data owner's explicit approval.

## 3. Upgrade and verify

```bash
make control-migrate
(cd apps/control-plane && uv run alembic current)
curl http://127.0.0.1:8000/health/ready
```

Confirm a single expected revision and reconcile task counts before resuming
writes. Roll back via the verified backup and matching application version.
