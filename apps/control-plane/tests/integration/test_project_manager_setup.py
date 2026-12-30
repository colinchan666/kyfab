"""Integration tests for C-03 project creation, manager binding, and TTL settings.

Runs against local PostgreSQL when KYFAB_RUN_INTEGRATION=1. Binding rows are
owned by B (B-03, not yet on main), so tests inject FakeManagerBindingPort
while all C-owned project/member/task/audit/idempotency rows use real Postgres.
"""

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text
from tests.integration.test_work_commands import PermissiveGuard
from tests.manager_binding_fake import FakeManagerBindingPort

from kyfab.api.app import create_app
from kyfab.api.dependencies import get_current_principal
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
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

SCHEMAS = (
    Path(__file__).resolve().parents[4] / "packages" / "protocol" / "generated" / "json-schema"
)


def _assert_schema(name: str, value: Any) -> None:
    schema = json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(value, schema)


def _principal(data: dict[str, Any], who: str) -> AuthPrincipal:
    return AuthPrincipal(
        session_id=f"session-{who}",
        user_id=data[f"{who}_id"],
        enterprise_id=data["enterprise_id"],
        enterprise_role="owner" if who == "admin1" else "member",
        email=data[f"{who}_email"],
        display_name=who,
        enterprise_name="Acme",
        enterprise_slug=data["enterprise_slug"],
    )


def _seed() -> tuple[Settings, dict[str, Any]]:
    async def run() -> tuple[Settings, dict[str, Any]]:
        settings = Settings(environment="test", _env_file=None)
        database = create_database(settings)
        suffix = uuid.uuid4().hex[:10]
        try:
            async with database.session_factory() as session:
                ent = Enterprise(
                    id=new_id(),
                    name=f"Setup Ent {suffix}",
                    slug=f"setup-ent-{suffix}",
                    status="active",
                    settings={},
                )
                session.add(ent)
                await session.flush()

                def mk_user(tag: str) -> User:
                    return User(
                        id=new_id(),
                        enterprise_id=ent.id,
                        oidc_issuer="https://idp.example.test",
                        oidc_subject=f"{tag}-{suffix}",
                        email=f"{tag}-{suffix}@acme.example",
                        display_name=tag,
                        enterprise_role="member",
                        status="active",
                    )

                admin1, admin2, member = mk_user("a1"), mk_user("a2"), mk_user("m1")
                session.add_all([admin1, admin2, member])
                await session.flush()
                team = Team(
                    id=new_id(),
                    enterprise_id=ent.id,
                    name="Setup team",
                    slug=f"setup-team-{suffix}",
                    status="active",
                )
                session.add(team)
                await session.flush()
                for user, role in ((admin1, "owner"), (admin2, "member"), (member, "member")):
                    session.add(
                        TeamMembership(
                            id=new_id(),
                            enterprise_id=ent.id,
                            team_id=team.id,
                            user_id=user.id,
                            role=role,
                        )
                    )
                await session.commit()
                data: dict[str, Any] = {
                    "enterprise_id": ent.id,
                    "enterprise_slug": ent.slug,
                    "team_id": team.id,
                }
                for tag, user in (("admin1", admin1), ("admin2", admin2), ("member", member)):
                    data[f"{tag}_id"] = user.id
                    data[f"{tag}_email"] = user.email
        finally:
            await database.dispose()
        return settings, data

    return asyncio.run(run())


def _cleanup(settings: Settings, data: dict[str, Any]) -> None:
    async def run() -> None:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                ent_id = data["enterprise_id"]
                await session.execute(
                    text("DELETE FROM platform.idempotency_keys WHERE enterprise_id = :e"),
                    {"e": ent_id},
                )
                for model in (
                    OutboxEvent,
                    AuditEvent,
                    TaskExecutionAuthorization,
                    TaskAcceptance,
                    Task,
                    ProjectMember,
                    Project,
                    TeamMembership,
                    Team,
                    User,
                ):
                    await session.execute(delete(model).where(model.enterprise_id == ent_id))
                await session.execute(delete(Enterprise).where(Enterprise.id == ent_id))
                await session.commit()
        finally:
            await database.dispose()

    asyncio.run(run())


