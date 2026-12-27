"""Copying files never replaces one, never trusts a name, and never keeps an incomplete copy."""
import hashlib
import io
import json
import os
import shlex
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import desktop_drops as drops
from adapt_adb import phone_files as files
from adapt_adb.cli import app
from adapt_adb.device_state import DetectionError

DROPS = files.INBOX + "/.adapt-drop-0123456789ab"


class FakePhone(files.Phone):
    """A phone's storage in memory. It runs the few commands ADAPT uses, split as a real shell would."""

    def __init__(self, content=None):
        self.serial, self.content, self.folders = "a", dict(content or {}), {files.INBOX}
        self.commands, self.scanned, self.damage, self.free = [], [], False, 10**9

    def run(self, *args, timeout=20):
        if args[0] == "push":
            self.content[args[2]] = Path(args[1]).read_bytes()[: -1 if self.damage else None]
            return 0, ""
        words = shlex.split(args[1])
        self.commands.append(words)
        return getattr(self, "do_" + words[0])(words[1:])

    def pull(self, path, target, size, progress):
        target.write_bytes(self.content[path][: -1 if self.damage else None])
        return progress(target.stat().st_size)

    def do_stat(self, words):
        data = self.content.get(words[-1])
        return (0, f"{id(data)}|{len(data)}|0\r\n") if data is not None else (1, "")

    def do_test(self, words):
        exists = words[1] in self.content or (words[1] in self.folders and words[0] != "-f")
        return (0 if exists else 1), ""

    def do_mkdir(self, words):
        self.folders.add(words[-1])
        return 0, ""

    def do_rmdir(self, words):
        if any(path.startswith(words[0] + "/") for path in self.content):
            return 1, ""
        self.folders.discard(words[0])
        return 0, ""

    def do_mv(self, words):
        assert words[0] == "-n"
        if words[1] not in self.content:
            return 1, ""
        if words[2] not in self.content:
            self.content[words[2]] = self.content.pop(words[1])
        return 0, ""

    def do_rm(self, words):
        self.content.pop(words[1], None)
        return 0, ""

    def do_sha256sum(self, words):
        return 0, hashlib.sha256(self.content[words[0]]).hexdigest() + "  " + words[0]

    def do_df(self, words):
        return 0, f"Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/fuse 9 9 {self.free} 7% /storage"

    def do_find(self, words):
        rows = [f"{len(data)}|{number}|{number}|{path}" for number, (path, data) in enumerate(self.content.items())
                if path.rsplit("/", 1)[0] == words[0] and not path.rsplit("/", 1)[1].startswith(".")]
        return 0, "\n".join(rows)

    def do_content(self, words):
        self.scanned.append(words[-1])
        return 0, ""

    def do_cmd(self, words):
        return 0, ""

    def do_dumpsys(self, words):
        return 0, ""


def there(phone):
    return {path.removeprefix(files.INBOX + "/"): data for path, data in phone.content.items()}


@pytest.mark.parametrize("name, clean", [
    ("photo.jpg", "photo.jpg"), ("it's a ü.txt", "it's a ü.txt"), ("../../etc/passwd", "_.._etc_passwd"), ("a/b\\c.txt", "a_b_c.txt"),
    ("..", "file"), ("", "file"), (".hidden", "hidden"), ("con", "_con"), ("NUL.txt", "_NUL.txt"), ("CON .txt", "_CON.txt"), ("COM1.tar.gz", "_COM1.tar.gz"),
    ("report.pdf:evil.exe", "report.pdf_evil.exe"), ("a\nb\x00\x1b[2J.txt", "a_b__[2J.txt"), ("invoice\u202egpj.exe", "invoice_gpj.exe"),
    ("trailing. . ", "trailing"), ("$(reboot);`id`.txt", "$(reboot);`id`.txt"), ("-rf", "-rf")])
def test_names_become_plain_file_names(name, clean):
    assert files.clean_name(name) == clean


