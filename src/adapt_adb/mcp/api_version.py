"""The MCP tool interface's own version, and the rules for changing it.

ADAPT's tools are a public API: agents parse their arguments and result fields. The interface
has a version of its own, separate from the package version, in MAJOR.MINOR form:

- MINOR goes up for an additive change: a new tool, a new optional argument, a new result field,
  a new resource, a new enum value an argument accepts, a looser limit.
- MAJOR goes up for a breaking change: a tool, argument, result field or resource removed or
  renamed, a changed type, default or meaning, a newly required argument, a tighter limit.

Every tool result carries the version in its `_meta` under `API_VERSION_META_KEY`. The snapshot
in `tests/snapshots/mcp_api.json` records the interface; `scripts/update_mcp_api_snapshot.py`
refreshes it and uses `classify_changes` and `version_problems` here to refuse a change whose
version bump or changelog entry is missing. Nothing here touches a device.
"""

from __future__ import annotations

import re
from typing import Any

API_VERSION = "1.2"
# An MCP `_meta` key: optional prefix (dot-separated labels, then a slash) and a name that starts
# and ends with a letter or digit. The `adapt/` prefix is ours; MCP reserves only prefixes whose
# second label is `modelcontextprotocol` or `mcp`.
API_VERSION_META_KEY = "adapt/api_version"

_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)$")
# Schema keywords that only explain: changing them never changes what a client may send.
_WORDING_KEYWORDS = frozenset({"description", "title", "examples", "$comment"})
# Numeric limits: a larger value loosens a `max*` limit and tightens a `min*` limit.
_UPPER_LIMITS = frozenset({"maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties"})
_LOWER_LIMITS = frozenset({"minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties"})


def result_meta() -> dict[str, str]:
    """The `_meta` every tool result carries."""
    return {API_VERSION_META_KEY: API_VERSION}


def instructions_line() -> str:
    """One line for the server's `instructions`."""
    return (f"Tool API version {API_VERSION} (MAJOR.MINOR; every result's `_meta` carries it as "
            f"`{API_VERSION_META_KEY}`; a MAJOR change can break you).")


def parse_version(text: Any) -> tuple[int, int] | None:
    """`"1.2"` -> `(1, 2)`; `None` for anything that is not MAJOR.MINOR."""
    match = _VERSION_RE.match(text) if isinstance(text, str) else None
    return (int(match.group(1)), int(match.group(2))) if match else None


def strip_wording(schema: Any, *, in_properties: bool = False) -> Any:
    """A schema without its explanatory keywords (descriptions and titles), recursively.

    Keys of a `properties` map are argument names, not keywords, so an argument named
    `description` is kept.
    """
    if isinstance(schema, dict):
        return {key: strip_wording(value, in_properties=(key == "properties" and not in_properties))
                for key, value in schema.items() if in_properties or key not in _WORDING_KEYWORDS}
    if isinstance(schema, list):
        return [strip_wording(item) for item in schema]
    return schema


# ---------------------------------------------------------------------------------------------
# Diff classification
# ---------------------------------------------------------------------------------------------


class Changes:
    """Classified differences between two API snapshots."""

    def __init__(self) -> None:
        self.additive: list[str] = []
        self.breaking: list[str] = []

    def add(self, text: str) -> None:
        self.additive.append(text)

    def brk(self, text: str) -> None:
        self.breaking.append(text)

    def __bool__(self) -> bool:
        return bool(self.additive or self.breaking)

    @property
    def needed_bump(self) -> str | None:
        """`"major"`, `"minor"` or `None` (no interface change)."""
        if self.breaking:
            return "major"
        return "minor" if self.additive else None

    def as_dict(self) -> dict[str, Any]:
        return {"needed_bump": self.needed_bump, "breaking": list(self.breaking), "additive": list(self.additive)}

    def render(self) -> str:
        lines = []
        for title, items in (("Breaking (needs a MAJOR bump)", self.breaking), ("Additive (needs a MINOR bump)", self.additive)):
            if items:
                lines.append(f"{title}:")
                lines += [f"  - {item}" for item in items]
        return "\n".join(lines) if lines else "No interface change."


def _compare_named(where: str, kind: str, old: Any, new: Any, changes: Changes) -> None:
    old_set, new_set = set(old or []), set(new or [])
    for name in sorted(old_set - new_set):
        changes.brk(f"{where}{kind} `{name}` removed")
    for name in sorted(new_set - old_set):
        changes.add(f"{where}{kind} `{name}` added")


