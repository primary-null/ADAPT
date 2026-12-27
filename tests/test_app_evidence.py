"""Crash evidence, performance snapshots and screen recording. Offline: every adb call is faked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from adapt_adb import app_evidence as ev
from adapt_adb import cli_evidence, safety

FIXTURES = Path(__file__).parent / "fixtures" / "app_evidence"
ADB = Path("adb")
PKG = "com.example.app"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


def _real(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _log(lines: list[str], *, stamp: str = "12-25 10:00:00.000", tag: str = "AndroidRuntime", pid: int = 4242) -> str:
    return "\n".join(f"{stamp}  {pid}  {pid} E {tag}: {line}" for line in lines) + "\n"


JAVA_CRASH = _log([
    "FATAL EXCEPTION: main",
    f"Process: {PKG}, PID: 4242",
    "java.lang.IllegalStateException: Cart is empty",
    "\tat android.os.Handler.dispatchMessage(Handler.java:106)",
    f"\tat {PKG}.CartActivity.onCreate(CartActivity.kt:42)",
    f"\tat {PKG}.Main.run(Main.kt:7)",
    "Caused by: java.lang.NullPointerException",
    "\t... 8 more",
])
EXIT_CRASH = f"""ACTIVITY MANAGER PROCESS EXIT INFO (dumpsys activity exit-info)
  package: {PKG}
        ApplicationExitInfo #0:
          timestamp=2026-12-25 10:00:00.120 pid=4242 realUid=10234 packageUid=10234 definingUid=10234 user=0
          process={PKG} reason=4 (APP CRASH(EXCEPTION)) subreason=0 (UNKNOWN) status=0
          importance=100 pss=0.00 rss=0.00 description=crash state=empty trace=null
"""


class FakeAdb:
    """Answers by the words of the command and checks each one against ADAPT's safety rules."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        args = [str(a) for a in argv[1:]]
        safety.validate_adb_args(args)
        assert args[:2] == ["-s", "SER"]
        self.calls.append(args[2:])
        joined = " ".join(args[2:])
        for words, answer in self.answers.items():
            if words in joined:
                if isinstance(answer, BaseException):
                    raise answer
                if callable(answer):
                    answer = answer(args[2:])
                out, err, code = answer if isinstance(answer, tuple) else (answer, "", 0)
                return subprocess.CompletedProcess(argv, code, out, err)
        raise AssertionError(f"unexpected adb call: {joined}")


def _crash(sdk: str = "36", exit_info: Any = "", log: Any = "", **kwargs: Any) -> dict[str, Any]:
    fake = FakeAdb({"ro.build.version.sdk": sdk, "exit-info": exit_info, "logcat": log})
    return ev.crash_report(ADB, "SER", PKG, runner=fake, **kwargs)


# Crash ---------------------------------------------------------------------


def test_java_crash_names_the_first_app_frame() -> None:
    report = _crash(exit_info=EXIT_CRASH, log=JAVA_CRASH)
    assert report["kind"] == "java_crash" and report["pid"] == 4242
    assert report["exception_class"] == "java.lang.IllegalStateException"
    assert report["message"] == "Cart is empty"
    assert report["first_app_frame"] == f"{PKG}.CartActivity.onCreate(CartActivity.kt:42)"
    assert report["first_app_frame_index"] == 1
    assert report["mutations"] == []


def test_an_app_that_crashed_with_a_security_exception_is_not_a_refusal() -> None:
    log = _log(["FATAL EXCEPTION: main", f"Process: {PKG}, PID: 4242", "java.lang.SecurityException: Permission denied",
                f"\tat {PKG}.Main.run(Main.kt:7)"])
    exit_info = EXIT_CRASH.replace("description=crash", "description=java.lang.SecurityException: not permitted")
    report = _crash(exit_info=exit_info, log=log)
    assert report["kind"] == "java_crash"
    assert report["exception_class"] == "java.lang.SecurityException"
    assert report["sources"] == {"exit_info": "observed", "logcat_crash": "observed"}


