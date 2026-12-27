"""`adapt flow matrix`, offline: several values, one snapshot, one restore, and the exact original back."""

from __future__ import annotations

import json
import signal
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import (
    dev_options,
    dev_profiles,
    failure_guide,
    flow_matrix,
    rapid,
    trial_run,
)
from adapt_adb.cli_flow import flow_app
from adapt_adb.dev_options import DevOptionsError
from adapt_adb.flow_matrix import AXES, parse_values
from adapt_adb.render.ui_summary import UiDumpError
from adapt_adb.trial_run import TrialError
from tests.fake_device import PKG, FakeDevice

SERIAL = "SERIAL1"
FONT = ("system", 10, "font_scale")
ANIMATOR = ("global", None, "animator_duration_scale")
OTHER_SCALES = {("global", None, "window_animation_scale"): "0.5", ("global", None, "transition_animation_scale"): "1.5"}
SCREEN = {"status": "observed", "reason": None, "outside_safe_area": {"count": 0, "names": []}, "no_size": {"count": 0, "names": []}}


class Killed(BaseException):
    """The process ended here: nothing after this point runs."""


class Phone(FakeDevice):
    """Answers with CRLF, and drops a density override that equals the phone's own density, as Android does."""

    size = "1080x2400"

    def __call__(self, args, timeout):
        result = super().__call__(args, timeout)
        if self.density_override == self.density_physical:
            self.density_override = None
        result.stdout = result.stdout.replace("\n", "\r\n")
        return result

    def _wm(self, args, body):
        return self._ok(args, f"Physical size: {self.size}") if body == ["size"] else super()._wm(args, body)

    def state(self):
        return {"font": self.settings.get(FONT), "animator": self.settings.get(ANIMATOR), "night": self.night, "density": self.density_override}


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


class Matrix:
    """The command on a fake phone. `seen` is the phone's state at each launch, one per run."""

    def __init__(self, monkeypatch, folder: Path):
        self.dev, self.seen, self.snap = Phone(), [], folder / "run.json"
        self.dev.settings.update({FONT: "1.15", **OTHER_SCALES})
        self.on_run = {}  # number of the run, from 0 -> what happens in it
        self.fails_at = lambda state: False
        self.app = {"status": "passed", "package_uid": 10123, "android_user": 10, "metadata": {"version_code": 42}}
        self.crash = {"kind": "none_found", "time": None, "exception_class": None}
        self.screen_width = None  # None: what the density gives
        self.file = folder / "form.flow.json"
        self.write_flow()
        monkeypatch.setattr(dev_options, "_run_process", self.dev)
        monkeypatch.setattr(dev_options, "resolve_adb", lambda: Path("adb"))
        monkeypatch.setattr(rapid, "call_step_tool", self.step)
        monkeypatch.setattr(rapid, "crash_report", lambda *a, since: self.crash)
        monkeypatch.setattr(rapid.dev, "validate_app", lambda serial, package: self.app)
        monkeypatch.setattr(rapid, "_boot_count", lambda adb, serial: 7)
        monkeypatch.setattr(flow_matrix, "read_screen", self.read_screen)

    def write_flow(self, **extra):
        steps = [{"tool": "app_launch", "args": {"package": PKG}}, {"tool": "ui_tap_text", "label": "Submit", "args": {"text": "Submit"}}]
        self.file.write_text(json.dumps({"schema": "adapt.flow/1", "name": "Form", "package": PKG, "steps": steps, **extra}), encoding="utf-8")

    def step(self, tool, args):
        if tool == "log_mark":
            return {"mark": "01-02 03:04:05.678"}
        if tool == "app_launch":
            self.seen.append(self.dev.state())
            self.on_run.get(len(self.seen) - 1, lambda: None)()
        elif self.fails_at(self.dev.state()):
            return {"error": "ui_no_match", "message": "No element matches.", "devices": []}
        return {"ok": True}

    def read_screen(self, adb, serial, package, secrets):
        density = self.dev.density_override or self.dev.density_physical
        return {**SCREEN, "screen_width_dp": self.screen_width or round(int(self.dev.size.split("x")[0]) * 160 / density, 1)}

    def invoke(self, axis="font-size", values=None, *extra, yes=("--yes",), **options):
        args = {"-s": SERIAL, "--package": PKG, "--axis": axis, "--snapshot": str(self.snap), **options}
        if values is not None:
            args["--values"] = values
        return CliRunner().invoke(flow_app, ["matrix", str(self.file), *[part for pair in args.items() for part in pair], *yes, *extra],
                                  catch_exceptions=True)

    def report(self, axis="font-size", values=None, **options):
        result = self.invoke(axis, values, "--json", **options)
        report = json.loads(result.stdout)
        assert report["exit_code"] == result.exit_code
        return report

    def saved(self):
        return json.loads(self.snap.read_text(encoding="utf-8"))

    def recover(self):
        """The recovery command a person would type after a cut-off run."""
        return CliRunner().invoke(dev_options.dev_options_app, ["restore", "-s", SERIAL, "--snapshot", str(self.snap), "--accept-uncertain"])


