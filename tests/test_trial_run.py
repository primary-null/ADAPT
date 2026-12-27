"""`adapt rapid run` and its runner, offline: one change, always undone, never someone else's value."""

from __future__ import annotations

import json
import signal
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import (
    app_evidence,
    cli_flow,
    dev_options,
    dev_profiles,
    failure_guide,
    rapid,
    trial_run,
)
from adapt_adb.dev_options import DevOptionsError
from adapt_adb.trial_run import FACTORS, Phone, TrialError
from tests.fake_device import PKG, FakeDevice

SERIAL = "SERIAL1"
TOUCHES = ("system", 10, "show_touches")
PASSED = {"status": "passed", "crash": {"kind": "none_found"}}
FAILED = {"status": "failed", "failed_step": {"step": 4}, "reason": "Save was not found.", "crash": {"kind": "none_found"}}


def ctrl_c():
    signal.raise_signal(signal.SIGINT)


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
def dev(monkeypatch) -> FakeDevice:
    device = FakeDevice()
    device.settings[TOUCHES] = "0"
    monkeypatch.setattr(dev_options, "_run_process", device)
    return device


@pytest.fixture
def snap(tmp_path) -> Path:
    folder = tmp_path / "work"
    folder.mkdir()
    return folder / "run.json"


class Journey:
    """The callable a trial runs twice; `seen` is the setting's value during each run."""

    def __init__(self, dev, *outcomes):
        self.dev, self.outcomes, self.seen = dev, list(outcomes) or [PASSED, PASSED], []

    def __call__(self):
        self.seen.append(self.dev.settings.get(TOUCHES))
        outcome = self.outcomes[len(self.seen) - 1]
        return outcome() if callable(outcome) else outcome


def trial(dev, snap, run, factor="touches", still_same=lambda: None):
    phone = Phone(Path("adb"), SERIAL, dev_options._read_identity(Path("adb"), SERIAL))
    with trial_run.reserve(phone.identity):
        return trial_run.run_trial(FACTORS[factor], phone, snap, run, still_same)


def saved(snap):
    return json.loads(snap.read_text(encoding="utf-8"))


# -- the round trip ---------------------------------------------------------


def test_every_trial_uses_a_profile_with_an_exact_restore():
    assert set(FACTORS) == {"touches", "animations-off"}
    for factor in FACTORS.values():
        profile = dev_profiles.PROFILE_BY_NAME[factor.profile]
        assert profile.restore_exactness == "exact" and not profile.api_gate and profile.package == "none"


def test_zero_to_one_to_zero(dev, snap):
    run = Journey(dev)
    report = trial(dev, snap, run)
    assert (report["status"], report["exit_code"], report["restore"]) == ("passed", 0, {"status": "restored"})
    assert run.seen == ["0", "1"] and dev.settings[TOUCHES] == "0"
    assert report["differences"] == [] and saved(snap)["status"] == "restored"
    assert len(dev.writes()) == 2


def test_an_unset_original_is_deleted_again(dev, snap):
    del dev.settings[TOUCHES]
    report = trial(dev, snap, Journey(dev))
    assert report["status"] == "passed" and TOUCHES not in dev.settings
    assert report["settings"][0]["original_was_set"] is False
    assert saved(snap)["settings"][0]["original"] == {"present": False, "value": None}


def test_each_animation_scale_gets_its_own_original_back(dev, snap):
    keys = [("global", None, f"{name}_scale") for name in ("window_animation", "transition_animation", "animator_duration")]
    originals = dict(zip(keys[:2], ("1.0", "0.5")))
    dev.settings.update(originals)
    seen = []
    report = trial(dev, snap, lambda: seen.append([dev.settings.get(key) for key in keys]) or PASSED, "animations-off")
    assert report["status"] == "passed" and seen == [["1.0", "0.5", None], ["0", "0", "0"]]
    assert {key: dev.settings.get(key) for key in keys} == {**originals, keys[2]: None}


