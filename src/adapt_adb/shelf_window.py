"""The shelf's window on Windows. `shelf` decides what it shows; `windows_drag` carries the files.

One thread owns the window. Phone work runs on other threads, which hand their results back
through `_Later`, so a slow phone never freezes the window.
"""
from __future__ import annotations

import ctypes
import os
import queue
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from ctypes import (
    byref,
    c_int,
    c_long,
    c_size_t,
    c_ssize_t,
    c_uint,
    c_uint32,
    c_void_p,
    c_wchar_p,
    wintypes,
)
from pathlib import Path
from typing import Any

from adapt_adb import shelf, windows_drag
from adapt_adb.desktop_drops import Window
from adapt_adb.device_state import DetectionError
from adapt_adb.phone_files import (
    MAX_BYTES,
    SOURCES,
    Phone,
    PhoneFile,
    _size,
    clean_name,
    default_folder,
    expected_names,
    get_files,
    send_files,
    show_in_folder,
)
from adapt_adb.shelf import Entry, Rect
from adapt_adb.windows_drag import _library

CLASS = "AdaptShelf"
STAGE = Path(tempfile.gettempdir()) / "adapt-shelf"
STAGE_SECONDS = 3600.0  # programs do not say reliably when they have read a dragged file
WIDTH, BAR, TABS_HEIGHT, ROW, FOOT, PICTURE = 264, 32, 44, 50, 78, 38
HANDLE = (24, 92)

CARD, LINE, CONTROL, HOVER, CHOSEN = 0x12171E, 0x242C36, 0x222A35, 0x303A47, 0x1D3A54
TEXT, NOTE, ACCENT, INK, WARNING = 0xE8EDF3, 0x9FB0C1, 0x98D0FF, 0x0B1B29, 0xFFB8A9

WM_APP = 0x8000
_MESSAGE = c_ssize_t, [c_void_p, c_uint, c_size_t, c_ssize_t]
_handle, _text = c_void_p, c_wchar_p
WNDPROC = ctypes.WINFUNCTYPE(*(_MESSAGE[0], *_MESSAGE[1]))
EVENTPROC = ctypes.WINFUNCTYPE(None, c_void_p, wintypes.DWORD, c_void_p, c_long, c_long, wintypes.DWORD, wintypes.DWORD)
ENUMPROC = ctypes.WINFUNCTYPE(c_int, c_void_p, c_ssize_t)


class WindowClass(ctypes.Structure):
    _fields_ = [("style", c_uint), ("procedure", WNDPROC), ("extra", c_int), ("window_extra", c_int), ("instance", _handle), ("icon", _handle),
                ("cursor", _handle), ("background", _handle), ("menu", _text), ("name", _text)]


class Monitor(ctypes.Structure):
    _fields_ = [("size", c_uint32), ("whole", wintypes.RECT), ("work", wintypes.RECT), ("flags", c_uint32)]


class PaintStruct(ctypes.Structure):
    _fields_ = [("dc", _handle), ("erase", c_int), ("area", wintypes.RECT), ("restore", c_int), ("update", c_int), ("reserved", ctypes.c_byte * 32)]


class BitmapInfo(ctypes.Structure):
    _fields_ = [("size", c_uint32), ("width", c_long), ("height", c_long), ("planes", ctypes.c_uint16), ("bits", ctypes.c_uint16),
                ("compression", c_uint32), ("image", c_uint32), ("x", c_long), ("y", c_long), ("used", c_uint32), ("important", c_uint32), ("colors", c_uint32)]


class Track(ctypes.Structure):
    _fields_ = [("size", c_uint32), ("flags", c_uint32), ("window", _handle), ("time", c_uint32)]


_user = _library(
    "user32", RegisterClassW=(ctypes.c_uint16, [c_void_p]), DefWindowProcW=_MESSAGE, SendMessageW=_MESSAGE, PostMessageW=(c_int, _MESSAGE[1]),
    CreateWindowExW=(_handle, [c_uint32, _text, _text, c_uint32, c_int, c_int, c_int, c_int, _handle, _handle, _handle, c_void_p]),
    DestroyWindow=(c_int, [_handle]), ShowWindow=(c_int, [_handle, c_int]), IsWindow=(c_int, [_handle]), IsIconic=(c_int, [_handle]),
    IsWindowVisible=(c_int, [_handle]), SetWindowPos=(c_int, [_handle, _handle, c_int, c_int, c_int, c_int, c_uint]),
    GetMessageW=(c_int, [c_void_p, _handle, c_uint, c_uint]), PeekMessageW=(c_int, [c_void_p, _handle, c_uint, c_uint, c_uint]),
    TranslateMessage=(c_int, [c_void_p]), DispatchMessageW=(c_ssize_t, [c_void_p]), PostQuitMessage=(None, [c_int]),
    MsgWaitForMultipleObjects=(c_uint32, [c_uint32, c_void_p, c_int, c_uint32, c_uint32]), GetWindow=(_handle, [_handle, c_uint]),
    BeginPaint=(_handle, [_handle, c_void_p]), EndPaint=(c_int, [_handle, c_void_p]), InvalidateRect=(c_int, [_handle, c_void_p, c_int]),
    GetClientRect=(c_int, [_handle, c_void_p]), GetWindowRect=(c_int, [_handle, c_void_p]), GetDpiForWindow=(c_uint, [_handle]),
    MonitorFromWindow=(_handle, [_handle, c_uint32]), GetMonitorInfoW=(c_int, [_handle, c_void_p]), LoadCursorW=(_handle, [_handle, c_void_p]),
    SetTimer=(c_size_t, [_handle, c_size_t, c_uint, c_void_p]), SetCapture=(_handle, [_handle]), ReleaseCapture=(c_int, []),
    GetSystemMetrics=(c_int, [c_int]), TrackMouseEvent=(c_int, [c_void_p]), FillRect=(c_int, [_handle, c_void_p, _handle]),
    DrawTextW=(c_int, [_handle, _text, c_int, c_void_p, c_uint]), EnumWindows=(c_int, [ENUMPROC, c_ssize_t]), FindWindowW=(_handle, [_text, _text]),
    GetWindowThreadProcessId=(c_uint32, [_handle, c_void_p]), GetWindowTextLengthW=(c_int, [_handle]), GetKeyState=(ctypes.c_short, [c_int]),
    SetWinEventHook=(_handle, [c_uint32, c_uint32, _handle, EVENTPROC, c_uint32, c_uint32, c_uint32]), SetForegroundWindow=(c_int, [_handle]),
    SetProcessDpiAwarenessContext=(c_int, [c_void_p]), GetDC=(_handle, [_handle]), ReleaseDC=(c_int, [_handle, _handle]))
