"""A capture `since` a mark says from when on the phone really still has the log (offline)."""

from __future__ import annotations

from datetime import datetime

import pytest

from adapt_adb import diagnostics as diag
from adapt_adb import log_coverage
from adapt_adb.safety import ForbiddenArgv, validate_adb_args

NOW = datetime(2026, 12, 26, 21, 0, 0)
MARK = "12-26 20:47:47.000"
SIZES = ("main: ring buffer is 256 KiB (253 KiB consumed, 952 KiB readable), max entry is 5120 B, max payload is 4068 B\r\n"
         "crash: ring buffer is 256 KiB ({crash} KiB consumed, 140 KiB readable), max entry is 5120 B, max payload is 4068 B\r\n")


class Log:
    """Answers `logcat -d -b BUFFER ... -m 1` and `-g` like a phone, with CRLF line ends."""

    def __init__(self, crash_used: int = 71, **oldest: str | None) -> None:
        self.oldest, self.crash_used, self.calls = oldest, crash_used, []

    def __call__(self, args: list[str]) -> str | None:
        validate_adb_args(args)  # every question passes the ordinary guard
        self.calls.append(args)
        if "-g" in args:
            return SIZES.format(crash=self.crash_used)
        buffer = args[args.index("-b") + 1]
        first = self.oldest[buffer]
        return first if not first else f"--------- beginning of {buffer}\r\n{first}  955  1745 I Example: hello\r\n"


def measure(log: Log, *buffers: str, since: str = MARK, **options):
    return log_coverage.measure(log, buffers, since, now=NOW, **options)


def test_a_log_that_reaches_back_is_complete():
    report = measure(Log(main="2026-12-26 20:40:00.500", crash=""), "main", "crash")
    assert report == {"coverage": "complete", "oldest_available": "12-26 20:40:00.500"}


def test_a_wrapped_main_buffer_is_a_gap_that_names_the_missing_stretch():
    report = measure(Log(main="2026-12-26 20:52:36.120", crash=""), "main", "crash")
    assert report["coverage"] == "gap" and report["oldest_available"] == "12-26 20:52:36.120"
    gap = report["coverage_gap"]
    assert (gap["from"], gap["to"], gap["buffers"]) == (MARK, "12-26 20:52:36.120", ["main"])
    assert "unknown, not absent" in gap["message"]


def test_a_late_first_crash_is_a_gap_only_when_its_ring_was_filled():
    late = {"main": "2026-12-26 20:40:00.000", "crash": "2026-12-26 20:50:00.000"}
    assert measure(Log(crash_used=71, **late), "main", "crash")["coverage"] == "unknown"
    assert measure(Log(crash_used=240, **late), "main", "crash")["coverage_gap"]["buffers"] == ["crash"]


@pytest.mark.parametrize("answer", [None, "logcat: unexpected answer\n"])
def test_an_unreadable_buffer_is_unknown_never_complete(answer):
    log = Log(main="2026-12-26 20:40:00.000", crash="")
    report = log_coverage.measure(lambda a: answer if "crash" in a else log(a), ["main", "crash"], MARK, now=NOW)
    assert report == {"coverage": "unknown"}


def test_a_mark_from_before_new_year_and_an_unset_clock_are_compared_with_their_year():
    new_year = datetime(2027, 1, 1, 0, 20)
    log = Log(main="2027-01-01 00:05:00.000")
    assert log_coverage.measure(log, ["main"], "12-31 23:50:00.000", now=new_year)["coverage"] == "gap"
    # Entries from before the phone had set its clock are older than any mark.
    assert measure(Log(main="1970-01-01 00:00:05.000"), "main")["coverage"] == "complete"


def test_seconds_since_1970_are_compared_as_such():
    log = Log(main="         1794543300.250", system="1794543200.000", crash="")
    report = log_coverage.measure(log, log_coverage.DEFAULT_BUFFERS, "1794543280.000", epoch=True)
    assert report["coverage"] == "gap" and report["coverage_gap"]["to"] == "1794543300.250"
    assert report["coverage_gap"]["buffers"] == ["main"]


def test_diagnostic_logs_report_the_gap(monkeypatch):
    identity = diag.dev_options.DeviceIdentity("physical", "build", 10)
    monkeypatch.setattr(diag.dev_options, "_resolve_adb_path", lambda p: "adb")
    monkeypatch.setattr(diag.dev_options, "_read_identity", lambda *a: identity)
    monkeypatch.setattr(diag.dev_options, "_run_adb", lambda *a: "1794543400")
    log = Log(main="1794543300.000", system="1794543000.000", crash="")
    monkeypatch.setattr(diag, "_read_logs", lambda argv: "" if "-T" in argv else log(argv[3:]))
    report = diag.capture_diagnostics("phone", topic="window")
    assert report["lines"] == [] and report["coverage"] == "gap" and report["coverage_gap"]["from"] == "1794543280.000"


@pytest.mark.parametrize("args", [
    ["logcat", "-g"], ["logcat", "-g", "-b", "main"], ["logcat", "-b", "main,crash", "-g"], ["shell", "logcat", "-g"],
])
def test_asking_for_the_buffer_sizes_is_allowed(args):
    assert validate_adb_args(args) == args


@pytest.mark.parametrize("args", [
    ["logcat", "-G", "1M"], ["logcat", "-g", "-c"], ["logcat", "-g", "*:E"], ["logcat", "-g", "-b"], ["logcat", "-g", "-g"],
    ["logcat", "-g", "-f", "/sdcard/x"], ["logcat", "-b", "main"], ["shell", "logcat", "-g", "-G", "1M"],
])
def test_near_misses_of_the_size_question_stay_refused(args):
    with pytest.raises(ForbiddenArgv):
        validate_adb_args(args)
