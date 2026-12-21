#!/usr/bin/env python3
"""Stateful X-01 mock server for the A-owned contract slice.

Run with the control-plane development environment:

    cd apps/control-plane
    uv run python ../../packages/protocol/scripts/mock_server.py

The mock implements the happy path and representative failure responses for
OIDC login, enterprise/team/member APIs, and audit-event reads. B/C slices will
be added alongside this file as their contracts arrive.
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
from pydantic import BaseModel, ConfigDict, Field

from kyfab.core.ids import new_id

PROTOCOL_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PROTOCOL_ROOT / "contracts" / "fixtures"
DEFAULT_DESKTOP_REDIRECT = "kyfab://auth/callback"
LOGIN_TRANSACTION_TTL_SECONDS = 600
LOGIN_TICKET_TTL_SECONDS = 60

IdempotencyKey = Annotated[
    str, Header(alias="Idempotency-Key", min_length=1, max_length=255)
]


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
    teams: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("iam/teams.json")["items"])
    )
    members: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("iam/team-members.json")["items"])
    )
    audit_events: list[dict] = field(
        default_factory=lambda: copy.deepcopy(_fixture("audit/audit-events.json")["items"])
    )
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
        title="Kyfab A-slice mock server",
        version="0.1.0",
        docs_url="/mock/docs",
        openapi_url="/mock/openapi.json",
    )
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
        return json.dumps(
            payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )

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
        return {"status": "ok", "service": "kyfab-a-slice-mock"}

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
        _require_session(request)
        return {
            "user": copy.deepcopy(mock_state.me["user"]),
            "enterprise": {
                "id": mock_state.enterprise["id"],
                "name": mock_state.enterprise["name"],
                "slug": mock_state.enterprise["slug"],
            },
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
        existing_user = next(
            (
                member["user"]
                for member in mock_state.members
                if member["user_id"] == payload.user_id
            ),
            None,
        )
        user = copy.deepcopy(existing_user) or {
            **copy.deepcopy(mock_state.me["user"]),
            "id": payload.user_id,
        }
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

    return app


app = create_mock_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("KYFAB_MOCK_HOST", "127.0.0.1"),
        port=int(os.getenv("KYFAB_MOCK_PORT", "4010")),
    )
