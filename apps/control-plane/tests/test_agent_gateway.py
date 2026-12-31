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
from kyfab.api.errors import AppError
from kyfab.api.routes.agent_gateway import _FrameRateLimiter
from kyfab.core.config import Settings
from kyfab.core.errors import DomainError
from kyfab.modules.agent import gateway as gw
from kyfab.modules.agent.gateway import (
    DEFAULT_LEASE_TTL_SECONDS,
    GatewayError,
    GatewayService,
    NodeConnection,
    parse_frame,
)
from kyfab.modules.agent.models import (
    PERMIT_STATUS_DENIED,
    PERMIT_STATUS_GRANTED,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FAILED,
    RUN_STATUS_LEASED,
    RUN_STATUS_QUEUED,
    RUN_STATUS_RUNNING,
    GatewayCommand,
    Run,
    RunEvent,
    RunStartPermit,
    Runtime,
)
from kyfab.modules.agent.worker_start import (
    DENY_AUTHORIZATION_INVALID,
    DENY_DEPENDENCY_UNAVAILABLE,
    DENY_LEASE_INVALID,
    DENY_REQUEST_CONFLICT,
    WorkerStartCoordinator,
)
from kyfab.modules.work.worker_ports import AuthorizationSnapshot, WorkerAuthorizationPort

ENTERPRISE_ID = str(uuid4())
PROJECT_ID = str(uuid4())
TASK_ID = str(uuid4())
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
        self.rolled_back = 0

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
            elif isinstance(obj, RunStartPermit):
                self.objects[(RunStartPermit, (obj.run_id, obj.lease_id))] = obj
        self.added.clear()

    async def commit(self) -> None:
        self.committed += 1

    async def rollback(self) -> None:
        self.rolled_back += 1
        self.added.clear()

    async def get(self, model: type, key: Any, **_kwargs: Any) -> Any:
        if model is Run and isinstance(key, str):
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
    task_id: str | None = TASK_ID,
    status: str = "queued",
) -> Run:
    return Run(
        id=str(uuid4()),
        enterprise_id=ENTERPRISE_ID,
        project_id=PROJECT_ID,
        task_id=task_id,
        agent_id=AGENT_ID,
        agent_version_id=AGENT_VERSION_ID,
        project_agent_binding_id=BINDING_ID,
        kind=kind,
        status=status,
        authorization_id=authorization_id,
        lease_id=f"lease-{uuid4()}",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )


class FakeWorkerAuthorizationPort:
    """H-01 fake C port: records calls and returns/raises as configured."""

    def __init__(
        self,
        *,
        expires_at: datetime | None = None,
        assert_error: Exception | None = None,
        consume_error: Exception | None = None,
        consumed_at: datetime | None = None,
        snapshot_overrides: dict[str, Any] | None = None,
    ) -> None:
        self.expires_at = expires_at or datetime.now(UTC) + timedelta(minutes=30)
        self.assert_error = assert_error
        self.consume_error = consume_error
        self.consumed_at = consumed_at or datetime.now(UTC)
        self.snapshot_overrides = snapshot_overrides or {}
        self.assert_calls: list[dict[str, Any]] = []
        self.run_started_calls: list[dict[str, Any]] = []

    async def assert_authorization_startable(
        self, _session: Any, **kwargs: Any
    ) -> AuthorizationSnapshot:
        self.assert_calls.append(kwargs)
        if self.assert_error is not None:
            raise self.assert_error
        snapshot = AuthorizationSnapshot(
            authorization_id=kwargs["authorization_id"],
            acceptance_id="acceptance-1",
            expires_at=self.expires_at,
        )
        for key, value in self.snapshot_overrides.items():
            object.__setattr__(snapshot, key, value)
        return snapshot

    async def run_started(self, _session: Any, **kwargs: Any) -> datetime:
        self.run_started_calls.append(kwargs)
        if self.consume_error is not None:
            raise self.consume_error
        return self.consumed_at

    async def fail_started_run(self, _session: Any, **kwargs: Any) -> None:
        return None


class FakeSessionContext:
    """Async context manager around one FakeSession for coordinator tests."""

    def __init__(self, session: FakeSession) -> None:
        self._session = session

    async def __aenter__(self) -> FakeSession:
        return self._session

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


