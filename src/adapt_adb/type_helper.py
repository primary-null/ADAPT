"""Build validated commands for the on-phone Unicode paste and key helper."""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from adapt_adb import helper_jar
from adapt_adb.keys import MODIFIERS
from adapt_adb.safety import match_agent_shell_shape

RESOURCE = Path(__file__).resolve().parent / "resources" / "type"
ENTRY = "org.adaptadb.type.AdaptType"
NAME = "adapt-type"
MAX_PASTE_CHARS = 2000
MAX_PASTE_BYTES = 8192

# android.view.KeyEvent in the Android SDK.
KEY_CODES = {
    "KEYCODE_BACK": 4,
    "KEYCODE_HOME": 3,
    "KEYCODE_ENTER": 66,
    "KEYCODE_APP_SWITCH": 187,
    "KEYCODE_POWER": 26,
    "KEYCODE_DEL": 67,
    "KEYCODE_TAB": 61,
    "KEYCODE_ESCAPE": 111,
    "KEYCODE_SPACE": 62,
    "KEYCODE_FORWARD_DEL": 112,
    "KEYCODE_INSERT": 124,
    "KEYCODE_DPAD_UP": 19,
    "KEYCODE_DPAD_DOWN": 20,
    "KEYCODE_DPAD_LEFT": 21,
    "KEYCODE_DPAD_RIGHT": 22,
    "KEYCODE_MOVE_HOME": 122,
    "KEYCODE_MOVE_END": 123,
    "KEYCODE_PAGE_UP": 92,
    "KEYCODE_PAGE_DOWN": 93,
    "KEYCODE_VOLUME_UP": 24,
    "KEYCODE_VOLUME_DOWN": 25,
    "KEYCODE_VOLUME_MUTE": 164,
    "KEYCODE_MINUS": 69,
    "KEYCODE_EQUALS": 70,
    "KEYCODE_LEFT_BRACKET": 71,
    "KEYCODE_RIGHT_BRACKET": 72,
    "KEYCODE_BACKSLASH": 73,
    "KEYCODE_SLASH": 76,
    "KEYCODE_COMMA": 55,
    "KEYCODE_PERIOD": 56,
    "KEYCODE_SEMICOLON": 74,
    "KEYCODE_GRAVE": 68,
    "KEYCODE_CTRL_LEFT": 113,
    "KEYCODE_ALT_LEFT": 57,
    "KEYCODE_SHIFT_LEFT": 59,
    "KEYCODE_META_LEFT": 117,
    **{f"KEYCODE_{index}": 7 + index for index in range(10)},
    **{f"KEYCODE_{letter}": index for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ", start=29)},
    **{f"KEYCODE_F{index}": 130 + index for index in range(1, 13)},
}
_MODIFIER_CODES = frozenset(MODIFIERS.values())
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_MARKER = "ADAPT_TYPE "
_OUTCOME = re.compile(r"(ok|clipboard_busy(?: [A-Za-z0-9_]+)?|failed [A-Za-z0-9_]+|usage|timeout)( clipboard_not_restored)?")


class TypeHelperError(ValueError):
    failure_id = "input.text_invalid"


def needs_paste(text: str) -> bool:
    return not text.isascii()


def check_text(text: str) -> bytes:
    if not isinstance(text, str) or not 1 <= len(text) <= MAX_PASTE_CHARS:
        raise TypeHelperError(f"Send 1 to {MAX_PASTE_CHARS} characters.")
    if _CONTROL.search(text):
        raise TypeHelperError("Send one line without control characters.")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise TypeHelperError("Send valid Unicode text.") from None
    if len(data) > MAX_PASTE_BYTES:
        raise TypeHelperError(f"Send at most {MAX_PASTE_BYTES} UTF-8 bytes.")
    return data


def load() -> helper_jar.HelperBundle:
    return helper_jar.load(RESOURCE, NAME, "AdaptType.java", ENTRY)


def _argv(bundle: helper_jar.HelperBundle, operation: str, display: int, *codes: str) -> list[str]:
    args = [
        "shell", "-T", "app_process", f"-Djava.class.path={bundle.remote_path}",
        "/", ENTRY, operation, str(display), *codes,
    ]
    shape = f"type_keys{len(codes)}" if operation == "keys" else "type_paste"
    if match_agent_shell_shape(args) != shape:
        raise TypeHelperError("The helper command is outside the supported range.")
    return args


def paste_argv(bundle: helper_jar.HelperBundle, display: int = 0) -> list[str]:
    return _argv(bundle, "paste", display)


def keys_argv(bundle: helper_jar.HelperBundle, codes: tuple[str, ...], display: int = 0) -> list[str]:
    if (
        not 2 <= len(codes) <= 5
        or len(set(codes)) != len(codes)
        or any(code not in _MODIFIER_CODES for code in codes[:-1])
        or codes[-1] in _MODIFIER_CODES
        or codes[-1] not in KEY_CODES
    ):
        raise TypeHelperError("The helper needs a supported key after one to four distinct modifiers.")
    return _argv(bundle, "keys", display, *(str(KEY_CODES[code]) for code in codes))


def outcome(returncode: int, stdout: str) -> dict:
    markers = [line[len(_MARKER):] for line in stdout.splitlines() if line.startswith(_MARKER)]
    match = _OUTCOME.fullmatch(markers[0]) if len(markers) == 1 else None
    status = "failed"
    restored = None
    if match is not None:
        result, suffix = match.groups()
        if result == "ok" and returncode == 0:
            status = "ok"
            restored = True
        elif result.startswith("clipboard_busy") and returncode == 3:
            why = result.removeprefix("clipboard_busy").strip()
            # Only these two are about the phone's state. Anything else: this Android refused the helper.
            status = {"locked": "phone_locked", "content": "clipboard_busy", "": "clipboard_busy"}.get(why, "unavailable")
        if suffix:
            restored = False
    return {"status": status, "clipboard_restored": restored}


RUN_TIMEOUT_SECONDS = 20
# What became of a paste, in the words a person needs. `unavailable`: the phone's text was not touched.
PASTE_MESSAGES = {
    "clipboard_busy": "ADAPT did not paste it either, because the phone's clipboard holds a picture or file that ADAPT could "
                      "not put back. Copy some plain text on the phone, then try again.",
    "phone_locked": "ADAPT did not paste it either, because the phone is locked. Unlock it, then try again.",
    "failed": "ADAPT tried to paste it and got no confirmation. Look at the field before you type again.",
    "unavailable": "ADAPT's paste helper could not work on this phone either.",
}
CLIPBOARD_LEFT = "The phone's clipboard may still hold the typed text."


def _run(adb_path: Path, serial: str, runner: Any, spawn: Callable[..., Any], argv: Callable[[Any], list[str]],
         text: str) -> dict:
    try:
        bundle = load()
        args = argv(bundle)
        helper_jar.ensure(adb_path, serial, runner, bundle, "ADAPT's typing helper")
    except (helper_jar.HelperBundleError, helper_jar.HelperCopyError, OSError, subprocess.SubprocessError):
        return {"status": "unavailable", "clipboard_restored": None}
    try:
        proc = spawn([str(adb_path), "-s", serial, *args], input=text, capture_output=True, check=False,
                     text=True, encoding="utf-8", errors="replace",
                     timeout=RUN_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return {"status": "failed", "clipboard_restored": None}
    result = outcome(proc.returncode, proc.stdout or "")
    if result["status"] == "failed":
        helper_jar.forget(serial, bundle)
    return result


def paste(adb_path: Path, serial: str, text: str, *, runner: Any, spawn: Callable[..., Any], display: int = 0) -> dict:
    """Paste `text` into the focused field and put the phone's clipboard back; see `outcome`.

    `runner` copies the helper and `spawn` runs it. Both check the command against ADAPT's safety rules.
    `spawn` must let the helper finish: it puts the clipboard back itself.
    """
    check_text(text)
    return _run(adb_path, serial, runner, spawn, lambda bundle: paste_argv(bundle, display), text)


def press(adb_path: Path, serial: str, codes: tuple[str, ...], *, runner: Any, spawn: Callable[..., Any], display: int = 0) -> bool:
    """Press one key combination on a phone whose own `input` command cannot."""
    return _run(adb_path, serial, runner, spawn, lambda bundle: keys_argv(bundle, codes, display), "")["status"] == "ok"


def paste_message(result: dict) -> str:
    message = PASTE_MESSAGES[result["status"]]
    return f"{message} {CLIPBOARD_LEFT}" if result["clipboard_restored"] is False else message
