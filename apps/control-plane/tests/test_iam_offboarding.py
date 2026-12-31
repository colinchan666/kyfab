from collections.abc import Sequence
from unittest.mock import Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.modules.iam.offboarding import (
    OffboardingBlocker,
    UserOffboardingGuard,
    ensure_user_can_be_disabled,
)


class _FakeGuard:
    def __init__(self, blockers: Sequence[OffboardingBlocker] = ()) -> None:
        self.blockers = list(blockers)
        self.calls: list[tuple[object, str, str]] = []

    async def find_disable_blockers(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        user_id: str,
    ) -> Sequence[OffboardingBlocker]:
        self.calls.append((session, enterprise_id, user_id))
        return tuple(self.blockers)


async def test_disable_is_blocked_for_last_project_admin_or_manager_owner() -> None:
    session = Mock()
    guard = _FakeGuard(
        [
            OffboardingBlocker(project_id="project-1", reason="last_active_project_admin"),
            OffboardingBlocker(project_id="project-2", reason="active_manager_owner"),
        ]
    )

    with pytest.raises(DomainError) as excinfo:
        await ensure_user_can_be_disabled(
            session=session,
            guard=guard,
            enterprise_id="enterprise-1",
            user_id="user-1",
            current_status="active",
            new_status="disabled",
        )

    assert excinfo.value.code == "state_conflict"
    assert "last active project admin" in excinfo.value.message
    assert excinfo.value.details == {
        "blockers": [
            {"project_id": "project-1", "reason": "last_active_project_admin"},
            {"project_id": "project-2", "reason": "active_manager_owner"},
        ]
    }
    assert guard.calls == [(session, "enterprise-1", "user-1")]


async def test_disable_requires_configured_guard() -> None:
    with pytest.raises(DomainError) as excinfo:
        await ensure_user_can_be_disabled(
            session=Mock(),
            guard=None,
            enterprise_id="enterprise-1",
            user_id="user-1",
            current_status="active",
            new_status="disabled",
        )

    assert excinfo.value.code == "dependency_unavailable"


async def test_disable_passes_when_guard_finds_no_blockers() -> None:
    session = Mock()
    guard = _FakeGuard()

    await ensure_user_can_be_disabled(
        session=session,
        guard=guard,
        enterprise_id="enterprise-1",
        user_id="user-1",
        current_status="active",
        new_status="disabled",
    )

    assert guard.calls == [(session, "enterprise-1", "user-1")]
    assert isinstance(guard, UserOffboardingGuard)


async def test_non_disable_transitions_do_not_require_guard() -> None:
    for current_status, new_status in (
        ("active", "active"),
        ("disabled", "disabled"),
        ("disabled", "active"),
    ):
        guard = _FakeGuard([OffboardingBlocker("project-1", "last_active_project_admin")])
        await ensure_user_can_be_disabled(
            session=Mock(),
            guard=guard,
            enterprise_id="enterprise-1",
            user_id="user-1",
            current_status=current_status,
            new_status=new_status,
        )
        assert guard.calls == []
