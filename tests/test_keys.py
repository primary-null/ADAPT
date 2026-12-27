"""Key names, combinations, batching and `adapt input key` (offline)."""

import json
import subprocess

import pytest
from typer.testing import CliRunner

from adapt_adb import cli_input, keys
from adapt_adb.cli import app


def test_a_combination_becomes_codes_in_press_order():
    assert keys.parse_key("CTRL+SHIFT+TAB") == ("KEYCODE_CTRL_LEFT", "KEYCODE_SHIFT_LEFT", "KEYCODE_TAB")


@pytest.mark.parametrize("name", ["", "+", "CTRL", "CTRL+", "+C", "CTRL+CTRL+C", "C+CTRL", "tab", "TAB;id", "KEYCODE_TAB", "SLEEP", None])
def test_anything_else_is_refused(name):
    with pytest.raises(keys.KeyInputError):
        keys.parse_key(name)


def test_plain_keys_go_out_together_in_bounded_batches():
    commands = keys.plan(["DEL"], 50) + keys.plan(["DEL", "TAB"], 26)
    assert [count for count, _ in commands] == [50, 50, 2]


@pytest.mark.parametrize("names,repeat", [([], 1), (["TAB"] * 21, 1), (["TAB"], 0), (["TAB"], 51), (["TAB"] * 5, 41), (["CTRL+C"], 41)])
def test_limits(names, repeat):
    with pytest.raises(keys.KeyInputError):
        keys.plan(names, repeat)


def _reply(stdout="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, "")


def test_an_input_command_without_combinations_is_named_with_what_was_sent():
    answers = iter([_reply("33"), _reply(), _reply("Error: Unknown command: keycombination")])
    result = keys.send(keys.plan(["TAB", "CTRL+C"]), lambda _: next(answers), lambda _: "")
    assert result["error"] == "key_combination_unsupported" and result["presses_sent"] == 1


@pytest.fixture
def phone(monkeypatch):
    sent = []

    def run(adb, args, timeout=10):
        sent.append(args)
        return _reply("34" if "getprop" in args else "")

    monkeypatch.setattr(cli_input, "resolve_adb", lambda: "adb")
    monkeypatch.setattr(cli_input, "preflight_adb_server", lambda *a: None)
    monkeypatch.setattr(cli_input, "grouped_devices", lambda *a, **k: [{"device": "SERIAL9", "state": "device"}])
    monkeypatch.setattr(cli_input, "_run", run)
    return sent


def test_input_key_sends_to_the_named_phone(phone):
    result = CliRunner().invoke(app, ["input", "key", "-s", "SERIAL9", "tab", "ctrl+c", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout) == {"ok": True, "presses_sent": 2, "device": "SERIAL9"}
    assert phone[-1] == ["-s", "SERIAL9", "shell", "input", "keycombination", "KEYCODE_CTRL_LEFT", "KEYCODE_C"]


@pytest.mark.parametrize("args", [["-s", "SERIAL9", "NOPE"], ["-s", "OTHER", "TAB"], ["-s", "SERIAL9", "TAB", "--repeat", "99"]])
def test_input_key_refuses_and_sends_nothing(phone, args):
    assert CliRunner().invoke(app, ["input", "key", *args]).exit_code == 1 and phone == []
