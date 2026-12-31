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
    RUN_STATUS_CANCELLED,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FAILED,
    RUN_STATUS_LEASED,
    RUN_STATUS_QUEUED,
    RUN_STATUS_RUNNING,
    GatewayCommand,
    Run,
    RunEvent,
    Runtime,
)
from kyfab.modules.agent.ports import AuthorizationSnapshot, WorkerAuthorizationPort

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

    async def get(self, model: type, key: Any, **_kwargs: Any) -> Any:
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


def _port(**kwargs: Any) -> FakeWorkerAuthorizationPort:
    return FakeWorkerAuthorizationPort(**kwargs)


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
    session = FakeSession()
    run = _run(status=RUN_STATUS_LEASED)
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    run.runtime_id = runtime.id
    connection, _sent = _connection(runtime)
    port = _port()
    service = _service(session, port)

    started = {
        "type": "run.started",
        "payload": {"run_id": run.id, "lease_id": run.lease_id},
    }
    assert await service.handle_run_frame(connection, started) is True
    assert run.status == RUN_STATUS_RUNNING
    assert run.started_at == port.consumed_at
    assert len(port.run_started_calls) == 1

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
# H-01 / B1-B2: worker start authorization (Fake WorkerAuthorizationPort)
# ----------------------------------------------------------------------


def _started_frame(run: Run, *, lease_id: Any = None, use_run_lease: bool = True) -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "message_id": "m-start",
        "type": "run.started",
        "command_id": None,
        "correlation_id": None,
        "payload": {
            "run_id": run.id,
            "lease_id": run.lease_id if use_run_lease else lease_id,
        },
    }


def _leased_run(runtime: Runtime, **kwargs: Any) -> Run:
    status = kwargs.pop("status", RUN_STATUS_LEASED)
    run = _run(status=status, **kwargs)
    run.runtime_id = runtime.id
    return run


# --- B-T1: allowed / refused / missing / non-worker ---------------------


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
    assert len(port.run_started_calls) == 0  # B1 never consumes
    assert run.status == RUN_STATUS_LEASED
    assert frame["payload"]["lease_id"] == run.lease_id
    assert sent == []  # frame is sent by the route only after commit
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
    assert not any(isinstance(k[0], type) and k[0] is GatewayCommand for k in session.objects)


async def test_b_t1_missing_port_fails_closed_with_503() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, sent = _connection(_runtime())
    service = GatewayService(
        session,
        FakeCredentials(),
        authorizations=None,  # type: ignore[arg-type]
    )

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)

    assert excinfo.value.code == "dependency_unavailable"
    assert excinfo.value.status_code == 503
    assert run.status == RUN_STATUS_QUEUED
    assert run.runtime_id is None
    assert sent == []
    assert session.added == []


async def test_b_t1_non_worker_lease_never_calls_the_authorization_port() -> None:
    session = FakeSession()
    run = _run(kind="scheduler", authorization_id=None, task_id=None)
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    connection, sent = _connection(runtime)
    port = _port()
    service = _service(session, port)

    frame = await service.dispatch_run_lease(connection, run_id=run.id)

    assert port.assert_calls == []
    assert port.run_started_calls == []
    assert run.status == RUN_STATUS_LEASED
    assert frame["payload"]["kind"] == "scheduler"
    assert sent == []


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


# --- B-T2: deadlines ----------------------------------------------------


async def test_b_t2_lease_deadline_is_capped_by_the_authorization_expiry() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime())
    expires_at = datetime.now(UTC) + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS / 2)
    service = _service(session, _port(expires_at=expires_at))

    frame = await service.dispatch_run_lease(connection, run_id=run.id)

    sent_deadline = datetime.fromisoformat(frame["payload"]["lease_expires_at"])
    assert sent_deadline == expires_at
    assert run.lease_expires_at == expires_at
    # The node and the DB see the exact same deadline.
    assert sent_deadline == run.lease_expires_at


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
    port = _port(expires_at=deadline)
    service = _service(session, port)

    with pytest.raises(AppError) as excinfo:
        await service.dispatch_run_lease(connection, run_id=run.id)

    assert excinfo.value.code == "state_conflict"
    assert len(port.assert_calls) == 1
    assert run.status == RUN_STATUS_QUEUED
    assert run.lease_id != ""
    assert sent == []
    assert not any(isinstance(o, GatewayCommand) for o in session.added)


