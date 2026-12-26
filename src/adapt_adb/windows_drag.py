"""Drag files out of an ADAPT window into any Windows program, and take files dropped on it.

A dragged phone file is not on the computer yet. Programs under the pointer are shown where it will
be; the copy is made only after the drop, when the receiving program asks for it. Most programs wait
for a list of finished files. File Explorer would stand still meanwhile, so it gets names and sizes
instead, and reads the contents in the background. Everything here runs on the thread that called
`start_ole` and owns the window.
"""
from __future__ import annotations

import ctypes
import os
import struct
import uuid
from collections.abc import Callable
from ctypes import (
    byref,
    c_int,
    c_long,
    c_ubyte,
    c_uint,
    c_uint16,
    c_uint32,
    c_uint64,
    c_void_p,
    c_wchar_p,
    wintypes,
)
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CF_HDROP = 15
TYMED_HGLOBAL, TYMED_ISTREAM = 1, 4
INTERNET_ZONE = 3
COPY = 1  # DROPEFFECT_COPY: the only effect offered, so no program can move or delete a phone file
S_OK, S_FALSE = 0, 1
E_FAIL, E_NOINTERFACE, E_POINTER, NOT_OFFERED, CANCELLED = (code - 2**32 for code in (0x80004005, 0x80004002, 0x80004003, 0x80040064, 0x800704C7))
DRAGDROP_S_DROP, DRAGDROP_S_CANCEL, DRAGDROP_S_USEDEFAULTCURSORS = 0x40100, 0x40101, 0x40102
MK_LBUTTON = 1

IID_UNKNOWN = "00000000-0000-0000-C000-000000000046"
IID_DATA_OBJECT = "0000010E-0000-0000-C000-000000000046"
IID_DROP_SOURCE = "00000121-0000-0000-C000-000000000046"
IID_DROP_TARGET = "00000122-0000-0000-C000-000000000046"
IID_ASYNC = "3D8B0590-F691-11D2-8EA9-006097DF5BD4"
IID_DRAG_HELPER = "DE5BF786-477A-11D2-839D-00C04FD918D0"
CLSID_DRAG_HELPER = "4657278A-411B-11D2-839A-00C04FD918D0"


class FormatEtc(ctypes.Structure):
    _fields_ = [("format", c_uint16), ("device", c_void_p), ("aspect", c_uint32), ("index", c_long), ("medium", c_uint32)]


class StgMedium(ctypes.Structure):
    _fields_ = [("kind", c_uint32), ("handle", c_void_p), ("owner", c_void_p)]


class DragImage(ctypes.Structure):
    _fields_ = [("width", c_long), ("height", c_long), ("x", c_long), ("y", c_long), ("bitmap", c_void_p), ("key", c_uint32)]


