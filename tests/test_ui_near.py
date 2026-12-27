# ruff: noqa: F811
"""Labels of clickable boxes, `near`, and the short and filtered screen summaries (offline)."""

import pytest

pytest.importorskip("mcp")

from adapt_adb.mcp import agent_tools, tools, ui_select
from adapt_adb.render import ui_bridge, ui_summary
from tests.test_mcp_agent_tools import adb, err, ok  # noqa: F401  (a fixture)
from tests.test_mcp_observe import clock  # noqa: F401  (a fixture)

DEVICE = {"device": "SERIAL_A"}


def node(bounds, *children, text="", desc="", rid="", click=False, scroll=False, cls="android.widget.FrameLayout"):
    x1, y1, x2, y2 = bounds
    return (f'<node text="{text}" content-desc="{desc}" resource-id="{rid}" class="{cls}" clickable="{str(click).lower()}" '
            f'scrollable="{str(scroll).lower()}" bounds="[{x1},{y1}][{x2},{y2}]">{"".join(children)}</node>')


def card(top, name, *buttons, click=False):
    """The name at the top and the buttons at the bottom, so a button is closer to the NEXT card's name."""
    return node((0, top, 1000, top + 300), node((0, top, 1000, top + 40), text=name, cls="android.widget.TextView"),
                *(node((x, top + 250, x + 200, top + 300), text=label, click=True) for x, label in enumerate(buttons)), click=click)


def screen(*cards, scroll=True):
    return ("<hierarchy>" + node((0, 0, 1000, 2000), node((0, 0, 1000, 2000), *cards, scroll=scroll)) + "</hierarchy>")


SERVERS = screen(card(0, "Alpha", "Start", "Delete"), card(300, "Beta", "Start", "Delete"), card(600, "Gamma", "Start"))


def tapped(phone):
    return [c for c in phone.commands() if c.startswith("shell input tap")]


@pytest.mark.parametrize("name,y", [("Alpha", 275), ("Beta", 575)])
def test_near_picks_the_button_of_the_same_card_not_the_closest_one(adb, name, y):
    adb.on("uiautomator", stdout=SERVERS)
    result = ok("ui_tap_text", {**DEVICE, "text": "Delete", "near": name})
    assert result["tapped"][1] == y and len(tapped(adb)) == 1


def test_near_never_reaches_into_another_card(adb):
    """Gamma has no Delete: the only box that holds both is the list."""
    adb.on("uiautomator", stdout=SERVERS)
    result = err("ui_tap_text", {**DEVICE, "text": "Delete", "near": "Gamma"})
    assert result["error"] == "ui_no_match" and result["reason"] == "not_together" and tapped(adb) == []
    result = err("ui_tap_text", {**DEVICE, "text": "Delete", "near": "Delta"})
    assert result["reason"] == "no_anchor" and tapped(adb) == []


def test_a_tall_box_that_does_not_scroll_is_no_card(adb):
    adb.on("uiautomator", stdout=screen(node((0, 0, 1000, 1900), card(0, "Alpha"), card(1500, "Beta", "Delete")), scroll=False))
    assert err("ui_tap_text", {**DEVICE, "text": "Delete", "near": "Alpha"})["reason"] == "not_together"


def test_two_equal_buttons_in_the_card_stay_ambiguous(adb):
    adb.on("uiautomator", stdout=screen(card(0, "Alpha", "Start", "Start"), card(300, "Beta", "Start")))
    result = err("ui_tap_text", {**DEVICE, "text": "Start", "near": "Alpha"})
    assert result["error"] == "ui_ambiguous" and result["match_count"] == 2 and tapped(adb) == []


def test_near_in_waits_and_steps_and_what_it_cannot_be_combined_with(adb, clock):
    adb.on("uiautomator", stdout=SERVERS)
    assert ok("ui_wait", {**DEVICE, "text": "Delete", "near": "Beta", "timeout_s": 2})["met"] is True
    assert ok("ui_wait", {**DEVICE, "text": "Delete", "near": "Gamma", "timeout_s": 2})["met"] is False
    assert ok("run_steps", {**DEVICE, "steps": [{"tool": "ui_tap_text", "args": {"text": "Delete", "near": "Beta"}}]})["ok"]
    before = len(tapped(adb))
    for bad in ({"text": "Delete", "near": "Beta", "scroll_to": True}, {"ref": "e1", "near": "Beta"}):
        assert err("ui_tap_text", {**DEVICE, **bad})["error"] == "invalid_params"
    assert len(tapped(adb)) == before


def test_a_clickable_box_gets_the_text_inside_it_but_not_that_of_a_button_in_it():
    nodes = ui_summary.parse_ui_summary(screen(card(0, "Alpha", "Start", click=True)))["nodes"]
    box = next(n for n in nodes if n["clickable"] and not n["text"])
    assert box["label"] == "Alpha" and all("label" not in n for n in nodes if n is not box)


def test_both_screen_readers_describe_the_same_tree():
    payload = {"windows": [{"type": "application", "active": True, "bounds": [0, 0, 1000, 2000]}],
               "parents": [-1, 0, 1, 2], "scrollable": [1],
               "nodes": [{"i": 2, "text": "", "cls": "android.view.View", "click": True, "bounds": [0, 0, 1000, 300], "w": 0},
                         {"i": 3, "text": "Alpha", "cls": "android.widget.TextView", "bounds": [0, 0, 1000, 40], "w": 0}]}
    read = ui_bridge.convert(payload, tree=True)
    assert read["nodes"][0]["label"] == "Alpha" and read["tree"]["ids"] == [2, 3] and read["tree"]["scrollable"] == [1]
    assert "tree" not in ui_bridge.convert(payload)
    assert ui_select.near(read["nodes"], read["tree"], [read["nodes"][0]], "Alpha", screen=[0, 0, 1000, 2000]) == ([read["nodes"][0]], None)


def test_a_compact_and_filtered_summary(adb):
    adb.on("uiautomator", stdout=SERVERS)
    full = ok("ui_summary", DEVICE)
    small = ok("ui_summary", {**DEVICE, "compact": True})
    assert len(small["nodes"]) == len(full["nodes"]) and "class" in full["nodes"][0]
    assert set(small["nodes"][1]) == {"ref", "label", "center", "clickable"}
    found = ok("ui_summary", {**DEVICE, "filter": "DELETE"})
    assert [n["text"] for n in found["nodes"]] == ["Delete", "Delete"] and (found["matched"], found["searched"]) == (2, len(full["nodes"]))
    assert ok("ui_tap_text", {**DEVICE, "ref": found["nodes"][1]["ref"]})["tapped"][1] == 575


def test_ui_wait_starts_no_look_it_cannot_finish(adb, clock, monkeypatch):
    looks = []

    def read(*args, **kwargs):
        looks.append(kwargs["deadline"] - clock.now)
        clock.sleep(0.9)
        return {"nodes": []}

    monkeypatch.setattr(agent_tools, "_ui_read", read)
    started = clock.now
    result = ok("ui_wait", {**DEVICE, "text": "Later", "timeout_s": 3})
    assert result["met"] is False and clock.now - started <= 3 and len(looks) == 2 and looks[1] >= 0.9


def test_no_second_reader_starts_after_the_deadline(adb, clock):
    read = agent_tools._ui_read(tools.resolve_adb(), "SERIAL_A", allow_device_file=True, deadline=clock.now - 1)
    assert read["error"] == "ui_dump_failed" and read["reason"] == "timeout" and adb.calls == []