def _fake_with_agents(
    data: dict[str, Any],
    *owners: tuple[str, str],
) -> tuple[FakeManagerBindingPort, dict[str, tuple[str, str]]]:
    """owners: (agent_key, owner_tag) pairs; returns port and {key: (agent_id, version_id)}."""

    fake = FakeManagerBindingPort()
    result: dict[str, tuple[str, str]] = {}
    for key, owner_tag in owners:
        agent_id, version_id = new_id(), new_id()
        fake.add_agent(
            agent_id,
            owner_user_id=data[f"{owner_tag}_id"],
            active_version_id=version_id,
        )
        result[key] = (agent_id, version_id)
    return fake, result


async def _create_svc_project(
    settings: Settings,
    data: dict[str, Any],
    fake: FakeManagerBindingPort,
    principal: AuthPrincipal,
    name: str,
    agent_pair: tuple[str, str],
    settings_dict: dict[str, Any] | None = None,
) -> str:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            project, _ = await ProjectService(session, binding_port=fake).create_project(
                principal=principal,
                team_id=data["team_id"],
                name=name,
                description=None,
                settings=settings_dict or {},
                manager_agent_id=agent_pair[0],
                manager_agent_version_id=agent_pair[1],
            )
            await session.commit()
            return project.id
    finally:
        await database.dispose()


def test_create_project_atomic_binding_and_rollback_on_invalid_agent() -> None:
    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("a1", "admin1"), ("other", "admin2"))
    admin1 = _principal(data, "admin1")
    try:
        pid = asyncio.run(
            _create_svc_project(
                settings,
                data,
                fake,
                admin1,
                "Bound project",
                agents["a1"],
                {"offer_ttl_seconds": 120},
            )
        )
        assert fake.active_count(pid) == 1
        binding = asyncio.run(
            fake.get_active_manager(
                None,  # type: ignore[arg-type]
                enterprise_id=data["enterprise_id"],
                project_id=pid,
            )
        )
        assert binding is not None

        async def verify_bound() -> tuple[Project, int]:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    project = await session.get(Project, pid)
                    assert project is not None
                    audit_count = await session.scalar(
                        select(func.count())
                        .select_from(AuditEvent)
                        .where(AuditEvent.project_id == pid)
                    )
                    return project, int(audit_count or 0)
            finally:
                await database.dispose()

        project, audit_count = asyncio.run(verify_bound())
        assert project.manager_binding_id == binding.id  # adopts reserved PK
        assert project.manager_agent_id == agents["a1"][0]
        assert binding.owner_user_id == data["admin1_id"]
        assert audit_count == 1

        async def expect_failure(pair: tuple[str, str], code: str, name: str) -> None:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await ProjectService(session, binding_port=fake).create_project(
                            principal=admin1,
                            team_id=data["team_id"],
                            name=name,
                            description=None,
                            settings={},
                            manager_agent_id=pair[0],
                            manager_agent_version_id=pair[1],
                        )
                    assert err.value.code == code
                    await session.rollback()
            finally:
                await database.dispose()

            check = create_database(settings)
            try:
                async with check.session_factory() as session:
                    count = await session.scalar(
                        select(func.count()).select_from(Project).where(Project.name == name)
                    )
                    assert count == 0, f"rolled-back project {name} must not persist"
            finally:
                await check.dispose()

        asyncio.run(expect_failure(agents["other"], "forbidden", "Foreign manager project"))
        assert fake.active_count(pid) == 1

        # Inactive version also rolls back cleanly.
        inactive_pair = (agents["a1"][0], new_id())
        fake.add_agent(
            agents["a1"][0],
            owner_user_id=data["admin1_id"],
            active_version_id=agents["a1"][1],
            extra_version_ids=(inactive_pair[1],),
        )
        asyncio.run(expect_failure(inactive_pair, "state_conflict", "Stale version project"))
    finally:
        _cleanup(settings, data)


