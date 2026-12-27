"""Offline unit tests for `adapt_adb.flow` and `adapt_adb.cli_flow`.

Covers allowlisted vs disallowed tools, full upfront validation, stop-on-first-failure
without retries, `expect` via `ui_wait`, time limits, cooperative cancellation,
per-step device matching, flow file parsing, runtime variables, typed-text redaction
across results/errors/previews, sequential multi-device runs, and `--json` purity.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from adapt_adb import cli_flow, flow
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.mcp import agent_tools
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.safety import ForbiddenArgv

ROOT = Path(__file__).resolve().parents[1]
SECRET = "Sup3rS3cretP@ssw0rd!99"
DISALLOWED_MCP_TOOLS = sorted(
    schema["name"]
    for schema in mcp_tools.TOOL_SCHEMAS
    if schema["name"] not in flow.ALLOWED_STEP_TOOLS
)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _write_flow(tmp_path: Path, payload: dict[str, Any], name: str = "sample.flow.json") -> Path:
    target = tmp_path / name
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


def _invoke(*args: str, stdin: str | None = None) -> Any:
    return CliRunner().invoke(cli_flow.flow_app, list(args), input=stdin)


def test_flow_module_imports_no_typer_adb_subprocess_or_mcp() -> None:
    source = (ROOT / "src" / "adapt_adb" / "flow.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            for alias in node.names:
                imported.add(f"{node.module}.{alias.name}")
    forbidden_prefixes = ("typer", "subprocess", "mcp", "anyio", "adapt_adb.adb", "adapt_adb.mcp", "adapt_adb.safety")
    assert not any(mod == p or mod.startswith(p + ".") for mod in imported for p in forbidden_prefixes)


def test_mcp_tool_modules_and_cli_flow_work_without_optional_mcp_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.setitem(sys.modules, "anyio", None)
    assert set(cli_flow.STEP_TOOL_MAP) == set(flow.ALLOWED_STEP_TOOLS)


def test_every_command_loads_in_an_installation_without_the_mcp_extra() -> None:
    code = (
        "import sys\n"
        "for name in ('PIL', 'mcp', 'anyio', 'pydantic', 'starlette', 'httpx'): sys.modules[name] = None\n"
        "from adapt_adb import cli_flow\n"
        "from adapt_adb.cli import app\n"
        "from adapt_adb.mcp import agent_tools, tools\n"
        "from adapt_adb.flow import ALLOWED_STEP_TOOLS\n"
        "assert set(cli_flow.STEP_TOOL_MAP) == set(ALLOWED_STEP_TOOLS)\n"
        "app(['--help'])\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def test_all_eleven_allowed_tools_run_and_record_durations() -> None:
    clock = FakeClock()
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append((name, dict(args)))
        clock.advance(0.25)
        if name == "ui_wait":
            return {"condition": "present", "met": True, "timed_out": False}
        if name == "app_state":
            return {"package": args["package"], "running": True, "foreground": True}
        if name == "log_mark":
            return {"mark": "12-25 00:00:00.000", "precision": "ms"}
        return {"ok": True}

    steps: list[dict[str, Any]] = [
        {"tool": "log_mark", "args": {}, "label": "Mark"},
        {"tool": "app_launch", "args": {"package": "com.example.app", "activity": ".MainActivity", "wait": True}},
        {"tool": "ui_wait", "args": {"text": "Welcome", "timeout_s": 5}},
        {"tool": "ui_tap_text", "args": {"resource_id": "com.example.app:id/login", "index": 0}},
        {"tool": "tap", "args": {"x": 120, "y": 340}},
        {"tool": "type", "args": {"text": SECRET, "char_delay_ms": 50}},
        {"tool": "key", "args": {"key": "ENTER"}},
        {"tool": "swipe", "args": {"x1": 100, "y1": 800, "x2": 100, "y2": 200, "duration_ms": 250}},
        {"tool": "app_open_link", "args": {"uri": "https://example.com/welcome", "package": "com.example.app"}},
        {"tool": "app_state", "args": {"package": "com.example.app"}},
        {"tool": "app_stop", "args": {"package": "com.example.app"}},
    ]

    result = flow.run_steps(steps, fake_call, device="SER001", clock=clock)
    assert result["status"] == "passed"
    assert result["steps_run"] == 11 and result["steps_total"] == 11
    assert result["failed_step"] is None and result["reason"] is None
    assert result["duration_ms"] == 2750
    assert [entry["duration_ms"] for entry in result["steps"]] == [250] * 11
    assert [c[0] for c in calls] == [s["tool"] for s in steps]
    assert all(c[1]["device"] == "SER001" for c in calls)
    assert calls[5][1]["text"] == SECRET
    assert SECRET not in json.dumps(result)
    assert result["steps"][5]["args"] == {"text_length": len(SECRET), "char_delay_ms": 50}


@pytest.mark.parametrize(
    "disallowed",
    [
        *DISALLOWED_MCP_TOOLS,
        "shell",
        "adb",
        "uninstall",
        "pm_clear",
    ],
)
def test_every_disallowed_tool_is_rejected_before_running(disallowed: str) -> None:
    assert disallowed not in flow.ALLOWED_STEP_TOOLS
    called: list[str] = []
    result = flow.run_steps(
        [{"tool": disallowed, "args": {}}],
        lambda name, _args: (called.append(name), {"ok": True})[1],
        device="SER001",
    )
    assert called == []
    assert result["status"] == "invalid"
    assert result["steps_run"] == 0 and result["steps_total"] == 1
    assert result["failed_step"] is not None
    assert result["failed_step"]["index"] == 0
    assert result["failed_step"]["error"]["error"] == "disallowed_tool"


@pytest.mark.parametrize(
    "bad_last_step,expected_code",
    [
        ({"tool": "install_apk", "args": {"apk": "app.apk"}}, "disallowed_tool"),
        ({"tool": "permission_grant", "args": {"package": "com.example.app", "permission": "android.permission.CAMERA"}}, "disallowed_tool"),
        ({"tool": "dev_options_apply", "args": {"profile": "touches"}}, "disallowed_tool"),
        ({"tool": "test_run", "args": {"test_package": "com.example.test", "runner": "androidx.test.runner.AndroidJUnitRunner"}}, "disallowed_tool"),
        ({"tool": "tap", "args": {"x": -1, "y": 10}}, "invalid_params"),
        ({"tool": "tap", "args": {"x": 10, "y": 10, "extra": 1}}, "unknown_key"),
        ({"tool": "tap", "args": {"x": 10, "y": 10}, "unknown": True}, "unknown_key"),
        ({"tool": "tap", "args": {"x": 10, "y": 10}, "expect": {"text": "Ok", "timeout_s": 31}}, "invalid_params"),
        ({"tool": "tap", "args": {"x": 10, "y": 10}, "expect": {"text": "Ok", "timeout_s": 0}}, "invalid_params"),
        ({"tool": "tap", "args": {"x": 10, "y": 10}, "expect": {}}, "invalid_params"),
    ],
)
def test_bad_last_step_prevents_first_step_from_running(bad_last_step: dict[str, Any], expected_code: str) -> None:
    calls: list[str] = []
    steps = [
        {"tool": "log_mark", "args": {}},
        {"tool": "tap", "args": {"x": 50, "y": 60}},
        {"tool": "key", "args": {"key": "BACK"}},
        bad_last_step,
    ]
    result = flow.run_steps(
        steps,
        lambda name, _args: (calls.append(name), {"ok": True})[1],
        device="SER001",
    )
    assert calls == []
    assert result["status"] == "invalid"
    assert result["steps_run"] == 0 and result["steps_total"] == 4
    assert result["steps"] == []
    assert result["failed_step"] is not None
    assert result["failed_step"]["index"] == 3
    assert result["failed_step"]["error"]["error"] == expected_code


def test_step_count_and_timeout_limits_are_enforced_before_running() -> None:
    calls: list[str] = []
    caller = lambda name, _args: (calls.append(name), {"ok": True})[1]
    one = [{"tool": "log_mark", "args": {}}]

    assert flow.run_steps([], caller, device="SER001")["status"] == "invalid"
    assert flow.run_steps(one * 21, caller, device="SER001")["status"] == "invalid"
    assert flow.run_steps(one, caller, device="SER001", timeout_s=0)["status"] == "invalid"
    assert flow.run_steps(one, caller, device="SER001", timeout_s=-5)["status"] == "invalid"
    assert flow.run_steps(one, caller, device="SER001", timeout_s=121)["status"] == "invalid"
    assert flow.run_steps(one, caller, device="SER001", timeout_s=True)["status"] == "invalid"
    assert flow.run_steps(one, caller, device="   ")["status"] == "invalid"
    assert flow.run_steps(one, caller, device="-bad")["status"] == "invalid"
    assert calls == []

    twenty = flow.run_steps(one * 20, caller, device="SER001", timeout_s=120)
    assert twenty["status"] == "passed" and twenty["steps_run"] == 20 and len(calls) == 20


@pytest.mark.parametrize(
    "failure_payload",
    [
        {"error": "ui_no_match", "message": "No element matches."},
        {"ok": False, "message": "Action reported ok=false."},
        {"condition": "present", "met": False, "timed_out": True},
    ],
)
def test_stops_on_first_failure_and_never_retries(failure_payload: dict[str, Any]) -> None:
    calls: list[str] = []
    steps = [
        {"tool": "log_mark", "args": {}, "label": "First"},
        {"tool": "ui_wait", "args": {"text": "Ready"}, "label": "Second"},
        {"tool": "tap", "args": {"x": 10, "y": 20}, "label": "Third"},
    ]

    def fake_call(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        calls.append(name)
        if len(calls) == 2:
            return dict(failure_payload)
        return {"ok": True}

    result = flow.run_steps(steps, fake_call, device="SER001")
    assert calls == ["log_mark", "ui_wait"]
    assert result["status"] == "failed"
    assert result["steps_run"] == 2 and result["steps_total"] == 3
    assert result["failed_step"] is not None
    assert result["failed_step"]["index"] == 1
    assert result["failed_step"]["label"] == "Second"
    assert result["failed_step"]["tool"] == "ui_wait"
    assert result["steps"][0]["status"] == "passed"
    assert result["steps"][1]["status"] == "failed"


def test_expect_runs_ui_wait_and_passes_when_met() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append((name, dict(args)))
        if name == "ui_wait":
            return {"condition": "gone", "met": True, "timed_out": False}
        return {"ok": True}

    steps = [
        {
            "tool": "tap",
            "label": "Dismiss dialog",
            "args": {"x": 200, "y": 400},
            "expect": {"resource_id": "com.example.app:id/dialog", "gone": True, "timeout_s": 7},
        },
        {"tool": "key", "args": {"key": "HOME"}},
    ]
    result = flow.run_steps(steps, fake_call, device="SER001")
    assert result["status"] == "passed"
    assert result["steps_run"] == 2
    assert result["steps"][0]["expect_met"] is True
    assert calls == [
        ("tap", {"device": "SER001", "x": 200, "y": 400}),
        ("ui_wait", {"device": "SER001", "resource_id": "com.example.app:id/dialog", "gone": True, "timeout_s": 7}),
        ("key", {"device": "SER001", "key": "HOME"}),
    ]


def test_expect_not_met_fails_the_step_and_stops_the_flow() -> None:
    calls: list[str] = []

    def fake_call(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        calls.append(name)
        if name == "ui_wait":
            return {"condition": "present", "met": False, "timed_out": True, "timeout_s": 4}
        return {"ok": True}

    steps = [
        {
            "tool": "ui_tap_text",
            "label": "Open profile",
            "args": {"text": "Profile"},
            "expect": {"text": "Account details", "timeout_s": 4},
        },
        {"tool": "tap", "args": {"x": 1, "y": 1}},
    ]
    result = flow.run_steps(steps, fake_call, device="SER001")
    assert calls == ["ui_tap_text", "ui_wait"]
    assert result["status"] == "failed"
    assert result["steps_run"] == 1 and result["steps_total"] == 2
    assert result["steps"][0]["expect_met"] is False
    assert result["failed_step"] is not None
    assert result["failed_step"]["index"] == 0
    assert result["failed_step"]["tool"] == "ui_tap_text"
    assert result["failed_step"]["error"]["error"] == "expect_not_met"
    assert result["failed_step"]["error"]["met"] is False


def test_time_limit_is_checked_before_each_step() -> None:
    clock = FakeClock()
    calls: list[str] = []

    def slow_call(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        calls.append(name)
        clock.advance(35.0)
        return {"ok": True}

    steps = [
        {"tool": "log_mark", "args": {}},
        {"tool": "key", "args": {"key": "HOME"}},
        {"tool": "key", "args": {"key": "BACK"}},
    ]
    # Default 60 s limit: step 0 ends at +35 s, step 1 ends at +70 s (>= 60 s), so step 2 must not start.
    result = flow.run_steps(steps, slow_call, device="SER001", clock=clock)
    assert calls == ["log_mark", "key"]
    assert result["status"] == "timed_out"
    assert result["steps_run"] == 2 and result["steps_total"] == 3
    assert result["failed_step"] is None
    assert result["duration_ms"] == 70000


def test_cancelled_is_honoured_between_steps_and_on_call_cancelled() -> None:
    flag = {"stop": False}
    calls: list[str] = []

    def fake_call(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        calls.append(name)
        flag["stop"] = True
        return {"ok": True}

    steps = [
        {"tool": "log_mark", "args": {}},
        {"tool": "tap", "args": {"x": 10, "y": 20}},
    ]
    result = flow.run_steps(steps, fake_call, device="SER001", cancelled=lambda: flag["stop"])
    assert calls == ["log_mark"]
    assert result["status"] == "cancelled"
    assert result["steps_run"] == 1 and result["steps_total"] == 2
    assert result["failed_step"] is None

    # Raising CallCancelled inside a long tool also yields status="cancelled".
    def raising_call(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
        raise mcp_tools.CallCancelled()

    cancelled_mid = flow.run_steps(steps, raising_call, device="SER001")
    assert cancelled_mid["status"] == "cancelled" and cancelled_mid["steps_run"] == 0


def test_another_device_in_a_step_is_rejected_before_any_step_runs() -> None:
    calls: list[str] = []
    steps = [
        {"tool": "log_mark", "args": {"device": "SER001"}},
        {"tool": "tap", "args": {"device": "SER999", "x": 10, "y": 20}},
    ]
    result = flow.run_steps(
        steps,
        lambda name, _args: (calls.append(name), {"ok": True})[1],
        device="SER001",
    )
    assert calls == []
    assert result["status"] == "invalid"
    assert result["steps_run"] == 0
    assert result["failed_step"] is not None
    assert result["failed_step"]["index"] == 1
    assert result["failed_step"]["error"]["error"] == "device_mismatch"


def test_flow_file_validation_and_variable_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENV_ONLY_VAR", "from-env")

    # Oversized (> 256 KB) rejected
    big = tmp_path / "big.flow.json"
    big.write_bytes(b" " * (flow.MAX_FLOW_BYTES + 1))
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.load_flow_file(big)
    assert exc_info.value.code == "file_too_large"

    # Invalid UTF-8 and UTF-8 BOM rejected
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.parse_flow_bytes(b"\xff\xfe{}")
    assert exc_info.value.code == "invalid_utf8"

    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.parse_flow_bytes(b'\xef\xbb\xbf{"schema":"adapt.flow/1","name":"x","steps":[{"tool":"log_mark","args":{}}]}')
    assert exc_info.value.code == "invalid_utf8"

    # Duplicate JSON keys rejected
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.parse_flow_bytes(
            b'{"schema":"adapt.flow/1","name":"x","name":"y","steps":[{"tool":"log_mark","args":{}}]}'
        )
    assert exc_info.value.code == "duplicate_key"

    # Unknown top-level key rejected
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.parse_flow_bytes(
            json.dumps({
                "schema": "adapt.flow/1",
                "name": "bad",
                "include": "other.json",
                "steps": [{"tool": "log_mark", "args": {}}],
            }).encode("utf-8")
        )
    assert exc_info.value.code == "unknown_key"

    # Environment variable lookup never happens: undeclared ${ENV_ONLY_VAR} is an error
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.parse_flow_bytes(
            json.dumps({
                "schema": "adapt.flow/1",
                "name": "env-leak",
                "steps": [{"tool": "ui_tap_text", "args": {"text": "${ENV_ONLY_VAR}"}}],
            }).encode("utf-8")
        )
    assert exc_info.value.code == "undeclared_variable"

    # Expressions and unclosed placeholders are rejected
    for bad_expr in ("${1+1}", "${QUERY:-fallback}", "${}", "prefix ${UNCLOSED"):
        with pytest.raises(flow.FlowValidationError) as exc_info:
            flow.parse_flow_bytes(
                json.dumps({
                    "schema": "adapt.flow/1",
                    "name": "expr",
                    "variables": ["QUERY"],
                    "steps": [{"tool": "type", "args": {"text": bad_expr}}],
                }).encode("utf-8")
            )
        assert exc_info.value.code == "invalid_placeholder"

    # Missing variable and extra undeclared runtime variable rejected before anything runs
    valid_def = flow.parse_flow_bytes(
        json.dumps({
            "schema": "adapt.flow/1",
            "name": "login",
            "variables": ["USER", "PASS"],
            "steps": [
                {"tool": "type", "args": {"text": "${USER}"}},
                {"tool": "type", "args": {"text": "${PASS}"}},
            ],
        }).encode("utf-8")
    )
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.bind_flow(valid_def, {"USER": "alice"})
    assert exc_info.value.code == "missing_variable"

    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.bind_flow(valid_def, {"USER": "alice", "PASS": SECRET, "EXTRA": SECRET})
    assert exc_info.value.code == "undeclared_variable"
    assert SECRET not in exc_info.value.message

    # Single-pass substitution: variable values containing `${...}` are treated as literal data
    bound = flow.bind_flow(valid_def, {"USER": "${PASS}", "PASS": SECRET})
    assert bound[0]["args"]["text"] == "${PASS}"
    assert bound[1]["args"]["text"] == SECRET


def test_typed_text_never_appears_in_results_errors_or_previews(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    literal_flow = _write_flow(
        tmp_path,
        {
            "schema": "adapt.flow/1",
            "name": "literal-secret",
            "steps": [
                {"tool": "type", "label": "Enter password", "args": {"text": SECRET}},
                {"tool": "key", "args": {"key": "ENTER"}},
            ],
        },
        name="literal.flow.json",
    )

    var_flow = _write_flow(
        tmp_path,
        {
            "schema": "adapt.flow/1",
            "name": "var-secret",
            "variables": ["PASS"],
            "steps": [
                {"tool": "type", "label": "Enter password", "args": {"text": "${PASS}"}},
                {"tool": "key", "args": {"key": "ENTER"}},
            ],
        },
        name="var.flow.json",
    )

    # 1. `adapt flow check` (human and --json) never echoes literal typed text
    for check_args in (["check", str(literal_flow)], ["check", str(literal_flow), "--json"]):
        res = _invoke(*check_args)
        assert res.exit_code == 0
        assert SECRET not in (res.stdout + res.stderr)
        assert str(len(SECRET)) in res.stdout

    # 2. `adapt flow run` preview without --yes (via --var and --var-stdin, human and --json)
    preview_human = _invoke("run", str(var_flow), "-s", "SER001", "--var", f"PASS={SECRET}")
    assert preview_human.exit_code == 0
    assert SECRET not in (preview_human.stdout + preview_human.stderr)
    assert f'"text_length": {len(SECRET)}' in preview_human.stdout

    preview_stdin_json = _invoke(
        "run", str(var_flow), "-s", "SER001", "--var-stdin", "PASS", "--json", stdin=SECRET + "\n"
    )
    assert preview_stdin_json.exit_code == 0 and preview_stdin_json.stderr == ""
    assert SECRET not in preview_stdin_json.stdout
    preview_doc = json.loads(preview_stdin_json.stdout)
    assert preview_doc["status"] == "preview"
    assert preview_doc["steps"][0]["args"] == {"text_length": len(SECRET)}

    # 3. `adapt flow run --yes` success never echoes typed text
    sent_texts: list[str] = []
    monkeypatch.setattr(mcp_tools, "tool_type", lambda text, device=None, char_delay_ms=0: (sent_texts.append(text), {"ok": True, "n": len(text)})[1])
    monkeypatch.setattr(mcp_tools, "tool_key", lambda key, device=None: {"ok": True, "key": key})

    passed_run = _invoke("run", str(var_flow), "-s", "SER001", "--var-stdin", "PASS", "--yes", "--json", stdin=SECRET)
    assert passed_run.exit_code == 0 and passed_run.stderr == ""
    assert sent_texts == [SECRET]
    assert SECRET not in passed_run.stdout

    # 4. `adapt flow run --yes` failure — even if a faulty caller echoes `text` in its error payload!
    monkeypatch.setattr(
        mcp_tools,
        "tool_type",
        lambda text, device=None, char_delay_ms=0: {"error": "adb_error", "message": f"failed sending {text}", "text": text},
    )
    failed_json = _invoke("run", str(var_flow), "-s", "SER001", "--var", f"PASS={SECRET}", "--yes", "--json")
    assert failed_json.exit_code == 1 and failed_json.stderr == ""
    assert SECRET not in failed_json.stdout

    failed_human = _invoke("run", str(var_flow), "-s", "SER001", "--var", f"PASS={SECRET}", "--yes")
    assert failed_human.exit_code == 1
    assert SECRET not in (failed_human.stdout + failed_human.stderr)

    # 5. Validation errors on bad typed text (control char, undeclared placeholder, multiline stdin)
    bad_ctrl = _invoke("run", str(var_flow), "-s", "SER001", "--var", f"PASS={SECRET}\tbad", "--json")
    assert bad_ctrl.exit_code == 1 and bad_ctrl.stderr == ""
    assert SECRET not in bad_ctrl.stdout

    bad_multiline = _invoke("run", str(var_flow), "-s", "SER001", "--var-stdin", "PASS", stdin=f"{SECRET}\nsecond")
    assert bad_multiline.exit_code == 1
    assert SECRET not in (bad_multiline.stdout + bad_multiline.stderr)

    bad_template = _write_flow(
        tmp_path,
        {
            "schema": "adapt.flow/1",
            "name": "undeclared-in-type",
            "steps": [{"tool": "type", "args": {"text": f"{SECRET}${{MISSING}}"}}],
        },
        name="bad_template.flow.json",
    )
    bad_check = _invoke("check", str(bad_template))
    assert bad_check.exit_code == 1
    assert SECRET not in (bad_check.stdout + bad_check.stderr)


def test_several_phones_run_sequentially_and_exit_nonzero_if_one_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow_path = _write_flow(
        tmp_path,
        {
            "schema": "adapt.flow/1",
            "name": "multi-phone-smoke",
            "steps": [
                {"tool": "app_launch", "label": "Launch app", "args": {"package": "com.example.app"}},
                {"tool": "ui_tap_text", "label": "Tap Continue", "args": {"text": "Continue"}},
                {"tool": "app_state", "label": "Check state", "args": {"package": "com.example.app"}},
            ],
        },
    )

    events: list[tuple[str, str]] = []

    def fake_launch(*, device: str | None, package: str, activity: str | None = None, wait: bool = True) -> dict[str, Any]:
        assert device is not None and package == "com.example.app"
        events.append((device, "app_launch"))
        return {"ok": True, "package": package}

    def fake_tap_text(*, device: str | None, text: str | None = None, resource_id: str | None = None, index: int | None = None) -> dict[str, Any]:
        assert device is not None
        events.append((device, "ui_tap_text"))
        if device == "PHONE_B":
            return {"error": "ui_no_match", "message": "Continue button not found.", "devices": []}
        return {"ok": True, "tapped": [100, 200]}

    def fake_state(*, device: str | None, package: str) -> dict[str, Any]:
        assert device is not None
        events.append((device, "app_state"))
        return {"package": package, "running": True, "foreground": True}

    monkeypatch.setattr(agent_tools, "tool_app_launch", fake_launch)
    monkeypatch.setattr(agent_tools, "tool_ui_tap_text", fake_tap_text)
    monkeypatch.setattr(agent_tools, "tool_app_state", fake_state)

    partial = _invoke("run", str(flow_path), "-s", "PHONE_A", "-s", "PHONE_B", "-s", "PHONE_C", "--yes", "--json")
    assert partial.exit_code == 1 and partial.stderr == ""
    report = json.loads(partial.stdout)
    assert report["schema"] == cli_flow.FLOW_RUN_SCHEMA
    assert report["ok"] is False and report["status"] == "failed"
    assert report["passed_devices"] == ["PHONE_A", "PHONE_C"]
    assert report["failed_devices"] == ["PHONE_B"]
    assert [r["status"] for r in report["results"]] == ["passed", "failed", "passed"]
    assert [r["steps_run"] for r in report["results"]] == [3, 2, 3]
    # PHONE_B stopped at step 2 (no app_state on PHONE_B), then PHONE_C ran in full.
    assert events == [
        ("PHONE_A", "app_launch"),
        ("PHONE_A", "ui_tap_text"),
        ("PHONE_A", "app_state"),
        ("PHONE_B", "app_launch"),
        ("PHONE_B", "ui_tap_text"),
        ("PHONE_C", "app_launch"),
        ("PHONE_C", "ui_tap_text"),
        ("PHONE_C", "app_state"),
    ]

    # When every phone passes, exit code is 0.
    events.clear()
    all_ok = _invoke("run", str(flow_path), "-s", "PHONE_A", "-s", "PHONE_C", "--yes", "--json")
    assert all_ok.exit_code == 0 and all_ok.stderr == ""
    ok_report = json.loads(all_ok.stdout)
    assert ok_report["ok"] is True and ok_report["status"] == "passed"
    assert ok_report["failed_devices"] == []


def test_cli_call_step_tool_catches_safety_and_server_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_unsafe(**_kw: Any) -> dict[str, Any]:
        raise UnsafeAdbServerError("foreign port 5037")

    monkeypatch.setattr(mcp_tools, "tool_tap", raise_unsafe)
    unsafe = cli_flow.call_step_tool("tap", {"device": "SER001", "x": 1, "y": 2})
    assert unsafe["error"] == "unsafe_shared_server"

    def raise_safety(**_kw: Any) -> dict[str, Any]:
        raise ForbiddenArgv("pm clear com.example.app")

    monkeypatch.setattr(mcp_tools, "tool_tap", raise_safety)
    refused = cli_flow.call_step_tool("tap", {"device": "SER001", "x": 1, "y": 2})
    assert refused["error"] == "adb_command_refused"
    assert "pm clear" not in json.dumps(refused)

    def raise_timeout(**_kw: Any) -> dict[str, Any]:
        raise subprocess.TimeoutExpired(["adb"], 20)

    monkeypatch.setattr(mcp_tools, "tool_tap", raise_timeout)
    timed_out = cli_flow.call_step_tool("tap", {"device": "SER001", "x": 1, "y": 2})
    assert timed_out["error"] == "adb_timeout"


def test_typed_text_is_hidden_where_other_steps_repeat_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def steps(typed: str, shown: str) -> list[dict[str, Any]]:
        return [
            {"tool": "type", "label": f"Enter {shown}", "args": {"text": typed}, "expect": {"text": shown}},
            {"tool": "ui_tap_text", "args": {"text": f"Use {shown}", "match": "contains"}},
            {"tool": "ui_tap_text", "args": {"text": "Continue"}},
        ]

    base = {"schema": "adapt.flow/1", "name": "repeat"}
    literal = _write_flow(tmp_path, {**base, "steps": steps(SECRET, SECRET)}, name="lit.flow.json")
    # The variable is only part of the typed text, but other steps show its value alone.
    templated = _write_flow(
        tmp_path, {**base, "variables": ["PASS"], "steps": steps("user ${PASS}", "${PASS}")}, name="tpl.flow.json"
    )
    given = ["-s", "SER001", "--var", f"PASS={SECRET}"]
    checked = _invoke("check", str(literal), "--json")
    preview = _invoke("run", str(templated), *given, "--json")
    monkeypatch.setattr(mcp_tools, "tool_type", lambda text, device=None, char_delay_ms=0: {"ok": True})
    monkeypatch.setattr(agent_tools, "tool_ui_wait", lambda **kwargs: {"error": "timeout", "message": f"no {SECRET}"})
    ran = _invoke("run", str(templated), *given, "--yes", "--json")
    for res, code in ((checked, 0), (preview, 0), (ran, 1)):
        assert res.exit_code == code, res.stdout
        assert SECRET not in res.stdout + res.stderr
        assert "<redacted:" in res.stdout
    shown = json.loads(preview.stdout)["steps"]
    assert shown[1]["args"]["match"] == "contains" and shown[2]["args"]["text"] == "Continue"


def test_json_purity_across_check_preview_run_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    valid_path = _write_flow(
        tmp_path,
        {
            "schema": "adapt.flow/1",
            "name": "purity",
            "steps": [{"tool": "log_mark", "args": {}}],
        },
    )
    missing_path = tmp_path / "does-not-exist.flow.json"

    monkeypatch.setattr(agent_tools, "tool_log_mark", lambda *, device: {"mark": "12-25 00:00:00.000", "precision": "ms"})

    cases = [
        (["check", str(valid_path), "--json"], 0, cli_flow.FLOW_CHECK_SCHEMA),
        (["check", str(missing_path), "--json"], 1, cli_flow.FLOW_CHECK_SCHEMA),
        (["run", str(valid_path), "-s", "SER001", "--json"], 0, cli_flow.FLOW_RUN_SCHEMA),
        (["run", str(valid_path), "-s", "SER001", "--yes", "--json"], 0, cli_flow.FLOW_RUN_SCHEMA),
        (["run", str(valid_path), "-s", "   ", "--yes", "--json"], 1, cli_flow.FLOW_RUN_SCHEMA),
    ]
    for argv, expected_exit, expected_schema in cases:
        res = _invoke(*argv)
        assert res.exit_code == expected_exit
        assert res.stderr == ""
        parsed = json.loads(res.stdout)
        assert isinstance(parsed, dict)
        assert parsed["schema"] == expected_schema


def test_shipped_settings_search_example_is_valid() -> None:
    example = ROOT / "examples" / "settings-search.flow.json"
    res = _invoke("check", str(example), "--json")
    assert res.exit_code == 0 and res.stderr == ""
    report = json.loads(res.stdout)
    assert report["schema"] == cli_flow.FLOW_CHECK_SCHEMA
    assert report["ok"] is True and report["status"] == "valid"

    flow_def = flow.load_flow_file(example)
    bound = flow.bind_flow(flow_def, {"QUERY": "Battery"}, device="SERIAL")
    assert len(bound) == report["steps_total"]


def test_waits_never_outlive_the_total_time_limit() -> None:
    now = [0.0]
    waits: list[int] = []

    def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "ui_wait":
            waits.append(args["timeout_s"])
            now[0] += 6
            return {"met": True}
        return {"ok": True}

    steps = [
        {"tool": "ui_wait", "args": {"text": "A", "timeout_s": 55}},
        {"tool": "key", "args": {"key": "BACK"}, "expect": {"text": "B", "timeout_s": 30}},
        {"tool": "ui_wait", "args": {"text": "C"}},
    ]
    report = flow.run_steps(steps, call, device="SER", timeout_s=15, clock=lambda: now[0])
    assert report["status"] == "passed"
    assert waits == [15, 9, 3]


def test_match_and_scroll_to_reach_the_tools() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        seen.append((name, args))
        return {"ok": True, "met": True}

    steps = [{
        "tool": "ui_tap_text", "args": {"text": "battery", "match": "contains", "scroll_to": True},
        "expect": {"text": "usage", "match": "ignore_case"},
    }]
    assert flow.run_steps(steps, call, device="SER")["status"] == "passed"
    assert seen[0] == ("ui_tap_text", {"text": "battery", "match": "contains", "scroll_to": True, "device": "SER"})
    assert seen[1][1]["match"] == "ignore_case"
    for bad in ({"text": "a", "match": "regex"}, {"text": "a", "match": []}, {"text": "a", "scroll_to": 1}):
        assert flow.run_steps([{"tool": "ui_tap_text", "args": bad}], call, device="SER")["status"] == "invalid"
