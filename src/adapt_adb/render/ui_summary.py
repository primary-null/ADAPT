"""Parse uiautomator XML hierarchy into compact interactive JSON nodes."""

from __future__ import annotations

import re
import subprocess
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# Plain layouts. One with a label is kept (Compose names an icon button on such an element inside the
# button), unless the label only repeats that of an element around or inside it.
_CONTAINER_CLASSES = {
    "android.view.ViewGroup",
    "android.widget.FrameLayout",
    "android.widget.LinearLayout",
    "android.widget.RelativeLayout",
    "android.widget.ScrollView",
    "android.widget.HorizontalScrollView",
    "androidx.recyclerview.widget.RecyclerView",
    "androidx.constraintlayout.widget.ConstraintLayout",
    "android.view.View",
}

# Device output is UTF-8; decode it as such on every host (not the Windows locale codec).
_TEXT_DECODE: dict[str, Any] = {"text": True, "encoding": "utf-8", "errors": "replace"}


class UiDumpUnavailableError(RuntimeError):
    """The direct UI dump failed and the on-device file fallback was not permitted."""


# Why a UI read failed, based on the requested backend or its output and exit status.
UI_DUMP_REASONS = ("idle_timeout", "automation_busy", "no_window", "timeout", "failed", "display_unsupported")
UI_DUMP_GUIDES = {
    "idle_timeout": "app.ui_dump_idle_timeout",
    "automation_busy": "app.ui_dump_busy",
    "no_window": "app.ui_dump_no_window",
    "timeout": "app.ui_dump_idle_timeout",
    "display_unsupported": "app.ui_display_unsupported",
}
_HOLDER_RE = re.compile(r"(?:^|\s)([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+/[A-Za-z0-9_.$]+)\s*$")


