#!/usr/bin/env python3
"""B-01 DSH v0.3.0-rc.4 remote-execution PoC harness.

Drives the real, installed DSH CLI (`dsh --profile headless`) exactly the
way the Agent Node bridge will (B-05): spawn, stream NDJSON run events,
cancel by signal, resume a persisted session, and collect artifacts from
the isolated run workspace. It never forks or patches the DSH kernel —
the whole point is to map the official surface.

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


def scenario_cancel_and_resume() -> dict:
    """Cancel mid-run by SIGINT, then resume the persisted session."""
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
    time.sleep(15)
    proc.send_signal(signal.SIGINT)
    try:
        stdout, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
    events = _parse_events(stdout)
    session_id = next(
        (e.get("sessionId") for e in events if e.get("type") == "session"), None
    )
    cancelled_cleanly = proc.returncode is not None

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
        "returncode": proc.returncode,
        "event_count": len(events),
        "session_id": session_id,
        "interrupted_event_types": [e.get("type") for e in events],
        "interrupted_tool_call_count": sum(
            1 for e in events if e.get("type") == "tool_call"
        ),
        "process_terminated_by_signal": proc.returncode is not None
        and proc.returncode < 0,
        "resume": resume,
        "assertions": {
            "session_persisted_before_interrupt": session_id is not None,
            "interrupt_killed_process": proc.returncode is not None
            and (proc.returncode != 0),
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


SCENARIOS = {
    "basic": scenario_basic,
    "artifact": scenario_artifact,
    "cancel-and-resume": scenario_cancel_and_resume,
    "failure-boundary": scenario_failure_boundary,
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
