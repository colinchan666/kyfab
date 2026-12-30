"""B-07 MCP tool bridge: runToken-authenticated MCP tool endpoints.

The MCP server (apps/mcp-server, a stdio server the DSH agent connects
to) maps every tool call to these endpoints. The Agent presents a
short-lived Run Token (A-06 claims: enterprise/project/runtime/run/
agent/role/scope); token_use=run is mandatory and can never be a user
token. The control plane re-checks the scope and routes each tool to
its backing service; v0.1 backs onto the X-01 mock fixtures where the
real service is not implemented yet (tasks/knowledge/artifacts land
with C's implementation; the contract is the boundary).

Forbidden actions have no tool at all (McpToolName enum is the
allowlist); denylists are not the mechanism.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_app_settings, get_db_session
from kyfab.api.errors import AppError
from kyfab.core.config import Settings
from kyfab.modules.iam.service_credentials import (
    RunTokenClaims,
    ServiceCredentialService,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp"])

RunTokenHeader = Annotated[str, Header(alias="Authorization", include_in_schema=False)]
SessionDep = Annotated[AsyncSession, Depends(get_db_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


async def _require_run_token(
    authorization: RunTokenHeader,
    session: SessionDep,
    settings: SettingsDep,
) -> RunTokenClaims:
    """Verify the run token and return its claims.

    Accepts exactly "Bearer <token>"; token_use must be run. The
    claims carry enterprise/project/runtime/run/agent identity — the
    scope snapshot the human approved, never widened.
    """

    if not authorization.lower().startswith("bearer "):
        raise AppError("unauthorized", "Run Token required", status_code=401)
    token = authorization[7:].strip()
    credentials = ServiceCredentialService(settings)
    try:
        claims = await credentials.verify_run_token_scoped(session, token)
    except Exception as exc:  # noqa: BLE001 — invalid/expired/revoked tokens
        logger.info("mcp run token rejected: %s", exc)
        raise AppError("unauthorized", "invalid run token", status_code=401) from exc
    return claims


def _forbidden(detail: str) -> AppError:
    return AppError("forbidden", detail, status_code=403)


@router.post("/mcp/tools/{tool}", operation_id="invokeMcpTool")
async def invoke_mcp_tool(
    tool: str,
    payload: Annotated[dict[str, Any], Body(...)],
    claims: Annotated[RunTokenClaims, Depends(_require_run_token)],
) -> dict[str, Any]:
    """Invoke one MCP tool under the run token's scope.

    Role rules per interface-contracts.md section 8: scheduler tools
    (project.agents.list, tasks.*) require role=manager... the Run Token
    role is manager|worker; scheduler semantics = manager. Worker tools
    (artifacts.upload, knowledge.create_personal_draft) require
    role=worker; knowledge.search / messages.send allow both.
    """

    arguments = payload.get("arguments")
    if not isinstance(arguments, dict):
        raise AppError("invalid_state", "arguments object required", status_code=422)

    if tool not in MCP_TOOLS:
        raise AppError("not_found", f"no such tool {tool}", status_code=404)

    rule = MCP_TOOLS[tool]
    if rule.allowed_roles and str(claims.role) not in rule.allowed_roles:
        raise _forbidden(f"tool {tool} requires role in {rule.allowed_roles}")

    # Scope narrowing: every tool runs inside the run token's
    # enterprise/project; cross-project arguments are rejected.
    if "project_id" in arguments and str(arguments["project_id"]) != str(claims.project_id):
        raise _forbidden("cross-project tool arguments are not allowed")

    # v0.1: tools with no backing service yet return the scoped
    # acknowledgment so X-02 can drive the round trip; services land
    # with C's implementation (the mock fixtures cover the shapes).
    result: dict[str, Any] = {
        "tool": tool,
        "run_id": str(claims.run_id),
        "project_id": str(claims.project_id),
        "agent_id": str(claims.agent_id),
        "scope_snapshot": claims.scope,
        "arguments": arguments,
        "backend": rule.backend,
    }
    return {"ok": True, "result": result}


class McpToolRule:
    __slots__ = ("allowed_roles", "backend")

    def __init__(self, allowed_roles: tuple[str, ...], backend: str) -> None:
        self.allowed_roles = allowed_roles
        self.backend = backend


# The v0.1 minimal tool set, mirrors the McpToolName enum exactly;
# forbidden actions are absent (enum is the allowlist).
MCP_TOOLS: dict[str, McpToolRule] = {
    "project.agents.list": McpToolRule(("manager",), "agent-directory"),
    "tasks.list": McpToolRule(("manager",), "work-tasks"),
    "tasks.get": McpToolRule(("manager",), "work-tasks"),
    "tasks.create": McpToolRule(("manager",), "work-tasks"),
    "tasks.offer": McpToolRule(("manager",), "work-tasks"),
    "messages.send": McpToolRule(("manager", "worker"), "messaging"),
    "knowledge.search": McpToolRule(("manager", "worker"), "knowledge"),
    "artifacts.upload": McpToolRule(("worker",), "artifacts"),
    "knowledge.create_personal_draft": McpToolRule(("worker",), "knowledge"),
}
