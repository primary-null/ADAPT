"""Offline tests for `adapt_adb.wireless_find` (`adapt find` discovery and reconnect)."""

from __future__ import annotations

import json
import socket
import struct
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from adapt_adb import wireless_find
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import tagged
from adapt_adb.help_system import GuidedGroup
from adapt_adb.wireless_find import (
    MAX_PACKET_BYTES,
    MDNS_MULTICAST_ADDR,
    MDNS_PORT,
    SERVICE_DOMAIN,
    Advertisement,
    FoundPhone,
    build_ptr_query,
    connect_found,
    discover,
    find_command,
    is_allowed_ipv4,
    parse_mdns_reply,
    strip_control_chars,
)


def _encode_name(domain: str) -> bytes:
    trimmed = domain.strip(".")
    if not trimmed:
        return b"\x00"
    return b"".join(bytes([len(part.encode("utf-8"))]) + part.encode("utf-8") for part in trimmed.split(".")) + b"\x00"


def _rr(name: bytes, rtype: int, rdata: bytes, *, rclass: int = 0x8001, ttl: int = 120) -> bytes:
    return name + struct.pack(">2HIH", rtype, rclass, ttl, len(rdata)) + rdata


def _mdns_response(
    *,
    instance: str = "adb-SERIAL1-AbC123",
    service: str = SERVICE_DOMAIN,
    host: str = "Android.local",
    port: int = 41234,
    ipv4: str | None = "192.168.1.42",
    include_ptr: bool = True,
    include_srv: bool = True,
    flags: int = 0x8400,
) -> bytes:
    full_service = f"{instance}.{service}"
    records: list[bytes] = []
    if include_ptr:
        records.append(_rr(_encode_name(service), 12, _encode_name(full_service), rclass=1))
    if include_srv:
        srv_rdata = struct.pack(">3H", 0, 0, port) + _encode_name(host)
        records.append(_rr(_encode_name(full_service), 33, srv_rdata))
    if ipv4 is not None:
        records.append(_rr(_encode_name(host), 1, socket.inet_aton(ipv4)))
    header = struct.pack(">6H", 0, flags, 0, len(records), 0, 0)
    return header + b"".join(records)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeUdpSocket:
    """In-memory UDP socket recording bind, multicast interface, queries and close state."""

    def __init__(
        self,
        *,
        fail_bind_ips: set[str] | None = None,
        schedule: dict[str, deque[tuple[float, bytes, str]]] | None = None,
        clock: FakeClock | None = None,
    ) -> None:
        self.bound_ip: str | None = None
        self.multicast_if: bytes | None = None
        self.timeout: float | None = None
        self.sent: list[tuple[bytes, tuple[str, int], float]] = []
        self.closed = False
        self._fail_bind_ips = fail_bind_ips or set()
        self._schedule = schedule if schedule is not None else {}
        self._clock = clock

    def bind(self, address: tuple[str, int]) -> None:
        ip, _port = address
        if ip in self._fail_bind_ips:
            raise OSError(f"cannot bind {ip}")
        self.bound_ip = ip

    def setsockopt(self, level: int, optname: int, value: bytes | int) -> None:
        if level == socket.IPPROTO_IP and optname == socket.IP_MULTICAST_IF:
            assert isinstance(value, bytes)
            self.multicast_if = value

    def settimeout(self, value: float | None) -> None:
        self.timeout = value

    def sendto(self, data: bytes, address: tuple[str, int]) -> int:
        at = self._clock() if self._clock is not None else 0.0
        self.sent.append((data, address, at))
        return len(data)

    def recvfrom(self, _bufsize: int) -> tuple[bytes, tuple[str, int]]:
        assert self.bound_ip is not None
        queue = self._schedule.get(self.bound_ip)
        now = self._clock() if self._clock is not None else 0.0
        if queue and queue[0][0] <= now:
            _when, payload, sender_ip = queue.popleft()
            return payload, (sender_ip, MDNS_PORT)
        raise TimeoutError("no packet ready")

    def close(self) -> None:
        self.closed = True


def _make_cli_app() -> typer.Typer:
    test_app = typer.Typer(cls=GuidedGroup, add_completion=False)

    @test_app.callback()
    def _root() -> None:
        pass

    test_app.command("find")(find_command)
    return test_app


