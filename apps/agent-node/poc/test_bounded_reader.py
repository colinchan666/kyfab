#!/usr/bin/env python3
"""Regression tests for the bounded stream reader in dsh_remote_poc.

Run standalone (no pytest needed):

    python3 apps/agent-node/poc/test_bounded_reader.py

Covers the review finding that selector readiness does not make
readline() non-blocking: a child that emits a partial line and then
goes silent must still return by the deadline.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dsh_remote_poc  # noqa: E402


def _spawn(code: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_partial_line_child_returns_by_deadline() -> None:
    """A child emitting an incomplete line then going silent is bounded."""
    code = (
        "import time\n"
        "print('{\"type\":\"status\"', end='', flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = _spawn(code)
    try:
        start = time.monotonic()
        lines, saw = dsh_remote_poc._stream_until_first_tool_call(
            proc, deadline_seconds=1.5
        )
        elapsed = time.monotonic() - start
        assert 1.0 < elapsed < 3.0, f"blocked for {elapsed:.1f}s past deadline"
        assert saw is False
        assert lines, "partial line should be flushed into lines"
    finally:
        proc.kill()
        proc.wait()


def test_silent_child_returns_by_deadline() -> None:
    """A child that never writes is bounded by the deadline."""
    proc = _spawn("import time\ntime.sleep(60)\n")
    try:
        start = time.monotonic()
        lines, saw = dsh_remote_poc._stream_until_first_tool_call(
            proc, deadline_seconds=1.5
        )
        elapsed = time.monotonic() - start
        assert 1.0 < elapsed < 3.0, f"blocked for {elapsed:.1f}s past deadline"
        assert saw is False
        assert lines == []
    finally:
        proc.kill()
        proc.wait()


def test_fast_child_hits_first_tool_call() -> None:
    """A child streaming complete lines still detects the tool_call."""
    code = (
        "import json\n"
        "print(json.dumps({'type': 'session', 'sessionId': 's1'}))\n"
        "print(json.dumps({'type': 'tool_call', 'callId': 'c1'}))\n"
    )
    proc = _spawn(code)
    try:
        lines, saw = dsh_remote_poc._stream_until_first_tool_call(
            proc, deadline_seconds=10.0
        )
        assert saw is True
        assert len(lines) == 2
    finally:
        proc.wait()


if __name__ == "__main__":
    test_partial_line_child_returns_by_deadline()
    test_silent_child_returns_by_deadline()
    test_fast_child_hits_first_tool_call()
    print("bounded reader: all tests passed")
