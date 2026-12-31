import asyncio
import json
import os
import uuid
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, text
from sqlalchemy.exc import DBAPIError

from kyfab.api.app import create_app
from kyfab.api.dependencies import get_current_principal
from kyfab.api.routes.iam import EnterpriseUserUpdateRequest, _lock_user_and_check_owners
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise, User
from kyfab.modules.iam.offboarding import OffboardingBlocker, lock_active_project_users
from kyfab.modules.iam.service import AuthPrincipal


class _FakeOffboardingGuard:
    def __init__(self) -> None:
        self.blockers: list[OffboardingBlocker] = []
        self.calls: list[tuple[str, str]] = []

    async def find_disable_blockers(
        self,
        session: Any,
        *,
        enterprise_id: str,
        user_id: str,
    ) -> tuple[OffboardingBlocker, ...]:
        self.calls.append((enterprise_id, user_id))
        return tuple(self.blockers)


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires local PostgreSQL, Redis, and object storage",
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[4]
SCHEMAS = REPO_ROOT / "packages" / "protocol" / "generated" / "json-schema"


def _assert_schema(name: str, value: Any) -> None:
    schema = json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(value, schema)


def _seed(settings: Settings) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        database = create_database(settings)
        suffix = uuid.uuid4().hex[:10]
        try:
            async with database.session_factory() as session:
                enterprise = Enterprise(
                    id=new_id(),
                    name=f"Acme {suffix}",
                    slug=f"acme-{suffix}",
                    status="active",
                    settings={"sso": {"allowed_email_domains": [f"{suffix}.example"]}},
                )
                other_enterprise = Enterprise(
                    id=new_id(),
                    name=f"Other {suffix}",
                    slug=f"other-{suffix}",
                    status="active",
                    settings={},
                )
                session.add_all([enterprise, other_enterprise])
                await session.flush()

                def user(role: str, name: str, org: Enterprise) -> User:
                    return User(
                        id=new_id(),
                        enterprise_id=org.id,
                        oidc_issuer="https://idp.example.test",
                        oidc_subject=f"{name}-{suffix}",
                        email=f"{name}-{suffix}@acme.example",
                        display_name=name.title(),
                        enterprise_role=role,
                        status="active",
                    )

                owner = user("owner", "owner", enterprise)
                member = user("member", "member", enterprise)
                outsider = user("member", "outsider", other_enterprise)
                session.add_all([owner, member, outsider])
                await session.commit()
                return {
                    "suffix": suffix,
                    "enterprise_id": enterprise.id,
                    "other_enterprise_id": other_enterprise.id,
                    "enterprise_slug": enterprise.slug,
                    "other_enterprise_slug": other_enterprise.slug,
                    "owner_id": owner.id,
                    "member_id": member.id,
                    "outsider_id": outsider.id,
                    "owner_email": owner.email,
                    "member_email": member.email,
                    "outsider_email": outsider.email,
                }
        finally:
            await database.dispose()

    return asyncio.run(run())


def _cleanup(settings: Settings, data: dict[str, Any]) -> None:
    async def run() -> None:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                await session.execute(
                    delete(Enterprise).where(
                        Enterprise.slug.in_(
                            [data["enterprise_slug"], data["other_enterprise_slug"]]
                        )
                    )
                )
                await session.commit()
        finally:
            await database.dispose()

    asyncio.run(run())


def _principal(
    data: dict[str, Any],
    *,
    user_id: str,
    email: str,
    role: str,
    enterprise_id: str | None = None,
    enterprise_slug: str | None = None,
) -> AuthPrincipal:
    return AuthPrincipal(
        session_id=f"test-session-{user_id}",
        user_id=user_id,
        enterprise_id=enterprise_id or data["enterprise_id"],
        enterprise_role=role,
        email=email,
        display_name=email.split("@", 1)[0].title(),
        enterprise_name="Test Enterprise",
        enterprise_slug=enterprise_slug or data["enterprise_slug"],
    )


