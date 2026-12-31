"""Task state machine: policy tables and transition application.

The transition tables mirror docs/architecture/state-machines.md section 1
and are the single source of truth for task transitions in the control
plane. The X-01 mock server imports this module so mock and implementation
agree by construction.

This module is pure: it mutates task/acceptance/authorization ORM objects
and returns the applied transitions; persistence, guards, and events are
composed by kyfab.modules.work.service.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from kyfab.core.errors import DomainError

if TYPE_CHECKING:
    from kyfab.modules.work.models import Task, TaskAcceptance

TASK_OPEN = "open"
TASK_OFFERED = "offered"
TASK_ACCEPTED = "accepted"
TASK_PENDING_AUTHORIZATION = "pending_authorization"
TASK_AUTHORIZED = "authorized"
TASK_IN_PROGRESS = "in_progress"
TASK_IN_REVIEW = "in_review"
TASK_DONE = "done"
TASK_CANCELLED = "cancelled"

TASK_FINAL_STATUSES = frozenset({TASK_DONE, TASK_CANCELLED})

ACCEPTANCE_OFFERED = "offered"
ACCEPTANCE_ACCEPTED = "accepted"
ACCEPTANCE_DECLINED = "declined"
ACCEPTANCE_EXPIRED = "expired"
ACCEPTANCE_SUPERSEDED = "superseded"

AUTHORIZATION_PENDING = "pending"
AUTHORIZATION_APPROVED = "approved"
AUTHORIZATION_REJECTED = "rejected"
AUTHORIZATION_EXPIRED = "expired"
AUTHORIZATION_REVOKED = "revoked"
AUTHORIZATION_CONSUMED = "consumed"


@dataclass(frozen=True)
class TaskCommandPolicy:
    """One command's precondition and its ordered transition events."""

    allowed_from: frozenset[str]
    events: tuple[str, ...]


# Command policy table. Every entry corresponds to the transition table in
# docs/architecture/state-machines.md section 1.2; the final task state is
# EVENT_TARGET_STATE[policy.events[-1]].
TASK_COMMAND_POLICIES: dict[str, TaskCommandPolicy] = {
    "offer": TaskCommandPolicy(frozenset({TASK_OPEN}), ("task.offered",)),
    "accept_user": TaskCommandPolicy(frozenset({TASK_OFFERED}), ("task.accepted",)),
    "accept_agent": TaskCommandPolicy(
        frozenset({TASK_OFFERED}),
        ("task.accepted", "task.authorization_requested"),
    ),
    "decline": TaskCommandPolicy(frozenset({TASK_OFFERED}), ("task.acceptance_declined",)),
    "expire_offer": TaskCommandPolicy(frozenset({TASK_OFFERED}), ("task.offer_expired",)),
    "start": TaskCommandPolicy(frozenset({TASK_ACCEPTED}), ("task.started",)),
    "submit": TaskCommandPolicy(frozenset({TASK_IN_PROGRESS}), ("task.submitted",)),
    "review_approve": TaskCommandPolicy(frozenset({TASK_IN_REVIEW}), ("task.review_approved",)),
    "review_return": TaskCommandPolicy(frozenset({TASK_IN_REVIEW}), ("task.review_returned",)),
    "cancel": TaskCommandPolicy(
        frozenset(
            {
                TASK_OPEN,
                TASK_OFFERED,
                TASK_ACCEPTED,
                TASK_PENDING_AUTHORIZATION,
                TASK_AUTHORIZED,
                TASK_IN_PROGRESS,
                TASK_IN_REVIEW,
            }
        ),
        ("task.cancelled",),
    ),
    "authorization_approve": TaskCommandPolicy(
        frozenset({TASK_PENDING_AUTHORIZATION}),
        ("task.execution_authorized",),
    ),
    "authorization_reject": TaskCommandPolicy(
        frozenset({TASK_PENDING_AUTHORIZATION}),
        ("task.execution_rejected",),
    ),
    # state-machines.md §3.2: pending and approved authorizations may expire
    # before the worker Run starts; both return the task to open.
    "expire_authorization": TaskCommandPolicy(
        frozenset({TASK_PENDING_AUTHORIZATION, TASK_AUTHORIZED}),
        ("task.execution_authorization_expired",),
    ),
    "run_started": TaskCommandPolicy(frozenset({TASK_AUTHORIZED}), ("task.started",)),
    "run_submitted": TaskCommandPolicy(frozenset({TASK_IN_PROGRESS}), ("task.submitted",)),
    "revoke_execution": TaskCommandPolicy(
        frozenset({TASK_AUTHORIZED}),
        ("task.execution_revoked",),
    ),
    "fail_execution": TaskCommandPolicy(
        frozenset({TASK_AUTHORIZED, TASK_IN_PROGRESS}),
        ("task.execution_failed",),
    ),
}

