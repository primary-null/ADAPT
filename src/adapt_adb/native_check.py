"""`adapt app native-check`: is an app's native code aligned for phones with 16 KB memory pages?

Reads APK files without unpacking them: the ZIP directory, each library's local file header and its
ELF headers, and the start of the manifest. The APKs are untrusted, so every read is bounded and
anything that does not add up makes the verdict `incomplete` instead of a pass.

The rules are Google's: https://developer.android.com/guide/practices/page-sizes
"""
from __future__ import annotations

import json
import struct
import zipfile
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, BinaryIO

import typer

from adapt_adb import dev_catalog, dev_options
from adapt_adb import development as dev
from adapt_adb.device_state import validate_target
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    current_command,
    emit_failure,
)
from adapt_adb.progress import operation

PAGE = 16384
ABIS_64 = frozenset({"arm64-v8a", "x86_64", "riscv64"})
ABIS_32 = frozenset({"armeabi", "armeabi-v7a", "x86", "mips"})

MAX_APKS = 100
MAX_APK_BYTES = 4 * 1024**3
MAX_DIRECTORY_BYTES = 16 * 1024**2
MAX_ENTRIES = 100_000
MAX_LIBRARIES = 2000
MAX_MANIFEST_BYTES = 8 * 1024**2
MAX_PROGRAM_HEADERS = 128
MAX_HEADER_REACH = 64 * 1024**2  # how far into a compressed library its headers may end
MAX_INFLATED = 512 * 1024**2  # the same, added up over every compressed library
MAX_LISTED = 12  # with more libraries than this, only the problems get a line each
MAX_PROBLEM_LINES = 50

PT_LOAD, PT_GNU_RELRO, PF_W = 1, 0x6474E552, 2

NOTE = ("Alignment is necessary, not sufficient: code can still assume 4096-byte pages, so test the app on a phone "
        "with 16 KB pages. Only the .so files under lib/ in the APKs you gave were checked, not code the app unpacks "
        "or downloads.")
FIX_ELF = "rebuild it with 16 KB ELF alignment"
FIX_ZIP = "package the APK again with 16 KB zip alignment"
UNREADABLE = (OSError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, ValueError,
              OverflowError, IndexError, KeyError, struct.error)


class _Bad(Exception):
    """The input does not add up; the message is ADAPT's own and safe to print."""

    failure_id = "app.native_incomplete"


def _clean(text: str, limit: int = 200) -> str:
    """A name from a file or an APK, made safe to print."""
    shown = "".join(c if " " <= c <= "~" else "?" for c in text[:limit])
    return shown + ("..." if len(text) > limit else "")


def _raw_name(info: zipfile.ZipInfo) -> bytes:
    return info.orig_filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437")


# --- the ZIP ------------------------------------------------------------------------------------

def _check_directory_size(handle: BinaryIO, size: int) -> None:
    """Bound the central directory before zipfile loads it (finds the record the way zipfile does)."""
    handle.seek(max(0, size - 65557))
    tail = handle.read(65557)
    position = len(tail) - 22
    if position < 0 or tail[position:position + 4] != b"PK\x05\x06" or tail[-2:] != b"\0\0":
        position = tail.rfind(b"PK\x05\x06")
    if position < 0 or len(tail) - position < 22:
        raise _Bad("it is not an APK (not a ZIP file)")
    entries, directory_size, offset = struct.unpack("<HII", tail[position + 10:position + 20])
    if (entries == 0xFFFF or directory_size == 0xFFFFFFFF or offset == 0xFFFFFFFF
            or (position >= 20 and tail[position - 20:position - 16] == b"PK\x06\x07")):
        raise _Bad("it uses ZIP64, which ADAPT does not read")
    if directory_size > MAX_DIRECTORY_BYTES:
        raise _Bad("its file list is too large")


