"""`adapt flow check` and `adapt flow run`: validate and run bounded UI step flows.

Works without the optional `mcp` extra by dispatching allowlisted step tools directly
to `adapt_adb.mcp.tools` and `adapt_adb.mcp.agent_tools`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import typer

from adapt_adb import screen_lock
from adapt_adb.adb import AdbProbeError
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_guide import GUIDES
from adapt_adb.failure_report import (
    MCP_ERROR_MAP,
    FailureContext,
    attach_failure,
    emit_failure,
    refine_mcp_failure_id,
)
from adapt_adb.flow import (
    DEFAULT_TIMEOUT_S,
    MAX_TIMEOUT_S,
    MAX_VARIABLE_VALUE_CHARS,
    FlowValidationError,
    StepCaller,
    bind_flow,
    is_valid_device_name,
    is_variable_name,
    load_flow_file,
    preview_steps,
    resolve_flow_package,
    run_steps,
    typed_variable_values,
)
from adapt_adb.safety import SafetyError

FLOW_CHECK_SCHEMA = "adapt.flow.check/1"
FLOW_RUN_SCHEMA = "adapt.flow.run/1"

flow_app = typer.Typer(
    help="Validate `.flow.json` files offline and preview or run UI step flows on named devices.",
    no_args_is_help=True,
)


def _pick(args: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    return {k: args[k] for k in keys if k in args}


# Loaded on first use: importing the MCP package would slow the start of every `adapt` command.
def _mcp_tools() -> Any:
    from adapt_adb.mcp import tools

    return tools


def _agent_tools() -> Any:
    from adapt_adb.mcp import agent_tools

    return agent_tools


def _pause(args: Mapping[str, Any]) -> dict[str, Any]:
    time.sleep(args["duration_ms"] / 1000)
    return {"ok": True}


# What a `ui_tap_text` step may pass on, here and in a desktop test.
TAP_TEXT_ARGS = ("text", "resource_id", "match", "near", "index", "scroll_to", "hold_ms", "count", "require", "forbid")

STEP_TOOL_MAP: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    "tap": lambda args: _mcp_tools().tool_tap(
        device=args["device"],
        x=args["x"],
        y=args["y"],
        **_pick(args, "hold_ms", "count"),
    ),
    "swipe": lambda args: _mcp_tools().tool_swipe(
        device=args["device"],
        x1=args["x1"],
        y1=args["y1"],
        x2=args["x2"],
        y2=args["y2"],
        **_pick(args, "duration_ms", "fingers"),
    ),
    "pinch": lambda args: _mcp_tools().tool_pinch(**args),
    "key": lambda args: _mcp_tools().tool_key(**args),
    "type": lambda args: _mcp_tools().tool_type(
        device=args["device"],
        text=args["text"],
        **_pick(args, "char_delay_ms"),
    ),
    "ui_tap_text": lambda args: _agent_tools().tool_ui_tap_text(
        device=args["device"],
        **_pick(args, *TAP_TEXT_ARGS),
    ),
    "ui_wait": lambda args: _agent_tools().tool_ui_wait(
        device=args["device"],
        **_pick(args, "text", "resource_id", "match", "near", "gone", "timeout_s"),
    ),
    "app_launch": lambda args: _agent_tools().tool_app_launch(
        device=args["device"],
        package=args["package"],
        **_pick(args, "activity", "wait"),
    ),
    "app_stop": lambda args: _agent_tools().tool_app_stop(
        device=args["device"],
        package=args["package"],
    ),
    "app_open_link": lambda args: _agent_tools().tool_app_open_link(
        device=args["device"],
        uri=args["uri"],
        **_pick(args, "package"),
    ),
    "app_state": lambda args: _agent_tools().tool_app_state(
        device=args["device"],
        package=args["package"],
    ),
    "pause": _pause,
    "log_mark": lambda args: _agent_tools().tool_log_mark(
        device=args["device"],
    ),
}


def call_step_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one validated flow step to its `tool_*` function with safety guards."""
    handler = STEP_TOOL_MAP.get(tool_name)
    if handler is None:
        return {"error": "unknown_tool", "message": f"Disallowed or unknown flow tool '{tool_name}'.", "devices": []}
    try:
        return handler(arguments)
    except UnsafeAdbServerError as exc:
        return _mcp_tools().unsafe_server_error(exc)
    except SafetyError:
        return _mcp_tools().refused_command_error()
    except subprocess.TimeoutExpired:
        return {"error": "adb_timeout", "message": "ADB operation timed out.", "devices": []}
    except AdbProbeError:
        return {"error": "adb_probe_failed", "message": "ADB device enumeration failed; target state is unknown.", "devices": []}
    except OSError:
        return {"error": "adb_launch_failed", "message": "Could not execute ADB.", "devices": []}


