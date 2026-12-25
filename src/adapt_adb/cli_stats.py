"""`adapt stats`: summarise the local MCP tool-call log that `adapt_adb.metrics` writes.

Reads only this computer's metrics files; contacts no device and no network.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

import typer

from adapt_adb import metrics

STATS_SCHEMA = "adapt.stats/1"
TOP_FAILURES = 10
TOP_INVALID_ARGUMENTS = 10
WIDTH = 100

STATS_HELP = (
    "Summarise this computer's MCP tool-call log: calls, failure rate and p50/p95 time per tool, "
    "the top failure ids and the arguments that were most often wrong. Local only; ADAPT_METRICS=0 "
    "turns recording off."
)

stats_app = typer.Typer(help=STATS_HELP, add_completion=False, subcommand_metavar="")


def percentile(values: list[int], pct: float) -> int | None:
    """Nearest-rank percentile (p50 of [1,2,3,4] is 2); None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _rate(failed: int, calls: int) -> float:
    return round(failed / calls, 4) if calls else 0.0


def summarize(
    records: Iterable[dict[str, Any]],
    *,
    days: int = 7,
    tool: str | None = None,
    now: float | None = None,
    skipped: int = 0,
) -> dict[str, Any]:
    """The `--json` payload: records within `days` (0 = all) and, if given, for one tool."""
    now_dt = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    since = now_dt.timestamp() - days * 86400 if days > 0 else None
    selected: list[tuple[datetime, dict[str, Any]]] = []
    for record in records:
        stamp = metrics.parse_ts(record.get("ts", ""))
        if stamp is None:
            continue
        if since is not None and stamp.timestamp() < since:
            continue
        if tool is not None and record.get("tool") != tool:
            continue
        selected.append((stamp, record))

    per_tool: dict[str, dict[str, Any]] = defaultdict(lambda: {"calls": 0, "failures": 0, "durations": []})
    failures: Counter[tuple[str | None, str | None]] = Counter()
    failure_tools: dict[tuple[str | None, str | None], Counter[str]] = defaultdict(Counter)
    phones: dict[tuple[Any, Any], dict[str, int]] = defaultdict(lambda: {"calls": 0, "failures": 0})
    wrong_arguments: Counter[tuple[str, str]] = Counter()
    sessions: set[str] = set()
    for _, record in selected:
        name = str(record.get("tool"))
        entry = per_tool[name]
        entry["calls"] += 1
        entry["durations"].append(int(record.get("duration_ms", 0)))
        failed = record.get("ok") is not True
        phone = phones[(record.get("device_model"), record.get("android_sdk"))]
        phone["calls"] += 1
        if failed:
            entry["failures"] += 1
            phone["failures"] += 1
            key = (record.get("failure_id"), record.get("error"))
            failures[key] += 1
            failure_tools[key][name] += 1
            wrong = record.get("invalid_args")
            wrong_arguments.update((name, arg) for arg in (wrong if isinstance(wrong, list) else []) if isinstance(arg, str))
        if isinstance(record.get("session"), str):
            sessions.add(record["session"])

    tools = [
        {
            "tool": name,
            "calls": data["calls"],
            "failures": data["failures"],
            "failure_rate": _rate(data["failures"], data["calls"]),
            "p50_ms": percentile(data["durations"], 50),
            "p95_ms": percentile(data["durations"], 95),
        }
        for name, data in per_tool.items()
    ]
    tools.sort(key=lambda t: (-t["calls"], t["tool"]))
    top = sorted(failures.items(), key=lambda kv: (-kv[1], str(kv[0][0]), str(kv[0][1])))[:TOP_FAILURES]
    total = len(selected)
    failed_total = sum(t["failures"] for t in tools)
    stamps = [s for s, _ in selected]
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "schema": STATS_SCHEMA,
        "days": days,
        "tool_filter": tool,
        "since": datetime.fromtimestamp(since, tz=timezone.utc).strftime(fmt) if since is not None else None,
        "until": now_dt.strftime(fmt),
        "total_calls": total,
        "failed_calls": failed_total,
        "failure_rate": _rate(failed_total, total),
        "first_call": min(stamps).strftime(fmt) if stamps else None,
        "last_call": max(stamps).strftime(fmt) if stamps else None,
        "sessions": len(sessions),
        "skipped_lines": skipped,
        "tools": tools,
        "top_failures": [
            {
                "failure_id": fid,
                "error": err,
                "count": count,
                "tools": [{"tool": t, "count": c} for t, c in sorted(failure_tools[(fid, err)].items(), key=lambda kv: (-kv[1], kv[0]))],
            }
            for (fid, err), count in top
        ],
        "invalid_arguments": [
            {"tool": name, "argument": argument, "count": count}
            for (name, argument), count in sorted(wrong_arguments.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_INVALID_ARGUMENTS]
        ],
        "phones": sorted(
            ({"device_model": model, "android_sdk": sdk, **counts} for (model, sdk), counts in phones.items()),
            key=lambda p: (-p["calls"], str(p["device_model"]), str(p["android_sdk"])),
        ),
        "recording": metrics.enabled(),
    }