# --- Query construction & DNS defensive parsing -----------------------------------------------


def test_build_ptr_query_sets_unicast_response_bit() -> None:
    packet = build_ptr_query()
    txid, flags, qdcount, ancount, nscount, arcount = struct.unpack(">6H", packet[:12])
    assert (txid, flags, qdcount, ancount, nscount, arcount) == (0, 0, 1, 0, 0, 0)
    qtype, qclass = struct.unpack(">2H", packet[-4:])
    assert qtype == 12
    assert qclass == 0x8001  # IN (0x0001) | QU unicast-response bit (0x8000)
    assert b"\x10_adb-tls-connect\x04_tcp\x05local\x00" in packet[12:-4]


def test_parse_valid_compressed_mdns_packet() -> None:
    # Build a packet that uses DNS name compression pointers for both service and host names.
    header = struct.pack(">6H", 0, 0x8400, 1, 2, 0, 1)
    # Offset 12: _adb-tls-connect._tcp.local (29 bytes -> ends at offset 41)
    qname = _encode_name(SERVICE_DOMAIN)
    question = qname + struct.pack(">2H", 12, 0x8001)  # ends at offset 45
    # Offset 45: instance label + pointer to offset 12 (0xC00C)
    instance_label = b"\x12adb-SERIAL9-XyZ123\xc0\x0c"
    ptr_rr = _rr(b"\xc0\x0c", 12, instance_label, rclass=1)
    # SRV target host compressed inside packet
    srv_rdata = struct.pack(">3H", 0, 0, 38888) + _encode_name("pixel.local")
    srv_rr = _rr(instance_label, 33, srv_rdata)
    a_rr = _rr(_encode_name("PIXEL.LOCAL."), 1, socket.inet_aton("10.0.0.44"))

    parsed = parse_mdns_reply(header + question + ptr_rr + srv_rr + a_rr)
    assert parsed.ptr_services == (("adb-SERIAL9-XyZ123._adb-tls-connect._tcp", "SERIAL9"),)
    assert len(parsed.srv_records) == 1
    assert parsed.srv_records[0].serial == "SERIAL9"
    assert parsed.srv_records[0].port == 38888
    assert parsed.a_records == {"pixel.local": ("10.0.0.44",)}


@pytest.mark.parametrize(
    "hostile_packet",
    [
        b"",
        b"\x00" * 11,
        b"\x00" * (MAX_PACKET_BYTES + 1),
        # Non-zero RCODE (NXDOMAIN) and non-zero OPCODE
        struct.pack(">6H", 0, 0x8403, 0, 1, 0, 0) + b"\x00" * 20,
        struct.pack(">6H", 0, 0x8800, 0, 1, 0, 0) + b"\x00" * 20,
        # Excessive question and answer counts
        struct.pack(">6H", 0, 0x8400, 5000, 1, 0, 0) + b"\x00" * 20,
        struct.pack(">6H", 0, 0x8400, 0, 5000, 0, 0) + b"\x00" * 20,
        # Direct compression pointer self-loop at offset 12 (0xC00C -> 12)
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\xc0\x0c" + struct.pack(">2HIH", 1, 1, 60, 4) + b"\x0a\x00\x00\x01",
        # Mutual two-pointer cycle: offset 12 -> offset 14 -> offset 12
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\xc0\x0e\xc0\x0c" + struct.pack(">2HIH", 1, 1, 60, 4) + b"\x0a\x00\x00\x01",
        # Dangling pointer at end of packet and out-of-bounds pointer target
        struct.pack(">6H", 0, 0x8400, 1, 1, 0, 0) + b"\xc0",
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\xc3\xff" + struct.pack(">2HIH", 1, 1, 60, 4) + b"\x0a\x00\x00\x01",
        # Reserved DNS label top bits (0x40 and 0x80)
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\x45hello\x00" + struct.pack(">2HIH", 1, 1, 60, 4) + b"\x0a\x00\x00\x01",
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\x85hello\x00" + struct.pack(">2HIH", 1, 1, 60, 4) + b"\x0a\x00\x00\x01",
        # Truncated label, truncated question, truncated RR header, truncated RDATA
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\x3fabc",
        struct.pack(">6H", 0, 0x8400, 1, 1, 0, 0) + b"\x05local\x00\x00",
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\x05local\x00\x00\x01",
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\x05local\x00" + struct.pack(">2HIH", 1, 1, 60, 50) + b"\x0a\x00\x00\x01",
        # Overlong domain name (> 253 bytes)
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + (b"\x3f" + b"a" * 63) * 5 + b"\x00" + struct.pack(">2HIH", 1, 1, 60, 4) + b"\x0a\x00\x00\x01",
        # RDATA overrun: PTR rdlength=2 but label claims 20 bytes spilling into next record
        struct.pack(">6H", 0, 0x8400, 0, 2, 0, 0)
        + _encode_name(SERVICE_DOMAIN)
        + struct.pack(">2HIH", 12, 1, 60, 2)
        + b"\x14" + b"x"
        + _rr(_encode_name("a.local"), 1, b"\x0a\x00\x00\x02"),
        # Malformed SRV (rdlength < 7) and malformed A (rdlength != 4)
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + _rr(_encode_name("adb-S1-abc._adb-tls-connect._tcp.local"), 33, b"\x00\x00\x00"),
        struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + _rr(_encode_name("a.local"), 1, b"\x0a\x00"),
    ],
)
def test_malformed_and_hostile_packets_never_raise(hostile_packet: bytes) -> None:
    parsed = parse_mdns_reply(hostile_packet)
    assert parsed.ptr_services == ()
    assert parsed.srv_records == ()
    assert parsed.a_records == {}


