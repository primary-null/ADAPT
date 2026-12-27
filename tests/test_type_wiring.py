"""`type`, `key`, `adapt input text` and `adapt input key` use the typing helper when Android's own `input` cannot."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from test_cli_input import FakeAdb

from adapt_adb import helper_jar, safety, type_helper
from adapt_adb.cli import app
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.mcp.server import dispatch_tool_call

REFUSED = ("java.lang.NullPointerException: Attempt to get length of null array\n"
           "\tat com.android.server.input.InputShellCommand.sendText(InputShellCommand.java:1)\n")
TEXT = "hi \u4f60\u597d \U0001f600"


class Phone(FakeAdb):
    """Refuses to type anything that is not ASCII, and answers the helper with `answer`."""

    def __init__(self) -> None:
        super().__init__()
        self.answer, self.code, self.sdk, self.push = "ADAPT_TYPE ok\n", 0, "30", 0
        self.helper: list[tuple[list[str], str]] = []

    def __call__(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        done = lambda code=0, out="", error="": subprocess.CompletedProcess(argv, code, out, error)  # noqa: E731
        if "app_process" in argv:
            self.calls.append(argv)
            self.helper.append((argv, kwargs.get("input")))
            return done(self.code, self.answer)
        if "sha256sum" in argv:
            bundle = type_helper.load()
            return done(0, f"{bundle.sha256}  {bundle.remote_path}\n") if not self.push else done(1)
        if "push" in argv:
            return done(self.push)
        if argv[-1] == "ro.build.version.sdk":
            return done(0, self.sdk)
        if "input" in argv and not argv[-1].isascii():
            self.calls.append(argv)
            return done(1, "", REFUSED)
        return super().__call__(argv, **kwargs)


@pytest.fixture
def phone(monkeypatch):
    fake = Phone()
    monkeypatch.setattr(helper_jar, "VERIFIED", set())
    monkeypatch.setattr(subprocess, "run", fake)
    for name in ("adapt_adb.cli.resolve_adb", "adapt_adb.cli_input.resolve_adb"):
        monkeypatch.setattr(name, lambda: Path("/mock/adb"))
    monkeypatch.setattr(mcp_tools, "resolve_adb", lambda: Path("/mock/adb"))
    monkeypatch.setattr(mcp_tools, "resolve_action_target", lambda adb, device: (device, None, None))
    for name in ("adapt_adb.cli.preflight_adb_server", "adapt_adb.cli_input.preflight_adb_server",
                 "adapt_adb.doctor.preflight_adb_server"):
        monkeypatch.setattr(name, lambda *a, **k: None)
    return fake


def mcp(name, **args):
    result = dispatch_tool_call(name, {"device": "SERIAL9", **args})
    assert (result.is_error if hasattr(result, "is_error") else result.isError)
    return json.loads(result.content[0].text)


def cli(*args):
    result = CliRunner().invoke(app, ["input", *args, "-s", "SERIAL9", "--json"])
    return result.exit_code, json.loads(result.stdout.strip().splitlines()[-1])


def test_text_android_cannot_type_is_pasted_and_stays_out_of_the_command_line(phone):
    assert mcp_tools.tool_type(TEXT, "SERIAL9") == {"ok": True, "n": len(TEXT), "pasted": True, "clipboard_restored": True}
    (argv, sent), = phone.helper
    assert sent == TEXT and all(part.isascii() for part in argv)
    assert safety.match_agent_shell_shape(argv[3:]) == "type_paste"


def test_plain_text_never_uses_the_clipboard(phone):
    assert mcp_tools.tool_type("hello", "SERIAL9") == {"ok": True, "n": 5}
    assert cli("text", "hello")[0] == 0 and phone.helper == []


def test_only_the_part_not_typed_yet_is_pasted(phone):
    assert mcp_tools.tool_type("50%s \u4f60", "SERIAL9")["pasted"]
    assert phone.typed()[0][1].endswith("50%") or "50%" in phone.typed()[0][1]
    assert phone.helper[0][1] == "s \u4f60"


def test_a_pause_between_characters_never_pastes(phone):
    payload = mcp_tools.tool_type("\u4f60", "SERIAL9", char_delay_ms=1)
    assert payload["error"] == "adb_error" and "paste" not in payload and phone.helper == []
    assert "without a pause" in payload["message"]


@pytest.mark.parametrize("answer,code,push,status,guide", [
    ("ADAPT_TYPE clipboard_busy\n", 3, 0, "clipboard_busy", "input.text_unmappable"),
    ("ADAPT_TYPE timeout clipboard_not_restored\n", 5, 0, "failed", "input.paste_failed"),
    ("", 0, 0, "failed", "input.paste_failed"),
    ("", 0, 1, "unavailable", "input.text_unmappable"),
])
def test_a_paste_that_did_not_work_says_what_is_known(phone, answer, code, push, status, guide):
    phone.answer, phone.code, phone.push = answer, code, push
    payload = mcp("type", text=TEXT)
    assert payload["paste"] == status and payload["failure"]["id"] == guide and payload["typed_chars"] == 0
    assert payload["characters"] == ["U+4F60", "U+597D", "U+1F600"]
    assert ("clipboard may still hold" in payload["message"]) == ("not_restored" in answer)
    assert TEXT not in json.dumps(payload, ensure_ascii=False)
    exit_code, shown = cli("text", TEXT)
    assert exit_code == 1 and not shown["ok"] and shown["error"] == payload["message"]


def test_a_failed_paste_in_run_steps_gets_the_paste_advice(phone):
    phone.answer, phone.code = "ADAPT_TYPE failed exception\n", 1
    payload = mcp("run_steps", steps=[{"tool": "type", "args": {"text": TEXT}}])
    assert payload["failure"]["id"] == "input.paste_failed"


def test_text_the_helper_cannot_carry_is_refused_in_plain_words(phone):
    payload = mcp("type", text="\u4f60\u2028")
    assert payload["error"] == "invalid_params" and payload["failure"]["id"] == "input.text_invalid" and phone.helper == []
    assert cli("text", "\u4f60\u2028")[0] == 1


def test_the_command_line_pastes_too(phone):
    code, result = cli("text", TEXT)
    assert code == 0 and result["pasted"] and result["clipboard_restored"] and phone.helper[0][1] == TEXT


def test_key_combinations_work_on_android_11(phone):
    assert mcp_tools.tool_key(keys=["TAB", "CTRL+C"], device="SERIAL9") == {"ok": True, "presses_sent": 2}
    assert phone.helper[0][0][-2:] == ["113", "31"]
    assert cli("key", "CTRL+C")[1]["presses_sent"] == 1 and len(phone.helper) == 2
    phone.answer, phone.code = "ADAPT_TYPE timeout\n", 5
    payload = mcp_tools.tool_key(keys=["TAB", "CTRL+C"], device="SERIAL9")
    assert payload["error"] == "key_combination_unsupported" and payload["presses_sent"] == 1


def test_newer_android_presses_combinations_itself(phone):
    phone.sdk = "36"
    assert mcp_tools.tool_key(key=None, keys=["CTRL+C"], device="SERIAL9")["ok"] and phone.helper == []