def test_replace_manager_atomic_concurrent_and_http_contract_idempotency() -> None:
    settings, data = _seed()
    fake, agents = _fake_with_agents(
        data,
        ("a1", "admin1"),
        ("a2", "admin1"),
        ("a3", "admin2"),
        ("a4", "admin2"),
    )
    admin1 = _principal(data, "admin1")
    admin2 = _principal(data, "admin2")
    pid = asyncio.run(
        _create_svc_project(settings, data, fake, admin1, "Replace target", agents["a1"])
    )

    async def read_project() -> Project:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                p = await session.get(Project, pid)
                assert p is not None
                return p
        finally:
            await database.dispose()

    try:
        # Non-admin member cannot replace manager.
        async def member_replace_denied() -> None:
            database = create_database(settings)
            try:
                member_principal = _principal(data, "member")
                async with database.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await ProjectService(session, binding_port=fake).replace_manager_agent(
                            principal=member_principal,
                            project_id=pid,
                            agent_id=agents["a2"][0],
                            agent_version_id=agents["a2"][1],
                        )
                    assert err.value.code == "forbidden"
                    await session.rollback()
            finally:
                await database.dispose()

        # Add member and admin2 as project members first.
        asyncio.run(
            _add_project_member(settings, pid, data["member_id"], "member", data["admin1_id"])
        )
        asyncio.run(
            _add_project_member(settings, pid, data["admin2_id"], "admin", data["admin1_id"])
        )
        asyncio.run(member_replace_denied())

        # Invalid replace (another user's agent) leaves old manager active & project unchanged.
        before = asyncio.run(read_project())

        async def bad_replace() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await ProjectService(session, binding_port=fake).replace_manager_agent(
                            principal=admin1,
                            project_id=pid,
                            agent_id=agents["a3"][0],
                            agent_version_id=agents["a3"][1],
                        )
                    assert err.value.code == "forbidden"
                    await session.rollback()
            finally:
                await db.dispose()

        asyncio.run(bad_replace())
        after_bad = asyncio.run(read_project())
        assert after_bad.manager_binding_id == before.manager_binding_id
        assert after_bad.state_version == before.state_version
        assert fake.active_count(pid) == 1

        # Two concurrent replaces by two admins serialize on project row lock.
        async def concurrent_replace() -> None:
            async def one(principal: AuthPrincipal, pair: tuple[str, str]) -> None:
                db = create_database(settings)
                try:
                    async with db.session_factory() as session:
                        await ProjectService(session, binding_port=fake).replace_manager_agent(
                            principal=principal,
                            project_id=pid,
                            agent_id=pair[0],
                            agent_version_id=pair[1],
                        )
                        await session.commit()
                finally:
                    await db.dispose()

            await asyncio.gather(
                one(admin1, agents["a2"]),
                one(admin2, agents["a4"]),
            )

        asyncio.run(concurrent_replace())
        current = asyncio.run(read_project())
        assert current.state_version == before.state_version + 2
        assert fake.active_count(pid) == 1
        active_ids = [
            b.id for b in fake.bindings.values() if b.project_id == pid and b.status == "active"
        ]
        assert active_ids == [current.manager_binding_id]

        # HTTP endpoint via app.state binding port: 200 schema + idempotent replay + 503 fallback.
        app = create_app(settings)
        app.state.manager_binding_port = fake
        holder: dict[str, AuthPrincipal] = {"principal": admin1}
        app.dependency_overrides[get_current_principal] = lambda: holder["principal"]
        with TestClient(app) as client:
            pair = agents["a2"] if current.manager_agent_id != agents["a2"][0] else agents["a1"]
            headers = {"Idempotency-Key": f"replace-{pid}"}
            payload = {"agent_id": pair[0], "agent_version_id": pair[1]}
            resp = client.put(
                f"/api/v1/projects/{pid}/manager-agent", headers=headers, json=payload
            )
            assert resp.status_code == 200, resp.text
            _assert_schema("ProjectAgentBinding", resp.json())
            assert resp.json()["role"] == "manager"
            assert resp.json()["owner_user_id"] == data["admin1_id"]
            replay = client.put(
                f"/api/v1/projects/{pid}/manager-agent", headers=headers, json=payload
            )
            assert replay.status_code == 200
            assert replay.json() == resp.json()
            assert fake.active_count(pid) == 1

        # Without a configured port, both create and replace fail closed with 503.
        bare_app = create_app(settings)
        bare_app.dependency_overrides[get_current_principal] = lambda: holder["principal"]
        with TestClient(bare_app) as bare_client:
            resp = bare_client.put(
                f"/api/v1/projects/{pid}/manager-agent",
                headers={"Idempotency-Key": f"replace-bare-{pid}"},
                json=payload,
            )
            assert resp.status_code == 503, resp.text
            resp_post = bare_client.post(
                f"/api/v1/teams/{data['team_id']}/projects",
                json={
                    "name": "Must not exist unbound",
                    "description": "fail-closed check",
                    "manager_agent_id": agents["a2"][0],
                    "manager_agent_version_id": agents["a2"][1],
                },
                headers={"Idempotency-Key": f"create-bare-{pid}"},
            )
            assert resp_post.status_code == 503, resp_post.text
            assert resp_post.json()["error"]["code"] == "dependency_unavailable"

        # Direct service create without port also fails closed.
        async def direct_create_no_port() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await ProjectService(session).create_project(
                            principal=admin1,
                            team_id=data["team_id"],
                            name="Service no port",
                            description=None,
                            settings={},
                            manager_agent_id=agents["a2"][0],
                            manager_agent_version_id=agents["a2"][1],
                        )
                    assert err.value.code == "dependency_unavailable"
                    await session.rollback()
            finally:
                await db.dispose()

        asyncio.run(direct_create_no_port())

        # Archived project rejects manager replacement with 409.
        async def archive_then_replace() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    p = await session.get(Project, pid)
                    assert p is not None
                    await ProjectService(session, binding_port=fake).update_project(
                        principal=admin1,
                        project_id=pid,
                        expected_version=p.state_version,
                        status="archived",
                    )
                    await session.commit()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await ProjectService(session, binding_port=fake).replace_manager_agent(
                            principal=admin1,
                            project_id=pid,
                            agent_id=agents["a1"][0],
                            agent_version_id=agents["a1"][1],
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
            finally:
                await db.dispose()

        asyncio.run(archive_then_replace())
    finally:
        _cleanup(settings, data)


async def _add_project_member(
    settings: Settings, project_id: str, user_id: str, role: str, by_user_id: str
) -> None:
    db = create_database(settings)
    try:
        async with db.session_factory() as session:
            admin = await session.get(User, by_user_id)
            assert admin is not None
            principal = AuthPrincipal(
                session_id="seed",
                user_id=admin.id,
                enterprise_id=admin.enterprise_id,
                enterprise_role="owner",
                email=admin.email,
                display_name="admin",
                enterprise_name="Acme",
                enterprise_slug="acme",
            )
            await ProjectService(session).add_member(
                principal=principal, project_id=project_id, user_id=user_id, role=role
            )
            await session.commit()
    finally:
        await db.dispose()


def test_manager_owner_protection_and_ttl() -> None:
    settings, data = _seed()
    fake, agents = _fake_with_agents(
        data,
        ("a1", "admin1"),
        ("a2", "admin2"),
        ("w1", "member"),
    )
    admin1 = _principal(data, "admin1")
    admin2 = _principal(data, "admin2")
    try:
        # Manager owner protected from demotion/removal; after replace, old owner unprotected.
        admin_bound_pid = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "Owner guard", agents["a1"])
        )
        asyncio.run(
            _add_project_member(
                settings, admin_bound_pid, data["admin2_id"], "admin", data["admin1_id"]
            )
        )

        async def expect_member_guard(fn_name: str, code: str) -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    svc = ProjectService(session, binding_port=fake)
                    with pytest.raises(DomainError) as err:
                        if fn_name == "demote":
                            await svc.update_member_role(
                                principal=admin2,
                                project_id=admin_bound_pid,
                                user_id=data["admin1_id"],
                                role="member",
                            )
                        else:
                            await svc.remove_member(
                                principal=admin2,
                                project_id=admin_bound_pid,
                                user_id=data["admin1_id"],
                            )
                    assert err.value.code == code
                    await session.rollback()
            finally:
                await db.dispose()

        asyncio.run(expect_member_guard("demote", "state_conflict"))
        asyncio.run(expect_member_guard("remove", "state_conflict"))

        # Replace manager with agent owned by admin2 -> admin2 becomes binding owner.
        async def replace_with_admin2_agent() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    await ProjectService(session, binding_port=fake).replace_manager_agent(
                        principal=admin2,
                        project_id=admin_bound_pid,
                        agent_id=agents["a2"][0],
                        agent_version_id=agents["a2"][1],
                    )
                    await session.commit()
                async with db.session_factory() as session:
                    # Old owner admin1 can now be demoted cleanly by admin2.
                    await ProjectService(session, binding_port=fake).update_member_role(
                        principal=admin2,
                        project_id=admin_bound_pid,
                        user_id=data["admin1_id"],
                        role="member",
                    )
                    await session.commit()
            finally:
                await db.dispose()

        asyncio.run(replace_with_admin2_agent())

        # 3. TTL settings drive offer TTL and authorization TTL.
        ttl_pid = asyncio.run(
            _create_svc_project(
                settings,
                data,
                fake,
                admin1,
                "TTL project",
                agents["a1"],
                {"offer_ttl_seconds": 90, "execution_authorization_ttl_seconds": 300},
            )
        )

        async def check_ttls() -> None:
            db = create_database(settings)
            try:
                human_id = data["member_id"]
                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    t1 = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=ttl_pid,
                        title="Human TTL",
                        human_owner_id=data["admin1_id"],
                        created_by=TaskActor("user", data["admin1_id"]),
                    )
                    t2 = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=ttl_pid,
                        title="Agent TTL",
                        human_owner_id=data["admin1_id"],
                        created_by=TaskActor("user", data["admin1_id"]),
                    )
                    t3 = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=ttl_pid,
                        title="Override TTL",
                        human_owner_id=data["admin1_id"],
                        created_by=TaskActor("user", data["admin1_id"]),
                    )
                    await session.commit()
                    ids = (t1.id, t2.id, t3.id)

                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    offered = await svc.offer_task(
                        task_id=ids[0],
                        expected_version=1,
                        actor=TaskActor("user", data["admin1_id"]),
                        assignee_type="user",
                        assignee_id=human_id,
                    )
                    acc = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == offered.id)
                    )
                    assert acc is not None and acc.expires_at is not None
                    assert (acc.expires_at - acc.offered_at).total_seconds() == 90

                    await svc.offer_task(
                        task_id=ids[2],
                        expected_version=1,
                        actor=TaskActor("user", data["admin1_id"]),
                        assignee_type="user",
                        assignee_id=human_id,
                        offer_ttl_seconds=45,
                    )
                    acc3 = await session.scalar(
                        select(TaskAcceptance).where(
                            TaskAcceptance.task_id == ids[2],
                            TaskAcceptance.status == "offered",
                        )
                    )
                    assert acc3 is not None and acc3.expires_at is not None
                    assert (acc3.expires_at - acc3.offered_at).total_seconds() == 45

                    await svc.offer_task(
                        task_id=ids[1],
                        expected_version=1,
                        actor=TaskActor("user", data["admin1_id"]),
                        assignee_type="agent",
                        assignee_id=agents["w1"][0],
                    )
                    await session.commit()

                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    accepted = await svc.accept_task(
                        task_id=ids[1],
                        expected_version=2,
                        actor=TaskActor("agent", agents["w1"][0]),
                    )
                    auth = await session.scalar(
                        select(TaskExecutionAuthorization).where(
                            TaskExecutionAuthorization.task_id == accepted.id,
                            TaskExecutionAuthorization.status == "pending",
                        )
                    )
                    assert auth is not None and auth.expires_at is not None
                    assert (auth.expires_at - auth.created_at).total_seconds() == pytest.approx(
                        300, abs=5
                    )
                    await session.commit()

                async with db.session_factory() as session:
                    # Invalid settings update rejected with validation_failed.
                    p = await session.get(Project, ttl_pid)
                    assert p is not None
                    with pytest.raises(DomainError) as err:
                        await ProjectService(session, binding_port=fake).update_project(
                            principal=admin1,
                            project_id=ttl_pid,
                            expected_version=p.state_version,
                            settings={"offer_ttl_seconds": 0},
                        )
                    assert err.value.code == "validation_failed"
                    await session.rollback()
            finally:
                await db.dispose()

        asyncio.run(check_ttls())
    finally:
        _cleanup(settings, data)


