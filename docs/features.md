# Features

ADAPT (Android Device Agent Provisioning Toolkit) is an alpha toolkit of **20 functional areas** exposed through **132 visible CLI leaf commands in 20 groups** and **40 MCP tools**. This guide says what each area does, which commands and tools implement it, what it deliberately does not do, and how much evidence stands behind it. It describes 0.10.0; changes are marked with the release that introduced them. 0.1.1 has 64 visible leaf commands and 59 authored help topics.

Counts, flags and examples are taken from the 0.10.0 source. See the [command reference](command-reference.md) for every flag, [MCP access](mcp-access.md) for the tool schemas, [architecture](architecture.md) for topology diagrams and [known limitations](known-limitations.md) for open gaps. `docs/feature-inventory.json` holds the machine-readable inventory behind the counts.

## At a glance

| What | Count |
|---|---|
| Functional areas | 20 |
| Visible CLI entries / leaf commands / groups (root + 19) | 152 / **132** / **20** |
| Hidden compatibility aliases | 2 (`home`, `give-me-everything`) |
| MCP tools | **40** = 24 observation + 16 mutating; `--read-only --device` exposes 23 (15 bound to the allowed devices, 7 host-level or offline, plus `test_status`) |
| Catalog tools / goals | **17** / **6** (2 with automatic acquisition, 15 manual guidance) |
| Developer Options profiles / inspected settings | **16** / **13** |
| Authored help topics | **126** |
| Android baselines in the offline matrix | 10 (API 29-37 = Android 10-17, including 12L, plus API 38 = Android 18 beta, for planning only) |
| Samsung devices with recorded observations | Pre-release builds: 2 phones (API 33 and API 37). 2026-11-14: an API 33 phone, an API 37 phone and an API 36 tablet, with released 0.1.1 and native receiver sessions with each. All from a Windows 11 host |
| Offline tests | 0.1.1: 917 Python tests in 33 modules (all passed on Windows, Python 3.13) and 20 native `#[test]` functions. 0.10.0: 5,831 collected Python tests and 166 native `#[test]` functions. See [validation](validation.md) for recorded device observations. CI runs both suites on every push to `main` and every pull request. Not a pass rate |
| Failure guides (`adapt explain --list`) | **421** in 0.10.0, including 34 native receiver reason codes and 19 native receiver command outcomes; none in 0.1.1 |

ADAPT 0.10.0 adds press and hold, double tap, and tap conditions, and reads more information from the screen. 0.9.0 types emoji, Chinese and other text Android cannot type itself, takes several screenshots in a row, and takes a picture after a step you choose. 0.8.0 showed what changed between two pictures, or between two desktop tests, with `adapt compare`. 0.7.0 added `adapt desktop test`, which tests your app in windows on the phone's desktop, a check whether the bootloader is really locked, summaries of update files and bug reports, and a view of what uses an app's memory. It also let AI agents pinch, press key combinations and read smaller screen lists. 0.6.0 opened your phone's own desktop on your computer with `adapt desktop open`, moved files and text between the two, and added commands that test an app under other settings, on a slow connection and after Android closed it. 0.5.2 gave the wireless DeX receiver a living sky while it waits and a new settings menu. 0.5.1 fixed wireless DeX sound, picture recovery and status reporting. 0.5.0 made wireless Samsung DeX beta and added `adapt dex receiver-check`. 0.4.1 made the native receiver ask before a new phone connects and `adapt upgrade` check a release before installing it. 0.4.0 added `adapt find`, `adapt record`, `adapt app crash`, `adapt app perf` and `adapt flow`, and MCP actions that return the new screen. 0.3.2 added `adapt mirror`. 0.3.1 added `adapt app uninstall`. ADAPT 0.3.0 added `adapt upgrade`, `adapt stats` and `adapt input text` to 0.2.0. 0.2.0 added `adapt explain`, the `adapt agent` commands and the four `dex receiver-*` commands to 0.1.1. It also adds the `dev-options profiles`, `catalog` and `pixel-16kb-check` commands (a help topic each), and ten Developer Options profiles.

### Evidence levels used below

| Label | Meaning |
|---|---|
| **Offline-tested** | Automated tests with mocked `adb`/`ssh`/`tailscale`/archives. No device was involved. |
| **Observed** | Also exercised in bounded sessions on a Samsung device from a Windows 11 host: on pre-release builds, or with the released 0.1.1 code on 2026-11-14 (the label says which). A snapshot, not certification; 0.2.0 changes to an observed command are offline-tested only, except the runs listed in [validation](validation.md). |
| **Planning** | Prints advice or exact commands; executes nothing. |
| **Experimental** | Firmware-, radio- or Windows-version-dependent; manual steps; no compatibility promise. |

Counts of tests are not a pass rate and are never added to physical observations. Physical evidence comes from a Windows 11 host and almost entirely from Samsung devices: two phones (Android 13/API 33 and Android 17/API 37) on pre-release builds, and on 2026-11-14 short passes of 0.1.1 on an Android 13 phone, an Android 17 phone and an Android 16 tablet, all from one Windows 11 PC with one Wi-Fi adapter. Pre-0.2.0 development code (Python) was run on devices only for the DeX inspection commands during DeX sessions on the Android 17 phone and the Android 16 tablet and for the `dex receiver-*` commands, in the 2026-11-16 sessions (three profiles and some acting MCP tools on an Android 13 phone, read-only on a Pixel) and in read-only checks on two phones on 2026-12-14; no run from Linux is recorded (see [validation](validation.md)). Linux is offline-tested only, and macOS is not supported. Every other API level, OEM, host architecture and external AI client is untested. Android 10 is covered by the offline matrix and the legacy USB-first flow only.

---

## 1. Host provisioning

**`adapt setup`** | MCP `setup_status` (read-only) | *Offline-tested*

