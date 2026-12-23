"""Smoke-test `adapt mcp` with the MCP Inspector CLI, a client ADAPT does not ship.

    python scripts/mcp_inspector_smoke.py
    python scripts/mcp_inspector_smoke.py --python .venv/Scripts/python.exe --npx npx

Each step starts `<python> -m adapt_adb mcp` under the pinned Inspector CLI over stdio and checks
the JSON the Inspector prints: tools/list, resources/list, resources/read, and tools/call of
`tool_catalog`, `help`, `list_devices` and a `tap` with missing arguments.

No phone is touched. The server runs with an environment in which ADAPT cannot find adb: PATH is
an empty folder, the home and LOCALAPPDATA folders are empty, ANDROID_HOME and ANDROID_SDK_ROOT
point at an empty SDK folder, and ADAPT_ADB / ADB_PATH are removed. Before anything runs, the
script asks ADAPT's own resolver (`adapt_adb.adb.resolve_adb`) under that environment and stops if
it still finds an adb. `list_devices` must then answer with the `no_adb` error result.

Needs Node.js (npx) and the package installed with the `mcp` extra. npx may download the pinned
Inspector into the npm cache; nothing is installed globally. Exit status 0 means every check passed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# Pinned: bump on purpose and re-run. 2.19.0 was the newest release on 2026-12-17.
INSPECTOR_VERSION = "2.19.0"
STEP_TIMEOUT_S = 240  # the first step may download the Inspector
# Variables that could point ADAPT at an adb; removed from the environment the server inherits.
ADB_VARS = ("ADAPT_ADB", "ADB_PATH", "ANDROID_HOME", "ANDROID_SDK_ROOT")


class SmokeError(AssertionError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeError(message)


def hidden_adb_overrides(scratch: Path) -> dict[str, str]:
    """Server environment values under which ADAPT's adb search finds nothing."""
    home = scratch / "home"
    empty_bin = scratch / "empty-bin"
    sdk = scratch / "empty-sdk"  # exists, but has no platform-tools folder
    for folder in (home, empty_bin, sdk):
        folder.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": str(empty_bin),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home),
        "ANDROID_HOME": str(sdk),
        "ANDROID_SDK_ROOT": str(sdk),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONUTF8": "1",
        "ADAPT_NO_BANNER": "1",
    }


def base_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() not in ADB_VARS}
    return env


def assert_adb_hidden(python: str, overrides: dict[str, str]) -> None:
    """Ask ADAPT's resolver, under the server's environment, whether it would find an adb."""
    env = {**base_environment(), **overrides}
    proc = subprocess.run(
        [python, "-c", "from adapt_adb.adb import resolve_adb; print(resolve_adb())"],
        capture_output=True, text=True, env=env, timeout=60, cwd=overrides["HOME"],
    )
    check(proc.returncode == 0, f"could not run the resolver: {proc.stderr.strip()}")
    found = proc.stdout.strip()
    check(found == "None", f"adb is still reachable ({found}); refusing to start the server")


def first_json(text: str) -> Any:
    """The first JSON value in the Inspector's output (it may print a status line after it)."""
    stripped = text.lstrip()
    check(bool(stripped), "the Inspector printed nothing on stdout")
    value, _ = json.JSONDecoder().raw_decode(stripped)
    return value


class Inspector:
    def __init__(self, npx: str, python: str, overrides: dict[str, str], cwd: Path) -> None:
        self.npx = npx
        self.python = python
        self.overrides = overrides
        self.cwd = cwd

    def run(self, method: str, *extra: str, expect_tool_error: bool = False) -> Any:
        argv = [self.npx, "-y", f"@modelcontextprotocol/inspector@{INSPECTOR_VERSION}", "--cli"]
        for key, value in self.overrides.items():
            argv += ["-e", f"{key}={value}"]
        argv += ["--method", method, *extra, "--", self.python, "-m", "adapt_adb", "mcp"]
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=base_environment(), cwd=self.cwd, timeout=STEP_TIMEOUT_S,
        )
        label = " ".join([method, *extra])
        if expect_tool_error:
            # The Inspector reports a result with isError: true through a non-zero exit status.
            check(proc.returncode != 0, f"{label}: expected an error result, exit status was 0")
        else:
            check(proc.returncode == 0, f"{label}: exit status {proc.returncode}\n{proc.stderr[-2000:]}")
        try:
            return first_json(proc.stdout)
        except ValueError as exc:
            raise SmokeError(f"{label}: stdout is not JSON ({exc}): {proc.stdout[:500]!r}") from exc


def tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    texts = [block["text"] for block in result.get("content", []) if block.get("type") == "text"]
    check(bool(texts), "tool result has no text content")
    return json.loads(texts[-1])


def run_smoke(npx: str, python: str) -> list[str]:
    from adapt_adb.mcp import resources as mcp_resources
    from adapt_adb.mcp import tools as mcp_tools

    expected_tools = {item["name"] for item in mcp_tools.TOOL_SCHEMAS}
    expected_uris = {item["uri"] for item in mcp_resources.resource_records()}
    report: list[str] = []
    with tempfile.TemporaryDirectory(prefix="adapt-inspector-") as tmp:
        scratch = Path(tmp)
        overrides = hidden_adb_overrides(scratch)
        assert_adb_hidden(python, overrides)
        report.append("adb hidden: ADAPT's resolver finds no adb in the server environment")
        inspector = Inspector(npx, python, overrides, scratch)

        listed = inspector.run("tools/list")
        names = [tool["name"] for tool in listed["tools"]]
        check(set(names) == expected_tools, f"tools/list differs: {sorted(set(names) ^ expected_tools)}")
        for tool in listed["tools"]:
            check(tool.get("inputSchema", {}).get("type") == "object", f"{tool['name']}: inputSchema is not an object")
            check(bool(tool.get("description")), f"{tool['name']}: no description")
        report.append(f"tools/list: {len(names)} tools, all expected names, every inputSchema an object")

        resources = inspector.run("resources/list")
        uris = {item["uri"] for item in resources["resources"]}
        check(uris == expected_uris, f"resources/list differs: {sorted(uris ^ expected_uris)}")
        report.append(f"resources/list: {len(uris)} adapt:// resources")

        primer = inspector.run("resources/read", "--uri", "adapt://primer")
        contents = primer["contents"]
        check(len(contents) == 1 and contents[0]["uri"] == "adapt://primer", "resources/read: wrong contents")
        check("ADAPT" in contents[0].get("text", ""), "resources/read: primer text is empty")
        report.append(f"resources/read adapt://primer: {len(contents[0]['text'])} characters of text")

        catalog = inspector.run("tools/call", "--tool-name", "tool_catalog")
        check(catalog.get("isError") is False, "tool_catalog returned an error result")
        check(isinstance(tool_payload(catalog), dict), "tool_catalog payload is not an object")
        report.append("tools/call tool_catalog: ok result with a JSON payload")

        help_result = inspector.run("tools/call", "--tool-name", "help", "--tool-arg", "topic=safety")
        check(help_result.get("isError") is False, "help returned an error result")
        report.append("tools/call help topic=safety: ok result")

        devices = inspector.run("tools/call", "--tool-name", "list_devices", expect_tool_error=True)
        check(devices.get("isError") is True, "list_devices without adb: isError is not true")
        payload = tool_payload(devices)
        check(payload.get("error") == "no_adb", f"list_devices without adb: error is {payload.get('error')!r}")
        check(isinstance(payload.get("failure"), dict), "list_devices without adb: no failure object")
        report.append("tools/call list_devices: isError result, error no_adb, failure object present")

        tap = inspector.run("tools/call", "--tool-name", "tap", expect_tool_error=True)
        check(tap.get("isError") is True, "tap without arguments: isError is not true")
        check(tool_payload(tap).get("error") == "invalid_params", "tap without arguments: not invalid_params")
        report.append("tools/call tap (no arguments): isError result, error invalid_params")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--python", default=sys.executable, help="Python that runs `-m adapt_adb mcp`")
    parser.add_argument("--npx", default=None, help="npx executable (default: found on PATH)")
    args = parser.parse_args(argv)
    npx = args.npx or shutil.which("npx")
    if not npx:
        print("FAIL: npx not found; install Node.js or pass --npx", file=sys.stderr)
        return 2
    python = str(Path(args.python).resolve())
    print(f"MCP Inspector {INSPECTOR_VERSION} against {python} -m adapt_adb mcp")
    try:
        for line in run_smoke(npx, python):
            print(f"ok   {line}")
    except (SmokeError, subprocess.TimeoutExpired, KeyError, TypeError, ValueError) as exc:
        print(f"FAIL {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