def _guid(text: str) -> Any:
    return (c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _library(name: str, **functions: tuple[Any, list[Any]]) -> Any:
    library = ctypes.WinDLL(name, use_last_error=True)
    for function, (result, arguments) in functions.items():
        entry = getattr(library, function)
        entry.restype, entry.argtypes = result, arguments
    return library


if os.name == "nt":
    _ole = _library("ole32", OleInitialize=(c_long, [c_void_p]), DoDragDrop=(c_long, [c_void_p, c_void_p, c_uint32, c_void_p]),
                    RegisterDragDrop=(c_long, [c_void_p, c_void_p]), RevokeDragDrop=(c_long, [c_void_p]), ReleaseStgMedium=(None, [c_void_p]),
                    CoCreateInstance=(c_long, [c_void_p, c_void_p, c_uint32, c_void_p, c_void_p]))
    _shell = _library("shell32", SHCreateDataObject=(c_long, [c_void_p, c_uint, c_void_p, c_void_p, c_void_p, c_void_p]),
                      DragQueryFileW=(c_uint, [c_void_p, c_uint, c_void_p, c_uint]), SHCreateStdEnumFmtEtc=(c_long, [c_uint, c_void_p, c_void_p]))
    _shlwapi = _library("shlwapi", SHCreateStreamOnFileEx=(c_long, [c_wchar_p, c_uint32, c_uint32, c_int, c_void_p, c_void_p]))
    _user = _library("user32", RegisterClipboardFormatW=(c_uint, [c_wchar_p]), GetCursorPos=(c_int, [c_void_p]), WindowFromPoint=(c_void_p, [wintypes.POINT]),
                     GetWindowThreadProcessId=(c_uint32, [c_void_p, c_void_p]))
    NAMES, CONTENTS, ZONE = (_user.RegisterClipboardFormatW(name) for name in ("FileGroupDescriptorW", "FileContents", "ZoneIdentifier"))
    _kernel = _library("kernel32", GlobalAlloc=(c_void_p, [c_uint, ctypes.c_size_t]), GlobalLock=(c_void_p, [c_void_p]),
                       GlobalUnlock=(c_int, [c_void_p]), GlobalFree=(c_void_p, [c_void_p]),
                       OpenProcess=(c_void_p, [c_uint32, c_int, c_uint32]), CloseHandle=(c_int, [c_void_p]),
                       QueryFullProcessImageNameW=(c_int, [c_void_p, c_uint32, c_void_p, c_void_p]))


def start_ole() -> None:
    if _ole.OleInitialize(None) < 0:
        raise OSError("Windows drag and drop is not available")


def call(pointer: int, slot: int, types: list[Any], *arguments: Any) -> int:
    """Call one method of a Windows object by its place in the object's method table."""
    table = c_void_p.from_address(pointer).value or 0
    method = c_void_p.from_address(table + slot * ctypes.sizeof(c_void_p)).value or 0
    return ctypes.WINFUNCTYPE(c_long, c_void_p, *types)(method)(pointer, *arguments)


def release(pointer: int | None) -> None:
    if pointer:
        call(pointer, 2, [])


_alive: set[ComObject] = set()  # Windows holds bare pointers: keep the Python side until the last release


class ComObject:
    """A Windows object with one or more interfaces, each a list of (method, argument types)."""

    def __init__(self, *interfaces: tuple[str, list[tuple[Callable[..., int], list[Any]]]]) -> None:
        self._count = 0
        self._keep: list[Any] = []
        self._pointers: dict[bytes, int] = {}
        query = (self._query, [c_void_p, c_void_p])
        for iid, methods in interfaces:
            entries = [ctypes.WINFUNCTYPE(c_long, c_void_p, *types)(self._guard(method))
                       for method, types in [query, (self._add, []), (self._release, []), *methods]]
            table = (c_void_p * len(entries))(*(ctypes.cast(entry, c_void_p).value for entry in entries))
            head = c_void_p(ctypes.addressof(table))
            self._keep += [entries, table, head]
            self._pointers[uuid.UUID(iid).bytes_le] = ctypes.addressof(head)
        self.pointer = next(iter(self._pointers.values()))
        self._pointers[uuid.UUID(IID_UNKNOWN).bytes_le] = self.pointer

    @staticmethod
    def _guard(method: Callable[..., int]) -> Callable[..., int]:
        def run(_this: int, *arguments: Any) -> int:
            try:
                return method(*arguments)
            except Exception:  # noqa: BLE001 - an error must reach Windows as a code, never unwind through it
                return E_FAIL
        return run

    def _query(self, iid: int, out: int) -> int:
        if not out:
            return E_POINTER
        found = self._pointers.get(ctypes.string_at(iid, 16))
        c_void_p.from_address(out).value = found
        if found is None:
            return E_NOINTERFACE
        self._add()
        return S_OK

    def _add(self) -> int:
        self._count += 1
        _alive.add(self)
        return self._count

    def _release(self) -> int:
        self._count -= 1
        if self._count <= 0:
            _alive.discard(self)
            self.closed()
        return max(0, self._count)

    def closed(self) -> None:
        """Called when Windows let go of the object."""


def _memory(data: bytes) -> int:
    memory = _kernel.GlobalAlloc(0x42, len(data))  # movable, zeroed
    if not memory:
        raise MemoryError
    ctypes.memmove(_kernel.GlobalLock(memory), data, len(data))
    _kernel.GlobalUnlock(memory)
    return memory


def _file_list(paths: list[Path]) -> bytes:
    """The paths in the form Windows programs exchange files in (DROPFILES)."""
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(map(str, paths)) + "\0\0").encode("utf-16-le")


