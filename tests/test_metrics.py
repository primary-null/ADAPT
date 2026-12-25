"""The local MCP tool-call log (`adapt_adb.metrics`). Offline; writes only under tmp_path."""

from __future__ import annotations

import ast
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapt_adb import __version__, metrics
from adapt_adb.mcp.api_version import API_VERSION


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv(metrics.ENV_STATE_DIR, str(tmp_path / "state"))
    monkeypatch.delenv(metrics.ENV_OPT_OUT, raising=False)
    metrics.clear_device_facts()
    yield tmp_path / "state" / "metrics"
    metrics.clear_device_facts()


def _lines(folder: Path, name: str = metrics.CALLS_FILE) -> list[dict]:
    return [json.loads(line) for line in (folder / name).read_text(encoding="utf-8").splitlines()]


def _text_result(payload: dict, *, is_error: bool) -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(payload))], isError=is_error)


def test_records_a_successful_call_with_exactly_the_documented_fields(state):
    metrics.record_tool_call("ui_summary", {"elements": []}, 0.8124)
    [line] = _lines(state)
    assert tuple(line) == metrics.FIELDS
    assert line["tool"] == "ui_summary"
    assert line["ok"] is True and line["error"] is None and line["failure_id"] is None
    assert line["duration_ms"] == 812
    assert line["api_version"] == API_VERSION
    assert line["adapt_version"] == __version__
    assert line["session"] == metrics.session_id() and len(line["session"]) == 16
    assert line["device_model"] is None and line["android_sdk"] is None
    assert metrics.parse_ts(line["ts"]) is not None and line["ts"].endswith("Z")


def test_records_an_error_payload_with_its_failure_id(state):
    payload = {"error": "need_device", "message": "m", "devices": [], "failure": {"id": "device.explicit_required"}}
    metrics.record_tool_call("tap", payload, 0.01)
    [line] = _lines(state)
    assert (line["ok"], line["error"], line["failure_id"]) == (False, "need_device", "device.explicit_required")


def test_reads_call_tool_results_and_image_results(state):
    metrics.record_tool_call("doctor", _text_result({"error": "no_adb", "failure": {"id": "adb.not_found"}}, is_error=True), 0.1)
    image_only = SimpleNamespace(content=[SimpleNamespace(type="image", data="AAAA", mimeType="image/jpeg")], isError=False)
    metrics.record_tool_call("screenshot", image_only, 0.5)
    with_meta = SimpleNamespace(
        content=[SimpleNamespace(type="image", data="AAAA", mimeType="image/jpeg"),
                 SimpleNamespace(type="text", text=json.dumps({"width": 1080}))],
        isError=False,
    )
    metrics.record_tool_call("screenshot", with_meta, 0.5)
    metrics.record_tool_call("screenshot", ("BASE64", {"width": 1080}), 0.4)
    metrics.record_tool_call("screenshot", (None, {"error": "adb_timeout"}), 0.4)
    flagged_unparsable = SimpleNamespace(content=[SimpleNamespace(type="text", text="not json")], isError=True)
    metrics.record_tool_call("help", flagged_unparsable, 0.0)
    metrics.record_tool_call("help", None, 0.0)
    lines = _lines(state)
    assert [(l["tool"], l["ok"], l["error"], l["failure_id"]) for l in lines] == [
        ("doctor", False, "no_adb", "adb.not_found"),
        ("screenshot", True, None, None),
        ("screenshot", True, None, None),
        ("screenshot", True, None, None),
        ("screenshot", False, "adb_timeout", None),
        ("help", False, "other", None),
        ("help", True, None, None),
    ]


def test_unknown_failure_ids_and_odd_error_codes_become_other(state):
    metrics.record_tool_call("tap", {"error": "adb.timeout", "failure": {"id": "com.example.secretapp"}}, 0)
    [line] = _lines(state)
    assert (line["error"], line["failure_id"]) == ("other", "other")


