"""Round trips through the official MCP Python SDK client, in memory and over real stdio.

These pin the protocol behaviour a client sees from ADAPT for the SDK range in `pyproject.toml`
(`mcp>=2.3,<3`); CI runs this file on the lowest and the newest allowed SDK release.

Offline: adb is hidden (empty PATH, empty home and SDK folders, no ADAPT_ADB / ADB_PATH), and the
in-memory tests also fail on any subprocess call, so no phone or adb server is ever contacted.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

pytest.importorskip("mcp")

from mcp import Client, MCPError, StdioServerParameters  # noqa: E402
import mcp.types as types  # noqa: E402

from adapt_adb.mcp import resources as mcp_resources  # noqa: E402
from adapt_adb.mcp import tools as mcp_tools  # noqa: E402
from adapt_adb.mcp.server import create_server  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TOOLS = {item["name"] for item in mcp_tools.TOOL_SCHEMAS}
EXPECTED_URIS = {item["uri"] for item in mcp_resources.resource_records()}


def _hidden_adb_env(tmp_path: Path) -> dict[str, str]:
    """Environment values under which ADAPT's adb search (`adapt_adb.adb`) finds nothing."""
    home, empty_bin, sdk = tmp_path / "home", tmp_path / "bin", tmp_path / "sdk"
    for folder in (home, empty_bin, sdk):
        folder.mkdir()
    return {
        "PATH": str(empty_bin), "HOME": str(home), "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home), "ANDROID_HOME": str(sdk), "ANDROID_SDK_ROOT": str(sdk),
    }


@pytest.fixture
def no_adb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Hide adb and record (and refuse) any subprocess the server tries to start."""
    for key, value in _hidden_adb_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    for key in ("ADAPT_ADB", "ADB_PATH"):
        monkeypatch.delenv(key, raising=False)
    from adapt_adb.adb import resolve_adb

    assert resolve_adb() is None
    platform.uname()  # Python itself starts a process for this once, and then remembers the answer
    started: list[Any] = []

    def refuse(argv: Any, *args: Any, **kwargs: Any) -> Any:
        started.append(argv)
        raise OSError("subprocess refused by test_mcp_sdk_compat")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    return started


def _payload(result: Any) -> dict[str, Any]:
    texts = [block.text for block in result.content if block.type == "text"]
    assert texts, result
    return json.loads(texts[-1])


def test_in_memory_round_trip(no_adb: list[Any]) -> None:
    async def exercise() -> None:
        async with Client(create_server()) as client:
            # initialize
            assert client.server_info.name == "adapt"
            assert client.server_info.version
            assert client.protocol_version
            caps = client.server_capabilities
            assert caps.tools is not None and caps.resources is not None
            assert caps.prompts is None  # ADAPT offers no prompts
            assert "list_devices" in (client.instructions or "")

            # tools/list
            listed = await client.list_tools()
            assert {tool.name for tool in listed.tools} == EXPECTED_TOOLS
            assert listed.next_cursor is None
            for tool in listed.tools:
                assert tool.input_schema["type"] == "object"
                assert tool.annotations is not None and tool.annotations.title

            # resources/list, resources/templates/list, resources/read
            resources = await client.list_resources()
            assert {str(item.uri) for item in resources.resources} == EXPECTED_URIS
            templates = await client.list_resource_templates()
            assert all(t.uri_template.startswith("adapt://") for t in templates.resource_templates)
            read = await client.read_resource("adapt://safety")
            assert len(read.contents) == 1
            content = read.contents[0]
            assert str(content.uri) == "adapt://safety" and content.mime_type == "text/markdown"
            assert content.text.strip()

            # An unknown resource is a protocol error (resources have no isError result).
            with pytest.raises(MCPError) as unknown:
                await client.read_resource("adapt://no-such-guide")
            assert unknown.value.code == types.INVALID_PARAMS

            # tools/call: an offline tool succeeds.
            catalog = await client.call_tool("tool_catalog", {})
            assert catalog.is_error is False
            assert isinstance(_payload(catalog), dict)

            # tools/call: a device tool without adb is an error *result*, not a protocol error.
            devices = await client.call_tool("list_devices", {})
            assert devices.is_error is True
            payload = _payload(devices)
            assert payload["error"] == "no_adb"
            assert payload["failure"]["id"] == "adb.not_found"
            assert payload["failure"]["ask_user"]

            # Bad arguments and unknown tools are error results too.
            bad = await client.call_tool("tap", {"x": "not a number"})
            assert bad.is_error is True and _payload(bad)["error"] == "invalid_params"
            unknown_tool = await client.call_tool("no_such_tool", {})
            assert unknown_tool.is_error is True and _payload(unknown_tool)["error"] == "unknown_tool"

            # prompts/list is not offered: the client gets "method not found".
            with pytest.raises(MCPError) as prompts:
                await client.list_prompts()
            assert prompts.value.code == types.METHOD_NOT_FOUND

    anyio.run(exercise)
    assert no_adb == [], "the server tried to start a process"


def test_error_result_wire_shape(no_adb: list[Any]) -> None:
    """What a strict client parses: `isError: true` and text content holding JSON."""
    async def exercise() -> None:
        async with Client(create_server()) as client:
            result = await client.call_tool("list_devices", {})
            wire = result.model_dump(by_alias=True, exclude_none=True, mode="json")
            assert wire["isError"] is True
            assert wire["content"][0]["type"] == "text"
            json.loads(wire["content"][0]["text"])

    anyio.run(exercise)
    assert no_adb == []


def test_stdio_round_trip(tmp_path: Path) -> None:
    """`python -m adapt_adb mcp` as a client really starts it: stdio, initialize, list, call."""
    env = _hidden_adb_env(tmp_path)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONUTF8"] = "1"
    probe = subprocess.run(
        [sys.executable, "-c", "from adapt_adb.adb import resolve_adb; print(resolve_adb())"],
        env={k: v for k, v in {**os.environ, **env}.items() if k not in ("ADAPT_ADB", "ADB_PATH")},
        capture_output=True, text=True, timeout=60,
    )
    assert probe.stdout.strip() == "None", "adb is still reachable; not starting the server"
    # The SDK's stdio client passes only a minimal default environment plus `env`, so
    # ADAPT_ADB / ADB_PATH from this process never reach the server.
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "adapt_adb", "mcp"], env=env, cwd=str(tmp_path),
    )

    async def exercise() -> None:
        with anyio.fail_after(60):
            async with Client(params) as client:
                assert client.server_info.name == "adapt"
                listed = await client.list_tools()
                assert {tool.name for tool in listed.tools} == EXPECTED_TOOLS
                read = await client.read_resource("adapt://primer")
                assert "ADAPT" in read.contents[0].text
                devices = await client.call_tool("list_devices", {})
                assert devices.is_error is True
                assert _payload(devices)["error"] == "no_adb"

    anyio.run(exercise)