def test_already_on_runs_nothing_and_claims_nothing(dev, snap):
    dev.settings[TOUCHES] = "1"
    run = Journey(dev)
    report = trial(dev, snap, run)
    assert (report["status"], report["exit_code"]) == ("unchanged", 2)
    assert run.seen == [] and dev.writes() == [] and not snap.exists()
    assert report["baseline"] is report["trial"] is None and report["differences"] == []


# -- failing runs -----------------------------------------------------------


def test_a_failed_baseline_blocks_the_trial(dev, snap):
    run = Journey(dev, FAILED)
    report = trial(dev, snap, run)
    assert (report["status"], report["exit_code"], report["failure_id"]) == ("blocked", 1, "app.trial_blocked")
    assert len(run.seen) == 1 and dev.writes() == [] and not snap.exists()


@pytest.mark.parametrize("outcome", [FAILED, {"status": "timed_out", "reason": "Too slow."}])
def test_a_failed_trial_with_a_good_restore_still_fails(dev, snap, outcome):
    report = trial(dev, snap, Journey(dev, PASSED, outcome))
    assert (report["status"], report["exit_code"], report["failure_id"]) == ("failed", 1, "app.trial_failed")
    assert report["restore"]["status"] == "restored" and dev.settings[TOUCHES] == "0"
    found = report["differences"][0]
    assert (found["what"], found["trial"], found["step"]) == ("flow", outcome["status"], 4 if outcome is FAILED else None)
    assert "caus" not in report["reason"]


def test_a_new_crash_is_a_difference(dev, snap):
    crashed = {"status": "crashed", "crash": {"kind": "java_crash"}}
    report = trial(dev, snap, Journey(dev, PASSED, crashed))
    assert report["status"] == "failed"
    assert report["differences"] == [{"what": "crash", "baseline": "none_found", "trial": "java_crash"}]


def test_a_bug_in_the_run_still_restores(dev, snap):
    def broken():
        raise RuntimeError("private detail")

    report = trial(dev, snap, Journey(dev, PASSED, broken))
    assert report["status"] == "failed" and dev.settings[TOUCHES] == "0"
    assert "private detail" not in json.dumps(report)


def test_missing_crash_evidence_never_passes(dev, snap):
    report = trial(dev, snap, Journey(dev, PASSED, {"status": "passed", "crash": {"kind": "unknown"}}))
    assert (report["status"], report["exit_code"]) == ("inconclusive", 2) and dev.settings[TOUCHES] == "0"


def test_a_refused_write_is_blocked_with_the_original_in_place(dev, snap):
    dev.fail = lambda shell: "write failed" if "put" in shell else None
    run = Journey(dev)
    report = trial(dev, snap, run)
    assert (report["status"], report["failure_id"]) == ("blocked", "devopts.apply_rolled_back")
    assert len(run.seen) == 1 and dev.settings[TOUCHES] == "0" and saved(snap)["status"] == "restored"


def test_a_full_disk_after_the_write_still_restores(dev, snap, monkeypatch):
    save, calls = dev_options._save_snapshot, []

    def full_once(path, document):
        calls.append(document["status"])
        if document["status"] == "applied":
            raise DevOptionsError("snapshot_io", "Cannot update recovery snapshot: disk full")
        save(path, document)

    monkeypatch.setattr(dev_options, "_save_snapshot", full_once)
    report = trial(dev, snap, Journey(dev))
    assert "applied" in calls and (report["status"], report["failure_id"]) == ("blocked", "devopts.snapshot_io")
    assert dev.settings[TOUCHES] == "0"


# -- Ctrl+C at every boundary -----------------------------------------------


def test_ctrl_c_during_the_baseline_changes_nothing(dev, snap):
    report = trial(dev, snap, Journey(dev, ctrl_c))
    assert (report["status"], report["exit_code"]) == ("cancelled", 130)
    assert dev.writes() == [] and not snap.exists()


