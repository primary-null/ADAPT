"""Acting tools that find elements and return the screen: `observe`, `match`, `scroll_to`, `ref`.

Offline: every device command is answered by a fake.
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import threading
from collections.abc import Callable
from typing import Any

import pytest

pytest.importorskip("mcp")
from PIL import Image

from adapt_adb import safety
from adapt_adb.failure_guide import GUIDES
from adapt_adb.mcp import agent_tools, observe, tools, ui_refs
from adapt_adb.mcp.access import CONTENT_TRUST, AccessPolicy
from adapt_adb.mcp.leases import LeaseManager
from adapt_adb.mcp.server import dispatch_tool_call
from adapt_adb.render.screenshot import Shot, same_picture
from tests.test_mcp_agent_tools import (
    AM_START_OK,
    OK_AND_CANCEL,
    RESUMED,
    TWO_OKS,
    TWO_READY,
    FakeAdb,
    call,
    err,
    ok,
    ui_xml,
)

DEVICE = {"device": "SERIAL_A"}
ACTIONS: dict[str, dict[str, Any]] = {
    "tap": {"x": 5, "y": 6},
    "swipe": {"x1": 1, "y1": 2, "x2": 3, "y2": 4},
    "key": {"key": "BACK"},
    "type": {"text": "hello"},
    "ui_tap_text": {"text": "OK"},
    "app_launch": {"package": "com.example.app"},
    "app_open_link": {"uri": "https://example.com/a"},
}
TAP = {**DEVICE, "x": 1, "y": 1, "observe": "ui"}


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setenv("ADAPT_UI_BACKEND", "uiautomator")
    for module in (observe, agent_tools):
        monkeypatch.setattr(module, "_MONOTONIC", fake)
        monkeypatch.setattr(module, "_SLEEP", fake.sleep)
    monkeypatch.setattr(ui_refs, "_CLOCK", fake)
    ui_refs.clear()
    return fake


class Phone(FakeAdb):
    """A fake whose screen can depend on the swipes and UI reads so far."""

    show: Callable[[int, int], str] | None = None
    ui_reads = 0
    on_read: Callable[[], Any] = staticmethod(lambda: None)

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = super().__call__(argv, **kwargs)
        if "uiautomator" not in argv:
            return result
        self.ui_reads += 1
        self.on_read()
        if self.show is None:
            return result
        swipes = sum(1 for c in self.inputs if c.startswith("shell input swipe"))
        return subprocess.CompletedProcess(argv, 0, self.show(swipes, self.ui_reads), "")

    @property
    def inputs(self) -> list[str]:
        return [c for c in self.commands() if c.startswith("shell input")]


@pytest.fixture
def phone(monkeypatch) -> Phone:
    monkeypatch.setattr("adapt_adb.doctor.preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(tools, "resolve_adb", lambda: "/mock/adb")
    fake = Phone()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def frame(number: int) -> str:
    return ui_xml((f"Frame {number}", "", "", (0, 0, 300, 100)))


# --- observe -----------------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_observe_ui_returns_the_settled_screen_with_the_action(phone, name):
    phone.on("am start", AM_START_OK)
    phone.on("resolve-activity", "com.example.app/.MainActivity\n")
    phone.on("dumpsys activity", RESUMED)
    phone.on("uiautomator", OK_AND_CANCEL)
    result = ok(name, {**DEVICE, **ACTIONS[name], "observe": "ui"})
    assert result["observed"] == "ui" and result["settled"] is True and "observe_error" not in result
    assert [n["text"] for n in result["ui"]["nodes"]] == ["OK", "Cancel"]
    assert all(n["ref"].startswith("e") for n in result["ui"]["nodes"])
    assert result["ui"]["source"] == "uiautomator"
    assert result["content_trust"] == CONTENT_TRUST and result["content_notice"]
    assert "ui_summary" not in result.get("note", "")  # the screen is already here
    # The observation reuses the action's target: no further device listing.
    without = len([c for c in phone.calls if "devices" in c])
    phone.calls.clear()
    ok(name, {**DEVICE, **ACTIONS[name]})
    assert len([c for c in phone.calls if "devices" in c]) == without


@pytest.mark.parametrize("name", ["tap", "swipe", "key", "type"])
def test_without_observe_nothing_is_read_and_the_result_is_as_before(phone, name):
    plain = ok(name, {**DEVICE, **ACTIONS[name]})
    assert plain == ok(name, {**DEVICE, **ACTIONS[name], "observe": "none"})
    assert phone.ui_reads == 0 and not {"observed", "settled", "ui", "content_trust"} & set(plain)


def test_settling_waits_for_two_equal_reads(phone):
    phone.show = lambda swipes, n: frame(n) if n < 4 else OK_AND_CANCEL
    result = ok("tap", TAP)
    assert result["settled"] is True and phone.ui_reads == 5
    assert result["ui"]["nodes"][0]["text"] == "OK"


def test_a_screen_that_keeps_changing_is_reported_unsettled_within_the_limit(phone, clock):
    phone.show = lambda swipes, n: frame(n)
    phone.on_read = lambda: clock.sleep(0.3)
    started = clock.now
    result = ok("tap", TAP)
    assert result["settled"] is False and "observe_error" not in result
    assert result["ui"]["nodes"][0]["text"] == f"Frame {phone.ui_reads}"  # the newest reading
    assert 2 < clock.now - started <= observe.SETTLE_SECONDS + 0.8


def test_a_failed_read_keeps_the_action_a_success(phone):
    phone.on("uiautomator", "", "ERROR: could not get idle state.", 1)
    result = ok("tap", TAP)
    assert result["ok"] is True and result["settled"] is False and "ui" not in result and "error" not in result
    assert result["observe_error"]["error"] == "ui_dump_failed"
    # It says that the action's result stands, so an agent does not repeat the action.
    assert result["observe_error"]["message"].startswith(
        "Only reading the screen afterwards failed; the rest of this result stands. ")
    assert len(phone.inputs) == 1


@pytest.mark.parametrize("problem", [
    RuntimeError("secret detail"), safety.SafetyError("secret detail"), OSError("secret detail"), subprocess.TimeoutExpired("secret detail", 1),
])
@pytest.mark.parametrize("where", ["read", "refs"])
def test_any_problem_while_observing_keeps_the_action_a_success(phone, monkeypatch, problem, where):
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise problem

    phone.on("uiautomator", OK_AND_CANCEL)
    if where == "read":
        monkeypatch.setattr(agent_tools, "capture_ui_summary", broken)
    else:
        monkeypatch.setattr(ui_refs, "assign", broken)
    result = ok("tap", TAP)
    assert result["ok"] is True and result["observe_error"]["error"] and len(phone.inputs) == 1
    if not isinstance(problem, OSError) and where == "refs":
        assert "secret detail" not in json.dumps(result)


def test_a_failed_action_is_not_observed(phone):
    phone.on("input tap", "", "device offline", 1)
    result = err("tap", TAP)
    assert result["error"] == "adb_error" and "observed" not in result and phone.ui_reads == 0


def test_observe_screenshot_returns_the_image_and_the_json(phone, monkeypatch):
    phone.on("uiautomator", OK_AND_CANCEL)
    monkeypatch.setattr(tools, "capture_shot", lambda *a, **k: Shot("aW1hZ2U=", {"width": 461, "height": 1024}, ((1, 1), b"0")))
    result, payload = call("key", {**DEVICE, "key": "HOME", "observe": "screenshot"})
    assert not result.is_error and [c.type for c in result.content] == ["image", "text"]
    assert result.content[0].data == "aW1hZ2U="
    assert payload["ok"] is True and payload["settled"] is True and payload["screenshot"]["width"] == 461
    assert payload["settled_by"] == "picture" and phone.ui_reads == 0
    assert "ui" not in payload and payload["content_trust"] == CONTENT_TRUST
    assert result.meta["adapt/api_version"]


def _shots(monkeypatch, clock, greys, took=0.4):
    taken = []

    def shoot(*args, **kwargs):
        clock.sleep(took)
        taken.append(greys(len(taken)))
        return Shot(f"shot{len(taken)}", {"width": 1, "height": 1}, ((10, 10), taken[-1]))

    monkeypatch.setattr(tools, "capture_shot", shoot)
    return taken


def test_a_picture_still_being_drawn_is_waited_for_and_the_settled_one_is_returned(phone, clock, monkeypatch):
    taken = _shots(monkeypatch, clock, lambda n: bytes([min(n, 2) * 50] * 100))
    result, payload = call("tap", {**TAP, "observe": "screenshot"})
    assert payload["settled"] is True and len(taken) == 4 and result.content[0].data == "shot4"


@pytest.mark.parametrize("took,most", [(0.4, 6), (2.0, 2), (4.0, 1)])
def test_a_moving_picture_is_reported_unsettled_within_the_limit(phone, clock, monkeypatch, took, most):
    taken = _shots(monkeypatch, clock, lambda n: bytes([n * 40] * 100), took)
    started = clock.now
    payload = call("tap", {**TAP, "observe": "screenshot"})[1]
    assert payload["settled"] is False and len(taken) <= most and clock.now - started < 5


def test_a_screen_without_labels_is_judged_by_its_picture(phone, clock, monkeypatch):
    phone.on("uiautomator", ui_xml(("", "a:id/canvas", "", (0, 0, 300, 100))))
    _shots(monkeypatch, clock, lambda n: bytes([n * 40] * 100))
    result = ok("tap", TAP)
    assert result["settled"] is False and result["settled_by"] == "picture" and result["ui"]["nodes"]


def test_a_cursor_does_not_unsettle_a_picture_but_a_line_of_text_does():
    still = Shot("", {}, ((108, 200), bytes(108 * 200)))
    cursor = Shot("", {}, ((108, 200), bytes([200] * 5) + bytes(108 * 200 - 5)))
    line = Shot("", {}, ((108, 200), bytes([200] * 30) + bytes(108 * 200 - 30)))
    assert same_picture(still, cursor) and not same_picture(still, line)
    assert not same_picture(still, Shot("", {}, ((108, 100), bytes(108 * 100))))


def _png(width=1000, height=2000):
    out = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(out, "PNG")
    return out.getvalue()


def test_a_region_keeps_every_pixel_up_to_the_limit(phone):
    phone.on("screencap", _png())
    result, payload = call("screenshot", {**DEVICE, "region": [100, 200, 900, 700]})
    assert (payload["width"], payload["height"], payload["scale"]) == (800, 500, 1.0) and payload["screen"] == [1000, 2000]
    with Image.open(io.BytesIO(base64.b64decode(result.content[0].data))) as image:
        assert image.size == (800, 500)
    payload = call("screenshot", {**DEVICE, "region": [0, 0, 1000, 2000]})[1]
    assert payload["height"] == 1568 and payload["scale"] == 0.784


@pytest.mark.parametrize("region", [[0, 0, 1001, 500], [500, 0, 400, 500], [0, 0, 10, 500]])
def test_a_region_outside_the_screen_is_refused_with_the_screen_size(phone, region):
    phone.on("screencap", _png())
    result = err("screenshot", {**DEVICE, "region": region})
    assert result["error"] == "invalid_params" and "1000 x 2000" in result["message"]


def test_a_failed_screenshot_keeps_the_action_a_success(phone, monkeypatch):
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no image")

    phone.on("uiautomator", OK_AND_CANCEL)
    monkeypatch.setattr(tools, "capture_shot", broken)
    result, payload = call("tap", {**TAP, "observe": "screenshot"})
    assert not result.is_error and [c.type for c in result.content] == ["text"]
    assert payload["ok"] is True and payload["observe_error"]["error"] == "screenshot_failed"


def test_cancelling_stops_the_observation(phone, monkeypatch):
    cancel = threading.Event()
    phone.show = lambda swipes, n: frame(n)
    phone.on_read = cancel.set
    # With a cancel event ADAPT starts commands through its own cancellable runner.
    monkeypatch.setattr(tools, "_run_cancellable", lambda argv, event, **kwargs: phone(argv, **kwargs))
    result = dispatch_tool_call("tap", TAP, cancel=cancel)
    assert result.is_error and json.loads(result.content[-1].text)["error"] == "cancelled"
    assert phone.ui_reads == 1


def test_the_lease_is_held_until_the_screen_was_read(phone, tmp_path, monkeypatch):
    leases = LeaseManager(tmp_path, holder_id="A")
    events: list[str] = []
    finish = leases.finish
    monkeypatch.setattr(leases, "finish", lambda key: (events.append("finish"), finish(key))[1])
    phone.on("uiautomator", OK_AND_CANCEL)
    phone.on_read = lambda: events.append("read")
    assert not dispatch_tool_call("tap", TAP, leases=leases).is_error
    assert events == ["read", "read", "finish"]


# --- match and suggestions ---------------------------------------------------------------------

def test_tap_with_match_modes(phone):
    phone.on("uiautomator", OK_AND_CANCEL)
    assert ok("ui_tap_text", {**DEVICE, "text": "cancel", "match": "ignore_case"})["tapped"] == [500, 230]
    assert ok("ui_tap_text", {**DEVICE, "resource_id": "id/ok", "match": "contains"})["tapped"] == [200, 230]


def test_no_match_suggests_without_tapping(phone):
    phone.on("uiautomator", OK_AND_CANCEL)
    result = err("ui_tap_text", {**DEVICE, "text": "cancel"})
    assert result["error"] == "ui_no_match" and result["suggestions"] == [{"text": "Cancel", "match": "ignore_case"}]
    assert result["available"] and result["content_trust"] == CONTENT_TRUST and result["failure"]["id"] == "app.ui_no_match"
    assert phone.inputs == []


def test_several_loose_matches_stay_ambiguous_and_can_be_tapped_by_ref(phone):
    phone.on("uiautomator", TWO_OKS)
    result = err("ui_tap_text", {**DEVICE, "text": "ok", "match": "contains"})
    assert result["error"] == "ui_ambiguous" and result["match_count"] == 2 and phone.inputs == []
    assert ok("ui_tap_text", {**DEVICE, "ref": result["matches"][1]["ref"]})["tapped"] == [250, 50]


def test_wait_uses_match(phone):
    phone.on("uiautomator", OK_AND_CANCEL)
    found = ok("ui_wait", {**DEVICE, "text": "CANC", "match": "contains", "timeout_s": 1})
    assert found["met"] is True and found["selector"] == {"text": "CANC", "match": "contains"}
    assert ok("ui_wait", {**DEVICE, "text": "CANC", "timeout_s": 1})["met"] is False


# --- scroll_to ---------------------------------------------------------------------------------

def page(*rows: str) -> str:
    items = "".join(
        f'<node index="{i}" text="{row}" resource-id="" class="android.widget.TextView" content-desc="" clickable="true" '
        f'visible-to-user="true" scrollable="false" bounds="[0,{400 + i * 200}][1080,{600 + i * 200}]" />'
        for i, row in enumerate(rows))
    return ('<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0"><node index="0" text="" resource-id="" '
            'class="androidx.recyclerview.widget.RecyclerView" content-desc="" clickable="false" visible-to-user="true" '
            f'scrollable="true" bounds="[0,0][1080,2400]">{items}</node></hierarchy>')


def test_scroll_to_scrolls_until_the_element_shows_then_taps_it(phone):
    phone.show = lambda swipes, n: page(f"Row {swipes}", f"Row {swipes + 1}")
    result = ok("ui_tap_text", {**DEVICE, "text": "Row 4", "scroll_to": True})
    assert (result["scrolls"], result["scroll_ended"], result["tapped"]) == (3, "found", [540, 700])
    assert [c.split()[2] for c in phone.inputs] == ["swipe"] * 3 + ["tap"]
    for command in phone.inputs[:3]:
        x1, y1, x2, y2, _ = map(int, command.split()[3:])
        assert 108 <= x1 == x2 <= 972 and 240 <= y2 < y1 <= 2112


def test_scroll_to_does_not_scroll_when_the_element_is_already_there(phone):
    phone.show = lambda swipes, n: page("Row 0")
    result = ok("ui_tap_text", {**DEVICE, "text": "Row 0", "scroll_to": True})
    assert "scrolls" not in result and len(phone.inputs) == 1


def test_scroll_to_stops_at_the_end_of_the_list_and_taps_nothing(phone):
    phone.show = lambda swipes, n: page(f"Row {min(swipes, 2)}")
    result = err("ui_tap_text", {**DEVICE, "text": "row 1", "index": 0, "scroll_to": True})
    assert result["error"] == "ui_no_match" and (result["scrolls"], result["scroll_ended"]) == (3, "end_of_list")
    assert {"text": "Row 1", "match": "ignore_case"} in result["suggestions"]  # seen on the way
    assert all(c.startswith("shell input swipe") for c in phone.inputs)


def test_scroll_to_gives_up_after_the_swipe_limit(phone):
    phone.show = lambda swipes, n: page(f"Row {n}")
    result = err("ui_tap_text", {**DEVICE, "text": "Nowhere", "scroll_to": True})
    assert (result["scrolls"], result["scroll_ended"]) == (agent_tools.MAX_SCROLLS, "limit") and agent_tools.MAX_SCROLLS == 8


def test_scroll_to_starts_no_swipe_after_its_time_limit(phone, clock):
    phone.show = lambda swipes, n: page(f"Row {n}")
    phone.on_read = lambda: clock.sleep(15)
    result = err("ui_tap_text", {**DEVICE, "text": "Nowhere", "scroll_to": True})
    assert result["scroll_ended"] == "limit" and result["scrolls"] == 3


def test_scroll_to_waits_for_the_list_to_stand_still(phone):
    pages = {1: page("Row 0"), 2: page("Filler", "Filler 2", "Goal")}  # still rolling at the second read
    phone.show = lambda swipes, n: pages.get(n, page("Goal"))
    assert ok("ui_tap_text", {**DEVICE, "text": "Goal", "scroll_to": True})["tapped"] == [540, 500]


# --- ref ---------------------------------------------------------------------------------------

def read_refs() -> dict[str, str]:
    return {n["text"]: n["ref"] for n in ok("ui_summary", DEVICE)["nodes"]}


def test_a_ref_from_ui_summary_taps_its_element(phone):
    phone.on("uiautomator", OK_AND_CANCEL)
    result = ok("ui_tap_text", {**DEVICE, "ref": read_refs()["Cancel"]})
    assert result["tapped"] == [500, 230] and result["matched"]["text"] == "Cancel"


@pytest.mark.parametrize("after", [
    ui_xml(("OK", "com.example.app:id/ok", "", (100, 200, 300, 260))),
    ui_xml(("Delete", "com.example.app:id/cancel", "", (400, 200, 600, 260))),
    ui_xml(("Cancel", "com.example.app:id/cancel", "", (400, 900, 600, 960))),
], ids=["gone", "other-text", "moved"])
def test_a_changed_element_is_never_tapped(phone, after):
    phone.on("uiautomator", OK_AND_CANCEL)
    ref = read_refs()["Cancel"]
    phone.on("uiautomator", after)
    result = err("ui_tap_text", {**DEVICE, "ref": ref})
    assert result["error"] == "ui_ref_stale" and phone.inputs == []
    assert result["failure"]["id"] in GUIDES and result["failure"]["id"] != "internal.unclassified"
    assert result["failure"]["retry"] == "with_changed_arguments"


def test_a_ref_is_refused_on_another_phone_and_when_too_old(phone, clock):
    phone.listing = TWO_READY
    phone.on("uiautomator", OK_AND_CANCEL)
    ref = read_refs()["OK"]
    assert err("ui_tap_text", {"device": "SERIAL_B", "ref": ref})["error"] == "ui_ref_stale"
    clock.now += ui_refs.TTL_SECONDS + 1
    assert err("ui_tap_text", {**DEVICE, "ref": ref})["error"] == "ui_ref_stale"
    assert phone.inputs == []


@pytest.mark.parametrize("extra", [{"text": "OK"}, {"resource_id": "a:id/b"}])
def test_ref_is_used_alone(phone, extra):
    result = err("ui_tap_text", {**DEVICE, "ref": "e1", **extra})
    assert result["error"] == "invalid_params" and set(result["invalid_arguments"]) == {"ref", *extra}
    assert phone.calls == []


# --- invalid arguments, access -----------------------------------------------------------------

@pytest.mark.parametrize("args,wrong", [
    ({"x": 1, "y": "2"}, ["y"]),
    ({"x": 1}, ["y"]),
    ({"x": 1, "y": 2, "observe": "video"}, ["observe"]),
    ({"x": 1, "y": 2, "private_name": 1}, ["unknown"]),
    ({"x": -1, "y": 2, "display": -1}, ["x", "display"]),
])
def test_invalid_params_names_the_wrong_arguments(phone, args, wrong):
    result = err("tap", {**DEVICE, **args})
    assert result["error"] == "invalid_params" and result["invalid_arguments"] == wrong
    assert "private_name" not in json.dumps(result) and phone.calls == []


def test_observe_does_not_open_acting_tools_to_a_read_only_session(phone):
    result = err("ui_tap_text", {**DEVICE, "text": "OK", "observe": "ui"}, AccessPolicy(read_only=True))
    assert result["error"] == "access_denied" and phone.calls == []