def test_long_pointer_chain_exceeding_jump_bound_is_rejected() -> None:
    # Build a 22-hop backward pointer chain inside a preceding record, exceeding MAX_POINTER_JUMPS (16).
    pad_q = b"\x01q\x00" + struct.pack(">2H", 12, 1)  # 7 bytes -> offset 19
    txt_owner = b"\x01t\x00"  # 3 bytes -> offset 22; RR header 10 bytes -> RDATA starts at offset 32
    rdata = bytearray(b"\x01a\x00")  # offset 32..34
    prev_off = 32
    for _ in range(22):
        here = 32 + len(rdata)
        rdata.extend(struct.pack(">H", 0xC000 | prev_off))
        prev_off = here
    txt_rr = _rr(txt_owner, 16, bytes(rdata), rclass=1)
    a_rr = _rr(struct.pack(">H", 0xC000 | prev_off), 1, socket.inet_aton("10.0.0.5"))
    packet = struct.pack(">6H", 0, 0x8400, 1, 2, 0, 0) + pad_q + txt_rr + a_rr

    parsed = parse_mdns_reply(packet)
    assert parsed.a_records == {}


def test_split_srv_and_a_packets_upgrade_sender_address_to_a_record() -> None:
    clock = FakeClock(start=0.0)
    # Packet 1 has SRV without A from router 192.168.1.1; Packet 2 delivers the A record 192.168.1.77.
    schedule = {
        "192.168.1.5": deque(
            [
                (0.1, _mdns_response(instance="adb-SPLIT1-AbC123", host="split.local", port=43333, ipv4=None), "192.168.1.1"),
                (0.2, _mdns_response(instance="adb-SPLIT1-AbC123", host="split.local", port=43333, ipv4="192.168.1.77", include_ptr=False, include_srv=False), "192.168.1.1"),
            ]
        )
    }
    phones = discover(
        timeout=5.0,
        addresses=["192.168.1.5"],
        socket_factory=lambda: FakeUdpSocket(schedule=schedule, clock=clock),
        clock=clock,
        sleep=clock.advance,
    )
    assert len(phones) == 1
    assert phones[0].serial == "SPLIT1"
    assert phones[0].address == "192.168.1.77"
    assert len(phones[0].advertisements) == 1


def test_only_adb_tls_service_names_are_kept() -> None:
    bad_instances = [
        ("MyPrinter", "_ipp._tcp.local"),
        ("adb-SERIAL1-AbC123", "_adb-tls-pairing._tcp.local"),
        ("adb-SERIAL1-AbC123", "_adb._tcp.local"),
        ("adb-SERIAL1-AbC123", "_adb-tls-connect._tcp.evil.example"),
        ("adb-bad;serial-AbC123", SERVICE_DOMAIN),
        ("adb-SER\x1bIAL-AbC123", SERVICE_DOMAIN),
        ("adb-SERIAL1-AbC123 (0)", SERVICE_DOMAIN),
    ]
    for inst, domain in bad_instances:
        pkt = _mdns_response(instance=inst, service=domain, ipv4="192.168.1.42")
        parsed = parse_mdns_reply(pkt)
        assert parsed.srv_records == ()
        assert parsed.ptr_services == ()