def _factory(session: FakeSession) -> Any:
    return lambda: FakeSessionContext(session)


def _port(**kwargs: Any) -> FakeWorkerAuthorizationPort:
    return FakeWorkerAuthorizationPort(**kwargs)


def _connection(
    runtime: Runtime, *, worker_start_v1: bool = True
) -> tuple[NodeConnection, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)

    connection = NodeConnection(
        runtime=runtime,
        credential_service=cast(Any, FakeCredentials()),
        send_json=send_json,
        worker_start_v1=worker_start_v1,
    )
    return connection, sent


def _service(
    session: FakeSession,
    authorizations: WorkerAuthorizationPort | None = None,
) -> GatewayService:
    port = authorizations if authorizations is not None else FakeWorkerAuthorizationPort()
    return GatewayService(
        session,
        FakeCredentials(),  # type: ignore[arg-type]
        authorizations=port,
    )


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
    run = _run(kind="scheduler", authorization_id=None, task_id=None, status="cancelled")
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


async def test_lease_dispatch_stages_one_command_without_sending() -> None:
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
    assert frame["payload"]["lease_id"] == run.lease_id
    assert run.status == RUN_STATUS_LEASED
    assert run.runtime_id == runtime.id
    # H-01 / B1: the service only stages; the caller commits then sends.
    assert sent == []
    assert (GatewayCommand, frame["command_id"]) in session.objects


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
    """A logically-started worker Run streams events to its terminal state."""

    session = FakeSession()
    consumed_at = datetime.now(UTC)
    run = _run(status=RUN_STATUS_RUNNING)
    run.started_at = consumed_at
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    run.runtime_id = runtime.id
    connection, _sent = _connection(runtime)
    port = _port()
    service = _service(session, port)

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


# ----------------------------------------------------------------------
# H-01 rev 2: worker_start_v1 negotiation, two-phase start, confirmation
# ----------------------------------------------------------------------


def _welcome_payload(connection: NodeConnection, sent: list[dict[str, Any]]) -> dict[str, Any]:
    return sent[0]["payload"]


def _start_request(
    run: Run,
    *,
    message_id: str = "req-1",
    correlation_id: Any = ...,
    payload: Any = None,
) -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "message_id": message_id,
        "type": "run.start_requested",
        "command_id": None,
        "correlation_id": run.lease_command_id if correlation_id is ... else correlation_id,
        "payload": {"run_id": run.id, "lease_id": run.lease_id} if payload is None else payload,
    }


def _confirmation_frame(
    run: Run,
    permit: RunStartPermit,
    *,
    correlation_id: Any = ...,
    lease_id: Any = ...,
) -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "message_id": "m-confirm",
        "type": "run.started",
        "command_id": None,
        "correlation_id": permit.grant_command_id if correlation_id is ... else correlation_id,
        "payload": {
            "run_id": run.id,
            "lease_id": run.lease_id if lease_id is ... else lease_id,
        },
    }


def _permit(
    run: Run,
    runtime: Runtime,
    *,
    status: str = PERMIT_STATUS_GRANTED,
    grant_command_id: str = "cmd-grant-1",
    request_message_id: str | None = "req-1",
    deny_reason: str | None = None,
    **overrides: Any,
) -> RunStartPermit:
    permit = RunStartPermit(
        run_id=run.id,
        lease_id=run.lease_id,
        status=status,
        runtime_id=runtime.id,
        lease_command_id=run.lease_command_id,
        request_message_id=request_message_id,
        deny_reason=deny_reason,
        grant_command_id=grant_command_id if status == PERMIT_STATUS_GRANTED else None,
        grant_expires_at=run.lease_expires_at if status == PERMIT_STATUS_GRANTED else None,
        grant_attempts=0,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    for key, value in overrides.items():
        setattr(permit, key, value)
    return permit


async def test_hello_negotiates_worker_start_v1_per_connection() -> None:
    for capabilities, expected in (
        (["worker_start_v1", "shell"], True),
        (["shell"], False),
        (None, False),
    ):
        session = FakeSession()
        service = _service(session)
        runtime = _runtime()
        connection, sent = _connection(runtime, worker_start_v1=False)
        hello_payload: dict[str, Any] = {"node_name": "n"}
        if capabilities is not None:
            hello_payload["capabilities"] = capabilities
        await service.handle_node_hello(
            connection,
            hello_payload,
            auth=cast(Any, SimpleNamespace(resolved_runtime=runtime, issued_credential=None)),
        )
        assert connection.worker_start_v1 is expected
        welcome_payload = _welcome_payload(connection, sent)
        assert ("worker_start_v1" in welcome_payload) is expected
        if expected:
            assert welcome_payload["worker_start_v1"] is True
        assert sent[0]["type"] == "node.welcome"


async def test_worker_lease_refused_when_worker_start_v1_not_negotiated() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, sent = _connection(_runtime(), worker_start_v1=False)
    port = _port()
    service = _service(session, port)

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)

    assert excinfo.value.status_code == 409
    assert "worker_start_v1" in excinfo.value.message
    assert port.assert_calls == []
    assert run.status == RUN_STATUS_QUEUED
    assert sent == []