def _descriptions(files: list[DragFile]) -> bytes:
    """Names, sizes and dates of files whose contents follow later (FILEGROUPDESCRIPTORW)."""
    data = struct.pack("<I", len(files))
    for file in files:
        written = (file.modified + 11644473600) * 10**7  # Windows counts from 1601
        data += struct.pack("<I32xI16xQII", 0x80004064, 0x80, written, file.size >> 32, file.size & 0xFFFFFFFF)  # attributes, date, size, progress
        data += file.path.name.encode("utf-16-le")[:518].ljust(520, b"\0")
    return data


def over_explorer() -> bool:
    """Whether the mouse is over a File Explorer window or the Windows desktop."""
    point, owner = wintypes.POINT(), wintypes.DWORD()
    _user.GetCursorPos(byref(point))
    _user.GetWindowThreadProcessId(_user.WindowFromPoint(point), byref(owner))
    process = _kernel.OpenProcess(0x1000, 0, owner.value)  # only its name is read
    if not process:
        return False
    text, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
    known = _kernel.QueryFullProcessImageNameW(process, 0, text, byref(size))
    _kernel.CloseHandle(process)
    return bool(known) and Path(text.value) == Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"


@dataclass(frozen=True)
class DragFile:
    path: Path  # where the copy will be
    size: int
    modified: int


