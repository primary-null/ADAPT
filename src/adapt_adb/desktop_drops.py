"""Files dropped on the desktop window reach the phone's Download folder without replacing anything.

scrcpy copies a dropped file to one folder and would replace a file of the same name there. ADAPT
gives each window a hidden folder instead. This helper runs as long as the window: the phone reports each
finished file, and the helper moves it to Download under a free name, where other apps can see it.
"""
from __future__ import annotations

import ctypes
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time

from adapt_adb.device_state import DetectionError, validate_target
from adapt_adb.phone_files import INBOX, Phone, clean_name, identity, list_files, settle

FOLDER = re.compile(re.escape(INBOX) + r"/\.adapt-drop-[0-9a-f]{12}")
NOWHERE = f"{INBOX}/.adapt-drop-off"  # never made: a copy into it fails, so nothing can be replaced
RETRY_SECONDS = 3.0
STILL_SECONDS = 5.0  # a file nobody reported counts as finished once it stayed the same this long
MAX_LINE = 4096


def prepare(phone: Phone) -> str | None:
    """Make this window's hidden folder. None: the phone refused, and drops must stay off."""
    folder = f"{INBOX}/.adapt-drop-{secrets.token_hex(6)}"
    return folder if phone.shell("mkdir", folder)[0] == 0 else None


def start(serial: str, pid: int, folder: str) -> None:
    """Run this module in the background, tied to the window's process."""
    detach = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen([sys.executable, "-I", "-m", "adapt_adb.desktop_drops", serial, str(pid), folder], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach)


def finished_name(line: str, folder: str) -> str | None:
    """The file name in one report from the phone, `w<TAB>folder<TAB>name`, once it was fully written."""
    parts = line.rstrip("\r\n").split("\t")
    if len(parts) != 3 or parts[0] != "w" or parts[1] != folder or not parts[2] or "/" in parts[2] or parts[2].startswith(".") or "�" in parts[2]:
        return None
    return parts[2]


class Window:
    """Whether the desktop window's process is still running."""

    def __init__(self, pid: int) -> None:
        self._pid = pid
        self._handle = None
        if os.name == "nt":
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = ctypes.c_void_p
            kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            self._kernel = kernel
            self._handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE

    def open(self) -> bool:
        if os.name == "nt":
            return bool(self._handle) and self._kernel.WaitForSingleObject(self._handle, 0) == 0x102  # WAIT_TIMEOUT
        try:
            os.kill(self._pid, 0)
        except OSError:
            return False
        return True


def deliver(phone: Phone, folder: str, name: str) -> str | None:
    try:
        saved = settle(phone, f"{folder}/{name}", clean_name(name))
    except DetectionError:
        return None
    phone.shell("cmd", "notification", "post", "-t", "File received", "adapt-drop", f"{saved} is in Download")
    return saved


def _listen(phone: Phone, folder: str, reports: queue.Queue[str]) -> subprocess.Popen[bytes]:
    watcher = phone.watch(folder)

    def read() -> None:
        while watcher.stdout and (raw := watcher.stdout.readline(MAX_LINE)):
            reports.put(raw.decode("utf-8", "replace"))

    threading.Thread(target=read, daemon=True).start()
    return watcher


def serve(phone: Phone, window: Window, folder: str) -> None:
    reports: queue.Queue[str] = queue.Queue(maxsize=1000)
    watcher = _listen(phone, folder, reports)
    restart_at = 0.0
    unreported: dict[str, tuple[str | None, float]] = {}  # there before the phone was listening: finished, or still arriving

    def look() -> None:
        for file in list_files(phone, folder):
            unreported.setdefault(file.name, (None, time.monotonic()))

    look()
    closing: float | None = None
    try:
        while closing is None or ((unreported or not reports.empty()) and time.monotonic() < closing):
            if closing is None and not window.open():
                closing = time.monotonic() + 60
            if watcher.poll() is not None and closing is None:  # the connection dropped; listen again once it is back
                if not restart_at:
                    restart_at = time.monotonic() + RETRY_SECONDS
                elif time.monotonic() >= restart_at:
                    watcher, restart_at = _listen(phone, folder, reports), 0.0
                    look()
            try:
                name = finished_name(reports.get(timeout=0.5), folder)
            except queue.Empty:
                name = None
            if name:
                unreported.pop(name, None)
                deliver(phone, folder, name)
            for waiting, (before, since) in list(unreported.items()):
                now = identity(phone, f"{folder}/{waiting}")
                if now is None:
                    del unreported[waiting]
                elif now != before:
                    unreported[waiting] = (now, time.monotonic())
                elif time.monotonic() - since >= STILL_SECONDS:
                    del unreported[waiting]
                    deliver(phone, folder, waiting)
    finally:
        watcher.kill()
    phone.shell("rmdir", folder)  # only when empty


def main(argv: list[str]) -> int:
    if len(argv) != 3 or not argv[1].isdigit() or not FOLDER.fullmatch(argv[2]):
        return 2
    try:
        serve(Phone(validate_target(argv[0])), Window(int(argv[1])), argv[2])
    except DetectionError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
