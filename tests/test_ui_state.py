# ruff: noqa: F811
"""Icon names, element state, how much of a screen is returned, holding, conditions and what a menu covers (offline)."""

import subprocess
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from adapt_adb import flow, helper_jar, safety, touch
from adapt_adb.mcp import tools, ui_behind
from adapt_adb.render import ui_bridge, ui_summary
from tests.test_mcp_agent_tools import adb, err, ok, ui_xml  # noqa: F401  (a fixture)
from tests.test_mcp_observe import Phone, clock, phone  # noqa: F401  (fixtures)

DEVICE = {"device": "SERIAL_A"}
VIEW, TEXT = "android.view.View", "android.widget.TextView"


def node(bounds, *children, text="", desc="", cls=VIEW, **flags):
    x1, y1, x2, y2 = bounds
    extra = "".join(f' {name.replace("_", "-")}="{str(value).lower()}"' for name, value in flags.items())
    return f'<node text="{text}" content-desc="{desc}" class="{cls}"{extra} bounds="[{x1},{y1}][{x2},{y2}]">{"".join(children)}</node>'


def screen(*children):
    return "<hierarchy>" + node((0, 0, 1000, 2000), *children) + "</hierarchy>"


def icon(name, top, **flags):
    """An icon button as Compose describes it: the name sits on a plain element inside the button."""
    return node((0, top, 100, top + 100), node((20, top + 20, 80, top + 80), desc=name), clickable=True, **flags)


def many(count):
    return screen(*(node((0, i, 100, i + 1), text=f"Item {i}", cls=TEXT) for i in range(count)))


def raw(i, bounds, w=0, **fields):
    return {"i": i, "w": w, "text": "", "desc": "", "id": "", "cls": VIEW, "click": False, "bounds": list(bounds), **fields}


def window(number, bounds, title="", **more):
    return {"id": number, "type": "application", "package": "com.example.app", "title": title, "active": True, "bounds": list(bounds), **more}


def inputs(fake):
    return [c for c in fake.commands() if c.startswith("shell input") or "AdaptTouch" in c]


# --- names of icon buttons ------------------------------------------------------------------------


def test_an_icon_button_has_the_name_of_the_element_inside_it():
    nodes = ui_summary.parse_ui_summary(screen(icon("Watch A", 0), icon("Watch B", 100)))["nodes"]
    assert [n["label"] for n in nodes if n["clickable"]] == ["Watch A", "Watch B"]
    payload = {"windows": [window(1, (0, 0, 1000, 2000))], "parents": [-1, 0],
               "nodes": [raw(0, (0, 0, 100, 100), click=True), raw(1, (20, 20, 80, 80), desc="Watch A")]}
    assert [n.get("label") for n in ui_bridge.convert(payload)["nodes"]] == ["Watch A", None]


def test_an_icon_button_can_be_found_and_tapped_by_name(adb):
    adb.on("uiautomator", stdout=screen(icon("Watch A", 0), icon("Watch B", 100)))
    found = ok("ui_summary", {**DEVICE, "filter": "watch b"})
    assert found["matched"] == 2 and found["nodes"][0]["clickable"]
    assert ok("ui_tap_text", {**DEVICE, "text": "Watch B"})["tapped"] == [50, 150]


@pytest.mark.parametrize("body", [
    node((0, 0, 500, 100), node((0, 0, 400, 100), text="Save", cls=TEXT), desc="Save"),              # a layout around the text
    node((0, 0, 500, 100), node((0, 0, 400, 100), desc="Save"), desc="Save", clickable=True),        # one inside the button
    node((0, 0, 500, 100), node((0, 0, 400, 100), desc="Save"), desc="Save"),                        # two layouts
])
def test_a_layout_that_repeats_a_label_does_not_make_it_match_twice(adb, body):
    adb.on("uiautomator", stdout=screen(body))
    assert ok("ui_tap_text", {**DEVICE, "text": "Save"})["match_count"] == 1


