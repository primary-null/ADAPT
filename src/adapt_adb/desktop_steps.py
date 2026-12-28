"""Run flow steps inside one window on one display, for `adapt desktop test`.

A flow normally runs on the phone's own screen. Here every key, typed text, tap and screen reading
names the test desktop's display, and a step that could leave the test window is refused. Android's
`am start --display` and `input -d` do the work:
https://developer.android.com/tools/adb and https://source.android.com/docs/core/display/multi_display
"""
from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from adapt_adb import cli_flow, desktop_windows, keys
from adapt_adb import development as dev
from adapt_adb.adb import AdbProbeError
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import tag_payload, tagged
from adapt_adb.flow import ALLOWED_STEP_TOOLS, StepCaller
from adapt_adb.safety import SafetyError

UNSUITABLE_ID = "desktop.flow_unsuitable"
ALLOWED_TOOLS = ("key", "type", "ui_tap_text", "ui_wait", "app_launch", "app_state", "pause", "log_mark")
# Keys that only reach the window in front. HOME, APP_SWITCH, POWER, the volume keys and the function keys are left out.
WINDOW_KEYS = frozenset({
    "BACK", "ENTER", "TAB", "DEL", "FORWARD_DEL", "ESCAPE", "SPACE", "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT",
    "MOVE_HOME", "MOVE_END", "PAGE_UP", "PAGE_DOWN", *keys.CHARACTER_KEYS,
})
WINDOW_MODIFIERS = frozenset({"CTRL", "SHIFT", "ALT"})  # META belongs to the system's own shortcuts.
# Android takes these itself: ALT+TAB switches apps and CTRL+SPACE changes the keyboard's language.
SYSTEM_COMBINATIONS = (("ALT", "TAB"), ("CTRL", "SPACE"))
LAUNCH_CHECKS = 10
LAUNCH_CHECK_SECONDS = 0.3
_SLEEP = time.sleep


