"""`install_apk` names other connected phones that have the same app. No phone is involved."""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_native_check import manifest

from adapt_adb.mcp import install_hint
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.mcp.access import AccessPolicy
from adapt_adb.mcp.server import dispatch_tool_call

LIST = "List of devices attached\n"


@pytest.fixture
def phones(monkeypatch, tmp_path):
    apk = tmp_path / "app.apk"
    with zipfile.ZipFile(apk, "w") as archive:
        archive.writestr("AndroidManifest.xml", manifest("com.example.app"))
    state = {"apk": str(apk), "devices": ["PHONE_A", "PHONE_B", "PHONE_C"], "offline": [], "have": {"PHONE_A", "PHONE_B"},
             "install": 0, "slow": set(), "calls": []}

    def run(argv, **_):
        state["calls"].append([str(part) for part in argv[1:]])
        if "devices" in argv:
            rows = [f"{name}\tdevice" for name in state["devices"]] + [f"{name}\toffline" for name in state["offline"]]
            return subprocess.CompletedProcess(argv, 0, LIST + "\n".join(rows) + "\n", "")
        if "path" in argv:
            serial = argv[argv.index("-s") + 1]
            if serial in state["slow"]:
                raise subprocess.TimeoutExpired(argv, 5)
            there = serial in state["have"]
            return subprocess.CompletedProcess(argv, 0 if there else 1, "package:/data/app/base.apk\n" if there else "", "")
        if "install" in argv:
            return subprocess.CompletedProcess(argv, state["install"], "Success\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(mcp_tools, "resolve_adb", lambda: Path("/mock/adb"))
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("adapt_adb.doctor.preflight_adb_server", lambda *a, **k: None)
    return state


def install(state, policy=None, **args):
    result = dispatch_tool_call("install_apk", {"apk": state["apk"], "device": "PHONE_A", **args}, policy=policy)
    return json.loads(result.content[0].text)


def asked(state):
    return [call[1] for call in state["calls"] if "path" in call]


def test_names_only_other_ready_phones_with_the_app(phones):
    phones["offline"] = ["PHONE_D"]
    phones["have"].add("PHONE_D")
    answer = install(phones)
    assert answer["ok"] is True and answer["also_installed_on"] == ["PHONE_B"] and answer["hint"] == install_hint.HINT
    assert asked(phones) == ["PHONE_B", "PHONE_C"]


def test_no_hint_when_no_other_phone_has_it(phones):
    phones["have"] = {"PHONE_A"}
    assert "hint" not in install(phones) and "also_installed_on" not in install(phones)


def test_one_phone_under_two_names_is_not_another_phone(phones):
    phones["devices"] = ["PHONE_A", "adb-PHONE_A-abcdef._adb-tls-connect._tcp"]
    assert "hint" not in install(phones) and asked(phones) == []


def test_a_silent_phone_costs_only_its_own_answer(phones):
    phones["slow"], phones["have"] = {"PHONE_B"}, {"PHONE_B", "PHONE_C"}
    assert install(phones)["also_installed_on"] == ["PHONE_C"]


def test_a_failed_install_and_an_unreadable_apk_ask_no_phone(phones, tmp_path):
    phones["install"] = 1
    assert install(phones)["error"] == "install_failed"
    phones["install"] = 0
    broken = tmp_path / "broken.apk"
    broken.write_bytes(b"no zip")
    assert install(phones, apk=str(broken))["ok"] is True
    assert asked(phones) == []


def test_a_session_for_one_phone_never_hears_about_others(phones):
    answer = install(phones, policy=AccessPolicy(allowed_devices=("PHONE_A",)))
    assert answer["ok"] is True and "also_installed_on" not in answer and asked(phones) == []
