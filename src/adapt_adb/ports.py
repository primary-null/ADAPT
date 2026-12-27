"""Port links between a phone and your computer, and a record of the ones ADAPT made.

adb keeps two kinds of link: `forward` (a port on your computer reaches the phone) and `reverse` (a
port on the phone reaches your computer). Other programs make them too, so ADAPT writes down each
link it opens and closes only those, and only while the phone still has exactly that link.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

from adapt_adb import metrics

DIRECTIONS = ("forward", "reverse")
MAX_RECORDED = 200
_PORT = re.compile(r"tcp:([1-9][0-9]{0,4})")
Runner = Callable[[list[str]], CompletedProcess[str]]


class PortLinkError(RuntimeError):
    """adb refused or could not answer; nothing else was changed."""

    failure_id = "adb.port_link_failed"


@dataclass(frozen=True)
class Link:
    """`listen` is on your computer for `forward`, on the phone for `reverse`; `target` is the other side."""

    device: str
    direction: str
    listen: str
    target: str


def valid_port(port: int) -> bool:
    return 1 <= port <= 65535


def parse_links(direction: str, device: str, text: str) -> list[Link]:
    """Rows of `forward --list` (every device) or `reverse --list` (one device)."""
    links = []
    for line in (text or "").splitlines():
        words = line.split()
        if len(words) != 3 or (direction == "forward" and words[0] != device):
            continue
        links.append(Link(device, direction, words[1], words[2]))
    return links


def read_links(run: Runner, device: str) -> list[Link]:
    found = []
    for direction in DIRECTIONS:
        proc = run(["-s", device, direction, "--list"])
        if proc.returncode != 0:
            raise PortLinkError(f"adb could not list the {direction} links of this phone.")
        found += parse_links(direction, device, proc.stdout)
    return found


def record_path() -> Path:
    return metrics.state_root() / "port-links.json"


def recorded(path: Path | None = None) -> list[Link]:
    """The links ADAPT opened. A missing or damaged file means none: then nothing is closed."""
    try:
        rows = json.loads((path or record_path()).read_text(encoding="utf-8"))
        links = [Link(**row) for row in rows]
    except (OSError, ValueError, TypeError):
        return []
    return [k for k in links if k.direction in DIRECTIONS and all(isinstance(v, str) for v in asdict(k).values())]


def _write(links: list[Link], path: Path | None = None) -> None:
    path = path or record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix="port-links-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump([asdict(link) for link in links[-MAX_RECORDED:]], stream, indent=1)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def open_link(run: Runner, device: str, direction: str, listen: int, target: int) -> dict[str, Any]:
    """Open one TCP link. A port already linked is never taken over."""
    link = Link(device, direction, f"tcp:{listen}", f"tcp:{target}")
    existing = next((k for k in read_links(run, device) if k.direction == direction and k.listen == link.listen), None)
    if existing == link:
        return {"opened": False, "link": asdict(link), "by_adapt": link in recorded()}
    if existing is not None:
        raise PortLinkError(f"Port {listen} is already linked to {existing.target}. ADAPT leaves that link as it is; use another port.")
    # Written down first: a link without a record would never be cleaned up.
    _write([*(k for k in recorded() if k != link), link])
    proc = run(["-s", device, direction, "--no-rebind", link.listen, link.target])
    if proc.returncode != 0:
        _write([k for k in recorded() if k != link])
        raise PortLinkError(f"adb could not open the link. Port {listen} may be in use by another program.")
    return {"opened": True, "link": asdict(link), "by_adapt": True}


def close_links(run: Runner, device: str, port: int | None = None) -> dict[str, Any]:
    """Close the links ADAPT opened on this phone (or only the one listening on `port`)."""
    mine = [k for k in recorded() if k.device == device and (port is None or k.listen == f"tcp:{port}")]
    present = read_links(run, device) if mine else []
    closed, gone, failed = [], [], []
    for link in mine:
        if link not in present:
            gone.append(link)  # closed or changed by something else: not ADAPT's any more
            continue
        proc = run(["-s", device, link.direction, "--remove", link.listen])
        (closed if proc.returncode == 0 else failed).append(link)
    if closed or gone:
        done = {*closed, *gone}
        _write([k for k in recorded() if k not in done])
    return {"closed": [asdict(k) for k in closed], "already_gone": [asdict(k) for k in gone], "failed": [asdict(k) for k in failed]}


def describe(link: dict[str, str]) -> str:
    listen, target = (_PORT.sub(r"port \1", link[key]) for key in ("listen", "target"))
    if link["direction"] == "forward":
        return f"{listen} on your computer reaches {target} on the phone"
    return f"{listen} on the phone reaches {target} on your computer"
