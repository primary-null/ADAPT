"""Matching, suggestions, scrolling geometry and element refs (`ui_select`, `ui_refs`). Pure functions."""

from __future__ import annotations

import re
from typing import Any

import pytest

from adapt_adb.mcp import ui_refs, ui_select
from adapt_adb.render.ui_summary import _helper_geometry, parse_ui_summary


def node(text: str = "", rid: str = "", desc: str = "", bounds: tuple[int, int, int, int] = (0, 0, 200, 100), cls: str = "Button") -> dict[str, Any]:
    x1, y1, x2, y2 = bounds
    return {"text": text, "content_desc": desc, "resource_id": rid, "class": cls, "clickable": True,
            "bounds": list(bounds), "center": [(x1 + x2) // 2, (y1 + y2) // 2]}


SCREEN = [
    node("Sign in", "com.example.app:id/sign_in"),
    node("Sign in with a code", "com.example.app:id/code"),
    node("", "com.example.app:id/settings_button", "Settings"),
    node("Datenschutz", "com.example.app:id/privacy"),
]


@pytest.mark.parametrize("text,mode,expected", [
    ("Sign in", "exact", ["Sign in"]),
    ("sign in", "exact", []),
    ("SIGN IN", "ignore_case", ["Sign in"]),
    ("sign", "ignore_case", []),
    ("SIGN", "contains", ["Sign in", "Sign in with a code"]),
    ("setting", "contains", [""]),
    ("settings", "ignore_case", [""]),
])
def test_match_modes_on_text_and_description(text, mode, expected):
    assert [n["text"] for n in ui_select.select(SCREEN, text, None, mode)] == expected


def test_match_modes_on_resource_ids_and_empty_labels():
    assert len(ui_select.select(SCREEN, None, "com.example.app:id/code")) == 1
    assert ui_select.select(SCREEN, None, "id/code") == []
    assert len(ui_select.select(SCREEN, None, "ID/CODE", "contains")) == 1
    assert ui_select.select([node()], "x", None, "contains") == []


def test_suggestions_are_ranked_bounded_and_name_the_match_that_would_hit():
    assert ui_select.suggest(SCREEN, "sign in", None)[:2] == [
        {"text": "Sign in", "match": "ignore_case"}, {"text": "Sign in with a code", "match": "contains"}]
    assert ui_select.suggest(SCREEN, "Setings", None) == [{"text": "Settings"}]  # similar only: no `match`
    assert ui_select.suggest(SCREEN, "zzzz", None) == []
    by_id = ui_select.suggest(SCREEN, None, "com.example.app:id/setting_buton")
    assert by_id[0] == {"resource_id": "com.example.app:id/settings_button"}
    assert len(ui_select.suggest([node(f"Item {i}") for i in range(30)], "item", None)) == ui_select.MAX_SUGGESTIONS


def test_every_suggested_match_value_really_finds_its_label():
    for wanted in ("sign in", "SETTINGS", "schutz", "Sign in"):
        for item in ui_select.suggest(SCREEN, wanted, None):
            if "match" in item:
                hits = ui_select.select(SCREEN, wanted, None, item["match"])
                assert any(item["text"] in (n["text"], n["content_desc"]) for n in hits)


# --- scrolling ---------------------------------------------------------------------------------

PORTRAIT = [0, 0, 1080, 2400]


def geometry(*scrollables: tuple[str, list[int]], screen=PORTRAIT, window=PORTRAIT) -> dict[str, Any]:
    return {"screen": screen, "window": window, "scrollables": [{"class": c, "bounds": b} for c, b in scrollables]}


@pytest.mark.parametrize("shape", [
    geometry(),
    geometry(("android.widget.ScrollView", PORTRAIT)),
    geometry(("RecyclerView", [0, 300, 1080, 2400])),
    geometry(screen=[0, 0, 2400, 1080], window=[0, 0, 2400, 1080]),
    geometry(screen=[0, 0, 1812, 2176], window=[906, 0, 1812, 2176]),
])
def test_scroll_swipes_stay_clear_of_the_gesture_edges_and_inside_the_area(shape):
    x1, y1, x2, y2 = ui_select.scroll_swipe(shape)
    width, height = shape["screen"][2], shape["screen"][3]
    area = shape["scrollables"][0]["bounds"] if shape["scrollables"] else shape["window"]
    assert x1 == x2 and y1 > y2  # straight up: the list moves down
    for x, y in ((x1, y1), (x2, y2)):
        assert 0.1 * width <= x <= 0.9 * width and 0.1 * height <= y <= 0.88 * height
        assert area[0] <= x < area[2] and area[1] <= y < area[3]


def test_the_largest_vertical_area_is_scrolled():
    swipe = ui_select.scroll_swipe(geometry(
        ("android.widget.HorizontalScrollView", [0, 0, 1080, 2000]), ("RecyclerView", [0, 1200, 1080, 2200]), ("ListView", [0, 300, 1080, 500])))
    assert 1200 <= swipe[3] < swipe[1] <= 2200


def test_no_swipe_without_room_or_geometry():
    assert ui_select.scroll_swipe(None) is None
    assert ui_select.scroll_swipe({}) is None
    assert ui_select.scroll_swipe(geometry(("ListView", [0, 1000, 1080, 1060]))) is None


def test_geometry_from_a_uiautomator_dump():
    xml = ('<hierarchy><node bounds="[0,0][1080,2400]" class="FrameLayout" scrollable="false">'
           '<node bounds="[0,300][1080,2300]" class="RecyclerView" scrollable="true" />'
           '<node bounds="[0,0][1080,300]" class="ListView" scrollable="true" visible-to-user="false" /></node></hierarchy>')
    assert parse_ui_summary(xml, geometry=True)["geometry"] == geometry(("RecyclerView", [0, 300, 1080, 2300]))
    assert "geometry" not in parse_ui_summary(xml)
    assert ui_select.scroll_swipe(parse_ui_summary("", geometry=True)["geometry"]) is None


def test_geometry_from_the_helper_leaves_out_an_open_keyboard():
    app = {"type": "application", "active": True, "bounds": PORTRAIT}
    keyboard = {"type": "input_method", "active": False, "bounds": [0, 1500, 1080, 2400]}
    assert _helper_geometry([app]) == geometry()
    assert _helper_geometry([app, keyboard]) == geometry(window=[0, 0, 1080, 1500])
    _, y1, _, y2 = ui_select.scroll_swipe(_helper_geometry([keyboard, app]))
    assert 240 <= y2 < y1 < 1500


# --- refs --------------------------------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ui_refs, "_CLOCK", lambda: now[0])
    ui_refs.clear()
    yield now
    ui_refs.clear()


def test_refs_are_short_unique_and_do_not_change_the_nodes(clock):
    first, second = ui_refs.assign("A", SCREEN), ui_refs.assign("A", SCREEN)
    refs = [n["ref"] for n in first + second]
    assert len(set(refs)) == 8 and all(re.fullmatch(ui_refs.REF_PATTERN, r) for r in refs)
    assert "ref" not in SCREEN[0]
    assert [{k: v for k, v in n.items() if k != "ref"} for n in first] == SCREEN


def test_a_ref_belongs_to_one_phone_and_expires(clock):
    ref = ui_refs.assign("A", SCREEN)[0]["ref"]
    assert ui_refs.lookup("A", ref) and ui_refs.lookup("B", ref) is None and ui_refs.lookup("A", "e999999999") is None
    clock[0] += ui_refs.TTL_SECONDS
    assert ui_refs.lookup("A", ref)
    clock[0] += 1
    assert ui_refs.lookup("A", ref) is None


def test_the_number_of_kept_refs_is_bounded(clock):
    first = ui_refs.assign("A", SCREEN)[0]["ref"]
    for _ in range(ui_refs.MAX_REFS // 4 + 1):
        last = ui_refs.assign("A", SCREEN)
    assert len(ui_refs._REFS) == ui_refs.MAX_REFS
    assert ui_refs.lookup("A", first) is None and ui_refs.lookup("A", last[0]["ref"])


@pytest.mark.parametrize("change,found", [
    ({}, True),
    ({"bounds": (20, 10, 220, 110)}, True),  # nudged
    ({"bounds": (0, 60, 200, 160)}, False),  # more than half its own height: another row's place
    ({"bounds": (400, 0, 600, 100)}, False),
    ({"text": "Delete"}, False),
    ({"rid": "com.example.app:id/other"}, False),
    ({"cls": "TextView"}, False),
    ({"desc": "Other"}, False),
])
def test_find_again_requires_the_same_element_at_nearly_the_same_place(clock, change, found):
    base = {"text": "Save", "rid": "com.example.app:id/save"}
    ref = ui_refs.assign("A", [node(**base)])[0]["ref"]
    fresh = node(**{**base, **change})
    assert (ui_refs.find_again(ui_refs.lookup("A", ref), [node("Other"), fresh]) is fresh) is found


def test_find_again_takes_the_nearest_of_equal_elements(clock):
    ref = ui_refs.assign("A", [node("Open", bounds=(0, 100, 200, 200))])[0]["ref"]
    near, far = node("Open", bounds=(0, 110, 200, 210)), node("Open", bounds=(0, 60, 200, 160))
    assert ui_refs.find_again(ui_refs.lookup("A", ref), [far, near]) is near
