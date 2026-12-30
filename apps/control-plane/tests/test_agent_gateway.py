"""Unit tests for the B-04 Agent Gateway frame service.

The service is pure frame logic over injected sessions; the WebSocket
loop (api/routes/agent_gateway.py) and the full DB path are covered by
the integration suite. These tests cover: hello auth paths, at-most-once
command dispatch, run frame persistence semantics with replay dedup,
heartbeat pacing, and the un-authorized worker lease refusal.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest

import kyfab.modules.agent.gateway as gateway_module
from kyfab.api.routes.agent_gateway import _FrameRateLimiter
from kyfab.core.config import Settings
from kyfab.modules.agent import gateway as gw
from kyfab.modules.agent.gateway import (
    GatewayError,
    GatewayService,
    NodeConnection,
    parse_frame,
)
from kyfab.modules.agent.models import (
    RUN_STATUS_CANCELLED,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FAILED,
    RUN_STATUS_LEASED,
    RUN_STATUS_RUNNING,
    GatewayCommand,
    Run,
    RunEvent,
    Runtime,
)

ENTERPRISE_ID = str(uuid4())
PROJECT_ID = str(uuid4())
AGENT_ID = str(uuid4())
AGENT_VERSION_ID = str(uuid4())
BINDING_ID = str(uuid4())
AUTHORIZATION_ID = str(uuid4())


class FakeResult:
    """Async iterator standing in for a session.stream() result."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def __aiter__(self) -> FakeResult:
        self._iter = iter(self._rows)
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class FakeSession:
    """A minimal AsyncSession for the gateway service."""

    def __init__(self) -> None:
        self.objects: dict[tuple[type, Any], Any] = {}
        self.added: list[Any] = []
        self.flushed = 0
        self.committed = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed += 1
        # Give added objects identity so session.get finds them.
        for obj in self.added:
            if isinstance(obj, RunEvent):
                key = (RunEvent, (obj.run_id, obj.seq))
                self.objects[key] = obj
            elif isinstance(obj, GatewayCommand):
                self.objects[(GatewayCommand, obj.command_id)] = obj
            elif isinstance(obj, Runtime):
                self.objects[(Runtime, obj.id)] = obj
        self.added.clear()

    async def commit(self) -> None:
        self.committed += 1

    async def get(self, model: type, key: Any) -> Any:
        if isinstance(key, tuple) and model is RunEvent:
            return self.objects.get((model, key))
        return self.objects.get((model, key))

    async def stream(self, *_args: Any, **_kwargs: Any) -> FakeResult:
        return FakeResult([])

    async def scalars(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        class _Result:
            rowcount = 0

        return _Result()


class FakeCredentials:
    """Stand-in for ServiceCredentialService."""

    def __init__(self) -> None:
        self.issued: dict[str, Any] = {}

    def issue_node_credential(self, **kwargs: Any) -> Any:
        token = f"node-cred-{kwargs.get('runtime_id')}"
        issued: Any = SimpleNamespace(token=token)
        self.issued[str(kwargs.get("runtime_id"))] = issued
        return issued

    async def verify_node_credential(self, *_args: Any, **_kwargs: Any) -> Any:
        raise GatewayError("invalid_credentials", "not used in unit tests")


def _runtime() -> Runtime:
    return Runtime(
        id=str(uuid4()),
        enterprise_id=ENTERPRISE_ID,
        name="MacBook of Ada",
        owner_type="user",
        owner_id=str(uuid4()),
        status="offline",
    )


def _run(
    *,
    kind: str = "worker",
    authorization_id: str | None = AUTHORIZATION_ID,
    status: str = "queued",
) -> Run:
    return Run(
        id=str(uuid4()),
        enterprise_id=ENTERPRISE_ID,
        project_id=PROJECT_ID,
        agent_id=AGENT_ID,
        agent_version_id=AGENT_VERSION_ID,
        project_agent_binding_id=BINDING_ID,
        kind=kind,
        status=status,
        authorization_id=authorization_id,
        lease_id=f"lease-{uuid4()}",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )


def _connection(runtime: Runtime) -> tuple[NodeConnection, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)

    connection = NodeConnection(
        runtime=runtime,
        credential_service=cast(Any, FakeCredentials()),
        send_json=send_json,
    )
    return connection, sent


def _service(session: FakeSession) -> GatewayService:
    return GatewayService(session, FakeCredentials())  # type: ignore[arg-type]


# ----------------------------------------------------------------------
# parse_frame
# ----------------------------------------------------------------------


def test_parse_frame_validates_the_envelope() -> None:
    good = (
        '{"protocol_version":1,"message_id":"m1","type":"node.heartbeat",'
        '"command_id":null,"correlation_id":null,"payload":{}}'
    )
    assert parse_frame(good)["type"] == "node.heartbeat"
    for bad in ("not json", "[1,2]", '{"protocol_version":2}', '{"protocol_version":1}'):
        with pytest.raises(GatewayError):
            parse_frame(bad)


def test_parse_frame_requires_a_contract_message_id() -> None:
    """REV-15: message_id is required (non-empty, maxLength 128)."""

    def frame(**overrides: Any) -> str:
        base: dict[str, Any] = {
            "protocol_version": 1,
            "message_id": "m1",
            "type": "node.heartbeat",
            "payload": {},
        }
        base.update(overrides)
        return json.dumps(base)

    assert parse_frame(frame())["message_id"] == "m1"
    for bad in (
        frame(message_id=None),
        frame(message_id=""),
        frame(message_id=123),
        frame(message_id="m" * 129),
    ):
        with pytest.raises(GatewayError):
            parse_frame(bad)


def test_frame_rate_limiter_refuses_a_flood() -> None:
    """REV-18: the per-connection token bucket bounds inbound frames."""

    limiter = _FrameRateLimiter(rate_per_second=1.0, burst=3)
    assert [limiter.allow() for _ in range(4)] == [True, True, True, False]


def test_gateway_socket_guard_settings_have_defaults() -> None:
    """REV-18: the socket guards are configurable, with sane defaults."""

    settings = Settings(environment="test", _env_file=None)
    assert settings.gateway_hello_timeout_seconds > 0
    assert settings.gateway_frame_rate_per_second > 0
    assert settings.gateway_frame_burst >= 1


# ----------------------------------------------------------------------
# command ack reconciliation
# ----------------------------------------------------------------------


async def test_command_ack_reconciles_the_dispatch_record() -> None:
    session = FakeSession()
    command = GatewayCommand(
        command_id="cmd-1",
        command_type="run.lease",
        run_id=None,
        runtime_id=None,
        payload={},
        ack_status=None,
        sent_at=datetime.now(UTC),
    )
    session.objects[(GatewayCommand, "cmd-1")] = command
    service = _service(session)

    await service.handle_command_ack({"command_id": "cmd-1", "status": "ok", "error_code": None})
    assert command.ack_status == "ok"
    assert command.acked_at is not None


async def test_command_ack_rejects_unknown_command_and_bad_shape() -> None:
    service = _service(FakeSession())
    # REV-05: an ack for an unknown command is dropped (not fatal).
    await service.handle_command_ack({"command_id": "missing", "status": "ok"})
    with pytest.raises(GatewayError, match="command_id"):
        await service.handle_command_ack({"command_id": "", "status": "ok"})
    with pytest.raises(GatewayError, match="status"):
        await service.handle_command_ack({"command_id": "cmd", "status": "maybe"})


# ----------------------------------------------------------------------
# run.lease dispatch — at-most-once, authorization guard
# ----------------------------------------------------------------------


async def test_lease_dispatch_requires_an_authorized_worker_run() -> None:
    session = FakeSession()
    run = _run(authorization_id=None)  # un-authorized worker run
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    connection, _ = _connection(runtime)
    service = _service(session)

    from kyfab.api.errors import AppError

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)
    assert "authorization" in str(excinfo.value)


