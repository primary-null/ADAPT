"""`adapt app compat`, offline: one change, one app, and no override left behind.

The fake phone follows AOSP's CompatChange and OverrideValidatorImpl, and answers with CRLF.
"""

from __future__ import annotations

import json
import re
import signal
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import (
    app_compat,
    app_evidence,
    dev_entries,
    dev_options,
    dev_profiles,
    failure_guide,
    rapid,
)
from adapt_adb import development as dev_app
from adapt_adb.dev_entries import CompatChange, parse_compat_changes
from adapt_adb.dev_options import DevOptionsError
from tests.fake_device import PKG, FakeDevice

SERIAL = "SERIAL1"
OTHER = "com.private.bank"
WAITING, NEXT, NOW_ON, OFF, LOGGED, FLAGGED, UNNAMED, NEWER, ODD = 1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008, 1009
LINES = {
    WAITING: "name=EXAMPLE_LINKS; enableSinceTargetSdk=37{}",
    NEXT: "name=EXAMPLE_LINKS; enableSinceTargetSdk=38{}",  # two changes may share a name
    NOW_ON: "name=EXAMPLE_OLD; enableSinceTargetSdk=36{}",
    OFF: "name=EXAMPLE_FORCED; disabled{}; overridable",
    LOGGED: "name=EXAMPLE_LOGGED; loggingOnly{}",
    FLAGGED: "name=EXAMPLE_FLAGGED; enableSinceTargetSdk=37{}; enableIfFlag=com.example.flag; disabledByFlag",
    UNNAMED: "enableSinceTargetSdk=37; noLogging{}",
    NEWER: "name=EXAMPLE_FAR; enableSinceTargetSdk=10000{}",
    ODD: "name=EXAMPLE_ODD; enableSinceTargetSdk=37; enableOnTuesdays=yes{}",
}


class Killed(BaseException):
    """The process ended here: nothing after this point runs."""


class Phone(FakeDevice):
    def __init__(self, sdk="37", codename="REL"):
        super().__init__(sdk=sdk)
        self.props["ro.build.version.codename"] = codename
        self.raw = {(WAITING, OTHER): "false", (OFF, OTHER): "[1,9,true]"}
        self.lines = dict(LINES)
        self.target, self.version, self.debuggable, self.system = 36, 1, True, False
        self.users = {0: True, 10: True, 12: True}
        self.closed = 0  # how often Android closed the app
        self.dump = lambda text: text
        self.old = False  # Android 11: one map, and it keeps overrides of apps that are gone

    @property
    def installed(self):
        return any(self.users.values())

    def _counts(self, change, package):
        if package == OTHER:
            return "true" if "true" in self.raw[change, package] else "false"
        if self.old:
            return self.raw[change, package]
        if not self.installed or not self.debuggable:
            return None
        value = self.raw[change, package]
        if value.startswith("["):
            first, last, on = value.strip("[]").split(",")
            return on if int(first) <= self.version <= int(last) else None
        return value

    def __call__(self, args, timeout):
        result = super().__call__(args, timeout)
        result.stdout = result.stdout.replace("\n", "\r\n")
        return result

    def _maps(self, change):
        packages = [package for number, package in self.raw if number == change]
        evaluated = {package: self._counts(change, package) for package in packages}
        shown = {"packageOverrides": {key: value for key, value in evaluated.items() if value},
                 "rawOverrides": {} if self.old else {package: self.raw[change, package] for package in packages}}
        return "".join(f"; {name}={{{', '.join(f'{key}={value}' for key, value in items.items())}}}" for name, items in shown.items() if items)

    def _dumpsys(self, args, body):
        if body == ["platform_compat"]:
            return self._ok(args, self.dump("\n".join(f"ChangeId({number}; {line.format(self._maps(number))})" for number, line in self.lines.items())))
        assert body == ["package", PKG]
        if not self.users:
            return self._ok(args, f"Unable to find package: {PKG}")
        flags = " ".join([*(["SYSTEM"] if self.system else []), *(["DEBUGGABLE"] if self.debuggable else []), "HAS_CODE"])
        users = "\n".join(f"    User {user}: ceDataInode=1 deDataInode=2 installed={str(on).lower()} hidden=false suspended=false"
                          for user, on in self.users.items())
        return self._ok(args, f"""Packages:
  Package [{PKG}] (1a2b3c):
    appId=10123
    versionCode={self.version} minSdk=31 targetSdk={self.target}
    versionName=1.0
    flags=[ {flags} ]
    privateFlags=[ PRIVATE_FLAG_ACTIVITIES_RESIZE_MODE_RESIZEABLE ]
    pkgFlags=[ {flags} ]
{users}
      User 99: installed=true
Queries:
  {OTHER}""")

    def _am(self, args, body):
        if body[0] != "compat":
            return super()._am(args, body)
        action, number, package = body[1], int(body[2]), body[3]
        assert (action, package) in {("enable", PKG), ("reset", PKG)}
        refused = None
        if not self.installed:
            refused = "the package does not exist" if self.old else None
        elif not self.debuggable:
            refused = "a non-debuggable app and user build."
        elif 0 < sum(int(sdk) + (word == "After") for word, sdk in re.findall(r"enable(Since|After)TargetSdk=(\d+)", self.lines[number])) <= self.target:
            refused = "because the app's targetSdk is above the change's targetSdk threshold"
        if refused and (action == "enable" or (number, package) in self.raw):
            return subprocess.CompletedProcess(args, 255, f"Cannot override a change on {refused}\n", "")
        if action not in self.ignore:
            if action == "enable":
                self.raw[number, package] = "true"
            else:
                self.raw.pop((number, package), None)
        self.closed += 1
        return self._ok(args, f"{action} {number}")

    def mine(self):
        return {number: value for (number, package), value in self.raw.items() if package == PKG}