# --- state ----------------------------------------------------------------------------------------


def test_state_is_named_only_where_it_says_something():
    nodes = ui_summary.parse_ui_summary(screen(
        node((0, 0, 9, 9), text="Plain", clickable=True, enabled=True, checked=False),
        node((0, 10, 9, 19), text="Off", clickable=True, enabled=False),
        node((0, 20, 9, 29), text="Switch", checkable=True, checked=True),
        node((0, 30, 9, 39), text="Tab", clickable=True, selected=True, long_clickable=True)))["nodes"]
    states = [{key: n[key] for key in ui_summary.STATE_KEYS if key in n} for n in nodes]
    assert states == [{}, {"enabled": False}, {"checked": True}, {"selected": True, "long_clickable": True}]
    payload = {"windows": [window(1, (0, 0, 1000, 2000))], "nodes": [
        raw(0, (0, 0, 9, 9), text="Plain", click=True), raw(1, (0, 10, 9, 19), text="Off", click=True, enabled=False),
        raw(2, (0, 20, 9, 29), text="Switch", check=True), raw(3, (0, 30, 9, 39), text="Tab", click=True, selected=True, long=True)]}
    states = [{key: n[key] for key in ui_summary.STATE_KEYS if key in n} for n in ui_bridge.convert(payload)["nodes"]]
    assert states == [{}, {"enabled": False}, {"checked": False}, {"selected": True, "long_clickable": True}]


def test_a_tap_on_a_switched_off_button_says_so_even_through_its_text(adb):
    off = node((0, 0, 500, 100), node((0, 0, 400, 100), text="Reset", cls=TEXT), clickable=True, enabled=False)
    live = node((0, 200, 500, 300), node((0, 200, 400, 300), text="Apply", cls=TEXT), clickable=True)
    adb.on("uiautomator", stdout=screen(off, live))
    assert "switched off" in ok("ui_tap_text", {**DEVICE, "text": "Reset", "observe": "ui"})["warning"]
    assert "warning" not in ok("ui_tap_text", {**DEVICE, "text": "Apply"})
    assert [n.get("enabled") for n in ok("ui_summary", {**DEVICE, "compact": True})["nodes"]] == [False, None]


def test_a_switch_that_flips_counts_as_a_change_of_the_screen(phone, clock):
    def show(_, reads):
        return screen(node((0, 0, 9, 9), text="Wi-Fi", checkable=True, checked=reads > 1))
    phone.show = show
    result = ok("tap", {**DEVICE, "x": 1, "y": 1, "observe": "ui"})
    assert result["settled"] is True and result["ui"]["nodes"][0]["checked"] is True and phone.ui_reads == 3


# --- how much of the screen is returned -----------------------------------------------------------


def test_a_cut_list_says_so_and_max_nodes_gets_the_rest(adb):
    adb.on("uiautomator", stdout=many(120))
    short = ok("ui_summary", DEVICE)
    assert (len(short["nodes"]), short["total"], short["truncated"]) == (80, 120, True)
    full = ok("ui_summary", {**DEVICE, "max_nodes": 200})
    assert (len(full["nodes"]), full["total"], full["truncated"]) == (120, 120, False)
    assert "tree" not in full
    found = ok("ui_summary", {**DEVICE, "filter": "item", "max_nodes": 5})
    assert (len(found["nodes"]), found["matched"], found["truncated"]) == (5, 120, True)
    assert ok("ui_summary", {**DEVICE, "filter": "item 11"})["truncated"] is False
    assert err("ui_summary", {**DEVICE, "max_nodes": 501})["error"] == "invalid_params"
    seen = ok("tap", {**DEVICE, "x": 1, "y": 1, "observe": "ui"})["ui"]
    assert (len(seen["nodes"]), seen["total"], seen["truncated"]) == (80, 120, True)


