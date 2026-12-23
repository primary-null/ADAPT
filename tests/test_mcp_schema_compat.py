"""Tool schemas stay inside the JSON Schema subset that strict MCP clients and model APIs accept.

Offline: reads `get_mcp_tools()` for several session policies and the raw `TOOL_SCHEMAS`.

Where each rule comes from (checked 2026-12-17):
- [OPENAI] OpenAI function calling / Structured Outputs ("Supported schemas"): root must be an
  object and not `anyOf`; `allOf`, `not`, `if`/`then`/`else`, `dependentRequired`,
  `dependentSchemas` unsupported; strict mode needs `additionalProperties: false` on every object
  and every property in `required`. Function names `^[a-zA-Z0-9_-]{1,64}$`; a function
  description longer than 1024 characters, more than 128 tools, or an array without `items` is
  refused by the API. Codex CLI and the OpenAI Agents SDK forward MCP tools to this API.
- [ANTHROPIC] Claude Messages API (Claude Desktop, Claude Code): `input_schema` must be a JSON
  Schema with `type: object`; tool names `^[a-zA-Z0-9_-]{1,64}$`. Claude Code exposes a tool as
  `mcp__<server>__<tool>`, which must still fit the name limit.
- [GEMINI] Gemini `FunctionDeclaration`: name of letters, digits, `_ : . -`; `parameters` is an
  OpenAPI 3.0 Schema subset: type (one value), format, title, description, nullable, enum (strings,
  STRING type only), items, min/maxItems, properties, required, min/maxProperties, minimum,
  maximum, min/maxLength, pattern, example, anyOf, propertyOrdering, default. No `$ref`, no
  `additionalProperties` (clients such as Gemini CLI send MCP schemas as `parametersJsonSchema`,
  which takes full JSON Schema, or strip it). Top-level parameters must be `type: object`.
- [VSCODE] VS Code / GitHub Copilot agent mode: validates input schemas with a JSON Schema
  validator, prefixes tool names (`mcp_<server>_<tool>`), sends at most 128 tools per request,
  and forwards schemas to OpenAI, Anthropic and Gemini models, so the rules above apply.
- [CURSOR] Cursor: historically sent only the first 40 MCP tools (all servers combined) to the
  agent; prefixes tool names with the server name.
- [JS] VS Code, Cursor, Claude Desktop and MCP Inspector are Node/Electron programs: JSON numbers
  become IEEE doubles, so integers outside +-(2**53 - 1) do not survive a parse and re-serialize
  (RFC 8259 section 6 calls such numbers non-interoperable).
- [MCP] MCP spec 2025-11-25: `inputSchema` is a JSON Schema object with `type: "object"`; the
  default dialect is 2020-12. Many clients still validate with draft-07 (ajv), so both are checked.

A rule a schema breaks today is listed in KNOWN_PROBLEMS and checked by an `xfail(strict=True)`
test, which starts failing (XPASS) once the server is fixed: then delete the entry.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterator

import pytest

pytest.importorskip("mcp")

from adapt_adb.mcp import resources as mcp_resources  # noqa: E402
from adapt_adb.mcp import tools as mcp_tools  # noqa: E402
from adapt_adb.mcp.access import AccessPolicy  # noqa: E402
from adapt_adb.mcp.server import get_mcp_tools  # noqa: E402

POLICIES = {
    "default": AccessPolicy(),
    "read_only": AccessPolicy(read_only=True),
    "restricted": AccessPolicy(allowed_devices=("SERIAL_A", "192.0.2.10:5555")),
    "single_device": AccessPolicy(allowed_devices=("SERIAL_A",)),
}

# [OPENAI][ANTHROPIC] tool and function names.
NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
# [GEMINI] must start with a letter or underscore (a leading digit is refused).
GEMINI_NAME_START_RE = re.compile(r"^[A-Za-z_]")
# [ANTHROPIC][VSCODE][CURSOR] room left for a client's server prefix: `mcp__adapt__` is 12
# characters; 24 leaves room for a server registered under a longer name.
PREFIX_BUDGET = 24
# [OPENAI] function description limit; [CURSOR] tool count; [OPENAI][VSCODE] tools per request.
MAX_DESCRIPTION = 1024
CURSOR_TOOL_LIMIT = 40
MAX_TOOLS_PER_REQUEST = 128
# [JS] largest integer a double holds exactly.
MAX_SAFE_INTEGER = 2**53 - 1

JSON_TYPES = {"string", "integer", "number", "boolean", "array", "object"}
# Keywords every client above accepts (Gemini's OpenAPI subset plus `additionalProperties`).
ALLOWED_KEYWORDS = {
    "type", "description", "title", "properties", "required", "additionalProperties",
    "enum", "items", "minimum", "maximum", "minLength", "maxLength", "pattern", "default",
    "minItems", "maxItems",
}
# Named because a client refuses or mistranslates them; any keyword outside ALLOWED fails anyway.
FORBIDDEN_KEYWORDS = {
    "$ref", "$defs", "definitions", "$id", "$anchor", "$dynamicRef",  # [GEMINI] no references
    "oneOf", "anyOf", "allOf", "not", "if", "then", "else",  # [OPENAI][GEMINI] composition
    "dependentRequired", "dependentSchemas", "patternProperties", "unevaluatedProperties",
    "propertyNames", "const", "contains", "prefixItems", "uniqueItems", "format",
}
# [OPENAI][GEMINI][JS] regex syntax that ECMA-262 (and RE2-style engines) do not share with Python.
NON_PORTABLE_REGEX = re.compile(r"\(\?P|\(\?<[=!]|\(\?[aiLmsux]|\\A|\\Z|\\z|\*\+|\+\+|\?\+|\(\?>")

# (rule, tool, field) -> why it fails and what would fix it.
KNOWN_PROBLEMS: dict[tuple[str, str, str], str] = {}


def advertised() -> Iterator[tuple[str, dict[str, Any]]]:
    """(policy id, tool as the client receives it) for every policy."""
    for policy_id, policy in POLICIES.items():
        for tool in get_mcp_tools(policy):
            yield policy_id, tool.model_dump(by_alias=True, exclude_none=True, mode="json")


def walk(schema: dict[str, Any], path: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every (sub)schema with a readable path, root first."""
    yield path, schema
    for name, sub in (schema.get("properties") or {}).items():
        yield from walk(sub, f"{path}.{name}")
    if isinstance(schema.get("items"), dict):
        yield from walk(schema["items"], f"{path}[]")


