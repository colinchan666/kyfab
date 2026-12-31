"""B-19 agent-slice mock behavior and fake gateway adapter tests."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from mock_server import create_mock_app
from test_mock_server import _auth, _login

PROTOCOL_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = PROTOCOL_ROOT / "generated" / "json-schema"

ENTERPRISE_ID = "0193f60f-0600-73ba-8dba-25e5d557e71d"
PROJECT_ID = "0193f60f-0600-7100-8000-000000000001"
USER_ID = "0193f60f-0600-782e-a20d-ac88d8caede3"
RUN_ID_RUNNING = "0193f60f-0600-7800-8000-000000000001"
RUN_ID_WAITING = "0193f60f-0600-7800-8000-000000000002"
TOOL_APPROVAL_ID = "0193f60f-0600-7900-8000-000000000001"
MANAGER_BINDING_ID = "0193f60f-0600-7300-8000-000000000001"
WORKER_AGENT_ID = "0193f60f-0600-7200-8000-000000000003"
WORKER_AGENT_VERSION_ID = "0193f60f-0600-7200-8000-000000000004"


def _schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


def _assert_matches(name: str, value: Any) -> None:
    Draft202012Validator(_schema(name)).validate(value)


def _create_agent(client: TestClient, headers: dict[str, str], key: str, name: str) -> dict:
    created = client.post(
        "/api/v1/agents",
        headers={**headers, "Idempotency-Key": key},
        json={
            "name": name,
            "description": "Mock-created agent",
            "first_version": {
                "runtime_id": "0193f60f-0600-7700-8000-000000000001",
                "instructions": "Do the work.",
                "skills": ["backend"],
                "model_ref": "dsh-agent/std",
                "dsh_version": "0.3.0-rc.4",
            },
        },
    )
    assert created.status_code == 201, created.text
    _assert_matches("AgentDetail", created.json())
    return created.json()


def test_mock_b_agents_and_immutable_versions() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = _auth(tokens, "b-agent-1")

        # Ada owns only the fixture manager agent; Grace owns the worker.
        listed = client.get("/api/v1/agents", headers=headers)
        assert listed.status_code == 200, listed.text
        _assert_matches("AgentListResponse", listed.json())
        assert [item["id"] for item in listed.json()["items"]] == [
            "0193f60f-0600-7200-8000-000000000001"
        ]

        agent = _create_agent(client, headers, "b-agent-create-1", "Patch Pilot")
        assert agent["versions"][0]["version_no"] == 1
        assert agent["latest_version_id"] == agent["versions"][0]["id"]

        appended = client.post(
            f"/api/v1/agents/{agent['id']}/versions",
            headers={**headers, "Idempotency-Key": "b-agent-version-1"},
            json={
                "runtime_id": "0193f60f-0600-7700-8000-000000000001",
                "instructions": "Do the work, faster.",
                "skills": ["backend", "testing"],
                "model_ref": "dsh-agent/std",
                "dsh_version": "0.3.0-rc.4",
            },
        )
        assert appended.status_code == 201, appended.text
        _assert_matches("AgentVersion", appended.json())
        assert appended.json()["version_no"] == 2

        detail = client.get(f"/api/v1/agents/{agent['id']}", headers=headers)
        assert detail.status_code == 200
        _assert_matches("AgentDetail", detail.json())
        assert [version["version_no"] for version in detail.json()["versions"]] == [1, 2]
        assert detail.json()["latest_version_id"] == appended.json()["id"]

        # Grace's worker agent is visible only to its owner.
        foreign = client.get(f"/api/v1/agents/{WORKER_AGENT_ID}", headers=headers)
        assert foreign.status_code == 403

        # create -> append version leaves the agent at state_version 2.
        assert agent["state_version"] == 1

        paused = client.patch(
            f"/api/v1/agents/{agent['id']}",
            headers={**headers, "Idempotency-Key": "b-agent-pause-1"},
            json={"expected_version": 2, "status": "paused"},
        )
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        assert paused.json()["state_version"] == 3

        # Stale expected_version is rejected with 409 state_conflict.
        stale = client.patch(
            f"/api/v1/agents/{agent['id']}",
            headers={**headers, "Idempotency-Key": "b-agent-stale-1"},
            json={"expected_version": 2, "name": "Stale Name"},
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "state_conflict"

        archived = client.patch(
            f"/api/v1/agents/{agent['id']}",
            headers={**headers, "Idempotency-Key": "b-agent-archive-1"},
            json={"expected_version": 3, "status": "archived"},
        )
        assert archived.status_code == 200
        assert archived.json()["status"] == "archived"

        # Idempotent replay of the archive call returns the same body.
        archived_replay = client.patch(
            f"/api/v1/agents/{agent['id']}",
            headers={**headers, "Idempotency-Key": "b-agent-archive-1"},
            json={"expected_version": 3, "status": "archived"},
        )
        assert archived_replay.status_code == 200
        assert archived_replay.json() == archived.json()

        # Idempotency-Key is required on write operations (mapped to
        # 400 validation_failed per the mock error convention).
        bare_headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        missing_key = client.patch(
            f"/api/v1/agents/{agent['id']}",
            headers=bare_headers,
            json={"expected_version": 4, "name": "No Key"},
        )
        assert missing_key.status_code == 400
        assert missing_key.json()["error"]["code"] == "validation_failed"

        # Archived is terminal for both updates and versions.
        assert (
            client.patch(
                f"/api/v1/agents/{agent['id']}",
                headers={**headers, "Idempotency-Key": "b-agent-zombie-1"},
                json={"expected_version": 4, "name": "zombie"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/v1/agents/{agent['id']}/versions",
                headers={**headers, "Idempotency-Key": "b-agent-version-2"},
                json={
                    "runtime_id": "0193f60f-0600-7700-8000-000000000001",
                    "instructions": "nope",
                    "skills": [],
                    "model_ref": "dsh-agent/std",
                    "dsh_version": "0.3.0-rc.4",
                },
            ).status_code
            == 409
        )

        runtimes = client.get(f"/api/v1/enterprises/{ENTERPRISE_ID}/runtimes", headers=headers)
        assert runtimes.status_code == 200
        _assert_matches("RuntimeListResponse", runtimes.json())
        assert runtimes.json()["items"][0]["dsh_version"] == "0.3.0-rc.4"


def test_mock_b_directory_bindings_and_manager_replacement() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = _auth(tokens, "b-bind-1")

        directory = client.get(f"/api/v1/projects/{PROJECT_ID}/agents", headers=headers)
        assert directory.status_code == 200, directory.text
        _assert_matches("ProjectAgentDirectoryResponse", directory.json())
        entries = directory.json()["items"]
        assert [entry["entry_type"] for entry in entries] == [
            "manager",
            "worker",
            "human",
            "human",
        ]
        assert entries[0]["binding"]["role"] == "manager"
        assert entries[1]["binding"]["id"] == "0193f60f-0600-7300-8000-000000000002"

        # Joining someone else's agent is forbidden.
        foreign_join = client.post(
            f"/api/v1/projects/{PROJECT_ID}/agents",
            headers={**headers, "Idempotency-Key": "b-join-foreign"},
            json={"agent_id": WORKER_AGENT_ID, "agent_version_id": WORKER_AGENT_VERSION_ID},
        )
        assert foreign_join.status_code == 403

        agent = _create_agent(client, headers, "b-bind-create-agent", "Directory Joiner")
        joined = client.post(
            f"/api/v1/projects/{PROJECT_ID}/agents",
            headers={**headers, "Idempotency-Key": "b-join-1"},
            json={
                "agent_id": agent["id"],
                "agent_version_id": agent["versions"][0]["id"],
                "subscriptions": ["backend"],
            },
        )
        assert joined.status_code == 201, joined.text
        _assert_matches("ProjectAgentBinding", joined.json())
        assert joined.json()["role"] == "worker"
        assert joined.json()["auto_accept"] is False

        duplicate = client.post(
            f"/api/v1/projects/{PROJECT_ID}/agents",
            headers={**headers, "Idempotency-Key": "b-join-2"},
            json={"agent_id": agent["id"], "agent_version_id": agent["versions"][0]["id"]},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "agent_already_bound"

        binding_id = joined.json()["id"]
        patched = client.patch(
            f"/api/v1/projects/{PROJECT_ID}/agents/{binding_id}",
            headers={**headers, "Idempotency-Key": "b-binding-update-1"},
            json={
                "expected_version": 1,
                "auto_accept": True,
                "max_concurrent_runs": 3,
                "status": "paused",
            },
        )
        assert patched.status_code == 200
        assert patched.json()["auto_accept"] is True
        assert patched.json()["max_concurrent_runs"] == 3
        assert patched.json()["status"] == "paused"
        assert patched.json()["state_version"] == 2

        # Stale expected_version is rejected with 409 state_conflict.
        stale_binding = client.patch(
            f"/api/v1/projects/{PROJECT_ID}/agents/{binding_id}",
            headers={**headers, "Idempotency-Key": "b-binding-update-stale"},
            json={"expected_version": 1, "auto_accept": False},
        )
        assert stale_binding.status_code == 409
        assert stale_binding.json()["error"]["code"] == "state_conflict"

        # Manager bindings can never be paused here.
        manager_pause = client.patch(
            f"/api/v1/projects/{PROJECT_ID}/agents/{MANAGER_BINDING_ID}",
            headers={**headers, "Idempotency-Key": "b-binding-manager-pause"},
            json={"expected_version": 1, "status": "paused"},
        )
        assert manager_pause.status_code == 409

        # Manager bindings can never be removed directly.
        manager_remove = client.delete(
            f"/api/v1/projects/{PROJECT_ID}/agents/{MANAGER_BINDING_ID}",
            headers={**headers, "Idempotency-Key": "b-binding-manager-remove"},
            params={"expected_version": 1},
        )
        assert manager_remove.status_code == 409

        # Idempotency-Key is required on binding writes (mapped to
        # 400 validation_failed per the mock error convention).
        bare_headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        missing_key = client.patch(
            f"/api/v1/projects/{PROJECT_ID}/agents/{binding_id}",
            headers=bare_headers,
            json={"expected_version": 2, "auto_accept": False},
        )
        assert missing_key.status_code == 400
        assert missing_key.json()["error"]["code"] == "validation_failed"

        removed = client.delete(
            f"/api/v1/projects/{PROJECT_ID}/agents/{binding_id}",
            headers={**headers, "Idempotency-Key": "b-binding-remove-1"},
            params={"expected_version": 2},
        )
        assert removed.status_code == 204

        # DELETE replays idempotently with 204 and no state change.
        removed_replay = client.delete(
            f"/api/v1/projects/{PROJECT_ID}/agents/{binding_id}",
            headers={**headers, "Idempotency-Key": "b-binding-remove-1"},
            params={"expected_version": 2},
        )
        assert removed_replay.status_code == 204
        state = client.app.state.mock_state
        removed_binding = next(b for b in state.agent_bindings if b["id"] == binding_id)
        assert removed_binding["state_version"] == 3

        replaced = client.put(
            f"/api/v1/projects/{PROJECT_ID}/manager-agent",
            headers={**headers, "Idempotency-Key": "b-replace-1"},
            json={"agent_id": agent["id"], "agent_version_id": agent["versions"][0]["id"]},
        )
        assert replaced.status_code == 200, replaced.text
        _assert_matches("ProjectAgentBinding", replaced.json())
        assert replaced.json()["role"] == "manager"
        assert replaced.json()["status"] == "active"

        # The old manager is retired and exactly one active manager remains.
        directory = client.get(f"/api/v1/projects/{PROJECT_ID}/agents", headers=headers)
        managers = [
            entry
            for entry in directory.json()["items"]
            if entry["entry_type"] == "manager" and entry["binding"]["status"] == "active"
        ]
        assert len(managers) == 1
        assert managers[0]["binding"]["id"] == replaced.json()["id"]


def test_mock_b_run_reads_event_stream_and_cancel() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = _auth(tokens, "b-run-1")

        run = client.get(f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_RUNNING}", headers=headers)
        assert run.status_code == 200, run.text
        _assert_matches("Run", run.json())
        assert run.json()["status"] == "running"
        assert run.json()["kind"] == "worker"
        assert run.json()["task_id"] is not None
        assert run.json()["authorization_id"] is not None

        missing = client.get(
            f"/api/v1/projects/{PROJECT_ID}/runs/00000000-0000-4000-8000-000000000000",
            headers=headers,
        )
        assert missing.status_code == 404

        events = client.get(
            f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_WAITING}/events", headers=headers
        )
        assert events.status_code == 200, events.text
        _assert_matches("RunEventListResponse", events.json())
        assert [item["seq"] for item in events.json()["items"]] == [1, 2, 3, 4, 5, 6, 7]

        resumed_stream = client.get(
            f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_WAITING}/events",
            headers=headers,
            params={"after_seq": 3},
        )
        assert [item["seq"] for item in resumed_stream.json()["items"]] == [4, 5, 6, 7]

        run_before = client.get(
            f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_RUNNING}", headers=headers
        )
        assert run_before.json()["state_version"] == 1

        cancelled = client.post(
            f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_RUNNING}/cancel",
            headers={**headers, "Idempotency-Key": "b-cancel-1"},
            json={"expected_version": 1, "reason": "Owner stopped the run"},
        )
        assert cancelled.status_code == 200, cancelled.text
        _assert_matches("Run", cancelled.json())
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["ended_at"] is not None
        assert cancelled.json()["state_version"] == 2

        # Terminal runs cannot be cancelled again.
        assert (
            client.post(
                f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_RUNNING}/cancel",
                headers={**headers, "Idempotency-Key": "b-cancel-2"},
                json={"expected_version": 2, "reason": "again"},
            ).status_code
            == 409
        )

        # Stale expected_version is rejected even on a live run.
        assert (
            client.post(
                f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_WAITING}/cancel",
                headers={**headers, "Idempotency-Key": "b-cancel-stale"},
                json={"expected_version": 99, "reason": "stale"},
            ).status_code
            == 409
        )

        # The cancel lands on the run event stream and the domain stream.
        events = client.get(
            f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_RUNNING}/events", headers=headers
        )
        assert events.json()["items"][-1]["data"]["status"] == "cancelled"
        assert client.app.state.mock_state.domain_events[-1]["type"] == "run.cancelled"


def test_mock_b_tool_approval_decision_resumes_run() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = _auth(tokens, "b-approval-1")

        decided = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tool-approvals/{TOOL_APPROVAL_ID}/decision",
            headers={**headers, "Idempotency-Key": "b-decision-1"},
            json={
                "decision": "approve",
                "expected_version": 1,
                "reason": "Safe test command",
            },
        )
        assert decided.status_code == 200, decided.text
        _assert_matches("ToolApprovalDecisionResponse", decided.json())
        assert decided.json()["approval"]["status"] == "approved"
        assert decided.json()["approval"]["decided_by_user_id"] == USER_ID
        assert decided.json()["approval"]["state_version"] == 2
        # No pending approvals remain, so the run resumes to running.
        assert decided.json()["run"]["status"] == "running"

        # Replay returns the recorded decision instead of a conflict.
        replayed = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tool-approvals/{TOOL_APPROVAL_ID}/decision",
            headers={**headers, "Idempotency-Key": "b-decision-1"},
            json={
                "decision": "approve",
                "expected_version": 1,
                "reason": "Safe test command",
            },
        )
        assert replayed.status_code == 200
        assert replayed.json() == decided.json()

        assert (
            client.post(
                f"/api/v1/projects/{PROJECT_ID}/tool-approvals/{TOOL_APPROVAL_ID}/decision",
                headers={**headers, "Idempotency-Key": "b-decision-2"},
                json={"decision": "reject", "expected_version": 2},
            ).status_code
            == 409
        )


def test_mock_b_run_cancel_cancels_pending_approval() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = _auth(tokens, "b-approval-2")

        cancelled = client.post(
            f"/api/v1/projects/{PROJECT_ID}/runs/{RUN_ID_WAITING}/cancel",
            headers={**headers, "Idempotency-Key": "b-cancel-3"},
            json={"expected_version": 1, "reason": "Abort before deciding"},
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        state = client.app.state.mock_state
        approval = next(item for item in state.tool_approvals if item["id"] == TOOL_APPROVAL_ID)
        assert approval["status"] == "cancelled"
        assert approval["state_version"] == 2

        # A cancelled approval can no longer be decided.
        assert (
            client.post(
                f"/api/v1/projects/{PROJECT_ID}/tool-approvals/{TOOL_APPROVAL_ID}/decision",
                headers={**headers, "Idempotency-Key": "b-decision-3"},
                json={"decision": "approve", "expected_version": 2},
            ).status_code
            == 409
        )


def test_mock_b_run_policy_table_matches_state_machine_doc() -> None:
    from mock_server import RUN_EVENT_ALLOWED_FROM, RUN_EVENT_TARGET_STATE

    assert RUN_EVENT_TARGET_STATE == {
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
    # Terminal statuses never return to non-terminal.
    for terminal in ("completed", "failed", "cancelled", "lost"):
        for allowed in RUN_EVENT_ALLOWED_FROM.values():
            assert terminal not in allowed


@pytest.fixture()
def frame_validator() -> Draft202012Validator:
    return Draft202012Validator(_schema("GatewayFrame"))


def _worker_frame(name: str) -> dict:
    path = PROTOCOL_ROOT / f"contracts/fixtures/agent/gateway-frame-run-{name}.json"
    return json.loads(path.read_text())


@pytest.mark.parametrize("advertise,echo", [(False, False), (True, False), (False, True)])
def test_worker_cannot_start_without_negotiation(advertise, echo, frame_validator) -> None:
    import fake_agent_node

    capabilities = ["worker_start_v1"] if advertise else []
    node = fake_agent_node.FakeAgentNode("fake-node", "0.3.0-rc.4", capabilities)
    welcome = node.welcome(
        _worker_frame("start-granted")["payload"]["runtime_id"], worker_start_v1=echo
    )
    assert "worker_start_v1" not in welcome["payload"]
    now = datetime(2026, 12, 18, 8, 49, tzinfo=UTC)
    with pytest.raises(ValueError, match="not negotiated"):
        node.request_start(_worker_frame("lease"), now=now)
    scheduler = fake_agent_node.run_lease_frame(RUN_ID_RUNNING, None, kind="scheduler")
    frame_validator.validate(scheduler)
    frame_validator.validate(node.run_started(scheduler, now=now))


@pytest.fixture
def prepared_worker():
    import fake_agent_node

    lease = _worker_frame("lease")
    grant = _worker_frame("start-granted")
    now = datetime.fromisoformat(grant["payload"]["grant_expires_at"]) - timedelta(seconds=1)
    node = fake_agent_node.FakeAgentNode("fake-node", "0.3.0-rc.4", ["worker_start_v1"])
    node.welcome(grant["payload"]["runtime_id"], worker_start_v1=True)
    request = node.request_start(lease, now=now)
    grant["correlation_id"] = request["message_id"]
    return node, lease, grant, now


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("runtime_id", ENTERPRISE_ID),
        ("run_id", RUN_ID_RUNNING),
        ("lease_id", "old"),
        ("grant_expires_at", "2026-12-18T08:50:01Z"),
        ("correlation_id", "other-request"),
    ],
)
def test_worker_rejects_mismatched_grant(prepared_worker, key, value) -> None:
    node, lease, grant, now = prepared_worker
    target = grant if key == "correlation_id" else grant["payload"]
    target[key] = value
    with pytest.raises(ValueError):
        node.receive_start_decision(grant, now=now)
    with pytest.raises(ValueError, match="no matching grant"):
        node.run_started(lease, now=now)
    assert not node.event_seqs


def test_denial_ends_preparation_and_rejects_late_grant(prepared_worker) -> None:
    node, lease, grant, now = prepared_worker
    denial = _worker_frame("start-denied")
    denial["correlation_id"] = grant["correlation_id"]
    assert node.receive_start_decision(denial, now=now) is None
    with pytest.raises(ValueError, match="no pending"):
        node.receive_start_decision(grant, now=now)
    with pytest.raises(ValueError, match="no longer startable"):
        node.request_start(lease, now=now)
    assert not node.event_seqs


@pytest.mark.parametrize("after_ack", [False, True])
@pytest.mark.parametrize("interruption", ["deadline", "reconnect", "cancel"])
def test_worker_start_interrupted_before_execution(
    prepared_worker, after_ack, interruption
) -> None:
    node, lease, grant, now = prepared_worker
    if after_ack:
        node.receive_start_decision(grant, now=now)
    if interruption == "deadline":
        now += timedelta(seconds=1)
    elif interruption == "cancel":
        node.cancel_preparation(RUN_ID_WAITING)
    else:
        node.welcome(node.runtime_id, worker_start_v1=True)
    if not after_ack:
        with pytest.raises(ValueError):
            node.receive_start_decision(grant, now=now)
    with pytest.raises(ValueError):
        node.request_start(lease, now=now)
    with pytest.raises(ValueError):
        node.run_started(lease, now=now)
    assert not node.event_seqs


def test_worker_rejects_conflicting_grant_replay(prepared_worker) -> None:
    node, lease, grant, now = prepared_worker
    node.receive_start_decision(grant, now=now)
    grant["payload"]["lease_id"] = "modified"
    with pytest.raises(ValueError, match="conflicting"):
        node.receive_start_decision(grant, now=now)
    assert not node.event_seqs
    assert node.run_started(lease, now=now)["payload"]["lease_id"] == lease["payload"]["lease_id"]


def test_fake_agent_node_emits_schema_valid_frames(frame_validator: Draft202012Validator) -> None:
    import fake_agent_node

    node = fake_agent_node.FakeAgentNode(
        node_name="fake-node",
        dsh_version="0.3.0-rc.4",
        capabilities=["shell", "git", "worker_start_v1"],
    )
    hello = node.hello()
    assert hello["type"] == "node.hello"
    frame_validator.validate(hello)

    welcome = node.welcome(runtime_id="0193f60f-0600-7700-8000-000000000001", worker_start_v1=True)
    frame_validator.validate(welcome)
    frame_validator.validate(node.heartbeat(runtime_id=welcome["payload"]["runtime_id"]))

    lease = _worker_frame("lease")
    frame_validator.validate(lease)
    now = datetime.fromisoformat(lease["payload"]["lease_expires_at"]) - timedelta(seconds=10)
    frame_validator.validate(node.ack(lease["command_id"]))
    request = node.request_start(lease, now=now)
    frame_validator.validate(request)
    assert node.request_start(lease, now=now) == request
    assert request["correlation_id"] == lease["command_id"]
    with pytest.raises(ValueError, match="no matching grant"):
        node.run_started(lease, now=now)
    grant = _worker_frame("start-granted")
    grant["correlation_id"] = request["message_id"]
    frame_validator.validate(grant)
    ack = node.receive_start_decision(grant, now=now)
    frame_validator.validate(ack)
    assert ack == node.receive_start_decision(grant, now=now)
    assert not node.event_seqs
    started = node.run_started(lease, now=now)
    assert started["correlation_id"] == grant["command_id"]
    assert node.run_started(lease, now=now + timedelta(minutes=1)) == started
    frame_validator.validate(started)

    event = node.run_event(
        run_id=RUN_ID_WAITING,
        lease_id=lease["payload"]["lease_id"],
        event_type="message",
        data={"summary": "thinking"},
    )
    frame_validator.validate(event)
    assert event["payload"]["seq"] == 1

    event2 = node.run_event(
        run_id=RUN_ID_WAITING,
        lease_id=lease["payload"]["lease_id"],
        event_type="tool.result",
        data={"call_id": "call-fake-1", "summary": "done"},
    )
    assert event2["payload"]["seq"] == 2

    completed = node.run_completed(
        run_id=RUN_ID_WAITING,
        lease_id=lease["payload"]["lease_id"],
        summary="finished",
        artifact_refs=[],
    )
    frame_validator.validate(completed)


@pytest.mark.parametrize(
    "field,error_code", [("authorization_id", "missing_authorization"), ("task_id", "missing_task")]
)
def test_fake_agent_node_rejects_incomplete_worker_lease(
    field, error_code, frame_validator
) -> None:
    import fake_agent_node

    lease = _worker_frame("lease")
    lease["payload"][field] = None
    decision = fake_agent_node.FakeAgentNode.check_lease(lease)
    assert decision is not None
    frame_validator.validate(decision)
    assert decision["type"] == "command.ack"
    assert decision["payload"]["status"] == "rejected"
    assert decision["payload"]["error_code"] == error_code


def test_fake_agent_node_acks_commands_idempotently(frame_validator) -> None:
    import fake_agent_node

    node = fake_agent_node.FakeAgentNode(node_name="fake-node", dsh_version="0.3.0-rc.4")
    lease = fake_agent_node.run_lease_frame(
        run_id=RUN_ID_WAITING,
        authorization_id="0193f60f-0600-7600-8000-000000000002",
        task_id="0193f60f-0600-7400-8000-000000000001",
    )
    frame_validator.validate(lease)
    command_id = lease["command_id"]
    first = node.ack(command_id)
    assert first["payload"]["status"] == "ok"
    duplicate = node.ack(command_id)
    assert duplicate == first
    # The node executed the command exactly once.
    assert node.commands_executed == 1