def test_iam_enterprise_team_membership_and_audit() -> None:
    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    app = create_app(settings)
    holder: dict[str, AuthPrincipal] = {}
    principals = {
        "owner": _principal(
            data, user_id=data["owner_id"], email=data["owner_email"], role="owner"
        ),
        "member": _principal(
            data, user_id=data["member_id"], email=data["member_email"], role="member"
        ),
        "outsider": _principal(
            data,
            user_id=data["outsider_id"],
            email=data["outsider_email"],
            role="member",
            enterprise_id=data["other_enterprise_id"],
            enterprise_slug=data["other_enterprise_slug"],
        ),
    }
    holder["principal"] = principals["owner"]
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(role: str) -> None:
        holder["principal"] = principals[role]

    enterprise_id = data["enterprise_id"]
    suffix = data["suffix"]
    try:
        with TestClient(app) as client:
            act("owner")
            me = client.get("/api/v1/me")
            assert me.status_code == 200, me.text
            _assert_schema("MeResponse", me.json())
            assert me.json()["teams"] == []
            assert me.json()["projects"] == []

            response = client.get(f"/api/v1/enterprises/{enterprise_id}")
            assert response.status_code == 200, response.text
            _assert_schema("Enterprise", response.json())

            act("member")
            denied = client.patch(
                f"/api/v1/enterprises/{enterprise_id}",
                headers={"Idempotency-Key": f"enterprise-denied-{suffix}"},
                json={"name": "Should not change"},
            )
            assert denied.status_code == 403
            assert denied.json()["error"]["code"] == "forbidden"

            act("outsider")
            hidden = client.get(f"/api/v1/enterprises/{enterprise_id}")
            assert hidden.status_code == 404
            assert hidden.json()["error"]["code"] == "not_found"

            act("owner")
            enterprise_headers = {"Idempotency-Key": f"enterprise-update-{suffix}"}
            updated = client.patch(
                f"/api/v1/enterprises/{enterprise_id}",
                headers=enterprise_headers,
                json={"name": "Renamed Enterprise"},
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["name"] == "Renamed Enterprise"
            _assert_schema("Enterprise", updated.json())
            replayed = client.patch(
                f"/api/v1/enterprises/{enterprise_id}",
                headers=enterprise_headers,
                json={"name": "Renamed Enterprise"},
            )
            assert replayed.status_code == 200
            assert replayed.json() == updated.json()
            conflict = client.patch(
                f"/api/v1/enterprises/{enterprise_id}",
                headers=enterprise_headers,
                json={"name": "Different Name"},
            )
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "idempotency_conflict"

            team_slug = f"platform-{suffix}"
            team_headers = {"Idempotency-Key": f"team-create-{suffix}"}
            team_payload = {"name": "Platform", "slug": team_slug}
            created = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers=team_headers,
                json=team_payload,
            )
            assert created.status_code == 201, created.text
            _assert_schema("Team", created.json())
            team_id = created.json()["id"]
            me_with_team = client.get("/api/v1/me")
            assert me_with_team.status_code == 200, me_with_team.text
            _assert_schema("MeResponse", me_with_team.json())
            assert me_with_team.json()["teams"] == [
                {
                    "id": team_id,
                    "name": "Platform",
                    "slug": team_slug,
                    "role": "owner",
                }
            ]
            assert me_with_team.json()["projects"] == []
            replayed = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers=team_headers,
                json=team_payload,
            )
            assert replayed.status_code == 201
            assert replayed.json() == created.json()

            duplicate = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers={"Idempotency-Key": f"team-create-duplicate-{suffix}"},
                json=team_payload,
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["error"]["code"] == "conflict"

            members = client.get(f"/api/v1/teams/{team_id}/members")
            assert members.status_code == 200, members.text
            _assert_schema("TeamMemberListResponse", members.json())
            assert [member["user_id"] for member in members.json()["items"]] == [data["owner_id"]]
            assert members.json()["items"][0]["role"] == "owner"

            act("member")
            denied = client.get(f"/api/v1/teams/{team_id}/members")
            assert denied.status_code == 403
            denied_add = client.post(
                f"/api/v1/teams/{team_id}/members",
                headers={"Idempotency-Key": f"team-add-denied-{suffix}"},
                json={"user_id": data["member_id"], "role": "member"},
            )
            assert denied_add.status_code == 403

            act("outsider")
            hidden = client.get(f"/api/v1/teams/{team_id}/members")
            assert hidden.status_code == 404

            act("owner")
            add_headers = {"Idempotency-Key": f"team-add-{suffix}"}
            add_payload = {"user_id": data["member_id"], "role": "admin"}
            added = client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=add_headers,
                json=add_payload,
            )
            assert added.status_code == 201, added.text
            _assert_schema("TeamMember", added.json())
            assert added.json()["role"] == "admin"
            replayed_add = client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=add_headers,
                json=add_payload,
            )
            assert replayed_add.status_code == 201
            assert replayed_add.json() == added.json()

            duplicate_add = client.post(
                f"/api/v1/teams/{team_id}/members",
                headers={"Idempotency-Key": f"team-add-duplicate-{suffix}"},
                json=add_payload,
            )
            assert duplicate_add.status_code == 409
            foreign_user = client.post(
                f"/api/v1/teams/{team_id}/members",
                headers={"Idempotency-Key": f"team-add-foreign-{suffix}"},
                json={"user_id": data["outsider_id"], "role": "member"},
            )
            assert foreign_user.status_code == 404

            act("member")
            as_team_member = client.get(f"/api/v1/teams/{team_id}/members")
            assert as_team_member.status_code == 200
            assert {item["user_id"] for item in as_team_member.json()["items"]} == {
                data["owner_id"],
                data["member_id"],
            }

            act("owner")
            changed = client.patch(
                f"/api/v1/teams/{team_id}/members/{data['member_id']}",
                headers={"Idempotency-Key": f"team-role-{suffix}"},
                json={"role": "member"},
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["role"] == "member"

            act("member")
            denied_change = client.patch(
                f"/api/v1/teams/{team_id}/members/{data['owner_id']}",
                headers={"Idempotency-Key": f"team-role-denied-{suffix}"},
                json={"role": "member"},
            )
            assert denied_change.status_code == 403

            act("owner")
            limited = client.get(f"/api/v1/teams/{team_id}/members", params={"limit": 1})
            assert limited.status_code == 200
            assert len(limited.json()["items"]) == 1
            assert limited.json()["next_cursor"] is not None
            next_page = client.get(
                f"/api/v1/teams/{team_id}/members",
                params={"limit": 1, "cursor": limited.json()["next_cursor"]},
            )
            assert next_page.status_code == 200
            assert len(next_page.json()["items"]) == 1
            assert next_page.json()["next_cursor"] is None
            assert (
                client.get(
                    f"/api/v1/teams/{team_id}/members", params={"cursor": "not-a-number"}
                ).status_code
                == 400
            )

            remove_headers = {"Idempotency-Key": f"team-remove-{suffix}"}
            removed = client.delete(
                f"/api/v1/teams/{team_id}/members/{data['member_id']}",
                headers=remove_headers,
            )
            assert removed.status_code == 204
            replayed_remove = client.delete(
                f"/api/v1/teams/{team_id}/members/{data['member_id']}",
                headers=remove_headers,
            )
            assert replayed_remove.status_code == 204
            removed_again = client.delete(
                f"/api/v1/teams/{team_id}/members/{data['member_id']}",
                headers={"Idempotency-Key": f"team-remove-again-{suffix}"},
            )
            assert removed_again.status_code == 404

            act("member")
            assert client.get(f"/api/v1/teams/{team_id}/members").status_code == 403

            act("owner")
            second_team = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers={"Idempotency-Key": f"team-create-two-{suffix}"},
                json={"name": "Second Team", "slug": f"second-{suffix}"},
            )
            assert second_team.status_code == 201
            page = client.get(f"/api/v1/enterprises/{enterprise_id}/teams", params={"limit": 1})
            assert page.status_code == 200
            assert len(page.json()["items"]) == 1
            assert page.json()["next_cursor"] is not None
            second_page = client.get(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                params={"limit": 1, "cursor": page.json()["next_cursor"]},
            )
            assert second_page.status_code == 200
            assert len(second_page.json()["items"]) == 1
            assert second_page.json()["next_cursor"] is None

            audit = client.get(f"/api/v1/enterprises/{enterprise_id}/audit-events")
            assert audit.status_code == 200, audit.text
            _assert_schema("AuditEventListResponse", audit.json())
            actions = {event["action"] for event in audit.json()["items"]}
            assert {
                "enterprise.updated",
                "team.created",
                "team.member_added",
                "team.member_role_changed",
                "team.member_removed",
            } <= actions

            act("member")
            assert (
                client.get(f"/api/v1/enterprises/{enterprise_id}/audit-events").status_code == 403
            )
            act("outsider")
            assert (
                client.get(f"/api/v1/enterprises/{enterprise_id}/audit-events").status_code == 404
            )
    finally:
        _cleanup(settings, data)