def field_of(path: str) -> str:
    """The top-level property a path belongs to ('' for the root)."""
    parts = path.split(".", 1)
    return parts[1].split(".", 1)[0].rstrip("[]") if len(parts) > 1 else ""


def _value_matches(value: Any, type_name: str) -> bool:
    return {
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
    }.get(type_name, False)


def _value_fits(value: Any, schema: dict[str, Any]) -> list[str]:
    """Why `value` breaks `schema`'s own bounds (type, enum, ranges, lengths, pattern)."""
    problems = []
    if not _value_matches(value, schema.get("type", "")):
        problems.append(f"{value!r} is not {schema.get('type')}")
        return problems
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{value!r} is not in enum")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{value!r} < minimum")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{value!r} > maximum")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            problems.append(f"{value!r} breaks min/maxLength")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            problems.append(f"{value!r} does not match pattern")
    return problems


# --- Rules. Each returns a list of (field, message); field '' is the tool itself. ---

def rule_name(tool: dict[str, Any]) -> list[tuple[str, str]]:
    name = tool["name"]
    out = []
    if not NAME_RE.match(name):
        out.append(("", f"name {name!r} breaks ^[a-zA-Z0-9_-]{{1,64}}$ [OPENAI][ANTHROPIC]"))
    if not GEMINI_NAME_START_RE.match(name):
        out.append(("", "name must start with a letter or underscore [GEMINI]"))
    if len(name) + PREFIX_BUDGET > 64:
        out.append(("", f"name is {len(name)} chars; with a client prefix it exceeds 64 [VSCODE][CURSOR]"))
    return out