def test_a_reader_that_stopped_early_counts_as_cut():
    payload = {"windows": [window(1, (0, 0, 1000, 2000))], "nodes": [raw(0, (0, 0, 9, 9), text="A")], "truncated": True}
    assert ui_bridge.convert(payload)["truncated"] is True


def test_a_button_past_the_cut_is_named_and_a_named_button_keeps_its_name_at_the_cut():
    page = screen(node((0, 0, 9, 9), text="First", cls=TEXT), icon("Last", 100))
    assert ui_summary.parse_ui_summary(page, max_nodes=2)["nodes"][1]["label"] == "Last"


def test_the_whole_screen_must_settle_not_only_the_part_returned(phone, clock):
    """On a wide screen the second pane comes after the first 80 elements."""
    def show(_, reads):
        rows = [node((0, i, 100, i + 1), text=f"Item {i}", cls=TEXT) for i in range(90)]
        return screen(*rows, node((500, 0, 900, 50), text=f"Loading {min(reads, 3)}", cls=TEXT))
    phone.show = show
    assert ok("tap", {**DEVICE, "x": 1, "y": 1, "observe": "ui"})["settled"] is True and phone.ui_reads == 4


def test_compact_leaves_out_texts_a_button_already_names_and_they_can_still_be_tapped(adb):
    row = node((0, 0, 900, 100), node((0, 0, 400, 50), text="Alpha", cls=TEXT), node((0, 50, 400, 100), text="Online", cls=TEXT),
               node((700, 0, 800, 100), desc="Wi-Fi", checkable=True, checked=True), clickable=True)
    adb.on("uiautomator", stdout=screen(row, node((0, 200, 100, 250), text="Alone", cls=TEXT)))
    assert len(ok("ui_summary", DEVICE)["nodes"]) == 5
    assert [n["label"] for n in ok("ui_summary", {**DEVICE, "compact": True})["nodes"]] == ["Alpha | Online | Wi-Fi", "Wi-Fi", "Alone"]
    assert ok("ui_tap_text", {**DEVICE, "text": "Online"})["tapped"] == [200, 75]


# --- holding and double taps ----------------------------------------------------------------------


def test_holding_by_place_text_and_ref_and_in_a_step(adb):
    adb.on("uiautomator", stdout=ui_xml(("OK", "", "", (0, 0, 100, 100))))
    assert ok("tap", {**DEVICE, "x": 5, "y": 6, "hold_ms": 15000}) == {"ok": True, "tapped": [5, 6], "held_ms": 15000}
    assert ok("ui_tap_text", {**DEVICE, "text": "OK", "hold_ms": 800})["held_ms"] == 800
    ref = ok("ui_summary", DEVICE)["nodes"][0]["ref"]
    assert ok("ui_tap_text", {**DEVICE, "ref": ref, "hold_ms": 900})["ok"]
    assert ok("run_steps", {**DEVICE, "steps": [{"tool": "tap", "args": {"x": 7, "y": 8, "hold_ms": 700}}]})["ok"]
    assert inputs(adb) == ["shell input swipe 5 6 5 6 15000", "shell input swipe 50 50 50 50 800",
                           "shell input swipe 50 50 50 50 900", "shell input swipe 7 8 7 8 700"]


@pytest.mark.parametrize("name,args", [("tap", {"x": 5, "y": 6}), ("ui_tap_text", {"text": "OK"})])
def test_a_press_that_cannot_be_made_is_refused_before_any_command(adb, name, args):
    for bad in ({"hold_ms": 15001}, {"hold_ms": 0}, {"count": 3}, {"count": 2, "hold_ms": 500}, {"count": 2, "display": 7}):
        assert err(name, {**DEVICE, **args, **bad})["error"] == "invalid_params"
        if "display" not in bad:
            assert err("run_steps", {**DEVICE, "steps": [{"tool": name, "args": {**args, **bad}}]})["error"] == "invalid_params"
    assert adb.calls == []