class World:
    """The command on a fake phone. `seen` is the app's overrides at each launch, one per run."""

    def __init__(self, monkeypatch, folder: Path):
        self.monkeypatch, self.seen, self.snap = monkeypatch, [], folder / "run.json"
        self.fails, self.crash, self.boots = False, "none_found", 7
        self.on_run = {}  # number of the run, from 0 -> what happens in it
        self.file = folder / "save.flow.json"
        self.write_flow(["app_stop", "app_launch"])
        monkeypatch.setattr(dev_options, "resolve_adb", lambda: Path("adb"))
        monkeypatch.setattr(rapid, "call_step_tool", self.step)
        monkeypatch.setattr(rapid, "crash_report", lambda *a, since: {"kind": self.crash, "time": None, "exception_class": None})
        monkeypatch.setattr(rapid, "_boot_count", lambda adb, serial: self.boots)
        monkeypatch.setattr(rapid.dev, "validate_app", self.validate)
        self.use(Phone())

    def use(self, phone):
        self.dev = phone
        self.monkeypatch.setattr(dev_options, "_run_process", phone)

    def validate(self, _serial, _package):
        installed = self.dev.users.get(10, False)
        return {"status": "passed" if installed else "failed", "checks": [], "package_uid": 10123, "android_user": self.dev.user,
                "metadata": {"version_code": self.dev.version}}

    def write_flow(self, first, **extra):
        steps = [{"tool": tool, "args": {"package": PKG}} for tool in first]
        steps.append({"tool": "ui_tap_text", "label": "Save", "args": {"text": "Save"}})
        self.file.write_text(json.dumps({"schema": "adapt.flow/1", "name": "Form", "package": PKG, "steps": steps, **extra}), encoding="utf-8")

    def step(self, tool, _args):
        if tool == "log_mark":
            return {"mark": "01-02 03:04:05.678"}
        if tool == "app_launch":
            self.seen.append(self.dev.mine())
            self.on_run.get(len(self.seen) - 1, lambda: None)()
        elif tool == "ui_tap_text" and self.fails and len(self.seen) == 2:
            return {"error": "ui_no_match", "message": "No element matches.", "devices": []}
        return {"ok": True}

    def invoke(self, *args):
        result = CliRunner().invoke(dev_app.app_app, ["compat", "-s", SERIAL, "--package", PKG, *map(str, args)], catch_exceptions=True)
        shown = result.output + (self.snap.read_text(encoding="utf-8") if self.snap.is_file() else "")
        assert OTHER not in shown and "bank" not in shown  # another app's name never leaves the parser
        return result

    def report(self, *args):
        result = self.invoke(*args, "--json")
        report = json.loads(result.stdout)
        assert report["exit_code"] == result.exit_code
        return report

    def trial(self, change=WAITING, *extra):
        return self.report("--change", change, "--flow", self.file, "--snapshot", self.snap, "--yes", *extra)

    def text(self, change=WAITING, *extra):
        return self.invoke("--change", change, "--flow", self.file, "--snapshot", self.snap, *extra).stdout

    def restore(self, **options):
        return dev_options.restore_snapshot(SERIAL, self.snap, adb_path="adb", accept_uncertain=True, **options)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(dev_options, "preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(dev_options, "_LOCK_ROOT", tmp_path / "locks")
    for name in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "state"))
    monkeypatch.delenv("ADAPT_DEVICE_LEASES", raising=False)
    before = signal.getsignal(signal.SIGINT)
    yield
    assert signal.getsignal(signal.SIGINT) is before


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