async def test_lease_dispatch_refuses_a_terminal_run() -> None:
    """REV-06: a completed/cancelled run must never be re-leased."""

    session = FakeSession()
    run = _run(status="completed")
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    connection, _ = _connection(runtime)
    service = _service(session)

    from kyfab.api.errors import AppError

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)
    assert "terminal" in str(excinfo.value)
    assert run.status == "completed"


async def test_run_started_cannot_resurrect_a_terminal_run() -> None:
    """REV-06: a replayed run.started is ignored for terminal runs."""

    session = FakeSession()
    run = _run(status="cancelled")
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    connection, _ = _connection(runtime)
    service = _service(session)
    stored = await service.handle_run_frame(
        connection,
        {
            "protocol_version": 1,
            "message_id": "m1",
            "type": "run.started",
            "command_id": None,
            "correlation_id": None,
            "payload": {"run_id": run.id, "lease_id": run.lease_id, "seq": 1},
        },
    )
    assert stored is False
    assert run.status == "cancelled"


async def test_lease_dispatch_sends_one_command_and_marks_leased() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    connection, sent = _connection(runtime)
    service = _service(session)

    frame = await service.dispatch_run_lease(connection, run_id=run.id)
    assert frame["type"] == "run.lease"
    assert frame["command_id"]
    assert frame["payload"]["run_id"] == run.id
    assert frame["payload"]["authorization_id"] == AUTHORIZATION_ID
    assert run.status == RUN_STATUS_LEASED
    assert run.runtime_id == runtime.id
    assert len(sent) == 1


