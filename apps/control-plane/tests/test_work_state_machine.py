"""Unit tests for the pure task state machine (C-01).

Every documented transition, every forbidden path, and the version guard
are covered without a database; the service layer is covered by
tests/integration/test_work_commands.py.
"""

from datetime import UTC, datetime, timedelta

import pytest

from kyfab.core.errors import DomainError
from kyfab.modules.work.models import Task, TaskAcceptance
from kyfab.modules.work.service import (
    TaskActor,
    TaskStateMachineService,
    _authorization_deadline_passed,
    _is_expired,
)
from kyfab.modules.work.state_machine import (
    EVENT_TARGET_STATE,
    TASK_ACCEPTED,
    TASK_AUTHORIZED,
    TASK_COMMAND_POLICIES,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
    TASK_IN_REVIEW,
    TASK_OFFERED,
    TASK_OPEN,
    TASK_PENDING_AUTHORIZATION,
    AppliedTransition,
    apply_transitions,
    assert_command_allowed,
    assert_expected_version,
    supersede_acceptance,
)

ENTERPRISE_ID = "0193f60f-0600-73ba-8dba-25e5d557e71d"
PROJECT_ID = "0193f60f-0600-7100-8000-000000000001"
OWNER_ID = "0193f60f-0600-782e-a20d-ac88d8caede3"


def _task(status: str, *, version: int = 1) -> Task:
    return Task(
        enterprise_id=ENTERPRISE_ID,
        project_id=PROJECT_ID,
        human_owner_id=OWNER_ID,
        created_by_type="user",
        created_by_id=OWNER_ID,
        title="Consolidate payment providers",
        status=status,
        state_version=version,
    )


# docs/architecture/state-machines.md section 1.2, expressed as
# (command, allowed source states, ordered transition events).
DOCUMENTED_TRANSITIONS: dict[str, tuple[set[str], tuple[str, ...]]] = {
    "offer": ({TASK_OPEN}, ("task.offered",)),
    "accept_user": ({TASK_OFFERED}, ("task.accepted",)),
    "accept_agent": (
        {TASK_OFFERED},
        ("task.accepted", "task.authorization_requested"),
    ),
    "decline": ({TASK_OFFERED}, ("task.acceptance_declined",)),
    "expire_offer": ({TASK_OFFERED}, ("task.offer_expired",)),
    "start": ({TASK_ACCEPTED}, ("task.started",)),
    "submit": ({TASK_IN_PROGRESS}, ("task.submitted",)),
    "review_approve": ({TASK_IN_REVIEW}, ("task.review_approved",)),
    "review_return": ({TASK_IN_REVIEW}, ("task.review_returned",)),
    "cancel": (
        {
            TASK_OPEN,
            TASK_OFFERED,
            TASK_ACCEPTED,
            TASK_PENDING_AUTHORIZATION,
            TASK_AUTHORIZED,
            TASK_IN_PROGRESS,
            TASK_IN_REVIEW,
        },
        ("task.cancelled",),
    ),
    "authorization_approve": (
        {TASK_PENDING_AUTHORIZATION},
        ("task.execution_authorized",),
    ),
    "authorization_reject": (
        {TASK_PENDING_AUTHORIZATION},
        ("task.execution_rejected",),
    ),
    # state-machines.md §1.2 / §3.2 (ADR 0006): both pending_authorization and
    # authorized may expire before the worker Run starts.
    "expire_authorization": (
        {TASK_PENDING_AUTHORIZATION, TASK_AUTHORIZED},
        ("task.execution_authorization_expired",),
    ),
    "run_started": ({TASK_AUTHORIZED}, ("task.started",)),
    "run_submitted": ({TASK_IN_PROGRESS}, ("task.submitted",)),
    "revoke_execution": ({TASK_AUTHORIZED}, ("task.execution_revoked",)),
    "fail_execution": (
        {TASK_AUTHORIZED, TASK_IN_PROGRESS},
        ("task.execution_failed",),
    ),
}