def test_assuming_project_duties_and_disabling_serialize() -> None:
    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    enterprise_id, member_id = data["enterprise_id"], data["member_id"]

    async def run() -> None:
        database = create_database(settings)
        try:
            async with database.session_factory() as project, database.session_factory() as iam:

                async def assign() -> None:
                    await lock_active_project_users(
                        project, enterprise_id=enterprise_id, user_ids=[member_id]
                    )

                async def disable() -> User:
                    return await _lock_user_and_check_owners(
                        iam,
                        enterprise_id=enterprise_id,
                        user_id=member_id,
                        payload=EnterpriseUserUpdateRequest(status="disabled"),
                    )

                await assign()
                await iam.execute(text("SET LOCAL lock_timeout = '200ms'"))
                with pytest.raises(DBAPIError) as blocked:
                    await disable()
                assert blocked.value.orig.sqlstate == "55P03"
                await iam.rollback()
                await project.commit()

                member = await disable()
                await project.execute(text("SET LOCAL lock_timeout = '200ms'"))
                with pytest.raises(DBAPIError) as blocked:
                    await assign()
                assert blocked.value.orig.sqlstate == "55P03"
                await project.rollback()
                member.status = "disabled"
                await iam.commit()
                with pytest.raises(DomainError) as inactive:
                    await assign()
                assert inactive.value.code == "not_found"
                with pytest.raises(DomainError) as outsider:
                    await lock_active_project_users(
                        project, enterprise_id=enterprise_id, user_ids=[data["outsider_id"]]
                    )
                assert outsider.value.code == "not_found"
        finally:
            await database.dispose()

    try:
        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_unwired_offboarding_rejects_disable_but_preserves_owner_check() -> None:
    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    app = create_app(settings)
    app.dependency_overrides[get_current_principal] = lambda: _principal(
        data, user_id=data["owner_id"], email=data["owner_email"], role="owner"
    )
    url = f"/api/v1/enterprises/{data['enterprise_id']}/users"
    try:
        with TestClient(app) as client:
            for role, status, code in (
                ("owner", 409, "state_conflict"),
                ("member", 503, "dependency_unavailable"),
            ):
                response = client.patch(
                    f"{url}/{data[role + '_id']}",
                    headers={"Idempotency-Key": f"disable-{role}-{data['suffix']}"},
                    json={"status": "disabled"},
                )
                assert response.status_code == status, response.text
                assert response.json()["error"]["code"] == code
            assert {u["status"] for u in client.get(url).json()["items"]} == {"active"}
    finally:
        _cleanup(settings, data)


