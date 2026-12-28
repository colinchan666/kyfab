"""Integration tests for C-02 projects and project members.

Runs against the local development PostgreSQL when
KYFAB_RUN_INTEGRATION=1. HTTP responses are validated against the
generated contract schemas; the task-state interactions use the C-01
service directly because task HTTP routes land with C-04.
"""

import asyncio
import json
import os
import uuid
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from tests.integration.test_work_commands import PermissiveGuard

from kyfab.api.app import create_app
from kyfab.api.dependencies import get_current_principal
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise, Team, TeamMembership, User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.models import AuditEvent, OutboxEvent
from kyfab.modules.work.models import (
    Project,
    ProjectMember,
    Task,
    TaskAcceptance,
    TaskExecutionAuthorization,
)
from kyfab.modules.work.projects import ProjectService
from kyfab.modules.work.service import TaskActor, TaskStateMachineService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires the local development services",
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[4]
SCHEMAS = REPO_ROOT / "packages" / "protocol" / "generated" / "json-schema"


def _assert_schema(name: str, value: Any) -> None:
    schema = json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(value, schema)


def _seed() -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        settings = Settings(environment="test", _env_file=None)
        database = create_database(settings)
        suffix = uuid.uuid4().hex[:10]
        try:
            async with database.session_factory() as session:
                enterprise = Enterprise(
                    id=new_id(),
                    name=f"Acme {suffix}",
                    slug=f"acme-{suffix}",
                    status="active",
                    settings={},
                )
                other_enterprise = Enterprise(
                    id=new_id(),
                    name=f"Other {suffix}",
                    slug=f"other-{suffix}",
                    status="active",
                    settings={},
                )
                session.add_all([enterprise, other_enterprise])

                def user(name: str, org: Enterprise) -> User:
                    return User(
                        id=new_id(),
                        enterprise_id=org.id,
                        oidc_issuer="https://idp.example.test",
                        oidc_subject=f"{name}-{suffix}",
                        email=f"{name}-{suffix}@acme.example",
                        display_name=name.title(),
                        enterprise_role="member",
                        status="active",
                    )

                owner = user("owner", enterprise)
                worker = user("worker", enterprise)
                cross_team = user("cross", enterprise)
                outsider = user("outsider", other_enterprise)
                session.add_all([owner, worker, cross_team, outsider])
                await session.flush()

                team = Team(
                    id=new_id(),
                    enterprise_id=enterprise.id,
                    name=f"Platform {suffix}",
                    slug=f"platform-{suffix}",
                    status="active",
                )
                other_team = Team(
                    id=new_id(),
                    enterprise_id=enterprise.id,
                    name=f"Other {suffix}",
                    slug=f"other-{suffix}",
                    status="active",
                )
                session.add_all([team, other_team])
                await session.flush()
                session.add_all(
                    [
                        TeamMembership(
                            id=new_id(),
                            enterprise_id=enterprise.id,
                            team_id=team.id,
                            user_id=owner.id,
                            role="owner",
                        ),
                        TeamMembership(
                            id=new_id(),
                            enterprise_id=enterprise.id,
                            team_id=team.id,
                            user_id=worker.id,
                            role="member",
                        ),
                        TeamMembership(
                            id=new_id(),
                            enterprise_id=enterprise.id,
                            team_id=other_team.id,
                            user_id=cross_team.id,
                            role="owner",
                        ),
                    ]
                )
                await session.commit()
                return {
                    "settings": settings,
                    "suffix": suffix,
                    "enterprise_id": enterprise.id,
                    "other_enterprise_id": other_enterprise.id,
                    "enterprise_slug": enterprise.slug,
                    "other_enterprise_slug": other_enterprise.slug,
                    "team_id": team.id,
                    "owner_id": owner.id,
                    "worker_id": worker.id,
                    "cross_team_id": cross_team.id,
                    "outsider_id": outsider.id,
                    "owner_email": owner.email,
                    "worker_email": worker.email,
                    "cross_team_email": cross_team.email,
                    "outsider_email": outsider.email,
                }
        finally:
            await database.dispose()

    return asyncio.run(run())


