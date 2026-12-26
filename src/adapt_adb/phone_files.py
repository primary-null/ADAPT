"""`adapt files send` and `adapt files get`: copy files between this computer and a phone, over debugging.

Every rule for moving files lives here. Nothing is ever replaced: a taken name becomes `name (1)`.
A file is copied under a temporary name, compared by size and SHA-256, and only then gets its real
name. Names from the phone are untrusted: they are cleaned, and never reach a shell unquoted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer

from adapt_adb import desktop
from adapt_adb.device_state import DetectionError, scan
from adapt_adb.dex import DexError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    current_command,
    emit_failure,
    tagged,
)
from adapt_adb.progress import operation

files_app = typer.Typer(help="Copy files between your computer and a phone, without replacing anything.")

INBOX = "/storage/emulated/0/Download"
SOURCES = (INBOX, "/storage/emulated/0/DCIM/Camera", "/storage/emulated/0/Pictures/Screenshots", "/storage/emulated/0/DCIM/Screenshots")
MAX_FILES = 100
MAX_BYTES = 4 * 1024**3
SPARE_BYTES = 200 * 1024**2  # left free on the receiving side
MAX_NAME_BYTES = 200
RESERVED = re.compile(r"(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(?:\..*)?", re.IGNORECASE)


@dataclass(frozen=True)
class PhoneFile:
    path: str
    size: int
    modified: int
    arrived: int = field(default=0, compare=False)  # when it got its place on the phone, whatever its own date says

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


class Phone:
    """One device's shell and file copies. `run` is the only place a process starts."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self._prefix = [str(desktop._adb(serial)), "-s", serial]

    def run(self, *args: str, timeout: float = 20) -> tuple[int, str]:
        try:
            done = subprocess.run([*self._prefix, *args], stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=timeout,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        except (OSError, subprocess.TimeoutExpired):
            return 1, ""
        return done.returncode, done.stdout.decode("utf-8", "replace")

    def pull(self, path: str, target: Path, size: int, progress: Callable[[int], bool]) -> bool:
        """Copy one file. Stops as soon as more arrives than the phone announced, or `progress` answers False."""
        child = subprocess.Popen([*self._prefix, "pull", path, str(target)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        deadline = time.monotonic() + _copy_seconds(size)
        try:
            while True:
                try:
                    return child.wait(timeout=0.1) == 0 and target.is_file() and target.stat().st_size == size
                except subprocess.TimeoutExpired:
                    arrived = target.stat().st_size if target.is_file() else 0
                    if target.is_dir() or arrived > size or time.monotonic() > deadline or not progress(arrived):
                        return False
        finally:
            child.kill()
            child.wait()

    def head(self, path: str, limit: int) -> bytes:
        """The first bytes of a file."""
        try:
            done = subprocess.run([*self._prefix, "exec-out", f"head -c {int(limit)} {shlex.quote(path)}"], stdin=subprocess.DEVNULL, capture_output=True,
                                  check=False, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        except (OSError, subprocess.TimeoutExpired):
            return b""
        return done.stdout[:limit]

    def watch(self, *folders: str, events: str = "w") -> subprocess.Popen[bytes]:
        """A process that prints one line for each change in the folders, for as long as it runs. `w` is a finished file."""
        watched = " ".join(f"{shlex.quote(folder)}:{events}" for folder in folders)
        return subprocess.Popen([*self._prefix, "shell", f"inotifyd - {watched}"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)

    def shell(self, *words: str, timeout: float = 20) -> tuple[int, str]:
        """Every word is quoted for the phone's shell, so a file name can never become a command."""
        return self.run("shell", " ".join(shlex.quote(word) for word in words), timeout=timeout)


def clean_name(name: str) -> str:
    """A plain file name that is safe on Windows and Android: no folders, no control or reserved characters."""
    name = unicodedata.normalize("NFC", name)
    name = "".join("_" if char in '<>:"/\\|?*' or unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") else char for char in name)
    name = name.strip().rstrip(". ").lstrip(".")
    stem, dot, ending = name.rpartition(".")
    if not dot or len(ending.encode()) > 20:
        stem, dot, ending = name, "", ""
    room = MAX_NAME_BYTES - len((dot + ending).encode())
    stem = stem.encode()[:room].decode("utf-8", "ignore").rstrip()
    name = (stem + dot + ending) or "file"
    # Windows reserves these before any ending, and ignores spaces in front of it.
    return "_" + name if RESERVED.fullmatch(re.sub(r"\s+\.", ".", name)) else name


def numbered(name: str, attempt: int) -> str:
    if attempt == 0:
        return name
    stem, dot, ending = name.rpartition(".")
    if not (dot and stem):
        stem, dot, ending = name, "", ""
    if counted := re.fullmatch(r"(.+) \((\d{1,3})\)", stem):  # "a (1)" is followed by "a (2)", not "a (1) (1)"
        stem, attempt = counted[1], int(counted[2]) + attempt
    return f"{stem} ({attempt}){dot}{ending}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _copy_seconds(size: int) -> float:
    return 60 + size / 500_000


def _check_batch(sizes: Iterable[int]) -> int:
    listed = list(sizes)
    if len(listed) > MAX_FILES or sum(listed) > MAX_BYTES:
        raise tagged(DetectionError(f"One copy is limited to {MAX_FILES} files and {MAX_BYTES // 1024**3} GB. Copy fewer files at a time."), "files.too_much")
    return sum(listed)


def list_files(phone: Phone, folder: str) -> list[PhoneFile]:
    """Plain files directly in a folder, newest first. Hidden names and names with a line break are left out."""
    _, text = phone.shell("find", folder, "-maxdepth", "1", "-type", "f", "!", "-name", ".*", "-exec", "stat", "-c", "%s|%Y|%Z|%n", "{}", "+", timeout=30)
    found = []
    for line in text.splitlines():
        match = re.fullmatch(r"(\d+)\|(\d+)\|(\d+)\|(.+)", line)
        if match and match[4].startswith(folder + "/") and "/" not in match[4][len(folder) + 1:] and "�" not in match[4] \
                and match[4][len(folder) + 1:] not in ("", ".", ".."):
            found.append(PhoneFile(match[4], int(match[1]), int(match[2]), int(match[3])))
    return sorted(found, key=lambda file: (-file.modified, file.name))


def _phone_hash(phone: Phone, path: str, size: int) -> str:
    code, text = phone.shell("sha256sum", path, timeout=_copy_seconds(size))
    match = re.match(r"\\?([0-9a-f]{64})\b", text)
    return match[1] if code == 0 and match else ""


def _phone_free(phone: Phone) -> int | None:
    _, text = phone.shell("df", "-k", INBOX)
    match = re.search(r"\s(\d+)\s+\d+%\s", text)
    return int(match[1]) * 1024 if match else None


def identity(phone: Phone, path: str) -> str | None:
    """What stays the same when a file is moved, and changes when another takes its place. None: no such file, or no answer."""
    code, text = phone.shell("stat", "-c", "%i|%s|%Y", path)
    return text.strip() if code == 0 and re.fullmatch(r"\d+\|\d+\|-?\d+", text.strip()) else None


def settle(phone: Phone, temporary: str, wanted: str, known: str | None = None) -> str:
    """Give a copied file on the phone its real name, without replacing one, and let other apps see it."""
    name = clean_name(wanted)
    known = known or identity(phone, temporary)
    for attempt in range(1000 if known else 0):
        final = f"{INBOX}/{numbered(name, attempt)}"
        if phone.shell("test", "-e", final)[0] == 0:
            continue
        phone.shell("mv", "-n", temporary, final)  # -n: a file that appeared meanwhile is kept
        if identity(phone, final) == known:
            # Without a scan, Android keeps a copied file hidden from the gallery and other apps.
            phone.shell("content", "call", "--uri", "content://media", "--method", "scan_file", "--arg", final)
            return numbered(name, attempt)
        if identity(phone, temporary) != known:
            break
    raise tagged(DetectionError(f"{name} could not be saved on the phone."), "files.copy_failed")


def send_files(phone: Phone, paths: list[Path]) -> list[dict[str, Any]]:
    for path in paths:
        if not path.is_file():
            raise tagged(DetectionError(f"{_shown(path)} is not a file on your computer. Folders cannot be sent; put them in a ZIP file first."), "files.not_a_file")
    total = _check_batch(path.stat().st_size for path in paths)
    free = _phone_free(phone)
    if free is not None and free < total + SPARE_BYTES:
        raise tagged(DetectionError("The phone does not have enough free space for these files."), "files.no_space")
    folder = f"{INBOX}/.adapt-{secrets.token_hex(6)}"
    if phone.shell("mkdir", folder)[0] != 0:
        raise tagged(DetectionError("The phone's Download folder could not be used. Unlock the phone, then try again."), "files.copy_failed")
    done: list[dict[str, Any]] = []
    started: list[str] = []
    try:
        for number, path in enumerate(paths):
            temporary, size = f"{folder}/{number}", path.stat().st_size
            started.append(temporary)
            code, _ = phone.run("push", str(path.resolve()), temporary, timeout=_copy_seconds(size))
            known = identity(phone, temporary)
            if code != 0 or known is None or _phone_hash(phone, temporary, size) != _sha256(path):
                raise tagged(DetectionError(f"{clean_name(path.name)} did not arrive complete, so it was not saved on the phone."
                                            + (f" {len(done)} other files were sent." if done else "")), "files.copy_failed")
            done.append({"name": settle(phone, temporary, path.name, known), "size": size})
    finally:
        for temporary in started:  # only the copies made above, then the empty folder
            phone.shell("rm", "-f", temporary)
        phone.shell("rmdir", folder)
    return done


def _keep(temporary: Path, folder: Path, name: str) -> Path:
    """Move a finished copy to its real name; the system refuses if that name is taken."""
    for attempt in range(1000):
        final = folder / numbered(name, attempt)
        try:
            if os.name == "nt":
                os.rename(temporary, final)  # fails on Windows when the name exists
            else:
                os.link(temporary, final)
                temporary.unlink()
        except FileExistsError:
            continue
        return final
    raise tagged(DetectionError(f"{name} could not be saved on your computer."), "files.copy_failed")


def _mark_from_phone(path: Path) -> None:
    """Windows then warns before it runs the file, as for a download."""
    if os.name == "nt":
        try:
            Path(f"{path}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n", encoding="ascii")
        except OSError as exc:
            raise tagged(DetectionError("This folder cannot mark files as downloaded. Choose one on an NTFS drive with --to."), "files.copy_failed") from exc


def expected_names(files: list[PhoneFile]) -> list[str]:
    """The names `get_files` gives these files in an empty folder."""
    names: list[str] = []
    for file in files:
        taken, name = {used.casefold() for used in names}, clean_name(file.name)
        names.append(next(option for attempt in range(MAX_FILES + 1) if (option := numbered(name, attempt)).casefold() not in taken))
    return names


def get_files(phone: Phone, files: list[PhoneFile], folder: Path, progress: Callable[[PhoneFile, int], bool] = lambda _file, _bytes: True) -> list[Path]:
    """Copy files to a folder. `progress` hears how much of a file arrived, and stops the copy by answering False."""
    total = _check_batch(file.size for file in files)
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < total + SPARE_BYTES:
        raise tagged(DetectionError("Your computer does not have enough free space for these files."), "files.no_space")
    done: list[Path] = []
    private = folder / f".adapt-{secrets.token_hex(6)}"
    private.mkdir()  # fails when it exists, so everything in it is from this copy
    try:
        for number, file in enumerate(files):
            temporary = private / str(number)
            if not phone.pull(file.path, temporary, file.size, lambda arrived, file=file: progress(file, arrived)) \
                    or _sha256(temporary) != _phone_hash(phone, file.path, file.size):
                raise tagged(DetectionError(f"{clean_name(file.name)} did not arrive complete, so it was not saved."
                                            + (f" {len(done)} other files were copied." if done else "")), "files.copy_failed")
            _mark_from_phone(temporary)
            done.append(_keep(temporary, folder, clean_name(file.name)))
    finally:
        shutil.rmtree(private, ignore_errors=True)
    return done


def pick_phone(serial: str | None) -> Phone:
    """The named phone, the only one connected, or the only one with an open desktop."""
    if serial is not None:
        return Phone(serial)
    report = scan(transport="adb")["transports"]["adb"]
    phones: dict[str, Phone] = {}
    for target in sorted((d["serial"] for d in report["devices"] if d["state"] == "device"), key=lambda s: ("_adb-tls-connect" in s or ":" in s, s)):
        phone = Phone(target)
        phones.setdefault(phone.shell("getprop", "ro.serialno")[1].strip() or target, phone)
    if len(phones) > 1:
        showing = {key: phone for key, phone in phones.items() if 'DisplayInfo{"scrcpy"' in phone.shell("dumpsys", "display")[1]}
        phones = showing if len(showing) == 1 else phones
    if len(phones) == 1:
        return next(iter(phones.values()))
    if not phones:
        raise tagged(DetectionError("No phone is connected for debugging."), "device.none_ready")
    names = "\n".join(f"  {phone.serial}" for phone in phones.values())
    raise tagged(DetectionError(f"More than one phone is connected:\n{names}\nChoose one with --serial."), "device.multiple")


def choose_files(phone: Phone, names: list[str], latest: int) -> list[PhoneFile]:
    if names and latest:
        raise tagged(DetectionError("Use file names or --latest, not both."), "files.not_found")
    if latest:
        newest = sorted((file for folder in SOURCES for file in list_files(phone, folder)), key=lambda file: -file.modified)
        if not newest:
            raise tagged(DetectionError("The phone has no files in Download, Camera or Screenshots."), "files.not_found")
        return newest[:latest]
    listed = list_files(phone, INBOX)
    chosen: list[PhoneFile] = []
    for name in names:
        fitting = [file for file in listed if file.name == name] or [file for file in listed if file.name.casefold() == name.casefold()]
        if len(fitting) != 1:
            problem = "has more than one file named" if fitting else "has no file named"
            raise tagged(DetectionError(f"The phone's Download folder {problem} {_shown(name)}. Run adapt files list to see what is there."), "files.not_found")
        chosen += fitting
    return chosen


def _shown(text: object) -> str:
    """A name as it may be printed: nothing in it can control the terminal."""
    return "".join(char if char.isprintable() else "?" for char in str(text))


def default_folder() -> Path:
    return Path.home() / "Downloads" / "ADAPT"


def _size(count: int) -> str:
    return f"{count / 1024**2:.1f} MB" if count >= 1024**2 else f"{max(1, count // 1024)} KB"


def show_in_folder(path: Path) -> None:
    """Open the folder with the file selected, ready to drag. Never opens the file itself."""
    if os.name == "nt":
        explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
        subprocess.Popen(f'"{explorer}" /select,"{path}"', executable=str(explorer))  # the name was cleaned: it cannot hold a quote


@operation("Sending files to the phone")
def send(paths: list[Path], serial: str | None = None) -> dict[str, Any]:
    phone = pick_phone(serial)
    sent = send_files(phone, paths)
    return {"schema_version": 1, "status": "sent", "serial": phone.serial, "folder": "Download", "files": sent,
            "note": "\n".join(["In the phone's Download folder:", *(f"  {file['name']} ({_size(file['size'])})" for file in sent)])}


@operation("Copying files from the phone")
def get(names: list[str], *, latest: int = 0, to: Path | None = None, show: bool = False, serial: str | None = None) -> dict[str, Any]:
    if not names and not latest:
        latest = 1
    phone = pick_phone(serial)
    saved = get_files(phone, choose_files(phone, names, latest), to or default_folder())
    if show:
        show_in_folder(saved[0])
    return {"schema_version": 1, "status": "copied", "serial": phone.serial, "files": [str(path) for path in saved],
            "note": "\n".join(["On your computer:", *(f"  {path}" for path in saved)])}


@operation("Listing the phone's files")
def listing(serial: str | None = None) -> dict[str, Any]:
    phone = pick_phone(serial)
    files = list_files(phone, INBOX)[:50]
    rows = [{"name": file.name, "size": file.size, "modified": file.modified} for file in files]
    lines = ["In the phone's Download folder, newest first:", *(f"  {clean_name(file.name)} ({_size(file.size)})" for file in files)]
    return {"schema_version": 1, "status": "observed", "serial": phone.serial, "files": rows, "note": "\n".join(lines) if files else "The phone's Download folder is empty."}


def _run(json_output: bool, action: Any, *args: Any, **options: Any) -> None:
    context = FailureContext.from_runtime(command=current_command())
    try:
        report = action(*args, **options)
    except (DetectionError, DexError) as exc:
        failure_id = classify(exc, area="files")
        if json_output:
            typer.echo(json.dumps(attach_failure({"status": "refused", "error": str(exc)}, failure_id, context)))
        else:
            typer.echo(f"Error: {exc}", err=True)
            emit_failure(failure_id, context)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(report, indent=2) if json_output else report["note"])


_SERIAL = typer.Option(None, "--serial", "-s", help="Exact ADB target. Needed only when several phones are connected.")
_JSON = typer.Option(False, "--json", help="Emit one JSON report.")


@files_app.command("send")
def send_command(paths: list[Path] = typer.Argument(..., help="Files on your computer."), serial: str | None = _SERIAL, json_output: bool = _JSON) -> None:
    """Copy files from your computer to the phone's Download folder."""
    _run(json_output, send, paths, serial=serial)


@files_app.command("get")
def get_command(names: list[str] = typer.Argument(None, help="Names in the phone's Download folder. Without one: the newest file."),
                latest: int = typer.Option(0, "--latest", min=0, max=MAX_FILES, help="Copy this many of the newest downloads, photos and screenshots."),
                to: Path | None = typer.Option(None, "--to", help="Folder on your computer. Default: Downloads\\ADAPT."),
                show: bool = typer.Option(False, "--show", help="Open the folder with the file selected, ready to drag."),
                serial: str | None = _SERIAL, json_output: bool = _JSON) -> None:
    """Copy files from the phone to your computer: by name, or the newest ones."""
    _run(json_output, get, names or [], latest=latest, to=to, show=show, serial=serial)


@files_app.command("list")
def list_command(serial: str | None = _SERIAL, json_output: bool = _JSON) -> None:
    """List the files in the phone's Download folder, newest first."""
    _run(json_output, listing, serial=serial)
