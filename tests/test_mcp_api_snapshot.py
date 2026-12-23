"""The MCP tool interface as a versioned public API (offline).

The guard: the live interface must equal `tests/snapshots/mcp_api.json`, the snapshot's
`api_version` must equal `API_VERSION`, and `docs/mcp-changelog.md` must have a heading for it.
A schema or result-shape change therefore cannot pass without a new snapshot, which
`scripts/update_mcp_api_snapshot.py` writes only with the right version bump and a changelog entry.
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

import anyio
import pytest

pytest.importorskip("mcp")

from adapt_adb.mcp import api_version
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.mcp.access import AccessPolicy
from adapt_adb.mcp.api_version import API_VERSION, API_VERSION_META_KEY, classify_changes, version_problems
from adapt_adb.mcp.server import create_server, dispatch_tool_call

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("update_mcp_api_snapshot", ROOT / "scripts" / "update_mcp_api_snapshot.py")
snapshot_script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(snapshot_script)

UPDATE_HINT = (
    "The MCP tool interface no longer matches tests/snapshots/mcp_api.json. If the change is intended, "
    "bump API_VERSION in src/adapt_adb/mcp/api_version.py (MINOR for additive, MAJOR for breaking), add "
    "a `## API <version>` section to docs/mcp-changelog.md, then run "
    "`python scripts/update_mcp_api_snapshot.py`."
)


@pytest.fixture(scope="module")
def stored() -> dict[str, Any]:
    return json.loads((ROOT / "tests" / "snapshots" / "mcp_api.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def live() -> dict[str, Any]:
    return snapshot_script.build_live_snapshot()


# --- the guard ---------------------------------------------------------------------------------


def test_live_interface_matches_the_snapshot(stored, live):
    if live != stored:
        changes = classify_changes(stored, live)
        pytest.fail(f"{UPDATE_HINT}\n\n{changes.render()}", pytrace=False)


def test_snapshot_version_is_the_current_api_version(stored):
    assert stored["api_version"] == API_VERSION, UPDATE_HINT
    assert stored["meta_key"] == API_VERSION_META_KEY


def test_changelog_has_a_heading_for_the_current_api_version():
    text = (ROOT / "docs" / "mcp-changelog.md").read_text(encoding="utf-8")
    assert api_version.changelog_has_version(text, API_VERSION), f"docs/mcp-changelog.md needs `## API {API_VERSION}`"
    assert "Deprecation rule" in text and "Deprecated:" in text


def test_snapshot_is_deterministic_and_holds_no_host_or_device_values(stored, live):
    text = snapshot_script.dumps(live)
    assert text == snapshot_script.dumps(snapshot_script.build_live_snapshot())
    assert list(stored["tools"]) == sorted(stored["tools"])
    for needle in ("/mock/adb", "physical-123", "Example", "C:\\", "/home/", "/Users/", "\"description\":"):
        assert needle not in text, needle
    assert stored["resources"] and all(uri.startswith("adapt://") for uri in stored["resources"])
    assert set(stored["tools"]) == {s["name"] for s in mcp_tools.TOOL_SCHEMAS}


def test_snapshot_records_representative_results_for_every_tool(stored):
    for name, record in stored["tools"].items():
        assert set(record["results"]) == set(snapshot_script.SCENARIOS), name
        for shape in record["results"].values():
            assert shape["keys"], name
            assert ("error" in shape) == shape["isError"], name
    # Most tools succeed against the fake device, so their success shape is recorded.
    successes = [n for n, r in stored["tools"].items() if not r["results"]["one_device"]["isError"]]
    assert len(successes) >= 30
    assert stored["tools"]["screenshot"]["results"]["one_device"]["content"] == ["image", "text"]


def test_script_check_mode_reports_a_current_snapshot(capsys):
    assert snapshot_script.main(["--check"]) == 0
    assert "current" in capsys.readouterr().out


# --- the guard catches changes, and the script classifies them ----------------------------------


def _next_versions(version: str) -> tuple[str, str]:
    """The next MINOR and the next MAJOR version after `version`."""
    major, minor = (int(part) for part in version.split("."))
    return f"{major}.{minor + 1}", f"{major + 1}.0"


def _with_schema_change(monkeypatch, tool: str, change) -> None:
    schemas = copy.deepcopy(mcp_tools.TOOL_SCHEMAS)
    change(next(s for s in schemas if s["name"] == tool)["inputSchema"])
    monkeypatch.setattr(mcp_tools, "TOOL_SCHEMAS", schemas)


def test_a_new_optional_argument_fails_the_guard_and_needs_a_minor_bump(monkeypatch, stored):
    _with_schema_change(monkeypatch, "tap", lambda s: s["properties"].update(pressure={"type": "integer", "minimum": 0}))
    live = snapshot_script.build_live_snapshot()
    assert live != stored
    changes = classify_changes(stored, live)
    assert changes.needed_bump == "minor" and changes.additive == ["tap: optional argument `pressure` added"]
    minor, major = _next_versions(stored["api_version"])
    problems = version_problems(stored["api_version"], API_VERSION, changes)
    assert problems and "MINOR" in problems[0] and minor in problems[0]
    assert version_problems(stored["api_version"], minor, changes) == []
    assert version_problems(stored["api_version"], major, changes) == []


def test_a_removed_argument_needs_a_major_bump(monkeypatch, stored):
    _with_schema_change(monkeypatch, "swipe", lambda s: s["properties"].pop("duration_ms"))
    changes = classify_changes(stored, snapshot_script.build_live_snapshot())
    assert changes.needed_bump == "major" and "swipe: argument `duration_ms` removed" in changes.breaking
    minor, major = _next_versions(stored["api_version"])
    assert "MAJOR" in version_problems(stored["api_version"], API_VERSION, changes)[0]
    assert "breaking" in version_problems(stored["api_version"], minor, changes)[0]
    assert version_problems(stored["api_version"], major, changes) == []


def test_the_script_refuses_without_a_bump_or_changelog(monkeypatch, stored, tmp_path, capsys):
    _with_schema_change(monkeypatch, "tap", lambda s: s["properties"].update(pressure={"type": "integer"}))
    target = tmp_path / "mcp_api.json"
    target.write_text(snapshot_script.dumps(stored), encoding="utf-8")
    monkeypatch.setattr(snapshot_script, "SNAPSHOT_PATH", target)
    assert snapshot_script.main([]) == 1
    out = capsys.readouterr().out
    assert "Additive (needs a MINOR bump)" in out and "Refused" in out and f"still {API_VERSION}" in out
    assert json.loads(target.read_text(encoding="utf-8")) == stored  # not overwritten

    # Bumped, but no changelog heading: still refused.
    minor, _ = _next_versions(stored["api_version"])
    monkeypatch.setattr(api_version, "API_VERSION", minor)
    monkeypatch.setattr(snapshot_script, "CHANGELOG_PATH", tmp_path / "missing.md")
    assert snapshot_script.main([]) == 1
    assert f"## API {minor}" in capsys.readouterr().out

    # Bumped and described: written.
    changelog = tmp_path / "mcp-changelog.md"
    changelog.write_text(f"# Changelog\n\n## API {minor}\n\n- `tap`: `pressure`.\n", encoding="utf-8")
    monkeypatch.setattr(snapshot_script, "CHANGELOG_PATH", changelog)
    assert snapshot_script.main([]) == 0
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["api_version"] == minor and "pressure" in written["tools"]["tap"]["inputSchema"]["properties"]


# --- classification rules ----------------------------------------------------------------------


def _base() -> dict[str, Any]:
    return {
        "api_version": "1.0", "meta_key": API_VERSION_META_KEY, "resources": ["adapt://primer"], "resource_templates": [],
        "tools": {"t": {
            "inputSchema": {"type": "object", "properties": {"a": {"type": "string", "maxLength": 10, "enum": ["x", "y"]},
                                                            "n": {"type": "integer", "minimum": 0, "maximum": 5}},
                            "required": ["a"], "additionalProperties": False},
            "annotations": {"readOnlyHint": True},
            "results": {"one_device": {"isError": False, "content": ["text"], "keys": ["ok", "value"]}},
        }},
    }


def _classify(change) -> api_version.Changes:
    new = _base()
    change(new)
    return classify_changes(_base(), new)


@pytest.mark.parametrize("change", [
    lambda s: s["tools"].update(u=copy.deepcopy(s["tools"]["t"])),                               # new tool
    lambda s: s["tools"]["t"]["inputSchema"]["properties"].update(b={"type": "boolean"}),        # optional argument
    lambda s: s["tools"]["t"]["results"]["one_device"]["keys"].append("extra"),                  # result field
    lambda s: s["resources"].append("adapt://new"),                                              # resource
    lambda s: s["tools"]["t"]["inputSchema"]["properties"]["a"]["enum"].append("z"),             # enum value
    lambda s: s["tools"]["t"]["inputSchema"]["properties"]["n"].update(maximum=9),               # looser limit
    lambda s: s["tools"]["t"]["inputSchema"].update(required=[]),                                # no longer required
    lambda s: s["tools"]["t"]["annotations"].update(openWorldHint=False),                        # new hint
], ids=["tool", "argument", "result-field", "resource", "enum-value", "looser-limit", "unrequired", "hint"])
def test_additive_changes_need_a_minor_bump(change):
    changes = _classify(change)
    assert changes.needed_bump == "minor" and not changes.breaking, changes.render()


@pytest.mark.parametrize("change", [
    lambda s: s["tools"].pop("t"),                                                               # removed tool
    lambda s: s["tools"].update(t2=s["tools"].pop("t")),                                         # renamed tool
    lambda s: s["tools"]["t"]["inputSchema"]["properties"].pop("n"),                             # removed argument
    lambda s: s["tools"]["t"]["inputSchema"]["properties"]["n"].update(type="string"),           # changed type
    lambda s: s["tools"]["t"]["inputSchema"].update(required=["a", "n"]),                        # newly required
    lambda s: (s["tools"]["t"]["inputSchema"]["properties"].update(b={"type": "string"}),
               s["tools"]["t"]["inputSchema"].update(required=["a", "b"])),                      # new required argument
    lambda s: s["tools"]["t"]["inputSchema"]["properties"]["a"]["enum"].remove("y"),             # enum value removed
    lambda s: s["tools"]["t"]["inputSchema"]["properties"]["a"].update(maxLength=5),             # tighter limit
    lambda s: s["tools"]["t"]["results"]["one_device"]["keys"].remove("value"),                  # removed result field
    lambda s: s["tools"]["t"]["results"]["one_device"].update(isError=True, error="x"),          # result became an error
    lambda s: s["tools"]["t"]["annotations"].update(readOnlyHint=False),                         # changed hint
    lambda s: s["resources"].clear(),                                                            # removed resource
    lambda s: s.update(meta_key="other/api_version"),                                            # moved version key
], ids=["tool-removed", "tool-renamed", "argument-removed", "type", "newly-required", "new-required-argument",
        "enum-value-removed", "tighter-limit", "result-field-removed", "now-error", "hint", "resource", "meta-key"])
def test_breaking_changes_need_a_major_bump(change):
    changes = _classify(change)
    assert changes.needed_bump == "major" and changes.breaking, changes.render()
    assert version_problems("1.0", "1.1", changes) and version_problems("1.0", "1.0", changes)
    assert version_problems("1.0", "2.0", changes) == []


def test_descriptions_are_not_part_of_the_interface():
    schema = {"type": "object", "description": "x", "properties": {"description": {"type": "string", "description": "y"}}}
    assert api_version.strip_wording(schema) == {"type": "object", "properties": {"description": {"type": "string"}}}
    assert not _classify(lambda s: None)


def test_version_rules():
    none = api_version.Changes()
    assert version_problems("1.0", "1.0", none) == []
    assert version_problems("1.2", "1.1", none)  # never backwards
    assert version_problems("1.0", "1", none) and version_problems("1.0", "01.0", none)
    assert api_version.parse_version("12.3") == (12, 3) and api_version.parse_version("1.0.0") is None
    assert api_version.changelog_has_version("## API 1.0\n", "1.0")
    assert not api_version.changelog_has_version("## API 1.01\n", "1.0")
    assert not api_version.changelog_has_version("### API 1.0\n", "1.0")


# --- the version in every result -------------------------------------------------------------------


def _assert_meta(result: Any, label: str) -> None:
    assert result.meta == {API_VERSION_META_KEY: API_VERSION}, label
    dumped = result.model_dump(by_alias=True, exclude_none=True)
    assert dumped["_meta"][API_VERSION_META_KEY] == API_VERSION, label
    for item in result.content:
        if getattr(item, "type", "") == "text":
            assert API_VERSION_META_KEY not in item.text, label  # never in the payload agents parse


def test_meta_key_follows_the_mcp_naming_rule():
    # Prefix: dot-separated labels (letter first, letter or digit last), then `/`; the second label
    # must not be `modelcontextprotocol` or `mcp`. Name: alphanumeric at both ends; `-`, `_`, `.` inside.
    import re

    prefix, _, name = API_VERSION_META_KEY.rpartition("/")
    labels = prefix.split(".")
    assert all(re.fullmatch(r"[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label) for label in labels)
    assert len(labels) < 2 or labels[1] not in {"modelcontextprotocol", "mcp"}
    assert re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name)


@pytest.mark.parametrize("scenario", snapshot_script.SCENARIOS)
def test_every_tool_result_carries_the_api_version_in_meta(scenario, tmp_path):
    with snapshot_script._scenario(scenario, tmp_path):
        for schema in mcp_tools.TOOL_SCHEMAS:
            name = schema["name"]
            result = dispatch_tool_call(name, snapshot_script.sample_arguments(name, schema["inputSchema"]))
            _assert_meta(result, f"{scenario}: {name}")


def test_refusals_and_policy_errors_carry_the_api_version_too():
    _assert_meta(dispatch_tool_call("no_such_tool", {}), "unknown tool")
    _assert_meta(dispatch_tool_call("tap", {"x": "nope"}), "invalid params")
    _assert_meta(dispatch_tool_call("tap", {"x": 1, "y": 2, "device": "SERIAL"}, policy=AccessPolicy(read_only=True)), "read-only")
    _assert_meta(dispatch_tool_call("device_info", {"device": "OTHER"}, policy=AccessPolicy(allowed_devices=("SERIAL",))), "denied")


def test_meta_reaches_the_client_over_the_sdk(tmp_path):
    from mcp import Client

    async def exercise() -> None:
        async with Client(create_server()) as client:
            assert API_VERSION in (client.instructions or "")
            ok = await client.call_tool("android_versions", {})
            refused = await client.call_tool("tap", {"x": -1, "y": 0})
            for result in (ok, refused):
                assert result.meta and result.meta.get(API_VERSION_META_KEY) == API_VERSION

    anyio.run(exercise)