def _compare_schema(where: str, old: Any, new: Any, changes: Changes) -> None:
    """Compare two argument schemas from a client's point of view (what it may send)."""
    if old == new:
        return
    if not isinstance(old, dict) or not isinstance(new, dict):
        changes.brk(f"{where}: schema replaced")
        return
    old_required, new_required = set(old.get("required") or []), set(new.get("required") or [])
    for name in sorted(new_required - old_required):
        changes.brk(f"{where}: argument `{name}` is now required")
    for name in sorted(old_required - new_required):
        changes.add(f"{where}: argument `{name}` is no longer required")
    old_props, new_props = old.get("properties") or {}, new.get("properties") or {}
    for name in sorted(set(old_props) - set(new_props)):
        changes.brk(f"{where}: argument `{name}` removed")
    for name in sorted(set(new_props) - set(old_props)):
        if name in new_required:
            continue  # already reported as newly required
        changes.add(f"{where}: optional argument `{name}` added")
    for name in sorted(set(old_props) & set(new_props)):
        _compare_schema(f"{where}.{name}", old_props[name], new_props[name], changes)
    for key in sorted((set(old) | set(new)) - {"required", "properties"}):
        before, after = old.get(key), new.get(key)
        if before == after:
            continue
        label = f"{where}: `{key}`"
        if key == "items":
            _compare_schema(f"{where}[]", before or {}, after or {}, changes)
        elif key == "enum":
            if before is None:
                changes.brk(f"{label} added (values are now restricted)")
            elif after is None:
                changes.add(f"{label} removed (any value accepted)")
            else:
                for value in [v for v in before if v not in after]:
                    changes.brk(f"{label} value {value!r} removed")
                for value in [v for v in after if v not in before]:
                    changes.add(f"{label} value {value!r} added")
        elif key in _UPPER_LIMITS or key in _LOWER_LIMITS:
            upper = key in _UPPER_LIMITS
            if before is None:
                changes.brk(f"{label} limit {after!r} added")
            elif after is None:
                changes.add(f"{label} limit removed")
            elif (after > before) == upper:
                changes.add(f"{label} loosened {before!r} -> {after!r}")
            else:
                changes.brk(f"{label} tightened {before!r} -> {after!r}")
        elif key == "additionalProperties":
            if after is False:
                changes.brk(f"{label} now false")
            else:
                changes.add(f"{label} relaxed")
        else:
            # `type`, `default`, `pattern`, `format` and anything unknown: a changed meaning.
            changes.brk(f"{label} changed {before!r} -> {after!r}")


def _compare_results(where: str, old: dict[str, Any], new: dict[str, Any], changes: Changes) -> None:
    _compare_named(f"{where}: ", "result scenario", old, new, changes)
    for scenario in sorted(set(old) & set(new)):
        before, after = old[scenario], new[scenario]
        label = f"{where} ({scenario})"
        for key in ("isError", "error", "content"):
            if before.get(key) != after.get(key):
                changes.brk(f"{label}: `{key}` changed {before.get(key)!r} -> {after.get(key)!r}")
        _compare_named(f"{label}: ", "result field", before.get("keys"), after.get("keys"), changes)


def classify_changes(old: dict[str, Any], new: dict[str, Any]) -> Changes:
    """Classify every difference between two snapshots (the `api_version` field itself is ignored)."""
    changes = Changes()
    if old.get("meta_key") != new.get("meta_key"):
        changes.brk(f"`_meta` key changed {old.get('meta_key')!r} -> {new.get('meta_key')!r}")
    _compare_named("", "resource", old.get("resources"), new.get("resources"), changes)
    _compare_named("", "resource template", old.get("resource_templates"), new.get("resource_templates"), changes)
    old_tools, new_tools = old.get("tools") or {}, new.get("tools") or {}
    _compare_named("", "tool", old_tools, new_tools, changes)
    for name in sorted(set(old_tools) & set(new_tools)):
        before, after = old_tools[name], new_tools[name]
        _compare_schema(name, before.get("inputSchema"), after.get("inputSchema"), changes)
        old_hints, new_hints = before.get("annotations") or {}, after.get("annotations") or {}
        for hint in sorted(set(old_hints) | set(new_hints)):
            if hint not in old_hints:
                changes.add(f"{name}: annotation `{hint}` added")
            elif old_hints.get(hint) != new_hints.get(hint):
                changes.brk(f"{name}: annotation `{hint}` changed {old_hints.get(hint)!r} -> {new_hints.get(hint)!r}")
        _compare_results(name, before.get("results") or {}, after.get("results") or {}, changes)
    return changes


def version_problems(old_version: str, new_version: str, changes: Changes) -> list[str]:
    """Why `new_version` is not an acceptable version for these changes (empty when it is)."""
    old_v, new_v = parse_version(old_version), parse_version(new_version)
    if old_v is None or new_v is None:
        bad = old_version if old_v is None else new_version
        return [f"API version must be MAJOR.MINOR (for example 1.0), got {bad!r}."]
    needed = changes.needed_bump
    if new_v < old_v:
        return [f"API_VERSION {new_version} is lower than the snapshot's {old_version}."]
    if needed is None:
        return []
    if new_v == old_v:
        nxt = f"{old_v[0] + 1}.0" if needed == "major" else f"{old_v[0]}.{old_v[1] + 1}"
        return [f"The interface changed but API_VERSION is still {old_version}. This is a {needed.upper()} change: "
                f"set API_VERSION to {nxt} in src/adapt_adb/mcp/api_version.py."]
    if needed == "major" and new_v[0] == old_v[0]:
        return [f"API_VERSION {new_version} is a MINOR bump, but the change is breaking: set it to {old_v[0] + 1}.0, "
                "or keep the old field or tool (marked deprecated) and make the change additive."]
    return []


def changelog_has_version(changelog_text: str, version: str) -> bool:
    """True when the changelog has a `## API <version>` heading."""
    pattern = rf"^## API {re.escape(version)}(\s|$)"
    return re.search(pattern, changelog_text, flags=re.MULTILINE) is not None
