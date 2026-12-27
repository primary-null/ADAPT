"""Compute ADAPT's MCP tool API and refresh `tests/snapshots/mcp_api.json`.

The snapshot records what agents depend on: every tool name, its input schema (without the
descriptions, so rewording needs no version bump), its annotation hints, the sorted top-level
keys of representative results, and the `adapt://` resource URIs. It is computed offline: adb
is faked, no device is contacted and nothing outside a temporary folder is written.

    python scripts/update_mcp_api_snapshot.py           # refresh the snapshot (refuses a bad bump)
    python scripts/update_mcp_api_snapshot.py --check   # exit 1 if the snapshot is out of date

A refresh is refused when the interface changed and `API_VERSION` in
`src/adapt_adb/mcp/api_version.py` was not bumped enough (MINOR for additive, MAJOR for
breaking changes), or when `docs/mcp-changelog.md` has no `## API <version>` heading.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = ROOT / "tests" / "snapshots" / "mcp_api.json"
CHANGELOG_PATH = ROOT / "docs" / "mcp-changelog.md"
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

PLACEHOLDER_DEVICE = "SERIAL"
PKG = "com.example.app"
LISTING = (
    "List of devices attached\n"
    f"{PLACEHOLDER_DEVICE}\tdevice usb:1-1 product:example model:Example_Phone device:example transport_id:1\n"
)
UI_XML = (
    '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
    '<node index="0" text="OK" resource-id="com.example.app:id/ok" class="android.widget.Button" content-desc="" '
    'clickable="true" visible-to-user="true" bounds="[100,200][300,260]" /></hierarchy>'
)
INSTRUMENTATION_PASSED = [
    "INSTRUMENTATION_STATUS: numtests=1\n", "INSTRUMENTATION_STATUS: test=testOk\n",
    "INSTRUMENTATION_STATUS: class=com.example.app.LoginTest\n", "INSTRUMENTATION_STATUS_CODE: 1\n",
    "INSTRUMENTATION_STATUS: test=testOk\n", "INSTRUMENTATION_STATUS: class=com.example.app.LoginTest\n",
    "INSTRUMENTATION_STATUS_CODE: 0\n", "INSTRUMENTATION_RESULT: stream=\n", "OK (1 test)\n", "INSTRUMENTATION_CODE: -1\n",
]
# Canned shell output for the "one fake device" scenario: the first rule whose text occurs in the
# adb command (after `-s SERIAL`) answers it; anything else succeeds with empty output.
FAKE_RULES: list[tuple[str, str]] = [
    ("uiautomator", UI_XML),
    ("getprop ro.build.version.sdk", "34"),
    ("getprop ro.build.version.release", "14"),
    ("getprop ro.build.fingerprint", "vendor/device/product:14/BUILD/123:user/release-keys"),
    ("getprop ro.serialno", "physical-123"),
    ("get-current-user", "0"),
    ("getprop", "example"),
    ("wm size", "Physical size: 1080x2400"),
    ("wm density", "Physical density: 420"),
    ("pidof", "1234"),
    ("date +%s", "1763287560"),
    ("date", "11-16_10:06:00.123456789"),
    ("resolve-activity", "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=false\n"
                         "com.example.app/.MainActivity"),
    ("am start", "Starting: Intent { cmp=com.example.app/.MainActivity }\nStatus: ok\nLaunchState: COLD\n"
                 "Activity: com.example.app/.MainActivity\nTotalTime: 543\nWaitTime: 551\nComplete"),
    ("pm path", "package:/data/app/example/base.apk"),
    ("pm list packages", f"package:{PKG} uid:10123"),
    ("settings get", "1.0"),
    ("logcat", "11-16 10:06:00.123  100  200 I Example: started"),
]
# Arguments by name, used for every tool that takes them (strings must match the schemas).
STRING_ARGUMENTS = {
    "device": PLACEHOLDER_DEVICE, "package": PKG, "test_package": "com.example.app.test",
    "runner": "androidx.test.runner.AndroidJUnitRunner", "permission": "android.permission.CAMERA",
    "uri": "https://example.com/a", "run_id": "0" * 12, "key": "BACK", "text": "OK",
    "apk": "app-debug.apk", "id": "device.unauthorized",
}
# Extra arguments per tool, beyond its required ones, so a call can get past its own checks.
EXTRA_ARGUMENTS: dict[str, dict[str, Any]] = {
    "help": {"topic": "errors"},
    "key": {"key": "BACK"},
    "pinch": {"x": 500, "y": 500, "start_distance": 100, "end_distance": 300},
    "ui_tap_text": {"text": "OK"},
    "ui_wait": {"text": "OK", "timeout_s": 1},
    "test_run": {"timeout_s": 1},
    "run_steps": {"steps": [{"tool": "key", "args": {"key": "BACK"}}]},
    "diagnostic_logs": {"topic": "window"},
}
SCENARIOS = ("no_adb", "one_device")


def _png_bytes() -> bytes:
    try:
        from PIL import Image
    except ImportError:  # the screenshot scenario then records its error shape
        return b""
    buf = io.BytesIO()
    Image.new("RGB", (64, 128), color=(30, 90, 180)).save(buf, format="PNG")
    return buf.getvalue()


def sample_arguments(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Valid arguments for one tool: its required ones (and `device`), plus `EXTRA_ARGUMENTS`."""
    props = schema.get("properties") or {}
    wanted = list(schema.get("required") or [])
    if "device" in props and "device" not in wanted:
        wanted.append("device")
    args: dict[str, Any] = {}
    for key in wanted:
        prop = props.get(key, {})
        if "enum" in prop:
            args[key] = prop["enum"][0]
        elif prop.get("type") == "integer":
            args[key] = max(int(prop.get("minimum", 0)), 1)
        elif prop.get("type") == "boolean":
            args[key] = False
        else:
            args[key] = STRING_ARGUMENTS.get(key, "x" * max(int(prop.get("minLength", 1)), 1))
    args.update(EXTRA_ARGUMENTS.get(name, {}))
    return args