class DragFiles(ComObject):
    """What a drag carries. `fill` runs once, after the drop, and returns the finished files."""

    def __init__(self, expected: list[DragFile], fill: Callable[[], list[Path] | None], done: Callable[[], None],
                 in_background: Callable[[], bool] = over_explorer) -> None:
        inner = c_void_p()
        if _shell.SHCreateDataObject(None, 0, None, None, _guid(IID_DATA_OBJECT), byref(inner)) < 0 or not inner.value:
            raise OSError("Windows could not start a drag")
        self._inner: int = inner.value  # Windows' own object keeps every other format, such as the drag picture
        self._expected, self._fill, self._done, self._in_background = expected, fill, done, in_background
        self._working = False
        self._target: bool | None = None
        self._filled: list[Path] | None = None
        self._asked = False
        pointer = c_void_p
        super().__init__(
            (IID_DATA_OBJECT, [
                (self._get, [pointer, pointer]), (lambda _kind, _medium: NOT_OFFERED, [pointer, pointer]), (self._offers, [pointer]),
                (self._pass(6), [pointer, pointer]), (self._pass(7, [pointer, pointer, c_int]), [pointer, pointer, c_int]), (self._list, [c_uint32, pointer]),
                (self._pass(9, [pointer, c_uint32, pointer, pointer]), [pointer, c_uint32, pointer, pointer]),
                (self._pass(10, [c_uint32]), [c_uint32]), (self._pass(11), [pointer])]),
            (IID_ASYNC, [
                (lambda _on: S_OK, [c_int]), (self._async_mode, [pointer]), (self._start, [pointer]),
                (self._in_operation, [pointer]), (self._end, [c_long, pointer, c_uint32])]))

    def _pass(self, slot: int, types: list[Any] | None = None) -> Callable[..., int]:
        return lambda *arguments: call(self._inner, slot, types or [c_void_p] * len(arguments), *arguments)

    @property
    def dropped(self) -> bool:
        return self._target is not None

    def drop(self) -> None:
        """The button was let go: from here on the files may be copied, in the way that suits this target."""
        self._target = self._in_background()

    def _formats(self) -> list[int]:
        return [NAMES, CONTENTS, ZONE] if (self._in_background() if self._target is None else self._target) else [CF_HDROP]

    def _offers(self, kind: int) -> int:
        wanted = FormatEtc.from_address(kind).format
        if wanted in self._formats():
            return S_OK
        return NOT_OFFERED if wanted in (CF_HDROP, NAMES, CONTENTS, ZONE) else call(self._inner, 5, [c_void_p], kind)

    def _list(self, direction: int, out: int) -> int:
        if direction != 1:
            return NOT_OFFERED
        # Windows reads this list once, before it is known where the files will go; `_offers` and `_get` then decide.
        kinds = [FormatEtc(kind, None, 1, -1, TYMED_ISTREAM if kind == CONTENTS else TYMED_HGLOBAL) for kind in (NAMES, CONTENTS, ZONE, CF_HDROP)]
        return _shell.SHCreateStdEnumFmtEtc(len(kinds), (FormatEtc * len(kinds))(*kinds), out)

    def _get(self, kind: int, medium: int) -> int:
        wanted = FormatEtc.from_address(kind)
        if wanted.format not in (CF_HDROP, NAMES, CONTENTS, ZONE):
            return call(self._inner, 3, [c_void_p, c_void_p], kind, medium)
        if wanted.format not in self._formats():
            return NOT_OFFERED
        out = StgMedium.from_address(medium)
        out.kind, out.handle, out.owner = TYMED_HGLOBAL, None, None
        if wanted.format == NAMES:
            out.handle = _memory(_descriptions(self._expected))
        elif wanted.format == ZONE:
            out.handle = _memory(struct.pack("<I", INTERNET_ZONE) * len(self._expected))
        elif wanted.format == CONTENTS:
            if not self.dropped or not 0 <= wanted.index < len(self._expected):
                return NOT_OFFERED
            paths, stream = self._complete(), c_void_p()
            if not paths:
                return CANCELLED  # the shelf says what went wrong; Windows needs no second message
            if _shlwapi.SHCreateStreamOnFileEx(str(paths[wanted.index]), 0x20, 0, 0, None, byref(stream)) < 0:  # read only, others may read too
                return E_FAIL
            out.kind, out.handle = TYMED_ISTREAM, stream.value
        else:
            paths = self._complete() if self.dropped else [file.path for file in self._expected]
            if not paths:
                return E_FAIL
            out.handle = _memory(_file_list(paths))
        return S_OK

    def _complete(self) -> list[Path] | None:
        if not self._asked:
            self._asked = True
            self._filled = self._fill()
        return self._filled

    # With these, File Explorer copies in the background and stays usable meanwhile.
    def _async_mode(self, out: int) -> int:
        c_int.from_address(out).value = 1
        return S_OK

    def _start(self, _context: int) -> int:
        self._working = True
        return S_OK

    def _in_operation(self, out: int) -> int:
        c_int.from_address(out).value = int(self._working)
        return S_OK

    def _end(self, _result: int, _context: int, _effects: int) -> int:
        self._working = False
        self._done()  # the receiving program has its own copy now
        return S_OK

    def closed(self) -> None:
        inner, self._inner = self._inner, 0
        release(inner)


class _Source(ComObject):
    def __init__(self, data: DragFiles) -> None:
        self._data = data
        super().__init__((IID_DROP_SOURCE, [(self._continue, [c_int, c_uint32]), (lambda _effect: DRAGDROP_S_USEDEFAULTCURSORS, [c_uint32])]))

    def _continue(self, escape: int, keys: int) -> int:
        if escape:
            return DRAGDROP_S_CANCEL
        if keys & MK_LBUTTON:
            return S_OK
        self._data.drop()
        return DRAGDROP_S_DROP


