"""Inspect an Android update archive without extracting or installing it.

OTA packages: https://source.android.com/docs/core/ota/tools
Payload format: https://android.googlesource.com/platform/system/update_engine/+/refs/heads/main/update_metadata.proto
Pixel rollback notices: https://developers.google.com/android/images
"""

from __future__ import annotations

import io
import json
import re
import struct
import zlib
from collections.abc import Iterator
from datetime import date
from http.client import HTTPException
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import typer

from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.device_state import validate_target
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    current_command,
    emit_failure,
    explicit_id,
    query_failure_id,
    tagged,
)

ota_app = typer.Typer(help="Look inside Android update files. Nothing is installed.")

MAX_REMOTE = MAX_MANIFEST = 32 * 1024 * 1024
MAX_METADATA = 1024 * 1024
MAX_PARTITIONS = 512
MAX_DEVICES = 64
METADATA = "META-INF/com/android/metadata"
PAYLOAD = "payload.bin"
PAYLOAD_HEADER = struct.Struct(">4sQQI")
UNCHECKED = "ADAPT did not check the file's signature."
CHECKED_AT = "2026-12-27"
ROLLBACK_SOURCE = "https://developers.google.com/android/images"
ROLLBACK_UPDATES = (
    (("oriole", "raven", "bluejay", "shiba", "husky", "akita"), "2025-05-05", "May 2025", 15),
    (("frankel", "blazer", "mustang", "rango"), "2026-05-05", "May 2026", 16),
)
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_FACTORY_FOLDER = re.compile(r"([a-z0-9]+)-([A-Za-z0-9.]+(?:-[A-Za-z0-9.]+)*)")
_CONTENT_RANGE = re.compile(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})")
_METADATA_KEYS = ("pre-device", "pre-build", "post-build", "post-build-incremental", "post-sdk-level",
                  "post-security-patch-level", "post-timestamp", "ota-type")
_PROPS = {"device": "ro.product.device", "security_patch": "ro.build.version.security_patch",
          "build_timestamp": "ro.build.date.utc", "sdk_level": "ro.build.version.sdk"}


def _refused(message: str) -> dev.DevelopmentError:
    return tagged(dev.DevelopmentError(message), "ota.unreadable")


def _https(url: str) -> None:
    try:
        parts = urlsplit(url)
        valid = (parts.scheme == "https" and bool(parts.hostname) and parts.username is None
                 and parts.password is None and parts.port != 0)
    except ValueError:
        valid = False
    if not valid or any(ord(char) <= 32 or 127 <= ord(char) <= 159 for char in url):
        raise _refused("Use an HTTPS address without a username or password.")


class _HttpsRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class RangeReader(io.RawIOBase):
    """Give ZipFile random access to a remote file, with a budget shared by all reads."""

    def __init__(self, url: str, *, opener=None):
        super().__init__()
        _https(url)
        self.url = url
        self.opener = opener if opener is not None else build_opener(_HttpsRedirect())
        self.size = 0
        self.position = 0
        self.remaining = MAX_REMOTE
        self._fetch(0, 1)

    def _fetch(self, start: int, size: int) -> bytes:
        if size > self.remaining:
            raise _refused("Inspecting this archive would read more than 32 MiB from the server.")
        end = start + size - 1
        request = Request(self.url, headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"})
        with self.opener.open(request, timeout=20) as response:
            _https(response.geturl())
            match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
            if response.status != 206 or match is None or response.headers.get("Content-Encoding", "identity") != "identity":
                raise _refused("The server did not return the requested bytes. It must support HTTP Range requests.")
            first, last, total = map(int, match.groups())
            if (first, last) != (start, end) or last >= total or (self.size and total != self.size):
                raise _refused("The server returned an inconsistent range for the archive.")
            data = response.read(size)
            if len(data) != size:
                raise _refused("The server returned an incomplete range for the archive.")
        self.size = total
        self.remaining -= size
        return data

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        if self.closed:
            raise ValueError
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if self.closed:
            raise ValueError
        bases = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}
        if whence not in bases:
            raise ValueError
        position = bases[whence] + offset
        if position < 0:
            raise OSError("Cannot seek before the start of the archive.")
        self.position = position
        return position

    def read(self, size: int = -1) -> bytes:
        if self.closed:
            raise ValueError
        available = max(self.size - self.position, 0)
        size = available if size < 0 else min(size, available)
        if not size:
            return b""
        data = self._fetch(self.position, size)
        self.position += len(data)
        return data


class _LocalReader(io.BufferedReader):
    def read(self, size: int = -1) -> bytes:
        # ZipFile reads the central directory in one call using the size from the ZIP footer.
        if size < 0:
            size = MAX_REMOTE + 1
        elif size > MAX_REMOTE:
            raise _refused("The ZIP directory is too large to inspect.")
        data = super().read(size)
        if len(data) > MAX_REMOTE:
            raise _refused("The ZIP directory is too large to inspect.")
        return data


