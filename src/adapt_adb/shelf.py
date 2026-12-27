"""The shelf: a narrow window beside a phone's desktop with the phone's newest files, ready to drag into Windows.

This module decides what the shelf shows and where it stands; `shelf_window` draws it. The shelf only
copies. It cannot change, move or delete a file on the phone, and every copy goes through `phone_files`.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, NamedTuple

import typer

from adapt_adb.device_state import DetectionError, validate_target
from adapt_adb.failure_report import tagged
from adapt_adb.phone_files import (
    INBOX,
    MAX_FILES,
    SOURCES,
    Phone,
    PhoneFile,
    _run,
    files_app,
    list_files,
    pick_phone,
)
from adapt_adb.progress import operation

TITLES = ("ADAPT Desktop", "ADAPT DeX")
TABS = ("Newest", "Photos", "Downloads")
PICTURES = ("jpg", "jpeg", "png")
MAX_PICTURE = 12 * 1024**2  # larger pictures without a small one inside keep a plain label
HEAD = 128 * 1024
MIN_HEIGHT = 320
JUST_ARRIVED = 24 * 3600


class Rect(NamedTuple):
    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True)
class Entry:
    file: PhoneFile
    photo: bool

    @property
    def ending(self) -> str:
        ending = self.file.name.rpartition(".")[2]
        return ending.lower() if ending != self.file.name and ending.isascii() and ending.isalnum() and len(ending) <= 4 else "file"

    @property
    def has_picture(self) -> bool:
        """Only pictures the phone itself makes are opened unasked, never a downloaded one."""
        return self.photo and self.ending in PICTURES


def since(entry: Entry, now: float) -> int:
    """The date a file is listed under. A copied file keeps its own date, so one that just reached Download counts from then."""
    file = entry.file
    return max(file.modified, file.arrived) if not entry.photo and now - file.arrived < JUST_ARRIVED else file.modified


def recent(phone: Phone) -> list[Entry]:
    """The newest photos and downloads, newest first."""
    now = time.time()
    downloads = sorted((Entry(file, False) for file in list_files(phone, INBOX)), key=lambda entry: -since(entry, now))[:MAX_FILES]
    photos = [Entry(file, True) for folder in SOURCES[1:] for file in list_files(phone, folder)]
    photos.sort(key=lambda entry: -entry.file.modified)
    return sorted(downloads + photos[:MAX_FILES], key=lambda entry: -since(entry, now))


def shown(entries: list[Entry], tab: str) -> list[Entry]:
    return [entry for entry in entries if tab == "Newest" or entry.photo == (tab == "Photos")][:MAX_FILES]


def ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours > 1 else ''} ago"
    days = minutes // (24 * 60)
    return "yesterday" if days == 1 else f"{days} days ago"


def place(desktop: Rect, work: Rect, width: int) -> tuple[Rect, bool]:
    """Where the shelf stands: right of the desktop, else left of it. True: no room beside it, so it lies on top."""
    top = max(desktop.top, work.top)
    bottom = max(min(desktop.bottom, work.bottom), min(top + MIN_HEIGHT, work.bottom))
    if desktop.right + width <= work.right:
        return Rect(desktop.right, top, desktop.right + width, bottom), False
    if desktop.left - width >= work.left:
        return Rect(desktop.left - width, top, desktop.left, bottom), False
    right = min(desktop.right, work.right) if desktop.bottom <= work.bottom else desktop.right
    return Rect(right - width, desktop.top, right, max(desktop.bottom, desktop.top + 1)), True


def handle(over: Rect, width: int, height: int) -> Rect:
    """The small handle that stands in for a shelf lying on the desktop."""
    top = (over.top + over.bottom - height) // 2
    return Rect(over.right - width, top, over.right, top + height)


def small_picture(head: bytes) -> tuple[bytes, int] | None:
    """The small picture a camera stores inside a JPEG file, and how it is turned (1, 3, 6 or 8)."""
    if head[:2] != b"\xff\xd8":
        return None
    at = 2
    while at + 4 <= len(head) and head[at] == 0xFF and head[at + 1] not in (0xDA, 0xD9):
        size = int.from_bytes(head[at + 2:at + 4], "big")
        if size < 2:
            return None
        if head[at + 1] == 0xE1 and head[at + 4:at + 10] == b"Exif\0\0":
            return _from_exif(head[at + 10:at + 2 + size])
        at += 2 + size
    return None


def _from_exif(data: bytes) -> tuple[bytes, int] | None:
    order: Any = {b"II": "little", b"MM": "big"}.get(data[:2])
    if order is None:
        return None

    def number(at: int, size: int) -> int:
        return int.from_bytes(data[at:at + size], order) if 0 <= at <= len(data) - size else 0

    def table(at: int) -> tuple[dict[int, int], int]:
        count = min(number(at, 2), 200) if at else 0
        rows = [at + 2 + 12 * row for row in range(count)]
        return {number(row, 2): number(row + 8, 2 if number(row + 2, 2) == 3 else 4) for row in rows}, number(at + 2 + 12 * count, 4)

    main, following = table(number(4, 4))
    small, _ = table(following)
    start, length = small.get(0x201, 0), small.get(0x202, 0)
    picture = data[start:start + length]
    if not start or not length or len(picture) != length or picture[:2] != b"\xff\xd8":
        return None
    turned = main.get(0x112, 1)
    return picture, turned if turned in (3, 6, 8) else 1


def lock_name(serial: str, pid: int) -> str:
    return "Local\\adapt-shelf-" + hashlib.sha256(f"{serial}|{pid}".encode()).hexdigest()[:24]


def start(serial: str, pid: int = 0) -> bool:
    """Open the shelf in the background, tied to a desktop window's process, or on its own with 0. False: not on Windows."""
    if os.name != "nt":
        return False
    subprocess.Popen([sys.executable, "-I", "-m", "adapt_adb.shelf", serial, str(pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return True


@operation("Opening the shelf")
def open_shelf(serial: str | None = None) -> dict[str, Any]:
    if os.name != "nt":
        raise tagged(DetectionError("The shelf works on Windows only. Use adapt files get instead."), "files.shelf_unavailable")
    from adapt_adb.shelf_window import desktop_process

    phone = pick_phone(serial)
    name = phone.shell("settings", "get", "global", "device_name")[1].strip()
    if not name or name == "null":
        name = phone.shell("getprop", "ro.product.model")[1].strip()
    pid = desktop_process([f"{title} - {name}" for title in TITLES]) if name else 0
    start(phone.serial, pid)
    where = "beside the phone's desktop" if pid else "in a window of its own"
    return {"schema_version": 1, "status": "open", "serial": phone.serial, "beside_desktop": bool(pid),
            "note": f"The shelf opens {where}. Drag files from it to any folder on your computer."}


@files_app.command("shelf")
def shelf_command(serial: str | None = typer.Option(None, "--serial", "-s", help="Exact ADB target. Needed only when several phones are connected."),
                  json_output: bool = typer.Option(False, "--json", help="Emit one JSON report.")) -> None:
    """Open the shelf: the phone's newest files in a small window, ready to drag to your computer."""
    _run(json_output, open_shelf, serial=serial)


def main(argv: list[str]) -> int:
    if os.name != "nt" or len(argv) != 2 or not argv[1].isdigit():
        return 2
    from adapt_adb.shelf_window import run

    try:
        return run(Phone(validate_target(argv[0])), int(argv[1]))
    except (DetectionError, OSError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
