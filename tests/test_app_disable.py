"""Exercise disabling and restoring against a synthetic Android user."""

import hashlib
import json

import pytest
from typer.testing import CliRunner

from adapt_adb import app_disable
from adapt_adb.cli import app

PACKAGE = "com.example.app"
SECOND = "com.example.other"
HOME = "cmd package resolve-activity --brief --user 10 -a android.intent.action.MAIN -c android.intent.category.HOME"
KEYBOARD = "settings --user 10 get secure default_input_method"
DIALER = "cmd role get-role-holders --user 10 android.app.role.DIALER"
SMS = "cmd role get-role-holders --user 10 android.app.role.SMS"
ACCESS = "settings --user 10 get secure enabled_accessibility_services"


class Phone:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.calls = []
        self.writes = []
        self.states = {PACKAGE: 0, SECOND: 1}
        self.original = self.states.copy()
        self.overrides = {}
        self.write_answers = {}
        self.answers = {
            "am get-current-user": "10", "getprop ro.serialno": "HARDWARESERIAL",
            HOME: "priority=0\ncom.example.home/.Home", KEYBOARD: "com.example.ime/.Keyboard",
            DIALER: "com.example.dialer", SMS: "", ACCESS: "null",
        }

    def query(self, args):
        assert args[0] == "shell"
        call = " ".join(args[1:])
        self.calls.append(call)
        if call in self.overrides:
            answer = self.overrides[call]
        elif call in self.answers:
            answer = self.answers[call]
        elif args[1:3] == ["dumpsys", "package"]:
            package = args[-1]
            answer = (f"Packages:\n  Package [{package}] (abc):\n    User 0: installed=true enabled=4\n"
                      f"    User 10: installed=true enabled={self.states[package]}\n"
                      f"Hidden system packages:\n  Package [{package}] (def):\n    User 10: installed=true enabled=4")
        elif args[1:4] == ["pm", "list", "packages"]:
            flag, package = args[4], args[-1]
            assert args[5:7] == ["--user", "10"]
            listed = flag == "-s" or (self.states[package] <= 1) == (flag == "-e")
            answer = f"package:{package}" if listed else ""
        else:
            assert args[1] == "pm" and args[3:5] == ["--user", "10"]
            action, package = args[2], args[-1]
            assert json.loads(self.snapshot.read_text())["packages"][0]["original"] == self.original[PACKAGE]
            self.writes.append((action, package))
            state, label = {"disable-user": (3, "disabled-user"), "enable": (1, "enabled"), "default-state": (0, "default")}[action]
            state, answer = self.write_answers.get((action, package), (state, f"Package {package} new state: {label}"))
            if state is not None:
                self.states[package] = state
            if answer is KeyboardInterrupt:
                raise KeyboardInterrupt
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer}


@pytest.fixture
def phone(monkeypatch, tmp_path):
    fake = Phone(tmp_path / "snapshot.json")
    monkeypatch.setattr(app_disable.dev, "Session", lambda serial: fake)
    return fake


def run(phone, command, *args):
    result = CliRunner().invoke(app, ["app", command, "-s", "SERIAL", "--snapshot", str(phone.snapshot), "--json", *args])
    return result.exit_code, json.loads(result.stdout)


def disable(phone, *args):
    return run(phone, "disable", "--package", PACKAGE, "--package", SECOND, *args)


def test_preview_and_round_trip(phone):
    code, report = disable(phone)
    assert code == 0 and report["status"] == "preview"
    assert [row["original"] for row in report["packages"]] == [0, 1]
    assert not phone.writes and not phone.snapshot.exists()
    code, report = disable(phone, "--yes")
    assert code == 0 and report["status"] == "disabled"
    saved = json.loads(phone.snapshot.read_text())
    assert saved["serial_sha256"] == hashlib.sha256(b"HARDWARESERIAL").hexdigest()
    assert "HARDWARESERIAL" not in phone.snapshot.read_text()
    assert saved["android_user"] == 10
    assert phone.states == {PACKAGE: 3, SECOND: 3}
    assert run(phone, "restore-disabled")[1]["status"] == "preview"
    assert phone.writes == [("disable-user", PACKAGE), ("disable-user", SECOND)]
    assert run(phone, "restore-disabled", "--yes")[1]["status"] == "restored"
    assert phone.writes[-2:] == [("default-state", PACKAGE), ("enable", SECOND)]
    assert phone.states == phone.original
    assert run(phone, "restore-disabled", "--yes")[1]["status"] == "conflict"
    assert len(phone.writes) == 4