def _open_source(source: str) -> RangeReader | _LocalReader:
    drive_path = PureWindowsPath(source).drive.endswith(":") and "://" not in source
    if drive_path or not re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", source):
        path = Path(source)
        if path.suffix.lower() != ".zip" or not path.is_file():
            raise _refused("Choose an existing ZIP file on your computer or an HTTPS address.")
        return _LocalReader(io.FileIO(path))
    return RangeReader(source)


def _date(value: str | None) -> str | None:
    if value and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def _number(value: str | None, digits: int = 19) -> int | None:
    return int(value) if value and re.fullmatch(r"[0-9]+", value) and len(value) <= digits else None


def _name(value: str | None) -> str | None:
    return clean_device_text(value) if value and _NAME.fullmatch(value) else None


def _devices(value: str | None) -> list[str] | None:
    parts = re.split(r"[|,]", value, maxsplit=MAX_DEVICES) if value else []
    if 0 < len(parts) <= MAX_DEVICES and all(_NAME.fullmatch(part.strip()) for part in parts):
        return [clean_device_text(part) for part in parts]
    return None


def _member(archive: ZipFile, name: str) -> ZipInfo | None:
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
        raise _refused("The archive uses an unsupported compression method for update metadata.")
    return info


def _metadata(archive: ZipFile, info: ZipInfo) -> dict[str, Any]:
    if info.file_size > MAX_METADATA:
        raise _refused("The update metadata is larger than 1 MiB.")
    with archive.open(info) as member:
        text = member.read(MAX_METADATA).decode("utf-8")
    found = {}
    for line in io.StringIO(text, newline=None):
        key, separator, value = line.partition("=")
        if separator and key in _METADATA_KEYS:
            found[key] = value.strip()
    result = {key: clean_device_text(found.get(key)) or None for key in _METADATA_KEYS}
    result["pre-device"] = _devices(found.get("pre-device"))
    result["post-sdk-level"] = _number(found.get("post-sdk-level"), 3)
    result["post-security-patch-level"] = _date(found.get("post-security-patch-level"))
    result["post-timestamp"] = _number(found.get("post-timestamp"))
    result["ota-type"] = found.get("ota-type") if found.get("ota-type") in {"AB", "BLOCK"} else None
    result["incremental"] = "pre-build" in found
    return result


