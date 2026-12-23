# Changelog

User-visible changes to the `adapt` CLI and its MCP server. ADAPT is alpha: commands and output can
change between releases. The release workflow publishes the section for the tagged version as the
GitHub release notes.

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

### Known limits

- Most new features are tested offline only. Not yet tried on a real phone: QR pairing through to a
  paired phone, the pinned scrcpy 5.1, seven of the ten new profiles, and several of the new MCP
  tools, including `test_run`, `app_open_link` and the permission tools.
- No AI client registration written by `adapt agent install` has been checked in the real client.
- The native Windows receiver is experimental source and is not part of this package.

See [known limitations](https://github.com/primary-null/ADAPT/blob/v0.2.0/docs/known-limitations.md)
and [validation](https://github.com/primary-null/ADAPT/blob/v0.2.0/docs/validation.md) for details.

## 0.1.1

2026-11-13. The first published release.
