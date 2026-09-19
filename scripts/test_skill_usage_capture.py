"""Tests for the skill-usage PostToolUse hook (kanban card-skill-usage-hook).

This hook runs on EVERY Read and every Skill call, fleet-wide, in every agent
session. That blast radius is the whole point of these tests: the hook must
never be able to fail a tool call, no matter what it is handed or whether the
dashboard is up.

Measured on the live fleet 2026-07-27 before enabling (7 days of transcripts):
246 Read calls total, 209 of them SKILL.md, 20 Skill invocations. So the hook
fires ~35 times a day and the whole thing costs ~1.1 s/day. The failure modes
below are therefore the only real risk, not the throughput.

The network is pointed at a closed or silent port instead of being mocked --
the thing under test IS the network failure behaviour, so stubbing it out would
test nothing.

Run: pytest scripts/test_skill_usage_capture.py  (or run this file directly --
the __main__ block re-enters through pytest, so a direct call cannot silently
collect zero tests and exit 0).
"""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent / "hooks" / "skill-usage-capture.py"

_spec = importlib.util.spec_from_file_location("skill_usage_capture", HOOK)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

HOME = os.path.expanduser("~")


def run_hook(payload, *, port=None, timeout=15):
    """Drive the hook as the harness does: JSON on stdin, nothing else."""
    env = dict(os.environ)
    if port is not None:
        env["WEB_PORT"] = str(port)
    started = time.time()
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=timeout,
    )
    return proc, time.time() - started


@pytest.fixture
def dead_port():
    """A port with nothing behind it -- connection refused, instantly."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def wedged_port():
    """A server that ACCEPTS and never answers -- the case a liveness probe misses.

    A stopped dashboard refuses instantly and is the easy failure. The dangerous
    one is a dashboard that is up, accepts the socket, and goes quiet: that is
    what pins the hook to its full timeout on every triggering tool call.
    """
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    held = []
    stop = threading.Event()

    def accept_and_hold():
        # Teardown closes the listener under this thread; swallow the resulting
        # abort instead of letting it surface as an unraised-exception warning
        # that would drown out a real one later.
        while not stop.is_set():
            try:
                held.append(srv.accept()[0])
            except OSError:
                return

    thread = threading.Thread(target=accept_and_hold, daemon=True)
    thread.start()
    yield srv.getsockname()[1]
    stop.set()
    srv.close()
    thread.join(timeout=2)
    for conn in held:
        conn.close()


class TestClassify:
    """Which events count, and under what name they are recorded."""

    def test_skill_tool_call_is_recorded_under_the_skill_name(self):
        assert mod._classify("Skill", {"skill": "geo-lookup"}) == ("geo-lookup", "tool_call")

    def test_reading_a_skill_md_is_recorded_as_a_read(self):
        path = f"{HOME}/.claude/skills/geo-lookup/SKILL.md"
        assert mod._classify("Read", {"file_path": path}) == ("geo-lookup", "skill_read")

    def test_ordinary_reads_are_ignored(self):
        """The common case by far -- it must not reach the network at all."""
        assert mod._classify("Read", {"file_path": "/Users/x/marveen/src/web.ts"}) is None

    def test_unrelated_tools_are_ignored(self):
        assert mod._classify("Bash", {"command": "ls"}) is None

    def test_a_skill_md_outside_the_skills_tree_is_ignored(self):
        """Otherwise any stray SKILL.md in a repo would forge usage rows."""
        assert mod._classify("Read", {"file_path": "/tmp/vendor/SKILL.md"}) is None

    def test_nested_path_under_a_skill_is_ignored(self):
        """references/SKILL.md is documentation, not the skill being loaded."""
        path = f"{HOME}/.claude/skills/geo-lookup/references/SKILL.md"
        assert mod._classify("Read", {"file_path": path}) is None

    def test_missing_and_empty_fields_do_not_raise(self):
        assert mod._classify("Skill", {}) is None
        assert mod._classify("Skill", {"skill": "   "}) is None
        assert mod._classify("Read", {}) is None


class TestAgentAttribution:
    """A row on the wrong agent is worse than no row -- it misdirects the audit."""

    def test_sub_agent_dir_maps_to_that_agent(self):
        install = mod._install_dir()
        assert mod._agent_id_from_cwd(f"{install}/agents/geordi") == "geordi"

    def test_install_root_maps_to_the_main_agent(self):
        assert mod._agent_id_from_cwd(mod._install_dir()) == mod._main_agent_id()

    def test_nested_dir_under_an_agent_still_maps_to_that_agent(self):
        install = mod._install_dir()
        assert mod._agent_id_from_cwd(f"{install}/agents/geordi/scripts/x") == "geordi"


class TestNeverBlocksTheAgent:
    """The contract: whatever happens, exit 0, no stdout, no stall."""

    def test_malformed_stdin_exits_clean(self):
        proc, _ = run_hook("this is not json")
        assert proc.returncode == 0
        assert proc.stdout == ""

    def test_empty_stdin_exits_clean(self):
        proc, _ = run_hook("")
        assert proc.returncode == 0

    def test_stopped_dashboard_exits_clean_and_fast(self, dead_port):
        payload = {"tool_name": "Skill", "tool_input": {"skill": "x"},
                   "session_id": "t", "cwd": mod._install_dir()}
        proc, elapsed = run_hook(payload, port=dead_port)
        assert proc.returncode == 0
        assert elapsed < 2.0, f"refused connection should be immediate, took {elapsed:.2f}s"

    def test_wedged_dashboard_gives_up_inside_the_timeout(self, wedged_port):
        """Regression guard on the 1 s socket timeout.

        This started at 3 s. Healthy localhost answers in 1.1-1.7 ms (measured
        2026-07-27), so 1 s is ~600x headroom and cannot false-trigger, while
        3 s bought nothing except a 3x longer stall in exactly this case. If
        someone raises the timeout again, this test is the alarm.
        """
        payload = {"tool_name": "Skill", "tool_input": {"skill": "x"},
                   "session_id": "t", "cwd": mod._install_dir()}
        proc, elapsed = run_hook(payload, port=wedged_port)
        assert proc.returncode == 0
        assert elapsed < 2.5, f"wedged server should be abandoned quickly, took {elapsed:.2f}s"

    def test_irrelevant_event_never_touches_the_network(self, wedged_port):
        """The hot path: an ordinary Read must bail out before connecting.

        Pointed at the wedged server on purpose -- if this ever reached the
        network, the elapsed time would expose it.
        """
        payload = {"tool_name": "Read", "tool_input": {"file_path": "/tmp/plain.txt"},
                   "session_id": "t", "cwd": mod._install_dir()}
        proc, elapsed = run_hook(payload, port=wedged_port)
        assert proc.returncode == 0
        assert elapsed < 1.0, f"ignored event still hit the network, took {elapsed:.2f}s"


if __name__ == "__main__":
    # Without this, `python3 scripts/test_skill_usage_capture.py` collects
    # nothing, prints nothing and exits 0 -- silence that reads as success.
    raise SystemExit(pytest.main([__file__, "-q"]))
