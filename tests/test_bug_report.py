"""`adapt logs bug-report` and `bug-summary`, on small made-up bug reports."""

import json
import subprocess
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import bug_report
from adapt_adb.cli import app

MAIN = "bugreport-example-2026-12-20-10-00-00.txt"
TEXT = """========================================================
== dumpstate: 2026-12-20 10:00:00
========================================================

Build: EXAMPLE.1
Android SDK version: 37
Uptime: up 0 weeks, 1 day, 2 hours, 3 minutes,  load average: 1.0, 1.0, 1.0
------ SYSTEM PROPERTIES (getprop) ------
[persist.sys.boot.reason.history]: [shutdown,battery,1641038405
kernel_panic,1797000000
reboot,ota,1796000000]
[persist.sys.locale]: [en-US]
DUMP OF SERVICE activity:
ACTIVITY MANAGER PROCESS EXIT INFO (dumpsys activity exit-info)
Last Timestamp of Persistence Into Persistent Storage: 2026-12-20 09:00:00.000
  package: com.example.app
    Historical Process Exit for uid=10123
        ApplicationExitInfo #0:
          timestamp=2026-12-19 08:00:00.111 pid=1 realUid=10123 packageUid=10123 definingUid=10123 user=0
          process=com.example.app reason=4 (APP CRASH(EXCEPTION)) subreason=0 (UNKNOWN) status=0
        ApplicationExitInfo #1:
          timestamp=2026-12-18 08:00:00.111 pid=1 realUid=10123 packageUid=10123 definingUid=10123 user=0
          process=com.example.app reason=4 (APP CRASH(EXCEPTION)) subreason=0 (UNKNOWN) status=0
        ApplicationExitInfo #2:
          timestamp=2026-12-19 09:00:00.111 pid=1 realUid=10123 packageUid=10123 definingUid=10123 user=0
          process=com.example.app reason=10 (USER REQUESTED) subreason=0 (UNKNOWN) status=0
        ApplicationExitInfo #3:
          timestamp=2026-12-20 09:00:00.111 pid=1 realUid=10123 packageUid=10123 definingUid=10123 user=0
          process=com.example.idle reason=9 (EXCESSIVE RESOURCE USAGE) subreason=0 (UNKNOWN) status=0
DUMP OF SERVICE batterystats:
Statistics since last charge:
  Estimated battery capacity: 5000 mAh
  Time on battery: 2h 3m 4s 500ms (100.0%) realtime, 1h 0m 0s 0ms (50.0%) uptime
  Discharge: 700 mAh
  Estimated power use (mAh):
  UID u0a123: 450 fg: 11.0 (6m 3s 515ms)
      (on battery, screen on) screen=6.25
  UID 1000: 60.5
  UID u0a999: 5.0
  UID u0a124: 0.1
DUMP OF SERVICE dropbox:
2026-12-17 10:00:00 system_server_watchdog (compressed text, 10 bytes)
2026-12-17 10:00:00 data_app_wtf (text, 10 bytes)
DUMP OF SERVICE package:
  Package [com.example.app] (abc):
    appId=10123
  Package [com.example.other] (abd):
    appId=10124
------ END ------
"""
TOMBSTONE = "*** ***\nTimestamp: 2026-12-16 08:52:41.950394046-0600\nCmdline: com.example.native\nsignal 11 (SIGSEGV)\n"


def archive(path: Path, text: str = TEXT, **files: str) -> Path:
    with zipfile.ZipFile(path, "w") as out:
        out.writestr("main_entry.txt", MAIN)
        out.writestr(MAIN, text)
        out.writestr("FS/data/tombstones/tombstone_00", TOMBSTONE)
        for name, content in files.items():
            out.writestr(name, content)
    return path


def test_summary_finds_crashes_restarts_and_battery_use(tmp_path):
    report = bug_report.summarise(archive(tmp_path / "report.zip"))
    events = {(row["kind"], row["app"]): (row["count"], row["last"]) for row in report["events"]}
    assert events == {("crash", "com.example.app"): (2, "2026-12-19 08:00:00"), ("system_freeze", None): (1, "2026-12-17 10:00:00"),
                      ("native_crash", "com.example.native"): (1, "2026-12-16 08:52:41"),
                      ("used_too_much", "com.example.idle"): (1, "2026-12-20 09:00:00")}
    assert report["events"][-1]["kind"] == "used_too_much"
    assert [(row["reason"], row["unexpected"], bool(row["at_utc"])) for row in report["starts"]] == [
        ("shutdown,battery", True, False), ("kernel_panic", True, True), ("reboot,ota", False, True)]
    assert report["battery"] == {"time_on_battery": "2h 3m 4s", "discharge_mah": 700, "capacity_mah": 5000, "top": [
        {"app": "com.example.app", "mah": 450.0}, {"app": "Android system", "mah": 60.5}, {"app": "unknown app (ID 10999)", "mah": 5.0}]}
    assert "3 app crashes, no app freezes, 1 problem in Android itself and 2 unexpected restarts" in report["summary"]


def test_a_quiet_report_says_so_and_an_unknown_layout_invents_nothing(tmp_path):
    path = tmp_path / "quiet.zip"
    with zipfile.ZipFile(path, "w") as out:
        out.writestr("main_entry.txt", MAIN)
        out.writestr(MAIN, "something new\n" + "x" * 20_000 + "\n")
    report = bug_report.summarise(path)
    assert report["events"] == [] and report["starts"] == [] and report["build"] is None
    assert "no crash" in report["summary"]


@pytest.mark.parametrize("content", [b"not a zip", None])
def test_other_files_are_refused(tmp_path, content):
    path = tmp_path / "other.zip"
    if content is None:
        with zipfile.ZipFile(path, "w") as out:
            out.writestr("main_entry.txt", "../../secret.txt")
    else:
        path.write_bytes(content)
    result = CliRunner().invoke(app, ["logs", "bug-summary", str(path), "--json"])
    assert result.exit_code == 2 and json.loads(result.stdout)["failure"]["id"] == "logs.bug_report_unreadable"


@pytest.fixture
def phone(monkeypatch):
    calls = []

    class Session:
        def __init__(self, serial):
            pass

        def query(self, args):
            return {"status": "observed", "text": "device"}

    def run(argv, **kwargs):
        calls.append(argv)
        archive(Path(argv[-1]))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(bug_report.dev, "Session", Session)
    monkeypatch.setattr(bug_report, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(bug_report.subprocess, "run", run)
    return calls


def test_capture_saves_a_new_file_and_leaves_nothing_else(phone, tmp_path):
    target = tmp_path / "new.zip"
    result = CliRunner().invoke(app, ["logs", "bug-report", "-s", "SERIAL", "--save", str(target), "--json"])
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["size_bytes"] == target.stat().st_size
    assert [item.name for item in tmp_path.iterdir()] == ["new.zip"]
    assert phone[0][1:4] == ["-s", "SERIAL", "bugreport"]


def test_capture_never_replaces_a_file_and_asks_nothing_of_the_phone_then(phone, tmp_path):
    target = tmp_path / "kept.zip"
    target.write_text("mine")
    for path in (target, tmp_path / "wrong.txt", tmp_path / "missing" / "a.zip"):
        assert CliRunner().invoke(app, ["logs", "bug-report", "-s", "SERIAL", "--save", str(path)]).exit_code == 2
    assert target.read_text() == "mine" and not phone
