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
from unittest.mock import patch

import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text
from tests.integration.test_work_commands import PermissiveGuard
from tests.manager_binding_fake import FakeManagerBindingPort
from tests.worker_port_fakes import FakeUnstartedRunPort

from kyfab.api.app import create_app
from kyfab.api.dependencies import get_current_principal
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise, Team, TeamMembership, User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.envelope import build_domain_envelope
from kyfab.modules.platform.models import AuditEvent, OutboxEvent
from kyfab.modules.work.models import (
    Project,
    ProjectMember,
    Task,
    TaskAcceptance,
    TaskExecutionAuthorization,
)
from kyfab.modules.work.offboarding import ProjectUserOffboardingGuard
from kyfab.modules.work.projects import ProjectService
from kyfab.modules.work.service import TaskActor, TaskStateMachineService
from kyfab.modules.work.settings import MAX_PROJECT_TTL_SECONDS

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


def _task_service(
    session: Any,
    *,
    run_port: FakeUnstartedRunPort | None = None,
) -> TaskStateMachineService:
    return TaskStateMachineService(
        session,
        PermissiveGuard(),
        unstarted_run_port=run_port if run_port is not None else FakeUnstartedRunPort(),
    )


async def _worker_start_kwargs(
    session: Any,
    task_id: str,
    authorization_id: str | None = None,
    *,
    lease_expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Build exact C2 context kwargs from persisted task/authorization rows."""

    task = await session.get(Task, task_id)
    assert task is not None
    if authorization_id is not None:
        auth = await session.get(TaskExecutionAuthorization, authorization_id)
    else:
        auth = await session.scalar(
            select(TaskExecutionAuthorization).where(
                TaskExecutionAuthorization.task_id == task_id,
                TaskExecutionAuthorization.status == "approved",
            )
        )
    assert auth is not None
    return {
        "enterprise_id": task.enterprise_id,
        "project_id": task.project_id,
        "task_id": task.id,
        "authorization_id": auth.id,
        "agent_id": auth.worker_agent_id,
        "agent_version_id": (str(auth.agent_version_id) if auth.agent_version_id else new_id()),
        "run_id": new_id(),
        "lease_expires_at": (
            lease_expires_at
            if lease_expires_at is not None
            else datetime.now(UTC) + timedelta(seconds=60)
        ),
    }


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
                    await _task_service(session).expire_authorization(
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


def test_expired_approved_authorization_cannot_run_and_expires_cleanly() -> None:
    """H-01: approved-but-expired authorizations cannot be consumed and expire cleanly."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    try:

        async def run() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    project, _ = await ProjectService(session, binding_port=fake).create_project(
                        principal=admin1,
                        team_id=data["team_id"],
                        name="Approved expiry",
                        description=None,
                        settings={"execution_authorization_ttl_seconds": 300},
                        manager_agent_id=agents["mgr"][0],
                        manager_agent_version_id=agents["mgr"][1],
                    )
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    exp_task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project.id,
                        title="Expire approved",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    ok_task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project.id,
                        title="Valid approved",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    await session.commit()
                    project_id, exp_task_id, ok_task_id = project.id, exp_task.id, ok_task.id

                async def approve_agent_task(task_id: str) -> str:
                    async with db.session_factory() as session:
                        svc = TaskStateMachineService(session, PermissiveGuard())
                        task = await session.get(Task, task_id)
                        assert task is not None
                        task = await svc.offer_task(
                            task_id=task_id,
                            expected_version=task.state_version,
                            actor=admin_actor,
                            assignee_type="agent",
                            assignee_id=worker_agent,
                        )
                        task = await svc.accept_task(
                            task_id=task_id,
                            expected_version=task.state_version,
                            actor=TaskActor("agent", worker_agent),
                        )
                        auth = await session.scalar(
                            select(TaskExecutionAuthorization).where(
                                TaskExecutionAuthorization.task_id == task_id
                            )
                        )
                        assert auth is not None and auth.expires_at is not None
                        task = await svc.decide_authorization(
                            authorization_id=auth.id,
                            expected_version=task.state_version,
                            actor=admin_actor,
                            decision="approve",
                        )
                        assert task.status == "authorized"
                        assert auth.status == "approved"
                        await session.commit()
                        return auth.id

                auth_exp_id = await approve_agent_task(exp_task_id)
                auth_ok_id = await approve_agent_task(ok_task_id)

                # Before expiry, expire_authorization is rejected and mutates nothing.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await _task_service(session).expire_authorization(
                            authorization_id=auth_exp_id
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()

                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_exp_id)
                    task = await session.get(Task, exp_task_id)
                    assert auth is not None and auth.status == "approved"
                    assert task is not None and task.status == "authorized"

                # Move approved authorization past expires_at.
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_exp_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

                # run_started must reject the expired approval without side effects.
                async with db.session_factory() as session:
                    start_kwargs = await _worker_start_kwargs(session, exp_task_id, auth_exp_id)
                    with pytest.raises(DomainError) as err:
                        await _task_service(session).run_started(**start_kwargs)
                    assert err.value.code == "state_conflict"
                    assert "expired" in err.value.message.lower()
                    await session.rollback()

                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_exp_id)
                    task = await session.get(Task, exp_task_id)
                    assert auth is not None and auth.status == "approved"
                    assert auth.consumed_at is None
                    assert task is not None and task.status == "authorized"
                    assert task.assignee_id == worker_agent
                    started_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == exp_task_id,
                            OutboxEvent.type == "task.started",
                        )
                    )
                    assert started_events == 0

                # System sweep expires approved authorization; task returns to open.
                async with db.session_factory() as session:
                    expired_port = FakeUnstartedRunPort()
                    task = await _task_service(session, run_port=expired_port).expire_authorization(
                        authorization_id=auth_exp_id
                    )
                    assert task.status == "open"
                    assert expired_port.calls == [
                        {
                            "enterprise_id": data["enterprise_id"],
                            "project_id": project_id,
                            "task_id": exp_task_id,
                            "authorization_id": auth_exp_id,
                        }
                    ]
                    await session.commit()

                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_exp_id)
                    task = await session.get(Task, exp_task_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == exp_task_id)
                    )
                    assert auth is not None and auth.status == "expired"
                    assert task is not None and task.status == "open"
                    assert task.assignee_type is None and task.assignee_id is None
                    assert task.offer_expires_at is None
                    assert acceptance is not None and acceptance.status == "superseded"
                    events = list(
                        await session.scalars(
                            select(OutboxEvent).where(
                                OutboxEvent.aggregate_id == exp_task_id,
                                OutboxEvent.type == "task.execution_authorization_expired",
                            )
                        )
                    )
                    assert len(events) == 1
                    assert events[0].actor_type == "system"
                    assert events[0].actor_id == "control-plane"

                # Expiring an already-expired authorization is a conflict with no new event.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await _task_service(session).expire_authorization(
                            authorization_id=auth_exp_id
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    count = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == exp_task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert count == 1

                # A still-valid approval consumes exactly once; the consumed authorization
                # can never be rewritten by the expiry sweep.
                async with db.session_factory() as session:
                    start_kwargs = await _worker_start_kwargs(session, ok_task_id, auth_ok_id)
                    task = await _task_service(session).run_started(**start_kwargs)
                    assert task.status == "in_progress"
                    await session.commit()
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_ok_id)
                    assert auth is not None and auth.status == "consumed"
                    assert auth.consumed_at is not None
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await _task_service(session).expire_authorization(
                            authorization_id=auth_ok_id
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_ok_id)
                    assert auth is not None and auth.status == "consumed"

                # Concurrent expiry and run-start on an expired approval:
                # expiry wins and no task.started event is written.
                async with db.session_factory() as session:
                    race_task = await TaskStateMachineService(
                        session, PermissiveGuard()
                    ).create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Race expired",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    await session.commit()
                    race_task_id = race_task.id
                race_auth_id = await approve_agent_task(race_task_id)
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, race_auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

                async def _expire() -> str:
                    async with db.session_factory() as session:
                        try:
                            await _task_service(session).expire_authorization(
                                authorization_id=race_auth_id
                            )
                            await session.commit()
                            return "expired"
                        except DomainError as exc:
                            await session.rollback()
                            return f"error:{exc.code}"

                async def _start() -> str:
                    async with db.session_factory() as session:
                        try:
                            start_kwargs = await _worker_start_kwargs(
                                session, race_task_id, race_auth_id
                            )
                            await _task_service(session).run_started(**start_kwargs)
                            await session.commit()
                            return "started"
                        except DomainError as exc:
                            await session.rollback()
                            return f"error:{exc.code}"

                results = await asyncio.wait_for(asyncio.gather(_expire(), _start()), timeout=15)
                assert results.count("expired") == 1
                assert sum(1 for result in results if result.startswith("error:")) == 1
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, race_auth_id)
                    task = await session.get(Task, race_task_id)
                    assert auth is not None and auth.status == "expired"
                    assert task is not None and task.status == "open"
                    started = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == race_task_id,
                            OutboxEvent.type == "task.started",
                        )
                    )
                    assert started == 0
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_accept_task_rejects_expired_offer_for_human_and_agent() -> None:
    """M-01: expired offers cannot be accepted before the expiry sweep runs."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    human_id = data["member_id"]
    worker_agent = new_id()
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "Offer expiry", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    human_task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Human expired offer",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    agent_task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Agent expired offer",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    valid_task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Valid future offer",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    await session.commit()
                    human_task_id = human_task.id
                    agent_task_id = agent_task.id
                    valid_task_id = valid_task.id

                async def offer_and_expire(
                    task_id: str, assignee_type: Literal["user", "agent"], assignee_id: str
                ) -> None:
                    async with db.session_factory() as session:
                        svc = TaskStateMachineService(session, PermissiveGuard())
                        task = await session.get(Task, task_id)
                        assert task is not None
                        task = await svc.offer_task(
                            task_id=task_id,
                            expected_version=task.state_version,
                            actor=admin_actor,
                            assignee_type=assignee_type,
                            assignee_id=assignee_id,
                        )
                        acceptance = await session.scalar(
                            select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                        )
                        assert acceptance is not None
                        past = datetime.now(UTC) - timedelta(seconds=1)
                        acceptance.expires_at = past
                        task.offer_expires_at = past
                        await session.commit()

                await offer_and_expire(human_task_id, "user", human_id)
                await offer_and_expire(agent_task_id, "agent", worker_agent)

                human_actor = TaskActor("user", human_id)
                for auto_accept in (False, True):
                    async with db.session_factory() as session:
                        with pytest.raises(DomainError) as err:
                            await TaskStateMachineService(session, PermissiveGuard()).accept_task(
                                task_id=human_task_id,
                                expected_version=2,
                                actor=human_actor,
                                auto_accept=auto_accept,
                            )
                        assert err.value.code == "state_conflict"
                        assert "expired" in err.value.message.lower()
                        await session.rollback()

                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await TaskStateMachineService(session, PermissiveGuard()).accept_task(
                            task_id=agent_task_id,
                            expected_version=2,
                            actor=TaskActor("agent", worker_agent),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()

                async with db.session_factory() as session:
                    for task_id, expected_assignee in (
                        (human_task_id, human_id),
                        (agent_task_id, worker_agent),
                    ):
                        task = await session.get(Task, task_id)
                        acceptance = await session.scalar(
                            select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                        )
                        assert task is not None and task.status == "offered"
                        assert task.assignee_id == expected_assignee
                        assert acceptance is not None and acceptance.status == "offered"
                    agent_auth = await session.scalar(
                        select(func.count())
                        .select_from(TaskExecutionAuthorization)
                        .where(TaskExecutionAuthorization.task_id == agent_task_id)
                    )
                    assert agent_auth == 0

                # The expiry sweep can still release the expired offers cleanly.
                for task_id in (human_task_id, agent_task_id):
                    async with db.session_factory() as session:
                        task = await TaskStateMachineService(
                            session, PermissiveGuard()
                        ).expire_offer(task_id=task_id)
                        assert task.status == "open"
                        assert task.assignee_id is None
                        await session.commit()
                async with db.session_factory() as session:
                    for task_id in (human_task_id, agent_task_id):
                        acceptance = await session.scalar(
                            select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                        )
                        assert acceptance is not None and acceptance.status == "expired"

                # An unexpired offer is still accepted normally.
                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    task = await session.get(Task, valid_task_id)
                    assert task is not None
                    task = await svc.offer_task(
                        task_id=valid_task_id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        assignee_type="user",
                        assignee_id=human_id,
                    )
                    task = await svc.accept_task(
                        task_id=valid_task_id,
                        expected_version=task.state_version,
                        actor=human_actor,
                    )
                    assert task.status == "accepted"
                    await session.commit()
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_stale_session_cannot_bypass_version_or_archive_checks() -> None:
    """H-03: reusing a session's cached Project cannot bypass version/archive guards."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    try:

        async def run() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session_a:
                    project, _ = await ProjectService(session_a, binding_port=fake).create_project(
                        principal=admin1,
                        team_id=data["team_id"],
                        name="H-03 stale session",
                        description="keep",
                        settings={"offer_ttl_seconds": 60},
                        manager_agent_id=agents["mgr"][0],
                        manager_agent_version_id=agents["mgr"][1],
                    )
                    pid = project.id
                    await session_a.commit()

                async with db.session_factory() as session_a:
                    stale = await ProjectService(session_a).get_project(pid, admin1)
                    assert stale.status == "active" and stale.state_version == 1
                    await session_a.commit()

                    # Session B archives the project (version 1 -> 2) while A keeps
                    # the cached active/version=1 Project instance.
                    async with db.session_factory() as session_b:
                        await ProjectService(session_b, binding_port=fake).update_project(
                            principal=admin1,
                            project_id=pid,
                            expected_version=1,
                            status="archived",
                        )
                        await session_b.commit()

                    with pytest.raises(DomainError) as err:
                        await ProjectService(session_a, binding_port=fake).update_project(
                            principal=admin1,
                            project_id=pid,
                            expected_version=1,
                            settings={"offer_ttl_seconds": 111},
                        )
                    assert err.value.code == "state_conflict"
                    await session_a.rollback()

                async with db.session_factory() as session:
                    current = await session.get(Project, pid)
                    assert current is not None
                    assert current.status == "archived"
                    assert current.state_version == 2
                    assert current.settings["offer_ttl_seconds"] == 60

                async with db.session_factory() as session:
                    # Even with the latest version, an archived project rejects settings edits.
                    with pytest.raises(DomainError) as err:
                        await ProjectService(session, binding_port=fake).update_project(
                            principal=admin1,
                            project_id=pid,
                            expected_version=2,
                            settings={"offer_ttl_seconds": 111},
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()

                async with db.session_factory() as session:
                    renamed = await ProjectService(session, binding_port=fake).update_project(
                        principal=admin1,
                        project_id=pid,
                        expected_version=2,
                        name="Archived rename",
                    )
                    assert renamed.status == "archived"
                    assert renamed.state_version == 3
                    await session.commit()
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_manager_owner_guard_fails_closed_when_binding_cannot_be_verified() -> None:
    """H-04: admin demotion/removal is fail-closed without a verified active binding."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("a1", "admin1"), ("a2", "admin2"))
    admin1 = _principal(data, "admin1")
    admin2 = _principal(data, "admin2")
    try:
        pid = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-04 guard", agents["a1"])
        )
        asyncio.run(
            _add_project_member(settings, pid, data["admin2_id"], "admin", data["admin1_id"])
        )

        async def expect_guard_error(port: Any, operation: str, code: str) -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    svc = ProjectService(session, binding_port=port)
                    with pytest.raises(DomainError) as err:
                        if operation == "demote":
                            await svc.update_member_role(
                                principal=admin2,
                                project_id=pid,
                                user_id=data["admin1_id"],
                                role="member",
                            )
                        else:
                            await svc.remove_member(
                                principal=admin2,
                                project_id=pid,
                                user_id=data["admin1_id"],
                            )
                    assert err.value.code == code
                    await session.rollback()
            finally:
                await db.dispose()

            check = create_database(settings)
            try:
                async with check.session_factory() as session:
                    owner_membership = await session.scalar(
                        select(ProjectMember).where(
                            ProjectMember.project_id == pid,
                            ProjectMember.user_id == data["admin1_id"],
                        )
                    )
                    admin_membership = await session.scalar(
                        select(ProjectMember).where(
                            ProjectMember.project_id == pid,
                            ProjectMember.user_id == data["admin2_id"],
                        )
                    )
                    assert owner_membership is not None and owner_membership.role == "owner"
                    assert admin_membership is not None and admin_membership.role == "admin"
            finally:
                await check.dispose()

        # 1. No binding port: dependency unavailable (503), never "no manager".
        for operation in ("demote", "remove"):
            asyncio.run(expect_guard_error(None, operation, "dependency_unavailable"))

        # 2. Port call failure: dependency unavailable, state untouched.
        with patch.object(fake, "get_active_manager", side_effect=RuntimeError("binding down")):
            for operation in ("demote", "remove"):
                asyncio.run(expect_guard_error(fake, operation, "dependency_unavailable"))
        with patch.object(
            fake,
            "get_active_manager",
            side_effect=DomainError("dependency_unavailable", "binding service down"),
        ):
            for operation in ("demote", "remove"):
                asyncio.run(expect_guard_error(fake, operation, "dependency_unavailable"))

        # 3. Missing active binding: inconsistent state (409), state untouched.
        empty_fake = FakeManagerBindingPort(allow_unregistered_agents=True)
        for operation in ("demote", "remove"):
            asyncio.run(expect_guard_error(empty_fake, operation, "state_conflict"))

        # 4. Target is the current manager owner: 409, state untouched.
        for operation in ("demote", "remove"):
            asyncio.run(expect_guard_error(fake, operation, "state_conflict"))

        # 5. HTTP app without a mounted binding port: both routes return 503 and
        #    leave membership unchanged.
        bare_app = create_app(settings)
        holder: dict[str, AuthPrincipal] = {"principal": admin2}
        bare_app.dependency_overrides[get_current_principal] = lambda: holder["principal"]
        with TestClient(bare_app) as client:
            for operation in ("demote", "remove"):
                if operation == "demote":
                    resp = client.patch(
                        f"/api/v1/projects/{pid}/members/{data['admin1_id']}",
                        headers={"Idempotency-Key": f"h04-http-demote-{pid}"},
                        json={"role": "member"},
                    )
                else:
                    resp = client.delete(
                        f"/api/v1/projects/{pid}/members/{data['admin1_id']}",
                        headers={"Idempotency-Key": f"h04-http-remove-{pid}"},
                    )
                assert resp.status_code == 503, resp.text
                assert resp.json()["error"]["code"] == "dependency_unavailable"

        # 6. Inconsistent project reference vs active binding: 409, state untouched.
        async def break_project_reference() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    project = await session.get(Project, pid)
                    assert project is not None
                    project.manager_binding_id = new_id()
                    await session.commit()
            finally:
                await db.dispose()

        asyncio.run(break_project_reference())
        for operation in ("demote", "remove"):
            asyncio.run(expect_guard_error(fake, operation, "state_conflict"))
    finally:
        _cleanup(settings, data)


def test_manager_remains_requires_active_iam_users() -> None:
    """H-05: disabled users do not count as remaining active project admins."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("a1", "admin1"), ("a2", "admin2"))
    admin1 = _principal(data, "admin1")
    admin2 = _principal(data, "admin2")
    try:
        pid = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-05 active admin", agents["a1"])
        )
        asyncio.run(
            _add_project_member(settings, pid, data["admin2_id"], "admin", data["admin1_id"])
        )

        async def set_user_status(user_id: str, status: str) -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    user = await session.get(User, user_id)
                    assert user is not None
                    user.status = status
                    await session.commit()
            finally:
                await db.dispose()

        asyncio.run(set_user_status(data["admin1_id"], "disabled"))

        async def expect_last_active_admin_error(operation: str) -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    svc = ProjectService(session, binding_port=fake)
                    with pytest.raises(DomainError) as err:
                        if operation == "demote":
                            await svc.update_member_role(
                                principal=admin2,
                                project_id=pid,
                                user_id=data["admin2_id"],
                                role="member",
                            )
                        else:
                            await svc.remove_member(
                                principal=admin2,
                                project_id=pid,
                                user_id=data["admin2_id"],
                            )
                    assert err.value.code == "state_conflict"
                    assert "active owner/admin" in err.value.message
                    await session.rollback()
            finally:
                await db.dispose()

        for operation in ("demote", "remove"):
            asyncio.run(expect_last_active_admin_error(operation))

        async def check_membership() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    admin2_membership = await session.scalar(
                        select(ProjectMember).where(
                            ProjectMember.project_id == pid,
                            ProjectMember.user_id == data["admin2_id"],
                        )
                    )
                    assert admin2_membership is not None
                    assert admin2_membership.role == "admin"
            finally:
                await db.dispose()

        asyncio.run(check_membership())

        # Re-activate owner: admin2 can now be demoted because an active admin remains.
        asyncio.run(set_user_status(data["admin1_id"], "active"))

        async def demote_admin2() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    await ProjectService(session, binding_port=fake).update_member_role(
                        principal=admin1,
                        project_id=pid,
                        user_id=data["admin2_id"],
                        role="member",
                    )
                    await session.commit()
            finally:
                await db.dispose()

        asyncio.run(demote_admin2())
    finally:
        _cleanup(settings, data)


