# MCP tool API changelog

ADAPT's MCP tools are a public API: agents depend on tool names, argument names and types, and
the fields of each result. This file records every change to that interface. The package version
(`adapt --version`, `serverInfo.version`) is separate and changes for other reasons too.

## Version scheme

The tool API version is `MAJOR.MINOR`, set in `src/adapt_adb/mcp/api_version.py`.

- **MINOR** goes up for an additive change: a new tool or resource, a new optional argument, a new
  result field, a new value an argument's enum accepts, a looser limit.
- **MAJOR** goes up for a breaking change: a tool, argument, result field or resource removed or
  renamed; a changed type, default or meaning; a newly required argument; a tighter limit; a
  removed enum value; a changed error code for the same situation.

Where an agent sees it:

- Every `tools/call` result carries it in `_meta` as `{"adapt/api_version": "1.4"}`: successes,
  errors, refusals and image results alike. It is not added to the JSON payload text.
- The server's `instructions` (sent at `initialize`) end with one line naming it.
  `serverInfo.version` stays the package version.
- The `adapt://session` resource (and `help` with topic `session`) names it.

An agent written against `1.x` keeps working on every later `1.y`. It should ignore result fields
it does not know.

## Deprecation rule

Nothing is removed without warning. A tool, argument or result field that is going away is first
kept, working as before, and marked deprecated for at least one MINOR release; it is removed only
in the next MAJOR release.

- Deprecated items are listed under the MINOR release that deprecated them, with what to use instead.
- A deprecated tool's description starts with `Deprecated:` and names its replacement.
- A deprecated argument's schema description starts with `Deprecated:`.

## How a change gets in

`tests/snapshots/mcp_api.json` records the interface: every tool name, its input schema (without
descriptions, so rewording needs no bump), its annotation hints, the sorted top-level keys and
error code of representative results (no adb at all, and one fake device), and the `adapt://`
resource URIs. `tests/test_mcp_api_snapshot.py` fails while the live interface differs from it.

To change the interface:

1. Make the change.
2. Bump `API_VERSION` in `src/adapt_adb/mcp/api_version.py` (MINOR or MAJOR, see above).
3. Add a `## API <version>` section below describing it.
4. Run `python scripts/update_mcp_api_snapshot.py`. It classifies the difference and refuses to
   write the snapshot if the bump is missing or too small (a breaking change with only a MINOR bump)
   or if this file has no heading for the new version.

Commit the code, the snapshot and this file together.

## API 1.5

- `ui_summary`, and `ui` in an `observe` result, carry `total` (how many elements the screen has) and `truncated` (whether
  part of it is missing). `ui_summary` accepts `max_nodes` (1 to 500, default 80).
- Nodes carry their state where it says something: `enabled: false`, `checked` on anything that can be checked,
  `selected: true` and `long_clickable: true`. `ui_tap_text` adds `warning` when the control it tapped is switched off.
- A labelled layout element is now a node of its own, unless an element around or inside it has the same label. In Compose
  apps this gives icon buttons their name: the button has it as `label`, and `ui_tap_text` and `ui_wait` find it by `text`.
- `compact` leaves out the texts that are already part of a button's `label`.
- `behind` in a reading of an open menu or dialog: `title`, `labels` and `seen_s_ago` of the page it covers, as ADAPT last
  read it. Entries of `windows` carry Android's window `id`.
- `tap` and `ui_tap_text` accept `hold_ms` (press and hold, up to 15000) and `count: 2` (double tap, default display only).
  The result has `held_ms` or `taps`. Both work in `run_steps`.
- `ui_tap_text` accepts `require` and `forbid`, lists of up to 8 texts that must or must not be on the screen. They are
  checked in the reading that finds the element. New error code `ui_condition_not_met`, with `missing` and `found`.
- `device_info` adds `screen.current` (width and height in the present rotation), `screen.rotation` in degrees and, on
  foldables, `fold_state`.
- The tools that act on the phone accept `agent`, a name for one of several agents in the same session. The phone's lease
  then belongs to that agent, and `device_busy` carries `held_by.agent`.
- `observe` compares up to 500 nodes to decide that the screen has settled, and still returns up to 80.

## API 1.4