async def test_b_t2_start_frame_after_authorization_expiry_rolls_back() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _leased_run(runtime)
    session.objects[(Run, run.id)] = run
    connection, sent = _connection(runtime)
    port = _port(consume_error=DomainError("state_conflict", "The authorization has expired"))
    service = _service(session, port)

    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(connection, _started_frame(run))

    assert excinfo.value.code == "state_conflict"
    assert run.status == RUN_STATUS_LEASED
    assert run.started_at is None
    assert len(port.run_started_calls) == 1
    assert sent == []


async def test_b_t2_run_started_passes_the_database_lease_deadline_to_c() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _leased_run(runtime)
    lease_deadline = datetime.now(UTC) + timedelta(seconds=45)
    run.lease_expires_at = lease_deadline
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(runtime)
    port = _port()
    service = _service(session, port)

    assert await service.handle_run_frame(connection, _started_frame(run)) is True

    call = port.run_started_calls[0]
    assert call["run_id"] == run.id
    assert call["lease_expires_at"] == run.lease_expires_at == lease_deadline
    assert call["task_id"] == TASK_ID
    assert call["authorization_id"] == AUTHORIZATION_ID
    assert call["agent_id"] == AGENT_ID
    assert call["agent_version_id"] == AGENT_VERSION_ID


# --- B-T3: start confirmation guards -----------------------------------


async def test_b_t3_start_requires_bound_runtime_and_exact_lease_id() -> None:
    # runtime not bound yet
    session = FakeSession()
    runtime = _runtime()
    run = _run(status=RUN_STATUS_LEASED)  # runtime_id None
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(runtime)
    port = _port()
    service = _service(session, port)
    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(connection, _started_frame(run))
    assert excinfo.value.status_code == 409
    assert port.assert_calls == []

    # stale lease_id
    session = FakeSession()
    run = _leased_run(runtime)
    session.objects[(Run, run.id)] = run
    service = _service(session, port)
    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(
            connection, _started_frame(run, lease_id="lease-old", use_run_lease=False)
        )
    assert excinfo.value.status_code == 409
    assert port.assert_calls == []
    assert run.status == RUN_STATUS_LEASED

    # missing lease_id
    with pytest.raises(AppError):
        await service.handle_run_frame(
            connection, {"type": "run.started", "payload": {"run_id": run.id}}
        )
    assert port.assert_calls == []
    assert run.status == RUN_STATUS_LEASED


async def test_b_t3_wrong_runtime_on_start_is_still_a_gateway_error() -> None:
    session = FakeSession()
    run = _leased_run(_runtime())  # bound to someone else's runtime
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(_runtime())
    port = _port()
    service = _service(session, port)

    with pytest.raises(GatewayError, match="another runtime"):
        await service.handle_run_frame(connection, _started_frame(run))
    assert port.assert_calls == []


async def test_b_t3_duplicate_start_consumes_once_and_terminal_replay_is_ignored() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _leased_run(runtime)
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(runtime)
    consumed_at = datetime.now(UTC)
    port = _port(consumed_at=consumed_at)
    service = _service(session, port)

    assert await service.handle_run_frame(connection, _started_frame(run)) is True
    assert run.status == RUN_STATUS_RUNNING
    assert run.started_at == consumed_at

    # Replay of the same start: idempotent no-op, no second consume.
    assert await service.handle_run_frame(connection, _started_frame(run)) is False
    assert len(port.run_started_calls) == 1
    assert run.started_at == consumed_at

    # A terminal run never resurrects and never calls the port.
    terminal = _leased_run(runtime, status=RUN_STATUS_CANCELLED)
    session.objects[(Run, terminal.id)] = terminal
    before = len(port.assert_calls)
    assert await service.handle_run_frame(connection, _started_frame(terminal)) is False
    assert terminal.status == RUN_STATUS_CANCELLED
    assert len(port.assert_calls) == before


async def test_b_t3_run_changed_under_lock_refuses_start() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _leased_run(runtime)
    session.objects[(Run, run.id)] = run

    class MutatingPort(FakeWorkerAuthorizationPort):
        async def assert_authorization_startable(
            self, _session: Any, **kwargs: Any
        ) -> AuthorizationSnapshot:
            snapshot = await super().assert_authorization_startable(_session, **kwargs)
            run.status = RUN_STATUS_CANCELLED  # races in between the lock reads
            return snapshot

    port = MutatingPort()
    connection, _ = _connection(runtime)
    service = _service(session, port)

    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(connection, _started_frame(run))

    assert excinfo.value.code == "state_conflict"
    assert port.run_started_calls == []
    assert run.started_at is None