def test_a_refused_dump_is_reported_and_never_read_as_no_crash() -> None:
    report = _crash(exit_info="Permission Denial: can't dump ActivityManager from pid=1", log="")
    assert report["sources"]["exit_info"] == "denied"
    assert report["kind"] == "unknown"


def test_another_apps_crash_is_ignored() -> None:
    other = JAVA_CRASH.replace(f"Process: {PKG},", "Process: com.example.apple,")
    assert _crash(log=other)["kind"] == "none_found"


def test_since_excludes_earlier_crashes() -> None:
    assert _crash(exit_info=EXIT_CRASH, log=JAVA_CRASH, since="12-25 10:00:05.000")["kind"] == "none_found"
    assert _crash(exit_info=EXIT_CRASH, log=JAVA_CRASH, since="12-25 09:59:59.000")["kind"] == "java_crash"


def test_the_newer_of_two_incidents_wins() -> None:
    anr = EXIT_CRASH.replace("10:00:00.120 pid=4242", "11:30:00.000 pid=5000").replace(
        "reason=4 (APP CRASH(EXCEPTION))", "reason=6 (ANR)")
    report = _crash(exit_info=anr, log=JAVA_CRASH)
    assert report["kind"] == "anr" and report["pid"] == 5000 and report["frames"] == []


def test_native_crash() -> None:
    log = _log([
        "*** *** *** *** *** *** *** *** *** *** *** *** *** *** *** ***",
        f"pid: 4242, tid: 4250, name: worker  >>> {PKG} <<<",
        "signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0",
        "      #00 pc 0000000000012345  /system/lib64/libc.so (abort+12)",
        f"      #01 pc 0000000000000abc  /data/app/~~x==/{PKG}-y==/lib/arm64/libgame.so (tick+4)",
    ], tag="DEBUG")
    report = _crash(log=log)
    assert report["kind"] == "native_crash" and report["exception_class"] == "SIGSEGV"
    assert "libgame.so" in report["first_app_frame"]


def test_long_stacks_and_device_text_are_bounded() -> None:
    log = _log(["FATAL EXCEPTION: main", f"Process: {PKG}, PID: 4242", "java.lang.Error: \x1b[31m" + "x" * 5000,
                *[f"\tat lib.A.m{i}(A.java:{i})" for i in range(80)]])
    report = _crash(log=log)
    assert len(report["frames"]) == ev.MAX_STACK_FRAMES and report["frames_truncated"] is True
    assert len(report["message"]) <= ev.MAX_MESSAGE_CHARS and "\x1b" not in report["message"]


def test_android_10_has_no_exit_info() -> None:
    fake = FakeAdb({"ro.build.version.sdk": "29", "logcat": JAVA_CRASH})
    report = ev.crash_report(ADB, "SER", PKG, runner=fake)
    assert report["sources"]["exit_info"] == "needs_api_30" and report["kind"] == "java_crash"


def test_no_evidence_after_a_timeout_is_unknown() -> None:
    assert _crash(log=subprocess.TimeoutExpired("adb", 1))["kind"] == "unknown"


def test_real_exit_info_without_a_crash() -> None:
    incident, latest = ev.parse_exit_info_records(_real("exit_info_settings_real.txt"), "com.android.settings")
    assert incident is None and latest is not None and latest["reason"] == "USER_REQUESTED"


@pytest.mark.parametrize("kwargs", [{"since": "yesterday"}, {"max_lines": 0}, {"max_lines": True}])
def test_bad_crash_arguments_never_reach_the_phone(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ev.AppEvidenceError):
        ev.crash_report(ADB, "SER", PKG, runner=FakeAdb({}), **kwargs)
    with pytest.raises(ev.AppEvidenceError):
        ev.crash_report(ADB, "SER", "com.example.app; reboot", runner=FakeAdb({}))


# Performance ---------------------------------------------------------------


