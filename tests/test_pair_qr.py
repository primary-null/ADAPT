"""Offline tests for guarded interactive `adapt pair --qr` and `adapt adb pair --qr`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from adapt_adb import cli, failure_report
from adapt_adb.cli import app, run_pair_qr_command
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.insights import GUIDE_TOPICS, render_guide_table

runner = CliRunner()

_FAKE_ADB = Path("/mock/adb")
_VER_37_0_3 = "Android Debug Bridge version 1.0.41\nVersion 37.0.3-12345678\nInstalled as /mock/adb\n"
_VER_37_0_2 = "Android Debug Bridge version 1.0.41\nVersion 37.0.2-12345678\nInstalled as /mock/adb\n"
_VER_37_0_10 = "Android Debug Bridge version 1.0.41\nVersion 37.0.10-12345678\nInstalled as /mock/adb\n"
_VER_38_0_0 = "Android Debug Bridge version 1.0.41\nVersion 38.0.0-12345678\nInstalled as /mock/adb\n"


def _make_proc(returncode: int = 0, wait_side_effect: Any = None) -> MagicMock:
    proc = MagicMock()
    proc.poll.return_value = None
    if wait_side_effect is not None:
        proc.wait.side_effect = wait_side_effect
    else:
        proc.wait.return_value = returncode
    return proc


def _setup_qr_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdin_tty: bool = True,
    stdout_tty: bool = True,
    version_output: str | None = _VER_37_0_3,
    preflight_exc: BaseException | None = None,
    proc: MagicMock | None = None,
    popen_exc: BaseException | None = None,
) -> dict[str, Any]:
    monkeypatch.setattr(cli, "resolve_adb", lambda: _FAKE_ADB)
    monkeypatch.setattr(cli, "_is_stdin_tty", lambda: stdin_tty)
    monkeypatch.setattr(cli, "_is_stdout_tty", lambda: stdout_tty)

    version_calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        version_calls.append(list(argv))
        if argv == [str(_FAKE_ADB), "version"]:
            if version_output is None:
                raise OSError("cannot run adb version")
            return subprocess.CompletedProcess(argv, 0, version_output, "")
        raise AssertionError(f"Unexpected subprocess.run call: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    preflight_calls: list[tuple[Path, list[str]]] = []

    def fake_preflight(adb_path: Path, args: list[str]) -> None:
        preflight_calls.append((adb_path, list(args)))
        if preflight_exc is not None:
            raise preflight_exc

    monkeypatch.setattr(cli, "preflight_adb_server", fake_preflight)

    popen_calls: list[tuple[list[str], dict[str, Any]]] = []
    child = proc if proc is not None else _make_proc(returncode=0)

    def fake_popen(argv: list[str], **kwargs: Any) -> MagicMock:
        popen_calls.append((list(argv), dict(kwargs)))
        if popen_exc is not None:
            raise popen_exc
        return child

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    return {
        "version_calls": version_calls,
        "preflight_calls": preflight_calls,
        "popen_calls": popen_calls,
        "child": child,
    }


@pytest.mark.parametrize("cli_args", [["pair", "--qr"], ["adb", "pair", "--qr"]])
def test_pair_qr_both_entry_points_exact_argv_inherited_stdio_and_honest_wording(
    monkeypatch: pytest.MonkeyPatch, cli_args: list[str]
) -> None:
    """Both entry points run [adb, 'pair', '--qr'] with inherited stdio, shell=False, timeout=180, no spinner."""
    spinner_used = False

    def fail_adapting(*args: Any, **kwargs: Any) -> Any:
        nonlocal spinner_used
        spinner_used = True
        raise AssertionError("adapting() spinner must not wrap QR pairing")

    monkeypatch.setattr(cli, "adapting", fail_adapting)
    state = _setup_qr_env(monkeypatch)

    result = runner.invoke(app, cli_args)

    assert result.exit_code == 0
    assert not spinner_used
    assert state["version_calls"] == [[str(_FAKE_ADB), "version"]]
    assert state["preflight_calls"] == [(_FAKE_ADB, ["pair", "--qr"])]
    assert len(state["popen_calls"]) == 1

    argv, kwargs = state["popen_calls"][0]
    assert argv == [str(_FAKE_ADB), "pair", "--qr"]
    assert kwargs.get("shell") is False
    # Output must never be captured or piped (QR contains a one-time secret).
    for forbidden in ("stdout", "stderr", "stdin", "capture_output"):
        assert kwargs.get(forbidden) is None

    state["child"].wait.assert_called_once_with(timeout=180)
    assert result.stdout == ""

    err_lower = result.stderr.lower()
    assert "pair device with qr code" in err_lower
    assert "one-time" in err_lower and "secret" in err_lower
    assert "ctrl+c" in err_lower
    assert "adapt devices" in err_lower
    assert "finished" in err_lower
    # Must never assert pairing or connection succeeded because output was not captured.
    assert "paired" not in err_lower
    assert "connected" not in err_lower


@pytest.mark.parametrize(
    "stdin_tty,stdout_tty",
    [(False, True), (True, False), (False, False)],
)
@pytest.mark.parametrize("cli_args", [["pair", "--qr"], ["adb", "pair", "--qr"]])
def test_pair_qr_refuses_non_terminal_before_version_preflight_or_spawn(
    monkeypatch: pytest.MonkeyPatch,
    stdin_tty: bool,
    stdout_tty: bool,
    cli_args: list[str],
) -> None:
    """Requires both stdin and stdout to be interactive terminals; emits wireless.qr_no_terminal."""
    state = _setup_qr_env(monkeypatch, stdin_tty=stdin_tty, stdout_tty=stdout_tty)

    result = runner.invoke(app, cli_args)

    assert result.exit_code == 1
    assert "wireless.qr_no_terminal" in result.stderr
    assert result.stderr.splitlines()[0].startswith("Error:")
    assert state["version_calls"] == []
    assert state["preflight_calls"] == []
    assert state["popen_calls"] == []


@pytest.mark.parametrize(
    "version_output",
    [
        _VER_37_0_2,
        "Android Debug Bridge version 1.0.41\nVersion 36.0.9-999999\n",
        "Android Debug Bridge version 1.0.41\n",
        "",
        None,
    ],
)
def test_pair_qr_refuses_older_or_unknown_adb_version(
    monkeypatch: pytest.MonkeyPatch, version_output: str | None
) -> None:
    """Platform-Tools < 37.0.3 or unknown is refused with wireless.qr_unsupported without pairing."""
    state = _setup_qr_env(monkeypatch, version_output=version_output)

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == 1
    assert "wireless.qr_unsupported" in result.stderr
    assert state["preflight_calls"] == []
    assert state["popen_calls"] == []


@pytest.mark.parametrize("version_output", [_VER_37_0_3, _VER_37_0_10, _VER_38_0_0])
def test_pair_qr_accepts_37_0_3_and_newer(
    monkeypatch: pytest.MonkeyPatch, version_output: str
) -> None:
    """Numeric tuple comparison accepts 37.0.3, 37.0.10, and 38.0.0."""
    state = _setup_qr_env(monkeypatch, version_output=version_output)

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == 0
    assert len(state["popen_calls"]) == 1


def test_pair_qr_preflight_failure_exits_3_and_does_not_spawn_adb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UnsafeAdbServerError exits 3 like run_pair_command and never spawns adb pair --qr."""
    exc = failure_report.tagged(UnsafeAdbServerError("unsafe server"), "adb.server.unverified")
    state = _setup_qr_env(monkeypatch, preflight_exc=exc)

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == 3
    assert result.stderr.splitlines()[0] == "Error: ADB server preflight failed."
    assert "adb.server.unverified" in result.stderr or "port 5037" in result.stderr
    assert state["preflight_calls"] == [(_FAKE_ADB, ["pair", "--qr"])]
    assert state["popen_calls"] == []


