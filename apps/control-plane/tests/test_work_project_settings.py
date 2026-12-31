"""Unit tests for C-03 project settings validation and TTL resolution."""

from typing import Any

import pytest

from kyfab.core.errors import DomainError
from kyfab.modules.work.bindings import ManagerBindingInfo, ManagerBindingPort
from kyfab.modules.work.settings import (
    DEFAULT_EXECUTION_AUTHORIZATION_TTL_SECONDS,
    DEFAULT_OFFER_TTL_SECONDS,
    MAX_PROJECT_TTL_SECONDS,
    resolve_execution_authorization_ttl,
    resolve_offer_ttl,
    validate_project_settings,
)
from tests.manager_binding_fake import FakeManagerBindingPort


def test_validate_project_settings_accepts_contract_fields() -> None:
    settings = {
        "offer_ttl_seconds": 600,
        "execution_authorization_ttl_seconds": 3600,
        "max_active_worker_runs": 1,
        "auto_accept_allowed": True,
        "tool_approval_ttl_seconds": 120,
    }
    assert validate_project_settings(settings) == settings


@pytest.mark.parametrize(
    "bad",
    [
        {"unknown_key": 1},
        {"offer_ttl_seconds": 0},
        {"offer_ttl_seconds": -5},
        {"offer_ttl_seconds": True},
        {"offer_ttl_seconds": None},
        {"offer_ttl_seconds": MAX_PROJECT_TTL_SECONDS + 1},
        {"execution_authorization_ttl_seconds": "60"},
        {"execution_authorization_ttl_seconds": None},
        {"tool_approval_ttl_seconds": MAX_PROJECT_TTL_SECONDS + 1},
        {"max_active_worker_runs": None},
        {"auto_accept_allowed": 1},
        {"auto_accept_allowed": None},
    ],
)
def test_validate_project_settings_rejects_invalid_values(bad: dict[str, Any]) -> None:
    with pytest.raises(DomainError) as exc_info:
        validate_project_settings(bad)
    assert exc_info.value.code == "validation_failed"


def test_resolve_ttl_defaults_and_overrides() -> None:
    assert MAX_PROJECT_TTL_SECONDS == 2_592_000
    assert resolve_offer_ttl({}) == DEFAULT_OFFER_TTL_SECONDS
    assert resolve_offer_ttl({"offer_ttl_seconds": 90}) == 90
    assert resolve_offer_ttl({"offer_ttl_seconds": 90}, override=45) == 45
    assert resolve_offer_ttl({}, override=MAX_PROJECT_TTL_SECONDS) == MAX_PROJECT_TTL_SECONDS
    assert resolve_execution_authorization_ttl({}) == DEFAULT_EXECUTION_AUTHORIZATION_TTL_SECONDS
    assert resolve_execution_authorization_ttl({"execution_authorization_ttl_seconds": 30}) == 30
    assert (
        resolve_execution_authorization_ttl(
            {"execution_authorization_ttl_seconds": MAX_PROJECT_TTL_SECONDS}
        )
        == MAX_PROJECT_TTL_SECONDS
    )
    with pytest.raises(DomainError) as err:
        resolve_offer_ttl({}, override=MAX_PROJECT_TTL_SECONDS + 1)
    assert err.value.code == "validation_failed"
    with pytest.raises(DomainError) as err:
        resolve_execution_authorization_ttl(
            {"execution_authorization_ttl_seconds": MAX_PROJECT_TTL_SECONDS + 1}
        )
    assert err.value.code == "validation_failed"


def test_fake_port_satisfies_protocol_and_binding_invariants() -> None:
    import asyncio

    async def run() -> None:
        fake = FakeManagerBindingPort()
        typed_port: ManagerBindingPort = fake
        assert isinstance(typed_port, ManagerBindingPort)

        agents = {
            "agent-a": ("owner-1", "v1-active"),
            "agent-b": ("owner-2", "v2-active"),
        }
        for aid, (owner, ver) in agents.items():
            typed_port.add_agent(
                aid, owner_user_id=owner, active_version_id=ver, extra_version_ids=("old",)
            )

        first = await typed_port.create_manager_binding(
            None,  # type: ignore[arg-type]
            binding_id="bind-1",
            enterprise_id="ent-1",
            project_id="proj-1",
            agent_id="agent-a",
            agent_version_id="v1-active",
            owner_user_id="owner-1",
            created_by_user_id="owner-1",
        )
        assert isinstance(first, ManagerBindingInfo)
        assert typed_port.active_count("proj-1") == 1

        # Non-owner cannot bind or replace to someone else's Agent; old manager stays active.
        with pytest.raises(DomainError) as err:
            await typed_port.replace_active_manager(
                None,  # type: ignore[arg-type]
                binding_id="bind-2",
                enterprise_id="ent-1",
                project_id="proj-1",
                agent_id="agent-b",
                agent_version_id="v2-active",
                owner_user_id="owner-1",
                created_by_user_id="owner-1",
            )
        assert err.value.code == "forbidden"
        current = await typed_port.get_active_manager(
            None,  # type: ignore[arg-type]
            enterprise_id="ent-1",
            project_id="proj-1",
        )
        assert current is not None and current.id == "bind-1"
        assert typed_port.active_count("proj-1") == 1

        # Non-active version rejected.
        with pytest.raises(DomainError):
            await typed_port.create_manager_binding(
                None,  # type: ignore[arg-type]
                binding_id="bind-other",
                enterprise_id="ent-1",
                project_id="proj-2",
                agent_id="agent-a",
                agent_version_id="old",
                owner_user_id="owner-1",
                created_by_user_id="owner-1",
            )
        assert typed_port.active_count("proj-2") == 0

        swapped = await typed_port.replace_active_manager(
            None,  # type: ignore[arg-type]
            binding_id="bind-2",
            enterprise_id="ent-1",
            project_id="proj-1",
            agent_id="agent-b",
            agent_version_id="v2-active",
            owner_user_id="owner-2",
            created_by_user_id="owner-2",
        )
        assert swapped.id == "bind-2"
        assert typed_port.active_count("proj-1") == 1
        assert typed_port.bindings["bind-1"].status == "removed"
        assert typed_port.bindings["bind-1"].removed_at is not None

    asyncio.run(run())