async def test_lease_refuses_runs_leased_to_another_runtime() -> None:
    session = FakeSession()
    run = _run()
    other_runtime = _runtime()
    run.runtime_id = other_runtime.id
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime())
    service = _service(session)

    from kyfab.api.errors import AppError

    with pytest.raises(AppError):
        await service.dispatch_run_lease(connection, run_id=run.id)


# ----------------------------------------------------------------------
# run frames — persistence and replay dedup
# ----------------------------------------------------------------------


async def test_run_started_event_and_terminal_frames_transition_state() -> None:
    session = FakeSession()
    run = _run(status=RUN_STATUS_LEASED)
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    run.runtime_id = runtime.id
    connection, _sent = _connection(runtime)
    service = _service(session)

    started = {
        "type": "run.started",
        "payload": {"run_id": run.id, "lease_id": run.lease_id},
    }
    assert await service.handle_run_frame(connection, started) is True
    assert run.status == RUN_STATUS_RUNNING
    assert run.started_at is not None

    event = {
        "type": "run.event",
        "payload": {
            "run_id": run.id,
            "seq": 1,
            "type": "text",
            "occurred_at": "2026-12-28T10:00:00Z",
            "data": {"text": "step"},
        },
    }
    assert await service.handle_run_frame(connection, event) is True
    stored = session.objects[(RunEvent, (run.id, 1))]
    assert stored.type == "text"

    # Replay after reconnect: (run_id, seq) dedups, returns False.
    assert await service.handle_run_frame(connection, event) is False

    completed = {
        "type": "run.completed",
        "payload": {
            "run_id": run.id,
            "seq": 2,
            "type": "completed",
            "occurred_at": "2026-12-28T10:05:00Z",
            "data": {},
            "lease_id": run.lease_id,
            "summary": None,
            "artifact_refs": [],
        },
    }
    assert await service.handle_run_frame(connection, completed) is True
    assert run.status == RUN_STATUS_COMPLETED
    assert run.terminal_at is not None


async def test_run_failed_and_cancelled_frames_record_outcomes() -> None:
    session = FakeSession()
    run = _run(status=RUN_STATUS_RUNNING)
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    run.runtime_id = runtime.id
    connection, _ = _connection(runtime)
    service = _service(session)

    failed = {
        "type": "run.failed",
        "payload": {
            "run_id": run.id,
            "seq": 1,
            "type": "failed",
            "occurred_at": "2026-12-28T10:05:00Z",
            "data": {},
            "lease_id": run.lease_id,
            "failure_code": "dsh_run_failed",
            "recoverable": False,
            "log_ref": None,
        },
    }
    assert await service.handle_run_frame(connection, failed) is True
    assert run.status == RUN_STATUS_FAILED
    assert run.failure_code == "dsh_run_failed"

    run2 = _run(status=RUN_STATUS_RUNNING)
    session.objects[(Run, run2.id)] = run2
    run2.runtime_id = runtime.id
    cancelled = {
        "type": "run.cancelled",
        "payload": {
            "run_id": run2.id,
            "seq": 1,
            "type": "cancelled",
            "occurred_at": "2026-12-28T10:05:00Z",
            "data": {},
            "lease_id": run2.lease_id,
            "reason": "owner_abort",
        },
    }
    assert await service.handle_run_frame(connection, cancelled) is True
    assert run2.status == RUN_STATUS_CANCELLED


async def test_run_frames_reject_unknown_runs_and_foreign_runtimes() -> None:
    service = _service(FakeSession())
    runtime = _runtime()
    connection, _ = _connection(runtime)

    with pytest.raises(GatewayError, match="no such run"):
        await service.handle_run_frame(
            connection, {"type": "run.started", "payload": {"run_id": str(uuid4())}}
        )

    session = FakeSession()
    run = _run(status=RUN_STATUS_RUNNING)
    run.runtime_id = _runtime().id  # someone else's runtime
    session.objects[(Run, run.id)] = run
    service = _service(session)
    with pytest.raises(GatewayError, match="another runtime"):
        await service.handle_run_frame(
            connection, {"type": "run.started", "payload": {"run_id": run.id}}
        )