def test_project_settings_http_strict_validation_and_ttl_bounds() -> None:
    """M-03: HTTP settings are strict, reject explicit nulls and bound TTLs."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    app = create_app(settings)
    app.state.manager_binding_port = fake
    holder: dict[str, AuthPrincipal] = {"principal": admin1}
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]
    try:
        with TestClient(app) as client:
            created = client.post(
                f"/api/v1/teams/{data['team_id']}/projects",
                headers={"Idempotency-Key": f"m03-create-{data['enterprise_id']}"},
                json={
                    "name": "M-03 strict settings",
                    "description": "settings validation",
                    "manager_agent_id": agents["mgr"][0],
                    "manager_agent_version_id": agents["mgr"][1],
                    "settings": {"offer_ttl_seconds": 60, "auto_accept_allowed": False},
                },
            )
            assert created.status_code == 201, created.text
            pid = created.json()["project"]["id"]

            invalid_settings: list[dict[str, Any]] = [
                {"offer_ttl_seconds": True},
                {"offer_ttl_seconds": "60"},
                {"offer_ttl_seconds": 60.0},
                {"auto_accept_allowed": 1},
                {"auto_accept_allowed": "true"},
                {"offer_ttl_seconds": 0},
                {"offer_ttl_seconds": -1},
                {"offer_ttl_seconds": None},
                {"execution_authorization_ttl_seconds": None},
                {"auto_accept_allowed": None},
                {"offer_ttl_seconds": MAX_PROJECT_TTL_SECONDS + 1},
                {"tool_approval_ttl_seconds": 10**15},
            ]
            for idx, bad in enumerate(invalid_settings):
                resp = client.post(
                    f"/api/v1/teams/{data['team_id']}/projects",
                    headers={"Idempotency-Key": f"m03-create-bad-{idx}-{data['enterprise_id']}"},
                    json={
                        "name": f"M-03 bad project {idx}",
                        "description": "invalid",
                        "manager_agent_id": agents["mgr"][0],
                        "manager_agent_version_id": agents["mgr"][1],
                        "settings": bad,
                    },
                )
                assert resp.status_code == 400, (bad, resp.text)
                assert resp.json()["error"]["code"] == "validation_failed"

                resp = client.patch(
                    f"/api/v1/projects/{pid}",
                    headers={"Idempotency-Key": f"m03-patch-bad-{idx}-{pid}"},
                    json={"settings": bad, "expected_version": 1},
                )
                assert resp.status_code == 400, (bad, resp.text)
                assert resp.json()["error"]["code"] == "validation_failed"

            detail = client.get(f"/api/v1/projects/{pid}")
            assert detail.status_code == 200
            assert detail.json()["settings"] == {
                "offer_ttl_seconds": 60,
                "auto_accept_allowed": False,
            }
            assert detail.json()["state_version"] == 1

            updated = client.patch(
                f"/api/v1/projects/{pid}",
                headers={"Idempotency-Key": f"m03-valid-{pid}"},
                json={
                    "settings": {
                        "offer_ttl_seconds": 120,
                        "execution_authorization_ttl_seconds": MAX_PROJECT_TTL_SECONDS,
                        "auto_accept_allowed": True,
                    },
                    "expected_version": 1,
                },
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["settings"] == {
                "offer_ttl_seconds": 120,
                "execution_authorization_ttl_seconds": MAX_PROJECT_TTL_SECONDS,
                "auto_accept_allowed": True,
            }
            assert updated.json()["state_version"] == 2

            # ADR 0006: PATCH settings merge provided properties; omitted ones remain.
            merged = client.patch(
                f"/api/v1/projects/{pid}",
                headers={"Idempotency-Key": f"m03-merge-{pid}"},
                json={
                    "settings": {"tool_approval_ttl_seconds": 30},
                    "expected_version": 2,
                },
            )
            assert merged.status_code == 200, merged.text
            assert merged.json()["settings"] == {
                "offer_ttl_seconds": 120,
                "execution_authorization_ttl_seconds": MAX_PROJECT_TTL_SECONDS,
                "auto_accept_allowed": True,
                "tool_approval_ttl_seconds": 30,
            }
            assert merged.json()["state_version"] == 3
    finally:
        _cleanup(settings, data)


def test_binding_transaction_rolls_back_with_session() -> None:
    """M-05: session-bound binding store rolls back atomically with the DB transaction."""

    from tests.db_manager_binding_port import (
        DbManagerBindingPort,
        drop_test_binding_table,
        ensure_test_binding_table,
    )

    settings, data = _seed()
    port = DbManagerBindingPort()
    agent_a, ver_a = new_id(), new_id()
    agent_b, ver_b = new_id(), new_id()
    port.add_agent(agent_a, owner_user_id=data["admin1_id"], active_version_id=ver_a)
    port.add_agent(agent_b, owner_user_id=data["admin1_id"], active_version_id=ver_b)
    admin1 = _principal(data, "admin1")
    try:
        asyncio.run(ensure_test_binding_table(settings))

        async def run() -> None:
            db = create_database(settings)
            try:
                # 1. Create succeeds, then audit write fails: project, membership,
                #    audit, and binding rows all roll back together.
                with patch(
                    "kyfab.modules.work.projects.append_audit_event",
                    side_effect=RuntimeError("audit write failed"),
                ):
                    async with db.session_factory() as session:
                        with pytest.raises(RuntimeError, match="audit write failed"):
                            await ProjectService(session, binding_port=port).create_project(
                                principal=admin1,
                                team_id=data["team_id"],
                                name="M-05 audit fail",
                                description=None,
                                settings={},
                                manager_agent_id=agent_a,
                                manager_agent_version_id=ver_a,
                            )
                        await session.rollback()

                async with db.session_factory() as session:
                    projects = await session.scalar(
                        select(func.count())
                        .select_from(Project)
                        .where(Project.name == "M-05 audit fail")
                    )
                    assert projects == 0
                    bindings = await session.scalar(
                        text(
                            "SELECT count(*) FROM work.c03_test_manager_bindings "
                            "WHERE enterprise_id = CAST(:e AS uuid)"
                        ),
                        {"e": data["enterprise_id"]},
                    )
                    assert bindings == 0

                # 2. Successful create commits project + binding + audit atomically.
                async with db.session_factory() as session:
                    project, _ = await ProjectService(session, binding_port=port).create_project(
                        principal=admin1,
                        team_id=data["team_id"],
                        name="M-05 bound project",
                        description=None,
                        settings={},
                        manager_agent_id=agent_a,
                        manager_agent_version_id=ver_a,
                    )
                    pid = project.id
                    await session.commit()

                async with db.session_factory() as session:
                    project = await session.get(Project, pid)
                    assert project is not None
                    active = await port.get_active_manager(
                        session,
                        enterprise_id=data["enterprise_id"],
                        project_id=pid,
                    )
                    assert active is not None and active.id == project.manager_binding_id
                    assert active.agent_id == agent_a and active.status == "active"
                    version_after_create = project.state_version
                    binding_after_create = project.manager_binding_id
                    assert version_after_create >= 1 and binding_after_create

                # 3. Successful replace commits; old binding removed, new active.
                async with db.session_factory() as session:
                    await ProjectService(session, binding_port=port).replace_manager_agent(
                        principal=admin1,
                        project_id=pid,
                        agent_id=agent_b,
                        agent_version_id=ver_b,
                    )
                    await session.commit()

                async with db.session_factory() as session:
                    project = await session.get(Project, pid)
                    assert project is not None
                    active = await port.get_active_manager(
                        session,
                        enterprise_id=data["enterprise_id"],
                        project_id=pid,
                    )
                    assert active is not None and active.id == project.manager_binding_id
                    assert active.agent_id == agent_b
                    assert project.manager_agent_id == agent_b
                    version_after_replace = project.state_version
                    binding_after_replace = project.manager_binding_id
                    active_count = await session.scalar(
                        text(
                            "SELECT count(*) FROM work.c03_test_manager_bindings "
                            "WHERE project_id = CAST(:p AS uuid) AND status = 'active'"
                        ),
                        {"p": pid},
                    )
                    assert active_count == 1

                async def verify_state(agent_id: str, version: int, binding_id: str) -> None:
                    async with db.session_factory() as session:
                        project = await session.get(Project, pid)
                        assert project is not None
                        assert project.manager_agent_id == agent_id
                        assert project.state_version == version
                        assert project.manager_binding_id == binding_id
                        active = await port.get_active_manager(
                            session,
                            enterprise_id=data["enterprise_id"],
                            project_id=pid,
                        )
                        assert active is not None
                        assert active.id == binding_id and active.agent_id == agent_id
                        rows = list(
                            await session.execute(
                                text(
                                    "SELECT status, agent_id "
                                    "FROM work.c03_test_manager_bindings "
                                    "WHERE project_id = CAST(:p AS uuid)"
                                ),
                                {"p": pid},
                            )
                        )
                        active_rows = [row for row in rows if row.status == "active"]
                        assert len(active_rows) == 1
                        assert str(active_rows[0].agent_id) == agent_id

                # 4. Replace succeeds then audit write fails: rollback restores the old
                #    active binding, project references, and version.
                with patch(
                    "kyfab.modules.work.projects.append_audit_event",
                    side_effect=RuntimeError("audit write failed"),
                ):
                    async with db.session_factory() as session:
                        with pytest.raises(RuntimeError, match="audit write failed"):
                            await ProjectService(session, binding_port=port).replace_manager_agent(
                                principal=admin1,
                                project_id=pid,
                                agent_id=agent_a,
                                agent_version_id=ver_a,
                            )
                        await session.rollback()

                await verify_state(agent_b, version_after_replace, binding_after_replace)

                # 5. Explicit rollback after a successful replace restores the same state.
                async with db.session_factory() as session:
                    await ProjectService(session, binding_port=port).replace_manager_agent(
                        principal=admin1,
                        project_id=pid,
                        agent_id=agent_a,
                        agent_version_id=ver_a,
                    )
                    await session.rollback()

                await verify_state(agent_b, version_after_replace, binding_after_replace)
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        try:
            asyncio.run(drop_test_binding_table(settings))
        finally:
            _cleanup(settings, data)


def test_stale_session_task_cannot_be_reoffered() -> None:
    """H-03: task decision reads refresh identity-map objects under row locks too."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    human_id = data["member_id"]
    try:
        pid = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-03 task stale", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session_a:
                    task = await TaskStateMachineService(session_a, PermissiveGuard()).create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=pid,
                        title="Stale task",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    task_id = task.id
                    await session_a.commit()

                async with db.session_factory() as session_a:
                    stale = await TaskStateMachineService(session_a, PermissiveGuard()).get_task(
                        task_id
                    )
                    assert stale.status == "open" and stale.state_version == 1
                    await session_a.commit()

                    async with db.session_factory() as session_b:
                        await TaskStateMachineService(session_b, PermissiveGuard()).offer_task(
                            task_id=task_id,
                            expected_version=1,
                            actor=admin_actor,
                            assignee_type="user",
                            assignee_id=human_id,
                        )
                        await session_b.commit()

                    with pytest.raises(DomainError) as err:
                        await TaskStateMachineService(session_a, PermissiveGuard()).offer_task(
                            task_id=task_id,
                            expected_version=1,
                            actor=admin_actor,
                            assignee_type="user",
                            assignee_id=human_id,
                        )
                    assert err.value.code == "state_conflict"
                    await session_a.rollback()

                async with db.session_factory() as session:
                    final = await session.get(Task, task_id)
                    assert final is not None
                    assert final.status == "offered" and final.state_version == 2
                    acc_count = await session.scalar(
                        select(func.count())
                        .select_from(TaskAcceptance)
                        .where(TaskAcceptance.task_id == task_id)
                    )
                    assert acc_count == 1
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_legacy_null_authorization_deadline_fails_closed() -> None:
    """H-01 / ADR 0006: legacy NULL authorization deadlines block and can expire."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 null deadline", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:

                async def make_auth(task_id: str, *, approve: bool) -> str:
                    async with db.session_factory() as session:
                        svc = TaskStateMachineService(session, PermissiveGuard())
                        task = await session.get(Task, task_id)
                        assert task is not None
                        task = await svc.offer_task(
                            task_id=task_id,
                            expected_version=task.state_version,
                            actor=admin_actor,
                            assignee_type="agent",
                            assignee_id=worker_agent,
                        )
                        task = await svc.accept_task(
                            task_id=task_id,
                            expected_version=task.state_version,
                            actor=TaskActor("agent", worker_agent),
                        )
                        auth = await session.scalar(
                            select(TaskExecutionAuthorization).where(
                                TaskExecutionAuthorization.task_id == task_id
                            )
                        )
                        assert auth is not None
                        if approve:
                            task = await svc.decide_authorization(
                                authorization_id=auth.id,
                                expected_version=task.state_version,
                                actor=admin_actor,
                                decision="approve",
                            )
                            assert task.status == "authorized"
                        await session.commit()
                        return auth.id

                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    pending_task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Null deadline pending",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    approved_task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Null deadline approved",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    await session.commit()
                    pending_task_id, approved_task_id = pending_task.id, approved_task.id

                pending_auth_id = await make_auth(pending_task_id, approve=False)
                approved_auth_id = await make_auth(approved_task_id, approve=True)

                async with db.session_factory() as session:
                    for auth_id in (pending_auth_id, approved_auth_id):
                        auth = await session.get(TaskExecutionAuthorization, auth_id)
                        assert auth is not None
                        auth.expires_at = None
                    await session.commit()

                # Legacy NULL pending authorization cannot be decided.
                for decision in ("approve", "reject"):
                    async with db.session_factory() as session:
                        with pytest.raises(DomainError) as err:
                            await TaskStateMachineService(
                                session, PermissiveGuard()
                            ).decide_authorization(
                                authorization_id=pending_auth_id,
                                expected_version=4,
                                actor=admin_actor,
                                decision=decision,
                            )
                        assert err.value.code == "state_conflict"
                        await session.rollback()

                # Legacy NULL approved authorization cannot be consumed by run start.
                async with db.session_factory() as session:
                    start_kwargs = await _worker_start_kwargs(
                        session, approved_task_id, approved_auth_id
                    )
                    with pytest.raises(DomainError) as err:
                        await _task_service(session).run_started(**start_kwargs)
                    assert err.value.code == "state_conflict"
                    assert "expired" in err.value.message.lower()
                    await session.rollback()

                # System expiry sweeps both legacy NULL active authorizations.
                for auth_id, task_id in (
                    (pending_auth_id, pending_task_id),
                    (approved_auth_id, approved_task_id),
                ):
                    async with db.session_factory() as session:
                        task = await _task_service(session).expire_authorization(
                            authorization_id=auth_id
                        )
                        assert task.status == "open"
                        await session.commit()
                    async with db.session_factory() as session:
                        auth = await session.get(TaskExecutionAuthorization, auth_id)
                        task = await session.get(Task, task_id)
                        assert auth is not None and auth.status == "expired"
                        assert task is not None and task.status == "open"
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_submit_summary_maps_to_event_summary_field() -> None:
    """M-04 / ADR 0006: 500/501/1000-char summaries map to TaskEventData.summary."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    human = TaskActor("user", data["member_id"])
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "M-04 summary event", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                for length in (500, 501, 1000):
                    summary = "S" * length
                    # Command schema accepts the valid boundary; 1001 is invalid.
                    _assert_schema(
                        "TaskSubmitCommand",
                        {"expected_version": 4, "summary": summary},
                    )
                    async with db.session_factory() as session:
                        svc = TaskStateMachineService(session, PermissiveGuard())
                        task = await svc.create_task(
                            enterprise_id=data["enterprise_id"],
                            project_id=project_id,
                            title=f"Summary {length}",
                            human_owner_id=data["member_id"],
                            created_by=admin_actor,
                        )
                        task = await svc.offer_task(
                            task_id=task.id,
                            expected_version=task.state_version,
                            actor=admin_actor,
                            assignee_type="user",
                            assignee_id=data["member_id"],
                        )
                        task = await svc.accept_task(
                            task_id=task.id,
                            expected_version=task.state_version,
                            actor=human,
                        )
                        task = await svc.start_task(
                            task_id=task.id,
                            expected_version=task.state_version,
                            actor=human,
                        )
                        task = await svc.submit_task(
                            task_id=task.id,
                            expected_version=task.state_version,
                            actor=human,
                            summary=summary,
                        )
                        await session.commit()
                        task_id = task.id

                    async with db.session_factory() as session:
                        event = await session.scalar(
                            select(OutboxEvent).where(
                                OutboxEvent.aggregate_id == task_id,
                                OutboxEvent.type == "task.submitted",
                            )
                        )
                        assert event is not None
                        envelope = build_domain_envelope(event)
                        _assert_schema("DomainEventEnvelope", envelope)
                        _assert_schema("TaskEventData", envelope["data"])
                        assert envelope["data"]["summary"] == summary
                        assert "reason" not in envelope["data"]
                        assert envelope["data"] == event.payload
                        assert envelope["actor"] == {"type": "user", "id": data["member_id"]}
                        assert event.actor_type == "user"
                        assert event.actor_id == data["member_id"]

                _assert_schema("TaskSubmitCommand", {"expected_version": 1, "summary": "S" * 1000})
                with pytest.raises(jsonschema.ValidationError):
                    _assert_schema(
                        "TaskSubmitCommand",
                        {"expected_version": 1, "summary": "S" * 1001},
                    )
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_accept_and_expire_offer_concurrent_single_outcome() -> None:
    """M-01: concurrent accept vs expiry sweep produces one legal outcome/event set."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    human_id = data["member_id"]
    human_actor = TaskActor("user", human_id)
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "M-01 concurrent", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Concurrent expire offer",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    task = await svc.offer_task(
                        task_id=task.id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        assignee_type="user",
                        assignee_id=human_id,
                    )
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task.id)
                    )
                    assert acceptance is not None
                    past = datetime.now(UTC) - timedelta(seconds=1)
                    acceptance.expires_at = past
                    task.offer_expires_at = past
                    await session.commit()
                    task_id = task.id

                async def _accept() -> str:
                    async with db.session_factory() as session:
                        try:
                            await TaskStateMachineService(session, PermissiveGuard()).accept_task(
                                task_id=task_id,
                                expected_version=2,
                                actor=human_actor,
                            )
                            await session.commit()
                            return "accepted"
                        except DomainError as exc:
                            await session.rollback()
                            return f"error:{exc.code}"

                async def _expire() -> str:
                    async with db.session_factory() as session:
                        try:
                            await TaskStateMachineService(session, PermissiveGuard()).expire_offer(
                                task_id=task_id
                            )
                            await session.commit()
                            return "expired"
                        except DomainError as exc:
                            await session.rollback()
                            return f"error:{exc.code}"

                results = await asyncio.wait_for(asyncio.gather(_accept(), _expire()), timeout=15)
                assert "accepted" not in results
                assert results.count("expired") == 1
                assert sum(1 for result in results if result.startswith("error:")) == 1

                async with db.session_factory() as session:
                    task = await session.get(Task, task_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                    )
                    assert task is not None and task.status == "open"
                    assert task.assignee_type is None and task.assignee_id is None
                    assert acceptance is not None and acceptance.status == "expired"
                    accepted_count = await session.scalar(
                        select(func.count())
                        .select_from(TaskAcceptance)
                        .where(
                            TaskAcceptance.task_id == task_id,
                            TaskAcceptance.status == "accepted",
                        )
                    )
                    assert accepted_count == 0
                    auth_count = await session.scalar(
                        select(func.count())
                        .select_from(TaskExecutionAuthorization)
                        .where(TaskExecutionAuthorization.task_id == task_id)
                    )
                    assert auth_count == 0
                    events = list(
                        await session.scalars(
                            select(OutboxEvent).where(
                                OutboxEvent.aggregate_id == task_id,
                                OutboxEvent.type.in_(("task.offer_expired", "task.accepted")),
                            )
                        )
                    )
                    event_types = [event.type for event in events]
                    assert event_types.count("task.offer_expired") == 1
                    assert event_types.count("task.accepted") == 0
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_project_patch_idempotency_distinguishes_omitted_and_explicit_null() -> None:
    """M-02 / ADR 0006: shared v2 fingerprint prevents ambiguous PATCH replay."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    try:
        pid = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "M-02 fingerprint", agents["mgr"])
        )
        app = create_app(settings)
        holder: dict[str, AuthPrincipal] = {"principal": admin1}
        app.dependency_overrides[get_current_principal] = lambda: holder["principal"]
        url = f"/api/v1/projects/{pid}"
        with TestClient(app) as client:
            # 1. Omitted description: first call 200, identical replay 200.
            omitted_headers = {"Idempotency-Key": f"m02-omit-{pid}"}
            omitted_payload = {"name": "M-02 omitted", "expected_version": 1}
            first = client.patch(url, headers=omitted_headers, json=omitted_payload)
            assert first.status_code == 200, first.text
            first_body = first.json()
            assert first_body["description"] is None
            assert first_body["state_version"] == 2
            replay = client.patch(url, headers=omitted_headers, json=omitted_payload)
            assert replay.status_code == 200
            assert replay.json() == first_body

            # 2. Same key + explicit null is a different fingerprint -> 409.
            conflict = client.patch(
                url,
                headers=omitted_headers,
                json={**omitted_payload, "description": None},
            )
            assert conflict.status_code == 409, conflict.text
            assert conflict.json()["error"]["code"] == "idempotency_conflict"

            # 3. Reverse direction: explicit null first, then omitted -> 409.
            null_headers = {"Idempotency-Key": f"m02-null-{pid}"}
            null_payload = {
                "name": "M-02 explicit null",
                "description": None,
                "expected_version": 2,
            }
            second = client.patch(url, headers=null_headers, json=null_payload)
            assert second.status_code == 200, second.text
            assert second.json()["description"] is None
            assert second.json()["state_version"] == 3
            reverse_conflict = client.patch(
                url,
                headers=null_headers,
                json={"name": "M-02 explicit null", "expected_version": 2},
            )
            assert reverse_conflict.status_code == 409, reverse_conflict.text
            assert reverse_conflict.json()["error"]["code"] == "idempotency_conflict"

            # 4. Explicit null with a fresh key clears a non-null description.
            set_desc = client.patch(
                url,
                headers={"Idempotency-Key": f"m02-set-desc-{pid}"},
                json={
                    "description": "keep",
                    "expected_version": second.json()["state_version"],
                },
            )
            assert set_desc.status_code == 200, set_desc.text
            assert set_desc.json()["description"] == "keep"
            cleared = client.patch(
                url,
                headers={"Idempotency-Key": f"m02-clear-desc-{pid}"},
                json={
                    "description": None,
                    "expected_version": set_desc.json()["state_version"],
                },
            )
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["description"] is None
            assert cleared.json()["state_version"] == set_desc.json()["state_version"] + 1
    finally:
        _cleanup(settings, data)