def _picture(data: DragFiles, bitmap: int, size: tuple[int, int], offset: tuple[int, int]) -> None:
    helper = c_void_p()
    if _ole.CoCreateInstance(_guid(CLSID_DRAG_HELPER), None, 1, _guid(IID_DRAG_HELPER), byref(helper)) >= 0 and helper.value:
        image = DragImage(size[0], size[1], offset[0], offset[1], bitmap, 0xFFFFFFFF)
        call(helper.value, 3, [c_void_p, c_void_p], byref(image), data.pointer)  # it owns the bitmap from here on
        release(helper.value)


def drag(data: DragFiles, bitmap: int | None = None, size: tuple[int, int] = (0, 0), offset: tuple[int, int] = (0, 0)) -> bool:
    """Follow the mouse until the button is let go. True when a program took the files."""
    source = _Source(data)
    data._add()
    source._add()
    try:
        if bitmap:
            _picture(data, bitmap, size, offset)
        effect = c_uint32()
        return _ole.DoDragDrop(data.pointer, source.pointer, COPY, byref(effect)) == DRAGDROP_S_DROP and effect.value != 0
    finally:
        source._release()
        data._release()


def dropped_files(data: int) -> list[Path]:
    """The files another program is dragging, as paths on this computer."""
    kind, medium = FormatEtc(CF_HDROP, None, 1, -1, TYMED_HGLOBAL), StgMedium()
    if call(data, 3, [c_void_p, c_void_p], byref(kind), byref(medium)) != S_OK:
        return []
    paths = []
    for number in range(_shell.DragQueryFileW(medium.handle, 0xFFFFFFFF, None, 0)):
        text = ctypes.create_unicode_buffer(_shell.DragQueryFileW(medium.handle, number, None, 0) + 1)
        _shell.DragQueryFileW(medium.handle, number, text, len(text))
        paths.append(Path(text.value))
    _ole.ReleaseStgMedium(byref(medium))
    return paths


class DropTarget(ComObject):
    """Makes a window take files. `hover(True)` while files are over it; `take(paths)` on a drop."""

    def __init__(self, window: int, allowed: Callable[[], bool], hover: Callable[[bool], None], take: Callable[[list[Path]], None]) -> None:
        self._window, self._allowed, self._hover, self._take = window, allowed, hover, take
        self._fits = False
        point = c_uint64  # a POINTL by value travels as one 64-bit number
        super().__init__((IID_DROP_TARGET, [
            (self._enter, [c_void_p, c_uint32, point, c_void_p]), (self._over, [c_uint32, point, c_void_p]),
            (self._leave, []), (self._drop, [c_void_p, c_uint32, point, c_void_p])]))
        if _ole.RegisterDragDrop(window, self.pointer) < 0:
            raise OSError("Windows did not let this window take files")

    def _answer(self, effect: int) -> int:
        allowed = c_uint32.from_address(effect).value
        c_uint32.from_address(effect).value = COPY & allowed if self._fits else 0
        return S_OK

    def _enter(self, data: int, _keys: int, _point: int, effect: int) -> int:
        kind = FormatEtc(CF_HDROP, None, 1, -1, TYMED_HGLOBAL)
        self._fits = self._allowed() and call(data, 5, [c_void_p], byref(kind)) == S_OK
        self._hover(self._fits)
        return self._answer(effect)

    def _over(self, _keys: int, _point: int, effect: int) -> int:
        return self._answer(effect)

    def _leave(self) -> int:
        self._hover(False)
        return S_OK

    def _drop(self, data: int, _keys: int, _point: int, effect: int) -> int:
        self._answer(effect)
        self._hover(False)
        paths = dropped_files(data) if self._fits else []
        if paths:
            self._take(paths)
        return S_OK

    def stop(self) -> None:
        _ole.RevokeDragDrop(self._window)