def test_real_frame_and_memory_dumps() -> None:
    frames = ev.parse_gfxinfo(_real("gfxinfo_systemui_real.txt"), "com.android.systemui")
    assert frames["status"] == "observed" and frames["total_frames"] == 724441 and frames["p99_ms"] == 13
    memory = ev.parse_meminfo(_real("meminfo_settings_real.txt"), "com.android.settings")
    assert (memory["total_pss_kb"], memory["java_heap_kb"], memory["graphics_kb"]) == (18807, 2660, 0)
    idle = ev.parse_gfxinfo(_real("gfxinfo_settings_idle_real.txt"), "com.android.settings")
    assert idle["reason"] == "no_frame_stats" and idle["total_frames"] is None


def test_an_app_that_is_not_running() -> None:
    fake = FakeAdb({"gfxinfo": _real("gfxinfo_not_running_real.txt"), "meminfo": _real("meminfo_not_running_real.txt")})
    report = ev.perf_snapshot(ADB, "SER", "com.android.settings", runner=fake)
    assert report["running"] is False and report["meminfo"]["reason"] == "app_not_running"
    reset = ev.reset_frames(ADB, "SER", "com.android.settings", runner=fake)
    assert reset["ok"] is False and reset["mutations"] == []


def test_damaged_numbers_become_null_not_zero() -> None:
    text = _real("gfxinfo_systemui_real.txt").replace("Total frames rendered: 724441", "Total frames rendered: many")
    frames = ev.parse_gfxinfo(text, "com.android.systemui")
    assert frames["total_frames"] is None and frames["missing_reasons"]["total_frames"] == "malformed_line"
    assert frames["status"] == "partial"


def test_cold_start_stops_then_starts_the_app() -> None:
    fake = FakeAdb({
        "resolve-activity": f"priority=0\n{PKG}/.MainActivity\n", "force-stop": "",
        "am start": f"Status: ok\nLaunchState: COLD\nActivity: {PKG}/.MainActivity\nTotalTime: 412\nWaitTime: 420\nComplete\n",
    })
    report = ev.measure_cold_start(ADB, "SER", PKG, runner=fake)
    assert (report["launch_state"], report["total_time_ms"], report["wait_time_ms"]) == ("COLD", 412, 420)
    assert report["this_time_ms"] is None
    assert [c[:3] for c in fake.calls[1:]] == [["shell", "am", "force-stop"], ["shell", "am", "start"]]


def test_failed_cold_start_is_an_error() -> None:
    fake = FakeAdb({"force-stop": "", "am start": "Error: Activity class does not exist.\n"})
    with pytest.raises(ev.AppEvidenceError, match="Cold start launch failed"):
        ev.measure_cold_start(ADB, "SER", PKG, activity=".Gone", runner=fake)


# Recording -----------------------------------------------------------------


def _pull(data: bytes) -> Any:
    def answer(args: list[str]) -> str:
        Path(args[-1]).write_bytes(data)
        return "1 file pulled"
    return answer


def test_recording_is_saved_and_removed_from_the_phone(tmp_path: Path) -> None:
    fake = FakeAdb({"screenrecord": "", "pull": _pull(MP4), "rm -f": ""})
    out = tmp_path / "clip.mp4"
    report = ev.record_screen(ADB, "SER", out, duration_s=3, runner=fake)
    assert out.read_bytes() == MP4 and report["bytes"] == len(MP4) and report["remote_cleaned_up"] is True
    assert list(tmp_path.iterdir()) == [out]
    assert fake.calls[0][1:4] == ["screenrecord", "--time-limit", "3"]
    assert fake.calls[-1] == ["shell", "rm", "-f", report["remote_temp_path"]]