# Target task state of every task.* event. The event set must stay aligned
# with the C-16 contract's TaskEventType enum.
EVENT_TARGET_STATE: dict[str, str] = {
    "task.offered": TASK_OFFERED,
    "task.accepted": TASK_ACCEPTED,
    "task.authorization_requested": TASK_PENDING_AUTHORIZATION,
    "task.acceptance_declined": TASK_OPEN,
    "task.offer_expired": TASK_OPEN,
    "task.cancelled": TASK_CANCELLED,
    "task.started": TASK_IN_PROGRESS,
    "task.submitted": TASK_IN_REVIEW,
    "task.review_approved": TASK_DONE,
    "task.review_returned": TASK_OPEN,
    "task.execution_authorized": TASK_AUTHORIZED,
    "task.execution_rejected": TASK_OPEN,
    "task.execution_authorization_expired": TASK_OPEN,
    "task.execution_revoked": TASK_OPEN,
    "task.execution_failed": TASK_OPEN,
}


@dataclass(frozen=True)
class AppliedTransition:
    """One executed state transition, in the shape of the event payload."""

    event_type: str
    task_id: str
    project_id: str
    from_state: str
    to_state: str
    state_version: int

    def payload(self) -> dict[str, object]:
        """Return the C-16 TaskEventData-shaped event payload."""

        return {
            "task_id": self.task_id,
            "project_id": self.project_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "state_version": self.state_version,
        }


def assert_expected_version(task: "Task", expected_version: int) -> None:
    """Reject commands built on a stale state_version."""

    if task.state_version != expected_version:
        raise DomainError(
            "state_conflict",
            "expected_version does not match current state_version",
            details={"expected_version": expected_version, "current": task.state_version},
        )


def assert_command_allowed(task: "Task", command: str) -> TaskCommandPolicy:
    """Reject commands whose source state is not permitted by the policy table."""

    policy = TASK_COMMAND_POLICIES.get(command)
    if policy is None:
        raise ValueError(f"unknown task command: {command}")
    if task.status not in policy.allowed_from:
        raise DomainError(
            "state_conflict",
            f"Command {command} is not allowed from status {task.status}",
            details={"command": command, "status": task.status},
        )
    return policy


def apply_transitions(task: "Task", events: tuple[str, ...]) -> list[AppliedTransition]:
    """Apply the ordered events, bumping state_version once per transition."""

    applied: list[AppliedTransition] = []
    for event_type in events:
        target = EVENT_TARGET_STATE.get(event_type)
        if target is None:
            raise ValueError(f"unknown task event: {event_type}")
        from_state = task.status
        task.state_version += 1
        task.status = target
        applied.append(
            AppliedTransition(
                event_type=event_type,
                task_id=task.id,
                project_id=task.project_id,
                from_state=from_state,
                to_state=target,
                state_version=task.state_version,
            )
        )
    return applied


def supersede_acceptance(acceptance: "TaskAcceptance") -> bool:
    """Close the current acceptance when its cycle ends; return whether it changed."""

    if acceptance.status in (ACCEPTANCE_OFFERED, ACCEPTANCE_ACCEPTED):
        acceptance.status = ACCEPTANCE_SUPERSEDED
        return True
    return False


def decline_offer(
    task: "Task",
    acceptance: "TaskAcceptance",
    *,
    reason: str | None,
    now: datetime,
) -> list[AppliedTransition]:
    """Shared decline/release of a current offer.

    Used by TaskStateMachineService.decline_task (after its guard) and by the
    C-02 member-removal cascade (after its admin check and task row lock) so
    both paths mutate acceptance/task fields identically.
    """

    assert_command_allowed(task, "decline")
    if acceptance.status != ACCEPTANCE_OFFERED:
        raise DomainError("state_conflict", "No current offer to decline")
    acceptance.status = ACCEPTANCE_DECLINED
    acceptance.declined_at = now
    acceptance.reason = reason
    task.assignee_type = None
    task.assignee_id = None
    task.offer_expires_at = None
    return apply_transitions(task, TASK_COMMAND_POLICIES["decline"].events)
