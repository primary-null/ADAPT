# Command reference

Every visible `adapt` command with its exact flags, generated from the Typer command tree of this checkout and then annotated from the source modules. It covers **132 visible leaf commands in 20 groups** (the root plus 19 subcommand groups: 152 visible entries) and two hidden aliases. Run `adapt help-me --all` for the same inventory from an installed build.

This reference describes 0.10.0. 0.9.0 added `adapt flow run --pictures`. 0.8.0 added `adapt compare`. 0.7.0 added `adapt desktop test`, `adapt detect attest`, `adapt detect shizuku`, `adapt ota inspect`, `adapt logs bug-report`, `adapt logs bug-summary`, `adapt flow journey`, `adapt app heap`, `memory-trial`, `backup-check`, `functions`, `function-run`, `disable` and `restore-disabled`, `adapt app memory-limit`, `adapt app links`, `adapt input key` and the `adapt ports` commands. 0.6.0 added the `adapt desktop` and `adapt files` commands, `adapt dex open`, `adapt rapid run`, `adapt flow matrix`, `adapt dev-options explain-device`, and `adapt app memory-trend`, `native-check`, `trace-flow`, `network-trial`, `resilience` and `compat`. 0.5.0 added `adapt dex receiver-check`. 0.4.1 added `--no-ask` to `adapt dex receiver-start`. 0.4.0 added `adapt find`, `adapt record`, `adapt app crash`, `adapt app perf` and the `adapt flow` commands. 0.3.2 added `adapt mirror`. 0.3.1 added `adapt app uninstall`. 0.2.0 lacks `adapt upgrade`, `adapt stats` and `adapt input text`. 0.1.1 has 64 visible leaf commands: it lacks `adapt explain`, the `adapt agent` commands, `dev-options profiles`, `catalog` and `pixel-16kb-check`, and the four `adapt dex receiver-*` commands, and it differs in the behaviour noted *(since 0.2.0)* or *(since 0.3.0)* below.

Conventions: `SERIAL` is an exact ADB transport identifier; placeholders in capitals are yours to supply; example addresses use the RFC 5737 documentation range. Examples are syntax-checked against the source command tree and are **not** a claim that the workflow succeeded on any device. `--json` output is one JSON document on stdout; ADAPT writes banners, tips and progress to stderr and silences them for `--json`, MCP and non-interactive output.

## Contents

