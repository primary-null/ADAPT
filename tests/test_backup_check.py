"""Backup and restore against made-up Android responses, without ADB."""

import json
import subprocess
from contextlib import nullcontext
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import backup_check
from adapt_adb.cli import app

PKG = "com.example.app"
LOCAL = backup_check.LOCAL
ORIGINAL = "com.example.backup/.Transport"
LIST = "bmgr list transports"
SELECT_LOCAL = f"bmgr transport {LOCAL}"
SELECT_ORIGINAL = f"bmgr transport {ORIGINAL}"
BACKUP = f"bmgr backupnow {PKG}"
STOP = f"am force-stop --user 0 {PKG}"
CLEAR = f"pm clear --user 0 {PKG}"
RESTORE = f"bmgr restore 1 {PKG}"
WIPE = f"bmgr wipe {LOCAL} {PKG}"
CONFIRM = ("--yes", "--erase-app-data")
FLAGS = f"Packages:\n  Package [{PKG}] (123abc):\n    flags=[ DEBUGGABLE ALLOW_BACKUP ]\n    pkgFlags=[ DEBUGGABLE ALLOW_BACKUP ]"


class Phone:
    serial = "SERIAL"
    adb = Path("adb")

    def __init__(self, flow):
        self.flow = flow
        self.calls = []
        self.changes = []
        self.active = ORIGINAL
        self.answers = {"am get-current-user": "0", "getprop ro.serialno": "SERIAL", "getprop ro.build.fingerprint": "example/build",
                        f"pm list packages -U --user 0 {PKG}": f"package:{PKG} uid:10123", f"pm list packages -3 --user 0 {PKG}": f"package:{PKG}",
                        f"dumpsys package {PKG}": FLAGS, "bmgr enabled": "Backup Manager currently enabled"}
        self.results = {BACKUP: f"Package {PKG} with result: Success\nBackup finished with result: Success", STOP: "", CLEAR: "Success",
                        RESTORE: f"onUpdate: 1 = {PKG}\nrestoreFinished: 0\ndone", WIPE: f"Wiped backup data for {PKG} on {LOCAL}"}
        self.flow_status = "passed"
        self.first_flow = "passed"

    def query(self, args):
        assert args[0] == "shell"
        command = " ".join(args[1:])
        self.calls.append(command)
        if command == LIST and command not in self.answers:
            other = LOCAL if self.active == ORIGINAL else ORIGINAL
            return {"status": "observed", "text": f"  {other}\n * {self.active}"}
        answer = self.answers[command]
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer}

    def run(self, argv, **kwargs):
        assert argv[:4] == [str(self.adb), "-s", self.serial, "shell"]
        assert kwargs["timeout"] > 10
        command = " ".join(argv[4:])
        self.calls.append(command)
        self.changes.append(command)
        if command in {SELECT_LOCAL, SELECT_ORIGINAL} and command not in self.results:
            old, self.active = self.active, argv[-1]
            answer = f"Selected transport {self.active} (formerly {old})"
        else:
            answer = self.results[command]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, tuple):
            return subprocess.CompletedProcess(argv, answer[0], answer[1], answer[2])
        return subprocess.CompletedProcess(argv, 0, answer, "")

    def run_flow(self, adb, serial, package, steps):
        assert (adb, serial, package) == (self.adb, self.serial, PKG)
        assert steps[0]["tool"] == "app_launch"
        self.calls.append("flow")
        return {"status": self.first_flow if self.calls.count("flow") == 1 else self.flow_status}

    def invoke(self, *extra, json_output=True):
        return CliRunner().invoke(app, ["app", "backup-check", "-s", self.serial, "--package", PKG, "--flow", str(self.flow),
                                        *(["--json"] if json_output else []), *extra])


@pytest.fixture
def phone(monkeypatch, tmp_path):
    flow = tmp_path / "backup.flow.json"
    flow.write_text(json.dumps({"schema": "adapt.flow/1", "name": "Restore", "package": PKG,
                                "steps": [{"tool": "app_launch", "args": {"package": PKG}}]}), encoding="utf-8")
    phone = Phone(flow)
    monkeypatch.setattr(backup_check.dev, "Session", lambda serial: phone)
    monkeypatch.setattr(backup_check.trial_run, "reserve", lambda identity, **kwargs: nullcontext())
    monkeypatch.setattr(backup_check.subprocess, "run", phone.run)
    monkeypatch.setattr(backup_check.rapid, "_run_once", phone.run_flow)
    return phone


def test_preview_and_each_single_confirmation_never_open_session(phone, monkeypatch):
    def no_session(*_):
        pytest.fail("preview contacted a phone")

    monkeypatch.setattr(backup_check.dev, "Session", no_session)
    preview = phone.invoke(json_output=False)
    assert preview.exit_code == 0
    assert preview.stdout.splitlines()[0] == "This test erases the app's data. It backs up and restores only this app."
    for flag in CONFIRM:
        result = phone.invoke(flag)
        assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "refused"
        assert json.loads(result.stdout)["mutations"] == []
    assert phone.changes == []


def test_checks_backup_then_erases_restores_flows_and_cleans_up(phone):
    result = phone.invoke(*CONFIRM)
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["status"] == "passed"
    assert report["clear"] == "erased" and report["restore"] == "restored"
    assert report["cleanup"] == {"wipe": "accepted", "transport": "restored"}
    assert phone.calls[-13:] == [LIST, "flow", SELECT_LOCAL, LIST, BACKUP, LIST, STOP, CLEAR, RESTORE, "flow", WIPE, SELECT_ORIGINAL, LIST]
    assert phone.active == ORIGINAL