def _cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(0, width - 3)] + "..."


def _ms(value: int | None) -> str:
    return "-" if value is None else str(value)


def render_text(summary: dict[str, Any], log_hint: str | None = None) -> str:
    """Plain text that fits in 100 columns."""
    days = summary["days"]
    window = f"last {days} day{'s' if days != 1 else ''}" if days > 0 else "all recorded calls"
    scope = f" for tool {summary['tool_filter']}" if summary["tool_filter"] else ""
    lines = [_cut(f"ADAPT tool calls, {window}{scope}", WIDTH)]
    if not summary["recording"]:
        lines.append("Recording is off (ADAPT_METRICS). Earlier records are still summarised.")
    if summary["total_calls"] == 0:
        lines.append("No tool calls recorded in this window.")
        if summary["skipped_lines"]:
            lines.append(f"Skipped lines (not valid records): {summary['skipped_lines']}")
        if log_hint:
            lines.append(f"Log: {log_hint}")
        return "\n".join(lines)
    lines.append(f"From {summary['first_call']} to {summary['last_call']}")
    lines.append(
        f"Calls: {summary['total_calls']}   failed: {summary['failed_calls']} "
        f"({summary['failure_rate'] * 100:.1f}%)   sessions: {summary['sessions']}   "
        f"skipped lines: {summary['skipped_lines']}"
    )
    if log_hint:
        lines.append(f"Log: {log_hint}")

    lines += ["", f"{'TOOL':<32} {'CALLS':>8} {'FAILED':>8} {'FAIL %':>8} {'P50 MS':>10} {'P95 MS':>10}"]
    for item in summary["tools"]:
        lines.append(
            f"{_cut(item['tool'], 32):<32} {item['calls']:>8} {item['failures']:>8} "
            f"{item['failure_rate'] * 100:>7.1f}% {_ms(item['p50_ms']):>10} {_ms(item['p95_ms']):>10}"
        )

    if summary["top_failures"]:
        lines += ["", f"{'TOP FAILURES':<48} {'COUNT':>6}  TOOLS"]
        for item in summary["top_failures"]:
            label = item["failure_id"] or (f"error {item['error']}" if item["error"] else "(no id)")
            tools = ", ".join(f"{t['tool']} ({t['count']})" for t in item["tools"])
            lines.append(_cut(f"{_cut(label, 48):<48} {item['count']:>6}  {tools}", WIDTH))

    if summary["invalid_arguments"]:
        lines += ["", f"{'WRONG ARGUMENT':<48} {'COUNT':>6}  TOOL"]
        for item in summary["invalid_arguments"]:
            lines.append(_cut(f"{_cut(item['argument'], 48):<48} {item['count']:>6}  {item['tool']}", WIDTH))

    if summary["phones"]:
        lines += ["", f"{'PHONE MODEL':<32} {'API':>5} {'CALLS':>8} {'FAILED':>8}"]
        for item in summary["phones"]:
            model = item["device_model"] or "(not known)"
            sdk = "-" if item["android_sdk"] is None else str(item["android_sdk"])
            lines.append(f"{_cut(str(model), 32):<32} {sdk:>5} {item['calls']:>8} {item['failures']:>8}")
    return "\n".join(lines)


def stats(
    days: int = typer.Option(7, "--days", min=0, help="Only calls from the last N days (0 = everything kept)."),
    tool: str | None = typer.Option(None, "--tool", help="Only this MCP tool, for example ui_summary."),
    as_json: bool = typer.Option(False, "--json", help="Print a machine-readable summary (has a `schema` field)."),
    clear: bool = typer.Option(False, "--clear", help="Delete the metrics files (nothing else) instead of summarising."),
    yes: bool = typer.Option(False, "--yes", "-y", help="With --clear: do not ask for confirmation."),
) -> None:
    """Summarise this computer's MCP tool-call log (local only; ADAPT_METRICS=0 turns recording off)."""
    current, older = metrics.log_files()
    if clear:
        existing = [p for p in (current, older) if p.exists()]
        if not existing:
            if as_json:
                typer.echo(json.dumps({"schema": STATS_SCHEMA, "cleared": 0}))
            else:
                typer.echo("No metrics files to delete.")
            return
        if not yes and not typer.confirm(f"Delete {len(existing)} metrics file(s) in {current.parent}?", default=False):
            typer.echo("Nothing deleted.", err=True)
            raise typer.Exit(1)
        removed = metrics.clear_files()
        if as_json:
            typer.echo(json.dumps({"schema": STATS_SCHEMA, "cleared": len(removed)}))
        else:
            typer.echo(f"Deleted {len(removed)} metrics file(s).")
        return

    records, skipped = metrics.read_records()
    summary = summarize(records, days=days, tool=tool, skipped=skipped)
    if as_json:
        typer.echo(json.dumps(summary, indent=2))
    else:
        typer.echo(render_text(summary, log_hint=str(current)))


stats_app.callback(invoke_without_command=True)(stats)