def test_unknown_tool_names_are_not_written_as_given(state):
    metrics.record_tool_call("C:/Users/someone/secret", {"ok": True}, 0)
    metrics.record_tool_call("made_up_tool", {"error": "unknown_tool"}, 0)
    assert [l["tool"] for l in _lines(state)] == ["unknown", "unknown"]


SECRET_STRINGS = (
    "R58N12ABCDE", "192.0.2.44", "192.0.2.44:37099", "adb-R58N12ABCDE-AbCdEf._adb-tls-connect._tcp",
    "com.example.secretapp", "C:\\Users\\alice\\project\\app-debug.apk", "/home/alice/app.apk",
    "alice", "workstation-17", "hunter2 my password", "Inbox (3 unread) from Bob", "FATAL EXCEPTION: main",
)


def test_privacy_no_argument_screen_log_path_serial_ip_or_name_reaches_the_file(state):
    leaky = {
        "device": "192.0.2.44:37099",
        "serial": "R58N12ABCDE",
        "package": "com.example.secretapp",
        "apk": "C:\\Users\\alice\\project\\app-debug.apk",
        "path": "/home/alice/app.apk",
        "user": "alice",
        "host": "workstation-17",
        "text": "hunter2 my password",
        "elements": [{"text": "Inbox (3 unread) from Bob", "id": "com.example.secretapp:id/list"}],
        "lines": ["FATAL EXCEPTION: main", "adb-R58N12ABCDE-AbCdEf._adb-tls-connect._tcp"],
        "message": "Could not reach 192.0.2.44:37099 for alice on workstation-17",
    }
    # Successes, errors with hostile codes and ids, CallToolResults and device facts all carrying data.
    metrics.record_tool_call("type", leaky, 0.1, device="R58N12ABCDE")
    metrics.record_tool_call("install_apk", {**leaky, "error": "C:\\Users\\alice\\x.apk",
                                              "failure": {"id": "/home/alice/app.apk", "ask_user": "alice"}}, 0.1)
    metrics.record_tool_call("logcat_tail", _text_result({**leaky, "error": "192.0.2.44"}, is_error=True), 0.1)
    metrics.record_tool_call("device_info", {"device": "R58N12ABCDE", "model": "192.0.2.44:37099", "sdk": 34}, 0.1)
    metrics.record_tool_call("device_info", {"device": "192.0.2.44:37099", "model": "alice's phone; rm -rf /", "sdk": "x"}, 0.1)
    metrics.record_tool_call("tap", leaky, 0.1, device="192.0.2.44:37099",
                             device_facts={"device_model": "adb-R58N12ABCDE-AbCdEf._adb-tls-connect._tcp"})
    metrics.record_tool_call("ui_summary", ("R58N12ABCDE", leaky), 0.1)
    raw = (state / metrics.CALLS_FILE).read_text(encoding="utf-8")
    for secret in SECRET_STRINGS:
        assert secret not in raw, secret
    for fragment in ("alice", "R58N", "192.0.2", "secretapp", ".apk", "password", "Bob", "workstation"):
        assert fragment not in raw, fragment
    for line in _lines(state):
        assert tuple(line) == metrics.FIELDS


def test_device_facts_come_from_device_info_and_follow_the_device(state):
    metrics.record_tool_call("device_info", {"device": "SERIAL_A", "model": "Pixel 8 Pro", "sdk": 35}, 0.3)
    metrics.record_tool_call("tap", {"ok": True}, 0.01, device="SERIAL_A")
    metrics.record_tool_call("tap", {"error": "adb_timeout", "devices": [], "device": "SERIAL_A"}, 0.01)
    metrics.record_tool_call("tap", {"ok": True}, 0.01, device="SERIAL_B")
    metrics.record_tool_call("list_devices", {"devices": []}, 0.01)
    metrics.record_tool_call("tap", {"ok": True}, 0.01, device_facts={"device_model": "SM-F926B", "android_sdk": 33})
    facts = [(l["device_model"], l["android_sdk"]) for l in _lines(state)]
    assert facts == [
        ("Pixel 8 Pro", 35), ("Pixel 8 Pro", 35), ("Pixel 8 Pro", 35), (None, None), (None, None), ("SM-F926B", 33),
    ]