async def test_b_t3_events_cannot_advance_unstarted_or_terminal_workers() -> None:
    session = FakeSession()
    runtime = _runtime()
    run = _leased_run(runtime)
    session.objects[(Run, run.id)] = run
    connection, _ = _connection(runtime)
    service = _service(session)

    for frame in (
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
        {
            "type": "run.completed",
            "payload": {
                "run_id": run.id,
                "seq": 1,
                "type": "completed",
                "occurred_at": "2026-12-31T10:00:00Z",
                "data": {},
            },
        },
    ):
        with pytest.raises(AppError) as excinfo:
            await service.handle_run_frame(connection, frame)
        assert excinfo.value.status_code == 409
        assert run.status == RUN_STATUS_LEASED
    assert not any(isinstance(o, RunEvent) for o in session.added)
    assert session.objects.get((RunEvent, (run.id, 1))) is None

    # Terminal runs are immutable against late frames.
    terminal = _run(status=RUN_STATUS_CANCELLED)
    terminal.runtime_id = runtime.id
    session.objects[(Run, terminal.id)] = terminal
    late = {
        "type": "run.completed",
        "payload": {
            "run_id": terminal.id,
            "seq": 1,
            "type": "completed",
            "occurred_at": "2026-12-31T10:00:00Z",
            "data": {},
        },
    }
    assert await service.handle_run_frame(connection, late) is False
    assert terminal.status == RUN_STATUS_CANCELLED


async def test_b_t3_redispatch_mints_new_lease_and_old_lease_cannot_start() -> None:
    session = FakeSession()
    run = _run()
    session.objects[(Run, run.id)] = run
    runtime = _runtime()
    connection, _ = _connection(runtime)
    port = _port()
    service = _service(session, port)

    first = await service.dispatch_run_lease(connection, run_id=run.id)
    old_lease = first["payload"]["lease_id"]

    # C's run.lease_requeued returns the same Run to queued before re-dispatch.
    run.status = RUN_STATUS_QUEUED
    second = await service.dispatch_run_lease(connection, run_id=run.id)
    new_lease = second["payload"]["lease_id"]
    assert new_lease != old_lease
    assert run.lease_id == new_lease

    # The old lease cannot start the new dispatch.
    with pytest.raises(AppError) as excinfo:
        await service.handle_run_frame(
            connection, _started_frame(run, lease_id=old_lease, use_run_lease=False)
        )
    assert excinfo.value.code == "state_conflict"
    assert run.status == RUN_STATUS_LEASED
    assert port.run_started_calls == []

    assert await service.handle_run_frame(connection, _started_frame(run)) is True
    assert run.status == RUN_STATUS_RUNNING


async def test_b_t3_non_queued_worker_is_not_released_again() -> None:
    for status in (RUN_STATUS_LEASED, RUN_STATUS_RUNNING):
        session = FakeSession()
        run = _run(status=status)
        session.objects[(Run, run.id)] = run
        connection, sent = _connection(_runtime())
        port = _port()
        service = _service(session, port)

        with pytest.raises(AppError) as excinfo:
            await service.dispatch_run_lease(connection, run_id=run.id)

        assert excinfo.value.code == "state_conflict"
        assert port.assert_calls == []
        assert sent == []
        assert run.status == status


async def test_b_t3_invalid_snapshot_fails_closed_with_503() -> None:
    for overrides in (
        {"authorization_id": str(uuid4())},
        {"expires_at": datetime.now(UTC).replace(tzinfo=None)},
    ):
        session = FakeSession()
        run = _run()
        session.objects[(Run, run.id)] = run
        connection, _ = _connection(_runtime())
        service = _service(session, _port(snapshot_overrides=overrides))

        with pytest.raises(AppError) as excinfo:
            await service.dispatch_run_lease(connection, run_id=run.id)

        assert excinfo.value.code == "dependency_unavailable"
        assert excinfo.value.status_code == 503
        assert run.status == RUN_STATUS_QUEUED