@pytest.fixture
def matrix(monkeypatch, tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return Matrix(monkeypatch, folder)


# -- round trips ------------------------------------------------------------


@pytest.mark.parametrize("axis,key,field", [("font-size", FONT, "font"), ("animator", ANIMATOR, "animator")])
@pytest.mark.parametrize("original", ["1.0", "1", "1.15", "0.9", "0.5", "0.8", None])
def test_a_setting_comes_back_as_the_exact_text_it_was(matrix, axis, key, field, original):
    matrix.dev.settings.pop(key, None)
    if original is not None:
        matrix.dev.settings[key] = original
    before = dict(matrix.dev.settings)
    report = matrix.report(axis)
    assert (report["status"], report["restore"]) == ("passed", {"status": "restored"})
    wanted = [value for value in AXES[axis].defaults if float(value) != float(original or 1)]
    assert [state[field] for state in matrix.seen] == [original, *wanted]
    assert matrix.dev.settings == before  # the exact text, no other scale, and an absent setting is absent again
    assert (report["original"], report["original_was_set"]) == (original, original is not None)
    assert len(matrix.dev.writes()) == len(wanted) + 1 and matrix.saved()["status"] == "restored"


@pytest.mark.parametrize("night,other", [("yes", "no"), ("no", "yes")])
def test_dark_mode_round_trip(matrix, night, other):
    matrix.dev.night = night
    report = matrix.report("dark-mode")
    assert report["status"] == "passed" and [state["night"] for state in matrix.seen] == [night, other] and matrix.dev.night == night
    assert sorted(row["status"] for row in report["values"]) == ["passed", "skipped"]


@pytest.mark.parametrize("size,physical,override,seen,label", [
    ("1344x2992", 480, 408, [408, 597, 523, 358], "527 (density 408)"),
    ("1440x3120", 560, 448, [448, 640, None, 384], "514 (density 448)"),  # 411 dp is this phone's own density
    ("1440x3120", 600, 560, [560, 640, 384], "411 (density 560)"),
    ("1080x2400", 420, None, [None, 480, 288], "411 (no density override)"),
])
def test_width_round_trip(matrix, size, physical, override, seen, label):
    matrix.dev.size, matrix.dev.density_physical, matrix.dev.density_override = size, physical, override
    report = matrix.report("width")
    assert report["status"] == "passed" and [state["density"] for state in matrix.seen] == seen
    assert matrix.dev.density_override == override and report["original_label"] == label
    assert matrix.dev.writes()[-1][-1] == ("reset" if override is None else str(override))
    assert not any(call[1:3] == ["wm", "size"] and len(call) > 3 for call in matrix.dev.calls)
    for row in report["values"]:
        if row["status"] != "skipped":
            assert int(row["value"]) <= row["screen"]["screen_width_dp"] < int(row["value"]) + 3


def test_a_width_override_of_the_screen_size_is_used_but_never_written(matrix):
    assert flow_matrix.screen_size("Physical size: 1440x3120\r\nOverride size: 1080x2340\r\n") == (1080, 2340)
    assert flow_matrix.screen_size("Physical size: 1440x3120") == (1440, 3120) and flow_matrix.screen_size("error") is None


def test_an_unreadable_screen_size_refuses(matrix):
    matrix.dev.size = "unknown"
    report = matrix.report("width")
    assert (report["status"], report["failure"]["id"]) == ("refused", "app.matrix_blocked") and matrix.seen == [] and matrix.dev.writes() == []


def test_values_equal_to_the_original_are_not_run_again(matrix):
    matrix.dev.settings[FONT] = "1.30"
    report = matrix.report(values="1.3,2.0")
    assert [row["status"] for row in report["values"]] == ["skipped", "passed"] and len(matrix.seen) == 2
    matrix.snap = matrix.snap.with_name("second.json")
    report = matrix.report(values="1.3")
    assert (report["status"], report["exit_code"], report["baseline"]) == ("unchanged", 2, None)
    assert len(matrix.seen) == 2 and not matrix.snap.exists()


# -- failing runs -----------------------------------------------------------


def test_a_failed_first_run_changes_nothing(matrix):
    matrix.fails_at = lambda state: True
    report = matrix.report()
    assert (report["status"], report["exit_code"], report["failure"]["id"]) == ("blocked", 1, "app.matrix_blocked")
    assert len(matrix.seen) == 1 and matrix.dev.writes() == [] and not matrix.snap.exists()
    assert {row["status"] for row in report["values"]} == {"not_run"}


def test_the_other_values_still_run_after_one_fails(matrix):
    matrix.fails_at = lambda state: state["font"] == "1.0"
    result = matrix.invoke()
    assert result.exit_code == 1 and [state["font"] for state in matrix.seen] == ["1.15", "0.85", "1.0", "1.3", "2.0"]
    for line in ("original 1.15: passed", "font-size 0.85: passed", "font-size 1.0: failed at step 2 (Submit)", "font-size 2.0: passed",
                 "original 1.15 restored", "Result: failed. The flow passed at your own value and did not pass at 1 of 4 other values."):
        assert line in result.stdout.splitlines()
    assert "caused" not in result.stdout and matrix.dev.settings[FONT] == "1.15"


def test_a_crash_at_one_value_fails_it(matrix):
    def crash():
        matrix.crash = {**matrix.crash, "kind": "java_crash"}

    matrix.on_run[4] = crash
    report = matrix.report()
    assert report["status"] == "failed" and [row["status"] for row in report["values"]] == ["passed"] * 3 + ["crashed"]


def test_missing_crash_records_never_pass(matrix):
    matrix.crash = {**matrix.crash, "kind": "unknown"}
    report = matrix.report()
    assert (report["status"], report["exit_code"], report["failure"]["id"]) == ("inconclusive", 2, "app.matrix_inconclusive")


@pytest.mark.parametrize("nth", [1, 3])
def test_a_value_the_phone_does_not_take_stops_the_test(matrix, nth):
    def before_write(shell):
        if len(matrix.dev.writes()) == nth:
            matrix.dev.ignore.add("settings")
        elif shell[-1] == "1.15":
            matrix.dev.ignore.clear()

    matrix.dev.before_write = before_write
    report = matrix.report()
    assert (report["status"], report["failure"]["id"]) == ("blocked", "devopts.readback_failed")
    assert report["restore"]["status"] == "restored" and matrix.dev.settings[FONT] == "1.15" and len(matrix.seen) == nth
    assert [row["status"] for row in report["values"]] == ["passed"] * (nth - 1) + ["not_finished"] + ["not_run"] * (4 - nth)


def test_a_screen_that_did_not_get_that_wide_is_a_gap(matrix):
    matrix.screen_width = 914.3  # the phone was turned on its side
    report = matrix.report("width", "360")
    assert report["status"] == "inconclusive" and report["gaps"] == ["At width 360 the screen was 914.3 dp wide where the run ended."]


# -- Ctrl+C and a killed process --------------------------------------------


@pytest.mark.parametrize("number", range(5))
def test_ctrl_c_during_any_run(matrix, number):
    matrix.on_run[number] = lambda: signal.raise_signal(signal.SIGINT)
    report = matrix.report()
    assert (report["status"], report["exit_code"]) == ("cancelled", 130) and len(matrix.seen) == number + 1
    assert matrix.dev.settings[FONT] == "1.15" and matrix.snap.exists() == (number > 0)


def at_each_point(matrix, monkeypatch, number, act):
    """Call `act` at one of the points between the first save and the end: after a save, or after the phone took a write."""
    points = []

    def reached(what):
        points.append(what)
        if len(points) - 1 == number:
            act()

    create, save, settings = dev_options._create_snapshot, dev_options._save_snapshot, matrix.dev._settings

    def answer(args, body):
        result = settings(args, body)
        if "put" in body:
            reached("write")
        return result

    monkeypatch.setattr(dev_options, "_create_snapshot", lambda *a: (create(*a), reached("create")))
    monkeypatch.setattr(dev_options, "_save_snapshot", lambda *a: (save(*a), reached("save")))
    monkeypatch.setattr(matrix.dev, "_settings", answer)
    return points


# Two values: create, then save-write-save for each, then save-write-save-save for the restore.
POINTS = 11


@pytest.mark.parametrize("number", range(POINTS))
def test_ctrl_c_at_every_point_restores(matrix, monkeypatch, number):
    points = at_each_point(matrix, monkeypatch, number, lambda: signal.raise_signal(signal.SIGINT))
    report = matrix.report(values="0.85,2.0")
    assert len(points) > number and report["status"] == "cancelled" and report["restore"]["status"] in {"restored", "not_needed"}
    assert matrix.dev.settings[FONT] == "1.15" and matrix.saved()["status"] == "restored"


@pytest.mark.parametrize("number", range(POINTS))
def test_a_killed_run_is_put_back_by_the_recovery_command(matrix, monkeypatch, number):
    def kill():
        raise Killed

    with monkeypatch.context() as patch:
        points = at_each_point(matrix, patch, number, kill)
        with pytest.raises(Killed):
            flow_matrix.matrix_run(SERIAL, PKG, matrix.file, "font-size", "0.85,2.0", matrix.snap)
    assert len(points) == number + 1
    result = matrix.recover()
    assert result.exit_code == 0, result.output
    assert matrix.dev.settings[FONT] == "1.15" and matrix.saved()["status"] == "restored"


def test_the_points_above_are_all_of_them(matrix, monkeypatch):
    points = at_each_point(matrix, monkeypatch, -1, lambda: None)
    assert matrix.report(values="0.85,2.0")["status"] == "passed" and len(points) == POINTS


@pytest.mark.parametrize("axis,field,original", [("dark-mode", "night", "yes"), ("width", "density", None), ("width", "density", 408)])
def test_a_killed_run_of_a_command_setting_is_recoverable_too(matrix, axis, field, original):
    def kill():
        raise Killed

    matrix.dev.night, matrix.dev.density_override = "yes", original if axis == "width" else None
    matrix.on_run[1] = kill
    with pytest.raises(Killed):
        flow_matrix.matrix_run(SERIAL, PKG, matrix.file, axis, None, matrix.snap)
    assert matrix.dev.state()[field] != original
    second = matrix.snap.with_name("second.json")
    report = matrix.report(axis, **{"--snapshot": str(second)})
    assert report["failure"]["id"] == "devopts.snapshot_pending" and str(matrix.snap) in report["error"]
    assert matrix.recover().exit_code == 0 and matrix.dev.state()[field] == original


# -- someone else, or another phone -----------------------------------------


@pytest.mark.parametrize("number", [1, 2])
def test_a_value_someone_else_set_is_left_alone_and_ends_the_test(matrix, number):
    matrix.on_run[number] = lambda: matrix.dev.settings.update({FONT: "1.7"})
    report = matrix.report()
    assert (report["status"], report["failure"]["id"]) == ("restore_conflict", "devopts.restore_conflict")
    assert matrix.dev.settings[FONT] == "1.7" and len(matrix.seen) == number + 1
    assert report["restore"]["recovery_command"].startswith("adapt dev-options restore -s SERIAL1 --snapshot ")


def test_someone_else_putting_the_original_back_is_a_gap(matrix):
    matrix.on_run[2] = lambda: matrix.dev.settings.update({FONT: "1.15"})
    report = matrix.report()
    assert report["status"] == "inconclusive" and report["restore"]["status"] == "restored" and len(matrix.dev.writes()) == 2
    assert report["gaps"] == ["Something else changed the setting during the run at font-size 1.0.", "2 of 4 values were not run."]


def test_a_change_between_two_values_is_never_overwritten(matrix, monkeypatch):
    check = rapid._read_app

    def read_app(*args):
        if len(matrix.seen) == 2:
            matrix.dev.settings[FONT] = "1.7"
        return check(*args)

    monkeypatch.setattr(rapid, "_read_app", read_app)
    report = matrix.report()
    assert report["status"] == "restore_conflict" and matrix.dev.settings[FONT] == "1.7" and len(matrix.seen) == 2


def test_a_change_during_the_first_run_blocks(matrix):
    matrix.on_run[0] = lambda: matrix.dev.settings.update({FONT: "1.7"})
    report = matrix.report()
    assert report["status"] == "blocked" and matrix.dev.settings[FONT] == "1.7" and matrix.dev.writes() == []


def test_an_app_update_ends_the_test_and_restores(matrix):
    matrix.on_run[1] = lambda: matrix.app.update(metadata={"version_code": 43})
    report = matrix.report()
    assert report["status"] == "inconclusive" and len(matrix.seen) == 2 and matrix.dev.settings[FONT] == "1.15"
    assert report["gaps"][0] == "Your app was updated or reinstalled during the test."


def test_a_phone_that_is_gone_ends_the_test_and_can_be_restored_later(matrix):
    def unplugged():
        matrix.dev.fail = lambda shell: "error: device not found"

    matrix.on_run[2] = unplugged
    report = matrix.report()
    assert (report["status"], report["failure"]["id"]) == ("not_restored", "app.matrix_not_restored") and len(matrix.seen) == 3
    assert matrix.dev.settings[FONT] == "1.0"
    matrix.dev.fail = lambda shell: None
    assert matrix.recover().exit_code == 0 and matrix.dev.settings[FONT] == "1.15"


def test_another_phone_is_never_written_to(matrix):
    matrix.on_run[1] = lambda: setattr(matrix.dev, "serialno", "other-phone")
    report = matrix.report()
    assert (report["status"], report["failure"]["id"]) == ("not_restored", "devopts.identity_mismatch") and len(matrix.dev.writes()) == 1


# -- refusals ---------------------------------------------------------------


@pytest.mark.parametrize("night,failure_id", [
    ("auto", "devopts.unsupported_state"), ("custom", "devopts.unsupported_state"), ("custom_schedule", "devopts.unsupported_state"),
    ("custom_bedtime", "devopts.unsupported_state"), ("sunrise", "devopts.setting_malformed"), ("yes\nextra", "devopts.setting_malformed")])
def test_a_theme_that_is_not_plainly_light_or_dark_is_refused(matrix, night, failure_id):
    matrix.dev.night = night
    report = matrix.report("dark-mode")
    assert (report["status"], report["exit_code"], report["failure"]["id"]) == ("refused", 2, failure_id)
    assert matrix.seen == [] and matrix.dev.writes() == [] and not matrix.snap.exists()


@pytest.mark.parametrize("axis,values", [
    ("font-size", "0.8"), ("font-size", "2.1"), ("font-size", "-1"), ("font-size", "big"), ("font-size", ""), ("font-size", "1.0,"),
    ("font-size", "1e0"), ("animator", "10.5"), ("animator", "-0"), ("dark-mode", "auto"), ("dark-mode", "YES"), ("width", "319"),
    ("width", "841"), ("width", "360.5"), ("width", "360dp"), ("font-size", "0.9,1.1,1.2,1.3,1.4,1.5,1.6"), ("rtl", None)])
def test_values_outside_the_range_are_refused_without_the_phone(matrix, monkeypatch, axis, values):
    monkeypatch.setattr(dev_options, "resolve_adb", lambda: pytest.fail("the phone was contacted"))
    report = matrix.report(axis, values)
    assert (report["status"], report["failure"]["id"]) == ("refused", "app.matrix_options_invalid") and not matrix.snap.exists()


def test_repeated_values_run_once():
    assert parse_values(AXES["font-size"], "1.3, 1.30,2") == ["1.3", "2"]


def test_a_density_outside_the_safe_range_is_refused(matrix):
    matrix.dev.size, matrix.dev.density_physical = "480x800", 160
    report = matrix.report("width", "840")
    assert report["failure"]["id"] == "app.matrix_options_invalid" and matrix.dev.writes() == [] and matrix.seen == []


def test_an_existing_snapshot_file_is_kept(matrix):
    matrix.snap.write_text("keep", encoding="utf-8")
    assert matrix.report()["failure"]["id"] == "devopts.snapshot_exists" and matrix.snap.read_text(encoding="utf-8") == "keep"


def test_without_yes_it_only_previews(matrix, monkeypatch):
    monkeypatch.setattr(dev_options, "resolve_adb", lambda: pytest.fail("the phone was contacted"))
    report = matrix.report("width", yes=())
    assert (report["status"], report["device_access"], report["values"]) == ("preview", False, ["360", "411", "600"])
    result = matrix.invoke(yes=())
    assert result.exit_code == 0 and "3. Run the flow at font-size 0.85, 1.0, 1.3, 2.0." in result.stdout and not matrix.snap.exists()


# -- the snapshot -----------------------------------------------------------


def test_trial_profiles_have_an_exact_restore_and_cannot_be_applied_by_name(matrix):
    assert {item.axis.profile for item in AXES.values()} == set(dev_profiles.TRIAL_PROFILE_BY_NAME)
    for profile in dev_profiles.TRIAL_PROFILES:
        assert profile.restore_exactness == "exact" and len(profile.steps) == 1 and profile.name not in dev_profiles.PROFILE_BY_NAME
        with pytest.raises(DevOptionsError) as caught:
            dev_options.apply_profile(profile.name, SERIAL, matrix.snap, adb_path="adb")
        assert caught.value.kind == "invalid_profile"


def test_every_default_value_is_allowed(matrix):
    for chosen in AXES.values():
        assert parse_values(chosen, ",".join(chosen.defaults)) == list(chosen.defaults)


@pytest.mark.parametrize("change", [
    {"applied_value": "3.0"}, {"previous_value": "9"}, {"previous_value": 1}, {"key": "show_touches"}, {"extra": 1}, {"user": 0}])
def test_an_edited_snapshot_is_refused(matrix, change):
    def kill():
        raise Killed

    matrix.on_run[2] = kill
    with pytest.raises(Killed):
        flow_matrix.matrix_run(SERIAL, PKG, matrix.file, "font-size", None, matrix.snap)
    document = matrix.saved()
    assert document["schema_version"] == 3 and document["settings"][0]["previous_value"] == "0.85"
    document["settings"][0].update(change)
    matrix.snap.write_text(json.dumps(document), encoding="utf-8")
    writes = len(matrix.dev.writes())
    assert matrix.recover().exit_code == 1 and len(matrix.dev.writes()) == writes


def test_the_earlier_value_counts_only_after_a_cut_off_write(matrix):
    def meddle():
        matrix.dev.settings[FONT] = "0.85"  # someone sets the value ADAPT wrote before this one

    matrix.on_run[2] = meddle
    assert matrix.report()["status"] == "restore_conflict" and matrix.dev.settings[FONT] == "0.85"


# -- the screen where a run ended -------------------------------------------


def displays(size="1440x3120", init=560, base=448, bars="statusBars", nav="navigationBars", visible="true"):
    override = f" base={size} {base}dpi" if base else ""
    width, height = size.split("x")
    return "\r\n".join([
        "WINDOW MANAGER DISPLAY CONTENTS (dumpsys window displays)", "  Display: mDisplayId=0 (organized)",
        f"    init={size} {init}dpi mMinSizeOfResizeableTaskDp=220{override} cur={size} app={size} rng=1440x1440-3120x3120",
        f"        InsetsSource id=d3510000 type={bars} frame=[0,0][{width},144] visible={visible} flags= sideHint=TOP boundingRects=null",
        f"        mSource=InsetsSource id=17d00001 type={nav} frame=[0,3053][{width},{height}] visible={visible} flags=SUPPRESS_SCRIM",
        "        InsetsSource id=3 type=ime frame=[0,2000][1440,3120] visible=true flags= sideHint=BOTTOM",
        "  Display: mDisplayId=7 (organized)", "    init=100x100 160dpi cur=100x100 app=100x100",
        "        InsetsSource id=9 type=statusBars frame=[0,0][100,9] visible=true flags="])


STATUS, NAVIGATION = (0, 0, 1440, 144), (0, 3053, 1440, 3120)


@pytest.mark.parametrize("options,bars,width", [
    ({}, [STATUS, NAVIGATION], 514.3), ({"base": None}, [STATUS, NAVIGATION], 411.4), ({"visible": "false"}, [], 514.3),
    ({"bars": "ITYPE_STATUS_BAR", "nav": "ITYPE_NAVIGATION_BAR"}, [STATUS, NAVIGATION], 514.3), ({"bars": "x", "nav": "y"}, None, 514.3)])
def test_bars_and_width_come_from_the_phones_own_screen(options, bars, width):
    assert flow_matrix.read_bars(displays(**options).replace("\r\n", "\n")) == (bars, width)
    assert flow_matrix.read_bars("") == (None, None)


def node(bounds, children="", package=PKG, cls="android.view.View", **more):
    attributes = "".join(f' {key.replace("_", "-")}="{value}"' for key, value in more.items())
    return f'<node class="{cls}" package="{package}" bounds="{bounds}"{attributes}>{children}</node>'


def dump(*children, **root):
    return ("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\">"
            + node("[0,0][1440,3120]", "".join(children), **root) + "</hierarchy>UI hierchary dumped to: /dev/tty\r\n")


def check(*children, bars=(STATUS, NAVIGATION), secrets=(), **root):
    found = flow_matrix.check_controls(dump(*children, **root), PKG, None if bars is None else list(bars), secrets)
    return {key: (value["names"] if isinstance(value, dict) else value) for key, value in found.items() if key in ("outside_safe_area", "no_size")}


def test_controls_under_a_bar_and_without_a_size():
    found = check(node("[100,3000][700,3100]", node("[120,3010][300,3060]", text="Submit"), clickable="true"),
                  node("[0,3060][200,3120]", clickable="true", resource_id=f"{PKG}:id/hidden"),
                  node("[100,2900][700,3053]", clickable="true", text="Fits"), node("[0,0][300,100]", text="Only a title"),
                  node("[0,0][0,0]", clickable="true", content_desc="Close"), node("[5,5][5,90]", text="Not clickable"))
    assert found == {"outside_safe_area": ["Submit", "hidden"], "no_size": ["Close"]}


def test_a_control_past_the_edge_of_the_window_counts():
    assert check(node("[1400,500][1500,600]", clickable="true", text="Next"))["outside_safe_area"] == ["Next"]


def test_lists_backgrounds_parts_and_other_apps_do_not_count():
    under = "[0,3060][300,3120]"
    assert check(node("[0,144][1440,3120]", node(under, clickable="true", text="Row"), scrollable="true"),
                 node(under, clickable="true", text="Theirs", package="com.example.other")) == {"outside_safe_area": [], "no_size": []}
    assert check(node(under, node(under, checkable="true", text="Part"), clickable="true", text="Whole"), clickable="true")["outside_safe_area"] == ["Whole"]


def test_typed_text_is_never_named():
    field = {"cls": "android.widget.EditText", "text": "typed secret", "resource_id": f"{PKG}:id/email"}
    found = check(node("[0,3060][300,3120]", **field), node("[300,3060][600,3120]", clickable="true", text="Hello Alex"), secrets=["Alex"])
    assert found["outside_safe_area"] == ["email", "Hello <redacted:4 chars>"]


def test_unknown_bars_are_not_reported_as_no_problem():
    found = flow_matrix.check_controls(dump(node("[0,3060][300,3120]", clickable="true")), PKG, None)
    assert found["outside_safe_area"] is None and found["reason"] and found["no_size"]["count"] == 0


def test_another_app_in_front_is_unknown():
    assert flow_matrix.check_controls(dump(package="com.example.launcher"), PKG, [])["status"] == "unknown"


@pytest.fixture
def screen(monkeypatch):
    """The two reads `read_screen` makes, with the guard kept."""
    answers = {"xml": dump(node("[0,3060][300,3120]", clickable="true", text="Submit")), "window": displays(), "calls": []}

    def guarded_runner(_adb):
        def run(argv, **_kwargs):
            answers["calls"].append(argv[3:])
            if isinstance(answers["xml"], Exception):
                raise answers["xml"]
            return subprocess.CompletedProcess(argv, 0, answers["xml"], "")
        return run

    monkeypatch.setattr(flow_matrix.cli_flow, "_mcp_tools", lambda: type("Tools", (), {"guarded_runner": staticmethod(guarded_runner)}))
    monkeypatch.setattr(flow_matrix, "_guard_and_run", lambda adb, serial, args, **k: {"status": "observed", "stdout": answers["window"]})
    return answers


def test_reading_the_screen_writes_no_file_on_the_phone(screen):
    found = flow_matrix.read_screen(Path("adb"), SERIAL, PKG, [])
    assert found["outside_safe_area"] == {"count": 1, "names": ["Submit"]} and found["screen_width_dp"] == 514.3
    assert screen["calls"] == [["exec-out", "uiautomator", "dump", "/dev/tty"]]


@pytest.mark.parametrize("xml,reason", [
    ("ERROR: could not get idle state.", "The screen kept changing, so it could not be read."), ("<hierarchy><node", "The screen could not be read."),
    ("", "The screen could not be read."), (UiDumpError("failed", "x"), "The screen could not be read."),
    (OSError("private"), "The screen could not be read.")])
def test_a_screen_that_cannot_be_read_is_unknown(screen, xml, reason):
    screen["xml"] = xml
    found = flow_matrix.read_screen(Path("adb"), SERIAL, PKG, [])
    assert (found["status"], found["reason"], found["screen_width_dp"]) == ("unknown", reason, 514.3)


def test_the_line_names_the_controls(matrix, monkeypatch):
    found = {**SCREEN, "outside_safe_area": {"count": 1, "names": ["Submit"]}, "no_size": {"count": 7, "names": ["a", "b", "c", "d", "e"]}, "screen_width_dp": 411.0}
    monkeypatch.setattr(flow_matrix, "read_screen", lambda *a: found)
    matrix.fails_at = lambda state: state["font"] == "2.0"
    assert ("font-size 2.0: failed at step 2 (Submit), 1 control outside the safe area (Submit), 7 controls without a size (a, b, c, d, e, ...)"
            in matrix.invoke(values="2.0").stdout.splitlines())
    monkeypatch.setattr(flow_matrix, "read_screen", lambda *a: {"status": "unknown", "reason": "x", "screen_width_dp": None})
    assert "font-size 2.0: failed at step 2 (Submit), controls not checked" in matrix.invoke(
        values="2.0", **{"--snapshot": str(matrix.snap.with_name("second.json"))}).stdout.splitlines()


# -- the report and its guidance --------------------------------------------


def test_the_report_is_one_json_object_without_identity(matrix):
    result = matrix.invoke("font-size", "2.0", "--json")
    report = json.loads(result.stdout)
    assert (report["schema_version"], report["axis"], report["original_label"], report["snapshot"]) == (1, "font-size", "1.15", str(matrix.snap))
    assert "Not checked: cut-off text" in report["note"] and "fixed points" not in report["note"]
    assert matrix.dev.serialno not in result.stdout and matrix.dev.fingerprint not in result.stdout


def test_a_flow_that_taps_fixed_points_says_so(matrix):
    matrix.write_flow(steps=[{"tool": "app_launch", "args": {"package": PKG}}, {"tool": "tap", "args": {"x": 5, "y": 5}}])
    assert "This flow taps or swipes at fixed points" in matrix.report(values="2.0")["note"]


def test_the_phone_is_reserved_long_enough_under_its_own_name(matrix, monkeypatch):
    asked = []
    reserve = trial_run.reserve
    monkeypatch.setattr(trial_run, "reserve", lambda identity, **options: asked.append(options) or reserve(identity, **options))
    matrix.report()
    assert asked == [{"client": "adapt flow matrix", "seconds": 5 * flow_matrix.RUN_SECONDS}]


def test_every_failure_has_guidance():
    for name in ("options_invalid", "blocked", "failed", "inconclusive", "not_restored"):
        assert failure_guide.GUIDES[f"app.matrix_{name}"].help_topic == "flow"
    assert TrialError.failure_id == "app.trial_options_invalid"
