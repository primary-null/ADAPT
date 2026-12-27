"""Test the heap command with synthetic Android answers and heap graphs."""

import csv
import io
import json
import sqlite3
import subprocess
from contextlib import closing, nullcontext
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import cli
from adapt_adb import heap_snapshot as heap
from adapt_adb.safety import TRACE_FLOW_PATH

PKG = "com.example.app"
REMOTE = b"capture"
PACKAGE_DUMP = f"""Packages:
  Package [{PKG}] (000000):
    pkgFlags=[ HAS_CODE DEBUGGABLE ]
    privateFlags=[ ]
"""
PROCESSES = f"  *APP* UID 10123 ProcessRecord{{a 42:{PKG}/u0a123}}\n    isPendingFreeze=false isFrozen=false\n"


class Session:
    adb = Path("adb")

    def __init__(self):
        self.answers = {"am get-current-user": "0", "getprop ro.build.version.sdk": "34",
                        f"pm list packages -U --user 0 {PKG}": f"package:{PKG} uid:10123",
                        f"dumpsys package {PKG}": PACKAGE_DUMP, f"pidof {PKG}": "42",
                        f"dumpsys activity processes {PKG}": PROCESSES}

    def query(self, args):
        assert args[0] == "shell"
        answer = self.answers[" ".join(args[1:])]
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer}


class Phone:
    def __init__(self):
        self.calls = []
        self.remote = None
        self.busy = 0
        self.code = 0
        self.interrupt = False
        self.remove = True
        self.pull = True

    def identity(self):
        return heap.DeviceIdentity(*self.hardware(), 0)

    def hardware(self):
        return "SERIAL", "example/build"

    def sessions(self):
        return self.busy

    def absent(self, path):
        self.calls.append(("absent", path))
        return self.remote is None

    def shell(self, *args):
        self.calls.append(args)
        if args[0] == "rm" and self.remove:
            self.remote = None
        return subprocess.CompletedProcess(args, 0)

    def read(self, *args):
        assert args[:3] == ("stat", "-c", "%s")
        return str(len(self.remote))

    def run(self, args, *, timeout):
        self.calls.append(tuple(args[:2]))
        if self.pull:
            Path(args[2]).write_bytes(self.remote)
        return subprocess.CompletedProcess(args, 0 if self.pull else 1)


class Capture:
    def __init__(self, phone, path, seconds, diagnostic):
        assert seconds == 40
        self.phone, self.path = phone, path
        self.proc = None

    def start(self, package):
        assert package == PKG
        self.phone.calls.append(("capture", self.path))
        self.phone.remote = REMOTE
        self.proc = self

    def started(self, phone, interrupted):
        if phone.interrupt:
            interrupted.set()
            return False
        return True

    def finish(self):
        return self.phone.code

    def problem(self):
        return "capture"


class Lease:
    def set_client(self, client):
        assert client == "adapt app heap"

    def acquire(self, key, *, call_s):
        assert key == "SERIAL"

    def release_all(self):
        pass