def test_policy_table_matches_the_documented_transitions() -> None:
    assert set(TASK_COMMAND_POLICIES) == set(DOCUMENTED_TRANSITIONS)
    for command, (allowed, events) in DOCUMENTED_TRANSITIONS.items():
        policy = TASK_COMMAND_POLICIES[command]
        assert set(policy.allowed_from) == allowed, command
        assert policy.events == events, command

        # Every event is a documented transition and the final state always
        # leaves the command's own allowed source set.
        for event_type in events:
            assert event_type in EVENT_TARGET_STATE, command
        assert EVENT_TARGET_STATE[events[-1]] not in allowed, command


def test_event_target_state_covers_every_documented_task_event() -> None:
    assert set(EVENT_TARGET_STATE) == {
        "task.offered",
        "task.accepted",
        "task.authorization_requested",
        "task.acceptance_declined",
        "task.offer_expired",
        "task.cancelled",
        "task.started",
        "task.submitted",
        "task.review_approved",
        "task.review_returned",
        "task.execution_authorized",
        "task.execution_rejected",
        "task.execution_authorization_expired",
        "task.execution_revoked",
        "task.execution_failed",
    }


def test_apply_transitions_bumps_version_and_records_each_step() -> None:
    task = _task(TASK_OFFERED, version=2)
    applied = apply_transitions(task, ("task.accepted", "task.authorization_requested"))
    assert [step.event_type for step in applied] == [
        "task.accepted",
        "task.authorization_requested",
    ]
    assert task.status == TASK_PENDING_AUTHORIZATION
    assert task.state_version == 4
    assert applied[0] == AppliedTransition(
        event_type="task.accepted",
        task_id=task.id,
        project_id=PROJECT_ID,
        from_state=TASK_OFFERED,
        to_state=TASK_ACCEPTED,
        state_version=3,
    )
    assert applied[1].from_state == TASK_ACCEPTED
    assert applied[1].to_state == TASK_PENDING_AUTHORIZATION
    assert applied[1].state_version == 4
    assert applied[1].payload() == {
        "task_id": task.id,
        "project_id": PROJECT_ID,
        "from_state": TASK_ACCEPTED,
        "to_state": TASK_PENDING_AUTHORIZATION,
        "state_version": 4,
    }


def test_expiry_boundary_is_inclusive() -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    assert _is_expired(now - timedelta(microseconds=1), now) is True
    assert _is_expired(now, now) is True  # at the deadline: expired
    assert _is_expired(now + timedelta(microseconds=1), now) is False
    assert _is_expired(None, now) is False


def test_authorization_deadline_is_required_and_inclusive() -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    assert _authorization_deadline_passed(None, now) is True  # legacy null fails closed
    assert _authorization_deadline_passed(now, now) is True
    assert _authorization_deadline_passed(now - timedelta(microseconds=1), now) is True
    assert _authorization_deadline_passed(now + timedelta(microseconds=1), now) is False


def test_expected_version_guard_rejects_stale_commands() -> None:
    task = _task(TASK_OPEN, version=3)
    assert_expected_version(task, 3)
    with pytest.raises(DomainError) as error:
        assert_expected_version(task, 2)
    assert error.value.code == "state_conflict"
    assert error.value.details == {"expected_version": 2, "current": 3}


@pytest.mark.parametrize("command", sorted(DOCUMENTED_TRANSITIONS))
def test_no_command_applies_to_terminal_tasks(command: str) -> None:
    for status in sorted(TASK_FINAL_STATUSES):
        with pytest.raises(DomainError) as error:
            assert_command_allowed(_task(status), command)
        assert error.value.code == "state_conflict"