def _cleanup(data: dict[str, Any]) -> None:
    async def run() -> None:
        database = create_database(data["settings"])
        try:
            async with database.session_factory() as session:
                await session.execute(
                    delete(OutboxEvent).where(OutboxEvent.enterprise_id == data["enterprise_id"])
                )
                await session.execute(
                    delete(ProjectMember).where(
                        ProjectMember.enterprise_id == data["enterprise_id"]
                    )
                )
                await session.execute(
                    delete(Project).where(Project.enterprise_id == data["enterprise_id"])
                )
                await session.execute(
                    delete(TeamMembership).where(
                        TeamMembership.enterprise_id == data["enterprise_id"]
                    )
                )
                await session.execute(
                    delete(Team).where(Team.enterprise_id == data["enterprise_id"])
                )
                await session.execute(
                    delete(User).where(User.enterprise_id == data["enterprise_id"])
                )
                await session.execute(
                    delete(Enterprise).where(
                        Enterprise.id.in_([data["enterprise_id"], data["other_enterprise_id"]])
                    )
                )
                await session.commit()
        finally:
            await database.dispose()

    asyncio.run(run())


def _principal(data: dict[str, Any], who: str) -> AuthPrincipal:
    role = "member"
    if who == "owner":
        role = "owner"
    enterprise_id = data["enterprise_id"]
    enterprise_slug = data["enterprise_slug"]
    email = data[f"{who}_email"] if f"{who}_email" in data else data["owner_email"]
    if who == "outsider":
        enterprise_id = data["other_enterprise_id"]
        enterprise_slug = data["other_enterprise_slug"]
    return AuthPrincipal(
        session_id=f"test-session-{who}",
        user_id=data[f"{who}_id"],
        enterprise_id=enterprise_id,
        enterprise_role=role,
        email=email,
        display_name=who.title(),
        enterprise_name="Test Enterprise",
        enterprise_slug=enterprise_slug,
    )


