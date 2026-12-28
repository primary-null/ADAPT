"""`run_steps`: several known actions on one phone in one MCP call. Offline: every command is faked."""

# ruff: noqa: F811  (pytest fixtures are imported by name)

from __future__ import annotations

import json
import subprocess
import threading
from typing import Any

import pytest

pytest.importorskip("mcp")

from adapt_adb import flow
from adapt_adb.mcp import tools
from adapt_adb.mcp.access import CONTENT_TRUST, AccessPolicy
from adapt_adb.mcp.leases import LeaseManager
from adapt_adb.render.screenshot import Shot
from adapt_adb.mcp.server import call_seconds, dispatch_tool_call, get_mcp_tools
from tests.test_mcp_agent_tools import AM_START_OK, OK_AND_CANCEL, TWO_OKS, TWO_READY, call, err, ok
from tests.test_mcp_observe import clock, phone  # noqa: F401  (fixtures)

DEVICE = {"device": "SERIAL_A"}
BACK = {"tool": "key", "args": {"key": "BACK"}}
TAP_OK = {"tool": "ui_tap_text", "args": {"text": "OK"}}


def steps(*items: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {**DEVICE, "steps": list(items), **extra}


def test_steps_run_in_order_and_the_same_step_may_repeat(phone):
    phone.on("uiautomator", OK_AND_CANCEL)
    result = ok("run_steps", steps(TAP_OK, BACK, BACK, {"tool": "type", "args": {"text": "hello"}, "label": "Type it"}))
    assert result["ok"] is True and result["device"] == "SERIAL_A"
    assert (result["steps_run"], result["steps_total"]) == (4, 4)
    assert [(s["step"], s["tool"], s["ok"]) for s in result["steps"]] == [
        (1, "ui_tap_text", True), (2, "key", True), (3, "key", True), (4, "type", True)]
    assert result["steps"][3]["label"] == "Type it" and "label" not in result["steps"][0]
    assert phone.inputs[0] == "shell input tap 200 230" and len(phone.inputs) == 4
    assert result["content_trust"] == CONTENT_TRUST
    assert "hello" not in json.dumps(result)


def test_expect_waits_for_the_next_screen(phone):
    phone.show = lambda _swipes, reads: OK_AND_CANCEL if reads >= 3 else TWO_OKS
    result = ok("run_steps", steps({**BACK, "expect": {"text": "Cancel"}}, BACK))
    assert result["steps"][0]["expect_met"] is True and "expect_met" not in result["steps"][1]
    assert phone.ui_reads == 3


def test_app_state_and_log_mark_return_their_answer(phone):
    phone.on("date", "11-16_10:06:00.123456789\n")
    phone.on("pidof", "1234\n")
    result = ok("run_steps", steps({"tool": "log_mark"}, BACK, {"tool": "app_state", "args": {"package": "com.example.app"}}))
    mark, key, state = result["steps"]
    assert mark["result"]["mark"].startswith("11-16 10:06:00") and "result" not in key
    assert state["result"]["running"] is True


def test_a_failed_step_stops_the_run_and_says_what_was_done(phone):
    phone.on("uiautomator", OK_AND_CANCEL)
    result = err("run_steps", steps(BACK, {"tool": "ui_tap_text", "args": {"text": "cancel"}}, BACK))
    assert result["error"] == "step_failed" and result["failure"]["id"] == "app.step_failed"
    assert result["message"].startswith("Step 2 of 3 (ui_tap_text) failed: ")
    assert result["message"].endswith("Step 1 was done, so do not repeat it.")
    assert (result["steps_run"], result["steps_total"]) == (2, 3)
    assert result["failed_step"]["step"] == 2 and result["failed_step"]["error"]["error"] == "ui_no_match"
    assert result["failed_step"]["error"]["suggestions"][0]["text"] == "Cancel"
    assert result["content_trust"] == CONTENT_TRUST  # the labels come from the phone
    assert len(phone.inputs) == 1


def test_an_unmet_expectation_counts_its_own_step_as_done(phone):
    phone.on("uiautomator", TWO_OKS)
    result = err("run_steps", steps(BACK, {**BACK, "expect": {"text": "Cancel", "timeout_s": 2}}, BACK))
    assert result["message"] == ("Step 2 of 3 (key) was done, but the screen it expects did not appear. "
                                 "Steps 1 to 2 were done, so do not repeat them.")
    assert result["steps"][1]["expect_met"] is False and len(phone.inputs) == 2


def test_an_expectation_that_could_not_be_checked_is_not_called_unmet(phone):
    phone.on("uiautomator", "", "ERROR: could not get idle state.", 1)
    result = err("run_steps", steps({**BACK, "expect": {"text": "Cancel", "timeout_s": 2}}, BACK))
    assert result["failed_step"]["error"]["error"] == "ui_dump_failed"
    assert result["message"].startswith("Step 1 of 2 (key) was done, but the screen it expects could not be checked: ")
    assert result["message"].endswith("Step 1 was done, so do not repeat it.") and len(phone.inputs) == 1


def test_a_short_typed_text_leaves_error_codes_readable(phone):
    """Typed text is removed from errors; the letter "a" must not turn `ui_no_match` into something else."""
    phone.on("uiautomator", OK_AND_CANCEL)
    result = err("run_steps", steps({"tool": "type", "args": {"text": "a"}}, {"tool": "ui_tap_text", "args": {"text": "Missing"}}))
    assert result["failed_step"]["error"]["error"] == "ui_no_match"


def test_the_time_limit_ends_the_run_between_two_steps(phone, clock):
    phone.on("uiautomator", TWO_OKS)
    waits = {"tool": "ui_wait", "args": {"text": "Cancel", "gone": True, "timeout_s": 30}}
    phone.on_read = lambda: clock.sleep(6)
    result = err("run_steps", steps(waits, BACK, timeout_s=5))
    assert result["error"] == "steps_timed_out" and result["failure"]["id"] == "app.step_failed"
    assert result["message"] == "The 5 s limit passed before step 2 of 2. Step 1 was done, so do not repeat it."
    assert phone.inputs == []


@pytest.mark.parametrize("bad,part", [
    ({"tool": "install_apk", "args": {"apk": "a.apk"}}, None),
    ({"tool": "tap", "args": {"x": 1}}, "Step 2 (tap): missing required argument(s): y."),
    ({"tool": "tap", "args": {"x": 1, "y": 2, "observe": "ui"}}, "unknown argument key(s): observe"),
    ({"tool": "ui_tap_text", "args": {"ref": "e1"}}, "unknown argument key(s): ref"),
    ({"tool": "type", "args": {"text": "secret words", "char_delay_ms": "x"}}, "char_delay_ms"),
    ({"tool": "key", "args": {"key": "BACK", "device": "SERIAL_B"}}, "differs from target"),
    ({**BACK, "expect": {"text": "OK", "resource_id": "a:id/b"}}, "exactly one of"),
])
def test_every_step_is_checked_before_the_first_one_runs(phone, bad, part):
    phone.listing = TWO_READY
    result = err("run_steps", steps(BACK, bad))
    assert result["error"] == "invalid_params" and result["invalid_arguments"] == ["steps"]
    if part:
        assert part in result["message"] and result["message"].endswith("No step ran.")
    assert "secret words" not in json.dumps(result)
    assert phone.calls == []


STEP_SCHEMA = next(t for t in tools.TOOL_SCHEMAS if t["name"] == "run_steps")["inputSchema"]["properties"]["steps"]["items"]
# A valid step for every argument `args` advertises; the argument under test is replaced.
ARGUMENT_STEPS: dict[str, dict[str, Any]] = {
    **{key: {"tool": "tap", "args": {"x": 1, "y": 1}} for key in ("x", "y")},
    **{key: {"tool": "swipe", "args": {"x1": 1, "y1": 1, "x2": 1, "y2": 1}} for key in ("x1", "y1", "x2", "y2", "duration_ms")},
    "fingers": {"tool": "swipe", "args": {"x1": 300, "y1": 300, "x2": 300, "y2": 900}},
    **{key: {"tool": "pinch", "args": {"x": 5000, "y": 1, "start_distance": 100, "end_distance": 200}} for key in ("start_distance", "end_distance")},
    "keys": {"tool": "key", "args": {}},
    "repeat": BACK,
    "near": TAP_OK,
    "key": BACK,
    "text": {"tool": "type", "args": {"text": "a"}},
    "char_delay_ms": {"tool": "type", "args": {"text": "a"}},
    "resource_id": {"tool": "ui_tap_text", "args": {}},
    **{key: TAP_OK for key in ("match", "index", "scroll_to", "hold_ms", "count", "require", "forbid")},
    **{key: {"tool": "ui_wait", "args": {"text": "OK"}} for key in ("gone", "timeout_s")},
    **{key: {"tool": "app_launch", "args": {"package": "com.example.app"}} for key in ("package", "activity", "wait")},
    "uri": {"tool": "app_open_link", "args": {}},
}
# Text of a given length in the form an argument needs; anything else is just repeated letters.
SHAPED = {"package": lambda n: ("a." + "b" * (n - 2))[:n], "uri": lambda n: ("a:" + "b" * (n - 2))[:n]}


def _edges(name: str, prop: dict[str, Any]) -> list[tuple[Any, bool]]:
    """(value, whether the schema allows it) at every bound the schema states."""
    if "enum" in prop:
        return [(value, True) for value in prop["enum"]] + [("nonsense", False)]
    if prop["type"] == "array":
        most = prop["maxItems"]
        if "pattern" not in prop["items"]:  # texts, where only the length counts
            return [(["a"] * most, True), ([], False), (["a"] * (most + 1), False), (["a" * 200], True), (["a" * 201], False), ([""], False)]
        return [(["TAB"], True), (["CTRL+C"] * most, True), ([], False), (["TAB"] * (most + 1), False), (["NONSENSE"], False)]
    if prop["type"] == "boolean":
        return [(True, True), (False, True), (1, False)]
    if prop["type"] == "integer":
        return [(prop["minimum"], True), (prop["maximum"], True), (prop["minimum"] - 1, False), (prop["maximum"] + 1, False)]
    make = SHAPED.get(name, lambda n: "a" * n)
    low, high = prop.get("minLength", 0), prop["maxLength"]
    return [(make(low), name != "uri"), (make(high), True), (make(high + 1), False), *([(make(low - 1), False)] if low else [])]


@pytest.mark.parametrize("where", ["args", "expect", "label"])
def test_the_bounds_a_step_advertises_are_the_ones_enforced(where):
    props = STEP_SCHEMA["properties"][where].get("properties", {"label": STEP_SCHEMA["properties"]["label"]})
    for name, prop in props.items():
        for value, allowed in _edges(name, prop):
            if where == "args":
                step = {**ARGUMENT_STEPS[name], "args": {**ARGUMENT_STEPS[name]["args"], name: value}}
            elif where == "expect":
                step = {**BACK, "expect": {**({} if name in {"text", "resource_id"} else {"text": "OK"}), name: value}}
            else:
                step = {**BACK, "label": value}
            try:
                flow.validate_steps([step])
                accepted = True
            except flow.FlowValidationError:
                accepted = False
            assert accepted is allowed, (where, name, str(value)[:20])


def test_pause_waits_without_a_phone_command_and_ends_with_the_run(phone, clock):
    pause = {"tool": "pause", "args": {"duration_ms": 1500}}
    started = clock.now
    assert ok("run_steps", steps(BACK, pause, BACK))["steps_run"] == 3
    assert clock.now - started == pytest.approx(1.5) and len(phone.inputs) == 2
    started = clock.now
    result = err("run_steps", steps({"tool": "pause", "args": {"duration_ms": 9000}}, BACK, timeout_s=5))
    assert result["error"] == "steps_timed_out" and clock.now - started == pytest.approx(5)
    for bad in ({}, {"duration_ms": 0}, {"duration_ms": 10001}, {"duration_ms": 5, "x": 1}):
        assert err("run_steps", steps({"tool": "pause", "args": bad}))["error"] == "invalid_params"


def test_args_lists_exactly_what_the_step_tools_take():
    """`args` is closed, so an argument a step tool gains must be added to it (or left out on purpose)."""
    schemas = {t["name"]: t["inputSchema"]["properties"] for t in tools.TOOL_SCHEMAS}
    taken = {name for tool in flow.ALLOWED_STEP_TOOLS if tool != "pause" for name in schemas[tool]} - {
        "device", "observe", "ref", "display", "agent"}
    args = STEP_SCHEMA["properties"]["args"]["properties"]
    assert set(args) == taken == set(ARGUMENT_STEPS)
    # A client that fills in defaults would send arguments the step's tool does not take.
    assert not [name for name, prop in args.items() if "default" in prop]


@pytest.mark.parametrize("args", [steps(), steps(*[BACK] * 21), steps(BACK, timeout_s=56), DEVICE])
def test_limits_are_part_of_the_schema(phone, args):
    assert err("run_steps", args)["error"] == "invalid_params" and phone.calls == []


def test_the_phone_must_be_named_and_is_never_picked(phone):
    result = err("run_steps", {"steps": [BACK]})
    assert result["error"] == "need_device" and phone.inputs == []


def test_session_limits_apply(phone):
    phone.listing = TWO_READY
    assert err("run_steps", steps(BACK), AccessPolicy(read_only=True))["error"] == "access_denied"
    only_b = AccessPolicy(allowed_devices=("SERIAL_B",))
    assert err("run_steps", steps(BACK), only_b)["error"] == "access_denied" and phone.calls == []
    assert ok("run_steps", {"steps": [BACK]}, only_b)["device"] == "SERIAL_B"
    assert "run_steps" not in {t.name for t in get_mcp_tools(AccessPolicy(read_only=True))}


def test_a_failed_step_does_not_name_other_phones(phone):
    """The nested error of a phone that went away lists every connected phone; it must not be passed on."""
    phone.listing = TWO_READY
    real = phone.__class__.__call__

    def unplug(self, argv, **kwargs):
        result = real(self, argv, **kwargs)
        if "input" in argv:
            self.listing = TWO_READY.replace("SERIAL_A\t", "SERIAL_C\t")
        return result

    phone.__class__ = type("Unplugged", (phone.__class__,), {"__call__": unplug})
    result = err("run_steps", steps(BACK, BACK), AccessPolicy(allowed_devices=("SERIAL_A",)))
    assert result["failed_step"]["error"]["error"] == "unknown_device"
    assert "SERIAL_B" not in json.dumps(result) and "SERIAL_C" not in json.dumps(result)


def test_an_exception_in_a_step_is_reported_as_that_tool_reports_it(phone, monkeypatch):
    def slow(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(["secret-argv"], 1)

    monkeypatch.setattr(tools, "tool_key", slow)
    result = err("run_steps", steps(BACK))
    assert result["failed_step"]["error"]["error"] == "adb_timeout" and "secret-argv" not in json.dumps(result)
    assert result["message"].endswith("No step was completed.")


def test_observe_returns_the_screen_once_at_the_end(phone):
    phone.on("am start", AM_START_OK)
    phone.on("resolve-activity", "com.example.app/.MainActivity\n")
    phone.on("uiautomator", OK_AND_CANCEL)
    result = ok("run_steps", steps({"tool": "app_launch", "args": {"package": "com.example.app"}}, BACK, observe="ui"))
    assert [n["text"] for n in result["ui"]["nodes"]] == ["OK", "Cancel"] and result["settled"] is True
    assert phone.ui_reads == 2  # two equal reads after the last step, none in between


def test_observe_also_shows_where_a_run_stopped(phone):
    phone.on("uiautomator", OK_AND_CANCEL)
    result = err("run_steps", steps(BACK, {"tool": "ui_tap_text", "args": {"text": "Missing"}}, observe="ui"))
    assert result["error"] == "step_failed" and result["ui"]["nodes"] and result["content_trust"] == CONTENT_TRUST
    assert result["failure"]["id"] == "app.step_failed" and result["failure"]["next_tool"]["name"] == "ui_summary"


def test_a_failed_run_can_return_a_screenshot(phone, monkeypatch):
    from adapt_adb.mcp import observe

    monkeypatch.setattr(observe._t, "capture_shot", lambda *a, **k: Shot("QUJD", {"width": 1, "height": 1}, ((1, 1), b"0")))
    phone.on("uiautomator", OK_AND_CANCEL)
    result, payload = call("run_steps", steps({"tool": "ui_tap_text", "args": {"text": "Missing"}}, observe="screenshot"))
    assert result.is_error and payload["error"] == "step_failed"
    assert [c.type for c in result.content] == ["image", "text"]


def test_one_lease_covers_every_step(phone, tmp_path):
    mine, other = LeaseManager(tmp_path, holder_id="A"), LeaseManager(tmp_path, holder_id="B")
    seen: list[bool] = []
    phone.on("uiautomator", OK_AND_CANCEL)
    phone.on_read = lambda: seen.append(other.acquire("SERIAL_A") is not None)
    # The first step only reads, yet the phone is already taken for the steps after it.
    result = dispatch_tool_call("run_steps", steps({"tool": "ui_wait", "args": {"text": "OK"}}, BACK), leases=mine)
    assert not result.is_error and seen == [True]
    busy = dispatch_tool_call("run_steps", steps(BACK), leases=other)
    assert json.loads(busy.content[-1].text)["error"] == "device_busy" and len(phone.inputs) == 1


def test_the_lease_outlasts_the_longest_step():
    plain = call_seconds("run_steps", steps(BACK, timeout_s=50))
    scrolling = call_seconds("run_steps", steps(BACK, {"tool": "ui_tap_text", "args": {"text": "A", "scroll_to": True}}, timeout_s=50))
    assert plain >= 50 + call_seconds("key", {}) and scrolling > plain


def test_cancel_stops_before_the_next_step(phone):
    cancel = threading.Event()
    phone.on("uiautomator", OK_AND_CANCEL)
    phone.on_read = cancel.set
    result = dispatch_tool_call("run_steps", steps(BACK, {"tool": "ui_wait", "args": {"text": "OK"}}, BACK), cancel=cancel)
    assert json.loads(result.content[-1].text)["error"] == "cancelled" and len(phone.inputs) == 1