- `type` pastes text that Android's virtual keyboard cannot type, such as emoji and Chinese, and puts the clipboard back.
  The result then has `pasted` and `clipboard_restored`. If the paste did not work, the `adb_error` has `paste`:
  `clipboard_busy`, `phone_locked`, `unavailable` or `failed`. With `char_delay_ms` it never pastes.
- `key` presses combinations on Android 10 and 11 too.
- `screenshot` accepts `count` (up to 8) and `interval_ms`, and returns that many images. The metadata lists them in `shots`.
- A `run_steps` step accepts `screenshot: true` (up to 4 steps in a call). The images follow the result, and `pictures`
  says which step each one belongs to.
- `install_apk` adds `also_installed_on` and `hint` when another connected phone has the same app. A `--device` session
  never gets them.

## API 1.3

- `key` accepts additional keys, ordered sequences and repeat counts. A sequence can include modifier combinations on Android 12 and newer.
- `pinch` moves two fingers on the default display and can run as a flow step. `swipe` accepts `fingers: 2`.
- `run_steps` accepts a `pause` step with `duration_ms`.
- `ui_tap_text`, `ui_wait` and a step's `expect` accept `near`, which picks one of several matches by a
  label in the same row or card.
- `ui_summary` accepts `compact` and `filter`. A clickable node without text carries the text inside it
  as `label`.
- `screenshot` accepts `region` (`[x1, y1, x2, y2]`), which returns that part of the screen at full resolution.
- `observe` results carry `settled_by`: `ui` or `picture`. Screens that Android describes without any
  labels are judged by their picture.
- `ui_wait` ends within `timeout_s` and takes its last look just before the time is up.
- `dev_options_apply` and `dev_options_restore` accept the profiles `landscape` and `portrait`.
- `device` accepts a phone's hardware serial in the tools that need a transport name.
- Log queries report how far the phone's retained buffers reach. `app_logs` and
  `logcat_tail` report coverage when given `since`, and `diagnostic_logs` reports
  coverage for its requested time window. A known gap includes the missing interval.
- `type` names the characters Android's virtual keyboard cannot type: `adb_error` with
  `reason: characters_not_typable` and `characters` (Unicode code points, at most 8).

## Corrections to 1.2

- `logcat_tail` refuses a `tag` that is not a single log tag (one that starts with `-`, or contains a
  space, `:` or `,`) with `invalid_params`. Such a value was passed to the phone's `logcat`, which could
  read it as an option. Real tags work as before, so the version stays 1.2.

## API 1.2

Acting and seeing the result in one call (2026-12-25). Additive: existing calls and results work as
before.

- New tool `run_steps`: 1 to 20 steps on one phone in one call. Each step is `tap`, `swipe`, `key`,
  `type`, `ui_tap_text`, `ui_wait`, `app_launch`, `app_stop`, `app_open_link`, `app_state` or
  `log_mark`, and may name the screen it should lead to in `expect`. New error codes `step_failed`
  and `steps_timed_out`; both list the steps that were done.
- `observe` on `tap`, `swipe`, `key`, `type`, `ui_tap_text`, `app_launch`, `app_open_link` and
  `run_steps`: `none`
  (default), `ui` or `screenshot`. After the action ADAPT waits for the screen to settle and returns
  it in the same result: `observed`, `settled`, and `ui` (the `ui_summary` result) or an image with
  `screenshot` (its metadata). If the action was done but the screen could not be read, the call
  still succeeds and carries `observe_error`. `observe_note` appears when `display` names a display
  other than the default one.
- `match` on `ui_tap_text` and `ui_wait`: `exact` (default), `ignore_case` or `contains`.
- `ui_no_match` carries `suggestions`: up to 5 labels close to the request, each with the `match`
  value that would find it when there is one.
- `scroll_to` on `ui_tap_text`: scrolls down until the element shows. The result adds `scrolls` and
  `scroll_ended`.
- `ref` on every `ui_summary` node and every `ui_ambiguous` match, and as a third selector of
  `ui_tap_text`. New error code `ui_ref_stale`: the element changed, moved or is gone, or the `ref`
  is too old; nothing was tapped.