def test_expired_pending_authorization_cannot_be_decided_until_expired() -> None:
    """Review #1 regression: past-TTL pending authorizations cannot be approved or rejected."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    decisions: tuple[Literal["approve", "reject"], ...] = ("approve", "reject")
    try:

        async def run() -> None:
            db = create_database(settings)
            worker_agent = new_id()
            try:
                async with db.session_factory() as session:
                    project, _ = await ProjectService(session, binding_port=fake).create_project(
                        principal=admin1,
                        team_id=data["team_id"],
                        name="Auth TTL guard",
                        description=None,
                        settings={"execution_authorization_ttl_seconds": 60},
                        manager_agent_id=agents["mgr"][0],
                        manager_agent_version_id=agents["mgr"][1],
                    )
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project.id,
                        title="Agent TTL task",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    task = await svc.offer_task(
                        task_id=task.id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        assignee_type="agent",
                        assignee_id=worker_agent,
                    )
                    task = await svc.accept_task(
                        task_id=task.id,
                        expected_version=task.state_version,
                        actor=TaskActor("agent", worker_agent),
                    )
                    auth = await session.scalar(
                        select(TaskExecutionAuthorization).where(
                            TaskExecutionAuthorization.task_id == task.id
                        )
                    )
                    assert auth is not None and auth.expires_at is not None
                    # Simulate confirmation TTL elapsed before background expiry sweeps.
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=5)
                    auth_id = auth.id
                    task_id, task_version = task.id, task.state_version
                    await session.commit()

                for decision in decisions:
                    async with db.session_factory() as session:
                        with pytest.raises(DomainError) as err:
                            await TaskStateMachineService(
                                session, PermissiveGuard()
                            ).decide_authorization(
                                authorization_id=auth_id,
                                expected_version=task_version,
                                actor=admin_actor,
                                decision=decision,
                            )
                        assert err.value.code == "state_conflict"
                        assert "expired" in err.value.message.lower()
                        await session.rollback()

                # Authorization and task remain pending until expire_authorization runs.
                async with db.session_factory() as session:
                    auth_row = await session.get(TaskExecutionAuthorization, auth_id)
                    task_row = await session.get(Task, task_id)
                    assert auth_row is not None and auth_row.status == "pending"
                    assert task_row is not None and task_row.status == "pending_authorization"
                    await TaskStateMachineService(session, PermissiveGuard()).expire_authorization(
                        authorization_id=auth_id,
                    )
                    await session.commit()

                async with db.session_factory() as session:
                    auth_row = await session.get(TaskExecutionAuthorization, auth_id)
                    task_row = await session.get(Task, task_id)
                    assert auth_row is not None and auth_row.status == "expired"
                    assert task_row is not None and task_row.status == "open"
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)