def _varint(data: memoryview, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if offset == len(data):
            break
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise _refused("The payload manifest contains an invalid integer.")


def _fields(data: memoryview) -> Iterator[tuple[int, int, int | memoryview]]:
    offset = 0
    while offset < len(data):
        tag, offset = _varint(data, offset)
        number, wire = tag >> 3, tag & 7
        if not 0 < number < 1 << 29 or wire not in {0, 1, 2, 5}:
            raise _refused("The payload manifest contains an invalid field.")
        if wire == 0:
            value, offset = _varint(data, offset)
            yield number, wire, value
            continue
        if wire == 2:
            size, offset = _varint(data, offset)
        else:
            size = 8 if wire == 1 else 4
        end = offset + size
        if end > len(data):
            raise _refused("The payload manifest ends inside a field.")
        yield number, wire, data[offset:end]
        offset = end


def _partition(data: memoryview) -> dict[str, Any]:
    result = {"name": None, "size": None}
    for number, wire, value in _fields(data):
        if (number, wire) == (1, 2):
            result["name"] = _name(bytes(value).decode("utf-8")) if len(value) <= 128 else None
        elif (number, wire) == (7, 2):
            for field, kind, size in _fields(value):
                if (field, kind) == (1, 0):
                    result["size"] = size
    return result


def _payload(archive: ZipFile, info: ZipInfo) -> dict[str, Any]:
    with archive.open(info) as member:
        header = member.read(PAYLOAD_HEADER.size)
        if len(header) != PAYLOAD_HEADER.size:
            raise _refused("The update payload header is incomplete.")
        magic, version, size, signature_size = PAYLOAD_HEADER.unpack(header)
        if magic != b"CrAU" or version != 2:
            raise _refused("ADAPT could not read the update payload format.")
        if size > MAX_MANIFEST:
            raise _refused("The update payload manifest is larger than 32 MiB.")
        if PAYLOAD_HEADER.size + size + signature_size > info.file_size:
            raise _refused("The update payload ends before its metadata is complete.")
        manifest = member.read(size)
    if len(manifest) != size:
        raise _refused("The update payload manifest is incomplete.")
    integers = {3: "block_size", 12: "minor_version", 14: "max_timestamp", 16: "partial_update"}
    result: dict[str, Any] = dict.fromkeys(integers.values())
    partitions = []
    for number, wire, value in _fields(memoryview(manifest)):
        if wire == 0 and number in integers:
            if number == 14 and value >= 1 << 63:
                value -= 1 << 64
            if number == 16:
                value = {0: False, 1: True}.get(value)
            if number in {3, 12} and value >= 1 << 32:
                value = None
            result[integers[number]] = value
        elif (number, wire) == (13, 2):
            if len(partitions) >= MAX_PARTITIONS:
                raise _refused("The update payload lists too many partitions to inspect.")
            partitions.append(_partition(value))
    return {**result, "version": version, "partitions": partitions}


def _factory_image(archive: ZipFile) -> dict[str, str] | None:
    folders: dict[str, set[str]] = {}
    for entry in archive.infolist():
        folder, _, name = entry.filename.partition("/")
        if not name or "/" in name or not _FACTORY_FOLDER.fullmatch(folder):
            continue
        if re.fullmatch(r"image-.+\.zip", name):
            folders.setdefault(folder, set()).add("image")
        elif re.fullmatch(r"bootloader-.+\.img", name):
            folders.setdefault(folder, set()).add("bootloader")
        elif name in {"flash-all.sh", "flash-all.bat"}:
            folders.setdefault(folder, set()).add("script")
    matches = [folder for folder, members in folders.items() if members == {"image", "bootloader", "script"}]
    if len(matches) != 1:
        return None
    codename, build = _FACTORY_FOLDER.fullmatch(matches[0]).groups()
    return {"codename": clean_device_text(codename), "build": clean_device_text(build)}


def _read_archive(source: str) -> dict[str, Any]:
    try:
        with _open_source(source) as stream, ZipFile(stream) as archive:
            for name in (METADATA, PAYLOAD):
                if sum(entry.filename == name for entry in archive.infolist()) > 1:
                    raise _refused("The ZIP archive contains duplicate update metadata entries.")
            meta_info, payload_info = _member(archive, METADATA), _member(archive, PAYLOAD)
            metadata = _metadata(archive, meta_info) if meta_info else None
            payload = _payload(archive, payload_info) if payload_info else None
            factory = _factory_image(archive) if not (meta_info or payload_info) else None
    except (OSError, HTTPException, BadZipFile, EOFError, RuntimeError, UnicodeError, zlib.error) as exc:
        raise _refused("ADAPT could not read the ZIP archive. Check the file or HTTPS address and try again.") from exc
    known_metadata = metadata is not None and any(metadata[key] is not None for key in _METADATA_KEYS)
    kind = "ota" if known_metadata or payload else "factory_image" if factory else "unknown"
    return {"kind": kind, "metadata": metadata, "payload": payload, "factory_image": factory}


def _read_phone(serial: str) -> dict[str, Any]:
    session = dev.Session(serial)
    values = {}
    for key, prop in _PROPS.items():
        answer = session.query(["shell", "getprop", prop])
        if answer["status"] != "observed":
            raise tagged(dev.DevelopmentError("ADAPT could not read the phone's build properties."),
                         query_failure_id(answer["status"], "device.command_failed"))
        text = answer.get("text")
        values[key] = text.strip() if isinstance(text, str) and len(text) <= 512 else None
    return {"device": _name(values["device"]), "security_patch": _date(values["security_patch"]),
            "build_timestamp": _number(values["build_timestamp"]), "sdk_level": _number(values["sdk_level"], 3)}


def _compare(devices: list[str], metadata: dict[str, Any], phone: dict[str, Any]) -> str:
    if devices and phone["device"] and phone["device"] not in devices:
        return "wrong_device"
    patch, phone_patch = metadata.get("post-security-patch-level"), phone["security_patch"]
    timestamp, phone_timestamp = metadata.get("post-timestamp"), phone["build_timestamp"]
    have_patch = patch is not None and phone_patch is not None
    have_time = timestamp is not None and phone_timestamp is not None
    if have_patch and patch < phone_patch:
        return "older_patch_level"
    if have_time and timestamp < phone_timestamp:
        return "older_build"
    return "not_older" if phone["device"] in devices and have_patch and have_time else "unknown"


def _rollback(devices: list[str], patch: str | None, phone: dict[str, Any], *, factory: bool = False) -> list[dict[str, Any]]:
    warnings = []
    for affected, cutoff, month, android in ROLLBACK_UPDATES:
        matches = [name for name in affected if name in devices]
        if not matches or (patch is not None and patch >= cutoff):
            continue
        if patch is None and not factory:
            continue
        phone_patch = phone.get("security_patch")
        confirmed = phone.get("device") in matches and phone_patch is not None and phone_patch >= cutoff
        warning = (f"The {month} update raises the bootloader's anti-rollback version. "
                   f"After it, older Android {android} builds can no longer be flashed and booted.")
        if patch is None:
            warning += (" This file does not state its patch level. "
                        "Check that the image is not older than that update before you flash it.")
        elif confirmed:
            warning += " Do not flash this file. The phone may stop starting."
        else:
            warning += " If the phone has already taken that update, do not flash this file."
        warnings.append({"devices": matches, "patch_level": cutoff, "phone_at_or_after_update": confirmed,
                         "checked_at": CHECKED_AT, "source": ROLLBACK_SOURCE, "warning": warning})
    return warnings


def _report() -> dict[str, Any]:
    return {"schema_version": 1, "mutations": [], "note": UNCHECKED}


def inspect_ota(source: str, serial: str | None = None) -> dict[str, Any]:
    """Read an update archive, and compare its recorded build with an optional phone."""
    if serial is not None:
        validate_target(serial)
    archive = _read_archive(source)
    report = {**_report(), **archive, "phone": None, "comparison": None, "rollback": []}
    if archive["kind"] == "unknown":
        summary = "ADAPT did not recognize this ZIP archive as an Android update."
        return {**report, "status": "unknown", "exit_code": 2, "summary": summary}
    metadata = archive["metadata"] or {}
    devices = metadata.get("pre-device") or ([archive["factory_image"]["codename"]] if archive["factory_image"] else [])
    phone = _read_phone(serial) if serial is not None else None
    comparison = _compare(devices, metadata, phone) if phone is not None else None
    rollback = _rollback(devices, metadata.get("post-security-patch-level"), phone or {},
                         factory=archive["factory_image"] is not None)
    report.update(phone=phone, comparison=comparison, rollback=rollback)
    problems = {
        "wrong_device": "The update file is for a different device.",
        "older_patch_level": "The update file has an older security patch level than the phone.",
        "older_build": "The update file has an older build date than the phone.",
    }
    # A factory image does not state its patch level, so its rollback entry is advice, not a finding.
    if comparison in problems or (rollback and metadata.get("post-security-patch-level")):
        summary = problems.get(comparison, "The update file has a bootloader rollback warning.")
        return {**report, "status": "warning", "exit_code": 1, "summary": summary}
    if comparison == "unknown":
        summary = "ADAPT could not tell whether the update is older than the phone."
        return {**report, "status": "unknown", "exit_code": 2, "summary": summary}
    summary = ("The reported patch level and build date are at least as recent as the phone's."
               if comparison == "not_older" else "ADAPT read the Android update archive.")
    return {**report, "status": "inspected", "exit_code": 0, "summary": summary}


def render_inspection(report: dict[str, Any]) -> list[str]:
    lines = [report["summary"]]
    if factory := report.get("factory_image"):
        lines.append(f"Pixel factory image for {factory['codename']}, build {factory['build']}.")
    if metadata := report.get("metadata"):
        for key, value in metadata.items():
            if key != "incremental" and value is not None:
                lines.append(f"  {key}: {', '.join(value) if isinstance(value, list) else value}")
        if metadata["incremental"] and metadata["pre-build"]:
            lines.append("This incremental update requires the exact build listed as pre-build.")
        elif metadata["incremental"]:
            lines.append("ADAPT could not read the exact build this incremental update requires.")
    if payload := report.get("payload"):
        details = ", ".join(f"{key}: {value}" for key, value in payload.items() if key != "partitions" and value is not None)
        lines.append(f"Payload ({details}).")
        for partition in payload["partitions"][:40]:
            size = f"{partition['size']} bytes" if partition["size"] is not None else "size unknown"
            lines.append(f"  {partition['name'] or 'Unknown partition'}: {size}")
        if len(payload["partitions"]) > 40:
            lines.append("Use --json to see the full partition list.")
    if phone := report.get("phone"):
        details = ", ".join(f"{key}: {value}" for key, value in phone.items() if value is not None)
        if details:
            lines.append(f"Phone ({details}).")
    lines.extend(row["warning"] for row in report.get("rollback", []))
    lines.append(report["note"])
    return lines


@ota_app.command("inspect")
def inspect_command(
    source: str = typer.Argument(..., help="Local ZIP file or HTTPS address."),
    serial: str | None = typer.Option(None, "--serial", "-s", help="Exact transport name from `adapt devices`."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Read an Android update archive and optionally compare it with your phone."""
    failure_id = None
    try:
        report = inspect_ota(source, serial)
    except ValueError as exc:
        failure_id = explicit_id(exc) or classify(exc)
        summary = clean_device_text(str(exc))
        report = {**_report(), "status": "refused", "exit_code": 2, "summary": summary, "error": summary}
    except KeyboardInterrupt:
        report = {**_report(), "status": "cancelled", "exit_code": 130, "summary": "The inspection was cancelled."}
    context = FailureContext.from_runtime(command=current_command())
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        for line in render_inspection(report):
            typer.echo(line)
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
