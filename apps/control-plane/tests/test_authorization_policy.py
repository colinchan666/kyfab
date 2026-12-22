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
