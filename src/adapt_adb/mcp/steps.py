"""`run_steps`: several known actions on one phone in one MCP call.

The step engine is the one behind `adapt flow` (`adapt_adb.flow`): every step is checked before the
first one runs, and the run stops at the first step that fails. The phone is resolved and leased
once, before the first step, so no other session can act between two steps.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from adapt_adb import flow, screen_lock
from adapt_adb.failure_report import tag_payload
from adapt_adb.input_text import UNMAPPABLE_REASON
from adapt_adb.mcp import agent_tools
from adapt_adb.mcp import tools as _t

STEP_FAILED_ID = "app.step_failed"
# Steps whose answer is the point of the step; the others only report that they were done.
_TOOLS_WITH_RESULT = frozenset({"app_state", "log_mark"})


def check_steps(args: dict[str, Any]) -> list[dict[str, Any]]:
    """The call's steps, normalized. Raises `flow.FlowValidationError`; touches no phone."""
    return flow.validate_steps(args["steps"], device=args.get("device"))


def _entry(raw: dict[str, Any], result: dict[str, Any] | None) -> dict[str, Any]:
    entry = {"step": raw["index"] + 1, "tool": raw["tool"], "ok": raw["ok"], "duration_ms": raw["duration_ms"]}
    for key in ("label", "expect_met", "screenshot", "screenshot_error"):
        if raw.get(key) is not None:
            entry[key] = raw[key]
    if raw["ok"] and result is not None:
        entry["result"] = {key: value for key, value in result.items() if key not in {"ok", "note", "devices"}}
    return entry


def _failed_message(raw: dict[str, Any], report: dict[str, Any]) -> str:
    number, total = raw["index"] + 1, report["steps_total"]
    if raw.get("expect_met") is False:
        locked = report.get("phone_state")
        text = f"Step {number} of {total} ({raw['tool']}) was done, but " + (
            f"the screen it expects did not appear.{' ' + screen_lock.REASONS[locked] if locked else ''}" if raw["error"] == "expect_not_met"
            else f"the screen it expects could not be checked: {report['reason']}")
        done = number
    else:
        text = f"Step {number} of {total} ({raw['tool']}) failed: {report['reason']}"
        done = number - 1
    return f"{text} {_done_text(done)}"


def _done_text(done: int) -> str:
    if done == 0:
        return "No step was completed."
    return ("Step 1 was" if done == 1 else f"Steps 1 to {done} were") + " done, so do not repeat " + ("it." if done == 1 else "them.")


def tool_run_steps(
    device: str | None,
    steps: list[dict[str, Any]],
    timeout_s: int,
    run: Callable[[str, dict[str, Any]], dict[str, Any]],
    picture: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    """Run steps already checked by `check_steps`; `run(tool, args)` runs one and returns its payload."""
    target = agent_tools._target(device)
    if isinstance(target, dict):
        return target
    adb_path, serial = target
    answers: list[dict[str, Any]] = []

    def call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "pause":  # contacts no phone; a cancelled call ends it at once
            if _t.pause(args["duration_ms"] / 1000, agent_tools._SLEEP):
                raise _t.CallCancelled()
            payload: dict[str, Any] = {"ok": True}
        else:
            payload = run(tool, args)
        answers.append({"tool": tool, "payload": payload})
        return payload

    # The device was checked against the call's own; steps run on the transport it resolved to.
    plain = [{**step, "args": {k: v for k, v in step["args"].items() if k != "device"}} for step in steps]
    report = flow.run_steps(plain, call, device=serial, timeout_s=timeout_s,
                            clock=agent_tools._MONOTONIC, cancelled=_t.call_cancelled, picture=picture)
    failed_payload = answers[-1]["payload"] if answers and report["status"] == "failed" else {}
    keyboard_mapping_failed = failed_payload.get("reason") == UNMAPPABLE_REASON
    if not keyboard_mapping_failed:
        report = screen_lock.explain(report, adb_path, serial)
    if report["status"] == "cancelled":
        raise _t.CallCancelled()
    results = iter([a["payload"] for a in answers if a["tool"] in _TOOLS_WITH_RESULT])
    entries = [_entry(raw, next(results, None) if raw["tool"] in _TOOLS_WITH_RESULT else None) for raw in report["steps"]]
    summary = {"device": serial, "steps_run": report["steps_run"], "steps_total": report["steps_total"],
               "duration_ms": report["duration_ms"], "steps": entries}
    if report["status"] == "passed":
        return agent_tools.bound_payload({"ok": True, **summary})
    if report["status"] == "failed":
        raw = report["steps"][-1]
        # `devices` lists every connected phone, which a `--device` session must not see.
        error = {key: value for key, value in report["failed_step"]["error"].items() if key != "devices"}
        payload = {"error": "step_failed", "message": _failed_message(raw, report), **summary,
                   "failed_step": {"step": raw["index"] + 1, "tool": raw["tool"], "error": error}}
    else:
        payload = {"error": "steps_timed_out", **summary,
                   "message": f"The {timeout_s} s limit passed before step {report['steps_run'] + 1} of {report['steps_total']}. "
                              + _done_text(report["steps_run"])}
    guide = STEP_FAILED_ID
    if keyboard_mapping_failed:
        guide = "input.paste_failed" if failed_payload.get("paste") == "failed" else "input.text_unmappable"
    return tag_payload(agent_tools.bound_payload({**payload, "devices": []}), guide)
