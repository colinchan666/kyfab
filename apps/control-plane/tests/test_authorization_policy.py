from kyfab.modules.iam.authorization import project_role_allows


def test_project_role_permission_primitives_are_role_based() -> None:
    for role in ("owner", "admin", "member", "viewer"):
        assert project_role_allows(role, "project.read")
        assert project_role_allows(role, "project.agent.read")
        assert project_role_allows(role, "project.task.read")
        assert project_role_allows(role, "run.read")

    assert project_role_allows("owner", "project.manage")
    assert project_role_allows("admin", "project.member.manage")
    assert not project_role_allows("member", "project.agent.manage")
    assert not project_role_allows("viewer", "project.task.create")
    assert project_role_allows("member", "project.task.create")
    assert not project_role_allows("member", "project.audit.read")
    assert not project_role_allows("owner", "unpublished.action")


def test_unpublished_actions_default_to_deny() -> None:
    assert not project_role_allows("viewer", "project.task.approve")
    assert not project_role_allows("owner", "project.task.approve")


def test_enterprise_action_roles_come_from_the_policy_table() -> None:
    from kyfab.modules.iam.authorization import (
        ENTERPRISE_ACTION_ROLES,
        EnterpriseAction,
        enterprise_role_allows,
    )

    assert set(ENTERPRISE_ACTION_ROLES) == set(EnterpriseAction)
    assert enterprise_role_allows("member", "enterprise.read")
    assert not enterprise_role_allows("member", "enterprise.manage")
    assert enterprise_role_allows("admin", "enterprise.audit.read")
    assert not enterprise_role_allows("admin", "unpublished.action")
    assert not enterprise_role_allows("unknown-role", "enterprise.read")


def test_team_action_roles_and_enterprise_manager_override_are_table_driven() -> None:
    from kyfab.modules.iam.authorization import (
        TEAM_ACTION_ROLES,
        TeamAction,
        enterprise_manager_allows_team_action,
        team_role_allows,
    )

    assert set(TEAM_ACTION_ROLES) == set(TeamAction)
    assert team_role_allows("member", "team.member.read")
    assert team_role_allows("admin", "team.manage")
    assert not team_role_allows("member", "team.manage")
    assert team_role_allows("owner", "runtime_registration_token.create")
    assert not team_role_allows("member", "runtime_registration_token.create")
    assert enterprise_manager_allows_team_action("owner", "runtime_registration_token.create")
    assert not enterprise_manager_allows_team_action("owner", "team.manage")
    assert not team_role_allows("owner", "unpublished.action")
