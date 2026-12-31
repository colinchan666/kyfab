# Legacy task project mapping/import procedure (H-02)

Use this reviewed procedure only when `preflight_work_projects.py` reports
legacy `work.tasks` rows at the `0011_work_tasks_state` / `0012_platform_outbox_actor`
state that have no matching `work.projects` rows.

The migration chain (`0012_work_projects_members`) is shared history: do **not**
renumber or rewrite revisions, stamp Alembic versions, fabricate projects, or
delete tasks. Migration 0012 now imports an explicit mapping **inside the same
transaction before it creates `fk_work_tasks_project_id`**; it fails closed when
mapping data is missing, incomplete, or references missing/inactive teams or
users.

## 1. Inventory (read-only)

Run the read-only queries from `deploy/migrations/README.md` on a **restored
copy** of the target database. Record the release SHA, actual revision(s),
`work.tasks` rows, and distinct `(enterprise_id, project_id)` pairs.

```sql
SELECT DISTINCT enterprise_id, project_id
FROM work.tasks
ORDER BY enterprise_id, project_id;
```

## 2. Prepare the reviewed mapping file

Create a JSON file (keep it under change control alongside the change ticket)
using `deploy/migrations/legacy_projects_mapping.example.json` as the template.
For every distinct legacy task project provide real values:

| Field | Requirement |
|---|---|
| `project_id` | The legacy `work.tasks.project_id` value (UUID) |
| `enterprise_id` | Must equal the task's `enterprise_id` |
| `team_id` | Existing **active** `iam.teams` row in that enterprise |
| `owner_user_id` | Existing **active** `iam.users` row in that enterprise; becomes project owner member and `created_by_user_id` |
| `name` | 1..200 chars |
| `description` | Optional string <= 2000 chars or `null` |
| `manager_agent_id`, `manager_agent_version_id` | Required UUIDs for the real manager Agent/version; do not invent placeholder ownership |
| `manager_binding_id` | Optional UUID; generated if omitted |

The mapping must cover **exactly** the orphan legacy task projects; missing or
extra entries are rejected. If real team, owner, or manager information is not
available, stop: do not run the import or force the FK; collect the missing
information first.

## 3. Validate on a restored copy

From the release root:

```bash
export KYFAB_LEGACY_PROJECT_MAP=/secure/path/legacy_projects_mapping.json
(cd apps/control-plane && uv run python ../../deploy/migrations/preflight_work_projects.py)
```

The preflight validates the mapping's coverage, active team/owner membership in
the same enterprise, and the single Alembic chain. It exits non-zero with a
clear reason for any gap. Preflight is read-only; it records no changes.

## 4. Upgrade

Stop writers and take a verified backup, then apply the standard gate command
with the mapping environment variable set (the preflight runs first, then
migration 0012 imports the mapped projects and creates the validated FK in one
transaction):

```bash
make control-migrate
(cd apps/control-plane && uv run alembic current)
```

Migration 0012 prints an audit line containing the mapping file path and its
SHA-256 digest, e.g.:

```text
legacy project mapping imported: 1 project(s); file=... sha256=...
```

Verify before resuming writes:

```sql
SELECT version_num FROM alembic_version;
SELECT count(*) FROM work.tasks;  -- unchanged from inventory
SELECT id, enterprise_id, team_id, created_by_user_id, name
FROM work.projects WHERE id IN (<legacy project ids>);
SELECT conname, convalidated FROM pg_constraint
WHERE conname = 'fk_work_tasks_project_id';
```

All original tasks, enterprise IDs and `project_id` values must be preserved,
each mapped project must have one `owner` member, and the FK must exist and be
validated. Then rerun preflight (it should report no pending FK) and reconcile
task counts. Roll back via the verified backup if any check fails.