def test_iam_enterprise_users_and_team_update() -> None:
    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    offboarding_guard = _FakeOffboardingGuard()
    app = create_app(settings, user_offboarding_guard=offboarding_guard)
    holder: dict[str, AuthPrincipal] = {}
    principals = {
        "owner": _principal(
            data, user_id=data["owner_id"], email=data["owner_email"], role="owner"
        ),
        "member": _principal(
            data, user_id=data["member_id"], email=data["member_email"], role="member"
        ),
        "outsider": _principal(
            data,
            user_id=data["outsider_id"],
            email=data["outsider_email"],
            role="member",
            enterprise_id=data["other_enterprise_id"],
            enterprise_slug=data["other_enterprise_slug"],
        ),
    }
    holder["principal"] = principals["owner"]
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(role: str) -> None:
        holder["principal"] = principals[role]

    enterprise_id = data["enterprise_id"]
    suffix = data["suffix"]
    try:
        with TestClient(app) as client:
            act("owner")
            users = client.get(f"/api/v1/enterprises/{enterprise_id}/users")
            assert users.status_code == 200, users.text
            _assert_schema("EnterpriseUserListResponse", users.json())
            by_id = {item["id"]: item for item in users.json()["items"]}
            assert by_id[data["owner_id"]]["enterprise_role"] == "owner"
            assert by_id[data["member_id"]]["enterprise_role"] == "member"
            assert by_id[data["member_id"]]["status"] == "active"

            first_page = client.get(
                f"/api/v1/enterprises/{enterprise_id}/users", params={"limit": 1}
            )
            assert first_page.status_code == 200
            assert len(first_page.json()["items"]) == 1
            assert first_page.json()["next_cursor"] is not None
            second_page = client.get(
                f"/api/v1/enterprises/{enterprise_id}/users",
                params={"limit": 1, "cursor": first_page.json()["next_cursor"]},
            )
            assert second_page.status_code == 200
            assert len(second_page.json()["items"]) == 1
            assert second_page.json()["next_cursor"] is None
            assert {
                first_page.json()["items"][0]["id"],
                second_page.json()["items"][0]["id"],
            } == {data["owner_id"], data["member_id"]}

            act("member")
            assert client.get(f"/api/v1/enterprises/{enterprise_id}/users").status_code == 200
            denied = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['owner_id']}",
                headers={"Idempotency-Key": f"enterprise-user-denied-{suffix}"},
                json={"enterprise_role": "member"},
            )
            assert denied.status_code == 403

            act("outsider")
            assert client.get(f"/api/v1/enterprises/{enterprise_id}/users").status_code == 404

            act("owner")
            last_owner = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['owner_id']}",
                headers={"Idempotency-Key": f"enterprise-last-owner-{suffix}"},
                json={"enterprise_role": "member"},
            )
            assert last_owner.status_code == 409
            assert last_owner.json()["error"]["code"] == "state_conflict"

            empty_patch = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers={"Idempotency-Key": f"enterprise-user-empty-{suffix}"},
                json={},
            )
            assert empty_patch.status_code == 400
            assert empty_patch.json()["error"]["code"] == "validation_failed"

            user_headers = {"Idempotency-Key": f"enterprise-user-update-{suffix}"}
            changed = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers=user_headers,
                json={"enterprise_role": "admin", "status": "disabled"},
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["enterprise_role"] == "admin"
            assert changed.json()["status"] == "disabled"
            _assert_schema("EnterpriseUser", changed.json())
            replayed = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers=user_headers,
                json={"enterprise_role": "admin", "status": "disabled"},
            )
            assert replayed.status_code == 200
            assert replayed.json() == changed.json()
            conflict = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers=user_headers,
                json={"enterprise_role": "member"},
            )
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "idempotency_conflict"

            reactivated = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers={"Idempotency-Key": f"enterprise-user-reactivate-{suffix}"},
                json={"status": "active"},
            )
            assert reactivated.status_code == 200
            assert reactivated.json()["status"] == "active"
            assert reactivated.json()["enterprise_role"] == "admin"

            offboarding_guard.blockers = [
                OffboardingBlocker(
                    project_id="0193f60f-0600-7100-8000-000000000001",
                    reason="last_active_project_admin",
                )
            ]
            blocked_headers = {"Idempotency-Key": f"enterprise-user-blocked-{suffix}"}
            blocked = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers=blocked_headers,
                json={"status": "disabled"},
            )
            assert blocked.status_code == 409, blocked.text
            assert blocked.json()["error"]["code"] == "state_conflict"
            assert blocked.json()["error"]["details"]["blockers"] == [
                {
                    "project_id": "0193f60f-0600-7100-8000-000000000001",
                    "reason": "last_active_project_admin",
                }
            ]
            still_active = client.get(f"/api/v1/enterprises/{enterprise_id}/users")
            assert still_active.status_code == 200
            assert {item["id"]: item["status"] for item in still_active.json()["items"]}[
                data["member_id"]
            ] == "active"

            offboarding_guard.blockers = [
                OffboardingBlocker(
                    project_id="0193f60f-0600-7100-8000-000000000001",
                    reason="active_manager_owner",
                )
            ]
            manager = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers=blocked_headers,
                json={"status": "disabled"},
            )
            assert manager.status_code == 409, manager.text
            blocker = manager.json()["error"]["details"]["blockers"][0]
            assert blocker["reason"] == "active_manager_owner"
            offboarding_guard.blockers = []
            retried_disable = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers=blocked_headers,
                json={"status": "disabled"},
            )
            assert retried_disable.status_code == 200, retried_disable.text
            assert retried_disable.json()["status"] == "disabled"
            reactivated = client.patch(
                f"/api/v1/enterprises/{enterprise_id}/users/{data['member_id']}",
                headers={"Idempotency-Key": f"enterprise-user-reactivate-2-{suffix}"},
                json={"status": "active"},
            )
            assert reactivated.status_code == 200
            assert reactivated.json()["status"] == "active"

            created = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers={"Idempotency-Key": f"team-for-update-{suffix}"},
                json={"name": "Update Team", "slug": f"update-{suffix}"},
            )
            assert created.status_code == 201, created.text
            team_id = created.json()["id"]

            team_headers = {"Idempotency-Key": f"team-update-{suffix}"}
            team_updated = client.patch(
                f"/api/v1/teams/{team_id}",
                headers=team_headers,
                json={"name": "Renamed Team", "status": "archived"},
            )
            assert team_updated.status_code == 200, team_updated.text
            assert team_updated.json()["name"] == "Renamed Team"
            assert team_updated.json()["status"] == "archived"
            _assert_schema("Team", team_updated.json())
            replayed_team = client.patch(
                f"/api/v1/teams/{team_id}",
                headers=team_headers,
                json={"name": "Renamed Team", "status": "archived"},
            )
            assert replayed_team.status_code == 200
            assert replayed_team.json() == team_updated.json()
            team_conflict = client.patch(
                f"/api/v1/teams/{team_id}",
                headers=team_headers,
                json={"name": "Different Team"},
            )
            assert team_conflict.status_code == 409
            assert team_conflict.json()["error"]["code"] == "idempotency_conflict"

            empty_team_patch = client.patch(
                f"/api/v1/teams/{team_id}",
                headers={"Idempotency-Key": f"team-update-empty-{suffix}"},
                json={},
            )
            assert empty_team_patch.status_code == 400

            act("member")
            assert (
                client.patch(
                    f"/api/v1/teams/{team_id}",
                    headers={"Idempotency-Key": f"team-update-denied-{suffix}"},
                    json={"name": "Denied Team"},
                ).status_code
                == 403
            )
            act("outsider")
            assert (
                client.patch(
                    f"/api/v1/teams/{team_id}",
                    headers={"Idempotency-Key": f"team-update-hidden-{suffix}"},
                    json={"name": "Hidden Team"},
                ).status_code
                == 404
            )

            act("owner")
            audit = client.get(f"/api/v1/enterprises/{enterprise_id}/audit-events")
            assert audit.status_code == 200
            actions = {event["action"] for event in audit.json()["items"]}
            assert {"enterprise.user_updated", "team.updated"} <= actions
    finally:
        _cleanup(settings, data)


