"""Bounded UI step engine and `.flow.json` loader for ADAPT.

Runs allowlisted UI and app-lifecycle steps through an injected `call(tool, args)`
dispatcher, validating every step before the first one runs and never contacting
`adb` directly. Typed text is never echoed in results, previews or errors.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapt_adb import keys as input_keys
from adapt_adb import touch
from adapt_adb.input_text import (
    MAX_PACED_TYPE_CHARS,
    MAX_TYPE_CHAR_DELAY_MS,
    InputTextError,
    has_control_characters,
    plan_input_text,
)

FLOW_SCHEMA = "adapt.flow/1"
MAX_FLOW_BYTES = 256 * 1024
MIN_STEPS = 1
MAX_STEPS = 20
MAX_STEP_SCREENSHOTS = 4
DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 120
MIN_EXPECT_TIMEOUT_S = 1
MAX_EXPECT_TIMEOUT_S = 30
DEFAULT_EXPECT_TIMEOUT_S = 10

MAX_COORDINATE = 20000
MAX_SWIPE_DURATION_MS = 10000
MAX_PAUSE_MS = 10000
MAX_TYPE_TEXT_CHARS = 2000
MAX_UI_WAIT_SECONDS = 55
MAX_UI_TAP_INDEX = 499
MAX_SCREEN_WORDS = 8  # texts `require` or `forbid` may list
MAX_DEVICE_LENGTH = 128
MAX_VARIABLE_VALUE_CHARS = 4096
MAX_VARIABLES = 64

ALLOWED_STEP_TOOLS: tuple[str, ...] = (
    "tap",
    "swipe",
    "pinch",
    "pause",
    "key",
    "type",
    "ui_tap_text",
    "ui_wait",
    "app_launch",
    "app_stop",
    "app_open_link",
    "app_state",
    "log_mark",
)

MATCH_MODES: tuple[str, ...] = ("exact", "ignore_case", "contains")

ALLOWED_KEYS = input_keys.KEYS

_FLOW_TOP_KEYS = frozenset({"schema", "name", "description", "package", "steps", "variables"})
_STEP_KEYS = frozenset({"tool", "args", "label", "expect", "screenshot"})
_EXPECT_KEYS = frozenset({"text", "near", "resource_id", "match", "gone", "timeout_s"})

_VARIABLE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_PLACEHOLDER_TOKEN_RE = re.compile(r"\$\{([^}]*)\}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_RESOURCE_ID_RE = re.compile(r"[A-Za-z0-9_.:/\-]{1,200}")

_PACKAGE_PATTERN = r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+"
_CLASS_PATTERN = r"\.?[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
_PACKAGE_RE = re.compile(_PACKAGE_PATTERN)
_CLASS_RE = re.compile(_CLASS_PATTERN)
_URI_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}")
_URI_BODY_RE = re.compile(r"[A-Za-z0-9\-._~:/?#\[\]@!&()*+,;=%]+")
_REFUSED_URI_SCHEMES = frozenset({"javascript", "vbscript", "data", "intent"})
_MAX_URI_LENGTH = 2000

StepCaller = Callable[[str, dict[str, Any]], dict[str, Any]]


class FlowValidationError(ValueError):
    """Raised when a flow file, variable set or step list fails offline validation."""

    failure_id: str | None = "app.flow_invalid"  # failure guidance class default

    def __init__(
        self,
        code: str,
        message: str,
        *,
        step_index: int | None = None,
        step_label: str | None = None,
        step_tool: str | None = None,
        failure_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.step_index = step_index
        self.step_label = step_label
        self.step_tool = step_tool
        if failure_id is not None:
            self.failure_id = failure_id

    def to_error_payload(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message}


@dataclass(frozen=True)
class FlowDefinition:
    """Validated offline representation of an `adapt.flow/1` JSON file."""

    schema: str
    name: str
    steps: tuple[dict[str, Any], ...]
    variables: tuple[str, ...] = ()
    description: str | None = None
    package: str | None = None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_valid_device_name(value: Any) -> bool:
    """True when `value` is a bounded, printable transport or serial identifier."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_DEVICE_LENGTH
        and value == value.strip()
        and not value.startswith("-")
        and _CONTROL_RE.search(value) is None
    )


def _is_package_name(value: Any) -> bool:
    return isinstance(value, str) and 3 <= len(value) <= 255 and _PACKAGE_RE.fullmatch(value) is not None


def _is_class_name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 255 and _CLASS_RE.fullmatch(value) is not None


def _is_valid_activity(package: str, activity: Any) -> bool:
    if not isinstance(activity, str) or not 0 < len(activity) <= 255:
        return False
    if "/" in activity:
        pkg, _, cls = activity.partition("/")
        return pkg == package and _is_class_name(cls)
    return _is_class_name(activity)


def _is_safe_uri(value: Any) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_URI_LENGTH:
        return False
    scheme, sep, rest = value.partition(":")
    if not sep or not rest or not _URI_SCHEME_RE.fullmatch(scheme) or scheme.lower() in _REFUSED_URI_SCHEMES:
        return False
    return _URI_BODY_RE.fullmatch(value) is not None


def is_variable_name(value: Any) -> bool:
    """True when `value` is a valid flow variable identifier (`NAME`)."""
    return isinstance(value, str) and _VARIABLE_NAME_RE.fullmatch(value) is not None


def extract_placeholders(
    text: str,
    *,
    declared_variables: Collection[str],
    context: str,
    step_index: int | None = None,
    step_label: str | None = None,
    step_tool: str | None = None,
) -> tuple[str, ...]:
    """Validate and return `${NAME}` variable references in `text` without echoing `text`."""
    found: list[str] = []
    pos = 0
    while True:
        start = text.find("${", pos)
        if start == -1:
            break
        end = text.find("}", start + 2)
        if end == -1:
            raise FlowValidationError(
                "invalid_placeholder",
                f"{context}: unclosed `${{` variable placeholder.",
                step_index=step_index,
                step_label=step_label,
                step_tool=step_tool,
            )
        raw_name = text[start + 2 : end]
        if not is_variable_name(raw_name):
            raise FlowValidationError(
                "invalid_placeholder",
                f"{context}: invalid placeholder; only `${{NAME}}` variable names are allowed (no expressions).",
                step_index=step_index,
                step_label=step_label,
                step_tool=step_tool,
            )
        if raw_name not in declared_variables:
            raise FlowValidationError(
                "undeclared_variable",
                f"{context}: variable '{raw_name}' is not declared in `variables`.",
                step_index=step_index,
                step_label=step_label,
                step_tool=step_tool,
            )
        if raw_name not in found:
            found.append(raw_name)
        pos = end + 1
    return tuple(found)


def _substitute_string(
    text: str,
    variables: Mapping[str, str],
    *,
    declared_variables: Collection[str],
    context: str,
    step_index: int | None = None,
    step_label: str | None = None,
    step_tool: str | None = None,
) -> str:
    """Single-pass substitution of `${NAME}` placeholders from `variables` only."""
    extract_placeholders(
        text,
        declared_variables=declared_variables,
        context=context,
        step_index=step_index,
        step_label=step_label,
        step_tool=step_tool,
    )
    return _PLACEHOLDER_TOKEN_RE.sub(lambda m: variables[m.group(1)], text)