def test_note_device_facts_rejects_bad_values_and_failed_device_info_is_ignored(state):
    metrics.note_device_facts("Unknown", 0, device="S")
    assert metrics.device_facts_for("S") == {"device_model": None, "android_sdk": None}
    metrics.note_device_facts("SM-S938U", "35", device="S")
    assert metrics.device_facts_for("S") == {"device_model": "SM-S938U", "android_sdk": 35}
    metrics.note_device_info({"error": "adb_probe_failed", "device": "T", "model": "X", "sdk": 30})
    assert metrics.device_facts_for("T") == {"device_model": None, "android_sdk": None}
    metrics.note_device_facts(True, True, device="U")
    assert metrics.device_facts_for("U") == {"device_model": None, "android_sdk": None}


def test_the_model_adb_lists_and_the_facts_the_phone_reports_are_combined(state):
    metrics.note_device_facts("SM_S938U", None, device="S")  # as adb lists it
    assert metrics.device_facts_for("S") == {"device_model": "SM-S938U", "android_sdk": None}
    metrics.note_device_facts("SM-S938U", 36, device="S")
    metrics.note_device_facts("SM_S938U", None, device="S")  # a later listing keeps the API level
    assert metrics.device_facts_for("S") == {"device_model": "SM-S938U", "android_sdk": 36}
    metrics.note_device_facts("moto g(60)", 31, device="M")
    metrics.note_device_facts("moto_g_60_", None, device="M")
    assert metrics.device_facts_for("M") == {"device_model": "moto g(60)", "android_sdk": 31}
    metrics.note_device_facts("Pixel_8_Pro", None, device="S")  # another phone under the same name
    assert metrics.device_facts_for("S") == {"device_model": "Pixel 8 Pro", "android_sdk": None}


def test_list_devices_and_app_state_results_fill_the_facts(state):
    metrics.record_tool_call("list_devices", {"devices": [{"device": "A", "model": "Pixel_8_Pro"}, {"device": "B", "model": None}]}, 0.1)
    metrics.record_tool_call("app_state", {"device": "A", "api_level": 36}, 0.1)
    metrics.record_tool_call("tap", {"ok": True}, 0.1, device="A")
    metrics.record_tool_call("tap", {"ok": True}, 0.1, device="B")
    assert [(l["device_model"], l["android_sdk"]) for l in _lines(state)[2:]] == [("Pixel 8 Pro", 36), (None, None)]


def test_a_call_on_several_phones_names_only_what_they_share(state):
    metrics.note_device_facts("Pixel 8 Pro", 36, device="A")
    metrics.note_device_facts("SM-F926B", 36, device="B")
    assert metrics.device_facts_for(["A", "B"]) == {"device_model": None, "android_sdk": 36}
    assert metrics.device_facts_for(["A"]) == {"device_model": "Pixel 8 Pro", "android_sdk": 36}


def test_wrong_argument_names_are_written_only_as_the_schema_spells_them(state):
    wrong = {"error": "invalid_params", "invalid_arguments": ["x", "hunter2", "/home/alice", 5, "x", "observe"]}
    metrics.record_tool_call("tap", wrong, 0.1)
    metrics.record_tool_call("list_devices", {**wrong, "invalid_arguments": ["x"]}, 0.1)  # not an argument of this tool
    metrics.record_tool_call("tap", {**wrong, "error": "adb_error"}, 0.1)  # only for invalid_params
    metrics.record_tool_call("tap", {**wrong, "invalid_arguments": "x"}, 0.1)
    metrics.record_tool_call("tap", {"ok": True}, 0.1)
    assert [l["invalid_args"] for l in _lines(state)] == [["x", "unknown", "observe"], ["unknown"], None, None, None]