def test_permission_query_enterprise_and_team_roles() -> None:
    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    app = create_app(settings)
    holder: dict[str, AuthPrincipal] = {}
    principals = {
        "owner": _principal(
            data, user_id=data["owner_id"], email=data["owner_email"], role="owner"
        ),
        "member": _principal(
            data, user_id=data["member_id"], email=data["member_email"], role="member"
        ),
        "outsider": _principal(
            data,
            user_id=data["outsider_id"],
            email=data["outsider_email"],
            role="member",
            enterprise_id=data["other_enterprise_id"],
            enterprise_slug=data["other_enterprise_slug"],
        ),
    }
    holder["principal"] = principals["owner"]
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(role: str) -> None:
        holder["principal"] = principals[role]

    def query(client: TestClient, action: str, resource_type: str, resource_id: str):
        return client.post(
            "/api/v1/authz/query",
            json={
                "action": action,
                "resource": {"type": resource_type, "id": resource_id},
            },
        )

    enterprise_id = data["enterprise_id"]
    suffix = data["suffix"]
    try:
        with TestClient(app) as client:
            act("owner")
            result = query(client, "enterprise.read", "enterprise", enterprise_id)
            assert result.status_code == 200, result.text
            _assert_schema("PermissionDecision", result.json())
            assert result.json()["allowed"] is True
            assert result.json()["reason"] == "enterprise_role"
            assert result.json()["role"] == "owner"

            assert (
                query(client, "enterprise.manage", "enterprise", enterprise_id).json()["allowed"]
                is True
            )
            assert (
                query(client, "team.create", "enterprise", enterprise_id).json()["allowed"] is True
            )
            unknown = query(client, "enterprise.unknown", "enterprise", enterprise_id)
            assert unknown.status_code == 200
            assert unknown.json()["allowed"] is False
            assert unknown.json()["reason"] == "deny_by_default"
            assert unknown.json()["role"] is None

            invalid = client.post(
                "/api/v1/authz/query",
                json={
                    "action": "Not An Action",
                    "resource": {"type": "enterprise", "id": enterprise_id},
                },
            )
            assert invalid.status_code == 400
            assert invalid.json()["error"]["code"] == "validation_failed"

            missing = query(
                client,
                "team.member.read",
                "team",
                "00000000-0000-4000-8000-000000000000",
            )
            assert missing.status_code == 404

            act("member")
            member_read = query(client, "enterprise.read", "enterprise", enterprise_id)
            assert member_read.status_code == 200
            assert member_read.json()["allowed"] is True
            assert member_read.json()["role"] == "member"
            assert (
                query(client, "enterprise.manage", "enterprise", enterprise_id).json()["allowed"]
                is False
            )

            act("outsider")
            hidden = query(client, "enterprise.read", "enterprise", enterprise_id)
            assert hidden.status_code == 404

            act("owner")
            created = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers={"Idempotency-Key": f"authz-team-{suffix}"},
                json={"name": "Authz Team", "slug": f"authz-{suffix}"},
            )
            assert created.status_code == 201, created.text
            team_id = created.json()["id"]

            owner_team = query(client, "team.member.manage", "team", team_id)
            assert owner_team.status_code == 200
            assert owner_team.json()["allowed"] is True
            assert owner_team.json()["reason"] == "team_role"
            assert owner_team.json()["role"] == "owner"

            act("member")
            assert query(client, "team.member.read", "team", team_id).json()["allowed"] is False
            assert query(client, "team.manage", "team", team_id).json()["allowed"] is False

            act("owner")
            added = client.post(
                f"/api/v1/teams/{team_id}/members",
                headers={"Idempotency-Key": f"authz-member-{suffix}"},
                json={"user_id": data["member_id"], "role": "member"},
            )
            assert added.status_code == 201, added.text

            act("member")
            member_team_read = query(client, "team.member.read", "team", team_id)
            assert member_team_read.status_code == 200
            assert member_team_read.json()["allowed"] is True
            assert member_team_read.json()["role"] == "member"
            assert query(client, "team.member.manage", "team", team_id).json()["allowed"] is False

            act("owner")
            promoted = client.patch(
                f"/api/v1/teams/{team_id}/members/{data['member_id']}",
                headers={"Idempotency-Key": f"authz-promote-{suffix}"},
                json={"role": "admin"},
            )
            assert promoted.status_code == 200, promoted.text

            act("member")
            promoted_team = query(client, "team.manage", "team", team_id)
            assert promoted_team.status_code == 200
            assert promoted_team.json()["allowed"] is True
            assert promoted_team.json()["reason"] == "team_role"
            assert promoted_team.json()["role"] == "admin"

            act("owner")
            removed = client.delete(
                f"/api/v1/teams/{team_id}/members/{data['member_id']}",
                headers={"Idempotency-Key": f"authz-remove-{suffix}"},
            )
            assert removed.status_code == 204

            act("member")
            assert query(client, "team.member.read", "team", team_id).json()["allowed"] is False

            act("outsider")
            assert query(client, "team.member.read", "team", team_id).status_code == 404
    finally:
        _cleanup(settings, data)