def _stays_in_window(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    *held, key = name.split("+")
    if key not in WINDOW_KEYS or not set(held) <= WINDOW_MODIFIERS or len(set(held)) != len(held):
        return False
    return not any(modifier in held and key == last for modifier, last in SYSTEM_COMBINATIONS)


def _problem(tool: Any, args: Mapping[str, Any], package: str) -> str | None:
    """Why this step cannot run in a test window and what to use instead, or None when it can."""
    if tool in ("tap", "swipe", "pinch"):
        return (f"`{tool}` uses positions measured on the phone's screen, which do not fit a window. "
                "Use `ui_tap_text` instead, with `scroll_to` for long lists.")
    if tool == "app_open_link":
        return ("`app_open_link` lets Android choose where a link opens, so it can leave the test window. "
                "Use `ui_tap_text` to reach the screen instead.")
    if tool == "app_stop":
        return "`app_stop` closes the app and its test window. Remove this step."
    if tool not in ALLOWED_TOOLS:
        named = f"`{tool}`" if tool in ALLOWED_STEP_TOOLS else "This tool"
        return f"{named} cannot run in a test window. Use one of: {', '.join(ALLOWED_TOOLS)}."
    if tool == "ui_tap_text" and args.get("count", 1) != 1:
        return "A double tap (`count`) works on the phone's own screen, not in a test window. Remove `count`."
    if tool == "app_launch":
        if args.get("package") != package:
            return f"`app_launch` may only open {package}, the app under test."
        activity = args.get("activity")
        if activity is not None and (not isinstance(activity, str) or cli_flow._agent_tools()._activity_component(package, activity) is None):
            return "`activity` must be a class of the app under test, such as .MainActivity."
    if tool == "key":
        if "keys" in args:
            names = args["keys"] if isinstance(args["keys"], list) else [None]
        else:
            name = args.get("key")
            names = [name.strip().upper() if isinstance(name, str) else name]  # as the `key` tool reads it
        if not names or not all(_stays_in_window(name) for name in names):
            return ("This key can leave the app or act on the whole phone. Use BACK, ENTER, TAB, DEL, ESCAPE, SPACE, an arrow, "
                    "page or move key, or a letter or digit, alone or with CTRL, SHIFT or ALT (not ALT+TAB or CTRL+SPACE).")
    return None


def check(steps: list[dict[str, Any]], package: str) -> None:
    """Refuse, before anything is sent, steps that cannot run in a test window. Pass the steps with variables filled in."""
    dev.validate_package(package)
    for number, step in enumerate(steps, start=1):
        problem = _problem(step.get("tool"), step.get("args") or {}, package)
        if problem:
            raise tagged(ValueError(f"Step {number} cannot run in a test window. {problem}"), UNSUITABLE_ID)


def _require_window_display(display: int) -> None:
    # Display 0 is the phone's own screen; a test step must never reach it.
    if not isinstance(display, int) or isinstance(display, bool) or display < 1:
        raise tagged(ValueError("A test window needs the desktop's display number, which is never 0."), "mcp.display_unknown")


def _guarded(action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Turn the errors `cli_flow.call_step_tool` catches into the same payloads."""
    tools = cli_flow._mcp_tools()
    try:
        return action()
    except UnsafeAdbServerError as exc:
        return tools.unsafe_server_error(exc)
    except SafetyError:
        return tools.refused_command_error()
    except subprocess.TimeoutExpired:
        return {"error": "adb_timeout", "message": "ADB operation timed out.", "devices": []}
    except AdbProbeError:
        return {"error": "adb_probe_failed", "message": "ADB device enumeration failed; target state is unknown.", "devices": []}
    except OSError:
        return {"error": "adb_launch_failed", "message": "Could not execute ADB.", "devices": []}


def _in_window(adb_path: Path, serial: str, display: int, package: str) -> bool | None:
    """Whether the app has a task on `display`, or None when the phone's list of windows cannot be read."""
    proc = cli_flow._agent_tools()._shell(adb_path, serial, ["shell", "dumpsys", "activity", "activities"])
    if isinstance(proc, dict) or proc.returncode != 0 or len(proc.stdout or "") > desktop_windows.MAX_DUMP_BYTES:
        return None
    displays, tasks = desktop_windows.read_tasks(proc.stdout or "")
    if display not in displays:
        return None
    return any(task.display == display and package in task.packages for task in tasks)


def _launch(args: Mapping[str, Any], display: int) -> dict[str, Any]:
    """Make sure the app is open in the test window. A window that is already there keeps its place and size."""
    agent, tools = cli_flow._agent_tools(), cli_flow._mcp_tools()
    package, activity, wait = args["package"], args.get("activity"), bool(args.get("wait", True))
    target = agent._target(args.get("device"))
    if isinstance(target, dict):
        return target
    adb_path, serial = target
    # Checked first: Android may open an app on the phone's own screen when the named display is gone.
    gone = tools.display_error(adb_path, serial, display)
    if gone is not None:
        return gone
    component = (agent._activity_component(package, activity) if activity is not None
                 else agent._resolve_launcher(adb_path, serial, package))
    if isinstance(component, dict):
        return component
    if component is None:
        return agent._error("no_launcher_activity", "No launcher activity was found for this package: it may not be installed, "
                            "or it has no launcher entry. Name an `activity` in the step.", "app.no_launcher_activity")
    argv = ["shell", "am", "start", *(["-W"] if wait else []), "--display", str(display),
            "--windowingMode", str(desktop_windows.FREEFORM_MODE), "-n", component]
    proc = tools.run_adb(adb_path, argv, serial=serial, timeout=agent.LAUNCH_WAIT_SECONDS if wait else 15)
    text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    parsed = agent.parse_am_start(text)
    if proc.returncode != 0 or not parsed["ok"]:
        reason = agent.launch_failure_reason(text)
        said = parsed["error_text"] or agent._clean(text, 200)
        return agent._error("app_launch_failed", f"The app did not start ({reason}). Device said: {said}", "app.launch_failed",
                            reason=reason)
    inside = _in_window(adb_path, serial, display, package)
    for _ in range(LAUNCH_CHECKS - 1):
        if inside is not False:
            break
        if tools.pause(LAUNCH_CHECK_SECONDS, _SLEEP):
            raise tools.CallCancelled()
        inside = _in_window(adb_path, serial, display, package)
    if inside is not True:
        gone = tools.display_error(adb_path, serial, display)
        if gone is not None:
            return gone
    if inside is False:
        return agent._error("app_launch_failed", "The app did not open in the test window.", "desktop.app_refused",
                            reason="not_in_window")
    return {
        "ok": True, "package": package, "component": parsed["component"] or component, "waited": wait,
        "launch_state": parsed["launch_state"], "total_time_ms": parsed["total_time_ms"], "wait_time_ms": parsed["wait_time_ms"],
        "resumed_activity": None, "foreground": inside,
        "note": "A successful start is not proof the app works. `foreground` says whether the app is in the test window.",
    }


def _wait(args: Mapping[str, Any], display: int) -> dict[str, Any]:
    agent = cli_flow._agent_tools()
    wanted = cli_flow._pick(args, "text", "resource_id", "match", "near", "gone", "timeout_s")
    result = agent.tool_ui_wait(device=args.get("device"), display=display, **wanted)
    if "error" in result:
        return result
    # A closed desktop shows nothing, which must not count as "the element is gone".
    target = agent._target(args.get("device"))
    if isinstance(target, dict):
        return target
    return cli_flow._mcp_tools().display_error(*target, display) or result


def _on_display(tool: str, args: Mapping[str, Any], display: int) -> dict[str, Any]:
    if tool == "key":
        return cli_flow._mcp_tools().tool_key(**args, display=display)
    if tool == "type":
        return cli_flow._mcp_tools().tool_type(device=args.get("device"), text=args["text"], display=display,
                                               **cli_flow._pick(args, "char_delay_ms"))
    if tool == "ui_tap_text":
        wanted = cli_flow._pick(args, *cli_flow.TAP_TEXT_ARGS)
        return cli_flow._agent_tools().tool_ui_tap_text(device=args.get("device"), display=display, **wanted)
    if tool == "ui_wait":
        return _wait(args, display)
    return _launch(args, display)


def caller(display: int, package: str) -> StepCaller:
    """The `call(tool, args)` that `flow.run_steps` uses to run steps in the test window on `display`."""
    _require_window_display(display)
    dev.validate_package(package)

    def call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        # Checked again here so a refused step is never sent, even without `check`.
        problem = _problem(tool, args, package)
        if problem:
            return tag_payload({"error": "flow_unsuitable", "message": problem, "devices": []}, UNSUITABLE_ID)
        if tool in ("app_state", "pause", "log_mark"):  # nothing here depends on the display
            return cli_flow.call_step_tool(tool, args)
        return _guarded(lambda: _on_display(tool, args, display))

    return call


def read(adb: Path, serial: str, display: int) -> dict[str, Any]:
    """One reading of the test desktop's screen: `nodes` and `windows`, or `error`. Its texts are untrusted device data."""
    _require_window_display(display)

    def reading() -> dict[str, Any]:
        gone = cli_flow._mcp_tools().display_error(adb, serial, display)
        if gone is not None:
            return gone
        return cli_flow._agent_tools()._ui_read(adb, serial, allow_device_file=True, display=display)

    return _guarded(reading)