# ----------------------------------------------------------------------
# heartbeat and stale detection
# ----------------------------------------------------------------------


async def test_heartbeat_updates_last_seen() -> None:
    session = FakeSession()
    runtime = _runtime()
    executed: list[Any] = []

    async def execute(stmt: Any, *_a: Any, **_kw: Any) -> Any:
        executed.append(stmt)

        class _Result:
            rowcount = 1

        return _Result()

    session.execute = execute  # type: ignore[method-assign]
    connection, _ = _connection(runtime)
    service = _service(session)
    await service.handle_node_heartbeat(
        connection, {"runtime_id": runtime.id, "active_run_ids": [], "load": 0.0}
    )
    # REV-03: the heartbeat must issue a targeted UPDATE against the
    # runtime row (the detached attribute write never flushed).
    assert len(executed) == 1
    assert "last_seen_at" in str(executed[0])


async def test_stale_runtimes_flip_offline() -> None:
    session = FakeSession()
    runtime = _runtime()
    runtime.status = "online"
    runtime.last_seen_at = datetime.now(UTC) - timedelta(minutes=10)
    session.objects[(Runtime, runtime.id)] = runtime
    updated: dict[str, dict[str, Any]] = {}

    class ExecResult:
        rowcount = 1

    async def execute(stmt: Any, *_a: Any, **_kw: Any) -> ExecResult:
        # Capture a targeted UPDATE's where-values pair.
        compiled = stmt.compile(compile_kwargs={"literal_binds": False})
        updated["where"] = str(compiled.params)[:200]
        return ExecResult()

    session.execute = execute  # type: ignore[method-assign]
    service = _service(session)
    count = await service.mark_stale_runtimes_offline(heartbeat_seconds=30)
    assert count == 1
    assert "online" in updated["where"]


# ----------------------------------------------------------------------
# welcome and credential paths
# ----------------------------------------------------------------------


async def test_hello_with_registration_token_creates_runtime_and_issues_credential() -> None:
    session = FakeSession()
    service = _service(session)
    runtime_holder: dict[str, Runtime] = {}

    # The real path consumes a registration token row; emulate by
    # intercepting consume via monkeypatch on the module.
    consumed: dict[str, str] = {}

    class FakeRegistrationToken:
        enterprise_id = ENTERPRISE_ID
        owner_type = "user"
        owner_id = str(uuid4())

    async def fake_consume(_session: Any, token: str, **_kw: Any) -> Any:
        consumed[token] = token
        return FakeRegistrationToken()

    original = gateway_module.consume_runtime_registration_token  # type: ignore[attr-defined]
    gateway_module.consume_runtime_registration_token = fake_consume  # type: ignore[assignment,attr-defined]
    try:
        auth = await service.resolve_hello_auth(
            registration_token="reg-token-1",
            node_credential_token=None,
            enterprise_id="",
            node_name="Ada's node",
        )
    finally:
        gateway_module.consume_runtime_registration_token = original  # type: ignore[attr-defined]

    runtime = auth.resolved_runtime
    runtime_holder["runtime"] = runtime
    assert runtime.status == "online"
    assert auth.issued_credential is not None
    connection, sent = _connection(runtime)
    await service.handle_node_hello(
        connection,
        {"node_name": "Ada's node"},
        auth=auth,
    )
    welcome = sent[0]
    assert welcome["type"] == "node.welcome"
    assert welcome["payload"]["runtime_id"] == runtime.id
    assert welcome["payload"]["heartbeat_interval_seconds"] == gw.DEFAULT_HEARTBEAT_SECONDS
    assert welcome["payload"]["lease_ttl_seconds"] == gw.DEFAULT_LEASE_TTL_SECONDS
    assert welcome["payload"]["node_credential"]
    assert consumed == {"reg-token-1": "reg-token-1"}


async def test_hello_with_both_credentials_is_rejected() -> None:
    service = _service(FakeSession())
    with pytest.raises(GatewayError, match="exactly one"):
        await service.resolve_hello_auth(
            registration_token="a",
            node_credential_token="b",
            enterprise_id="",
            node_name="n",
        )
    with pytest.raises(GatewayError, match="no credential"):
        await service.resolve_hello_auth(
            registration_token=None,
            node_credential_token=None,
            enterprise_id="",
            node_name="n",
        )