def test_ctrl_c_between_the_baseline_and_the_save_changes_nothing(dev, snap):
    report = trial(dev, snap, Journey(dev), still_same=ctrl_c)
    assert report["status"] == "cancelled" and dev.writes() == [] and not snap.exists()


def test_ctrl_c_during_the_trial_flow(dev, snap):
    report = trial(dev, snap, Journey(dev, PASSED, ctrl_c))
    assert report["status"] == "cancelled" and report["trial"] is None
    assert report["restore"]["status"] == "restored" and dev.settings[TOUCHES] == "0"


@pytest.mark.parametrize("press", [ctrl_c, lambda: (_ for _ in ()).throw(KeyboardInterrupt)], ids=["signal", "exception"])
@pytest.mark.parametrize("status,attempted,applied", [
    ("before_save", None, None), ("applying", True, False), ("applying", True, True), ("restoring", True, True), ("restored", False, False),
], ids=["before-save", "after-save", "after-write", "during-restore", "after-restore"])
def test_ctrl_c_around_every_snapshot_write(dev, snap, monkeypatch, press, status, attempted, applied):
    fired = []

    def once():
        if not fired:
            fired.append(True)
            press()

    create, save = dev_options._create_snapshot, dev_options._save_snapshot

    def creating(path, document):
        if status == "before_save":
            once()
        create(path, document)

    def saving(path, document):
        save(path, document)
        entry = document["settings"][0]
        if (document["status"], entry["attempted"], entry["applied"]) == (status, attempted, applied):
            once()

    monkeypatch.setattr(dev_options, "_create_snapshot", creating)
    monkeypatch.setattr(dev_options, "_save_snapshot", saving)
    report = trial(dev, snap, Journey(dev))
    assert fired and dev.settings[TOUCHES] == "0"
    assert report["restore"]["status"] in {"restored", "not_needed"}
    if press is ctrl_c or status in {"before_save", "applying"}:
        assert report["status"] == "cancelled"
    if snap.exists():
        assert saved(snap)["status"] == "restored"


@pytest.mark.parametrize("nth", [1, 2], ids=["trial-write", "restore-write"])
def test_ctrl_c_just_after_the_phone_took_a_write(dev, snap, monkeypatch, nth):
    original, writes = dev._settings, []

    def settings(args, body):
        result = original(args, body)
        if "put" in body:
            writes.append(body)
            if len(writes) == nth:
                raise KeyboardInterrupt
        return result

    monkeypatch.setattr(dev, "_settings", settings)
    report = trial(dev, snap, Journey(dev))
    assert report["restore"]["status"] == "restored" and dev.settings[TOUCHES] == "0"


def test_ctrl_c_that_also_stops_the_restore_command_is_tried_again(dev, snap):
    pressed = []

    def fail(shell):
        if "put" in shell and shell[-1] == "0" and not pressed:
            pressed.append(True)
            ctrl_c()
            return "interrupted"
        return None

    dev.fail = fail
    report = trial(dev, snap, Journey(dev))
    assert pressed and report["status"] == "cancelled" and dev.settings[TOUCHES] == "0"


# -- someone else, or another phone -----------------------------------------


def test_a_value_someone_else_set_is_never_overwritten(dev, snap):
    del dev.settings[TOUCHES]

    def changed():
        dev.settings[TOUCHES] = "0"
        return PASSED

    report = trial(dev, snap, Journey(dev, PASSED, changed))
    assert (report["status"], report["failure_id"], report["exit_code"]) == ("restore_conflict", "devopts.restore_conflict", 1)
    assert dev.settings[TOUCHES] == "0" and len(dev.writes()) == 1
    command = report["restore"]["recovery_command"]
    assert command.startswith("adapt dev-options restore -s SERIAL1 --snapshot ") and str(snap) in command


def test_a_value_put_back_by_someone_else_leaves_a_gap(dev, snap):
    def changed():
        dev.settings[TOUCHES] = "0"
        return PASSED

    report = trial(dev, snap, Journey(dev, PASSED, changed))
    assert report["status"] == "inconclusive" and report["restore"]["status"] == "restored" and len(dev.writes()) == 1


