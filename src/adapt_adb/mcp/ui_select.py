"""Pure helpers for `ui_tap_text`, `ui_wait` and `observe`: matching, suggestions, scrolling, settling.

Nothing here runs adb. Every function works on the node list `ui_summary` produces.
"""

from __future__ import annotations

import difflib
from typing import Any

from adapt_adb.render.ui_summary import STATE_KEYS, ancestors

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


# The box that holds both elements may cover at most this part of the screen's height: a bigger one
# is a page or a list, not a row or a card.
MAX_NEAR_PART = 0.5


def near(nodes: list[dict[str, Any]], tree: dict[str, Any], matches: list[dict[str, Any]], label: str,
         mode: str = "exact", screen: list[int] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """The matches in the same row or card as the element labelled `label`: (them, why there is none).

    Decided by which element holds which on the screen, never by distance: in a list of cards the
    closest button often belongs to the next card. Of all matches, the ones that share the innermost
    box with the label count; a box that scrolls, is a window's root or is very tall does not.
    """
    element = {id(node): number for node, number in zip(nodes, tree["ids"])}
    anchors = select(nodes, label, None, mode)
    if not anchors:
        return [], "no_anchor"
    boxes = [screen] if screen else [n["bounds"] for n in nodes]
    height = max(b[3] for b in boxes) - min(b[1] for b in boxes)
    chains = {id(node): ancestors(tree, element[id(node)]) for node in nodes}
    scrollable = set(tree["scrollable"])
    best: list[dict[str, Any]] = []
    depth = 0
    for match in matches:
        reach = 0
        for anchor in anchors:
            if anchor is match:
                continue
            holders = set(chains[id(anchor)])
            box = next((held for held in chains[id(match)] if held in holders), None)
            if box is None or box in scrollable or tree["parents"][box] < 0:
                continue
            inside = [n["bounds"] for n in nodes if box in chains[id(n)]]
            if max(b[3] for b in inside) - min(b[1] for b in inside) > MAX_NEAR_PART * height:
                continue
            reach = max(reach, len(ancestors(tree, box)))
        if reach > depth:
            best, depth = [match], reach
        elif reach and reach == depth:
            best.append(match)
    return best, None if best else "not_together"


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
    """What makes two reads of the screen the same: every node's labels, class, place and state."""
    return tuple((n["text"], n["content_desc"], n["resource_id"], n["class"], tuple(n["bounds"]), *(n.get(key) for key in STATE_KEYS))
                 for n in nodes)


def unmet(nodes: list[dict[str, Any]], require: list[str], forbid: list[str]) -> tuple[list[str], list[str]]:
    """(words of `require` no label on the screen contains, words of `forbid` one does); any case."""
    labels = [str(n.get(key, "")).casefold() for n in nodes for key in ("text", "content_desc", "label")]

    def shown(words: str) -> bool:
        return any(words.casefold() in label for label in labels)

    return [words for words in require if not shown(words)], [words for words in forbid if shown(words)]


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
