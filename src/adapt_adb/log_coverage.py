"""How far back the phone's log really goes, for a capture that asked for everything since a moment.

`logcat -T MARK` prints what is left of the log after MARK. Android keeps a small ring per buffer
(often 256 KB, a few minutes of a busy `main`), and nothing in logcat's output says that older
lines are already gone. So after a capture ADAPT asks each buffer for its oldest entry
(`logcat -d -b BUFFER -m 1`) and compares that with the requested start.

A quiet buffer such as `crash` may hold nothing older simply because nothing was logged. A late
first entry in an underfilled quiet buffer leaves coverage unknown.

Reads only. Asking comes after the capture: a line lost in between makes the answer too careful,
never too good.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

# Runs `adb -s SERIAL ARGS` and returns its text, or None when it did not work.
Ask = Callable[[list[str]], "str | None"]

DEFAULT_BUFFERS = ("main", "system", "crash")
# Every running phone writes to these all the time: a late first entry means older ones are gone.
_BUSY_BUFFERS = frozenset({"main", "system"})
# A substantially occupied quiet buffer is treated as a coverage gap when its oldest entry is late.
_FILLED = 0.5

_YEAR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\d*\s", re.MULTILINE)
_EPOCH_RE = re.compile(r"^\s*(\d{1,11}\.\d{3})\d*\s", re.MULTILINE)
_RING_RE = re.compile(
    r"^(\w+): ring buffer is ([\d.]+) ?([KMG]i?)?B \(([\d.]+) ?([KMG]i?)?B consumed", re.MULTILINE | re.IGNORECASE)
_UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
_TIME = "%Y-%m-%d %H:%M:%S.%f"


def _bytes(number: str, unit: str | None) -> float:
    return float(number) * _UNITS[(unit or "")[:1].lower()]


def parse_fill(text: str) -> dict[str, float]:
    """`logcat -g` output as buffer -> how full its ring is (0 to 1)."""
    fill = {}
    for name, size, size_unit, used, used_unit in _RING_RE.findall(text or ""):
        total = _bytes(size, size_unit)
        if total > 0:
            fill[name] = _bytes(used, used_unit) / total
    return fill


def _mark_time(mark: str, now: datetime) -> datetime | None:
    """A `log_mark` (which has no year) as a full time: the latest such moment that is not in the future."""
    for year in (now.year + 1, now.year, now.year - 1):
        try:
            moment = datetime.strptime(f"{year}-{mark}", _TIME)
        except ValueError:  # 29 February in a year without one
            continue
        if moment <= now + timedelta(days=1):  # the phone may be in another time zone
            return moment
    return None


def _short(moment: Any) -> str:
    return moment.strftime("%m-%d %H:%M:%S.") + f"{moment.microsecond // 1000:03d}" if isinstance(moment, datetime) else f"{moment:.3f}"


def _oldest(ask: Ask, buffer: str, epoch: bool) -> Any:
    """The buffer's oldest entry time, "" for an empty buffer, None when it could not be read."""
    text = ask(["logcat", "-d", "-b", buffer, "-v", "threadtime", "-v", "epoch" if epoch else "year", "-m", "1"])
    if text is None:
        return None
    match = (_EPOCH_RE if epoch else _YEAR_RE).search(text.replace("\r\n", "\n"))
    if match:
        try:
            return float(match.group(1)) if epoch else datetime.strptime(match.group(1), _TIME)
        except ValueError:
            return None
    rest = [line for line in text.splitlines() if line.strip() and not line.startswith("--------- ")]
    return None if rest else ""


def measure(ask: Ask, buffers: Sequence[str], since: str, *, epoch: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """Fields that say whether the log still reaches back to `since`.

    `since` is a `log_mark`, or with `epoch` the phone's clock in seconds. The result has `coverage`
    (`complete`, `gap` or `unknown`), `oldest_available` (from when on the log is complete, when
    known) and, for a gap, `coverage_gap` with the missing stretch and a sentence to act on.
    """
    wanted: Any = float(since) if epoch else _mark_time(since, now or datetime.now())
    late: dict[str, Any] = {}
    reached: list[Any] = []
    unread: list[str] = []
    fill: dict[str, float] | None = None
    for buffer in buffers:
        oldest = _oldest(ask, buffer, epoch)
        if oldest is None or wanted is None:
            unread.append(buffer)
        elif oldest == "":
            continue
        elif oldest <= wanted:
            reached.append(oldest)
        elif buffer in _BUSY_BUFFERS:
            late[buffer] = oldest
        else:
            if fill is None:
                fill = parse_fill(ask(["logcat", "-d", *[part for name in buffers for part in ("-b", name)], "-g"]) or "")
            if fill.get(buffer, 0) >= _FILLED:
                late[buffer] = oldest
            else:
                unread.append(buffer)
    if late:
        start = _short(max(late.values()))
        names = ", ".join(late)
        return {
            "coverage": "gap",
            "oldest_available": start,
            "coverage_gap": {
                "from": since, "to": start, "buffers": list(late),
                "message": f"The log does not reach back to `since`: the phone no longer has {names} entries from before {start}. "
                           "What happened earlier is unknown, not absent. Read the log sooner after a step, in shorter stretches.",
            },
        }
    result: dict[str, Any] = {"coverage": "unknown" if unread else "complete"}
    if reached and not unread:
        result["oldest_available"] = _short(max(reached))
    return result
