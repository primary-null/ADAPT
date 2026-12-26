"""Offline checks for the trace-flow command and its fixed SQL."""
from __future__ import annotations

import csv
import io
import json
import re
import signal
import sqlite3
import subprocess
from itertools import count
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import dev_options, safety
from adapt_adb import trace_flow as trace
from adapt_adb.cli import app
from adapt_adb.mcp.leases import LeaseManager

PACKAGE = "com.example.app"
REMOTE = "/data/misc/perfetto-traces/adapt-flow-" + "a" * 32 + ".pftrace"
FAKE_TRACE = b"synthetic trace"
META = (1, 9_000_000_000_000_000_000, 0, 0, 0, 1)
TOTALS = (42, 40, 6, 5, 1, 0, 0, 48_000_000, 90_000_000, 20_000_000, 10_000_000, 60_000_000, 31_000_000)


def _csv(fields, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(fields)
    for row in rows:
        writer.writerow([value if value is not None else "[NULL]" for value in row])
    return out.getvalue().encode()


class FakeAndroid:
    def __init__(self):
        self.actions = []
        self.calls = []
        self.query_count = 0
        self.tracing = False
        self.starts = 0
        self.file = None
        self.staged = None
        self.sessions = 0
        self.locked = False
        self.off = False
        self.older_android = False
        self.animation = b"1.0"
        self.missing_service = False
        self.flow_fails = False
        self.phone_gone = False
        self.no_space = False
        self.transport_gone_on_exit = False
        self.finish_slow = False
        self.late_conflict = False
        self.fail_pull = False
        self.fail_remove = False
        self.query_error = None
        self.meta = META
        self.totals = TOTALS
        self.interrupt_at = None
        self.trace_bytes = FAKE_TRACE
        self.uid = b"10123"

    def interrupt(self, at):
        if self.interrupt_at == at:
            self.interrupt_at = None
            signal.raise_signal(signal.SIGINT)

    def execute(self, argv, **kwargs):
        if argv[0] == "trace_processor_shell":
            return self.query(argv, **kwargs)
        assert argv[:3] == ["adb", "-s", "PHONE"]
        command = argv[3:]
        self.actions.append(command)

        def answer(text=b"", *, code=0, error=b""):
            return subprocess.CompletedProcess(argv, code, text.replace(b"\n", b"\r\n") + b"\r\n", error)

        if self.phone_gone:
            return answer(code=1, error=b"unrelated phone private name")
        if command == ["get-state"]:
            return answer(b"device")
        if command[:1] == ["pull"]:
            assert not self.tracing
            self.interrupt("pull")
            if self.fail_pull:
                return answer(code=1)
            self.staged = Path(command[-1])
            self.staged.write_bytes(self.file)
            return answer()
        assert command[:2] == ["shell", "-T"]
        args = command[2:]
        if args == ["perfetto", "--query"]:
            if self.missing_service:
                return answer(code=1)
            sessions = self.sessions + int(self.tracing)
            if self.late_conflict and self.tracing:
                sessions += 1
            return answer(f"Service: test\nTracing sessions: {sessions} (started: {sessions})\n".encode())
        if args == ["getprop", "ro.serialno"]:
            return answer(b"DEVICE123")
        if args == ["getprop", "ro.build.fingerprint"]:
            return answer(b"example/phone/phone:17/1/2:user/release-keys")
        if args == ["am", "get-current-user"]:
            return answer(b"0")
        if args == ["pm", "list", "packages", "-U", "--user", "0", PACKAGE]:
            return answer(b"package:" + PACKAGE.encode() + b" uid:" + self.uid)
        if args == ["dumpsys", "package", PACKAGE]:
            return answer(b"Packages:\n  Package [com.example.app] (abc):\n    versionCode=42 minSdk=28\n")
        if args == ["dumpsys", "power"]:
            if self.older_android:
                return answer(b"mWakefulness=Awake\nDisplay Power: state=" + (b"OFF" if self.off else b"ON"))
            return answer(b"  mWakefulness=Awake\n  mHoldingDisplaySuspendBlocker=" + (b"false" if self.off else b"true")
                          + b"\nmWakefulness=1")
        if args == ["dumpsys", "window", "policy"]:
            return answer(b"  KeyguardServiceDelegate\n   showing=" + (b"true" if self.locked else b"false"))
        if args[:3] == ["settings", "get", "global"]:
            return answer(self.animation)
        if args == ["cat", "/proc/uptime"]:
            return answer(b"100.25 200.23")
        if args[:2] == ["test", "-x"] or args[:3] == ["test", "!", "-L"]:
            return answer()
        if args[:3] == ["test", "!", "-e"]:
            return answer(code=int(self.file is not None))
        if args[:3] == ["stat", "-c", "%s"]:
            return answer(str(len(self.file)).encode())
        if args[:2] == ["rm", "-f"]:
            assert not self.tracing
            self.interrupt("remove")
            if self.fail_remove:
                return answer(code=1)
            self.file = None
            return answer()
        pytest.fail(f"Unexpected synthetic phone command {args}")

    def query(self, argv, **kwargs):
        assert argv[1] == "-q" and Path(argv[3]).read_bytes() == self.trace_bytes
        self.query_count += 1
        if self.query_error == "slow":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if self.query_error == "failing":
            return subprocess.CompletedProcess(argv, 1, b"", b"com.other.private")
        if self.query_error == "hostile":
            return subprocess.CompletedProcess(argv, 0, _csv(trace.META_FIELDS, [(*META[:-1], "com.other.private\x1b")]), b"")
        sql = Path(argv[2]).read_text()
        if "clock_snapshot" in sql:
            result = _csv(trace.META_FIELDS, [self.meta])
        else:
            indices = re.findall(r"\(([0-9]+), [0-9]+, [0-9]+\)", sql.split("target AS", 1)[0])
            result = _csv(trace.STEP_FIELDS, [(int(index), *self.totals) for index in indices])
        return subprocess.CompletedProcess(argv, 0, result, b"com.other.private")

    def popen(self, argv, *, stderr, **_kwargs):
        assert argv[:6] == ["adb", "-s", "PHONE", "shell", "-T", "perfetto"]
        assert safety.TRACE_FLOW_PATH.fullmatch(argv[-1])
        assert not self.tracing
        self.starts += 1
        self.tracing = not self.no_space
        self.file = None if self.no_space else self.trace_bytes
        if self.no_space:
            stderr.write(b"write failed: No space left on device")
        self.interrupt("start")

        class Client:
            stdin = io.BytesIO()

            def poll(client):
                return None if self.tracing else int(self.no_space)

            def kill(client):
                assert self.finish_slow
                self.finish_slow = False

            def wait(client, *, timeout):
                assert timeout <= 40
                if self.finish_slow:
                    raise subprocess.TimeoutExpired(argv, timeout)
                self.tracing = False
                if self.transport_gone_on_exit:
                    self.phone_gone = True
                return int(self.no_space or self.phone_gone)

        return Client()

    def step(self, tool, args):
        assert self.tracing and args["device"] == "PHONE"
        self.calls.append(tool)
        self.interrupt("flow")
        if tool == "swipe" and self.flow_fails:
            return {"error": "private error from com.other.private"}
        return {"ok": True}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    phone = FakeAndroid()
    monkeypatch.setattr(trace, "preflight_adb_server", lambda *args: None)
    monkeypatch.setattr(trace, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(trace, "locate_tool", lambda _record: {
        "locations": [{"candidate": "trace_processor_shell", "path": "trace_processor_shell"}],
    })
    monkeypatch.setattr(trace.subprocess, "run", phone.execute)
    monkeypatch.setattr(trace.subprocess, "Popen", phone.popen)
    monkeypatch.setattr(trace, "call_step_tool", phone.step)
    monkeypatch.setattr(trace, "LeaseManager", lambda: LeaseManager(tmp_path / "leases"))
    monkeypatch.setattr(trace, "_clock", lambda _phone: (1, 1))
    monkeypatch.setattr(trace, "SETTLE_S", 0)
    monkeypatch.setattr(trace, "_now_ns", count(1_000_000_000, 100_000_000).__next__)
    monkeypatch.setattr(dev_options, "_LOCK_ROOT", tmp_path / "locks")
    flow = tmp_path / "scroll.json"
    flow.write_text(json.dumps({
        "schema": "adapt.flow/1", "name": "Scroll", "package": PACKAGE,
        "steps": [
            {"tool": "tap", "args": {"x": 20, "y": 30}},
            {"tool": "swipe", "label": "com.other.private", "args": {"x1": 15, "x2": 20, "y1": 90, "y2": 15}},
            {"tool": "tap", "args": {"x": 30, "y": 20}},
        ],
    }), encoding="utf-8")
    return phone, flow


def run(fake, **options):
    return trace.trace_flow("PHONE", PACKAGE, flow=fake[1], **{"yes": True, **options})


def test_preflight_and_one_approved_capture(fake):
    phone, flow = fake
    preview = run(fake, yes=False)
    assert preview["status"] == "preview", (preview, phone.actions)
    assert phone.starts == 0 and phone.calls == []
    result = CliRunner().invoke(app, ["app", "trace-flow", "-s", "PHONE", "--package", PACKAGE,
                                      "--flow", str(flow), "--seconds", "10", "--yes", "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    report = json.loads(result.stdout)
    assert result.stderr == ""
    assert "com.other.private" not in result.output
    assert report["schema_version"] == 1 and report["status"] == "measured"
    assert report["clock"] == {"status": "matched", "uncertainty_ms": 0}
    assert phone.starts == 1 and phone.calls == ["tap", "swipe", "tap"]
    assert report["steps"][1]["missed_by_app"] == 5 and report["steps"][1]["missed_by_system"] == 1
    assert report["steps"][1]["main_thread_ms"]["blocked_on_disk"] == 31
    assert report["capture"] == {"stopped": True, "copied": True, "remote_removed": True,
                                 "kept": False, "local_removed": True}
    assert phone.file is None and not phone.staged.exists()


def test_keeps_only_a_requested_trace(fake, tmp_path):
    path = tmp_path / "keep.pftrace"
    report = run(fake, output=path)
    assert report["capture"]["kept"] and path.read_bytes() == FAKE_TRACE
    assert "may contain other apps' process names" in trace._render(report)
    assert run(fake, output=path)["status"] == "refused"
    assert fake[0].starts == 1 and path.read_bytes() == FAKE_TRACE


@pytest.mark.parametrize(("attribute", "failure"), [
    ("locked", "screen"), ("off", "screen"), ("missing_service", "service"),
    ("sessions", "busy"), ("phone_gone", None),
])
def test_preflight_refusals(fake, attribute, failure):
    phone, _ = fake
    setattr(phone, attribute, True)
    report = run(fake)
    expected = f"app.trace_{failure}" if failure else "device.unanswered"
    assert report["failure_id"] == expected
    assert phone.starts == 0 and phone.calls == [] and phone.file is None


@pytest.mark.parametrize("off", [False, True])
def test_older_android_screen_state(fake, off):
    fake[0].older_android, fake[0].off = True, off
    assert run(fake, yes=False)["status"] == ("unknown" if off else "preview")


def test_missing_trace_processor_is_refused_before_contact(fake, monkeypatch):
    monkeypatch.setattr(trace, "locate_tool", lambda _record: {
        "locations": [{"candidate": "perfetto", "path": "perfetto"}],
    })
    assert run(fake)["failure_id"] == "app.trace_tool_missing"
    assert fake[0].actions == []


@pytest.mark.parametrize(("attribute", "value", "failure", "reason"), [
    ("meta", (*META[:-1], 0), "frames", "no_target_frame_track"),
    ("totals", (*TOTALS[:6], 1, *TOTALS[7:]), "frames", "display_off_or_frame_data_incomplete"),
    ("meta", (*META[:4], 1, 1), "loss", "step_not_measured"),
    ("trace_bytes", b"", "empty", "step_not_measured"),
    ("meta", (*META[:3], 1, *META[4:]), "clock", "step_not_measured"),
])
def test_missing_or_contaminated_evidence_is_unknown(fake, attribute, value, failure, reason):
    setattr(fake[0], attribute, value)
    report = run(fake)
    assert report["status"] == "unknown" and report["failure_id"] == f"app.trace_{failure}"
    assert all(step["reason"] == reason and "frames_presented" not in step for step in report["steps"])
    assert report["capture"]["remote_removed"] and fake[0].file is None


def test_a_step_that_draws_nothing_does_not_fail_the_run(fake):
    phone = fake[0]
    query = phone.query

    def first_step_is_still(argv, **kwargs):
        if "clock_snapshot" in Path(argv[2]).read_text():
            return query(argv, **kwargs)
        rows = [(1, 0, *(None,) * 12), (2, *TOTALS), (3, *TOTALS)]
        return subprocess.CompletedProcess(argv, 0, _csv(trace.STEP_FIELDS, rows), b"")

    phone.query = first_step_is_still
    report = run(fake)
    assert (report["status"], report["exit_code"]) == ("measured", 0)
    assert [step["status"] for step in report["steps"]] == ["no_frames", "measured", "measured"]
    assert "Step 1 (tap): your app drew nothing." in trace._render(report)


@pytest.mark.parametrize(("readings", "expected"), [
    ([(0, 100), (40, 160), None, (-30, 70), (10, 90)], (40, 70)),
    ([(0, 100), (200, 300), None, None, None], None), ([None] * 5, None),
])
def test_several_clock_readings_narrow_the_range(monkeypatch, readings, expected):
    remaining = iter(readings)
    monkeypatch.setattr(trace, "_clock_once", lambda _phone: next(remaining))
    assert trace._clock(None) == expected


def test_a_run_without_any_frames_is_not_a_pass(fake):
    fake[0].totals = (0,) + (None,) * 12
    report = run(fake)
    assert report["status"] == "unknown" and report["failure_id"] == "app.trace_frames"


def test_missing_disk_data_and_animations_off(fake):
    fake[0].totals = (*TOTALS[:-1], None)
    fake[0].animation = b"0.0"
    report = run(fake)
    assert report["status"] == "measured" and report["steps"][0]["main_thread_ms"]["blocked_on_disk"] is None
    rendered = trace._render(report)
    assert "waited on disk unknown" in rendered and "animation scale is off" in rendered


def test_failed_flow_copies_and_deletes_once_and_leaves_later_steps_unrun(fake):
    fake[0].flow_fails = True
    report = run(fake)
    assert report["failure_id"] == "app.trace_flow"
    assert fake[0].calls == ["tap", "swipe"]
    assert report["steps"][0]["status"] == "measured" and report["steps"][2]["flow_status"] == "not_run"
    assert report["capture"]["copied"] and report["capture"]["remote_removed"]
    assert "com.other.private" not in trace._render(report)


@pytest.mark.parametrize("point", ["start", "flow", "pull", "remove"])
def test_ctrl_c_finishes_and_confirms_owned_cleanup(fake, point):
    fake[0].interrupt_at = point
    report = run(fake)
    assert report["status"] == "cancelled" and report["exit_code"] == 130
    assert report["capture"]["stopped"] and report["capture"]["copied"] and report["capture"]["remote_removed"]
    assert fake[0].file is None and not fake[0].staged.exists()


@pytest.mark.parametrize(("attribute", "failure", "removed"), [
    ("transport_gone_on_exit", "cleanup", False),
    ("fail_remove", "cleanup", False),
    ("no_space", "storage", True),
    ("fail_pull", "copy", True),
    ("finish_slow", "capture", True),
])
def test_capture_transfer_and_cleanup_failures(fake, attribute, failure, removed):
    setattr(fake[0], attribute, True)
    report = run(fake)
    assert report["status"] == "unknown" and report["failure_id"] == f"app.trace_{failure}"
    assert report["capture"]["remote_removed"] is removed
    if not removed:
        assert safety.TRACE_FLOW_PATH.fullmatch(report["capture"]["remote_path"])


def test_refuses_flow_if_another_session_appears_during_start(fake):
    fake[0].late_conflict = True
    report = run(fake)
    assert report["failure_id"] == "app.trace_busy" and fake[0].calls == []
    assert report["capture"]["remote_removed"] and fake[0].starts == 1


def test_flow_deadline_still_transfers_and_removes_trace(fake, monkeypatch):
    journey = trace._journey

    def expired(phone, steps, deadline, cancel, windows, report):
        journey(phone, steps, deadline - 1000, cancel, windows, report)

    monkeypatch.setattr(trace, "_journey", expired)
    report = run(fake)
    assert report["failure_id"] == "app.trace_flow_timeout" and fake[0].calls == []
    assert report["capture"]["copied"] and report["capture"]["remote_removed"]


def test_unmatched_host_clocks_assign_no_frames(fake, monkeypatch):
    clocks = iter(((0, 5), (10, 15)))
    monkeypatch.setattr(trace, "_clock", lambda _: next(clocks))
    report = run(fake)
    assert report["failure_id"] == "app.trace_clock" and fake[0].query_count == 1
    assert all(step["start_trace_ns"] is None and "frames_presented" not in step for step in report["steps"])


@pytest.mark.parametrize(("problem", "failure"), [
    ("failing", "query"), ("hostile", "query"), ("slow", "query_timeout"),
])
def test_processor_failures_are_bounded_and_private(fake, problem, failure):
    fake[0].query_error = problem
    report = run(fake)
    assert report["failure_id"] == f"app.trace_{failure}"
    assert report["capture"]["remote_removed"] and not fake[0].staged.exists()
    assert "com.other.private" not in str(report)


@pytest.mark.parametrize(("first", "last", "expected"), [
    ((0, 10), (4, 20), (0, 20)),
    ((0, 10), (20, 30), None),
    ((0, 200_000_010), (4, 20), None),
    (None, (4, 20), None),
])
def test_clock_brackets_require_agreement_and_bounded_uncertainty(first, last, expected):
    assert trace._clock_match(first, last) == expected


@pytest.mark.parametrize("args", [
    ["perfetto", "--txt", "-c", "/sdcard/config", "-o", REMOTE],
    ["perfetto", "--background", "--txt", "-c", "-", "-o", REMOTE],
    ["rm", "-f", REMOTE.replace("adapt-flow-", "other-")],
    ["rm", "-rf", REMOTE],
    ["rm", "-f", REMOTE, "/sdcard/other"],
    ["settings", "get", "global", "private_key"],
    ["kill", "-TERM", "300"],
])
def test_near_miss_device_commands_are_refused(args):
    assert safety.match_agent_shell_shape(["-s", "PHONE", "shell", "-T", *args]) is None


def test_fixed_sql_uses_exact_name_and_uid_and_parses_individual_frame_labels():
    connection = sqlite3.connect(":memory:")
    connection.executescript("""
        CREATE TABLE process(upid INTEGER, name TEXT, uid INTEGER);
        CREATE TABLE actual_frame_timeline_slice(
          id INTEGER, upid INTEGER, ts INTEGER, dur INTEGER, present_type TEXT, on_time_finish INTEGER, jank_type TEXT
        );
        CREATE TABLE thread(utid INTEGER, upid INTEGER, is_main_thread INTEGER, name TEXT);
        CREATE TABLE thread_state(utid INTEGER, ts INTEGER, dur INTEGER, state TEXT, io_wait INTEGER);

        INSERT INTO process VALUES (1,'com.example.app',123), (2,'com.example.app',456),
          (3,'com.example.app:other',123), (4,'private '' ; SELECT 1 --',123);
        INSERT INTO actual_frame_timeline_slice VALUES
          (1,1,100,15,'Late Present',0,'App Deadline Missed'),
          (2,1,100,25,'Late Present',1,'SurfaceFlinger GPU Deadline Missed'),
          (3,1,100,5,'Unspecified Present',0,'App Resynced Jitter, Non Animating'),
          (4,1,100,5,'Late Present',1,'Fake App Deadline Missed; private'),
          (5,1,100,10,'Dropped Frame',1,'Dropped Frame'),
          (6,2,100,80,'Late Present',0,'App Deadline Missed'),
          (7,3,100,90,'Late Present',0,'App Deadline Missed'),
          (8,4,100,300,'Late Present',0,'App Deadline Missed');
        INSERT INTO thread VALUES (10,1,1,'com.example.app'),(20,2,1,'com.example.app'),(11,1,0,'worker');
        INSERT INTO thread_state VALUES (10,100,20,'Running',NULL),(10,120,70,'R+',NULL),
          (10,190,70,'D',NULL),(11,100,500,'D',1),(20,100,500,'D',1);
    """)
    sql = trace.STEP_SQL.format(package=PACKAGE, uid=123, windows="(1, 110, 200), (2, 90, 105), (3, 300, 400)")
    # Frames belong to the second window by start time, even if they finish after it.
    rows = connection.execute(sql).fetchall()
    assert rows[0][1] == rows[2][1] == 0
    assert rows[0][-5:] == (90, 10, 70, 10, None)
    assert rows[1][:9] == (2, 5, 3, 3, 1, 1, 1, 0, 25)
    connection.execute("UPDATE process SET name='zygote64' WHERE upid=1")  # recorded while it was starting
    assert connection.execute(sql).fetchall() == rows
    connection.execute("UPDATE thread SET name='ample.other.app' WHERE utid=10")
    assert connection.execute(sql).fetchall()[1][1] == 0
    connection.execute("UPDATE process SET name='com.example.app' WHERE upid=1")
    connection.execute("UPDATE thread_state SET io_wait=1 WHERE utid=10 AND state='D'")
    assert connection.execute(sql).fetchone()[-1] == 10