def test_quota_policy_crud_permissions_and_effective_limit() -> None:
    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    app = create_app(settings)
    holder: dict[str, AuthPrincipal] = {}
    principals = {
        "owner": _principal(
            data, user_id=data["owner_id"], email=data["owner_email"], role="owner"
        ),
        "member": _principal(
            data, user_id=data["member_id"], email=data["member_email"], role="member"
        ),
        "outsider": _principal(
            data,
            user_id=data["outsider_id"],
            email=data["outsider_email"],
            role="member",
            enterprise_id=data["other_enterprise_id"],
            enterprise_slug=data["other_enterprise_slug"],
        ),
    }
    holder["principal"] = principals["owner"]
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(role: str) -> None:
        holder["principal"] = principals[role]

    enterprise_id = data["enterprise_id"]
    suffix = data["suffix"]
    try:
        with TestClient(app) as client:
            act("owner")
            empty = client.get(f"/api/v1/enterprises/{enterprise_id}/quota-policies")
            assert empty.status_code == 200, empty.text
            assert empty.json()["items"] == []

            act("member")
            assert (
                client.get(f"/api/v1/enterprises/{enterprise_id}/quota-policies").status_code == 403
            )
            act("outsider")
            assert (
                client.get(f"/api/v1/enterprises/{enterprise_id}/quota-policies").status_code == 404
            )

            act("owner")
            created_team = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers={"Idempotency-Key": f"quota-team-{suffix}"},
                json={"name": "Quota Team", "slug": f"quota-{suffix}"},
            )
            assert created_team.status_code == 201, created_team.text
            team_id = created_team.json()["id"]

            scopes = [
                ("enterprise", enterprise_id, 5, "enterprise"),
                ("team", team_id, 3, "team"),
                ("user", data["member_id"], 1, "user"),
            ]
            for scope_type, scope_id, value, suffix_label in scopes:
                response = client.put(
                    f"/api/v1/enterprises/{enterprise_id}/quota-policies/agent.concurrent_runs",
                    headers={"Idempotency-Key": f"quota-{suffix_label}-{suffix}"},
                    json={"scope_type": scope_type, "scope_id": scope_id, "value": value},
                )
                assert response.status_code == 200, response.text
                _assert_schema("QuotaPolicy", response.json())
                assert response.json()["scope_type"] == scope_type
                assert response.json()["value"] == value

            headers = {"Idempotency-Key": f"quota-replay-{suffix}"}
            payload = {
                "scope_type": "team",
                "scope_id": team_id,
                "value": 8,
            }
            saved = client.put(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies/project.worker_agents",
                headers=headers,
                json=payload,
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()["value"] == 8
            replay = client.put(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies/project.worker_agents",
                headers=headers,
                json=payload,
            )
            assert replay.status_code == 200
            assert replay.json() == saved.json()
            conflict = client.put(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies/project.worker_agents",
                headers=headers,
                json={**payload, "value": 9},
            )
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "idempotency_conflict"

            second = client.put(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies/project.worker_agents",
                headers={"Idempotency-Key": f"quota-second-{suffix}"},
                json={**payload, "value": 7},
            )
            assert second.status_code == 200
            assert second.json()["id"] == saved.json()["id"]
            assert second.json()["value"] == 7

            unknown = client.put(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies/unknown.quota",
                headers={"Idempotency-Key": f"quota-unknown-{suffix}"},
                json={"scope_type": "enterprise", "scope_id": enterprise_id, "value": 1},
            )
            assert unknown.status_code == 400
            assert unknown.json()["error"]["code"] == "validation_failed"

            bad_scope = client.put(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies/agent.concurrent_runs",
                headers={"Idempotency-Key": f"quota-scope-{suffix}"},
                json={
                    "scope_type": "team",
                    "scope_id": "00000000-0000-4000-8000-000000000000",
                    "value": 1,
                },
            )
            assert bad_scope.status_code == 404

            act("member")
            denied = client.put(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies/agent.concurrent_runs",
                headers={"Idempotency-Key": f"quota-denied-{suffix}"},
                json={"scope_type": "enterprise", "scope_id": enterprise_id, "value": 2},
            )
            assert denied.status_code == 403
            act("owner")

            filtered = client.get(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies",
                params={"key": "agent.concurrent_runs", "scope_type": "team"},
            )
            assert filtered.status_code == 200
            assert len(filtered.json()["items"]) == 1
            _assert_schema("QuotaPolicyListResponse", filtered.json())

            limited = client.get(
                f"/api/v1/enterprises/{enterprise_id}/quota-policies", params={"limit": 1}
            )
            assert limited.status_code == 200
            assert len(limited.json()["items"]) == 1
            assert limited.json()["next_cursor"] is not None

            audit = client.get(f"/api/v1/enterprises/{enterprise_id}/audit-events")
            assert audit.status_code == 200
            assert any(event["action"] == "quota.policy_updated" for event in audit.json()["items"])

        async def effective() -> None:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    from kyfab.modules.platform.quotas import resolve_effective_quota

                    for_user = await resolve_effective_quota(
                        session,
                        enterprise_id=enterprise_id,
                        key="agent.concurrent_runs",
                        team_ids=[team_id],
                        user_id=data["member_id"],
                    )
                    assert for_user.limit == 1
                    assert for_user.source.scope_type == "user"
                    for_team = await resolve_effective_quota(
                        session,
                        enterprise_id=enterprise_id,
                        key="agent.concurrent_runs",
                        team_ids=[team_id],
                    )
                    assert for_team.limit == 3
                    for_enterprise = await resolve_effective_quota(
                        session,
                        enterprise_id=enterprise_id,
                        key="agent.concurrent_runs",
                    )
                    assert for_enterprise.limit == 5
                    default = await resolve_effective_quota(
                        session,
                        enterprise_id=enterprise_id,
                        key="user.active_agents",
                    )
                    assert default.limit == 10
                    assert default.source is None
            finally:
                await database.dispose()

        import asyncio

        asyncio.run(effective())
    finally:
        _cleanup(settings, data)


def test_inbox_listing_unread_counts_and_idempotent_read() -> None:
    from datetime import UTC, datetime, timedelta

    from kyfab.modules.platform.notifications import append_notification

    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)

    async def insert_notifications() -> None:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                now = datetime.now(UTC)
                append_notification(
                    session,
                    enterprise_id=data["enterprise_id"],
                    user_id=data["owner_id"],
                    notification_type="quota.warning",
                    payload={"title": "Older owner notification", "summary": "older"},
                    created_at=now - timedelta(minutes=2),
                )
                append_notification(
                    session,
                    enterprise_id=data["enterprise_id"],
                    user_id=data["owner_id"],
                    notification_type="task.execution_authorization_requested",
                    payload={
                        "title": "Newer owner notification",
                        "summary": "newer",
                        "project_id": "0193f60f-0600-73ba-8dba-25e5d557e71d",
                        "resource_type": "task",
                        "resource_id": "owner-notification-resource",
                    },
                    created_at=now - timedelta(minutes=1),
                )
                append_notification(
                    session,
                    enterprise_id=data["enterprise_id"],
                    user_id=data["member_id"],
                    notification_type="system.notice",
                    payload={"title": "Member-only notification"},
                    created_at=now,
                )
                await session.commit()
        finally:
            await database.dispose()

    asyncio.run(insert_notifications())

    app = create_app(settings)
    holder: dict[str, AuthPrincipal] = {}
    principals = {
        "owner": _principal(
            data, user_id=data["owner_id"], email=data["owner_email"], role="owner"
        ),
        "member": _principal(
            data, user_id=data["member_id"], email=data["member_email"], role="member"
        ),
        "outsider": _principal(
            data,
            user_id=data["outsider_id"],
            email=data["outsider_email"],
            role="member",
            enterprise_id=data["other_enterprise_id"],
            enterprise_slug=data["other_enterprise_slug"],
        ),
    }
    holder["principal"] = principals["owner"]
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(role: str) -> None:
        holder["principal"] = principals[role]

    suffix = data["suffix"]
    try:
        with TestClient(app) as client:
            act("owner")
            inbox = client.get("/api/v1/me/inbox")
            assert inbox.status_code == 200, inbox.text
            _assert_schema("NotificationListResponse", inbox.json())
            assert inbox.json()["unread_count"] == 2
            assert [item["payload"]["title"] for item in inbox.json()["items"]] == [
                "Newer owner notification",
                "Older owner notification",
            ]
            newer_id = inbox.json()["items"][0]["id"]
            older_id = inbox.json()["items"][1]["id"]

            limited = client.get("/api/v1/me/inbox", params={"limit": 1})
            assert limited.status_code == 200
            assert len(limited.json()["items"]) == 1
            assert limited.json()["next_cursor"] is not None
            next_page = client.get(
                "/api/v1/me/inbox",
                params={"limit": 1, "cursor": limited.json()["next_cursor"]},
            )
            assert next_page.status_code == 200
            assert len(next_page.json()["items"]) == 1
            assert next_page.json()["next_cursor"] is None

            unread = client.get("/api/v1/me/inbox", params={"unread_only": "true"})
            assert unread.status_code == 200
            assert unread.json()["unread_count"] == 2
            assert len(unread.json()["items"]) == 2

            read_headers = {"Idempotency-Key": f"read-notification-{suffix}"}
            read = client.post(f"/api/v1/me/inbox/{newer_id}/read", headers=read_headers)
            assert read.status_code == 200, read.text
            assert read.json()["id"] == newer_id
            assert read.json()["read_at"] is not None
            _assert_schema("Notification", read.json())
            replay = client.post(f"/api/v1/me/inbox/{newer_id}/read", headers=read_headers)
            assert replay.status_code == 200
            assert replay.json() == read.json()
            replay_again = client.post(
                f"/api/v1/me/inbox/{newer_id}/read",
                headers={"Idempotency-Key": f"read-notification-{suffix}"},
            )
            assert replay_again.status_code == 200
            assert replay_again.json() == read.json()

            after = client.get("/api/v1/me/inbox")
            assert after.status_code == 200
            assert after.json()["unread_count"] == 1
            assert len(after.json()["items"]) == 2
            unread_after = client.get("/api/v1/me/inbox", params={"unread_only": "true"})
            assert [item["id"] for item in unread_after.json()["items"]] == [older_id]
            assert unread_after.json()["unread_count"] == 1

            act("member")
            member_inbox = client.get("/api/v1/me/inbox")
            assert member_inbox.status_code == 200
            assert member_inbox.json()["unread_count"] == 1
            assert member_inbox.json()["items"][0]["payload"]["title"] == (
                "Member-only notification"
            )
            member_notification_id = member_inbox.json()["items"][0]["id"]

            act("owner")
            hidden = client.post(
                f"/api/v1/me/inbox/{member_notification_id}/read",
                headers={"Idempotency-Key": f"read-hidden-{suffix}"},
            )
            assert hidden.status_code == 404
            missing = client.post(
                "/api/v1/me/inbox/00000000-0000-4000-8000-000000000000/read",
                headers={"Idempotency-Key": f"read-missing-{suffix}"},
            )
            assert missing.status_code == 404
    finally:
        _cleanup(settings, data)