# --- Allowed IPv4 ranges & NAT A-record preference --------------------------------------------


@pytest.mark.parametrize(
    "ip,allowed",
    [
        ("10.0.0.1", True),
        ("10.255.255.254", True),
        ("172.16.0.1", True),
        ("172.31.255.254", True),
        ("172.15.255.255", False),
        ("172.32.0.1", False),
        ("192.168.0.1", True),
        ("192.168.254.99", True),
        ("169.254.10.20", True),
        ("100.64.0.1", True),
        ("100.127.255.254", True),
        ("100.63.255.255", False),
        ("100.128.0.1", False),
        ("127.0.0.1", False),
        ("0.0.0.0", False),
        ("255.255.255.255", False),
        ("224.0.0.251", False),
        ("8.8.8.8", False),
        ("192.0.2.10", False),
        ("198.51.100.5", False),
        ("203.0.113.9", False),
        ("not-an-ip", False),
    ],
)
def test_allowed_ipv4_ranges(ip: str, allowed: bool) -> None:
    assert is_allowed_ipv4(ip) is allowed


def test_prefers_srv_target_a_record_over_nat_router_sender_and_falls_back_when_absent() -> None:
    clock = FakeClock()
    # Phone 1 includes an A record (10.0.0.55) answered via NAT router sender 192.168.1.1.
    # Phone 2 omits the A record, so it falls back to its UDP sender 100.64.0.22.
    # Phone 3 includes a public A record (8.8.8.8) via sender 192.168.1.1 -> must be rejected, not fall back!
    # Phone 4 omits the A record and comes from disallowed sender 8.8.4.4 -> must be rejected!
    schedule = {
        "192.168.1.5": deque(
            [
                (100.1, _mdns_response(instance="adb-PHONE1-Aa1111", host="p1.local", port=40001, ipv4="10.0.0.55"), "192.168.1.1"),
                (100.1, _mdns_response(instance="adb-PHONE2-Bb2222", host="p2.local", port=40002, ipv4=None), "100.64.0.22"),
                (100.1, _mdns_response(instance="adb-PHONE3-Cc3333", host="p3.local", port=40003, ipv4="8.8.8.8"), "192.168.1.1"),
                (100.1, _mdns_response(instance="adb-PHONE4-Dd4444", host="p4.local", port=40004, ipv4=None), "8.8.4.4"),
            ]
        )
    }
    created: list[FakeUdpSocket] = []

    def factory() -> FakeUdpSocket:
        sock = FakeUdpSocket(schedule=schedule, clock=clock)
        created.append(sock)
        return sock

    phones = discover(
        timeout=5.0,
        addresses=["192.168.1.5"],
        socket_factory=factory,
        clock=clock,
        sleep=clock.advance,
    )
    by_serial = {p.serial: p for p in phones}
    assert set(by_serial) == {"PHONE1", "PHONE2"}
    assert by_serial["PHONE1"].address == "10.0.0.55" and by_serial["PHONE1"].port == 40001
    assert by_serial["PHONE2"].address == "100.64.0.22" and by_serial["PHONE2"].port == 40002
    assert all(sock.closed for sock in created)


# --- Multi-adapter binding, failing adapter, resend & early stop, duplicate (2) grouping ------


