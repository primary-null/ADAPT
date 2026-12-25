"""`adapt find`: discover phones advertising Wireless debugging across every local IPv4 adapter.

`adb mdns services` often misses reachable phones when a host has several network adapters
(VPN, WSL, Hyper-V), and some phones answer adb but not a one-off question. This module starts from
what adb already knows and sends bounded mDNS PTR queries for `_adb-tls-connect._tcp.local`
on each local IPv4 interface, parses untrusted DNS replies defensively, groups multiple
advertisements of one phone newest-first, and optionally runs guarded `adb connect`.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import struct
import subprocess
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import typer

from adapt_adb import device_groups, failure_report
from adapt_adb.adb import AdbProbeError, parse_devices_short, resolve_adb
from adapt_adb.doctor import UnsafeAdbServerError, preflight_adb_server
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.progress import adapting
from adapt_adb.safety import SafetyError, validate_adb_args

SCHEMA = 1
MDNS_MULTICAST_ADDR = "224.0.0.251"
MDNS_PORT = 5353
SERVICE_DOMAIN = "_adb-tls-connect._tcp.local"
_TLS_SERVICE_SUFFIX = "._adb-tls-connect._tcp"

DEFAULT_TIMEOUT_SECONDS = 5.0
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 15.0
RESEND_INTERVAL_SECONDS = 1.0
QUIET_AFTER_FIRST_SECONDS = 2.0
POLL_TIMEOUT_SECONDS = 0.05

ADB_DEVICES_TIMEOUT_SECONDS = 10.0
ADB_CONNECT_TIMEOUT_SECONDS = 30.0

MAX_PACKET_BYTES = 9000
MAX_QUESTIONS = 32
MAX_RECORDS = 128
MAX_NAME_LENGTH = 253
MAX_LABEL_LENGTH = 63
MAX_POINTER_JUMPS = 16
MAX_TRACKED_SERVICES = 256
_MAX_FIB_TRIE_BYTES = 262_144

_QTYPE_A = 1
_QTYPE_PTR = 12
_QTYPE_SRV = 33
_CLASS_IN = 1
_QU_UNICAST_CLASS = _CLASS_IN | 0x8000

_SERIAL_FILTER_RE = re.compile(r"[A-Za-z0-9._]{1,64}")
_FIB_IP_RE = re.compile(r"^\s*\|--\s+(\d{1,3}(?:\.\d{1,3}){3})\s*$")
_FIB_LOCAL_HOST_RE = re.compile(r"^\s*/32\s+host\s+LOCAL\b")

ALLOWED_IPV4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)
_LIMITED_BROADCAST = ipaddress.IPv4Address("255.255.255.255")


class UdpSocket(Protocol):
    """Minimal UDP socket surface used by `discover` (injectable for offline tests)."""

    def bind(self, address: tuple[str, int]) -> object: ...
    def setsockopt(self, level: int, optname: int, value: bytes | int) -> object: ...
    def settimeout(self, value: float | None) -> object: ...
    def sendto(self, data: bytes, address: tuple[str, int]) -> object: ...
    def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[Any, ...]]: ...
    def close(self) -> object: ...


SocketFactory = Callable[[], UdpSocket]
Clock = Callable[[], float]
AdbRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
ConnectStatus = Literal["already_ready", "connected", "failed", "refused_address"]


@dataclass(frozen=True)
class Advertisement:
    """One mDNS wireless-debugging service advertisement."""

    name: str
    address: str
    port: int

    @property
    def endpoint(self) -> str:
        return f"{self.address}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "address": self.address, "port": self.port}


@dataclass(frozen=True)
class FoundPhone:
    """Grouped wireless-debugging advertisements for one hardware serial, newest-first."""

    name: str
    serial: str
    address: str
    port: int
    ready: bool
    advertisements: tuple[Advertisement, ...]
    ready_transports: tuple[str, ...] = ()

    @property
    def endpoint(self) -> str:
        return f"{self.address}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "name": self.name,
            "address": self.address,
            "port": self.port,
            "ready": self.ready,
            "ready_transports": list(self.ready_transports),
            "advertisements": [adv.to_dict() for adv in self.advertisements],
        }


@dataclass(frozen=True)
class ConnectAttempt:
    """Result of one `adb connect ADDRESS:PORT` attempt."""

    name: str
    endpoint: str
    ok: bool
    message: str
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "endpoint": self.endpoint,
            "ok": self.ok,
            "message": self.message,
        }


@dataclass(frozen=True)
class ConnectResult:
    """Connection outcome for one discovered phone across its advertisements."""

    serial: str
    status: ConnectStatus
    endpoint: str | None
    attempts: tuple[ConnectAttempt, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "status": self.status,
            "endpoint": self.endpoint,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
        }


def strip_control_chars(text: str) -> str:
    """Remove ASCII and Unicode control characters before storing or printing text."""
    return "".join(
        ch for ch in (text or "") if ch.isprintable() and ord(ch) >= 32 and not (0x7F <= ord(ch) <= 0x9F)
    )


def is_allowed_ipv4(address: str) -> bool:
    """True only for RFC 1918 private, RFC 3927 link-local or RFC 6598 CGNAT IPv4 addresses."""
    try:
        ip = ipaddress.IPv4Address((address or "").strip())
    except (ipaddress.AddressValueError, ValueError):
        return False
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip == _LIMITED_BROADCAST:
        return False
    return any(ip in network for network in ALLOWED_IPV4_NETWORKS)


def _is_usable_local_adapter_ipv4(address: str) -> bool:
    """True for a local host IPv4 address on which an mDNS UDP socket can bind."""
    try:
        ip = ipaddress.IPv4Address((address or "").strip())
    except (ipaddress.AddressValueError, ValueError):
        return False
    return not (ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip == _LIMITED_BROADCAST)


def _linux_fib_trie_ipv4s(fib_path: Path = Path("/proc/net/fib_trie")) -> list[str]:
    """Read local interface IPv4 addresses from Linux `/proc/net/fib_trie` when available."""
    try:
        if not fib_path.is_file():
            return []
        with fib_path.open("rb") as handle:
            raw = handle.read(_MAX_FIB_TRIE_BYTES)
    except OSError:
        return []
    found: list[str] = []
    candidate: str | None = None
    for line in raw.decode("utf-8", errors="ignore").splitlines():
        ip_match = _FIB_IP_RE.match(line)
        if ip_match is not None:
            candidate = ip_match.group(1)
            continue
        if candidate is not None and _FIB_LOCAL_HOST_RE.match(line):
            found.append(candidate)
            candidate = None
        elif line.strip() and not line.lstrip().startswith("/"):
            candidate = None
    return found


def local_ipv4_addresses() -> list[str]:
    """Return sorted non-loopback local IPv4 addresses discovered via the standard library."""
    candidates: set[str] = set()
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            sockaddr = info[4]
            if isinstance(sockaddr, tuple) and sockaddr and isinstance(sockaddr[0], str):
                candidates.add(sockaddr[0])
    except OSError:
        pass

    for ip_str in _linux_fib_trie_ipv4s():
        candidates.add(ip_str)

    for probe_target in ((MDNS_MULTICAST_ADDR, MDNS_PORT), ("192.0.2.1", 80)):
        probe_sock: socket.socket | None = None
        try:
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe_sock.connect(probe_target)
            local_addr = probe_sock.getsockname()
            if isinstance(local_addr, tuple) and local_addr and isinstance(local_addr[0], str):
                candidates.add(local_addr[0])
        except OSError:
            pass
        finally:
            if probe_sock is not None:
                try:
                    probe_sock.close()
                except OSError:
                    pass

    usable = [addr for addr in candidates if _is_usable_local_adapter_ipv4(addr)]
    return sorted(usable, key=ipaddress.IPv4Address)


def normalize_serial_filter(serial: str | None) -> str | None:
    """Validate `--serial` as a hardware serial or adb mDNS service name."""
    if serial is None:
        return None
    if not serial or serial != serial.strip() and not serial.strip():
        raise tagged(ValueError("Serial filter cannot be blank."), "input.serial_invalid")
    if any(not ch.isprintable() or ord(ch) < 32 or (0x7F <= ord(ch) <= 0x9F) for ch in serial):
        raise tagged(ValueError("Serial filter contains unsupported characters."), "input.serial_invalid")
    cleaned = serial.strip()
    if not cleaned or cleaned.startswith("-"):
        raise tagged(ValueError("Serial filter is invalid."), "input.serial_invalid")
    from_mdns = device_groups.mdns_hardware_serial(cleaned)
    if from_mdns is not None:
        return from_mdns
    if _SERIAL_FILTER_RE.fullmatch(cleaned):
        return cleaned
    raise tagged(ValueError("Serial filter contains unsupported characters."), "input.serial_invalid")


def build_ptr_query(domain: str = SERVICE_DOMAIN) -> bytes:
    """Build a standard mDNS PTR query packet with the unicast-response (QU) bit set."""
    labels = []
    for part in domain.strip(".").split("."):
        encoded = part.encode("ascii")
        if not 0 < len(encoded) <= MAX_LABEL_LENGTH:
            raise tagged(ValueError(f"Invalid DNS label in query domain: {part!r}"), "internal.unclassified")
        labels.append(bytes([len(encoded)]) + encoded)
    qname = b"".join(labels) + b"\x00"
    header = struct.pack(">6H", 0, 0, 1, 0, 0, 0)
    question_tail = struct.pack(">2H", _QTYPE_PTR, _QU_UNICAST_CLASS)
    return header + qname + question_tail


def _read_dns_name(data: bytes, start: int) -> tuple[str, int] | None:
    """Decode one DNS domain name starting at `start`; return None on any malformed structure."""
    if start < 0 or start >= len(data):
        return None
    labels: list[str] = []
    total_len = 0
    pos = start
    end_offset: int | None = None
    jumps = 0
    visited: set[int] = set()

    while True:
        if pos >= len(data) or pos in visited:
            return None
        visited.add(pos)
        length = data[pos]
        if length == 0:
            pos += 1
            break
        top_bits = length & 0xC0
        if top_bits == 0xC0:
            if pos + 1 >= len(data):
                return None
            jumps += 1
            if jumps > MAX_POINTER_JUMPS:
                return None
            if end_offset is None:
                end_offset = pos + 2
            target = ((length & 0x3F) << 8) | data[pos + 1]
            if target >= len(data) or target == pos:
                return None
            pos = target
            continue
        if top_bits != 0 or length > MAX_LABEL_LENGTH:
            return None
        label_start = pos + 1
        label_end = label_start + length
        if label_end > len(data):
            return None
        label = data[label_start:label_end].decode("utf-8", "replace")
        total_len += len(label) + (1 if labels else 0)
        if total_len > MAX_NAME_LENGTH:
            return None
        labels.append(label)
        pos = label_end

    next_offset = end_offset if end_offset is not None else pos
    return ".".join(labels), next_offset


def _parse_adb_tls_service_name(dns_name: str) -> tuple[str, str] | None:
    """Validate an mDNS service name under `.local` and return `(transport_name, serial)`."""
    if not dns_name or dns_name.startswith("."):
        return None
    if any(not ch.isprintable() or ord(ch) < 32 or (0x7F <= ord(ch) <= 0x9F) for ch in dns_name):
        return None
    trimmed = dns_name.rstrip(".")
    if not trimmed.lower().endswith(".local"):
        return None
    service = trimmed[:-6]
    if not service.endswith(_TLS_SERVICE_SUFFIX):
        return None
    serial = device_groups.mdns_hardware_serial(service)
    if serial is None:
        return None
    return strip_control_chars(service), strip_control_chars(serial)


@dataclass(frozen=True)
class SrvRecord:
    """Parsed DNS SRV record for an adb TLS wireless-debugging service."""

    service_name: str
    serial: str
    port: int
    target_host: str


@dataclass(frozen=True)
class ParsedMdnsReply:
    """Validated records extracted from one mDNS reply packet."""

    ptr_services: tuple[tuple[str, str], ...]
    srv_records: tuple[SrvRecord, ...]
    a_records: Mapping[str, tuple[str, ...]]


_EMPTY_REPLY = ParsedMdnsReply((), (), {})


def parse_mdns_reply(packet: bytes) -> ParsedMdnsReply:
    """Defensively parse PTR, SRV and A records from an untrusted mDNS packet; never raises."""
    if not isinstance(packet, (bytes, bytearray, memoryview)):
        return _EMPTY_REPLY
    data = bytes(packet)
    if len(data) < 12 or len(data) > MAX_PACKET_BYTES:
        return _EMPTY_REPLY
    try:
        _txid, flags, qdcount, ancount, nscount, arcount = struct.unpack(">6H", data[:12])
    except struct.error:
        return _EMPTY_REPLY

    opcode = (flags >> 11) & 0x0F
    rcode = flags & 0x0F
    total_rr = ancount + nscount + arcount
    if opcode != 0 or rcode != 0 or total_rr == 0:
        return _EMPTY_REPLY
    if qdcount > MAX_QUESTIONS or total_rr > MAX_RECORDS:
        return _EMPTY_REPLY

    offset = 12
    for _ in range(qdcount):
        q_res = _read_dns_name(data, offset)
        if q_res is None:
            return _EMPTY_REPLY
        _, offset = q_res
        if offset + 4 > len(data):
            return _EMPTY_REPLY
        offset += 4

    ptr_list: list[tuple[str, str]] = []
    srv_list: list[SrvRecord] = []
    a_map: dict[str, list[str]] = {}

    for _ in range(total_rr):
        name_res = _read_dns_name(data, offset)
        if name_res is None:
            return _EMPTY_REPLY
        rr_name, offset = name_res
        if offset + 10 > len(data):
            return _EMPTY_REPLY
        try:
            rtype, rclass, _ttl, rdlength = struct.unpack(">2HIH", data[offset : offset + 10])
        except struct.error:
            return _EMPTY_REPLY
        offset += 10
        rdata_end = offset + rdlength
        if rdata_end > len(data):
            return _EMPTY_REPLY

        if (rclass & 0x7FFF) == _CLASS_IN:
            bounded_view = data[:rdata_end]
            if rtype == _QTYPE_PTR:
                if rr_name.rstrip(".").lower() == SERVICE_DOMAIN:
                    ptr_res = _read_dns_name(bounded_view, offset)
                    if ptr_res is None:
                        return _EMPTY_REPLY
                    parsed_service = _parse_adb_tls_service_name(ptr_res[0])
                    if parsed_service is not None:
                        ptr_list.append(parsed_service)
            elif rtype == _QTYPE_SRV:
                if rdlength < 7:
                    return _EMPTY_REPLY
                try:
                    _priority, _weight, port = struct.unpack(">3H", data[offset : offset + 6])
                except struct.error:
                    return _EMPTY_REPLY
                target_res = _read_dns_name(bounded_view, offset + 6)
                if target_res is None:
                    return _EMPTY_REPLY
                target_host = target_res[0].rstrip(".").lower()
                parsed_service = _parse_adb_tls_service_name(rr_name)
                if parsed_service is not None and 1 <= port <= 65535 and target_host:
                    srv_list.append(
                        SrvRecord(
                            service_name=parsed_service[0],
                            serial=parsed_service[1],
                            port=port,
                            target_host=target_host,
                        )
                    )
            elif rtype == _QTYPE_A:
                if rdlength != 4:
                    return _EMPTY_REPLY
                host_key = rr_name.rstrip(".").lower()
                if host_key:
                    ip_str = str(ipaddress.IPv4Address(data[offset:rdata_end]))
                    bucket = a_map.setdefault(host_key, [])
                    if ip_str not in bucket:
                        bucket.append(ip_str)

        offset = rdata_end

    frozen_a = {host: tuple(ips) for host, ips in a_map.items()}
    return ParsedMdnsReply(tuple(ptr_list), tuple(srv_list), frozen_a)


@dataclass
class _TrackedAdv:
    name: str
    serial: str
    address: str
    port: int
    target_host: str
    sender_ip: str
    from_a_record: bool
    seen_seq: int


class _DiscoveryAccumulator:
    """Bounded state merging PTR, SRV and A records across mDNS reply packets."""

    def __init__(self, *, serial_filter: str | None = None) -> None:
        self._serial_filter = serial_filter
        self._seq = 0
        self._sender_a_cache: dict[tuple[str, str], tuple[str, ...]] = {}
        self._entries: dict[tuple[str, int, str], _TrackedAdv] = {}

    def ingest(self, reply: ParsedMdnsReply, sender_ip: str) -> bool:
        """Merge a parsed packet; return True when matching advertisement state changed."""
        clean_sender = (sender_ip or "").strip()
        changed = False

        for host, ips in reply.a_records.items():
            if len(self._sender_a_cache) < MAX_TRACKED_SERVICES:
                self._sender_a_cache[(clean_sender, host)] = ips
            changed = self._upgrade_pending_for_host(clean_sender, host, ips) or changed

        for srv in reply.srv_records:
            if self._serial_filter is not None and srv.serial != self._serial_filter:
                continue
            a_ips = reply.a_records.get(srv.target_host)
            if a_ips is None:
                a_ips = self._sender_a_cache.get((clean_sender, srv.target_host))
            if a_ips is not None:
                allowed = [ip for ip in a_ips if is_allowed_ipv4(ip)]
                if not allowed:
                    changed = self._drop_fallback(srv.service_name, srv.port) or changed
                    continue
                changed = self._drop_fallback(srv.service_name, srv.port) or changed
                for ip in allowed:
                    changed = (
                        self._upsert(
                            name=srv.service_name,
                            serial=srv.serial,
                            address=ip,
                            port=srv.port,
                            target_host=srv.target_host,
                            sender_ip=clean_sender,
                            from_a_record=True,
                        )
                        or changed
                    )
            elif is_allowed_ipv4(clean_sender) and not self._has_a_record_entry(srv.service_name, srv.port):
                changed = (
                    self._upsert(
                        name=srv.service_name,
                        serial=srv.serial,
                        address=clean_sender,
                        port=srv.port,
                        target_host=srv.target_host,
                        sender_ip=clean_sender,
                        from_a_record=False,
                    )
                    or changed
                )
        return changed

    def seed(self, known: Sequence[Advertisement]) -> bool:
        """Start from services adb already knows; answers from the network rank as newer."""
        changed = False
        for adv in known:
            serial = device_groups.mdns_hardware_serial(adv.name)
            if serial is None or (self._serial_filter is not None and serial != self._serial_filter):
                continue
            if not is_allowed_ipv4(adv.address) or not 1 <= adv.port <= 65535:
                continue
            changed = self._upsert(
                name=adv.name, serial=serial, address=adv.address, port=adv.port,
                target_host="", sender_ip="", from_a_record=True,
            ) or changed
        return changed

    def _has_a_record_entry(self, name: str, port: int) -> bool:
        return any(
            item.name == name and item.port == port and item.from_a_record
            for item in self._entries.values()
        )

    def _drop_fallback(self, name: str, port: int) -> bool:
        to_remove = [
            key
            for key, item in self._entries.items()
            if item.name == name and item.port == port and not item.from_a_record
        ]
        for key in to_remove:
            del self._entries[key]
        return bool(to_remove)

    def _upgrade_pending_for_host(self, sender_ip: str, host: str, ips: tuple[str, ...]) -> bool:
        pending = [
            item
            for item in self._entries.values()
            if not item.from_a_record and item.target_host == host and item.sender_ip == sender_ip
        ]
        if not pending:
            return False
        allowed = [ip for ip in ips if is_allowed_ipv4(ip)]
        changed = False
        for item in pending:
            changed = self._drop_fallback(item.name, item.port) or changed
            for ip in allowed:
                changed = (
                    self._upsert(
                        name=item.name,
                        serial=item.serial,
                        address=ip,
                        port=item.port,
                        target_host=item.target_host,
                        sender_ip=item.sender_ip,
                        from_a_record=True,
                    )
                    or changed
                )
        return changed

    def _upsert(
        self,
        *,
        name: str,
        serial: str,
        address: str,
        port: int,
        target_host: str,
        sender_ip: str,
        from_a_record: bool,
    ) -> bool:
        key = (name, port, address)
        existing = self._entries.get(key)
        if existing is not None:
            if not existing.from_a_record and from_a_record:
                existing.from_a_record = True
                return True
            return False
        if len(self._entries) >= MAX_TRACKED_SERVICES:
            return False
        self._seq += 1
        self._entries[key] = _TrackedAdv(
            name=name,
            serial=serial,
            address=address,
            port=port,
            target_host=target_host,
            sender_ip=sender_ip,
            from_a_record=from_a_record,
            seen_seq=self._seq,
        )
        return True

    def build_phones(self, ready_transports: Collection[str]) -> list[FoundPhone]:
        ready_list = [strip_control_chars(t) for t in ready_transports if t]
        by_serial: dict[str, list[_TrackedAdv]] = {}
        for item in self._entries.values():
            by_serial.setdefault(item.serial, []).append(item)

        phones: list[FoundPhone] = []
        for serial in sorted(by_serial):
            items = sorted(
                by_serial[serial],
                key=lambda adv: (
                    -device_groups.mdns_instance_generation(adv.name),
                    -adv.seen_seq,
                    adv.name,
                    adv.address,
                    adv.port,
                ),
            )
            advertisements = tuple(
                Advertisement(name=adv.name, address=adv.address, port=adv.port) for adv in items
            )
            endpoints = {adv.endpoint for adv in advertisements}
            # USB first, then the mDNS name, then an address whose port changes on the next restart.
            matching_ready = tuple(sorted(
                (
                    transport
                    for transport in ready_list
                    if transport == serial
                    or transport in endpoints
                    or device_groups.mdns_hardware_serial(transport) == serial
                ),
                key=lambda name: (name != serial, name in endpoints),
            ))
            primary = advertisements[0]
            phones.append(
                FoundPhone(
                    name=primary.name,
                    serial=serial,
                    address=primary.address,
                    port=primary.port,
                    ready=bool(matching_ready),
                    advertisements=advertisements,
                    ready_transports=matching_ready,
                )
            )
        return phones


def _default_socket_factory() -> UdpSocket:
    return socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


def discover(
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    serial: str | None = None,
    ready_transports: Collection[str] = (),
    known: Sequence[Advertisement] = (),
    addresses: Sequence[str] | None = None,
    socket_factory: SocketFactory | None = None,
    clock: Clock = time.monotonic,
    sleep: Callable[[float], None] | None = None,
) -> list[FoundPhone]:
    """Query `_adb-tls-connect._tcp.local` on every local IPv4 adapter and group found phones."""
    if isinstance(timeout, bool) or not (MIN_TIMEOUT_SECONDS <= float(timeout) <= MAX_TIMEOUT_SECONDS):
        raise tagged(
            ValueError(f"timeout must be between {int(MIN_TIMEOUT_SECONDS)} and {int(MAX_TIMEOUT_SECONDS)} seconds."),
            "internal.unclassified",  # the command range-checks --timeout before this
        )
    serial_filter = normalize_serial_filter(serial)
    factory = socket_factory or _default_socket_factory

    raw_addresses = list(addresses) if addresses is not None else local_ipv4_addresses()
    adapter_ips: list[str] = []
    for candidate in raw_addresses:
        cleaned = (candidate or "").strip()
        if cleaned not in adapter_ips and _is_usable_local_adapter_ipv4(cleaned):
            adapter_ips.append(cleaned)

    bound_sockets: list[tuple[str, UdpSocket]] = []
    query_packet = build_ptr_query(SERVICE_DOMAIN)
    accumulator = _DiscoveryAccumulator(serial_filter=serial_filter)
    seeded = accumulator.seed(known)

    try:
        for ip in adapter_ips:
            try:
                sock = factory()
            except OSError:
                continue
            try:
                sock.bind((ip, 0))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                sock.settimeout(POLL_TIMEOUT_SECONDS)
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
                continue
            bound_sockets.append((ip, sock))

        if not bound_sockets:
            return accumulator.build_phones(ready_transports)

        start = clock()
        deadline = start + float(timeout)
        next_send = start
        last_new_at: float | None = start if seeded else None
        frozen_clock_spins = 0

        while True:
            now = clock()
            if now >= deadline:
                break
            if last_new_at is not None and (now - last_new_at) >= QUIET_AFTER_FIRST_SECONDS:
                break

            if now >= next_send:
                for _ip, sock in bound_sockets:
                    try:
                        sock.sendto(query_packet, (MDNS_MULTICAST_ADDR, MDNS_PORT))
                    except OSError:
                        pass
                next_send = now + RESEND_INTERVAL_SECONDS

            received_packet = False
            for _ip, sock in bound_sockets:
                remaining = deadline - clock()
                if remaining <= 0:
                    break
                if clock is time.monotonic and sleep is None:
                    try:
                        sock.settimeout(min(POLL_TIMEOUT_SECONDS, max(0.005, remaining)))
                    except OSError:
                        pass
                try:
                    raw, sender = sock.recvfrom(MAX_PACKET_BYTES + 1)
                except (TimeoutError, BlockingIOError, OSError):
                    continue
                received_packet = True
                sender_ip = (
                    sender[0]
                    if isinstance(sender, tuple) and sender and isinstance(sender[0], str)
                    else ""
                )
                parsed = parse_mdns_reply(raw)
                if accumulator.ingest(parsed, sender_ip):
                    last_new_at = clock()

            if not received_packet:
                after = clock()
                remaining = deadline - after
                if remaining <= 0:
                    break
                if sleep is not None:
                    sleep(min(POLL_TIMEOUT_SECONDS, remaining))
                elif clock is time.monotonic:
                    elapsed = after - now
                    if elapsed < 0.01:
                        time.sleep(min(POLL_TIMEOUT_SECONDS - elapsed, remaining))
                elif after <= now:
                    frozen_clock_spins += 1
                    if frozen_clock_spins >= 256:
                        break
                else:
                    frozen_clock_spins = 0
    finally:
        for _ip, sock in bound_sockets:
            try:
                sock.close()
            except OSError:
                pass

    return accumulator.build_phones(ready_transports)


def _make_adb_runner(
    adb_path: Path | None = None,
    *,
    timeout: float = ADB_CONNECT_TIMEOUT_SECONDS,
) -> AdbRunner:
    resolved = adb_path or resolve_adb()
    if resolved is None:
        raise tagged(FileNotFoundError("adb binary not found. Run 'adapt setup' to install adb."), "adb.not_found")

    def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
        checked = validate_adb_args(args)
        preflight_adb_server(resolved, checked)
        return subprocess.run(
            [str(resolved), *checked],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    return _run


def list_ready_transports(
    *,
    adb_path: Path | None = None,
    adb_runner: AdbRunner | None = None,
) -> list[str]:
    """Run guarded read-only `adb devices` once and return transport names in state `device`."""
    runner = adb_runner or _make_adb_runner(adb_path, timeout=ADB_DEVICES_TIMEOUT_SECONDS)
    checked = validate_adb_args(["devices"])
    try:
        proc = runner(checked)
    except subprocess.TimeoutExpired as exc:
        raise tagged(AdbProbeError("ADB device listing timed out."), "adb.timeout") from exc
    except UnsafeAdbServerError:
        raise
    except OSError as exc:
        raise tagged(AdbProbeError("Could not execute ADB."), "adb.exec_failed") from exc

    if proc.returncode != 0:
        raise tagged(
            AdbProbeError(f"ADB device enumeration failed (exit {proc.returncode})."),
            "adb.enumeration_failed",
        )
    try:
        records = parse_devices_short(proc.stdout or "")
    except ValueError as exc:
        raise tagged(AdbProbeError("ADB returned a malformed device listing."), "adb.enumeration_failed") from exc

    return [strip_control_chars(rec["serial"]) for rec in records if rec.get("state") == "device"]


def list_known_services(
    *,
    adb_path: Path | None = None,
    adb_runner: AdbRunner | None = None,
) -> list[Advertisement]:
    """Wireless-debugging services adb itself has discovered; empty when it cannot say."""
    try:
        runner = adb_runner or _make_adb_runner(adb_path, timeout=ADB_DEVICES_TIMEOUT_SECONDS)
        proc = runner(validate_adb_args(["mdns", "services"]))
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    found: list[Advertisement] = []
    for line in (proc.stdout or "").splitlines()[:MAX_TRACKED_SERVICES]:
        fields = [strip_control_chars(part).strip() for part in line.split("\t")]
        if len(fields) != 3 or fields[1].rstrip(".") != _TLS_SERVICE_SUFFIX[1:]:
            continue
        address, _, port = fields[2].rpartition(":")
        name = fields[0] + _TLS_SERVICE_SUFFIX
        if port.isdigit() and len(port) <= 5 and device_groups.mdns_hardware_serial(name) is not None:
            found.append(Advertisement(name=name, address=address, port=int(port)))
    return found


def _format_adb_message(stdout: str | None, stderr: str | None) -> str:
    combined = f"{stdout or ''}\n{stderr or ''}"
    lines = []
    for raw_line in combined.splitlines():
        cleaned = strip_control_chars(raw_line.replace("\t", " ")).strip()
        if cleaned and not cleaned.startswith("* daemon "):
            lines.append(cleaned)
    text = " / ".join(lines[:3])
    return text[:300]


def _connect_succeeded(endpoint: str, proc: subprocess.CompletedProcess[str]) -> bool:
    """True only when `adb connect` exited 0 and printed a clean connection confirmation."""
    if proc.returncode != 0:
        return False
    target = endpoint.lower()
    raw_lines = [
        strip_control_chars(line).strip().lower()
        for line in f"{proc.stdout or ''}\n{proc.stderr or ''}".splitlines()
        if strip_control_chars(line).strip()
    ]
    if any(
        line.startswith(("failed", "unable", "cannot", "error:"))
        or "failed to " in line
        or "cannot connect" in line
        or "unable to connect" in line
        for line in raw_lines
    ):
        return False
    expected_exact = (f"connected to {target}", f"already connected to {target}")
    expected_prefix = (f"connected to {target} ", f"already connected to {target} ")
    return any(line in expected_exact or line.startswith(expected_prefix) for line in raw_lines)


def connect_found(
    phones: Sequence[FoundPhone],
    *,
    adb_path: Path | None = None,
    adb_runner: AdbRunner | None = None,
) -> list[ConnectResult]:
    """Run guarded `adb connect ADDRESS:PORT` for found phones that are not already ready."""
    needs_connect = any(not phone.ready for phone in phones)
    runner: AdbRunner | None = adb_runner
    if runner is None and needs_connect:
        runner = _make_adb_runner(adb_path, timeout=ADB_CONNECT_TIMEOUT_SECONDS)

    results: list[ConnectResult] = []
    for phone in phones:
        if phone.ready:
            existing = phone.ready_transports[0] if phone.ready_transports else phone.name
            results.append(
                ConnectResult(
                    serial=phone.serial,
                    status="already_ready",
                    endpoint=existing,
                    attempts=(),
                )
            )
            continue

        attempts: list[ConnectAttempt] = []
        connected_endpoint: str | None = None
        saw_allowed_candidate = False

        for adv in phone.advertisements:
            if not is_allowed_ipv4(adv.address) or not (1 <= int(adv.port) <= 65535):
                attempts.append(
                    ConnectAttempt(
                        name=strip_control_chars(adv.name),
                        endpoint=strip_control_chars(f"{adv.address}:{adv.port}"),
                        ok=False,
                        message="Refused address outside private, link-local or CGNAT IPv4 ranges.",
                    )
                )
                continue

            saw_allowed_candidate = True
            endpoint = f"{adv.address}:{adv.port}"
            checked = validate_adb_args(["connect", endpoint])
            if runner is None:
                runner = _make_adb_runner(adb_path, timeout=ADB_CONNECT_TIMEOUT_SECONDS)
            try:
                proc = runner(checked)
            except subprocess.TimeoutExpired:
                attempts.append(
                    ConnectAttempt(
                        name=strip_control_chars(adv.name),
                        endpoint=endpoint,
                        ok=False,
                        message="ADB connect timed out.",
                        timed_out=True,
                    )
                )
                continue
            except UnsafeAdbServerError:
                raise
            except OSError:
                attempts.append(
                    ConnectAttempt(
                        name=strip_control_chars(adv.name),
                        endpoint=endpoint,
                        ok=False,
                        message="Could not execute ADB connect.",
                    )
                )
                continue

            ok = _connect_succeeded(endpoint, proc)
            msg = _format_adb_message(proc.stdout, proc.stderr) or (
                f"connected to {endpoint}" if ok else f"adb connect exited with status {proc.returncode}"
            )
            attempts.append(
                ConnectAttempt(
                    name=strip_control_chars(adv.name),
                    endpoint=endpoint,
                    ok=ok,
                    message=msg,
                )
            )
            if ok:
                connected_endpoint = endpoint
                break

        if connected_endpoint is not None:
            status: ConnectStatus = "connected"
        elif not saw_allowed_candidate:
            status = "refused_address"
        else:
            status = "failed"

        results.append(
            ConnectResult(
                serial=phone.serial,
                status=status,
                endpoint=connected_endpoint,
                attempts=tuple(attempts),
            )
        )
    return results


def _render_human(
    phones: Sequence[FoundPhone],
    connections: Sequence[ConnectResult],
    *,
    connect_requested: bool,
) -> tuple[list[str], list[str]]:
    """Return `(stdout_lines, stderr_error_lines)` with control characters stripped."""
    out_lines: list[str] = []
    err_lines: list[str] = []

    if not phones:
        if connect_requested:
            err_lines.append("Error: No phones advertising wireless debugging were found to connect.")
        else:
            out_lines.append("No phones advertising wireless debugging were found.")
        return out_lines, err_lines

    if not connect_requested:
        for phone in phones:
            if phone.ready:
                via = phone.ready_transports[0] if phone.ready_transports else phone.name
                state_text = f"ready ({strip_control_chars(via)})"
            else:
                state_text = "not connected"
            out_lines.append(
                f"{strip_control_chars(phone.serial)}  {strip_control_chars(phone.endpoint)}  "
                f"{state_text}  {strip_control_chars(phone.name)}"
            )
            for extra in phone.advertisements[1:]:
                out_lines.append(
                    f"  also advertised at {strip_control_chars(extra.endpoint)} "
                    f"({strip_control_chars(extra.name)})"
                )
        if any(not phone.ready for phone in phones):
            out_lines.append("Run 'adapt find --connect' to connect phones that are not ready yet.")
        return out_lines, err_lines

    for res in connections:
        serial = strip_control_chars(res.serial)
        if res.status == "already_ready":
            via = strip_control_chars(res.endpoint or serial)
            out_lines.append(f"{serial}: already ready ({via})")
        elif res.status == "connected":
            target = strip_control_chars(res.endpoint or "")
            prior_failures = [a for a in res.attempts[:-1] if not a.ok]
            if prior_failures:
                first_ep = strip_control_chars(prior_failures[0].endpoint)
                out_lines.append(f"{serial}: connected to {target} (after {first_ep} failed)")
            else:
                out_lines.append(f"{serial}: connected to {target}")
        elif res.status == "refused_address":
            err_lines.append(
                f"Error: {serial}: refused address outside private, link-local or CGNAT IPv4 ranges."
            )
        else:
            details = "; ".join(
                f"{strip_control_chars(a.endpoint)}: {strip_control_chars(a.message)}"
                for a in res.attempts
            )
            err_lines.append(f"Error: {serial}: connect failed ({details or 'no usable advertisement'}).")
    return out_lines, err_lines


def find_command(
    connect: bool = typer.Option(
        False,
        "--connect",
        help="Run adb connect for found phones that adb does not already list as ready.",
    ),
    serial: str | None = typer.Option(
        None,
        "--serial",
        "-s",
        help="Limit discovery and connection to one phone's hardware serial.",
    ),
    timeout: float = typer.Option(
        DEFAULT_TIMEOUT_SECONDS,
        "--timeout",
        "-t",
        min=MIN_TIMEOUT_SECONDS,
        max=MAX_TIMEOUT_SECONDS,
        help="Listening time in seconds (1-15); stops early after 2 s of quiet once a phone answers.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Print one JSON object on stdout.",
    ),
) -> None:
    """Find phones advertising wireless debugging on every local IPv4 adapter."""
    cmd_name = failure_report.current_command() or "find"
    base_ctx = FailureContext.from_runtime(command=cmd_name)

    def _fail(message: str, failure_id: str, exit_code: int, *, context: FailureContext = base_ctx) -> None:
        clean_msg = strip_control_chars(message)
        if json_output:
            payload = attach_failure(
                {"schema": SCHEMA, "command": "find", "status": "error", "error": clean_msg},
                failure_id,
                context,
            )
            typer.echo(json.dumps(payload, indent=2))
        else:
            typer.secho(f"Error: {clean_msg}", fg=typer.colors.RED, err=True)
            emit_failure(failure_id, context)
        raise typer.Exit(code=exit_code)

    try:
        serial_filter = normalize_serial_filter(serial)
    except ValueError as exc:
        _fail(str(exc), classify(exc), 2)
        return

    adb_path = resolve_adb()
    if adb_path is None:
        _fail(
            "adb binary not found. Run 'adapt setup' to install adb.",
            "adb.not_found",
            1,
            context=FailureContext.from_runtime(command=cmd_name, adb_resolved=False),
        )
        return

    try:
        ready = list_ready_transports(adb_path=adb_path)
        known = list_known_services(adb_path=adb_path)
    except UnsafeAdbServerError as exc:
        _fail(
            str(exc),
            classify(exc),
            3,
            context=FailureContext.from_runtime(command=cmd_name, adb_server_option_set=False),
        )
        return
    except (AdbProbeError, SafetyError) as exc:
        fid = classify(exc)
        if fid == "internal.unclassified":
            fid = "input.adb_args_refused" if isinstance(exc, SafetyError) else "adb.enumeration_failed"
        _fail(str(exc), fid, 1)
        return

    adapters = local_ipv4_addresses()
    with adapting("Finding wireless phones"):
        phones = discover(
            timeout=timeout,
            serial=serial_filter,
            ready_transports=ready,
            known=known,
            addresses=adapters,
        )

    connections: list[ConnectResult] = []
    if connect and phones:
        try:
            with adapting("Connecting wireless phones"):
                connections = connect_found(phones, adb_path=adb_path)
        except UnsafeAdbServerError as exc:
            _fail(
                str(exc),
                classify(exc),
                3,
                context=FailureContext.from_runtime(command=cmd_name, adb_server_option_set=False),
            )
            return
        except SafetyError as exc:
            _fail(str(exc), "input.adb_args_refused", 1)
            return

    failed_connections = [c for c in connections if c.status in {"failed", "refused_address"}]
    exit_code = 0
    failure_id: str | None = None
    failure_ctx = base_ctx

    if connect and not phones:
        exit_code = 1
        failure_id = "device.not_found" if serial_filter else "device.none_ready"
    elif failed_connections:
        exit_code = 1
        all_attempts = [att for res in failed_connections for att in res.attempts]
        if any(res.status == "refused_address" for res in failed_connections) and not any(
            res.status == "failed" for res in failed_connections
        ):
            failure_id = "wireless.endpoint_invalid"
        elif all_attempts and all(att.timed_out for att in all_attempts):
            failure_id = "wireless.connect_timeout"
        else:
            symptom = failure_report.adb_symptom(*(att.message for att in all_attempts))
            failure_id = "wireless.connect_failed"
            failure_ctx = FailureContext.from_runtime(command=cmd_name, adb_symptom=symptom)

    status_label = "ok" if exit_code == 0 else ("none_found" if connect and not phones else "connect_failed")
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "command": "find",
        "status": status_label,
        "connect_requested": connect,
        "timeout_seconds": float(timeout),
        "serial_filter": serial_filter,
        "adapters": adapters,
        "phones": [phone.to_dict() for phone in phones],
        "connections": [conn.to_dict() for conn in connections],
    }

    if json_output:
        if failure_id is not None:
            report = attach_failure(report, failure_id, failure_ctx)
        typer.echo(json.dumps(report, indent=2))
    else:
        out_lines, err_lines = _render_human(phones, connections, connect_requested=connect)
        for line in out_lines:
            typer.echo(line)
        for line in err_lines:
            typer.secho(line, fg=typer.colors.RED, err=True)
        if failure_id is not None:
            emit_failure(failure_id, failure_ctx)

    if exit_code != 0:
        raise typer.Exit(code=exit_code)
