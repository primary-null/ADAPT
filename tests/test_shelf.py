"""The shelf shows the newest files, stands beside the desktop, and hands files over only after the drop."""
import os
import struct
import sys

import pytest

from adapt_adb import phone_files as files
from adapt_adb import shelf
from adapt_adb.phone_files import PhoneFile
from adapt_adb.shelf import Entry, Rect

WORK = Rect(0, 0, 3840, 2100)


def entry(name, modified, photo=False):
    return Entry(PhoneFile(f"{files.SOURCES[1] if photo else files.INBOX}/{name}", 1, modified), photo)


def test_the_newest_come_first_and_tabs_split_them(monkeypatch):
    there = {files.INBOX: [entry("a.pdf", 5).file, entry("b.pdf", 1).file], files.SOURCES[1]: [entry("c.jpg", 3, True).file],
             files.SOURCES[2]: [entry("d.png", 9, True).file], files.SOURCES[3]: []}
    monkeypatch.setattr(shelf, "list_files", lambda phone, folder: there[folder])
    found = shelf.recent(None)
    names = {tab: [one.file.name for one in shelf.shown(found, tab)] for tab in shelf.TABS}
    assert names == {"Newest": ["d.png", "a.pdf", "c.jpg", "b.pdf"], "Photos": ["d.png", "c.jpg"], "Downloads": ["a.pdf", "b.pdf"]}


def test_a_file_that_just_arrived_comes_first_whatever_its_own_date(monkeypatch):
    now, day = 1_000_000_000, 24 * 3600
    monkeypatch.setattr(shelf.time, "time", lambda: now)
    there = {files.INBOX: [PhoneFile(f"{files.INBOX}/{name}", 1, modified, arrived) for name, modified, arrived in (
        ("fresh.txt", now - 60, now - 60), ("sent.pdf", 5, now - 10), ("sent long ago.pdf", 6, now - 2 * day))]}
    there[files.SOURCES[1]] = [PhoneFile(f"{files.SOURCES[1]}/old.jpg", 1, 7, now)]
    monkeypatch.setattr(shelf, "list_files", lambda phone, folder: there.get(folder, []))
    found = shelf.recent(None)
    assert [one.file.name for one in found] == ["sent.pdf", "fresh.txt", "old.jpg", "sent long ago.pdf"]
    assert shelf.ago(now - shelf.since(found[0], now)) == "just now"


def test_only_the_phones_own_pictures_are_opened_unasked():
    assert entry("a.JPG", 0, True).has_picture and not entry("a.jpg", 0).has_picture and not entry("a.mp4", 0, True).has_picture
    assert [entry(name, 0).ending for name in ("a.PDF", "README", "a.\u202ex", "a.toolong")] == ["pdf", "file", "file", "file"]


@pytest.mark.parametrize("seconds, text", [(-50, "just now"), (59, "just now"), (130, "2 min ago"), (3600, "1 hour ago"), (7300, "2 hours ago"),
                                           (90000, "yesterday"), (200000, "2 days ago")])
def test_ages(seconds, text):
    assert shelf.ago(seconds) == text


@pytest.mark.parametrize("desktop, spot, over", [
    (Rect(500, 100, 2500, 1300), Rect(2500, 100, 2800, 1300), False), (Rect(1800, 100, 3800, 1300), Rect(1500, 100, 1800, 1300), False),
    (Rect(0, 0, 3840, 2100), Rect(3540, 0, 3840, 2100), True), (Rect(0, 0, 3840, 2160), Rect(3540, 0, 3840, 2160), True),
    (Rect(500, 100, 900, 200), Rect(900, 100, 1200, 420), False)])
def test_it_stands_beside_the_desktop_or_on_it_when_there_is_no_room(desktop, spot, over):
    assert shelf.place(desktop, WORK, 300) == (spot, over)