def _check_entries(infos: list[zipfile.ZipInfo], directory_start: int) -> None:
    if len(infos) > MAX_ENTRIES:
        raise _Bad("it has too many files")
    names: set[str] = set()
    end = 0
    for info in sorted(infos, key=lambda item: item.header_offset):
        if info.orig_filename in names:
            raise _Bad("it lists the same file name twice")
        names.add(info.orig_filename)
        if "\0" in info.orig_filename:
            raise _Bad("a file name in it is damaged")
        if info.header_offset < end:
            raise _Bad("two of its files overlap")
        end = info.header_offset + 30 + len(_raw_name(info)) + info.compress_size
    if end > directory_start:
        raise _Bad("a file in it runs past the end")


def _data_offset(handle: BinaryIO, info: zipfile.ZipInfo, following: int) -> int:
    """Where an entry's bytes really start: after its local header, which can pad differently from the list."""
    handle.seek(info.header_offset)
    head = handle.read(30)
    if len(head) != 30 or head[:4] != b"PK\x03\x04":
        raise _Bad("its local file header is missing")
    flags, method = struct.unpack("<HH", head[6:10])
    packed, plain, name_length, extra_length = struct.unpack("<IIHH", head[18:30])
    if handle.read(name_length) != _raw_name(info) or method != info.compress_type:
        raise _Bad("its local file header does not match the file list")
    if not flags & 0x8 and (packed, plain) != (info.compress_size, info.file_size):
        raise _Bad("its local file header gives another size")
    start = info.header_offset + 30 + name_length + extra_length
    if start + info.compress_size > following:
        raise _Bad("its data overlaps the next file")
    return start


# --- the ELF headers ----------------------------------------------------------------------------

def _elf(read, size: int) -> dict[str, Any]:
    """Class, LOAD alignment, congruence and RELRO of one library. `read(offset, length)` moves forward only."""

    def exact(offset: int, length: int) -> bytes:
        if offset + length > size:
            raise _Bad("the file ends inside its ELF headers")
        data = read(offset, length)
        if len(data) != length:
            raise _Bad("the file ends inside its ELF headers")
        return data

    ident = exact(0, 16)
    if ident[:4] != b"\x7fELF":
        raise _Bad("it is not an ELF file")
    if ident[4] not in (1, 2) or ident[5] != 1 or ident[6] != 1:
        raise _Bad("it is not a 32-bit or 64-bit little-endian ELF file")
    wide = ident[4] == 2
    header = struct.Struct("<HHIQQQIHHHHHH" if wide else "<HHIIIIIHHHHHH")
    fields = header.unpack(exact(16, header.size))
    kind, table, entry_size, count = fields[0], fields[4], fields[8], fields[9]
    program = struct.Struct("<IIQQQQQQ" if wide else "<IIIIIIII")
    if kind not in (2, 3):
        raise _Bad("it is not a shared library")
    if entry_size != program.size or not 1 <= count <= MAX_PROGRAM_HEADERS or table < 16 + header.size:
        raise _Bad("its program header table is not valid")
    data = exact(table, count * program.size)

    loads: list[tuple[int, int, int, int]] = []  # offset, address, size in memory, flags
    relros: list[tuple[int, int]] = []  # address, size in memory
    alignments: list[int] = []
    congruent = True
    for values in program.iter_unpack(data):
        if wide:
            p_type, flags, offset, address, _, file_size, memory_size, align = values
        else:
            p_type, offset, address, _, file_size, memory_size, flags, align = values
        if p_type == PT_GNU_RELRO and memory_size:
            relros.append((address, memory_size))
        if p_type != PT_LOAD:
            continue
        if offset + file_size > size or file_size > memory_size or align & (align - 1):
            raise _Bad("a loadable segment header is not valid")
        if align > 1 and offset % align != address % align:
            congruent = False
        loads.append((offset, address, memory_size, flags))
        alignments.append(align)
    if not loads:
        raise _Bad("it has no loadable segment")
    return {"bits": 64 if wide else 32, "min_load_alignment": min(alignments), "segments_congruent": congruent,
            "relro_ok": _relro_ok(loads, relros)}