def test_multiple_adapters_with_one_failing_to_bind_and_early_stop() -> None:
    clock = FakeClock(start=0.0)
    schedule = {
        "192.168.1.10": deque(
            [
                # Older unsuffixed advertisement arrives at t=0.2s, newer "(2)" arrives on CGNAT adapter at t=1.1s
                (0.2, _mdns_response(instance="adb-SERIAL1-Old111", port=37001, ipv4="192.168.1.42"), "192.168.1.42"),
            ]
        ),
        "100.64.0.1": deque(
            [
                (1.1, _mdns_response(instance="adb-SERIAL1-New222 (2)", port=42002, ipv4="192.168.1.42"), "192.168.1.42"),
                # Duplicate re-announcement of the exact same advertisement at t=1.8s must NOT delay early stop
                (1.8, _mdns_response(instance="adb-SERIAL1-New222 (2)", port=42002, ipv4="192.168.1.42"), "192.168.1.42"),
            ]
        ),
    }
    created: list[FakeUdpSocket] = []

    def factory() -> FakeUdpSocket:
        sock = FakeUdpSocket(fail_bind_ips={"172.20.0.1"}, schedule=schedule, clock=clock)
        created.append(sock)
        return sock

    phones = discover(
        timeout=10.0,
        addresses=["192.168.1.10", "172.20.0.1", "100.64.0.1"],
        ready_transports=["OTHER_PHONE"],
        socket_factory=factory,
        clock=clock,
        sleep=clock.advance,
    )

    # All 3 sockets were created and ALL 3 were closed (including the one whose bind failed).
    assert len(created) == 3
    assert all(sock.closed for sock in created)

    bound = [sock for sock in created if sock.bound_ip is not None]
    assert [sock.bound_ip for sock in bound] == ["192.168.1.10", "100.64.0.1"]
    assert [sock.multicast_if for sock in bound] == [
        socket.inet_aton("192.168.1.10"),
        socket.inet_aton("100.64.0.1"),
    ]
    # Re-sent every ~1 s, and stopped early ~2 s after the last new advertisement at t=1.1s (~3.1s < 10.0s)!
    assert 3.1 <= clock() < 3.5
    for sock in bound:
        assert len(sock.sent) >= 3
        assert all(dest == (MDNS_MULTICAST_ADDR, MDNS_PORT) for _pkt, dest, _at in sock.sent)

    # Both advertisements of SERIAL1 are grouped, newest-looking "(2)" first.
    assert len(phones) == 1
    phone = phones[0]
    assert phone.serial == "SERIAL1"
    assert phone.ready is False
    assert phone.name == "adb-SERIAL1-New222 (2)._adb-tls-connect._tcp"
    assert phone.port == 42002
    assert [adv.name for adv in phone.advertisements] == [
        "adb-SERIAL1-New222 (2)._adb-tls-connect._tcp",
        "adb-SERIAL1-Old111._adb-tls-connect._tcp",
    ]
    assert [adv.port for adv in phone.advertisements] == [42002, 37001]


@pytest.mark.parametrize("bad_timeout", [0, 0.5, 15.5, -1, True, False])
def test_discover_rejects_out_of_range_timeout(bad_timeout: Any) -> None:
    with pytest.raises(ValueError, match="timeout"):
        discover(timeout=bad_timeout, addresses=[])


# --- Reconnect logic (`connect_found`): ready skip, fallback advertisement, text parsing ------