@pytest.mark.parametrize(("command", "answer"), [
    (HOME, f"priority=0\n{PACKAGE}/.Home"), (KEYBOARD, f"{PACKAGE}/.Keyboard"),
    (DIALER, f"com.example.dialer;{PACKAGE}"), (SMS, PACKAGE),
    (ACCESS, f"com.example.a11y/.Service:{PACKAGE}/.Service"),
    (DIALER, "Unknown command: get-role-holders"), (KEYBOARD, "null"),
    (ACCESS, "impossible format"), (SMS, {"status": "denied", "text": None}),
    (f"pm list packages -s --user 10 {PACKAGE}", f"package:{PACKAGE}.extra"),
    (f"dumpsys package {PACKAGE}", f"Packages:\n  Package [{SECOND}] (abc):\n    User 10: enabled=0"),
    (f"dumpsys package {PACKAGE}", f"Packages:\n  Package [{PACKAGE}] (abc):\n    User 10: enabled=7"),
])
def test_refusals_are_all_or_nothing(phone, command, answer):
    phone.overrides[command] = answer
    code, report = disable(phone, "--yes")
    assert code == 2 and report["status"] == "refused"
    assert report["packages"][0]["allowed"] is False
    assert not phone.snapshot.exists() and not phone.writes


@pytest.mark.parametrize("state", [2, 3, 4])
def test_original_disabled_states_are_refused(phone, state):
    phone.states[PACKAGE] = state
    assert disable(phone, "--yes")[1]["packages"][0]["reason"] == "This app is already off."
    assert not phone.writes


@pytest.mark.parametrize("package", ["android", "com.android.settings", "com.android.providers.media",
                                    "com.samsung.android.knox.example"])
def test_protected_apps_are_refused_offline(phone, package):
    code, report = run(phone, "disable", "--package", package, "--yes")
    assert code == 2 and report["packages"][0]["reason"] == "This app is protected."
    assert not phone.calls


@pytest.mark.parametrize(("answer", "exit_code"), [("unexpected", 1), (KeyboardInterrupt, 130)])
def test_failed_or_interrupted_write_rolls_back_in_reverse(phone, answer, exit_code):
    phone.write_answers["disable-user", SECOND] = (3, answer)
    code, report = disable(phone, "--yes")
    assert code == exit_code and report["status"] == "failed_restored"
    assert phone.writes == [("disable-user", PACKAGE), ("disable-user", SECOND), ("enable", SECOND), ("default-state", PACKAGE)]
    assert phone.states == phone.original


def test_failed_rollback_lists_remaining_changes(phone):
    phone.write_answers["disable-user", SECOND] = (None, "unexpected")
    phone.write_answers["default-state", PACKAGE] = (None, {"status": "denied", "text": None})
    code, report = disable(phone, "--yes")
    assert code == 1 and report["status"] == "not_restored"
    assert report["remaining"] == [{"package": PACKAGE, "state": 3}]


def test_restore_skips_conflict_and_checks_phone_and_user(phone):
    assert disable(phone, "--yes")[0] == 0
    phone.answers["am get-current-user"] = "0"
    assert run(phone, "restore-disabled", "--yes")[1]["status"] == "refused"
    phone.answers["am get-current-user"] = "10"
    phone.answers["getprop ro.serialno"] = "OTHER"
    assert run(phone, "restore-disabled", "--yes")[1]["status"] == "refused"
    assert len(phone.writes) == 2
    phone.answers["getprop ro.serialno"] = "HARDWARESERIAL"
    phone.states[PACKAGE] = 4
    assert run(phone, "restore-disabled", "--yes")[1]["status"] == "conflict"
    assert phone.states == {PACKAGE: 4, SECOND: 1}
    assert phone.writes[-1:] == [("enable", SECOND)]


@pytest.mark.parametrize("alter", ["oversized", "duplicate_key", "bool", "protected", "extra"])
def test_invalid_snapshot_refused_before_opening_session(phone, alter):
    assert disable(phone, "--yes")[0] == 0
    raw = phone.snapshot.read_text()
    changed = {
        "oversized": raw + " " * (64 * 1024), "duplicate_key": raw.replace('"original": 0', '"original": 0, "original": 1'),
        "bool": raw.replace('"original": 0', '"original": false'), "protected": raw.replace(PACKAGE, "com.android.phone"),
        "extra": raw.replace('"original": 0', '"original": 0, "extra": 1'),
    }[alter]
    phone.snapshot.write_text(changed)
    phone.calls.clear()
    assert run(phone, "restore-disabled", "--yes")[1]["status"] == "refused"
    assert not phone.calls


def test_snapshot_cannot_be_overwritten(phone):
    phone.snapshot.write_text("existing file")
    assert disable(phone, "--yes")[1]["status"] == "refused"
    assert phone.snapshot.read_text() == "existing file"
    assert not phone.calls


def test_aosp_one_space_deeper_user_fields(phone):
    phone.overrides[f"dumpsys package {PACKAGE}"] = (
        f"Packages:\n Package [{PACKAGE}] (abc):\n  User 0: installed=true enabled=3\n"
        "  User 10: installed=true enabled=0\n   User 10: enabled=3"
    )
    code, report = disable(phone)
    assert code == 0 and report["packages"][0]["original"] == 0