- `devices` on `install_apk`: 1 to 8 phones instead of `device`. The result has `results`, one entry
  per phone. `device` is no longer listed as required in this tool's schema, because a call names
  either one; a call with neither still returns `need_device`.
- `display` on `tap`, `swipe`, `key` and `type`: a logical display id. New error code
  `unknown_display`, with the ids the phone lists in `displays`.
- `invalid_params` errors carry `invalid_arguments`, the names of the arguments that were wrong.

## API 1.1

Sharing phones between sessions (2026-12-17). Additive: no tool, argument or result field changed.

- New error code `device_busy` from the 14 acting tools (`tap`, `swipe`, `key`, `type`,
  `install_apk`, `app_launch`, `app_stop`, `app_open_link`, `test_run`, `dev_options_apply`,
  `dev_options_restore`, `permission_grant`, `permission_revoke`, `ui_tap_text`): another ADAPT MCP
  session holds the phone's lease, so nothing was sent to it. Payload: `error`, `message`, `device`,
  `held_by` (`client`, `since`, `expires_in_s`), `devices` and `failure` with id `device.busy`
  (`retry: "after_user_action"`, `next_tool: null`, an `ask_user` sentence).
- Lease rules: an acting call takes or renews the phone's lease after the device is resolved and
  before any adb command on it; the lease lasts 60 s after the session's last acting call. One
  phone under several transports (USB, `IP:PORT`, mDNS) has one lease, keyed by its hardware serial.
  A lease whose time has passed or whose server process has ended is taken over. Leases are
  released when the server stops. Read-only tools never take or check a lease.
- `ADAPT_DEVICE_LEASES=0` in the server's environment turns leasing off.
- The `adapt://session` resource (and `help` topic `session`) adds a "Phone sharing" line.
- Cancellation: a call the client cancels (`notifications/cancelled`) now stops `ui_wait`, a paced
  `type`, `install_apk`, `app_launch` and `test_run`'s wait early and kills the running adb command
  (a cancelled `test_run` also stops its run). As before, a cancelled request gets no result.

Deprecated: nothing.

## API 1.0

The baseline (2026-12-17): 38 tools, 11 resources and 2 resource templates, as recorded in
`tests/snapshots/mcp_api.json`.

- Observation tools: `doctor`, `setup_status`, `list_devices`, `device_info`, `screenshot`,
  `ui_summary`, `logcat_tail`, `dex_inspect`, `dex_displays`, `android_versions`,
  `android_capabilities`, `developer_options_inspect`, `tool_catalog`, `app_validate`, `app_logs`,
  `debug_app_inspect`, `diagnostic_logs`, `logging_guide`, `build_modes`, `app_state`, `log_mark`,
  `test_status`, `ui_wait`, `help`.
- Acting tools: `tap`, `swipe`, `key`, `type`, `install_apk`, `app_launch`, `app_stop`,
  `app_open_link`, `test_run`, `dev_options_apply`, `dev_options_restore`, `permission_grant`,
  `permission_revoke`, `ui_tap_text`. Each needs an explicit `device`.
- Errors return `isError` with `error`, `message`, `devices` and the `failure` object (see
  [MCP access](mcp-access.md#errors)).
- Every result carries `_meta` `{"adapt/api_version": "1.0"}`.

Included in the baseline, added shortly before versioning started:

- `list_devices`: when one phone is listed under two transports (an `IP:PORT` and an mDNS name),
  both entries carry `phone` (the hardware serial), `same_phone_as` and `preferred`, and the result
  adds a `note`. Every device tool accepts either transport name or the bare hardware serial as
  `device` (for example `SERIAL` for `192.0.2.10:5555`); partial names never match.
- `type`: optional `char_delay_ms` (0-2000, default 0) sends one character per call with that pause.
- `ui_summary`: `source` (`helper` or `uiautomator`); with ADAPT's own screen reader, `windows` and
  `window_count`, and `window` on each node; after a fallback, `helper_reason`.
- Failed screen reads (`ui_summary_failed` from `ui_summary`, `ui_dump_failed` from `ui_tap_text`
  and `ui_wait`) carry `reason`, `device` and `devices`, and may carry `source`, `helper_reason`,
  `holder`, `exit_code` and `fallback`.

Deprecated: nothing.