def test_connect_found_skips_ready_tries_fallback_and_rejects_disallowed_addresses() -> None:
    ready_phone = FoundPhone(
        name="adb-READY1-AbC123._adb-tls-connect._tcp",
        serial="READY1",
        address="192.168.1.10",
        port=39000,
        ready=True,
        advertisements=(Advertisement("adb-READY1-AbC123._adb-tls-connect._tcp", "192.168.1.10", 39000),),
        ready_transports=("adb-READY1-AbC123._adb-tls-connect._tcp",),
    )
    fallback_phone = FoundPhone(
        name="adb-FALL1-New222 (2)._adb-tls-connect._tcp",
        serial="FALL1",
        address="192.168.1.20",
        port=42002,
        ready=False,
        advertisements=(
            Advertisement("adb-FALL1-New222 (2)._adb-tls-connect._tcp", "192.168.1.20", 42002),
            Advertisement("adb-FALL1-Old111._adb-tls-connect._tcp", "192.168.1.20", 37001),
        ),
    )
    # adb exits 0 even on failure; also test prefix-port mismatch and ANSI control characters!
    failing_phone = FoundPhone(
        name="adb-FAIL1-AbC123._adb-tls-connect._tcp",
        serial="FAIL1",
        address="100.64.0.9",
        port=4111,
        ready=False,
        advertisements=(
            Advertisement("adb-FAIL1-AbC123 (2)._adb-tls-connect._tcp", "100.64.0.9", 4111),
            Advertisement("adb-FAIL1-AbC123._adb-tls-connect._tcp", "100.64.0.9", 4222),
        ),
    )
    outside_range_phone = FoundPhone(
        name="adb-PUBLIC1-AbC123._adb-tls-connect._tcp",
        serial="PUBLIC1",
        address="8.8.8.8",
        port=41234,
        ready=False,
        advertisements=(Advertisement("adb-PUBLIC1-AbC123._adb-tls-connect._tcp", "8.8.8.8", 41234),),
    )

    calls: list[list[str]] = []
    outputs = {
        "192.168.1.20:42002": (0, "failed to connect to '192.168.1.20:42002': Connection refused\n"),
        "192.168.1.20:37001": (0, "connected to 192.168.1.20:37001\n"),
        # Port 41110 must NOT fool the check for port 4111!
        "100.64.0.9:4111": (0, "connected to 100.64.0.9:41110\n"),
        "100.64.0.9:4222": (0, "cannot connect to 100.64.0.9:4222: \x1b[31mNo route\x07 to host\n"),
    }

    def fake_adb(args: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        code, stdout = outputs[args[1]]
        return subprocess.CompletedProcess(["adb", *args], code, stdout, "")

    results = connect_found(
        [ready_phone, fallback_phone, failing_phone, outside_range_phone],
        adb_runner=fake_adb,
    )

    # READY1 and PUBLIC1 (8.8.8.8) never spawned `adb connect`.
    assert calls == [
        ["connect", "192.168.1.20:42002"],
        ["connect", "192.168.1.20:37001"],
        ["connect", "100.64.0.9:4111"],
        ["connect", "100.64.0.9:4222"],
    ]

    by_serial = {r.serial: r for r in results}
    assert by_serial["READY1"].status == "already_ready"
    assert by_serial["READY1"].attempts == ()

    assert by_serial["FALL1"].status == "connected"
    assert by_serial["FALL1"].endpoint == "192.168.1.20:37001"
    assert [a.ok for a in by_serial["FALL1"].attempts] == [False, True]

    assert by_serial["FAIL1"].status == "failed"
    assert by_serial["FAIL1"].endpoint is None
    assert [a.ok for a in by_serial["FAIL1"].attempts] == [False, False]
    assert "\x1b" not in by_serial["FAIL1"].attempts[1].message
    assert "\x07" not in by_serial["FAIL1"].attempts[1].message
    assert "No route to host" in by_serial["FAIL1"].attempts[1].message

    assert by_serial["PUBLIC1"].status == "refused_address"
    assert by_serial["PUBLIC1"].endpoint is None
    assert len(by_serial["PUBLIC1"].attempts) == 1 and not by_serial["PUBLIC1"].attempts[0].ok


def test_strip_control_chars_removes_ansi_and_bidi_controls() -> None:
    dirty = "adb-SERIAL1\x00\x07\x1b[31m\r\n\t\u202etest"
    cleaned = strip_control_chars(dirty)
    assert "\x00" not in cleaned and "\x1b" not in cleaned and "\u202e" not in cleaned
    assert "\n" not in cleaned and "\r" not in cleaned


# --- CLI (`find_command`): process guards, no extra spawns without --connect, JSON purity -----


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "adb_path": Path("/mock/adb"),
        "devices_stdout": (
            "List of devices attached\n"
            "adb-READY1-AbC123._adb-tls-connect._tcp\tdevice\n"
            "192.168.1.20:30000\toffline\n"
        ),
        "connect_outputs": {
            "192.168.1.20:42002": (0, "already connected to 192.168.1.20:42002\n", ""),
        },
        "phones": [
            FoundPhone(
                name="adb-READY1-AbC123._adb-tls-connect._tcp",
                serial="READY1",
                address="192.168.1.10",
                port=39000,
                ready=True,
                advertisements=(Advertisement("adb-READY1-AbC123._adb-tls-connect._tcp", "192.168.1.10", 39000),),
                ready_transports=("adb-READY1-AbC123._adb-tls-connect._tcp",),
            ),
            FoundPhone(
                name="adb-PHONE2-New222 (2)._adb-tls-connect._tcp",
                serial="PHONE2",
                address="192.168.1.20",
                port=42002,
                ready=False,
                advertisements=(Advertisement("adb-PHONE2-New222 (2)._adb-tls-connect._tcp", "192.168.1.20", 42002),),
            ),
        ],
        "validated": [],
        "preflighted": [],
        "spawned": [],
    }

    real_validate = wireless_find.validate_adb_args

    def tracked_validate(args: list[str]) -> list[str]:
        checked = real_validate(args)
        state["validated"].append(checked)
        return checked

    def tracked_preflight(adb_path: Path, args: list[str]) -> None:
        if state.get("unsafe_server"):
            raise tagged(UnsafeAdbServerError("Shared ADB server is unverified."), "adb.server.unverified")
        state["preflighted"].append((adb_path, list(args)))

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(a) for a in argv]
        state["spawned"].append(argv)
        if argv[1:] == ["devices"]:
            return subprocess.CompletedProcess(argv, 0, state["devices_stdout"], "")
        if argv[1:] == ["mdns", "services"]:
            return subprocess.CompletedProcess(argv, 0, "List of discovered mdns services\n", "")
        if len(argv) == 3 and argv[1] == "connect":
            code, out, err = state["connect_outputs"].get(argv[2], (0, f"connected to {argv[2]}\n", ""))
            return subprocess.CompletedProcess(argv, code, out, err)
        raise AssertionError(f"Unexpected subprocess call: {argv}")

    def fake_discover(*, serial: str | None = None, ready_transports: Any = (), **_kw: Any) -> list[FoundPhone]:
        ready_set = set(ready_transports)
        items: list[FoundPhone] = []
        for phone in state["phones"]:
            if serial is not None and phone.serial != serial:
                continue
            matches = tuple(
                t for t in ready_set
                if t == phone.serial
                or t in {a.endpoint for a in phone.advertisements}
                or wireless_find.device_groups.mdns_hardware_serial(t) == phone.serial
            )
            items.append(
                FoundPhone(
                    name=phone.name,
                    serial=phone.serial,
                    address=phone.address,
                    port=phone.port,
                    ready=bool(matches),
                    advertisements=phone.advertisements,
                    ready_transports=matches,
                )
            )
        return items

    monkeypatch.setattr(wireless_find, "resolve_adb", lambda: state["adb_path"])
    monkeypatch.setattr(wireless_find, "validate_adb_args", tracked_validate)
    monkeypatch.setattr(wireless_find, "preflight_adb_server", tracked_preflight)
    monkeypatch.setattr(wireless_find.subprocess, "run", fake_run)
    monkeypatch.setattr(wireless_find, "local_ipv4_addresses", lambda: ["192.168.1.5", "100.64.0.1"])
    monkeypatch.setattr(wireless_find, "discover", fake_discover)
    return state