def test_project_lifecycle_membership_and_isolation() -> None:
    data = _seed()
    app = create_app(data["settings"])
    holder: dict[str, AuthPrincipal] = {}
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(who: str) -> None:
        holder["principal"] = _principal(data, who)

    suffix = data["suffix"]
    team_id = data["team_id"]
    try:
        with TestClient(app) as client:
            # --- creation --------------------------------------------------
            act("owner")
            create_headers = {"Idempotency-Key": f"project-create-{suffix}"}
            create_payload = {
                "name": "Payment Consolidation",
                "description": "Consolidate payment providers",
                "manager_agent_id": str(new_id()),
                "manager_agent_version_id": str(new_id()),
                "settings": {"offer_ttl_seconds": 7200},
            }
            created = client.post(
                f"/api/v1/teams/{team_id}/projects",
                headers=create_headers,
                json=create_payload,
            )
            assert created.status_code == 201, created.text
            _assert_schema("ProjectCreateResponse", created.json())
            project = created.json()["project"]
            project_id = project["id"]
            assert project["name"] == "Payment Consolidation"
            assert project["status"] == "active"
            assert project["settings"]["offer_ttl_seconds"] == 7200
            assert created.json()["manager_binding_id"]
            assert created.json()["membership"]["role"] == "owner"
            assert created.json()["membership"]["user_id"] == data["owner_id"]

            replay = client.post(
                f"/api/v1/teams/{team_id}/projects",
                headers=create_headers,
                json=create_payload,
            )
            assert replay.status_code == 201
            assert replay.json() == created.json()
            conflict = client.post(
                f"/api/v1/teams/{team_id}/projects",
                headers=create_headers,
                json={**create_payload, "name": "Different"},
            )
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "idempotency_conflict"

            # Non-team members cannot create projects in this team.
            act("cross_team")
            denied_create = client.post(
                f"/api/v1/teams/{team_id}/projects",
                headers={"Idempotency-Key": f"project-cross-{suffix}"},
                json=create_payload,
            )
            assert denied_create.status_code == 403

            # Cross-enterprise teams resolve to 404.
            act("outsider")
            hidden_create = client.post(
                f"/api/v1/teams/{team_id}/projects",
                headers={"Idempotency-Key": f"project-outsider-{suffix}"},
                json=create_payload,
            )
            assert hidden_create.status_code == 404

            # --- reads and membership --------------------------------------
            act("owner")
            detail = client.get(f"/api/v1/projects/{project_id}")
            assert detail.status_code == 200, detail.text
            _assert_schema("Project", detail.json())
            assert detail.json() == project

            act("worker")
            non_member = client.get(f"/api/v1/projects/{project_id}")
            assert non_member.status_code == 403

            act("outsider")
            hidden = client.get(f"/api/v1/projects/{project_id}")
            assert hidden.status_code == 404

            # Cross-team members are added explicitly.
            act("owner")
            add_headers = {"Idempotency-Key": f"member-add-{suffix}"}
            added = client.post(
                f"/api/v1/projects/{project_id}/members",
                headers=add_headers,
                json={"user_id": data["cross_team_id"], "role": "member"},
            )
            assert added.status_code == 201, added.text
            _assert_schema("ProjectMember", added.json())
            assert added.json()["role"] == "member"
            assert added.json()["user"]["id"] == data["cross_team_id"]

            duplicate = client.post(
                f"/api/v1/projects/{project_id}/members",
                headers={"Idempotency-Key": f"member-dup-{suffix}"},
                json={"user_id": data["cross_team_id"]},
            )
            assert duplicate.status_code == 409

            outsider_add = client.post(
                f"/api/v1/projects/{project_id}/members",
                headers={"Idempotency-Key": f"member-out-{suffix}"},
                json={"user_id": data["outsider_id"]},
            )
            assert outsider_add.status_code == 404

            act("cross_team")
            member_read = client.get(f"/api/v1/projects/{project_id}")
            assert member_read.status_code == 200
            members = client.get(f"/api/v1/projects/{project_id}/members")
            assert members.status_code == 200, members.text
            _assert_schema("ProjectMemberListResponse", members.json())
            assert {item["user_id"] for item in members.json()["items"]} == {
                data["owner_id"],
                data["cross_team_id"],
            }

            # Members cannot manage the project.
            denied_update = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"project-member-patch-{suffix}"},
                json={"name": "Nope"},
            )
            assert denied_update.status_code == 403
            denied_members = client.get(f"/api/v1/projects/{project_id}/audit-events")
            assert denied_members.status_code == 403

            # --- update and archive ----------------------------------------
            act("owner")
            updated = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"project-patch-{suffix}"},
                json={"name": "Payments v2", "settings": {"max_active_worker_runs": 1}},
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["name"] == "Payments v2"
            assert updated.json()["settings"]["max_active_worker_runs"] == 1

            # Explicit null clears description; omitted field leaves it alone.
            still_set = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"project-desc-keep-{suffix}"},
                json={"name": "Payments v3"},
            )
            assert still_set.status_code == 200
            assert still_set.json()["description"] == "Consolidate payment providers"

            cleared = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"project-desc-clear-{suffix}"},
                json={"description": None},
            )
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["description"] is None

            # --- roles and the last-owner/admin guard (while active) -------
            promoted = client.patch(
                f"/api/v1/projects/{project_id}/members/{data['cross_team_id']}",
                headers={"Idempotency-Key": f"member-promote-{suffix}"},
                json={"role": "admin"},
            )
            assert promoted.status_code == 200, promoted.text
            assert promoted.json()["role"] == "admin"

            demoted = client.patch(
                f"/api/v1/projects/{project_id}/members/{data['owner_id']}",
                headers={"Idempotency-Key": f"member-demote-{suffix}"},
                json={"role": "member"},
            )
            assert demoted.status_code == 200  # cross_team admin remains

            act("cross_team")
            demote_all = client.patch(
                f"/api/v1/projects/{project_id}/members/{data['owner_id']}",
                headers={"Idempotency-Key": f"member-demote-2-{suffix}"},
                json={"role": "viewer"},
            )
            assert demote_all.status_code == 200

            remove_last = client.delete(
                f"/api/v1/projects/{project_id}/members/{data['cross_team_id']}",
                headers={"Idempotency-Key": f"member-remove-last-{suffix}"},
            )
            assert remove_last.status_code == 409
            assert remove_last.json()["error"]["code"] == "state_conflict"

            # --- archive and archived lock ----------------------------------
            archived = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"project-archive-{suffix}"},
                json={"status": "archived"},
            )
            assert archived.status_code == 200, archived.text
            assert archived.json()["status"] == "archived"

            # Archiving is one-way (M-5): archived -> active is rejected.
            reactivate = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"project-reactivate-{suffix}"},
                json={"status": "active"},
            )
            assert reactivate.status_code == 409
            assert reactivate.json()["error"]["code"] == "state_conflict"

            # Same-status no-op is allowed.
            still_archived = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"project-rearchive-{suffix}"},
                json={"status": "archived"},
            )
            assert still_archived.status_code == 200
            assert still_archived.json()["status"] == "archived"

            # Archived projects lock settings and member management, keep name.
            settings_locked = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"archived-settings-{suffix}"},
                json={"settings": {"offer_ttl_seconds": 60}},
            )
            assert settings_locked.status_code == 409

            member_ops = [
                client.post(
                    f"/api/v1/projects/{project_id}/members",
                    headers={"Idempotency-Key": f"archived-add-{suffix}"},
                    json={"user_id": data["worker_id"]},
                ),
                client.patch(
                    f"/api/v1/projects/{project_id}/members/{data['owner_id']}",
                    headers={"Idempotency-Key": f"archived-role-{suffix}"},
                    json={"role": "member"},
                ),
                client.delete(
                    f"/api/v1/projects/{project_id}/members/{data['owner_id']}",
                    headers={"Idempotency-Key": f"archived-del-{suffix}"},
                ),
            ]
            assert [r.status_code for r in member_ops] == [409, 409, 409]

            rename_archived = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"archived-rename-{suffix}"},
                json={"name": "Payments (archived)"},
            )
            assert rename_archived.status_code == 200
            assert rename_archived.json()["name"] == "Payments (archived)"

            audit = client.get(f"/api/v1/projects/{project_id}/audit-events")
            assert audit.status_code == 200, audit.text
            _assert_schema("AuditEventListResponse", audit.json())
            actions = {item["action"] for item in audit.json()["items"]}
            assert "project.created" in actions
            assert "project.member.added" in actions
            assert "project.member.removed" not in actions
            assert "project.archived" in actions
    finally:
        _cleanup(data)


