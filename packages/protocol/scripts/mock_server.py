#!/usr/bin/env python3
"""Stateful X-01 mock server for the A, B, and C contract slices.

Run with the control-plane development environment:

    cd apps/control-plane
    uv run python ../../packages/protocol/scripts/mock_server.py

The mock implements the happy path and representative failure responses for
OIDC login, enterprise/team/user/member APIs, audit-event reads, the A-05
permission-query decision contract, A-06 runtime registration credentials,
A-07 quota policies, A-09 inbox notifications, the C-16 work slice:
projects, project membership, the in-memory task state machine (offers,
acceptance, human execution authorization, review, cancel), acceptance and
authorization history, comments, knowledge mounts, spaces, collections, and
project-scoped knowledge search — plus the B-19 agent slice: user agents
and immutable versions, the project Agent directory with worker bindings
and atomic manager replacement, visible runtimes, run status, the
resumable run event stream, run cancel, and the human tool-approval
decision.

The task transitions import the same policy table as the C-01 control-plane
implementation. The mock stops the Agent path at authorized: the worker Run
lifecycle itself is B-owned; REST here exposes reads, cancel, and the
approval decision while the gateway drives the rest (X-02). Run and
tool-approval transitions follow docs/architecture/state-machines.md
section 4; domain events are recorded in memory only.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from kyfab.core.ids import new_id
from kyfab.modules.iam.authorization import (
    USER_SELF_ACTIONS,
    enterprise_manager_allows_team_action,
    enterprise_role_allows,
    team_role_allows,
)
from kyfab.modules.work.state_machine import (
    EVENT_TARGET_STATE,
    TASK_COMMAND_POLICIES,
)

PROTOCOL_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PROTOCOL_ROOT / "contracts" / "fixtures"
DEFAULT_DESKTOP_REDIRECT = "kyfab://auth/callback"
LOGIN_TRANSACTION_TTL_SECONDS = 600
LOGIN_TICKET_TTL_SECONDS = 60

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _fixture(relative: str) -> dict:
    return json.loads((FIXTURES / relative).read_text(encoding="utf-8"))


class MockError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


class OIDCStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enterprise_slug: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*$")
    client_state: str = Field(min_length=16, max_length=500)


class TicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket: str = Field(min_length=1, max_length=200)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(min_length=1, max_length=200)


class EnterprisePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    settings: dict | None = None


class TeamCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*$")


class TeamMemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    role: Literal["owner", "admin", "member"] = "member"


class TeamMemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["owner", "admin", "member"]


class EnterpriseUserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enterprise_role: Literal["owner", "admin", "member"] | None = None
    status: Literal["active", "disabled"] | None = None

    @model_validator(mode="after")
    def require_change(self) -> EnterpriseUserUpdate:
        if self.enterprise_role is None and self.status is None:
            raise ValueError("At least one of enterprise_role or status is required")
        return self


class TeamUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    status: Literal["active", "archived"] | None = None

    @model_validator(mode="after")
    def require_change(self) -> TeamUpdate:
        if self.name is None and self.status is None:
            raise ValueError("At least one of name or status is required")
        return self


class PermissionResource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1, max_length=80)
    id: str


class PermissionQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(
        min_length=3,
        max_length=160,
        pattern=r"^[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)+$",
    )
    resource: PermissionResource


class RuntimeRegistrationTokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_type: Literal["user", "team"]
    owner_id: str


class QuotaPolicyUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_type: Literal["enterprise", "team", "user"]
    scope_id: str
    value: int = Field(ge=0)


ProjectTTL = Annotated[int, Field(strict=True, ge=1, le=2_592_000)]


class ProjectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    offer_ttl_seconds: ProjectTTL = 3600
    execution_authorization_ttl_seconds: ProjectTTL = 86400
    tool_approval_ttl_seconds: ProjectTTL | None = None
    max_active_worker_runs: int | None = Field(default=None, ge=1)
    auto_accept_allowed: bool | None = None

    @model_validator(mode="after")
    def reject_nulls(self) -> ProjectSettings:
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Project settings cannot be null")
        return self


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    manager_agent_id: str
    manager_agent_version_id: str
    settings: ProjectSettings = Field(default_factory=ProjectSettings)


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    status: Literal["active", "archived"] | None = None
    settings: ProjectSettings = Field(default_factory=ProjectSettings)

    def require_change(self) -> ProjectUpdate:
        present = self.model_fields_set & {"name", "description", "status", "settings"}
        if not present:
            raise MockError(400, "validation_failed", "At least one field is required")
        for field in present - {"description"}:
            if getattr(self, field) is None:
                raise MockError(400, "validation_failed", f"{field} must not be null")
        return self


class ProjectMemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    role: Literal["owner", "admin", "member", "viewer"] = "member"


class ProjectMemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["owner", "admin", "member", "viewer"]


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_task_id: str | None = None
    human_owner_id: str | None = None
    title: str = Field(min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=10000)


class TaskOfferCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    assignee_type: Literal["user", "agent"]
    assignee_id: str


class TaskCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)


class TaskDeclineCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=500)


class TaskSubmitCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    summary: str | None = Field(default=None, max_length=1000)


class TaskReviewCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    decision: Literal["approve", "return"]
    reason: str | None = Field(default=None, max_length=500)


class TaskCancelCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=500)


class AuthorizationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    decision: Literal["approve", "reject"]
    scope: dict | None = None
    budget: dict | None = None


class TaskCommentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=5000)
    parent_id: str | None = None


class KnowledgeMountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    collection_id: str
    version_mode: Literal["latest", "pinned"]
    snapshot_id: str | None = None


class KnowledgeMountUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_mode: Literal["latest", "pinned"] | None = None
    snapshot_id: str | None = None

    def require_change(self) -> KnowledgeMountUpdate:
        if self.version_mode is None and self.snapshot_id is None:
            raise MockError(400, "validation_failed", "At least one field is required")
        return self


class KnowledgeCollectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    restricted: bool = False


class KnowledgeSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=10, ge=1, le=50)
    collection_ids: list[str] | None = None


# ---------------------------------------------------------------------------
# B-19 agent slice models and run/tool-approval transition tables
# (docs/architecture/state-machines.md sections 4.2/4.3)
# ---------------------------------------------------------------------------


class AgentVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_id: str
    instructions: str = Field(max_length=50000)
    skills: list[str] = Field(default_factory=list)
    model_ref: str = Field(min_length=1, max_length=200)
    config: dict = Field(default_factory=dict)
    dsh_version: str = Field(min_length=1, max_length=32)


class AgentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)
    first_version: AgentVersionCreate


class AgentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    status: Literal["active", "paused", "archived"] | None = None


class WorkerBindingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    agent_version_id: str
    auto_accept: bool = False
    max_concurrent_runs: int = Field(default=1, ge=1, le=64)
    subscriptions: list[str] = Field(default_factory=list)


class BindingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    auto_accept: bool | None = None
    max_concurrent_runs: int | None = Field(default=None, ge=1, le=64)
    subscriptions: list[str] | None = None
    status: Literal["active", "paused"] | None = None


class ManagerAgentReplace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    agent_version_id: str


class RunCancel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=500)


class ToolApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=500)


# Run lifecycle mirrors docs/architecture/state-machines.md 4.2. The mock
# only drives run.cancelled and run.resumed from REST; the gateway frames
# (B-05/X-02) drive the rest. The full table stays here so the mock and the
# contract cannot drift on the terminal set or allowed sources.
RUN_EVENT_TARGET_STATE: dict[str, str] = {
    "run.created": "queued",
    "run.leased": "leased",
    "run.started": "running",
    "run.lease_requeued": "queued",
    "run.approval_requested": "waiting_approval",
    "run.resumed": "running",
    "run.completed": "completed",
    "run.failed": "failed",
    "run.cancelled": "cancelled",
    "run.lost": "lost",
}
RUN_EVENT_ALLOWED_FROM: dict[str, tuple[str, ...]] = {
    "run.leased": ("queued",),
    "run.started": ("leased",),
    "run.lease_requeued": ("leased",),
    "run.approval_requested": ("running",),
    "run.resumed": ("waiting_approval",),
    "run.completed": ("running",),
    "run.failed": ("queued", "leased", "running", "waiting_approval"),
    "run.cancelled": ("queued", "leased", "running", "waiting_approval"),
    "run.lost": ("leased", "running", "waiting_approval"),
}
RUN_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "lost"})

# Tool-approval lifecycle mirrors state-machines.md 4.3.
TOOL_APPROVAL_DECISION_TARGET: dict[str, str] = {
    "approve": "approved",
    "reject": "rejected",
}


# Task transitions reuse the C-01 policy tables (TASK_COMMAND_POLICIES,
# EVENT_TARGET_STATE imported above from kyfab.modules.work.state_machine)
# so the mock and the control-plane implementation agree by construction;
# see docs/architecture/state-machines.md section 1.
#
# The shared table stays pure; mock-only guard flags layer on top of it
# here instead of being copied into the table.
MOCK_COMMAND_GUARDS: dict[str, str | None] = {
    "start": "human_assignee",
}


@dataclass(slots=True)
class MockSession:
    access_token: str
    refresh_token: str
    user_id: str
    enterprise_id: str


@dataclass(slots=True)
class MockState:
    me: dict = field(default_factory=lambda: copy.deepcopy(_fixture("auth/me.json")))
    enterprise: dict = field(default_factory=lambda: copy.deepcopy(_fixture("iam/enterprise.json")))
    enterprise_users: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("iam/enterprise-users.json")["items"])
    )
    quota_policies: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("quotas/quota-policy-list.json")["items"])
    )
    notifications: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("notifications/inbox.json")["items"])
    )
    runtime_registration_tokens: dict[str, dict] = field(default_factory=dict)
    teams: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("iam/teams.json")["items"])
    )
    members: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("iam/team-members.json")["items"])
    )
    audit_events: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("audit/audit-events.json")["items"])
    )
    projects: list[dict] = field(default_factory=lambda: [_fixture("work/project.json")])
    project_members: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("work/project-members.json")["items"])
    )
    tasks: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("work/tasks.json")["items"])
    )
    task_acceptances: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("work/task-acceptances.json")["items"])
    )
    task_authorizations: list[dict] = field(
        default_factory=lambda: copy.deepcopy(
            _fixture("work/task-execution-authorizations.json")["items"]
        )
    )
    task_comments: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("work/task-comments.json")["items"])
    )
    knowledge_spaces: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("knowledge/spaces.json")["items"])
    )
    knowledge_collections: list[dict] = field(
        default_factory=lambda: [_fixture("knowledge/collection.json")]
    )
    knowledge_mounts: list[dict] = field(
        default_factory=lambda: [_fixture("work/knowledge-mount.json")]
    )
    knowledge_search_results: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("knowledge/search-response.json")["items"])
    )
    agents: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("agent/agents.json")["items"])
    )
    agent_versions: list[dict] = field(
        default_factory=lambda: [
            _fixture("agent/agent-manager-version.json"),
            _fixture("agent/agent-version.json"),
        ]
    )
    agent_bindings: list[dict] = field(
        default_factory=lambda: [
            _fixture("agent/project-manager-binding.json"),
            _fixture("agent/project-agent-binding.json"),
        ]
    )
    runtimes: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("agent/runtimes.json")["items"])
    )
    runs: list[dict] = field(
        default_factory=lambda: [
            _fixture("agent/run.json"),
            _fixture("agent/run-waiting-approval.json"),
        ]
    )
    run_events: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("agent/run-events.json")["items"])
    )
    tool_approvals: list[dict] = field(
        default_factory=lambda: [_fixture("agent/tool-approval.json")]
    )
    domain_events: list[dict] = field(default_factory=list)
    transactions: dict[str, dict] = field(default_factory=dict)
    tickets: dict[str, dict] = field(default_factory=dict)
    sessions: dict[str, MockSession] = field(default_factory=dict)
    access_tokens: dict[str, str] = field(default_factory=dict)
    refresh_tokens: dict[str, str] = field(default_factory=dict)
    idempotency: dict[tuple[str, str, str], dict] = field(default_factory=dict)


def _error_envelope(code: str, message: str, details: dict | None = None) -> dict:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
            "request_id": new_id(),
        }
    }


def _append_query(uri: str, **params: str) -> str:
    separator = "&" if "?" in uri else "?"
    return f"{uri}{separator}{urlencode(params)}"


def _paginate(items: list[dict], cursor: str | None, limit: int) -> tuple[list[dict], str | None]:
    try:
        start = int(cursor) if cursor else 0
    except ValueError as exc:
        raise MockError(400, "validation_failed", "Invalid cursor") from exc
    if start < 0:
        raise MockError(400, "validation_failed", "Invalid cursor")
    page = items[start : start + limit]
    next_cursor = str(start + limit) if start + limit < len(items) else None
    return page, next_cursor


def create_mock_app() -> FastAPI:
    """Create an isolated mock application with fresh in-memory mock state."""

    mock_state = MockState()
    app = FastAPI(
        title="Kyfab A/B/C contract mock server",
        version="0.1.0",
        docs_url="/mock/docs",
        openapi_url="/mock/openapi.json",
    )
    app.state.mock_state = mock_state
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(MockError)
    async def mock_error_handler(_: Request, exc: MockError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_envelope(exc.code, exc.message, exc.details),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": error.get("loc", []), "type": error.get("type"), "msg": error.get("msg")}
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=400,
            content=_error_envelope(
                "validation_failed", "Request validation failed", {"errors": errors}
            ),
        )

    def _require_session(request: Request) -> MockSession:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        session_id = mock_state.access_tokens.get(token.strip())
        if scheme.lower() != "bearer" or not token or not session_id:
            raise MockError(401, "unauthenticated", "Authentication is required")
        return mock_state.sessions[session_id]

    def _require_enterprise(enterprise_id: str) -> dict:
        if enterprise_id != mock_state.enterprise["id"]:
            raise MockError(404, "not_found", "Enterprise not found")
        return mock_state.enterprise

    def _require_team(team_id: str) -> dict:
        for team in mock_state.teams:
            if team["id"] == team_id and team["enterprise_id"] == mock_state.enterprise["id"]:
                return team
        raise MockError(404, "not_found", "Team not found")

    def _require_enterprise_user(user_id: str) -> dict:
        for user in mock_state.enterprise_users:
            if user["id"] == user_id and user["enterprise_id"] == mock_state.enterprise["id"]:
                return user
        raise MockError(404, "not_found", "Enterprise user not found")

    def _require_quota_scope(enterprise_id: str, payload: QuotaPolicyUpsert) -> None:
        if payload.scope_type == "enterprise":
            if payload.scope_id != enterprise_id:
                raise MockError(404, "not_found", "Quota scope not found")
        elif payload.scope_type == "team":
            _require_team(payload.scope_id)
        else:
            _require_enterprise_user(payload.scope_id)

    def _team_role(team_id: str, user_id: str) -> str | None:
        for membership in mock_state.members:
            if membership["team_id"] == team_id and membership["user_id"] == user_id:
                return membership["role"]
        return None

    def _user_profile(user: dict) -> dict:
        return {
            field: copy.deepcopy(user[field])
            for field in (
                "id",
                "enterprise_id",
                "email",
                "display_name",
                "enterprise_role",
            )
        }

    def _sync_user_snapshots(user: dict) -> None:
        if mock_state.me["user"]["id"] == user["id"]:
            mock_state.me["user"].update(_user_profile(user))
        for membership in mock_state.members:
            if membership["user_id"] == user["id"]:
                membership["user"].update(_user_profile(user))

    def _permission_decision(session: MockSession, query: PermissionQuery) -> dict:
        user = next(
            (item for item in mock_state.enterprise_users if item["id"] == session.user_id),
            None,
        )
        if user is None or user["status"] != "active":
            return {
                **query.model_dump(mode="json"),
                "allowed": False,
                "reason": "deny_by_default",
                "role": None,
            }
        allowed = False
        reason = "deny_by_default"
        role: str | None = None
        if query.resource.type == "enterprise":
            enterprise = _require_enterprise(query.resource.id)
            candidate_role = user["enterprise_role"]
            allowed = enterprise["status"] == "active" and enterprise_role_allows(
                candidate_role, query.action
            )
            if allowed:
                reason = "enterprise_role"
                role = candidate_role
        elif query.resource.type == "team":
            team = _require_team(query.resource.id)
            team_role = _team_role(team["id"], session.user_id)
            if enterprise_manager_allows_team_action(user["enterprise_role"], query.action):
                allowed = True
                reason = "enterprise_role"
                role = user["enterprise_role"]
            elif team_role is not None and team_role_allows(team_role, query.action):
                allowed = True
                reason = "team_role"
                role = team_role
        elif query.resource.type == "user":
            _require_enterprise_user(query.resource.id)
            if query.action in USER_SELF_ACTIONS and query.resource.id == session.user_id:
                allowed = True
                reason = "resource_owner"
        decision = query.model_dump(mode="json")
        decision.update(allowed=allowed, reason=reason, role=role)
        return decision

    def _issue_tokens(session: MockSession) -> dict:
        access = f"kfa_mock_{secrets.token_urlsafe(18)}"
        refresh = f"kfr_mock_{secrets.token_urlsafe(18)}"
        session.access_token = access
        session.refresh_token = refresh
        mock_state.access_tokens[access] = session_id_for(session)
        mock_state.refresh_tokens[refresh] = session_id_for(session)
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": 900,
            "refresh_expires_in": 2_592_000,
        }

    def session_id_for(session: MockSession) -> str:
        for session_id, stored in mock_state.sessions.items():
            if stored is session:
                return session_id
        raise KeyError("mock session is not registered")

    def _fingerprint(payload: BaseModel | None) -> str:
        if payload is None:
            return "null"
        value = payload.model_dump(mode="json", exclude_unset=True)
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    def _idempotency_replay(
        session: MockSession,
        scope: str,
        key: str,
        fingerprint: str,
    ) -> dict | None:
        record = mock_state.idempotency.get((session.user_id, scope, key))
        if record is None:
            return None
        if record["fingerprint"] != fingerprint:
            raise MockError(
                409,
                "idempotency_conflict",
                "Idempotency-Key was reused with a different request",
            )
        return record

    def _idempotent_result(record: dict) -> Response:
        if record["status_code"] == 204:
            return Response(status_code=204)
        return JSONResponse(
            status_code=record["status_code"], content=copy.deepcopy(record["body"])
        )

    def _remember_idempotency(
        session: MockSession,
        scope: str,
        key: str,
        fingerprint: str,
        status_code: int,
        body: dict | None,
    ) -> None:
        mock_state.idempotency[(session.user_id, scope, key)] = {
            "fingerprint": fingerprint,
            "status_code": status_code,
            "body": copy.deepcopy(body),
        }

    @app.get("/mock/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "kyfab-abc-slice-mock"}

    @app.post("/api/v1/auth/oidc/start")
    async def start_login(payload: OIDCStartRequest, request: Request) -> JSONResponse:
        if payload.enterprise_slug != mock_state.enterprise["slug"]:
            raise MockError(404, "enterprise_not_found", "Enterprise not found")
        now = _utcnow()
        state_value = secrets.token_urlsafe(32)
        expires_at = now + timedelta(seconds=LOGIN_TRANSACTION_TTL_SECONDS)
        mock_state.transactions[state_value] = {
            "enterprise_slug": payload.enterprise_slug,
            "client_state": payload.client_state,
            "expires_at": expires_at,
        }
        base = str(request.base_url).rstrip("/")
        authorization_url = f"{base}/mock/oidc/authorize?state={quote(state_value)}"
        response = JSONResponse(
            {
                "authorization_url": authorization_url,
                "expires_at": _iso(expires_at),
            }
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/mock/oidc/authorize")
    async def mock_authorize(state: str) -> RedirectResponse:
        transaction = mock_state.transactions.get(state)
        if transaction is None or transaction["expires_at"] <= _utcnow():
            mock_state.transactions.pop(state, None)
            raise MockError(400, "invalid_login_state", "Login state is invalid or expired")
        return RedirectResponse(
            f"/api/v1/auth/oidc/callback?{urlencode({'code': 'mock-code', 'state': state})}",
            status_code=302,
        )

    @app.get("/api/v1/auth/oidc/callback")
    async def finish_login(
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        if error:
            raise MockError(
                400, "oidc_authorization_denied", "OIDC authorization was not completed"
            )
        state_value = state or ""
        transaction = mock_state.transactions.get(state_value)
        if not code or transaction is None:
            raise MockError(400, "invalid_login_state", "Login state is invalid or expired")
        mock_state.transactions.pop(state_value, None)
        if transaction["expires_at"] <= _utcnow():
            raise MockError(400, "invalid_login_state", "Login state is invalid or expired")
        ticket = f"kft_mock_{secrets.token_urlsafe(24)}"
        mock_state.tickets[ticket] = {
            "user_id": mock_state.me["user"]["id"],
            "enterprise_id": mock_state.enterprise["id"],
            "expires_at": _utcnow() + timedelta(seconds=LOGIN_TICKET_TTL_SECONDS),
        }
        redirect = _append_query(
            os.getenv("KYFAB_MOCK_DESKTOP_REDIRECT_URI", DEFAULT_DESKTOP_REDIRECT),
            ticket=ticket,
            client_state=transaction["client_state"],
        )
        response = RedirectResponse(redirect, status_code=302)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/v1/auth/session/exchange")
    async def exchange(payload: TicketRequest) -> JSONResponse:
        ticket = mock_state.tickets.pop(payload.ticket, None)
        if ticket is None or ticket["expires_at"] <= _utcnow():
            raise MockError(400, "invalid_login_ticket", "Login ticket is invalid or expired")
        session_id = new_id()
        session = MockSession(
            access_token="",
            refresh_token="",
            user_id=ticket["user_id"],
            enterprise_id=ticket["enterprise_id"],
        )
        mock_state.sessions[session_id] = session
        response = JSONResponse(_issue_tokens(session))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/v1/auth/session/refresh")
    async def refresh(payload: RefreshRequest) -> JSONResponse:
        session_id = mock_state.refresh_tokens.pop(payload.refresh_token, None)
        if session_id is None:
            raise MockError(401, "unauthenticated", "Refresh token is invalid or expired")
        session = mock_state.sessions[session_id]
        mock_state.access_tokens.pop(session.access_token, None)
        response = JSONResponse(_issue_tokens(session))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/v1/auth/logout", status_code=204)
    async def logout(request: Request) -> Response:
        session = _require_session(request)
        session_id = session_id_for(session)
        mock_state.access_tokens.pop(session.access_token, None)
        mock_state.refresh_tokens.pop(session.refresh_token, None)
        mock_state.sessions.pop(session_id, None)
        return Response(status_code=204)

    @app.get("/api/v1/me")
    async def get_me(request: Request) -> dict:
        session = _require_session(request)
        teams = []
        for team in mock_state.teams:
            role = _team_role(team["id"], session.user_id)
            if role is not None:
                teams.append(
                    {
                        "id": team["id"],
                        "name": team["name"],
                        "slug": team["slug"],
                        "role": role,
                    }
                )
        return {
            "user": copy.deepcopy(mock_state.me["user"]),
            "enterprise": {
                "id": mock_state.enterprise["id"],
                "name": mock_state.enterprise["name"],
                "slug": mock_state.enterprise["slug"],
            },
            "teams": teams,
            "projects": [],
        }

    @app.get("/api/v1/enterprises/{enterprise_id}")
    async def get_enterprise(enterprise_id: str, request: Request) -> dict:
        _require_session(request)
        return copy.deepcopy(_require_enterprise(enterprise_id))

    @app.patch("/api/v1/enterprises/{enterprise_id}")
    async def patch_enterprise(
        enterprise_id: str,
        payload: EnterprisePatch,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"enterprise.patch:{enterprise_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        enterprise = _require_enterprise(enterprise_id)
        if payload.name is not None:
            enterprise["name"] = payload.name
        if payload.settings is not None:
            enterprise["settings"] = payload.settings
        enterprise["updated_at"] = _iso(_utcnow())
        body = copy.deepcopy(enterprise)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.get("/api/v1/enterprises/{enterprise_id}/users")
    async def list_enterprise_users(
        enterprise_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        _require_session(request)
        _require_enterprise(enterprise_id)
        users = [
            user for user in mock_state.enterprise_users if user["enterprise_id"] == enterprise_id
        ]
        page, next_cursor = _paginate(users, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.patch("/api/v1/enterprises/{enterprise_id}/users/{user_id}")
    async def patch_enterprise_user(
        enterprise_id: str,
        user_id: str,
        payload: EnterpriseUserUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"enterprise.users.update:{enterprise_id}:{user_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_enterprise(enterprise_id)
        user = _require_enterprise_user(user_id)
        candidate_role = (
            payload.enterprise_role
            if payload.enterprise_role is not None
            else user["enterprise_role"]
        )
        candidate_status = payload.status if payload.status is not None else user["status"]
        active_owners = [
            item
            for item in mock_state.enterprise_users
            if item["status"] == "active" and item["enterprise_role"] == "owner"
        ]
        loses_last_owner = (
            user["status"] == "active"
            and user["enterprise_role"] == "owner"
            and (candidate_status != "active" or candidate_role != "owner")
            and len(active_owners) == 1
        )
        if loses_last_owner:
            raise MockError(
                409,
                "state_conflict",
                "An enterprise must retain at least one active owner",
            )
        if payload.enterprise_role is not None:
            user["enterprise_role"] = payload.enterprise_role
        if payload.status is not None:
            user["status"] = payload.status
        user["updated_at"] = _iso(_utcnow())
        _sync_user_snapshots(user)
        mock_state.audit_events.append(
            {
                "id": new_id(),
                "enterprise_id": enterprise_id,
                "team_id": None,
                "project_id": None,
                "actor_type": "user",
                "actor_id": session.user_id,
                "action": "enterprise.user_updated",
                "resource_type": "enterprise_user",
                "resource_id": user_id,
                "result": "success",
                "metadata": {
                    "enterprise_role": user["enterprise_role"],
                    "status": user["status"],
                },
                "occurred_at": _iso(_utcnow()),
            }
        )
        body = copy.deepcopy(user)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.post("/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens", status_code=201)
    async def create_runtime_registration_token(
        enterprise_id: str,
        payload: RuntimeRegistrationTokenCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"enterprise.runtime-registration-tokens.create:{enterprise_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_enterprise(enterprise_id)
        if payload.owner_type == "user":
            if payload.owner_id != session.user_id:
                raise MockError(
                    403, "forbidden", "A user may register only their own local runtime"
                )
        else:
            team = _require_team(payload.owner_id)
            caller = next(
                (user for user in mock_state.enterprise_users if user["id"] == session.user_id),
                None,
            )
            team_role = _team_role(team["id"], session.user_id)
            enterprise_admin = caller is not None and caller["enterprise_role"] in {
                "owner",
                "admin",
            }
            if team_role not in {"owner", "admin"} and not enterprise_admin:
                raise MockError(403, "forbidden", "Team or enterprise admin role required")
        now = _utcnow()
        token = f"kfrreg_mock_{secrets.token_urlsafe(24)}"
        token_id = new_id()
        mock_state.runtime_registration_tokens[token] = {
            "id": token_id,
            "owner_type": payload.owner_type,
            "owner_id": payload.owner_id,
            "expires_at": now + timedelta(minutes=10),
        }
        body = {
            "id": token_id,
            "token": token,
            "token_type": "Bearer",
            "owner_type": payload.owner_type,
            "owner_id": payload.owner_id,
            "created_at": _iso(now),
            "expires_at": _iso(now + timedelta(minutes=10)),
        }
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.get("/api/v1/enterprises/{enterprise_id}/teams")
    async def list_teams(
        enterprise_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        _require_session(request)
        _require_enterprise(enterprise_id)
        teams = [team for team in mock_state.teams if team["enterprise_id"] == enterprise_id]
        page, next_cursor = _paginate(teams, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.post("/api/v1/enterprises/{enterprise_id}/teams", status_code=201)
    async def create_team(
        enterprise_id: str,
        payload: TeamCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"enterprise.teams.create:{enterprise_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_enterprise(enterprise_id)
        if any(
            team["enterprise_id"] == enterprise_id and team["slug"] == payload.slug
            for team in mock_state.teams
        ):
            raise MockError(409, "conflict", "Team slug already exists")
        team = {
            "id": new_id(),
            "enterprise_id": enterprise_id,
            "name": payload.name,
            "slug": payload.slug,
            "status": "active",
            "created_at": _iso(_utcnow()),
        }
        mock_state.teams.append(team)
        mock_state.audit_events.append(
            {
                "id": new_id(),
                "enterprise_id": enterprise_id,
                "team_id": team["id"],
                "project_id": None,
                "actor_type": "user",
                "actor_id": session.user_id,
                "action": "team.created",
                "resource_type": "team",
                "resource_id": team["id"],
                "result": "success",
                "metadata": {"slug": payload.slug},
                "occurred_at": _iso(_utcnow()),
            }
        )
        body = copy.deepcopy(team)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.patch("/api/v1/teams/{team_id}")
    async def patch_team(
        team_id: str,
        payload: TeamUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"teams.update:{team_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        team = _require_team(team_id)
        if payload.name is not None:
            team["name"] = payload.name
        if payload.status is not None:
            team["status"] = payload.status
        mock_state.audit_events.append(
            {
                "id": new_id(),
                "enterprise_id": team["enterprise_id"],
                "team_id": team["id"],
                "project_id": None,
                "actor_type": "user",
                "actor_id": session.user_id,
                "action": "team.updated",
                "resource_type": "team",
                "resource_id": team["id"],
                "result": "success",
                "metadata": {"name": team["name"], "status": team["status"]},
                "occurred_at": _iso(_utcnow()),
            }
        )
        body = copy.deepcopy(team)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.get("/api/v1/teams/{team_id}/members")
    async def list_members(
        team_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        _require_session(request)
        team = _require_team(team_id)
        members = [member for member in mock_state.members if member["team_id"] == team["id"]]
        page, next_cursor = _paginate(members, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.post("/api/v1/teams/{team_id}/members", status_code=201)
    async def add_member(
        team_id: str,
        payload: TeamMemberCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"teams.members.create:{team_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        team = _require_team(team_id)
        if any(
            member["team_id"] == team_id and member["user_id"] == payload.user_id
            for member in mock_state.members
        ):
            raise MockError(409, "conflict", "User is already a team member")
        enterprise_user = next(
            (
                candidate
                for candidate in mock_state.enterprise_users
                if candidate["id"] == payload.user_id
                and candidate["enterprise_id"] == team["enterprise_id"]
                and candidate["status"] == "active"
            ),
            None,
        )
        if enterprise_user is None:
            raise MockError(404, "not_found", "Enterprise user not found")
        user = _user_profile(enterprise_user)
        member = {
            "id": new_id(),
            "enterprise_id": team["enterprise_id"],
            "team_id": team_id,
            "user_id": payload.user_id,
            "role": payload.role,
            "created_at": _iso(_utcnow()),
            "user": user,
        }
        mock_state.members.append(member)
        body = copy.deepcopy(member)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.patch("/api/v1/teams/{team_id}/members/{user_id}")
    async def update_member(
        team_id: str,
        user_id: str,
        payload: TeamMemberUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"teams.members.update:{team_id}:{user_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_team(team_id)
        member = next(
            (
                member
                for member in mock_state.members
                if member["team_id"] == team_id and member["user_id"] == user_id
            ),
            None,
        )
        if member is None:
            raise MockError(404, "not_found", "Team member not found")
        member["role"] = payload.role
        body = copy.deepcopy(member)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.delete("/api/v1/teams/{team_id}/members/{user_id}", status_code=204)
    async def remove_member(
        team_id: str,
        user_id: str,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(None)
        scope = f"teams.members.delete:{team_id}:{user_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_team(team_id)
        index = next(
            (
                index
                for index, member in enumerate(mock_state.members)
                if member["team_id"] == team_id and member["user_id"] == user_id
            ),
            None,
        )
        if index is None:
            raise MockError(404, "not_found", "Team member not found")
        mock_state.members.pop(index)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 204, None)
        return Response(status_code=204)

    @app.get("/api/v1/enterprises/{enterprise_id}/quota-policies")
    async def list_quota_policies(
        enterprise_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
        scope_type: str | None = None,
        scope_id: str | None = None,
        key: str | None = None,
    ) -> dict:
        _require_session(request)
        _require_enterprise(enterprise_id)
        items = [
            policy
            for policy in mock_state.quota_policies
            if policy["enterprise_id"] == enterprise_id
            and (scope_type is None or policy["scope_type"] == scope_type)
            and (scope_id is None or policy["scope_id"] == scope_id)
            and (key is None or policy["key"] == key)
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.put("/api/v1/enterprises/{enterprise_id}/quota-policies/{key}")
    async def set_quota_policy(
        enterprise_id: str,
        key: str,
        payload: QuotaPolicyUpsert,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"enterprise.quota-policies.put:{enterprise_id}:{key}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_enterprise(enterprise_id)
        _require_quota_scope(enterprise_id, payload)
        policy = next(
            (
                item
                for item in mock_state.quota_policies
                if item["enterprise_id"] == enterprise_id
                and item["scope_type"] == payload.scope_type
                and item["scope_id"] == payload.scope_id
                and item["key"] == key
            ),
            None,
        )
        if policy is None:
            policy = {
                "id": new_id(),
                "enterprise_id": enterprise_id,
                "scope_type": payload.scope_type,
                "scope_id": payload.scope_id,
                "key": key,
                "value": payload.value,
                "updated_by_user_id": session.user_id,
                "updated_at": _iso(_utcnow()),
            }
            mock_state.quota_policies.append(policy)
        else:
            policy["value"] = payload.value
            policy["updated_by_user_id"] = session.user_id
            policy["updated_at"] = _iso(_utcnow())
        body = copy.deepcopy(policy)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.get("/api/v1/enterprises/{enterprise_id}/audit-events")
    async def list_audit_events(
        enterprise_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        _require_session(request)
        _require_enterprise(enterprise_id)
        events = [
            event for event in mock_state.audit_events if event["enterprise_id"] == enterprise_id
        ]
        page, next_cursor = _paginate(events, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.get("/api/v1/me/inbox")
    async def get_inbox(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
        unread_only: bool = False,
    ) -> dict:
        _require_session(request)
        unread_count = sum(1 for item in mock_state.notifications if item["read_at"] is None)
        items = [
            item for item in mock_state.notifications if not unread_only or item["read_at"] is None
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {
            "items": copy.deepcopy(page),
            "next_cursor": next_cursor,
            "unread_count": unread_count,
        }

    @app.post("/api/v1/me/inbox/{notification_id}/read")
    async def mark_notification_read(
        notification_id: str,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        scope = f"me.inbox.read:{notification_id}"
        fingerprint = _fingerprint(None)
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        notification = next(
            (item for item in mock_state.notifications if item["id"] == notification_id),
            None,
        )
        if notification is None:
            raise MockError(404, "not_found", "Notification not found")
        if notification["read_at"] is None:
            notification["read_at"] = _iso(_utcnow())
        body = copy.deepcopy(notification)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.post("/api/v1/authz/query")
    async def query_permission(payload: PermissionQuery, request: Request) -> dict:
        session = _require_session(request)
        return _permission_decision(session, payload)

    # --- C-owned work and knowledge slice (C-16) ---------------------------

    def _require_project(project_id: str) -> dict:
        project = next((item for item in mock_state.projects if item["id"] == project_id), None)
        if project is None:
            raise MockError(404, "not_found", "Project not found")
        return project

    def _project_role(project_id: str, user_id: str) -> str | None:
        return next(
            (
                member["role"]
                for member in mock_state.project_members
                if member["project_id"] == project_id and member["user_id"] == user_id
            ),
            None,
        )

    def _require_project_member(project_id: str, session: MockSession) -> None:
        if _project_role(project_id, session.user_id) is None:
            raise MockError(404, "not_found", "Project not found")

    def _require_project_admin(project_id: str, session: MockSession) -> None:
        if _project_role(project_id, session.user_id) not in ("owner", "admin"):
            raise MockError(403, "forbidden", "Project admin rights required")

    def _require_task(project_id: str, task_id: str) -> dict:
        task = next(
            (
                item
                for item in mock_state.tasks
                if item["id"] == task_id and item["project_id"] == project_id
            ),
            None,
        )
        if task is None:
            raise MockError(404, "not_found", "Task not found")
        return task

    def _current_acceptance(task_id: str) -> dict | None:
        return next(
            (
                item
                for item in mock_state.task_acceptances
                if item["task_id"] == task_id and item["status"] in ("offered", "accepted")
            ),
            None,
        )

    def _current_authorization(task_id: str) -> dict | None:
        return next(
            (
                item
                for item in mock_state.task_authorizations
                if item["task_id"] == task_id and item["status"] in ("pending", "approved")
            ),
            None,
        )

    def _emit_task_event(
        task: dict,
        event_type: str,
        *,
        actor_type: str = "user",
        actor_id: str | None = None,
        data: dict,
    ) -> None:
        mock_state.domain_events.append(
            {
                "event_id": new_id(),
                "type": event_type,
                "version": 1,
                "occurred_at": _iso(_utcnow()),
                "enterprise_id": task["enterprise_id"],
                "project_id": task["project_id"],
                "actor": {"type": actor_type, "id": actor_id or new_id()},
                "subject": {"type": "task", "id": task["id"]},
                "correlation_id": None,
                "causation_id": None,
                "data": data,
            }
        )

    def _transition_task(
        task: dict,
        event_types: tuple[str, ...],
        *,
        actor_id: str,
        data: dict,
    ) -> None:
        for event_type in event_types:
            from_state = task["status"]
            to_state = EVENT_TARGET_STATE[event_type]
            task["state_version"] += 1
            task["status"] = to_state
            task["updated_at"] = _iso(_utcnow())
            event_data = {
                "task_id": task["id"],
                "project_id": task["project_id"],
                "from_state": from_state,
                "to_state": to_state,
                "state_version": task["state_version"],
            }
            event_data.update(data)
            _emit_task_event(task, event_type, actor_id=actor_id, data=event_data)

    def _check_expected_version(task: dict, expected_version: int) -> None:
        if task["state_version"] != expected_version:
            raise MockError(
                409,
                "state_conflict",
                "expected_version does not match current state_version",
                details={"expected_version": expected_version, "current": task["state_version"]},
            )

    def _apply_task_policy(
        policy_key: str,
        task: dict,
        session: MockSession,
        *,
        data: dict | None = None,
    ) -> dict:
        policy = TASK_COMMAND_POLICIES[policy_key]
        if task["status"] not in policy.allowed_from:
            raise MockError(
                409,
                "state_conflict",
                f"Command is not allowed from status {task['status']}",
            )
        if (
            MOCK_COMMAND_GUARDS.get(policy_key) == "human_assignee"
            and task["assignee_type"] != "user"
        ):
            raise MockError(
                403,
                "forbidden",
                "Only the human assignee may start work; Agent-path tasks never use start",
            )
        _transition_task(
            task,
            policy.events,
            actor_id=session.user_id,
            data=data or {},
        )
        return copy.deepcopy(task)

    @app.post("/api/v1/teams/{team_id}/projects", status_code=201)
    async def create_project(
        team_id: str,
        payload: ProjectCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"projects.create:{team_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        team = _require_team(team_id)
        now = _iso(_utcnow())
        project = {
            "id": new_id(),
            "enterprise_id": team["enterprise_id"],
            "team_id": team_id,
            "name": payload.name,
            "description": payload.description,
            "status": "active",
            "state_version": 1,
            "settings": payload.settings.model_dump(exclude_unset=True),
            "created_by_user_id": session.user_id,
            "created_at": now,
            "updated_at": now,
        }
        mock_state.projects.append(project)
        creator = next(
            (user for user in mock_state.enterprise_users if user["id"] == session.user_id),
            None,
        )
        profile = _user_profile(creator) if creator else {}
        membership = {
            "id": new_id(),
            "enterprise_id": team["enterprise_id"],
            "project_id": project["id"],
            "user_id": session.user_id,
            "role": "owner",
            "created_at": now,
            "user": profile,
        }
        mock_state.project_members.append(membership)
        body = {
            "project": copy.deepcopy(project),
            "manager_binding_id": new_id(),
            "membership": copy.deepcopy(membership),
        }
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.get("/api/v1/projects/{project_id}")
    async def get_project(project_id: str, request: Request) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        return copy.deepcopy(_require_project(project_id))

    @app.patch("/api/v1/projects/{project_id}")
    async def update_project(
        project_id: str,
        payload: ProjectUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        payload.require_change()
        fingerprint = _fingerprint(payload)
        scope = f"projects.update:{project_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        project = _require_project(project_id)
        _require_project_admin(project_id, session)
        if project["state_version"] != payload.expected_version:
            raise MockError(
                409, "state_conflict", "expected_version does not match current state_version"
            )
        archived = project["status"] == "archived"
        if archived and "settings" in payload.model_fields_set:
            raise MockError(
                409, "state_conflict", "An archived project only allows name/description"
            )
        if archived and payload.status == "active":
            raise MockError(409, "state_conflict", "Archived projects cannot be reactivated")
        changed = False
        if payload.name is not None and payload.name != project["name"]:
            project["name"] = payload.name
            changed = True
        if (
            "description" in payload.model_fields_set
            and payload.description != project["description"]
        ):
            project["description"] = payload.description
            changed = True
        if payload.status is not None and payload.status != project["status"]:
            project["status"] = payload.status
            changed = True
        if "settings" in payload.model_fields_set:
            merged_settings = {
                **project["settings"],
                **payload.settings.model_dump(exclude_unset=True),
            }
            if merged_settings != project["settings"]:
                project["settings"] = merged_settings
                changed = True
        if changed:
            project["state_version"] += 1
            project["updated_at"] = _iso(_utcnow())
        body = copy.deepcopy(project)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.get("/api/v1/projects/{project_id}/members")
    async def list_project_members(
        project_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        items = [
            member for member in mock_state.project_members if member["project_id"] == project_id
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.post("/api/v1/projects/{project_id}/members", status_code=201)
    async def add_project_member(
        project_id: str,
        payload: ProjectMemberCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"projects.members.create:{project_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        project = _require_project(project_id)
        _require_project_admin(project_id, session)
        if project["status"] == "archived":
            raise MockError(409, "state_conflict", "Project is archived")
        if _project_role(project_id, payload.user_id) is not None:
            raise MockError(409, "conflict", "User is already a project member")
        enterprise_user = next(
            (
                candidate
                for candidate in mock_state.enterprise_users
                if candidate["id"] == payload.user_id
                and candidate["enterprise_id"] == project["enterprise_id"]
                and candidate["status"] == "active"
            ),
            None,
        )
        if enterprise_user is None:
            raise MockError(404, "not_found", "Enterprise user not found")
        member = {
            "id": new_id(),
            "enterprise_id": project["enterprise_id"],
            "project_id": project_id,
            "user_id": payload.user_id,
            "role": payload.role,
            "created_at": _iso(_utcnow()),
            "user": _user_profile(enterprise_user),
        }
        mock_state.project_members.append(member)
        body = copy.deepcopy(member)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.patch("/api/v1/projects/{project_id}/members/{user_id}")
    async def update_project_member(
        project_id: str,
        user_id: str,
        payload: ProjectMemberUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"projects.members.update:{project_id}:{user_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        project = _require_project(project_id)
        _require_project_admin(project_id, session)
        if project["status"] == "archived":
            raise MockError(409, "state_conflict", "Project is archived")
        member = next(
            (
                member
                for member in mock_state.project_members
                if member["project_id"] == project_id and member["user_id"] == user_id
            ),
            None,
        )
        if member is None:
            raise MockError(404, "not_found", "Project member not found")
        if member["role"] in ("owner", "admin") and payload.role not in ("owner", "admin"):
            admins_left = sum(
                1
                for candidate in mock_state.project_members
                if candidate["project_id"] == project_id
                and candidate["user_id"] != user_id
                and candidate["role"] in ("owner", "admin")
            )
            if admins_left == 0:
                raise MockError(
                    409,
                    "state_conflict",
                    "A project must retain at least one active owner/admin",
                )
        member["role"] = payload.role
        body = copy.deepcopy(member)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.delete("/api/v1/projects/{project_id}/members/{user_id}", status_code=204)
    async def remove_project_member(
        project_id: str,
        user_id: str,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(None)
        scope = f"projects.members.delete:{project_id}:{user_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        project = _require_project(project_id)
        _require_project_admin(project_id, session)
        if project["status"] == "archived":
            raise MockError(409, "state_conflict", "Project is archived")
        index = next(
            (
                index
                for index, member in enumerate(mock_state.project_members)
                if member["project_id"] == project_id and member["user_id"] == user_id
            ),
            None,
        )
        if index is None:
            raise MockError(404, "not_found", "Project member not found")
        removed = mock_state.project_members[index]
        if removed["role"] in ("owner", "admin"):
            admins_left = sum(
                1
                for candidate in mock_state.project_members
                if candidate["project_id"] == project_id
                and candidate["user_id"] != user_id
                and candidate["role"] in ("owner", "admin")
            )
            if admins_left == 0:
                raise MockError(
                    409,
                    "state_conflict",
                    "A project must retain at least one active owner/admin",
                )
        mock_state.project_members.pop(index)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 204, None)
        return Response(status_code=204)

    @app.get("/api/v1/projects/{project_id}/audit-events")
    async def list_project_audit_events(
        project_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_admin(project_id, session)
        items = [
            event for event in mock_state.audit_events if event.get("project_id") == project_id
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.post("/api/v1/projects/{project_id}/tasks", status_code=201)
    async def create_task(
        project_id: str,
        payload: TaskCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.create:{project_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        project = _require_project(project_id)
        _require_project_member(project_id, session)
        human_owner_id = payload.human_owner_id or session.user_id
        if _project_role(project_id, human_owner_id) is None:
            raise MockError(404, "not_found", "Human owner must be a project member")
        now = _iso(_utcnow())
        task = {
            "id": new_id(),
            "enterprise_id": project["enterprise_id"],
            "project_id": project_id,
            "parent_task_id": payload.parent_task_id,
            "human_owner_id": human_owner_id,
            "created_by": {"type": "user", "id": session.user_id},
            "assignee_type": None,
            "assignee_id": None,
            "title": payload.title,
            "description": payload.description,
            "status": "open",
            "state_version": 1,
            "offer_expires_at": None,
            "created_at": now,
            "updated_at": now,
        }
        mock_state.tasks.append(task)
        body = copy.deepcopy(task)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.get("/api/v1/projects/{project_id}/tasks")
    async def list_tasks(
        project_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
        status: str | None = None,
        assignee_id: str | None = None,
        q: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        items = [
            task
            for task in mock_state.tasks
            if task["project_id"] == project_id
            and (status is None or task["status"] == status)
            and (assignee_id is None or task["assignee_id"] == assignee_id)
            and (q is None or q.lower() in task["title"].lower())
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.get("/api/v1/projects/{project_id}/tasks/{task_id}")
    async def get_task(project_id: str, task_id: str, request: Request) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        task = _require_task(project_id, task_id)
        detail = copy.deepcopy(task)
        acceptance = _current_acceptance(task_id)
        authorization = _current_authorization(task_id)
        detail["current_acceptance"] = copy.deepcopy(acceptance)
        detail["current_authorization"] = copy.deepcopy(authorization)
        detail["active_run_id"] = None
        return detail

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/offers")
    async def offer_task(
        project_id: str,
        task_id: str,
        payload: TaskOfferCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        task = _require_task(project_id, task_id)
        _check_expected_version(task, payload.expected_version)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.offer:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        project = _require_project(project_id)
        assignee_not_member = (
            payload.assignee_type == "user"
            and _project_role(project_id, payload.assignee_id) is None
        )
        if assignee_not_member:
            raise MockError(404, "not_found", "Assignee is not a project member")
        offer_ttl = int(project["settings"].get("offer_ttl_seconds", 3600))
        expires_at = _iso(_utcnow() + timedelta(seconds=offer_ttl))
        acceptance = {
            "id": new_id(),
            "enterprise_id": task["enterprise_id"],
            "project_id": project_id,
            "task_id": task_id,
            "actor_type": payload.assignee_type,
            "actor_id": payload.assignee_id,
            "mode": "manual",
            "status": "offered",
            "offered_at": _iso(_utcnow()),
            "expires_at": expires_at,
            "accepted_at": None,
            "declined_at": None,
            "reason": None,
            "created_at": _iso(_utcnow()),
            "updated_at": _iso(_utcnow()),
        }
        mock_state.task_acceptances.append(acceptance)
        task["assignee_type"] = payload.assignee_type
        task["assignee_id"] = payload.assignee_id
        task["offer_expires_at"] = expires_at
        body = _apply_task_policy(
            "offer",
            task,
            session,
            data={
                "acceptance_id": acceptance["id"],
                "assignee_type": payload.assignee_type,
                "assignee_id": payload.assignee_id,
            },
        )
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    def _task_command_response(
        session: MockSession,
        scope: str,
        idempotency_key: IdempotencyKey,
        fingerprint: str,
        body: dict,
    ) -> Response:
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/accept")
    async def accept_task(
        project_id: str,
        task_id: str,
        payload: TaskCommand,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        task = _require_task(project_id, task_id)
        _check_expected_version(task, payload.expected_version)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.accept:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        acceptance = _current_acceptance(task_id)
        if acceptance is None or acceptance["status"] != "offered":
            raise MockError(409, "state_conflict", "No current offer to accept")
        acceptance["status"] = "accepted"
        acceptance["accepted_at"] = _iso(_utcnow())
        acceptance["updated_at"] = _iso(_utcnow())
        data: dict = {"acceptance_id": acceptance["id"]}
        authorization = None
        if acceptance["actor_type"] == "agent":
            settings = ProjectSettings.model_validate(_require_project(project_id)["settings"])
            created_at = _utcnow()
            expires_at = created_at + timedelta(seconds=settings.execution_authorization_ttl_seconds)
            authorization = {
                "id": new_id(),
                "enterprise_id": task["enterprise_id"],
                "project_id": project_id,
                "task_id": task_id,
                "acceptance_id": acceptance["id"],
                "worker_agent_id": acceptance["actor_id"],
                "agent_version_id": None,
                "status": "pending",
                "state_version": 1,
                "scope": {},
                "budget": {},
                "expires_at": _iso(expires_at),
                "decided_by_user_id": None,
                "decided_at": None,
                "consumed_at": None,
                "revoked_at": None,
                "created_at": _iso(created_at),
            }
            mock_state.task_authorizations.append(authorization)
            data["authorization_id"] = authorization["id"]
        policy_key = "accept_agent" if acceptance["actor_type"] == "agent" else "accept_user"
        body = _apply_task_policy(policy_key, task, session, data=data)
        return _task_command_response(session, scope, idempotency_key, fingerprint, body)

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/decline")
    async def decline_task(
        project_id: str,
        task_id: str,
        payload: TaskDeclineCommand,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        task = _require_task(project_id, task_id)
        _check_expected_version(task, payload.expected_version)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.decline:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        acceptance = _current_acceptance(task_id)
        if acceptance is None or acceptance["status"] != "offered":
            raise MockError(409, "state_conflict", "No current offer to decline")
        acceptance["status"] = "declined"
        acceptance["declined_at"] = _iso(_utcnow())
        acceptance["reason"] = payload.reason
        acceptance["updated_at"] = _iso(_utcnow())
        task["assignee_type"] = None
        task["assignee_id"] = None
        task["offer_expires_at"] = None
        body = _apply_task_policy(
            "decline",
            task,
            session,
            data={"acceptance_id": acceptance["id"], "reason": payload.reason},
        )
        return _task_command_response(session, scope, idempotency_key, fingerprint, body)

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/start")
    async def start_task(
        project_id: str,
        task_id: str,
        payload: TaskCommand,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        task = _require_task(project_id, task_id)
        _check_expected_version(task, payload.expected_version)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.start:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        if task["assignee_type"] == "user" and task["assignee_id"] != session.user_id:
            raise MockError(403, "forbidden", "Only the current human assignee may start work")
        body = _apply_task_policy("start", task, session)
        return _task_command_response(session, scope, idempotency_key, fingerprint, body)

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/submit")
    async def submit_task(
        project_id: str,
        task_id: str,
        payload: TaskSubmitCommand,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        task = _require_task(project_id, task_id)
        _check_expected_version(task, payload.expected_version)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.submit:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        event_data = {"summary": payload.summary} if payload.summary is not None else {}
        body = _apply_task_policy("submit", task, session, data=event_data)
        return _task_command_response(session, scope, idempotency_key, fingerprint, body)

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/review")
    async def review_task(
        project_id: str,
        task_id: str,
        payload: TaskReviewCommand,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        task = _require_task(project_id, task_id)
        _check_expected_version(task, payload.expected_version)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.review:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        if task["human_owner_id"] != session.user_id:
            _require_project_admin(project_id, session)
        policy_key = "review_approve" if payload.decision == "approve" else "review_return"
        data = {"decision": payload.decision, "reason": payload.reason}
        if payload.decision == "return":
            acceptance = _current_acceptance(task_id)
            if acceptance is not None:
                acceptance["status"] = "superseded"
                acceptance["updated_at"] = _iso(_utcnow())
                data["acceptance_id"] = acceptance["id"]
            task["assignee_type"] = None
            task["assignee_id"] = None
        body = _apply_task_policy(policy_key, task, session, data=data)
        return _task_command_response(session, scope, idempotency_key, fingerprint, body)

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/cancel")
    async def cancel_task(
        project_id: str,
        task_id: str,
        payload: TaskCancelCommand,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        task = _require_task(project_id, task_id)
        _check_expected_version(task, payload.expected_version)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.cancel:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        if task["human_owner_id"] != session.user_id:
            _require_project_admin(project_id, session)
        data: dict = {"reason": payload.reason}
        acceptance = _current_acceptance(task_id)
        if acceptance is not None:
            acceptance["status"] = "superseded"
            acceptance["updated_at"] = _iso(_utcnow())
            data["acceptance_id"] = acceptance["id"]
        authorization = _current_authorization(task_id)
        if authorization is not None:
            authorization["status"] = "revoked"
            authorization["revoked_at"] = _iso(_utcnow())
            data["authorization_id"] = authorization["id"]
        task["assignee_type"] = None
        task["assignee_id"] = None
        task["offer_expires_at"] = None
        body = _apply_task_policy("cancel", task, session, data=data)
        return _task_command_response(session, scope, idempotency_key, fingerprint, body)

    @app.get("/api/v1/projects/{project_id}/tasks/{task_id}/acceptances")
    async def list_task_acceptances(
        project_id: str,
        task_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        _require_task(project_id, task_id)
        items = [
            acceptance
            for acceptance in mock_state.task_acceptances
            if acceptance["task_id"] == task_id
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.get("/api/v1/projects/{project_id}/tasks/{task_id}/execution-authorizations")
    async def list_task_authorizations(
        project_id: str,
        task_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        _require_task(project_id, task_id)
        items = [
            authorization
            for authorization in mock_state.task_authorizations
            if authorization["task_id"] == task_id
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.post("/api/v1/projects/{project_id}/execution-authorizations/{authorization_id}/decision")
    async def decide_authorization(
        project_id: str,
        authorization_id: str,
        payload: AuthorizationDecision,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        authorization = next(
            (
                item
                for item in mock_state.task_authorizations
                if item["id"] == authorization_id and item["project_id"] == project_id
            ),
            None,
        )
        if authorization is None:
            raise MockError(404, "not_found", "Authorization not found")
        task = _require_task(project_id, authorization["task_id"])
        if task["human_owner_id"] != session.user_id:
            _require_project_admin(project_id, session)
        fingerprint = _fingerprint(payload)
        scope = f"authorizations.decision:{project_id}:{authorization_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _check_expected_version(task, payload.expected_version)
        if authorization["status"] != "pending":
            raise MockError(
                409,
                "state_conflict",
                f"Authorization is already {authorization['status']}",
            )
        decided_at = _utcnow()
        deadline = authorization.get("expires_at")
        if not deadline or decided_at >= datetime.fromisoformat(deadline):
            raise MockError(409, "state_conflict", "Execution authorization has expired")
        authorization["state_version"] += 1
        authorization["decided_by_user_id"] = session.user_id
        authorization["decided_at"] = _iso(decided_at)
        if payload.decision == "approve":
            authorization["status"] = "approved"
            if payload.scope is not None:
                authorization["scope"] = payload.scope
            if payload.budget is not None:
                authorization["budget"] = payload.budget
            policy_key = "authorization_approve"
        else:
            authorization["status"] = "rejected"
            acceptance = _current_acceptance(task["id"])
            if acceptance is not None:
                acceptance["status"] = "superseded"
                acceptance["updated_at"] = _iso(_utcnow())
            task["assignee_type"] = None
            task["assignee_id"] = None
            policy_key = "authorization_reject"
        body = _apply_task_policy(
            policy_key,
            task,
            session,
            data={
                "authorization_id": authorization["id"],
                "acceptance_id": authorization["acceptance_id"],
                "decision": payload.decision,
            },
        )
        return _task_command_response(session, scope, idempotency_key, fingerprint, body)

    @app.get("/api/v1/projects/{project_id}/tasks/{task_id}/comments")
    async def list_task_comments(
        project_id: str,
        task_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        _require_task(project_id, task_id)
        items = [comment for comment in mock_state.task_comments if comment["task_id"] == task_id]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/comments", status_code=201)
    async def create_task_comment(
        project_id: str,
        task_id: str,
        payload: TaskCommentCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"tasks.comments.create:{project_id}:{task_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        task = _require_task(project_id, task_id)
        _require_project_member(project_id, session)
        now = _iso(_utcnow())
        comment = {
            "id": new_id(),
            "enterprise_id": task["enterprise_id"],
            "project_id": project_id,
            "task_id": task_id,
            "author_type": "user",
            "author_id": session.user_id,
            "body": payload.body,
            "parent_id": payload.parent_id,
            "created_at": now,
            "updated_at": now,
        }
        mock_state.task_comments.append(comment)
        body = copy.deepcopy(comment)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.post("/api/v1/projects/{project_id}/knowledge-mounts", status_code=201)
    async def create_knowledge_mount(
        project_id: str,
        payload: KnowledgeMountCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"knowledge.mounts.create:{project_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_project(project_id)
        _require_project_admin(project_id, session)
        collection = next(
            (
                item
                for item in mock_state.knowledge_collections
                if item["id"] == payload.collection_id
            ),
            None,
        )
        if collection is None:
            raise MockError(404, "not_found", "Knowledge collection not found")
        if any(
            mount["project_id"] == project_id
            and mount["collection_id"] == payload.collection_id
            and mount["status"] == "active"
            for mount in mock_state.knowledge_mounts
        ):
            raise MockError(409, "conflict", "Collection is already mounted")
        if payload.version_mode == "pinned" and not payload.snapshot_id:
            raise MockError(400, "validation_failed", "Pinned mounts require a snapshot_id")
        mount = {
            "id": new_id(),
            "enterprise_id": collection["enterprise_id"],
            "project_id": project_id,
            "collection_id": payload.collection_id,
            "version_mode": payload.version_mode,
            "snapshot_id": payload.snapshot_id,
            "status": "active",
            "created_by_user_id": session.user_id,
            "created_at": _iso(_utcnow()),
            "revoked_at": None,
        }
        mock_state.knowledge_mounts.append(mount)
        body = copy.deepcopy(mount)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.patch("/api/v1/projects/{project_id}/knowledge-mounts/{mount_id}")
    async def update_knowledge_mount(
        project_id: str,
        mount_id: str,
        payload: KnowledgeMountUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        payload.require_change()
        fingerprint = _fingerprint(payload)
        scope = f"knowledge.mounts.update:{project_id}:{mount_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_project(project_id)
        _require_project_admin(project_id, session)
        mount = next(
            (
                item
                for item in mock_state.knowledge_mounts
                if item["id"] == mount_id and item["project_id"] == project_id
            ),
            None,
        )
        if mount is None:
            raise MockError(404, "not_found", "Knowledge mount not found")
        if payload.version_mode is not None:
            mount["version_mode"] = payload.version_mode
        if payload.snapshot_id is not None:
            mount["snapshot_id"] = payload.snapshot_id
        if mount["version_mode"] == "pinned" and not mount["snapshot_id"]:
            raise MockError(
                400,
                "validation_failed",
                "Pinned mounts require a snapshot_id",
            )
        body = copy.deepcopy(mount)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.delete("/api/v1/projects/{project_id}/knowledge-mounts/{mount_id}", status_code=204)
    async def revoke_knowledge_mount(
        project_id: str,
        mount_id: str,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(None)
        scope = f"knowledge.mounts.delete:{project_id}:{mount_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_project(project_id)
        _require_project_admin(project_id, session)
        mount = next(
            (
                item
                for item in mock_state.knowledge_mounts
                if item["id"] == mount_id and item["project_id"] == project_id
            ),
            None,
        )
        if mount is None:
            raise MockError(404, "not_found", "Knowledge mount not found")
        mock_state.knowledge_mounts.remove(mount)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 204, None)
        return Response(status_code=204)

    @app.get("/api/v1/knowledge/spaces")
    async def list_knowledge_spaces(request: Request) -> dict:
        _require_session(request)
        items = copy.deepcopy(mock_state.knowledge_spaces)
        return {"items": items, "next_cursor": None}

    @app.post("/api/v1/knowledge/spaces/{space_id}/collections", status_code=201)
    async def create_knowledge_collection(
        space_id: str,
        payload: KnowledgeCollectionCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = f"knowledge.collections.create:{space_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        space = next((item for item in mock_state.knowledge_spaces if item["id"] == space_id), None)
        if space is None:
            raise MockError(404, "not_found", "Knowledge space not found")
        now = _iso(_utcnow())
        collection = {
            "id": new_id(),
            "enterprise_id": space["enterprise_id"],
            "space_id": space_id,
            "name": payload.name,
            "description": payload.description,
            "restricted": payload.restricted,
            "created_at": now,
            "updated_at": now,
        }
        mock_state.knowledge_collections.append(collection)
        body = copy.deepcopy(collection)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.post("/api/v1/projects/{project_id}/knowledge/search")
    async def search_project_knowledge(
        project_id: str,
        payload: KnowledgeSearchRequest,
        request: Request,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        mounted = {
            mount["collection_id"]
            for mount in mock_state.knowledge_mounts
            if mount["project_id"] == project_id and mount["status"] == "active"
        }
        if payload.collection_ids is not None:
            requested = set(payload.collection_ids)
            if not requested <= mounted:
                raise MockError(403, "forbidden", "Collection is not mounted on the project")
        tokens = payload.query.lower().split()
        matched = [
            item
            for item in mock_state.knowledge_search_results
            if item["collection_id"] in mounted
            and any(token in item["snippet"].lower() for token in tokens)
        ]
        total = len(matched)
        items = copy.deepcopy(matched[: payload.top_k])
        return {"items": items, "total": total}

    # ------------------------------------------------------------------
    # B-19 agent slice: agents, versions, runtimes, the project Agent
    # directory with bindings and manager replacement, runs, run events,
    # cancel, and tool-approval decisions.
    # ------------------------------------------------------------------

    def _require_agent(agent_id: str) -> dict:
        agent = next((item for item in mock_state.agents if item["id"] == agent_id), None)
        if agent is None:
            raise MockError(404, "not_found", "Agent not found")
        return agent

    def _require_agent_owner(agent: dict, session: MockSession) -> None:
        if agent["owner_user_id"] != session.user_id:
            raise MockError(403, "forbidden", "Agent ownership required")

    def _require_agent_version(agent_id: str, agent_version_id: str) -> dict:
        version = next(
            (
                item
                for item in mock_state.agent_versions
                if item["id"] == agent_version_id and item["agent_id"] == agent_id
            ),
            None,
        )
        if version is None:
            raise MockError(
                409,
                "version_mismatch",
                "AgentVersion does not belong to the Agent",
            )
        return version

    def _append_agent_version(
        agent: dict, payload: AgentVersionCreate, session: MockSession
    ) -> dict:
        version_no = (
            max(
                (
                    item["version_no"]
                    for item in mock_state.agent_versions
                    if item["agent_id"] == agent["id"]
                ),
                default=0,
            )
            + 1
        )
        now = _iso(_utcnow())
        version = {
            "id": new_id(),
            "enterprise_id": agent["enterprise_id"],
            "agent_id": agent["id"],
            "version_no": version_no,
            "runtime_id": payload.runtime_id,
            "instructions": payload.instructions,
            "skills": payload.skills,
            "model_ref": payload.model_ref,
            "config": payload.config,
            "dsh_version": payload.dsh_version,
            "created_by_user_id": session.user_id,
            "created_at": now,
        }
        mock_state.agent_versions.append(version)
        agent["latest_version_id"] = version["id"]
        agent["updated_at"] = now
        return version

    def _agent_detail(agent: dict) -> dict:
        versions = [
            copy.deepcopy(item)
            for item in mock_state.agent_versions
            if item["agent_id"] == agent["id"]
        ]
        versions.sort(key=lambda item: item["version_no"])
        detail = copy.deepcopy(agent)
        detail["versions"] = versions
        return detail

    def _require_binding(project_id: str, binding_id: str) -> dict:
        binding = next(
            (
                item
                for item in mock_state.agent_bindings
                if item["id"] == binding_id and item["project_id"] == project_id
            ),
            None,
        )
        if binding is None:
            raise MockError(404, "not_found", "Agent binding not found")
        return binding

    def _require_run(project_id: str, run_id: str) -> dict:
        run = next(
            (
                item
                for item in mock_state.runs
                if item["id"] == run_id and item["project_id"] == project_id
            ),
            None,
        )
        if run is None:
            raise MockError(404, "not_found", "Run not found")
        return run

    def _require_tool_approval(project_id: str, approval_id: str) -> dict:
        approval = next(
            (
                item
                for item in mock_state.tool_approvals
                if item["id"] == approval_id and item["project_id"] == project_id
            ),
            None,
        )
        if approval is None:
            raise MockError(404, "not_found", "Tool approval not found")
        return approval

    def _emit_run_event(run: dict, event_type: str, data: dict) -> None:
        """Append a run stream record and the matching domain event."""
        seq = (
            max(
                (item["seq"] for item in mock_state.run_events if item["run_id"] == run["id"]),
                default=0,
            )
            + 1
        )
        now = _iso(_utcnow())
        mock_state.run_events.append(
            {
                "run_id": run["id"],
                "seq": seq,
                "type": "status",
                "occurred_at": now,
                "data": {"status": RUN_EVENT_TARGET_STATE[event_type]},
            }
        )
        event_data = {
            "run_id": run["id"],
            "project_id": run["project_id"],
            "kind": run["kind"],
            "from_status": run["status"],
            "to_status": RUN_EVENT_TARGET_STATE[event_type],
            "task_id": run["task_id"],
            "authorization_id": run["authorization_id"],
            "project_agent_binding_id": run["project_agent_binding_id"],
            "runtime_id": run["runtime_id"],
            "tool_approval_id": None,
            "failure_code": None,
            "ended_at": None,
        }
        event_data.update(data)
        mock_state.domain_events.append(
            {
                "event_id": new_id(),
                "type": event_type,
                "version": 1,
                "occurred_at": now,
                "enterprise_id": run["enterprise_id"],
                "project_id": run["project_id"],
                "actor": {"type": "user", "id": new_id()},
                "subject": {"type": "run", "id": run["id"]},
                "correlation_id": None,
                "causation_id": None,
                "data": event_data,
            }
        )

    def _transition_run(
        run: dict,
        event_type: str,
        *,
        data: dict | None = None,
    ) -> None:
        allowed_from = RUN_EVENT_ALLOWED_FROM[event_type]
        if run["status"] not in allowed_from:
            raise MockError(
                409,
                "state_conflict",
                f"run.{run['status']} cannot transition to {RUN_EVENT_TARGET_STATE[event_type]}",
            )
        if RUN_EVENT_TARGET_STATE[event_type] in RUN_TERMINAL_STATUSES:
            run["ended_at"] = _iso(_utcnow())
        if event_type == "run.started":
            run["started_at"] = _iso(_utcnow())
        _emit_run_event(run, event_type, data or {})
        run["status"] = RUN_EVENT_TARGET_STATE[event_type]
        run["state_version"] = run.get("state_version", 1) + 1

    def _require_run_controller(run: dict, session: MockSession) -> None:
        if run["kind"] == "worker" and run["task_id"]:
            task = next(
                (item for item in mock_state.tasks if item["id"] == run["task_id"]),
                None,
            )
            if task is not None and task["human_owner_id"] == session.user_id:
                return
        _require_project_admin(run["project_id"], session)

    def _require_expected_version(resource: dict, expected_version: int, label: str) -> None:
        if expected_version != resource.get("state_version"):
            raise MockError(
                409,
                "state_conflict",
                f"{label} expected_version {expected_version} does not match "
                f"state_version {resource.get('state_version')}",
            )

    @app.post("/api/v1/agents", status_code=201)
    async def create_agent(
        payload: AgentCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        fingerprint = _fingerprint(payload)
        scope = "agents.create"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        now = _iso(_utcnow())
        agent = {
            "id": new_id(),
            "enterprise_id": mock_state.enterprise["id"],
            "owner_user_id": session.user_id,
            "name": payload.name,
            "description": payload.description,
            "status": "active",
            "state_version": 1,
            "latest_version_id": None,
            "created_at": now,
            "updated_at": now,
        }
        mock_state.agents.append(agent)
        _append_agent_version(agent, payload.first_version, session)
        body = _agent_detail(agent)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.get("/api/v1/agents")
    async def list_agents(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        items = [item for item in mock_state.agents if item["owner_user_id"] == session.user_id]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.get("/api/v1/agents/{agent_id}")
    async def get_agent(agent_id: str, request: Request) -> dict:
        session = _require_session(request)
        agent = _require_agent(agent_id)
        _require_agent_owner(agent, session)
        return _agent_detail(agent)

    @app.patch("/api/v1/agents/{agent_id}")
    async def update_agent(
        agent_id: str,
        payload: AgentUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> dict:
        session = _require_session(request)
        agent = _require_agent(agent_id)
        _require_agent_owner(agent, session)
        fingerprint = _fingerprint(payload)
        scope = f"agents.update:{agent_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        if agent["status"] == "archived":
            raise MockError(409, "state_conflict", "Archived agents are terminal")
        _require_expected_version(agent, payload.expected_version, "Agent")
        if payload.name is not None:
            agent["name"] = payload.name
        if payload.description is not None:
            agent["description"] = payload.description
        if payload.status is not None:
            agent["status"] = payload.status
        agent["state_version"] += 1
        agent["updated_at"] = _iso(_utcnow())
        body = copy.deepcopy(agent)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return body

    @app.post("/api/v1/agents/{agent_id}/versions", status_code=201)
    async def append_agent_version(
        agent_id: str,
        payload: AgentVersionCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        agent = _require_agent(agent_id)
        _require_agent_owner(agent, session)
        if agent["status"] == "archived":
            raise MockError(409, "state_conflict", "Archived agents accept no versions")
        fingerprint = _fingerprint(payload)
        scope = f"agent-versions.create:{agent_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        version = _append_agent_version(agent, payload, session)
        agent["state_version"] += 1
        body = copy.deepcopy(version)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.get("/api/v1/enterprises/{enterprise_id}/runtimes")
    async def list_runtimes(
        enterprise_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_enterprise(enterprise_id)
        items = [
            item
            for item in mock_state.runtimes
            if item["enterprise_id"] == enterprise_id
            and (item["owner_type"] != "user" or item["owner_id"] == session.user_id)
        ]
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.get("/api/v1/projects/{project_id}/agents")
    async def list_project_agents(
        project_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        entries: list[dict] = []
        for binding in mock_state.agent_bindings:
            if binding["project_id"] != project_id or binding["status"] == "removed":
                continue
            entries.append(
                {
                    "entry_type": binding["role"],
                    "binding": copy.deepcopy(binding),
                    "member": None,
                }
            )
        for member in mock_state.project_members:
            if member["project_id"] != project_id:
                continue
            entries.append(
                {"entry_type": "human", "binding": None, "member": copy.deepcopy(member)}
            )
        page, next_cursor = _paginate(entries, cursor, limit)
        return {"items": page, "next_cursor": next_cursor}

    @app.post("/api/v1/projects/{project_id}/agents", status_code=201)
    async def join_project_as_worker(
        project_id: str,
        payload: WorkerBindingCreate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        _require_project_member(project_id, session)
        agent = _require_agent(payload.agent_id)
        _require_agent_owner(agent, session)
        fingerprint = _fingerprint(payload)
        scope = f"project-agents.join:{project_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_agent_version(agent["id"], payload.agent_version_id)
        if agent["status"] == "archived":
            raise MockError(409, "state_conflict", "Archived agents cannot join projects")
        already = next(
            (
                item
                for item in mock_state.agent_bindings
                if item["project_id"] == project_id
                and item["agent_id"] == payload.agent_id
                and item["status"] != "removed"
            ),
            None,
        )
        if already is not None:
            raise MockError(
                409,
                "agent_already_bound",
                "Agent already holds an unremoved binding in this project",
            )
        now = _iso(_utcnow())
        binding = {
            "id": new_id(),
            "enterprise_id": mock_state.enterprise["id"],
            "project_id": project_id,
            "agent_id": agent["id"],
            "agent_version_id": payload.agent_version_id,
            "owner_user_id": session.user_id,
            "role": "worker",
            "status": "active",
            "state_version": 1,
            "auto_accept": payload.auto_accept,
            "max_concurrent_runs": payload.max_concurrent_runs,
            "subscriptions": payload.subscriptions,
            "removed_at": None,
            "created_at": now,
            "updated_at": now,
        }
        mock_state.agent_bindings.append(binding)
        body = copy.deepcopy(binding)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 201, body)
        return JSONResponse(status_code=201, content=body)

    @app.patch("/api/v1/projects/{project_id}/agents/{binding_id}")
    async def update_project_agent_binding(
        project_id: str,
        binding_id: str,
        payload: BindingUpdate,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> dict:
        session = _require_session(request)
        binding = _require_binding(project_id, binding_id)
        if binding["status"] == "removed":
            raise MockError(409, "state_conflict", "Removed bindings are terminal")
        is_admin = _project_role(project_id, session.user_id) in ("owner", "admin")
        if not is_admin and binding["owner_user_id"] != session.user_id:
            raise MockError(403, "forbidden", "Binding owner or project admin required")
        if payload.status == "paused" and binding["role"] == "manager":
            raise MockError(
                409,
                "state_conflict",
                "Manager bindings cannot be paused; replace the manager instead",
            )
        fingerprint = _fingerprint(payload)
        scope = f"project-agents.update:{project_id}:{binding_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_expected_version(binding, payload.expected_version, "Binding")
        if payload.auto_accept is not None:
            binding["auto_accept"] = payload.auto_accept
        if payload.max_concurrent_runs is not None:
            binding["max_concurrent_runs"] = payload.max_concurrent_runs
        if payload.subscriptions is not None:
            binding["subscriptions"] = payload.subscriptions
        if payload.status is not None:
            binding["status"] = payload.status
        binding["state_version"] += 1
        binding["updated_at"] = _iso(_utcnow())
        body = copy.deepcopy(binding)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return body

    @app.delete(
        "/api/v1/projects/{project_id}/agents/{binding_id}",
        status_code=204,
    )
    async def remove_project_agent_binding(
        project_id: str,
        binding_id: str,
        request: Request,
        idempotency_key: IdempotencyKey,
        expected_version: int = Query(ge=1),
    ) -> Response:
        session = _require_session(request)
        binding = _require_binding(project_id, binding_id)
        if binding["role"] == "manager":
            raise MockError(
                409,
                "state_conflict",
                "Manager bindings are removed through manager replacement",
            )
        is_admin = _project_role(project_id, session.user_id) in ("owner", "admin")
        if not is_admin and binding["owner_user_id"] != session.user_id:
            raise MockError(403, "forbidden", "Binding owner or project admin required")
        fingerprint = json.dumps({"expected_version": expected_version}, sort_keys=True)
        scope = f"project-agents.remove:{project_id}:{binding_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        if binding["status"] == "removed":
            raise MockError(409, "state_conflict", "Removed bindings are terminal")
        _require_expected_version(binding, expected_version, "Binding")
        now = _iso(_utcnow())
        binding["status"] = "removed"
        binding["removed_at"] = now
        binding["state_version"] += 1
        binding["updated_at"] = now
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 204, None)
        return Response(status_code=204)

    @app.put("/api/v1/projects/{project_id}/manager-agent")
    async def replace_manager_agent(
        project_id: str,
        payload: ManagerAgentReplace,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        _require_project_admin(project_id, session)
        agent = _require_agent(payload.agent_id)
        _require_agent_owner(agent, session)
        fingerprint = _fingerprint(payload)
        scope = f"manager-agent.replace:{project_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_agent_version(agent["id"], payload.agent_version_id)
        conflicting = next(
            (
                item
                for item in mock_state.agent_bindings
                if item["project_id"] == project_id
                and item["agent_id"] == payload.agent_id
                and item["status"] != "removed"
            ),
            None,
        )
        if conflicting is not None:
            raise MockError(
                409,
                "agent_already_bound",
                "Agent already holds an unremoved binding in this project",
            )
        now = _iso(_utcnow())
        new_binding = {
            "id": new_id(),
            "enterprise_id": mock_state.enterprise["id"],
            "project_id": project_id,
            "agent_id": agent["id"],
            "agent_version_id": payload.agent_version_id,
            "owner_user_id": session.user_id,
            "role": "manager",
            "status": "active",
            "state_version": 1,
            "auto_accept": False,
            "max_concurrent_runs": 1,
            "subscriptions": [],
            "removed_at": None,
            "created_at": now,
            "updated_at": now,
        }
        # Atomic replacement: retire the current manager, then activate the
        # new binding so the project never has zero or two active managers.
        for binding in mock_state.agent_bindings:
            if binding["project_id"] == project_id and binding["role"] == "manager":
                if binding["status"] != "removed":
                    binding["status"] = "removed"
                    binding["removed_at"] = now
                    binding["state_version"] = binding.get("state_version", 1) + 1
                    binding["updated_at"] = now
        mock_state.agent_bindings.append(new_binding)
        body = copy.deepcopy(new_binding)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.get("/api/v1/projects/{project_id}/runs/{run_id}")
    async def get_run(project_id: str, run_id: str, request: Request) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        run = _require_run(project_id, run_id)
        return copy.deepcopy(run)

    @app.get("/api/v1/projects/{project_id}/runs/{run_id}/events")
    async def list_run_events(
        project_id: str,
        run_id: str,
        request: Request,
        after_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = None,
    ) -> dict:
        session = _require_session(request)
        _require_project_member(project_id, session)
        _require_run(project_id, run_id)
        items = sorted(
            (
                item
                for item in mock_state.run_events
                if item["run_id"] == run_id and item["seq"] > after_seq
            ),
            key=lambda item: item["seq"],
        )
        page, next_cursor = _paginate(items, cursor, limit)
        return {"items": copy.deepcopy(page), "next_cursor": next_cursor}

    @app.post("/api/v1/projects/{project_id}/runs/{run_id}/cancel")
    async def cancel_run(
        project_id: str,
        run_id: str,
        payload: RunCancel,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        run = _require_run(project_id, run_id)
        _require_run_controller(run, session)
        fingerprint = _fingerprint(payload)
        scope = f"runs.cancel:{project_id}:{run_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        _require_expected_version(run, payload.expected_version, "Run")
        # Cancel pending tool approvals on this run alongside the run.
        for approval in mock_state.tool_approvals:
            if approval["run_id"] == run["id"] and approval["status"] == "pending":
                approval["status"] = "cancelled"
                approval["state_version"] = approval.get("state_version", 1) + 1
                approval["decided_by_user_id"] = session.user_id
                approval["decided_at"] = _iso(_utcnow())
        _transition_run(run, "run.cancelled")
        body = copy.deepcopy(run)
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    @app.post("/api/v1/projects/{project_id}/tool-approvals/{approval_id}/decision")
    async def decide_tool_approval(
        project_id: str,
        approval_id: str,
        payload: ToolApprovalDecision,
        request: Request,
        idempotency_key: IdempotencyKey,
    ) -> Response:
        session = _require_session(request)
        approval = _require_tool_approval(project_id, approval_id)
        run = _require_run(project_id, approval["run_id"])
        _require_run_controller(run, session)
        fingerprint = _fingerprint(payload)
        scope = f"tool-approvals.decision:{project_id}:{approval_id}"
        replay = _idempotency_replay(session, scope, idempotency_key, fingerprint)
        if replay is not None:
            return _idempotent_result(replay)
        if approval["status"] != "pending":
            raise MockError(
                409,
                "state_conflict",
                f"Tool approval is already {approval['status']}",
            )
        if run["status"] in RUN_TERMINAL_STATUSES:
            raise MockError(409, "state_conflict", f"Run is already {run['status']}")
        _require_expected_version(approval, payload.expected_version, "ToolApproval")
        approval["status"] = TOOL_APPROVAL_DECISION_TARGET[payload.decision]
        approval["state_version"] = approval.get("state_version", 1) + 1
        approval["decided_by_user_id"] = session.user_id
        approval["decided_at"] = _iso(_utcnow())
        pending_left = any(
            item["run_id"] == run["id"]
            and item["id"] != approval["id"]
            and item["status"] == "pending"
            for item in mock_state.tool_approvals
        )
        if run["status"] == "waiting_approval" and not pending_left:
            _transition_run(
                run,
                "run.resumed",
                data={"tool_approval_id": approval["id"]},
            )
        body = {"approval": copy.deepcopy(approval), "run": copy.deepcopy(run)}
        _remember_idempotency(session, scope, idempotency_key, fingerprint, 200, body)
        return JSONResponse(status_code=200, content=body)

    return app


app = create_mock_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("KYFAB_MOCK_HOST", "127.0.0.1"),
        port=int(os.getenv("KYFAB_MOCK_PORT", "4010")),
    )
