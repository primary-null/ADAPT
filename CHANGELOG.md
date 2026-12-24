# Changelog

User-visible changes to the `adapt` CLI and its MCP server. ADAPT is alpha: commands and output can
change between releases. The release workflow publishes the section for the tagged version as the
GitHub release notes.

## Unreleased

### Added

- **`adapt mirror`** shows one phone, tablet or watch screen in a window on your computer, where you can
  control it with the mouse and keyboard. By default it only previews; `--yes` opens the window and
  `--view-only` stops clicks and keys from reaching the device. It needs scrcpy 2.0 or newer.

## 0.3.1

### Added

- **`adapt app uninstall`** removes one user-installed app. By default it only previews. Removal needs
  `--yes` and the version code from the preview. Android checks that version before removal. The
  command erases the app's data for every Android user and checks the package is gone for the
  users it identified. `adapt adb` and the MCP server still refuse to uninstall.

## 0.3.0

### Check before you upgrade

- **Two AI sessions can no longer act on one phone at once.** The first session to act holds the phone
  until 60 seconds after its last action. Another session gets `device_busy`, which names the holder.
  Reading the screen or logs is never blocked. `ADAPT_DEVICE_LEASES=0` turns this off.
- **ADAPT now copies a small screen reader to `/data/local/tmp`** on the phone, once per version.
  `--read-only` sessions never do. `ADAPT_UI_BACKEND=uiautomator` keeps the old method.
- **The MCP server keeps a log of its tool calls on your computer.** It holds the tool name, result,
  duration and phone model, never arguments, screen text, serials or addresses, and is never sent
  anywhere. `ADAPT_METRICS=0` turns it off.

### Added

- **A faster screen reader.** `ui_summary`, `ui_tap_text` and `ui_wait` can read screens with constant
  animation and both apps in split screen. ADAPT falls back to `uiautomator` when needed.
- **`adapt upgrade`** for installs made with uv. It names the ADAPT servers that are still running,
  checks the new version, and puts the old one back if the checks fail.
- **`adapt stats`** summarises the tool-call log: calls, failures and timing for each tool.
- **`adapt input text`** types into the focused field, with an optional delay between characters. The
  MCP `type` tool has the same option.
- **Cancelling a tool call** in your AI client now stops the work on the phone.
- **A versioned MCP tool interface.** Every result names the version, and
  `docs/mcp-changelog.md` lists each change.
- `adapt --version` names the commit for a build made from a checkout.

### Fixed

- Quotes, `$`, `;`, backslashes and a literal `%s` are typed exactly as written.
- A phone connected under two wireless names is shown as one phone, and either name works.
- A failed screen read now says why, for example a locked screen or another tool using the phone.

## 0.2.0

The first release since 0.1.1 (2026-11-13).

### Check before you upgrade

- **MCP tools that act on a phone need a named `device`.** `tap`, `swipe`, `key`, `type` and
  `install_apk` no longer pick the only connected phone. Name it in each call, or start the server
  with exactly one `--device SERIAL`.
- **The `mcp` extra now needs the MCP Python SDK 2.3 or newer, below 3.**
- **`adapt setup` exits non-zero when it is aborted or fails**, and refuses to run on macOS and on
  Linux hosts that are not x86-64.
- `adapt tools install scrcpy` now installs scrcpy 5.1 (was 5.0.1).

### Added

- **Explained failures.** Errors say why they happened and what to try next. `adapt explain` looks up
  320 failure guides offline, and `--json` and MCP errors carry a `failure` object.
- **An app-testing loop for AI agents.** 13 new MCP tools launch, stop and inspect apps, open links,
  mark logs, run instrumentation tests, change runtime permissions, apply and restore Developer
  Options, tap by text and wait for the screen. The server now has 38 tools.
- **`adapt agent`.** Print a primer for AI agents, register ADAPT with AI clients (it shows the change
  first and keeps a backup), install an Agent Skill and verify the server.
- **Ten more Developer Options profiles**, for example for layout debugging, lifecycle stress and poor
  networks, plus `dev-options profiles`, `catalog` and `pixel-16kb-check`.
- **QR pairing** with `adapt pair --qr` (needs Platform-Tools 37.0.3 or newer).
- **Android 18 beta and preview builds** are recognised.
- **`adapt dex receiver-plan`, `receiver-start`, `receiver-status` and `receiver-stop`** for a native
  Windows receiver you build yourself.
- `adapt --version`.

### Improved

- `adapt doctor` warns about Platform-Tools releases with known problems, reports adb's USB and
  wireless-debugging status, tells Debian-family and other Linux hosts apart, and no longer fails
  because of unrelated USB devices.
- DeX is detected on One UI 8 and 9 from display flags, and on one more Android 13 firmware.
- `adapt dex pc-probe` hides hardware (MAC) addresses.
- `adapt setup` reuses its own earlier install instead of downloading again.
- `list_devices` reports adb's own connection type when adb provides it.
- The wheel includes the Linux udev rules file.

## 0.1.1

2026-11-13. The first published release.