async def test_scheduler_lease_does_not_require_worker_start_negotiation() -> None:
    session = FakeSession()
    run = _run(kind="scheduler", authorization_id=None, task_id=None)
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime(), worker_start_v1=False)
    service = _service(session)

    frame = await service.dispatch_run_lease(connection, run_id=run.id)
    assert frame["type"] == "run.lease"
    assert run.status == RUN_STATUS_LEASED


# --- B-T1/B-T2 lease pre-check (unchanged rules + negotiation) ----------


async def test_b_t1_worker_lease_calls_port_once_and_stages_without_send() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    connection, sent = _connection(runtime)
    port = _port()
    service = _service(session, port)

    frame = await service.dispatch_run_lease(connection, run_id=run.id)

    assert len(port.assert_calls) == 1
    assert port.assert_calls[0] == {
        "enterprise_id": ENTERPRISE_ID,
        "project_id": PROJECT_ID,
        "task_id": TASK_ID,
        "authorization_id": AUTHORIZATION_ID,
        "agent_id": AGENT_ID,
        "agent_version_id": AGENT_VERSION_ID,
    }
    assert port.run_started_calls == []  # dispatch never consumes
    assert run.status == RUN_STATUS_LEASED
    assert run.lease_command_id == frame["command_id"]
    assert frame["payload"]["lease_id"] == run.lease_id
    assert sent == []
    assert (GatewayCommand, frame["command_id"]) in session.objects


async def test_b_t1_port_refusal_blocks_lease_without_mutation_or_command() -> None:
    session = FakeSession()
    run = _run()
    original_lease = run.lease_id
    session.objects[(Run, run.id)] = run
    connection, sent = _connection(_runtime())
    port = _port(assert_error=DomainError("state_conflict", "The authorization has expired"))
    service = _service(session, port)

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)

    assert excinfo.value.code == "state_conflict"
    assert excinfo.value.status_code == 409
    assert len(port.assert_calls) == 1
    assert run.status == RUN_STATUS_QUEUED
    assert run.runtime_id is None
    assert run.lease_id == original_lease
    assert sent == []
    assert not any(isinstance(o, GatewayCommand) for o in session.added)


async def test_b_t1_missing_port_fails_closed_with_503() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, sent = _connection(_runtime())
    service = GatewayService(session, FakeCredentials(), authorizations=None)  # type: ignore[arg-type]

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)

    assert excinfo.value.code == "dependency_unavailable"
    assert excinfo.value.status_code == 503
    assert run.status == RUN_STATUS_QUEUED
    assert run.runtime_id is None
    assert sent == []
    assert session.added == []


async def test_b_t1_worker_missing_task_or_authorization_is_refused_before_port() -> None:
    for kwargs in ({"authorization_id": None}, {"task_id": None}):
        session = FakeSession()
        run = _run(**kwargs)
        session.objects[(Run, run.id)] = run
        connection, sent = _connection(_runtime())
        port = _port()
        service = _service(session, port)

        with pytest.raises(AppError) as excinfo:
            await service.dispatch_run_lease(connection, run_id=run.id)

        assert excinfo.value.status_code == 409
        assert port.assert_calls == []
        assert run.status == RUN_STATUS_QUEUED
        assert sent == []