def test_a_change_during_the_baseline_blocks(dev, snap):
    def changed():
        dev.settings[TOUCHES] = "1"
        return PASSED

    report = trial(dev, snap, Journey(dev, changed))
    assert report["status"] == "blocked" and dev.settings[TOUCHES] == "1" and dev.writes() == []


def test_a_phone_that_is_gone_keeps_the_snapshot_and_the_command_works_later(dev, snap):
    def unplugged():
        dev.fail = lambda shell: "error: device not found"
        return FAILED

    report = trial(dev, snap, Journey(dev, PASSED, unplugged))
    assert (report["status"], report["failure_id"], report["exit_code"]) == ("not_restored", "app.trial_not_restored", 1)
    assert dev.settings[TOUCHES] == "1" and saved(snap)["settings"][0]["original"]["value"] == "0"
    dev.fail = lambda shell: None
    assert dev_options.restore_snapshot(SERIAL, snap, adb_path="adb", accept_uncertain=True)["ok"]
    assert dev.settings[TOUCHES] == "0"


@pytest.mark.parametrize("change", [{"fingerprint": "vendor/device/product:17/NEW/1:user/release-keys"}, {"user": 0}, {"serialno": "other-phone"}])
def test_another_build_user_or_phone_is_never_written_to(dev, snap, change):
    def swapped():
        dev.__dict__.update(change)
        return PASSED

    report = trial(dev, snap, Journey(dev, PASSED, swapped))
    assert (report["status"], report["failure_id"]) == ("not_restored", "devopts.identity_mismatch")
    assert len(dev.writes()) == 1 and saved(snap)["status"] == "applied"
    assert report["restore"]["recovery_command"]


def test_a_phone_swapped_before_the_write_is_never_written_to(dev, snap):
    def swapped():
        dev.serialno = "other-phone"  # the caller's own check is `still_same`; the transaction checks too
        return PASSED

    report = trial(dev, snap, Journey(dev, swapped))
    assert report["status"] == "blocked" and dev.writes() == [] and not snap.exists()


def test_a_restart_or_update_noticed_afterwards_is_a_gap(dev, snap):
    answers = iter([None, "The phone restarted during the test."])
    report = trial(dev, snap, Journey(dev), still_same=lambda: next(answers))
    assert report["status"] == "inconclusive" and report["gaps"] == ["The phone restarted during the test."]


# -- one trial per phone ----------------------------------------------------


def test_two_runs_at_once(dev, snap):
    kinds = []

    def second_run():
        try:
            trial(dev, snap.with_name("other.json"), Journey(dev))
        except DevOptionsError as exc:
            kinds.append(exc.kind)

    def outer():
        thread = threading.Thread(target=second_run)
        thread.start()
        thread.join()
        return PASSED

    assert trial(dev, snap, Journey(dev, outer, outer))["status"] == "passed"
    assert kinds == ["concurrent_operation"] * 2 and not snap.with_name("other.json").exists()


def test_the_caller_can_only_vouch_for_the_phone_it_locked(dev, snap):
    other = replace(dev_options._read_identity(Path("adb"), SERIAL), android_user=0)
    with pytest.raises(DevOptionsError) as caught:
        dev_options.apply_profile("touches", SERIAL, snap, adb_path="adb", locked_for=other)
    assert caught.value.kind == "identity_mismatch" and dev.writes() == [] and not snap.exists()


def test_an_ai_session_holding_the_phone_refuses_the_run(dev):
    from adapt_adb.mcp.leases import LeaseManager

    identity = dev_options._read_identity(Path("adb"), SERIAL)
    session = LeaseManager()
    assert session.acquire(identity.ro_serialno) is None
    with pytest.raises(TrialError) as caught, trial_run.reserve(identity):
        pass
    assert caught.value.failure_id == "device.busy"
    session.release(identity.ro_serialno)
    with trial_run.reserve(identity):
        assert session.acquire(identity.ro_serialno).client == "adapt rapid run"
    assert session.acquire(identity.ro_serialno) is None
    session.release_all()