def camera_file(order="<", turned=6, length=None):
    small = b"\xff\xd8small\xff\xd9"
    first = struct.pack(order + "HHHIHHI", 1, 0x112, 3, 1, turned, 0, 26)
    second = struct.pack(order + "HHHIIHHIII", 2, 0x201, 4, 1, 56, 0x202, 4, 1, length or len(small), 0)
    exif = (b"II*\0" if order == "<" else b"MM\0*") + struct.pack(order + "I", 8) + first + second + small
    return b"\xff\xd8\xff\xe1" + struct.pack(">H", len(exif) + 8) + b"Exif\0\0" + exif + b"\xff\xda"


@pytest.mark.parametrize("order", "<>")
def test_the_small_picture_in_a_photo_is_found(order):
    assert shelf.small_picture(camera_file(order)) == (b"\xff\xd8small\xff\xd9", 6)


def test_damaged_photos_have_no_small_picture():
    good = camera_file()
    assert shelf.small_picture(camera_file(length=9999)) is None and shelf.small_picture(camera_file(turned=77))[1] == 1
    for data in [b"", b"\x89PNG", b"\xff\xd8\xff\xe1\0\0", *(good[:cut] for cut in range(len(good) - 3)), *(good[:12] + bytes([255]) * n + good[12 + n:] for n in range(60))]:
        assert shelf.small_picture(data) is None or data[:12] == good[:12]


def test_odd_arguments_are_refused():
    assert shelf.main([]) == shelf.main(["a", "x"]) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drag and drop")
@pytest.mark.parametrize("works", [True, False])
def test_dragged_files_are_copied_only_after_the_drop(tmp_path, works):
    from adapt_adb import windows_drag as drag

    drag.start_ole()
    asked = []
    expected, real = [tmp_path / "a \u00e9.txt", tmp_path / "b"], [tmp_path / "a \u00e9 (1).txt"]
    data = drag.DragFiles([drag.DragFile(path, 1, 0) for path in expected], lambda: asked.append(1) or (real if works else None), lambda: None, lambda: False)
    data._add()
    assert drag.dropped_files(data.pointer) == expected and not asked
    data.drop()
    assert drag.dropped_files(data.pointer) == drag.dropped_files(data.pointer) == (real if works else []) and asked == [1]
    data._release()
    assert data not in drag._alive


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drag and drop")
def test_explorer_gets_names_at_once_and_contents_later(tmp_path):
    from ctypes import byref, c_void_p, string_at

    from adapt_adb import windows_drag as drag

    drag.start_ole()
    asked, copy = [], tmp_path / "copy"
    copy.write_bytes(b"hello")
    data = drag.DragFiles([drag.DragFile(tmp_path / "a \u00e9.txt", 5_000_000_000, 0)], lambda: asked.append(1) or [copy], lambda: None, lambda: True)
    data._add()

    def get(form, index=-1):
        medium = drag.StgMedium()
        return drag.call(data.pointer, 3, [c_void_p, c_void_p], byref(drag.FormatEtc(form, None, 1, index, 5)), byref(medium)), medium

    assert drag.dropped_files(data.pointer) == [] and get(drag.CONTENTS, 0)[0] == drag.NOT_OFFERED
    data.drop()
    code, names = get(drag.NAMES)
    text = string_at(drag._kernel.GlobalLock(names.handle), 4 + 592)
    assert code == 0 and text[:4] == b"\1\0\0\0" and text[76:].decode("utf-16-le").rstrip("\0") == "a \u00e9.txt"
    assert int.from_bytes(text[68:72], "little") << 32 | int.from_bytes(text[72:76], "little") == 5_000_000_000 and not asked
    code, contents = get(drag.CONTENTS, 0)
    assert code == 0 and contents.kind == drag.TYMED_ISTREAM and asked == [1] and get(drag.CONTENTS, 1)[0] == drag.NOT_OFFERED
    for medium in (names, contents):
        drag._ole.ReleaseStgMedium(byref(medium))
    data._release()


@pytest.mark.skipif(os.name == "nt", reason="other systems")
def test_other_systems_get_no_shelf():
    assert shelf.start("a", 1) is False
