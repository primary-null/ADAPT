"""`install_apk` on several phones, and input on a chosen display. Offline: every device command is faked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")

from adapt_adb.failure_guide import GUIDES
from adapt_adb.mcp import leases as mcp_leases
from adapt_adb.mcp import observe, tools
from adapt_adb.mcp import server as mcp_server
from adapt_adb.mcp.access import AccessPolicy
from adapt_adb.mcp.server import dispatch_tool_call, get_mcp_tools
from tests.test_mcp_agent_tools import OK_AND_CANCEL, TWO_READY, FakeAdb, err, ok

BOTH = ["SERIAL_A", "SERIAL_B"]
APK = {"apk": "C:/builds/app-debug.apk"}


class Phones(FakeAdb):
    """Two phones; `fail` maps a serial to the failure its install answers with."""

    def __init__(self) -> None:
        super().__init__(TWO_READY)
        self.fail: dict[str, Any] = {}

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = super().__call__(argv, **kwargs)
        problem = self.fail.get(argv[2]) if "install" in argv else None
        if isinstance(problem, Exception):
            raise problem
        return subprocess.CompletedProcess(argv, 1, "", problem) if problem else result

    @property
    def installs(self) -> list[str]:
        return [c[2] for c in self.calls if "install" in c]


@pytest.fixture
def phones(monkeypatch) -> Phones:
    monkeypatch.setattr("adapt_adb.doctor.preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(tools, "resolve_adb", lambda: Path("/mock/adb"))
    monkeypatch.setattr(observe, "_SLEEP", lambda seconds: None)
    monkeypatch.setenv("ADAPT_UI_BACKEND", "uiautomator")
    fake = Phones()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


# --- install on several phones -----------------------------------------------------------------

def test_installs_on_each_phone_in_order(phones):
    result = ok("install_apk", {"devices": BOTH, **APK})
    assert result == {"ok": True, "apk": "app-debug.apk", "reinstall": True,
                      "results": [{"device": "SERIAL_A", "ok": True}, {"device": "SERIAL_B", "ok": True}]}
    assert phones.installs == BOTH


def test_one_phone_with_device_works_as_before(phones):
    assert ok("install_apk", {"device": "SERIAL_B", **APK}) == {"ok": True, "apk": "app-debug.apk", "reinstall": True}
    assert phones.installs == ["SERIAL_B"]


@pytest.mark.parametrize("problem,error", [
    ("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]", "install_failed"),
    (subprocess.TimeoutExpired("x", 120), "adb_timeout"),
    (OSError("x"), "adb_launch_failed"),
])
def test_one_failure_is_reported_and_does_not_stop_the_others(phones, problem, error):
    phones.fail["SERIAL_A"] = problem
    result = err("install_apk", {"devices": BOTH, **APK})
    assert result["error"] == "install_failed" and result["ok"] is False and result["failure"]
    first, second = result["results"]
    assert (first["device"], first["ok"], first["error"]) == ("SERIAL_A", False, error) and first["message"]
    assert second == {"device": "SERIAL_B", "ok": True}
    assert phones.installs == BOTH and "1 of 2" in result["message"]


@pytest.mark.parametrize("args,wrong", [
    ({"device": "SERIAL_A", "devices": BOTH}, ["device", "devices"]),
    ({"devices": []}, ["devices"]),
    ({"devices": [f"S{i}" for i in range(9)]}, ["devices"]),
    ({"devices": ["SERIAL_A", "SERIAL_A"]}, ["devices"]),
    ({"devices": ["SERIAL_A", 5]}, ["devices"]),
    ({"devices": "SERIAL_A"}, ["devices"]),
])
def test_bad_device_lists_are_refused_before_any_command(phones, args, wrong):
    result = err("install_apk", {**args, **APK})
    assert result["error"] == "invalid_params" and result["invalid_arguments"] == wrong and phones.calls == []


def test_naming_no_phone_still_needs_a_device(phones):
    assert err("install_apk", APK)["error"] == "need_device" and phones.installs == []


def test_a_missing_or_unready_phone_stops_everything_before_the_first_install(phones):
    assert err("install_apk", {"devices": ["SERIAL_A", "SERIAL_X"], **APK})["error"] == "unknown_device"
    phones.listing = TWO_READY.replace("SERIAL_B\tdevice", "SERIAL_B\tunauthorized")
    assert err("install_apk", {"devices": BOTH, **APK})["error"] == "no_device"
    assert phones.installs == []


def test_one_phone_under_two_names_is_refused(phones):
    phones.listing = (
        "List of devices attached\nSERIAL0001\tdevice usb:1-1 product:example model:Example_Phone device:example transport_id:1\n"
        "192.0.2.10:5555\tdevice product:example model:Example_Phone device:example transport_id:2\n")
    phones.on("getprop ro.serialno", "SERIAL0001\n")
    result = err("install_apk", {"devices": ["SERIAL0001", "192.0.2.10:5555"], **APK})
    assert result["error"] == "invalid_params" and result["invalid_arguments"] == ["devices"] and phones.installs == []


def test_every_entry_must_be_allowed_by_the_session(phones):
    policy = AccessPolicy(allowed_devices=("SERIAL_A",))
    # The advertised schema already restricts the values; the policy refuses them as well.
    result = err("install_apk", {"devices": BOTH, **APK}, policy)
    assert result["error"] == "access_denied" and phones.calls == [] and "SERIAL_B" not in json.dumps(result)
    assert ok("install_apk", {"devices": ["SERIAL_A"], **APK}, policy)["ok"] is True


def test_all_leases_are_taken_before_the_first_install(phones, tmp_path):
    other, mine = (mcp_leases.LeaseManager(tmp_path, holder_id=name) for name in "BA")
    assert other.acquire("SERIAL_B") is None
    result = dispatch_tool_call("install_apk", {"devices": BOTH, **APK}, leases=mine)
    payload = json.loads(result.content[-1].text)
    assert payload["error"] == "device_busy" and payload["device"] == "SERIAL_B" and phones.installs == []
    # The phone leased just before the refusal is free again: nothing was sent to it.
    assert mine.held_keys == frozenset() and other.acquire("SERIAL_A") is None


def test_a_refusal_keeps_a_lease_the_session_already_had(phones, tmp_path):
    other, mine = (mcp_leases.LeaseManager(tmp_path, holder_id=name) for name in "BA")
    assert mine.acquire("SERIAL_A") is None and other.acquire("SERIAL_B") is None
    assert dispatch_tool_call("install_apk", {"devices": BOTH, **APK}, leases=mine).is_error
    assert mine.held_keys == {"SERIAL_A"}


def test_the_lease_covers_every_install_and_stays_valid_for_other_sessions():
    longest = mcp_server.call_seconds("install_apk", {"devices": [f"S{i}" for i in range(tools.MAX_INSTALL_DEVICES)]})
    assert tools.MAX_INSTALL_DEVICES * tools.INSTALL_TIMEOUT_SECONDS < longest <= 1200


def test_the_schema_offers_both_and_requires_neither():
    def inputs(policy: AccessPolicy) -> dict[str, Any]:
        return next(t for t in get_mcp_tools(policy) if t.name == "install_apk").model_dump(by_alias=True)["inputSchema"]

    schema = inputs(AccessPolicy())
    assert schema["required"] == ["apk"] and schema["properties"]["devices"]["maxItems"] == 8
    restricted = inputs(AccessPolicy(allowed_devices=("A", "B")))
    assert restricted["properties"]["devices"]["items"]["enum"] == ["A", "B"] and "device" not in restricted["required"]
    assert "enum" not in inputs(AccessPolicy())["properties"]["devices"]["items"]  # the shared schema was not changed


# --- display -----------------------------------------------------------------------------------

DISPLAYS = "DISPLAY MANAGER (dumpsys display)\n\nLogical Displays: size=2\n  Display 0:\n    mDisplayId=0\n  Display 2:\n    mDisplayId=2\n"
ON_DISPLAY = [
    ("tap", {"x": 5, "y": 6}, "shell input -d 2 tap 5 6"),
    ("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4}, "shell input -d 2 swipe 1 2 3 4 300"),
    ("key", {"key": "BACK"}, "shell input -d 2 keyevent KEYCODE_BACK"),
    ("type", {"text": "a b's"}, None),
]


@pytest.fixture
def displays(phones) -> Phones:
    phones.on("dumpsys display", DISPLAYS)
    return phones


@pytest.mark.parametrize("name,args,expected", ON_DISPLAY, ids=[row[0] for row in ON_DISPLAY])
def test_input_goes_to_a_listed_display(displays, name, args, expected):
    assert ok(name, {"device": "SERIAL_A", **args, "display": 2})["ok"] is True
    sent = [c for c in displays.commands() if c.startswith("shell input")]
    assert len(sent) == 1 and (sent[0] == expected if expected else sent[0].startswith("shell input -d 2 text "))


@pytest.mark.parametrize("name,args,expected", ON_DISPLAY, ids=[row[0] for row in ON_DISPLAY])
def test_an_unknown_display_is_refused_with_the_known_ids(displays, name, args, expected):
    result = err(name, {"device": "SERIAL_A", **args, "display": 7})
    assert result["error"] == "unknown_display" and result["displays"] == [0, 2]
    assert result["failure"]["id"] in GUIDES and result["failure"]["retry"] == "with_changed_arguments"
    assert not [c for c in displays.commands() if c.startswith("shell input")]


def test_an_unreadable_display_list_refuses_the_input(displays):
    displays.on("dumpsys display", "", "error", 1)
    result = err("tap", {"device": "SERIAL_A", "x": 1, "y": 1, "display": 0})
    assert result["error"] == "unknown_display" and result["displays"] == []
    assert not [c for c in displays.commands() if c.startswith("shell input")]


def test_the_default_display_needs_no_listing(displays):
    ok("tap", {"device": "SERIAL_A", "x": 1, "y": 1})
    assert displays.commands() == ["shell input tap 1 1"]


def test_observing_after_input_on_another_display_says_what_is_shown(displays):
    displays.on("uiautomator", OK_AND_CANCEL)
    result = ok("tap", {"device": "SERIAL_A", "x": 1, "y": 1, "display": 2, "observe": "ui"})
    assert "display 2" in result["observe_note"] and result["ui"]["nodes"]
    assert "observe_note" not in ok("tap", {"device": "SERIAL_A", "x": 1, "y": 1, "display": 0, "observe": "ui"})