def test_a_long_name_keeps_its_ending():
    name = files.clean_name("ü" * 300 + ".jpg")
    assert name.endswith("ü.jpg") and len(name.encode()) <= files.MAX_NAME_BYTES


@pytest.mark.parametrize("name, attempt, result", [("a.txt", 0, "a.txt"), ("a.txt", 1, "a (1).txt"), ("a (1).txt", 1, "a (2).txt"), ("README", 2, "README (2)")])
def test_a_taken_name_gets_a_number(name, attempt, result):
    assert files.numbered(name, attempt) == result


def test_sending_keeps_the_file_already_there_and_shows_the_new_one_to_apps(tmp_path):
    phone = FakePhone({files.INBOX + "/a.txt": b"old"})
    (tmp_path / "a.txt").write_bytes(b"new")
    assert files.send_files(phone, [tmp_path / "a.txt"]) == [{"name": "a (1).txt", "size": 3}]
    assert there(phone) == {"a.txt": b"old", "a (1).txt": b"new"} and phone.folders == {files.INBOX}
    assert phone.scanned == [files.INBOX + "/a (1).txt"]


def test_an_incomplete_copy_is_never_kept(tmp_path):
    phone = FakePhone({files.INBOX + "/b.txt": b"phone"})
    phone.damage = True
    (tmp_path / "a.txt").write_bytes(b"new")
    with pytest.raises(DetectionError, match="did not arrive complete"):
        files.send_files(phone, [tmp_path / "a.txt"])
    assert there(phone) == {"b.txt": b"phone"}
    with pytest.raises(DetectionError, match="did not arrive complete"):
        files.get_files(phone, files.list_files(phone, files.INBOX), tmp_path / "got")
    assert list((tmp_path / "got").iterdir()) == []


def test_folders_big_batches_and_a_full_phone_are_refused_before_copying(tmp_path, monkeypatch):
    phone = FakePhone()
    small = tmp_path / "a"
    small.write_bytes(b"x")
    for paths in ([tmp_path], [small] * (files.MAX_FILES + 1)):
        with pytest.raises(DetectionError):
            files.send_files(phone, paths)
    phone.free = 10
    with pytest.raises(DetectionError, match="free space"):
        files.send_files(phone, [small])
    assert phone.content == {} and phone.folders == {files.INBOX}


def test_getting_a_file_never_replaces_one_and_marks_it_as_downloaded(tmp_path):
    phone = FakePhone({files.INBOX + "/a.txt": b"phone"})
    (tmp_path / "a.txt").write_bytes(b"mine")
    saved = files.get_files(phone, files.list_files(phone, files.INBOX), tmp_path)
    assert saved == [tmp_path / "a (1).txt"] and saved[0].read_bytes() == b"phone" and (tmp_path / "a.txt").read_bytes() == b"mine"
    if os.name == "nt":
        assert "ZoneId=3" in Path(f"{saved[0]}:Zone.Identifier").read_text()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file names")
def test_a_hostile_name_stays_inside_the_folder(tmp_path):
    phone = FakePhone({files.INBOX + "/x\\..\\evil.exe": b"x", files.INBOX + "/a:b": b"y"})
    saved = files.get_files(phone, files.list_files(phone, files.INBOX), tmp_path)
    assert {path.parent for path in saved} == {tmp_path} and {path.name for path in saved} == {"x_.._evil.exe", "a_b"}


@pytest.mark.parametrize("name", ["$(reboot).txt", "a; rm -rf x", "it's \"quoted\"", "`id`", "a && b", "-n"])
def test_a_name_never_becomes_a_command(name, tmp_path):
    phone = FakePhone({f"{DROPS}/{name}": b"x"})
    files.settle(phone, f"{DROPS}/{name}", name)
    assert {words[0] for words in phone.commands} <= {"test", "stat", "mv", "content"}
    assert ["mv", "-n", f"{DROPS}/{name}", f"{files.INBOX}/{files.clean_name(name)}"] in phone.commands