def test_rotation_at_the_size_cap_keeps_two_files(state, monkeypatch):
    monkeypatch.setattr(metrics, "MAX_BYTES", 2000)
    for _ in range(40):
        metrics.record_tool_call("ui_summary", {"ok": True}, 0.1)
    current, older = state / metrics.CALLS_FILE, state / metrics.ROTATED_FILE
    assert current.exists() and older.exists()
    assert current.stat().st_size <= 2000 and older.stat().st_size <= 2000
    assert sorted(p.name for p in state.iterdir()) == [metrics.ROTATED_FILE, metrics.CALLS_FILE]
    records, skipped = metrics.read_records()
    assert skipped == 0 and 0 < len(records) < 40
    assert all(r["tool"] == "ui_summary" for r in records)


def test_the_default_cap_is_two_megabytes():
    assert metrics.MAX_BYTES == 2 * 1024 * 1024


@pytest.mark.parametrize("value", ["0", "off", "OFF", "false", " False ", "no"])
def test_opt_out_writes_nothing(state, monkeypatch, value):
    monkeypatch.setenv(metrics.ENV_OPT_OUT, value)
    assert metrics.enabled() is False
    metrics.record_tool_call("tap", {"ok": True}, 0.1)
    assert not state.exists()


@pytest.mark.parametrize("value", ["1", "on", "", "yes"])
def test_other_values_keep_recording_on(state, monkeypatch, value):
    monkeypatch.setenv(metrics.ENV_OPT_OUT, value)
    assert metrics.enabled() is True


def test_pytest_runs_without_an_explicit_state_dir_never_write(monkeypatch):
    env = {"PYTEST_CURRENT_TEST": "x"}
    assert metrics.enabled(env) is False
    assert metrics.enabled({**env, metrics.ENV_STATE_DIR: "/tmp/x"}) is True
    assert metrics.enabled({}) is True