def test_a_double_tap_uses_the_touch_helper_once(adb):
    bundle = helper_jar.load(touch.RESOURCE, "adapt-touch", "AdaptTouch.java", touch.ENTRY)
    adb.on("sha256sum", stdout=f"{bundle.sha256}  {bundle.remote_path}\n")
    adb.on("app_process", stdout="ADAPT_TOUCH ok 101\n")
    adb.on("uiautomator", stdout=ui_xml(("OK", "", "", (0, 0, 100, 100))))
    assert ok("tap", {**DEVICE, "x": 5, "y": 6, "count": 2}) == {"ok": True, "tapped": [5, 6], "taps": 2}
    assert ok("ui_tap_text", {**DEVICE, "text": "OK", "count": 2})["taps"] == 2
    sent = [c for c in adb.actions if "org.adaptadb.touch.AdaptTouch" in c]
    assert [c[-4:] for c in sent] == [["doubletap", "0", "5", "6"], ["doubletap", "0", "50", "50"]]
    assert all(safety.match_agent_shell_shape(c[1:]) == "touch_double_tap" for c in sent)


# --- conditions -----------------------------------------------------------------------------------


PAGE = screen(node((0, 0, 900, 50), text="Test project", cls=TEXT), node((0, 100, 900, 200), text="Delete", clickable=True))


def test_a_tap_goes_ahead_only_when_the_screen_meets_its_conditions(adb):
    adb.on("uiautomator", stdout=PAGE)
    assert ok("ui_tap_text", {**DEVICE, "text": "Delete", "require": ["test PROJECT"], "forbid": ["Production"]})["ok"]
    assert len(inputs(adb)) == 1
    missing = err("ui_tap_text", {**DEVICE, "text": "Delete", "require": ["Test project", "Staging"]})
    assert missing["error"] == "ui_condition_not_met" and missing["missing"] == ["Staging"] and missing["found"] == []
    assert missing["failure"]["id"] == "app.ui_condition_not_met"
    found = err("ui_tap_text", {**DEVICE, "text": "Delete", "forbid": ["Test"]})
    assert found["found"] == ["Test"] and len(inputs(adb)) == 1


def test_forbid_is_never_assumed_on_a_screen_that_was_not_read_to_the_end(adb):
    adb.on("uiautomator", stdout=many(501))
    assert "could not be checked" in err("ui_tap_text", {**DEVICE, "text": "Item 1", "forbid": ["Production"]})["message"]
    assert ok("ui_tap_text", {**DEVICE, "text": "Item 1", "require": ["Item 2"]})["ok"]


def test_conditions_are_checked_on_the_screen_scrolled_to(phone, clock):
    top, bottom = screen(node((0, 0, 900, 50), text="Production", cls=TEXT)), PAGE
    phone.show = lambda swipes, _: bottom if swipes else top
    result = ok("ui_tap_text", {**DEVICE, "text": "Delete", "scroll_to": True, "forbid": ["Production"], "require": ["Test project"]})
    assert result["scrolls"] == 1 and result["tapped"] == [450, 150]


def test_conditions_work_in_steps_and_flows(adb):
    adb.on("uiautomator", stdout=PAGE)
    step = {"tool": "ui_tap_text", "args": {"text": "Delete", "require": ["Staging"]}}
    failed = err("run_steps", {**DEVICE, "steps": [step]})
    assert failed["failed_step"]["error"]["error"] == "ui_condition_not_met" and inputs(adb) == []
    source = flow.parse_flow_bytes(
        b'{"schema": "adapt.flow/1", "name": "x", "variables": ["ITEM"], "steps": '
        b'[{"tool": "ui_tap_text", "args": {"text": "Delete", "require": ["${ITEM}"], "forbid": ["Production"]}}]}')
    assert flow.bind_flow(source, {"ITEM": "Test project"})[0]["args"]["require"] == ["Test project"]
    for bad in ([], "Test", [""], [5], ["a"] * 9):
        with pytest.raises(flow.FlowValidationError):
            flow.validate_steps([{"tool": "ui_tap_text", "args": {"text": "Delete", "forbid": bad}}])