@pytest.mark.parametrize("answers", [
    {"screenrecord": ("", "encoder failed", 1)},
    {"screenrecord": subprocess.TimeoutExpired("adb", 1)},
    {"screenrecord": KeyboardInterrupt()},
    {"screenrecord": "", "pull": ("", "no such file", 1)},
    {"screenrecord": "", "pull": _pull(b"not a video")},
])
def test_a_failed_recording_leaves_no_files(tmp_path: Path, answers: dict[str, Any]) -> None:
    fake = FakeAdb({**answers, "rm -f": ""})
    with pytest.raises((ev.AppEvidenceError, KeyboardInterrupt)):
        ev.record_screen(ADB, "SER", tmp_path / "clip.mp4", duration_s=3, runner=fake)
    assert list(tmp_path.iterdir()) == []
    assert fake.calls[-1][:3] == ["shell", "rm", "-f"]


def test_recording_never_overwrites_or_runs_long(tmp_path: Path) -> None:
    out = tmp_path / "clip.mp4"
    out.write_bytes(b"mine")
    with pytest.raises(ev.AppEvidenceError, match="overwrite"):
        ev.record_screen(ADB, "SER", out, runner=FakeAdb({}))
    assert out.read_bytes() == b"mine"
    for kwargs in ({"duration_s": 61}, {"duration_s": 0}, {"bit_rate": 1}):
        with pytest.raises(ev.AppEvidenceError):
            ev.record_screen(ADB, "SER", tmp_path / "new.mp4", runner=FakeAdb({}), **kwargs)


# Commands ------------------------------------------------------------------


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> typer.Typer:
    cli = typer.Typer()
    cli.command("crash")(cli_evidence.crash_command)
    cli.command("perf")(cli_evidence.perf_command)
    cli.command("record")(cli_evidence.record_command)
    monkeypatch.setattr(cli_evidence, "resolve_adb", lambda: ADB)
    monkeypatch.setattr(cli_evidence, "preflight_adb_server", lambda *_a, **_k: None)
    monkeypatch.setattr(cli_evidence, "grouped_devices", lambda *_a, **_k: [{"device": "SER", "state": "device"}])
    return cli


def test_crash_command_prints_one_json_object(app: typer.Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeAdb({"ro.build.version.sdk": "36", "exit-info": EXIT_CRASH, "logcat": JAVA_CRASH})
    monkeypatch.setattr(cli_evidence, "_cli_runner", lambda _adb: fake)
    result = CliRunner().invoke(app, ["crash", "--package", PKG, "--json"])
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["schema"] == ev.CRASH_SCHEMA and report["kind"] == "java_crash"
    assert "before sharing" in report["privacy"]
    text = CliRunner().invoke(app, ["crash", "--package", PKG]).output
    assert "[first app frame]" in text


def test_reset_frames_text_output_when_the_app_is_closed(app: typer.Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeAdb({"gfxinfo": _real("gfxinfo_not_running_real.txt")})
    monkeypatch.setattr(cli_evidence, "_cli_runner", lambda _adb: fake)
    result = CliRunner().invoke(app, ["perf", "--package", PKG, "-s", "SER", "--reset-frames"])
    assert "Frame reset: not reset (app_not_running)" in result.output


@pytest.mark.parametrize("argv", [
    ["perf", "--package", PKG, "--cold-start", "--json"],
    ["perf", "--package", PKG, "--reset-frames", "--json"],
    ["record", "--output", "clip.mp4", "--json"],
])
def test_acting_commands_need_a_named_phone(app: typer.Typer, argv: list[str]) -> None:
    result = CliRunner().invoke(app, argv)
    assert result.exit_code == 2
    assert json.loads(result.stdout)["failure"]["id"] == "device.explicit_required"


def test_meminfo_private_dirty_detail_table():
    from adapt_adb.app_evidence import parse_meminfo

    text = """** MEMINFO in pid 123 [com.example.app] **
                   Pss  Private  Private  SwapPss
                 Total    Dirty    Clean    Dirty
        TOTAL    10000     2345     3000       0
 App Summary
           Java Heap: 1000
         Native Heap: 2000
            Graphics: 3000
           TOTAL PSS: 10000
"""
    assert parse_meminfo(text, "com.example.app")["private_dirty_kb"] == 2345
    assert parse_meminfo(text.replace("2345", "bad"), "com.example.app")["private_dirty_kb"] is None
