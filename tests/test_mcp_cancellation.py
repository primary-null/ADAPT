"""MCP cancellation reaches the worker thread: long tools stop early and leave no adb child running.

Offline: no adb and no phone. Child processes are short Python programs standing in for adb.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from adapt_adb.mcp import agent_tools
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.mcp.leases import pid_alive

SERIAL = "SERIAL0001"


def cancel_after(seconds: float) -> threading.Event:
    event = threading.Event()
    timer = threading.Timer(seconds, event.set)
    timer.daemon = True
    timer.start()
    return event


def payload(result: Any) -> dict[str, Any]:
    return json.loads(result.content[-1].text)


@pytest.fixture
def one_phone(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """A resolved phone and a fake adb that records every command it is given."""
    commands: list[list[str]] = []

    def run_adb(adb_path: Any, args: list[str], *, serial: str | None = None, **kwargs: Any) -> Any:
        commands.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(mcp_tools, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(mcp_tools, "resolve_target_device", lambda *a, **k: (SERIAL, None, []))
    monkeypatch.setattr(mcp_tools, "run_adb", run_adb)
    return commands


# ---------------------------------------------------------------------------
# ui_wait through the official SDK client
# ---------------------------------------------------------------------------

def test_ui_wait_stops_promptly_when_the_client_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mcp")
    import anyio
    from mcp import Client

    from adapt_adb.mcp.server import create_server

    polls: list[float] = []
    ended: list[float] = []
    real_wait = agent_tools.tool_ui_wait

    def read(*args: Any, **kwargs: Any) -> dict[str, Any]:
        polls.append(time.monotonic())
        return {"nodes": []}  # the element never appears

    def wait(*args: Any, **kwargs: Any) -> Any:
        try:
            return real_wait(*args, **kwargs)
        finally:
            ended.append(time.monotonic())

    monkeypatch.setattr(agent_tools, "_target", lambda device: (Path("adb"), SERIAL))
    monkeypatch.setattr(agent_tools, "_ui_read", read)
    monkeypatch.setattr(agent_tools, "tool_ui_wait", wait)

    async def run() -> float:
        async with Client(create_server(leases=None)) as client:
            cancelled_at = time.monotonic() + 1.2
            with anyio.move_on_after(1.2):
                early = await client.call_tool("ui_wait", {"device": SERIAL, "text": "Never", "timeout_s": 30})
                pytest.fail(f"ui_wait was not cancelled: {early}")
            # The next call waits for the single device slot, i.e. for the cancelled worker to end.
            after = await client.call_tool("help", {"topic": "primer"})
            assert not after.is_error
            return cancelled_at

    cancelled_at = anyio.run(run)
    assert ended, "the worker never returned"
    assert ended[0] - cancelled_at < 1.0
    count = len(polls)
    assert 1 <= count <= 3
    time.sleep(1.5)
    assert len(polls) == count  # no further screen reads after the cancel


def test_cancel_while_waiting_for_the_slot_never_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mcp")
    import anyio

    from adapt_adb.mcp import server
    from adapt_adb.mcp.access import AccessPolicy

    started: list[str] = []
    release = threading.Event()

    def fake_dispatch(name: str, arguments: Any, **kwargs: Any) -> str:
        started.append(name)
        if name == "first":
            release.wait(5)
        return name

    monkeypatch.setattr(server, "dispatch_tool_call", fake_dispatch)

    async def run() -> None:
        async with anyio.create_task_group() as tg:
            tg.start_soon(server._dispatch_in_worker, "first", {}, AccessPolicy())
            await anyio.sleep(0.2)
            with anyio.move_on_after(0.3):
                await server._dispatch_in_worker("second", {}, AccessPolicy())
            release.set()

    anyio.run(run)
    assert started == ["first"]


# ---------------------------------------------------------------------------
# Paced type, test_run
# ---------------------------------------------------------------------------

def test_paced_type_stops_between_characters(one_phone: list[list[str]]) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    began = time.monotonic()
    result = dispatch_tool_call("type", {"text": "abcdefgh", "char_delay_ms": 400, "device": SERIAL},
                                cancel=cancel_after(0.6))
    took = time.monotonic() - began
    assert took < 1.2
    sent = [c for c in one_phone if c[:3] == ["shell", "input", "text"]]
    assert 1 <= len(sent) <= 3 < 8
    assert payload(result)["error"] == "cancelled"


def test_uncancelled_paced_type_is_unchanged(one_phone: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    pauses: list[float] = []
    monkeypatch.setattr(mcp_tools, "_TYPE_SLEEP", pauses.append)
    result = dispatch_tool_call("type", {"text": "abc", "char_delay_ms": 400, "device": SERIAL},
                                cancel=threading.Event())
    assert payload(result)["ok"] is True and pauses == [0.4, 0.4]


class _SlowInstrumentation:
    """An `am instrument` client that prints nothing until it is killed."""

    instances: list["_SlowInstrumentation"] = []

    def __init__(self, argv: Any, *args: Any, **kwargs: Any) -> None:
        self.killed = threading.Event()
        self.returncode: int | None = None
        _SlowInstrumentation.instances.append(self)
        self.stdout = self._lines()

    def _lines(self) -> Any:
        self.killed.wait(30)
        return
        yield  # pragma: no cover

    def terminate(self) -> None:
        self.killed.set()

    kill = terminate

    def wait(self, timeout: float | None = None) -> int:
        self.killed.wait(timeout)
        self.returncode = -9
        return -9


def test_cancelled_test_run_stops_its_run(one_phone: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    monkeypatch.setattr(mcp_tools, "_guard_adb_command", lambda *a: None)
    monkeypatch.setattr(subprocess, "Popen", _SlowInstrumentation)
    _SlowInstrumentation.instances.clear()
    try:
        began = time.monotonic()
        result = dispatch_tool_call(
            "test_run", {"device": SERIAL, "test_package": "com.example.app.test",
                         "runner": "androidx.test.runner.AndroidJUnitRunner", "timeout_s": 30},
            cancel=cancel_after(0.3))
        assert time.monotonic() - began < 1.5
        assert payload(result)["error"] == "cancelled"
        (proc,) = _SlowInstrumentation.instances
        assert proc.killed.is_set()
        with agent_tools._LOCK:
            run = next(r for r in agent_tools._RUNS.values() if r.proc is proc)
        assert run.status == "cancelled" and run.cleanup == "force_stopped"
        assert ["shell", "am", "force-stop", "com.example.app.test"] in one_phone
    finally:
        agent_tools.shutdown_test_runs()
        with agent_tools._LOCK:
            agent_tools._RUNS.clear()


# ---------------------------------------------------------------------------
# The adb runner: no new child after a cancel, a running child is killed
# ---------------------------------------------------------------------------

def _sleeper(pid_file: Path) -> list[str]:
    code = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    return ["-c", code]


def _wait_for_pid(pid_file: Path) -> int:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        text = pid_file.read_text() if pid_file.exists() else ""
        if text.strip():
            return int(text)
        time.sleep(0.02)
    raise AssertionError("child never started")


def test_running_adb_child_is_killed_on_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`run_adb` (used by install_apk, app_launch and every acting tool) kills its child on cancel."""
    monkeypatch.setattr(mcp_tools, "_guard_adb_command", lambda *a: None)
    pid_file = tmp_path / "pid"
    event = threading.Event()
    token = mcp_tools.set_cancel_event(event)
    try:
        threading.Thread(target=lambda: (_wait_for_pid(pid_file), time.sleep(0.2), event.set()), daemon=True).start()
        began = time.monotonic()
        with pytest.raises(mcp_tools.CallCancelled):
            mcp_tools.run_adb(Path(sys.executable), _sleeper(pid_file), timeout=60)
        assert time.monotonic() - began < 10
    finally:
        mcp_tools.reset_cancel_event(token)
    pid = _wait_for_pid(pid_file)
    deadline = time.monotonic() + 5
    while pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not pid_alive(pid)