def test_member_removal_releases_offers_and_blocks_responsibility() -> None:
    data = _seed()
    settings = data["settings"]
    app = create_app(settings)
    holder: dict[str, AuthPrincipal] = {}
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(who: str) -> None:
        holder["principal"] = _principal(data, who)

    suffix = data["suffix"]

    async def _seed_project_with_task() -> dict[str, Any]:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                project = Project(
                    id=new_id(),
                    enterprise_id=data["enterprise_id"],
                    team_id=data["team_id"],
                    name="Removal cascade",
                    status="active",
                    settings={},
                    created_by_user_id=data["owner_id"],
                    manager_agent_id=new_id(),
                    manager_agent_version_id=new_id(),
                    manager_binding_id=new_id(),
                )
                session.add(project)
                await session.flush()
                session.add_all(
                    [
                        ProjectMember(
                            id=new_id(),
                            enterprise_id=data["enterprise_id"],
                            project_id=project.id,
                            user_id=data["owner_id"],
                            role="owner",
                        ),
                        ProjectMember(
                            id=new_id(),
                            enterprise_id=data["enterprise_id"],
                            project_id=project.id,
                            user_id=data["worker_id"],
                            role="member",
                        ),
                    ]
                )
                await session.commit()

                service = TaskStateMachineService(session, PermissiveGuard())
                human = TaskActor(type="user", id=data["owner_id"])
                offered_task = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=project.id,
                    title="Offered to worker",
                    human_owner_id=data["owner_id"],
                    created_by=human,
                )
                await session.commit()
                offered_task_id = offered_task.id
                await service.offer_task(
                    task_id=offered_task_id,
                    expected_version=1,
                    actor=human,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
                await session.commit()
                owned_task = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=project.id,
                    title="Owned by worker",
                    human_owner_id=data["worker_id"],
                    created_by=human,
                )
                await session.commit()
                return {
                    "project_id": project.id,
                    "offered_task_id": offered_task_id,
                    "owned_task_id": owned_task.id,
                }
        finally:
            await database.dispose()

    ids = asyncio.run(_seed_project_with_task())
    try:
        with TestClient(app) as client:
            # The worker owns an active task: removal is blocked.
            act("owner")
            blocked = client.delete(
                f"/api/v1/projects/{ids['project_id']}/members/{data['worker_id']}",
                headers={"Idempotency-Key": f"member-blocked-{suffix}"},
            )
            assert blocked.status_code == 409
            assert blocked.json()["error"]["code"] == "state_conflict"
            assert blocked.json()["error"]["details"]["tasks"] >= 1

        async def _release_owner() -> None:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    task = await session.scalar(select(Task).where(Task.id == ids["owned_task_id"]))
                    assert task is not None
                    service = TaskStateMachineService(session, PermissiveGuard())
                    await service.cancel_task(
                        task_id=task.id,
                        expected_version=task.state_version,
                        actor=TaskActor(type="user", id=data["owner_id"]),
                        reason="Cleanup for removal",
                    )
                    await session.commit()
            finally:
                await database.dispose()

        asyncio.run(_release_owner())

        with TestClient(app) as client:
            # Only the offer remains: removal releases it back to open.
            act("owner")
            removed = client.delete(
                f"/api/v1/projects/{ids['project_id']}/members/{data['worker_id']}",
                headers={"Idempotency-Key": f"member-remove-{suffix}"},
            )
            assert removed.status_code == 204, removed.text

        async def _verify() -> None:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    task = await session.scalar(
                        select(Task).where(Task.id == ids["offered_task_id"])
                    )
                    assert task is not None
                    assert task.status == "open"
                    assert task.assignee_id is None
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task.id)
                    )
                    assert acceptance is not None
                    assert acceptance.status == "declined"
                    assert acceptance.declined_at is not None
                    assert "membership removal" in (acceptance.reason or "")
                    events = list(
                        await session.scalars(
                            select(OutboxEvent)
                            .where(OutboxEvent.aggregate_id == task.id)
                            .order_by(OutboxEvent.occurred_at)
                        )
                    )
                    assert events[-1].type == "task.acceptance_declined"
                    audit_rows = list(
                        await session.scalars(
                            select(AuditEvent).where(
                                AuditEvent.action == "task.offer_released",
                                AuditEvent.resource_id == task.id,
                            )
                        )
                    )
                    # Attributed to the admin performing removal, not the removed member.
                    assert [row.actor_id for row in audit_rows] == [data["owner_id"]]
                    membership = await session.scalar(
                        select(ProjectMember).where(
                            ProjectMember.project_id == ids["project_id"],
                            ProjectMember.user_id == data["worker_id"],
                        )
                    )
                    assert membership is None
            finally:
                await database.dispose()

        asyncio.run(_verify())
    finally:
        _cleanup(data)


