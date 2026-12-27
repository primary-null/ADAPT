"""Offline tests for `adapt input text` and the same-phone note of `adapt devices`."""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from adapt_adb.cli import app

runner = CliRunner()

IP1 = "192.0.2.10:37001"
MDNS1 = "adb-SERIAL1-AbC123._adb-tls-connect._tcp"
SHORT = f"List of devices attached\n{IP1}\tdevice\n{MDNS1}\tdevice\nSERIAL9\tdevice\n"
LONG = (
    "List of devices attached\n"
    f"{IP1}\tdevice product:example model:Example_Phone device:example transport_id:1\n"
    f"{MDNS1}\tdevice product:example model:Example_Phone device:example transport_id:2\n"
    "SERIAL9\tdevice usb:1-1 product:solo model:Solo_Phone device:solo transport_id:3\n"
)


class FakeAdb:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail_input = False

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if argv[1:] == ["devices"]:
            return subprocess.CompletedProcess(argv, 0, SHORT, "")
        if argv[1:] == ["devices", "-l"]:
            return subprocess.CompletedProcess(argv, 0, LONG if kwargs.get("capture_output") else None, "")
        if argv[-2:] == ["getprop", "ro.serialno"]:
            return subprocess.CompletedProcess(argv, 0, "SERIAL1\n", "")
        if "input" in argv:
            return subprocess.CompletedProcess(argv, 1 if self.fail_input else 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def typed(self) -> list[tuple[str, str]]:
        return [(c[2], c[-1]) for c in self.calls if c[-3:-1] == ["input", "text"]]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeAdb:
    adb = FakeAdb()
    monkeypatch.setattr(subprocess, "run", adb)
    monkeypatch.setattr("adapt_adb.cli.resolve_adb", lambda: Path("/mock/adb"))
    monkeypatch.setattr("adapt_adb.cli_input.resolve_adb", lambda: Path("/mock/adb"))
    monkeypatch.setattr("adapt_adb.cli.preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr("adapt_adb.cli_input.preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr("adapt_adb.cli_input.time.sleep", lambda s: None)
    return adb


@pytest.mark.parametrize("text", ["it's", 'echo "hi" && ls', "x' ; reboot ; '", "$HOME `id` | cat"])
def test_input_text_sends_any_printable_text_as_one_literal_argument(text: str, fake: FakeAdb) -> None:
    result = runner.invoke(app, ["input", "text", "-s", "SERIAL9", "--json", "--", text])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ok"] is True
    ((serial, arg),) = fake.typed()
    assert serial == "SERIAL9" and shlex.split(arg) == [text.replace(" ", "%s")]


def test_input_text_paced_and_by_hardware_serial(fake: FakeAdb) -> None:
    result = runner.invoke(app, ["input", "text", "-s", "SERIAL1", "--char-delay-ms", "250", "--json", "ab"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload == {"ok": True, "device": MDNS1, "n": 2, "calls": 2, "char_delay_ms": 250}
    assert fake.typed() == [(MDNS1, "a"), (MDNS1, "b")]


@pytest.mark.parametrize("args", [["--char-delay-ms", "5000", "x"], ["bad\ttext"]])
def test_input_text_refuses_bad_input_before_any_adb_call(args: list[str], fake: FakeAdb) -> None:
    result = runner.invoke(app, ["input", "text", "-s", "SERIAL9", *args])
    assert result.exit_code == 1 and fake.calls == []


def test_input_text_unknown_device_sends_nothing(fake: FakeAdb) -> None:
    result = runner.invoke(app, ["input", "text", "-s", "SERIAL", "x"])
    assert result.exit_code == 1 and fake.typed() == []


def test_devices_names_the_same_phone_on_stderr_and_keeps_stdout(fake: FakeAdb) -> None:
    result = runner.invoke(app, ["--no-tips", "devices"])
    assert result.exit_code == 0
    assert "Same phone" not in result.stdout
    assert f"{MDNS1} (preferred), {IP1}" in result.stderr or f"{IP1}, {MDNS1} (preferred)" in result.stderr


def test_input_text_reads_standard_input_and_never_repeats_it(fake: FakeAdb) -> None:
    result = runner.invoke(app, ["input", "text", "-s", "SERIAL9", "--stdin", "--json"], input="pass word\n")
    assert result.exit_code == 0 and json.loads(result.stdout)["n"] == 9
    assert fake.typed() == [("SERIAL9", "pass%sword")] and "pass" not in result.output


def test_input_text_takes_the_text_in_exactly_one_way(fake: FakeAdb) -> None:
    assert runner.invoke(app, ["input", "text", "-s", "SERIAL9"]).exit_code == 1
    assert runner.invoke(app, ["input", "text", "-s", "SERIAL9", "x", "--stdin"], input="y").exit_code == 1
    assert fake.calls == []