# -- the phone's list -------------------------------------------------------


def one(line, package=PKG):
    found = parse_compat_changes(line, package)
    return next(iter(found.changes.values()), None)


@pytest.mark.parametrize("line, wanted", [
    ("ChangeId(5; name=A; enableSinceTargetSdk=35)", CompatChange(5, "A", 35)),
    ("ChangeId(5; name=A; enableAfterTargetSdk=34)", CompatChange(5, "A", 35)),
    ("ChangeId(5; enableAfterTargetSdk=0)", CompatChange(5, None, 1)),
    ("ChangeId(5)", CompatChange(5)),
    ("ChangeId(5; name=A; disabled; overridable)", CompatChange(5, "A", disabled=True)),
    ("ChangeId(5; name=A; loggingOnly)", CompatChange(5, "A", logging_only=True)),
    ("ChangeId(5; name=A; enableSinceTargetSdk=35; enableIfFlag=a.b; disabledByFlag)", CompatChange(5, "A", 35, flag_off=True)),
    ("ChangeId(5; name=A; enableSinceTargetSdk=-4)", CompatChange(5, "A", understood=False)),
    ("ChangeId(5; name=A; enableSinceTargetSdk=35; enableAfterTargetSdk=34)", CompatChange(5, "A", understood=False)),
    ("ChangeId(5; name=A; someday)", CompatChange(5, "A", understood=False)),
    (f"ChangeId(5; name=A; packageOverrides={{{OTHER}=true}}; rawOverrides={{{OTHER}=true}})", CompatChange(5, "A")),
    (f"ChangeId(5; packageOverrides={{{PKG}.debug=true, {PKG}=false}})", CompatChange(5, evaluated="false")),
    (f"ChangeId(5; rawOverrides={{{OTHER}=false, {PKG}=[-9223372036854775808,7,true]}})", CompatChange(5, raw="[-9223372036854775808,7,true]")),
])
def test_a_line_is_read_for_one_app(line, wanted):
    assert one(line) == wanted and one(line + "\r\n") == wanted


@pytest.mark.parametrize("line", [
    "ChangeId(5; name=A", "ChangeId(5; name=A; packageOverrides={com.exa", "ChangeId(x)", "ChangeId(99999999999999999999)", "No compat overrides.",
    f"ChangeId(5; name=A; disabled; packageOverrides={{{PKG}=true}}; packageOverrides={{}})",
    f"ChangeId(5; name=A{{{PKG}=true}})", "ChangeId(5; name=A\x1b[31m)", "ChangeId(5; name=$(id))", "ChangeId(5; name=A B)",
    f"ChangeId(5; packageOverrides={PKG}=true)", f"ChangeId(5; packageOverrides={{{PKG}=maybe}})", f"ChangeId(5; rawOverrides={{{PKG}=true, {PKG}=false}})",
])
def test_a_line_in_another_form_is_not_guessed(line):
    found = parse_compat_changes(line, PKG)
    assert found.changes == {} and found.unreadable == 1 and not found.complete


def test_a_repeated_or_half_readable_change_is_not_trusted():
    for second in ("ChangeId(5; name=A; disabled)", "ChangeId(5; name=A; oops="):
        found = parse_compat_changes(f"ChangeId(5; name=A)\n{second}\nChangeId(6; name=B)", PKG)
        assert list(found.changes) == [6] and found.unreadable == 2 and found.complete


@pytest.mark.parametrize("raw, evaluated, state", [
    (None, None, "none"), ("true", "true", "on"), (None, "true", "on"), ("true", None, "waiting"), ("false", "false", "other"),
    ("false", None, "other"), ("[1,5,true]", "true", "other"), ("[1,5,true]", None, "other"), ("true", "false", "other")])
def test_only_a_plain_true_counts_as_adapts_own(raw, evaluated, state):
    assert CompatChange(1, raw=raw, evaluated=evaluated).state == state


@pytest.mark.parametrize("since, app, platform, target, wanted", [
    (36, 36, 37, 37, "on"), (37, 36, 37, 37, "turns_on"), (38, 36, 37, 37, "later_target"), (10000, 36, 37, 37, "later_target"),
    (38, 36, 37, 38, "needs_newer_android"), (10000, 36, 37, 10000, "needs_newer_android"), (10000, 36, 10000, 10000, "turns_on"),
    (37, 37, 36, 38, "needs_newer_android"), (None, 36, 37, 37, "on"), (1, 36, 37, 37, "on"), (38, 34, 38, 38, "turns_on")])