def test_a_flow_that_fails_before_the_backup_changes_nothing(phone):
    phone.first_flow = "failed"
    result = phone.invoke(*CONFIRM)
    assert result.exit_code == 2 and "erased nothing" in json.loads(result.stdout)["summary"] and phone.changes == []


@pytest.mark.parametrize(("command", "answer"), [
    ("am get-current-user", "10"),
    (f"pm list packages -U --user 0 {PKG}", ""),
    (f"pm list packages -3 --user 0 {PKG}", f"package:{PKG}.different"),
    (f"dumpsys package {PKG}", FLAGS.replace("DEBUGGABLE ", "")),
    (f"dumpsys package {PKG}", FLAGS.replace("ALLOW_BACKUP ", "", 1)),
    (f"dumpsys package {PKG}", "    flags=[ DEBUGGABLE ALLOW_BACKUP ]"),
    ("bmgr enabled", "Backup Manager currently disabled"),
    ("bmgr enabled", "Someone said backup is enabled"),
    (LIST, f"* {ORIGINAL}\n* {LOCAL}"),
    (LIST, f"* {ORIGINAL};bad"),
])
def test_unconfirmed_requirements_refuse_before_any_write(phone, command, answer):
    phone.answers[command] = answer
    result = phone.invoke(*CONFIRM)
    assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "refused"
    assert phone.changes == []


@pytest.mark.parametrize(("answer", "why"), [
    (f"Package {PKG} with result: \x1b[31mBackup is not allowed\x1b[0m\nBackup finished with result: Success", "Backup is not allowed"),
    ("Backup finished with result: Success", "exact app"),
    (f"Package {PKG}.other with result: Success\nBackup finished with result: Success", "exact app"),
    ((1, "", "Transport rejected package com.example.app"), "Transport rejected package"),
    (f"Package {PKG} with result: Success\nBackup finished with result: Transport error", "Transport error"),
])
def test_failed_or_unknown_backup_never_clears_data(phone, answer, why):
    phone.results[BACKUP] = answer
    result = phone.invoke(*CONFIRM)
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["status"] == "backup_refused"
    assert why in report["summary"] and "\x1b" not in report["summary"]
    assert phone.changes == [SELECT_LOCAL, BACKUP, WIPE, SELECT_ORIGINAL]


def test_clear_reply_must_be_exact_and_uncertain_clear_still_restores(phone):
    phone.results[CLEAR] = "Unexpected success message"
    result = phone.invoke(*CONFIRM)
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["status"] == "failed"
    assert report["clear"] == "unknown" and report["restore"] == "restored"
    assert phone.changes[-4:] == [CLEAR, RESTORE, WIPE, SELECT_ORIGINAL]


def test_unconfirmed_local_transport_never_backs_up_or_erases(phone):
    phone.results[SELECT_LOCAL] = f"Selected transport {LOCAL} (formerly {ORIGINAL})"
    result = phone.invoke(*CONFIRM)
    assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "refused"
    assert phone.changes == [SELECT_LOCAL, SELECT_ORIGINAL]


def test_flow_can_fail_after_restore(phone):
    phone.flow_status = "failed"
    result = phone.invoke(*CONFIRM)
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["status"] == "failed" and report["restore"] == "restored"
    assert report["cleanup"]["transport"] == "restored"


@pytest.mark.parametrize("answer", ["restoreFinished: -1\ndone", "restoreFinished: 0\nrestoreFinished: 7\ndone", "restored ok"])
def test_unconfirmed_restore_after_clear_reports_data_loss(phone, answer):
    phone.results[RESTORE] = answer
    result = phone.invoke(*CONFIRM)
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["status"] == "data_lost"
    assert "data was erased" in report["summary"]
    assert phone.calls.count("flow") == 1 and phone.changes[-3:] == [RESTORE, WIPE, SELECT_ORIGINAL]


def test_cancelling_during_clear_still_restores_before_cleanup(phone):
    phone.results[CLEAR] = KeyboardInterrupt()
    result = phone.invoke(*CONFIRM)
    report = json.loads(result.stdout)
    assert result.exit_code == 130 and report["restore"] == "restored"
    assert phone.changes[-4:] == [CLEAR, RESTORE, WIPE, SELECT_ORIGINAL] and phone.calls.count("flow") == 1


def test_unrestored_transport_reports_exact_recovery_even_after_wipe_error(phone):
    phone.results[WIPE] = RuntimeError("Wipe unexpectedly failed")
    phone.results[SELECT_ORIGINAL] = "Selected transport but stayed on the local transport"
    result = phone.invoke(*CONFIRM)
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["status"] == "transport_not_restored"
    assert report["cleanup"] == {"wipe": "unconfirmed", "transport": "unconfirmed"}
    assert phone.changes.count(SELECT_ORIGINAL) == 3
    assert all(word in report["recovery_command"] for word in ("adb", "SERIAL", "bmgr", "transport", ORIGINAL))


def test_backup_changes_reject_other_shapes(phone):
    for args in [("bmgr", "enable", "true"), ("pm", "clear", "--user", "10", PKG), ("bmgr", "restore", "1"),
                 ("bmgr", "backupnow", "--all"), ("bmgr", "transport", "com.example.other/.Transport")]:
        with pytest.raises(backup_check.dev.DevelopmentError):
            backup_check._change(phone, PKG, ORIGINAL, *args)
    assert phone.changes == []