def test_project_user_offboarding_guard_blocks_last_admin_and_manager_owner() -> None:
    """H-05 / ADR 0006: C adapter reports project-domain disable blockers."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("a1", "admin1"))
    admin1 = _principal(data, "admin1")
    try:
        pid = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-05 offboarding", agents["a1"])
        )
        asyncio.run(
            _add_project_member(settings, pid, data["admin2_id"], "admin", data["admin1_id"])
        )
        guard = ProjectUserOffboardingGuard(binding_port=fake)

        async def run() -> None:
            db = create_database(settings)
            try:
                # admin2 is an active admin, but admin1 remains: no blocker.
                async with db.session_factory() as session:
                    blockers = await guard.find_disable_blockers(
                        session,
                        enterprise_id=data["enterprise_id"],
                        user_id=data["admin2_id"],
                    )
                    assert list(blockers) == []
                    await session.rollback()

                # admin1 is the active manager owner; admin2 still active admin.
                async with db.session_factory() as session:
                    blockers = await guard.find_disable_blockers(
                        session,
                        enterprise_id=data["enterprise_id"],
                        user_id=data["admin1_id"],
                    )
                    assert [(b.project_id, b.reason) for b in blockers] == [
                        (pid, "active_manager_owner")
                    ]
                    await session.rollback()

                # With admin2 demoted, disabling admin1 would also lose the last active admin.
                async def demote_admin2() -> None:
                    db2 = create_database(settings)
                    try:
                        async with db2.session_factory() as session:
                            await ProjectService(session, binding_port=fake).update_member_role(
                                principal=admin1,
                                project_id=pid,
                                user_id=data["admin2_id"],
                                role="member",
                            )
                            await session.commit()
                    finally:
                        await db2.dispose()

                await demote_admin2()
                async with db.session_factory() as session:
                    blockers = await guard.find_disable_blockers(
                        session,
                        enterprise_id=data["enterprise_id"],
                        user_id=data["admin1_id"],
                    )
                    reasons = {(b.project_id, b.reason) for b in blockers}
                    assert reasons == {
                        (pid, "last_active_project_admin"),
                        (pid, "active_manager_owner"),
                    }
                    await session.rollback()

                # IAM disable gate consumes the adapter and returns blocker details.
                from kyfab.modules.iam.offboarding import ensure_user_can_be_disabled

                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await ensure_user_can_be_disabled(
                            session=session,
                            guard=guard,
                            enterprise_id=data["enterprise_id"],
                            user_id=data["admin1_id"],
                            current_status="active",
                            new_status="disabled",
                        )
                    assert err.value.code == "state_conflict"
                    assert err.value.details is not None
                    blocker_rows = err.value.details["blockers"]
                    assert {row["reason"] for row in blocker_rows} == {
                        "last_active_project_admin",
                        "active_manager_owner",
                    }
                    assert {row["project_id"] for row in blocker_rows} == {pid}
                    await session.rollback()

                # Missing binding port fails closed with dependency_unavailable.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await ProjectUserOffboardingGuard().find_disable_blockers(
                            session,
                            enterprise_id=data["enterprise_id"],
                            user_id=data["admin1_id"],
                        )
                    assert err.value.code == "dependency_unavailable"
                    await session.rollback()

                # Port failure fails closed too.
                async with db.session_factory() as session:
                    with patch.object(
                        fake,
                        "get_active_manager",
                        side_effect=RuntimeError("binding down"),
                    ):
                        with pytest.raises(DomainError) as err:
                            await guard.find_disable_blockers(
                                session,
                                enterprise_id=data["enterprise_id"],
                                user_id=data["admin1_id"],
                            )
                        assert err.value.code == "dependency_unavailable"
                    await session.rollback()

                # Archived projects do not block disabling.
                async def archive() -> None:
                    db2 = create_database(settings)
                    try:
                        async with db2.session_factory() as session:
                            project = await session.get(Project, pid)
                            assert project is not None
                            await ProjectService(session, binding_port=fake).update_project(
                                principal=admin1,
                                project_id=pid,
                                expected_version=project.state_version,
                                status="archived",
                            )
                            await session.commit()
                    finally:
                        await db2.dispose()

                await archive()
                async with db.session_factory() as session:
                    blockers = await guard.find_disable_blockers(
                        session,
                        enterprise_id=data["enterprise_id"],
                        user_id=data["admin1_id"],
                    )
                    assert list(blockers) == []
                    await session.rollback()
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)