def test_remove_member_racing_accept_never_loses_updates() -> None:
    """remove_member and accept_task on the offered task stay consistent."""

    data = _seed()
    settings = data["settings"]

    async def _setup() -> tuple[str, str]:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                project = Project(
                    id=new_id(),
                    enterprise_id=data["enterprise_id"],
                    team_id=data["team_id"],
                    name="Race removal",
                    status="active",
                    settings={},
                    created_by_user_id=data["owner_id"],
                    manager_agent_id=new_id(),
                    manager_agent_version_id=new_id(),
                    manager_binding_id=new_id(),
                )
                session.add(project)
                await session.flush()
                session.add_all(
                    [
                        ProjectMember(
                            id=new_id(),
                            enterprise_id=data["enterprise_id"],
                            project_id=project.id,
                            user_id=data["owner_id"],
                            role="owner",
                        ),
                        ProjectMember(
                            id=new_id(),
                            enterprise_id=data["enterprise_id"],
                            project_id=project.id,
                            user_id=data["worker_id"],
                            role="member",
                        ),
                    ]
                )
                await session.commit()
                service = TaskStateMachineService(session, PermissiveGuard())
                human = TaskActor(type="user", id=data["owner_id"])
                task = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=project.id,
                    title="Offer race",
                    human_owner_id=data["owner_id"],
                    created_by=human,
                )
                await session.commit()
                await service.offer_task(
                    task_id=task.id,
                    expected_version=1,
                    actor=human,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
                await session.commit()
                return project.id, task.id
        finally:
            await database.dispose()

    project_id, task_id = asyncio.run(_setup())
    worker_id = data["worker_id"]

    async def _race() -> list[object]:
        database = create_database(settings)
        try:

            async def _remove() -> object:
                async with database.session_factory() as session:
                    try:
                        owner_principal = AuthPrincipal(
                            session_id="race-remove",
                            user_id=data["owner_id"],
                            enterprise_id=data["enterprise_id"],
                            enterprise_role="owner",
                            email=data["owner_email"],
                            display_name="Owner",
                            enterprise_name="Acme",
                            enterprise_slug=data["enterprise_slug"],
                        )
                        await ProjectService(session).remove_member(
                            principal=owner_principal,
                            project_id=project_id,
                            user_id=worker_id,
                        )
                        await session.commit()
                        return None
                    except Exception as exc:  # noqa: BLE001 - collected and asserted below
                        await session.rollback()
                        return exc

            async def _accept() -> object:
                async with database.session_factory() as session:
                    try:
                        await TaskStateMachineService(session, PermissiveGuard()).accept_task(
                            task_id=task_id,
                            expected_version=2,
                            actor=TaskActor(type="user", id=worker_id),
                        )
                        await session.commit()
                        return None
                    except Exception as exc:  # noqa: BLE001
                        await session.rollback()
                        return exc

            results = await asyncio.wait_for(asyncio.gather(_remove(), _accept()), timeout=15)
            assert all(r is None or isinstance(r, Exception) for r in results)
            return list(results)
        finally:
            await database.dispose()

    try:
        asyncio.run(_race())
        # Never silent corruption: either removal won (member gone, offer
        # released) or accept won (task accepted, removal rejected).

        async def _verify() -> None:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    task = await session.scalar(select(Task).where(Task.id == task_id))
                    assert task is not None
                    membership = await session.scalar(
                        select(ProjectMember).where(
                            ProjectMember.project_id == project_id,
                            ProjectMember.user_id == worker_id,
                        )
                    )
                    events = list(
                        await session.scalars(
                            select(OutboxEvent)
                            .where(OutboxEvent.aggregate_id == task_id)
                            .order_by(OutboxEvent.occurred_at)
                        )
                    )
                    versions = [event.payload["state_version"] for event in events]
                    assert versions == sorted(versions)
                    assert len(versions) == len(set(versions)), versions
                    assert versions == list(range(2, task.state_version + 1)), versions
                    if membership is None:
                        # Removal won: the offer was released, not accepted.
                        assert task.status == "open"
                        assert task.assignee_id is None
                    else:
                        # Membership survived: the accept landed.
                        assert task.status == "accepted"
                        assert task.assignee_id == worker_id
            finally:
                await database.dispose()

        asyncio.run(_verify())
    finally:
        _cleanup(data)


def test_archive_cancels_tasks_and_revokes_authorizations() -> None:
    """Archiving a project cancels active tasks and revokes pending approvals."""

    data = _seed()
    settings = data["settings"]
    app = create_app(settings)
    holder: dict[str, AuthPrincipal] = {}
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]
    suffix = data["suffix"]

    async def _setup() -> tuple[str, str, str]:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                project = Project(
                    id=new_id(),
                    enterprise_id=data["enterprise_id"],
                    team_id=data["team_id"],
                    name="Archive cascade",
                    status="active",
                    settings={},
                    created_by_user_id=data["owner_id"],
                    manager_agent_id=new_id(),
                    manager_agent_version_id=new_id(),
                    manager_binding_id=new_id(),
                )
                session.add(project)
                await session.flush()
                session.add(
                    ProjectMember(
                        id=new_id(),
                        enterprise_id=data["enterprise_id"],
                        project_id=project.id,
                        user_id=data["owner_id"],
                        role="owner",
                    )
                )
                await session.commit()
                service = TaskStateMachineService(session, PermissiveGuard())
                human = TaskActor(type="user", id=data["owner_id"])
                agent = TaskActor(type="agent", id=new_id())

                task_a = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=project.id,
                    title="Offered task",
                    human_owner_id=data["owner_id"],
                    created_by=human,
                )
                task_b = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=project.id,
                    title="Pending authorization task",
                    human_owner_id=data["owner_id"],
                    created_by=human,
                )
                await session.commit()

                await service.offer_task(
                    task_id=task_a.id,
                    expected_version=1,
                    actor=human,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
                await service.offer_task(
                    task_id=task_b.id,
                    expected_version=1,
                    actor=human,
                    assignee_type="agent",
                    assignee_id=agent.id,
                )
                await session.commit()
                # Agent accept lands in pending_authorization with a pending row.
                await service.accept_task(task_id=task_b.id, expected_version=2, actor=agent)
                await session.commit()
                return project.id, task_a.id, task_b.id
        finally:
            await database.dispose()

    project_id, task_a_id, task_b_id = asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            holder["principal"] = _principal(data, "owner")
            resp = client.patch(
                f"/api/v1/projects/{project_id}",
                headers={"Idempotency-Key": f"archive-cascade-{suffix}"},
                json={"status": "archived"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "archived"

        async def _verify() -> None:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    for task_id in (task_a_id, task_b_id):
                        task = await session.scalar(select(Task).where(Task.id == task_id))
                        assert task is not None
                        assert task.status == "cancelled"
                        assert task.assignee_id is None
                    offered_acceptances = list(
                        await session.scalars(
                            select(TaskAcceptance).where(
                                TaskAcceptance.task_id.in_((task_a_id, task_b_id)),
                                TaskAcceptance.status.in_(["offered", "accepted"]),
                            )
                        )
                    )
                    assert offered_acceptances == []
                    authorizations = list(
                        await session.scalars(
                            select(TaskExecutionAuthorization).where(
                                TaskExecutionAuthorization.project_id == project_id,
                                TaskExecutionAuthorization.status.in_(["pending", "approved"]),
                            )
                        )
                    )
                    assert authorizations == []
                    events = list(
                        await session.scalars(
                            select(OutboxEvent).where(
                                OutboxEvent.aggregate_id.in_((task_a_id, task_b_id)),
                                OutboxEvent.type == "task.cancelled",
                            )
                        )
                    )
                    assert len(events) == 2
            finally:
                await database.dispose()

        asyncio.run(_verify())
    finally:
        _cleanup(data)
