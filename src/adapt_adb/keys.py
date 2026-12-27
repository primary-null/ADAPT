"""Keys ADAPT can press, and how a list of them becomes `input` commands.

Shared by the `key` MCP tool, `key` steps in flows and `adapt input key`. A key is a name from
`KEYS`, or a combination such as `CTRL+C` or `CTRL+SHIFT+TAB`. Only these names ever reach the
phone, always as `KEYCODE_` constants.

Plain keys go out together in one `input keyevent K1 K2 ...`. A combination uses `input
keycombination`, which Android has since version 12; before that, `adapt_adb.type_helper` presses it.

Pure functions only: no adb, no MCP SDK.
"""

from __future__ import annotations

import string
from collections.abc import Callable, Iterable, Sequence
from subprocess import CompletedProcess

NAVIGATION_KEYS = ("BACK", "HOME", "ENTER", "APP_SWITCH", "POWER", "DEL")
EDITING_KEYS = (
    "TAB", "ESCAPE", "SPACE", "FORWARD_DEL", "INSERT", "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT",
    "MOVE_HOME", "MOVE_END", "PAGE_UP", "PAGE_DOWN",
)
FUNCTION_KEYS = tuple(f"F{number}" for number in range(1, 13))
VOLUME_KEYS = ("VOLUME_UP", "VOLUME_DOWN", "VOLUME_MUTE")
CHARACTER_KEYS = (
    *string.ascii_uppercase, *string.digits, "MINUS", "EQUALS", "LEFT_BRACKET", "RIGHT_BRACKET", "BACKSLASH",
    "SLASH", "COMMA", "PERIOD", "SEMICOLON", "GRAVE",
)
KEYS = (*NAVIGATION_KEYS, *EDITING_KEYS, *FUNCTION_KEYS, *VOLUME_KEYS, *CHARACTER_KEYS)
MODIFIERS = {"CTRL": "KEYCODE_CTRL_LEFT", "ALT": "KEYCODE_ALT_LEFT", "SHIFT": "KEYCODE_SHIFT_LEFT", "META": "KEYCODE_META_LEFT"}

# What the MCP schema can check on its own; `parse_key` decides.
KEY_PATTERN = r"^(?:(?:CTRL|ALT|SHIFT|META)\+){0,4}[A-Z0-9_]{1,16}$"
MAX_KEY_CHARS = 40
MAX_KEYS = 20
MAX_REPEAT = 50
# `keys` times `repeat`. A combination takes about a third of a second.
MAX_PRESSES = 200
MAX_COMBINATION_PRESSES = 40
COMBINATION_MIN_ANDROID = "Android 12"
HELPER_FAILED = ("Android 10 and 11 cannot press key combinations themselves, and ADAPT's helper got no confirmation "
                 "that it pressed this one.")
_BATCH = 50


class KeyInputError(ValueError):
    """A key name or a number of presses ADAPT does not send; nothing was sent."""

    failure_id = "input.key_invalid"


def parse_key(name: str) -> tuple[str, ...]:
    """`CTRL+C` as Android key codes in press order; raises `KeyInputError`."""
    *modifiers, key = name.split("+") if isinstance(name, str) else [""]
    if key not in KEYS or any(m not in MODIFIERS for m in modifiers) or len(set(modifiers)) != len(modifiers):
        raise KeyInputError(
            "Use a key name such as TAB, DPAD_UP or F5, or a combination such as CTRL+C. Modifiers: "
            f"{', '.join(MODIFIERS)}. Keys: {', '.join(k for k in KEYS if len(k) > 1)}, A to Z, 0 to 9.")
    return (*(MODIFIERS[m] for m in modifiers), f"KEYCODE_{key}")


def plan(names: Sequence[str], repeat: int = 1) -> list[tuple[int, list[str]]]:
    """The `input` commands for `names`, the whole list `repeat` times: (presses it makes, arguments)."""
    if not 1 <= len(names) <= MAX_KEYS or not 1 <= repeat <= MAX_REPEAT:
        raise KeyInputError(f"Send 1 to {MAX_KEYS} keys, repeated 1 to {MAX_REPEAT} times.")
    presses = [parse_key(name) for name in names] * repeat
    if len(presses) > MAX_PRESSES or sum(1 for p in presses if len(p) > 1) > MAX_COMBINATION_PRESSES:
        raise KeyInputError(f"One call sends at most {MAX_PRESSES} presses, {MAX_COMBINATION_PRESSES} of them combinations.")
    commands: list[tuple[int, list[str]]] = []
    for codes in presses:
        if len(codes) > 1:
            commands.append((1, ["keycombination", *codes]))
        elif commands and commands[-1][1][0] == "keyevent" and commands[-1][0] < _BATCH:
            done, command = commands[-1]
            commands[-1] = (done + 1, [*command, *codes])
        else:
            commands.append((1, ["keyevent", *codes]))
    return commands


def combination_unsupported(output: Iterable[str | None]) -> bool:
    """Android's own answer when its `input` has no `keycombination` (Android 10 and 11)."""
    return any("unknown command: keycombination" in (text or "").lower() for text in output)


def send(
    commands: Sequence[tuple[int, list[str]]],
    run: Callable[[list[str]], CompletedProcess[str]],
    error_message: Callable[[CompletedProcess[str]], str],
    combine: Callable[[tuple[str, ...]], bool] | None = None,
) -> dict:
    """Send validated commands and count the presses in completed commands."""
    unavailable = f"Key combinations require {COMBINATION_MIN_ANDROID} or newer."
    use_helper = False
    if any(command[0] == "keycombination" for _, command in commands):
        sdk = run(["getprop", "ro.build.version.sdk"])
        value = (sdk.stdout or "").strip()
        if sdk.returncode == 0 and value.isascii() and value.isdecimal() and len(value) <= 4 and int(value) < 31:
            if combine is None:
                return {"error": "key_combination_unsupported", "message": unavailable, "presses_sent": 0}
            use_helper = True
    sent = 0
    for count, command in commands:
        is_combination = command[0] == "keycombination"
        if not (is_combination and use_helper):
            result = run(["input", *command])
            if is_combination and combination_unsupported((result.stdout, result.stderr)):
                if combine is None:
                    return {"error": "key_combination_unsupported", "message": unavailable, "presses_sent": sent}
                use_helper = True
            elif result.returncode != 0:
                return {"error": "adb_error", "message": error_message(result), "presses_sent": sent}
        if is_combination and use_helper and combine is not None and not combine(tuple(command[1:])):
            return {"error": "key_combination_unsupported", "message": HELPER_FAILED, "presses_sent": sent}
        sent += count
    return {"ok": True, "presses_sent": sent}
