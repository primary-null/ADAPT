"""Stdio MCP server for ADAPT v1 using the official Python MCP SDK."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from functools import partial
from typing import Any

from adapt_adb import __version__ as ADAPT_VERSION
from adapt_adb import agent_guide, failure_report, flow, metrics
from adapt_adb.adb import AdbProbeError
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.mcp import agent_tools
from adapt_adb.mcp import api_version
from adapt_adb.mcp import install_hint
from adapt_adb.mcp import leases as mcp_leases
from adapt_adb.mcp import observe as mcp_observe
from adapt_adb.mcp import resources as mcp_resources
from adapt_adb.mcp import steps as mcp_steps
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.mcp.access import (
    AccessPolicy,
    CONTENT_NOTICE,
    CONTENT_TRUST,
    DEVICE_TEXT_TOOLS,
    DEVICE_TOOLS,
    LEASED_TOOLS,
    MUTATING_TOOLS,
    mark_untrusted_device_text,
    tool_annotation_hints,
    tool_title,
)
from adapt_adb.failure_report import tag_payload
from adapt_adb.safety import SafetyError


_TOOL_SCHEMAS = {item["name"]: item["inputSchema"] for item in mcp_tools.TOOL_SCHEMAS}
# Per-event-loop limiter (an anyio RunVar), created on first tool call inside the loop.
_DEVICE_CALL_LIMITER: Any = None
DEVICE_BUSY_FAILURE_ID = "device.busy"
_LOG = logging.getLogger("adapt_adb.mcp.server")
_UNSET: Any = object()


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    return False


def _value_matches(value: Any, prop: dict[str, Any]) -> bool:
    """Whether one argument value (or list item) satisfies its schema."""
    expected = prop.get("type")
    if expected and not _matches_json_type(value, expected):
        return False
    if "enum" in prop and value not in prop["enum"]:
        return False
    if isinstance(value, list):
        items = prop.get("items", {})
        if not prop.get("minItems", 0) <= len(value) <= prop.get("maxItems", 16):
            return False
        return all(_value_matches(item, items) for item in value)
    if isinstance(value, str):
        if not prop.get("minLength", 0) <= len(value) <= prop.get("maxLength", mcp_tools.DEFAULT_MAX_STRING_LENGTH):
            return False
        if "pattern" in prop and re.search(prop["pattern"], value) is None:
            return False
    if "minimum" in prop and value < prop["minimum"]:
        return False
    return not ("maximum" in prop and value > prop["maximum"])


def _invalid_arguments(name: str, arguments: Any) -> list[str]:
    """Names of the arguments that break the tool's schema: missing, wrong, or `unknown` for a name
    the tool does not have (such a name is the caller's own text, so it is not repeated)."""
    schema = _TOOL_SCHEMAS.get(name)
    if schema is None:
        return []
    if not isinstance(arguments, dict):
        return ["unknown"]
    properties = schema.get("properties", {})
    wrong = [key for key in schema.get("required", []) if key not in arguments]
    wrong += [key for key, value in arguments.items() if key in properties and not _value_matches(value, properties[key])]
    for key in ("devices", "options"):
        values = arguments.get(key)
        if key in properties and isinstance(values, list) and key not in wrong and len(set(values)) != len(values):
            wrong.append(key)
    if name == "type" and "text" not in wrong and any(ord(ch) < 32 or ord(ch) == 127 for ch in arguments.get("text", "")):
        wrong.append("text")
    if schema.get("additionalProperties") is False and any(key not in properties for key in arguments):
        wrong.append("unknown")
    return wrong


def _arguments_match_schema(name: str, arguments: Any) -> bool:
    """Validate the simple JSON-schema subset used by ADAPT tools."""
    return not _invalid_arguments(name, arguments)


def _with_failure(
    payload: dict[str, Any],
    policy: AccessPolicy,
    *,
    name: str | None = None,
    arguments: Any = None,
    failure_id: str | None = None,
) -> dict[str, Any]:
    """Add the additive agent-facing `failure` object to an error payload (success is unchanged)."""
    if not isinstance(payload, dict) or "error" not in payload:
        return payload
    hint = None
    if payload["error"] == "invalid_params" and name in _TOOL_SCHEMAS:
        required = _TOOL_SCHEMAS[name].get("required") or []
        if required:
            hint = "Required arguments: " + ", ".join(required) + "."
    elif payload["error"] == "need_device" and name in MUTATING_TOOLS:
        hint = (
            "Pass `device` with one value from `devices[].device`, even when only one device is "
            "listed: this tool never chooses a device itself."
        )
    requested = arguments.get("device") if isinstance(arguments, dict) and isinstance(arguments.get("device"), str) else None
    failure = failure_report.mcp_failure(
        str(payload["error"]), payload, exposes=policy.exposes, failure_id=failure_id,
        requested_device=requested, argument_hint=hint,
    )
    return {**payload, "failure": failure}


def _tool_result(types: Any, content: list[Any], *, is_error: bool) -> Any:
    """Every tool result is built here, so each one carries the tool API version in `_meta`.

    The version is never added to the JSON payload text: agents parse that text.
    """
    return types.CallToolResult(content=content, isError=is_error, _meta=api_version.result_meta())


def _json_result(types: Any, payload: dict[str, Any], *, is_error: bool) -> Any:
    return _tool_result(types, [types.TextContent(type="text", text=json.dumps(payload))], is_error=is_error)


def _error_result(types: Any, error: str, message: str, failure: dict[str, Any] | None = None, **extra: Any) -> Any:
    payload = {"error": error, "message": message, **extra, "devices": []}
    if failure is not None:
        payload["failure"] = failure
    return _json_result(types, payload, is_error=True)


def server_instructions(policy: AccessPolicy | None = None) -> str:
    """The `instructions` sent at initialize: the agent orientation plus the tool API version."""
    return agent_guide.mcp_instructions(policy) + "\n\n" + api_version.instructions_line()


def _configure_stderr_logging() -> logging.Logger:
    """Ensure all ADAPT and MCP logging goes exclusively to stderr (never stdout)."""
    logger = logging.getLogger("adapt_adb")
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.WARNING)

    root_mcp = logging.getLogger("mcp")
    root_mcp.propagate = False
    if not root_mcp.handlers:
        mcp_handler = logging.StreamHandler(sys.stderr)
        mcp_handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
        root_mcp.addHandler(mcp_handler)
    root_mcp.setLevel(logging.WARNING)
    return logger