[Global options](#global-options) | [Environment](#environment-variables) | [Hidden aliases](#hidden-aliases) | [Root commands](#root-commands) | [adapt dev-options](#adapt-dev-options) | [adapt tools](#adapt-tools) | [adapt android](#adapt-android) | [adapt dex](#adapt-dex) | [adapt detect](#adapt-detect) | [adapt ota](#adapt-ota) | [adapt desktop](#adapt-desktop) | [adapt ssh](#adapt-ssh) | [adapt app](#adapt-app) | [adapt flow](#adapt-flow) | [adapt logs](#adapt-logs) | [adapt input](#adapt-input) | [adapt ports](#adapt-ports) | [adapt debug](#adapt-debug) | [adapt rapid](#adapt-rapid) | [adapt tailscale](#adapt-tailscale) | [adapt agent](#adapt-agent)

## Global options

Placed before the command: `adapt --no-banner doctor`.

| Flag | Effect |
|---|---|
| `--no-banner` | Hide the ASCII wordmark (or set `ADAPT_NO_BANNER=1`; `ADAPT_BANNER=0` also disables it). The banner goes to stderr only for human terminals and is never shown for `--json` or `mcp`. |
| `--no-tips` | Hide contextual usage tips for this invocation (or `ADAPT_TIPS=0`, or `adapt tips off`). |
| `--no-progress` | Disable the `adapting...` activity indicator (or `ADAPT_NO_PROGRESS=1`). |
| `--version` | Print `adapt <version>` on stdout and exit 0, without the banner, tips, progress output or any adb access. *(since 0.3.0)* A dev build adds its provenance: `adapt 0.3.0 (dev, commit abc1234, dirty, built 2026-12-01 from ~/src/ADAPT)`; running from a checkout without a build reads Git and says `running from source FOLDER`. A release, or a package built before provenance existed, prints the plain version. `adapt --version --json` prints `name`, `version`, `provenance` (`build`, `source_tree` or `unknown`), `release`, `commit`, `commit_short`, `dirty`, `build_date` and `source`. See [Release process](releasing.md#build-provenance). |

## Environment variables

| Variable | Used by |
|---|---|
| `ADAPT_ADB` (also `ADB_PATH`) | Explicit adb executable; checked first by every command and by MCP tools. |
| `ANDROID_SERIAL` | Default target for `adapt adb` only. |
| `ANDROID_HOME`, `ANDROID_SDK_ROOT` | Searched for `platform-tools`; never written to. |
| `ADAPT_FASTBOOT` | Explicit fastboot executable for `detect`. |
| `ADAPT_SSH` | Explicit OpenSSH client for `ssh` and worker commands. |
| `ADAPT_TAILSCALE` | Explicit Tailscale client for `tailscale` commands. |
| `ADAPT_NO_BANNER`, `ADAPT_BANNER`, `ADAPT_NO_PROGRESS`, `ADAPT_TIPS` | Presentation switches described above. |
| `ADAPT_CONFIG_DIR` | Directory holding `preferences.json`. |
| `ADAPT_FAILURE_GUIDANCE` | `full`, `short` or `off`: how much failure guidance a human sees on stderr (see [help](help.md#failure-guidance)). |
| `ADAPT_DEVICE_LEASES` | `0` lets several MCP sessions act on one phone at once (see [MCP access](mcp-access.md#sharing-a-phone-between-sessions)). |
| `ADAPT_UI_BACKEND` | `uiautomator` or `helper` forces one screen reader; the default `auto` tries the helper first. |
| `ADAPT_METRICS`, `ADAPT_STATE_DIR` | `ADAPT_METRICS=0` turns the local tool-call log off; `ADAPT_STATE_DIR` moves it (see [metrics](metrics.md)). |
| `ADAPT_DEBUG` | `1` shows the Python traceback for an unexpected internal error instead of the generic report. |

## Exit codes

There is no single table: each family reports its own codes, listed under the command. In general `0` is success, `1` a failure or refusal inside a typed workflow, `2` a refused request or partial/inconclusive evidence, and `3` an unsafe shared ADB server (`doctor`, `setup`, `everything`, `devices`, `adb`, `pair`, `connect`). Always read the report's `status` and `claim_boundary`/`note` fields rather than relying on an exit code alone.

*(since 0.2.0)* Failure guidance never changes an exit code or an existing key. Under `--json`, error payloads and reports that are refused, failed, partial or inconclusive gain an additive `failure` object whose `id` can be looked up with `adapt explain ID`; every `doctor` check carries `failure_id` (`null` when it passed or was skipped). The `dex receiver-*` commands follow the same rule: a refused, failed, `start_pending` or `stop_pending` report, and a `receiver-status` state of `unreadable`, `stale`, `unverified` or `not_working`, gain a `failure` object (`dexpc.native_receiver.*` for what ADAPT itself observed or refused, `dexpc.receiver.CODE` for a reason code the receiver recorded); a report that exits 0 but records a failure (a receiver that exited without recording a shutdown, or a phone attempt the running receiver recorded as failed) gains it too and adds only the `More:` line in human output. `receiver-status` still explains a recorded reason code in its own `last_failure` block. See [help](help.md#failure-guidance).

## Hidden aliases

Registered but omitted from `--help`; kept so existing scripts and the console keep working. They share their target's parameters exactly.

| Hidden command | Same as | Parameters |
|---|---|---|
| `adapt home` | `adapt console` | `--no-redraw` |
| `adapt give-me-everything` | `adapt everything` | `--yes`/`-y`, `--dry-run`, `--device`/`-s`, `--no-path`, `--json` |

## Root commands

Host setup, ADB transports, help, and the MCP server.

### `adapt console`

Open ADAPT's main screen, with Home/Back navigation and paged command screens.

**Effects.** Interactive terminal only; runs nothing until you choose a command.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `no_redraw` | `--no-redraw` | flag | no | off | Use an append-only console for screen readers or basic terminals. |

- Opens ADAPT's home screen: the fading ASCII wordmark, nine functional screens (Host/drivers/setup; Devices/wireless/Tailscale; Apps/developer testing; Displays/Samsung DeX; Tools/ROM workflows/Give Me Everything; AI/MCP/SSH workers; Rapid ADAPT; Logs/help/preferences; All commands), `H` Home, `B` Back, `N`/`P` page, `R` run a selected command.
- Running bare `adapt` in an interactive terminal opens this screen; in a non-interactive stream it prints help and exits 2.
- The console is a browser for existing commands: each selection executes the ordinary CLI command with its own confirmations.

```text
adapt console
adapt console --no-redraw
```

### `adapt everything`

Give Me Everything: detect all catalog tools and run supported confirmed setup/checks.

**Effects.** `--dry-run`: local PATH observation only. A real run may download Platform-Tools and scrcpy into user scope, update the user PATH (unless `--no-path`), and performs a read-only fastboot listing plus read-only inspections of explicit `--device` targets.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `yes` | `--yes` `-y` | flag | no | off | Approve the supported batch setup. Required with `--json` and in non-interactive shells. |
| `dry_run` | `--dry-run` | flag | no | off | Show scope and tool detection without downloads, writes, or device access. |
| `devices` | `--device` `-s` | text, repeatable | no |  | Also run read-only inspections on this exact device; repeat for several. No implicit target. |
| `no_path` | `--no-path` | flag | no | off | Do not update the user PATH during Platform-Tools setup. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. New batch execution requires --yes. |

- Batch of the **implemented** setup and check steps only: Platform-Tools (reuse or verified install), scrcpy (reuse or pinned install), host checks before and after, a fastboot transport listing, and per-device read-only inspection (`android`, `developer_options`, `dex`, `device_state`, `desktop`, `debug_selection`).
- Only 2 of the 17 catalog tools have an installer. The other 15 receive manual acquisition guidance and are reported as `located_unverified` or `manual_required`.
- Never installs system packages or drivers, syncs or builds ROM sources, unlocks, flashes, pairs, applies profiles, installs APKs, launches mirrors, or touches SSH/hypervisors.
- Not atomic: completed independent steps are kept if a later step fails.
- Exit codes: 0 completed, 1 failed, 2 completed with manual/skipped/partial steps (or refused), 3 blocked by an unsafe shared ADB server.

```text
adapt everything --dry-run
adapt everything --yes --no-path --json
adapt everything --yes --device SERIAL --json
```

### `adapt help-me`

Learn workflows or explore everything this installed ADAPT can do.

**Effects.** Offline. Reads the installed command tree.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `topic` | `TOPIC` (argument) | text | no |  | A command path or topic, for example `wireless` or `"dev-options apply"`. |
| `all_commands` | `--all` | flag | no | off | Show every registered command and option. |
| `json_output` | `--json` | flag | no | off | Emit the guide as JSON. |

- 92 authored help topics (commands plus `wireless`, `device_manager`, `udev`, `recheck`) each with a generic example and a boundary note. A topic view also lists its common failures.
- `--all` lists every registered command and option of the installed build. A failure ID (for example `adb.not_found`) shows the same guide as `adapt explain`. An unknown topic exits 2.

```text
adapt help-me
adapt help-me wireless
adapt help-me "dev-options apply"
adapt help-me --all --json
```

### `adapt explain`

Explain a failure: what happened, possible causes and what to try next. Runs nothing.

**Effects.** Offline. Reads the built-in failure guide registry only; no device, network or file access.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `query` | `QUERY...` (argument) | text, repeatable | no |  | A failure ID (`device.unauthorized`), a keyword (`5037`), or pasted error text. |
| `list_all` | `--list` | flag | no | off | List every known failure ID with a one-line summary. |
| `json_output` | `--json` | flag | no | off | Emit the explanation or list as JSON. |

- No query, or `--list`, lists every ID grouped by area. One match shows the full guide (all causes, all steps with platform labels, setup variations, help topic and docs path); several matches are listed.
- No match exits 2 (`{"error": "unknown_failure", "message": ...}` with `--json`). stderr stays empty for `--json`.
- Failing commands print `More: adapt explain ID` so the ID can be looked up later.

```text
adapt explain --list
adapt explain device.unauthorized
adapt explain "failed to authenticate"
adapt explain adb.server.unverified --json
```

### `adapt tips`

Enable or disable instructional tips without disabling errors or confirmations.

**Effects.** Writes a small preferences file only for `on`/`off`.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `mode` | `MODE` (argument) | text | no | `status` | `on`, `off` or `status` (default). `on`/`off` persist for the current OS user. |
| `json_output` | `--json` | flag | no | off | Emit preference status as JSON. |

- Tips are instructional text on stderr, shown only when stdin, stdout and stderr are all terminals; errors and confirmations are never suppressed. They are silent for `--json`, MCP and non-interactive output.
- Per-invocation overrides: `--no-tips` or `ADAPT_TIPS=0`. File: `%LOCALAPPDATA%\adapt\preferences.json` on Windows, `$XDG_CONFIG_HOME/adapt/preferences.json` (default `~/.config`) elsewhere; `ADAPT_CONFIG_DIR` relocates the directory.

```text
adapt tips
adapt tips off
adapt tips status --json
```

### `adapt doctor`

Locate adb, inspect port 5037 safety, OS prerequisites, and device states.

**Effects.** Read-only host inspection (adb discovery, port 5037 server probe, drivers/udev, `adb devices`). Interactive menu actions you select can change the host.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit machine-checkable JSON diagnostic report on stdout. |
| `fix` | `--fix` | flag | no | off | Print safe remediation commands only (never kills server, runs sudo, or wipes adbkey). |

- Checks: `adb_path`, `adb_version` (>= 34.0.0), `adb_origin`, `path_config`, `adb_server_5037`, Windows PnP driver state or Linux udev/plugdev, `android_home`, `adb_server_status`, `devices_state`.
- *(since 0.2.0)* `adb_version` warns, without failing, on Platform-Tools releases with a problem Google documents (36.0.1, 37.0.2, and 36.0.0 on Linux). `adb_server_status` is informational: it reports the running server's USB and mDNS backends and how many phones adb lists with wireless debugging (an entry can outlast the phone going to sleep), and it is skipped unless a verified server was already running.
- *(since 0.2.0)* `host.os` is `windows`, `debian` (Debian family, from `/etc/os-release`), `linux` (other Linux, with distribution-neutral advice) or `macos` (reported as unsupported). The toolchain checks report the `adb` that ADAPT's commands use and say when it is not on `PATH`. A distribution-packaged `adb` at or above 34.0.0 is a `warn`. On Linux, every listener on port 5037 in `/proc/net/tcp` and `/proc/net/tcp6` is checked. On Windows, a driver problem only on USB devices not confirmed as Android is a `warn`. Running as root or in an elevated Administrator session prints a warning in human output. The udev advice names the installed path of the `51-android.rules` file that ships in the wheel. Details: [doctor](doctor.md).
- Exit codes by precedence: **3** unsafe shared ADB server (not current-user-owned, root/system-owned, or version differs from the client), **1** missing/outdated toolchain, **2** device unauthorized/offline or missing USB permissions, **0** ok.
- `--fix` prints remediation commands only; it never kills the server, runs sudo or deletes the adb key.
- In an interactive terminal without `--json`, a `Next action` menu follows. Choosing `setup`, `udev` (which runs the sudo commands for the udev rules) or `wireless` performs that action; quit with `q`.

```text
adapt doctor
adapt doctor --fix
adapt doctor --json
```

### `adapt devices`

List connected devices via 'adb devices -l'.

**Effects.** Read-only `adb devices -l` after the shared-server preflight.

No parameters.

- One phone can appear twice (USB and Wi-Fi). Choose an exact identifier for device commands.
- Exit 1 if adb is missing, 3 if the preflight refuses.

```text
adapt devices
```

### `adapt setup`

Download and configure official Google platform-tools in user scope.

**Effects.** Downloads Google's official Platform-Tools archive from `dl.google.com` into user scope and may update the user PATH. Never touches `ANDROID_HOME`, system paths or other ADB installations.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `yes` | `--yes` `-y` | flag | no | off | Run without the confirmation prompt (the prompt only appears in an interactive terminal). |
| `dry_run` | `--dry-run` | flag | no | off | Report planned download and PATH actions without mutating host state. |
| `no_path` | `--no-path` | flag | no | off | Unpack platform-tools without modifying user PATH. |
| `json_output` | `--json` | flag | no | off | Emit machine-checkable JSON setup report on stdout. |
| `force` | `--force` `-f` | flag | no | off | Force download and unpack even if adb is already usable. |
| `isolated` | `--isolated` | flag | no | off | Unpack into isolated ~/.android/platform-tools directory. |
| `sha256` | `--sha256` | text | no |  | Expected SHA-256 of the archive. A mismatch always fails. Without it ADAPT looks up Google's repository metadata digest (SHA-256, or SHA-1 fallback) and refuses to continue if none is found. |

- Targets: Windows `%LOCALAPPDATA%\Android\platform-tools`; Linux `~/.local/share/android/platform-tools`; `--isolated` uses `~/.android/platform-tools` on both.
- Order: *(since 0.2.0)* refuse on an unsupported host (macOS, `unsupported_platform`) -> port 5037 preflight (aborts with exit 3 on an unsafe server) -> noop if a healthy adb (>= 34.0.0) is already first on `PATH` and `--force` is absent -> *(since 0.2.0)* if setup's own install folder already holds a healthy adb that is not on `PATH`, add that folder to `PATH` after confirmation without downloading (`path_registered`; `noop_already_installed` with `--no-path`) -> Linux architecture check (`unsupported_architecture` unless x86-64) -> `--dry-run` report -> confirm (a prompt on interactive terminals; non-interactive runs stop here unless `--yes` is given) -> download, digest check, safe zip extraction (path traversal and size limits), staged adb version check, atomic swap -> PATH update.
- The archive digest is mandatory: explicit `--sha256`, else Google's repository metadata. A mismatch always fails.
- PATH update: Windows user `Path` (HKCU); Linux a managed block appended to `~/.profile`. Skipped by `--no-path`.
- Exit codes follow `doctor` (0/1/2/3); an exception exits 1. *(since 0.2.0)* When setup did what was asked (installed, registered on `PATH`, or nothing needed) and the toolchain checks pass, it exits 0 even if USB-permission or device findings remain; those stay in the printed report and in the JSON `status`, `doctor_status` and `doctor_exit_code` fields. An unsafe shared server found after setup still exits 3. `--dry-run` keeps the doctor pre-check's code. When setup did not do what was asked (aborted, failed, or refused for the platform or architecture), a healthy pre-check's exit 0 becomes 1; in 0.1.1 an aborted setup keeps the pre-check's code. It installs no USB drivers and no system packages.

```text
adapt setup --dry-run
adapt setup --yes --isolated --no-path
adapt setup --sha256 HEX_DIGEST --json
```

### `adapt upgrade`

*(since 0.3.0)* Install a new ADAPT build with uv without breaking the running one.

**Effects.** Changes your computer: replaces uv's `adapt-adb` tool environment and its `adapt` command. With `--stop-servers` it stops the ADAPT processes it listed, and nothing else. Never touches a device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `from_path` | `--from` | text | no |  | Install from this ADAPT checkout folder or `adapt_adb-*.whl` file. |
| `version` | `--version` | text | no |  | Install this GitHub release, such as 0.1.1. |
| `extras` | `--extras` | text | no | `mcp` | Optional extras, comma-separated; empty for none. |
| `stop_servers` | `--stop-servers` | flag | no | off | Stop the running ADAPT processes it lists (only those), then upgrade. |
| `dry_run` | `--dry-run` | flag | no | off | Print the plan, running ADAPT processes and commands; change nothing. |
| `json_output` | `--json` | flag | no | off | Print the plan or result as JSON. |

- Source: `--from` or `--version` (not both). With neither it rebuilds from the folder the current install came from, if that folder still exists, or else installs the newest GitHub release that has a wheel. Releases always come from their GitHub address, never by name from a package index. ADAPT downloads the wheel to `adapt-releases` beside uv's tool folder and checks it against the release's `SHA256SUMS.txt` before it stops or moves anything; if it does not match, or the release has no checksum for it, nothing changes (exit 1).
- The install location is uv's own answer (`uv tool dir`, `uv tool dir --bin`), so `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR` apply. uv must be on `PATH`; ADAPT never pip-installs into uv's tool folder.
- Running ADAPT: processes whose program is the `adapt` shim or lives in the tool environment, or a Python whose script is one of those (Windows: `Get-CimInstance Win32_Process`; Linux: `/proc`; macOS: `ps`). This command, its parents and its children are left out. Each is reported with its pid, command (`adapt mcp ...`) and the two programs above it, such as the AI client. A program that only mentions the folder never matches.
- With running ADAPT processes and no `--stop-servers`, it refuses (exit 2) and names them. With `--stop-servers` it checks each pid again, stops children before parents and waits up to 15 s; any left running stop the upgrade (exit 1) before anything else changes.
- Steps: move the `adapt` command and then its tool environment aside (if a file stays in use for 20 seconds, both go back and nothing has changed); `uv tool install --force --reinstall-package adapt-adb SPEC`; check `adapt --version` and `python -c "import adapt_adb, adapt_adb.cli"` (plus `mcp` with that extra); delete the old environment, or on failure put it and the shim back and check the old one again.
- On Windows, when it runs from the install it replaces, a helper (a copy of `upgrade.py` run by the base Python with `-I`) does the steps after this command has exited, because the running `adapt.exe` locks the install. The command exits 0 once the helper has started; the helper prints its result in the same terminal after the prompt returns and writes `upgrade.log` and `result.json` in a temporary folder it names. On Linux and macOS it runs in the foreground.
- The result names the previous version and how to go back (`adapt upgrade --from ...` or `--version ...`, and the equivalent `uv tool install` command). If both the new and the old install fail their checks, it keeps the old environment and prints the recovery command.
- Exit codes: `0` upgraded, planned (`--dry-run`) or handed to the helper; `1` the install, its checks or stopping servers failed; `2` refused (running servers, no uv, a bad `--from` or `--version`).

```text
adapt upgrade --dry-run
adapt upgrade --from PATH_TO_CHECKOUT
adapt upgrade --version X.Y.Z --stop-servers
adapt upgrade --dry-run --json
```

### `adapt stats`

*(since 0.3.0)* Summarise your computer's MCP tool-call log.

**Effects.** Reads local files only; no phone or network. `--clear` deletes the log's two files after asking.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `days` | `--days` | integer (min 0) | no | 7 | Only calls from the last N days (0 = everything kept). |
| `tool` | `--tool` | text | no |  | Only this MCP tool, for example ui_summary. |
| `as_json` | `--json` | flag | no | off | Print a machine-readable summary (has a `schema` field). |
| `clear` | `--clear` | flag | no | off | Delete the metrics files (nothing else) instead of summarising. |
| `yes` | `--yes`, `-y` | flag | no | off | With --clear: do not ask for confirmation. |

What is recorded, what never is, and how to turn it off: [metrics](metrics.md).

```text
adapt stats
adapt stats --days 30
adapt stats --tool ui_summary --json
```

### `adapt mcp`

Start the ADAPT stdio MCP server.

**Effects.** Starts a long-running local stdio server; no network listener. Tools run ADB as the current OS user.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `read_only` | `--read-only` | flag | no | off | Expose inspection tools and deny interaction/install calls. |
| `device` | `--device` | text, repeatable | no |  | Restrict the session to this exact transport; repeat to allow several. Blank, whitespace-padded, control-character or `-`-prefixed values exit 2. |

- Requires the `mcp` extra (`adapt-adb[mcp]`; from a checkout, `pip install -e ".[mcp]"`); without it the command prints an install hint and exits 2.
- `--read-only` exposes the 24 observation tools; `--device` pins exact targets and requires `device` on the 30 device-bound tools, except that a session started with exactly one `--device` lets the 15 tools that act on the phone omit it. *(since 0.2.0)* Without `--device`, the tools that act on the phone (`tap`, `swipe`, `key`, `type`, `install_apk`, `app_launch`, `app_stop`, `app_open_link`, `test_run`, `dev_options_apply`, `dev_options_restore`, `permission_grant`, `permission_revoke`, `ui_tap_text`, and `run_steps` since 0.4.0) still need `device` and never pick one; in 0.1.1 they use the only ready device. Error results carry a `failure` object. See [MCP access](mcp-access.md).
- Never prints a banner, tips or progress to stdout; logging goes to stderr. Do not run it expecting an interactive prompt.
- *(since 0.2.0)* The server sends short orientation `instructions` at initialization (built by `adapt_adb/agent_guide.py`, the module behind `adapt agent primer`) and advertises a `title` and the standard annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) on every tool, derived from the observation/acting classification in `mcp/access.py`. Offline-tested only; no AI client has been observed reading them. The server also serves static `adapt://` resources and the `help` tool (see [MCP access](mcp-access.md#resources-and-the-help-tool)); prompts are not implemented.

```text
adapt mcp --read-only
adapt mcp --read-only --device SERIAL
codex mcp add adapt -- adapt mcp --read-only
```

### `adapt adb`

Pass remaining arguments through to the resolved adb binary.

**Effects.** Runs one guarded adb command as the current user.

Takes the remaining arguments as the command to pass through (unknown options are accepted and forwarded).

No parameters.

- Everything after `adb` is passed through after safety validation. ADB global options accepted before the command: `-s`/`--serial`, `-d`, `-e`, `-t`, `-H`, `-P`, `-L`, `-a`, `--exit-on-write-error`. A `--` separator is optional.
- Refused: `kill-server`, anything starting with `sudo`, `uninstall`, `shell pm clear|uninstall`, `shell cmd package clear|uninstall`, bare `shell` (interactive), `logcat` without `-d` or `-t`, and adb's own never-ending commands (`track-devices`, `track-app`, `track-jdwp`, `mdns track-services`). There is no confirmation flag: use direct adb for deliberate destructive operations. Device commands sent with `shell`, `exec-out` or `exec-in` must be one plain command: shell operators, nested interpreters other than `sh -c`, and opaque command wrappers such as `env`, `xargs` or `find -exec` are refused, while `run-as`, `timeout N` and `su` are allowed and the command inside them is checked the same way.
- Shell payloads containing unquoted `; | & < > $` backtick or newlines, shell indirection (`sh`, `bash`, `eval`, `source`), or more than two nested `sh -c` are rejected because their effect cannot be inspected. Shell commands time out after 60 seconds.
- Target selection for device commands: explicit `-s`/`--serial` (or `ANDROID_SERIAL`) must name a device in state `device`; with no selector exactly one ready device is required and is pinned with `-s`. Host-only commands (`version`, `help`, `start-server`, `devices`, `connect`, `disconnect`, `pair`, `mdns`, `server-status`, `host-features`) skip device selection.
- Exit 1 on refusal/target errors, 3 if the shared-server preflight refuses (including a non-default server endpoint), otherwise adb's exit code.

```text
adapt adb version
adapt adb -s SERIAL shell getprop ro.build.version.release
adapt adb -s SERIAL logcat -d -t 200
```

### `adapt pair`

Pair with an Android device over Wi-Fi (official adb pair).

**Effects.** Authorizes this PC with a phone's Wireless debugging pairing endpoint (`adb pair`); not a connection.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `endpoint` | `ENDPOINT` (argument) | text | unless `--qr` |  | ip:pairing-port from Developer options -> Wireless debugging -> Pair with pairing code. |
| `code` | `CODE` (argument) | text | no |  | Pairing code. If omitted in a terminal ADAPT prompts without echo. A code given here is visible in process listings. |
| `qr` | `--qr` | flag | no | off | Pair by scanning a one-time QR code shown in this terminal. Needs Platform-Tools 37.0.3 or newer. |

- Android 11+ only. The pairing endpoint (`IP:PAIR_PORT`) and the connection endpoint are different ports and both change.
- ADAPT passes the code to adb on stdin, 30 second timeout, and treats the result as success only when adb prints `Successfully paired to`.
- `--qr` runs adb's own `adb pair --qr` in an interactive terminal, for at most 180 seconds. The QR code holds a one-time pairing secret, so ADAPT neither captures nor stores it, and refuses scripts and redirected output. Because the output is not captured, ADAPT reports only that adb finished: confirm with `adapt devices`. It cannot be combined with an endpoint or code. Offline-tested; no phone has been paired this way through ADAPT yet.

```text
adapt pair --qr
adapt pair 192.0.2.10:PAIR_PORT
```

### `adapt connect`

Connect to an Android device over Wi-Fi (official adb connect).

**Effects.** Runs `adb connect` to one endpoint after the shared-server preflight.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `endpoint` | `ENDPOINT` (argument) | text | yes |  | ip:connect-port from Wireless debugging screen (default port 5555 if :port omitted). |

- Use the connection endpoint from the main Wireless debugging screen. Port 5555 is assumed if `:port` is omitted (legacy listeners). Success requires `connected to` / `already connected to` in adb's output.

```text
adapt connect 192.0.2.10:CONNECT_PORT
```

### `adapt find`

*(since 0.4.0)* Find phones advertising wireless debugging on every local IPv4 adapter.

**Effects.** Runs `adb devices` and `adb mdns services`, and sends mDNS questions on the local network. With `--connect`, runs `adb connect` for phones that are not ready.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `connect` | `--connect` | flag | no | off | Run adb connect for found phones that adb does not already list as ready. |
| `serial` | `--serial` `-s` | text | no |  | Limit discovery and connection to one phone's hardware serial. |
| `timeout` | `--timeout` `-t` | number (1-15) | no | 5.0 | Listening time in seconds (1-15); stops early after 2 s of quiet once a phone answers. |
| `json_output` | `--json` | flag | no | off | Print one JSON object on stdout. |

- Finds phones that are already paired with your computer. It never pairs, changes nothing on the phone and never restarts the ADB server.
- Exit 0 found or connected, 1 not found with `--connect` or a failed connection, 2 bad options, 3 unsafe shared ADB server. Details: [finding phones](finding-phones.md).

```text
adapt find
adapt find --connect --serial SERIAL
adapt find --json
```

### `adapt mirror`

Show and control one device's screen in a window: phone, tablet or watch.

**Effects.** Without `--yes`, reads the Android version, model and device type. With `--yes`, launches one scrcpy window, which copies its server to the device while it runs.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB target from adapt devices. Never inferred. |
| `view_only` | `--view-only` | flag | no | off | Show the screen without sending clicks or keys. |
| `scrcpy` | `--scrcpy` | path | no |  | Explicit scrcpy executable path. |
| `yes` | `--yes` `-y` | flag | no | off | Open the window. Without it, only preview. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Needs Android 5 or newer and scrcpy 2.0+. Sound is not forwarded. Exit 0 for a preview or a window that is still running after 4 seconds, 2 otherwise. The picture itself is not checked. Close the window to stop.

```text
adapt mirror -s SERIAL
adapt mirror -s SERIAL --yes
```

### `adapt record`

*(since 0.4.0)* Record a bounded 1-60 s MP4 video of one device's screen without overwriting local files.

**Effects.** Records on the device, copies the video to your computer and deletes the copy on the device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `output` | `--output` `-o` | path | yes |  | New local .mp4 file path to create; existing files are never overwritten. |
| `device` | `--device` `--serial` `-s` | text | no |  | Exact ADB transport from `adapt devices` (required; recording acts on the device). |
| `duration` | `--duration` `--seconds` | integer | no | 10 | Recording time limit in seconds (1-60). |
| `bit_rate` | `--bit-rate` | integer | no | 4000000 | Video bit rate in bits per second (100000-50000000). |
| `package` | `--package` | text | no |  | Optional application ID being tested (screenrecord captures the entire visible screen). |
| `json_output` | `--json` | flag | no | off | Emit one JSON object with `schema` on stdout. |

- The file must not exist yet; ADAPT never overwrites one. The video shows everything on the screen. Details: [recordings](app-evidence.md#adapt-record).

```text
adapt record -s SERIAL --output clip.mp4
adapt record -s SERIAL --output clip.mp4 --duration 30 --json
```

### `adapt compare`

Show what changed between two pictures, or between two folders of pictures.

**Effects.** Reads pictures on your computer. With `--output` it saves new pictures in a new folder. No device is contacted.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `before` | argument | path | yes |  | The older picture, or a folder of pictures. |
| `after` | argument | path | yes |  | The newer picture, or a folder of pictures. |
| `output` | `--output` | path | no |  | New folder for before and after pictures with the changes outlined. |
| `ignore` | `--ignore` | text | no |  | Area to leave out, as `X1,Y1,X2,Y2` in pixels, such as a clock. Repeatable. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Exit codes: 0 nothing visible changed; 1 something changed; 2 the pictures could not be compared. See [Compare pictures](compare.md).

```text
adapt compare before.png after.png
adapt compare old-pictures new-pictures --output changes --ignore 0,0,960,48
```

### `adapt guide`

Print official Google/AOSP tool recommendations and best practices.

**Effects.** Offline text.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `topic` | `TOPIC` (argument) | text | no |  | `testing`, `rom`, `ai` or `wireless`; omit or `all` to list. |

- Short official-tooling notes for four topics.

```text
adapt guide
adapt guide wireless
```

## `adapt dev-options`

Inspect and reversibly apply bounded Developer Options profiles. 6 commands.

### `adapt dev-options inspect`

Read allowlisted Developer Options and detect the device's maker layer without changing it.

**Effects.** Read-only: 13 allowlisted settings through `settings get`, plus the detection reads (`getprop`, `getconf PAGE_SIZE`, `pm list features`, `dumpsys device_policy`).

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit ADB target serial. |
| `json_output` | `--json` | flag | no | off | Emit JSON only. |
| `all_entries` | `--all` | flag | no | off | Also read every catalog entry with an allowlisted read command for this device's API and maker layer (bounded: 10 s per command, 60 s in all, 256 characters per value). |

- Settings (table/key): developer_mode `global/development_settings_enabled`, usb_debugging `global/adb_enabled`, wireless_debugging `global/adb_wifi_enabled`, stay_awake `global/stay_on_while_plugged_in`, window/transition/animator duration scales `global/*_scale`, show_touches `system/show_touches`, pointer_location `system/pointer_location`, dont_keep_activities `global/always_finish_activities`, show_background_anrs `secure/anr_show_background`, freeform_windows `global/enable_freeform_support`, force_desktop `global/force_desktop_mode_on_external_displays`.
- JSON keys: `ok`, `command`, `target_serial`, `device`, `settings`, `note`, `detection` (`oem`, `manufacturer`, `brand`, `api_level`, `samsung`, `pixel`, `build_type`, `page_size`, `form_factor`, `device_admin`, `transport`, `emulator_hint`, `guidance`, `unread`) and, with `--all`, `catalog_reads`.
- Missing and denied reads are reported explicitly; a stored value is not proof an OEM honors it. The One UI version property is not documented by Samsung.

```text
adapt dev-options inspect -s SERIAL --json
adapt dev-options inspect -s SERIAL --all
```

### `adapt dev-options explain-device`

See the Developer options that apply to one device: each stored value and how it can be changed.

**Effects.** Reads the device. Changes nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB target serial. |
| `section` | `--section` | text | no |  | Only sections containing this text, ignoring case. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Each option is `set`, `not set`, `empty`, `denied`, `unreadable`, `timed out` or `not readable by ADAPT`. Names of apps, accounts, networks and devices are hidden.
- A stored value does not prove that the option has an effect. See [Developer options](dev-options.md#explain-the-catalog-for-a-phone).

```text
adapt dev-options explain-device -s SERIAL --section Input
```

### `adapt dev-options profiles`

List every profile and whether this device is eligible, from read-only facts.

**Effects.** Read-only: `getprop` reads and the device identity; it contacts the phone.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit ADB target serial. |
| `package` | `--package` | text | no |  | Optional app id, to see which per-app steps would apply. |
| `json_output` | `--json` | flag | no | off | Emit JSON only. |

- JSON keys: `ok`, `command`, `target_serial`, `detection`, `unread`, `profiles`, `note`. Each profile has `name`, `description`, `min_api`, `max_api`, `oem`, `oem_caveats`, `package` (`none`, `optional`, `required`), `options`, `mechanisms`, `steps`, `needs_reboot`, `needs_app_restart`, `needs_effect_check`, `effect_check`, `refuses_wireless_adb`, `restore_exactness`, `approximate_restore`, `notes`, `omitted_steps`, and the verdict: `eligible`, `reasons` (hard blockers with a `code`), `warnings`, `needs_package`, `skipped_steps`.
- Eligibility is not proof the device honours a profile.

```text
adapt dev-options profiles -s SERIAL --json
```

### `adapt dev-options apply`

Apply a bounded profile after persisting its original values.

**Effects.** Writes only the allowlisted entries of one profile, after exclusively creating a recovery snapshot.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `profile` | `--profile` | text | yes |  | A profile name; list them with `dev-options profiles`: `fast-ui`, `touches`, `stay-awake`, `desktop-testing`, `layout-debug`, `lifecycle-stress`, `performance-capture`, `battery-doze`, `rtl-large-font`, `accessibility-display`, `input-visualization`, `network-degraded`, `background-restricted`, `debugger-attach`. |
| `serial` | `--serial` `-s` | text | yes |  | Explicit ADB target serial. |
| `snapshot` | `--snapshot` | path | yes |  | New recovery snapshot path. Created exclusively (mode 0600); an existing file is refused. |
| `package` | `--package` | text | no |  | App id for profiles with per-app steps (required by `performance-capture`, `background-restricted` and `debugger-attach`; optional for `battery-doze` and `rtl-large-font`). |
| `option` | `--option` | text, repeatable | no |  | An optional step the profile lists (`daltonizer`, `force-dark`, `pointer-location`, `airplane-mode`). |

- Original profiles: `fast-ui` (three animation scales to 0), `touches` (`show_touches=1`), `stay-awake` (ORs the USB bit `2` into `stay_on_while_plugged_in`, preserving AC/wireless bits; refuses values outside 0-15), `desktop-testing` (`enable_freeform_support=1`, `force_desktop_mode_on_external_displays=1`; requires observed API 29-37; may need a manual reboot). The other ten are described in [Developer Options](dev-options.md).
- The snapshot (schema 2) binds device serial, build fingerprint and Android user plus the package, options, API level and transport, and is written before the first write; every write is read back and a failure rolls back what was applied. Stay-awake requires USB power and does not unlock the phone.
- Refused before any write: an unknown profile or option, a missing or invalid package, an API level outside the range, and a wireless or TCP transport for `battery-doze` and `network-degraded`.
- Property changes take effect when the app restarts. The output ends with the claim boundary: what was not established, which profiles need an effect check and where restore is approximate.
- There is no `--json` flag. Exit 1 on any failure.

```text
adapt dev-options apply --profile stay-awake -s SERIAL --snapshot stay-awake.json
adapt dev-options apply --profile debugger-attach -s SERIAL --snapshot debug.json --package com.example.app
adapt dev-options apply --profile input-visualization -s SERIAL --snapshot input.json --option pointer-location
```

### `adapt dev-options restore`

Restore a matching snapshot without overwriting external changes.

**Effects.** Restores the original values recorded in the snapshot (schema 1 or 2), under a per-device lock.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit ADB target serial. |
| `snapshot` | `--snapshot` | path | yes |  | Snapshot written by `apply`. |
| `accept_uncertain` | `--accept-uncertain` | flag | no | off | Also restore an entry whose write was interrupted before it was recorded, only when the device holds exactly the value ADAPT intended to write. |

- Refuses when device/build/user identity differs. An entry is restored only if it still equals the value the profile applied; an entry already at its original value is skipped; anything else is a conflict. Any conflict aborts before changing anything, retains the snapshot and exits 1.
- Best-effort: restore is explicit and not an automatic session supervisor. Doze, `compile --reset` and app ops are restored approximately. No `--json` flag.

```text
adapt dev-options restore -s SERIAL --snapshot stay-awake.json
```

### `adapt dev-options catalog`

List the curated Developer Options catalog (offline, no device).

**Effects.** None: reads a packaged JSON file.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit JSON only. |
| `layer` | `--layer` | text | no |  | `aosp`, `pixel`, `samsung` or `adb_control`. Exit 2 for any other value. |
| `api` | `--api` | integer | no |  | Only entries present at this Android API level. |

- 216 entries: read-only, reversible shell changes (some used by a profile), "do this on the device" entries and never-automate entries, each with sources and a confidence. Nothing in it was run on a device by ADAPT.

```text
adapt dev-options catalog --layer samsung --api 34
adapt dev-options catalog --json
```

### `adapt dev-options pixel-16kb-check`

Read the page size and show how to test 16 KB pages safely (changes nothing).

**Effects.** Read-only: `getconf PAGE_SIZE` and maker detection.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit ADB target serial. |
| `json_output` | `--json` | flag | no | off | Emit JSON only. |

- JSON keys: `page_size`, `uses_16kb_pages`, `oem`, `api_level`, `pixel`, `guidance`, `never_automated`, `unread`, `claim_boundary`. The Pixel "Boot with 16KB page size" option needs an unlocked bootloader and wipes the device; ADAPT never changes it.

```text
adapt dev-options pixel-16kb-check -s SERIAL --json
```

## `adapt files`

Copy files between your computer and a phone, without replacing anything. A taken name becomes `name (1)`. Every copy is compared by size and SHA-256 before it is kept.

### `adapt files get`

Copy files from the phone to your computer: by name, or the newest ones.

**Effects.** Writes the copied files on your computer. Changes nothing on the device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `names` | argument | text | no | newest file | Names in the phone's Download folder. |
| `latest` | `--latest` | integer | no | 0 | Copy this many of the newest downloads, photos and screenshots. |
| `to` | `--to` | path | no | `Downloads\ADAPT` | Folder on your computer. |
| `show` | `--show` | flag | no | off | Open the folder with the file selected, ready to drag. |
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target. Needed only when several phones are connected. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Windows marks the files as downloaded, and ADAPT never opens them.

```text
adapt files get
adapt files get report.pdf
adapt files get --latest 3 --show
```

### `adapt files list`

List the files in the phone's Download folder, newest first.

**Effects.** Reads the device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target. Needed only when several phones are connected. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

### `adapt files send`

Copy files from your computer to the phone's Download folder.

**Effects.** Writes the copied files on the device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `paths` | argument | path | yes |  | Files on your computer. |
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target. Needed only when several phones are connected. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- One copy is limited to 100 files and 4 GB. Put a folder in a ZIP file first.

```text
adapt files send photo.jpg report.pdf
```

### `adapt files shelf`

Open the shelf: the phone's newest files in a small window, ready to drag to your computer. Windows only.

**Effects.** Opens a window on your computer that reads the device. Copying from it writes files on your computer; dropping files on it writes them to the phone's Download folder.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target. Needed only when several phones are connected. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- It stands beside the phone's open desktop and closes with it. Without a desktop it is a window of its own.
- It lists the newest 100 downloads and the newest 100 photos and screenshots, and updates by itself.
- A file that reached the Download folder in the last 24 hours is listed by when it arrived, even if its own date is older.
- A dragged file is copied when you let go of it, then checked by size and SHA-256. Windows marks it as downloaded.
- File Explorer copies in the background. Other programs can stand still until a large file has arrived; for those, copy it to your computer first.
- The shelf only copies. It cannot move, change or delete anything on the phone.

```text
adapt files shelf
```

## `adapt tools`

Curated tool catalog, goal plans and the verified scrcpy installer. 4 commands.

### `adapt tools list`

List curated tools and observe their candidates on the current PATH.

**Effects.** Offline catalog plus PATH lookups of candidate executables.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `goal` | `--goal` | text | no |  | One of `testing`, `mirroring`, `remote-worker`, `aosp-build`, `lineage-build`, `image-inspection`. |
| `json_output` | `--json` | flag | no | off | Emit machine-readable JSON only. |

- 17 tools, 6 goals. A PATH hit shows a location only: no version, provenance or branch compatibility check, and nothing is executed.

```text
adapt tools list
adapt tools list --goal mirroring --json
```

### `adapt tools info`

Show provenance, license, acquisition, and PATH observation for a tool.

**Effects.** Offline catalog record plus a PATH lookup.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `tool` | `TOOL` (argument) | text | yes |  | Catalog ID, or alias `adb`, `fastboot`, `ssh`, `sdkmanager`, `python3`, `javac`. |
| `json_output` | `--json` | flag | no | off | Emit machine-readable JSON only. |

- Shows purpose, source, license, acquisition guidance and dependency hints.

```text
adapt tools info scrcpy
adapt tools info fastboot
```

### `adapt tools plan`

Explain missing tools and acquisition boundaries without changing the host.

**Effects.** Explain-only.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `goal` | `GOAL` (argument) | text | yes |  | One of `testing`, `mirroring`, `remote-worker`, `aosp-build`, `lineage-build`, `image-inspection`. |
| `json_output` | `--json` | flag | no | off | Emit machine-readable JSON only. |
| `branch` | `--branch` | text | no |  | Your AOSP/LineageOS branch or tag (`[A-Za-z0-9][A-Za-z0-9._+/-]{0,127}`). Echoed, never verified. |
| `device` | `--device` | text | no |  | Your LineageOS device codename (same character rules). Echoed, never verified. |

- Classifies the host (Windows native, WSL, Linux native, other) for the goal. Native Windows is `unsupported` for AOSP/LineageOS builds; WSL is `qualified_unverified`; x86-64 Linux is `requires_upstream_review`; other architectures `unsupported_architecture`. These are guidance labels, not certification.
- Never syncs sources, builds, installs prerequisites, unlocks or flashes.

```text
adapt tools plan testing
adapt tools plan lineage-build --device DEVICE_CODENAME --branch BRANCH
```

### `adapt tools install`

Reuse an existing scrcpy or install the verified pinned release after confirmation.

**Effects.** Downloads and unpacks the pinned scrcpy release into a managed user directory after confirmation. Never changes PATH or launches scrcpy.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `tool` | `TOOL` (argument) | text | yes |  | Only `scrcpy` is installable; anything else exits 2. |
| `yes` | `--yes` `-y` | flag | no | off | Approve the pinned user-scope scrcpy installation. Required with `--json`. |
| `dry_run` | `--dry-run` | flag | no | off | Preview only; no download, writes, or confirmation. |
| `json_output` | `--json` | flag | no | off | Emit JSON; a new installation requires --yes. |

- Pinned scrcpy v5.1 with per-archive SHA-256 checks, bounded download size, redirect and archive-member limits, and an install receipt. Managed assets exist for Windows x86-64/x86/ARM64 and Linux x86-64; other hosts need upstream review.
- Reuses an existing compatible scrcpy rather than replacing it. Exit 2 when refused (unsupported tool/host, JSON without `--yes`, conflict), 1 on failure.

```text
adapt tools install scrcpy --dry-run
adapt tools install scrcpy --yes
```

## `adapt android`

Android 10-17 planning matrix (plus an Android 18 beta row) and per-device capability eligibility, including preview builds. 2 commands.

### `adapt android capabilities`

Read Android identity properties and evaluate capability boundaries.

**Effects.** Read-only property reads (`getprop`) on one exact transport.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit complete ADB target. |
| `json_output` | `--json` | flag | no | off | Emit JSON only. |

- Evaluates 11 capability rows (USB ADB, pairing-based wireless ADB, ADB Wi-Fi 2.0, legacy USB-first TCP, screenshot, UI Automator, scrcpy audio, existing-display mirroring, new virtual display, input routing, developer-option keys) against the reported API.
- Version eligibility is not OEM certification. ADB Wi-Fi 2.0 needs API 37, adb 37.0.0+ and runtime mDNS evidence.

```text
adapt android capabilities -s SERIAL --json
```

### `adapt android versions`

Show the offline Android/API planning matrix without contacting adb.

**Effects.** Offline; never contacts adb.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit JSON only. |

- Nine baselines: API 29 Android 10, 30 Android 11, 31 Android 12, 32 Android 12L, 33 Android 13, 34 Android 14, 35 Android 15, 36 Android 16, 37 Android 17. Planning data, not a test claim.

```text
adapt android versions
adapt android versions --json
```

## `adapt dex`

Samsung DeX display inspection, dual mirroring, the `pc-*` workflow and the native receiver's `receiver-*` commands. 17 commands.

### `adapt dex inspect`

Read identity, desktop-mode state, and logical displays.

**Effects.** Read-only: `getprop`, `dumpsys desktopmode`, `dumpsys display`.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit complete ADB target. |
| `json_output` | `--json` | flag | no | off | Emit JSON only. |

- Classifies DeX as `active_dual`, `active_standalone`, `inactive` or `unknown`; an external display alone is not DeX evidence, and a non-Samsung manufacturer is never confirmed.
- Workflow status: `eligible` for API 33-37, `below_minimum`, `unverified_future`, `unknown`. Exit 1 on a DeX error.

```text
adapt dex inspect -s SERIAL --json
```

### `adapt dex list-displays`

List currently observed logical display IDs and metadata.

**Effects.** Read-only (same probes as `inspect`).

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit complete ADB target. |
| `json_output` | `--json` | flag | no | off | Emit JSON only. |

- Display IDs are runtime values: never assume the desktop is display 2.

```text
adapt dex list-displays -s SERIAL
```

### `adapt dex open`

Open a Samsung phone's or tablet's DeX desktop in a window, with sound, mouse and keyboard.

**Effects.** Launches one scrcpy process that creates a virtual display on the device. Changes no device setting.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `phone` | argument | text | no |  | Part of the phone's name or model. Needed only when several fit. |
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target from adapt devices. |
| `size` | `--size` | text | no | `auto` | `auto` (fits your screen), `1080p`, `1440p`, `4k` or `WIDTHxHEIGHT`. |
| `dpi` | `--dpi` | integer | no | 160, or 240 at `4k` | Text and icon size: higher is bigger. |
| `sound` | `--sound` `--no-sound` | flag | no | on | Play the phone's sound on your computer. |
| `fullscreen` | `--fullscreen` | flag | no | off | Fill the screen. Alt+F leaves full screen. |
| `files` | `--shelf` `--no-shelf` | flag | no | on | Show the phone's newest files beside the desktop (Windows). |
| `dry_run` | `--dry-run` | flag | no | off | Show what would open; open nothing. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- The same as [`adapt desktop open`](#adapt-desktop-open), for Samsung devices only.

```text
adapt dex open
adapt dex open s25 --size 4k --fullscreen
```

### `adapt dex plan-dual-mirror`

Return two exact scrcpy argv arrays without launching either.

**Effects.** Read-only probes; launches nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit complete ADB target. |
| `dex_display` | `--dex-display` | integer | yes |  | Existing nonzero logical display ID. |
| `json_output` | `--json` | flag | no | off | Emit JSON only. |

- Returns two exact scrcpy argv arrays: phone `--display-id=0` and the selected display, both `--no-audio` with distinct window titles. Display 0 is refused (a standalone desktop cannot be a second surface); the ID must exist now.

```text
adapt dex plan-dual-mirror -s SERIAL --dex-display DISPLAY_ID
```

### `adapt dex mirror`

Launch phone and confirmed active dual-mode DeX mirrors.

**Effects.** Launches two scrcpy processes (phone and DeX display). Changes no device setting.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Explicit complete ADB target. |
| `dex_display` | `--dex-display` | integer | yes |  | Logical display ID that `dex inspect` positively confirmed as the active DeX display. |
| `yes` | `--yes` `-y` | flag | no | off | Required: launches two scrcpy windows. |
| `view_only` | `--view-only` | flag | no | off | Disable control on both windows. |
| `scrcpy` | `--scrcpy` | path | no |  | Explicit scrcpy executable. Otherwise PATH, then ADAPT's managed install; never installed implicitly. |

- Requires `--yes`, API 33-37, a positively confirmed `active_dual` display equal to `--dex-display`, and scrcpy 2.0+. Control is enabled unless `--view-only`.
- Process creation only: video and input health are not verified. Closing the windows closes the mirrors.

```text
adapt dex mirror -s SERIAL --dex-display DISPLAY_ID --yes
adapt dex mirror -s SERIAL --dex-display DISPLAY_ID --view-only --yes
```

### `adapt dex receiver-plan`

Explain both PC receiver routes, including the native one (beta); runs nothing.

**Effects.** Offline; runs and checks nothing on this PC.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Compares Microsoft's Wireless Display feature (`pc-receiver-plan`) with ADAPT's own native receiver. For the native one it lists the prerequisites (Windows x64, a Wi-Fi adapter with Wi-Fi Direct support, the pinned Rust toolchain, TCP 7236 free), the build command and output path, the security posture (it asks before a new phone connects; optional name/ID restrictions are not authentication; it listens on TCP 7236), the data directory and the follow-up commands. Whether any prerequisite holds on this PC is not observed.

```text
adapt dex receiver-plan --json
```

### `adapt dex receiver-check`

*(since 0.5.0)* Check whether this PC is ready to build or run dexdesk.exe; read-only, needs no phone or admin rights.

**Effects.** Read-only. Runs `netsh wlan show drivers`, tests whether TCP 7236 is free, lists `dexdesk.exe` processes and, without `--exe`, asks an installed `cargo` for its version. Starts and changes nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `exe` | `--exe` | path | no |  | Check this built `dexdesk.exe` instead of the Rust toolchain. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Each check is `ok`, `problem` or `unknown` and names a next step. A Windows display language that ADAPT cannot read is `unknown`, never a problem.
- Exit codes: `0` everything passed, `1` a problem, `2` nothing failed but something could not be checked.
- Passing does not prove that Wi-Fi Direct or Samsung DeX will work with this Wi-Fi adapter.

```text
adapt dex receiver-check
adapt dex receiver-check --exe PATH_TO_DEXDESK_EXE --json
```

### `adapt dex receiver-status`

Read the native receiver's own status file and say what state it is in; read-only.

**Effects.** Reads `status.json` in the receiver's data directory and lists `dexdesk.exe` processes (image name and PID only). Writes nothing; never reads the receiver's log.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `data_dir` | `--data-dir` | path | no | `ADAPT_DEX_DATA_DIR`, else `%LOCALAPPDATA%\DeXDesk` | The receiver's data directory. The default is shown symbolically, not expanded. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Reports `state`: `not_running`, `starting`, `ready`, `connecting`, `streaming`, `stopping`, `not_working`, `stale`, `unverified` or `unreadable`. A file whose process is gone, or not updated for 10 seconds while its process is alive, is stale. The last failure's reason code is explained with possible causes and ordered next steps; the receiver's message text is withheld. When a phone is streaming the next steps are `pc-probe` and `pc-attach`.
- Exit codes: `0` a normal state, `1` unreadable status or a refusal, `2` `not_working`, `stale` or `unverified`. JSON keys: `schema_version`, `status` (`observed` or `refused`), `state`, `summary`, `data_dir`, `data_dir_source`, `status_file`, `process`, `stale`, `observed`, `stages`, `last_failure`, `last_session_end`, `warnings`, `next_steps`, `claim_boundary`.
- Reports what the receiver recorded; an advertising receiver is not a working desktop and a decoded frame does not certify input, audio or Samsung DeX.

```text
adapt dex receiver-status
adapt dex receiver-status --data-dir DIRECTORY --json
```

### `adapt dex receiver-start`

Start a user-built dexdesk.exe detached and wait for it to advertise; advertises this PC over Wi-Fi Direct.

**Effects.** Starts one detached `dexdesk.exe` process that advertises this PC over Wi-Fi Direct and listens on TCP 7236 on every IPv4 interface. Creates no firewall rule and writes no file of its own.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `exe` | `--exe` | path | yes |  | An existing file named `dexdesk.exe` that you built. Never searched for, downloaded or bundled. |
| `data_dir` | `--data-dir` | path | no | `ADAPT_DEX_DATA_DIR`, else `%LOCALAPPDATA%\DeXDesk` | Passed to the receiver as `ADAPT_DEX_DATA_DIR`; must be absolute after resolution. |
| `expect_name` | `--expect-name` | text | no |  | Admit only a phone with exactly this friendly name (at most 256 bytes, no control characters). Passed as `ADAPT_DEX_EXPECTED_NAME`, never on the command line. Not authentication. |
| `expect_id` | `--expect-id` | text | no |  | Admit only the phone with exactly this Windows peer ID (at most 1024 bytes). Passed as `ADAPT_DEX_EXPECTED_ID`. Not authentication. |
| `audio` | `--audio` | flag | no | off | Experimental audio: sets `ADAPT_DEX_AUDIO=1`. Audible, correct sound is not established. |
| `no_ask` | `--no-ask` | flag | no | off | *(since 0.4.1)* Admit phones without asking on this PC: sets `ADAPT_DEX_ASK=0`. |
| `yes` | `--yes` | flag | no | off | Required: starting advertises this PC and opens TCP 7236. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Refuses outside Windows, without `--yes`, for a missing or wrongly named file, for an unusable restriction value, while any `dexdesk.exe` process runs (single instance) and when TCP 7236 cannot be bound, and says which. Returns once the receiver's `status.json` (for the process it started) shows it advertising, within 30 seconds. The report says whether the receiver asks on this PC before a new phone connects; restriction values are never printed back.
- Exit codes: `0` advertising observed (or already connecting or streaming), `1` refused, failed or exited (the recorded reason code is explained), `2` `start_pending` (no status in time; the process is left alone). Start-up errors the receiver reports only on stderr or in a message box are not captured.

```text
adapt dex receiver-start --exe PATH_TO_DEXDESK_EXE --yes
adapt dex receiver-start --exe PATH_TO_DEXDESK_EXE --expect-name PHONE_NAME --audio --yes --json
```

### `adapt dex receiver-stop`

Ask the native receiver to stop through its stop.request file; never ends a process by ID.

**Effects.** Creates `stop.request` in the data directory only when `status.json` there names a live `dexdesk.exe` that is still running; waits up to 20 s; removes the file after the process exits.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `data_dir` | `--data-dir` | path | no | `ADAPT_DEX_DATA_DIR`, else `%LOCALAPPDATA%\DeXDesk` | The receiver's data directory. |
| `yes` | `--yes` | flag | no | off | Required: closes the receiver window and ends any phone session. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Reports the final recorded state. If nothing is running it says so and writes nothing; if a `dexdesk.exe` process has no usable status here it refuses rather than guess. Never kills a process: an unconfirmed stop is `stop_pending` (exit 2) and the request stays in place.
- Exit codes: `0` stopped or nothing running, `1` refused, `2` `stop_pending`.

```text
adapt dex receiver-stop --yes
adapt dex receiver-stop --data-dir DIRECTORY --yes --json
```

### `adapt dex pc-plan`

Offline preview of experimental activation; no device or process access.

**Effects.** Offline; no device or process access.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `method` | `--method` | text | no | `loopback` | `loopback` (default; asks Samsung for a local wireless display) or `overlay` (temporary simulated display setting). |
| `size` | `--size` | text | no | `1920x1080` | Display size `WIDTHxHEIGHT`; each side 320-4096 pixels. |
| `dpi` | `--dpi` | integer | no | `160` | Display density, 80-640. |
| `view_only` | `--view-only` | flag | no | off | Pass `--no-control` to scrcpy so the mirror cannot send input. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Preview of experimental activation. Overlay value is `SIZE/DPI,hdmi`. Loopback size is negotiated by firmware; `--size`/`--dpi` configure only the overlay method.

```text
adapt dex pc-plan -s SERIAL --method loopback --json
adapt dex pc-plan -s SERIAL --method overlay --size 1920x1080 --dpi 160
```

### `adapt dex pc-receiver-plan`

Explain Microsoft's receiver setup without installs or device actions.

**Effects.** Offline; installs and starts nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Describes Microsoft's optional Wireless Display receiver (`App.WirelessDisplay.Connect~~~~0.0.1.0`, needs administrator approval). `scripts/install_windows_wireless_display.ps1` is a separate, reviewed, elevated script that installs only that capability and writes a receipt; ADAPT never runs it.
- The JSON also carries `alternative_route`, which points to ADAPT's own experimental native receiver and `adapt dex receiver-plan`.

```text
adapt dex pc-receiver-plan --json
```

### `adapt dex pc-probe`

Inspect live Samsung desktop/display APIs using a temporary local-built helper.

**Effects.** Pushes the bundled helper JAR to `/data/local/tmp`, runs it as the Android shell user, then deletes it. No APK install, root or display change.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `yes` | `--yes` | flag | no | off | Required: pushes and runs the bundled helper JAR temporarily. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Limited to observed Samsung API 33-37. Reports framework-level Wi-Fi display, DeX enabled and display-type state plus all logical displays. The helper is compiled locally from `AdaptDexBridge.java`; its hashes are checked against `build.json` before use.

```text
adapt dex pc-probe -s SERIAL --yes --json
```

### `adapt dex pc-attach`

Mirror a positively observed externally started DeX desktop; preserve its receiver.

**Effects.** Runs the probe, then launches one controllable scrcpy window on the named display. The receiver connection stays user-owned.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `display` | `--display` | integer | yes |  | Observed nonzero logical display ID from `pc-probe`. |
| `yes` | `--yes` | flag | no | off | Required: pushes/runs the helper to verify, then launches one scrcpy window. |
| `view_only` | `--view-only` | flag | no | off | Pass `--no-control` to scrcpy so the mirror cannot send input. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Requires `--yes`, Samsung API 33-37, DeX enabled state 4 with desktop display type 102, and the display to be either the sole external display or (API 33) a system desktop compositor display alongside exactly one Wi-Fi sink. Anything else is refused.
- Writes a receipt next to a new private session directory. Closing the scrcpy window ends the mirror only.

```text
adapt dex pc-attach -s SERIAL --display DISPLAY_ID --yes
```

### `adapt dex pc-start`

Start an owned, confirmed DeX display session; no silent method fallback.

**Effects.** Experimental. Spawns a detached supervisor that pushes the helper, activates one display method, launches an owned scrcpy window, and restores state on stop.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `method` | `--method` | text | no | `loopback` | `loopback` (default) or `overlay`. No silent fallback between methods. |
| `size` | `--size` | text | no | `1920x1080` | Display size `WIDTHxHEIGHT`; each side 320-4096 pixels. |
| `dpi` | `--dpi` | integer | no | `160` | Display density, 80-640. |
| `view_only` | `--view-only` | flag | no | off | Pass `--no-control` to scrcpy so the mirror cannot send input. |
| `snapshot` | `--snapshot` | path | no |  | New session snapshot path. Default: a new private directory under the OS user state/data location. |
| `yes` | `--yes` | flag | no | off | Required: activation changes device display state and spawns a supervisor. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Requires `--yes`, Samsung API 33-37, and no existing wireless, DeX or non-internal display. `overlay` additionally requires `overlay_display_devices` to be unset (`null`/`none`) and only restores it if it is still the invocation's value.
- `loopback` is expected to be denied on some firmware (vendor permission). A simulated overlay display is not DeX; launch needs positive Samsung enabled/dual-display evidence. Up to 70 s startup wait, then a stop is requested.
- Snapshot is mode 0600 and bound to serial, build and Android user. Exit 1 on `failed`, `cleanup_conflict` or refusal.

```text
adapt dex pc-start -s SERIAL --method loopback --snapshot dex-session.json --yes
```

### `adapt dex pc-status`

Read the saved supervisor state only; no live device queries.

**Effects.** Reads the snapshot file only; no device queries.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `snapshot` | `--snapshot` | path | yes |  | Session snapshot written by `pc-start`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Reports status, display, cleanup and last error.

```text
adapt dex pc-status --snapshot dex-session.json --json
```

### `adapt dex pc-stop`

Ask the matching supervisor to close its own mirror and recover its state.

**Effects.** Writes a token-bound stop request next to the snapshot and waits up to 15 s for the supervisor.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `snapshot` | `--snapshot` | path | yes |  | Session snapshot written by `pc-start`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Never kills a saved PID. An unacknowledged stop is reported as `stop_pending` (exit 2); keep the snapshot.

```text
adapt dex pc-stop --snapshot dex-session.json
```

### `adapt dex pc-restore`

Recover an inactive owned overlay session without overwriting external changes.

**Effects.** Overlay sessions only: reverts `overlay_display_devices` if it still holds the session's value.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `snapshot` | `--snapshot` | path | yes |  | Session snapshot written by `pc-start`. |
| `yes` | `--yes` | flag | no | off | Required. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Requires `--yes` and the snapshot's exact serial; identity must match. Loopback recovery is delegated to the helper's STOP/heartbeat watchdog; no blind global disconnect is performed.

```text
adapt dex pc-restore -s SERIAL --snapshot dex-session.json --yes
```

## `adapt detect`

Observe ADB/fastboot transports, root indicators, ROM and bootloader state without transitions. 4 commands.

### `adapt detect scan`

List independent ADB and fastboot transports without mode changes.

**Effects.** Read-only `adb devices` and `fastboot devices`; no mode change.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `transport` | `--transport` | text | no | `all` | `all` (default), `adb` or `fastboot`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- ADB and fastboot are reported independently; matching serial text does not prove physical identity. Exit 2 when partial.

```text
adapt detect scan
adapt detect scan --transport fastboot --json
```

### `adapt detect inspect`

Inspect one exact target using only the explicitly selected transport.

**Effects.** Read-only `getprop`, `id -u` and `command -v su` over adb, or `fastboot getvar` for the fastboot transport.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `transport` | `--transport` | text | no | `adb` | `adb` (default) or `fastboot`. No automatic switching. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Reports root indicators, custom-ROM property markers (`ro.lineage.version`, `ro.modversion`, `ro.crdroid.version`) and bootloader lock evidence. All are heuristics: missing `su` does not prove an unrooted device, `test-keys` or an unlocked bootloader does not prove a custom ROM, and Android-reported properties are not hardware attestation.
- Samsung Download/Odin mode is not fastboot and is not detected. No reboot, unlock, flash, `su` execution or `adb root`. Exit 2 when partial.

```text
adapt detect inspect -s SERIAL
adapt detect inspect -s SERIAL --transport fastboot --json
```

### `adapt detect attest`

Ask the phone's secure hardware whether the bootloader is locked, and check that the answer is genuine.

**Effects.** Copies a small helper file to the phone's temporary folder, creates one key in the shell user's key store, reads its certificates and deletes the key again. `--check-revoked` also downloads Google's public list of withdrawn certificates.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name from `adapt devices`. |
| `check_revoked` | `--check-revoked` | flag | no | off | Also compare the certificates with Google's list of withdrawn ones. The request says nothing about the phone. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- `detect inspect` reads what Android says about itself, which altered software can change. `detect attest` reads what the secure hardware signed, and follows the signatures to a key that belongs to Google.
- Exit code 0 means locked, with the maker's or your own system. 1 means unlocked, altered at startup, not genuine or withdrawn. 2 means that the phone gave no answer that proves anything.
- Needs Android 10 or newer. A locked bootloader does not prove that nobody has root now. See [device detection](device-detection.md#what-the-secure-hardware-says).

```text
adapt detect attest -s SERIAL
adapt detect attest -s SERIAL --check-revoked --json
```

### `adapt detect shizuku`

Check whether Shizuku is installed for the current Android user and whether its server is running.

**Effects.** Read-only. Requires an ADB connection to the selected phone. ADAPT itself does not need Shizuku.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Reports the installed version name and code, Android version and API level, and whether the phone reports a server running as shell or root. On phones without root, Shizuku needs to be started again after each restart. [Shizuku setup guide](https://shizuku.rikka.app/guide/setup/)
- The report includes the Android 17 issue link when Shizuku 13.6.0 or older is observed on API 37 or later. [Shizuku issue 2869](https://github.com/RikkaApps/Shizuku/issues/2869)
- Exit code 0 covers running, stopped and not installed. Exit code 2 means unknown.

```text
adapt detect shizuku -s SERIAL
adapt detect shizuku -s SERIAL --json
```

## `adapt ota`

Look inside Android update files. 1 command.

### `adapt ota inspect`

See what an Android update contains and whether its reported patch level or build date is older than the phone's.

**Effects.** Reads ZIP headers and update metadata from a file on your computer or an HTTPS address. With `-s` it also reads the phone's build properties. Changes nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `source` |  | text | yes |  | Local ZIP file or HTTPS address. HTTPS downloads require Range support and read at most 32 MiB. |
| `serial` | `--serial` `-s` | text | no |  | Exact transport name from `adapt devices`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Reports OTA metadata and payload partitions when present. For Pixel factory images, reports the codename and build from the enclosing folder without opening the nested ZIP.
- Compares the reported device, security patch level and build timestamp. An incremental update lists its required starting build when the metadata supplies it. ADAPT did not check the file's signature.
- Exit code 0 means the archive was read with no warning, 1 means the update is for another device, is older, or has a rollback warning, and 2 means refused or unknown. Cancellation exits with 130.

```text
adapt ota inspect update.zip
adapt ota inspect https://example.com/update.zip -s SERIAL --json
```

## `adapt desktop`

Generic Android desktop/virtual-display app testing, distinct from Samsung DeX. 8 commands.

### `adapt desktop inspect`

Observe desktop settings, advertised features and current displays.

**Effects.** Read-only `getprop`, `pm list features`, `settings get` (two keys) and `dumpsys display`.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Virtual-display eligibility is `version_eligible_oem_unverified` for API 29-37. `desktop_shell` is always `not_verified` and `samsung_dex` is never inferred.

```text
adapt desktop inspect -s SERIAL --json
```

### `adapt desktop app`

Open an app as a window on the open desktop, or move its window: left, right, full or center.

**Effects.** Opens an app on the device. `--restart` closes the app first. Changes no device setting.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `name` | argument | text | yes |  | Package name, or a part of it that fits one app: `chrome`, `youtube`. |
| `place` | `--place` | text | no | `center` | `left`, `right`, `full` or `center`. |
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target. Needed only when several desktops are open. |
| `restart` | `--restart` | flag | no | off | Close the app first. Needed when an open app fills the desktop. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Works on a desktop opened with [`adapt desktop open`](#adapt-desktop-open) or `adapt desktop start`.
- On Android 16, an app that is already running stays full screen. `--restart` makes it a window; save your work in the app first.

```text
adapt desktop app youtube --place left
adapt desktop app chrome --place right
```

### `adapt desktop verify`

Measure where an app's window really is on the open desktop.

**Effects.** Reads the device. Changes nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `name` | argument | text | yes |  | Package name, or a part of it that fits one app: `chrome`, `youtube`. |
| `place` | `--place` | text | no |  | Compare with `left`, `right`, `full` or `center`. |
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target. Needed only when several desktops are open. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- With `--place`, a difference of up to 4 pixels counts as `matched`.
- The exit code is 0 for `measured` and `matched`, otherwise 2. [Every status is explained here](desktop-testing.md#check-where-a-window-is).

```text
adapt desktop verify com.example.app --place left --json
```

### `adapt desktop test`

Test your app at several window sizes and check that it keeps its place when resized.

**Effects.** With `--yes`: opens a temporary desktop on the device, closes and reopens the app there at each size, runs the flow, saves pictures in a new folder on your computer, then stops the app and closes the desktop. Without it: a preview that does not contact the device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes |  | Your app's exact Android application ID. |
| `output` | `--output` | path | yes |  | New folder on your computer for the pictures and report. |
| `flow` | `--flow` | path | no |  | Run this flow inside the app at each size. |
| `sizes` | `--sizes` | text | no | `left,right,center,full` | Choose `left`, `right`, `center` or `full`, separated by commas. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |
| `yes` | `--yes` `-y` | flag | no | off | Run on the phone. Without it, only preview. |

- Needs an unlocked phone that supports [`adapt desktop open`](#adapt-desktop-open), and Pillow for the pictures.
- The flow finds controls by label. Steps that use positions, open links or act on the whole phone are refused.
- Exit codes: 0 passed, previewed or to check by eye; 1 the app failed; 2 refused or incomplete; 130 cancelled. See [Test your app in resizable windows](desktop-test.md).

```text
adapt desktop test -s SERIAL --package com.example.app --output desktop-pictures
adapt desktop test -s SERIAL --package com.example.app --flow edit.flow.json --sizes left,full --output edit-pictures --yes
```

### `adapt desktop open`

Open a Samsung or Pixel device's own desktop in a window, with sound, mouse and keyboard.

**Effects.** Launches one scrcpy process that creates a virtual display on the device. Changes no device setting.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `phone` | argument | text | no |  | Part of the phone's name or model. Needed only when several fit. |
| `serial` | `--serial` `-s` | text | no |  | Exact ADB target from adapt devices. |
| `size` | `--size` | text | no | `auto` | `auto` (fits your screen), `1080p`, `1440p`, `4k` or `WIDTHxHEIGHT`. |
| `dpi` | `--dpi` | integer | no | 160, or 240 at `4k` | Text and icon size: higher is bigger. |
| `sound` | `--sound` `--no-sound` | flag | no | on | Play the phone's sound on your computer. |
| `fullscreen` | `--fullscreen` | flag | no | off | Fill the screen. Alt+F leaves full screen. |
| `files` | `--shelf` `--no-shelf` | flag | no | on | Show the phone's newest files beside the desktop (Windows). |
| `dry_run` | `--dry-run` | flag | no | off | Show what would open; open nothing. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Samsung devices show DeX and need One UI 8 or newer. Pixels show Android's desktop and need Android 16 or newer with freeform windows on in Developer options. On Android 16 the desktop is basic: windows have no title bar, so open and place them with [`adapt desktop app`](#adapt-desktop-app).
- Needs debugging by cable or Wi-Fi, an unlocked device, and scrcpy 3.1+ for Samsung or 5.1+ for Pixel. From scrcpy 5.2 it adds `--vd-desktop-mode`.
- Opens only when exactly one device fits; otherwise it lists them. A device connected by cable and Wi-Fi counts once, and the cable is used.
- `auto` keeps the shape of your main screen, up to 2560 pixels wide.
- The picture is sent as H.265 at 24 Mbit/s, or 40 at `4k`; over Wi-Fi at 16, or 24 at `4k`.
- Closing the window ends the desktop and removes the virtual display. scrcpy installs an APK file dropped on the window. Other dropped files go to the phone's Download folder; a taken name becomes `name (1)`.
- On Windows the [shelf](#adapt-files-shelf) opens beside the desktop.

```text
adapt desktop open
adapt desktop open pixel --size 4k --fullscreen
```

### `adapt desktop plan`

Offline preview of a separate app display; no device access or writes.

**Effects.** Offline; no device access.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `app` | `--app` | text | yes |  | Exact Android package name to launch; not a component or command. |
| `size` | `--size` | text | no | `1920x1080` | Display size `WIDTHxHEIGHT`; each side 320-4096 pixels. |
| `dpi` | `--dpi` | integer | no | `160` | Display density, 80-640. |
| `view_only` | `--view-only` | flag | no | off | Pass `--no-control` to scrcpy so the mirror cannot send input. |
| `audio` | `--audio` | flag | no | off | Play the phone's sound on your computer instead of the phone. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Plans `scrcpy --new-display=SIZE/DPI --start-app=PACKAGE --no-audio --no-vd-destroy-content`.
- `--audio` leaves out `--no-audio` and needs Android 11 or newer.
- Right-click, middle-click and the forward button reach the app, and the mouse's back button goes back (`--mouse-bind=++b+`). `--view-only` sends nothing.

```text
adapt desktop plan -s SERIAL --app com.example.app --size 1920x1080 --dpi 160 --json
```

### `adapt desktop start`

Start one confirmed app/display session; leave existing mirrors open.

**Effects.** Launches one scrcpy process that creates a separate virtual display and starts the app on it.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `app` | `--app` | text | yes |  | Exact Android package name to launch; not a component or command. |
| `size` | `--size` | text | no | `1920x1080` | Display size `WIDTHxHEIGHT`; each side 320-4096 pixels. |
| `dpi` | `--dpi` | integer | no | `160` | Display density, 80-640. |
| `view_only` | `--view-only` | flag | no | off | Pass `--no-control` to scrcpy so the mirror cannot send input. |
| `audio` | `--audio` | flag | no | off | Play the phone's sound on your computer instead of the phone. |
| `yes` | `--yes` | flag | no | off | Required: launches one scrcpy process creating a virtual display. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Requires `--yes`, observed API 29-37 and scrcpy 3.1+. Existing mirrors, settings, transports and servers are untouched. Stream health is not verified. A virtual display tests multi-window behavior; it does not prove Samsung DeX or desktop window decorations.

```text
adapt desktop start -s SERIAL --app com.example.app --size 1920x1080 --dpi 160 --yes
```

### `adapt desktop enable`

Request desktop/freeform developer settings with a recovery snapshot.

**Effects.** Applies the `desktop-testing` profile (same code path as `dev-options apply`).

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `snapshot` | `--snapshot` | path | yes |  | New recovery snapshot path (same format as `dev-options apply`). |
| `yes` | `--yes` | flag | no | off | Required: writes two Developer Options settings. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Settings are requested, not certified; no reboot is performed. Undo with `adapt dev-options restore` and the same snapshot.

```text
adapt desktop enable -s SERIAL --snapshot desktop.json --yes
```

## `adapt ssh`

Read-only ADAPT checks on an explicitly selected SSH worker. 4 commands.

### `adapt ssh status`

Locate the local OpenSSH client without execution or network access.

**Effects.** Locates the OpenSSH client; reads no SSH config or keys and contacts no host.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- `ADAPT_SSH` selects an explicit client.

```text
adapt ssh status --json
```

### `adapt ssh plan`

Preview one remote operation offline; no SSH config or key reads.

**Effects.** Offline.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `host` | `HOST` (argument) | text | yes |  | SSH host alias, hostname or IP, optionally `user@host`. No URLs, whitespace or options. |
| `operation_name` | `--operation` | text | no | `doctor` | `doctor` (default), `scan`, `inspect`, `android`, `desktop`, `dex` or `tools`. `inspect`, `android`, `desktop` and `dex` require `--device`. |
| `device` | `--device` `-s` | text | no |  | Exact device identifier **on the worker**. Required for `inspect`, `android`, `desktop`, `dex`; refused for the others. |
| `transport` | `--transport` | text | no | `adb` | `adb` (default), `fastboot` or `all`. `all` is valid only with `scan`; `fastboot` only with `scan`/`inspect`. |
| `remote_shell` | `--remote-shell` | text | no | `posix` | `posix` (default) or `powershell`: how the remote worker interprets the command line. |
| `remote_adapt` | `--remote-adapt` | text | no | `adapt` | `adapt`/`adapt.exe` on the worker's PATH, or an absolute path ending in that name. |
| `port` | `--port` | integer | no |  | SSH port, 1-65535 (`ssh -p`). |
| `identity` | `--identity` | text | no |  | Local private-key file path passed as `ssh -i`. ADAPT does not read it. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Builds the exact `ssh` argv and the remote `adapt --no-banner --no-tips --no-progress ... --json` command. Fixed options: `BatchMode=yes`, `StrictHostKeyChecking=yes`, `UpdateHostKeys=no`, `CheckHostIP=no`, `VerifyHostKeyDNS=no`, `ClearAllForwardings=yes`, `ForwardAgent=no`, `ForwardX11=no`, `PermitLocalCommand=no`, `RemoteCommand=none`, `ControlPath=none`, `ControlMaster=no`, `ControlPersist=no`, `ConnectTimeout=10`, `ConnectionAttempts=1`, `ServerAliveInterval=15`, `ServerAliveCountMax=2`.
- PowerShell workers receive an encoded command; arguments containing a double quote are refused.

```text
adapt ssh plan android-worker --operation doctor --json
adapt ssh plan android-worker --operation inspect --device SERIAL
```

### `adapt ssh run`

Run an allowlisted read-only check on this exact SSH worker.

**Effects.** Runs `ssh` once against the named worker. The worker runs a read-only ADAPT check and owns its ADB/fastboot access.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `host` | `HOST` (argument) | text | yes |  | SSH host alias, hostname or IP, optionally `user@host`. No URLs, whitespace or options. |
| `operation_name` | `--operation` | text | no | `doctor` | `doctor` (default), `scan`, `inspect`, `android`, `desktop`, `dex` or `tools`. `inspect`, `android`, `desktop` and `dex` require `--device`. |
| `device` | `--device` `-s` | text | no |  | Exact device identifier **on the worker**. Required for `inspect`, `android`, `desktop`, `dex`; refused for the others. |
| `transport` | `--transport` | text | no | `adb` | `adb` (default), `fastboot` or `all`. `all` is valid only with `scan`; `fastboot` only with `scan`/`inspect`. |
| `remote_shell` | `--remote-shell` | text | no | `posix` | `posix` (default) or `powershell`: how the remote worker interprets the command line. |
| `remote_adapt` | `--remote-adapt` | text | no | `adapt` | `adapt`/`adapt.exe` on the worker's PATH, or an absolute path ending in that name. |
| `port` | `--port` | integer | no |  | SSH port, 1-65535 (`ssh -p`). |
| `identity` | `--identity` | text | no |  | Local private-key file path passed as `ssh -i`. ADAPT does not read it. |
| `timeout` | `--timeout` | integer | no | `180` | Seconds before the SSH client is abandoned; 1-300. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Needs existing host-key trust and key/agent authentication; nothing is auto-accepted. No local ADB fallback. Remote JSON over 4 MiB is rejected. Remote exit codes 0-3 are relayed.
- *(since 0.2.0)* An SSH client failure (exit 255) adds a fixed `ssh_failure_reason` and `hint`, and a reply that is not one ADAPT JSON object adds `response_reason` and `hint`; ssh's own output is never copied into the report ([SSH workers](ssh-workers.md#failure-reasons)).
- SSH connectivity alone gives no USB access, authorized ADB transport or graphical session.

```text
adapt ssh run android-worker --operation doctor --json
adapt ssh run android-worker --operation inspect --device SERIAL --json
```

### `adapt ssh mcp-config`

Generate an observation-only MCP-over-SSH client entry without launching.

**Effects.** Offline; writes nothing and starts nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `host` | `HOST` (argument) | text | yes |  | SSH host alias, hostname or IP, optionally `user@host`. No URLs, whitespace or options. |
| `devices` | `--device` `-s` | text, repeatable | no |  | Exact device identifier on the worker; repeat to allow several. Each becomes a `--device` on the remote `adapt mcp --read-only`. |
| `remote_shell` | `--remote-shell` | text | no | `posix` | `posix` (default) or `powershell`: how the remote worker interprets the command line. |
| `remote_adapt` | `--remote-adapt` | text | no | `adapt` | `adapt`/`adapt.exe` on the worker's PATH, or an absolute path ending in that name. |
| `port` | `--port` | integer | no |  | SSH port, 1-65535 (`ssh -p`). |
| `identity` | `--identity` | text | no |  | Local private-key file path passed as `ssh -i`. ADAPT does not read it. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Prints an `mcpServers` entry named `adapt-worker` that launches SSH with the strict options and remote `adapt mcp --read-only [--device ...]`.

```text
adapt ssh mcp-config android-worker --device SERIAL --json
```

## `adapt app`

Installed-app identity, version and debuggable validation, and approved removal of one app, and measurements and trials of a running app. 20 commands.

### `adapt app validate`

Check current-user installation and optional version/debuggable expectations.

**Effects.** Read-only `pm`/`dumpsys` queries for one package for the current Android user.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `package` | `--package` | text | yes |  | Exact Android application ID such as `com.example.app`; not a component, wildcard or command. |
| `expected_version_code` | `--expect-version-code` | integer | no |  | Require this `versionCode`: a nonnegative 64-bit integer. |
| `expected_debuggable` | `--expect-debuggable` | text | no |  | `true` or `false`. Compares the installed debuggable flag only; says nothing about R8 or signing. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Exit 0 when every requested check passed, 1 if one failed, 2 if inconclusive. `passed` means only the listed checks. It never launches the app, verifies APK signatures or infers R8.

```text
adapt app validate -s SERIAL --package com.example.app --expect-version-code 42 --expect-debuggable false --json
```

### `adapt app build-modes`

Explain debuggable, release, R8, profiling, signing and evidence for AI workflows.

**Effects.** Offline reference.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Separates debuggable, build variant, R8, profileable, signing, installed and production-ready evidence.

```text
adapt app build-modes
```

### `adapt app uninstall`

Preview, then with --yes uninstall one user-installed app and erase its data for all users.

**Effects.** Without `--yes`, read-only `pm`/`dumpsys` queries. With `--yes`, uninstalls the package for every Android user and erases its data. No backup, no undo.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier. Never inferred. |
| `package` | `--package` | text | yes |  | Exact Android application ID; not a component, wildcard or command. |
| `expected_version_code` | `--expect-version-code` | integer | no |  | Version code the preview showed; required with --yes. A different installed version is refused. |
| `yes` | `--yes` | flag | no | off | The user approved erasing this app and its data. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Exit 0 for a preview or a confirmed removal, 1 if the app is still installed for a checked Android user, 2 if refused or the result could not be confirmed. System apps are refused.

```text
adapt app uninstall -s SERIAL --package com.example.app
adapt app uninstall -s SERIAL --package com.example.app --expect-version-code 42 --yes
```

### `adapt app crash`

*(since 0.4.0)* Check whether an installed app crashed or stopped responding, combining exit-info and crash logcat.

**Effects.** Reads Android's exit records (Android 11+) and the crash log. Changes nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `package` | `--package` | text | yes |  | Exact Android application ID, for example com.example.app. |
| `device` | `--device` `--serial` `-s` | text | no |  | ADB transport name from `adapt devices` (required when more than one device is connected). |
| `since` | `--since` | text | no |  | Only report crashes or ANRs at or after this device log mark (MM-DD HH:MM:SS.mmm). |
| `lines` | `--lines` | integer | no | 500 | Maximum crash-buffer lines to inspect (1-2000). |
| `json_output` | `--json` | flag | no | off | Emit one JSON object with `schema` on stdout. |

- `kind` is `java_crash`, `native_crash`, `anr`, `none_found` or `unknown`. `none_found` covers only what the phone still holds. The message is the app's own text and can contain private content: review it before sharing. Details: [crashes](app-evidence.md#adapt-app-crash).

```text
adapt app crash -s SERIAL --package com.example.app
adapt app crash -s SERIAL --package com.example.app --since "12-25 10:00:00.000" --json
```

### `adapt app perf`

*(since 0.4.0)* Capture a `gfxinfo` and `meminfo` snapshot, reset frame counters, or measure a cold start.

**Effects.** Reads frame and memory statistics. `--reset-frames` sets the app's frame counts to zero; `--cold-start` closes and opens the app.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `package` | `--package` | text | yes |  | Exact Android application ID, for example com.example.app. |
| `device` | `--device` `--serial` `-s` | text | no |  | ADB transport name from `adapt devices` (always required with --reset-frames or --cold-start). |
| `reset` | `--reset-frames` | flag | no | off | Reset accumulated `dumpsys gfxinfo` frame stats for this app (acts on the device). |
| `cold_start` | `--cold-start` | flag | no | off | Force-stop and launch the app with `am start -W` to measure cold start time (acts on the device). |
| `activity` | `--activity` | text | no |  | With --cold-start: activity class such as .MainActivity (default: launcher activity). |
| `json_output` | `--json` | flag | no | off | Emit one JSON object with `schema` on stdout. |

- The app must be running. A value the phone does not report is `null` with a reason. Details: [performance](app-evidence.md#adapt-app-perf).

```text
adapt app perf -s SERIAL --package com.example.app
adapt app perf -s SERIAL --package com.example.app --cold-start --json
```

### `adapt app memory-trend`

Sample an app's memory several times and see whether it keeps growing.

**Effects.** Reads the device. With `--flow --yes` it also runs that flow on the device before each sample.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB target serial. |
| `package` | `--package` | text | yes |  | Exact package name. The app must be running. |
| `flow` | `--flow` | path | no |  | A flow file for the same app, run before each sample. |
| `cycles` | `--cycles` | integer | no | 5 | Number of samples, 4 to 20. The first is a warm-up. |
| `interval` | `--interval` | integer | no | 5 | Seconds between samples without a flow, 1 to 60. |
| `yes` | `--yes` | flag | no | off | Approve running the flow on the device. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- The verdict is `growing` when the total rises by more than 10 MiB and most steps rise, `steady` when it stays within 5 MiB, and `unclear` otherwise. A restart or an unreadable sample also gives `unclear`.
- Growth is a clue, not proof of a leak.

```text
adapt app memory-trend -s SERIAL --package com.example.app --cycles 8
```

### `adapt app memory-limit`

See how much memory Android allows an app before closing it, and how much it uses now.

**Effects.** Read-only.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes |  | Exact Android application ID. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Android 17 closes an app that goes over a limit based on the phone's memory. The limit is higher while the app is on screen than in the background.
- `status` is `limited`, `exempt`, `not_enforced`, `not_available` (older Android) or `unknown`. `last_exit` says whether Android closed the app for this the last time it stopped.
- Exit code 0 means the phone answered, 2 means refused or unknown.

```text
adapt app memory-limit -s SERIAL --package com.example.app
```

### `adapt app links`

Check whether links to an app's websites open in the app or in the browser, and why.

**Effects.** Read-only. Opens no link and contacts no website.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes |  | Exact Android application ID. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Needs Android 12 or newer. The report has one entry per web domain, with Android's own `state`, the user's choice in the phone's settings, and `opens_in_app`.
- Exit code 0 means every domain opens in the app or it claims none, 1 means at least one does not, 2 means refused or unknown.

```text
adapt app links -s SERIAL --package com.example.app
```

### `adapt app native-check`

Check whether your app's native code is aligned for phones with 16 KB memory pages.

**Effects.** Reads the APK files on your computer. With `-s` it also reads the device's page size. Changes nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `apks` | argument | text | yes |  | The base APK and any split APKs of one build. |
| `serial` | `--serial` `-s` | text | no |  | Also read this device's memory page size. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- The verdict is `ready`, `not_ready`, `no_native_code` or `incomplete`. Exit code 0 means `ready` or `no_native_code`, 1 means `not_ready` and 2 means `incomplete` or refused.
- The checks follow Google's [16 KB page size guide](https://developer.android.com/guide/practices/page-sizes). 32-bit libraries are not affected.
- A pass does not show that your app works on 16 KB pages, because code can still assume 4096-byte pages.

```text
adapt app native-check base.apk split_config.arm64_v8a.apk
```

### `adapt app trace-flow`

See which step of a flow is slow: late frames and what the main thread was doing.

**Effects.** Without `--yes` it only checks. With `--yes` it records a short trace on the phone while it runs the flow, then removes the trace from the phone.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact phone serial. |
| `package` | `--package` | text | yes |  | Exact Android application ID. |
| `flow` | `--flow` | path | yes |  | Disposable flow file for your app. |
| `seconds` | `--seconds` | integer | no | 10 | Capture duration in seconds, from 3 to 30. |
| `output` | `--output` | path | no |  | Keep the raw trace at a new local path. |
| `yes` | `--yes` | flag | no | off | Approve capturing and running the flow on your phone. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Exit code 0 means measured or checked, 1 means a result is unknown, 2 means refused and 130 means cancelled.
- Needs `trace_processor_shell` on your computer. A kept trace can contain other apps' process names. See [Trace one app journey](trace-flow.md).

```text
adapt app trace-flow -s SERIAL --package com.example.app --flow scroll.flow.json --seconds 10 --yes
```

### `adapt app network-trial`

Run a flow at normal speed and on a slow connection, and measure that it really was slow.

**Effects.** Without `--yes` it only shows the plan. With `--yes` it runs the flow twice, limits all downloads on the phone during the second run, removes the limit, downloads up to about 5 MB for measuring and creates the snapshot file.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact serial of a phone on a USB cable. |
| `package` | `--package` | text | yes |  | Your app's exact application ID. The flow must name the same one. |
| `flow` | `--flow` | path | yes |  | The flow file to run twice, for example one that loads a page. |
| `measure_url` | `--measure-url` | text | yes |  | An `http://` file of at least 400 kB that the phone can open. |
| `snapshot` | `--snapshot` | path | yes |  | New file that keeps the original value for recovery. |
| `yes` | `--yes` `-y` | flag | no | off | Run it on the phone. Without it, only preview. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report on stdout. |

- Exit codes: 0 passed or previewed; 1 failed, blocked or not restored; 2 nothing proven; 130 cancelled. See [Test your app on a slow connection](network-trial.md).

```text
adapt app network-trial -s SERIAL --package com.example.app --flow load.flow.json --measure-url http://files.example.com/test.bin --snapshot net.json --yes
```

### `adapt app resilience`

Check whether half-finished work survives leaving your app, and Android closing it in the background.

**Effects.** Without `--yes` it only shows the plan. With `--yes` it runs the flow, presses HOME and returns to your app. If the text is still there, it does so again and ends your app's background process before returning. It changes no setting and clears no app data.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB target from `adapt devices`. |
| `package` | `--package` | text | yes |  | Your app's exact application ID. The flow must name the same one. |
| `flow` | `--flow` | path | yes |  | The flow file that leaves a half-finished screen, such as a draft. |
| `expect_text` | `--expect-text` | text | yes |  | The whole text of one element that must still be there. |
| `expect_id` | `--expect-id` | text | no |  | Resource ID of the element that must show the text. |
| `yes` | `--yes` `-y` | flag | no | off | Run it on the phone. Without it, only preview. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report on stdout. |

- Exit codes: 0 passed or previewed; 1 failed or blocked; 2 refused or nothing proven; 130 cancelled. See [Check that half-finished work survives](app-resilience.md).

```text
adapt app resilience -s SERIAL --package com.example.app --flow draft.flow.json --expect-text "Dear diary" --yes
```

### `adapt app compat`

Show which Android changes reach your app at its next target version, or try one on a test build.

**Effects.** Without `--change` it only reads. With `--change` but without `--yes` it only shows the plan. With `--change` and `--yes` it runs the flow twice, turns on one change for your app during the second run, removes it again and creates the snapshot file. Android closes your app each time the change is turned on or off.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB target from `adapt devices`. |
| `package` | `--package` | text | yes |  | Your app's exact application ID. |
| `target` | `--target` | integer | no |  | Target version to compare with. Without it, the one after your app's own. |
| `change` | `--change` | text | no |  | Number of one change to try, from the list. |
| `flow` | `--flow` | path | no |  | With --change: the flow file to run without and with the change. |
| `snapshot` | `--snapshot` | path | no |  | With --change: new file that keeps the original state for recovery. |
| `yes` | `--yes` `-y` | flag | no | off | With --change: run it on the phone. Without it, only preview. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report on stdout. |

- Exit codes: 0 listed, passed or previewed; 1 failed, blocked or not restored; 2 refused or nothing proven; 130 cancelled. See [Check your app against the next Android target version](app-compat.md).

```text
adapt app compat -s SERIAL --package com.example.app
```

### `adapt app heap`

Show the reachable Java and Kotlin objects that use memory in a running app.

**Effects.** Perfetto briefly pauses the app to take a snapshot. ADAPT verifies removal of its temporary trace on the phone and keeps a local copy only with `--save`. The snapshot can contain class and process names. This capture does not record string contents or field values.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes | | Exact Android application ID. |
| `save` | `--save` | path | no | | Keep the snapshot at a new local file path. |
| `compare` | `--compare` | path | no | | Read an earlier snapshot for the same app, up to 256 MiB. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Needs Android 11 or newer, an installed and running debuggable or shell-profileable app, and `trace_processor_shell` on your computer. Let other tracing sessions finish first.
- The report shows totals and up to 30 classes ordered by their objects' own size. Comparison shows up to 30 changes, ordered by the largest increase in bytes. One snapshot cannot prove a leak.
- Exit code 0 means captured, 2 means empty or failed, and 130 means cancelled.

```text
adapt app heap -s SERIAL --package com.example.app --save before.pftrace
adapt app heap -s SERIAL --package com.example.app --compare before.pftrace
```

### `adapt app memory-trial`

Run the same app flow at the phone's normal memory limit and after applying a lower limit.

**Effects.** With `--yes`, runs the flow twice on a phone with Android 17 or newer and temporarily lowers the memory limit for a single user-installed app's UID, which can cause Android to close the app.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes | | Exact Android application ID. |
| `flow` | `--flow` | path | yes | | Flow for the same app, with no variables. |
| `limit` | `--limit` | integer | yes | | Temporary limit from 128 to 16384 MB, below the phone's on-screen limit. |
| `yes` | `--yes` | flag | no | off | Run the trial on the phone. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- The preview checks the flow file on your computer. The trial requires enforced memory limits and a UID used only by the selected app.
- The first flow must pass before ADAPT sets the limit. If the app already uses more than the requested limit, ADAPT warns before applying it.
- ADAPT compares the latest exit record for the app UID before and after the trial. A new Android memory-limit closure gives `over_limit`. An unreadable exit record stays unknown.
- ADAPT tries up to three times to remove the override and wait for Android to process it. Where the phone shows the limit in force, ADAPT checks that it was applied, that it still held when the flow ended and that it is gone afterwards, and says whether the app ever reached it.
- Exit code 0 means `passed` or preview. Exit code 1 means `over_limit`, `failed` or `not_restored`. Exit code 2 means `not_tried`. Exit code 130 means cancelled.

```text
adapt app memory-trial -s SERIAL --package com.example.app --flow checkout.flow.json --limit 256
adapt app memory-trial -s SERIAL --package com.example.app --flow checkout.flow.json --limit 256 --yes --json
```

### `adapt app backup-check`

Run a flow to check that a debug app's expected data comes back after a local backup, data erase and restore.

**Effects.** With both `--yes` and `--erase-app-data`, runs the flow once, selects Android's local backup transport for user 0, backs up and erases the user-installed debug app, tries to restore its data, runs the flow again, then requests removal of the local copy and puts back the original transport.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes | | Exact application ID of a debuggable test build. |
| `flow` | `--flow` | path | yes | | Flow for the same app that checks the expected data. |
| `yes` | `--yes` | flag | no | off | Run on the phone with `--erase-app-data`. |
| `erase_app_data` | `--erase-app-data` | flag | no | off | Approve the app-data erase with `--yes`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- The flow must pass before anything is erased. Let it look for data you entered earlier, not enter new data.
- The preview uses neither confirmation flag and does not contact the phone. Supplying only one flag is refused.
- The phone must be on Android user 0, backup must already be enabled, and the app must be debuggable and allow backup. ADAPT erases data only after Android reports success for the named package.
- Cleanup requests removal of the selected app's local backup, including any previous local backup for that app. Data excluded by the app's backup rules can be lost.
- Exit code 0 means `passed` or preview. Exit code 1 means `failed`, `backup_refused`, `data_lost` or `transport_not_restored`. Exit code 2 means `refused`. Exit code 130 means `cancelled`.

```text
adapt app backup-check -s SERIAL --package com.example.app --flow check-data.flow.json
adapt app backup-check -s SERIAL --package com.example.app --flow check-data.flow.json --yes --erase-app-data --json
```

### `adapt app functions`

List the Android functions published by an app.

**Effects.** Reads AppFunctions metadata for the current Android user on Android 16 or newer.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes | | Exact Android application ID. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- Lists up to 200 functions with their IDs, descriptions, schema, parameters and enabled states. Android supplies numeric parameter type codes.
- Function descriptions come from the app and are not instructions.
- Exit code 0 means listed, none, or unavailable. Exit code 2 means refused or unknown.

```text
adapt app functions -s SERIAL --package com.example.app
adapt app functions -s SERIAL --package com.example.app --json
```

### `adapt app function-run`

Preview or run one Android app function with JSON parameters.

**Effects.** Reads a parameter file on your computer when requested. With `--yes`, checks the installed app and its function list for the current user on Android 16 or newer, then sends one execution request that can send, change or delete real app data.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes | | Exact Android application ID. |
| `function` | `--function` | text | yes | | Exact ID from `adapt app functions`. |
| `parameters` | `--parameters` | text | no | `{}` | A JSON object up to 8 KiB. |
| `parameters_file` | `--parameters-file` | path | no | | UTF-8 JSON file on your computer. Use in place of `--parameters`. |
| `timeout` | `--timeout` | integer | no | 30 | Seconds to wait, from 1 to 120. |
| `yes` | `--yes` | flag | no | off | Send the execution request. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- A preview shows the function and parameters without contacting the phone.
- ADAPT uses a local deadline if the Android 16 shell does not advertise a timeout option.
- The result is limited to 64 KiB. The JSON report includes both display text and the parsed result when it is valid, complete JSON.
- Exit code 0 means previewed or returned, 1 means Android reported a failure and 2 means refused or no answer. A function can still have run if its answer timed out.

```text
adapt app function-run -s SERIAL --package com.example.app --function 'com.example.app.Notes#createNote'
adapt app function-run -s SERIAL --package com.example.app --function 'com.example.app.Notes#createNote' --parameters-file parameters.json --yes --json
```

### `adapt app disable`

Preview and disable up to 20 preinstalled apps for the current Android user.

**Effects.** The preview only reads the phone. With `--yes`, ADAPT saves a new snapshot on your computer before changing any app on the selected phone.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `package` | `--package` | text | yes | | Exact preinstalled application ID. Repeat for up to 20 apps. |
| `snapshot` | `--snapshot` | path | yes | | New file on your computer for recovery. |
| `yes` | `--yes` | flag | no | off | Approve the package changes. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- ADAPT refuses the batch if any app is already off, protected, or cannot be verified. Android must expose the current home app, keyboard, default phone and messaging apps, and enabled accessibility services.
- The snapshot records the original package states, Android user and a SHA-256 hash of the hardware serial. On failure or cancellation, ADAPT attempts to restore the apps in reverse order and reports any remaining changes or unknown states.
- A disabled app keeps its data. A phone update can turn it on again.
- Exit code 0 means preview passed or all apps were disabled, 1 means an attempted change failed, 2 means refused or unknown, and 130 means cancelled.

```text
adapt app disable -s SERIAL --package com.example.app --snapshot disabled.json
adapt app disable -s SERIAL --package com.example.app --package com.example.other --snapshot disabled.json --yes
```

### `adapt app restore-disabled`

Restore the original states of apps that still have the Android disabled-user state.

**Effects.** Reads a snapshot on your computer and checks the same phone and current Android user, then restores eligible apps if you pass `--yes`.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes | | Exact transport name from `adapt devices`. |
| `snapshot` | `--snapshot` | path | yes | | Existing snapshot from `adapt app disable`. |
| `yes` | `--yes` | flag | no | off | Approve the package changes. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- If Android reports a state other than disabled-user, ADAPT leaves the app alone and marks it as a conflict. This includes apps that have already been restored.
- Exit code 0 means no conflicts and a successful preview or restore, 1 means at least one conflict or failed change, 2 means refused or unknown, and 130 means cancelled.

```text
adapt app restore-disabled -s SERIAL --snapshot disabled.json
adapt app restore-disabled -s SERIAL --snapshot disabled.json --yes --json
```

## `adapt flow`

Check, preview and replay saved steps on phones you name.

### `adapt flow check`

*(since 0.4.0)* Validate a `.flow.json` file offline without contacting any device.

**Effects.** Offline. Reads one flow file.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `file` | `FILE` (argument) | path | yes |  | Path to a `.flow.json` file (UTF-8, at most 256 KB). |
| `json_output` | `--json` | flag | no | off | Emit one JSON report on stdout. |

- Exit 0 valid, 1 not valid. The file format is described in [saved flows](flows.md).

```text
adapt flow check login.flow.json
adapt flow check login.flow.json --json
```

### `adapt flow run`

*(since 0.4.0)* Preview or run a validated `.flow.json` file across one or more explicitly named devices.

**Effects.** Without `--yes`, contacts no phone. With `--yes`, taps, types, opens and closes apps on the phones you name.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `file` | `FILE` (argument) | path | yes |  | Path to a `.flow.json` file (UTF-8, at most 256 KB). |
| `devices` | `--serial` `-s` `--device` | text, repeatable | yes |  | Exact ADB target from `adapt devices`; repeat for several phones. |
| `var` | `--var` | text, repeatable | no |  | Bind a declared variable as `NAME=VALUE`; repeat for several. |
| `var_stdin` | `--var-stdin` | text, repeatable | no |  | Read one declared variable's value from stdin (pass at most once). |
| `timeout_s` | `--timeout` | integer | no | 60 | Total time limit per device in seconds (1-120). |
| `pictures` | `--pictures` | path | no |  | New folder for the pictures of steps with `"screenshot": true`. |
| `yes` | `--yes` `-y` | flag | no | off | Execute the steps on each device. Without it, only preview. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report on stdout. |

- Steps run in order and stop at the first failure. With several `-s`, the flow runs on one phone after another. Exit 0 if every phone passed, 1 otherwise.
- The text of `type` steps is never shown, only its length.

```text
adapt flow run login.flow.json -s SERIAL
adapt flow run login.flow.json -s SERIAL --var NAME=VALUE --yes --json
adapt flow run login.flow.json -s SERIAL --pictures login-pictures --yes
```

### `adapt flow matrix`

Run a flow at several values of one display setting, then put the setting back.

**Effects.** Without `--yes` it only shows the plan. With `--yes` it runs the flow once for each value, changes one setting and restores it, and creates the snapshot file.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `file` | (argument) | path | yes |  | The `.flow.json` file to run once for each value. |
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB target from `adapt devices`. |
| `package` | `--package` | text | yes |  | Your app's exact application ID. The flow must name the same one. |
| `axis` | `--axis` | text | yes |  | The one setting to change: `font-size`, `animator`, `dark-mode` or `width`. |
| `snapshot` | `--snapshot` | path | yes |  | New file that keeps the original value for recovery. |
| `values` | `--values` | text | no |  | Values to try, separated by commas, at most six. Without it, a short fixed list. |
| `yes` | `--yes` `-y` | flag | no | off | Run it on the phone. Without it, only preview. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report on stdout. |

- Exit codes: 0 passed or previewed; 1 failed, blocked or not restored; 2 nothing proven; 130 cancelled. See [Try a flow at several display settings](flow-matrix.md).

```text
adapt flow matrix form.flow.json -s SERIAL --package com.example.app --axis font-size --values 0.85,1.3 --snapshot run.json --yes
```

### `adapt flow journey`

Read a Google Journey test and get instructions for carrying it out with ADAPT's tools.

**Effects.** Reads XML on your computer and can create a new flow file. No phone required.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `file` | positional | path | yes |  | UTF-8 Journey XML, up to 256 KiB. |
| `package` | `--package` | text | with `--draft` |  | Exact Android application ID. |
| `draft` | `--draft` | path | no |  | Create a new `.flow.json` file. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- The report lists up to 200 actions in source order, starting at 1, and reports unrecognized elements and attributes in `ignored`.
- Drafts use exact text selectors for taps and visibility checks, and can include back key and typing steps. An ADAPT flow holds up to 20 steps.
- Review the draft alongside `needs_you` before running it. `needs_you` shows each omitted action by its original index and text. If every action needs review, the command creates no draft.
- Exit code 0 means parsed. Exit code 2 means refused.

```text
adapt flow journey login.journey.xml --json
adapt flow journey login.journey.xml --package com.example.app --draft login.flow.json
```

## `adapt logs`

Bounded app and focused system log extraction; bug reports; vendor logging guidance. 5 commands.

### `adapt logs capture`

Capture a finite app-UID log snapshot; optionally export without overwriting.

**Effects.** Read-only `logcat -d` filtered by the package's UID.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `package` | `--package` | text | yes |  | Exact Android application ID such as `com.example.app`; not a component, wildcard or command. |
| `lines` | `--lines` | integer | no | `200` | Maximum lines returned, 1-500 (default 200). Output is also capped at 128 KiB. |
| `buffer` | `--buffer` | text | no | `main,crash` | `main`, `crash` or `main,crash` (default). |
| `level` | `--level` | text | no | `V` | Minimum severity `V`, `D`, `I`, `W`, `E` or `F` (default `V`). A reader filter, not a producer switch. |
| `output` | `--output` | path | no |  | Write the JSON report to this **new** file (mode 0600); an existing path is never overwritten. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Never clears buffers; refuses to fall back to a device-wide dump. Aborts if the UID or Android user changes during capture. Logs may hold secrets; empty output does not prove no crash.

```text
adapt logs capture -s SERIAL --package com.example.app --lines 200 --output app-logs.json
```

### `adapt logs guide`

Explain Samsung/vendor/window/print logging without contacting a device.

**Effects.** Offline.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `topic` | `--topic` | text | no | `all` | `all` (default), `samsung`, `vendor`, `window`, `dex`, `print`, `wifi` or `app`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Separates Samsung/vendor verbose switches (manual), window, DeX, print, Wi-Fi and app logging.

```text
adapt logs guide --topic samsung
```

### `adapt logs diagnostic`

Capture recent fixed-tag system diagnostics; never enable verbose producers.

**Effects.** Read-only `logcat -d` on `main`, `system` and `crash` buffers with fixed tags.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `topic` | `--topic` | text | yes |  | `window`, `dex` or `print`. |
| `minutes` | `--minutes` | integer | no | `2` | Look-back window on the device clock, 1-10 (default 2). |
| `lines` | `--lines` | integer | no | `200` | Maximum lines returned, 1-500 (default 200). Output is also capped at 128 KiB. |
| `level` | `--level` | text | no | `V` | Minimum severity `V`, `D`, `I`, `W`, `E` or `F` (default `V`). |
| `output` | `--output` | path | no |  | Write the JSON report to this **new** file (mode 0600); an existing path is never overwritten. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Tags: window `WindowManager, WindowManagerShell, ActivityTaskManager, ShellTransitions`; dex `DesktopModeService, WifiDisplayController, WifiDisplayAdapter, WifiP2pService, RemoteDisplay`; print `PrintManagerService, PrintSpooler, RemotePrintSpooler, RemotePrintService, PrintService`.
- Uses the device clock, never enables verbose producers, 2 MiB read and 10 s time budgets. Logs can contain multiple apps/users.

```text
adapt logs diagnostic -s SERIAL --topic window --minutes 2 --output window.json
```

### `adapt logs bug-report`

Save a full Android bug report on your computer and sum it up.

**Effects.** The phone collects the report, which takes a few minutes and can show a notification. ADAPT writes one new file on your computer.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name from `adapt devices`. |
| `save` | `--save` | path | yes |  | New `.zip` file on your computer. An existing file is never replaced. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

- The summary lists app crashes and freezes, apps closed for using too much memory, crashes in native code, the reasons for the last starts of the phone, and battery use by app.
- **The file holds private data:** names, places, accounts and messages in logs. The summary holds app names and times only.
- Exit code 0 means saved and read, 2 means refused or unreadable, and 130 means cancelled.

```text
adapt logs bug-report -s SERIAL --save report.zip
```

### `adapt logs bug-summary`

Sum up a bug report that is already on your computer.

**Effects.** Offline. Reads one file.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `file` | positional | path | yes |  | An Android bug report `.zip`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report. |

```text
adapt logs bug-summary report.zip
adapt logs bug-summary report.zip --json
```

## `adapt input`

Type text or press keys on a phone. 2 commands.

### `adapt input key`

Press keys on a phone, in order. Join keys with `+` for a combination, such as `CTRL+C`.

**Effects.** Sends key input to the phone's focused window. Nothing else is changed.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `keys` | argument | text | yes |  | Key names or combinations such as TAB, DPAD_UP, or CTRL+C. |
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name or hardware serial. |
| `repeat` | `--repeat` | integer | no | `1` | Repeat the entire sequence. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document. |

- Names are Android's, without `KEYCODE_`: `TAB`, `ESCAPE`, `ENTER`, `DEL`, `FORWARD_DEL`, `DPAD_UP`, `MOVE_HOME`, `PAGE_DOWN`, `F1` to `F12`, letters and digits.
- Exit 0 when every key was sent, 1 on a refused key, an unknown device or a failed call.

```text
adapt input key -s SERIAL TAB DPAD_DOWN CTRL+C --repeat 2
```

### `adapt input text`

Type text into the focused field. ADAPT quotes shell punctuation and spaces automatically, and pastes emoji, Chinese and other text Android cannot type.

**Effects.** Sends input to the phone's focused window. When it pastes, it uses the phone's clipboard for about a second and then puts back what was there.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `text` | argument | text | yes, or `--stdin` |  | Printable single-line text, typed literally. Quotes, `$`, `;`, `&`, `|`, `\` and `%s` need no escaping. Put `--` before text that starts with `-`. |
| `serial` | `--serial` `-s` | text | yes |  | The phone: an adb transport name from `adapt devices` (USB serial, `host:port` or mDNS name), or its hardware serial. |
| `char_delay_ms` | `--char-delay-ms` | integer | no | `0` | Send one character per call with this pause, 0-2000 ms (at most 500 characters). For terminal or IME-heavy apps that drop or double fast input; 250 is a good start. |
| `stdin` | `--stdin` | flag | no | off | Read the text from standard input, so it stays out of your shell history. One line end at its end is dropped. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Spaces are sent as `%s`, the argument is single-quoted and checked by ADAPT's shell guard, and a literal `%s` is split into two calls. Send Enter with `adapt input key -s SERIAL ENTER`. ADAPT does not paste with `--char-delay-ms`, on a locked phone, or when the clipboard holds a picture or file; it then names the characters it could not type, and never repeats your text.
- Exit 0 when every call succeeded, 1 on refused input, an unknown device or a failed call, 3 when the shared adb server cannot be verified.

```text
adapt input text -s SERIAL "it's a \"test\""
adapt input text -s SERIAL --char-delay-ms 250 "ls -la"
adapt input text -s SERIAL --stdin < password.txt
```

## `adapt ports`

Open, list and close port links between a phone and your computer, for example so that an app on the
phone reaches a server on your computer. ADAPT remembers the links it opened and closes only those. 3 commands.

### `adapt ports list`

List a phone's port links and say which ones ADAPT opened.

**Effects.** Read-only.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name or hardware serial. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document. |

### `adapt ports open`

Open one TCP port link. A port that is already linked is left alone.

**Effects.** Adds one port link to the phone and records it on your computer. The link ends when you close it or the phone disconnects.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `direction` | argument | text | yes |  | `forward`: a port on your computer reaches the phone. `reverse`: a port on the phone reaches your computer. |
| `port` | argument | integer | yes |  | The port to open, 1-65535. |
| `target_port` | argument | integer | no | same number | The port on the other side. |
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name or hardware serial. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document. |

### `adapt ports close`

Close the port links ADAPT opened on this phone. Links from other programs stay.

**Effects.** Removes ADAPT's own port links.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact transport name or hardware serial. |
| `port` | `--port` | integer | no | all | Close only the link listening on this port. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document. |

```text
adapt ports open -s SERIAL reverse 8081
adapt ports list -s SERIAL
adapt ports close -s SERIAL
```

## `adapt debug`

Debug-app configuration inspection and a debugger-setup preview. 2 commands.

### `adapt debug inspect`

Read persisted debug-app/wait configuration; do not infer debugger attachment.

**Effects.** Read-only `settings get global debug_app` and `wait_for_debugger`.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Persisted configuration only; runtime selection and debugger attachment are `not_verified`.

```text
adapt debug inspect -s SERIAL --json
```

### `adapt debug plan`

Offline setup preview; executing set-debug-app would force-stop the chosen app.

**Effects.** Offline; prints the `am set-debug-app` command and executes nothing.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `package` | `--package` | text | yes |  | Exact Android application ID such as `com.example.app`; not a component, wildcard or command. |
| `wait` | `--wait` | flag | no | off | Plan `am set-debug-app -w` (wait for debugger). |
| `persistent` | `--persistent` | flag | no | off | Plan `am set-debug-app --persistent`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- The planned command would force-stop the selected app (possibly across users); the plan says so. Restoring a prior selection is separate from clearing.

```text
adapt debug plan -s SERIAL --package com.example.app --wait --json
```

## `adapt rapid`

The Rapid ADAPT option: a test plan, and a test run that undoes itself. 2 commands.

### `adapt rapid plan`

Preview the rapid test loop, with exact target and explicit recovery commands.

**Effects.** Offline; executes nothing and creates no files.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB transport identifier: a USB serial or a wireless `host:port` endpoint. Must be nonblank, free of control characters and must not start with `-`. Never inferred. |
| `package` | `--package` | text | no |  | Optional exact application ID; adds app validation and app-log capture steps. |
| `session_dir` | `--session-dir` | path | no | `rapid-session` | Directory used in the planned snapshot/log paths (default `rapid-session`). Nothing is created. |
| `fast_ui` | `--fast-ui` | flag | no | off | Also plan the opt-in `fast-ui` profile and its restore. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Emits the check -> prepare -> reproduce -> capture -> restore loop as exact commands. It is a plan, not a runner or session supervisor.

```text
adapt rapid plan -s SERIAL --package com.example.app --session-dir test-session --json
adapt rapid plan -s SERIAL --package com.example.app --fast-ui
```

### `adapt rapid run`

Run a flow, change one setting, run the flow again and put the setting back.

**Effects.** Without `--yes` it only shows the plan. With `--yes` it runs the flow twice on the phone, changes one setting and restores it, and creates the snapshot file.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `serial` | `--serial` `-s` | text | yes |  | Exact ADB target from `adapt devices`. |
| `package` | `--package` | text | yes |  | Your app's exact application ID. The flow must name the same one. |
| `flow` | `--flow` | path | yes |  | The flow file to run twice. It must not need variables. |
| `trial` | `--trial` | text | yes |  | The one thing to change: `touches` or `animations-off`. |
| `snapshot` | `--snapshot` | path | yes |  | New file that keeps the original values for recovery. |
| `yes` | `--yes` `-y` | flag | no | off | Run it on the phone. Without it, only preview. |
| `json_output` | `--json` | flag | no | off | Emit one JSON report on stdout. |

- Exit codes: 0 passed or previewed; 1 failed, blocked or not restored; 2 nothing proven; 130 cancelled. See [Rapid ADAPT](rapid-adapt.md).

```text
adapt rapid run -s SERIAL --package com.example.app --flow draft.flow.json --trial touches --snapshot run.json --yes
```

## `adapt tailscale`

Tailnet peers, ADB over a verified tailnet endpoint, and tailnet SSH workers. 13 commands.

### `adapt tailscale peers`

Read local daemon state and minimal peer records; do not contact peers.

**Effects.** Runs `tailscale status --json` locally; contacts no peer.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Identical to `status`. Returns minimal records (ID, host/DNS name, OS, node IPs, online, expired). Online does not mean ADB is listening. `ADAPT_TAILSCALE` selects the client.

```text
adapt tailscale peers
```

### `adapt tailscale status`

Read local daemon state and minimal peer records; do not contact peers.

**Effects.** Runs `tailscale status --json` locally; contacts no peer.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Identical to `peers`.

```text
adapt tailscale status --json
```

### `adapt tailscale guide`

Explain direct-phone, USB-worker and subnet-router paths offline.

**Effects.** Offline.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Direct phone, USB worker and subnet-router paths.

```text
adapt tailscale guide
```

### `adapt tailscale plan`

Preview direct ADB over Tailscale without reading status or touching a phone.

**Effects.** Offline: does not read Tailscale status or contact a phone.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `port` | `--port` | integer | yes |  | TCP port, 1-65535, as currently displayed on the phone. Pairing and connection ports differ and change. |
| `pairing_port` | `--pairing-port` | integer | no |  | Optional current pairing port; adds a `pair` step to the plan. |
| `mode` | `--mode` | text | no | `tls` | `tls` (default: Android 11+ Wireless debugging listener) or `legacy` (an already enabled TCP ADB listener). |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Lists the pair, connect, check and adb steps.

```text
adapt tailscale plan --peer PHONE_PEER --port CONNECT_PORT --pairing-port PAIR_PORT --json
```

### `adapt tailscale probe`

Test one selected peer TCP port; this does not prove ADB authorization.

**Effects.** Opens one TCP connection to the selected peer's numeric tailnet address (4 s timeout).

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `port` | `--port` | integer | yes |  | TCP port, 1-65535, as currently displayed on the phone. Pairing and connection ports differ and change. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- `tcp_open` proves a TCP handshake only: no ADB request, no authorization.

```text
adapt tailscale probe --peer PHONE_PEER --port CONNECT_PORT
```

### `adapt tailscale connect`

Connect and verify exactly one peer's Android ADB listener.

**Effects.** Runs `adb connect` to `TAILNET_IP:PORT`, then verifies identity.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `port` | `--port` | integer | yes |  | TCP port, 1-65535, as currently displayed on the phone. Pairing and connection ports differ and change. |
| `mode` | `--mode` | text | no | `tls` | `tls` (default: Android 11+ Wireless debugging listener) or `legacy` (an already enabled TCP ADB listener). |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Success needs an authorized transport in state `device`, a model/API/identity read and, for `tls`, `service.adb.tls.port` equal to `--port` with API >= 30. If the check fails the connection is left intact and no fallback runs.

```text
adapt tailscale connect --peer PHONE_PEER --port CONNECT_PORT --json
```

### `adapt tailscale check`

Verify an existing tailnet ADB transport, TLS port and device identity.

**Effects.** Read-only verification of an existing transport.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `port` | `--port` | integer | yes |  | TCP port, 1-65535, as currently displayed on the phone. Pairing and connection ports differ and change. |
| `mode` | `--mode` | text | no | `tls` | `tls` (default: Android 11+ Wireless debugging listener) or `legacy` (an already enabled TCP ADB listener). |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Same verification as `connect` without connecting.

```text
adapt tailscale check --peer PHONE_PEER --port CONNECT_PORT --json
```

### `adapt tailscale pair`

Pair with Android's current TLS pairing port; code is never an argv value.

**Effects.** Runs `adb pair` against the selected peer's pairing port.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `port` | `--port` | integer | yes |  | TCP port, 1-65535, as currently displayed on the phone. Pairing and connection ports differ and change. |
| `code_stdin` | `--code-stdin` | flag | no | off | Read the six-digit code from stdin instead of the hidden prompt. There is no argv option for the code. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Code is six digits and read from a hidden prompt or `--code-stdin`; it is not stored or returned. Pairing is authorization, not a connection.

```text
adapt tailscale pair --peer PHONE_PEER --port PAIR_PORT
```

### `adapt tailscale disconnect`

Disconnect this one endpoint only; VPN/listener and other devices are preserved.

**Effects.** Runs `adb disconnect` for this one endpoint.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `port` | `--port` | integer | yes |  | TCP port, 1-65535, as currently displayed on the phone. Pairing and connection ports differ and change. |
| `yes` | `--yes` | flag | no | off | Required. Disconnects only this endpoint. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Does not touch other devices, the phone's VPN or its listener.

```text
adapt tailscale disconnect --peer PHONE_PEER --port CONNECT_PORT --yes
```

### `adapt tailscale adb`

Run a guarded device command: ... -- shell getprop ro.product.model.

**Effects.** Runs one guarded device command on the verified exact endpoint.

Takes the remaining arguments as the command to pass through (unknown options are accepted and forwarded).

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `port` | `--port` | integer | yes |  | TCP port, 1-65535, as currently displayed on the phone. Pairing and connection ports differ and change. |
| `mode` | `--mode` | text | no | `tls` | `tls` (default: Android 11+ Wireless debugging listener) or `legacy` (an already enabled TCP ADB listener). |

- Put the adb command after `--`. Host/server commands (`connect`, `pair`, `tcpip`, `usb`, `root`, `devices`, `kill-server`, ...) and options are refused; ADAPT's normal command guard applies and `shell` times out after 60 s.

```text
adapt tailscale adb --peer PHONE_PEER --port CONNECT_PORT -- shell getprop ro.product.model
```

### `adapt tailscale worker-plan`

Plan an existing SSH-worker operation on a tailnet host, offline.

**Effects.** Offline; same as `ssh plan` against a tailnet host.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `operation` | `--operation` | text | no | `inspect` | Same operations as `ssh plan` (default `inspect`). |
| `device` | `--device` | text | no |  | Exact device identifier on the worker (needed for device-scoped operations). |
| `user` | `--user` | text | no |  | Remote account name (letters, digits, `_`, `.`, `-`; no `@` or shell syntax). |
| `remote_shell` | `--remote-shell` | text | no | `posix` | `posix` (default) or `powershell`: how the remote worker interprets the command line. |
| `remote_adapt` | `--remote-adapt` | text | no | `adapt` | `adapt`/`adapt.exe` on the worker's PATH, or an absolute path ending in that name. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- The worker owns USB/ADB access.

```text
adapt tailscale worker-plan --peer LAB_HOST --operation inspect --device USB_SERIAL
```

### `adapt tailscale worker-run`

Run an allowlisted read-only check on an explicitly verified tailnet worker.

**Effects.** Selects the peer from local Tailscale status (online, unique), then runs `ssh run` against its numeric address.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `operation` | `--operation` | text | no | `inspect` | Same operations as `ssh run` (default `inspect`). |
| `device` | `--device` | text | no |  | Exact device identifier on the worker (needed for device-scoped operations). |
| `user` | `--user` | text | no |  | Remote account name (letters, digits, `_`, `.`, `-`; no `@` or shell syntax). |
| `remote_shell` | `--remote-shell` | text | no | `posix` | `posix` (default) or `powershell`: how the remote worker interprets the command line. |
| `remote_adapt` | `--remote-adapt` | text | no | `adapt` | `adapt`/`adapt.exe` on the worker's PATH, or an absolute path ending in that name. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Existing SSH host-key and key/agent checks apply.

```text
adapt tailscale worker-run --peer LAB_HOST --user USER --operation inspect --device USB_SERIAL
```

### `adapt tailscale worker-mcp-config`

Generate a target-restricted, read-only MCP-over-SSH entry without connecting.

**Effects.** Offline; same as `ssh mcp-config` for one device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `peer` | `--peer` | text | yes |  | Exact, unique tailnet peer: node name, ID, MagicDNS name or Tailscale node IP. Ambiguous, offline or expired peers are refused. |
| `device` | `--device` | text | yes |  | Exact device identifier on the worker. Required. |
| `user` | `--user` | text | no |  | Remote account name (letters, digits, `_`, `.`, `-`; no `@` or shell syntax). |
| `remote_shell` | `--remote-shell` | text | no | `posix` | `posix` (default) or `powershell`: how the remote worker interprets the command line. |
| `remote_adapt` | `--remote-adapt` | text | no | `adapt` | `adapt`/`adapt.exe` on the worker's PATH, or an absolute path ending in that name. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document on stdout instead of the human rendering. |

- Peer is not verified offline.

```text
adapt tailscale worker-mcp-config --peer LAB_HOST --device USB_SERIAL --json
```

## `adapt agent`

Orient an AI agent, register ADAPT's MCP server with AI clients, install the Agent Skill and verify the server. *(since 0.2.0)* `primer` prints text or JSON only: it reads the installed command tree and the MCP tool classification. The group never runs adb, touches a device or opens a connection. ADAPT changes a client's settings only when you run `adapt agent install`, shows the change first, and keeps a backup. Banners, tips and progress are not shown for it.

### `adapt agent primer`

Print the agent primer: what ADAPT is, first steps, the development loop, safety rules, MCP and every command.

**Effects.** Offline. Writes only the primer to stdout.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit the structured primer, with the full command and MCP tool catalog, as JSON. |

- Markdown by default (ASCII only). The JSON document has `what_is_adapt`, `first_steps`, `development_loop`, `safety_rules`, `output_conventions`, `mcp` (start flags, registration forms, per-session tool counts and every tool with its observation or acting kind), `commands` (every visible leaf command with its summary, its effect class `reads_host`, `reads_device`, `acts_on_device` or `changes_host`, and whether it takes `-s`, `--json` and `--yes`), `quoted_commands` and `claim_boundary`.
- Every command the primer quotes is checked against the real command tree by `tests/test_agent_guide.py`; that proves the commands and flags exist, not that a workflow works on a device.
- Bare `adapt agent` prints the same Markdown primer. The root `adapt --help` text points agents here.

```text
adapt agent primer
adapt agent primer --json
```

### `adapt agent clients`

Detect installed AI clients and show, per client, its config path and whether `adapt` is registered.

**Effects.** Reads PATH and config files; writes nothing; starts no client and contacts no device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `json_output` | `--json` | flag | no | off | Emit one JSON document. |
| `project_dir` | `--project-dir` | text | no | current directory | Project directory used for project-scope paths. |

- A client counts as installed when its executable is on PATH or its own config folder exists. Per scope the report gives the config path, whether the file exists, whether an `adapt` entry is registered, and its flags (read-only or not, how many `--device` values; never the serials). A file that does not parse is reported as such.
- Every path comes from environment variables (`HOME`, `USERPROFILE`, `APPDATA`, `XDG_CONFIG_HOME`, `COPILOT_HOME`) and the project directory; with no home variable set, paths that need it are reported as unavailable.

```text
adapt agent clients
adapt agent clients --json
```

### `adapt agent config`

Print the exact entry, or the client's own command, that registers ADAPT. Writes nothing.

**Effects.** Offline; prints only.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `client` | `CLIENT` (argument) | text | yes |  | A client key from [clients](clients.md#register-adapt-with-a-client-adapt-agent). |
| `scope` | `--scope` | text | no | `user` | `user` or `project`. |
| `device` | `--device` | text, repeatable | no |  | Exact transport to restrict the server to. No serial is written unless given. |
| `allow_actions` | `--allow-actions` | flag | no | off | Drop `--read-only`: the tools that act on the phone are offered. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document. |
| `project_dir` | `--project-dir` | text | no | current directory | Project directory. |
| `adapt_path` | `--adapt-path` | text | no | found on PATH | Absolute path of `adapt` to write at user scope. |

- The default is read-only. User scope shows the absolute `adapt` path (a bare `adapt` if it cannot be found); project scope shows a bare `adapt`.
- Exit 2 for an unknown client or scope or a bad `--device`.

```text
adapt agent config claude-code
adapt agent config codex --scope project --device SERIAL
```

### `adapt agent install`

Register ADAPT's MCP server with one or more AI clients.

**Effects.** Changes a client's settings, only here: by the client's own command, or by editing its config file after showing a unified diff, backing the file up to `<file>.adapt-backup-<UTC>`, recording the backup in `agent-installs.json` (beside ADAPT's preferences) and replacing the file atomically. Never starts, restarts or stops a client and never touches a device.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `clients` | `CLIENT...` (arguments) | text | yes |  | Client keys. |
| `scope` | `--scope` | text | no | `user` | `user` or `project`. |
| `device` | `--device` | text, repeatable | no |  | Restrict the server to this exact transport. |
| `allow_actions` | `--allow-actions` | flag | no | off | Register without `--read-only`. |
| `dry_run` | `--dry-run` | flag | no | off | Show the diff and the command; write and run nothing. |
| `yes` | `--yes` | flag | no | off | Approve the change shown; required when not interactive. |
| `replace` | `--replace` | flag | no | off | Overwrite a different existing `adapt` entry. |
| `method` | `--method` | text | no | `auto` | `auto`, `cli` or `file`. |
| `json_output` | `--json` | flag | no | off | Emit one JSON document. |
| `project_dir`, `adapt_path` | `--project-dir`, `--adapt-path` | text | no |  | As for `config`. |

- `auto` uses the client's own command when it is on PATH and can express the whole entry; Codex and Pi need a timeout key their command cannot set, so `auto` edits their file. A client whose config ADAPT does not edit (Claude Code at user scope, OpenCode, Cline, Amp at user scope) is registered through its own command or not at all.
- Refuses, with the entry printed: a print-only client, a client that is not installed, a file that does not parse or has comments, a different existing `adapt` entry without `--replace`, an unresolvable `adapt` path at user scope. `adapt` already registered with the same entry is reported as `unchanged`.
- Timeouts of 180 s are written where a client has a timeout key (Codex `tool_timeout_sec`, Roo Code and Pi `timeout`).
- Exit 0 done or nothing to do, 1 a write or command failed, 2 refused or not confirmed. Without a terminal, `--yes` is required.

```text
adapt agent install claude-code --dry-run
adapt agent install codex cursor --yes
adapt agent install cursor --scope project --yes
```

### `adapt agent uninstall`

Remove only the entry that `adapt agent install` added.

**Effects.** Edits the recorded config file after a diff and a backup; an entry added through a client's own command is reported as a manual step (the client's removal command is not verified here).

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `clients` | `CLIENT...` (arguments) | text | yes |  | Client keys. |
| `scope` | `--scope` | text | no | `user` | `user` or `project`. |
| `dry_run`, `yes`, `json_output`, `project_dir` | `--dry-run`, `--yes`, `--json`, `--project-dir` | flags and text | no |  | As for `install`. |

- Refuses when ADAPT has no record of the install, or when the entry was changed after ADAPT added it.

```text
adapt agent uninstall codex --dry-run
```

### `adapt agent restore`

List the recorded changes, or put a file back as it was before one of them.

**Effects.** `--list` reads the manifest. Restoring backs the current file up first (so a restore can itself be undone), then replaces the file, or deletes a file ADAPT created.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `entry_id` | `ID` (argument) | text | no |  | A record id from `--list`. |
| `list_all` | `--list` | flag | no | off | List recorded changes with their backups. |
| `force` | `--force` | flag | no | off | Restore even though the file changed after ADAPT wrote it. |
| `dry_run`, `yes`, `json_output` | `--dry-run`, `--yes`, `--json` | flags | no | off | As for `install`. |

```text
adapt agent restore --list
adapt agent restore ID --yes
```

### `adapt agent skill print` and `adapt agent skill install`

Print, or copy, the Agent Skill (`SKILL.md` and `references/`) that ships in the wheel.

**Effects.** `print` is offline. `install` writes the skill under `.agents/skills/adapt` and `.claude/skills/adapt` (project scope, in the project directory) or the user-scope equivalents, after a diff and with backups.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `scope` | `--scope` | text | no | `project` | `project` or `user`. |
| `target` | `--target` | text | no | `agents,claude` | Comma-separated: `agents`, `claude`, `kiro`, `github` (`.github/skills`, or `~/.copilot/skills` at user scope). |
| `replace`, `dry_run`, `yes`, `json_output`, `project_dir` | `--replace`, `--dry-run`, `--yes`, `--json`, `--project-dir` | flags and text | no |  | As for `install`. |

- A different existing skill file is refused unless `--replace`. A test checks that every command the skill quotes exists in the command tree.

```text
adapt agent skill print
adapt agent skill install --scope project --dry-run
```

### `adapt agent agents-md`

Print, or write, the short ADAPT block for a project's `AGENTS.md`.

**Effects.** `print` is offline. `--write` inserts the block, or replaces only what lies between `<!-- adapt:begin -->` and `<!-- adapt:end -->`, after a diff and with a backup. Unbalanced or repeated markers are refused.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `action` | `ACTION` (argument) | text | no | `print` | `print` or `write`. |
| `write` | `--write` | flag | no | off | Same as the action `write`. |
| `file` | `--file` | text | no | `AGENTS.md` in the project directory | File to change. |
| `dry_run`, `yes`, `json_output`, `project_dir` | `--dry-run`, `--yes`, `--json`, `--project-dir` | flags and text | no |  | As for `install`. |

```text
adapt agent agents-md print
adapt agent agents-md --write --yes
```

### `adapt agent verify`

Start `adapt mcp` as a child process, run the MCP handshake and `tools/list`, and report.

**Effects.** Starts one local child process and stops it. No device is contacted and no AI client is involved, so a pass does not show that a client accepts the registration.

| Parameter | Flags | Type | Required | Default | Description |
|---|---|---|---|---|---|
| `client` | `CLIENT` (argument) | text | no |  | Verify the `adapt` entry registered with this client; omit to verify this installation (`adapt mcp --read-only`). |
| `timeout` | `--timeout` | number | no | 20 | Seconds (1-120) before the child is given up on. |
| `json_output`, `project_dir`, `adapt_path` | `--json`, `--project-dir`, `--adapt-path` | flag and text | no |  | As for `config`. |

- Runs a registered command only when it is `adapt mcp ...`; anything else a config names is refused. Exit 0 ok, 1 failed or timed out, 2 refused or not registered.

```text
adapt agent verify
adapt agent verify claude-code
```

---

Related: [features](features.md), [architecture](architecture.md), [MCP access](mcp-access.md), [known limitations](known-limitations.md). Existing topic guides such as [Tailscale](tailscale.md), [SSH workers](ssh-workers.md) and [DeX for PC](dex-pc.md) go deeper on individual command families.