class _FakeProc:
    """A finished `am instrument` run; no other long-running process can start."""

    def __init__(self, argv: Any, *args: Any, **kwargs: Any) -> None:
        if "instrument" not in [str(a) for a in argv]:
            raise FileNotFoundError("no streaming process in this scenario")
        self.stdout = iter(INSTRUMENTATION_PASSED)
        self.returncode: int | None = None

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return 0

    def poll(self) -> int:
        return 0

    def terminate(self) -> None:
        pass

    kill = terminate


def _fake_run(png: bytes) -> Any:
    def run(argv: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        tokens = [str(a) for a in argv]
        text_mode = bool(kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding"))
        if "devices" in tokens:
            out: Any = LISTING
        elif "screencap" in tokens:
            out = png
        else:
            command = " ".join(tokens[3:] if tokens[1:2] == ["-s"] else tokens[1:])
            out = next((stdout + "\n" for needle, stdout in FAKE_RULES if needle in command), "")
        if isinstance(out, str) and not text_mode:
            out = out.encode()
        if isinstance(out, bytes) and text_mode:
            out = out.decode("latin-1")
        return subprocess.CompletedProcess(argv, 0, out, "" if text_mode else b"")
    return run


def _no_process(*args: Any, **kwargs: Any) -> Any:
    raise FileNotFoundError("adb is not available in this scenario")


@contextlib.contextmanager
def _scenario(name: str, state: Path) -> Iterator[None]:
    """Fake the host for one scenario: no adb at all, or one ready fake device."""
    import adapt_adb.adb as adb_mod
    import adapt_adb.android_support
    import adapt_adb.cli as cli_mod
    import adapt_adb.desktop
    import adapt_adb.dev_options
    import adapt_adb.development
    import adapt_adb.device_state
    import adapt_adb.dex
    import adapt_adb.doctor as doctor_mod
    from adapt_adb.mcp import agent_tools, tools
    from adapt_adb.mcp.server import _require_mcp_sdk

    _require_mcp_sdk()  # import the SDK before `subprocess` is faked: it subclasses Popen at import
    adb_path = None if name == "no_adb" else Path("/mock/adb")
    env = {k: v for k, v in os.environ.items() if k not in {"ADAPT_ADB", "ADB_PATH", "ANDROID_SERIAL"}}
    env["ADAPT_UI_BACKEND"] = "uiautomator"  # ADAPT's own screen reader needs a real device
    patches = [
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch.object(tools, "resolve_adb", lambda: adb_path),
        mock.patch.object(adb_mod, "_real_managed_registration", lambda override_var: None),
        mock.patch.object(doctor_mod, "_is_windows_admin", lambda: False),
        mock.patch.object(cli_mod, "_is_windows_admin", lambda: False),
        mock.patch.object(agent_tools, "state_dir", lambda: state / "dev-options-snapshots"),
        mock.patch.object(agent_tools, "MIN_TEST_WAIT_SECONDS", 0.05),
        mock.patch.object(agent_tools, "MAX_TEST_WAIT_SECONDS", 1),
        mock.patch("shutil.which", lambda *a, **k: None),
        mock.patch("subprocess.run", _no_process if adb_path is None else _fake_run(_png_bytes())),
        mock.patch("subprocess.Popen", _no_process if adb_path is None else _FakeProc),
    ]
    # Every module that imported these by name finds the same fake; otherwise the snapshot would
    # depend on the adb server that happens to run on this computer.
    for attribute, real, fake in (("resolve_adb", adb_mod.resolve_adb, lambda: adb_path),
                                  ("preflight_adb_server", doctor_mod.preflight_adb_server, lambda *a, **k: None)):
        patches += [mock.patch.object(module, attribute, fake)
                    for module_name, module in sorted(sys.modules.items())
                    if module_name.startswith("adapt_adb") and getattr(module, attribute, None) is real]
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        try:
            yield
        finally:
            agent_tools.shutdown_test_runs()
            with agent_tools._LOCK:
                agent_tools._RUNS.clear()


def _result_shape(result: Any) -> dict[str, Any]:
    """The parts of a tool result an agent depends on: never values, only names."""
    kinds = [getattr(item, "type", "?") for item in result.content]
    shape: dict[str, Any] = {"isError": bool(result.is_error), "content": kinds}
    text = next((item.text for item in reversed(result.content) if getattr(item, "type", "") == "text"), None)
    try:
        payload = json.loads(text) if text is not None else None
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        shape["keys"] = sorted(payload)
        if "error" in payload:
            shape["error"] = payload["error"]
    return shape


def build_live_snapshot() -> dict[str, Any]:
    """The current API, as the snapshot stores it."""
    from adapt_adb.mcp import api_version
    from adapt_adb.mcp import resources as mcp_resources
    from adapt_adb.mcp.access import AccessPolicy
    from adapt_adb.mcp.server import dispatch_tool_call, get_mcp_tools

    tools: dict[str, Any] = {}
    advertised = get_mcp_tools(AccessPolicy())
    for tool in advertised:
        annotations = tool.annotations.model_dump(by_alias=True, exclude_none=True) if tool.annotations else {}
        annotations.pop("title", None)
        tools[tool.name] = {
            "inputSchema": api_version.strip_wording(tool.input_schema),
            "annotations": annotations,
            "results": {},
        }
    with tempfile.TemporaryDirectory(prefix="adapt-api-snapshot-") as tmp:
        for scenario in SCENARIOS:
            with _scenario(scenario, Path(tmp)):
                run_id = None
                for tool in advertised:
                    args = sample_arguments(tool.name, tool.input_schema)
                    if tool.name == "test_status" and run_id:
                        args["run_id"] = run_id  # the run `test_run` just started in this scenario
                    result = dispatch_tool_call(tool.name, args)
                    if tool.name == "test_run" and not result.is_error:
                        run_id = json.loads(result.content[-1].text).get("run_id")
                    tools[tool.name]["results"][scenario] = _result_shape(result)
    return {
        "api_version": api_version.API_VERSION,
        "meta_key": api_version.API_VERSION_META_KEY,
        "resources": sorted(item["uri"] for item in mcp_resources.resource_records()),
        "resource_templates": sorted(item["uri_template"] for item in mcp_resources.template_records()),
        "tools": dict(sorted(tools.items())),
    }


def dumps(snapshot: dict[str, Any]) -> str:
    return json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def load_stored() -> dict[str, Any] | None:
    if not SNAPSHOT_PATH.is_file():
        return None
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def review(stored: dict[str, Any] | None, live: dict[str, Any], changelog_text: str) -> tuple[list[str], str]:
    """Problems that block writing `live` over `stored`, and a readable summary of the change."""
    from adapt_adb.mcp import api_version

    problems: list[str] = []
    if stored is None:
        summary = "No stored snapshot: writing the first one."
        changes = api_version.Changes()
    else:
        changes = api_version.classify_changes(stored, live)
        summary = changes.render()
        problems += api_version.version_problems(str(stored.get("api_version")), live["api_version"], changes)
    if not api_version.changelog_has_version(changelog_text, live["api_version"]):
        problems.append(f"docs/mcp-changelog.md has no `## API {live['api_version']}` heading: describe the change there.")
    return problems, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="only report whether the snapshot is current")
    options = parser.parse_args(argv)

    live = build_live_snapshot()
    stored = load_stored()
    if stored == live:
        print(f"MCP API snapshot is current (API {live['api_version']}).")
        return 0
    changelog = CHANGELOG_PATH.read_text(encoding="utf-8") if CHANGELOG_PATH.is_file() else ""
    problems, summary = review(stored, live, changelog)
    print(summary)
    if options.check:
        print("The MCP API snapshot is out of date: run python scripts/update_mcp_api_snapshot.py")
        return 1
    if problems:
        print("\nRefused:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(SNAPSHOT_PATH, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(dumps(live))
    print(f"\nWrote {SNAPSHOT_PATH.name} (API {live['api_version']}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
