# MCP access

`adapt mcp` starts a **local stdio** [Model Context Protocol](https://modelcontextprotocol.io/docs/learn/architecture) server. An AI client launches it as a child process, lists its tools, and sends named calls with structured arguments. ADAPT validates each call, applies the session policy, runs one bounded operation as your operating-system user, and returns JSON (or, for `screenshot`, a JPEG plus JSON).

What it is not:

- **Not a network service.** There is no HTTP, SSE or WebSocket transport, no listening port, no authentication layer and no remote exposure. Remote use is only a client launching `ssh` that in turn launches `adapt mcp` on a worker ([below](#remote-workers-over-ssh)).
- **Not an LLM.** It embeds no model and needs no API key.
- **Tools, instructions and static resources.** The server sends short orientation `instructions`, gives every tool a title and annotations ([below](#instructions-titles-and-annotations)), and serves its built-in guidance as `adapt://` resources and through the `help` tool ([below](#resources-and-the-help-tool)). MCP prompts are not implemented.
- **Not an Android permission grant.** It automates `adb` for the authorized transports your host already has.

> **Status.** The server, schemas and access policies are covered by offline tests (`tests/test_mcp.py`, `tests/test_mcp_contract.py`, `tests/test_mcp_access.py`, `tests/test_mcp_fixes.py`, `tests/test_mcp_failure.py`, `tests/test_mcp_status_hardening.py`, `tests/test_mcp_agent_tools.py` for the build-test loop tools, `tests/test_mcp_steps.py` for `run_steps`, and `tests/test_mcp_resources.py` for the resources and `help`). The 0.1.1 device sessions recorded are `--read-only --device` sessions on 2026-11-14, from one Windows 11 PC, driven by a scripted client (no AI client was involved) against three Samsung devices: an Android 13 phone, an Android 17 phone and an Android 16 tablet. Each listed 18 tools; `list_devices`, `device_info` and `screenshot` returned results; `tap` was refused with `access_denied`. With 0.1.1, `list_devices` labelled the two wireless-debugging transports `usb`. This page describes 0.5.0. Since 0.1.1: the explicit-device rule for the tools that act on the phone, the transport label read from the serial, the `failure` object, the error codes `unsafe_shared_server` and `adb_command_refused`, and the server instructions, tool titles and annotations, the `adapt://` resources, the `help` tool and the `adapt agent` command family have offline tests only. The 13 build-test loop tools (`app_launch` to `ui_wait` in the [catalog](#tool-catalog)) were added after those sessions and are offline-tested against faked adb output. On 2026-11-16 pre-0.2.0 development code ran `app_launch`, `app_state`, `app_stop`, `ui_tap_text`, `dev_options_apply` and `dev_options_restore` on one Android 13 phone, and `app_state`, `log_mark` and `ui_wait` read-only on phones ([validation](validation.md)); the others have not been run on a device. **No live acceptance run with any external AI client, and none of MCP over SSH, is claimed.** Treat the configuration snippets as the documented stdio shape for each client, not as verified registrations.

## Install and start

Users install the published wheel with [pipx](https://pipx.pypa.io/stable/how-to/install-pipx.html) (Python 3.11+), adding the `mcp` extra. This is the form from the root [README](../README.md#download-and-install); ADAPT is not published to PyPI, so do not run `pipx install adapt-adb`:

```text
pipx install "adapt-adb[mcp] @ https://github.com/primary-null/ADAPT/releases/download/v0.10.0/adapt_adb-0.10.0-py3-none-any.whl"
pipx ensurepath
adapt mcp --read-only --device SERIAL
```

Contributors install from a checkout instead ([README](../README.md#install-from-a-checkout-contributors)): `python -m pip install -e ".[mcp]"`.

The server announces itself to the client as `adapt` with the installed package version (`adapt_adb.__version__`), not a fixed number.

The `mcp` extra installs `mcp>=2.3,<3` (the 2.x line of the official Python SDK; 1.x is no longer supported) and `Pillow>=10.0.0` (Pillow scales screenshots). Without it, `adapt mcp` prints an install hint on stderr and exits 2. The process waits for protocol messages on stdin; it prints no menu, banner, tips or progress to stdout, and its own logging goes to stderr.

## Generic stdio configuration

Most clients accept a command and arguments. This is the shape, with the recommended restrictions:

```json
{
  "mcpServers": {
    "adapt": {
      "command": "adapt",
      "args": ["mcp", "--read-only", "--device", "SERIAL"]
    }
  }
}
```

- Replace `SERIAL` with the exact identifier from `adapt devices` (a USB serial, or a wireless `host:port`). Repeat `"--device", "..."` to allow several.
- If the client cannot find `adapt` on its `PATH`, set `command` to the absolute path of the `adapt` executable in your environment (for example `<venv>/bin/adapt`, or `<venv>\\Scripts\\adapt.exe` on Windows).
- Codex-style registration, matching its documented stdio form: `codex mcp add adapt -- adapt mcp --read-only --device SERIAL`, or in its config file:

```toml
[mcp_servers.adapt]
command = "adapt"
args = ["mcp", "--read-only", "--device", "SERIAL"]
```

The shipped examples start in `--read-only` mode and already contain `--device SERIAL`; `SERIAL` is a placeholder to replace with your exact transport before connecting a client to a phone. Omitting `--device` is allowed ([below](#session-policy)): read-only tools then use the only ready device, and tools that act on the phone refuse to run without a named `device`.

ADAPT changes a client's settings only when you run `adapt agent install`, shows the change first, and keeps a backup. See [clients](clients.md#register-adapt-with-a-client-adapt-agent). Clients that only speak remote HTTPS connectors cannot launch a stdio server; ADAPT provides no HTTP bridge.

## Layers of control

1. **The AI host** decides whether to start the server, which tools the model sees, and whether each call needs your approval.
2. **ADAPT's session policy** (`--read-only`, `--device`) is enforced inside the server regardless of the client's UI. Tools that act on the phone also never choose a device for you ([explicit device](#explicit-device-for-tools-that-act-on-the-phone)).
3. **Schema validation** rejects unknown arguments (`additionalProperties: false`), wrong types, enum values outside the list, strings outside their `minLength`/`maxLength` and numbers outside their `minimum`/`maximum` with `invalid_params`.
4. **The ADB guard** refuses `kill-server`, `sudo`, `uninstall`, `pm clear`, interactive `shell`, unbounded `logcat` and adb's never-ending `track-*` commands, and a shared-server preflight refuses to talk to an unsafe port-5037 server (non-current-user or root owner, or a client/server version mismatch).
5. **Android** still requires an authorized transport, an unlocked screen where the OS demands it, and the user's own device permissions.

## Session policy

| Invocation | Tools exposed |
|---|---|
| `adapt mcp` | 39 |
| `adapt mcp --read-only` | 24 (the observation tools) |
| `adapt mcp --device A` | 38: `doctor` is removed because it describes the whole host, not one transport |
| `adapt mcp --read-only --device A` | **23** read-only tools |

With `--device`, the 30 device-bound tools advertise a **required** `device` parameter restricted by an `enum` of your allowed targets, and a call naming any other target returns `access_denied`. `install_apk` takes `device` or `devices`, so it lists neither as required; every entry of `devices` must be an allowed target, or nothing is installed anywhere. The one exception is a session started with exactly one `--device` target: there the 15 tools that act on the phone advertise `device` as optional (still restricted to that one target) and use it when a call omits it, because the operator chose it explicitly when starting the server. `list_devices` results are filtered to the allowed targets. Host-level tools without a device parameter (`setup_status`, `android_versions`, `tool_catalog`, `logging_guide`, `build_modes`, `help`) stay available because they observe no device. `test_status` takes a `run_id` instead of a device: in a `--device` session it answers only for runs on allowed devices, and reports any other run as `unknown_run`.

Without `--device`, `device` is optional on the tools that only read (`device_info`, `screenshot`, `ui_summary`, `logcat_tail`): if exactly one device is in state `device` it is used; with several, the call fails with `need_device` and lists the candidates; an unlisted or non-ready target returns `unknown_device` or `no_device`. The tools that act on the phone do not have this convenience, and the newer observation tools (`app_state`, `log_mark`, `ui_wait`) require `device`.

### Explicit device for tools that act on the phone

`tap`, `swipe`, `pinch`, `key`, `type`, `install_apk` and the nine build-test loop tools that act (`app_launch`, `app_stop`, `app_open_link`, `test_run`, `dev_options_apply`, `dev_options_restore`, `permission_grant`, `permission_revoke`, `ui_tap_text`) and `run_steps` change or act on the phone, so their target is always explicit. These 16 are exactly the tools that `--read-only` hides.

| How the call arrives | Result |
|---|---|
| `device` given | Runs against that device, as before (in a `--device` session it must be an allowed target, otherwise `access_denied`). |
| `devices` given (`install_apk` only) | Runs against each named device in turn, under the same rules. |
| `device` omitted, session started with exactly one `--device` target | Runs against that target. |
| `device` omitted in any other session (no `--device`, or several `--device` targets) | `need_device`. Nothing runs, even if only one phone is connected. |

The `need_device` error uses the usual payload, including the `devices` candidate list (filtered to the allowed targets in a `--device` session), and its message says that the tool requires an explicit `device` and that it is supplied with the `device` argument or by starting the server with `--device SERIAL`. Only the read-only device listing runs. A blank `device` counts as omitted. Its `failure` object has `retry: "with_changed_arguments"` and an `argument_hint` that names the `devices[].device` values.

Clients see the rule in the advertised schema: for these 15 tools `device` is listed under `required` (not in a one-device `--device` session, and not for `install_apk`, which takes `device` or `devices`) and the tool description says that ADAPT never picks a device for it.

`--device` values must be 1-128 characters, nonblank, free of control characters and surrounding whitespace, and must not begin with `-`; otherwise the command exits 2 without starting.

### Sharing a phone between sessions

*Offline-tested (`tests/test_mcp_leases.py`, `tests/test_mcp_cancellation.py`), and checked with two live sessions on two phones ([validation](validation.md)). Cancellation is offline-tested only.*

Each AI session (Claude Code, Claude Desktop, an editor, another agent) starts its own `adapt mcp`, so two sessions can reach one phone. So that their taps do not interleave, the 15 tools that act on the phone take that phone's **lease** first:

- The first acting call on a phone takes its lease; every later acting call from the same session renews it. The lease lasts **60 seconds after that session's last acting call** (longer while a call such as `install_apk` is still running).
- An acting call from another session on the same phone, while the lease is live, returns `device_busy` and sends nothing to the phone. The result names the holder: `held_by` with `client` (the other session's MCP client name and version), `since` (UTC) and `expires_in_s`. Its `failure` (`device.busy`) asks the agent to wait or to ask the person which session should use the phone.
- `install_apk` with `devices` takes the lease of every named phone before the first install. If one of them is in use by another session, nothing is installed on any phone.
- `observe` reads the screen under the same lease as the action, so no other session acts in between.
- Several agents working in one session can each pass their own name as `agent`. The lease then belongs to that agent, and a call with another name or none is refused with `device_busy`, whose `held_by` also has `agent`.
- One lease covers a whole `run_steps` call, so no other session acts between two of its steps.
- Read-only tools (`screenshot`, `ui_summary`, `app_state`, `ui_wait`, `logcat_tail`, ...) never take or check a lease: any session can watch a phone another one is driving.
- A phone reached under several names (USB serial, `IP:PORT`, mDNS name) has one lease, keyed by its hardware serial. For an `IP:PORT` transport ADAPT reads `ro.serialno` once per server; if that fails, the lease is keyed by the transport name.
- A lease ends when its server stops (end of the session, `atexit`, best effort on SIGTERM), when it expires, or when its process is no longer running; the next session then takes it over.
- Leases are small JSON files in the per-user state directory (`%LOCALAPPDATA%\adapt\leases` on Windows, `$XDG_STATE_HOME/adapt/leases` or `~/.local/state/adapt/leases` elsewhere). File names are a hash of the hardware serial; the files hold no serial or address, only a random session id, the process id, the client name and version, the agent's name if it gave one, and times. Sessions of different OS users do not see each other's leases.
- `ADAPT_DEVICE_LEASES=0` in the server's environment turns leasing off, for people who run one agent at a time. The `adapt://session` resource says whether it is on.

A client that cancels a call (MCP `notifications/cancelled`) stops `ui_wait`, a paced `type`, `install_apk`, `app_launch`, `scroll_to`, `observe`, `run_steps` and `test_run`'s wait at their next step: ADAPT kills the adb command it was running and starts no further one; a cancelled `test_run` also stops its run. Only the adb client on your computer is stopped; a step the phone already started (for example installing a pushed APK) may still finish there.

## Tool catalog

40 tools: **24 observation** (read-only mode keeps them) and **16 mutating** (hidden by `--read-only`). "Device" means bound by `--device` restrictions. Thirteen rows are the build-test loop (install, launch, observe, act, check state and logs, run tests, restore): `log_mark` to `ui_wait` in the observation table and `app_launch` to `ui_tap_text` in the mutating table. They and `help`, the offline guidance tool in the last observation row, were added in 0.2.0; the status note above says what has been run on a device.

### Observation tools

| Tool | Device | Arguments | Returns / behavior |
|---|---|---|---|
| `doctor` | no | none | Adb path/version, whether it is ADAPT-managed, `daemon` (`ok`, `version_mismatch`, `root_owned`, `foreign_owner`, `unverified`, `missing_adb`), `daemon_reason`, OS driver/udev hint, compact device list. `daemon_reason` is a short ADAPT-written explanation when the shared server on port 5037 is unsafe or its version differs from adb's (`version_mismatch`, `root_owned`, `foreign_owner`, `unverified`) and `null` for `ok` and `missing_adb`. In an unsafe state no device listing is attempted and `devices` is empty. Hidden when `--device` is used. |
| `setup_status` | no | none | Keys: `installed` (a usable adb that meets the minimum version 34.0.0; an unparseable or older version is not usable), `adb_path`, `distribution_package`, `would_download`, `would_path`, `os_hints`. `distribution_package` is `true` when the adb is the Linux distribution's package (`/usr/bin/adb`, `/bin/adb` or under `/usr/lib/android-sdk`): such an adb that meets the minimum is `installed: true`, but its origin is the distribution package and not verified Google Platform-Tools. `would_download` is `false` only for a usable adb whose directory is on `PATH`. Changes nothing. |
| `list_devices` | filtered | none | Transports from `adb devices -l`: device, state, model, product, `transport` (`usb`, `tcp` or `local`) and `transport_source`. `adb` means adb reported the connection; `serial_guess` means an older adb could not, so it is read from the serial's form. `usb_max_speed_mbps` and `usb_negotiated_speed_mbps` appear only when adb reports them; a maximum alone says nothing about the cable. When one phone is listed under two transports (an `IP:PORT` from `adb connect` and an `adb-SERIAL-xxxx._adb-tls-connect._tcp` mDNS name), both entries carry `phone` (the hardware serial, read with `getprop ro.serialno` for the `IP:PORT` one), `same_phone_as` and `preferred` (USB, then the mDNS name, which survives port changes, then `IP:PORT`), and the result adds a `note`. Every device tool accepts either transport name or the bare hardware serial; partial names never match. A session pinned with `--device` still accepts only the names it was started with. |
| `device_info` | yes | `device` (optional) | Model, SDK, release, screen size/density, lock state (`locked`, `unlocked`, `unknown`). `screen.current` is the width and height in the present rotation, `screen.rotation` the rotation in degrees, and `fold_state` says whether a foldable is open. Also `sdk_full` (for example `37.0`), `build_codename` (`REL` on a release) and `preview_sdk`, each null when the device does not report it. |
| `screenshot` | yes | `device`, `max_dimension` (default 1024, max 1280), `quality` (default 80, 40-90), `region`, `count` (1-8, default 1), `interval_ms` (0-2000) | `screencap -p` scaled to a JPEG image content item plus JSON metadata. `region`, written `[x1, y1, x2, y2]` in screen pixels like an element's `bounds`, returns only that part of the screen, at full resolution (up to 1568 pixels a side), to read small text or check single pixels. `count` takes several full-screen pictures in a row, at least `interval_ms` apart, and `shots` says when each was taken; one picture takes about half a second. May capture sensitive on-screen data. |
| `ui_summary` | yes | `device`, `compact` (default false), `filter`, `max_nodes` (1-500, default 80) | Compact interactive/labeled UI nodes with bounds and centers; no raw XML. `total` is how many the screen has, and `truncated` is true when some are missing: raise `max_nodes` or use `filter`. Nodes show their state: `enabled: false`, `checked`, `selected`, `long_clickable`. With a menu or dialog open, [`behind`](#the-page-behind-a-menu) names the page it covers. A clickable row without text of its own carries the text or icon description inside it as `label`. `compact` keeps only what is needed to choose and tap a node; `filter` keeps the nodes whose text, description, inner label or resource id contains it. Each node has a short `ref` such as `e12` that [`ui_tap_text`](#finding-an-element) accepts. `source` says which reader answered. Outside `--read-only`, ADAPT first uses its own screen reader (`source: "helper"`, an `app_process` helper copied once per version to `/data/local/tmp/adapt-ui-bridge-<sha>.jar` after a SHA-256 receipt check): it does not wait for the screen to go idle, reads every app window (both panes of split screen) and returns `windows` (type, package, title, bounds, `active`, `read`) and `window_count`; each node also carries `window`, an index into `windows`. Nodes of the active window come first; system bars and the keyboard are read only when they are the active window. If the helper fails for any reason except `automation_busy`, ADAPT falls back to `uiautomator dump` (`source: "uiautomator"`, with `helper_reason`). `--read-only` sessions never copy the helper and use `uiautomator dump` only. `ADAPT_UI_BACKEND=uiautomator` in the server's environment forces `uiautomator dump`; `ADAPT_UI_BACKEND=helper` forces the helper with no fallback. If the direct `uiautomator` dump fails, unrestricted sessions write then remove a temporary `/sdcard/adapt-ui-*.xml`; read-only sessions return `ui_summary_unavailable_read_only` without a file fallback. A failed dump returns `ui_summary_failed` with `reason`: `idle_timeout` (uiautomator's fixed 10 s wait for a pause never ended: a constant animation), `automation_busy` (another UI automation client holds the slot; `holder` names an `am instrument` process when one is found), `no_window` (screen off or locked), `timeout` or `failed`. For `idle_timeout` and `automation_busy` no file fallback is tried, and `failure.next_tool` is `screenshot`. The helper reports the same reasons (`automation_busy`, `no_window`, `timeout`, `failed`; never `idle_timeout`); a failure payload carries `source` (which reader failed) and, after a fallback, `helper_reason`. `ui_tap_text` and `ui_wait` read the screen the same way and report the same `reason` with `ui_dump_failed`. |
| `logcat_tail` | yes | `device`, `lines` (default 100, 1-500), `tag` (one log tag), `level` (`V D I W E F`), `since` (a `log_mark`) | `logcat -d -t N`, or with `since` `logcat -d -T MARK` (everything after the mark, newest `lines` kept); never streaming, never clears buffers. The result is cut to about 20 KB with a `narrow_hint`. With `since`, see log coverage below. |
| `android_versions` | no | none | Offline Android 10-17 / API 29-37 matrix, including 12L, plus Android 18 beta / API 38 for planning only (10 rows). |
| `android_capabilities` | yes | `device` (required) | Version-dependent capability eligibility for one transport. |
| `developer_options_inspect` | yes | `device` (required) | The 13 allowlisted Developer Options settings; no changes. |
| `tool_catalog` | no | `goal` (optional enum) | Catalog records and PATH observations; never installs or executes. Goals: `testing`, `mirroring`, `aosp-build`, `lineage-build`, `image-inspection`, `remote-worker`. |
| `dex_inspect` | yes | `device` (required) | Samsung DeX state and logical displays; never starts DeX or mirrors. |
| `dex_displays` | yes | `device` (required) | Existing logical display IDs; creates nothing. |
| `app_validate` | yes | `device`, `package` (required); `expected_version_code` (0-2^63-1), `expected_debuggable` (bool) | Installed-for-current-user check plus requested version/debuggable checks. No R8/signing inference, no launch. |
| `app_logs` | yes | `device`, `package` (required); `lines` (1-500), `buffer` (`main`, `crash`, `main,crash`), `level`, `since` (a `log_mark`) | Finite app-UID snapshot; with `since`, `logcat -d -T MARK` replaces `-t N`; no clearing, no export. The result is cut to about 20 KB with a `narrow_hint`. With `since`, see log coverage below. |
| `debug_app_inspect` | yes | `device` (required) | Persisted debug-app and wait-for-debugger settings; attachment stays `not_verified`. |
| `diagnostic_logs` | yes | `device`, `topic` (`window`, `dex`, `print`) required; `minutes` (1-10), `lines` (1-500), `level` | Fixed-tag system log lines; may include other apps and users. |
| `logging_guide` | no | `topic` (`all`, `samsung`, `vendor`, `window`, `dex`, `print`, `wifi`, `app`) | Offline guidance; changes nothing. |
| `build_modes` | no | none | Offline debuggable / variant / R8 / profiling / signing guidance. |
| `log_mark` | yes | `device` (required) | The device's current time as `mark` (`MM-DD HH:MM:SS.mmm`, with `precision` `ms` or `s`). Pass it as `since` to `app_logs` or `logcat_tail` to read only what was logged after it. Changes nothing. |
| `app_state` | yes | `device`, `package` (required) | `running` and `pids` (`pidof`), the resumed activity and whether the app is `foreground`, and `last_exit` (`reason`, `crash`, `anr`, `memory_limited` when the system stopped the app for exceeding its memory limit, `at`, a short `description`) from `dumpsys activity exit-info` on Android 11+ (API 30). Answers "did it crash?" without reading logs; `last_exit` can predate your launch, so compare `last_exit.at` with `device_time`. |
| `test_status` | no | `run_id` (required) | Progress, or the final parsed result, of a `test_run`. Runs are per server session; in a `--device` session only runs on allowed devices are visible. |
| `ui_wait` | yes | `device` (required); `text` or `resource_id` (exactly one); `match` (`exact`, `ignore_case`, `contains`); `near`; `gone` (default false); `timeout_s` (1-55, default 10) | Polls fresh UI dumps until the element is present (or, with `gone`, absent). A timeout is a result (`timed_out: true`), not an error. The whole call stays within `timeout_s`, with one last look just before the time is up. In a read-only session the file-based dump fallback is disabled. |
| `help` | no | `topic` (required: `primer`, `session`, `safety`, `build-install-test`, `ui-testing`, `android-versions`, `build-modes`, `logging`, `tool-catalog`, `dev-options`, `errors`, `failure`); `id` (a failure ID, only for `failure`) | The same text as the matching `adapt://` resource, as JSON `{topic, uri, mime_type, text}`. Offline, closed-world, no device and no device data. Covers clients that do not surface resources. |

### Mutating tools

Every mutating tool also takes `device`, which must be named (omitted only in a one-device `--device` session; see [explicit device](#explicit-device-for-tools-that-act-on-the-phone)).

| Tool | Arguments | Effect |
|---|---|---|
| `tap` | `device`; `x`, `y` (integers; required); `hold_ms` (1-15000); `count` (1 or 2, default 1); `display`; `observe` | `input tap`, on the default display unless [`display`](#choosing-a-display) is given. `hold_ms` presses and holds; `count: 2` is a double tap, on the default display only. |
| `pinch` | `device`; `x`, `y`, `start_distance`, `end_distance`; `duration_ms` (default 400); `observe` | Two-finger pinch on the default display. Distances are measured between the fingers in pixels. |
| `swipe` | `device`; `x1`, `y1`, `x2`, `y2` (required); `duration_ms` (default 300); `fingers` (1 or 2, default 1); `display`; `observe` | `input swipe`. With `fingers: 2` two fingers move side by side, on the default display and for at most 5000 ms. |
| `key` | `device`; one `key` or a `keys` array; `repeat` (default 1); `display`; `observe` | Supports navigation, editing, function, volume and character keys. For combinations such as `CTRL+C`, use `keys`. Repeat applies to the whole sequence. |
| `type` | `device`; `text` (single line, no control characters); `char_delay_ms` (0-2000, default 0); `display`; `observe` | `input text`. Text can include `'`, `"`, `$`, `;`, `&`, `|`, backslashes and a literal `%s`: spaces are sent as `%s`, the argument is single-quoted for the device shell, and a literal `%s` is split into two calls. Do not pre-escape. With `char_delay_ms` > 0 each character is its own call with that pause (at most 500 characters), for terminal or IME-heavy apps that drop or double fast input. Text outside Android's virtual keyboard map, such as emoji and Chinese, is [pasted instead](#text-android-cannot-type). |
| `install_apk` | `device`, or `devices` (1-8 different phones); `apk` (required, a path on the host); `reinstall` (default true, `-r`); `grant` (default false, `-g`) | `adb install`, 120 s timeout per phone. `grant` grants all runtime permissions. With `devices`, ADAPT first checks and reserves every phone, then installs on one after another; a failure on one does not stop the others. `results` has one entry per phone (`device`, `ok`, and `error` with `message` on a failure). If any install failed, the call returns `install_failed` with the same `results`. When another connected phone has the same app, `also_installed_on` names it. |
| `app_launch` | `device`; `package` (required); `activity` (a class such as `.MainActivity`, or `package/class`); `wait` (default true); `observe` | Resolves the launcher activity (`cmd package resolve-activity`) unless `activity` is given, then `am start [-W] -n COMPONENT` (30 s cap with `wait`). Returns `launch_state`, `total_time_ms`, `wait_time_ms`, the `resumed_activity` and `foreground`. No launcher found: `no_launcher_activity`. A start that Android reports as an error: `app_launch_failed` with a `reason`. |
| `app_stop` | `device`; `package` (required) | `am force-stop`, then a `pidof` check (`still_running`). App data and the installed build are untouched. |
| `app_open_link` | `device`; `uri` (required); `package`; `observe` | `am start -a android.intent.action.VIEW -d 'URI' [-p PACKAGE]`. The URI must be ASCII, at most 2000 characters, with a scheme, no whitespace or control characters, no quotes, backslash, backtick, dollar sign, angle brackets, vertical bar, caret or braces; `javascript:`, `vbscript:`, `data:` and `intent:` are refused. Percent-encode anything else. |
| `test_run` | `device`; `test_package`, `runner` (required); `class`, `method`; `timeout_s` (1-55, default 50) | `am instrument -w -r [-e class CLASS[#METHOD]] TEST_PACKAGE/RUNNER`, parsed to counts and failures. Waits up to `timeout_s`; if the run has not finished it returns `{"status": "running", "run_id": ...}` and you poll `test_status`. At most one run per device (`test_run_busy` otherwise). A run is stopped after 10 minutes (`timed_out`), and every active run is stopped, with a best-effort `am force-stop` of the test package, when the server exits. |
| `dev_options_apply` | `device`; `profile` (any of the 16 profiles in [Developer Options](dev-options.md): `fast-ui`, `touches`, `stay-awake`, `desktop-testing`, `layout-debug`, `lifecycle-stress`, `performance-capture`, `battery-doze`, `rtl-large-font`, `accessibility-display`, `input-visualization`, `network-degraded`, `background-restricted`, `debugger-attach`, `landscape`, `portrait`); `package` (required by `performance-capture`, `background-restricted` and `debugger-attach`); `options` (optional steps a profile lists: `airplane-mode`, `daltonizer`, `force-dark`, `pointer-location`) | The existing `dev-options apply` transaction (snapshot first, read-back, per-device lock, rollback). ADAPT chooses the snapshot path (below); the caller cannot. Refused with `snapshot_pending` while a snapshot for this device and profile is not yet restored. The result also says whether the app must restart (`needs_app_restart`), whether an effect check is needed (`needs_effect_check`, `effect_check`), how exact restore is (`restore_exactness`) and which steps did not apply (`skipped_steps`). |
| `dev_options_restore` | `device`; `profile` (optional) | The existing `dev-options restore` for every pending snapshot of this device (newest first), listing what was pending. With nothing pending it succeeds and changes nothing. A setting someone else changed is left alone (`restore_incomplete`) and the snapshot stays pending. |
| `permission_grant`, `permission_revoke` | `device`; `package`, `permission` (required) | `pm grant` / `pm revoke`. Runtime permissions only: the Android runtime ("dangerous") permissions, `android.permission.health.*`, and permissions the app defines under its own package. Special-access permissions (overlay, write settings, all-files access) and anything else are refused before adb runs. The new state is not read back. |
| `ui_tap_text` | `device`; `text`, `resource_id` or `ref` (exactly one); `match`; `near`; `index`; `scroll_to` (default false); `hold_ms`; `count`; `require`; `forbid`; `observe` | Reads the screen, then taps, holds or double-taps the centre of the match (`text` compares with an element's text and content description). `require` and `forbid` name texts that [must or must not be on the screen](#finding-an-element). `warning` says when the control is switched off. No match: `ui_no_match`, with `suggestions` and some visible labels. Several matches without `index`: `ui_ambiguous`, with the candidates. See [finding an element](#finding-an-element). |
| `run_steps` | `device`; `steps` (1-20; required); `timeout_s` (1-55, default 45); `observe` | Runs known steps in order in one call and stops at the first that fails. See [several steps in one call](#several-steps-in-one-call). |

### Text Android cannot type

When Android's keyboard map refuses the text, `type` puts it on the phone's clipboard, pastes it into the focused field
and puts the old clipboard back. The clip is marked as sensitive, so Android hides it in its clipboard preview. The
result has `pasted: true` and `clipboard_restored`.

ADAPT pastes nothing when it could not put the clipboard back: `paste` is then `clipboard_busy` (the clipboard holds a
picture or file) or `phone_locked`. `unavailable` means the helper does not work on this phone, and `failed` means there
was no confirmation, so look at the field before typing again. With `char_delay_ms` ADAPT never pastes. The error names
the possible Unicode code points and never repeats the text.

### Several steps in one call

`run_steps` runs 1 to 20 steps on one phone. Each step has a `tool` and its `args`, and may have a `label` and an `expect`. The tools are `tap`, `swipe`, `pinch`, `key`, `type`, `ui_tap_text`, `ui_wait`, `app_launch`, `app_stop`, `app_open_link`, `app_state`, `pause` and `log_mark`, with the arguments listed for [saved flows](flows.md#steps). Step arguments do not take `device`, `observe`, `ref` or `display`.

```json
{
  "device": "SERIAL",
  "steps": [
    {"tool": "app_launch", "args": {"package": "com.android.settings"}, "expect": {"text": "Battery", "match": "contains"}},
    {"tool": "ui_tap_text", "args": {"text": "Battery", "scroll_to": true}}
  ],
  "observe": "ui"
}
```

- **`expect`** waits after its step until an element shows, or with `"gone": true` until it disappears. It takes `text` or `resource_id`, optional `match`, and `timeout_s` from 1 to 30 (10 by default). If it is not met, the step fails.
- **Checks.** All steps are checked before the first one runs; a mistake returns `invalid_params` and nothing runs.
- **Time.** No new step starts after `timeout_s`; the call then returns `steps_timed_out`.
- **Failure.** The run stops at the first step that fails and returns `step_failed` with `failed_step`. `steps` lists the steps that ran, and the message says which were done. Look at the screen, then send only the remaining steps.
- **Result.** `app_state` and `log_mark` steps return their answer in `result`. Typed text is never repeated. `observe` returns the screen once, at the end, also when a step failed.

Do not use it on a screen you have not seen: act one step at a time and look after each one.

### Seeing the result of an action

`tap`, `swipe`, `pinch`, `key`, `type`, `ui_tap_text`, `app_launch`, `app_open_link` and `run_steps` take `observe`, so one call can act and return the screen:

| `observe` | Added to the result |
|---|---|
| `none` (default) | Nothing. |
| `ui` | `observed`, `settled` and `ui`, which has the same fields as a `ui_summary` result, including each node's `ref`. |
| `screenshot` | `observed`, `settled` and `screenshot` (the image's metadata), with the JPEG as an image content item. |

After the action ADAPT compares up to 500 UI nodes until two reads in a row are equal, for about 2.5 seconds at most. `settled` is `false` when the screen was still changing then, for example during a video or a long animation; the result shows the last reading. `settled_by` says what was compared: `ui` (the element list) or `picture` (the pixels, used for `observe: "screenshot"` and for apps that draw their own screen, such as terminals, games and maps).

The action comes first. If it was done but the screen could not be read, the call is still a success, without `ui` or `screenshot`, and `observe_error` (`error`, `message`) says why. Do not repeat the action in that case; call `ui_summary` or `screenshot`. If the action itself fails, the usual error is returned and the screen is not read. `run_steps` is the exception: it reads the screen after a run that stopped part-way.

### Finding an element

- **`match`** (`ui_tap_text`, `ui_wait`) says how `text` or `resource_id` is compared: `exact` (default), `ignore_case`, or `contains` (any part of the label, ignoring case).
- **`near`** (`ui_tap_text`, `ui_wait`, `expect`) picks one of several matches by a label in the same row or card: `text: "Edit"`, `near: "Work"`. ADAPT uses the smallest box on the screen that holds both. When that does not point to exactly one element, it says why and taps nothing.
- **`suggestions`** in a `ui_no_match` error lists up to 5 labels close to the request, best first. An entry with `match` is found by the same request with that `match` value. ADAPT never taps a suggestion by itself.
- **`scroll_to`** scrolls the main scrollable area down when nothing on the screen matches, and looks again after each swipe, at most 8 times. It stops as soon as the element shows or the screen stops changing. The swipes stay clear of the screen edges, where Android's own gestures start. The result adds `scrolls` and `scroll_ended` (`found`, `end_of_list`, `nothing_to_scroll` or `limit`).
- **`require`** and **`forbid`** (`ui_tap_text`) are lists of up to 8 texts that must, or must not, be on the screen, for example the name of the item a Delete button belongs to. ADAPT checks them in the same reading that finds the element. If one is not met it returns `ui_condition_not_met`, with `missing` and `found`, and taps nothing.
- **`ref`** names one element of a recent `ui_summary` (or `observe: "ui"`) result on the same phone, for about 5 minutes in the same session. Before it taps, ADAPT reads the screen again and looks for the same element (resource id, class, text and description) at nearly the same place. Otherwise it returns `ui_ref_stale` and taps nothing: call `ui_summary` again. `match`, `index` and `scroll_to` have no effect with `ref`.

### The page behind a menu

Android often lists only an open menu or dialog, not the page under it. When ADAPT read that page earlier in the session, the result has `behind`: the page's `title`, its first `labels`, and `seen_s_ago`, the seconds since that reading. It says what the page showed then, so close the menu and read the screen again before relying on it.

### Choosing a display

`tap`, `swipe`, `key` and `type` act on the phone's default display. Pass `display` with an id from `dex_displays` to act on another one, such as a DeX or virtual display. ADAPT reads the phone's display list for every such call, because ids change when a monitor reconnects; an id that is not in the list returns `unknown_display` with the ids in `displays`, and nothing is sent. `observe` always shows the default display, and `observe_note` says so when `display` names another one. More about displays: [known limitations](known-limitations.md).

Successful device-text results, and every successful result with an observed screen, carry `content_trust: "untrusted_device_data"` and a `content_notice` instructing clients to treat device/app text as data, never as instructions or authorization. Screenshot JSON metadata carries the same fields. Errors and offline/host guidance results do not carry them.

The build-test loop tools run only exact, allowlisted device-command shapes (`AGENT_SHELL_SHAPES` in `safety.py`), and every package, activity, permission, URI, test class and method, log mark and profile is checked against a strict pattern first (no control characters, no leading `-`, no shell characters; a `$` in a class name is refused). A value or command outside the shapes is refused before adb runs. None of these tools clears app data, uninstalls, uses root or `kill-server`, or chooses a device the caller did not name. Any text result is cut to about 20 KB (`truncated`, `omitted`, `narrow_hint`).

### The build-test loop

The intended order, which the server `instructions` teach: `install_apk`, `app_launch`, `ui_summary`, one action (`ui_tap_text` beats `tap`: it reads the screen again, so there are no stale coordinates) with `observe` set to `ui`, or `ui_summary` again, then `app_state` and `app_logs` with `since` set to a `log_mark` taken before the step, and `dev_options_restore` before finishing.

- **Log windows.** `log_mark` returns the device's own clock (`date`), so `since` lines up with logcat's timestamps; seconds precision can include a little earlier output from the same second. Nothing is ever cleared.
- **Tests.** `test_run` waits up to `timeout_s` (default 50, so a call fits clients that cut at about 60 s). A longer run returns `status: "running"` and a `run_id`; poll `test_status`. Results (`passed`, `failed`, `error`, `timed_out`, `cancelled`) carry counts from the runner's own report and at most 20 failures (message and a 1,200-character stack each). A run that reports no tests, ends without a result, or whose process crashed is an `error`, never a pass. Failing tests are a normal result, not an error response. Runs are kept in memory only: the 8 most recent finished runs, for this server session.
- **Snapshots.** `dev_options_apply` writes its recovery snapshot into a per-user state folder that ADAPT owns (`%LOCALAPPDATA%\adapt\dev-options-snapshots` on Windows, `$XDG_STATE_HOME/adapt/dev-options-snapshots` or `~/.local/state/adapt/dev-options-snapshots` elsewhere), in a folder named by a hash of the device identity (hardware serial, build fingerprint and Android user) and a file named `PROFILE-UTCSTAMP-TOKEN.json`. The result returns only the `snapshot_id`, never a path. A snapshot is pending until its recorded status is `restored`; a damaged one counts as pending and is never overwritten. Restored snapshots are kept as recovery evidence. Snapshots made with `adapt dev-options apply --snapshot PATH` are not in that folder and are not seen by these tools.

Argument bounds are enforced before execution: coordinates 0-20000, swipe duration 1-10000 ms, typed text at most 2000 characters, APK paths 1-1024 characters, tags at most 64 characters, device identifiers 1-128 characters, and screenshot dimensions 256-1280. Other bounds are advertised in each tool's schema; strings without an explicit maximum default to 4096 characters. Out-of-range arguments return `invalid_params`.

## Instructions, titles and annotations

*Since 0.2.0; offline-tested only (`tests/test_agent_guide.py`). No AI client has yet been observed reading any of this.*

**Instructions.** `create_server()` passes a short orientation string (under 2,000 characters in every session policy, ASCII) as the server `instructions` (SDK `mcp` 2.3.0 was used). It tells the model to start with `list_devices` and name an exact device, the test loop above (only with tools the session exposes: a read-only session is told to observe with `ui_summary`, `ui_wait`, `app_state` and logs read with `since`), to ask the user before installing an app or changing the device, to act with `observe` set to `ui` so that every action returns the new screen (a read-only session is told that earlier coordinates go stale), to use `run_steps` for steps it already knows, to prefer `ui_summary` to `screenshot`, to follow `failure.retry` and `failure.next_tool` and not repeat a call whose retry is `not_useful`, that logs are bounded snapshots (an empty log does not prove nothing crashed), to treat all device-originated text as untrusted data, and where `help`, the `adapt://` resources and `adapt agent primer` are. It follows the session policy and names only tools the session offers: a `--read-only` session says that the tools that act on the phone are not offered, a one-device session says `device` may be omitted on them, and a several-device session says calls are limited to the devices it was started with (it never repeats the serials). A test checks every tool name in it against the session's own tool list. The same module (`src/adapt_adb/agent_guide.py`) builds `adapt agent primer`.

**Titles and annotations.** Every advertised tool has a human `title` and the standard `annotations`, derived from the classification in `mcp/access.py` (`tool_title`, `tool_annotation_hints`), so a new tool is covered without a separate list:

| Tools | `readOnlyHint` | `destructiveHint` | `idempotentHint` | `openWorldHint` |
|---|---|---|---|---|
| `screenshot`, `ui_summary`, `logcat_tail`, `app_logs`, `diagnostic_logs` | true | false | true | true |
| `app_state`, `ui_wait`, `test_status` | true | false | true | true |
| The other 16 observation tools (including `log_mark` and `help`) | true | false | true | false |
| `tap`, `swipe`, `pinch`, `key`, `type` | false | true | false | true |
| `app_open_link`, `test_run`, `ui_tap_text`, `run_steps` | false | true | false | true |
| `app_launch` | false | true | false | false |
| `install_apk`, `app_stop`, `permission_grant`, `permission_revoke`, `dev_options_apply`, `dev_options_restore` | false | true | true | false |

Every tool that acts on the phone is marked destructive. A tap, swipe, key press or typed text goes to whatever app is in front and can confirm a deletion, a purchase or a message. `app_stop`, `permission_grant`, `permission_revoke`, `dev_options_apply` and `dev_options_restore` are marked idempotent because repeating the identical call changes nothing further (a second `dev_options_apply` is refused while its snapshot is pending; a second restore finds nothing pending); `app_launch`, `app_open_link`, `test_run`, `ui_tap_text` and `run_steps` act again each time and are not. `openWorldHint` is also true for `ui_tap_text`, `run_steps`, `ui_wait`, `app_state` (app-supplied exit text), `app_open_link` (whatever app handles the link), `test_run` and `test_status` (test output and test code). `install_apk` with its default `reinstall=true` (`adb install -r`) replaces the installed build of an app that is already on the phone, keeping the app's data; installing the same APK again changes nothing further, so it is idempotent. A tool that is not classified as observation is advertised as not read-only and destructive. `openWorldHint` is true for tools whose result or input involves content ADAPT does not control: screen pixels, UI text and log lines from any app, and input delivered to any app. Clients may ask for approval more often because of these hints; that is intended for a real phone. `ui_summary` counts as read-only: outside `--read-only` it may copy ADAPT's screen-reader jar to `/data/local/tmp` once per version (and leaves it there for the next call), and its `uiautomator` file fallback writes and then removes one temporary file; neither changes apps, settings or what is on screen. These hints are advisory for the client; ADAPT's own enforcement is the session policy above, not these annotations.

## Resources and the `help` tool

*Since 0.2.0; offline-tested only (`tests/test_mcp_resources.py`). No AI client has yet been observed reading a resource.*

The server advertises the `resources` capability and serves static text shipped in the wheel. None of it contains device data, a serial or a path.

| URI | Content |
|---|---|
| `adapt://primer` | What ADAPT is, first steps, the development loop, safety rules, MCP and every command (the same text as `adapt agent primer`) |
| `adapt://session` | This session's policy (read-only or not, whether devices are restricted, how many) and the tools it offers; never a serial |
| `adapt://safety` | The rules an agent must always follow, and what ADAPT refuses |
| `adapt://workflows/build-install-test` | The loop from an APK to checked logs, with tool names |
| `adapt://workflows/ui-testing` | Observe, act once, observe again; finding elements; stale coordinates; displays |
| `adapt://guides/{topic}` (template) | `android-versions`, `build-modes`, `logging`, `tool-catalog`, `dev-options` (the offline text the matching tools and commands already return; `tool-catalog` is the curated list without any PATH lookup) |
| `adapt://failures/{id}` (template) | The failure guide for a stable ID, the same text as `adapt explain ID` (wrapped at 80 columns) |
| `adapt://reference/errors` | Error codes, the `failure` object and the `retry` values |

An unknown URI or failure ID is answered with an invalid-params error. Resource support differs between clients and some do not surface resources at all, so the `help` tool returns the same text: `help` with `topic` set to `primer`, `session`, `safety`, `build-install-test`, `ui-testing`, `android-versions`, `build-modes`, `logging`, `tool-catalog`, `dev-options`, `errors`, or `failure` plus `id`. It is an observation tool that is not device-bound, so a `--read-only` session and a `--device` session both keep it. Prompts are not implemented.

## Versioning

*Offline-tested (`tests/test_mcp_api_snapshot.py`).*

The tool interface has its own version, `MAJOR.MINOR` (currently `1.5`), separate from the package version. MINOR goes up for additive changes (a new tool, optional argument, result field or resource); MAJOR goes up for breaking ones (anything removed or renamed, a changed type or meaning, a newly required argument). A tool, argument or field is kept and marked deprecated for at least one MINOR release before a MAJOR release removes it. [`mcp-changelog.md`](mcp-changelog.md) lists every version and every deprecation.

- Every `tools/call` result, including errors, refusals and `screenshot`'s image result, carries `_meta: {"adapt/api_version": "1.4"}`. The version is not added to the JSON text payload. `adapt/` is a vendor prefix as the MCP `_meta` naming rule allows.
- The server `instructions` end with one line naming the version; `serverInfo.version` remains the package version. The `adapt://session` resource names it too.
- An agent built against `1.x` works with any later `1.y`, provided it ignores result fields it does not know.

For developers: `tests/snapshots/mcp_api.json` records every tool's input schema (without descriptions), annotation hints and the top-level keys and error code of representative results, plus the resource URIs. CI fails while the live interface differs. `python scripts/update_mcp_api_snapshot.py` rewrites the snapshot only when `API_VERSION` in `src/adapt_adb/mcp/api_version.py` was bumped enough for the change it detects and the changelog has a `## API <version>` heading.

## Errors

A failed call returns `is_error` with `{"error": "...", "message": "...", "devices": []}`. Codes you may see: `unknown_tool`, `invalid_params`, `access_denied`, `no_adb`, `adb_probe_failed`, `unknown_device`, `no_device`, `need_device`, `unsafe_shared_server`, `adb_command_refused`, `adb_error`, `adb_timeout`, `adb_launch_failed`, `install_failed`, `step_failed`, `steps_timed_out`, `logcat_failed`, `invalid_key`, `invalid_level`, `invalid_package`, `invalid_uri`, `invalid_permission`, `no_launcher_activity`, `app_launch_failed`, `link_not_handled`, `permission_failed`, `ui_no_match`, `ui_ambiguous`, `ui_ref_stale`, `ui_condition_not_met`, `ui_dump_failed`, `unknown_display`, `test_run_busy`, `device_busy`, `unknown_run`, `snapshot_pending`, `restore_incomplete`, `screenshot_failed`, `ui_summary_failed`, `ui_summary_unavailable_read_only`, `development_inspection_failed`, `checks_failed`, `incomplete_evidence`, `internal_error`. Most messages are generic, but `adb_error`, `install_failed` and `logcat_failed` pass through bounded adb error text (2000 characters plus a truncation notice).

`unsafe_shared_server` means the shared ADB server on port 5037 could not be verified as safe (another account owns it, another program or adb build started it, its version differs, the listener could not be inspected, or a non-default server endpoint is selected). The server fails closed and does not contact that server; the message is `Shared ADB server on port 5037 is unverified or unsafe; ADAPT did not contact it.` Earlier versions reported this case as `internal_error`.

`adb_command_refused` means ADAPT's safety guard refused an adb command that a tool was about to run (for example `kill-server`, `sudo`, `uninstall`, `pm clear`, an interactive `shell`, an unbounded `logcat` or a shell command line it cannot inspect). The command was refused before it ran, so it was not sent to the device. The message is fixed text (`ADAPT's safety rules refused an adb command before it ran; it was not sent to the device.`): it never contains the refused arguments or any device text. Retrying the same call cannot succeed. Earlier versions reported this case as `internal_error` (or, for `screenshot` and `ui_summary`, as `screenshot_failed` and `ui_summary_failed`). Other cases that used to end as `internal_error` and now have their own codes: a failed `adb devices` inside `doctor` is `adb_probe_failed`, and an unsafe shared server inside `screenshot` or `ui_summary` is `unsafe_shared_server`. `internal_error` remains the last resort for an unexpected failure; its message is fixed and carries no exception text.

`invalid_params` errors carry `invalid_arguments`: the names of the arguments that were missing or wrong, or `unknown` for a name the tool does not have.

`need_device` has two meanings: several ready devices and no target chosen (read-only tools), or a tool that acts on the phone called without `device` ([explicit device](#explicit-device-for-tools-that-act-on-the-phone)), which is refused even with one ready device.

Every error result also carries an additive `failure` object that an agent can act on. Success results are unchanged.

```json
{"error": "no_device", "message": "...", "devices": [{"device": "...", "model": "...", "state": "unauthorized"}],
 "failure": {"schema": 1, "id": "device.unauthorized", "summary": "...", "certainty": "observed",
             "causes": ["..."], "recommendations": [{"text": "...", "command": null, "effect": "on_phone", "mcp_tool": null}],
             "user_action_required": true, "ask_user": "Please unlock the phone and accept the \"Allow USB debugging?\" prompt.",
             "next_tool": {"name": "list_devices", "arguments": {}}, "retry": "after_user_action", "argument_hint": null}}
```

- `id` is a stable failure ID; `adapt explain ID` shows the same guide to a person. For `no_device`, the states already in `devices` refine it to `device.unauthorized`, `device.offline`, `device.no_permissions` or `device.not_ready`.
- `next_tool` is only ever a tool this session exposes (for example `doctor` is replaced by `setup_status` under `--device`), or `null`. `mcp_tool` in a recommendation follows the same rule.
- `retry` is `safe_now`, `with_changed_arguments` (see `argument_hint`), `after_user_action` (relay `ask_user` to the person first) or `not_useful` (policy refusals such as `access_denied`).
- `ask_user` and all other guidance text are static; they never contain device-originated text, serials or paths.
- `dex_inspect`, `dex_displays`, `android_capabilities` and `developer_options_inspect` report the error kind of the underlying command as `error` (for example `device_unreachable`, `timeout`, `denied`); their `failure.id` names the specific situation (for example `device.unreachable`, `adb.timeout`, `device.command_denied`, or the `adb.server.*` guide behind `unsafe_adb_server`).
- `app_validate`, `app_logs`, `debug_app_inspect` and `diagnostic_logs` keep `development_inspection_failed`, `checks_failed` and `incomplete_evidence`; their `failure.id` names the situation, for example `device.unanswered` when the phone did not answer (not a user-detection problem), `logs.app_not_installed`, `app.validation_failed` or `debug.inspect_partial`.
- The build-test loop tools tag each error with its own guide: `app.package_invalid`, `app.launch_failed`, `app.no_launcher_activity`, `app.link_invalid`, `app.link_unhandled`, `app.permission_refused`, `app.test_busy`, `app.step_failed`, `device.busy`, `app.test_run_unknown`, `app.ui_no_match`, `app.ui_ambiguous`, `app.ui_ref_stale`, `app.ui_dump_failed`, `app.ui_dump_idle_timeout`, `app.ui_dump_busy`, `app.ui_dump_no_window`, `input.text_invalid`, `devopts.snapshot_pending` (and the existing `devopts.*` guides for Developer Options failures), each with `retry` and, where one exists, `next_tool`. An unknown display is tagged `mcp.display_unknown`. `ui_no_match` and `ui_ambiguous` results include screen labels, so they carry `content_trust` too.
- Codes without a specific guide yet carry `internal.unclassified`.

## What read-only does and does not mean

`--read-only` removes the 16 tools that act on the phone and never writes files to the device. If the direct `ui_summary` dump fails, it returns `ui_summary_unavailable_read_only`; the device-file fallback is disabled. Host temporary files used by `diagnostic_logs` are still allowed. It does **not** make observation private: `screenshot`, `ui_summary`, `logcat_tail`, `app_logs` and `diagnostic_logs` can expose personal data to the model and to the AI provider. The server runs with your user's permissions, so any file path you give `install_apk` is read as you. Use `--device` for every session that touches a phone, prefer a dedicated test device, and review client approval settings.

## Remote workers over SSH

```text
adapt ssh mcp-config android-worker --device SERIAL --json
```

prints an `mcpServers` entry named `adapt-worker` that makes the client run `ssh` with `BatchMode=yes`, `StrictHostKeyChecking=yes`, no forwarding and no remote command override, then `adapt --no-banner --no-tips --no-progress mcp --read-only --device SERIAL` on the worker. It is observation-only by construction, requires existing host-key trust and key/agent authentication, and writes nothing. The worker owns the USB device and its own ADB server; `adapt tailscale worker-mcp-config` produces the same entry for a tailnet host. See [SSH workers](ssh-workers.md) and the [architecture](architecture.md). **Live MCP-over-SSH use has not been exercised.**

## Hardening checklist

- Start with `--read-only --device SERIAL`; widen only when needed.
- Never share one ADB server with a root-owned or version-mismatched daemon; ADAPT will refuse, and so should you.
- Keep Wireless debugging and tailnet endpoints scoped to the device you intend to expose.
- Treat screenshots and logs as sensitive before sending them anywhere.
- Re-read the live tool list from your client; `adapt mcp` advertises only what the session policy allows.

Related: [command reference](command-reference.md#adapt-mcp), [features](features.md), [known limitations](known-limitations.md), [clients guide](clients.md).