def rule_description(tool: dict[str, Any]) -> list[tuple[str, str]]:
    text = tool.get("description") or ""
    if not text.strip():
        return [("", "no description")]
    if len(text) > MAX_DESCRIPTION:
        return [("", f"description is {len(text)} chars (> {MAX_DESCRIPTION}) [OPENAI]")]
    return []


def rule_root_object(tool: dict[str, Any]) -> list[tuple[str, str]]:
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        return [("", "inputSchema missing")]
    out = []
    if schema.get("type") != "object":
        out.append(("", "inputSchema.type is not 'object' [MCP][ANTHROPIC][GEMINI][OPENAI]"))
    if not isinstance(schema.get("properties"), dict):
        out.append(("", "inputSchema has no properties object (send {} when empty) [OPENAI]"))
    for key in ("oneOf", "anyOf", "allOf", "not", "enum"):
        if key in schema:
            out.append(("", f"top-level {key} [OPENAI][GEMINI]"))
    return out


def rule_keywords(tool: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        for key in sub:
            if key in FORBIDDEN_KEYWORDS:
                out.append((field_of(path), f"{path}: forbidden keyword {key!r}"))
            elif key not in ALLOWED_KEYWORDS:
                out.append((field_of(path), f"{path}: keyword {key!r} outside the common subset"))
    return out


def rule_types(tool: dict[str, Any]) -> list[tuple[str, str]]:
    """Every (sub)schema names exactly one JSON type; arrays say what their items are."""
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        type_name = sub.get("type")
        if not isinstance(type_name, str) or type_name not in JSON_TYPES:
            # [GEMINI] one type per schema (no type lists); [VSCODE] untyped properties are dropped.
            out.append((field_of(path), f"{path}: type is {type_name!r}, not one JSON type"))
        if type_name == "array" and not (isinstance(sub.get("items"), dict) and sub["items"].get("type")):
            out.append((field_of(path), f"{path}: array without typed items [OPENAI][VSCODE]"))
        if type_name == "object" and path != "inputSchema":
            if not isinstance(sub.get("properties"), dict) or sub.get("additionalProperties") is not False:
                out.append((field_of(path), f"{path}: nested object not closed [OPENAI]"))
    return out


def rule_required(tool: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        required = sub.get("required")
        if required is None:
            continue
        properties = sub.get("properties") or {}
        if not isinstance(required, list) or len(set(required)) != len(required):
            out.append((field_of(path), f"{path}: required is not a list of unique names"))
            continue
        for name in required:
            if name not in properties:
                out.append((name, f"{path}: required {name!r} is not a property [OPENAI][GEMINI]"))
    return out


def rule_property_names(tool: dict[str, Any]) -> list[tuple[str, str]]:
    # [OPENAI][ANTHROPIC] property keys are plain identifiers.
    return [
        (name, f"property name {name!r} is not ^[a-zA-Z0-9_.-]{{1,64}}$")
        for name in tool["inputSchema"].get("properties", {})
        if not re.match(r"^[a-zA-Z0-9_.-]{1,64}$", name)
    ]


def rule_enums(tool: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        if "enum" not in sub:
            continue
        values = sub["enum"]
        if not isinstance(values, list) or not values or len(set(map(json.dumps, values))) != len(values):
            out.append((field_of(path), f"{path}: enum is not a non-empty list of unique values"))
            continue
        if sub.get("type") != "string":
            out.append((field_of(path), f"{path}: enum on a {sub.get('type')} (Gemini: STRING only) [GEMINI]"))
        bounds = {k: v for k, v in sub.items() if k != "enum"}
        for value in values:
            for problem in _value_fits(value, bounds):
                out.append((field_of(path), f"{path}: enum value {problem}"))
    return out


def rule_defaults(tool: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        if "default" in sub:
            for problem in _value_fits(sub["default"], sub):
                out.append((field_of(path), f"{path}: default {problem}"))
    return out


def rule_ranges(tool: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        field = field_of(path)
        for low, high in (("minimum", "maximum"), ("minLength", "maxLength"), ("minItems", "maxItems")):
            if low in sub and high in sub and sub[low] > sub[high]:
                out.append((field, f"{path}: {low} > {high}"))
        for key in ("minLength", "maxLength", "minItems", "maxItems"):
            if key in sub and not (isinstance(sub[key], int) and not isinstance(sub[key], bool) and sub[key] >= 0):
                out.append((field, f"{path}: {key} is not a non-negative integer"))
        for key in ("minimum", "maximum"):
            if key in sub:
                if sub.get("type") not in {"integer", "number"}:
                    out.append((field, f"{path}: {key} on a {sub.get('type')}"))
                elif sub.get("type") == "integer" and not isinstance(sub[key], int):
                    out.append((field, f"{path}: {key} is not an integer"))
        for key in ("minLength", "maxLength", "pattern"):
            if key in sub and sub.get("type") != "string":
                out.append((field, f"{path}: {key} on a {sub.get('type')}"))
    return out


def rule_safe_integer_bounds(tool: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        for key in ("minimum", "maximum", "default", "maxLength", "maxItems"):
            value = sub.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and abs(value) > MAX_SAFE_INTEGER:
                out.append((field_of(path), f"{path}: {key} {value} is outside +-(2**53 - 1) [JS]"))
    return out


def rule_patterns(tool: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for path, sub in walk(tool["inputSchema"], "inputSchema"):
        pattern = sub.get("pattern")
        if pattern is None:
            continue
        try:
            re.compile(pattern)
        except re.error as exc:
            out.append((field_of(path), f"{path}: pattern does not compile: {exc}"))
            continue
        if NON_PORTABLE_REGEX.search(pattern):
            out.append((field_of(path), f"{path}: pattern uses Python-only or backtracking syntax [JS]"))
        if not (pattern.startswith("^") and pattern.endswith("$")):
            # Unanchored patterns match a substring in JSON Schema; every client agrees only on anchored ones.
            out.append((field_of(path), f"{path}: pattern is not anchored with ^...$"))
    return out


def rule_meta_schema(tool: dict[str, Any]) -> list[tuple[str, str]]:
    jsonschema = pytest.importorskip("jsonschema")
    out = []
    for validator in (jsonschema.Draft202012Validator, jsonschema.Draft7Validator):
        try:
            validator.check_schema(tool["inputSchema"])
        except jsonschema.SchemaError as exc:
            out.append(("", f"not a valid {validator.__name__} schema: {exc.message} [MCP][VSCODE]"))
    return out


RULES: dict[str, Callable[[dict[str, Any]], list[tuple[str, str]]]] = {
    "name": rule_name,
    "description": rule_description,
    "root_object": rule_root_object,
    "keywords": rule_keywords,
    "types": rule_types,
    "required": rule_required,
    "property_names": rule_property_names,
    "enums": rule_enums,
    "defaults": rule_defaults,
    "ranges": rule_ranges,
    "safe_integer_bounds": rule_safe_integer_bounds,
    "patterns": rule_patterns,
    "meta_schema": rule_meta_schema,
}


def violations(rule: str) -> dict[tuple[str, str, str], list[str]]:
    """(rule, tool, field) -> messages (with the policies they appeared under)."""
    found: dict[tuple[str, str, str], list[str]] = {}
    for policy_id, tool in advertised():
        for field, message in RULES[rule](tool):
            found.setdefault((rule, tool["name"], field), []).append(f"[{policy_id}] {message}")
    return found


@pytest.mark.parametrize("rule", sorted(RULES))
def test_advertised_schemas_follow_rule(rule: str) -> None:
    """No violation beyond the KNOWN_PROBLEMS entries (those have their own xfail test)."""
    unexpected = {key: msgs for key, msgs in violations(rule).items() if key not in KNOWN_PROBLEMS}
    assert not unexpected, json.dumps({"|".join(k): v[:2] for k, v in unexpected.items()}, indent=1)


@pytest.mark.parametrize(
    "key",
    [pytest.param(key, marks=pytest.mark.xfail(strict=True, reason=reason), id="|".join(key))
     for key, reason in KNOWN_PROBLEMS.items()],
)
def test_known_problem_is_fixed(key: tuple[str, str, str]) -> None:
    assert key not in violations(key[0])


def test_raw_schemas_follow_rules() -> None:
    """The source schemas (before policy tweaks) obey the same rules, minus known problems."""
    found = []
    for item in mcp_tools.TOOL_SCHEMAS:
        tool = {"name": item["name"], "description": item["description"], "inputSchema": item["inputSchema"]}
        for rule, check in RULES.items():
            found += [(rule, tool["name"], field, msg) for field, msg in check(tool)
                      if (rule, tool["name"], field) not in KNOWN_PROBLEMS]
    assert not found, found


def test_tool_names_unique_and_count_within_client_limits() -> None:
    for policy_id, policy in POLICIES.items():
        names = [tool.name for tool in get_mcp_tools(policy)]
        assert len(names) == len(set(names)), policy_id
        assert len(names) <= MAX_TOOLS_PER_REQUEST, policy_id  # [OPENAI][VSCODE]
        # [CURSOR] ADAPT alone must fit; other servers share the same budget, so keep a margin in mind.
        assert len(names) <= CURSOR_TOOL_LIMIT, (policy_id, len(names))


def test_single_device_description_suffix_stays_within_limit() -> None:
    """The `--device` sentence appended at runtime must not push a description over the limit."""
    for tool in get_mcp_tools(POLICIES["single_device"]):
        assert len(tool.description) <= MAX_DESCRIPTION, (tool.name, len(tool.description))


def test_restricted_device_enum_is_typed() -> None:
    """A `--device` restriction turns `device` into an enum; it must stay a typed string enum."""
    for tool in get_mcp_tools(POLICIES["restricted"]):
        device = tool.input_schema.get("properties", {}).get("device")
        if device and "enum" in device:
            assert device["type"] == "string"
            assert device["enum"] == ["SERIAL_A", "192.0.2.10:5555"]
            assert all(len(v) <= device.get("maxLength", 10**6) for v in device["enum"])


def test_schemas_convert_to_openai_strict_mode() -> None:
    """[OPENAI] Strict mode needs every property required and objects closed.

    ADAPT does not mark optional properties required (that would change the API), so clients that
    opt into strict mode (OpenAI Agents SDK `convert_schemas_to_strict`) convert the schema. This
    checks that the conversion has nothing to refuse: closed objects, no composition, a root object.
    """
    for _, tool in advertised():
        for path, sub in walk(tool["inputSchema"], "inputSchema"):
            if sub.get("type") == "object":
                assert sub.get("additionalProperties") is False, (tool["name"], path)
                assert isinstance(sub.get("properties"), dict), (tool["name"], path)
            assert not {"anyOf", "oneOf", "allOf", "not", "$ref"} & set(sub), (tool["name"], path)


def test_whole_listing_size_is_reasonable() -> None:
    """Every tools/list result is sent with each model request; keep it bounded (about 16k tokens)."""
    listing = [tool.model_dump(by_alias=True, exclude_none=True, mode="json") for tool in get_mcp_tools()]
    size = len(json.dumps(listing))
    assert size < 64_000, size


def test_tools_serialize_with_spec_field_names() -> None:
    """[MCP] The wire form uses `inputSchema` and annotation hint names from the spec."""
    for _, tool in advertised():
        assert set(tool) >= {"name", "description", "inputSchema"}
        assert "input_schema" not in tool
        hints = tool.get("annotations", {})
        assert set(hints) <= {"title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
        for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            if key in hints:
                assert isinstance(hints[key], bool), (tool["name"], key)


def test_resources_are_well_formed() -> None:
    """[MCP] Resource URIs are absolute `adapt://` URIs with unique names and a mime type."""
    records = mcp_resources.resource_records()
    assert len({r["uri"] for r in records}) == len(records)
    assert len({r["name"] for r in records}) == len(records)
    for record in records:
        assert re.match(r"^adapt://[a-z0-9/_-]+$", record["uri"]), record["uri"]
        assert record["mime_type"] == "text/markdown"
        assert record["description"].strip() and record["title"].strip()
    for template in mcp_resources.template_records():
        assert template["uri_template"].startswith("adapt://") and "{" in template["uri_template"]