def _relro_ok(loads: list[tuple[int, int, int, int]], relros: list[tuple[int, int]]) -> bool:
    """False when making RELRO read-only by 16 KB pages would also lock writable data behind it."""
    for address, memory_size in relros:
        end = address + memory_size
        inside = next((load for load in loads if load[1] <= address < load[1] + load[2]), None)
        if inside is None:
            raise _Bad("its RELRO segment is outside every loadable segment")
        if end % PAGE == 0:
            continue
        next_page = (end // PAGE + 1) * PAGE
        if inside[1] + inside[2] > end or any(
                load is not inside and load[3] & PF_W and end <= load[1] < next_page for load in loads):
            return False
    return True


def _library(handle: BinaryIO, archive: zipfile.ZipFile, info: zipfile.ZipInfo, abi: str, following: int,
             budget: dict[str, int]) -> dict[str, Any]:
    record: dict[str, Any] = {"abi": _clean(abi), "verdict": "unreadable", "stored_uncompressed": None,
                              "zip_offset": None, "zip_aligned": None, "min_load_alignment": None,
                              "segments_congruent": None, "relro_ok": None, "causes": [], "reason": ""}
    try:
        if info.flag_bits & 0x1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise _Bad("it is encrypted or compressed in a way Android does not read")
        stored = info.compress_type == zipfile.ZIP_STORED
        if stored and info.compress_size != info.file_size:
            raise _Bad("its two sizes in the file list disagree")
        start = _data_offset(handle, info, following)
        record["stored_uncompressed"] = stored
        if stored:
            record.update(zip_offset=start, zip_aligned=start % PAGE == 0)

            def read(offset: int, length: int) -> bytes:
                handle.seek(start + offset)
                return handle.read(length)

            facts = _elf(read, info.file_size)
        else:
            with archive.open(info) as stream:
                def read(offset: int, length: int) -> bytes:
                    reach = offset + length
                    if reach > MAX_HEADER_REACH or reach - stream.tell() > budget["inflate"]:
                        raise _Bad("its headers are too far into the compressed data to read")
                    budget["inflate"] -= reach - stream.tell()
                    stream.seek(offset)
                    return stream.read(length)

                facts = _elf(read, info.file_size)
        bits = facts.pop("bits")
        if (abi in ABIS_64 and bits != 64) or (abi in ABIS_32 and bits != 32):
            raise _Bad(f"it is {bits}-bit code in a folder for the other kind of processor")
    except _Bad as exc:
        record["reason"] = str(exc)
        return record
    except UNREADABLE:
        record["reason"] = "its data is damaged"
        return record
    record.update(facts)

    if bits == 32:
        record.update(verdict="not_affected", reason="32-bit code; the 16 KB rule covers 64-bit code only")
        return record
    elf: list[str] = []
    if facts["min_load_alignment"] < PAGE:
        record["causes"].append("elf_alignment")
        elf.append(f"its segments are aligned to {facts['min_load_alignment']} bytes, not {PAGE}")
    elif not facts["segments_congruent"]:
        record["causes"].append("elf_alignment")
        elf.append("its segment addresses do not match their alignment")
    elif not facts["relro_ok"]:
        record["causes"].append("elf_relro")
        elf.append("its read-only-after-loading area (RELRO) shares a 16 KB page with writable data")
    reasons = [f"{elf[0]}: {FIX_ELF}"] if elf else []
    if record["zip_aligned"] is False:
        record["causes"].append("zip_alignment")
        reasons.append(f"its data does not start on a 16 KB boundary in the APK: {FIX_ZIP}")
    if reasons:
        record.update(verdict="not_aligned", reason="; ".join(reasons))
    else:
        place = "stored on a 16 KB boundary" if record["stored_uncompressed"] else "compressed, so its place in the APK does not matter"
        record.update(verdict="ready", reason=f"16 KB ELF alignment; {place}")
    return record


# --- the manifest -------------------------------------------------------------------------------

def _pool_string(data: bytes, pool: int, index: int) -> str:
    _, header_size, size, count, _, flags, strings_start, _ = struct.unpack_from("<HHIIIIII", data, pool)
    if index >= count:
        raise _Bad("its manifest is damaged")
    position = pool + strings_start + struct.unpack_from("<I", data, pool + header_size + 4 * index)[0]
    if flags & 0x100:  # UTF-8: the length in characters, then the length in bytes
        position += 2 if data[position] & 0x80 else 1
        length = data[position]
        if length & 0x80:
            length = (length & 0x7F) << 8 | data[position + 1]
            position += 1
        position += 1
        codec = "utf-8"
    else:
        length = struct.unpack_from("<H", data, position)[0]
        position += 2
        if length & 0x8000:
            length = (length & 0x7FFF) << 16 | struct.unpack_from("<H", data, position)[0]
            position += 2
        length *= 2
        codec = "utf-16-le"
    if length > 4096 or position + length > min(len(data), pool + size):
        raise _Bad("its manifest is damaged")
    return data[position:position + length].decode(codec, "replace")


def _manifest(data: bytes) -> dict[str, Any]:
    """Package, version and split name from the first element of a compiled AndroidManifest.xml."""
    damaged = _Bad("its manifest is damaged or is not a compiled Android manifest")
    if len(data) < 8 or struct.unpack_from("<H", data)[0] != 0x0003:
        raise damaged
    position, pool, resources = 8, None, ()
    while position + 8 <= len(data):
        kind, header_size, size = struct.unpack_from("<HHI", data, position)
        if size < 8 or header_size < 8 or header_size > size or position + size > len(data):
            raise damaged
        if kind == 0x0001:
            pool = position
        elif kind == 0x0180:
            resources = struct.unpack_from(f"<{(size - header_size) // 4}I", data, position + header_size)
        elif kind == 0x0102:
            break
        position += size
    else:
        raise damaged
    body = position + header_size
    name, start, width, count = struct.unpack_from("<IHHH", data, body + 4)
    if pool is None or width < 20 or _pool_string(data, pool, name) != "manifest":
        raise damaged
    found: dict[str, Any] = {}
    for index in range(min(count, 64)):
        attribute = body + start + index * width
        key_index, raw, _, _, data_type, value = struct.unpack_from("<IIHBBI", data, attribute + 4)
        key = _pool_string(data, pool, key_index)
        if not key and key_index < len(resources) and resources[key_index] == 0x0101021B:
            key = "versionCode"
        if key in {"package", "split", "versionCode", "requiredSplitTypes"}:
            text = raw if raw != 0xFFFFFFFF else value if data_type == 3 else None
            found[key] = value if text is None else _pool_string(data, pool, text)
    if not found.get("package"):
        raise damaged
    return {"package": str(found["package"]), "version_code": found.get("versionCode"),
            "split": str(found["split"]) if found.get("split") else None,
            "required_split_types": str(found.get("requiredSplitTypes", ""))}


# --- one APK, then the set ----------------------------------------------------------------------

def _read_apk(path: Path, label: str, libraries: list[dict[str, Any]], budget: dict[str, int]) -> dict[str, Any]:
    """Append this APK's libraries and return its manifest facts; raise when the file cannot be trusted."""
    if not path.is_file():
        raise _Bad("there is no file at this path")
    size = path.stat().st_size
    if size > MAX_APK_BYTES:
        raise _Bad("it is too large")
    with path.open("rb") as handle:
        _check_directory_size(handle, size)
        with zipfile.ZipFile(handle) as archive:
            infos = archive.infolist()
            directory = archive.start_dir
            _check_entries(infos, directory)
            offsets = sorted(info.header_offset for info in infos)
            following = dict(zip(offsets, [*offsets[1:], directory]))
            manifest = next((info for info in infos if info.orig_filename == "AndroidManifest.xml"), None)
            if manifest is None:
                raise _Bad("it is not an APK (no AndroidManifest.xml)")
            _data_offset(handle, manifest, following[manifest.header_offset])
            with archive.open(manifest) as stream:
                facts = _manifest(stream.read(MAX_MANIFEST_BYTES))
            for info in infos:
                parts = info.orig_filename.split("/")
                if len(parts) != 3 or parts[0] != "lib" or not parts[2].endswith(".so"):
                    continue
                if parts[1] in {"", ".", ".."} or "\\" in info.orig_filename:
                    raise _Bad("a native library has an unsafe file name")
                if len(libraries) >= MAX_LIBRARIES:
                    raise _Bad("it has too many native libraries")
                libraries.append({"apk": label, "name": _clean(parts[2]),
                                  **_library(handle, archive, info, parts[1], following[info.header_offset], budget)})
    return facts


def _set_problems(manifests: list[dict[str, Any]], libraries: list[dict[str, Any]]) -> list[str]:
    """Why these APKs are not one whole build."""
    bases = [item for item in manifests if item["split"] is None]
    problems = []
    if not bases:
        problems.append("The base APK is missing: give it together with its split APKs.")
    elif len(bases) > 1:
        problems.append("More than one base APK was given: check one build at a time.")
    if len({item["package"] for item in manifests}) > 1:
        problems.append("The APKs belong to different apps.")
    elif len({item["version_code"] for item in manifests}) > 1:
        problems.append("The APKs have different version codes, so they are not one build.")
    splits = [item["split"] for item in manifests if item["split"] is not None]
    if len(splits) != len(set(splits)):
        problems.append("The same split APK was given twice.")
    if not libraries and any("__abi" in item["required_split_types"] for item in bases):
        problems.append("The base APK needs a split APK for the phone's processor: give that one too.")
    return problems


def _phone(serial: str, adb_path: Path | str | None) -> dict[str, Any]:
    try:
        reading = dev_options.pixel_16kb_check(serial, adb_path=adb_path)
    except dev_options.DevOptionsError as exc:
        reading = {"page_size": None, "uses_16kb_pages": None}
        failure_id = classify(exc)
    else:
        failure_id = None
    proves = reading["uses_16kb_pages"]
    if proves is None:
        meaning = "The phone's page size could not be read, so it is not known whether it can test anything."
    elif proves:
        meaning = ("This phone uses 16 KB pages, so running your app on it tests the code that really runs. Android can "
                   "run a misaligned app in a compatibility mode (with a warning), so a launch alone does not prove alignment.")
    else:
        meaning = f"This phone uses {reading['page_size']}-byte pages: loading a library on it proves nothing about 16 KB pages."
    return {"serial": serial, "page_size": reading["page_size"], "can_test_16kb": proves, "meaning": meaning,
            **({"failure_id": failure_id} if failure_id else {})}


def _verdict(libraries: list[dict[str, Any]], problems: list[str]) -> tuple[str, int, str]:
    count = {verdict: sum(item["verdict"] == verdict for item in libraries)
             for verdict in ("ready", "not_aligned", "not_affected", "unreadable")}
    checked = count["ready"] + count["not_aligned"]
    if count["not_aligned"]:
        many = count["not_aligned"] != 1
        summary = f"not ready ({count['not_aligned']} of {checked} 64-bit libraries {'are' if many else 'is'} not aligned"
        if problems or count["unreadable"]:
            summary += "; not everything could be checked"
        return "not_ready", 1, summary + ")."
    if problems:
        return "incomplete", 2, "incomplete (not everything could be checked)."
    if count["unreadable"]:
        return "incomplete", 2, f"incomplete (libraries that could not be read: {count['unreadable']})."
    if not libraries:
        return "no_native_code", 0, "no native code (no lib/<abi>/*.so in the APKs given)."
    if not checked:
        return "ready", 0, ("ready (only 32-bit native code, which the 16 KB rule does not cover; it will not install "
                            "on a phone that runs only 64-bit apps).")
    return "ready", 0, "ready (every 64-bit library is aligned for 16 KB pages)."


@operation("Checking native code for 16 KB pages")
def check_native(apks: Sequence[Path | str], *, serial: str | None = None,
                 adb_path: Path | str | None = None) -> dict[str, Any]:
    """Judge the base APK and split APKs of one build; with a serial, also say what that phone can prove."""
    if serial is not None:
        validate_target(serial)
    libraries: list[dict[str, Any]] = []
    manifests: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    problems: list[str] = []
    budget = {"inflate": MAX_INFLATED}
    labels: set[str] = set()
    if len(apks) > MAX_APKS:
        problems.append(f"Too many APK files; the limit is {MAX_APKS}.")
    for given in list(apks)[:MAX_APKS]:
        path = Path(given)
        label = base = _clean(path.name) or "APK"
        number = 1
        while label in labels:
            number += 1
            label = f"{base} ({number})"
        labels.add(label)
        found: list[dict[str, Any]] = []
        try:
            facts = _read_apk(path, label, found, budget)
        except _Bad as exc:
            problems.append(f"{label}: {exc}.")
            files.append({"file": label, "readable": False, "split": None})
            continue
        except UNREADABLE:
            problems.append(f"{label}: it could not be read; it is damaged, not an APK, or not accessible.")
            files.append({"file": label, "readable": False, "split": None})
            continue
        libraries.extend(found)
        manifests.append(facts)
        files.append({"file": label, "readable": True,
                      "split": None if facts["split"] is None else _clean(facts["split"])})
    if len(libraries) > MAX_LIBRARIES:
        problems.append(f"Too many native libraries; the limit is {MAX_LIBRARIES}.")
        del libraries[MAX_LIBRARIES:]
    # With an unreadable file the set cannot be judged, and its problem is already listed.
    if apks and len(manifests) == len(files):
        problems.extend(_set_problems(manifests, libraries))
    if not apks:
        problems.append("No APK was given.")

    order = {"not_aligned": 0, "unreadable": 1, "ready": 2, "not_affected": 3}
    libraries.sort(key=lambda item: (order[item["verdict"]], item["apk"], item["abi"], item["name"]))
    status, exit_code, summary = _verdict(libraries, problems)
    note = NOTE
    if status == "no_native_code" and len(files) == 1:
        note = "If your app installs as several APKs, give all of them: native code is often in a split APK. " + NOTE
    packages = {item["package"] for item in manifests}
    return {"schema_version": 1, "status": status, "exit_code": exit_code, "summary": summary,
            "package": _clean(packages.pop()) if len(packages) == 1 else None, "apks": files,
            "libraries": libraries, "problems": problems,
            "phone": None if serial is None else _phone(serial, adb_path), "note": note,
            "guide": dev_catalog.PAGE_SIZE_GUIDE_URL}


def render(report: dict[str, Any]) -> list[str]:
    """The human report: problems first, one line per library unless there are many."""
    libraries = report["libraries"]
    several = len(report["apks"]) > 1
    bad = [item for item in libraries if item["verdict"] in {"not_aligned", "unreadable"}]
    listed = libraries if len(libraries) <= MAX_LISTED else bad[:MAX_PROBLEM_LINES]
    lines = []
    for item in listed:
        where = f" [{item['apk']}]" if several else ""
        lines.append(f"{item['name']}{where}  {item['abi']}  {item['verdict'].replace('_', ' ')}: {item['reason']}")
    if len(libraries) > MAX_LISTED:
        if len(bad) > len(listed):
            lines.append(f"... and {len(bad) - len(listed)} more with problems.")
        ready = sum(item["verdict"] == "ready" for item in libraries)
        other = sum(item["verdict"] == "not_affected" for item in libraries)
        lines.append(f"Not listed: {ready} ready, {other} not affected (32-bit). --json lists every library.")
    lines.extend(f"Problem: {problem}" for problem in report["problems"][:MAX_PROBLEM_LINES])
    lines.append(f"Verdict: {report['summary']}")
    if report["phone"]:
        lines.append(f"Phone: {report['phone']['meaning']}")
    lines.append(report["note"])
    return lines


@dev.app_app.command("native-check")
def native_check_command(
    apks: Annotated[list[str], typer.Argument(metavar="APK", help="The base APK and any split APKs of one build.")],
    serial: str | None = typer.Option(None, "--serial", "-s", help="Also read this phone's memory page size."),
    json_output: bool = typer.Option(False, "--json"),
):
    """Check whether an app's native code is aligned for phones with 16 KB memory pages."""
    try:
        report = check_native(apks, serial=serial)
    except ValueError as exc:
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": str(exc)}
        failure_id: str | None = classify(exc)
    else:
        failure_id = {"not_ready": "app.native_not_ready", "incomplete": "app.native_incomplete"}.get(report["status"])
        failure_id = failure_id or (report["phone"] or {}).get("failure_id")
    context = FailureContext.from_runtime(command=current_command())
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        for line in [report["error"]] if "error" in report else render(report):
            typer.echo(line)
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