def test_target_rules(since, app, platform, target, wanted):
    assert app_compat.place(CompatChange(1, since=since), app, platform, target) == wanted


def test_the_list_shows_what_waits_for_the_next_target(world):
    report = world.report()
    assert (report["status"], report["target_sdk"], report["compared_target"], report["debuggable"]) == ("observed", 36, 37, True)
    assert report["turns_on"] == [{"id": WAITING, "name": "EXAMPLE_LINKS", "on_from_target": 37}, {"id": UNNAMED, "name": None, "on_from_target": 37}]
    assert report["counts"] == {"turns_on": 2, "on": 1, "later_target": 2, "needs_newer_android": 0, "off_for_every_app": 1,
                                "held_back_by_android": 1, "logging_only": 1, "overridden": 0, "unknown": 1}
    assert report["overrides"] == [] and report["installed_for_users"] == 3 and world.dev.writes() == [] and not world.snap.exists()
    text = world.invoke().stdout
    assert "Turn on when your app targets 37: 2\n  1001 EXAMPLE_LINKS, on from target 37\n  1007 (no name), on from target 37" in text and "1 unknown" in text


def test_a_later_target_and_a_phone_that_is_too_old(world):
    report = world.report("--target", 38)
    assert [item["id"] for item in report["turns_on"]] == [WAITING, UNNAMED] and report["counts"]["needs_newer_android"] == 1
    assert "1 more belong to target 38 but need a newer Android" in world.invoke("--target", 38).stdout
    world.use(Phone(codename="Example"))  # an unfinished Android takes every target version
    assert [item["id"] for item in world.report("--target", 38)["turns_on"]] == [WAITING, UNNAMED, NEXT]


def test_the_list_shows_this_apps_overrides_only(world):
    world.dev.raw.update({(WAITING, PKG): "false", (OFF, PKG): "true", (UNNAMED, PKG): "[5,9,true]"})
    report = world.report()
    assert {item["id"]: (item["in_effect"], item["limited_to_versions"]) for item in report["overrides"]} == {
        WAITING: ("off", False), OFF: ("on", False), UNNAMED: ("none", True)}
    assert report["turns_on"] == [] and report["counts"]["overridden"] == 3
    assert "1007 (no name), on from target 37: not in effect now, only for some versions of your app" in world.invoke().stdout


def test_release_builds_and_system_apps_can_be_listed(world):
    world.dev.debuggable = False
    assert "Changes can be tried only on a debuggable build" in world.invoke().stdout
    world.dev.debuggable, world.dev.system = True, True
    assert world.report()["system_app"] and "To try one" not in world.invoke().stdout


@pytest.mark.parametrize("dump", [
    lambda text: "", lambda text: "Can't find service: platform_compat", lambda text: "No compat overrides.",
    lambda text: text[:-3], lambda text: "x" * dev_entries.MAX_READ_CHARS + "\n" + text])
def test_an_unusable_list_is_unknown_not_empty(world, dump):
    world.dev.dump = dump
    for report in (world.report(), world.trial()):
        assert (report["status"], report["exit_code"], report["failure"]["id"]) == ("refused", 2, "app.compat_unknown")
    assert world.dev.writes() == [] and world.seen == []


def test_a_failed_read_never_quotes_the_list(world):
    world.dev.fail = lambda shell: f"error: permission denied {OTHER}=true" if "platform_compat" in shell else None
    assert world.report()["failure"]["id"] == "app.compat_unknown"
    assert world.trial()["failure"]["id"] == "app.compat_unknown" and not world.snap.exists()


# -- one change -------------------------------------------------------------


def test_a_preview_does_not_contact_the_phone(world):
    text = world.text()
    assert "4. Turn on change 1001 for this app only" in text and "Android closes your app each time" in text
    assert "installed for several users" in text and world.dev.calls == [] and not world.snap.exists()
    report = world.report("--change", WAITING, "--flow", world.file, "--snapshot", world.snap)
    assert (report["status"], report["device_access"]) == ("preview", False) and world.dev.calls == []