async def test_b_t1_port_unexpected_failures_map_to_dependency_unavailable() -> None:
    for error in (RuntimeError("pool exhausted"), DomainError("dependency_unavailable", "down")):
        session = FakeSession()
        run = _run()
        session.objects[(Run, run.id)] = run
        connection, _ = _connection(_runtime())
        service = _service(session, _port(assert_error=error))

        with pytest.raises(AppError) as excinfo:
            await service.dispatch_run_lease(connection, run_id=run.id)

        assert excinfo.value.code == "dependency_unavailable"
        assert excinfo.value.status_code == 503
        assert run.status == RUN_STATUS_QUEUED


async def test_b_t2_lease_deadline_is_capped_by_the_authorization_expiry() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime())
    expires_at = datetime.now(UTC) + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS / 2)
    service = _service(session, _port(expires_at=expires_at))

    frame = await service.dispatch_run_lease(connection, run_id=run.id)

    sent_deadline = datetime.fromisoformat(frame["payload"]["lease_expires_at"])
    assert sent_deadline == expires_at == run.lease_expires_at


async def test_b_t2_normal_ttl_applies_when_authorization_expires_later() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime())
    expires_at = datetime.now(UTC) + timedelta(hours=2)
    service = _service(session, _port(expires_at=expires_at))
    before = datetime.now(UTC)

    frame = await service.dispatch_run_lease(connection, run_id=run.id)

    sent_deadline = datetime.fromisoformat(frame["payload"]["lease_expires_at"])
    assert (
        before
        <= sent_deadline
        <= datetime.now(UTC) + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS) + timedelta(seconds=2)
    )
    assert sent_deadline < expires_at


async def test_b_t2_boundary_deadline_blocks_lease_and_creates_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed = datetime.now(UTC)
    monkeypatch.setattr(gateway_module, "_now", lambda: fixed)
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, sent = _connection(_runtime())
    port = _port(expires_at=fixed)  # now == expires_at: not allowed
    service = _service(session, port)

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)

    assert excinfo.value.code == "state_conflict"
    assert run.status == RUN_STATUS_QUEUED
    assert sent == []
    assert not any(isinstance(o, GatewayCommand) for o in session.added)


async def test_b_t2_lock_wait_crossing_the_deadline_refuses_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadline = datetime.now(UTC) + timedelta(seconds=5)
    monkeypatch.setattr(gateway_module, "_now", lambda: deadline + timedelta(seconds=1))
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, sent = _connection(_runtime())
    service = _service(session, _port(expires_at=deadline))

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)

    assert excinfo.value.code == "state_conflict"
    assert run.status == RUN_STATUS_QUEUED
    assert sent == []
    assert not any(isinstance(o, GatewayCommand) for o in session.added)


async def test_b_t3_redispatched_lease_gets_a_new_lease_id() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime())
    service = _service(session, _port())
    first = await service.dispatch_run_lease(connection, run_id=run.id)
    run.status = RUN_STATUS_QUEUED  # explicit requeue by C
    second = await service.dispatch_run_lease(connection, run_id=run.id)
    assert first["payload"]["lease_id"] != second["payload"]["lease_id"]
    assert first["command_id"] != second["command_id"]
    assert run.lease_command_id == second["command_id"]


# --- B-T2/T3: run.start_requested coordinator ---------------------------


async def _lease(
    run: Run, *, expires_in: timedelta = timedelta(minutes=10)
) -> tuple[FakeSession, NodeConnection, list[dict[str, Any]], FakeWorkerAuthorizationPort]:
    session = FakeSession()
    run.lease_expires_at = datetime.now(UTC) + expires_in
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime())
    port = _port(expires_at=datetime.now(UTC) + timedelta(minutes=30))
    await _service(session, port).dispatch_run_lease(connection, run_id=run.id)
    return session, connection, [], port


def _coordinator(
    session: FakeSession,
    port: FakeWorkerAuthorizationPort | None,
    sent: list[tuple[str, dict[str, Any]]],
    *,
    now: Any = None,
) -> WorkerStartCoordinator:
    async def sender(runtime_id: str, frame: dict[str, Any]) -> None:
        sent.append((runtime_id, frame))

    kwargs = {"now": now} if now is not None else {}
    return WorkerStartCoordinator(_factory(session), port, sender, **kwargs)


