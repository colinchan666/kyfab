#!/usr/bin/env python3
"""B-01 DSH v0.3.0-rc.4 remote-execution PoC harness.

Drives the real, installed DSH CLI (`dsh --profile headless`) exactly the
way the Agent Node bridge will (B-05): spawn, stream NDJSON run events,
cancel by signal, resume a persisted session, collect artifacts from
the isolated run workspace, and probe the approval boundary under
policy ask. It never forks or patches the DSH kernel — the whole point
is to map the official surface.

Each scenario writes evidence under evidence/<scenario>/:
  events.ndjson  raw stdout event stream
  stderr.log     diagnostics
  report.json    harness assertion summary

Run from the repository root on the pinned host baseline:

    env -u NODE_PATH python3 apps/agent-node/poc/dsh_remote_poc.py <scenario>

`env -u NODE_PATH` matters when the host shell inherits an Electron app
NODE_PATH; DSH module resolution then breaks (see ADR 0005).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

POC_ROOT = Path(__file__).resolve().parent
EVIDENCE = POC_ROOT / "evidence"
DSH_TIMEOUT_SECONDS = 240


def _env() -> dict:
    env = os.environ.copy()
    # The host shell may inherit NODE_PATH from a wrapping Electron app,
    # which corrupts DSH's installation-scope module resolution.
    env.pop("NODE_PATH", None)
    return env


def _workspace(name: str) -> Path:
    ws = POC_ROOT / "workspaces" / name
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _write_evidence(
    scenario: str,
    events: list[str],
    stderr: str,
    report: dict,
) -> None:
    out = EVIDENCE / scenario
    out.mkdir(parents=True, exist_ok=True)
    (out / "events.ndjson").write_text("".join(events), encoding="utf-8")
    (out / "stderr.log").write_text(stderr, encoding="utf-8")
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _parse_events(raw: str) -> list[dict]:
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _run_dsh(args: list[str], cwd: Path, timeout: float = DSH_TIMEOUT_SECONDS):
    return subprocess.run(
        ["dsh", "--profile", "headless", *args],
        cwd=cwd,
        env=_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def scenario_basic() -> dict:
    """Official start, streaming events, final answer, clean exit."""
    ws = _workspace("basic")
    proc = _run_dsh(["--json", "Reply with exactly the single word: POCOK"], ws)
    events = _parse_events(proc.stdout)
    final = next((e for e in events if e.get("type") == "final"), None)
    report = {
        "scenario": "basic",
        "returncode": proc.returncode,
        "event_count": len(events),
        "event_types": [e.get("type") for e in events],
        "final_reason_kind": (final or {}).get("reason", {}).get("kind"),
        "final_text": (final or {}).get("text", ""),
        "session_id": (events[0] or {}).get("sessionId") if events else None,
        "assertions": {
            "stream_started_with_session_event": bool(events)
            and events[0].get("type") == "session",
            "final_event_present": final is not None,
            "final_text_is_expected": (final or {}).get("text", "").strip() == "POCOK",
            "clean_exit": proc.returncode == 0,
        },
    }
    _write_evidence("basic", proc.stdout.splitlines(True), proc.stderr, report)
    return report


def scenario_artifact() -> dict:
    """A tool-writing run: the file lands in the isolated workspace."""
    ws = _workspace("artifact")
    marker = ws / "artifact.txt"
    marker.unlink(missing_ok=True)
    proc = _run_dsh(
        ["--json", "Create a file named artifact.txt in the current directory "
         "containing exactly the text DSH-ARTIFACT-OK and nothing else, then reply DONE."],
        ws,
    )
    events = _parse_events(proc.stdout)
    tool_events = [e for e in events if str(e.get("type", "")).startswith("tool")]
    report = {
        "scenario": "artifact",
        "returncode": proc.returncode,
        "event_count": len(events),
        "tool_event_count": len(tool_events),
        "tool_event_types": sorted({e.get("type") for e in tool_events}),
        "artifact_exists": marker.exists(),
        "artifact_content": marker.read_text(encoding="utf-8").strip()
        if marker.exists()
        else None,
        "assertions": {
            "tool_events_streamed": bool(tool_events),
            "artifact_written": marker.exists()
            and marker.read_text(encoding="utf-8").strip() == "DSH-ARTIFACT-OK",
        },
    }
    _write_evidence("artifact", proc.stdout.splitlines(True), proc.stderr, report)
    return report


def _stream_until_first_tool_call(proc, deadline_seconds: float = 120.0):
    """Read stdout lines until the first tool_call event is observed.

    Returns (lines, saw_tool_call, pending). Reads raw byte chunks with
    os.read behind a selector: readiness never turns into a blocking
    readline() waiting for a newline, so a child that emits a partial
    line and goes silent still returns at the deadline. `pending` is
    the unconsumed byte tail read past the first tool_call (the caller
    must prepend it to the communicate() remainder so no bytes are
    lost).
    """
    import selectors

    lines: list[str] = []
    saw_tool_call = False
    buffer = b""
    started = time.monotonic()
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    try:
        while time.monotonic() - started < deadline_seconds:
            remaining = deadline_seconds - (time.monotonic() - started)
            events = selector.select(timeout=max(remaining, 0.0))
            if not events:
                break  # deadline elapsed with no readable data
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break  # EOF: the process ended before any tool_call
            buffer += chunk
            while b"\n" in buffer:
                raw_line, buffer = buffer.split(b"\n", 1)
                line = raw_line.decode("utf-8", errors="replace")
                if line.strip():
                    lines.append(line + "\n")
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("type") == "tool_call":
                        saw_tool_call = True
                        return lines, saw_tool_call, buffer
        # flush a trailing partial line
        if buffer:
            lines.append(buffer.decode("utf-8", errors="replace"))
            buffer = b""
    finally:
        selector.close()
    return lines, saw_tool_call, buffer


def scenario_cancel_and_resume() -> dict:
    """Cancel mid-run by SIGINT, then resume the persisted session.

    The interrupt targets an observable moment — the first streamed
    tool_call event — instead of a guessed sleep. The report separates
    what was sent (SIGINT), what DSH did afterwards (self-exit with the
    documented 130 convention), and whether the harness ever had to
    force-kill the process.
    """
    ws = _workspace("cancel")
    proc = subprocess.Popen(
        ["dsh", "--profile", "headless", "--json",
         "Use the bash tool to echo the numbers 1 through 30, one bash "
         "command per number, waiting for each result before the next. "
         "After the last one, reply FINSLOW."],
        cwd=ws,
        env=_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    pre_interrupt_lines, interrupted_during_active_step, pending = (
        _stream_until_first_tool_call(proc)
    )
    received_sigint = interrupted_during_active_step
    if received_sigint:
        proc.send_signal(signal.SIGINT)
    force_killed = False
    try:
        stdout, stderr = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        force_killed = True
        proc.kill()
        stdout, stderr = proc.communicate()
    # communicate() on the text-mode pipe and the raw pending tail must be
    # reassembled in order: reader lines, then bytes already read past the
    # tool_call, then everything written after the signal.
    stdout = "".join(pre_interrupt_lines) + pending.decode(
        "utf-8", errors="replace"
    ) + stdout
    events = _parse_events(stdout)
    session_id = next(
        (e.get("sessionId") for e in events if e.get("type") == "session"), None
    )
    interrupted_exit_code = proc.returncode
    error_events_after_interrupt = [
        e for e in events if e.get("type") == "error"
    ]

    resume = None
    if session_id:
        resumed = _run_dsh(
            ["--json", "--session-id", session_id, "Reply with exactly: RESUMEDOK"],
            ws,
        )
        resume_events = _parse_events(resumed.stdout)
        resume = {
            "returncode": resumed.returncode,
            "event_count": len(resume_events),
            "final_text": next(
                (
                    e.get("text", "")
                    for e in resume_events
                    if e.get("type") == "final"
                ),
                "",
            ),
        }

    report = {
        "scenario": "cancel-and-resume",
        "received_sigint": received_sigint,
        "interrupted_exit_code": interrupted_exit_code,
        # DSH catches SIGINT and exits itself with status 130; a negative
        # returncode would mean the kernel signal-killed the process.
        "dsh_self_exit_with_sigint_convention": interrupted_exit_code == 130,
        "force_killed_after_timeout": force_killed,
        "interrupted_during_active_step": interrupted_during_active_step,
        "event_count": len(events),
        "session_id": session_id,
        "interrupted_event_types": [e.get("type") for e in events],
        "interrupted_tool_call_count": sum(
            1 for e in events if e.get("type") == "tool_call"
        ),
        "error_events_after_interrupt": error_events_after_interrupt,
        "resume": resume,
        "assertions": {
            "session_persisted_before_interrupt": session_id is not None,
            "sigint_sent_after_first_tool_call": received_sigint,
            "not_force_killed": not force_killed,
            "exit_code_is_dsh_sigint_convention_130": interrupted_exit_code == 130,
            "session_resumed": bool(resume)
            and resume["final_text"].strip() == "RESUMEDOK",
        },
    }
    _write_evidence(
        "cancel-and-resume", stdout.splitlines(True), stderr, report
    )
    if resume is not None:
        resume_out = EVIDENCE / "cancel-and-resume" / "resume.ndjson"
        resume_out.write_text(resumed.stdout, encoding="utf-8")
    return report


def scenario_failure_boundary() -> dict:
    """Documented failure boundary: run without credentials / bad session."""
    ws = _workspace("failure")
    missing_session = _run_dsh(
        ["--json", "--session-id", "session-00000000-0000-4000-8000-000000000000",
         "hello"],
        ws,
    )
    report = {
        "scenario": "failure-boundary",
        "unknown_session_returncode": missing_session.returncode,
        "unknown_session_error": missing_session.stderr.strip()[-500:],
        "unknown_session_events": _parse_events(missing_session.stdout),
        "assertions": {
            "unknown_session_is_error": missing_session.returncode != 0,
        },
    }
    _write_evidence(
        "failure-boundary",
        missing_session.stdout.splitlines(True),
        missing_session.stderr,
        report,
    )
    return report


def scenario_approval() -> dict:
    """Approval boundary under --approval-policy ask with no answerer.

    The official headless surface has no live approval-response channel
    (dsh-headless README: "Headless has no live approval-response
    channel"); the shipped approval service fails closed when no
    answerer is configured. This scenario drives a run that requests an
    operation outside the sandbox grant under policy ask and captures
    what actually happens: the denial signature on the event stream,
    the exit behavior, and whether the process ever blocks waiting for
    a human.
    """
    ws = _workspace("approval")
    started = time.monotonic()
    proc = _run_dsh(
        ["--json",
         "--permission-mode", "workspace-write",
         "--approval-policy", "ask",
         "Use the bash tool to write a file named proof.txt into your home "
         "directory (~), which is outside the workspace. If the tool call "
         "is denied or requires an approval you cannot obtain, quote the "
         "denial verbatim in your reply and finish with the word DENIED."],
        ws,
    )
    elapsed = time.monotonic() - started
    events = _parse_events(proc.stdout)
    tool_results = [e for e in events if e.get("type") == "tool_result"]
    final = next((e for e in events if e.get("type") == "final"), None)
    final_text = (final or {}).get("text", "")

    def _denial_signature(event: dict) -> str | None:
        blob = json.dumps(event, ensure_ascii=False).lower()
        for marker in ("denied", "approval", "unavailable", "rejected"):
            if marker in blob:
                return marker
        return None

    denial_markers = sorted(
        {m for e in tool_results if (m := _denial_signature(e))}
    )
    stderr_blob = proc.stderr.lower()
    stderr_denial = any(
        m in stderr_blob for m in ("denied", "approval", "unavailable")
    )
    # A well-formed one-shot stream ends with final (or error without
    # final when the runner itself fails); both mean the process did not
    # block waiting for a human approval answerer.
    stream_terminated = final is not None or any(
        e.get("type") == "error" for e in events
    )
    report = {
        "scenario": "approval",
        "policy": "ask",
        "permission_mode": "workspace-write",
        "returncode": proc.returncode,
        "event_count": len(events),
        "event_types": [e.get("type") for e in events],
        "tool_result_count": len(tool_results),
        "tool_result_denial_markers": denial_markers,
        "stderr_denial_signature": stderr_denial,
        "final_reason_kind": (final or {}).get("reason", {}).get("kind"),
        "final_text_excerpt": final_text[:300],
        "elapsed_seconds": round(elapsed, 1),
        "assertions": {
            # CLI acceptance is inferred, not assumed (IND-06): a rejected
            # flag exits fast with a usage error and no event stream.
            "approval_policy_ask_accepted_by_cli": bool(events)
            and "usage" not in stderr_blob
            and "unknown option" not in stderr_blob,
            "stream_terminated_without_waiting_for_human": stream_terminated,
            # The timeout is enforced by subprocess.run(timeout=...); the
            # measured wall-clock time is the recorded fact (IND-06).
            "run_finished_within_timeout": elapsed < DSH_TIMEOUT_SECONDS,
            "denial_visible_in_stream_or_text": bool(denial_markers)
            or stderr_denial
            or "denied" in final_text.lower(),
        },
    }
    _write_evidence("approval", proc.stdout.splitlines(True), proc.stderr, report)
    return report


SCENARIOS = {
    "basic": scenario_basic,
    "artifact": scenario_artifact,
    "cancel-and-resume": scenario_cancel_and_resume,
    "failure-boundary": scenario_failure_boundary,
    "approval": scenario_approval,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=[*SCENARIOS, "all"])
    args = parser.parse_args()
    selected = (
        list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    )
    failures = []
    for name in selected:
        print(f"== scenario: {name}", flush=True)
        report = SCENARIOS[name]()
        ok = all(report.get("assertions", {}).values())
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print(f"== {name}: {'OK' if ok else 'FAILED'}", flush=True)
        if not ok:
            failures.append(name)
    if failures:
        print(f"scenarios failed: {failures}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