@pytest.mark.parametrize("change", [WAITING, UNNAMED, OFF])
def test_a_change_is_on_for_the_second_run_only(world, change):
    others = dict(world.dev.raw)
    report = world.trial(change)
    assert (report["status"], report["exit_code"], report["change_confirmed"], report["gaps"]) == ("passed", 0, True, [])
    assert world.seen == [{}, {change: "true"}] and world.dev.raw == others
    assert world.dev.writes() == [["shell", "am", "compat", "enable", str(change), PKG], ["shell", "am", "compat", "reset", str(change), PKG]]
    assert report["change"]["id"] == change and report["restore"] == {"status": "restored"} and "does not prove" in report["note"]
    saved = json.loads(world.snap.read_text(encoding="utf-8"))
    assert (saved["schema_version"], saved["change_id"], saved["package"], saved["status"]) == (4, change, PKG, "restored")


def test_a_failed_second_run_names_the_step(world):
    world.fails = True
    result = world.text(WAITING, "--yes")
    assert "Change 1001 on for your app: failed at step 3 (Save). Override removed again." in result
    world.snap, world.seen = world.snap.with_name("again.json"), []
    report = world.trial()
    assert (report["status"], report["exit_code"], report["failure"]["id"]) == ("failed", 1, "app.compat_failed") and world.dev.mine() == {}


def test_a_much_slower_second_run_is_shown(world, monkeypatch):
    times = iter((1000, 5200))
    monkeypatch.setattr(rapid, "_run_once", lambda *a: {"status": "passed", "steps_run": 3, "steps_total": 3, "duration_ms": next(times),
                                                        "failed_step": None, "reason": None, "crash": {"kind": "none_found"}})
    assert "Change 1001 on for your app: passed, much slower (1.0 s -> 5.2 s). Override removed again." in world.text(WAITING, "--yes")


@pytest.mark.parametrize("users, count, note", [
    ({10: True}, 1, None), ({0: True, 10: True, 12: True}, 3, "installed for 3 users"), ({0: False, 10: True}, 1, None)])
def test_an_app_that_several_users_have_is_tried_and_said_so(world, users, count, note):
    world.dev.users = users
    report = world.trial()
    assert (report["status"], report["installed_for_users"]) == ("passed", count)
    if note is None:
        assert report["users_note"] is None
    else:
        assert note in report["users_note"] and report["users_note"].endswith("until it was removed.")


def test_an_unreadable_user_list_is_unknown_and_stops_nothing(world, monkeypatch):
    monkeypatch.setattr(dev_entries, "installed_users", lambda *a: None)
    report = world.trial()
    assert (report["status"], report["installed_for_users"]) == ("passed", None) and "unknown" in report["users_note"]


def test_a_first_run_that_fails_changes_nothing(world, monkeypatch):
    monkeypatch.setattr(rapid, "call_step_tool", lambda tool, args: {"mark": "01-02 03:04:05.678"} if tool == "log_mark" else {"error": "x", "message": "No."})
    report = world.trial()
    assert (report["status"], report["exit_code"], report["failure"]["id"]) == ("blocked", 1, "app.compat_blocked")
    assert world.dev.writes() == [] and not world.snap.exists() and report["users_note"] is None


@pytest.mark.parametrize("spoil, words", [
    (lambda dev: setattr(dev, "debuggable", False), "release build"),
    (lambda dev: setattr(dev, "system", True), "part of the phone's system"),
    (lambda dev: dev.raw.update({(WAITING, PKG): "true"}), "already has an override"),
    (lambda dev: dev.raw.update({(WAITING, PKG): "false"}), "already has an override"),
    (lambda dev: dev.raw.update({(WAITING, PKG): "[1,5,true]"}), "already has an override"),
    (lambda dev: dev.raw.update({(WAITING, PKG): "[7,9,true]"}), "already has an override"),
    (lambda dev: setattr(dev, "target", 37), "already on"),
    (lambda dev: dev.lines.pop(WAITING), "no compatibility change with the number"),
    (lambda dev: setattr(dev, "target", "x"), "which Android version your app targets"),
])
def test_what_cannot_be_put_back_exactly_is_refused(world, spoil, words):
    spoil(world.dev)
    before = dict(world.dev.raw)
    report = world.trial()
    assert (report["status"], report["exit_code"]) == ("refused", 2) and words in report["error"]
    assert report["failure"]["id"] in {"app.compat_refused", "app.compat_unknown"}
    assert world.dev.raw == before and world.dev.writes() == [] and world.seen == [] and not world.snap.exists()


@pytest.mark.parametrize("change, words", [
    (NOW_ON, "already on"), (LOGGED, "only written to the log"), (FLAGGED, "held back by Android"), (NEWER, "newer Android"),
    (NEXT, "newer Android"), (ODD, "does not know"), (4242, "no compatibility change")])