@pytest.mark.parametrize(
    ("status", "command"),
    [
        # open may only be offered.
        (TASK_OPEN, "accept_user"),
        (TASK_OPEN, "decline"),
        (TASK_OPEN, "start"),
        (TASK_OPEN, "submit"),
        (TASK_OPEN, "review_approve"),
        (TASK_OPEN, "authorization_approve"),
        (TASK_OPEN, "run_started"),
        (TASK_OPEN, "revoke_execution"),
        (TASK_OPEN, "fail_execution"),
        # offered cannot start work before acceptance.
        (TASK_OFFERED, "start"),
        (TASK_OFFERED, "submit"),
        (TASK_OFFERED, "review_approve"),
        (TASK_OFFERED, "authorization_approve"),
        (TASK_OFFERED, "run_started"),
        # pending_authorization can never jump straight into execution.
        (TASK_PENDING_AUTHORIZATION, "run_started"),
        (TASK_PENDING_AUTHORIZATION, "start"),
        (TASK_PENDING_AUTHORIZATION, "submit"),
        (TASK_PENDING_AUTHORIZATION, "run_submitted"),
        # an accepted agent task must not bypass authorization.
        (TASK_ACCEPTED, "authorization_approve"),
        (TASK_ACCEPTED, "run_started"),
        # authorized tasks have not started yet.
        (TASK_AUTHORIZED, "submit"),
        (TASK_AUTHORIZED, "review_approve"),
        # in_progress tasks are not reviewed before submission.
        (TASK_IN_PROGRESS, "review_approve"),
        (TASK_IN_PROGRESS, "start"),
        # in_review tasks only accept review commands.
        (TASK_IN_REVIEW, "submit"),
        (TASK_IN_REVIEW, "start"),
    ],
)
def test_forbidden_transitions_are_rejected(status: str, command: str) -> None:
    with pytest.raises(DomainError) as error:
        assert_command_allowed(_task(status), command)
    assert error.value.code == "state_conflict"


def test_accept_agent_policy_requests_authorization_in_the_same_command() -> None:
    task = _task(TASK_OFFERED)
    applied = apply_transitions(task, TASK_COMMAND_POLICIES["accept_agent"].events)
    assert [step.event_type for step in applied] == [
        "task.accepted",
        "task.authorization_requested",
    ]
    assert applied[0].to_state == TASK_ACCEPTED
    assert applied[1].to_state == TASK_PENDING_AUTHORIZATION


def test_supersede_acceptance_closes_only_current_records() -> None:
    active = TaskAcceptance(
        enterprise_id=ENTERPRISE_ID,
        project_id=PROJECT_ID,
        task_id="0193f60f-0600-7400-8000-000000000001",
        actor_type="user",
        actor_id=OWNER_ID,
        status=TASK_OFFERED,
    )
    assert supersede_acceptance(active) is True
    assert active.status == "superseded"
    assert supersede_acceptance(active) is False
    closed = TaskAcceptance(
        enterprise_id=ENTERPRISE_ID,
        project_id=PROJECT_ID,
        task_id="0193f60f-0600-7400-8000-000000000001",
        actor_type="user",
        actor_id=OWNER_ID,
        status="declined",
    )
    assert supersede_acceptance(closed) is False


def test_unknown_commands_and_events_are_programmer_errors() -> None:
    with pytest.raises(ValueError):
        assert_command_allowed(_task(TASK_OPEN), "teleport")
    with pytest.raises(ValueError):
        apply_transitions(_task(TASK_OPEN), ("task.beamed_up",))


def test_human_only_commands_reject_agent_actors() -> None:
    agent = TaskActor(type="agent", id="0193f60f-0600-7200-8000-000000000003")
    for command in ("review", "cancel", "decide", "start", "submit"):
        with pytest.raises(DomainError) as error:
            TaskStateMachineService._require_human(agent, command)
        assert error.value.code == "forbidden"
    system = TaskActor(type="system", id="scheduler")
    with pytest.raises(DomainError):
        TaskStateMachineService._require_human(system, "decide")
    human = TaskActor(type="user", id=OWNER_ID)
    TaskStateMachineService._require_human(human, "review")