def _known_failure_id(candidate: str | None) -> str | None:
    return candidate if isinstance(candidate, str) and candidate in GUIDES and candidate != "internal.unclassified" else None


def _error_payload_failure_id(error_payload: Mapping[str, Any], device: str | None = None) -> str | None:
    tagged_id = _known_failure_id(getattr(error_payload, "failure_id", None))
    if tagged_id is not None:
        return tagged_id
    err_code = error_payload.get("error")
    if isinstance(err_code, str) and err_code in MCP_ERROR_MAP:
        return _known_failure_id(refine_mcp_failure_id(err_code, error_payload, device))
    return None


def parse_cli_variables(
    var_options: Sequence[str] | None = None,
    var_stdin_names: Sequence[str] | None = None,
    *,
    stdin: Any = None,
) -> dict[str, str]:
    """Parse `--var NAME=VALUE` and `--var-stdin NAME` without echoing values in errors."""
    values: dict[str, str] = {}
    for entry in var_options or ():
        name, sep, value = entry.partition("=")
        if not sep or not is_variable_name(name):
            raise FlowValidationError(
                "invalid_variable",
                "Each `--var` option must have the form `NAME=VALUE` with a valid variable name.",
            )
        if name in values:
            raise FlowValidationError("invalid_variable", f"Variable '{name}' was supplied more than once.")
        if len(value) > MAX_VARIABLE_VALUE_CHARS:
            raise FlowValidationError(
                "invalid_variable",
                f"Variable '{name}' exceeds the {MAX_VARIABLE_VALUE_CHARS}-character limit.",
            )
        values[name] = value

    stdin_names = list(var_stdin_names or ())
    if len(stdin_names) > 1:
        raise FlowValidationError(
            "invalid_variable",
            "Pass `--var-stdin` at most once; standard input carries one variable value.",
        )
    if stdin_names:
        stdin_name = stdin_names[0]
        if not is_variable_name(stdin_name):
            raise FlowValidationError(
                "invalid_variable",
                "`--var-stdin` requires a valid variable name matching `[A-Za-z_][A-Za-z0-9_]*`.",
            )
        if stdin_name in values:
            raise FlowValidationError("invalid_variable", f"Variable '{stdin_name}' was supplied more than once.")
        stream = sys.stdin if stdin is None else stdin
        if stream is None:
            raise FlowValidationError("missing_variable", f"Standard input is unavailable for variable '{stdin_name}'.")
        raw = stream.read(MAX_VARIABLE_VALUE_CHARS + 3)
        if raw.endswith("\r\n"):
            raw = raw[:-2]
        elif raw.endswith(("\n", "\r")):
            raw = raw[:-1]
        if "\n" in raw or "\r" in raw:
            raise FlowValidationError(
                "invalid_variable",
                f"Standard input for variable '{stdin_name}' must be a single line.",
            )
        if len(raw) > MAX_VARIABLE_VALUE_CHARS:
            raise FlowValidationError(
                "invalid_variable",
                f"Variable '{stdin_name}' exceeds the {MAX_VARIABLE_VALUE_CHARS}-character limit.",
            )
        values[stdin_name] = raw
    return values