def test_notification_worker_checkpoint_and_dedupe() -> None:
    from datetime import UTC, datetime

    from sqlalchemy import func, select

    from kyfab.modules.platform.models import Notification, OutboxCheckpoint, OutboxEvent
    from kyfab.modules.platform.notification_worker import (
        NotificationIntent,
        NotificationWorker,
    )
    from kyfab.modules.platform.notifications import (
        NotificationPayload,
        notification_dedupe_key,
    )
    from kyfab.modules.platform.outbox import append_outbox_event

    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    consumer_name = f"notifications-test-{data['suffix']}"
    event_type = "test.notification_requested"
    notification_type = "quota.warning"

    worker = NotificationWorker(consumer_name)

    async def handler(event: OutboxEvent) -> list[NotificationIntent]:
        return [
            NotificationIntent(
                user_id=data["owner_id"],
                notification_type=notification_type,
                payload=NotificationPayload(title="Projected from outbox"),
                dedupe_key=notification_dedupe_key(
                    event_id=event.id,
                    user_id=data["owner_id"],
                    notification_type=notification_type,
                ),
            )
        ]

    worker.register_handler(event_type, handler)

    async def exercise() -> None:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                watermark = await session.scalar(
                    select(OutboxEvent.id).order_by(OutboxEvent.id.desc()).limit(1)
                )
                event = append_outbox_event(
                    session,
                    enterprise_id=data["enterprise_id"],
                    aggregate_type="test",
                    aggregate_id="notification-worker-test",
                    event_type=event_type,
                    payload={"source": "integration"},
                )
                await session.commit()
                event_id = event.id
                session.add(
                    OutboxCheckpoint(
                        name=consumer_name,
                        last_event_id=watermark,
                        updated_at=datetime.now(UTC),
                    )
                )
                await session.commit()

            processed = await worker.run_once(database.session_factory)
            assert processed == 1
            assert await worker.run_once(database.session_factory) == 0

            expected_dedupe = notification_dedupe_key(
                event_id=event_id,
                user_id=data["owner_id"],
                notification_type=notification_type,
            )
            async with database.session_factory() as session:
                notifications = list(
                    await session.scalars(
                        select(Notification).where(Notification.dedupe_key == expected_dedupe)
                    )
                )
                assert len(notifications) == 1
                assert notifications[0].type == notification_type
                assert notifications[0].source_event_id == event_id
                checkpoint = await session.get(OutboxCheckpoint, consumer_name)
                assert checkpoint is not None
                assert checkpoint.last_event_id == event_id
                # Simulate a crash/retry of a previously committed batch.
                checkpoint.last_event_id = watermark
                await session.commit()

            assert await worker.run_once(database.session_factory) == 1
            async with database.session_factory() as session:
                duplicate_count = await session.scalar(
                    select(func.count())
                    .select_from(Notification)
                    .where(Notification.dedupe_key == expected_dedupe)
                )
                assert duplicate_count == 1
        finally:
            await database.dispose()

    try:
        asyncio.run(exercise())
    finally:
        _cleanup(settings, data)


