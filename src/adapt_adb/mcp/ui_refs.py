"""Short names (`e12`) for elements a reading of the screen returned, so an agent can tap one.

A ref belongs to one phone and one reading. The numbers never repeat while the server runs, so a
ref from an earlier reading can never mean an element of a later one. Refs are kept in memory
only, for a few minutes and in a bounded number, and are never written anywhere. A ref is not
trusted on its own: `ui_tap_text` reads the screen again and taps only if `find_again` finds the
same element at nearly the same place.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

REF_PATTERN = r"^e[1-9][0-9]{0,8}$"
TTL_SECONDS = 300
MAX_REFS = 1000
# How far (in pixels) an element's centre may have moved, and never more than half its own size.
MAX_SHIFT = 48
MIN_SHIFT = 8

_IDENTITY = ("resource_id", "class", "text", "content_desc")
_CLOCK = time.monotonic
_LOCK = threading.Lock()
_REFS: OrderedDict[str, _Entry] = OrderedDict()
# A random start: a ref remembered from before a server restart is then almost surely unknown.
_next = 1 + secrets.randbelow(9000)


@dataclass(frozen=True)
class _Entry:
    serial: str
    identity: tuple[str, ...]
    bounds: tuple[int, int, int, int]
    made_at: float


def _identity(node: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(node[key]) for key in _IDENTITY)


def assign(serial: str, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of `nodes`, each with a new `ref` first."""
    global _next
    now = _CLOCK()
    named = []
    with _LOCK:
        for node in nodes:
            ref = f"e{_next}"
            _next += 1
            _REFS[ref] = _Entry(serial, _identity(node), tuple(node["bounds"]), now)
            named.append({"ref": ref, **node})
        while _REFS and (len(_REFS) > MAX_REFS or now - next(iter(_REFS.values())).made_at > TTL_SECONDS):
            _REFS.popitem(last=False)
    return named


def lookup(serial: str, ref: str) -> _Entry | None:
    """The element `ref` named on this phone, or None if it is unknown, too old or another phone's."""
    with _LOCK:
        entry = _REFS.get(ref)
    if entry is None or entry.serial != serial or _CLOCK() - entry.made_at > TTL_SECONDS:
        return None
    return entry


def find_again(entry: _Entry, nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The same element in a fresh reading: equal identity at nearly the same place, else None."""
    x1, y1, x2, y2 = entry.bounds
    limit_x = max(MIN_SHIFT, min(MAX_SHIFT, (x2 - x1) // 2))
    limit_y = max(MIN_SHIFT, min(MAX_SHIFT, (y2 - y1) // 2))
    centre = ((x1 + x2) // 2, (y1 + y2) // 2)
    near = []
    for node in nodes:
        dx, dy = abs(node["center"][0] - centre[0]), abs(node["center"][1] - centre[1])
        if _identity(node) == entry.identity and dx <= limit_x and dy <= limit_y:
            near.append((dx + dy, node))
    return min(near, key=lambda item: item[0])[1] if near else None


def clear() -> None:
    with _LOCK:
        _REFS.clear()