def test_changes_that_cannot_be_tried(world, change, words):
    assert words in world.trial(change)["error"] and world.dev.writes() == [] and world.seen == []


@pytest.mark.parametrize("change", ["EXAMPLE_LINKS", "0", "-1", "01001", "1001;id", "9" * 19, "9" * 40, "\u0661", ""])
def test_only_a_plain_number_names_a_change(world, change):
    report = world.trial(change)
    assert (report["status"], report["failure"]["id"]) == ("refused", "app.compat_options_invalid") and world.dev.calls == []


@pytest.mark.parametrize("args", [
    ["--change", "1001"], ["--change", "1001", "--yes"], ["--yes"], ["--snapshot", "x.json"], ["--target", "0"], ["--target", "10001"],
    ["--change", "1001", "--flow", "FLOW", "--snapshot", "SNAP", "--target", "37"]])
def test_options_that_do_not_fit_are_refused_before_the_phone(world, args):
    report = world.report(*[{"FLOW": world.file, "SNAP": world.snap}.get(item, item) for item in args])
    assert (report["status"], report["failure"]["id"]) == ("refused", "app.compat_options_invalid") and world.dev.calls == []


def test_a_target_that_is_not_higher_is_refused(world):
    assert "already targets 36" in world.report("--target", 36)["error"]


def test_a_flow_that_does_not_open_the_app_is_refused(world):
    world.write_flow(["app_stop"])
    report = world.trial()
    assert "flow must open it first" in report["error"] and report["failure"]["id"] == "app.compat_options_invalid" and world.dev.calls == []
    world.write_flow(["app_launch"], package="com.example.other")
    assert world.trial()["failure"]["id"] == "app.compat_options_invalid"


# -- things that go wrong ---------------------------------------------------


def test_android_refuses_the_change(world):
    world.dev.fail = lambda shell: "Cannot override 1001" if "enable" in shell else None
    report = world.trial()
    assert (report["status"], report["failure"]["id"]) == ("blocked", "app.compat_blocked") and "Cannot override 1001" in report["reason"]
    assert world.dev.mine() == {} and len(world.seen) == 1 and report["users_note"] is None


def test_a_change_that_is_not_reported_as_on_gets_no_second_run(world):
    world.dev.ignore = {"enable"}
    report = world.trial()
    assert report["status"] == "blocked" and "did not report it as on" in report["reason"] and len(world.seen) == 1


@pytest.mark.parametrize("fails", [False, True])
def test_someone_removes_the_override_during_the_run(world, fails):
    world.fails = fails
    world.on_run[1] = lambda: world.dev.raw.pop((WAITING, PKG))
    report = world.trial()
    assert (report["status"], report["exit_code"], report["failure"]["id"]) == ("inconclusive", 2, "app.compat_inconclusive")
    assert report["change_confirmed"] is False and world.dev.mine() == {}


@pytest.mark.parametrize("value", ["false", "[1,9,true]"])
def test_an_override_someone_else_set_is_left_alone(world, value):
    world.on_run[1] = lambda: world.dev.raw.update({(WAITING, PKG): value})
    report = world.trial()
    assert (report["status"], report["exit_code"]) == ("restore_conflict", 1) and world.dev.mine() == {WAITING: value}
    assert "--accept-uncertain" in report["restore"]["recovery_command"]


def test_an_update_during_the_run_proves_nothing(world):
    world.fails = True
    world.on_run[1] = lambda: setattr(world.dev, "version", 2)
    report = world.trial()
    assert report["status"] == "inconclusive" and "updated or reinstalled" in report["gaps"][0] and world.dev.mine() == {}


def test_an_uninstall_during_the_run_leaves_no_override_for_the_next_install(world):
    world.on_run[1] = lambda: setattr(world.dev, "users", {})
    report = world.trial()
    assert report["status"] == "inconclusive" and "Your app is no longer installed." in report["gaps"] and world.dev.mine() == {}


def test_an_uninstalled_app_on_android_11_is_reported(world):
    world.dev.old = True
    world.on_run[1] = lambda: setattr(world.dev, "users", {})
    report = world.trial()
    assert (report["status"], report["failure"]["id"]) == ("not_restored", "app.compat_not_restored")
    assert "no longer installed" in report["reason"] and report["restore"]["recovery_command"]


def test_android_11_with_one_map_works(world):
    world.dev.old = True
    world.dev.lines[WAITING] = "name=EXAMPLE_LINKS; enableAfterTargetSdk=36{}"
    assert world.trial()["status"] == "passed" and world.dev.mine() == {}


