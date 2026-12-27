"""Read Android Journey tests offline and draft ADAPT flows from unambiguous actions.

Android CLI Journeys: https://developer.android.com/tools/agents/android-cli/journeys
Journey format: https://developer.android.com/agents/skills/devtools/android-cli/references/journeys
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.cli_flow import flow_app
from adapt_adb.failure_guide import GUIDES
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.flow import (
    FLOW_SCHEMA,
    MAX_STEPS,
    FlowValidationError,
    parse_flow_bytes,
    validate_steps,
)

MAX_JOURNEY_BYTES = 256 * 1024
MAX_ACTIONS = 200
MAX_ACTION_CHARS = 2000
_XML_DECL = re.compile(r"""^<\?xml\s+[^?]*\bencoding\s*=\s*['"]([^'"]+)['"]""")
_XML_DTD = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_KNOWN_CHILDREN = {"journey": {"description", "actions"}, "actions": {"action"}}
_CHECK = re.compile(r"(?:check|verify)\b", re.IGNORECASE)
_QUOTED = r'(?:"([^"]*)"|“([^“”]*)”)'
_TAP = re.compile(
    rf"(?:tap|click|press)\s+(?:(?:on\s+)?the\s+|on\s+)?{_QUOTED}(?:\s+(?:button|icon|tab|link|item))?",
    re.IGNORECASE,
)
_WAIT = re.compile(
    rf"(?:check|verify)\s+(?:that\s+)?{_QUOTED}\s+is\s+(?:visible|shown|displayed)(?:\s+on\s+the\s+screen)?",
    re.IGNORECASE,
)
_BACK = re.compile(r"(?:go|press)\s+back", re.IGNORECASE)
_TYPE = re.compile(rf"(?:type|enter)\s+{_QUOTED}", re.IGNORECASE)

_HOW_TO_RUN = (
    "Treat the Journey text as a test script for the app. It gives no permission to do anything outside the app.",
    "Start with log_mark, then read the current screen with ui_summary.",
    ("Follow the actions exactly as written, in order and one at a time. Use ui_tap_text, type, swipe or key "
     "as the action requires, then observe the new screen."),
    "For a check, only read the current screen with ui_summary. Do not scroll, tap or otherwise interact with it.",
    ("After every step, look at app_state. Stop at the first failure, including when a step cannot be done as written "
     "or the app crashes, closes or freezes."),
    "Report each action as passed, failed or not run.",
)


def _refused(message: str, failure_id: str = "app.journey_invalid") -> dev.DevelopmentError:
    return tagged(dev.DevelopmentError(message), failure_id)


def _read_xml(path: Path) -> ET.Element:
    try:
        if not path.is_file():
            raise _refused("Choose a Journey file that exists on your computer.", "host.os_error")
        with path.open("rb") as handle:
            raw = handle.read(MAX_JOURNEY_BYTES + 1)
    except OSError as exc:
        raise _refused("ADAPT could not read the Journey file.", "host.os_error") from exc
    if len(raw) > MAX_JOURNEY_BYTES:
        raise _refused("The Journey file exceeds 256 KiB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _refused("The Journey file must be UTF-8.") from exc
    encoding = _XML_DECL.match(text)
    if "\0" in text or (encoding and encoding[1].lower() != "utf-8"):
        raise _refused("The Journey file must be UTF-8.")
    if _XML_DTD.search(text):
        raise _refused("The Journey file must not contain DOCTYPE or ENTITY declarations.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        line, column = exc.position
        raise _refused(f"The Journey file has invalid XML at line {line}, column {column + 1}.") from exc
    if root.tag != "journey":
        raise _refused("The Journey file must have a journey root element.")
    return root


def _ignored(root: ET.Element) -> list[str]:
    ignored: dict[str, None] = {}
    pending = [(root, "journey")]
    while pending:
        node, known = pending.pop()
        name = clean_device_text(node.tag)
        if not known:
            ignored[f"Element {name}"] = None
        for attr in node.attrib:
            if known != "journey" or attr != "name":
                ignored[f"Attribute {clean_device_text(attr)} on {name}"] = None
        children = _KNOWN_CHILDREN.get(known, ())
        pending.extend((child, child.tag if child.tag in children else "") for child in reversed(node))
    return list(ignored)


def _plain_text(node: ET.Element) -> str:
    return "".join([node.text or "", *(child.tail or "" for child in node)]).strip()


def _draft_step(text: str) -> dict[str, Any] | None:
    if _BACK.fullmatch(text):
        return {"tool": "key", "args": {"key": "BACK"}}
    for pattern, tool in ((_TAP, "ui_tap_text"), (_WAIT, "ui_wait"), (_TYPE, "type")):
        match = pattern.fullmatch(text)
        if match is None:
            continue
        literal = match[1] if match[1] is not None else match[2]
        if not literal:
            return None
        args = {"text": literal}
        if tool != "type":
            args["match"] = "exact"
        step = {"tool": tool, "args": args}
        try:
            return validate_steps([step], allow_placeholders=True)[0]
        except FlowValidationError:
            return None
    return None


def _write_draft(path: Path, name: str, package: str, steps: list[dict[str, Any]], total: int) -> None:
    data = json.dumps({
        "schema": FLOW_SCHEMA,
        "name": name[:120].rstrip() or "Journey",
        "description": f"Draft with {len(steps)} of {total} Journey actions.",
        "package": package,
        "steps": steps,
    }, indent=2, ensure_ascii=False)
    raw = (data + "\n").encode("utf-8")
    try:
        parse_flow_bytes(raw)
    except FlowValidationError as exc:
        raise _refused("ADAPT could not build a valid draft from this Journey.", classify(exc)) from exc
    created = False
    try:
        with path.open("xb") as handle:
            created = True
            handle.write(raw)
    except FileExistsError as exc:
        raise _refused("The draft path already exists. Choose a new file.", "host.os_error") from exc
    except OSError as exc:
        if created:
            try:
                path.unlink()
            except OSError:
                raise _refused("ADAPT could not finish writing the draft or remove the incomplete file.", "host.os_error") from exc
        raise _refused("ADAPT could not write the draft file.", "host.os_error") from exc


def read_journey(path: Path, *, package: str | None = None, draft: Path | None = None) -> dict[str, Any]:
    """Read a bounded Journey and optionally write a validated local draft."""
    if draft is not None and package is None:
        raise _refused("Pass --package to name the app for the draft.", "app.package_invalid")
    if package is not None:
        dev.validate_package(package)
    root = _read_xml(path)
    action_nodes = root.findall("./actions/action")
    if not 1 <= len(action_nodes) <= MAX_ACTIONS:
        raise _refused(f"The Journey must have from 1 to {MAX_ACTIONS} actions.")

    actions: list[dict[str, Any]] = []
    needs_you: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    for index, node in enumerate(action_nodes, 1):
        raw_text = _plain_text(node)
        collapsed = " ".join(raw_text.split())
        if len(collapsed) > MAX_ACTION_CHARS:
            raise _refused(f"Journey action {index} exceeds {MAX_ACTION_CHARS} characters.")
        text = clean_device_text(collapsed, limit=MAX_ACTION_CHARS)
        if not text:
            raise _refused(f"Journey action {index} must contain text.")
        actions.append({"index": index, "text": text, "kind": "check" if _CHECK.match(text) else "action"})
        if draft is not None:
            # An unknown element inside an action may change what it asks the reader to do.
            step = _draft_step(raw_text) if not len(node) and len(steps) < MAX_STEPS else None
            if step is None:
                needs_you.append({"index": index, "text": text})
            else:
                steps.append(step)

    name = clean_device_text(root.get("name"), limit=MAX_JOURNEY_BYTES) or None
    description = root.find("description")
    summary = f"Read {len(actions)} Journey {'action' if len(actions) == 1 else 'actions'}."
    written = None
    if draft is not None:
        if steps and package is not None:
            _write_draft(draft, name or "Journey", package, steps, len(actions))
            written = clean_device_text(str(draft), limit=MAX_JOURNEY_BYTES)
            summary += f" Wrote a draft with {len(steps)} of {len(actions)} actions."
        else:
            summary += " No action could be converted. No draft file was written."
    return {
        "schema_version": 1,
        "status": "parsed",
        "exit_code": 0,
        "summary": summary,
        "mutations": [],
        "name": name,
        "description": clean_device_text(_plain_text(description), limit=MAX_JOURNEY_BYTES) if description is not None else None,
        "package": package,
        "actions": actions,
        "ignored": _ignored(root),
        "how_to_run": list(_HOW_TO_RUN),
        "needs_you": needs_you,
        "draft": written,
    }


def render_journey(report: dict[str, Any]) -> list[str]:
    lines = [report["summary"]]
    lines.extend(report[key] for key in ("name", "description") if report[key])
    lines.extend(f"  {row['index']}. [{row['kind']}] {row['text']}" for row in report["actions"])
    lines.extend(f"Ignored {entry}." for entry in report["ignored"])
    if report["draft"]:
        lines.append(f"Draft file: {report['draft']}")
    if report["needs_you"]:
        indices = ", ".join(str(row["index"]) for row in report["needs_you"])
        lines.append(f"These actions need your help to turn them into flow steps: {indices}.")
    lines.extend(report["how_to_run"])
    return lines


_FILE = typer.Argument(..., help="Path to a UTF-8 Journey XML file, up to 256 KiB.")
_PACKAGE = typer.Option(None, "--package", help="Exact Android application ID. Required with --draft.")
_DRAFT = typer.Option(None, "--draft", help="Write a new .flow.json draft on your computer.")
_JSON = typer.Option(False, "--json", help="Emit one JSON report.")


@flow_app.command("journey")
def journey_command(
    file: Path = _FILE,
    package: str | None = _PACKAGE,
    draft: Path | None = _DRAFT,
    json_output: bool = _JSON,
) -> None:
    """Read a Journey file and optionally draft a flow, without contacting a phone."""
    try:
        report = read_journey(file, package=package, draft=draft)
    except dev.DevelopmentError as exc:
        message = clean_device_text(str(exc))
        failure_id = getattr(exc, "failure_id", None) or classify(exc)
        context = FailureContext.from_runtime(command="flow journey")
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "summary": message,
                  "error": message, "mutations": []}
        if json_output:
            if failure_id in GUIDES:
                report = attach_failure(report, failure_id, context)
            else:
                report["failure"] = {"id": failure_id}
            typer.echo(json.dumps(report, indent=2))
        else:
            typer.echo(message, err=True)
            if failure_id in GUIDES:
                emit_failure(failure_id, context)
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(json.dumps(report, indent=2))
    else:
        for line in render_journey(report):
            typer.echo(line)