async def test_start_request_commits_grant_and_sends_after_commit() -> None:
    run = _run()
    session, connection, _, port = await _lease(run)
    requests: list[tuple[str, dict[str, Any]]] = []
    coordinator = _coordinator(session, port, requests)

    await coordinator.handle_request(
        connection.runtime.id,
        worker_start_v1=True,
        frame=_start_request(run),
    )

    assert len(port.assert_calls) == 2  # dispatch pre-check + start pre-check
    assert len(port.run_started_calls) == 1
    assert port.run_started_calls[0]["lease_expires_at"] == run.lease_expires_at
    assert run.status == RUN_STATUS_RUNNING
    assert run.started_at == port.consumed_at  # logical started_at == consumed_at
    permit = cast(RunStartPermit, session.objects[(RunStartPermit, (run.id, run.lease_id))])
    assert permit.status == PERMIT_STATUS_GRANTED
    assert permit.grant_attempts == 1
    assert permit.request_message_id == "req-1"
    assert permit.grant_command_id
    command = cast(GatewayCommand, session.objects[(GatewayCommand, permit.grant_command_id)])
    assert command.command_type == "run.start_granted"
    assert len(requests) == 1
    runtime_id, frame = requests[0]
    assert runtime_id == connection.runtime.id
    assert frame["type"] == "run.start_granted"
    assert frame["command_id"] == permit.grant_command_id
    assert frame["correlation_id"] == "req-1"
    assert set(frame["payload"].keys()) == {
        "run_id",
        "lease_id",
        "runtime_id",
        "grant_expires_at",
    }
    assert frame["payload"]["grant_expires_at"] == run.lease_expires_at.isoformat()
    assert frame["payload"]["runtime_id"] == connection.runtime.id


async def test_start_request_retry_is_idempotent_and_resends_within_limits() -> None:
    current = [datetime.now(UTC)]

    def now() -> datetime:
        return current[0]

    session, connection, _, port = await _lease(_run())
    run = next(obj for (model, _key), obj in session.objects.items() if model is Run)
    requests: list[tuple[str, dict[str, Any]]] = []
    coordinator = _coordinator(session, port, requests, now=now)

    await coordinator.handle_request(
        connection.runtime.id, worker_start_v1=True, frame=_start_request(run)
    )
    assert len(requests) == 1
    command_id = requests[0][1]["command_id"]
    grant_expires = requests[0][1]["payload"]["grant_expires_at"]

    # Immediate retry: existing grant is replayed only after the >=1s gap.
    await coordinator.handle_request(
        connection.runtime.id, worker_start_v1=True, frame=_start_request(run)
    )
    assert len(requests) == 1
    assert len(port.run_started_calls) == 1

    for _ in range(6):
        current[0] += timedelta(seconds=2)
        await coordinator.handle_request(
            connection.runtime.id, worker_start_v1=True, frame=_start_request(run)
        )
    # Initial send + at most 3 resends = 4 attempts total, same permit.
    assert len(requests) == 4
    for _, frame in requests:
        assert frame["command_id"] == command_id
        assert frame["payload"]["grant_expires_at"] == grant_expires
        assert frame["correlation_id"] == "req-1"
    assert len(port.run_started_calls) == 1


async def test_start_request_with_different_request_id_gets_request_conflict() -> None:
    session, connection, _, port = await _lease(_run())
    run = next(obj for (model, _key), obj in session.objects.items() if model is Run)
    requests: list[tuple[str, dict[str, Any]]] = []
    coordinator = _coordinator(session, port, requests)
    await coordinator.handle_request(
        connection.runtime.id, worker_start_v1=True, frame=_start_request(run, message_id="req-1")
    )
    await coordinator.handle_request(
        connection.runtime.id,
        worker_start_v1=True,
        frame=_start_request(run, message_id="req-2"),
    )
    denied = requests[-1][1]
    assert denied["type"] == "run.start_denied"
    assert denied["command_id"] is None
    assert denied["correlation_id"] == "req-2"
    assert denied["payload"]["reason_code"] == DENY_REQUEST_CONFLICT
    assert len(port.run_started_calls) == 1