def test_the_list_ignores_lines_that_are_not_files_in_the_folder(monkeypatch):
    phone = FakePhone()
    inside = files.INBOX + "/ok.txt"
    monkeypatch.setattr(phone, "do_find", lambda words: (0, f"1|5|7|{inside}\n1|5|7|/data/secret\n1|5|7|{files.INBOX}/a/b\ngarbage\n9|9|9|{files.INBOX}/bad\ufffd"))
    found = files.list_files(phone, files.INBOX)
    assert found == [files.PhoneFile(inside, 1, 5)] and found[0].arrived == 7


def test_choosing_by_name_or_newest(monkeypatch):
    phone = FakePhone({files.INBOX + "/old.txt": b"1", files.SOURCES[1] + "/photo.jpg": b"2", files.INBOX + "/New.txt": b"3"})
    assert [f.name for f in files.choose_files(phone, [], 2)] == ["New.txt", "photo.jpg"]
    assert [f.name for f in files.choose_files(phone, ["new.TXT"], 0)] == ["New.txt"]
    for names, latest in ((["gone"], 0), (["old.txt"], 1)):
        with pytest.raises(DetectionError):
            files.choose_files(phone, names, latest)


def test_commands_report_what_they_did(tmp_path, monkeypatch):
    phone = FakePhone()
    monkeypatch.setattr(files, "pick_phone", lambda serial: phone)
    (tmp_path / "a.txt").write_bytes(b"new")
    sent = CliRunner().invoke(app, ["files", "send", str(tmp_path / "a.txt"), "--json"])
    assert sent.exit_code == 0 and json.loads(sent.stdout)["files"] == [{"name": "a.txt", "size": 3}]
    assert "a.txt" in CliRunner().invoke(app, ["files", "list"]).stdout
    got = CliRunner().invoke(app, ["files", "get", "--to", str(tmp_path / "got"), "--json"])
    assert json.loads(got.stdout)["files"] == [str(tmp_path / "got" / "a.txt")]
    missing = CliRunner().invoke(app, ["files", "get", "nothing", "--json"])
    assert missing.exit_code == 2 and json.loads(missing.stdout)["failure"]["id"] == "files.not_found"


@pytest.mark.parametrize("line, name", [
    (f"w\t{DROPS}\tphoto 1.jpg\r\n", "photo 1.jpg"), (f"n\t{DROPS}\tphoto.jpg", None), ("w\t/data\tphoto.jpg", None),
    (f"w\t{DROPS}\t../x", None), (f"w\t{DROPS}\t.part", None), (f"w\t{DROPS}\ta\tb", None), ("", None)])
def test_only_a_finished_file_in_the_drop_folder_counts(line, name):
    assert drops.finished_name(line, DROPS) == name


def test_dropped_files_are_delivered_until_the_window_closes(monkeypatch):
    phone = FakePhone({files.INBOX + "/a.txt": b"old", DROPS + "/left.txt": b"left", DROPS + "/a.txt": b"new"})
    phone.folders.add(DROPS)

    class Watcher:
        stdout = io.BytesIO(f"w\t{DROPS}\ta.txt\r\n".encode())

        def poll(self):
            return None

        def kill(self):
            pass

    class Window:
        def __init__(self):
            self.checks = 3

        def open(self):
            self.checks -= 1
            return self.checks > 0

    phone.watch = lambda folder: Watcher()
    monkeypatch.setattr(drops, "STILL_SECONDS", 0)
    drops.serve(phone, Window(), DROPS)
    assert there(phone) == {"a.txt": b"old", "a (1).txt": b"new", "left.txt": b"left"} and DROPS not in phone.folders


def test_the_helper_refuses_odd_arguments():
    assert drops.main([]) == drops.main(["a", "x"]) == drops.main(["a", "1", files.INBOX]) == 2