_gdi = _library(
    "gdi32", CreateSolidBrush=(_handle, [c_uint32]), CreatePen=(_handle, [c_int, c_int, c_uint32]), DeleteObject=(c_int, [_handle]), DeleteDC=(c_int, [_handle]),
    SelectObject=(_handle, [_handle, _handle]), GetStockObject=(_handle, [c_int]), SetTextColor=(c_uint32, [_handle, c_uint32]), SetBkMode=(c_int, [_handle, c_int]),
    RoundRect=(c_int, [_handle, *[c_int] * 6]), CreateCompatibleDC=(_handle, [_handle]), CreateCompatibleBitmap=(_handle, [_handle, c_int, c_int]),
    BitBlt=(c_int, [_handle, c_int, c_int, c_int, c_int, _handle, c_int, c_int, c_uint32]), GdiFlush=(c_int, []),
    CreateDIBSection=(_handle, [_handle, c_void_p, c_uint, c_void_p, _handle, c_uint32]), CreateRoundRectRgn=(_handle, [c_int] * 6),
    CreateRectRgn=(_handle, [c_int] * 4), SelectClipRgn=(c_int, [_handle, _handle]),
    CreateFontW=(_handle, [c_int] * 5 + [c_uint32] * 8 + [_text]))
_kernel = _library("kernel32", GetModuleHandleW=(_handle, [_text]), CreateMutexW=(_handle, [_handle, c_int, _text]))
ALREADY_EXISTS = 183
_dwm = _library("dwmapi", DwmSetWindowAttribute=(c_long, [_handle, c_uint32, c_void_p, c_uint32]), DwmGetWindowAttribute=(c_long, [_handle, c_uint32, c_void_p, c_uint32]))
_shlwapi = _library("shlwapi", SHCreateMemStream=(c_void_p, [ctypes.c_char_p, c_uint]))
_plus = _library(
    "gdiplus", GdiplusStartup=(c_int, [c_void_p, c_void_p, c_void_p]), GdipLoadImageFromStream=(c_int, [c_void_p, c_void_p]), GdipDisposeImage=(c_int, [c_void_p]),
    GdipGetImageWidth=(c_int, [c_void_p, c_void_p]), GdipGetImageHeight=(c_int, [c_void_p, c_void_p]), GdipImageRotateFlip=(c_int, [c_void_p, c_int]),
    GdipCreateFromHDC=(c_int, [_handle, c_void_p]), GdipDeleteGraphics=(c_int, [c_void_p]), GdipSetInterpolationMode=(c_int, [c_void_p, c_int]),
    GdipDrawImageRectRectI=(c_int, [c_void_p, c_void_p, *[c_int] * 8, c_int, c_void_p, c_void_p, c_void_p]))


def _bgr(color: int) -> int:
    return (color & 0xFF) << 16 | color & 0xFF00 | color >> 16


def _windows_of(pid: int) -> list[int]:
    found: list[int] = []

    def each(window: int, _: int) -> int:
        owner = wintypes.DWORD()
        _user.GetWindowThreadProcessId(window, byref(owner))
        if owner.value == pid and _user.IsWindowVisible(window) and _user.GetWindowTextLengthW(window):
            found.append(window)
        return 1

    _user.EnumWindows(ENUMPROC(each), 0)
    return found


def desktop_process(titles: list[str]) -> int:
    """The process of the desktop window with one of these titles, or 0."""
    for title in titles:
        if window := _user.FindWindowW(None, title):
            owner = wintypes.DWORD()
            _user.GetWindowThreadProcessId(window, byref(owner))
            return owner.value
    return 0


def pump(finished: Callable[[], bool]) -> None:
    """Keep the window alive while this thread waits for something."""
    message = wintypes.MSG()
    while not finished():
        _user.MsgWaitForMultipleObjects(0, None, 0, 50, 0x4FF)
        while _user.PeekMessageW(byref(message), None, 0, 0, 1):
            if message.message == 0x12:  # WM_QUIT belongs to the main loop
                _user.PostQuitMessage(0)
                return
            _user.TranslateMessage(byref(message))
            _user.DispatchMessageW(byref(message))


def _bitmap(size: tuple[int, int]) -> tuple[int, int]:
    """A 32-bit picture to draw on, and the address of its pixels."""
    info, pixels = BitmapInfo(40, size[0], -size[1], 1, 32), c_void_p()
    made = _gdi.CreateDIBSection(None, byref(info), 0, byref(pixels), None, 0)
    if not made or not pixels.value:
        raise OSError("Windows could not make a picture")
    return made, pixels.value