async def test_start_request_refusal_persists_one_denial_and_never_grants_later() -> None:
    session, connection, _, port = await _lease(_run())
    run = next(obj for (model, _key), obj in session.objects.items() if model is Run)
    port.assert_error = DomainError("state_conflict", "authorization expired")
    port.consume_error = DomainError("state_conflict", "must not be called")
    requests: list[tuple[str, dict[str, Any]]] = []
    coordinator = _coordinator(session, port, requests)

    await coordinator.handle_request(
        connection.runtime.id, worker_start_v1=True, frame=_start_request(run)
    )

    assert port.run_started_calls == []
    assert run.status == RUN_STATUS_LEASED
    permit = cast(RunStartPermit, session.objects[(RunStartPermit, (run.id, run.lease_id))])
    assert permit.status == PERMIT_STATUS_DENIED
    assert permit.deny_reason == DENY_AUTHORIZATION_INVALID
    assert len(requests) == 1
    _, frame = requests[0]
    assert frame["type"] == "run.start_denied"
    assert frame["command_id"] is None
    assert frame["correlation_id"] == "req-1"
    assert frame["payload"] == {
        "run_id": run.id,
        "lease_id": run.lease_id,
        "reason_code": DENY_AUTHORIZATION_INVALID,
    }

    # A retried request replays the same denial and never consumes.
    assert_calls_before = len(port.assert_calls)
    await coordinator.handle_request(
        connection.runtime.id, worker_start_v1=True, frame=_start_request(run)
    )
    assert len(port.assert_calls) == assert_calls_before
    assert len(requests) == 2
    assert requests[1][1]["type"] == "run.start_denied"
    assert requests[1][1]["payload"]["reason_code"] == DENY_AUTHORIZATION_INVALID


async def test_start_request_missing_port_denies_dependency_unavailable() -> None:
    session, connection, _, _ = await _lease(_run())
    run = next(obj for (model, _key), obj in session.objects.items() if model is Run)
    requests: list[tuple[str, dict[str, Any]]] = []
    coordinator = _coordinator(session, None, requests)

    await coordinator.handle_request(
        connection.runtime.id, worker_start_v1=True, frame=_start_request(run)
    )
    assert requests[0][1]["payload"]["reason_code"] == DENY_DEPENDENCY_UNAVAILABLE
    assert run.status == RUN_STATUS_LEASED
    permit = cast(RunStartPermit, session.objects[(RunStartPermit, (run.id, run.lease_id))])
    assert permit.status == PERMIT_STATUS_DENIED


async def test_start_request_after_lease_expiry_is_denied_lease_invalid() -> None:
    future = datetime.now(UTC) + timedelta(minutes=5)
    session, connection, _, port = await _lease(_run())
    run = next(obj for (model, _key), obj in session.objects.items() if model is Run)
    run.lease_expires_at = datetime.now(UTC) + timedelta(seconds=1)  # deadline crosses
    requests: list[tuple[str, dict[str, Any]]] = []
    coordinator = _coordinator(session, port, requests, now=lambda: future)

    await coordinator.handle_request(
        connection.runtime.id, worker_start_v1=True, frame=_start_request(run)
    )
    assert requests[0][1]["payload"]["reason_code"] == DENY_LEASE_INVALID
    assert port.run_started_calls == []
    assert run.status == RUN_STATUS_LEASED


async def test_start_request_bad_frames_are_protocol_errors_without_side_effects() -> None:
    session, connection, _, port = await _lease(_run())
    run = next(obj for (model, _key), obj in session.objects.items() if model is Run)
    requests: list[tuple[str, dict[str, Any]]] = []
    coordinator = _coordinator(session, port, requests)

    bad_frames: list[tuple[dict[str, Any], bool, str]] = [
        (_start_request(run, payload={"run_id": run.id}), True, connection.runtime.id),
        (_start_request(run, correlation_id="cmd-wrong"), True, connection.runtime.id),
        (_start_request(run, correlation_id=None), True, connection.runtime.id),
        (_start_request(run), False, connection.runtime.id),
        (_start_request(run), True, "another-runtime"),
    ]
    bad_frames.append(
        (
            {**_start_request(run), "command_id": "cmd-x"},
            True,
            connection.runtime.id,
        )
    )
    for frame, negotiated, runtime_id in bad_frames:
        with pytest.raises(GatewayError):
            await coordinator.handle_request(runtime_id, worker_start_v1=negotiated, frame=frame)
    assert requests == []
    assert len(port.assert_calls) == 1  # only the dispatch pre-check ran
    assert port.run_started_calls == []
    assert (RunStartPermit, (run.id, run.lease_id)) not in session.objects
    assert run.status == RUN_STATUS_LEASED


