"""Pure helpers for `ui_tap_text`, `ui_wait` and `observe`: matching, suggestions, scrolling, settling.

Nothing here runs adb. Every function works on the node list `ui_summary` produces.
"""

from __future__ import annotations

import difflib
from typing import Any

# How `text` or `resource_id` is compared. `contains` ignores case too.
MATCH_MODES = ("exact", "ignore_case", "contains")
MAX_SUGGESTIONS = 5
# Labels less alike than this are noise, not suggestions.
MIN_SIMILARITY = 0.5
_COMPARE_CHARS = 200

# Part of the screen's width and height kept free of swipes: Android's back gesture starts at the
# left and right edges, home and recents at the bottom, the notification shade at the top.
EDGE_X, EDGE_TOP, EDGE_BOTTOM = 0.10, 0.10, 0.12
# A swipe covers this part of the scrollable area, so consecutive screens overlap.
SWIPE_PART = 0.6
MIN_SWIPE_PIXELS = 80
_SIDEWAYS_CLASSES = ("HorizontalScrollView", "ViewPager", "HorizontalGridView")


def _hits(value: str, wanted: str, mode: str) -> bool:
    if not value:
        return False
    if mode == "exact":
        return value == wanted
    value, wanted = value.casefold(), wanted.casefold()
    return value == wanted if mode == "ignore_case" else wanted in value


def _labels(node: dict[str, Any], by_id: bool) -> tuple[str, ...]:
    return (node["resource_id"],) if by_id else (node["text"], node["content_desc"])


def select(nodes: list[dict[str, Any]], text: str | None, resource_id: str | None, mode: str = "exact") -> list[dict[str, Any]]:
    """The nodes whose text or content description (or resource id) matches, in screen order."""
    by_id = text is None
    wanted = str(resource_id if by_id else text)
    return [n for n in nodes if any(_hits(label, wanted, mode) for label in _labels(n, by_id))]


def _similarity(label: str, wanted: str) -> float:
    matcher = difflib.SequenceMatcher(None, label, wanted)
    return matcher.ratio() if matcher.quick_ratio() >= MIN_SIMILARITY else 0.0


def suggest(nodes: list[dict[str, Any]], text: str | None, resource_id: str | None, limit: int = MAX_SUGGESTIONS) -> list[dict[str, Any]]:
    """The labels closest to a request that matched nothing, best first.

    Each has the label under the selector's own name and, when a looser `match` value would have
    found it, that value. They are only reported: nothing is ever tapped because it looks similar.
    """
    by_id = text is None
    wanted = str(resource_id if by_id else text)
    folded = wanted.casefold()[:_COMPARE_CHARS]
    ranked: dict[str, tuple[int, float, str | None]] = {}
    for node in nodes:
        for label in _labels(node, by_id):
            if not label or label in ranked:
                continue
            mode = next((m for m in MATCH_MODES if _hits(label, wanted, m)), None)
            low = label.casefold()[:_COMPARE_CHARS]
            score = _similarity(low, folded)
            if by_id and "/" in low:
                score = max(score, _similarity(low.rsplit("/", 1)[1], folded.rsplit("/", 1)[-1]))
            if mode is not None or score >= MIN_SIMILARITY:
                ranked[label] = (MATCH_MODES.index(mode) if mode else len(MATCH_MODES), -score, mode)
    best = sorted(ranked.items(), key=lambda item: item[1][:2])[:limit]
    key = "resource_id" if by_id else "text"
    return [{key: label, **({"match": mode} if mode else {})} for label, (_, _, mode) in best]


def signature(nodes: list[dict[str, Any]]) -> tuple[Any, ...]:
    """What makes two reads of the screen the same: every node's labels, class and place."""
    return tuple((n["text"], n["content_desc"], n["resource_id"], n["class"], tuple(n["bounds"])) for n in nodes)


def _area(box: list[int]) -> int:
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def scroll_swipe(geometry: dict[str, Any] | None) -> tuple[int, int, int, int] | None:
    """(x1, y1, x2, y2) of an upward swipe that scrolls the main area down, or None if there is no room.

    The main area is the largest one Android reports as scrollable, else the active window. The
    swipe stays inside it and away from the screen's edges, where Android's own gestures start.
    """
    geometry = geometry or {}
    screen = geometry.get("screen")
    areas = [s["bounds"] for s in geometry.get("scrollables") or [] if not str(s["class"]).endswith(_SIDEWAYS_CLASSES)]
    area = max(areas, key=_area) if areas else geometry.get("window")
    if not screen or not area:
        return None
    width, height = screen[2] - screen[0], screen[3] - screen[1]
    left, right = max(area[0], screen[0] + int(width * EDGE_X)), min(area[2], screen[2] - int(width * EDGE_X))
    top, bottom = max(area[1], screen[1] + int(height * EDGE_TOP)), min(area[3], screen[3] - int(height * EDGE_BOTTOM))
    travel = int((bottom - top) * SWIPE_PART)
    if right <= left or travel < MIN_SWIPE_PIXELS or min(left, top) < 0:
        return None
    x, middle = (left + right) // 2, (top + bottom) // 2
    return x, middle + travel // 2, x, middle - travel // 2