def _require_mcp_sdk() -> tuple[Any, Any, Any]:
    """Import and return (anyio, mcp.types, mcp.server) or raise ImportError if missing."""
    if sys.modules.get("mcp") is None and "mcp" in sys.modules:
        raise ImportError("MCP SDK is not installed.")
    import anyio
    import mcp.server as mcp_server_mod
    import mcp.types as types

    return anyio, types, mcp_server_mod


def get_mcp_tools(policy: AccessPolicy | None = None) -> list[Any]:
    """Advertise only tools available to this local session."""
    _, types, _ = _require_mcp_sdk()
    policy = policy or AccessPolicy()
    tools = []
    for schema in mcp_tools.TOOL_SCHEMAS:
        if not policy.exposes(schema["name"]):
            continue
        inputs = deepcopy(schema["inputSchema"])
        description = schema["description"]
        # A one-device `--device` session lets tools that act on the phone omit `device`.
        implicit = policy.default_device(schema["name"])
        restricted = policy.allowed_devices is not None and schema["name"] in DEVICE_TOOLS
        if (restricted or schema["name"] in MUTATING_TOOLS) and implicit is None:
            inputs.setdefault("required", [])
            # A tool that takes `device` or `devices` cannot list either as required.
            if "device" not in inputs["required"] and "devices" not in inputs["properties"]:
                inputs["required"].append("device")
        if restricted:
            inputs["properties"]["device"]["enum"] = list(policy.allowed_devices)
            if "devices" in inputs["properties"]:
                inputs["properties"]["devices"]["items"]["enum"] = list(policy.allowed_devices)
        if implicit is not None:
            description += (
                " This session was started with a single --device, so `device` may be omitted "
                "and then means that target."
            )
        tools.append(_build_tool(types, schema["name"], description, inputs))
    return tools