def test_pair_qr_timeout_terminates_child_and_emits_qr_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout ends the child process, emits wireless.qr_failed, returns 1, and does not retry."""
    child = _make_proc(
        wait_side_effect=[
            subprocess.TimeoutExpired(cmd=[str(_FAKE_ADB), "pair", "--qr"], timeout=180),
            0,
        ]
    )
    state = _setup_qr_env(monkeypatch, proc=child)

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == 1
    assert len(state["popen_calls"]) == 1
    child.terminate.assert_called_once()
    assert "wireless.qr_failed" in result.stderr or "in time" in result.stderr


def test_pair_qr_timeout_falls_back_to_kill_if_terminate_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If terminate() does not exit in time, kill() ends the child."""
    child = _make_proc(
        wait_side_effect=[
            subprocess.TimeoutExpired(cmd=[str(_FAKE_ADB), "pair", "--qr"], timeout=180),
            subprocess.TimeoutExpired(cmd=[str(_FAKE_ADB), "pair", "--qr"], timeout=5),
            -9,
        ]
    )
    _setup_qr_env(monkeypatch, proc=child)

    rc = run_pair_qr_command(_FAKE_ADB)

    assert rc == 1
    child.terminate.assert_called_once()
    child.kill.assert_called_once()


def test_pair_qr_keyboard_interrupt_ends_child_and_returns_130(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl+C ends the child, prints 'Pairing cancelled.' to stderr, and exits 130."""
    child = _make_proc(wait_side_effect=[KeyboardInterrupt(), 0])
    state = _setup_qr_env(monkeypatch, proc=child)

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == 130
    assert len(state["popen_calls"]) == 1
    child.terminate.assert_called_once()
    assert "Pairing cancelled." in result.stderr


def test_pair_qr_oserror_emits_exec_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """OSError launching adb pair --qr prints exec error, emits adb.exec_failed, and exits 1."""
    _setup_qr_env(monkeypatch, popen_exc=OSError("exec failed"))

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == 1
    assert "Error: Could not execute ADB pairing." in result.stderr
    assert "adb.exec_failed" in result.stderr or "could not start it" in result.stderr


@pytest.mark.parametrize("adb_rc", [1, 2])
def test_pair_qr_nonzero_exit_emits_qr_failed_and_propagates_code(
    monkeypatch: pytest.MonkeyPatch, adb_rc: int
) -> None:
    """Non-zero exit from adb emits wireless.qr_failed, returns adb's code, and does not retry."""
    child = _make_proc(returncode=adb_rc)
    state = _setup_qr_env(monkeypatch, proc=child)

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == adb_rc
    assert len(state["popen_calls"]) == 1
    assert "wireless.qr_failed" in result.stderr or "QR pairing ended" in result.stderr
    assert "adapt devices" not in result.stderr


def test_pair_missing_both_qr_and_endpoint_uses_existing_endpoint_invalid_guide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`adapt pair` with neither --qr nor endpoint exits 1 with the existing endpoint message & guide."""
    state = _setup_qr_env(monkeypatch)

    result = runner.invoke(app, ["pair"])

    assert result.exit_code == 1
    assert result.stderr.splitlines()[0] == "Error: pairing requires a valid host:port endpoint."
    assert "wireless.endpoint_invalid" in result.stderr or "valid HOST:PORT" in result.stderr
    assert state["popen_calls"] == []
    assert state["preflight_calls"] == []


@pytest.mark.parametrize(
    "cli_args",
    [
        ["pair", "--qr", "192.0.2.1:37123"],
        ["pair", "--qr", "192.0.2.1:37123", "123456"],
        ["pair", "192.0.2.1:37123", "--qr"],
    ],
)
def test_pair_qr_mutually_exclusive_with_endpoint_or_code(
    monkeypatch: pytest.MonkeyPatch, cli_args: list[str]
) -> None:
    """Combining --qr with an endpoint or pairing code is refused with exit 1."""
    state = _setup_qr_env(monkeypatch)

    result = runner.invoke(app, cli_args)

    assert result.exit_code == 1
    assert "Error:" in result.stderr
    assert state["popen_calls"] == []
    assert state["preflight_calls"] == []


@pytest.mark.parametrize(
    "cli_args",
    [
        ["adb", "pair", "--qr", "192.0.2.1:37123"],
        ["adb", "pair", "192.0.2.1:37123", "--qr"],
        ["adb", "pair", "--qr", "--qr"],
        ["adb", "-s", "SERIAL", "pair", "--qr"],
        ["adb", "-H", "localhost", "pair", "--qr"],
        ["adb", "pair"],
    ],
)
def test_adb_pair_qr_rejects_extra_operands_or_global_prefix(
    monkeypatch: pytest.MonkeyPatch, cli_args: list[str]
) -> None:
    """`adapt adb pair --qr` with extra operands or global prefix is refused with usage error."""
    state = _setup_qr_env(monkeypatch)

    result = runner.invoke(app, cli_args)

    assert result.exit_code == 1
    assert "Error: use 'adapt adb pair --qr' or 'adapt adb pair ENDPOINT [CODE]'" in result.stderr
    assert state["popen_calls"] == []
    assert state["preflight_calls"] == []


def test_pair_qr_missing_adb_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    """`adapt pair --qr` reports missing adb when resolve_adb returns None."""
    monkeypatch.setattr(cli, "resolve_adb", lambda: None)

    result = runner.invoke(app, ["pair", "--qr"])

    assert result.exit_code == 1
    assert "adb.not_found" in result.stderr or "adb binary not found" in result.stderr


@pytest.mark.parametrize(
    "cli_args",
    [
        ["pair", "192.0.2.1:37123", "123456"],
        ["adb", "pair", "192.0.2.1:37123", "123456"],
    ],
)
def test_code_pairing_path_unchanged(
    monkeypatch: pytest.MonkeyPatch, cli_args: list[str]
) -> None:
    """Existing `adapt pair ENDPOINT CODE` and `adapt adb pair ENDPOINT CODE` behave identically."""
    monkeypatch.setattr(cli, "resolve_adb", lambda: _FAKE_ADB)
    monkeypatch.setattr(cli, "preflight_adb_server", lambda *a, **k: None)

    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=[str(_FAKE_ADB), "pair", "192.0.2.1:37123"],
            returncode=0,
            stdout="Successfully paired to 192.0.2.1:37123\n",
            stderr="",
        )
    )
    monkeypatch.setattr(subprocess, "run", mock_run)

    result = runner.invoke(app, cli_args)

    assert result.exit_code == 0
    mock_run.assert_called_once()
    argv = mock_run.call_args.args[0]
    assert argv == [str(_FAKE_ADB), "pair", "192.0.2.1:37123"]
    assert "123456" not in argv
    assert mock_run.call_args.kwargs.get("input") == "123456\n"


def test_wireless_insights_guide_includes_qr_and_wifi_2_0() -> None:
    """insights.py wireless guide mentions QR pairing (37.0.3+), ADB Wi-Fi 2.0, and existing facts."""
    rendered = render_guide_table("wireless")
    assert "37.0.3+" in rendered
    assert "adapt pair --qr" in rendered
    assert "ADB Wi-Fi 2.0" in rendered
    assert "Android 17" in rendered
    assert "Platform-Tools 37+" in rendered
    assert "trusted" in rendered
    assert "https://developer.android.com/tools/adb" in rendered
    # Existing still-true entries remain.
    tool_names = [name for name, _ in GUIDE_TOPICS["wireless"]["tools"]]
    assert "Pair then Connect" in tool_names
    assert "Two Different Ports" in tool_names
    assert "Same Wi-Fi Network" in tool_names
    assert "Platform-Tools >= 34" in tool_names
