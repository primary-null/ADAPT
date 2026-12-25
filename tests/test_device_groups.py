"""Offline tests for adapt_adb.device_groups: one phone listed under two transports."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from adapt_adb.device_groups import (
    annotate_device_groups,
    mdns_hardware_serial,
    mdns_instance_generation,
    needs_probe,
    resolve_device_name,
)

IP1 = "192.0.2.10:37001"
MDNS1 = "adb-SERIAL1-AbC123._adb-tls-connect._tcp"
MDNS1_DUP2 = "adb-SERIAL1-AbC123 (2)._adb-tls-connect._tcp"
MDNS1_DUP10 = "adb-SERIAL1-AbC123 (10)._adb-tls-connect._tcp"
IP2 = "192.0.2.11:37002"


def _dev(name: str, transport: str = "tcp", state: str = "device", model: str = "Example Phone", product: str = "example") -> dict[str, Any]:
    return {"device": name, "state": state, "transport": transport, "model": model, "product": product}


@pytest.mark.parametrize("name,serial", [
    (MDNS1, "SERIAL1"),
    (MDNS1_DUP2, "SERIAL1"),
    (MDNS1_DUP10, "SERIAL1"),
    ("adb-SERIAL1-AbC123 (2)._adb._tcp", "SERIAL1"),
    ("adb-SERIAL1-AbC123 (2)._adb-tls-connect._tcp.local", "SERIAL1"),
    ("adb-SERIAL1-AbC123 (2)._adb-tls-connect._tcp.local.", "SERIAL1"),
    ("adb-SERIAL1-AbC123._adb._tcp", "SERIAL1"),
    ("adb-SERIAL1-AbC123._adb-tls-connect._tcp.", "SERIAL1"),
    ("adb-SERIAL1-AbC123 (0)._adb-tls-connect._tcp", None),
    ("adb-SERIAL1-AbC123 ()._adb-tls-connect._tcp", None),
    ("adb-SERIAL1-AbC123 (two)._adb-tls-connect._tcp", None),
    ("adb-SERIAL1-AbC123(2)._adb-tls-connect._tcp", None),
    ("adb-AB-CD-x1Y2._adb-tls-connect._tcp", None),
    ("adb-AB-CD-x1Y2 (2)._adb-tls-connect._tcp", None),
    (IP1, None),
    ("SERIAL1", None),
    ("adb-._adb-tls-connect._tcp", None),
    ("", None),
])
def test_mdns_hardware_serial(name: str, serial: str | None) -> None:
    assert mdns_hardware_serial(name) == serial


def test_mdns_instance_generation() -> None:
    assert mdns_instance_generation(MDNS1) == 1
    assert mdns_instance_generation(MDNS1_DUP2) == 2
    assert mdns_instance_generation(MDNS1_DUP10) == 10
    assert mdns_instance_generation(IP1) == 0


def test_duplicate_mdns_names_pick_deterministic_preferred_regardless_of_order() -> None:
    forward = annotate_device_groups([_dev(MDNS1), _dev(MDNS1_DUP2), _dev(IP1)], {IP1: "SERIAL1"})
    reverse = annotate_device_groups([_dev(IP1), _dev(MDNS1_DUP2), _dev(MDNS1)], {IP1: "SERIAL1"})
    assert [d["device"] for d in forward if d["preferred"]] == [MDNS1_DUP2]
    assert [d["device"] for d in reverse if d["preferred"]] == [MDNS1_DUP2]
    assert resolve_device_name("SERIAL1", forward) == MDNS1_DUP2
    assert resolve_device_name("SERIAL1", reverse) == MDNS1_DUP2

    # Numeric suffix comparison: (10) beats (2), and USB still beats every mDNS and IP:PORT transport.
    high_suffix = annotate_device_groups([_dev(MDNS1_DUP2), _dev(MDNS1_DUP10)], {})
    assert [d["device"] for d in high_suffix if d["preferred"]] == [MDNS1_DUP10]

    with_usb = annotate_device_groups([_dev(MDNS1_DUP2), _dev("SERIAL1", transport="usb"), _dev(IP1)], {IP1: "SERIAL1"})
    assert [d["device"] for d in with_usb if d["preferred"]] == ["SERIAL1"]

    # Tie between two unsuffixed mDNS names is broken deterministically independent of input order.
    mdns_a = "adb-SERIAL1-Aa1111._adb-tls-connect._tcp"
    mdns_b = "adb-SERIAL1-Zz9999._adb-tls-connect._tcp"
    tie_ab = annotate_device_groups([_dev(mdns_a), _dev(mdns_b)], {})
    tie_ba = annotate_device_groups([_dev(mdns_b), _dev(mdns_a)], {})
    assert [d["device"] for d in tie_ab if d["preferred"]] == [mdns_a]
    assert [d["device"] for d in tie_ba if d["preferred"]] == [mdns_a]


def test_needs_probe_only_for_ready_ip_transports_with_a_possible_twin() -> None:
    devices = [_dev(IP1), _dev(MDNS1), _dev(IP2, model="Other Phone", product="other"),
               _dev("192.0.2.12:37003", state="offline")]
    assert needs_probe(devices) == [IP1]


def test_ip_and_mdns_of_one_phone_are_grouped_and_mdns_is_preferred() -> None:
    devices = [_dev(IP1), _dev(MDNS1)]
    before = copy.deepcopy(devices)
    out = annotate_device_groups(devices, {IP1: "SERIAL1"})
    assert devices == before
    assert [d["phone"] for d in out] == ["SERIAL1", "SERIAL1"]
    assert out[0]["same_phone_as"] == [MDNS1] and out[1]["same_phone_as"] == [IP1]
    assert [d["preferred"] for d in out] == [False, True]


def test_usb_beats_mdns_and_offline_is_never_preferred_when_one_is_ready() -> None:
    out = annotate_device_groups([_dev(MDNS1), _dev("SERIAL1", transport="usb")], {})
    assert [d["preferred"] for d in out] == [False, True]
    out = annotate_device_groups([_dev("SERIAL1", transport="usb", state="offline"), _dev(MDNS1)], {})
    assert [d["preferred"] for d in out] == [False, True]


def test_unprobed_or_unreadable_ip_transport_stays_ungrouped_and_preferred() -> None:
    out = annotate_device_groups([_dev(IP1), _dev(MDNS1)], {IP1: None})
    assert out[0]["phone"] is None and out[0]["same_phone_as"] == [] and out[0]["preferred"] is True
    out = annotate_device_groups([_dev(IP1)], {IP1: "bad serial;rm"})
    assert out[0]["phone"] is None


def test_two_phones_of_the_same_model_stay_separate() -> None:
    out = annotate_device_groups([_dev(IP1), _dev(MDNS1), _dev(IP2)], {IP1: "SERIAL1", IP2: "SERIAL2"})
    assert out[2]["phone"] == "SERIAL2" and out[2]["same_phone_as"] == [] and out[2]["preferred"] is True


def test_resolve_device_name() -> None:
    devices = annotate_device_groups([_dev(IP1), _dev(MDNS1), _dev(IP2)], {IP1: "SERIAL1", IP2: "SERIAL2"})
    assert resolve_device_name(IP1, devices) == IP1
    assert resolve_device_name(MDNS1, devices) == MDNS1
    assert resolve_device_name("SERIAL1", devices) == MDNS1
    assert resolve_device_name("SERIAL2", devices) == IP2
    assert resolve_device_name("SERIAL", devices) is None
    assert resolve_device_name("192.0.2.10", devices) is None
    assert resolve_device_name("", devices) is None


def test_resolve_an_mdns_name_of_a_phone_listed_only_by_ip() -> None:
    devices = annotate_device_groups([_dev(IP1)], {IP1: "SERIAL1"})
    assert resolve_device_name(MDNS1, devices) == IP1


# --- MCP wiring: list_devices groups twins; every device tool accepts either name -------------

LISTING = (
    "List of devices attached\n"
    f"{IP1}\tdevice product:example model:Example_Phone device:example transport_id:1\n"
    f"{MDNS1}\tdevice product:example model:Example_Phone device:example transport_id:2\n"
    "SERIAL9\tdevice usb:1-1 product:solo model:Solo_Phone device:solo transport_id:3\n"
)


@pytest.fixture
def fake_adb(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    from adapt_adb.mcp import tools

    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[1:] in (["devices"], ["devices", "-l"]):
            return subprocess.CompletedProcess(argv, 0, LISTING, "")
        if argv[-2:] == ["getprop", "ro.serialno"]:
            return subprocess.CompletedProcess(argv, 0, "SERIAL1\n", "")
        return subprocess.CompletedProcess(argv, 0, "Success\n", "")

    monkeypatch.setattr("adapt_adb.doctor.preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(tools, "resolve_adb", lambda: Path("/mock/adb"))
    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_list_devices_marks_twins_and_leaves_single_phones_unchanged(fake_adb: list[list[str]]) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    payload = json.loads(dispatch_tool_call("list_devices", {}).content[-1].text)
    by_name = {d["device"]: d for d in payload["devices"]}
    assert by_name[IP1]["same_phone_as"] == [MDNS1] and by_name[IP1]["preferred"] is False
    assert by_name[MDNS1]["preferred"] is True and by_name[MDNS1]["phone"] == "SERIAL1"
    assert "same_phone_as" not in by_name["SERIAL9"]
    assert "preferred" in payload["note"]
    probes = [c[1:] for c in fake_adb if c[-2:] == ["getprop", "ro.serialno"]]
    assert probes == [["-s", IP1, "shell", "getprop", "ro.serialno"]]  # only the IP transport with a twin


@pytest.mark.parametrize("name,target", [("SERIAL1", MDNS1), (IP1, IP1), (MDNS1, MDNS1)])
def test_acting_tools_accept_any_name_of_the_phone(name: str, target: str, fake_adb: list[list[str]]) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    payload = json.loads(dispatch_tool_call("tap", {"x": 1, "y": 2, "device": name}).content[-1].text)
    assert payload == {"ok": True, "tapped": [1, 2]}
    taps = [c for c in fake_adb if c[-4:-2] == ["input", "tap"]]
    assert taps and taps[-1][1:3] == ["-s", target]


def test_partial_names_are_still_unknown(fake_adb: list[list[str]]) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    payload = json.loads(dispatch_tool_call("tap", {"x": 1, "y": 2, "device": "SERIAL"}).content[-1].text)
    assert payload["error"] == "unknown_device"
    assert not [c for c in fake_adb if "tap" in c]


def test_errors_after_resolution_name_the_phone(fake_adb: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    """An action that fails once the phone is known says which phone, instead of `"devices": []`."""
    from adapt_adb.mcp import tools
    from adapt_adb.mcp.server import dispatch_tool_call

    real_run_adb = tools.run_adb

    def failing_tap(adb_path: Any, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "tap" in args:
            return subprocess.CompletedProcess(["adb"], 1, "", "error: closed\n")
        return real_run_adb(adb_path, args, **kwargs)

    monkeypatch.setattr(tools, "run_adb", failing_tap)
    payload = json.loads(dispatch_tool_call("tap", {"x": 1, "y": 2, "device": "SERIAL1"}).content[-1].text)
    assert payload["error"] == "adb_error"
    assert payload["device"] == MDNS1
    assert payload["devices"] == [{"device": MDNS1, "state": "device"}]

    # The next call starts clean: an error before resolution keeps its own device list.
    payload = json.loads(dispatch_tool_call("tap", {"x": 1, "y": 2, "device": "SERIAL"}).content[-1].text)
    assert payload["error"] == "unknown_device"
    assert "device" not in payload
    assert {d["device"] for d in payload["devices"]} == {IP1, MDNS1, "SERIAL9"}


def test_attach_resolved_device_leaves_other_payloads_alone() -> None:
    from adapt_adb.mcp import tools

    token = tools.reset_resolved_device()
    try:
        assert tools.attach_resolved_device({"error": "x", "devices": []}) == {"error": "x", "devices": []}
        tools._RESOLVED_DEVICE.set(MDNS1)
        assert tools.attach_resolved_device({"ok": True}) == {"ok": True}
        listed = {"error": "need_device", "devices": [{"device": IP1}]}
        assert tools.attach_resolved_device(listed) is listed
        named = tools.attach_resolved_device({"error": "x", "devices": [], "device": "kept"})
        assert named["device"] == "kept" and named["devices"] == [{"device": MDNS1, "state": "device"}]
    finally:
        tools.restore_resolved_device(token)