def _build_tool(types: Any, name: str, description: str, inputs: dict[str, Any]) -> Any:
    """One advertised tool with its title and annotations, both derived from `access.py`."""
    title = tool_title(name)
    return types.Tool(
        name=name,
        title=title,
        description=description,
        inputSchema=inputs,
        annotations=types.ToolAnnotations(title=title, **tool_annotation_hints(name)),
    )


def device_busy_payload(device: str, holder: mcp_leases.Holder) -> dict[str, Any]:
    """The refusal for an acting call on a phone another session or agent holds; no command reached it."""
    who = f"Agent {holder.agent} of this session" if holder.same_session else \
        f"Another ADAPT session ({holder.client}{', agent ' + holder.agent if holder.agent else ''})"
    return tag_payload({
        "error": "device_busy",
        "message": (
            f"{who} is using this phone, so nothing was sent to it. Its lease "
            f"ends about {holder.expires_in_s} s from now unless it acts again. Read-only tools still work."
        ),
        "device": device,
        "held_by": holder.as_dict(),
        "devices": [],
    }, DEVICE_BUSY_FAILURE_ID)


def call_seconds(name: str, args: dict[str, Any]) -> float:
    """How long an acting call may run, so its lease does not lapse while it is still running."""
    if args.get("observe", "none") != "none":
        return 60 + call_seconds(name, {**args, "observe": "none"})
    if name == "install_apk":
        # Every phone is leased before the first install, so each lease covers all of them.
        return 60 + mcp_tools.INSTALL_TIMEOUT_SECONDS * len(args.get("devices") or [None])
    if name == "type":
        text = args.get("text") if isinstance(args.get("text"), str) else ""
        return 30 + len(text) * int(args.get("char_delay_ms", 0) or 0) / 1000
    if name == "ui_tap_text" and args.get("scroll_to"):
        return mcp_leases.DEFAULT_CALL_SECONDS + 2 * agent_tools.SCROLL_LIMIT_SECONDS
    if name == "run_steps":
        # The time limit ends the run between two steps, so the last one may still take its own time.
        return args.get("timeout_s", mcp_tools.DEFAULT_RUN_STEPS_SECONDS) + max(
            call_seconds(step["tool"], step["args"]) for step in args["steps"]) + 15 * sum(
            1 for step in args["steps"] if step.get("screenshot"))
    if name == "test_run":
        return 30 + int(args.get("timeout_s", agent_tools.MAX_TEST_WAIT_SECONDS))
    if name in {"dev_options_apply", "dev_options_restore"}:
        return 180
    return mcp_leases.DEFAULT_CALL_SECONDS


def new_lease_manager() -> mcp_leases.LeaseManager | None:
    """A lease manager for one server process, or None when `ADAPT_DEVICE_LEASES=0`."""
    return mcp_leases.LeaseManager() if mcp_leases.leases_enabled() else None