# --- what a menu covers ---------------------------------------------------------------------------


@pytest.fixture
def pages(monkeypatch):
    ui_behind.clear()
    now = [100.0]
    monkeypatch.setattr(ui_behind, "_CLOCK", lambda: now[0])
    yield now
    ui_behind.clear()


def reading(*windows, labels=("Alpha", "Beta")):
    nodes = [raw(i, (0, i, 9, i + 1), text=text) for i, text in enumerate(labels)]
    return ui_bridge.convert({"windows": list(windows), "nodes": nodes})


FULL, SMALL = (0, 0, 1000, 2000), (100, 300, 500, 700)


def test_a_menu_names_the_page_behind_it(pages):
    assert "behind" not in ui_behind.add("A", reading(window(1, FULL, "Home")))
    pages[0] += 4
    menu = ui_behind.add("A", reading(window(2, SMALL, "Pop-Up Window"), labels=("Rename",)))
    assert menu["behind"] == {"title": "Home", "labels": ["Alpha", "Beta"], "seen_s_ago": 4.0}
    # A menu on a dialog still names the page, and another phone knows nothing of it.
    assert ui_behind.add("A", reading(window(3, (200, 400, 300, 500))))["behind"]["title"] == "Home"
    assert "behind" not in ui_behind.add("B", reading(window(2, SMALL)))


@pytest.mark.parametrize("change", [
    {"package": "com.example.other"},   # another app's window
    {"id": 1},                          # the same window, made smaller
    {"bounds": list(FULL)},             # a full page of its own
])
def test_other_windows_are_not_taken_for_a_menu(pages, change):
    ui_behind.add("A", reading(window(1, FULL)))
    assert "behind" not in ui_behind.add("A", reading({**window(2, SMALL), **change}))


def test_an_old_page_or_one_still_on_the_screen_is_not_behind(pages):
    ui_behind.add("A", reading(window(1, FULL)))
    beside = reading(window(2, SMALL), window(1, FULL, active=False))
    assert "behind" not in ui_behind.add("A", beside)
    ui_behind.add("A", reading(window(1, FULL)))
    pages[0] += ui_behind.TTL_SECONDS + 1
    assert "behind" not in ui_behind.add("A", reading(window(2, SMALL)))


# --- rotation and fold state ----------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    (
        (
            "Display: mDisplayId=0 rootTasks=8\n init=1768x2208 cur=2208x1768 app=1x1\n mCurrentRotation=ROTATION_270\n"
            "Display: mDisplayId=2\n cur=800x600\n mCurrentRotation=ROTATION_90\n"
        ),
        {"current": {"width": 2208, "height": 1768}, "rotation": 270},
    ),
    ("Display: mDisplayId=0 (organized)\n cur=1344x2992\n mCurrentRotation=1\n", {"current": {"width": 1344, "height": 2992}, "rotation": 90}),
    ("Display: mDisplayId=0\nDisplay: mDisplayId=2\n cur=800x600\n", {}),
    ("mShowingLockscreen=false\n", {}),
])
def test_the_size_in_the_present_rotation(text, expected):
    assert tools._current_screen(text) == expected


@pytest.mark.parametrize("out,code,expected", [
    ("Committed state: DeviceState{identifier=3, name='OPEN', app_accessible=true}\n", 0, "OPEN"),
    ("Committed state: DeviceState{identifier=0, name='DEFAULT', app_accessible=true}\n", 0, None),
    ("Committed state: DeviceState{identifier=3, name='OPEN'}\n", 1, None),
    ("cmd: Can't find service: device_state\n", 0, None),
])
def test_the_fold_state_of_a_foldable_only(monkeypatch, out, code, expected):
    monkeypatch.setattr(tools, "run_adb", lambda *a, **k: subprocess.CompletedProcess([], code, out, ""))
    assert tools._fold_state(Path("adb"), "SERIAL") == expected
