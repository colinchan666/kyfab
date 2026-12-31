"""Task state machine use cases.

Every public method loads the task FOR UPDATE, enforces the expected
state_version, delegates authorization to the injected TaskGuard, applies
transitions from kyfab.modules.work.state_machine, and appends one
outbox event per transition in the same transaction.

Authorization is a port: production wiring (project roles, agent bindings,
human-owner rules) lands with C-02/C-15; tests and the B-09/B-10 contract
stubs provide fakes. HTTP routes land with C-04.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, runtime_checkable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.modules.work.events import DEFAULT_SYSTEM_ACTOR_ID, append_task_outbox_event
from kyfab.modules.work.models import (
    Project,
    Task,
    TaskAcceptance,
    TaskExecutionAuthorization,
)
from kyfab.modules.work.settings import (
    resolve_execution_authorization_ttl,
    resolve_offer_ttl,
)
from kyfab.modules.work.state_machine import (
    ACCEPTANCE_ACCEPTED,
    ACCEPTANCE_EXPIRED,
    ACCEPTANCE_OFFERED,
    AUTHORIZATION_APPROVED,
    AUTHORIZATION_CONSUMED,
    AUTHORIZATION_EXPIRED,
    AUTHORIZATION_PENDING,
    AUTHORIZATION_REJECTED,
    AUTHORIZATION_REVOKED,
    TASK_COMMAND_POLICIES,
    AppliedTransition,
    apply_transitions,
    assert_command_allowed,
    assert_expected_version,
    decline_offer,
    supersede_acceptance,
)
from kyfab.modules.work.worker_ports import AuthorizationSnapshot, UnstartedRunPort

TaskActorType = Literal["user", "agent", "system"]


@dataclass(frozen=True)
class TaskActor:
    """Who triggered the command; agents never act for human-only commands."""

    type: TaskActorType
    id: str


SYSTEM_TASK_ACTOR = TaskActor(type="system", id=DEFAULT_SYSTEM_ACTOR_ID)


@dataclass(frozen=True)
class AuthorizationDecisionInput:
    decision: Literal["approve", "reject"]
    scope: dict[str, Any] | None = None
    budget: dict[str, Any] | None = None


@runtime_checkable
class TaskGuard(Protocol):
    """Authorization port owned by C; the real adapter lands with C-02/C-15."""

    async def may_offer(
        self,
        *,
        task: Task,
        actor: TaskActor,
    ) -> bool: ...

    async def assignee_is_eligible(
        self,
        *,
        project_id: str,
        assignee_type: Literal["user", "agent"],
        assignee_id: str,
    ) -> bool: ...

    async def may_accept(self, *, task: Task, actor: TaskActor) -> bool: ...

    async def may_start(self, *, task: Task, actor: TaskActor) -> bool: ...

    async def may_submit(self, *, task: Task, actor: TaskActor) -> bool: ...

    async def may_review(self, *, task: Task, actor: TaskActor) -> bool: ...

    async def may_cancel(self, *, task: Task, actor: TaskActor) -> bool: ...

    async def may_decide(self, *, task: Task, actor: TaskActor) -> bool: ...


class TaskStateMachineService:
    """Use cases for the Task/Acceptance/Authorization state machine."""

    def __init__(
        self,
        session: AsyncSession,
        guard: TaskGuard,
        *,
        unstarted_run_port: UnstartedRunPort | None = None,
    ) -> None:
        self._session = session
        self._guard = guard
        self._unstarted_run_port = unstarted_run_port

    # --- reads -------------------------------------------------------------

    async def get_task(self, task_id: str) -> Task:
        return await self._require_task(task_id)

    async def get_current_acceptance(self, task_id: str) -> TaskAcceptance | None:
        task = await self._require_task(task_id)
        return await self._load_current_acceptance(task)

    async def get_current_authorization(self, task_id: str) -> TaskExecutionAuthorization | None:
        task = await self._require_task(task_id)
        return await self._load_current_authorization(task)

    # --- commands ------------------------------------------------------------

    async def create_task(
        self,
        *,
        enterprise_id: str,
        project_id: str,
        title: str,
        human_owner_id: str,
        created_by: TaskActor,
        description: str | None = None,
        parent_task_id: str | None = None,
    ) -> Task:
        """Create a task in open; task creation itself is not a state transition.

        Locks the project row FOR UPDATE first (project -> task order) and
        requires it to be active so a concurrent archive cannot miss a
        just-inserted task between its task scan snapshot and commit.
        """

        project = await self._session.scalar(
            select(Project)
            .where(Project.id == project_id, Project.enterprise_id == enterprise_id)
            .with_for_update()
        )
        if project is None:
            raise DomainError("not_found", "Project not found")
        if project.status == "archived":
            raise DomainError("state_conflict", "Project is archived")
        if not title.strip():
            raise DomainError("validation_failed", "Task title must not be empty")
        if created_by.type == "agent":
            # Agent-created tasks default the human owner to a project admin;
            # the guard resolves who that is once project roles exist (C-02).
            raise DomainError(
                "forbidden",
                "Agent-created tasks require an explicit human owner",
            )
        task = Task(
            enterprise_id=enterprise_id,
            project_id=project_id,
            parent_task_id=parent_task_id,
            human_owner_id=human_owner_id,
            created_by_type=created_by.type,
            created_by_id=created_by.id,
            title=title.strip(),
            description=description,
            status="open",
            state_version=1,
        )
        self._session.add(task)
        await self._session.flush()
        return task

    async def offer_task(
        self,
        *,
        task_id: str,
        expected_version: int,
        actor: TaskActor,
        assignee_type: Literal["user", "agent"],
        assignee_id: str,
        offer_ttl_seconds: int | None = None,
    ) -> Task:
        task, project = await self._require_task_locked_with_project(task_id)
        assert_expected_version(task, expected_version)
        assert_command_allowed(task, "offer")
        if not await self._guard.may_offer(task=task, actor=actor):
            raise DomainError(
                "forbidden",
                "Only a project admin, the human owner, or the manager Agent may offer",
            )
        if not await self._guard.assignee_is_eligible(
            project_id=task.project_id,
            assignee_type=assignee_type,
            assignee_id=assignee_id,
        ):
            raise DomainError(
                "not_found",
                "Assignee must be an active project member or worker Agent binding",
            )
        now = _utcnow()
        ttl = resolve_offer_ttl(project.settings, offer_ttl_seconds)
        acceptance = TaskAcceptance(
            enterprise_id=task.enterprise_id,
            project_id=task.project_id,
            task_id=task.id,
            actor_type=assignee_type,
            actor_id=assignee_id,
            mode="manual",
            status=ACCEPTANCE_OFFERED,
            offered_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )
        self._session.add(acceptance)
        task.assignee_type = assignee_type
        task.assignee_id = assignee_id
        task.offer_expires_at = acceptance.expires_at
        await self._session.flush()
        transitions = apply_transitions(task, ("task.offered",))
        self._emit(
            task,
            transitions,
            actor=actor,
            acceptance_id=acceptance.id,
            assignee_id=assignee_id,
        )
        return task

    async def accept_task(
        self,
        *,
        task_id: str,
        expected_version: int,
        actor: TaskActor,
        auto_accept: bool = False,
    ) -> Task:
        task = await self._require_task(task_id)
        await self._ensure_project_active(task.project_id)
        assert_expected_version(task, expected_version)
        acceptance = await self._load_current_acceptance(task)
        if acceptance is None or acceptance.status != ACCEPTANCE_OFFERED:
            raise DomainError("state_conflict", "No current offer to accept")
        now = _utcnow()
        if _is_expired(acceptance.expires_at, now) or _is_expired(task.offer_expires_at, now):
            raise DomainError("state_conflict", "The current offer has expired")
        if not await self._guard.may_accept(task=task, actor=actor):
            raise DomainError("forbidden", "Only the current assignee may accept")
        acceptance.status = ACCEPTANCE_ACCEPTED
        acceptance.accepted_at = now
        acceptance.mode = "auto" if auto_accept else "manual"
        data: dict[str, Any] = {"acceptance_id": acceptance.id}
        if acceptance.actor_type == "agent":
            project_settings = await self._session.scalar(
                select(Project.settings).where(Project.id == task.project_id)
            )
            auth_ttl = resolve_execution_authorization_ttl(project_settings)
            authorization = TaskExecutionAuthorization(
                enterprise_id=task.enterprise_id,
                project_id=task.project_id,
                task_id=task.id,
                acceptance_id=acceptance.id,
                worker_agent_id=acceptance.actor_id,
                status=AUTHORIZATION_PENDING,
                state_version=1,
                scope={},
                budget={},
                expires_at=now + timedelta(seconds=auth_ttl),
            )
            self._session.add(authorization)
            await self._session.flush()
            data["authorization_id"] = authorization.id
            policy_key = "accept_agent"
        else:
            policy_key = "accept_user"
        assert_command_allowed(task, policy_key)
        transitions = apply_transitions(task, TASK_COMMAND_POLICIES[policy_key].events)
        self._emit(task, transitions, actor=actor, **data)
        return task

    async def decline_task(
        self,
        *,
        task_id: str,
        expected_version: int,
        actor: TaskActor,
        reason: str | None = None,
    ) -> Task:
        task = await self._require_task(task_id)
        assert_expected_version(task, expected_version)
        acceptance = await self._load_current_acceptance(task)
        if acceptance is None or acceptance.status != ACCEPTANCE_OFFERED:
            raise DomainError("state_conflict", "No current offer to decline")
        if not await self._guard.may_accept(task=task, actor=actor):
            raise DomainError("forbidden", "Only the current assignee or owner may decline")
        transitions = decline_offer(task, acceptance, reason=reason, now=_utcnow())
        self._emit(task, transitions, actor=actor, acceptance_id=acceptance.id, reason=reason)
        return task

    async def expire_offer(self, *, task_id: str) -> Task:
        """System transition: an offer passed its expires_at."""

        task = await self._require_task(task_id)
        acceptance = await self._load_current_acceptance(task)
        if acceptance is None or acceptance.status != ACCEPTANCE_OFFERED:
            raise DomainError("state_conflict", "No current offer to expire")
        if acceptance.expires_at is None or acceptance.expires_at > _utcnow():
            raise DomainError("state_conflict", "The current offer has not expired yet")
        acceptance.status = ACCEPTANCE_EXPIRED
        self._clear_assignee(task)
        assert_command_allowed(task, "expire_offer")
        transitions = apply_transitions(task, ("task.offer_expired",))
        self._emit(task, transitions, acceptance_id=acceptance.id)
        return task

    async def start_task(self, *, task_id: str, expected_version: int, actor: TaskActor) -> Task:
        """Human assignee starts work; the Agent path never uses this command."""

        task = await self._require_task(task_id)
        await self._ensure_project_active(task.project_id)
        assert_expected_version(task, expected_version)
        self._require_human(actor, "start")
        if task.assignee_type != "user":
            raise DomainError(
                "forbidden",
                "Only the human assignee may start work; Agent tasks await a worker Run",
            )
        if not await self._guard.may_start(task=task, actor=actor):
            raise DomainError("forbidden", "Only the current human assignee may start work")
        assert_command_allowed(task, "start")
        transitions = apply_transitions(task, ("task.started",))
        self._emit(task, transitions, actor=actor)
        return task

    async def submit_task(
        self,
        *,
        task_id: str,
        expected_version: int,
        actor: TaskActor,
        summary: str | None = None,
    ) -> Task:
        """Human assignee submits work for review."""

        task = await self._require_task(task_id)
        assert_expected_version(task, expected_version)
        self._require_human(actor, "submit")
        if not await self._guard.may_submit(task=task, actor=actor):
            raise DomainError("forbidden", "Only the current assignee may submit")
        assert_command_allowed(task, "submit")
        transitions = apply_transitions(task, ("task.submitted",))
        # ADR 0006 / TaskEventData: submission summary uses dedicated data.summary,
        # never data.reason (which is reserved for decline/cancel/return reasons).
        self._emit(task, transitions, actor=actor, summary=summary)
        return task

    async def review_task(
        self,
        *,
        task_id: str,
        expected_version: int,
        actor: TaskActor,
        decision: Literal["approve", "return"],
        reason: str | None = None,
    ) -> Task:
        """Human review; agents never call this command."""

        task = await self._require_task(task_id)
        assert_expected_version(task, expected_version)
        self._require_human(actor, "review")
        if not await self._guard.may_review(task=task, actor=actor):
            raise DomainError(
                "forbidden",
                "Only the human owner or a project admin may review",
            )
        policy_key = "review_approve" if decision == "approve" else "review_return"
        assert_command_allowed(task, policy_key)
        data: dict[str, Any] = {"decision": decision, "reason": reason}
        if decision == "return":
            acceptance = await self._load_current_acceptance(task)
            if acceptance is not None and supersede_acceptance(acceptance):
                data["acceptance_id"] = acceptance.id
            self._clear_assignee(task)
        transitions = apply_transitions(task, TASK_COMMAND_POLICIES[policy_key].events)
        self._emit(task, transitions, actor=actor, **data)
        return task

    async def cancel_task(
        self,
        *,
        task_id: str,
        expected_version: int,
        actor: TaskActor,
        reason: str | None = None,
    ) -> Task:
        """Cancel the task, ending its current offer/acceptance/authorization."""

        task = await self._require_task(task_id)
        assert_expected_version(task, expected_version)
        self._require_human(actor, "cancel")
        if not await self._guard.may_cancel(task=task, actor=actor):
            raise DomainError(
                "forbidden",
                "Worker Agents may only request cancellation, never command it",
            )
        assert_command_allowed(task, "cancel")
        data: dict[str, Any] = {"reason": reason}
        acceptance = await self._load_current_acceptance(task)
        if acceptance is not None and supersede_acceptance(acceptance):
            data["acceptance_id"] = acceptance.id
        authorization = await self._load_current_authorization(task)
        if authorization is not None:
            authorization.status = AUTHORIZATION_REVOKED
            authorization.revoked_at = _utcnow()
            authorization.state_version += 1
            data["authorization_id"] = authorization.id
        self._clear_assignee(task)
        transitions = apply_transitions(task, ("task.cancelled",))
        self._emit(task, transitions, actor=actor, **data)
        return task

    async def decide_authorization(
        self,
        *,
        authorization_id: str,
        expected_version: int,
        actor: TaskActor,
        decision: Literal["approve", "reject"],
        scope: dict[str, Any] | None = None,
        budget: dict[str, Any] | None = None,
    ) -> Task:
        """Human decision on a pending worker execution authorization."""

        # Lock order is always task row first, then the authorization row:
        # concurrent commands (cancel, run_started, fail_execution) lock the
        # task first and only then touch authorizations.
        task_id = await self._peek_authorization_task_id(authorization_id)
        task = await self._require_task(task_id)
        await self._ensure_project_active(task.project_id)
        authorization = await self._load_authorization(authorization_id)
        assert_expected_version(task, expected_version)
        self._require_human(actor, "decide")
        if not await self._guard.may_decide(task=task, actor=actor):
            raise DomainError(
                "forbidden",
                "Only the human owner or a project admin may decide; never an Agent",
            )
        if authorization.status != AUTHORIZATION_PENDING:
            raise DomainError(
                "state_conflict",
                f"The authorization is already {authorization.status}",
            )
        now = _utcnow()
        if _authorization_deadline_passed(authorization.expires_at, now):
            raise DomainError(
                "state_conflict",
                "Authorization request has expired",
            )
        authorization.state_version += 1
        authorization.decided_by_user_id = actor.id
        authorization.decided_at = now
        data: dict[str, Any] = {
            "authorization_id": authorization.id,
            "acceptance_id": authorization.acceptance_id,
            "decision": decision,
        }
        if decision == "approve":
            authorization.status = AUTHORIZATION_APPROVED
            if scope is not None:
                authorization.scope = scope
            if budget is not None:
                authorization.budget = budget
            policy_key = "authorization_approve"
        else:
            authorization.status = AUTHORIZATION_REJECTED
            acceptance = await self._load_current_acceptance(task)
            if acceptance is not None and supersede_acceptance(acceptance):
                data["acceptance_id"] = acceptance.id
            self._clear_assignee(task)
            policy_key = "authorization_reject"
        assert_command_allowed(task, policy_key)
        transitions = apply_transitions(task, TASK_COMMAND_POLICIES[policy_key].events)
        self._emit(task, transitions, actor=actor, **data)
        return task

    async def expire_authorization(self, *, authorization_id: str) -> Task:
        """System transition: a pending or approved authorization passed its TTL.

        H-01/C3: task -> authorization lock order; validate the current
        acceptance belongs to this authorization, cancel matching unstarted
        worker Runs through B's ``UnstartedRunPort`` in the same transaction,
        then expire the authorization and return the task to open. Any
        dependency/port failure leaves all state unchanged.
        """

        # Same task-first lock order as decide_authorization (see above).
        task_id = await self._peek_authorization_task_id(authorization_id)
        task = await self._require_task(task_id)
        authorization = await self._load_authorization(authorization_id)
        if authorization.status not in (AUTHORIZATION_PENDING, AUTHORIZATION_APPROVED):
            raise DomainError(
                "state_conflict",
                f"The authorization is already {authorization.status}",
            )
        if not _authorization_deadline_passed(authorization.expires_at, _utcnow()):
            raise DomainError("state_conflict", "The authorization has not expired yet")
        # Validate the task transition before mutating any state so a failed
        # expiry leaves authorization, acceptance and task untouched.
        assert_command_allowed(task, "expire_authorization")
        acceptance = await self._load_current_acceptance(task)
        if (
            acceptance is None
            or acceptance.status != ACCEPTANCE_ACCEPTED
            or acceptance.id != authorization.acceptance_id
            or acceptance.enterprise_id != authorization.enterprise_id
            or acceptance.project_id != authorization.project_id
            or acceptance.task_id != authorization.task_id
        ):
            raise DomainError(
                "state_conflict",
                "The current acceptance does not belong to this authorization",
            )
        if task.assignee_type != "agent" or task.assignee_id != authorization.worker_agent_id:
            raise DomainError(
                "state_conflict",
                "The task assignee does not match this authorization",
            )
        port = self._unstarted_run_port
        if port is None:
            raise DomainError(
                "dependency_unavailable",
                "Unstarted run port is not configured",
            )
        try:
            cancelled = await port.cancel_unstarted_runs(
                self._session,
                enterprise_id=authorization.enterprise_id,
                project_id=authorization.project_id,
                task_id=authorization.task_id,
                authorization_id=authorization.id,
            )
        except DomainError:
            raise
        except Exception as exc:
            raise DomainError(
                "dependency_unavailable",
                "Failed to cancel unstarted worker runs",
            ) from exc
        if isinstance(cancelled, bool) or not isinstance(cancelled, int) or cancelled < 0:
            raise DomainError(
                "dependency_unavailable",
                "Unstarted run cancellation returned an invalid result",
            )
        authorization.status = AUTHORIZATION_EXPIRED
        authorization.state_version += 1
        data: dict[str, Any] = {
            "authorization_id": authorization.id,
            "acceptance_id": authorization.acceptance_id,
        }
        if supersede_acceptance(acceptance):
            data["acceptance_id"] = acceptance.id
        self._clear_assignee(task)
        transitions = apply_transitions(task, ("task.execution_authorization_expired",))
        self._emit(task, transitions, **data)
        return task

    # --- system transitions driven by worker Run outcomes (B consumes them) --

    async def _lock_startable_authorization(
        self,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
    ) -> tuple[Task, TaskExecutionAuthorization, TaskAcceptance]:
        """C1: lock Task -> specified Authorization and validate exact context."""

        authorization_task_id = await self._peek_authorization_task_id(authorization_id)
        if authorization_task_id != task_id:
            raise DomainError(
                "state_conflict",
                "The authorization does not belong to the requested task",
            )
        task = await self._require_task(task_id)
        if task.enterprise_id != enterprise_id or task.project_id != project_id:
            raise DomainError(
                "state_conflict",
                "The task context does not match the run request",
            )
        await self._ensure_project_active(task.project_id)
        authorization = await self._load_authorization(authorization_id)
        if (
            authorization.id != authorization_id
            or authorization.task_id != task.id
            or authorization.enterprise_id != enterprise_id
            or authorization.project_id != project_id
        ):
            raise DomainError(
                "state_conflict",
                "The authorization context does not match the run request",
            )
        if authorization.status != AUTHORIZATION_APPROVED:
            raise DomainError(
                "state_conflict",
                f"The authorization is not approved (status: {authorization.status})",
            )
        # Reuse the state-machine guard: the task must be authorized.
        assert_command_allowed(task, "run_started")
        acceptance = await self._load_current_acceptance(task)
        if acceptance is None or acceptance.status != ACCEPTANCE_ACCEPTED:
            raise DomainError(
                "state_conflict",
                "The task has no accepted current assignment",
            )
        if (
            acceptance.id != authorization.acceptance_id
            or acceptance.enterprise_id != enterprise_id
            or acceptance.project_id != project_id
            or acceptance.task_id != task.id
        ):
            raise DomainError(
                "state_conflict",
                "The authorization acceptance does not match the current acceptance",
            )
        if (
            task.assignee_type != "agent"
            or task.assignee_id != agent_id
            or acceptance.actor_type != "agent"
            or acceptance.actor_id != agent_id
            or authorization.worker_agent_id != agent_id
        ):
            raise DomainError(
                "state_conflict",
                "The worker Agent identity does not match the authorization",
            )
        if (
            authorization.agent_version_id is not None
            and authorization.agent_version_id != agent_version_id
        ):
            raise DomainError(
                "state_conflict",
                "The Agent version does not match the authorization",
            )
        return task, authorization, acceptance

    async def assert_authorization_startable(
        self,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
    ) -> AuthorizationSnapshot:
        """C1 pre-start validation; locks/re-reads but never consumes or writes."""

        _task, authorization, acceptance = await self._lock_startable_authorization(
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
        )
        now = _utcnow()
        if _authorization_deadline_passed(authorization.expires_at, now):
            raise DomainError("state_conflict", "The authorization has expired")
        assert authorization.expires_at is not None
        return AuthorizationSnapshot(
            authorization_id=authorization.id,
            acceptance_id=acceptance.id,
            expires_at=_as_utc(authorization.expires_at),
        )

    async def start_authorized_run(
        self,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
        run_id: str,
        lease_expires_at: datetime,
    ) -> tuple[Task, TaskExecutionAuthorization]:
        """C2: consume the exact approval after B holds the Run lock.

        The UTC time is read inside this call (after the caller acquired the
        Run lock); both the authorization deadline and the lease deadline must
        be strictly in the future. ``run_id`` is the correlation identifier
        for this matched Run and is not persisted as a new column/protocol field.
        """

        if not isinstance(run_id, str) or not run_id:
            raise DomainError("validation_failed", "run_id is required")
        if not isinstance(lease_expires_at, datetime):
            raise DomainError("validation_failed", "lease_expires_at must be a datetime")
        task, authorization, _acceptance = await self._lock_startable_authorization(
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
        )
        # Re-read UTC after Task/Authorization (and B's Run) locks are held.
        now = _utcnow()
        if _authorization_deadline_passed(authorization.expires_at, now):
            raise DomainError("state_conflict", "The authorization has expired")
        lease_deadline = _as_utc(lease_expires_at)
        if now >= lease_deadline:
            raise DomainError("state_conflict", "The worker lease has expired")
        # Validate the task transition before mutating authorization/task state.
        assert_command_allowed(task, "run_started")
        authorization.status = AUTHORIZATION_CONSUMED
        authorization.consumed_at = now
        authorization.state_version += 1
        transitions = apply_transitions(task, ("task.started",))
        self._emit(task, transitions, authorization_id=authorization.id)
        return task, authorization

    async def run_started(
        self,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
        run_id: str,
        lease_expires_at: datetime,
    ) -> Task:
        """System transition: exact authorized worker Run started (C2 domain API)."""

        task, _authorization = await self.start_authorized_run(
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
            run_id=run_id,
            lease_expires_at=lease_expires_at,
        )
        return task

    async def run_submitted(self, *, task_id: str) -> Task:
        """System transition: the worker Run completed successfully."""

        task = await self._require_task(task_id)
        assert_command_allowed(task, "run_submitted")
        transitions = apply_transitions(task, ("task.submitted",))
        self._emit(task, transitions)
        return task

    async def revoke_execution(self, *, task_id: str) -> Task:
        """System transition: the approval was revoked before the Run started."""

        task = await self._require_task(task_id)
        authorization = await self._load_current_authorization(task)
        if authorization is None or authorization.status != AUTHORIZATION_APPROVED:
            raise DomainError(
                "state_conflict",
                "Only an approved, unconsumed authorization can be revoked",
            )
        authorization.status = AUTHORIZATION_REVOKED
        authorization.revoked_at = _utcnow()
        authorization.state_version += 1
        acceptance = await self._load_current_acceptance(task)
        data: dict[str, Any] = {"authorization_id": authorization.id}
        if acceptance is not None and supersede_acceptance(acceptance):
            data["acceptance_id"] = acceptance.id
        self._clear_assignee(task)
        assert_command_allowed(task, "revoke_execution")
        transitions = apply_transitions(task, ("task.execution_revoked",))
        self._emit(task, transitions, **data)
        return task

    async def fail_started_run(
        self,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        run_id: str,
    ) -> Task:
        """Rev 2 / C3: converge a consumed current-round Run failure exactly.

        The authorization stays consumed (version and consumed_at unchanged);
        the current accepted acceptance is superseded, assignee cleared, task
        returns to open with one ``task.execution_failed`` event linked to the
        exact authorization/acceptance. Rejects old rounds and unconsumed
        approvals without touching any state.
        """

        if not isinstance(run_id, str) or not run_id:
            raise DomainError("validation_failed", "run_id is required")
        authorization_task_id = await self._peek_authorization_task_id(authorization_id)
        if authorization_task_id != task_id:
            raise DomainError(
                "state_conflict",
                "The authorization does not belong to the requested task",
            )
        task = await self._require_task(task_id)
        if task.enterprise_id != enterprise_id or task.project_id != project_id:
            raise DomainError(
                "state_conflict",
                "The task context does not match the failure report",
            )
        await self._ensure_project_active(task.project_id)
        authorization = await self._load_authorization(authorization_id)
        if (
            authorization.id != authorization_id
            or authorization.task_id != task.id
            or authorization.enterprise_id != enterprise_id
            or authorization.project_id != project_id
        ):
            raise DomainError(
                "state_conflict",
                "The authorization context does not match the failure report",
            )
        if authorization.status != AUTHORIZATION_CONSUMED:
            raise DomainError(
                "state_conflict",
                f"The authorization is not consumed (status: {authorization.status})",
            )
        if task.status != "in_progress":
            raise DomainError(
                "state_conflict",
                f"The task is not in_progress (status: {task.status})",
            )
        # Validate the state-machine transition before mutating any state.
        assert_command_allowed(task, "fail_execution")
        acceptance = await self._load_current_acceptance(task)
        if (
            acceptance is None
            or acceptance.status != ACCEPTANCE_ACCEPTED
            or acceptance.id != authorization.acceptance_id
            or acceptance.enterprise_id != enterprise_id
            or acceptance.project_id != project_id
            or acceptance.task_id != task.id
        ):
            raise DomainError(
                "state_conflict",
                "The current acceptance does not belong to this authorization",
            )
        if (
            task.assignee_type != "agent"
            or acceptance.actor_type != "agent"
            or task.assignee_id != acceptance.actor_id
            or authorization.worker_agent_id != task.assignee_id
        ):
            raise DomainError(
                "state_conflict",
                "The worker Agent does not match this execution round",
            )
        data: dict[str, Any] = {
            "authorization_id": authorization.id,
            "acceptance_id": authorization.acceptance_id,
        }
        if supersede_acceptance(acceptance):
            data["acceptance_id"] = acceptance.id
        self._clear_assignee(task)
        transitions = apply_transitions(task, ("task.execution_failed",))
        self._emit(task, transitions, **data)
        return task

    async def fail_execution(self, *, task_id: str) -> Task:
        """System transition: the worker Run failed or was lost.

        Legacy task-only failure helper; Gateway/Worker ports must use the
        exact ``fail_started_run`` entry instead.
        """

        task = await self._require_task(task_id)
        # The failure belongs to the current execution cycle: pick the
        # authorization tied to the current acceptance, never a consumed
        # one left over from an earlier cycle.
        acceptance = await self._load_current_acceptance(task)
        authorization = (
            await self._load_authorization_for_acceptance(acceptance)
            if acceptance is not None
            else None
        )
        data: dict[str, Any] = {}
        if authorization is not None:
            if authorization.status == AUTHORIZATION_APPROVED:
                # state_version only bumps on a real status transition; a
                # consumed authorization is unchanged by this failure.
                authorization.status = AUTHORIZATION_REVOKED
                authorization.revoked_at = _utcnow()
                authorization.state_version += 1
            data["authorization_id"] = authorization.id
        if acceptance is not None and supersede_acceptance(acceptance):
            data["acceptance_id"] = acceptance.id
        self._clear_assignee(task)
        assert_command_allowed(task, "fail_execution")
        transitions = apply_transitions(task, ("task.execution_failed",))
        self._emit(task, transitions, **data)
        return task

    # --- internals -----------------------------------------------------------

    async def _require_task(self, task_id: str) -> Task:
        task = await self._session.scalar(
            select(Task)
            .where(Task.id == task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if task is None:
            raise DomainError("not_found", "Task not found")
        return task

    async def _ensure_project_active(self, project_id: str) -> None:
        """Non-locking archived check for task-first commands.

        Commands that already hold a task row lock must NOT acquire a project
        row lock (that would invert project -> task and deadlock with archive).
        Correctness for in-flight tasks comes from the task lock: a concurrent
        archive either commits first (task already cancelled / authorization
        revoked) or cancels the task after this command commits.
        """

        status = await self._session.scalar(select(Project.status).where(Project.id == project_id))
        if status == "archived":
            raise DomainError("state_conflict", "Project is archived")

    async def _require_task_locked_with_project(self, task_id: str) -> tuple[Task, Project]:
        """Lock the project row first, then the task row (project -> task order).

        offer_task uses this order so it serializes with
        ProjectService.remove_member (and archive), which holds the project
        lock for its whole write and then locks task rows. Other commands
        only lock task rows and never acquire a project lock while holding one.
        """

        project_id = await self._session.scalar(select(Task.project_id).where(Task.id == task_id))
        if project_id is None:
            raise DomainError("not_found", "Task not found")
        project = await self._session.scalar(
            select(Project)
            .where(Project.id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if project is None:
            raise DomainError("not_found", "Project not found")
        if project.status == "archived":
            raise DomainError("state_conflict", "Project is archived")
        task = await self._require_task(task_id)
        return task, project

    async def _load_current_acceptance(self, task: Task) -> TaskAcceptance | None:
        return await self._session.scalar(
            select(TaskAcceptance)
            .where(
                TaskAcceptance.task_id == task.id,
                TaskAcceptance.status.in_((ACCEPTANCE_OFFERED, ACCEPTANCE_ACCEPTED)),
            )
            .execution_options(populate_existing=True)
        )

    async def _load_current_authorization(self, task: Task) -> TaskExecutionAuthorization | None:
        return await self._session.scalar(
            select(TaskExecutionAuthorization)
            .where(
                TaskExecutionAuthorization.task_id == task.id,
                TaskExecutionAuthorization.status.in_(
                    (AUTHORIZATION_PENDING, AUTHORIZATION_APPROVED)
                ),
            )
            .execution_options(populate_existing=True)
        )

    async def _load_authorization_for_acceptance(
        self, acceptance: TaskAcceptance
    ) -> TaskExecutionAuthorization | None:
        return await self._session.scalar(
            select(TaskExecutionAuthorization)
            .where(
                TaskExecutionAuthorization.task_id == acceptance.task_id,
                TaskExecutionAuthorization.acceptance_id == acceptance.id,
                TaskExecutionAuthorization.status.in_(
                    (AUTHORIZATION_PENDING, AUTHORIZATION_APPROVED, AUTHORIZATION_CONSUMED)
                ),
            )
            .execution_options(populate_existing=True)
        )

    async def _load_authorization(self, authorization_id: str) -> TaskExecutionAuthorization:
        authorization = await self._session.scalar(
            select(TaskExecutionAuthorization)
            .where(TaskExecutionAuthorization.id == authorization_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if authorization is None:
            raise DomainError("not_found", "Authorization not found")
        return authorization

    async def _peek_authorization_task_id(self, authorization_id: str) -> str:
        """Lock-free read used to establish the task-first lock order."""

        task_id = await self._session.scalar(
            select(TaskExecutionAuthorization.task_id).where(
                TaskExecutionAuthorization.id == authorization_id
            )
        )
        if task_id is None:
            raise DomainError("not_found", "Authorization not found")
        return task_id

    @staticmethod
    def _require_human(actor: TaskActor, command: str) -> None:
        if actor.type != "user":
            raise DomainError(
                "forbidden",
                f"Only human users may run the {command} command",
            )

    @staticmethod
    def _clear_assignee(task: Task) -> None:
        task.assignee_type = None
        task.assignee_id = None
        task.offer_expires_at = None

    def _emit(
        self,
        task: Task,
        transitions: list[AppliedTransition],
        *,
        actor: TaskActor | None = None,
        **extra: Any,
    ) -> None:
        origin = actor or SYSTEM_TASK_ACTOR
        for transition in transitions:
            payload: dict[str, Any] = dict(transition.payload())
            payload.update({key: value for key, value in extra.items() if value is not None})
            append_task_outbox_event(
                self._session,
                enterprise_id=task.enterprise_id,
                aggregate_id=task.id,
                event_type=transition.event_type,
                payload=payload,
                actor_type=origin.type,
                actor_id=origin.id,
            )


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _is_expired(expires_at: datetime | None, now: datetime) -> bool:
    """An expiry timestamp is enforced at and after the boundary."""

    return expires_at is not None and expires_at <= now


def _authorization_deadline_passed(expires_at: datetime | None, now: datetime) -> bool:
    """Authorization deadlines are required; a legacy NULL is never open-ended.

    ADR 0006 / state-machines.md §3.2: an unresolved NULL deadline must block
    decisions and run start (treated as expired), and the system sweep may
    expire it.
    """

    return expires_at is None or expires_at <= now


def _as_utc(value: datetime) -> datetime:
    """Normalize a database/port datetime to timezone-aware UTC."""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
