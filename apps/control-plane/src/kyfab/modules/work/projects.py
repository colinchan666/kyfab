"""Project and project-member use cases (C-02).

Write paths lock the project row FOR UPDATE (and, when touching tasks, lock
task rows next — project -> task order, never the reverse). Read paths run
without row locks. Every method enforces tenant isolation (cross-enterprise
resources resolve to 404), checks project roles through the A-05
``project_role_allows`` primitive, and appends audit events through the
shared platform audit/outbox helpers in the same transaction.

The manager Agent binding row lives in ``agent.project_agent_bindings``
owned by B (B-03). C-03 orchestrates binding creation and atomic replacement
in the project transaction through ``ManagerBindingPort`` so C never imports
or migrates B's tables directly.
"""

from datetime import UTC, datetime
from typing import Any, Literal, get_args

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.iam.authorization import project_role_allows
from kyfab.modules.iam.models import Team, TeamMembership, User
from kyfab.modules.iam.offboarding import lock_active_project_users
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.audit import append_audit_event
from kyfab.modules.work.bindings import ManagerBindingInfo, ManagerBindingPort
from kyfab.modules.work.events import append_task_outbox_event
from kyfab.modules.work.models import (
    Project,
    ProjectMember,
    Task,
    TaskAcceptance,
    TaskExecutionAuthorization,
)
from kyfab.modules.work.settings import validate_project_settings
from kyfab.modules.work.state_machine import (
    ACCEPTANCE_ACCEPTED,
    ACCEPTANCE_OFFERED,
    AUTHORIZATION_APPROVED,
    AUTHORIZATION_PENDING,
    AUTHORIZATION_REVOKED,
    TASK_COMMAND_POLICIES,
    apply_transitions,
    assert_command_allowed,
    decline_offer,
    supersede_acceptance,
)