def test_runtime_registration_token_permissions_replay_and_consumption() -> None:
    from datetime import timedelta

    from sqlalchemy import select

    from kyfab.modules.iam.models import RuntimeRegistrationToken
    from kyfab.modules.iam.service_credentials import (
        InvalidServiceCredentialError,
        consume_runtime_registration_token,
    )
    from kyfab.modules.iam.tokens import hash_token
    from kyfab.modules.platform.models import IdempotencyKey

    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)
    app = create_app(settings)
    holder: dict[str, AuthPrincipal] = {}
    principals = {
        "owner": _principal(
            data, user_id=data["owner_id"], email=data["owner_email"], role="owner"
        ),
        "member": _principal(
            data, user_id=data["member_id"], email=data["member_email"], role="member"
        ),
        "outsider": _principal(
            data,
            user_id=data["outsider_id"],
            email=data["outsider_email"],
            role="member",
            enterprise_id=data["other_enterprise_id"],
            enterprise_slug=data["other_enterprise_slug"],
        ),
    }
    holder["principal"] = principals["owner"]
    app.dependency_overrides[get_current_principal] = lambda: holder["principal"]

    def act(role: str) -> None:
        holder["principal"] = principals[role]

    enterprise_id = data["enterprise_id"]
    suffix = data["suffix"]
    self_key = f"runtime-self-{suffix}"
    team_key = f"runtime-team-{suffix}"
    self_payload = {"owner_type": "user", "owner_id": data["owner_id"]}
    try:
        with TestClient(app) as client:
            act("owner")
            team_response = client.post(
                f"/api/v1/enterprises/{enterprise_id}/teams",
                headers={"Idempotency-Key": f"runtime-team-create-{suffix}"},
                json={"name": "Runtime Team", "slug": f"runtime-{suffix}"},
            )
            assert team_response.status_code == 201, team_response.text
            team_id = team_response.json()["id"]
            team_payload = {"owner_type": "team", "owner_id": team_id}

            created = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": self_key},
                json=self_payload,
            )
            assert created.status_code == 201, created.text
            _assert_schema("RuntimeRegistrationToken", created.json())
            token = created.json()["token"]
            token_id = created.json()["id"]
            assert token.startswith("kfrt_")
            assert created.json()["token_type"] == "Bearer"
            assert created.json()["owner_id"] == data["owner_id"]

            replay = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": self_key},
                json=self_payload,
            )
            assert replay.status_code == 201
            assert replay.json() == created.json()

            conflict = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": self_key},
                json=team_payload,
            )
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "idempotency_conflict"

            other_user = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": f"runtime-other-{suffix}"},
                json={"owner_type": "user", "owner_id": data["member_id"]},
            )
            assert other_user.status_code == 403

            missing_user = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": f"runtime-missing-{suffix}"},
                json={"owner_type": "user", "owner_id": new_id()},
            )
            assert missing_user.status_code == 404

            owner_team = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": f"runtime-owner-team-{suffix}"},
                json=team_payload,
            )
            assert owner_team.status_code == 201, owner_team.text

            act("member")
            denied = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": f"runtime-denied-{suffix}"},
                json=team_payload,
            )
            assert denied.status_code == 403

            act("owner")
            added = client.post(
                f"/api/v1/teams/{team_id}/members",
                headers={"Idempotency-Key": f"runtime-add-admin-{suffix}"},
                json={"user_id": data["member_id"], "role": "admin"},
            )
            assert added.status_code == 201, added.text

            act("member")
            team_created = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": team_key},
                json=team_payload,
            )
            assert team_created.status_code == 201, team_created.text
            team_token = team_created.json()["token"]

            act("outsider")
            hidden = client.post(
                f"/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
                headers={"Idempotency-Key": f"runtime-hidden-{suffix}"},
                json=team_payload,
            )
            assert hidden.status_code == 404

        async def consume() -> None:
            database = create_database(settings)
            try:
                async with database.session_factory() as session:
                    record = await session.get(RuntimeRegistrationToken, token_id)
                    assert record is not None
                    assert record.token_hash == hash_token(token)
                    assert token not in record.token_hash
                    idem = await session.scalar(
                        select(IdempotencyKey).where(
                            IdempotencyKey.enterprise_id == enterprise_id,
                            IdempotencyKey.actor_id == data["owner_id"],
                            IdempotencyKey.scope
                            == f"enterprise.runtime-registration-tokens.create:{enterprise_id}",
                            IdempotencyKey.key == self_key,
                        )
                    )
                    assert idem is not None
                    assert idem.response_body is not None
                    assert idem.response_body["token"] == ""
                    assert token not in json.dumps(idem.response_body)

                    consumed = await consume_runtime_registration_token(session, token)
                    assert consumed.id == token_id
                    await session.commit()
                    with pytest.raises(InvalidServiceCredentialError):
                        await consume_runtime_registration_token(session, token)

                    team_record = await session.scalar(
                        select(RuntimeRegistrationToken).where(
                            RuntimeRegistrationToken.token_hash == hash_token(team_token)
                        )
                    )
                    assert team_record is not None
                    with pytest.raises(InvalidServiceCredentialError):
                        await consume_runtime_registration_token(
                            session,
                            team_token,
                            now=team_record.expires_at + timedelta(seconds=1),
                        )
            finally:
                await database.dispose()

        asyncio.run(consume())
    finally:
        _cleanup(settings, data)


def test_quota_policy_concurrent_upsert_is_atomic() -> None:
    from datetime import UTC, datetime

    from sqlalchemy import func, select

    from kyfab.modules.platform.models import QuotaPolicy
    from kyfab.modules.platform.quotas import upsert_quota_policy

    settings = Settings(environment="test", _env_file=None)
    data = _seed(settings)

    async def exercise() -> None:
        database = create_database(settings)
        try:

            async def write(value: int) -> str:
                async with database.session_factory() as session:
                    result = await upsert_quota_policy(
                        session,
                        enterprise_id=data["enterprise_id"],
                        scope_type="enterprise",
                        scope_id=data["enterprise_id"],
                        key="project.worker_agents",
                        value=value,
                        updated_by_user_id=data["owner_id"],
                        now=datetime.now(UTC),
                    )
                    await session.commit()
                    return result.policy.id

            ids = await asyncio.gather(write(7), write(8))
            assert ids[0] == ids[1]
            async with database.session_factory() as session:
                count = await session.scalar(
                    select(func.count())
                    .select_from(QuotaPolicy)
                    .where(
                        QuotaPolicy.enterprise_id == data["enterprise_id"],
                        QuotaPolicy.key == "project.worker_agents",
                    )
                )
                assert count == 1
        finally:
            await database.dispose()

    try:
        asyncio.run(exercise())
    finally:
        _cleanup(settings, data)
