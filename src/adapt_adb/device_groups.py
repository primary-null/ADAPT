"""Group adb transports that reach the same phone, and resolve any of their names.

`adb devices` can list one wireless phone twice: as `IP:PORT` (from `adb connect`) and as an
mDNS service such as `adb-SERIAL-AbC123._adb-tls-connect._tcp` (adb's mDNS auto-connect). The
mDNS name carries the phone's hardware serial (`ro.serialno`); an `IP:PORT` transport needs a
read-only `getprop ro.serialno` probe to learn it. Pure functions: no adb, no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_SERIAL_RE = re.compile(r"[A-Za-z0-9._]{1,64}")
_MDNS_RE = re.compile(
    r"adb-(?P<body>.+)-[A-Za-z0-9]+(?: \((?P<instance>[1-9][0-9]{0,5})\))?\._adb(?:-tls-connect)?\._tcp(?:\.local)?\.?"
)


def mdns_hardware_serial(transport: str) -> str | None:
    """`adb-SERIAL-XXXXXX[ (N)]._adb-tls-connect._tcp` (or `._adb._tcp`) -> `SERIAL`; else None."""
    match = _MDNS_RE.fullmatch(transport or "")
    if match is None:
        return None
    serial = match.group("body")
    return serial if _SERIAL_RE.fullmatch(serial) else None


def mdns_instance_generation(transport: str) -> int:
    """The `(N)` conflict number of an adb mDNS name (1 when unsuffixed, 0 when not mDNS)."""
    match = _MDNS_RE.fullmatch(transport or "")
    if match is None or not _SERIAL_RE.fullmatch(match.group("body")):
        return 0
    instance = match.group("instance")
    return int(instance) if instance is not None else 1


def _is_mdns(name: str) -> bool:
    return mdns_hardware_serial(name) is not None


def needs_probe(devices: Sequence[Mapping[str, Any]]) -> list[str]:
    """Ready `IP:PORT` transports that may share a phone with another listed transport.

    Only those need a `getprop ro.serialno` probe; a transport with no other transport of the
    same model and product has nothing to be grouped with.
    """
    wanted: list[str] = []
    for item in devices:
        name = str(item.get("device", ""))
        if item.get("state") != "device" or item.get("transport") != "tcp" or _is_mdns(name):
            continue
        model, product = item.get("model") or "", item.get("product") or ""
        if not model or not product:
            continue
        if any(
            other is not item
            and other.get("device") != name
            and (other.get("model") or "") == model
            and (other.get("product") or "") == product
            for other in devices
        ):
            wanted.append(name)
    return wanted


def _rank(item: Mapping[str, Any]) -> int:
    if item.get("transport") == "usb":
        return 0
    return 1 if _is_mdns(str(item.get("device", ""))) else 2


def _preference_key(item: Mapping[str, Any], index: int) -> tuple[int, int, int, str, int]:
    rank = _rank(item)
    name = str(item.get("device", ""))
    if rank == 1:
        tls_rank = 0 if "._adb-tls-connect." in name else 1
        return (rank, -mdns_instance_generation(name), tls_rank, name, index)
    return (rank, 0, 0, "", index)


def annotate_device_groups(
    devices: Sequence[Mapping[str, Any]], probed: Mapping[str, str | None]
) -> list[dict[str, Any]]:
    """Copies of `devices` with `phone`, `same_phone_as` and `preferred` added.

    `phone` is the hardware serial when known. Within one phone, `preferred` marks one ready
    transport: USB first, then the mDNS name (it survives the port changes that make an
    `IP:PORT` transport go stale), then `IP:PORT`. Every ungrouped transport is preferred.
    """
    result: list[dict[str, Any]] = []
    for item in devices:
        copy = dict(item)
        name = str(copy.get("device", ""))
        phone = mdns_hardware_serial(name)
        if phone is None:
            value = probed.get(name)
            if isinstance(value, str) and _SERIAL_RE.fullmatch(value.strip()):
                phone = value.strip()
        if phone is None and copy.get("transport") == "usb" and _SERIAL_RE.fullmatch(name):
            phone = name
        copy["phone"] = phone
        result.append(copy)

    groups: dict[str, list[dict[str, Any]]] = {}
    for copy in result:
        if copy["phone"] is not None:
            groups.setdefault(copy["phone"], []).append(copy)
    for copy in result:
        members = groups.get(copy["phone"], []) if copy["phone"] is not None else []
        copy["same_phone_as"] = sorted(m["device"] for m in members if m is not copy)
        copy["preferred"] = len(members) <= 1
    for members in groups.values():
        if len(members) <= 1:
            continue
        ready = [m for m in members if m.get("state") == "device"] or members
        best = min(ready, key=lambda m: _preference_key(m, members.index(m)))
        best["preferred"] = True
    return result


def resolve_device_name(requested: str, devices: Sequence[Mapping[str, Any]]) -> str | None:
    """The transport for `requested`: an exact transport name, or the phone's hardware serial.

    A hardware serial (or an mDNS name of a phone listed under another name) resolves to that
    phone's preferred transport. Partial names never match.
    """
    req = (requested or "").strip()
    if not req:
        return None
    if any(item.get("device") == req for item in devices):
        return req
    phone = mdns_hardware_serial(req) or req
    members = [item for item in devices if item.get("phone") == phone]
    if not members:
        return None
    preferred = next((m for m in members if m.get("preferred")), members[0])
    return str(preferred["device"])
