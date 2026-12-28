"""`behind`: what was on the page that a menu or dialog now covers.

While a pop-up is open Android describes only the pop-up, so a reading of the screen does not say
which page, or which item, it belongs to. ADAPT remembers the labels of the last full page it read
on each phone, in memory only and for a few minutes, and adds them to the reading of a pop-up.
They are what ADAPT saw then, not what the page shows now; `seen_s_ago` says how old they are.
"""

from __future__ import annotations

import threading
import time
from typing import Any

TTL_SECONDS = 300
MAX_PHONES = 16
MAX_LABELS = 40
MAX_LABEL_CHARS = 60

_CLOCK = time.monotonic
_LOCK = threading.Lock()
_PAGES: dict[str, dict[str, Any]] = {}


def _inside(inner: list[int], outer: list[int]) -> bool:
    """Whether `inner` lies within `outer` and is smaller."""
    return inner != outer and inner[0] >= outer[0] and inner[1] >= outer[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def _labels(nodes: list[dict[str, Any]]) -> list[str]:
    labels: dict[str, None] = {}
    for node in nodes:
        label = node["text"] or node["content_desc"]
        if label:
            labels.setdefault(label[:MAX_LABEL_CHARS])
        if len(labels) == MAX_LABELS:
            break
    return list(labels)


def add(serial: str, read: dict[str, Any]) -> dict[str, Any]:
    """`read` with `behind` when its active window covers the page read before; else remember this page.

    Only readings of ADAPT's own screen reader name their windows, so the others pass unchanged.
    """
    windows = read.get("windows") or []
    active = next((w for w in windows if w["active"] and w["type"] == "application" and "id" in w and "bounds" in w), None)
    if active is None:
        return read
    now = _CLOCK()
    with _LOCK:
        page = _PAGES.get(serial)
        if (page is not None and now - page["at"] <= TTL_SECONDS and page["package"] == active["package"]
                and page["id"] not in {w.get("id") for w in windows} and _inside(active["bounds"], page["bounds"])):
            return {**read, "behind": {"title": page["title"], "labels": page["labels"], "seen_s_ago": round(now - page["at"], 1)}}
        _PAGES.pop(serial, None)
        if len(_PAGES) >= MAX_PHONES:
            _PAGES.pop(next(iter(_PAGES)))
        nodes = [node for node in read["nodes"] if node.get("window") == active["index"]]
        _PAGES[serial] = {"id": active["id"], "package": active["package"], "title": active["title"],
                          "bounds": active["bounds"], "labels": _labels(nodes), "at": now}
    return read


def clear() -> None:
    with _LOCK:
        _PAGES.clear()