# --- B-T2: run.started is only an actual-start confirmation -------------


async def test_worker_run_started_records_confirmation_once_without_touching_logic_start() -> None:
    session = FakeSession()
    runtime = _runtime()
    logical_started = datetime.now(UTC) - timedelta(seconds=3)
    run = _run(status=RUN_STATUS_RUNNING)
    run.runtime_id = runtime.id
    run.started_at = logical_started
    permit = _permit(run, runtime)
    session.objects[(Run, run.id)] = run
    session.objects[(RunStartPermit, (run.id, run.lease_id))] = permit
    connection, sent = _connection(runtime)
    service = _service(session)

    assert await service.handle_run_frame(connection, _confirmation_frame(run, permit)) is True
    confirmed_at = permit.confirmed_at
    assert confirmed_at is not None
    assert run.started_at == logical_started  # never overwritten
    assert run.status == RUN_STATUS_RUNNING

    # Duplicate confirmation is idempotent: recorded once, no state change.
    assert await service.handle_run_frame(connection, _confirmation_frame(run, permit)) is False
    assert permit.confirmed_at == confirmed_at
    assert sent == []


async def test_worker_run_started_without_valid_grant_is_refused() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _run(status=RUN_STATUS_RUNNING)
    run.runtime_id = runtime.id
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(runtime)
    service = _service(session)

    # no permit at all
    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(
            connection,
            {
                "protocol_version": 1,
                "message_id": "m1",
                "type": "run.started",
                "command_id": None,
                "correlation_id": "cmd-grant-x",
                "payload": {"run_id": run.id, "lease_id": run.lease_id},
            },
        )
    assert excinfo.value.status_code == 409

    # permit exists but correlation is not the grant command id
    permit = _permit(run, runtime)
    session.objects[(RunStartPermit, (run.id, run.lease_id))] = permit
    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(
            connection, _confirmation_frame(run, permit, correlation_id="cmd-other")
        )
    assert excinfo.value.status_code == 409
    assert permit.confirmed_at is None

    # leased worker cannot confirm before the logical start committed
    leased = _run(status=RUN_STATUS_LEASED)
    leased.runtime_id = runtime.id
    leased_permit = _permit(leased, runtime)
    session.objects[(Run, leased.id)] = leased
    session.objects[(RunStartPermit, (leased.id, leased.lease_id))] = leased_permit
    with pytest.raises(AppError):
        await service.handle_run_frame(connection, _confirmation_frame(leased, leased_permit))


async def test_worker_run_started_requires_negotiated_connection() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _run(status=RUN_STATUS_RUNNING)
    run.runtime_id = runtime.id
    permit = _permit(run, runtime)
    session.objects[(Run, run.id)] = run
    session.objects[(RunStartPermit, (run.id, run.lease_id))] = permit
    connection, _ = _connection(runtime, worker_start_v1=False)
    service = _service(session)
    with pytest.raises(GatewayError, match="worker_start_v1"):
        await service.handle_run_frame(connection, _confirmation_frame(run, permit))
    assert permit.confirmed_at is None


async def test_worker_run_started_after_lost_does_not_resurrect() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _run(status="lost")
    run.runtime_id = runtime.id
    run.failure_code = "start_unconfirmed"
    permit = _permit(run, runtime, status="lost")
    permit.status = "lost"
    session.objects[(Run, run.id)] = run
    session.objects[(RunStartPermit, (run.id, run.lease_id))] = permit
    connection, _ = _connection(runtime)
    service = _service(session)

    with pytest.raises(AppError):
        await service.handle_run_frame(connection, _confirmation_frame(run, permit))
    assert run.status == "lost"
    assert permit.confirmed_at is None


async def test_worker_events_still_cannot_advance_granted_but_unstarted_state() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _run(status=RUN_STATUS_LEASED)
    run.runtime_id = runtime.id
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(runtime)
    service = _service(session)
    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(
            connection,
            {
                "type": "run.event",
                "payload": {
                    "run_id": run.id,
                    "seq": 1,
                    "type": "status",
                    "occurred_at": "2026-12-31T10:00:00Z",
                    "data": {"status": "running"},
                },
            },
        )
    assert excinfo.value.status_code == 409
    assert run.status == RUN_STATUS_LEASED