Downloads Google's official Platform-Tools archive (HTTPS, `dl.google.com` only) into user scope, verifies its digest (explicit `--sha256`, else Google's repository metadata; a mismatch always fails), extracts it with path-traversal and size protections, checks the staged `adb` version (>= 34.0.0), swaps it in atomically and, unless `--no-path`, adds it to the user `PATH`. `--dry-run` previews, `--isolated` uses `~/.android/platform-tools`, `--force` replaces a healthy install. On Linux it needs an x86-64 host, because Google's Linux archive contains x86-64 programs only. *Since 0.2.0:* if setup's own install folder already holds a healthy `adb` that is not on `PATH`, setup adds that folder to `PATH` without downloading again; on macOS it refuses before doing anything; an aborted or failed setup exits non-zero; and a setup that succeeded with a usable `adb` exits 0 even when USB-permission or device findings remain (they are still reported, and `--json` carries the doctor's own result in `doctor_status` and `doctor_exit_code`).

Does not: use `sudo`/UAC, touch `ANDROID_HOME` or system paths, install USB drivers or OS packages, or replace another ADB installation. It asks for confirmation when standard input and standard error are both terminals; with neither `--yes` nor a terminal it stops before downloading or changing anything. Fresh-installer acceptance on both host OSes is not established.

```text
adapt setup --dry-run
adapt setup --yes --isolated --no-path
```

## 2. Doctor and driver guidance

**`adapt doctor`** | MCP `doctor` | *Observed* (Windows 11 host with the two Samsung phones) and offline-tested

Locates `adb` (PATH, `ANDROID_HOME`, user-scope directories, `ADAPT_ADB`), checks the version, origin and PATH configuration, inspects the **shared server on port 5037** (owner, root/system ownership, version match), checks Windows PnP USB driver state or Linux `udev`/`plugdev`, and lists transports. Exit codes: 3 unsafe server, 1 missing toolchain, 2 device unauthorized/permissions, 0 ok. `--json` emits a machine report; `--fix` prints remediation text only. The Linux path (`udev`/`plugdev`, distribution-package detection) is offline-tested only. 0.1.1 treats every Linux host as Debian. *Since 0.2.0:* doctor reports Debian-family hosts (from `/etc/os-release`) as `debian`, other Linux as `linux` with distribution-neutral advice, and macOS as unsupported; it reports the `adb` that ADAPT's commands use and says when it is not on `PATH`; a distribution-packaged `adb` at or above 34.0.0 is a warning rather than a failure; the Linux port-5037 check scans every listener in `/proc/net/tcp` and `/proc/net/tcp6`; on Windows, a driver problem on a USB device that is not confirmed as Android is a warning rather than a failure; and running as root or Administrator prints a warning. It also warns on Platform-Tools releases with a problem Google documents, and reports the running server's USB and mDNS backends and the phones adb lists with wireless debugging, without ever starting a server to do so.

Does not: repair drivers, kill the daemon, delete adb keys, or run `sudo` by itself. In an interactive terminal a `Next action` menu follows; its `udev` choice runs the udev-rule sudo commands and its `setup` choice runs setup, **only if you pick them**. Opening Device Manager on Windows is for manual driver work. In 0.1.1 the `udev` choice reads `packaging/linux/51-android.rules` from a source checkout, and the 0.1.1 wheel does not contain that file. *Since 0.2.0:* the wheel includes the rules file and doctor's advice names its installed path.

## 3. ADB and wireless transports

**`adapt devices`, `adapt adb`, `adapt pair`, `adapt connect`** | MCP `list_devices`, `device_info` | *Observed* (USB, simultaneous USB and Wi-Fi, private routed wireless) and offline-tested

- `devices` runs `adb devices -l` behind the shared-server preflight.
- `adb` passes one command to the resolved adb after a safety check. Refused: `kill-server`, `sudo`, `uninstall`, `pm clear`, bare `shell`, unbounded `logcat`, and shell payloads ADAPT cannot inspect (unquoted `; | & < > $`, nested shells). Shell commands time out after 60 s. With exactly one ready device and no `-s`, it pins that device; with several you must pass `-s`. (The MCP tools that act on the phone do not pick a device this way in 0.2.0; see section 19.) Anything not refused runs as typed with no snapshot, including `adb root`, `adb reboot bootloader` and `adb sideload`. It is a guarded command runner, not a general shell.
- `pair` and `connect` wrap `adb pair` and `adb connect` with bounded timeouts and result checks. **Pairing is not a connection**; Android 11+ uses two different, changing ports. Android 10 uses the legacy USB-first workflow.
- `adapt pair --qr` shows adb's one-time QR code in your terminal (Platform-Tools 37.0.3 or newer). The code is a secret, so it works only in an interactive terminal and is never captured.
- `list_devices` and `adapt detect scan --json` report the connection type adb gives (`transport_source: adb`), or a guess from the serial when adb cannot say (`serial_guess`), and USB speeds when adb reports them.

```text
adapt devices
adapt pair --qr
adapt pair 192.0.2.10:PAIR_PORT
adapt connect 192.0.2.10:CONNECT_PORT
adapt adb -s SERIAL shell getprop ro.build.version.release
```

## 4. Console and branding

**`adapt console`** (hidden alias `home`; bare `adapt` in a terminal) | *Observed* in a Windows terminal; offline-tested

An original fading ASCII wordmark and **nine screens**: Host/drivers/setup; Devices/wireless/Tailscale; Apps/developer testing; Displays/Samsung DeX; Tools/ROM workflows/Give Me Everything; AI/MCP/SSH workers; Rapid ADAPT; Logs/help/preferences; All commands. `H` Home, `B` Back, `N`/`P` pages, `R` runs a selected command. `--no-redraw` gives append-only output for screen readers and basic terminals; `--no-banner` or `ADAPT_NO_BANNER=1` hides the logo.

The console is a browser over the CLI: each selection runs the normal command with its normal confirmations. It is not a second execution engine.

## 5. Help, tips and guides

**`adapt help-me`, `adapt explain` (since 0.2.0), `adapt tips`, `adapt guide`** | *Offline-tested*

`help-me` explains workflows and, with `--all`, lists every command and option of the installed build. There are **92 authored topics** (59 in 0.1.1) with a generic example and a boundary note, covering command groups, most commands and four workflow topics (`wireless`, `device_manager`, `udev`, `recheck`). `tips on|off|status` stores a per-user preference; `--no-tips` and `ADAPT_TIPS=0` override it per run. Tips never appear for `--json`, MCP or non-terminal output. `guide` prints short official-tooling notes for `testing`, `rom`, `ai`, `wireless`. *Since 0.2.0:* when a command fails in a terminal, ADAPT adds a short `Why:`/`Try:`/`More:` block after its error line (one `More: adapt explain ID` line when output is redirected); `adapt explain ID|KEYWORD|TEXT` shows the full guide offline and `adapt explain --list` lists every known failure; JSON and MCP errors carry the same guidance as a `failure` object; and an unexpected error prints a short report instead of a Python traceback (`ADAPT_DEBUG=1` shows it). Errors and refused or failed results get a specific guide where ADAPT tagged them (315 guides) and the generic `internal.unclassified` guide otherwise. The `dex receiver-*` commands use the same guidance: their refusals and failures name a `dexpc.native_receiver.*` guide, or the `dexpc.receiver.CODE` guide of a reason code the receiver recorded, and `receiver-status` also keeps explaining that code in its own `last_failure` block. The guidance has offline tests only and has not been seen on a real failure ([help](help.md#failure-guidance)).

## 6. Goal-based tool catalog

**`adapt tools list|info|plan`** | MCP `tool_catalog` | *Planning* (offline-tested)

A curated catalog of **17 tools across 6 goals**, with purpose, source, license, acquisition guidance and PATH observation. `plan GOAL` adds a host assessment and, for builds, your supplied branch and device codename.

| Goal | Tools |
|---|---|
| `testing` | platform-tools, android-sdk-command-line, android-cli, perfetto |
| `mirroring` | platform-tools, scrcpy |
| `remote-worker` | openssh |
| `aosp-build` | git, repo, gpg, java, python, ccache |
| `lineage-build` | git, repo, gpg, java, python, ccache |
| `image-inspection` | python, avbtool, unpack_bootimg, simg2img, lpunpack, payload-dumper-go |

Aliases: `adb`, `fastboot` (platform-tools), `ssh` (openssh), `sdkmanager`, `python3`, `javac`. A PATH hit means "an executable with that name exists": no provenance, version or branch-compatibility check, and nothing is run. Build-host labels are guidance: native Windows `unsupported`, WSL `qualified_unverified`, x86-64 Linux `requires_upstream_review`. **ADAPT never builds a ROM, syncs sources, or flashes**; the catalog is manual ROM-gathering guidance and most entries are not installed by ADAPT.

## 7. Verified scrcpy installation

**`adapt tools install scrcpy`** | *Offline-tested*

Installs the pinned scrcpy v5.1 into a managed user directory after confirmation: per-archive SHA-256, allowlisted GitHub hosts, bounded redirects, download size, expansion ratio and member count, zip-slip/tar-bomb protection, and a receipt. Managed assets: Windows x86-64, x86, ARM64 and Linux x86-64. Reuses an existing scrcpy instead of replacing it. Never edits `PATH` or launches scrcpy. `--dry-run` previews; `--json` requires `--yes`.

## 8. Give Me Everything

**`adapt everything`** (hidden alias `give-me-everything`) | *Offline-tested*

A confirmed batch of the **implemented** steps only: host check, Platform-Tools (reuse or verified install), scrcpy (reuse or pinned install), host check again, a read-only fastboot listing, catalog PATH observation, and read-only per-device inspections for explicit `--device` targets. **Only 2 of the 17 catalog tools have an installer; the other 15 get guidance** and are reported as `located_unverified` or `manual_required`. It performs no device mutation, system package or driver install, pairing, profile, APK install, mirror launch, SSH or hypervisor action. It is not atomic. `--json` execution requires `--yes`.

```text
adapt everything --dry-run
adapt everything --yes --device SERIAL --json
```

## 9. Android capability matrix

**`adapt android versions|capabilities`** | MCP `android_versions`, `android_capabilities` | *Offline-tested* matrix; *Observed* on API 33 and 37 (pre-release builds) and on API 33, 36 and 37 with 0.1.1

| API | Android | | API | Android | | API | Android |
|---|---|---|---|---|---|---|---|
| 29 | 10 | | 32 | 12L | | 35 | 15 |
| 30 | 11 | | 33 | 13 | | 36 | 16 |
| 31 | 12 | | 34 | 14 | | 37 | 17 |

`versions` is offline. `capabilities` reads identity properties from one exact transport and rates 11 capabilities (USB ADB, pairing-based wireless ADB from API 30, ADB Wi-Fi 2.0 at API 37, legacy USB-first TCP, screenshot, UI Automator, scrcpy audio from API 30, existing-display mirroring, new virtual display from API 29, input routing, developer-option keys). The result is **version eligibility, not OEM certification**. ADB Wi-Fi 2.0 additionally needs adb 37.0.0+ and runtime mDNS evidence.

## 10. Root, ROM and bootloader detection

**`adapt detect scan|inspect`** | *Offline-tested*; `inspect` *observed* with 0.1.1 on three Samsung devices (2026-11-14)

`scan` lists ADB and fastboot transports independently. `inspect` reads `getprop`, `id -u` and `command -v su` over ADB (or `fastboot getvar` over fastboot) and reports root indicators, custom-ROM property markers (Lineage, crDroid) and bootloader lock evidence from three Android-reported properties. Everything is a **heuristic**: a missing `su` does not prove a device is unrooted, `test-keys` or an unlocked bootloader does not prove a custom ROM, and self-reported properties are not attestation. **Root and ROM indicators are not proof.** Samsung Download/Odin mode is not fastboot and is not detected. It never reboots, unlocks, flashes, runs `su` or requests `adb root`; there is no automatic unlock, flash or ROM build anywhere in ADAPT.

**`adapt detect attest`** asks the secure hardware whether the bootloader is locked and checks the signed answer up to a key that belongs to Google, so altered software cannot simply claim it ([details](device-detection.md#what-the-secure-hardware-says)). **`adapt ota inspect`** reads an update file on your computer or at an HTTPS address: its build, patch level and partitions, whether it is older than the phone's system, and whether a Pixel can still go back to it. It installs nothing. **`adapt detect shizuku`** shows whether Shizuku is installed and running.

## 11. Recoverable developer profiles

**`adapt dev-options inspect|explain-device|profiles|apply|restore|catalog|pixel-16kb-check`** | MCP `developer_options_inspect` | *Observed*: inspection on pre-release builds (the stay-awake settings on both phones) and with 0.1.1 on three devices; one `apply --profile touches` and `restore` with 0.1.1 on an Android 13 phone (`show_touches` 0, then 1, then 0). The ten newer profiles, the property and command-pair entries, device detection, the catalog and the page-size check are new *since 0.2.0*. Three of those profiles (`input-visualization`, `layout-debug`, `lifecycle-stress`) were applied and restored on one Android 13 phone; the other seven are offline-tested only. The read output formats were written from AOSP source reading, not captured from a phone

13 inspected settings and 16 profiles. Three mechanisms share one snapshot model: Settings Provider keys (numeric, enum or pattern rules), `debug.*` properties (restored with `setprop`, or emptied when unset) and command pairs with strict read parsers (`wm density`, `cmd battery`, Doze, night mode, debug app, compile, standby bucket, app ops, app locales, Data Saver, airplane mode). **Property changes take effect when the app restarts**; ADAPT uses no raw Binder calls and no SystemProperties poke.

| Profile | Writes | Notes |
|---|---|---|
| `fast-ui` | `window_animation_scale`, `transition_animation_scale`, `animator_duration_scale` = 0 | Opt-in; can hide animation-dependent bugs |
| `touches` | `show_touches` = 1 | |
| `stay-awake` | ORs the **USB bit (2)** into `stay_on_while_plugged_in`, **preserving AC/wireless bits** | Needs USB power; does not unlock or override device policy; readback is not proof of wakefulness; refuses unknown values |
| `desktop-testing` | `enable_freeform_support` = 1, `force_desktop_mode_on_external_displays` = 1 | API 29-37 only; may need a manual reboot; OEM may ignore |
| `layout-debug` | `debug.layout` = true, `debug_view_attributes` = 1 | API 29-37; app restart and an effect check |
| `lifecycle-stress` | Don't keep activities, show background ANRs, first-crash dialog | Settings only (`am kill` and rotation are your steps); on Android 17 Don't keep activities had no effect right after the write; use `adapt app resilience` to test an app that Android closed |
| `performance-capture` | `cmd package compile -m speed-profile -f PKG`, USB stay-awake | Needs `--package`; **restore is approximate** (`compile --reset`) |
| `battery-doze` | `cmd battery unplug`, Doze `force-idle`, standby bucket `rare` with `--package` | USB only (refused over wireless adb); **restore is approximate** for Doze |
| `rtl-large-font` | `debug.force_rtl` (property and setting), `font_scale`, `wm density`, per-app locale `ar` with `--package` (Android 13+) | App restart and an effect check; Samsung may clamp the font scale |
| `accessibility-display` | Night mode, high-contrast text, bold text (Android 12+); options `daltonizer`, `force-dark` | Colour simulation is not visible in screenshots |
| `input-visualization` | Show touches, show key presses (Android 15+); option `pointer-location` | |
| `network-degraded` | Download rate limit (Android 13+); option `airplane-mode` (Android 11+) | USB only (refused over wireless adb); the kernel may ignore the limit |
| `background-restricted` | App op `RUN_ANY_IN_BACKGROUND` = ignore, Data Saver on | Needs `--package`; **restore is approximate** for the app op |
| `debugger-attach` | `am set-debug-app -w --persistent PKG` | Needs `--package` and a debuggable app; without a restore the app waits for a debugger at every launch |

`profiles` lists each profile with its API range, maker layer, package need and whether this phone is eligible and why not (it contacts the phone and reads only). `inspect` also returns read-only detection: Pixel, Samsung or other from the maker and brand, the One UI version (a property **Samsung does not document**), the Pixel build id and SoC, build type, page size, form factor hints, whether a device administrator is present, and the transport. Samsung **Auto Blocker** (One UI 6 and later) can block USB commands: when a write fails on such a phone the failure guidance says to check Settings > Security and privacy > Auto Blocker; ADAPT never changes it. `catalog` is an offline, curated 216-entry guide (read-only, reversible, "do this on the device" and never-automate entries, each with sources and confidence); `inspect --all` reads the entries that have an allowlisted read. `pixel-16kb-check` reads the page size and points to the emulator image or the Pixel toggle, which needs an unlocked bootloader and wipes the device; ADAPT never changes it. A stored value is not proof of effect: the apply result names the profiles that need an effect check (a screenshot or a lifecycle log line) and says where restore is approximate.

| Inspected (13) | Table / key |
|---|---|
| developer_mode, usb_debugging, wireless_debugging | `global`: `development_settings_enabled`, `adb_enabled`, `adb_wifi_enabled` |
| stay_awake | `global`: `stay_on_while_plugged_in` |
| three animation scales | `global`: `window_animation_scale`, `transition_animation_scale`, `animator_duration_scale` |
| show_touches, pointer_location | `system`: `show_touches`, `pointer_location` |
| dont_keep_activities | `global`: `always_finish_activities` |
| show_background_anrs | `secure`: `anr_show_background` |
| freeform_windows, force_desktop | `global`: `enable_freeform_support`, `force_desktop_mode_on_external_displays` |

`apply` writes only the allowlisted entries of one profile through allowlisted argv shapes, after exclusively creating a 0600 snapshot bound to device serial, build fingerprint and Android user (schema 2; schema 1 snapshots still restore); each write is read back, and a failure rolls back what was applied. `restore` puts back originals **only if an entry still holds the value the profile applied**; anything else is a conflict that aborts without changes and keeps the snapshot. Restore is **best-effort** and explicit. Details: [Developer Options](dev-options.md).

## 12. App, build and debug validation

**`adapt app validate|build-modes`, `adapt debug inspect|plan`** | MCP `app_validate`, `build_modes`, `debug_app_inspect` | *Offline-tested*

`app validate` checks that an exact package is installed for the current user and, optionally, `--expect-version-code` and `--expect-debuggable true|false` (exit 0 passed, 1 failed, 2 inconclusive). `debug inspect` reads the persisted debug-app and wait-for-debugger settings. `debug plan` prints the `am set-debug-app` command and notes that **running it would force-stop the app**. `build-modes` explains debuggable vs variant vs R8 vs profileable vs signing.

`app uninstall` *(since 0.3.1, offline-tested)* previews the removal of one user-installed app: its version, the Android users that have it, and that its data will be erased. It removes the app only with `--yes` and the previewed `--expect-version-code`, then checks for the package under each identified Android user. It refuses system apps. There is no MCP tool for it.

**Debug app inspect/plan never attaches a debugger.** A non-debuggable result does not prove R8 or a signer, and `passed` means only the requested checks passed.

`app crash` *(since 0.4.0)* reports an app's last crash or freeze with its exception, stack and first app frame. `app perf` *(since 0.4.0)* reports frame times and memory, and `--cold-start` measures how long the app takes to open ([details](app-evidence.md)).

`adapt flow check|run` *(since 0.4.0)* replays up to 20 saved steps on the phones you name: open an app, tap by label, type, wait for a screen ([details](flows.md)). `adapt flow matrix` runs one at several font sizes, screen widths, animation speeds or themes and puts your setting back ([details](flow-matrix.md)). `adapt app network-trial` runs one again on a slow connection and measures that it really was slow ([details](network-trial.md)). `adapt app resilience` checks whether what a flow left half-finished is still there after leaving the app, and after Android closes it in the background ([details](app-resilience.md)). `adapt app compat` lists the Android behavior changes that turn on when your app raises its target version, and tries one on a test build ([details](app-compat.md)). `adapt flow journey` reads a Google Journey test and can write a starting flow from it.

`adapt app heap` lists the Java and Kotlin classes that use an app's memory and compares two snapshots. `adapt app memory-trial` runs a flow under a lower memory limit on Android 17 and removes the limit again. `adapt app backup-check` backs up a test build, erases it, restores it and runs a flow to see whether the data came back. `adapt app functions` lists the functions an app offers to assistants on Android 16 and newer, and `adapt app function-run` runs one with `--yes`.

`adapt app disable` switches off preinstalled apps after saving their state to a file, refuses apps the phone needs, and `adapt app restore-disabled` puts them back.

**`adapt input text` (since 0.3.0)**, **`adapt input key`**, **`adapt ports`** | MCP `type`, `key` | *Offline-tested*

Types one line into the focused field. Quotes, `$`, `;`, backslashes and a literal `%s` arrive as written, and `--char-delay-ms` paces the characters for terminal apps.

## 13. Logs and vendor diagnostics

**`adapt logs capture|diagnostic|guide|bug-report|bug-summary`** | MCP `app_logs`, `diagnostic_logs`, `logging_guide`, `logcat_tail` | *Observed* (DeX system-log capture on the API 33 phone only); app log capture and tag filtering are offline-tested

- `capture`: finite `logcat -d` for the package's **UID** on `main`/`crash`, up to 500 lines and 128 KiB, never clearing buffers, no device-wide fallback.
- `diagnostic`: recent lines for fixed tags (`window`, `dex`, `print`) on the device clock, 1-10 minutes; never enables verbose producers.
- `bug-report`: saves Android's full bug report in a new file and sums up crashes, freezes, restarts and battery use. `bug-summary` does the same for a file you already have.
- `guide`: offline notes separating Samsung verbose switches (manual), vendor logging, window, DeX, print, Wi-Fi and app logging.

Exports (`--output`) create new 0600 files and never overwrite. Logs may contain private data; an empty capture does not prove the absence of a crash and is not a test pass.

## 14. Screen mirroring and desktop app testing

`adapt mirror` *(since 0.3.2)* shows one device's own screen in a scrcpy window, with mouse and keyboard control unless `--view-only` is given. It mirrors the main display of a phone, tablet or watch, previews without `--yes`, and reports whether scrcpy is still running after 4 seconds, not whether the picture is correct.

`adapt record` *(since 0.4.0)* records one device's screen to a new MP4 file for up to 60 seconds ([details](app-evidence.md#adapt-record)).

`adapt compare` finds what changed between two pictures on your computer, or between the pictures of two `adapt desktop test` runs, and can save them with the changes outlined. It needs no phone. See [Compare pictures](compare.md).

`adapt desktop open` opens a phone's own desktop in a window on your computer: DeX on Samsung (One UI 8+), Android's desktop on Pixel (Android 17+, or a basic one on Android 16). It is sized for your screen, plays the phone's sound on your computer and changes no phone setting. Files dropped on it go to the phone's Download folder without replacing anything, and copied text is shared. `adapt files send|get|list` copies files both ways with a checksum. On Windows, a shelf beside the desktop (`adapt files shelf`) holds the phone's newest files, ready to drag into any program. `adapt desktop app` opens an app there as a window and places it left, right, full or center. *Observed* on an Android 16 Samsung tablet, a Pixel 8 Pro and a Pixel 7 Pro; windows on the Pixels only.

**`adapt desktop inspect|plan|enable|start|open|app`** | *Offline-tested*; `inspect` *observed* with 0.1.1 on three Samsung devices (2026-11-14)

`adapt desktop test` opens your app on a temporary desktop as a window on the left, on the right, in the center and at full size. It takes a picture of the window at each size, runs your flow in it, looks for crashes, resizes the window while the app is running and closes the desktop. *Observed* on a Pixel 8 Pro, a Pixel 7 Pro and a Galaxy S25 Ultra. See [Test your app in resizable windows](desktop-test.md).

`inspect` observes freeform/secondary-display features, two desktop settings and displays. `plan` previews `scrcpy --new-display=SIZE/DPI --start-app=PACKAGE --no-audio --no-vd-destroy-content --mouse-bind=++b+`; `--audio` plays the sound on your computer instead. `enable` applies the `desktop-testing` profile with a snapshot. `start` (needs `--yes`, API 29-37, scrcpy 3.1+) launches one scrcpy process for a separate app display and leaves existing mirrors alone. A virtual display tests multi-window behavior; it **does not prove Samsung DeX** or desktop window decorations.

## 15. Samsung DeX and the PC bridge

**`adapt dex ...` (18 commands)** | MCP `dex_inspect`, `dex_displays` | *Beta*: DeX detection, `pc-probe`, `pc-attach` and the native receiver's picture, mouse and keyboard. *Experimental*: `pc-start` and the receiver's sound; *Observed* on pre-release builds on the API 33 phone (display inspection, dual mirroring and a receiver-started session; not ADAPT's own activation) and with 0.1.1 on three devices (`inspect`, `list-displays`, `pc-probe`); pre-0.2.0 `inspect` confirmed DeX from display flags on an Android 17 phone and an Android 16 tablet, one wireless session each

| Command | Role |
|---|---|
| `open` | Open the DeX desktop of a One UI 8+ phone or tablet in a window, over a cable or Wi-Fi debugging, with sound; sized for your screen |
| `inspect`, `list-displays` | Read DeX/desktop-mode evidence and logical displays. Display IDs are runtime values |
| `receiver-plan`, `receiver-check`, `receiver-status`, `receiver-start`, `receiver-stop` | Explain both PC receiver routes; check that your computer is ready; read, start and gracefully stop a native receiver you built (see below) |
| `plan-dual-mirror`, `mirror` | Plan or launch two scrcpy windows (display 0 and a confirmed DeX display); API 33-37, scrcpy 2.0+ |
| `pc-plan`, `pc-receiver-plan` | Offline previews (phone-side activation; Microsoft receiver setup) |
| `pc-probe`, `pc-attach` | Run a temporary locally built helper to observe Samsung state; attach a scrcpy window to a positively identified, externally started DeX desktop |
| `pc-start`, `pc-status`, `pc-stop`, `pc-restore` | Trial activation (`loopback` or `overlay`) with an owned supervisor, snapshot, stop and recovery |

DeX state detection: `inspect` reads `dumpsys desktopmode`. With 0.1.1 it reported `unknown` on an Android 13 phone while wireless DeX was active, because that phone prints its state in a form the 0.1.1 parser does not recognise. *Since 0.2.0:* that form is recognised for active dual-mode and idle DeX (tested offline against that phone's output, not re-run on the phone; standalone and wired DeX were not captured), and a device that answers no query is reported as unreachable instead of non-Samsung. One UI 8 and 9 (an Android 16 tablet and an Android 17 phone) have no `desktopmode` service, so with 0.1.1 `inspect` reports `unknown` there and `plan-dual-mirror` and `mirror` cannot confirm a DeX display. *Since 0.2.0:* when that service is absent on a Samsung device, `inspect` confirms DeX only when exactly one external display carries both `FLAG_WIRELESS_DEX_DISPLAY` and `FLAG_EXTERNAL_DEX_HOSTING` ([DeX](dex.md#display-flag-evidence-service-absent)). On 2026-11-14 that confirmed DeX on the Android 17 phone and the Android 16 tablet, each during one wireless DeX session to the native receiver, and on the phone `plan-dual-mirror` produced a plan for the flagged display. `pc-probe` and `pc-attach` use the same rule there, and showed the desktop of both devices through scrcpy. Wired and standalone DeX were not observed. With 0.1.1 the `pc-probe` output includes display unique IDs, which can contain a hardware address; since 0.2.0 MAC-style addresses are withheld from the report.

Boundaries: Samsung API 33-37 only for activation (a researched range; only an API 33 phone was tried); an external or virtual display alone is not DeX; ADAPT's own activation has never been observed succeeding (on the API 33 phone firmware denied `loopback` with the vendor permission `CONFIGURE_WIFI_DISPLAY`, and `overlay` did not start DeX); no silent fallback between methods; the helper is a shell-user `app_process` JAR compiled from `AdaptDexBridge.java`, not an APK, root or a Samsung binary. **Samsung Wireless DeX needs firmware permission**; when shell activation is denied the supported alternative is a receiver on the PC.

The **native Windows wireless receiver** source is included under `native/windows-receiver` (upstream MIT DeXDesk revision `5070ccda5c363f5ed0b46d1fe7cf2c15c47fc125`). It is a beta component that you build yourself, outside the Python wheel; ADAPT never builds, bundles or downloads it. See its [README](../native/windows-receiver/README.md) and [DeX for PC](dex-pc.md). It asks on your computer before a new phone connects, and `ADAPT_DEX_EXPECTED_NAME` and `ADAPT_DEX_EXPECTED_ID` are optional exact-match restrictions that are not authentication. It targets x64 Windows. *Since 0.2.0:* it writes a documented `status.json` (stages, failure reason codes, no phone name, ID or address), withholds the phone's details from its log unless `ADAPT_DEX_LOG_PEER_DETAILS` is set, and has experimental audio that is off by default; `receiver-start --exe PATH --yes` starts a copy you built (refusing without `--yes`, while another receiver runs or when TCP 7236 is taken), `receiver-status` reads its status file, and `receiver-stop --yes` asks it to stop through `stop.request` and never ends a process by ID. 0.1.1 has none of this and is not launched by any 0.1.1 command.

Recorded observations, all on one Windows 11 PC: 0.5.0 connected a foldable Android 13 phone, an Android 16 tablet and an Android 17 phone to a Windows 11 26H2 PC with a release build, and one session ran for 1 hour 57 minutes ([validation](validation.md)). Before that, an earlier revision formed a group, decoded desktop frames and passed one controlled reconnect with the API 33 phone, and an earlier build held one session for about a day and a half; on 2026-11-14 the 0.1.1 source held a session of about four minutes with an Android 13 phone, and the pre-0.2.0 source with audio on and admission restricted by name held a session of about 90 seconds with an Android 13 phone, one of about 48 minutes with an Android 17 phone and a short one with an Android 16 tablet; window captures showed the desktop drawn correctly with the two phones (none was taken with the tablet), and the audio output opened each time. On the Android 17 phone the owner confirmed that real mouse and keyboard input worked and that the phone's sound was heard from the PC, and judged the audio quality great (one listener, one session). Nobody used a real mouse or listened with the other two devices. The `receiver-*` commands were run against the real receiver with no phone, and `receiver-status` and `receiver-stop` also with the Android 17 phone and the Android 16 tablet streaming. Offline tests: 20 `#[test]` functions at 0.1.1 (a passing run is recorded in [publication checks](publication-checks.json), 2026-11-13), 126 in 0.4.1, 138 in 0.5.0 and 145 in 0.5.1 ([validation](validation.md) says what is recorded about running them); CI runs them on Windows, and they do not start the receiver or involve a phone. There is no compatibility promise across radios, Windows versions or Android builds. MCP input tools have **no display targeting**.

## 16. SSH workers and hypervisor guidance

**`adapt ssh status|plan|run|mcp-config`** | *Offline-tested* (command construction, quoting, option enforcement); no live SSH acceptance

Runs one allowlisted, read-only ADAPT operation (`doctor`, `scan`, `inspect`, `android`, `desktop`, `dex`, `tools`) on an explicitly chosen worker through OpenSSH with `BatchMode`, strict host-key checking, no forwarding, no agent and no ControlMaster, and returns one JSON object (max 4 MiB). *Since 0.2.0:* a failed run reports a fixed reason code (for example an SSH authentication or host-key problem, a missing remote `adapt`, or a reply that is not one ADAPT JSON object) with a hint, and never copies ssh's own output into the report. `mcp-config` prints an observation-only MCP-over-SSH entry. The worker owns USB/ADB; SSH alone gives no device or display access. Hypervisor guidance (Proxmox/KVM, VMware, Hyper-V, VirtualBox, XCP-ng) is architectural only: there are no hypervisor adapters and no VM/USB-assignment management. See [SSH workers](ssh-workers.md) and [hypervisors](hypervisors.md).

## 17. Tailscale mode

**`adapt tailscale ...` (13 commands)** | *Observed* in part (local peer parsing, and one pairing success recorded on the API 37 phone; **no complete direct Tailscale run**) and offline-tested

| Command | Role |
|---|---|
| `status`, `peers` | Local daemon peers (identical), no peer contact |
| `guide`, `plan` | Offline direct-phone, USB-worker and subnet-router guidance; command plan |
| `probe` | One TCP handshake to one selected peer port |
| `pair`, `connect`, `check`, `adb`, `disconnect` | Pair (code never in argv), connect, verify identity and TLS port, run one guarded command, disconnect that endpoint only |
| `worker-plan`, `worker-run`, `worker-mcp-config` | `ssh` worker operations against a tailnet host |

Binds to one unique online peer's numeric tailnet address; no DNS fallback, scanning or second phone. **Tailscale only transports IP traffic**: it does not authorize ADB, install or sign in, edit ACLs, routes or exit nodes, or provide Miracast. **A direct Tailscale end-to-end run is unproven**: the strict TLS verifier requires `service.adb.tls.port` to equal the connect port, and that property was empty on the tested Samsung firmware. Separately, a private routed VPN/hotspot path (not Tailscale) carried authenticated ADB commands to one phone in pre-release testing; that is not Tailscale evidence.

## 18. Rapid ADAPT

**`adapt rapid plan`, `adapt rapid run`** | *Planning*; `rapid run` *Observed* on Android 16 and 17

`rapid plan` prints the **check -> prepare -> reproduce -> capture -> restore** loop as exact commands (capability and option inspection, optional app validation, `stay-awake` and optional `fast-ui` with their snapshots, one deliberate journey, focused log capture, explicit restores). It executes nothing and creates no files.

`rapid run` runs your flow, changes one setting (`touches` or `animations-off`), runs the flow again, reports what differed and puts the original value back, also when the flow fails or you press Ctrl+C ([details](rapid-adapt.md)).

## 19. AI and MCP access

**`adapt mcp`, `adapt agent` (since 0.2.0), `adapt stats` (since 0.3.0)** | *Offline-tested*

A local stdio MCP server with **40 tools: 24 observation and 16 mutating** (`tap`, `swipe`, `pinch`, `key`, `type`, `install_apk`, `app_launch`, `app_stop`, `app_open_link`, `test_run`, `dev_options_apply`, `dev_options_restore`, `permission_grant`, `permission_revoke`, `ui_tap_text`, `run_steps`). `--read-only` hides the 16; `--device` pins exact transports and removes `doctor`, so `--read-only --device` exposes **23** tools. Strict schemas, bounded outputs (logs <= 500 lines, results cut to about 20 KB, screenshots <= 1280 px JPEG), generic error objects. *Since 0.2.0, build-test loop:* 13 tools support the loop install, launch, observe, act, check state and logs, run tests, restore: `app_launch`, `app_stop`, `app_state` (running, foreground and the last exit reason, which needs Android 11+), `app_open_link` (strictly validated VIEW intents), `log_mark` with a `since` window on `app_logs` and `logcat_tail` (reads logs after a device time without clearing buffers), `test_run` and `test_status` (instrumentation tests; a run that outlasts the wait returns a run id; one run per device; stopped after 10 minutes and when the server exits), `dev_options_apply` and `dev_options_restore` (the existing snapshot, read-back and restore transaction, with ADAPT choosing the snapshot path and refusing a second pending apply), `permission_grant` and `permission_revoke` (runtime permissions only), `ui_tap_text` (a fresh UI dump, then a tap at the match; fails on none or several) and `ui_wait`. They run only allowlisted device-command shapes with strictly validated values, and there is no tool that clears app data or uninstalls. **They are offline-tested against faked adb output.** On 2026-11-16 pre-0.2.0 development code ran `app_launch`, `app_state`, `app_stop`, `ui_tap_text`, `dev_options_apply` and `dev_options_restore` on one Android 13 phone, and `app_state`, `log_mark` and `ui_wait` read-only on phones ([validation](validation.md)); the others have not been run on a device. No network service. *Since 0.2.0:* the tools that act on the phone never choose a device; a call must name `device` unless the server was started with exactly one `--device`. Without `--device`, the read-only `device_info`, `screenshot`, `ui_summary` and `logcat_tail` use the only ready device when none is named; the other device tools always need `device`. Error results carry a `failure` object, and new error codes cover a refused adb command (`adb_command_refused`) and an unverified shared server (`unsafe_shared_server`). In 0.1.1 the five mutating tools also use the only ready device. **No external AI client has been live-accepted** and MCP-over-SSH is untested. With 0.1.1, `--read-only --device` sessions driven by a scripted client against three Samsung devices (2026-11-14) listed 18 tools, returned `list_devices`, `device_info` and `screenshot`, and refused `tap`; `list_devices` labelled the two wireless-debugging transports `usb`. *Since 0.2.0:* `list_devices` uses adb's own connection type when adb reports it, and otherwise reads the label from the serial (`tcp` for a host:port endpoint or a wireless-debugging service name, `local` for an emulator, otherwise `usb`); that, the explicit-device rule and the new error codes have offline tests only. *Since 0.2.0, agent orientation:* the server sends short `instructions` (under 2,000 characters, shaped by the session's `--read-only` and `--device` policy) and advertises a human `title` and the standard annotations on every tool: observation tools are `readOnlyHint`; every tool that acts on the phone is marked destructive (input can confirm an action in any app, and `install_apk` can replace an installed app); `openWorldHint` is true for the screen, UI, log, input, link and test tools, whose content ADAPT does not control; the repeatable ones (`install_apk`, `app_stop`, the permission tools and the Developer Options tools) are idempotent. For any agent that has a shell, `adapt agent primer` prints a Markdown primer (`--json` for the structured form with the full command and MCP tool catalog): what ADAPT is, first steps, the development loop, safety rules written for an agent, `--json` and exit-code conventions, and how to start and register `adapt mcp`. The command and tool lists are read from the live code and every quoted command is checked against the command tree; all of this is offline-tested only, and **no AI client has been observed reading the instructions or the primer**. *Since 0.2.0, guidance as resources:* the server also serves static `adapt://` resources (primer, this session's policy, safety rules, two workflows, guides, the failure guide for an ID, the error reference) and a `help` tool with the same text for clients that do not show resources; none holds device data. Prompts are not implemented. *Since 0.2.0, registration:* `adapt agent clients` detects installed AI clients, `adapt agent config CLIENT` prints the exact entry, and `adapt agent install CLIENT` registers the server, using the client's own command or, otherwise, editing its config file after a diff, with a backup, an install manifest and an atomic replace. ADAPT changes a client's settings only when you run `adapt agent install`, shows the change first, and keeps a backup; it never starts or stops a client. `adapt agent uninstall` and `restore` undo it, `adapt agent skill install` copies an Agent Skill to `.agents/skills/adapt` and `.claude/skills/adapt`, `adapt agent agents-md --write` adds a short block to AGENTS.md, and `adapt agent verify` starts `adapt mcp` as a child process and lists its tools. All of this is tested offline against temporary folders; **no client registration has been live-checked**, and clients whose facts are third-party or unstated are print-only. Full detail: [MCP access](mcp-access.md) and [AI clients](clients.md).

*Since 0.4.0:* `run_steps` runs 1 to 20 known steps on one phone in one call and stops at the first one that fails ([several steps in one call](mcp-access.md#several-steps-in-one-call)).

*Since 0.3.0:* ADAPT reads the screen with its own helper first and falls back to `uiautomator dump`; one MCP session at a time can act on a phone; cancelling a call stops its work on the phone; the tool interface has its own version ([MCP changelog](mcp-changelog.md)); and a local tool-call log feeds `adapt stats` ([metrics](metrics.md)). `tests/live` runs the whole loop on a phone you name ([live testing](live-testing.md)).

## 20. Installing and upgrading ADAPT

**`adapt upgrade`, `adapt --version` (since 0.3.0)** | *Offline-tested*, and run once end to end on a Windows 11 PC against a scratch uv tool folder

Upgrades an install made with uv from a checkout, a wheel or a GitHub release. It refuses while ADAPT processes run from the install, names them and the apps that started them, and `--stop-servers` stops exactly those. The old install is kept aside until the new one passes its checks. Installs made with pipx are upgraded with pipx.


---

## Safety invariants

- No `adb kill-server`, no `sudo adb`; `uninstall` and `pm clear` are refused by the guard; `adapt app uninstall` is the one approved way to remove an app. Other destructive commands typed into `adapt adb` are not.
- Shared ADB server on 5037 is verified before use; unsafe servers abort commands with exit 3. The Linux check is offline-tested only.
- No scanning of networks or hosts. `adapt find`, when you run it, asks the local network which phones offer wireless debugging, and connects only with `--connect`; Tailscale peers, SSH workers and wireless endpoints are named exactly. For local ADB, `adapt adb` and the read-only MCP tools use the only ready device when none is named and refuse when several are ready; in 0.2.0 the MCP tools that act on the phone need a named device (or a one-target `--device` session); `--device` pins an MCP session.
- Writes are allowlisted, snapshotted, read back and restored only when still ours.
- No automatic unlock, flash, root or ROM build.
- Secrets (pairing codes) never appear in argv for Tailscale mode and are not stored or returned.
- Logs, screenshots and snapshots may contain private data and are not redacted automatically.