def test_a_file_still_arriving_is_not_delivered(monkeypatch):
    phone = FakePhone({DROPS + "/big.bin": b"1"})

    def grow(words):
        phone.content[DROPS + "/big.bin"] += b"1"
        return 0, f"1|{len(phone.content[DROPS + '/big.bin'])}|0"

    phone.do_stat = grow
    phone.watch = lambda folder: type("Watcher", (), {"stdout": io.BytesIO(), "poll": lambda self: None, "kill": lambda self: None})()
    ticks = iter(range(0, 1000, 20))
    monkeypatch.setattr(drops.time, "monotonic", lambda: next(ticks))
    drops.serve(phone, type("Window", (), {"open": lambda self: False})(), DROPS)
    assert list(there(phone)) == [DROPS.rsplit("/", 1)[1] + "/big.bin"]


def test_a_failed_move_or_another_file_in_its_place_is_never_reported_as_saved(monkeypatch):
    phone = FakePhone({DROPS + "/a.txt": b"new"})

    def replaced(words):
        phone.content[words[2]] = b"someone else's"
        del phone.content[words[1]]
        return 0, ""

    monkeypatch.setattr(phone, "do_mv", replaced)
    for name in ("a.txt", "gone.txt"):
        with pytest.raises(DetectionError, match="could not be saved"):
            files.settle(phone, f"{DROPS}/{name}", name)


def test_only_copies_made_here_are_cleaned_up(tmp_path):
    phone = FakePhone()
    push = phone.run

    def run(*args, timeout=20):
        if args[0] == "push":
            phone.content[args[2][:-1] + "1"] = b"another app's"
            return 1, ""
        return push(*args, timeout=timeout)

    phone.run = run
    for name in "ab":
        (tmp_path / name).write_bytes(b"x")
    with pytest.raises(DetectionError):
        files.send_files(phone, [tmp_path / "a", tmp_path / "b"])
    assert list(phone.content.values()) == [b"another app's"]


def test_a_copy_ends_when_more_arrives_than_announced(tmp_path):
    phone = object.__new__(files.Phone)
    phone._prefix = [sys.executable, "-c", "import sys, time; f = open(sys.argv[-1], 'wb'); f.write(b'x' * 1000); f.flush(); time.sleep(20)"]
    assert phone.pull("/x", tmp_path / "x", 10, lambda arrived: True) is False
    assert phone.pull("/x", tmp_path / "y", 5000, lambda arrived: arrived < 1000) is False


def test_stopping_a_copy_leaves_nothing_behind(tmp_path):
    phone = FakePhone({files.INBOX + "/a.txt": b"phone"})
    with pytest.raises(DetectionError):
        files.get_files(phone, files.list_files(phone, files.INBOX), tmp_path / "got", lambda file, arrived: False)
    assert list((tmp_path / "got").iterdir()) == []


def test_the_exact_name_wins_and_an_unclear_one_is_refused():
    phone = FakePhone({files.INBOX + "/ss.txt": b"1", files.INBOX + "/\u00df.txt": b"2"})
    assert [f.name for f in files.choose_files(phone, ["\u00df.txt"], 0)] == ["\u00df.txt"]
    with pytest.raises(DetectionError, match="more than one"):
        files.choose_files(phone, ["SS.txt"], 0)
    with pytest.raises(DetectionError) as error:
        files.choose_files(phone, ["a\x1b[2J"], 0)
    assert "\x1b" not in str(error.value)


def test_expected_names_match_the_copies(tmp_path):
    phone = FakePhone({files.INBOX + "/a.txt": b"1", files.SOURCES[1] + "/A.txt": b"2", files.SOURCES[1] + "/b?.txt": b"3"})
    chosen = [files.PhoneFile(path, 1, 0) for path in phone.content]
    if os.name == "nt":
        assert [path.name for path in files.get_files(phone, chosen, tmp_path)] == files.expected_names(chosen) == ["a.txt", "A (1).txt", "b_.txt"]