def test_a_release_build_over_the_test_build_blocks_the_way_back_until_it_is_replaced(world):
    world.on_run[1] = lambda: setattr(world.dev, "debuggable", False)
    report = world.trial()
    assert report["status"] == "not_restored" and "non-debuggable" in report["reason"] and world.dev.mine() == {WAITING: "true"}
    assert report["users_note"].endswith("may still be on there.")
    world.dev.debuggable = True
    assert world.restore()["ok"] and world.dev.mine() == {}


def test_a_phone_that_goes_silent_is_not_a_conflict(world):
    def silent():
        world.dev.fail = lambda shell: "error: device offline" if "platform_compat" in shell else None

    world.on_run[1] = silent
    report = world.trial()
    assert (report["status"], report["failure"]["id"]) == ("not_restored", "app.compat_not_restored")
    assert "--accept-uncertain" in report["restore"]["recovery_command"]
    world.dev.fail = lambda shell: None
    assert world.restore()["ok"] and world.dev.mine() == {}


def test_a_new_crash_counts(world):
    world.on_run[1] = lambda: setattr(world, "crash", "java_crash")
    report = world.trial()
    assert (report["status"], report["trial"]["status"]) == ("failed", "crashed") and world.dev.mine() == {}


def test_androids_own_kill_is_not_a_crash(world, monkeypatch):
    record = f"""  package: {PKG}
        ApplicationExitInfo #0:
          timestamp=2026-01-02 03:04:06.100 pid=21831 realUid=10123 packageUid=10123 definingUid=10123 user=10
          process={PKG} reason=13 (OTHER KILLS BY SYSTEM) subreason=0 (UNKNOWN) status=0
          importance=100 pss=0.00 rss=0.00 state=empty trace=null
          description=PlatformCompat overrides
"""

    def runner(argv, **_):
        answer = "37\n" if "getprop" in argv else record.replace("\n", "\r\n") if "exit-info" in argv and world.dev.closed else ""
        return subprocess.CompletedProcess(argv, 0, answer, "")

    monkeypatch.setattr(rapid, "crash_report", lambda adb, serial, package, since: app_evidence.crash_report(
        adb, serial, package, since=since, runner=runner))
    report = world.trial()
    assert world.dev.closed == 2 and (report["status"], report["trial"]["crash"]["kind"]) == ("passed", "none_found")


def test_missing_crash_records_are_a_gap_but_a_failed_step_still_failed(world):
    world.crash = "unknown"
    assert world.trial()["status"] == "inconclusive"
    world.snap, world.seen, world.fails = world.snap.with_name("again.json"), [], True
    assert world.trial()["status"] == "failed"


# -- Ctrl+C, a killed process and the snapshot ------------------------------


@pytest.mark.parametrize("run", [0, 1])
def test_ctrl_c_takes_the_override_back(world, run):
    def press():
        raise KeyboardInterrupt

    world.on_run[run] = press
    report = world.trial()
    assert (report["status"], report["exit_code"]) == ("cancelled", 130) and world.dev.mine() == {}
    assert len(world.dev.writes()) == 2 * run


@pytest.mark.parametrize("action", ["enable", "reset"])
def test_ctrl_c_during_a_write_takes_the_override_back(world, action):
    def press(shell):
        world.dev.before_write = press if shell[3] != action else None
        if shell[3] == action:
            signal.raise_signal(signal.SIGINT)

    world.dev.before_write = press
    assert world.trial()["status"] == "cancelled" and world.dev.mine() == {}


def killed_run(world):
    with pytest.raises(Killed):
        app_compat.compat_run(SERIAL, PKG, str(WAITING), world.file, world.snap)


@pytest.mark.parametrize("save", range(1, 8))
@pytest.mark.parametrize("after", [False, True])
def test_a_process_killed_at_any_save_can_be_recovered(world, monkeypatch, save, after):
    """Every write of the snapshot file, of the run and of its restore, is a point where the process may end."""
    count = 0
    real = {name: getattr(dev_options, name) for name in ("_create_snapshot", "_save_snapshot")}

    def wrap(name):
        def write(path, document):
            nonlocal count
            count += 1
            if count == save and not after:
                raise Killed
            real[name](path, document)
            if count == save:
                raise Killed
        return write

    for name in real:
        monkeypatch.setattr(dev_options, name, wrap(name))
    try:
        app_compat.compat_run(SERIAL, PKG, str(WAITING), world.file, world.snap)
        assert count < save  # the run has fewer saves than this
    except Killed:
        pass
    for name, function in real.items():
        monkeypatch.setattr(dev_options, name, function)
    if world.snap.exists():
        assert world.restore()["ok"]
    assert world.dev.mine() == {} and (OFF, OTHER) in world.dev.raw