def test_find_without_connect_spawns_only_readonly_devices_list_and_json_is_pure(cli_env: dict[str, Any]) -> None:
    app = _make_cli_app()
    result = CliRunner().invoke(app, ["find", "--json"])
    assert result.exit_code == 0
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["schema"] == 1
    assert payload["status"] == "ok"
    assert payload["connect_requested"] is False
    assert payload["connections"] == []
    assert [p["serial"] for p in payload["phones"]] == ["READY1", "PHONE2"]
    assert [p["ready"] for p in payload["phones"]] == [True, False]

    # Nothing spawned except the single guarded read-only `adb devices` call.
    assert cli_env["spawned"] == [[str(Path("/mock/adb")), "devices"], [str(Path("/mock/adb")), "mdns", "services"]]
    assert cli_env["preflighted"] == [(Path("/mock/adb"), ["devices"]), (Path("/mock/adb"), ["mdns", "services"])]
    assert ["devices"] in cli_env["validated"]


def test_find_with_connect_and_serial_filter_guards_every_adb_call(cli_env: dict[str, Any]) -> None:
    app = _make_cli_app()
    result = CliRunner().invoke(app, ["find", "--connect", "--serial", "PHONE2", "--json"])
    assert result.exit_code == 0
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["schema"] == 1
    assert [p["serial"] for p in payload["phones"]] == ["PHONE2"]
    assert payload["connections"] == [
        {
            "serial": "PHONE2",
            "status": "connected",
            "endpoint": "192.168.1.20:42002",
            "attempts": [
                {
                    "name": "adb-PHONE2-New222 (2)._adb-tls-connect._tcp",
                    "endpoint": "192.168.1.20:42002",
                    "ok": True,
                    "message": "already connected to 192.168.1.20:42002",
                }
            ],
        }
    ]
    assert cli_env["spawned"] == [
        [str(Path("/mock/adb")), "devices"],
        [str(Path("/mock/adb")), "mdns", "services"],
        [str(Path("/mock/adb")), "connect", "192.168.1.20:42002"],
    ]
    assert cli_env["preflighted"] == [
        (Path("/mock/adb"), ["devices"]),
        (Path("/mock/adb"), ["mdns", "services"]),
        (Path("/mock/adb"), ["connect", "192.168.1.20:42002"]),
    ]