def _no_duplicate_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise FlowValidationError("duplicate_key", f"Duplicate JSON key '{key}' is not allowed.")
        out[key] = value
    return out


def _validate_selector_dict(
    mapping: Mapping[str, Any],
    *,
    prefix: str,
    allow_placeholders: bool,
    declared_variables: Collection[str],
    step_index: int,
    step_label: str | None,
    step_tool: str,
) -> tuple[str | None, str | None]:
    has_text = "text" in mapping
    has_rid = "resource_id" in mapping
    if has_text == has_rid:
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: pass exactly one of `text` or `resource_id`.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    if has_text:
        val = mapping["text"]
        if not isinstance(val, str):
            raise FlowValidationError(
                "invalid_params",
                f"{prefix}: `text` must be a string.",
                step_index=step_index,
                step_label=step_label,
                step_tool=step_tool,
            )
        if _CONTROL_RE.search(val):
            raise FlowValidationError(
                "invalid_params",
                f"{prefix}: `text` must not contain control characters.",
                step_index=step_index,
                step_label=step_label,
                step_tool=step_tool,
            )
        used = (
            extract_placeholders(
                val,
                declared_variables=declared_variables,
                context=f"{prefix} `text`",
                step_index=step_index,
                step_label=step_label,
                step_tool=step_tool,
            )
            if allow_placeholders
            else ()
        )
        if not (used and allow_placeholders) and not (1 <= len(val) <= 200):
            raise FlowValidationError(
                "invalid_params",
                f"{prefix}: `text` must be 1 to 200 characters.",
                step_index=step_index,
                step_label=step_label,
                step_tool=step_tool,
            )
        return val, None

    rid = mapping["resource_id"]
    if not isinstance(rid, str):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `resource_id` must be a string.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    if _CONTROL_RE.search(rid):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `resource_id` must not contain control characters.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    used = (
        extract_placeholders(
            rid,
            declared_variables=declared_variables,
            context=f"{prefix} `resource_id`",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
        if allow_placeholders
        else ()
    )
    if not (used and allow_placeholders) and not _RESOURCE_ID_RE.fullmatch(rid):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `resource_id` must match letters, digits and `_ . : / -` (1-200 characters).",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    return None, rid


def _check_match(
    mapping: Mapping[str, Any],
    *,
    prefix: str,
    step_index: int,
    step_label: str | None,
    step_tool: str,
) -> dict[str, str]:
    """`{"match": mode}` when the step sets it, else an empty dict."""
    if "match" not in mapping:
        return {}
    mode = mapping["match"]
    if not isinstance(mode, str) or mode not in MATCH_MODES:
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `match` must be one of {', '.join(MATCH_MODES)}.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    return {"match": mode}


def _check_arg_keys(
    args: Mapping[str, Any],
    *,
    allowed: Collection[str],
    required: Collection[str],
    prefix: str,
    step_index: int,
    step_label: str | None,
    step_tool: str,
) -> None:
    allowed_with_device = set(allowed) | {"device"}
    unknown = sorted(k for k in args if k not in allowed_with_device)
    if unknown:
        raise FlowValidationError(
            "unknown_key",
            f"{prefix}: unknown argument key(s): {', '.join(unknown)}.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    missing = [k for k in required if k not in args]
    if missing:
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: missing required argument(s): {', '.join(missing)}.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )


def _check_coord(
    args: Mapping[str, Any],
    key: str,
    *,
    prefix: str,
    step_index: int,
    step_label: str | None,
    step_tool: str,
) -> int:
    val = args[key]
    if not _is_int(val) or not (0 <= val <= MAX_COORDINATE):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `{key}` must be an integer from 0 to {MAX_COORDINATE}.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    return int(val)


def _check_press(args: Mapping[str, Any], *, prefix: str, step_index: int, step_label: str | None, step_tool: str) -> dict[str, int]:
    """`hold_ms` and `count` of a tap, when given."""
    out: dict[str, int] = {}
    for name, maximum in (("hold_ms", touch.MAX_HOLD_MS), ("count", touch.MAX_TAPS)):
        if name not in args:
            continue
        if not _is_int(args[name]) or not 1 <= args[name] <= maximum:
            raise FlowValidationError("invalid_params", f"{prefix}: `{name}` must be an integer from 1 to {maximum}.",
                                      step_index=step_index, step_label=step_label, step_tool=step_tool)
        out[name] = args[name]
    if "hold_ms" in out and out.get("count", 1) != 1:
        raise FlowValidationError("invalid_params", f"{prefix}: pass either `hold_ms` or `count`, not both.",
                                  step_index=step_index, step_label=step_label, step_tool=step_tool)
    return out


def _check_package_arg(
    value: Any,
    *,
    key: str,
    prefix: str,
    allow_placeholders: bool,
    declared_variables: Collection[str],
    step_index: int | None,
    step_label: str | None,
    step_tool: str | None,
) -> str:
    if not isinstance(value, str):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `{key}` must be a string.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
            failure_id="app.package_invalid",
        )
    if _CONTROL_RE.search(value):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `{key}` must be an application ID such as com.example.app.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
            failure_id="app.package_invalid",
        )
    used = (
        extract_placeholders(
            value,
            declared_variables=declared_variables,
            context=f"{prefix} `{key}`",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
        if allow_placeholders
        else ()
    )
    if not (used and allow_placeholders) and not _is_package_name(value):
        raise FlowValidationError(
            "invalid_package",
            f"{prefix}: `{key}` must be an exact application ID such as com.example.app.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
            failure_id="app.package_invalid",
        )
    return value


def _validate_tool_args(
    tool: str,
    args: Mapping[str, Any],
    *,
    device: str | None,
    allow_placeholders: bool,
    declared_variables: Collection[str],
    step_index: int,
    step_label: str | None,
) -> dict[str, Any]:
    prefix = f"Step {step_index + 1} ({tool})"
    out: dict[str, Any] = {}

    if "device" in args:
        step_dev = args["device"]
        if not isinstance(step_dev, str) or _CONTROL_RE.search(step_dev):
            raise FlowValidationError(
                "invalid_params",
                f"{prefix}: `device` must be a valid device identifier string.",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
                failure_id="input.serial_invalid",
            )
        dev_vars = (
            extract_placeholders(
                step_dev,
                declared_variables=declared_variables,
                context=f"{prefix} `device`",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
            )
            if allow_placeholders
            else ()
        )
        if not (dev_vars and allow_placeholders):
            if not is_valid_device_name(step_dev):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `device` is not a valid transport name.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                    failure_id="input.serial_invalid",
                )
            if device is not None and step_dev != device:
                raise FlowValidationError(
                    "device_mismatch",
                    f"{prefix}: step names device '{step_dev}', which differs from target '{device}'.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
        out["device"] = step_dev

    if tool == "tap":
        _check_arg_keys(args, allowed=("x", "y", "hold_ms", "count"), required=("x", "y"), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        out["x"] = _check_coord(args, "x", prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool)
        out["y"] = _check_coord(args, "y", prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool)
        out.update(_check_press(args, prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool))

    elif tool == "swipe":
        _check_arg_keys(args, allowed=("x1", "y1", "x2", "y2", "duration_ms", "fingers"), required=("x1", "y1", "x2", "y2"),
                        prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool)
        for coord in ("x1", "y1", "x2", "y2"):
            out[coord] = _check_coord(args, coord, prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool)
        if "duration_ms" in args:
            dur = args["duration_ms"]
            if not _is_int(dur) or not (1 <= dur <= MAX_SWIPE_DURATION_MS):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `duration_ms` must be an integer from 1 to {MAX_SWIPE_DURATION_MS}.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            out["duration_ms"] = int(dur)
        if "fingers" in args:
            fingers = args["fingers"]
            if not _is_int(fingers) or fingers not in (1, 2):
                raise FlowValidationError("invalid_params", f"{prefix}: `fingers` must be 1 or 2.",
                                          step_index=step_index, step_label=step_label, step_tool=tool)
            points = touch.swipe_points(*(out[coord] for coord in ("x1", "y1", "x2", "y2")))
            if fingers == 2 and (out.get("duration_ms", 1) > touch.MAX_DURATION_MS
                                 or not all(0 <= point <= MAX_COORDINATE for point in points)):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: a two-finger swipe takes at most {touch.MAX_DURATION_MS} ms and needs "
                    f"{touch.SWIPE_GAP // 2} pixels of room on both sides of its line.",
                    step_index=step_index, step_label=step_label, step_tool=tool)
            out["fingers"] = fingers

    elif tool == "pause":
        _check_arg_keys(args, allowed=("duration_ms",), required=("duration_ms",), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        if not _is_int(args["duration_ms"]) or not 1 <= args["duration_ms"] <= MAX_PAUSE_MS:
            raise FlowValidationError("invalid_params", f"{prefix}: `duration_ms` must be an integer from 1 to {MAX_PAUSE_MS}.",
                                      step_index=step_index, step_label=step_label, step_tool=tool)
        out["duration_ms"] = args["duration_ms"]

    elif tool == "pinch":
        required = ("x", "y", "start_distance", "end_distance")
        _check_arg_keys(args, allowed=(*required, "duration_ms"), required=required, prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        for coord in ("x", "y"):
            out[coord] = _check_coord(args, coord, prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool)
        for name, minimum, maximum in (
            ("start_distance", touch.MIN_DISTANCE, touch.MAX_DISTANCE),
            ("end_distance", touch.MIN_DISTANCE, touch.MAX_DISTANCE),
            ("duration_ms", 1, touch.MAX_DURATION_MS),
        ):
            if name not in args:
                continue
            value = args[name]
            if not _is_int(value) or not minimum <= value <= maximum:
                raise FlowValidationError(
                    "invalid_params", f"{prefix}: `{name}` must be an integer from {minimum} to {maximum}.",
                    step_index=step_index, step_label=step_label, step_tool=tool,
                )
            out[name] = value
        if not all(0 <= point <= MAX_COORDINATE for point in touch.pinch_points(*(out[name] for name in required))):
            raise FlowValidationError(
                "invalid_params", f"{prefix}: pinch endpoints are outside the coordinate range.",
                step_index=step_index, step_label=step_label, step_tool=tool,
            )

    elif tool == "key":
        _check_arg_keys(args, allowed=("key", "keys", "repeat"), required=(), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        repeat = args.get("repeat", 1)
        if ("key" in args) == ("keys" in args) or not _is_int(repeat) or not 1 <= repeat <= input_keys.MAX_REPEAT:
            raise FlowValidationError(
                "invalid_params", f"{prefix}: pass either `key` or `keys`, with `repeat` from 1 to {input_keys.MAX_REPEAT}.",
                step_index=step_index, step_label=step_label, step_tool=tool,
            )
        if "repeat" in args:
            out["repeat"] = repeat
        if "keys" in args:
            names = args["keys"]
            try:
                if not isinstance(names, list):
                    raise input_keys.KeyInputError("Pass keys as a list of key names.")
                input_keys.plan(names, repeat)
            except input_keys.KeyInputError as exc:
                raise FlowValidationError(
                    "invalid_key", f"{prefix}: {exc}",
                    step_index=step_index, step_label=step_label, step_tool=tool,
                ) from exc
            out["keys"] = list(names)
            return out
        key_val = args["key"]
        if not isinstance(key_val, str) or _CONTROL_RE.search(key_val):
            raise FlowValidationError(
                "invalid_params",
                f"{prefix}: `key` must be one of {', '.join(ALLOWED_KEYS)}.",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
            )
        used = (
            extract_placeholders(
                key_val,
                declared_variables=declared_variables,
                context=f"{prefix} `key`",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
            )
            if allow_placeholders
            else ()
        )
        if not (used and allow_placeholders) and key_val not in ALLOWED_KEYS:
            raise FlowValidationError(
                "invalid_key",
                f"{prefix}: unsupported key; allowed keys are {', '.join(ALLOWED_KEYS)}.",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
            )
        out["key"] = key_val

    elif tool == "type":
        _check_arg_keys(args, allowed=("text", "char_delay_ms"), required=("text",), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        text_val = args["text"]
        if not isinstance(text_val, str):
            raise FlowValidationError(
                "invalid_params",
                f"{prefix}: `text` must be a string.",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
                failure_id="input.text_invalid",
            )
        delay_val = 0
        if "char_delay_ms" in args:
            raw_delay = args["char_delay_ms"]
            if not _is_int(raw_delay) or not (0 <= raw_delay <= MAX_TYPE_CHAR_DELAY_MS):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `char_delay_ms` must be an integer from 0 to {MAX_TYPE_CHAR_DELAY_MS}.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                    failure_id="input.text_invalid",
                )
            delay_val = int(raw_delay)
            out["char_delay_ms"] = delay_val
        if has_control_characters(text_val):
            raise FlowValidationError(
                "invalid_params",
                f"{prefix}: `text` must be single-line text without control characters.",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
                failure_id="input.text_invalid",
            )
        used = (
            extract_placeholders(
                text_val,
                declared_variables=declared_variables,
                context=f"{prefix} `text`",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
            )
            if allow_placeholders
            else ()
        )
        if not (used and allow_placeholders):
            limit = MAX_PACED_TYPE_CHARS if delay_val > 0 else MAX_TYPE_TEXT_CHARS
            if len(text_val) > limit:
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `text` length ({len(text_val)}) exceeds the {limit}-character limit.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                    failure_id="input.text_invalid",
                )
            try:
                plan_input_text(text_val, delay_val)
            except (InputTextError, ValueError):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `text` or `char_delay_ms` is outside the allowed `type` bounds.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                    failure_id="input.text_invalid",
                ) from None
        out["text"] = text_val

    elif tool == "ui_tap_text":
        _check_arg_keys(args, allowed=("text", "resource_id", "match", "near", "index", "scroll_to", "hold_ms", "count", "require", "forbid"),
                        required=(), prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool)
        out.update(_check_press(args, prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool))
        for name in ("require", "forbid"):
            if name not in args:
                continue
            if not isinstance(args[name], list) or not 1 <= len(args[name]) <= MAX_SCREEN_WORDS:
                raise FlowValidationError("invalid_params", f"{prefix}: `{name}` must be a list of 1 to {MAX_SCREEN_WORDS} texts.",
                                          step_index=step_index, step_label=step_label, step_tool=tool)
            out[name] = [_validate_selector_dict(
                {"text": words}, prefix=f"{prefix} `{name}`", allow_placeholders=allow_placeholders,
                declared_variables=declared_variables, step_index=step_index, step_label=step_label, step_tool=tool)[0]
                for words in args[name]]
        sel_text, sel_rid = _validate_selector_dict(
            args,
            prefix=prefix,
            allow_placeholders=allow_placeholders,
            declared_variables=declared_variables,
            step_index=step_index,
            step_label=step_label,
            step_tool=tool,
        )
        if sel_text is not None:
            out["text"] = sel_text
        if sel_rid is not None:
            out["resource_id"] = sel_rid
        out.update(_check_match(args, prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool))
        if "near" in args:
            out["near"], _ = _validate_selector_dict(
                {"text": args["near"]}, prefix=f"{prefix} `near`", allow_placeholders=allow_placeholders,
                declared_variables=declared_variables, step_index=step_index, step_label=step_label, step_tool=tool)
            if args.get("scroll_to") is True:
                raise FlowValidationError("invalid_params", f"{prefix}: `near` cannot be combined with `scroll_to`.",
                                          step_index=step_index, step_label=step_label, step_tool=tool)
        if "scroll_to" in args:
            if not isinstance(args["scroll_to"], bool):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `scroll_to` must be a boolean.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            out["scroll_to"] = args["scroll_to"]
        if "index" in args:
            idx = args["index"]
            if not _is_int(idx) or not (0 <= idx <= MAX_UI_TAP_INDEX):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `index` must be an integer from 0 to {MAX_UI_TAP_INDEX}.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            out["index"] = int(idx)

    elif tool == "ui_wait":
        _check_arg_keys(args, allowed=("text", "resource_id", "match", "near", "gone", "timeout_s"), required=(), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        sel_text, sel_rid = _validate_selector_dict(
            args,
            prefix=prefix,
            allow_placeholders=allow_placeholders,
            declared_variables=declared_variables,
            step_index=step_index,
            step_label=step_label,
            step_tool=tool,
        )
        if sel_text is not None:
            out["text"] = sel_text
        if sel_rid is not None:
            out["resource_id"] = sel_rid
        out.update(_check_match(args, prefix=prefix, step_index=step_index, step_label=step_label, step_tool=tool))
        if "near" in args:
            out["near"], _ = _validate_selector_dict(
                {"text": args["near"]}, prefix=f"{prefix} `near`", allow_placeholders=allow_placeholders,
                declared_variables=declared_variables, step_index=step_index, step_label=step_label, step_tool=tool)
        if "gone" in args:
            if not isinstance(args["gone"], bool):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `gone` must be a boolean.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            out["gone"] = args["gone"]
        if "timeout_s" in args:
            wait_s = args["timeout_s"]
            if not _is_int(wait_s) or not (1 <= wait_s <= MAX_UI_WAIT_SECONDS):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `timeout_s` must be an integer from 1 to {MAX_UI_WAIT_SECONDS}.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            out["timeout_s"] = int(wait_s)

    elif tool == "app_launch":
        _check_arg_keys(args, allowed=("package", "activity", "wait"), required=("package",), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        pkg = _check_package_arg(
            args["package"],
            key="package",
            prefix=prefix,
            allow_placeholders=allow_placeholders,
            declared_variables=declared_variables,
            step_index=step_index,
            step_label=step_label,
            step_tool=tool,
        )
        out["package"] = pkg
        if "activity" in args:
            act = args["activity"]
            if not isinstance(act, str) or _CONTROL_RE.search(act):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `activity` must be a valid activity class name.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            act_vars = (
                extract_placeholders(
                    act,
                    declared_variables=declared_variables,
                    context=f"{prefix} `activity`",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
                if allow_placeholders
                else ()
            )
            pkg_has_vars = allow_placeholders and "${" in pkg
            if not ((act_vars or pkg_has_vars) and allow_placeholders) and not _is_valid_activity(pkg, act):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `activity` must be a class name such as .MainActivity or package/class.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            out["activity"] = act
        if "wait" in args:
            if not isinstance(args["wait"], bool):
                raise FlowValidationError(
                    "invalid_params",
                    f"{prefix}: `wait` must be a boolean.",
                    step_index=step_index,
                    step_label=step_label,
                    step_tool=tool,
                )
            out["wait"] = args["wait"]

    elif tool in {"app_stop", "app_state"}:
        _check_arg_keys(args, allowed=("package",), required=("package",), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        out["package"] = _check_package_arg(
            args["package"],
            key="package",
            prefix=prefix,
            allow_placeholders=allow_placeholders,
            declared_variables=declared_variables,
            step_index=step_index,
            step_label=step_label,
            step_tool=tool,
        )

    elif tool == "app_open_link":
        _check_arg_keys(args, allowed=("uri", "package"), required=("uri",), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)
        uri = args["uri"]
        if not isinstance(uri, str) or _CONTROL_RE.search(uri):
            raise FlowValidationError(
                "invalid_uri",
                f"{prefix}: `uri` must be a safe ASCII URI with a scheme.",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
                failure_id="app.link_invalid",
            )
        uri_vars = (
            extract_placeholders(
                uri,
                declared_variables=declared_variables,
                context=f"{prefix} `uri`",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
            )
            if allow_placeholders
            else ()
        )
        if not (uri_vars and allow_placeholders) and not _is_safe_uri(uri):
            raise FlowValidationError(
                "invalid_uri",
                f"{prefix}: `uri` must be an ASCII URI (1-{_MAX_URI_LENGTH} chars) with an allowed scheme.",
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
                failure_id="app.link_invalid",
            )
        out["uri"] = uri
        if "package" in args:
            out["package"] = _check_package_arg(
                args["package"],
                key="package",
                prefix=prefix,
                allow_placeholders=allow_placeholders,
                declared_variables=declared_variables,
                step_index=step_index,
                step_label=step_label,
                step_tool=tool,
            )

    elif tool == "log_mark":
        _check_arg_keys(args, allowed=(), required=(), prefix=prefix,
                        step_index=step_index, step_label=step_label, step_tool=tool)

    return out


def _validate_expect(
    expect: Any,
    *,
    allow_placeholders: bool,
    declared_variables: Collection[str],
    step_index: int,
    step_label: str | None,
    step_tool: str,
) -> dict[str, Any]:
    prefix = f"Step {step_index + 1} ({step_tool}) `expect`"
    if not isinstance(expect, Mapping):
        raise FlowValidationError(
            "invalid_step",
            f"{prefix}: must be an object.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    unknown = sorted(k for k in expect if k not in _EXPECT_KEYS)
    if unknown:
        raise FlowValidationError(
            "unknown_key",
            f"{prefix}: unknown key(s): {', '.join(unknown)}.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    sel_text, sel_rid = _validate_selector_dict(
        expect,
        prefix=prefix,
        allow_placeholders=allow_placeholders,
        declared_variables=declared_variables,
        step_index=step_index,
        step_label=step_label,
        step_tool=step_tool,
    )
    gone = expect.get("gone", False)
    if not isinstance(gone, bool):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `gone` must be a boolean.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    timeout_s = expect.get("timeout_s", DEFAULT_EXPECT_TIMEOUT_S)
    if not _is_int(timeout_s) or not (MIN_EXPECT_TIMEOUT_S <= timeout_s <= MAX_EXPECT_TIMEOUT_S):
        raise FlowValidationError(
            "invalid_params",
            f"{prefix}: `timeout_s` must be an integer from {MIN_EXPECT_TIMEOUT_S} to {MAX_EXPECT_TIMEOUT_S}.",
            step_index=step_index,
            step_label=step_label,
            step_tool=step_tool,
        )
    out: dict[str, Any] = {}
    if sel_text is not None:
        out["text"] = sel_text
    if sel_rid is not None:
        out["resource_id"] = sel_rid
    out.update(_check_match(expect, prefix=prefix, step_index=step_index, step_label=step_label, step_tool=step_tool))
    if "near" in expect:
        out["near"], _ = _validate_selector_dict(
            {"text": expect["near"]}, prefix=f"{prefix} `near`", allow_placeholders=allow_placeholders,
            declared_variables=declared_variables, step_index=step_index, step_label=step_label, step_tool=step_tool)
    out["gone"] = gone
    out["timeout_s"] = int(timeout_s)
    return out


def validate_steps(
    steps: Any,
    *,
    device: str | None = None,
    allow_placeholders: bool = False,
    declared_variables: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Validate an entire step list (1-20 steps) and return normalized step dicts."""
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes, bytearray)):
        raise FlowValidationError("invalid_flow", "`steps` must be a list of 1 to 20 step objects.")
    if not (MIN_STEPS <= len(steps) <= MAX_STEPS):
        raise FlowValidationError(
            "invalid_flow",
            f"A flow must contain {MIN_STEPS} to {MAX_STEPS} steps (got {len(steps)}).",
        )
    normalized: list[dict[str, Any]] = []
    screenshot_count = 0
    for index, raw_step in enumerate(steps):
        if not isinstance(raw_step, Mapping):
            raise FlowValidationError(
                "invalid_step",
                f"Step {index + 1}: step must be an object.",
                step_index=index,
            )
        raw_label = raw_step.get("label")
        safe_label = raw_label if isinstance(raw_label, str) and not _CONTROL_RE.search(raw_label) else None
        raw_tool = raw_step.get("tool")
        safe_tool = raw_tool if isinstance(raw_tool, str) and not _CONTROL_RE.search(raw_tool) else None

        unknown = sorted(k for k in raw_step if k not in _STEP_KEYS)
        if unknown:
            raise FlowValidationError(
                "unknown_key",
                f"Step {index + 1}: unknown step key(s): {', '.join(unknown)}.",
                step_index=index,
                step_label=safe_label,
                step_tool=safe_tool,
            )
        if not isinstance(raw_tool, str) or not raw_tool:
            raise FlowValidationError(
                "invalid_step",
                f"Step {index + 1}: `tool` must be a non-empty string.",
                step_index=index,
                step_label=safe_label,
            )
        if raw_tool not in ALLOWED_STEP_TOOLS:
            raise FlowValidationError(
                "disallowed_tool",
                f"Step {index + 1}: tool '{safe_tool or 'unknown'}' is not allowed in a flow.",
                step_index=index,
                step_label=safe_label,
                step_tool=safe_tool,
            )
        label: str | None = None
        if "label" in raw_step:
            if not isinstance(raw_label, str) or not (1 <= len(raw_label.strip()) <= 120) or len(raw_label) > 120 or _CONTROL_RE.search(raw_label):
                raise FlowValidationError(
                    "invalid_step",
                    f"Step {index + 1} ({raw_tool}): `label` must be 1 to 120 printable characters.",
                    step_index=index,
                    step_tool=raw_tool,
                )
            label = raw_label

        raw_args = raw_step.get("args", {})
        if not isinstance(raw_args, Mapping):
            raise FlowValidationError(
                "invalid_step",
                f"Step {index + 1} ({raw_tool}): `args` must be an object.",
                step_index=index,
                step_label=label,
                step_tool=raw_tool,
            )
        checked_args = _validate_tool_args(
            raw_tool,
            raw_args,
            device=device,
            allow_placeholders=allow_placeholders,
            declared_variables=declared_variables,
            step_index=index,
            step_label=label,
        )
        step_out: dict[str, Any] = {"tool": raw_tool, "args": checked_args}
        if label is not None:
            step_out["label"] = label
        if "expect" in raw_step:
            step_out["expect"] = _validate_expect(
                raw_step["expect"],
                allow_placeholders=allow_placeholders,
                declared_variables=declared_variables,
                step_index=index,
                step_label=label,
                step_tool=raw_tool,
            )
        if "screenshot" in raw_step:
            raw_shot = raw_step["screenshot"]
            if not isinstance(raw_shot, bool):
                raise FlowValidationError(
                    "invalid_step",
                    f"Step {index + 1} ({raw_tool}): `screenshot` must be a boolean.",
                    step_index=index,
                    step_label=label,
                    step_tool=raw_tool,
                )
            if raw_shot:
                screenshot_count += 1
                if screenshot_count > MAX_STEP_SCREENSHOTS:
                    raise FlowValidationError(
                        "invalid_flow",
                        f"At most {MAX_STEP_SCREENSHOTS} steps in a flow may request a screenshot.",
                        step_index=index,
                        step_label=label,
                        step_tool=raw_tool,
                    )
                step_out["screenshot"] = True
        normalized.append(step_out)
    return normalized


def parse_flow_bytes(raw: bytes) -> FlowDefinition:
    """Parse and offline-validate a raw `.flow.json` byte string (UTF-8, at most 256 KB)."""
    if len(raw) > MAX_FLOW_BYTES:
        raise FlowValidationError(
            "file_too_large",
            f"Flow file exceeds the {MAX_FLOW_BYTES // 1024} KB limit.",
        )
    if raw.startswith(b"\xef\xbb\xbf"):
        raise FlowValidationError("invalid_utf8", "Flow file must be UTF-8 without a byte-order mark.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FlowValidationError("invalid_utf8", "Flow file is not valid UTF-8.") from exc
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_object_pairs)
    except FlowValidationError:
        raise
    except json.JSONDecodeError as exc:
        raise FlowValidationError(
            "invalid_json",
            f"Flow file is not valid JSON (line {exc.lineno}, column {exc.colno}).",
        ) from exc

    if not isinstance(data, dict):
        raise FlowValidationError("invalid_flow", "Flow file root must be a JSON object.")
    unknown = sorted(k for k in data if k not in _FLOW_TOP_KEYS)
    if unknown:
        raise FlowValidationError("unknown_key", f"Unknown top-level key(s): {', '.join(unknown)}.")

    if data.get("schema") != FLOW_SCHEMA:
        raise FlowValidationError("invalid_schema", f"`schema` must be '{FLOW_SCHEMA}'.")

    name = data.get("name")
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 120) or len(name) > 120 or _CONTROL_RE.search(name):
        raise FlowValidationError("invalid_flow", "`name` must be 1 to 120 printable characters.")

    description: str | None = None
    if "description" in data:
        raw_desc = data["description"]
        if not isinstance(raw_desc, str) or len(raw_desc) > 1000 or _CONTROL_RE.search(raw_desc):
            raise FlowValidationError("invalid_flow", "`description` must be a printable string of at most 1000 characters.")
        description = raw_desc

    variables_list: list[str] = []
    if "variables" in data:
        raw_vars = data["variables"]
        if not isinstance(raw_vars, list) or len(raw_vars) > MAX_VARIABLES:
            raise FlowValidationError("invalid_variable", f"`variables` must be a list of at most {MAX_VARIABLES} names.")
        seen_vars: set[str] = set()
        for item in raw_vars:
            if not is_variable_name(item):
                raise FlowValidationError(
                    "invalid_variable",
                    "`variables` entries must match `[A-Za-z_][A-Za-z0-9_]*` (1-64 characters).",
                )
            if item in seen_vars:
                raise FlowValidationError("invalid_variable", f"Duplicate variable '{item}' in `variables`.")
            seen_vars.add(item)
            variables_list.append(item)
    declared = tuple(variables_list)

    package: str | None = None
    if "package" in data:
        package = _check_package_arg(
            data["package"],
            key="package",
            prefix="Flow",
            allow_placeholders=True,
            declared_variables=declared,
            step_index=None,
            step_label=None,
            step_tool=None,
        )

    if "steps" not in data:
        raise FlowValidationError("invalid_flow", "Missing required `steps` list.")
    steps = validate_steps(data["steps"], allow_placeholders=True, declared_variables=declared)

    return FlowDefinition(
        schema=FLOW_SCHEMA,
        name=name,
        steps=tuple(steps),
        variables=declared,
        description=description,
        package=package,
    )


def load_flow_file(path: Path | str) -> FlowDefinition:
    """Read and validate a `.flow.json` file from disk without reading past 256 KB."""
    target = Path(path)
    try:
        if target.is_dir():
            raise FlowValidationError("invalid_flow", f"'{target}' is a directory, not a flow file.", failure_id="host.os_error")
        with target.open("rb") as handle:
            raw = handle.read(MAX_FLOW_BYTES + 1)
    except FlowValidationError:
        raise
    except FileNotFoundError as exc:
        raise FlowValidationError("file_not_found", f"Flow file not found: {target}", failure_id="host.os_error") from exc
    except OSError as exc:
        raise FlowValidationError("file_read_error", f"Could not read flow file: {target}", failure_id="host.os_error") from exc
    return parse_flow_bytes(raw)


def resolve_flow_package(flow: FlowDefinition, variables: Mapping[str, str] | None = None) -> str | None:
    """Resolve top-level `package` with single-pass `${NAME}` substitution, if present."""
    if flow.package is None:
        return None
    given: Mapping[str, str] = {} if variables is None else variables
    bound_pkg = _substitute_string(flow.package, given, declared_variables=set(flow.variables), context="Flow `package`")
    return _check_package_arg(
        bound_pkg,
        key="package",
        prefix="Flow",
        allow_placeholders=False,
        declared_variables=(),
        step_index=None,
        step_label=None,
        step_tool=None,
    )


def bind_flow(
    flow: FlowDefinition,
    variables: Mapping[str, str] | None = None,
    *,
    device: str | None = None,
) -> list[dict[str, Any]]:
    """Fill `${NAME}` placeholders from `variables` and validate every concrete step."""
    given: Mapping[str, str] = {} if variables is None else variables
    declared_set = set(flow.variables)

    for key, val in given.items():
        if not is_variable_name(key):
            raise FlowValidationError("invalid_variable", "Variable names must match `[A-Za-z_][A-Za-z0-9_]*`.")
        if key not in declared_set:
            raise FlowValidationError("undeclared_variable", f"Variable '{key}' is not declared in this flow's `variables` list.")
        if not isinstance(val, str) or len(val) > MAX_VARIABLE_VALUE_CHARS:
            raise FlowValidationError(
                "invalid_variable",
                f"Variable '{key}' must be a string of at most {MAX_VARIABLE_VALUE_CHARS} characters.",
            )

    missing = [name for name in flow.variables if name not in given]
    if missing:
        raise FlowValidationError("missing_variable", f"Missing value for declared variable(s): {', '.join(missing)}.")

    resolve_flow_package(flow, given)

    bound_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(flow.steps):
        tool = step["tool"]
        label = step.get("label")
        prefix = f"Step {idx + 1} ({tool})"
        bound_args: dict[str, Any] = {}
        for arg_key, arg_val in step["args"].items():
            if isinstance(arg_val, str):
                bound_args[arg_key] = _substitute_string(
                    arg_val,
                    given,
                    declared_variables=declared_set,
                    context=f"{prefix} `{arg_key}`",
                    step_index=idx,
                    step_label=label,
                    step_tool=tool,
                )
            elif isinstance(arg_val, list):
                bound_args[arg_key] = [
                    _substitute_string(item, given, declared_variables=declared_set, context=f"{prefix} `{arg_key}`",
                                       step_index=idx, step_label=label, step_tool=tool) if isinstance(item, str) else item
                    for item in arg_val
                ] if arg_key in ("require", "forbid") else arg_val
            else:
                bound_args[arg_key] = arg_val
        new_step: dict[str, Any] = {"tool": tool, "args": bound_args}
        if label is not None:
            new_step["label"] = label
        if "expect" in step:
            bound_expect: dict[str, Any] = {}
            for exp_key, exp_val in step["expect"].items():
                if isinstance(exp_val, str):
                    bound_expect[exp_key] = _substitute_string(
                        exp_val,
                        given,
                        declared_variables=declared_set,
                        context=f"{prefix} `expect.{exp_key}`",
                        step_index=idx,
                        step_label=label,
                        step_tool=tool,
                    )
                else:
                    bound_expect[exp_key] = exp_val
            new_step["expect"] = bound_expect
        if step.get("screenshot") is True:
            new_step["screenshot"] = True
        bound_steps.append(new_step)

    return validate_steps(bound_steps, device=device, allow_placeholders=False)


def sanitize_step_args(
    tool: str,
    args: Mapping[str, Any],
    *,
    redact_templates: bool = False,
) -> dict[str, Any]:
    """Copy step arguments for output; replace `type` text with `text_length`."""
    cleaned: dict[str, Any] = {k: v for k, v in args.items() if k != "device"}
    if tool == "type":
        raw_text = cleaned.pop("text", None)
        if redact_templates and isinstance(raw_text, str) and "${" in raw_text:
            cleaned["text_length"] = None
        else:
            cleaned["text_length"] = len(raw_text) if isinstance(raw_text, str) else None
    return cleaned


def typed_secrets(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """The non-empty texts that `type` steps enter."""
    texts = (s["args"].get("text") for s in steps if s["tool"] == "type")
    return [t for t in texts if isinstance(t, str) and t]


def typed_variable_values(flow: FlowDefinition, given: Mapping[str, str]) -> list[str]:
    """Values of the variables a `type` step uses: private even where another step shows one alone."""
    typed = typed_secrets(flow.steps)
    return [value for name, value in given.items() if value and any("${" + name + "}" in text for text in typed)]


def _hide_typed(args: Mapping[str, Any], secrets: Sequence[str]) -> dict[str, Any]:
    """Hide typed text in a step's free-text arguments; fixed choices and packages stay as they are."""
    return {k: _scrub_secrets(v, secrets) if k in _FREE_TEXT_ARGS else v for k, v in args.items()}


def preview_steps(
    steps: Sequence[Mapping[str, Any]],
    *,
    redact_templates: bool = False,
    secrets: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Build compact preview records for `flow check` and `flow run` without `--yes`."""
    typed = [t for t in typed_secrets(steps) if not (redact_templates and "${" in t)]
    hidden = _longest_first([*secrets, *typed])
    out: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        tool = str(step["tool"])
        item: dict[str, Any] = {
            "index": idx,
            "label": _scrub_secrets(step.get("label"), hidden),
            "tool": tool,
            "args": _hide_typed(sanitize_step_args(tool, step.get("args", {}), redact_templates=redact_templates), hidden),
            "expect": _hide_typed(step["expect"], hidden) if "expect" in step else None,
        }
        if step.get("screenshot") is True:
            item["screenshot"] = True
        out.append(item)
    return out


class _TaggedErrorDict(dict[str, Any]):
    """Error payload dict that preserves an optional `failure_id` attribute."""

    failure_id: str | None = None


# ADAPT's own error codes and the transport name. Never typed text, so a short text such as "1" that
# happens to occur in one must not break it.
_CODE_KEYS = frozenset({"error", "device"})
_FREE_TEXT_ARGS = frozenset({"text", "near", "resource_id", "uri", "require", "forbid"})


def _longest_first(secrets: Sequence[str]) -> list[str]:
    """Hide a text before any shorter one inside it, or the rest of the longer text would stay readable."""
    return sorted(set(secrets), key=lambda s: (-len(s), s))


def _scrub_secrets(value: Any, secrets: Sequence[str], *, in_type_payload: bool = False) -> Any:
    """Ensure typed text strings never leak through a tool's error payload."""
    if isinstance(value, str):
        out = value
        for secret in secrets:
            if secret and secret in out:
                out = out.replace(secret, f"<redacted:{len(secret)} chars>")
        return out
    if isinstance(value, Mapping):
        scrubbed: dict[str, Any] = {}
        for k, v in value.items():
            if in_type_payload and k == "text" and isinstance(v, str):
                scrubbed["text_length"] = len(v)
            elif k in _CODE_KEYS and isinstance(v, str):
                scrubbed[k] = v
            else:
                scrubbed[k] = _scrub_secrets(v, secrets, in_type_payload=in_type_payload)
        fid = getattr(value, "failure_id", None)
        if isinstance(fid, str):
            tagged_copy = _TaggedErrorDict(scrubbed)
            tagged_copy.failure_id = fid
            return tagged_copy
        return scrubbed
    if isinstance(value, list):
        return [_scrub_secrets(item, secrets, in_type_payload=in_type_payload) for item in value]
    if isinstance(value, tuple):
        return [_scrub_secrets(item, secrets, in_type_payload=in_type_payload) for item in value]
    return value


def _seconds_left(started: float, now: float, timeout_s: float) -> int:
    """Whole seconds a wait may still take, at least 1, so no wait outlives the total time limit."""
    return max(1, math.ceil(timeout_s - (now - started)))


def _is_step_failure(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return True
    if "error" in payload and payload["error"] is not None:
        return True
    if payload.get("ok") is False:
        return True
    return payload.get("met") is False


def _is_expect_failure(payload: Any) -> bool:
    if _is_step_failure(payload):
        return True
    return payload.get("met") is not True


def _normalize_error_payload(payload: Any, *, default_code: str, default_message: str) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {"error": default_code, "message": default_message}
    out = dict(payload)
    if "error" not in out or out["error"] is None:
        out["error"] = default_code
    if "message" not in out or not isinstance(out["message"], str):
        out["message"] = default_message
    fid = getattr(payload, "failure_id", None)
    if isinstance(fid, str):
        tagged_out = _TaggedErrorDict(out)
        tagged_out.failure_id = fid
        return tagged_out
    return out


def run_steps(
    steps: Sequence[Mapping[str, Any]],
    call: StepCaller,
    *,
    device: str,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    clock: Callable[[], float] | None = time.monotonic,
    cancelled: Callable[[], bool] | None = None,
    secrets: Sequence[str] = (),
    picture: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    """Validate all steps up front, then run them sequentially on `device` via `call`.

    Typed text and any extra `secrets` are hidden wherever the result repeats them.
    """
    now_fn = time.monotonic if clock is None else clock
    is_cancelled = (lambda: False) if cancelled is None else cancelled
    raw_total = len(steps) if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes, bytearray)) else 0

    if not is_valid_device_name(device):
        return {
            "status": "invalid",
            "device": device if isinstance(device, str) else None,
            "steps_run": 0,
            "steps_total": raw_total,
            "duration_ms": 0,
            "failed_step": None,
            "reason": "`device` must be an explicit, valid transport name.",
            "steps": [],
        }

    if (
        not isinstance(timeout_s, (int, float))
        or isinstance(timeout_s, bool)
        or not math.isfinite(timeout_s)
        or not (0 < timeout_s <= MAX_TIMEOUT_S)
    ):
        return {
            "status": "invalid",
            "device": device,
            "steps_run": 0,
            "steps_total": raw_total,
            "duration_ms": 0,
            "failed_step": None,
            "reason": f"`timeout_s` must be greater than 0 and at most {MAX_TIMEOUT_S} seconds.",
            "steps": [],
        }

    try:
        validated = validate_steps(steps, device=device, allow_placeholders=False)
    except FlowValidationError as exc:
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
        return {
            "status": "invalid",
            "device": device,
            "steps_run": 0,
            "steps_total": raw_total,
            "duration_ms": 0,
            "failed_step": failed_step,
            "reason": exc.message,
            "steps": [],
        }

    total = len(validated)
    secret_texts = _longest_first([*secrets, *typed_secrets(validated)])

    started = float(now_fn())
    last_ended = started
    entries: list[dict[str, Any]] = []

    for index, step in enumerate(validated):
        if is_cancelled():
            elapsed_ms = max(0, round((float(now_fn()) - started) * 1000))
            return {
                "status": "cancelled",
                "device": device,
                "steps_run": len(entries),
                "steps_total": total,
                "duration_ms": elapsed_ms,
                "failed_step": None,
                "reason": f"Cancelled before step {index + 1}.",
                "steps": entries,
            }

        step_started = started if index == 0 else float(now_fn())
        if step_started - started >= timeout_s:
            elapsed_ms = max(0, round((step_started - started) * 1000))
            return {
                "status": "timed_out",
                "device": device,
                "steps_run": len(entries),
                "steps_total": total,
                "duration_ms": elapsed_ms,
                "failed_step": None,
                "reason": f"Exceeded the {timeout_s:g} s time limit before step {index + 1}.",
                "steps": entries,
            }

        tool = step["tool"]
        label = _scrub_secrets(step.get("label"), secret_texts)
        call_args = {**step["args"], "device": device}
        if tool == "ui_wait":
            wanted_s = call_args.get("timeout_s", DEFAULT_EXPECT_TIMEOUT_S)
            call_args["timeout_s"] = min(wanted_s, _seconds_left(started, step_started, timeout_s))
        elif tool == "pause":  # never past the run's own time limit
            call_args["duration_ms"] = max(1, min(call_args["duration_ms"], int((timeout_s - (step_started - started)) * 1000)))
        compact_args = _hide_typed(sanitize_step_args(tool, step["args"]), secret_texts)

        try:
            result = call(tool, call_args)
        except Exception as exc:  # noqa: BLE001
            if is_cancelled() or type(exc).__name__ == "CallCancelled":
                elapsed_ms = max(0, round((float(now_fn()) - started) * 1000))
                return {
                    "status": "cancelled",
                    "device": device,
                    "steps_run": len(entries),
                    "steps_total": total,
                    "duration_ms": elapsed_ms,
                    "failed_step": None,
                    "reason": f"Cancelled during step {index + 1}.",
                    "steps": entries,
                }
            result = {"error": "internal_error", "message": "Step tool call raised an unexpected error."}

        if _is_step_failure(result):
            step_ended = float(now_fn())
            step_ms = max(0, round((step_ended - step_started) * 1000))
            raw_err = _normalize_error_payload(
                result,
                default_code="step_failed",
                default_message=f"Step {index + 1} ({tool}) did not succeed.",
            )
            safe_err = _scrub_secrets(raw_err, secret_texts, in_type_payload=(tool == "type"))
            entry: dict[str, Any] = {
                "index": index,
                "label": label,
                "tool": tool,
                "args": compact_args,
                "status": "failed",
                "ok": False,
                "duration_ms": step_ms,
                "error": safe_err["error"],
            }
            if "expect" in step:
                entry["expect_met"] = None
            entries.append(entry)
            return {
                "status": "failed",
                "device": device,
                "steps_run": len(entries),
                "steps_total": total,
                "duration_ms": max(0, round((step_ended - started) * 1000)),
                "failed_step": {
                    "index": index,
                    "label": label,
                    "tool": tool,
                    "error": safe_err,
                },
                "reason": str(safe_err.get("message") or f"Step {index + 1} ({tool}) failed."),
                "steps": entries,
            }

        expect = step.get("expect")
        if expect is not None:
            wait_args: dict[str, Any] = {
                "device": device,
                "gone": expect["gone"],
                "timeout_s": min(expect["timeout_s"], _seconds_left(started, float(now_fn()), timeout_s)),
            }
            if "match" in expect:
                wait_args["match"] = expect["match"]
            if "near" in expect:
                wait_args["near"] = expect["near"]
            if "text" in expect:
                wait_args["text"] = expect["text"]
            else:
                wait_args["resource_id"] = expect["resource_id"]

            try:
                wait_res = call("ui_wait", wait_args)
            except Exception as exc:  # noqa: BLE001
                if is_cancelled() or type(exc).__name__ == "CallCancelled":
                    elapsed_ms = max(0, round((float(now_fn()) - started) * 1000))
                    return {
                        "status": "cancelled",
                        "device": device,
                        "steps_run": len(entries),
                        "steps_total": total,
                        "duration_ms": elapsed_ms,
                        "failed_step": None,
                        "reason": f"Cancelled while waiting on `expect` for step {index + 1}.",
                        "steps": entries,
                    }
                wait_res = {"error": "internal_error", "message": "`expect` wait raised an unexpected error."}

            if _is_expect_failure(wait_res):
                step_ended = float(now_fn())
                step_ms = max(0, round((step_ended - step_started) * 1000))
                raw_err = _normalize_error_payload(
                    wait_res,
                    default_code="expect_not_met",
                    default_message=f"Step {index + 1} ({tool}) expectation was not met within {wait_args['timeout_s']} s.",
                )
                safe_err = _scrub_secrets(raw_err, secret_texts, in_type_payload=False)
                entries.append({
                    "index": index,
                    "label": label,
                    "tool": tool,
                    "args": compact_args,
                    "status": "failed",
                    "ok": False,
                    "duration_ms": step_ms,
                    "expect_met": False,
                    "error": safe_err["error"],
                })
                return {
                    "status": "failed",
                    "device": device,
                    "steps_run": len(entries),
                    "steps_total": total,
                    "duration_ms": max(0, round((step_ended - started) * 1000)),
                    "failed_step": {
                        "index": index,
                        "label": label,
                        "tool": tool,
                        "error": safe_err,
                    },
                    "reason": str(safe_err.get("message") or f"Step {index + 1} ({tool}) expectation was not met."),
                    "steps": entries,
                }

        shot_status: str | None = None
        shot_error: str | None = None
        step_ended: float | None = None
        if step.get("screenshot") is True:
            if picture is None:
                shot_status = "not_taken"
            elif is_cancelled():
                elapsed_ms = max(0, round((float(now_fn()) - started) * 1000))
                return {
                    "status": "cancelled",
                    "device": device,
                    "steps_run": len(entries),
                    "steps_total": total,
                    "duration_ms": elapsed_ms,
                    "failed_step": None,
                    "reason": f"Cancelled before screenshot for step {index + 1}.",
                    "steps": entries,
                }
            else:
                now = float(now_fn())
                if now - started >= timeout_s:
                    shot_status = "failed"
                    shot_error = "time_limit"
                    step_ended = now
                else:
                    try:
                        err_code = picture(index)
                    except Exception as exc:  # noqa: BLE001
                        if is_cancelled() or type(exc).__name__ == "CallCancelled":
                            elapsed_ms = max(0, round((float(now_fn()) - started) * 1000))
                            return {
                                "status": "cancelled",
                                "device": device,
                                "steps_run": len(entries),
                                "steps_total": total,
                                "duration_ms": elapsed_ms,
                                "failed_step": None,
                                "reason": f"Cancelled while taking screenshot for step {index + 1}.",
                                "steps": entries,
                            }
                        err_code = "screenshot_failed"
                    if err_code is None:
                        shot_status = "taken"
                    else:
                        shot_status = "failed"
                        shot_error = str(err_code)

        if step_ended is None:
            step_ended = float(now_fn())
        last_ended = step_ended
        step_ms = max(0, round((step_ended - step_started) * 1000))
        ok_entry: dict[str, Any] = {
            "index": index,
            "label": label,
            "tool": tool,
            "args": compact_args,
            "status": "passed",
            "ok": True,
            "duration_ms": step_ms,
        }
        if expect is not None:
            ok_entry["expect_met"] = True
        if shot_status is not None:
            ok_entry["screenshot"] = shot_status
        if shot_error is not None:
            ok_entry["screenshot_error"] = shot_error
        entries.append(ok_entry)

    return {
        "status": "passed",
        "device": device,
        "steps_run": len(entries),
        "steps_total": total,
        "duration_ms": max(0, round((last_ended - started) * 1000)),
        "failed_step": None,
        "reason": None,
        "steps": entries,
    }