def _validate_target_devices(devices: Sequence[str]) -> list[str]:
    if not devices:
        raise FlowValidationError(
            "invalid_device",
            "Pass at least one target device with `-s DEVICE`.",
            failure_id="input.serial_invalid",
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in devices:
        if not is_valid_device_name(raw):
            raise FlowValidationError(
                "invalid_device",
                "Each `-s` target must be an exact, non-empty transport name without control characters.",
                failure_id="input.serial_invalid",
            )
        if raw in seen:
            raise FlowValidationError(
                "duplicate_device",
                f"Duplicate target device '{raw}'; pass each device at most once.",
            )
        seen.add(raw)
        cleaned.append(raw)
    return cleaned


def check_flow_file(path: Path) -> dict[str, Any]:
    """Validate `path` offline and return the `adapt.flow.check/1` report."""
    flow_def = load_flow_file(path)
    return {
        "schema": FLOW_CHECK_SCHEMA,
        "ok": True,
        "status": "valid",
        "name": flow_def.name,
        "description": flow_def.description,
        "package": flow_def.package,
        "variables": list(flow_def.variables),
        "steps_total": len(flow_def.steps),
        "steps": preview_steps(flow_def.steps, redact_templates=True),
    }


def _explain_locked(outcome: dict[str, Any], target: str) -> dict[str, Any]:
    """Say so when a step failed because the phone was locked."""
    if outcome["status"] != "failed":
        return outcome
    adb = _mcp_tools().resolve_adb()
    return screen_lock.explain(outcome, adb, target) if adb is not None else outcome


def _picture_saver(folder: Path, target: str, number: int, total: int, saved: list[str]) -> Callable[[int], str | None]:
    """Saves the screen after a step as `stepNN.png`, with `phoneN-` in front when several phones run the flow."""

    def save(index: int) -> str | None:
        from adapt_adb.mcp import observe
        from adapt_adb.render import screenshot

        tools = _mcp_tools()
        adb = tools.resolve_adb()
        if adb is None:
            return "no_adb"
        try:
            observe.settle_picture(adb, target)
            data = screenshot._capture_png(adb, target, tools.guarded_runner(adb))
            prefix = f"phone{number}-" if total > 1 else ""
            path = folder / f"{prefix}step{index + 1:02d}.png"
            with path.open("xb") as stream:
                stream.write(data)
        except Exception:  # noqa: BLE001 - a missing picture never fails the step
            return "screenshot_failed"
        saved.append(str(path))
        return None

    return save


def execute_flow(
    path: Path,
    *,
    devices: Sequence[str],
    variables: Mapping[str, str] | None = None,
    yes: bool = False,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    call: StepCaller = call_step_tool,
    pictures: Path | None = None,
) -> dict[str, Any]:
    """Load, bind, preview or run a flow across one or more devices sequentially."""
    targets = _validate_target_devices(devices)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or not (1 <= timeout_s <= MAX_TIMEOUT_S):
        raise FlowValidationError(
            "invalid_flow",
            f"`--timeout` must be an integer from 1 to {MAX_TIMEOUT_S} seconds.",
        )
    flow_def = load_flow_file(path)
    given_vars = dict(variables or {})
    per_device_steps: dict[str, list[dict[str, Any]]] = {}
    for target in targets:
        per_device_steps[target] = bind_flow(flow_def, given_vars, device=target)

    first_steps = per_device_steps[targets[0]]
    resolved_pkg = resolve_flow_package(flow_def, given_vars)
    secrets = typed_variable_values(flow_def, given_vars)

    if not yes:
        return {
            "schema": FLOW_RUN_SCHEMA,
            "ok": True,
            "status": "preview",
            "name": flow_def.name,
            "description": flow_def.description,
            "package": resolved_pkg,
            "devices": targets,
            "steps_total": len(first_steps),
            "steps": preview_steps(first_steps, secrets=secrets),
            "results": [],
            "note": "Nothing was run. Add --yes to execute these steps on the selected device(s).",
        }

    if pictures is not None:
        if not any(step.get("screenshot") for step in first_steps):
            raise FlowValidationError("invalid_flow", 'No step asks for a picture. Add "screenshot": true to a step.')
        try:
            pictures.mkdir(parents=True)
        except OSError as exc:
            raise FlowValidationError("invalid_flow", "`--pictures` needs a new folder that ADAPT can create.") from exc
    saved: list[str] = []
    results: list[dict[str, Any]] = []
    for number, target in enumerate(targets, 1):
        outcome = run_steps(
            per_device_steps[target],
            call,
            device=target,
            timeout_s=timeout_s,
            secrets=secrets,
            picture=_picture_saver(pictures, target, number, len(targets), saved) if pictures is not None else None,
        )
        if call is call_step_tool:
            outcome = _explain_locked(outcome, target)
        results.append(outcome)

    passed_devices = [r["device"] for r in results if r["status"] == "passed"]
    failed_devices = [r["device"] for r in results if r["status"] != "passed"]
    all_passed = not failed_devices
    overall_status = "passed" if all_passed else (results[0]["status"] if len(results) == 1 else "failed")

    report: dict[str, Any] = {
        "schema": FLOW_RUN_SCHEMA,
        "ok": all_passed,
        "status": overall_status,
        "name": flow_def.name,
        "description": flow_def.description,
        "package": resolved_pkg,
        "devices": targets,
        "steps_total": len(first_steps),
        "passed_devices": passed_devices,
        "failed_devices": failed_devices,
        "results": results,
    }
    if pictures is not None:
        report["pictures"] = saved
    if not all_passed:
        for res in results:
            failed = res.get("failed_step")
            if isinstance(failed, Mapping) and isinstance(failed.get("error"), Mapping):
                fid = _error_payload_failure_id(failed["error"], res.get("device"))
                if fid is not None:
                    report = attach_failure(report, fid, FailureContext.from_runtime(command="flow run"))
                    break
    return report


def _format_preview_lines(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    for entry in steps:
        idx = int(entry["index"]) + 1
        tool = entry["tool"]
        label = f" {entry['label']}" if entry.get("label") else ""
        args_json = json.dumps(entry["args"], sort_keys=True)
        exp = f" expect={json.dumps(entry['expect'], sort_keys=True)}" if entry.get("expect") else ""
        shot = " (picture)" if entry.get("screenshot") else ""
        lines.append(f"  {idx}. [{tool}]{label}  {args_json}{exp}{shot}")
    return lines


def _validation_error_report(schema: str, exc: FlowValidationError, *, devices: Sequence[str] = ()) -> dict[str, Any]:
    failed_step = (
        {
            "index": exc.step_index,
            "label": exc.step_label,
            "tool": exc.step_tool,
            "error": exc.to_error_payload(),
        }
        if exc.step_index is not None
        else None
    )
    payload: dict[str, Any] = {
        "schema": schema,
        "ok": False,
        "status": "invalid",
        "error": exc.code,
        "message": exc.message,
        "failed_step": failed_step,
    }
    if schema == FLOW_RUN_SCHEMA:
        payload["devices"] = list(devices)
        payload["results"] = []
    fid = _known_failure_id(exc.failure_id)
    if fid is not None:
        cmd = "flow check" if schema == FLOW_CHECK_SCHEMA else "flow run"
        payload = attach_failure(payload, fid, FailureContext.from_runtime(command=cmd))
    return payload


@flow_app.command("check")
def flow_check_command(
    file: Path = typer.Argument(..., help="Path to a `.flow.json` file (UTF-8, at most 256 KB)."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report on stdout."),
) -> None:
    """Validate a `.flow.json` file offline without contacting any device."""
    try:
        report = check_flow_file(file)
    except FlowValidationError as exc:
        err_report = _validation_error_report(FLOW_CHECK_SCHEMA, exc)
        if json_output:
            typer.echo(json.dumps(err_report, indent=2))
        else:
            typer.echo(f"Error: {exc.message}", err=True)
            fid = _known_failure_id(exc.failure_id)
            if fid is not None:
                emit_failure(fid, FailureContext.from_runtime(command="flow check"))
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return

    typer.echo(f"ADAPT / FLOW CHECK\nStatus: {report['status']}\nFlow: {report['name']} ({report['steps_total']} step(s))")
    if report["variables"]:
        typer.echo("Variables: " + ", ".join(report["variables"]))
    for line in _format_preview_lines(report["steps"]):
        typer.echo(line)


@flow_app.command("run")
def flow_run_command(
    file: Path = typer.Argument(..., help="Path to a `.flow.json` file (UTF-8, at most 256 KB)."),
    devices: list[str] = typer.Option(..., "--serial", "-s", "--device", help="Exact ADB target from `adapt devices`; repeat for several phones."),
    var: list[str] | None = typer.Option(None, "--var", help="Bind a declared variable as `NAME=VALUE`; repeat for several."),
    var_stdin: list[str] | None = typer.Option(None, "--var-stdin", help="Read one declared variable's value from stdin (pass at most once)."),
    timeout_s: int = typer.Option(DEFAULT_TIMEOUT_S, "--timeout", help=f"Total time limit per device in seconds (1-{MAX_TIMEOUT_S})."),
    pictures: Path | None = typer.Option(None, "--pictures", help="New folder for the pictures of steps with \"screenshot\": true."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Execute the steps on each device. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report on stdout."),
) -> None:
    """Preview or run a validated `.flow.json` file across one or more explicitly named devices."""
    try:
        variables = parse_cli_variables(var, var_stdin)
        report = execute_flow(
            file,
            devices=devices,
            variables=variables,
            yes=yes,
            timeout_s=timeout_s,
            pictures=pictures,
        )
    except FlowValidationError as exc:
        safe_devices = [d for d in devices if is_valid_device_name(d)]
        err_report = _validation_error_report(FLOW_RUN_SCHEMA, exc, devices=safe_devices)
        if json_output:
            typer.echo(json.dumps(err_report, indent=2))
        else:
            typer.echo(f"Error: {exc.message}", err=True)
            fid = _known_failure_id(exc.failure_id)
            if fid is not None:
                emit_failure(fid, FailureContext.from_runtime(command="flow run"))
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps(report, indent=2))
        if not report["ok"]:
            raise typer.Exit(code=1)
        return

    if report["status"] == "preview":
        typer.echo(
            f"ADAPT / FLOW PREVIEW\nFlow: {report['name']} ({report['steps_total']} step(s))\n"
            f"Devices: {', '.join(report['devices'])}"
        )
        for line in _format_preview_lines(report["steps"]):
            typer.echo(line)
        typer.echo(report["note"])
        return

    typer.echo(f"ADAPT / FLOW RUN\nFlow: {report['name']}")
    for outcome in report["results"]:
        verdict = str(outcome["status"]).upper()
        detail = f" - {outcome['reason']}" if outcome.get("reason") else ""
        typer.echo(
            f"  {outcome['device']}: {verdict} "
            f"({outcome['steps_run']}/{outcome['steps_total']} step(s), {outcome['duration_ms']} ms){detail}"
        )
    passed_n = len(report["passed_devices"])
    total_n = len(report["results"])
    typer.echo(f"Summary: {passed_n}/{total_n} device(s) passed.")
    if report.get("pictures"):
        typer.echo(f"Pictures: {len(report['pictures'])} in {pictures}")
    if not report["ok"]:
        fid = _known_failure_id((report.get("failure") or {}).get("id"))
        if fid is not None:
            emit_failure(fid, FailureContext.from_runtime(command="flow run"))
        raise typer.Exit(code=1)