def test_a_write_failure_is_swallowed_and_counted(state, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(metrics.os, "open", boom)
    before = metrics.write_failures()
    payload = {"error": "need_device"}
    assert metrics.record_tool_call("tap", payload, 0.1) is None
    assert metrics.write_failures() == before + 1
    assert payload == {"error": "need_device"}


def test_an_unwritable_state_dir_is_swallowed(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv(metrics.ENV_STATE_DIR, str(blocker))
    monkeypatch.delenv(metrics.ENV_OPT_OUT, raising=False)
    before = metrics.write_failures()
    metrics.record_tool_call("tap", {"ok": True}, 0.1)
    assert metrics.write_failures() == before + 1


def test_concurrent_appends_produce_only_valid_lines(state):
    def worker(n: int) -> None:
        for i in range(50):
            metrics.record_tool_call("tap" if i % 2 else "swipe", {"error": "adb_timeout"} if i % 5 == 0 else {}, n / 1000)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    records, skipped = metrics.read_records()
    assert skipped == 0 and len(records) == 400


def test_state_root_follows_the_existing_convention(monkeypatch):
    if metrics.os.name == "nt":
        assert metrics.state_root({"LOCALAPPDATA": "C:/LAD"}) == Path("C:/LAD") / "adapt"
    else:
        assert metrics.state_root({"XDG_STATE_HOME": "/xdg"}) == Path("/xdg/adapt")
    assert metrics.state_root({metrics.ENV_STATE_DIR: "/custom"}) == Path("/custom")
    assert metrics.log_files({metrics.ENV_STATE_DIR: "/custom"}) == (
        Path("/custom/metrics/calls.jsonl"), Path("/custom/metrics/calls.1.jsonl"))


def test_read_records_skips_corrupt_lines(state):
    metrics.record_tool_call("tap", {}, 0.1)
    with (state / metrics.CALLS_FILE).open("ab") as fh:
        fh.write(b"{not json\n\xff\xfe\n[1,2]\n{\"ts\":\"yesterday\",\"tool\":\"tap\",\"ok\":true,\"duration_ms\":1}\n\n")
    records, skipped = metrics.read_records()
    assert len(records) == 1 and skipped == 4


def test_clear_files_removes_only_the_metrics_files(state):
    metrics.record_tool_call("tap", {}, 0.1)
    (state / metrics.ROTATED_FILE).write_text("")
    other = state / "keep.txt"
    other.write_text("x")
    removed = metrics.clear_files()
    assert {p.name for p in removed} == {metrics.CALLS_FILE, metrics.ROTATED_FILE}
    assert other.exists()


NETWORK_MODULES = {"socket", "ssl", "http", "urllib", "requests", "httpx", "aiohttp", "ftplib", "smtplib",
                   "asyncio", "websockets", "xmlrpc", "telnetlib", "poplib", "imaplib"}


@pytest.mark.parametrize("module", ["metrics.py", "cli_stats.py"])
def test_the_metrics_code_imports_no_networking_module(module):
    source = (Path(metrics.__file__).parent / module).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    assert not imported & NETWORK_MODULES
    assert imported <= {"__future__", "json", "os", "re", "secrets", "threading", "time", "collections",
                        "datetime", "pathlib", "typing", "math", "typer", "adapt_adb"}


def test_the_mcp_server_records_each_call(state):
    pytest.importorskip("mcp")
    import anyio

    from adapt_adb.mcp import server
    from adapt_adb.mcp.access import AccessPolicy

    async def exercise():
        await server._dispatch_in_worker("android_versions", {}, AccessPolicy())
        await server._dispatch_in_worker("tap", {"x": 1, "y": 1}, AccessPolicy(read_only=True))

    anyio.run(exercise)
    first, second = _lines(state)
    assert (first["tool"], first["ok"]) == ("android_versions", True)
    assert (second["tool"], second["ok"], second["error"]) == ("tap", False, "access_denied")


def test_every_call_that_resolved_a_phone_is_logged_with_its_model(state, monkeypatch):
    """The model comes from the listing the call reads anyway: no device command is added for it."""
    pytest.importorskip("mcp")
    from adapt_adb.mcp import server, tools

    listing = ("List of devices attached\nSERIAL_A\tdevice product:a model:SM_S938U device:a transport_id:1\n"
               "SERIAL_B\tdevice product:b model:Pixel_8_Pro device:b transport_id:2\n")
    commands: list[str] = []

    def run(argv, **kwargs):
        if "devices" in argv:
            return subprocess.CompletedProcess(argv, 0, listing, "")
        commands.append(" ".join(argv[3:]))
        return subprocess.CompletedProcess(argv, 1 if "KEYCODE_BACK" in argv else 0, "", "")

    monkeypatch.setattr("adapt_adb.doctor.preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(tools, "resolve_adb", lambda: "/mock/adb")
    monkeypatch.setattr(subprocess, "run", run)
    phone = {"device": "SERIAL_A"}
    server._dispatch_and_record("tap", {**phone, "x": 1, "y": 1})
    server._dispatch_and_record("key", {**phone, "key": "BACK"})  # a failed call too
    server._dispatch_and_record("app_stop", {"device": "SERIAL_B", "package": "com.example.app"})
    server._dispatch_and_record("install_apk", {"devices": ["SERIAL_A", "SERIAL_B"], "apk": "app.apk"})
    server._dispatch_and_record("tap", {**phone, "x": "typed secret", "y": 1})
    lines = _lines(state)
    assert [l["device_model"] for l in lines] == ["SM-S938U", "SM-S938U", "Pixel 8 Pro", None, "SM-S938U"]
    assert lines[1]["error"] == "adb_error" and lines[4]["invalid_args"] == ["x"]
    assert commands[:2] == ["shell input tap 1 1", "shell input keyevent KEYCODE_BACK"]
    raw = (state / metrics.CALLS_FILE).read_text(encoding="utf-8")
    assert "SERIAL_" not in raw and "typed secret" not in raw and "com.example" not in raw