class UiDumpError(RuntimeError):
    """The screen reader produced no hierarchy. See `UI_DUMP_REASONS` for possible reasons.

    `holder` names the instrumentation that holds the UI automation service, when a read-only
    `ps` probe found one (device text, validated as a component name). ADAPT's own screen
    reader (`render/ui_bridge.py`) raises it too, with the same reasons.
    """

    failure_id = "app.ui_dump_failed"

    def __init__(self, reason: str, message: str, *, exit_code: int | None = None, holder: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason if reason in UI_DUMP_REASONS else "failed"
        self.exit_code = exit_code
        self.holder = holder
        # Which reader failed (`helper` or `uiautomator`) and, after a fallback, why the helper did.
        self.source: str | None = None
        self.helper_reason: str | None = None
        self.failure_id = UI_DUMP_GUIDES.get(self.reason, "app.ui_dump_failed")


def _validate_display(display: int | None) -> int:
    if display is None:
        return 0
    if type(display) is not int or not 0 <= display <= 2147483647:
        raise UiDumpError("failed", "Display ID must be an integer from 0 to 2147483647.")
    return display


def classify_dump_output(returncode: int | None, text: str) -> str | None:
    """Map uiautomator's own output to a reason; None when nothing recognisable was printed.

    - `ERROR: could not get idle state.`: the screen never went idle within uiautomator's fixed
      10 s wait (a constant animation, a spinner or a live chart).
    - `already registered` / killed (exit 137 or a bare `Killed`): another UI automation client
      (an instrumentation test, an agent tool's helper) holds the accessibility automation slot,
      and Android killed the dump when it tried to register.
    - `null root node`: no window to read (screen off, locked, or a transition in progress).
    """
    lowered = (text or "").lower()
    if "could not get idle state" in lowered:
        return "idle_timeout"
    if "already registered" in lowered or returncode == 137 or lowered.strip().endswith("killed"):
        return "automation_busy"
    if "null root node" in lowered:
        return "no_window"
    return None


def find_automation_holder(adb_path: Path, serial: str, runner: Any) -> str | None:
    """Read-only `ps` probe for a running `am instrument` that may hold UI automation."""
    try:
        proc = runner(
            [str(adb_path), "-s", serial, "shell", "ps", "-A", "-o", "ARGS"],
            capture_output=True,
            **_TEXT_DECODE,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        if " instrument " in f" {line} " and "com.android.commands.am" in line:
            match = _HOLDER_RE.search(line.strip())
            if match and len(match.group(1)) <= 200:
                return match.group(1)
            return "an am instrument process"
    return None


def _parse_bounds(bounds_str: str) -> tuple[int, int, int, int] | None:
    match = _BOUNDS_RE.search(bounds_str or "")
    if not match:
        return None
    x1, y1, x2, y2 = (int(match.group(i)) for i in range(1, 5))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _union(boxes: list[list[int]]) -> list[int] | None:
    """The smallest box around all `boxes`, or None when there are none."""
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _xml_geometry(root: ET.Element) -> dict[str, Any]:
    """The active window's box and its scrollable areas, from a `uiautomator dump` tree."""
    tops = [list(b) for b in (_parse_bounds(e.attrib.get("bounds", "")) for e in root.findall("node")) if b]
    scrollables = []
    for elem in root.iter("node"):
        if elem.attrib.get("scrollable", "false").lower() != "true" or elem.attrib.get("visible-to-user", "true").lower() == "false":
            continue
        box = _parse_bounds(elem.attrib.get("bounds", ""))
        if box is not None:
            scrollables.append({"class": (elem.attrib.get("class") or "").strip(), "bounds": list(box)})
    window = _union(tops)
    return {"screen": window, "window": window, "scrollables": scrollables}


def _helper_geometry(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """Use the bounds of the windows returned on the chosen display.

    The screen box encloses the reported windows. Cut an open keyboard off the active
    window so swipes there do not type instead of scrolling.
    """
    boxes = [w["bounds"] for w in windows if w.get("bounds")]
    active = next((w["bounds"] for w in windows if w.get("active") and w.get("bounds")), None)
    keyboard = next((w["bounds"] for w in windows if w.get("type") == "input_method" and w.get("bounds")), None)
    if active and keyboard and active[1] < keyboard[1] < active[3]:
        active = [active[0], active[1], active[2], keyboard[1]]
    return {"screen": _union(boxes), "window": active, "scrollables": []}


MAX_INNER_LABEL_CHARS = 80


def make_tree(ids: list[int], parents: list[int], scrollable: list[int]) -> dict[str, Any]:
    """Which element holds which: `ids` belongs to the nodes, `parents[i]` holds element i (-1: a window's root)."""
    return {"ids": ids, "parents": parents, "scrollable": scrollable}


def ancestors(tree: dict[str, Any], element: int) -> list[int]:
    """`element` and everything that holds it, innermost first."""
    chain: list[int] = []
    parents = tree["parents"]
    while 0 <= element < len(parents) and len(chain) <= len(parents):
        chain.append(element)
        element = parents[element]
    return chain


STATE_KEYS = ("enabled", "checked", "selected", "long_clickable")


def node_state(*, enabled: bool, checkable: bool, checked: bool, selected: bool, long_clickable: bool) -> dict[str, bool]:
    """A node's state fields. An ordinary node has none: `enabled` appears only when false, `checked`
    only on something that can be checked, `selected` and `long_clickable` only when true."""
    return {**({} if enabled else {"enabled": False}), **({"checked": checked} if checkable else {}),
            **({"selected": True} if selected else {}), **({"long_clickable": True} if long_clickable else {})}


# One element found on the screen: its node, its number in the tree, whether it is a plain layout.
Found = tuple[dict[str, Any], int, bool]


def is_layout(class_name: str, interactive: bool) -> bool:
    return not interactive and class_name in _CONTAINER_CLASSES


def arrange(found: list[Found], tree: dict[str, Any], max_nodes: int, *, cut_short: bool = False) -> dict[str, Any]:
    """The `nodes` to return out of all that were `found`, with `total` and `truncated`; fills `tree["ids"]`.

    Inner labels are added before the list is cut, so the last button on it still has its name.
    `cut_short` says the reader itself stopped before the end of the screen; `total` is then a minimum.
    """
    echoes = _echoes(found, tree)
    kept = [(node, element) for node, element, _ in found if element not in echoes]
    nodes = [node for node, _ in kept]
    tree["ids"] = [element for _, element in kept]
    add_inner_labels(nodes, tree)
    limit = max(0, max_nodes)
    tree["ids"] = tree["ids"][:limit]
    return {"nodes": nodes[:limit], "total": len(nodes), "truncated": cut_short or len(nodes) > limit}


def _echoes(found: list[Found], tree: dict[str, Any]) -> set[int]:
    """Plain layouts whose label an element around or inside them carries too: it would match twice."""
    label = {element: node["text"] or node["content_desc"] for node, element, _ in found}
    layouts = {element for _, element, layout in found if layout and label[element]}
    if not layouts:
        return set()
    echoes = set()
    for element, own in label.items():
        for holder in ancestors(tree, element)[1:] if own else ():
            if label.get(holder) == own:
                echoes |= {holder} & layouts or {element} & layouts
    return echoes


def _holder(tree: dict[str, Any], element: int, clickable: dict[int, dict[str, Any]]) -> int | None:
    """The innermost clickable element that holds `element`."""
    return next((held for held in ancestors(tree, element)[1:] if held in clickable), None)


def is_disabled(node: dict[str, Any], nodes: list[dict[str, Any]], tree: dict[str, Any]) -> bool:
    """Whether `node`, or the button that holds it, is switched off.

    The text of a button usually is an element of its own that says nothing about being disabled.
    """
    by_element = dict(zip(tree["ids"], nodes))
    element = next((number for number, other in by_element.items() if other is node), None)
    if element is None:
        return node.get("enabled") is False
    for held in ancestors(tree, element):
        around = by_element.get(held, {})
        if around.get("enabled") is False:
            return True
        if around.get("clickable"):
            break
    return False


def without_inner_texts(nodes: list[dict[str, Any]], tree: dict[str, Any]) -> list[dict[str, Any]]:
    """`nodes` without the plain texts that are already part of the `label` of the button that holds them."""
    clickable = {element: node for node, element in zip(nodes, tree["ids"]) if node["clickable"]}

    def repeated(node: dict[str, Any], element: int) -> bool:
        text = node["text"] or node["content_desc"]
        if element in clickable or not text or "checked" in node or "long_clickable" in node or "EditText" in node["class"]:
            return False
        holder = _holder(tree, element, clickable)
        return holder is not None and text in clickable[holder].get("label", "").split(" | ")

    return [node for node, element in zip(nodes, tree["ids"]) if not repeated(node, element)]


def add_inner_labels(nodes: list[dict[str, Any]], tree: dict[str, Any]) -> None:
    """Give a clickable node without its own text a `label`: the texts inside it, in screen order."""
    clickable = {element: node for node, element in zip(nodes, tree["ids"]) if node["clickable"]}
    unnamed = {element for element, node in clickable.items() if not (node["text"] or node["content_desc"])}
    if not unnamed:
        return
    inside: dict[int, list[str]] = {}
    for node, element in zip(nodes, tree["ids"]):
        label = node["text"] or node["content_desc"]
        if not label or element in clickable:
            continue
        holder = _holder(tree, element, clickable)
        if holder in unnamed and label not in inside.setdefault(holder, []):
            inside[holder].append(label)
    for element, labels in inside.items():
        text = " | ".join(labels)
        clickable[element]["label"] = text if len(text) <= MAX_INNER_LABEL_CHARS else text[:MAX_INNER_LABEL_CHARS - 1] + "\u2026"


def parse_ui_summary(xml_text: str, max_nodes: int = 80, *, geometry: bool = False, tree: bool = False) -> dict[str, Any]:
    """Parse uiautomator XML dump into compact interactive node objects.

    Drops invisible and zero-size nodes, and those that are neither interactive nor labelled.
    `total` counts all that were found and `truncated` says whether `max_nodes` cut the list.
    Never returns raw XML. With `geometry`, adds where the window and its scrollable areas are.
    """
    start_idx = xml_text.find("<hierarchy")
    end_idx = xml_text.rfind("</hierarchy>")
    if start_idx != -1 or end_idx != -1:
        if start_idx == -1 or end_idx <= start_idx:
            raise ValueError("uiautomator XML has an unterminated or out-of-order <hierarchy> element")
        xml_slice = xml_text[start_idx : end_idx + len("</hierarchy>")]
    else:
        xml_slice = xml_text.strip()

    if not xml_slice:
        return {"nodes": [], "total": 0, "truncated": False, **({"geometry": _helper_geometry([])} if geometry else {}), **({"tree": make_tree([], [], [])} if tree else {})}

    try:
        root = ET.fromstring(xml_slice)
    except ET.ParseError as exc:
        raise ValueError(f"Failed to parse uiautomator XML: {exc}") from exc

    found: list[Found] = []
    elements = list(root.iter("node"))
    position = {elem: number for number, elem in enumerate(elements)}
    parents = [-1] * len(elements)
    for number, elem in enumerate(elements):
        for child in elem.findall("node"):
            parents[position[child]] = number
    holding = make_tree([], parents, [n for n, e in enumerate(elements) if e.attrib.get("scrollable", "false").lower() == "true"])
    for number, elem in enumerate(elements):
        attrib = elem.attrib
        if attrib.get("visible-to-user", "true").lower() == "false":
            continue

        parsed_bounds = _parse_bounds(attrib.get("bounds", ""))
        if parsed_bounds is None:
            continue
        x1, y1, x2, y2 = parsed_bounds

        text = (attrib.get("text") or "").strip()
        content_desc = (attrib.get("content-desc") or "").strip()
        resource_id = (attrib.get("resource-id") or "").strip()
        cls_name = (attrib.get("class") or "").strip()

        clickable = attrib.get("clickable", "false").lower() == "true"
        long_clickable = attrib.get("long-clickable", "false").lower() == "true"
        checkable = attrib.get("checkable", "false").lower() == "true"
        editable = "EditText" in cls_name or "AutoCompleteTextView" in cls_name

        is_interactive = clickable or long_clickable or checkable or editable
        has_label = bool(text or content_desc)

        if not is_interactive and not has_label:
            continue

        center_x = (x1 + x2) // 2
        center_y = (y1 + y2) // 2

        found.append((
            {
                "text": text,
                "content_desc": content_desc,
                "resource_id": resource_id,
                "class": cls_name,
                "clickable": clickable,
                "bounds": [x1, y1, x2, y2],
                "center": [center_x, center_y],
                **node_state(
                    enabled=attrib.get("enabled", "true").lower() != "false",
                    checkable=checkable,
                    checked=attrib.get("checked", "false").lower() == "true",
                    selected=attrib.get("selected", "false").lower() == "true",
                    long_clickable=long_clickable,
                ),
            },
            number,
            is_layout(cls_name, is_interactive),
        ))

    return {**arrange(found, holding, max_nodes), **({"geometry": _xml_geometry(root)} if geometry else {}), **({"tree": holding} if tree else {})}


def capture_ui_summary(
    adb_path: Path,
    serial: str,
    max_nodes: int = 80,
    runner: Any = subprocess.run,
    *,
    allow_device_file: bool = True,
    backend: str | None = None,
    helper_timeout_ms: int | None = None,
    geometry: bool = False,
    tree: bool = False,
    display: int | None = None,
) -> dict[str, Any]:
    """Read the current screen of device `serial` and return a compact JSON summary.

    Two sources, named in the result's `source`:
    - `helper`: ADAPT's own `app_process` reader (`render/ui_bridge.py`). It does not wait for
      the screen to go idle and reads every app window (split screen, freeform), not just the
      active one. It copies its jar to `/data/local/tmp` once per version, so it is used only
      when `allow_device_file` is True.
    - `uiautomator`: `uiautomator dump`. The direct `/dev/tty` dump writes nothing on the
      device; if it fails, a fallback dumps to a temporary `/sdcard` file, reads it and removes
      it, which `allow_device_file=False` refuses with `UiDumpUnavailableError`.

    `backend` (default: the `ADAPT_UI_BACKEND` environment variable) is `auto`, `helper` or
    `uiautomator`. `auto` tries the helper first and falls back to `uiautomator dump` when the
    helper fails for any reason except `automation_busy` (uiautomator would be refused the same
    slot); `helper` never falls back. Read-only sessions (`allow_device_file=False`) always use
    `uiautomator dump`. `helper_timeout_ms` lowers the helper's own hard time limit (a caller
    with a deadline passes what is left, so the helper never outlives the wait). `geometry` adds
    `geometry` to the result: the `screen` and active `window` boxes and the `scrollables`; `tree`
    adds which element holds which (`make_tree`).

    A nonzero `display` requires the helper and Android 11 or newer. It reads only that
    display, with no `uiautomator` fallback. None and 0 both read the default display.
    """
    if not serial:
        raise ValueError("Target device serial is required for ui_summary.")

    from adapt_adb.render import ui_bridge

    display = _validate_display(display)
    choice = backend if backend in ui_bridge.BACKENDS else ui_bridge.backend_choice()
    if display and not allow_device_file:
        raise UiDumpError("display_unsupported",
                          "Reading a secondary display requires the UI helper and permission to copy it to the phone.")
    if display and choice == "uiautomator":
        raise UiDumpError("display_unsupported",
                          "The uiautomator backend reads only the default display. Use the UI helper to read a secondary display.")
    helper_reason: str | None = None
    if allow_device_file and choice != "uiautomator":
        try:
            bundle = ui_bridge.load_bundle()
        except ui_bridge.UiBridgeBundleError:
            if display or choice == "helper":
                raise UiDumpError("failed", "The bundled UI helper does not match its build receipt; "
                                  "rebuild it with scripts/build_ui_bridge.py.") from None
            bundle = None
            helper_reason = "bundle_invalid"
        if bundle is not None:
            try:
                limit = ui_bridge.HELPER_TIMEOUT_MS
                if helper_timeout_ms is not None:
                    limit = max(ui_bridge.MIN_HELPER_TIMEOUT_MS, min(limit, int(helper_timeout_ms)))
                read = ui_bridge.capture_with_helper(
                    adb_path, serial, runner, max_nodes=max_nodes, bundle=bundle, timeout_ms=limit, tree=tree, display=display
                )
                return {**read, "geometry": _helper_geometry(read["windows"])} if geometry else read
            except UiDumpError as exc:
                exc.source = "helper"
                if display or choice == "helper" or exc.reason == "automation_busy":
                    raise
                helper_reason = exc.reason
    try:
        result: dict[str, Any] = _capture_with_uiautomator(
            adb_path, serial, max_nodes, runner, allow_device_file=allow_device_file, geometry=geometry, tree=tree
        )
    except UiDumpError as exc:
        exc.source = "uiautomator"
        if helper_reason is not None:
            exc.helper_reason = helper_reason
        raise
    result["source"] = "uiautomator"
    if helper_reason is not None:
        result["helper_reason"] = helper_reason
    return result


def _capture_with_uiautomator(
    adb_path: Path,
    serial: str,
    max_nodes: int,
    runner: Any,
    *,
    allow_device_file: bool,
    geometry: bool = False,
    tree: bool = False,
) -> dict[str, Any]:
    """`uiautomator dump` to `/dev/tty`, then (if allowed) to a temporary `/sdcard` file."""
    try:
        proc = runner(
            [str(adb_path), "-s", serial, "exec-out", "uiautomator", "dump", "/dev/tty"],
            capture_output=True,
            **_TEXT_DECODE,
            check=False,
            timeout=25,
        )
    except subprocess.TimeoutExpired:
        raise UiDumpError("timeout", "uiautomator dump did not finish within 25 seconds.") from None
    xml_out = proc.stdout or ""
    if proc.returncode != 0 or "<hierarchy" not in xml_out:
        reason = classify_dump_output(proc.returncode, f"{xml_out}\n{proc.stderr or ''}")
        if reason in ("idle_timeout", "automation_busy"):
            # The file-based dump waits for the same idle state and registers the same
            # automation client, so it would fail the same way: do not try it.
            _raise_classified(reason, proc.returncode, adb_path, serial, runner)
        if not allow_device_file:
            raise UiDumpUnavailableError(
                "Direct UI dump failed and the on-device file fallback is not permitted."
            )
        remote_path = f"/sdcard/adapt-ui-{uuid.uuid4().hex}.xml"
        try:
            try:
                dump_proc = runner(
                    [str(adb_path), "-s", serial, "shell", "uiautomator", "dump", remote_path],
                    capture_output=True,
                    **_TEXT_DECODE,
                    check=False,
                    timeout=25,
                )
            except subprocess.TimeoutExpired:
                raise UiDumpError("timeout", "uiautomator dump did not finish within 25 seconds.") from None
            dump_text = f"{dump_proc.stdout or ''}\n{dump_proc.stderr or ''}"
            if dump_proc.returncode != 0 or "could not get idle state" in dump_text.lower():
                reason = classify_dump_output(dump_proc.returncode, dump_text) or "failed"
                _raise_classified(reason, dump_proc.returncode, adb_path, serial, runner)
            cat_proc = runner(
                [str(adb_path), "-s", serial, "exec-out", "cat", remote_path],
                capture_output=True,
                **_TEXT_DECODE,
                check=False,
                timeout=15,
            )
            if cat_proc.returncode != 0:
                raise UiDumpError("failed", "UI dump read failed: the dump file could not be read back.", exit_code=cat_proc.returncode)
            xml_out = cat_proc.stdout or ""
        finally:
            try:
                runner(
                    [str(adb_path), "-s", serial, "shell", "rm", "-f", remote_path],
                    capture_output=True,
                    **_TEXT_DECODE,
                    check=False,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass

    if "<hierarchy" not in xml_out:
        raise UiDumpError("failed", "uiautomator dump returned no hierarchy XML.", exit_code=proc.returncode)

    return parse_ui_summary(xml_out, max_nodes=max_nodes, geometry=geometry, tree=tree)


_REASON_MESSAGES = {
    "idle_timeout": "The screen never went idle: uiautomator waits up to 10 s for a pause in UI updates, "
                    "and a constant animation (spinner, animated icon, live chart) prevents it.",
    "automation_busy": "Another UI automation client holds the phone's accessibility automation slot, "
                       "so Android stopped the dump.",
    "no_window": "uiautomator found no window to read: the screen is off or locked, or a transition was in progress.",
    "failed": "UI dump failed: uiautomator printed no recognisable message.",
}


def _raise_classified(reason: str, exit_code: int | None, adb_path: Path, serial: str, runner: Any) -> None:
    holder = find_automation_holder(adb_path, serial, runner) if reason == "automation_busy" else None
    raise UiDumpError(reason, _REASON_MESSAGES.get(reason, _REASON_MESSAGES["failed"]), exit_code=exit_code, holder=holder)
