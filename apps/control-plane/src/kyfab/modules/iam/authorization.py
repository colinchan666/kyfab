"""A-05 permission Query and Guard policy implementation.

The initial policy resolves the A-owned enterprise and team resources. Project,
agent, runtime, task, run, and knowledge resource checks are added by their
owning module slices when those tables are available; they must use this same
policy service and the project-role primitives below rather than building a
second role model.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.modules.iam.models import Enterprise, Team, TeamMembership, User
from kyfab.modules.iam.service import AuthPrincipal

PermissionReason = Literal[
    "enterprise_role",
    "team_role",
    "project_role",
    "resource_owner",
    "resource_grant",
    "task_responsibility",
    "run_scope",
    "deny_by_default",
]
PermissionRole = Literal["owner", "admin", "member", "viewer"]

ENTERPRISE_ROLES = frozenset({"owner", "admin", "member"})
ENTERPRISE_MANAGER_ROLES = frozenset({"owner", "admin"})
TEAM_ROLES = frozenset({"owner", "admin", "member"})
TEAM_MANAGER_ROLES = frozenset({"owner", "admin"})


class EnterpriseAction(StrEnum):
    READ = "enterprise.read"
    MANAGE = "enterprise.manage"
    USER_MANAGE = "enterprise.user.manage"
    AUDIT_READ = "enterprise.audit.read"
    TEAM_CREATE = "team.create"


class TeamAction(StrEnum):
    MANAGE = "team.manage"
    MEMBER_READ = "team.member.read"
    MEMBER_MANAGE = "team.member.manage"
    RUNTIME_REGISTRATION_TOKEN_CREATE = "runtime_registration_token.create"


ENTERPRISE_ACTION_ROLES: dict[EnterpriseAction, frozenset[str]] = {
    EnterpriseAction.READ: ENTERPRISE_ROLES,
    EnterpriseAction.MANAGE: ENTERPRISE_MANAGER_ROLES,
    EnterpriseAction.USER_MANAGE: ENTERPRISE_MANAGER_ROLES,
    EnterpriseAction.AUDIT_READ: ENTERPRISE_MANAGER_ROLES,
    EnterpriseAction.TEAM_CREATE: ENTERPRISE_MANAGER_ROLES,
}

TEAM_ACTION_ROLES: dict[TeamAction, frozenset[str]] = {
    TeamAction.MANAGE: TEAM_MANAGER_ROLES,
    TeamAction.MEMBER_READ: TEAM_ROLES,
    TeamAction.MEMBER_MANAGE: TEAM_MANAGER_ROLES,
    TeamAction.RUNTIME_REGISTRATION_TOKEN_CREATE: TEAM_MANAGER_ROLES,
}

# Actions a team may authorize that an enterprise manager may also perform
# without team membership.
TEAM_ACTION_ENTERPRISE_ROLES: dict[TeamAction, frozenset[str]] = {
    TeamAction.RUNTIME_REGISTRATION_TOKEN_CREATE: ENTERPRISE_MANAGER_ROLES,
}
USER_SELF_ACTIONS: frozenset[str] = frozenset({TeamAction.RUNTIME_REGISTRATION_TOKEN_CREATE.value})


def _parse_enterprise_action(action: str) -> EnterpriseAction | None:
    try:
        return EnterpriseAction(action)
    except ValueError:
        return None


def _parse_team_action(action: str) -> TeamAction | None:
    try:
        return TeamAction(action)
    except ValueError:
        return None


def enterprise_role_allows(role: str, action: str) -> bool:
    if role not in ENTERPRISE_ROLES:
        return False
    parsed = _parse_enterprise_action(action)
    return parsed is not None and role in ENTERPRISE_ACTION_ROLES.get(parsed, frozenset())


def team_role_allows(role: str, action: str) -> bool:
    if role not in TEAM_ROLES:
        return False
    parsed = _parse_team_action(action)
    return parsed is not None and role in TEAM_ACTION_ROLES.get(parsed, frozenset())


def enterprise_manager_allows_team_action(role: str, action: str) -> bool:
    parsed = _parse_team_action(action)
    return parsed is not None and role in TEAM_ACTION_ENTERPRISE_ROLES.get(parsed, frozenset())


PROJECT_VIEW_ACTIONS = frozenset(
    {
        "project.read",
        "project.agent.read",
        "project.task.read",
        "run.read",
    }
)
PROJECT_MANAGER_ACTIONS = frozenset(
    {
        "project.manage",
        "project.member.manage",
        "project.agent.manage",
        "project.audit.read",
        "project.knowledge.manage",
    }
)
PROJECT_ROLE_ACTIONS: dict[str, frozenset[str]] = {
    **{
        action: frozenset({"owner", "admin", "member", "viewer"}) for action in PROJECT_VIEW_ACTIONS
    },
    **{action: frozenset({"owner", "admin"}) for action in PROJECT_MANAGER_ACTIONS},
    "project.task.create": frozenset({"owner", "admin", "member"}),
}


def project_role_allows(role: str, action: str) -> bool:
    """Return the pure project-role projection for an action.

    Relationship checks (task human responsibility, resource ownership,
    explicit resource grants, and Run scope) are evaluated by the resource
    resolver in addition to this projection.
    """

    return role in PROJECT_ROLE_ACTIONS.get(action, frozenset())


@dataclass(frozen=True, slots=True)
class PermissionResult:
    allowed: bool
    reason: PermissionReason
    role: PermissionRole | None


def _deny() -> PermissionResult:
    return PermissionResult(allowed=False, reason="deny_by_default", role=None)


def _allow(reason: PermissionReason, role: str | None = None) -> PermissionResult:
    return PermissionResult(
        allowed=True,
        reason=reason,
        role=cast(PermissionRole | None, role),
    )


def _not_found() -> DomainError:
    return DomainError("not_found", "Resource not found")


class AuthorizationService:
    """Evaluate Query decisions and enforce the same policy as Guard."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def require_runtime_registration_owner(
        self,
        principal: AuthPrincipal,
        *,
        owner_type: str,
        owner_id: str,
    ) -> PermissionResult:
        """Guard creation of a runtime registration token for its owner."""

        if owner_type not in {"user", "team"}:
            raise _not_found()
        return await self.require(
            principal,
            action="runtime_registration_token.create",
            resource_type=owner_type,
            resource_id=owner_id,
        )

    async def query(
        self,
        principal: AuthPrincipal,
        *,
        action: str,
        resource_type: str,
        resource_id: str,
    ) -> PermissionResult:
        """Resolve one resource in the caller's tenant and evaluate an action."""

        handlers: dict[
            str,
            Callable[[AuthPrincipal, str, str], Awaitable[PermissionResult]],
        ] = {
            "enterprise": self._query_enterprise_resource,
            "team": self._query_team_resource,
            "user": self._query_user_resource,
        }
        handler = handlers.get(resource_type)
        if handler is None:
            raise _not_found()
        return await handler(principal, action, resource_id)

    async def _query_enterprise_resource(
        self,
        principal: AuthPrincipal,
        action: str,
        resource_id: str,
    ) -> PermissionResult:
        enterprise = await self._resolve_enterprise(principal, resource_id)
        return self.evaluate_enterprise(principal, enterprise, action)

    async def _query_team_resource(
        self,
        principal: AuthPrincipal,
        action: str,
        resource_id: str,
    ) -> PermissionResult:
        team = await self._resolve_team(principal, resource_id)
        membership = await self._get_membership(team.id, principal.user_id)
        return self.evaluate_team(principal, team, action, membership)

    async def _query_user_resource(
        self,
        principal: AuthPrincipal,
        action: str,
        resource_id: str,
    ) -> PermissionResult:
        user = await self._resolve_user(principal, resource_id)
        return self.evaluate_user(principal, user, action)

    async def require(
        self,
        principal: AuthPrincipal,
        *,
        action: str,
        resource_type: str,
        resource_id: str,
    ) -> PermissionResult:
        """Guard an action or raise ``403 forbidden``."""

        result = await self.query(
            principal,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
        )
        self._raise_if_denied(result)
        return result

    def require_enterprise(
        self,
        principal: AuthPrincipal,
        enterprise: Enterprise,
        action: str,
    ) -> PermissionResult:
        """Guard an action after the route has resolved an enterprise."""

        result = self.evaluate_enterprise(principal, enterprise, action)
        self._raise_if_denied(result)
        return result

    def require_team(
        self,
        principal: AuthPrincipal,
        team: Team,
        membership: TeamMembership | None,
        action: str,
    ) -> PermissionResult:
        """Guard an action after the route has resolved team membership."""

        result = self.evaluate_team(principal, team, action, membership)
        self._raise_if_denied(result)
        return result

    @staticmethod
    def _raise_if_denied(result: PermissionResult) -> None:
        if not result.allowed:
            raise DomainError("forbidden", "Insufficient permissions")

    async def _resolve_enterprise(
        self,
        principal: AuthPrincipal,
        resource_id: str,
    ) -> Enterprise:
        if resource_id != principal.enterprise_id:
            raise _not_found()
        enterprise = await self._session.get(Enterprise, resource_id)
        if enterprise is None:
            raise _not_found()
        return enterprise

    async def _resolve_team(self, principal: AuthPrincipal, resource_id: str) -> Team:
        team = await self._session.scalar(
            select(Team).where(
                Team.id == resource_id,
                Team.enterprise_id == principal.enterprise_id,
            )
        )
        if team is None:
            raise _not_found()
        return team

    async def _resolve_user(self, principal: AuthPrincipal, resource_id: str) -> User:
        user = await self._session.scalar(
            select(User).where(
                User.id == resource_id,
                User.enterprise_id == principal.enterprise_id,
            )
        )
        if user is None:
            raise _not_found()
        return user

    async def _get_membership(self, team_id: str, user_id: str) -> TeamMembership | None:
        return await self._session.scalar(
            select(TeamMembership).where(
                TeamMembership.team_id == team_id,
                TeamMembership.user_id == user_id,
            )
        )

    @staticmethod
    def evaluate_user(
        principal: AuthPrincipal,
        user: User,
        action: str,
    ) -> PermissionResult:
        if user.enterprise_id != principal.enterprise_id:
            raise _not_found()
        if action in USER_SELF_ACTIONS and user.id == principal.user_id:
            return _allow("resource_owner")
        return _deny()

    @staticmethod
    def evaluate_enterprise(
        principal: AuthPrincipal,
        enterprise: Enterprise,
        action: str,
    ) -> PermissionResult:
        if enterprise.id != principal.enterprise_id:
            raise _not_found()
        if enterprise.status != "active":
            return _deny()
        role = principal.enterprise_role
        if role not in ENTERPRISE_ROLES:
            return _deny()
        if enterprise_role_allows(role, action):
            return _allow("enterprise_role", role)
        return _deny()

    @staticmethod
    def evaluate_team(
        principal: AuthPrincipal,
        team: Team,
        action: str,
        membership: TeamMembership | None,
    ) -> PermissionResult:
        if team.enterprise_id != principal.enterprise_id:
            raise _not_found()
        if enterprise_manager_allows_team_action(principal.enterprise_role, action):
            return _allow("enterprise_role", principal.enterprise_role)
        if membership is None:
            return _deny()
        role = membership.role
        if team_role_allows(role, action):
            return _allow("team_role", role)
        return _deny()