# -- snapshot path and pending changes --------------------------------------


def test_snapshot_path_must_be_new_and_writable(snap, monkeypatch):
    trial_run.check_snapshot_path(snap)
    assert list(snap.parent.iterdir()) == []
    snap.write_text("{}", encoding="utf-8")
    with pytest.raises(TrialError) as caught:
        trial_run.check_snapshot_path(snap)
    assert caught.value.failure_id == "devopts.snapshot_exists"
    with pytest.raises(TrialError) as caught:
        trial_run.check_snapshot_path(snap.parent / "missing" / "run.json")
    assert caught.value.failure_id == "devopts.snapshot_io"

    def refused(*_args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(trial_run.os, "open", refused)
    with pytest.raises(TrialError) as caught:
        trial_run.check_snapshot_path(snap.with_name("new.json"))
    assert caught.value.failure_id == "devopts.snapshot_io"


def test_pending_changes_are_found_in_both_places(dev, snap):
    from adapt_adb.mcp import agent_tools

    identity = dev_options._read_identity(Path("adb"), SERIAL)
    snap.with_name("notes.json").write_text("[1]", encoding="utf-8")
    assert trial_run.pending_changes(identity, snap.parent) == []
    dev_options.apply_profile("touches", SERIAL, snap, adb_path="adb")
    assert trial_run.pending_changes(identity, snap.parent) == [snap]
    assert trial_run.pending_changes(replace(identity, ro_serialno="other"), snap.parent) == []
    dev_options.restore_snapshot(SERIAL, snap, adb_path="adb")
    assert trial_run.pending_changes(identity, snap.parent) == []
    own = agent_tools.state_dir() / agent_tools._identity_key(identity) / "touches-20260101T000000Z-0123abcd.json"
    dev_options.apply_profile("touches", SERIAL, own, adb_path="adb")
    assert trial_run.pending_changes(identity, snap.parent) == [own]


# -- the command ------------------------------------------------------------


@pytest.fixture
def phone(dev, monkeypatch, snap):
    """Everything `rapid run` asks the phone, faked above the settings transaction."""
    class State:
        def __init__(self):
            self.steps, self.fail_on, self.boots = [], None, "7"
            self.crashes = [{"kind": "none_found", "time": None, "exception_class": None}] * 2
            self.app = {"status": "passed", "package_uid": 10123, "android_user": 10, "metadata": {"version_code": 42}}
            self.flow = snap.with_name("draft.flow.json")
            self.write_flow()

        def write_flow(self, **extra):
            self.flow.write_text(json.dumps({
                "schema": "adapt.flow/1", "name": "Draft", "package": PKG,
                "steps": [{"tool": "app_launch", "args": {"package": PKG}},
                          {"tool": "ui_tap_text", "label": "Save", "args": {"text": "Save"}}], **extra}), encoding="utf-8")

        def invoke(self, *extra, yes=("--yes",), **options):
            args = {"-s": SERIAL, "--package": PKG, "--flow": str(self.flow), "--trial": "touches", "--snapshot": str(snap), **options}
            return CliRunner().invoke(rapid.rapid_app, ["run", *[part for pair in args.items() for part in pair], *yes, *extra])

    state = State()

    def step(tool, args):
        if tool == "log_mark":
            return {"mark": "01-02 03:04:05.678"}
        state.steps.append((tool, dev.settings.get(TOUCHES)))
        if state.fail_on == (tool, dev.settings.get(TOUCHES)):
            return {"error": "ui_no_match", "message": "No element matches.", "devices": []}
        return {"ok": True}

    def boot_count(_adb, _serial, args, **_kwargs):
        assert args == ["shell", "settings", "get", "global", "boot_count"]
        return {"status": "observed", "stdout": state.boots}

    monkeypatch.setattr(dev_options, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(rapid, "call_step_tool", step)
    monkeypatch.setattr(rapid, "crash_report", lambda *a, since: state.crashes.pop(0))
    monkeypatch.setattr(rapid.dev, "validate_app", lambda serial, package: state.app)
    monkeypatch.setattr(rapid, "_guard_and_run", boot_count)
    return state


def test_command_reports_a_passed_trial_as_one_json_object(phone, dev, snap):
    result = phone.invoke("--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and (report["status"], report["schema_version"]) == ("passed", 1)
    assert phone.steps == [("app_launch", "0"), ("ui_tap_text", "0"), ("app_launch", "1"), ("ui_tap_text", "1")]
    assert report["version_code"] == 42 and report["snapshot"] == str(snap) and "does not show why" in report["note"]
    assert dev.serialno not in result.stdout and dev.fingerprint not in result.stdout


def test_without_yes_it_only_previews(phone, dev, snap, monkeypatch):
    monkeypatch.setattr(dev_options, "resolve_adb", lambda: pytest.fail("the phone was contacted"))
    report = json.loads(phone.invoke("--json", yes=()).stdout)
    assert (report["status"], report["device_access"], report["steps"]) == ("preview", False, ["app_launch", "Save"])
    result = phone.invoke(yes=())
    assert result.exit_code == 0 and "Add --yes to run it." in result.stdout
    assert phone.steps == [] and not snap.exists()
    assert phone.invoke(yes=(), **{"--trial": "everything"}).exit_code == 2


@pytest.mark.parametrize("before,after,found", [
    (2800, 25500, True), (25500, 2800, True), (2800, 4900, False), (100, 900, False), (None, 9000, False)])
def test_a_much_slower_run_is_a_difference(before, after, found):
    result = trial_run.differences({"status": "passed", "duration_ms": before}, {"status": "passed", "duration_ms": after})
    assert result == ([{"what": "duration_ms", "baseline": before, "trial": after}] if found else [])


def test_command_names_the_step_that_differs(phone, dev):
    phone.fail_on = ("ui_tap_text", "1")
    result = phone.invoke()
    assert result.exit_code == 1 and dev.settings[TOUCHES] == "0"
    for line in ("First run: passed, 2 of 2 steps", "Second run, Show touches on: failed at step 2 of 2 (Save)",
                 "Different: flow passed -> failed at step 2", "Restore: 1 of 1 back to the original", "Result: failed."):
        assert line in result.stdout


def test_a_stopped_run_is_not_called_not_run(phone, dev, monkeypatch):
    step = rapid.call_step_tool

    def stopping(tool, args):
        if dev.settings[TOUCHES] == "1":
            raise KeyboardInterrupt
        return step(tool, args)

    monkeypatch.setattr(rapid, "call_step_tool", stopping)
    result = phone.invoke()
    assert result.exit_code == 130 and dev.settings[TOUCHES] == "0"
    assert "Second run, Show touches on: not finished" in result.stdout


def test_command_counts_a_crash_only_in_the_run_where_it_is_new(phone):
    phone.crashes[1] = {"kind": "java_crash", "time": "01-02 03:05:00.000", "exception_class": "java.lang.IllegalStateException"}
    report = json.loads(phone.invoke("--json").stdout)
    assert report["status"] == "failed" and report["trial"]["status"] == "crashed"
    assert report["differences"][0]["what"] == "crash" and report["failure"]["id"] == "app.trial_failed"


def test_command_prints_the_recovery_command_after_a_conflict(phone, dev, monkeypatch):
    del dev.settings[TOUCHES]
    step = rapid.call_step_tool

    def meddling(tool, args):
        if tool == "ui_tap_text" and dev.settings.get(TOUCHES) == "1":
            dev.settings[TOUCHES] = "0"
        return step(tool, args)

    monkeypatch.setattr(rapid, "call_step_tool", meddling)
    result = phone.invoke()
    assert result.exit_code == 1 and "Restore: conflict." in result.stdout
    assert "To put the phone back, run: adapt dev-options restore -s SERIAL1 --snapshot " in result.stdout
    assert dev.settings[TOUCHES] == "0"


@pytest.mark.parametrize("case,failure_id", [
    ("trial", "app.trial_options_invalid"), ("variables", "app.trial_options_invalid"), ("other_app", "app.trial_options_invalid"),
    ("bad_flow", "app.flow_invalid"), ("snapshot", "devopts.snapshot_exists"), ("package", "app.package_invalid"),
    ("serial", "input.serial_invalid"), ("not_installed", "app.validation_failed"), ("no_version", "app.validation_inconclusive"),
    ("pending", "devopts.snapshot_pending"), ("gone", "device.command_failed"),
])
def test_preflight_refuses_without_running_or_writing(phone, dev, snap, case, failure_id):
    options = {}
    if case == "trial":
        options["--trial"] = "everything"
    elif case == "variables":
        phone.write_flow(variables=["NAME"], steps=[{"tool": "type", "args": {"text": "${NAME}"}}])
    elif case == "other_app":
        phone.write_flow(package="com.example.other")
    elif case == "bad_flow":
        phone.flow.write_text("{", encoding="utf-8")
    elif case == "snapshot":
        snap.write_text("keep", encoding="utf-8")
    elif case == "package":
        options["--package"] = "example"
    elif case == "serial":
        options["-s"] = " bad"
    elif case == "not_installed":
        phone.app = {**phone.app, "status": "failed", "checks": []}
    elif case == "no_version":
        phone.app = {**phone.app, "metadata": {"version_code": None}}
    elif case == "pending":
        dev_options.apply_profile("fast-ui", SERIAL, snap.with_name("earlier.json"), adb_path="adb")
    elif case == "gone":
        dev.fail = lambda shell: "error: device not found"
    writes = len(dev.writes())
    result = phone.invoke("--json", **options)
    report = json.loads(result.stdout)
    assert (result.exit_code, report["status"], report["failure"]["id"]) == (2, "refused", failure_id)
    assert phone.steps == [] and len(dev.writes()) == writes
    assert snap.read_text(encoding="utf-8") == "keep" if case == "snapshot" else not snap.exists()


@pytest.mark.parametrize("change,gap", [
    ({"boots": "8"}, "The phone restarted during the test."), ({"boots": "null"}, "ADAPT could not check whether the phone restarted."),
    ({"app": {"status": "passed", "package_uid": 10123, "android_user": 10, "metadata": {"version_code": 43}}},
     "Your app was updated or reinstalled during the test."),
])
def test_a_restart_or_update_is_noticed(phone, dev, monkeypatch, change, gap):
    step = rapid.call_step_tool

    def changing(tool, args):
        if dev.settings[TOUCHES] == "1":
            phone.__dict__.update(change)
        return step(tool, args)

    monkeypatch.setattr(rapid, "call_step_tool", changing)
    result = phone.invoke("--json")
    report = json.loads(result.stdout)
    assert (result.exit_code, report["status"], report["gaps"]) == (2, "inconclusive", [gap])


def test_real_crash_reader_accepts_the_mark(monkeypatch):
    calls = []

    def runner(_adb, _serial, args, **_kwargs):
        calls.append(args)
        return {"status": "observed", "stdout": "36" if "getprop" in args else "", "stderr": "", "returncode": 0}

    monkeypatch.setattr(app_evidence, "_guard_and_run", runner)
    assert rapid._new_crash(Path("adb"), SERIAL, PKG, "01-02 03:04:05.678")["kind"] == "none_found"
    assert calls and rapid._new_crash(Path("adb"), SERIAL, PKG, None)["kind"] == "unknown"


def test_flow_steps_never_take_the_settings_lock():
    source = Path(cli_flow.__file__).read_text(encoding="utf-8")
    assert "_device_lock" not in source and "dev_options" not in source


def test_new_failures_have_a_help_topic():
    for name in ("options_invalid", "blocked", "failed", "inconclusive", "not_restored"):
        assert failure_guide.GUIDES[f"app.trial_{name}"].help_topic == "rapid"
