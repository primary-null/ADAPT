# Tool-call metrics

ADAPT's MCP server keeps a small local log of its tool calls so you can see which tools fail and
why. `adapt stats` summarises it. The log stays on your computer: ADAPT has no code that sends it
anywhere, and the metrics code imports no networking module (a test checks this).

## What is recorded

One JSON line per MCP tool call, with exactly these fields:

| Field | Meaning |
|-------|---------|
| `ts` | When the call finished, UTC, ISO 8601 to the second (`2026-12-17T10:04:05Z`). |
| `tool` | The MCP tool name. A name the server does not have is written as `unknown`. |
| `ok` | `true` when the result was not an error. |
| `error` | The result's `error` code (such as `need_device`), or `null`. A value that is not a plain snake_case code is written as `other`. |
| `failure_id` | The result's `failure.id` (such as `adb.timeout`), or `null`. Only ids from ADAPT's own failure guide are written; anything else becomes `other`. |
| `duration_ms` | How long the call took, in whole milliseconds. |
| `api_version` | The MCP tool API version. |
| `session` | A random id made when the server process starts. It is derived from nothing, so it only groups calls from one run. |
| `invalid_args` | For an `invalid_params` error, the names of the arguments that were wrong. Only names from the tool's own schema are written; any other name becomes `unknown`. Otherwise `null`. |
| `device_model` | The phone model, as adb's device list names it, for a call that used a phone; otherwise `null`. ADAPT never runs an extra adb command to fill it. |
| `android_sdk` | The phone's Android API level, only if this server process already learned it from a `device_info` or `app_state` call for the same phone; otherwise `null`. |
| `adapt_version` | The ADAPT package version. |

## What is never recorded

Argument values, typed text, screen or UI text, logs, package names, file or APK paths, device
serials, IP addresses and ports, host names and user names. Each field above is produced by ADAPT
or checked against a strict pattern (a model name that looks like an address is dropped too), so
such data cannot slip into the file. The serial a call targets is kept in memory only, to match
the cached model, and is never written. A test feeds results full of such data and checks that
none of it reaches the file.

## Where the file lives

| System | Folder |
|--------|--------|
| Windows | `%LOCALAPPDATA%\adapt\metrics\` |
| Linux, macOS and others | `$XDG_STATE_HOME/adapt/metrics/` (default `~/.local/state/adapt/metrics/`) |

This is the same per-user state folder ADAPT uses for Developer Options snapshots. Set
`ADAPT_STATE_DIR` to use another folder: the log is then `$ADAPT_STATE_DIR/metrics/calls.jsonl`.

Files: `calls.jsonl` (current) and `calls.1.jsonl` (older). When `calls.jsonl` would pass 2 MB it
is renamed to `calls.1.jsonl`, replacing the previous one, so at most two files (about 4 MB) are
kept. A 2 MB file holds roughly 8,000 calls.

Each line is written with a single append to a file opened in append mode. Several ADAPT servers
can share the file: on local disks short appends do not interleave in practice (on Windows the
append is not guaranteed atomic, but a broken line is only skipped and counted by `adapt stats`).
Two processes rotating at the same moment can lose the older file's lines.

If a line cannot be written (disk full, folder not writable), the tool call is not affected: the
error is swallowed and counted in memory.

## Turning it off

Set `ADAPT_METRICS=0` (or `off`, `false`, `no`) in the environment the MCP server starts with,
for example in the client's server entry. Nothing is recorded while it is set. Existing files are
kept until you delete them (`adapt stats --clear`).

Test runs (pytest) never write to the real log unless `ADAPT_STATE_DIR` is set.

## `adapt stats`

```
adapt stats                      # the last 7 days
adapt stats --days 30            # the last 30 days; --days 0 for everything kept
adapt stats --tool ui_tap_text   # one tool only
adapt stats --json               # machine-readable, with "schema": "adapt.stats/1"
adapt stats --clear              # delete the two metrics files (asks first; --yes skips the question)
```

The summary shows the total calls, failure rate, time range and number of sessions; per tool the
calls, failures, failure rate and p50/p95 duration (nearest-rank); the ten most frequent failure
ids with their counts and the tools they came from; the arguments that were most often wrong; and
calls per phone model. Lines that are not
valid records are skipped and counted (`skipped_lines`). The text output fits 100 columns.

`--json` fields: `schema`, `days`, `tool_filter`, `since`, `until`, `total_calls`,
`failed_calls`, `failure_rate`, `first_call`, `last_call`, `sessions`, `skipped_lines`,
`tools[]` (`tool`, `calls`, `failures`, `failure_rate`, `p50_ms`, `p95_ms`), `top_failures[]`
(`failure_id`, `error`, `count`, `tools[]` of `tool` and `count`), `invalid_arguments[]` (`tool`,
`argument`, `count`), `phones[]` (`device_model`,
`android_sdk`, `calls`, `failures`) and `recording` (false when `ADAPT_METRICS` turns it off).
The JSON never includes the log's path.

`adapt stats` reads only these files. It contacts no phone and no network.