def dispatch_tool_call(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    policy: AccessPolicy | None = None,
    leases: mcp_leases.LeaseManager | None = None,
    cancel: threading.Event | None = None,
    notes: mcp_tools.CallNotes | None = None,
) -> Any:
    """Execute a named ADAPT MCP tool and return `mcp.types.CallToolResult`.

    With `leases`, a tool that acts on a phone first takes that phone's lease (`device_busy` when
    another session holds it). With `cancel`, long tools stop early once the event is set. `notes`
    receives which phones the call resolved.
    """
    _, types, _ = _require_mcp_sdk()
    policy = policy or AccessPolicy()
    def refused(error: str, message: str, **extra: Any) -> Any:
        failure = _with_failure({"error": error}, policy, name=name)["failure"]
        return _error_result(types, error, message, failure, **extra)

    if name not in _TOOL_SCHEMAS:
        return refused("unknown_tool", "Unknown ADAPT tool.")
    raw_args: Any = {} if arguments is None else arguments
    wrong = _invalid_arguments(name, raw_args)
    if wrong:
        return refused("invalid_params", "Arguments do not match tool schema.", invalid_arguments=wrong)
    args = dict(raw_args)
    agent = args.pop("agent", "")  # who is asking: for the phone's lease only, no tool sees it
    default_device = policy.default_device(name)
    if default_device is not None and "device" not in args and "devices" not in args:
        # The operator named exactly one target with --device: that is an explicit choice.
        args["device"] = default_device
    if not policy.permits(name, args):
        return refused("access_denied", "This tool or target is not allowed in this MCP session.")
    if name == "run_steps":
        try:
            args["steps"] = mcp_steps.check_steps(args)
        except flow.FlowValidationError as exc:
            return refused("invalid_params", exc.message + " No step ran.", invalid_arguments=["steps"])

    claimed: dict[str, bool] = {}
    gate_token = None
    if leases is not None and name in LEASED_TOOLS:
        gate_token = mcp_tools.set_lease_gate(partial(_lease_gate, leases, call_seconds(name, args), claimed, agent))
    cancel_token = mcp_tools.set_cancel_event(cancel)
    resolved_token = mcp_tools.reset_resolved_device()
    notes = notes or mcp_tools.CallNotes()
    notes_token = mcp_tools.set_call_notes(notes)
    try:
        return _dispatch_resolved(name, args, policy, types, notes)
    finally:
        mcp_tools.reset_call_notes(notes_token)
        mcp_tools.restore_resolved_device(resolved_token)
        mcp_tools.reset_cancel_event(cancel_token)
        if gate_token is not None:
            mcp_tools.reset_lease_gate(gate_token)
        for key in claimed:
            # The call ended: the lease now lasts the TTL from here, then lapses unless renewed.
            leases.finish(key)  # type: ignore[union-attr]


def _lease_gate(
    leases: mcp_leases.LeaseManager, seconds: float, claimed: dict[str, bool], agent: str, adb_path: Any, record: dict[str, Any]
) -> dict[str, Any] | None:
    """Take the resolved phone's lease before the first command on it; a payload refuses the call.

    `claimed` collects this call's phones: lease key -> whether this session did not hold it before.
    """
    key = mcp_tools.phone_key(adb_path, record)
    newly = key not in leases.held_keys
    try:
        holder = leases.acquire(key, call_s=seconds, agent=agent)
    except (OSError, mcp_leases.LeaseLockTimeout):
        # The lease folder is unusable: act without a lease rather than block every acting tool.
        _LOG.warning("Device lease unavailable; continuing without one.")
        return None
    if holder is not None:
        # Nothing will be sent to any phone: give back the ones this call had only just leased.
        for other in [other for other, new in claimed.items() if new]:
            leases.release(other)
            del claimed[other]
        return device_busy_payload(str(record.get("device") or ""), holder)
    claimed.setdefault(key, newly)
    return None


def _screenshot_result(args: dict[str, Any], policy: AccessPolicy, types: Any) -> Any:
    """The `screenshot` tool: its result is an image and JSON, not a JSON payload."""
    name = "screenshot"
    wanted = {"device": args.get("device"), "max_dimension": int(args.get("max_dimension", 1024)),
              "quality": int(args.get("quality", 80)), "region": args.get("region")}
    if int(args.get("count", 1)) > 1:
        images, meta_or_err = mcp_tools.tool_screenshot_burst(int(args["count"]), int(args.get("interval_ms", 0)), **wanted)
    else:
        b64_jpeg, meta_or_err = mcp_tools.tool_screenshot(**wanted)
        images = [] if b64_jpeg is None else [b64_jpeg]
    screenshot_failure_id = getattr(meta_or_err, "failure_id", None)
    if not images:
        meta_or_err = mcp_tools.attach_resolved_device(meta_or_err)
    meta_or_err = policy.filter_result(meta_or_err)
    if not images:
        meta_or_err = _with_failure(meta_or_err, policy, name=name, arguments=args, failure_id=screenshot_failure_id)
        return _json_result(types, meta_or_err, is_error=True)
    meta_or_err = {**meta_or_err, "content_trust": CONTENT_TRUST, "content_notice": CONTENT_NOTICE}
    return _tool_result(
        types,
        [
            *(types.ImageContent(type="image", data=data, mimeType="image/jpeg") for data in images),
            types.TextContent(type="text", text=json.dumps(meta_or_err)),
        ],
        is_error=False,
    )