def test_find_connect_failure_exits_nonzero_with_pure_json_and_failure_guide(cli_env: dict[str, Any]) -> None:
    cli_env["connect_outputs"]["192.168.1.20:42002"] = (
        0,
        "failed to connect to 192.168.1.20:42002: Connection refused\n",
        "",
    )
    app = _make_cli_app()
    result = CliRunner().invoke(app, ["find", "--connect", "--json"])
    assert result.exit_code == 1
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["schema"] == 1
    assert payload["status"] == "connect_failed"
    assert payload["failure"]["id"] == "wireless.connect_failed"


@pytest.mark.parametrize(
    "setup_key,setup_val,extra_args,expected_code,expected_failure",
    [
        ("adb_path", None, [], 1, "adb.not_found"),
        ("unsafe_server", True, [], 3, "adb.server.unverified"),
        (None, None, ["--serial", "bad;serial"], 2, "input.serial_invalid"),
    ],
)
def test_error_paths_maintain_json_purity_and_exit_codes(
    cli_env: dict[str, Any],
    setup_key: str | None,
    setup_val: Any,
    extra_args: list[str],
    expected_code: int,
    expected_failure: str,
) -> None:
    if setup_key is not None:
        cli_env[setup_key] = setup_val
    app = _make_cli_app()
    result = CliRunner().invoke(app, ["find", *extra_args, "--json"])
    assert result.exit_code == expected_code
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["schema"] == 1
    assert payload["failure"]["id"] == expected_failure


def test_human_output_strips_control_chars_and_reports_results(cli_env: dict[str, Any]) -> None:
    cli_env["connect_outputs"]["192.168.1.20:42002"] = (
        0,
        "failed to connect: \x1b[31mConnection refused\x07\n",
        "",
    )
    app = _make_cli_app()
    look_only = CliRunner().invoke(app, ["find"])
    assert look_only.exit_code == 0
    assert "READY1" in look_only.stdout and "ready" in look_only.stdout
    assert "PHONE2" in look_only.stdout and "not connected" in look_only.stdout

    failed_connect = CliRunner().invoke(app, ["find", "--connect"])
    assert failed_connect.exit_code == 1
    assert "READY1: already ready" in failed_connect.stdout
    assert "PHONE2: connect failed" in failed_connect.stderr
    assert "\x1b" not in failed_connect.stderr and "\x07" not in failed_connect.stderr


def test_phones_adb_already_knows_are_kept_when_they_do_not_answer() -> None:
    listing = (
        "List of discovered mdns services\n"
        "adb-QUIET1-AbC123\t_adb-tls-connect._tcp\t192.168.1.45:45495\n"
        "adb-QUIET1-AbC123 (2)\t_adb-tls-connect._tcp\t192.168.1.45:45600\n"
        "adb-PAIR01-AbC123\t_adb-tls-pairing._tcp\t192.168.1.46:40000\n"
        "adb-PUBLIC-AbC123\t_adb-tls-connect._tcp\t8.8.8.8:40000\n"
        "broken line\n"
    )

    def answer(args: list[str]) -> subprocess.CompletedProcess[str]:
        assert args == ["mdns", "services"]
        return subprocess.CompletedProcess(args, 0, listing, "")

    known = wireless_find.list_known_services(adb_runner=answer)
    phones = discover(timeout=1, addresses=[], known=known)
    assert [(p.serial, p.endpoint, len(p.advertisements)) for p in phones] == [("QUIET1", "192.168.1.45:45600", 2)]
    assert discover(timeout=1, addresses=[], known=known, serial="OTHER1") == []


def test_no_listing_from_adb_is_not_an_error() -> None:
    def fails(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "unknown command")

    def hangs(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(args, 1)

    assert wireless_find.list_known_services(adb_runner=fails) == []
    assert wireless_find.list_known_services(adb_runner=hangs) == []