def test_cancellable_runner_keeps_run_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_tools, "_guard_adb_command", lambda *a: None)
    token = mcp_tools.set_cancel_event(threading.Event())
    try:
        done = mcp_tools.run_adb(Path(sys.executable), ["-c", "import sys; print('out'); sys.stderr.write('err'); sys.exit(3)"])
        assert (done.returncode, done.stdout.strip(), done.stderr) == (3, "out", "err")
        with pytest.raises(subprocess.TimeoutExpired):
            mcp_tools.run_adb(Path(sys.executable), ["-c", "import time; time.sleep(30)"], timeout=1)
    finally:
        mcp_tools.reset_cancel_event(token)


def test_no_adb_command_starts_after_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_tools, "_guard_adb_command", lambda *a: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("adb started after cancel"))
    event = threading.Event()
    event.set()
    token = mcp_tools.set_cancel_event(event)
    try:
        with pytest.raises(mcp_tools.CallCancelled):
            mcp_tools.run_adb(Path("adb"), ["shell", "input", "tap", "1", "2"])
    finally:
        mcp_tools.reset_cancel_event(token)


def test_cleanup_command_still_runs_after_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    """The UI dump's `rm -f` of its own temporary file runs even after a cancel."""
    monkeypatch.setattr(mcp_tools, "_guard_adb_command", lambda *a: None)
    ran: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    event = threading.Event()
    event.set()
    token = mcp_tools.set_cancel_event(event)
    try:
        runner = mcp_tools.guarded_runner(Path("adb"))
        argv = ["adb", "-s", SERIAL, "shell", "rm", "-f", "/sdcard/adapt-ui-x.xml"]
        runner(argv, capture_output=True, timeout=10)
        with pytest.raises(mcp_tools.CallCancelled):
            runner(["adb", "-s", SERIAL, "exec-out", "uiautomator", "dump", "/dev/tty"], timeout=10)
    finally:
        mcp_tools.reset_cancel_event(token)
    assert ran == [argv]


def test_pause_without_cancel_uses_the_given_sleeper() -> None:
    slept: list[float] = []
    assert mcp_tools.pause(0.5, slept.append) is False and slept == [0.5]