def load_picture(data: bytes, turned: int, side: int) -> int | None:
    """A square picture filled from the middle of an encoded one, or None when Windows cannot read it."""
    stream, image, width, height = _shlwapi.SHCreateMemStream(data, len(data)), c_void_p(), c_uint(), c_uint()
    if not stream:
        return None
    try:
        if _plus.GdipLoadImageFromStream(stream, byref(image)) or not image.value:
            return None
        if turned != 1:
            _plus.GdipImageRotateFlip(image, {3: 2, 6: 1, 8: 3}[turned])
        _plus.GdipGetImageWidth(image, byref(width))
        _plus.GdipGetImageHeight(image, byref(height))
        if not 0 < width.value <= 20000 or not 0 < height.value <= 20000:
            return None
        cut = min(width.value, height.value)
        bitmap, _ = _bitmap((side, side))
        dc, graphics = _gdi.CreateCompatibleDC(None), c_void_p()
        before = _gdi.SelectObject(dc, bitmap)
        _plus.GdipCreateFromHDC(dc, byref(graphics))
        _plus.GdipSetInterpolationMode(graphics, 7)
        failed = _plus.GdipDrawImageRectRectI(graphics, image, 0, 0, side, side, (width.value - cut) // 2, (height.value - cut) // 2, cut, cut, 2, None, None, None)
        _plus.GdipDeleteGraphics(graphics)
        _gdi.SelectObject(dc, before)
        _gdi.DeleteDC(dc)
        if failed:
            _gdi.DeleteObject(bitmap)
            return None
        return bitmap
    finally:
        if image.value:
            _plus.GdipDisposeImage(image)
        windows_drag.release(stream)


class Copy:
    """One running copy, in either direction."""

    def __init__(self, count: int, total: int, sending: bool = False) -> None:
        self.count, self.total, self.sending = count, total, sending
        self.arrived: dict[PhoneFile, int] = {}
        self.stopped = False
        self.finished = False
        self.saved: list[Path] = []
        self.problem = ""

    def progress(self, file: PhoneFile, count: int) -> bool:
        self.arrived[file] = count
        return not self.stopped


class ShelfWindow:
    def __init__(self, phone: Phone, pid: int) -> None:
        self.phone, self.pid = phone, pid
        self.process = Window(pid) if pid else None
        self.beside = 0  # the desktop window
        self.entries: list[Entry] = []
        self.connected: bool | None = None  # None: not looked yet
        self.tab, self.top, self.focus = "Newest", 0, -1
        self.chosen: set[PhoneFile] = set()
        self.hot: tuple[str, int] | None = None
        self.pressed: tuple[str, int] | None = None
        self.press_at = (0, 0)
        self.pictures: dict[PhoneFile, int | None] = {}
        self.wanted: queue.LifoQueue[PhoneFile] = queue.LifoQueue()
        self.asked: set[PhoneFile] = set()
        self.copy: Copy | None = None
        self.message, self.saved = "", Path()
        self.warning = False
        self.receiving = False  # files from this computer are over the shelf
        self.dragging = False
        self.tucked, self.opened_over = False, False
        self.closing = False
        self.watcher: Any = None
        self.dpi = 96
        self.fonts: dict[str, int] = {}
        self.later: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._procedure = WNDPROC(self._message)
        self._event = EVENTPROC(self._desktop_changed)
        self.window = self._create()
        self.drop_target = windows_drag.DropTarget(self.window, lambda: not self.dragging and self.copy is None and bool(self.connected), self._hover, self.send)
        self.drop_target._add()

    # ---- The window ----

    def _create(self) -> int:
        kind = WindowClass(style=0, procedure=self._procedure, instance=_kernel.GetModuleHandleW(None), cursor=_user.LoadCursorW(None, 32512), name=CLASS)
        _user.RegisterClassW(byref(kind))
        extended = 0x80 if self.pid else 0x40000  # beside a desktop: no taskbar button of its own
        window = _user.CreateWindowExW(extended, CLASS, "ADAPT Shelf", 0x80000000 | 0x20000, 0, 0, WIDTH, 560, None, None, kind.instance, None)
        if not window:
            raise OSError("The shelf window could not open")
        self.dpi = _user.GetDpiForWindow(window) or 96
        for attribute, value in ((20, 1), (33, 2), (34, _bgr(LINE))):  # dark, round corners, border colour
            _dwm.DwmSetWindowAttribute(window, attribute, byref(c_int(value)), 4)
        return window

    def s(self, size: int) -> int:
        return (size * self.dpi + 48) // 96

    def show(self) -> None:
        if self.pid:
            for first, last in ((0x3, 0x3), (0x16, 0x17), (0x800B, 0x800B)):  # in front, minimized or restored, moved
                _user.SetWinEventHook(first, last, None, self._event, self.pid, 0, 0)
            self.follow(raise_it=True)
        else:
            work = self._work(self.window)
            width, height = self.s(WIDTH), min(self.s(620), work.bottom - work.top)
            _user.SetWindowPos(self.window, None, work.right - width - self.s(24), (work.top + work.bottom - height) // 2, width, height, 0x40)
            _user.SetForegroundWindow(self.window)
        _user.SetTimer(self.window, 1, 500, None)
        _user.SetTimer(self.window, 2, 600_000, None)

    def _work(self, window: int) -> Rect:
        info = Monitor(ctypes.sizeof(Monitor))
        _user.GetMonitorInfoW(_user.MonitorFromWindow(window, 2), byref(info))
        return Rect(info.work.left, info.work.top, info.work.right, info.work.bottom)

    def _desktop_changed(self, _hook: int, event: int, window: int, item: int, child: int, _thread: int, _time: int) -> None:
        if item == 0 and child == 0 and (window == self.beside or not self.beside):
            self.follow(raise_it=event != 0x800B)

    def follow(self, raise_it: bool = False) -> None:
        """Stand beside the desktop window, and show and hide with it."""
        if not self.pid or self.closing:
            return
        if not self.beside or not _user.IsWindow(self.beside):
            self.beside = next(iter(_windows_of(self.pid)), 0)
            raise_it = True
        if not self.beside:
            return
        if _user.IsIconic(self.beside) or not _user.IsWindowVisible(self.beside):
            _user.ShowWindow(self.window, 0)
            return
        frame = wintypes.RECT()
        if _dwm.DwmGetWindowAttribute(self.beside, 9, byref(frame), 16):
            _user.GetWindowRect(self.beside, byref(frame))
        dpi = _user.GetDpiForWindow(self.beside) or 96
        if dpi != self.dpi:
            self._rescale(dpi)
        spot, over = shelf.place(Rect(frame.left, frame.top, frame.right, frame.bottom), self._work(self.beside), self.s(WIDTH))
        if not over:
            self.opened_over = False
        tucked = over and not self.opened_over
        raise_it = raise_it or tucked != self.tucked or not _user.IsWindowVisible(self.window)
        self.tucked = tucked
        if tucked:
            spot = shelf.handle(spot, self.s(HANDLE[0]), self.s(HANDLE[1]))
        after, flags = None, 0x10 | 0x40 | 0x4  # without activating, shown, same order
        if raise_it:
            after = _user.GetWindow(self.beside, 3) if over else self.beside  # just above the desktop, or just behind it
            if after != self.window:
                flags &= ~0x4
        now = wintypes.RECT()
        _user.GetWindowRect(self.window, byref(now))
        if flags & 0x4 and (now.left, now.top, now.right, now.bottom) == spot:
            return
        _user.SetWindowPos(self.window, after, spot.left, spot.top, spot.right - spot.left, spot.bottom - spot.top, flags)
        self.redraw()

    def _rescale(self, dpi: int) -> None:
        self.dpi = dpi
        for made in [*self.fonts.values(), *(picture for picture in self.pictures.values() if picture)]:
            _gdi.DeleteObject(made)
        self.fonts, self.pictures, self.asked = {}, {}, set()

    def redraw(self) -> None:
        _user.InvalidateRect(self.window, None, 0)

    def close(self) -> None:
        """Go away at once, but let a running copy finish first."""
        self.closing = True
        _user.ShowWindow(self.window, 0)
        if self.copy is None:
            _user.DestroyWindow(self.window)

    # ---- Work on other threads ----

    def _post(self, action: Callable[[], None]) -> None:
        self.later.put(action)
        _user.PostMessageW(self.window, WM_APP, 0, 0)

    def start_threads(self) -> None:
        threading.Thread(target=self._watch_phone, daemon=True).start()
        threading.Thread(target=self._load_pictures, daemon=True).start()

    def _look(self) -> None:
        connected = self.phone.shell("true")[0] == 0
        entries = shelf.recent(self.phone) if connected else []
        self._post(lambda: self._arrived(connected, entries))

    def _watch_phone(self) -> None:
        while True:
            folders = [folder for folder in SOURCES if self.phone.shell("test", "-d", folder)[0] == 0]
            if folders:
                watcher = self.watcher = self.phone.watch(*folders, events="wymd")  # finished, moved in, moved out, deleted
                changed = threading.Event()

                def read(watcher: Any = watcher, changed: threading.Event = changed) -> None:
                    while watcher.stdout.readline(4096):
                        changed.set()

                threading.Thread(target=read, daemon=True).start()
                self._look()
                while watcher.poll() is None:
                    if changed.wait(2):
                        time.sleep(0.3)  # several changes often come together
                        changed.clear()
                        self._look()
                watcher.kill()
            self._look()
            time.sleep(3)

    def _load_pictures(self) -> None:
        while True:
            file = self.wanted.get()
            dpi, side = self.dpi, self.s(PICTURE)
            head = self.phone.head(file.path, shelf.HEAD)
            small = shelf.small_picture(head)
            data, turned = small or (head, 1)
            if small is None and shelf.HEAD <= file.size <= shelf.MAX_PICTURE:
                data = self.phone.head(file.path, file.size)
            picture = load_picture(data, turned, side) if data and (small or len(data) == file.size) else None
            self._post(lambda file=file, picture=picture, dpi=dpi: self._pictured(file, picture, dpi))

    def _pictured(self, file: PhoneFile, picture: int | None, dpi: int) -> None:
        if dpi == self.dpi:
            self.pictures[file] = picture
            self.redraw()
        elif picture:
            _gdi.DeleteObject(picture)

    def _arrived(self, connected: bool, entries: list[Entry]) -> None:
        self.connected = connected
        if connected:
            self.entries = entries
            there = {entry.file for entry in entries}
            self.chosen &= there
            for file in [file for file in self.pictures if file not in there]:
                if picture := self.pictures.pop(file):
                    _gdi.DeleteObject(picture)
                self.asked.discard(file)
        self._scroll(0)
        self.redraw()

    def _begin(self, copy: Copy, work: Callable[[], list[Path]], done: Callable[[Copy], None]) -> Copy:
        self.copy, self.message, self.warning = copy, "", False

        def run() -> None:
            try:
                copy.saved = work()
            except (DetectionError, OSError) as exc:
                copy.problem = str(exc) if isinstance(exc, DetectionError) else "The files could not be saved on your computer."
            copy.finished = True
            self._post(lambda: self._ended(copy, done))

        threading.Thread(target=run, daemon=False).start()
        self.redraw()
        return copy

    def _ended(self, copy: Copy, done: Callable[[Copy], None]) -> None:
        self.copy = None
        if copy.stopped:
            self.message = "Stopped. Files already copied are kept."
        elif copy.problem:
            self.message, self.warning = copy.problem, True
        else:
            done(copy)
        self.redraw()
        if self.closing:
            _user.DestroyWindow(self.window)

    def save(self) -> None:
        files = self._picked()
        if not files or self.copy:
            return

        def done(copy: Copy) -> None:
            self.saved = copy.saved[0]
            self.chosen.clear()
            self.message = f"{_count(len(copy.saved))} copied. Show in folder"

        copy = Copy(len(files), sum(file.size for file in files))
        self._begin(copy, lambda: get_files(self.phone, files, default_folder(), copy.progress), done)

    def send(self, paths: list[Path]) -> None:
        def work() -> list[Path]:
            return [Path(sent["name"]) for sent in send_files(self.phone, paths)]

        def done(copy: Copy) -> None:
            self.message = f"{_count(len(copy.saved))} sent to Download on the phone."

        if self.copy is None:
            self._begin(Copy(len(paths), 0, sending=True), work, done)

    def _picked(self) -> list[PhoneFile]:
        return [entry.file for entry in self._shown() if entry.file in self.chosen]

    # ---- Dragging out ----

    def drag(self, index: int) -> None:
        file = self._shown()[index].file
        files = self._picked() if file in self.chosen else [file]
        if self.copy or not files:
            return
        if sum(one.size for one in files) > MAX_BYTES:
            self.message, self.warning = f"One copy is limited to {MAX_BYTES // 1024**3} GB. Drag fewer files at a time.", True
            self.redraw()
            return
        folder = STAGE / secrets.token_hex(8)
        copy = Copy(len(files), sum(one.size for one in files))

        def fill() -> list[Path] | None:
            def done(_copy: Copy) -> None:
                self.message = f"{_count(len(files))} copied."

            self._begin(copy, lambda: get_files(self.phone, files, folder, copy.progress), done)
            pump(lambda: copy.finished)
            return copy.saved if not copy.problem else None

        data = windows_drag.DragFiles([windows_drag.DragFile(folder / name, one.size, one.modified) for name, one in zip(expected_names(files), files, strict=True)], fill, lambda: shutil.rmtree(folder, ignore_errors=True))
        picture, size = self._drag_picture(files)
        self.dragging = True
        try:
            windows_drag.drag(data, picture, size, (self.s(18), self.s(18)))
        finally:
            self.dragging = False
            self.pressed = None
            self.redraw()

    def _drag_picture(self, files: list[PhoneFile]) -> tuple[int, tuple[int, int]]:
        size = (self.s(190), self.s(40))
        bitmap, pixels = _bitmap(size)
        dc = _gdi.CreateCompatibleDC(None)
        before = _gdi.SelectObject(dc, bitmap)
        self._box(dc, Rect(0, 0, *size), CHOSEN, ACCENT, 0)
        side = self.s(28)
        small = self.pictures.get(files[0])
        edge = self.s(6)
        self._picture(dc, Rect(edge, edge, edge + side, edge + side), small, next(entry for entry in self.entries if entry.file == files[0]).ending)
        self._write(dc, clean_name(files[0].name) if len(files) == 1 else _count(len(files)), Rect(edge * 2 + side, 0, size[0] - edge, size[1]), "body", TEXT, 0x4 | 0x20 | 0x8000)
        _gdi.GdiFlush()
        for number in range(size[0] * size[1]):  # text drawing leaves the pixels see-through
            ctypes.c_ubyte.from_address(pixels + number * 4 + 3).value = 255
        _gdi.SelectObject(dc, before)
        _gdi.DeleteDC(dc)
        return bitmap, size

    def _hover(self, over: bool) -> None:
        self.receiving = over
        if over and self.tucked:
            self.opened_over = True
            self.follow()
        self.redraw()

    # ---- Layout and drawing ----

    def _area(self) -> Rect:
        area = wintypes.RECT()
        _user.GetClientRect(self.window, byref(area))
        return Rect(0, 0, area.right, area.bottom)

    def _foot_height(self) -> int:
        return self.s(FOOT + (56 if self.warning else 0))  # a problem gets the room to be read in full

    def _list(self) -> Rect:
        area = self._area()
        return Rect(self.s(6), self.s(BAR + TABS_HEIGHT), area.right - self.s(6), max(self.s(BAR + TABS_HEIGHT), area.bottom - self._foot_height()))

    def _shown(self) -> list[Entry]:
        return shelf.shown(self.entries, self.tab)

    def _scroll(self, change: int) -> None:
        room = self._list()
        self.top = max(0, min(self.top + change, len(self._shown()) * self.s(ROW) - (room.bottom - room.top)))

    def _spots(self) -> list[tuple[tuple[str, int], Rect]]:
        """Everything that can be clicked, and where."""
        area = self._area()
        if self.tucked:
            return [(("open", 0), area)]
        bar = self.s(BAR)
        spots = [(("close", 0), Rect(area.right - self.s(40), 0, area.right, bar))]
        if self.opened_over:
            spots.append((("tuck", 0), Rect(area.right - self.s(80), 0, area.right - self.s(40), bar)))
        edge, gap = self.s(10), self.s(4)
        width = (area.right - edge * 2 - gap * 2) // 3
        spots += [(("tab", number), Rect(edge + number * (width + gap), bar + self.s(8), edge + number * (width + gap) + width, bar + self.s(38))) for number in range(3)]
        foot = area.bottom - self._foot_height()
        spots += [(("button", 0), Rect(edge, foot + edge, area.right - edge, foot + self.s(46))), (("message", 0), Rect(edge, foot + self.s(48), area.right - edge, area.bottom - self.s(4)))]
        room = self._list()
        for index in range(len(self._shown())):
            top = room.top + index * self.s(ROW) - self.top
            if top + self.s(ROW) > room.top and top < room.bottom:
                spots.append((("row", index), Rect(room.left, max(top, room.top), room.right, min(top + self.s(ROW), room.bottom))))
        return spots

    def _at(self, x: int, y: int) -> tuple[str, int] | None:
        return next((spot for spot, box in self._spots() if box.left <= x < box.right and box.top <= y < box.bottom), None)

    def _font(self, face: str) -> int:
        if face not in self.fonts:
            size, weight, family = {"body": (15, 400, "Segoe UI"), "strong": (15, 600, "Segoe UI"), "small": (13, 400, "Segoe UI"),
                                    "tiny": (11, 600, "Segoe UI"), "icons": (11, 400, "Segoe MDL2 Assets")}[face]
            self.fonts[face] = _gdi.CreateFontW(-self.s(size) * 9 // 10, 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 5, 0, family)
        return self.fonts[face]

    def _write(self, dc: int, text: str, box: Rect, face: str, color: int, how: int) -> None:
        """Text in a box. `how` holds the DrawText flags; & is an ordinary character."""
        _gdi.SelectObject(dc, self._font(face))
        _gdi.SetTextColor(dc, _bgr(color))
        _gdi.SetBkMode(dc, 1)
        _user.DrawTextW(dc, text, -1, byref(wintypes.RECT(*box)), how | 0x800)

    def _box(self, dc: int, box: Rect, fill: int, line: int | None = None, corner: int = 6) -> None:
        brush, pen = _gdi.CreateSolidBrush(_bgr(fill)), _gdi.CreatePen(0, 1, _bgr(fill if line is None else line))
        before = _gdi.SelectObject(dc, brush), _gdi.SelectObject(dc, pen)
        _gdi.RoundRect(dc, *box, self.s(corner * 2), self.s(corner * 2))
        for old in before:
            _gdi.SelectObject(dc, old)
        _gdi.DeleteObject(brush)
        _gdi.DeleteObject(pen)

    def _picture(self, dc: int, box: Rect, picture: int | None, ending: str) -> None:
        self._box(dc, box, CONTROL, corner=5)
        if not picture:
            self._write(dc, ending.upper(), box, "tiny", ACCENT, 0x1 | 0x4 | 0x20)
            return
        source = _gdi.CreateCompatibleDC(dc)
        before = _gdi.SelectObject(source, picture)
        full = self.s(PICTURE)
        if box.right - box.left == full:
            _gdi.BitBlt(dc, box.left, box.top, full, full, source, 0, 0, 0xCC0020)
        else:
            side = box.right - box.left
            _gdi.BitBlt(dc, box.left, box.top, side, side, source, (full - side) // 2, (full - side) // 2, 0xCC0020)
        _gdi.SelectObject(source, before)
        _gdi.DeleteDC(source)

    def paint(self, dc: int) -> None:
        area = self._area()
        self._box(dc, Rect(-20, -20, area.right + 20, area.bottom + 20), CARD, corner=0)
        if self.tucked:
            self._box(dc, Rect(area.left, area.top, area.right, area.bottom), HOVER if self.hot else CARD, LINE, 0)
            self._write(dc, "\ue76b", area, "icons", ACCENT, 0x1 | 0x4 | 0x20)
            return
        middle = 0x1 | 0x4 | 0x20  # centred, one line
        entries = self._shown()
        room = self._list()
        now = time.time()
        for spot, box in self._spots():
            kind, index = spot
            hot = spot == self.hot
            if kind in ("close", "tuck"):
                if hot:
                    self._box(dc, box, HOVER, corner=0)
                self._write(dc, "\ue8bb" if kind == "close" else "\ue76c", box, "icons", TEXT if hot else NOTE, middle)
            elif kind == "tab":
                active = shelf.TABS[index] == self.tab
                if active or hot:
                    self._box(dc, box, CONTROL if active else HOVER)
                self._write(dc, shelf.TABS[index], box, "small", TEXT if active else NOTE, middle)
            elif kind == "row":
                self._row(dc, entries[index], room, index, now)
        self._write(dc, "Shelf", Rect(self.s(10), 0, area.right, self.s(BAR)), "small", TEXT, 0x4 | 0x20)
        self._box(dc, Rect(0, self.s(BAR) - 1, area.right, self.s(BAR)), LINE, corner=0)
        if not entries or self.connected is False:
            if self.connected is False:
                self._box(dc, Rect(0, room.top, area.right, room.bottom), CARD, corner=0)
            text = "Looking at the phone..." if self.connected is None else "The phone is not connected.\nConnect it again to see its files." if not self.connected else "No files here yet."
            self._write(dc, text, Rect(room.left + self.s(10), room.top + self.s(24), room.right - self.s(10), room.bottom), "body", NOTE, 0x1 | 0x10)
        self._foot(dc, area)
        if self.receiving:
            self._box(dc, Rect(0, self.s(BAR), area.right, area.bottom), CARD, corner=0)
            box = Rect(self.s(10), self.s(BAR + 10), area.right - self.s(10), area.bottom - self.s(10))
            self._box(dc, box, CHOSEN, ACCENT)
            centre = (box.top + box.bottom) // 2
            self._write(dc, "Drop to send", Rect(box.left, centre - self.s(24), box.right, centre), "strong", TEXT, middle)
            self._write(dc, "Goes to Download on the phone", Rect(box.left, centre, box.right, centre + self.s(22)), "small", NOTE, middle)

    def _row(self, dc: int, entry: Entry, room: Rect, index: int, now: float) -> None:
        file, height = entry.file, self.s(ROW)
        top = room.top + index * height - self.top
        clip = _gdi.CreateRectRgn(room.left, room.top, room.right, room.bottom)
        _gdi.SelectClipRgn(dc, clip)
        _gdi.DeleteObject(clip)
        fill = CHOSEN if file in self.chosen else HOVER if self.hot == ("row", index) else CARD
        self._box(dc, Rect(room.left, top, room.right, top + height), fill, ACCENT if self.focus == index else None)
        edge, side = self.s(6), self.s(PICTURE)
        if entry.has_picture and file not in self.asked:
            self.asked.add(file)
            self.wanted.put(file)
        self._picture(dc, Rect(room.left + edge, top + edge, room.left + edge + side, top + edge + side), self.pictures.get(file), entry.ending)
        left = room.left + edge + side + self.s(10)
        self._write(dc, clean_name(file.name), Rect(left, top + self.s(6), room.right - edge, top + self.s(26)), "body", TEXT, 0x4 | 0x20 | 0x8000)
        self._write(dc, f"{_size(file.size)}, {shelf.ago(now - shelf.since(entry, now))}", Rect(left, top + self.s(26), room.right - edge, top + self.s(44)), "small", NOTE, 0x4 | 0x20 | 0x8000)
        _gdi.SelectClipRgn(dc, None)

    def _foot(self, dc: int, area: Rect) -> None:
        spots = dict(self._spots())
        button, message = spots[("button", 0)], spots[("message", 0)]
        foot = area.bottom - self._foot_height()
        self._box(dc, Rect(0, foot, area.right, area.bottom + 20), CARD, corner=0)
        self._box(dc, Rect(0, foot, area.right, foot + 1), LINE, corner=0)
        hot, copy = self.hot == ("button", 0), self.copy
        line = 0x4 | 0x20 | 0x8000
        if copy:
            arrived = sum(copy.arrived.values())
            stop = not copy.sending
            self._box(dc, button, HOVER if hot and stop else CONTROL)
            self._write(dc, ("Stopping..." if copy.stopped else "Stop") if stop else f"Sending {_count(copy.count)}...", button, "strong", TEXT, 0x1 | line)
            if stop and copy.total:
                bar = Rect(message.left, message.bottom - self.s(6), message.right, message.bottom - self.s(2))
                self._box(dc, bar, CONTROL, corner=2)
                self._box(dc, bar._replace(right=bar.left + max(self.s(4), (bar.right - bar.left) * min(arrived, copy.total) // copy.total)), ACCENT, corner=2)
                self._write(dc, f"{_size(arrived)} of {_size(copy.total)}", message._replace(bottom=bar.top), "small", NOTE, line)
            return
        count = len(self._picked())
        self._box(dc, button, (0xB0DBFF if hot else ACCENT) if count else CONTROL)
        self._write(dc, f"Copy {count} to Downloads" if count else "Choose files to copy", button, "strong", INK if count else NOTE, 0x1 | line)
        self._write(dc, self.message or "Or drag them to any folder.", message, "small", WARNING if self.warning else ACCENT if self.message.endswith("Show in folder") else NOTE,
                    0x10 | 0x8000 if self.warning else line)

    def _paint_message(self) -> None:
        info = PaintStruct()
        screen = _user.BeginPaint(self.window, byref(info))
        area = self._area()
        if area.right and area.bottom:
            dc = _gdi.CreateCompatibleDC(screen)
            canvas = _gdi.CreateCompatibleBitmap(screen, area.right, area.bottom)
            before = _gdi.SelectObject(dc, canvas)
            plain = _gdi.SelectObject(dc, self._font("body"))
            self.paint(dc)
            _gdi.BitBlt(screen, 0, 0, area.right, area.bottom, dc, 0, 0, 0xCC0020)
            _gdi.SelectObject(dc, plain)
            _gdi.SelectObject(dc, before)
            _gdi.DeleteObject(canvas)
            _gdi.DeleteDC(dc)
        _user.EndPaint(self.window, byref(info))

    # ---- Input ----

    def click(self, spot: tuple[str, int]) -> None:
        kind, index = spot
        if kind == "close":
            self.close()
            return
        if kind in ("open", "tuck"):
            self.opened_over = kind == "open"
            self.follow()
        elif kind == "tab":
            self.tab, self.top, self.focus = shelf.TABS[index], 0, -1
        elif kind == "row" and index < len(self._shown()):
            self.focus = -1
            self.chosen ^= {self._shown()[index].file}
        elif kind == "button":
            if self.copy:
                self.copy.stopped = not self.copy.sending
            else:
                self.save()
        elif kind == "message" and self.message.endswith("Show in folder") and self.saved.exists():
            show_in_folder(self.saved)
        self.redraw()

    def key(self, code: int) -> None:
        entries = self._shown()
        control = _user.GetKeyState(0x11) < 0
        if code in (0x26, 0x28) and entries:  # up, down
            self.focus = max(0, min(len(entries) - 1, self.focus + (1 if code == 0x28 else -1)))
            room, height = self._list(), self.s(ROW)
            self._scroll(min(0, self.focus * height - self.top) or max(0, (self.focus + 1) * height - self.top - (room.bottom - room.top)))
        elif code in (0x25, 0x27):  # left, right
            self.click(("tab", (shelf.TABS.index(self.tab) + (1 if code == 0x27 else 2)) % 3))
        elif code == 0x20 and 0 <= self.focus < len(entries):
            self.chosen ^= {entries[self.focus].file}
        elif code == 0x0D and not self.copy:
            self.save()
        elif code == 0x41 and control:
            self.chosen |= {entry.file for entry in entries}
        self.redraw()

    def _message(self, window: int, message: int, first: int, second: int) -> int:
        try:
            answer = self._handle(message, first or 0, second or 0) if getattr(self, "window", None) == window else None
        except Exception:  # noqa: BLE001 - one failed click or repaint must not end the shelf
            answer = 0
        return _user.DefWindowProcW(window, message, first, second) if answer is None else answer

    def _handle(self, message: int, first: int, second: int) -> int | None:
        x, y = ctypes.c_short(second & 0xFFFF).value, ctypes.c_short(second >> 16 & 0xFFFF).value
        if message == WM_APP:
            while not self.later.empty():
                self.later.get()()
        elif message == 0x0F:  # WM_PAINT
            self._paint_message()
        elif message == 0x14:  # WM_ERASEBKGND
            return 1
        elif message == 0x113 and first == 2:  # WM_TIMER
            _tidy()
        elif message == 0x113:
            if self.process and not self.process.open() and not self.closing:
                self.close()
            else:
                self.follow()
                self.redraw()
        elif message == 0x200:  # WM_MOUSEMOVE
            self._moved(x, y, first)
        elif message == 0x2A3:  # WM_MOUSELEAVE
            self.hot = None
            self.redraw()
        elif message == 0x201:  # WM_LBUTTONDOWN
            self.pressed, self.press_at = self._at(x, y), (x, y)
            _user.SetCapture(self.window)
        elif message == 0x202:  # WM_LBUTTONUP
            pressed, self.pressed = self.pressed, None
            _user.ReleaseCapture()
            if pressed and pressed == self._at(x, y):
                self.click(pressed)
        elif message == 0x20A:  # WM_MOUSEWHEEL
            self._scroll(-ctypes.c_short(first >> 16 & 0xFFFF).value * self.s(ROW) * 2 // 120)
            self.redraw()
        elif message == 0x100:  # WM_KEYDOWN
            self.key(first)
        elif message == 0x84 and not self.pid:  # WM_NCHITTEST: a shelf on its own moves by its title
            area = wintypes.RECT()
            _user.GetWindowRect(self.window, byref(area))
            return 2 if y < area.top + self.s(BAR) and x < area.right - self.s(40) else 1
        elif message == 0x2E0 and not self.pid:  # WM_DPICHANGED
            self._rescale(first & 0xFFFF)
            spot = wintypes.RECT.from_address(second)
            _user.SetWindowPos(self.window, None, spot.left, spot.top, spot.right - spot.left, spot.bottom - spot.top, 0x14)
        elif message == 0x10:  # WM_CLOSE
            self.close()
        elif message == 0x02:  # WM_DESTROY
            self.drop_target.stop()
            _user.PostQuitMessage(0)
        else:
            return None
        return 0

    def _moved(self, x: int, y: int, keys: int) -> None:
        far = max(abs(x - self.press_at[0]), abs(y - self.press_at[1])) > _user.GetSystemMetrics(68)
        if self.pressed and self.pressed[0] == "row" and keys & 1 and far and not self.dragging:
            index = self.pressed[1]
            _user.ReleaseCapture()
            if index < len(self._shown()):
                self.drag(index)
            return
        hot = self._at(x, y)
        if hot != self.hot:
            self.hot = hot
            _user.TrackMouseEvent(byref(Track(ctypes.sizeof(Track), 2, self.window, 0)))
            self.redraw()


def _count(files: int) -> str:
    return "1 file" if files == 1 else f"{files} files"


def _tidy() -> None:
    """Remove copies made for earlier drags. A program may still read a recent one."""
    try:
        for folder in STAGE.iterdir():
            if time.time() - folder.stat().st_mtime > STAGE_SECONDS:
                shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        pass


def prepare() -> None:
    """What Windows needs before the first window: real pixels, picture reading, drag and drop."""
    _user.SetProcessDpiAwarenessContext(c_void_p(-4))
    token, startup = c_size_t(), (c_size_t * 4)(1, 0, 0, 0)
    _plus.GdiplusStartup(byref(token), byref(startup), None)
    windows_drag.start_ole()


def run(phone: Phone, pid: int) -> int:
    _lock = _kernel.CreateMutexW(None, 1, shelf.lock_name(phone.serial, pid))
    if ctypes.get_last_error() == ALREADY_EXISTS:  # this desktop already has its shelf
        return 0
    prepare()
    _tidy()
    window = ShelfWindow(phone, pid)
    window.show()
    window.start_threads()
    message = wintypes.MSG()
    while _user.GetMessageW(byref(message), None, 0, 0) > 0:
        _user.TranslateMessage(byref(message))
        _user.DispatchMessageW(byref(message))
    if window.watcher:
        window.watcher.kill()
    _tidy()
    os._exit(0)  # reading threads may still wait for the phone; copies have finished
