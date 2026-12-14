"""adb_proto: parsing and bounded reading of adb's structured status (synthetic data only)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapt_adb import adb_proto

DEVICES = (
    'device {\n  serial: "SERIAL"\n  state: DEVICE\n  model: "Example"\n  connection_type: USB\n'
    '  max_speed: 5000\n  negotiated_speed: 480\n  transport_id: 1\n}\n'
    'device {\n  serial: "adb-EXAMPLE._adb-tls-connect._tcp"\n  state: DEVICE\n  connection_type: SOCKET\n  transport_id: 2\n}\n'
)
STATUS = (
    'usb_backend: LIBADBUSB\nmdns_backend: LIBADBMDNS\nversion: "37.0.3"\nbuild: "1"\n'
    'executable_absolute_path: "C:\\\\sdk\\\\adb.exe"\ntrace_level: ""\nburst_mode: false\nmdns_enabled: true\n'
    'keystore_path: "/secret/adbkey"\n'
)
SERVICES = (
    '\r\nServices:\r\ntls {\r\n  service {\r\n    instance: "adb-EXAMPLE"\r\n    ipv4: "192.0.2.5"\r\n'
    '    product_model: "Example"\r\n    build_version_sdk_full: "37.0"\r\n    mdns_service_version: "2.0"\r\n  }\r\n'
    '  known_device: true\r\n}\r\n'
)


def _frame(text: str) -> bytes:
    return f"{len(text):04x}".encode() + text.encode()


def _python(code: str):
    """A `spawn` that runs a small Python program instead of adb."""
    return lambda argv, **kwargs: subprocess.Popen([sys.executable, "-c", code], **kwargs)


def test_parses_scalars_repeats_nesting_and_escapes():
    parsed = adb_proto.parse_textproto('a: 1 a: 2 b { c: true d: "x\\"y\\\\z\\303\\251" e: NAME }')
    assert parsed == {"a": [1, 2], "b": [{"c": [True], "d": ['x"y\\z\u00e9'], "e": ["NAME"]}]}


@pytest.mark.parametrize("text", ["}", "a {", "a:", "a", ": 1", 'a: "open', "a: }", 'a: "\\q"', "a @ b", "a {" * 20])
def test_refuses_malformed_text(text):
    with pytest.raises(adb_proto.ProtoTextError):
        adb_proto.parse_textproto(text)


def test_first_frame_counts_bytes_before_windows_line_endings():
    data = _frame(DEVICES)
    assert adb_proto.first_frame(data) == DEVICES.encode()
    assert adb_proto.first_frame(data.replace(b"\n", b"\r\n") + b"0000") == DEVICES.encode()
    assert adb_proto.first_frame(data[:20]) is None
    assert adb_proto.first_frame(b"0000") == b""
    with pytest.raises(adb_proto.ProtoTextError):
        adb_proto.first_frame(b"usage: adb")


def test_device_records_keep_adbs_connection_and_speeds():
    usb, network = adb_proto.parse_device_records(DEVICES)
    assert (usb["connection_type"], usb["max_speed_mbps"], usb["negotiated_speed_mbps"]) == ("USB", 5000, 480)
    assert (network["connection_type"], network["max_speed_mbps"], network["transport_id"]) == ("SOCKET", None, 2)
    with pytest.raises(adb_proto.ProtoTextError):
        adb_proto.parse_device_records("device { state: DEVICE }")


def test_server_status_omits_key_paths():
    status = adb_proto.parse_server_status(STATUS)
    assert status["version"] == "37.0.3" and status["burst_mode"] is False and status["mdns_enabled"] is True
    assert status["executable_absolute_path"] == "C:\\sdk\\adb.exe"
    assert "secret" not in repr(status)


def test_mdns_services_drop_addresses():
    services = adb_proto.parse_mdns_services(SERVICES)
    assert services == [{"kind": "tls", "instance": "adb-EXAMPLE", "model": "Example", "sdk_full": "37.0",
                         "protocol_version": "2.0", "known_device": True}]
    assert adb_proto.parse_mdns_services("\r\nServices:\r\n\r\n") == []


def test_reads_one_frame_from_a_client_that_never_exits():
    code = f"import sys,time; sys.stdout.write({_frame(DEVICES).decode()!r}); sys.stdout.flush(); time.sleep(60)"
    started = time.monotonic()
    records = adb_proto.read_device_records(Path("adb"), spawn=_python(code))
    assert records is not None and len(records) == 2
    assert time.monotonic() - started < 10


def test_reads_mdns_until_the_output_pauses():
    body = SERVICES.replace("\r\n", "\n")
    code = f"import sys,time; sys.stdout.write({body!r}); sys.stdout.flush(); time.sleep(60)"
    services = adb_proto.read_mdns_services(Path("adb"), spawn=_python(code))
    assert services is not None and services[0]["protocol_version"] == "2.0"


def test_an_older_adb_or_a_silent_one_means_unknown_not_empty():
    usage = "import sys; print('usage: adb track-devices [-l]'); sys.exit(1)"
    assert adb_proto.read_device_records(Path("adb"), spawn=_python(usage)) is None
    silent = adb_proto.read_stream_snapshot(["adb"], framed=True, timeout=0.3, spawn=_python("import time; time.sleep(60)"))
    assert silent is None

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("adb")

    assert adb_proto.read_device_records(Path("adb"), spawn=missing) is None


def test_server_status_reader_fails_soft():
    ok = adb_proto.read_server_status(Path("adb"), run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=STATUS))
    assert ok is not None and ok["usb_backend"] == "LIBADBUSB"
    for proc in (SimpleNamespace(returncode=1, stdout=STATUS), SimpleNamespace(returncode=0, stdout="nonsense")):
        assert adb_proto.read_server_status(Path("adb"), run=lambda *a, _p=proc, **k: _p) is None

    def slow(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("adb", 1)

    assert adb_proto.read_server_status(Path("adb"), run=slow) is None