@pytest.mark.parametrize("action", ["enable", "reset"])
@pytest.mark.parametrize("done", [False, True])
def test_a_process_killed_at_a_write_can_be_recovered(world, action, done):
    write = world.dev._am

    def cut(args, body):
        if body[:2] != ["compat", action]:
            return write(args, body)
        if done:
            write(args, body)
        raise Killed

    world.dev._am = cut
    killed_run(world)
    world.dev._am = write
    assert world.dev.mine() == ({WAITING: "true"} if done == (action == "enable") else {})
    assert world.trial()["failure"]["id"] == "devopts.snapshot_exists"
    world.snap, first = world.snap.with_name("second.json"), world.snap
    assert world.trial()["failure"]["id"] == "devopts.snapshot_pending"
    world.snap = first
    assert world.restore()["ok"] and world.dev.mine() == {} and world.restore()["ok"]


@pytest.fixture
def cut_off(world):
    def kill():
        raise Killed

    world.on_run[1] = kill
    killed_run(world)
    assert world.dev.mine() == {WAITING: "true"}
    return world


@pytest.mark.parametrize("name, value", [("serialno", "physical-999"), ("fingerprint", "vendor/other:16/X/1:user/release-keys"), ("user", 0)])
def test_another_phone_build_or_user_is_refused(cut_off, name, value):
    writes = len(cut_off.dev.writes())
    setattr(cut_off.dev, name, value)
    with pytest.raises(DevOptionsError) as caught:
        cut_off.restore()
    assert caught.value.kind == "identity_mismatch" and len(cut_off.dev.writes()) == writes


@pytest.mark.parametrize("value", ["false", "[1,9,true]", "[1,9,false]"])
def test_a_later_restore_leaves_another_value_alone(cut_off, value):
    cut_off.dev.raw[WAITING, PKG] = value
    assert not cut_off.restore()["ok"] and cut_off.dev.mine() == {WAITING: value}


def test_a_later_restore_after_an_uninstall_says_so(cut_off):
    cut_off.dev.users = {}
    result = cut_off.restore()
    assert result["ok"] and result["app_installed"] is False and "no longer installed" in result["note"] and cut_off.dev.mine() == {}


def edit(document, change):
    entry, top = change
    document["settings"][0].update(entry)
    document.update(top)


@pytest.mark.parametrize("change", [
    ({}, {"package": "com.example.other"}), ({"scope": "com.example.other"}, {}), ({}, {"package": None}), ({}, {"change_id": 0}),
    ({}, {"change_id": "1001"}), ({}, {"change_id": True}), ({}, {"change_id": 2**63}), ({}, {"schema_version": 3}),
    ({}, {"schema_version": 2}), ({}, {"profile": "trial-animator"}), ({"applied_value": "none"}, {}), ({"applied_value": "other"}, {}),
    ({"original": {"present": True, "value": "on"}}, {}), ({"original": {"present": False, "value": None}}, {}), ({"user": 10}, {}), ({}, {"extra": 1})])
def test_an_edited_snapshot_is_refused(cut_off, change):
    document = json.loads(cut_off.snap.read_text(encoding="utf-8"))
    edit(document, change)
    cut_off.snap.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(DevOptionsError):
        cut_off.restore()
    assert cut_off.dev.mine() == {WAITING: "true"}


def test_the_restore_command_puts_it_back(cut_off):
    result = CliRunner().invoke(dev_options.dev_options_app, ["restore", "-s", SERIAL, "--snapshot", str(cut_off.snap)])
    assert result.exit_code == 0 and OTHER not in result.output and cut_off.dev.mine() == {}


# -- registries -------------------------------------------------------------


def test_the_change_profile_is_in_no_list_and_cannot_be_applied_by_name(world):
    name = dev_profiles.CHANGE_PROFILE.name
    assert name not in dev_profiles.PROFILE_NAMES and name not in dev_profiles.TRIAL_PROFILE_BY_NAME and len(dev_profiles.PROFILE_NAMES) == 14
    assert dev_profiles.CHANGE_PROFILE.restore_exactness == "exact"
    with pytest.raises(DevOptionsError):
        dev_options.apply_profile(name, SERIAL, world.snap, adb_path="adb", package=PKG)


def test_every_failure_has_guidance():
    for name in ("options_invalid", "refused", "unknown", "blocked", "failed", "inconclusive", "not_restored"):
        assert failure_guide.GUIDES[f"app.compat_{name}"].help_topic == "app"