class Processor:
    def __init__(self):
        self.package = PKG
        self.truncated = 0
        self.rows = [(1, 10, 25, 1, 1), (1, 10, 40, 2, 1), (1, 11, 70, 0, 1), (1, 10, 400, 0, 0),
                     (2, 10, 2000, 0, 1), (1, 11, 3000, 0, 1, 100)]
        self.baseline = [(1, 10, 20, 0, 1), (1, 12, 10, 0, 1)]

    def run(self, args, *, stdout, timeout, **kwargs):
        assert timeout == 30 and args[:2] == ["trace_processor_shell", "-Q"]
        sql, trace = args[2], Path(args[3]).read_bytes()
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE process(upid INT, pid INT, name TEXT);
                CREATE TABLE heap_graph(upid INT, ts INT, truncated INT);
                CREATE TABLE heap_graph_object(upid INT, type_id INT, self_size INT, native_size INT,
                                               reachable INT, graph_sample_ts INT);
                CREATE TABLE heap_graph_class(id INT, name TEXT, deobfuscated_name TEXT);
                CREATE TABLE stats(name TEXT, severity TEXT, value INT);
                INSERT INTO heap_graph_class VALUES (10, 'a.b', 'com.example."Holder"'), (11, 'byte[]', NULL),
                                                   (12, 'com.example.Gone', NULL),
                                                   (13, 'java.lang.Class<a.b>', 'java.lang.Class<com.example.Holder>'),
                                                   (14, 'java.lang.Class<int[]>', NULL);
                INSERT INTO process VALUES (2, 65, 'com.example.other');
            """)
            rows = self.rows if trace == REMOTE else self.baseline
            name = self.package if trace == REMOTE or trace == b"baseline" else "com.example.other"
            db.execute("INSERT INTO process VALUES (1, 42, ?)", (name,))
            db.executemany("INSERT INTO heap_graph VALUES (?, ?, ?)", [(1, 100, 0), (1, 200, self.truncated), (2, 200, 0)])
            db.executemany("INSERT INTO heap_graph_object VALUES (?, ?, ?, ?, ?, ?)",
                           [(*row, 200) if len(row) == 5 else row for row in rows])
            result = db.execute(sql)
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow([field[0] for field in result.description])
            writer.writerows(["[NULL]" if value is None else value for value in row] for row in result)
        stdout.write(output.getvalue().encode())
        return subprocess.CompletedProcess(args, 0)


@pytest.fixture
def rig(monkeypatch):
    session, phone, processor = Session(), Phone(), Processor()
    monkeypatch.setattr(heap.dev, "Session", lambda serial: session)
    monkeypatch.setattr(heap, "Phone", lambda serial, adb: phone)
    monkeypatch.setattr(heap, "HeapCapture", Capture)
    monkeypatch.setattr(heap, "LeaseManager", Lease)
    monkeypatch.setattr(heap, "_device_lock", lambda identity: nullcontext())
    monkeypatch.setattr(heap, "locate_tool", lambda tool: {"locations": [
        {"candidate": "trace_processor_shell", "path": "trace_processor_shell"},
    ]})
    monkeypatch.setattr(heap.subprocess, "run", processor.run)
    return session, phone, processor


def run(*args):
    result = CliRunner().invoke(cli.app, ["app", "heap", "-s", "SERIAL", "--package", PKG, "--json", *args])
    return result.exit_code, json.loads(result.stdout)


def test_capture_sends_the_heap_configuration_on_stdin(monkeypatch):
    class Stdin(io.BytesIO):
        def __exit__(self, *args):
            self.written = self.getvalue()
            super().__exit__(*args)

    class Process:
        stdin = Stdin()

    path = "/data/misc/perfetto-traces/adapt-flow-0123456789abcdef0123456789abcdef.pftrace"
    phone = object.__new__(heap.Phone)
    phone.adb, phone.serial = Path("adb"), "SERIAL"

    def start(args, **kwargs):
        assert args == ["adb", "-s", "SERIAL", "shell", "-T", "perfetto", "--txt", "-c", "-", "-o", path]
        assert kwargs["stdin"] == subprocess.PIPE
        return Process()

    monkeypatch.setattr(heap.subprocess, "Popen", start)
    capture = heap.HeapCapture(phone, path, 40, None)
    capture.start(PKG)
    config = capture.proc.stdin.written.decode()
    assert f'process_cmdline: "{PKG}" dump_smaps: false' in config
    assert 'name: "android.java_hprof"' in config and 'name: "android.packages_list"' in config
    assert "duration_ms: 20000" in config and "data_source_stop_timeout_ms: 20000" in config
    assert "size_kb: 131072 fill_policy: DISCARD" in config


def test_heap_shows_reachable_objects_and_removes_the_capture(rig):
    _, phone, _ = rig
    code, report = run()
    assert code == 0 and report["status"] == "captured" and report["mutations"] == []
    assert report["total_objects"] == 3 and report["total_bytes"] == 135 and report["total_native_bytes"] == 3
    assert report["classes"] == [{"name": "byte[]", "objects": 1, "bytes": 70, "native_bytes": 0},
                                 {"name": 'com.example."Holder"', "objects": 2, "bytes": 65, "native_bytes": 3}]
    assert "paused briefly" in report["summary"]
    assert report["cleanup"] == {"stopped": True, "copied": True, "remote_removed": True, "local_removed": True}
    assert phone.remote is None
    path = next(args[1] for args in phone.calls if args[0] == "capture")
    assert TRACE_FLOW_PATH.fullmatch(path)
    assert ("rm", "-f", path) in phone.calls


def test_loaded_classes_share_one_row(rig):
    rig[2].rows = [(1, 13, 100, 0, 1), (1, 14, 50, 0, 1), (1, 10, 20, 0, 1)]
    assert run()[1]["classes"][0] == {"name": "java.lang.Class", "objects": 2, "bytes": 150, "native_bytes": 0}


def test_save_exclusively_and_compare_all_classes(rig, tmp_path, monkeypatch):
    monkeypatch.setattr(heap, "PAGE_SIZE", 1)
    baseline, destination = tmp_path / "before.pftrace", tmp_path / "after.pftrace"
    baseline.write_bytes(b"baseline")
    code, report = run("--compare", str(baseline), "--save", str(destination))
    assert code == 0 and destination.read_bytes() == REMOTE
    assert report["comparison"] == [
        {"name": "byte[]", "objects_delta": 1, "bytes_delta": 70},
        {"name": 'com.example."Holder"', "objects_delta": 1, "bytes_delta": 45},
        {"name": "com.example.Gone", "objects_delta": -1, "bytes_delta": -10},
    ]
    rig[1].calls.clear()
    assert run("--save", str(destination))[0] == 2
    assert destination.read_bytes() == REMOTE and not rig[1].calls


@pytest.mark.parametrize(("command", "answer", "failure"), [
    ("getprop ro.build.version.sdk", "29", "app.validation_failed"),
    ("getprop ro.build.version.sdk", "Android 11", "device.command_failed"),
    (f"pm list packages -U --user 0 {PKG}", "", "app.validation_failed"),
    (f"dumpsys package {PKG}", PACKAGE_DUMP.replace(" DEBUGGABLE", ""), "app.validation_failed"),
    (f"pidof {PKG}", {"status": "failed", "text": None}, "app.memory_not_running"),
    (f"pidof {PKG}", {"status": "timeout", "text": None}, "device.unanswered"),
    (f"pidof {PKG}", "43 44", "device.command_failed"),
    (f"pidof {PKG}", "0", "device.command_failed"),
])
def test_refuses_unsupported_uninstalled_ineligible_or_unknown_targets(rig, command, answer, failure):
    session, phone, _ = rig
    session.answers[command] = answer
    code, report = run()
    assert code == 2 and report["failure"]["id"] == failure and report["total_objects"] is None
    assert phone.calls == []


def test_profileable_only_works_and_older_android_has_unknown_native_sizes(rig):
    session, _, _ = rig
    session.answers[f"dumpsys package {PKG}"] = PACKAGE_DUMP.replace(" DEBUGGABLE", "").replace("[ ]", "[ PROFILEABLE_BY_SHELL ]")
    session.answers["getprop ro.build.version.sdk"] = "30"
    code, report = run()
    assert code == 0 and report["total_native_bytes"] is None
    assert all(row["native_bytes"] is None for row in report["classes"])


def test_an_app_frozen_in_the_background_is_refused_before_the_capture(rig):
    session, phone, *_ = rig
    other = f"  *APP* UID 10002 ProcessRecord{{b 43:{PKG}:remote/u0a2}}\n    isFrozen=true\n"
    session.answers[f"dumpsys activity processes {PKG}"] = PROCESSES + other
    session.answers[f"pidof {PKG}"] = "44 42"
    assert run()[0] == 0
    captured = len(phone.calls)
    session.answers[f"dumpsys activity processes {PKG}"] = PROCESSES.replace("isFrozen=false", "isFrozen=true")
    code, report = run()
    assert not any(call[0] == "capture" for call in phone.calls[captured:])
    assert code == 2 and "Open it on the phone" in report["summary"] and report["cleanup"] == {"local_removed": True}
    assert report["failure"]["id"] == "app.memory_not_running"


def test_empty_explains_unknown_profiling_support(rig):
    session, _, processor = rig
    session.answers[f"dumpsys package {PKG}"] = "Unrecognized layout."
    processor.package = "com.example.other"
    code, report = run()
    assert code == 2 and report["status"] == "empty" and "shell profiling" in report["summary"]
    assert report["classes"] == [] and report["total_objects"] is None
    assert report["cleanup"]["remote_removed"] is True


def test_refuses_another_trace_and_a_missing_processor(rig, monkeypatch):
    _, phone, _ = rig
    phone.busy = 1
    assert run()[1]["failure"]["id"] == "app.trace_busy"
    assert all(args[0] == "absent" for args in phone.calls)
    phone.calls.clear()
    monkeypatch.setattr(heap, "locate_tool", lambda tool: {"locations": []})
    assert run()[1]["failure"]["id"] == "app.trace_tool_missing"
    assert phone.calls == []


def test_refuses_invalid_comparison_before_contacting_the_phone(rig, tmp_path, monkeypatch):
    _, phone, _ = rig
    path = tmp_path / "before.pftrace"
    path.write_bytes(b"other")
    code, report = run("--compare", str(path))
    assert code == 2 and "no usable heap snapshot for this package" in report["summary"] and phone.calls == []
    monkeypatch.setattr(heap, "MAX_TRACE", 4)
    assert "comparison trace file" in run("--compare", str(path))[1]["summary"]
    assert phone.calls == []


@pytest.mark.parametrize(("field", "value", "failure", "removed"), [
    ("code", 1, "app.trace_capture", True),
    ("pull", False, "app.trace_copy", True),
    ("interrupt", True, "app.trace_cancelled", True),
    ("remove", False, "app.trace_cleanup", False),
])
def test_confirmed_cleanup_follows_capture_errors_and_interrupts(rig, field, value, failure, removed):
    _, phone, _ = rig
    setattr(phone, field, value)
    code, report = run()
    assert code == (130 if field == "interrupt" else 2)
    assert report["failure"]["id"] == failure and report["cleanup"]["remote_removed"] is removed
    assert report["cleanup"]["local_removed"]
    assert ("remote_path" in report["cleanup"]) is not removed
    if field == "interrupt":
        assert not any(args[0] == "pull" for args in phone.calls)


def test_truncated_snapshot_is_unusable(rig):
    _, _, processor = rig
    processor.truncated = 1
    code, report = run()
    assert code == 2 and report["failure"]["id"] == "app.trace_loss"
    assert report["cleanup"]["remote_removed"]


@pytest.mark.parametrize(("output", "failure"), [
    (b"name,objects,bytes,native_bytes\n\"bad\n", "app.trace_query"),
    (b"name,objects,bytes,native_bytes\n61,one,20,0\n", "app.trace_query"),
    (b"x" * (heap.MAX_OUTPUT + 1), "app.trace_query"),
    (None, "app.trace_query_timeout"),
])
def test_processor_bounds_and_checks_csv(rig, tmp_path, monkeypatch, output, failure):
    def process(args, *, stdout, timeout, **kwargs):
        if output is None:
            raise subprocess.TimeoutExpired(args, timeout)
        stdout.write(output)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(heap.subprocess, "run", process)
    with pytest.raises(ValueError) as error:
        heap._query("trace_processor_shell", tmp_path / "test.pftrace", "SELECT 1", heap.CLASS_FIELDS, 1)
    assert heap.classify(error.value) == failure