ProjectRole = Literal["owner", "admin", "member", "viewer"]
PROJECT_ROLES = get_args(ProjectRole)
# Derived from the A-05 action table rather than maintained as a second role list.
MANAGER_ROLES = tuple(
    role for role in PROJECT_ROLES if project_role_allows(role, "project.member.manage")
)
TASK_ACTIVE_STATUSES = (
    "open",
    "offered",
    "accepted",
    "pending_authorization",
    "authorized",
    "in_progress",
    "in_review",
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _not_found(message: str = "Project not found") -> DomainError:
    return DomainError("not_found", message)


class ProjectService:
    """Use cases for projects and their members."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        binding_port: ManagerBindingPort | None = None,
    ) -> None:
        self._session = session
        self._binding_port = binding_port

    # --- reads -------------------------------------------------------------

    async def get_project(self, project_id: str, principal: AuthPrincipal) -> Project:
        project = await self._require_project(project_id, principal, for_update=False)
        membership = await self._get_membership(project.id, principal.user_id)
        if membership is None:
            raise DomainError("forbidden", "Project membership is required")
        return project

    async def require_admin(
        self, project_id: str, principal: AuthPrincipal, action: str = "project.manage"
    ) -> Project:
        """Resolve the project and require a role allowed to run ``action``."""

        project = await self._require_project(project_id, principal, for_update=False)
        await self._require_project_action(project, principal, action)
        return project

    async def list_members(
        self,
        project_id: str,
        principal: AuthPrincipal,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ProjectMember]:
        project = await self._require_project(project_id, principal, for_update=False)
        membership = await self._get_membership(project.id, principal.user_id)
        if membership is None:
            raise DomainError("forbidden", "Project membership is required")
        query = (
            select(ProjectMember)
            .where(ProjectMember.project_id == project.id)
            .order_by(ProjectMember.created_at, ProjectMember.id)
            .offset(offset)
        )
        if limit is not None:
            query = query.limit(limit)
        return list(await self._session.scalars(query))

    # --- commands ------------------------------------------------------------

    async def create_project(
        self,
        *,
        principal: AuthPrincipal,
        team_id: str,
        name: str,
        description: str | None,
        settings: dict[str, Any],
        manager_agent_id: str,
        manager_agent_version_id: str,
    ) -> tuple[Project, ProjectMember]:
        """Create the project, owner membership, and manager binding atomically.

        The caller must be an active member of the team; cross-enterprise
        teams resolve to 404. ``binding_port`` is mandatory (fail-closed):
        without it raises ``dependency_unavailable`` (HTTP 503) rather than
        creating a project without a real manager binding.
        """

        port = self._require_binding_port()
        clean_settings = validate_project_settings(settings)
        # ADR 0006 lock order: user rows before team/project rows. The creator
        # becomes project owner, so serialize with IAM user disable.
        await lock_active_project_users(
            self._session,
            enterprise_id=principal.enterprise_id,
            user_ids=(principal.user_id,),
        )
        team = await self._session.scalar(
            select(Team)
            .where(Team.id == team_id, Team.enterprise_id == principal.enterprise_id)
            .with_for_update()
        )
        if team is None or team.status != "active":
            raise _not_found("Team not found")
        membership = await self._session.scalar(
            select(TeamMembership).where(
                TeamMembership.team_id == team.id,
                TeamMembership.user_id == principal.user_id,
            )
        )
        if membership is None:
            raise DomainError("forbidden", "Only team members may create projects")
        project = Project(
            enterprise_id=principal.enterprise_id,
            team_id=team.id,
            name=name,
            description=description,
            status="active",
            settings=clean_settings,
            created_by_user_id=principal.user_id,
            manager_agent_id=manager_agent_id,
            manager_agent_version_id=manager_agent_version_id,
            manager_binding_id=new_id(),
        )
        self._session.add(project)
        await self._session.flush()
        creator_membership = ProjectMember(
            enterprise_id=principal.enterprise_id,
            project_id=project.id,
            user_id=principal.user_id,
            role="owner",
        )
        self._session.add(creator_membership)
        await self._session.flush()
        await port.create_manager_binding(
            self._session,
            binding_id=project.manager_binding_id,
            enterprise_id=project.enterprise_id,
            project_id=project.id,
            agent_id=manager_agent_id,
            agent_version_id=manager_agent_version_id,
            owner_user_id=principal.user_id,
            created_by_user_id=principal.user_id,
        )
        append_audit_event(
            self._session,
            enterprise_id=principal.enterprise_id,
            actor_id=principal.user_id,
            action="project.created",
            resource_type="project",
            resource_id=project.id,
            team_id=team.id,
            project_id=project.id,
            metadata={"name": project.name, "manager_binding_id": project.manager_binding_id},
        )
        return project, creator_membership

    async def update_project(
        self,
        *,
        principal: AuthPrincipal,
        project_id: str,
        expected_version: int,
        name: str | None = None,
        description: str | None = None,
        clear_description: bool = False,
        status: str | None = None,
        settings: dict[str, Any] | None = None,
    ) -> Project:
        """Update project fields; archiving is one-way (admin only).

        ``expected_version`` is checked under the project row lock; stale
        versions fail with 409 ``state_conflict``. ``state_version`` bumps
        only on a real change (a same-status archive no-op does not bump).
        ``clear_description`` distinguishes an explicit null from an omitted
        field (the contract's ProjectUpdate.description allows null to clear).
        """

        project = await self._require_project(project_id, principal)
        await self._require_project_action(project, principal, "project.manage")
        if project.state_version != expected_version:
            raise DomainError(
                "state_conflict",
                "expected_version does not match current state_version",
                details={"expected_version": expected_version, "current": project.state_version},
            )
        archived = project.status == "archived"
        if archived and settings is not None:
            raise DomainError(
                "state_conflict",
                "An archived project only allows name or description edits",
            )
        changed: list[str] = []
        if name is not None and name != project.name:
            project.name = name
            changed.append("name")
        if (description is not None or clear_description) and description != project.description:
            project.description = description
            changed.append("description")
        if settings is not None:
            clean_settings = validate_project_settings(settings)
            # ADR 0006 / contract ProjectSettings: PATCH merges provided
            # properties into the stored object; omitted properties remain.
            merged_settings = {**project.settings, **clean_settings}
            if merged_settings != project.settings:
                project.settings = merged_settings
                changed.append("settings")
        archiving = status == "archived" and not archived
        if status is not None and status != project.status and not archiving:
            raise DomainError(
                "state_conflict",
                "Archived projects cannot be reactivated",
            )
        if not changed and not archiving:
            return project
        project.state_version += 1
        project.updated_at = _utcnow()
        if changed:
            append_audit_event(
                self._session,
                enterprise_id=principal.enterprise_id,
                actor_id=principal.user_id,
                action="project.updated",
                resource_type="project",
                resource_id=project.id,
                team_id=project.team_id,
                project_id=project.id,
                metadata={"fields": changed},
            )
        if archiving:
            cancelled = await self._cancel_tasks_for_archive(project, actor_id=principal.user_id)
            project.status = "archived"
            append_audit_event(
                self._session,
                enterprise_id=principal.enterprise_id,
                actor_id=principal.user_id,
                action="project.archived",
                resource_type="project",
                resource_id=project.id,
                team_id=project.team_id,
                project_id=project.id,
                metadata={"cancelled_tasks": cancelled},
            )
        await self._session.flush()
        return project

    async def replace_manager_agent(
        self,
        *,
        principal: AuthPrincipal,
        project_id: str,
        agent_id: str,
        agent_version_id: str,
    ) -> ManagerBindingInfo:
        """Atomically replace the active project manager binding (C-03).

        Holds the project row FOR UPDATE, requires an active project and a
        caller with ``project.manage``, and commits the old-binding removal,
        new-binding insert, and project manager reference update in one
        transaction. The new binding's owner is the calling admin.
        """

        project = await self._require_project(project_id, principal, for_update=True)
        await self._require_project_action(project, principal, "project.manage")
        self._ensure_project_active(project)
        binding = await self._require_binding_port().replace_active_manager(
            self._session,
            binding_id=new_id(),
            enterprise_id=project.enterprise_id,
            project_id=project.id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
            owner_user_id=principal.user_id,
            created_by_user_id=principal.user_id,
        )
        project.manager_agent_id = agent_id
        project.manager_agent_version_id = agent_version_id
        project.manager_binding_id = binding.id
        project.state_version += 1
        project.updated_at = _utcnow()
        append_audit_event(
            self._session,
            enterprise_id=project.enterprise_id,
            actor_id=principal.user_id,
            action="project.manager_agent_replaced",
            resource_type="project",
            resource_id=project.id,
            team_id=project.team_id,
            project_id=project.id,
            metadata={
                "manager_binding_id": binding.id,
                "manager_agent_id": agent_id,
            },
        )
        await self._session.flush()
        return binding

    async def add_member(
        self,
        *,
        principal: AuthPrincipal,
        project_id: str,
        user_id: str,
        role: str = "member",
    ) -> ProjectMember:
        """Add an explicit project member (admin only; cross-team is explicit by API)."""

        if role not in PROJECT_ROLES:
            raise DomainError("validation_failed", f"Unknown project role: {role}")
        # ADR 0006 lock order: lock the prospective member before the project.
        await lock_active_project_users(
            self._session,
            enterprise_id=principal.enterprise_id,
            user_ids=(user_id,),
        )
        project = await self._require_project(project_id, principal)
        await self._require_project_action(project, principal, "project.member.manage")
        self._ensure_project_active(project)
        user = await self._session.scalar(
            select(User).where(
                User.id == user_id,
                User.enterprise_id == principal.enterprise_id,
                User.status == "active",
            )
        )
        if user is None:
            raise _not_found("User not found")
        existing = await self._get_membership(project.id, user_id)
        if existing is not None:
            raise DomainError("state_conflict", "User is already a project member")
        membership = ProjectMember(
            enterprise_id=principal.enterprise_id,
            project_id=project.id,
            user_id=user_id,
            role=role,
        )
        self._session.add(membership)
        await self._session.flush()
        append_audit_event(
            self._session,
            enterprise_id=principal.enterprise_id,
            actor_id=principal.user_id,
            action="project.member.added",
            resource_type="project",
            resource_id=project.id,
            team_id=project.team_id,
            project_id=project.id,
            metadata={"user_id": user_id, "role": role},
        )
        return membership

    async def update_member_role(
        self,
        *,
        principal: AuthPrincipal,
        project_id: str,
        user_id: str,
        role: str,
    ) -> ProjectMember:
        """Change a member's role; at least one owner/admin must remain."""

        if role not in PROJECT_ROLES:
            raise DomainError("validation_failed", f"Unknown project role: {role}")
        if role in MANAGER_ROLES:
            # ADR 0006: lock the user receiving admin duties before project rows.
            await lock_active_project_users(
                self._session,
                enterprise_id=principal.enterprise_id,
                user_ids=(user_id,),
            )
        project = await self._require_project(project_id, principal)
        await self._require_project_action(project, principal, "project.member.manage")
        self._ensure_project_active(project)
        membership = await self._require_membership(project.id, user_id)
        if membership.role in MANAGER_ROLES and role not in MANAGER_ROLES:
            await self._ensure_not_manager_owner(project, user_id)
            await self._ensure_manager_remains(project, excluding_user_id=user_id)
        if membership.role == role:
            return membership
        membership.role = role
        await self._session.flush()
        append_audit_event(
            self._session,
            enterprise_id=principal.enterprise_id,
            actor_id=principal.user_id,
            action="project.member.role_changed",
            resource_type="project",
            resource_id=project.id,
            team_id=project.team_id,
            project_id=project.id,
            metadata={"user_id": user_id, "role": role},
        )
        return membership

    async def remove_member(
        self,
        *,
        principal: AuthPrincipal,
        project_id: str,
        user_id: str,
    ) -> None:
        """Remove a member, releasing what can be released and protecting the rest.

        Lock order: project row (held for the whole removal) -> task rows
        FOR UPDATE (offers being released, then tasks still held). C-01's
        offer_task locks the project row first too, so it cannot offer new
        work to the member mid-removal; accept/decline serialize on the task
        rows this method locks.

        Offers held by the removed member are released (acceptance declined,
        task back to open). Any remaining task responsibility — the member is
        the current assignee of an accepted/running task, or the human owner
        of any active task — blocks the removal with 409 until the tasks are
        reassigned or cancelled; the state machine provides no v0.1 event for
        an automatic reassignment. Worker Agent bindings do not exist yet
        (B slice); their invalidation lands with the binding table.
        """

        project = await self._require_project(project_id, principal)
        await self._require_project_action(project, principal, "project.member.manage")
        self._ensure_project_active(project)
        membership = await self._require_membership(project.id, user_id)
        if membership.role in MANAGER_ROLES:
            await self._ensure_not_manager_owner(project, user_id)
            await self._ensure_manager_remains(project, excluding_user_id=user_id)

        blocked = await self._blocked_responsibility_count(project, user_id)
        if blocked > 0:
            raise DomainError(
                "state_conflict",
                "The member still holds task responsibility; reassign or cancel their tasks first",
                details={"tasks": blocked},
            )
        released = await self._release_offered_tasks(project, user_id, actor_id=principal.user_id)
        # Re-check under the task locks we now hold before dropping membership.
        blocked = await self._blocked_responsibility_count(project, user_id)
        if blocked > 0:
            raise DomainError(
                "state_conflict",
                "The member's task responsibility changed concurrently; retry removal",
                details={"tasks": blocked},
            )
        await self._session.delete(membership)
        await self._session.flush()
        append_audit_event(
            self._session,
            enterprise_id=principal.enterprise_id,
            actor_id=principal.user_id,
            action="project.member.removed",
            resource_type="project",
            resource_id=project.id,
            team_id=project.team_id,
            project_id=project.id,
            metadata={"user_id": user_id, "released_offers": released},
        )

    # --- internals -----------------------------------------------------------

    @staticmethod
    def _ensure_project_active(project: Project) -> None:
        if project.status == "archived":
            raise DomainError("state_conflict", "Project is archived")

    async def _cancel_tasks_for_archive(self, project: Project, *, actor_id: str) -> int:
        """Cancel non-terminal tasks and revoke pending/approved authorizations.

        Runs inside the archive transaction (project lock already held), then
        locks each active task row FOR UPDATE (project -> task order). Uses the
        C-01 cancel transition so acceptance supersession, authorization
        revocation, and task.cancelled outbox events share one shape.

        Active worker Run rows belong to B (not landed in control-plane yet);
        B's Run cancellation path cancels Runs for these cancelled tasks.
        """

        active = list(
            await self._session.scalars(
                select(Task)
                .where(
                    Task.project_id == project.id,
                    Task.status.in_(TASK_ACTIVE_STATUSES),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        now = _utcnow()
        reason = "project archived"
        for task in active:
            acceptance = await self._session.scalar(
                select(TaskAcceptance)
                .where(
                    TaskAcceptance.task_id == task.id,
                    TaskAcceptance.status.in_((ACCEPTANCE_OFFERED, ACCEPTANCE_ACCEPTED)),
                )
                .execution_options(populate_existing=True)
            )
            superseded_id = None
            if acceptance is not None and supersede_acceptance(acceptance):
                superseded_id = acceptance.id
            authorization = await self._session.scalar(
                select(TaskExecutionAuthorization)
                .where(
                    TaskExecutionAuthorization.task_id == task.id,
                    TaskExecutionAuthorization.status.in_(
                        (AUTHORIZATION_PENDING, AUTHORIZATION_APPROVED)
                    ),
                )
                .execution_options(populate_existing=True)
            )
            revoked_id = None
            if authorization is not None:
                authorization.status = AUTHORIZATION_REVOKED
                authorization.revoked_at = now
                authorization.state_version += 1
                revoked_id = authorization.id
            task.assignee_type = None
            task.assignee_id = None
            task.offer_expires_at = None
            assert_command_allowed(task, "cancel")
            transitions = apply_transitions(task, TASK_COMMAND_POLICIES["cancel"].events)
            for transition in transitions:
                payload = dict(transition.payload())
                payload["reason"] = reason
                if superseded_id:
                    payload["acceptance_id"] = superseded_id
                if revoked_id:
                    payload["authorization_id"] = revoked_id
                append_task_outbox_event(
                    self._session,
                    enterprise_id=project.enterprise_id,
                    aggregate_id=task.id,
                    event_type=transition.event_type,
                    payload=payload,
                    actor_type="user",
                    actor_id=actor_id,
                )
        # Defense in depth: no pending/approved authorization may survive on
        # an archived project even if it sat on an already-terminal task.
        leftover = list(
            await self._session.scalars(
                select(TaskExecutionAuthorization)
                .where(
                    TaskExecutionAuthorization.project_id == project.id,
                    TaskExecutionAuthorization.status.in_(
                        (AUTHORIZATION_PENDING, AUTHORIZATION_APPROVED)
                    ),
                )
                .execution_options(populate_existing=True)
            )
        )
        for authorization in leftover:
            authorization.status = AUTHORIZATION_REVOKED
            authorization.revoked_at = now
            authorization.state_version += 1
        return len(active)

    async def _require_project(
        self,
        project_id: str,
        principal: AuthPrincipal,
        *,
        for_update: bool = True,
    ) -> Project:
        query = select(Project).where(
            Project.id == project_id,
            Project.enterprise_id == principal.enterprise_id,
        )
        if for_update:
            # The session uses expire_on_commit=False; refresh any cached
            # identity-map instance so stale state/status can never bypass
            # expected_version or archived-project checks.
            query = query.with_for_update().execution_options(populate_existing=True)
        project = await self._session.scalar(query)
        if project is None:
            raise _not_found()
        return project

    async def _require_membership(self, project_id: str, user_id: str) -> ProjectMember:
        membership = await self._get_membership(project_id, user_id)
        if membership is None:
            raise _not_found("Project member not found")
        return membership

    async def _get_membership(self, project_id: str, user_id: str) -> ProjectMember | None:
        return await self._session.scalar(
            select(ProjectMember)
            .where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
            )
            .execution_options(populate_existing=True)
        )

    async def _require_project_action(
        self, project: Project, principal: AuthPrincipal, action: str
    ) -> ProjectMember:
        membership = await self._get_membership(project.id, principal.user_id)
        if membership is None:
            raise DomainError("forbidden", "Project membership is required")
        if not project_role_allows(membership.role, action):
            raise DomainError(
                "forbidden",
                f"Project role {membership.role} cannot run {action}",
            )
        return membership

    def _require_binding_port(self) -> ManagerBindingPort:
        if self._binding_port is None:
            raise DomainError(
                "dependency_unavailable",
                "Project manager binding service is not configured (B-03 adapter pending)",
            )
        return self._binding_port

    async def _ensure_not_manager_owner(self, project: Project, user_id: str) -> None:
        """Active manager binding owners must remain project admins (OI-2).

        Fail closed when the binding cannot be verified: a missing or failing
        dependency must never be interpreted as "this project has no manager".
        A missing/inconsistent active binding is a data conflict (409) that an
        admin can resolve by replacing the manager Agent first.
        """

        port = self._require_binding_port()
        try:
            active = await port.get_active_manager(
                self._session,
                enterprise_id=project.enterprise_id,
                project_id=project.id,
            )
        except DomainError as exc:
            if exc.code == "dependency_unavailable":
                raise
            raise DomainError(
                "dependency_unavailable",
                "Unable to verify the active project manager binding",
            ) from exc
        except Exception as exc:
            raise DomainError(
                "dependency_unavailable",
                "Unable to verify the active project manager binding",
            ) from exc
        if (
            active is None
            or active.status != "active"
            or active.role != "manager"
            or active.id != project.manager_binding_id
            or active.enterprise_id != project.enterprise_id
            or active.project_id != project.id
        ):
            raise DomainError(
                "state_conflict",
                "Project manager binding is missing or inconsistent; "
                "replace the manager Agent before changing admin roles",
            )
        if active.owner_user_id == user_id:
            raise DomainError(
                "state_conflict",
                "Manager binding owner must remain a project admin; replace manager first",
            )

    async def _ensure_manager_remains(self, project: Project, *, excluding_user_id: str) -> None:
        """Require another active owner/admin (same enterprise, active IAM user)."""

        remaining = await self._session.scalar(
            select(ProjectMember.id)
            .join(User, User.id == ProjectMember.user_id)
            .where(
                ProjectMember.project_id == project.id,
                ProjectMember.user_id != excluding_user_id,
                ProjectMember.role.in_(MANAGER_ROLES),
                User.enterprise_id == project.enterprise_id,
                User.status == "active",
            )
            .limit(1)
        )
        if remaining is None:
            raise DomainError(
                "state_conflict",
                "A project must retain at least one active owner/admin",
            )

    async def _blocked_responsibility_count(self, project: Project, user_id: str) -> int:
        """Active tasks the member owns or runs that cannot just be released.

        Locks the matching task rows FOR UPDATE so a concurrent accept/start
        on one of them cannot commit between the count and the removal.
        """

        locked = await self._session.scalars(
            select(Task.id)
            .where(
                Task.project_id == project.id,
                Task.status.in_(TASK_ACTIVE_STATUSES),
                (Task.human_owner_id == user_id)
                | (
                    (Task.assignee_id == user_id)
                    & (Task.status.in_(("accepted", "in_progress", "in_review")))
                ),
            )
            .with_for_update()
        )
        return len(list(locked))

    async def _release_offered_tasks(self, project: Project, user_id: str, *, actor_id: str) -> int:
        """Release offers held by the removed member; tasks return to open.

        Locks each offered task row FOR UPDATE and re-validates its status
        through the shared decline_offer helper (which also checks
        assert_command_allowed), so a concurrent accept on the same task
        cannot be overwritten.
        """

        offered_ids = list(
            await self._session.scalars(
                select(Task.id)
                .where(
                    Task.project_id == project.id,
                    Task.status == "offered",
                    Task.assignee_id == user_id,
                )
                .with_for_update()
            )
        )
        released = 0
        reason = "released on project membership removal"
        for task_id in offered_ids:
            task = await self._session.get(
                Task, task_id, with_for_update=True, populate_existing=True
            )
            if task is None:
                continue
            if task.status != "offered" or task.assignee_id != user_id:
                continue
            acceptance = await self._session.scalar(
                select(TaskAcceptance)
                .where(
                    TaskAcceptance.task_id == task.id,
                    TaskAcceptance.status == ACCEPTANCE_OFFERED,
                )
                .execution_options(populate_existing=True)
            )
            if acceptance is None:
                raise DomainError(
                    "state_conflict",
                    "The task's current offer has no matching acceptance record",
                )
            transitions = decline_offer(task, acceptance, reason=reason, now=_utcnow())
            released += 1
            for transition in transitions:
                payload = dict(transition.payload())
                payload["acceptance_id"] = acceptance.id
                payload["reason"] = reason
                append_task_outbox_event(
                    self._session,
                    enterprise_id=project.enterprise_id,
                    aggregate_id=task.id,
                    event_type=transition.event_type,
                    payload=payload,
                    actor_type="user",
                    actor_id=actor_id,
                )
            append_audit_event(
                self._session,
                enterprise_id=project.enterprise_id,
                actor_id=actor_id,
                action="task.offer_released",
                resource_type="task",
                resource_id=task.id,
                team_id=project.team_id,
                project_id=project.id,
                metadata={"reason": "member_removed", "removed_user_id": user_id},
            )
        return released