# These pass `device` straight to adb, which knows only transport names.
_TRANSPORT_NAME_TOOLS = frozenset({
    "app_validate", "app_logs", "debug_app_inspect", "diagnostic_logs", "dex_inspect", "dex_displays",
    "android_capabilities", "developer_options_inspect",
})


def _step_picture(notes: mcp_tools.CallNotes, images: list[str], pictures: list[dict[str, Any]], index: int) -> str | None:
    """Add the picture of one step to `images` and its facts to `pictures`; an error code when it failed."""
    if notes.adb_path is None or not notes.devices:
        return "no_device"
    data, meta = mcp_observe.step_picture(notes.adb_path, notes.devices[-1])
    if data is None:
        return str(meta["error"])
    images.append(data)
    pictures.append({"step": index + 1, **meta})
    return None


def _run_tool(
    name: str, args: dict[str, Any], policy: AccessPolicy, picture: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    """Run one tool that returns a JSON payload (all but `screenshot`) and return the payload.

    `run_steps` uses this for each step: the phone's lease, the cancel event and the call notes of
    the outer call apply to every step.
    """
    if name in _TRANSPORT_NAME_TOOLS and args.get("device"):
        args = {**args, "device": mcp_tools.transport_name(args["device"])}
    if name == "doctor":
        payload = mcp_tools.tool_doctor()
    elif name in {"app_validate", "app_logs", "debug_app_inspect", "build_modes", "diagnostic_logs", "logging_guide"}:
        payload = mcp_tools.tool_development(name, **args)
        if name == "app_logs":
            payload = agent_tools.bound_payload(payload)
    elif name == "dex_inspect":
        payload = mcp_tools.tool_dex_inspect(device=args["device"])
    elif name == "dex_displays":
        payload = mcp_tools.tool_dex_inspect(device=args["device"], displays_only=True)
    elif name == "help":
        payload = mcp_resources.tool_help(policy, str(args["topic"]), args.get("id"))
    elif name == "android_versions":
        payload = mcp_tools.tool_android_versions()
    elif name == "android_capabilities":
        payload = mcp_tools.tool_android_capabilities(device=args["device"])
    elif name == "developer_options_inspect":
        payload = mcp_tools.tool_developer_options_inspect(device=args["device"])
    elif name == "tool_catalog":
        payload = mcp_tools.tool_catalog(goal=args.get("goal"))
    elif name == "setup_status":
        payload = mcp_tools.tool_setup_status()
    elif name == "list_devices":
        payload = mcp_tools.tool_list_devices()
    elif name == "device_info":
        payload = mcp_tools.tool_device_info(device=args.get("device"))
    elif name == "ui_summary":
        payload = mcp_tools.tool_ui_summary(
            device=args.get("device"),
            compact=bool(args.get("compact", False)),
            filter=args.get("filter"),
            max_nodes=int(args.get("max_nodes", mcp_tools.MAX_SUMMARY_NODES)),
            allow_device_file=not policy.read_only,
        )
    elif name == "tap":
        if "x" not in args or "y" not in args:
            payload = {
                "error": "invalid_params",
                "message": "'x' and 'y' integer coordinates are required.",
                "devices": [],
            }
        else:
            payload = mcp_tools.tool_tap(
                x=int(args["x"]),
                y=int(args["y"]),
                device=args.get("device"),
                display=args.get("display"),
                hold_ms=args.get("hold_ms"),
                count=int(args.get("count", 1)),
            )
    elif name == "swipe":
        missing = [k for k in ("x1", "y1", "x2", "y2") if k not in args]
        if missing:
            payload = {
                "error": "invalid_params",
                "message": f"Missing required swipe coordinates: {', '.join(missing)}",
                "devices": [],
            }
        else:
            payload = mcp_tools.tool_swipe(
                x1=int(args["x1"]),
                y1=int(args["y1"]),
                x2=int(args["x2"]),
                y2=int(args["y2"]),
                duration_ms=int(args.get("duration_ms", 300)),
                device=args.get("device"),
                display=args.get("display"),
                fingers=args.get("fingers", 1),
            )
    elif name == "pinch":
        payload = mcp_tools.tool_pinch(**{key: value for key, value in args.items() if key != "observe"})
    elif name == "key":
        payload = mcp_tools.tool_key(**{key: value for key, value in args.items() if key != "observe"})
    elif name == "type":
        if "text" not in args:
            payload = {
                "error": "invalid_params",
                "message": "'text' parameter is required.",
                "devices": [],
            }
        else:
            payload = mcp_tools.tool_type(
                text=str(args["text"]),
                device=args.get("device"),
                char_delay_ms=int(args.get("char_delay_ms", 0)),
                display=args.get("display"),
            )
    elif name == "install_apk":
        if "apk" not in args:
            payload = {
                "error": "invalid_params",
                "message": "'apk' parameter is required.",
                "devices": [],
            }
        else:
            payload = mcp_tools.tool_install_apk(
                apk=str(args["apk"]),
                reinstall=bool(args.get("reinstall", True)),
                grant=bool(args.get("grant", False)),
                device=args.get("device"),
                devices=args.get("devices"),
            )
    elif name == "logcat_tail":
        payload = mcp_tools.tool_logcat_tail(
            lines=int(args.get("lines", 100)),
            tag=args.get("tag"),
            level=args.get("level"),
            device=args.get("device"),
            **({"since": args["since"]} if "since" in args else {}),
        )
        payload = agent_tools.bound_payload(payload)
    elif name == "run_steps":
        payload = mcp_steps.tool_run_steps(
            args.get("device"), args["steps"], int(args.get("timeout_s", mcp_tools.DEFAULT_RUN_STEPS_SECONDS)),
            partial(_run_step, policy), picture,
        )
    elif name in agent_tools.AGENT_TOOLS:
        payload = agent_tools.call_tool(
            name, args, allow_device_file=not policy.read_only, allowed_devices=policy.allowed_devices,
        )
    else:
        payload = {
            "error": "unknown_tool",
            "message": f"Unknown tool: {name}",
            "devices": [],
        }
    return payload


def _exception_payload(exc: Exception) -> dict[str, Any]:
    """The error payload for an exception a tool raised. No argv, path or exception text is returned."""
    if isinstance(exc, UnsafeAdbServerError):
        # Fail closed: the shared server was not contacted.
        return mcp_tools.unsafe_server_error(exc)
    if isinstance(exc, SafetyError):
        # The safety guard refused an adb argv (ForbiddenCommandError is a ForbiddenArgv, a SafetyError).
        return mcp_tools.refused_command_error()
    if isinstance(exc, subprocess.TimeoutExpired):
        error, message = "adb_timeout", "ADB operation timed out."
    elif isinstance(exc, AdbProbeError):
        error, message = "adb_probe_failed", "ADB device enumeration failed; target state is unknown."
    elif isinstance(exc, OSError):
        error, message = "adb_launch_failed", "Could not execute ADB."
    else:
        error, message = "internal_error", "Tool execution failed."
    return {"error": error, "message": message, "devices": []}


def _run_step(policy: AccessPolicy, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """One step of `run_steps`: what the same tool would answer on its own. Only a cancel raises."""
    try:
        return _run_tool(name, args, policy)
    except mcp_tools.CallCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to the payload the tool alone would return
        return _exception_payload(exc)


def _dispatch_resolved(name: str, args: dict[str, Any], policy: AccessPolicy, types: Any, notes: mcp_tools.CallNotes) -> Any:
    """Run an already validated and permitted tool call (the body of `dispatch_tool_call`)."""
    observe = args.get("observe", "none")
    images: list[str] = []
    pictures: list[dict[str, Any]] = []
    try:
        if name == "screenshot":
            return _screenshot_result(args, policy, types)
        payload = _run_tool(name, args, policy, partial(_step_picture, notes, images, pictures))
        if pictures:
            payload["pictures"] = pictures
        if name == "install_apk" and policy.allowed_devices is None:
            payload = install_hint.add(payload, str(args["apk"]), notes)
        # A run of steps that stopped part-way changed the screen too: show where it stopped.
        if observe != "none" and ("error" not in payload or payload.get("steps_run")):
            payload, image = mcp_observe.add_screen(
                payload, name, observe, notes, allow_device_file=not policy.read_only, display=args.get("display"),
            )
            images += [image] if image is not None else []
    except mcp_tools.CallCancelled:
        # The client cancelled the call: the SDK never sends this result, it only ends the worker.
        payload = {"error": "cancelled", "message": "The MCP client cancelled this call.", "devices": []}
        images = []
    except Exception as exc:  # noqa: BLE001 - every failure becomes an error payload
        payload = _exception_payload(exc)

    refined_failure_id = getattr(payload, "failure_id", None)
    payload = mcp_tools.attach_resolved_device(payload)
    payload = policy.filter_result(payload)
    payload = _with_failure(payload, policy, name=name, arguments=args, failure_id=refined_failure_id)
    is_err = "error" in payload
    if (not is_err or payload.get("steps_run")) and (name in DEVICE_TEXT_TOOLS or observe != "none"):
        payload = mark_untrusted_device_text(payload)
    if images:
        return _tool_result(types, [
            *(types.ImageContent(type="image", data=data, mimeType="image/jpeg") for data in images),
            types.TextContent(type="text", text=json.dumps(payload)),
        ], is_error=is_err)
    return _json_result(types, payload, is_error=is_err)


def _device_call_limiter() -> Any:
    """Return this event loop's single-slot limiter that serializes device operations."""
    global _DEVICE_CALL_LIMITER
    import anyio
    from anyio.lowlevel import RunVar

    if _DEVICE_CALL_LIMITER is None:
        _DEVICE_CALL_LIMITER = RunVar("adapt_mcp_device_call_limiter")
    limiter = _DEVICE_CALL_LIMITER.get(None)
    if limiter is None:
        limiter = anyio.CapacityLimiter(1)
        _DEVICE_CALL_LIMITER.set(limiter)
    return limiter


def _dispatch_and_record(name: str, arguments: Any, **options: Any) -> Any:
    """`dispatch_tool_call`, plus one line in this computer's tool-call log (`ADAPT_METRICS=0` turns it off)."""
    started = time.monotonic()
    notes = mcp_tools.CallNotes()
    result = dispatch_tool_call(name, arguments, notes=notes, **options)
    # Tools with their own target resolution leave no note: the name the caller gave is then the key.
    device = notes.devices or (arguments.get("device") if isinstance(arguments, dict) else None)
    metrics.record_tool_call(name, result, time.monotonic() - started, device=device)
    return result


async def _dispatch_in_worker(
    name: str, arguments: Any, policy: AccessPolicy, leases: mcp_leases.LeaseManager | None = None
) -> Any:
    """Run the synchronous dispatch in a worker thread so the event loop stays responsive.

    One call runs at a time. A call cancelled while it waits for the slot never runs. A call
    cancelled while it runs (MCP `notifications/cancelled` cancels this task) sets its cancel event:
    `ui_wait`, paced `type` and `test_run`'s wait stop at their next step and a running device
    command is killed. The slot is still held until the worker thread has returned, so it is never
    released while a device operation is in flight.
    """
    import anyio
    from anyio import to_thread

    cancel = threading.Event()
    call = partial(_dispatch_and_record, name, arguments, policy=policy, leases=leases, cancel=cancel)
    async with _device_call_limiter():
        async with anyio.create_task_group() as watchers:
            async def _watch() -> None:
                try:
                    await anyio.sleep_forever()
                finally:
                    cancel.set()  # this task was cancelled: by the client, or by us once the worker ended

            watchers.start_soon(_watch)
            with anyio.CancelScope(shield=True):
                result = await to_thread.run_sync(call)
            watchers.cancel_scope.cancel()
    # A cancelled call ends as cancelled (the SDK then sends nothing), not with the worker's result.
    await anyio.lowlevel.checkpoint_if_cancelled()
    return result


def _record_client(leases: mcp_leases.LeaseManager, ctx: Any) -> None:
    """Name the MCP client (from its `initialize` clientInfo) in the leases this server writes."""
    params = getattr(getattr(ctx, "session", None), "client_params", None)
    info = getattr(params, "client_info", None)
    if info is not None:
        leases.set_client(getattr(info, "name", ""), getattr(info, "version", ""))


def create_server(policy: AccessPolicy | None = None, *, leases: Any = _UNSET) -> Any:
    """Create and configure the official MCP `Server` instance for ADAPT (mcp 2.x).

    `leases` is this server's `LeaseManager` (default: a new one unless `ADAPT_DEVICE_LEASES=0`;
    None turns leasing off). Its leases are released when the server stops.
    """
    _configure_stderr_logging()
    _, types, mcp_server_mod = _require_mcp_sdk()
    policy = policy or AccessPolicy()
    lease_manager: mcp_leases.LeaseManager | None = new_lease_manager() if leases is _UNSET else leases

    @contextlib.asynccontextmanager
    async def _lifespan(_server: Any) -> Any:
        try:
            yield {}
        finally:
            if lease_manager is not None:
                lease_manager.release_all()

    async def _on_list_tools(ctx: Any, params: Any = None) -> Any:
        return types.ListToolsResult(tools=get_mcp_tools(policy))

    async def _on_call_tool(ctx: Any, params: Any) -> Any:
        tool_name = getattr(params, "name", "")
        tool_args = getattr(params, "arguments", None) or {}
        if lease_manager is not None:
            _record_client(lease_manager, ctx)
        return await _dispatch_in_worker(tool_name, tool_args, policy, lease_manager)

    async def _on_list_resources(ctx: Any, params: Any = None) -> Any:
        return types.ListResourcesResult(resources=[
            types.Resource(uri=item["uri"], name=item["name"], title=item["title"],
                           description=item["description"], mime_type=item["mime_type"])
            for item in mcp_resources.resource_records()
        ])

    async def _on_list_resource_templates(ctx: Any, params: Any = None) -> Any:
        return types.ListResourceTemplatesResult(resource_templates=[
            types.ResourceTemplate(uri_template=item["uri_template"], name=item["name"], title=item["title"],
                                   description=item["description"], mime_type=item["mime_type"])
            for item in mcp_resources.template_records()
        ])

    async def _on_read_resource(ctx: Any, params: Any) -> Any:
        report = mcp_resources.read_uri(str(getattr(params, "uri", "")), policy)
        if "error" in report:
            from mcp import MCPError

            raise MCPError(types.INVALID_PARAMS, report["message"])
        return types.ReadResourceResult(contents=[
            types.TextResourceContents(uri=report["uri"], mime_type=report["mime_type"], text=report["text"])
        ])

    return mcp_server_mod.Server(
        "adapt",
        version=ADAPT_VERSION,
        # Orientation text the client may show the model; built from the same module as `adapt agent primer`,
        # plus one line with the tool API version (serverInfo.version stays the package version).
        instructions=server_instructions(policy),
        lifespan=_lifespan,
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
        on_list_resources=_on_list_resources,
        on_list_resource_templates=_on_list_resource_templates,
        on_read_resource=_on_read_resource,
    )


async def run_stdio_async(stdin: Any = None, stdout: Any = None, *, policy: AccessPolicy | None = None) -> None:
    """Run the ADAPT MCP server asynchronously over stdio until client disconnects."""
    _configure_stderr_logging()
    _require_mcp_sdk()
    from mcp.server.stdio import stdio_server

    leases = new_lease_manager()
    restore_sigterm = mcp_leases.install_sigterm_release(leases) if leases is not None else None
    server = create_server(policy, leases=leases)
    init_options = server.create_initialization_options()
    try:
        async with stdio_server(stdin=stdin, stdout=stdout) as (read_stream, write_stream):
            await server.run(read_stream, write_stream, init_options)
    finally:
        # A test run started by `test_run` must not outlive the server that started it.
        agent_tools.shutdown_test_runs()
        # Free the phones for other sessions at once (the lifespan and atexit do this too).
        if leases is not None:
            leases.release_all()
        if restore_sigterm is not None:
            restore_sigterm()


def run_stdio(*, policy: AccessPolicy | None = None) -> None:
    """Start the ADAPT stdio MCP server synchronously. Exits cleanly when stdin closes."""
    _configure_stderr_logging()
    anyio, _, _ = _require_mcp_sdk()
    anyio.run(partial(run_stdio_async, policy=policy))
