<p align="center">
  <img src="docs/assets/adapt-title.gif" alt="ADAPT - Android Device Agent Provisioning Toolkit" width="720">
</p>

<h3 align="center">Android Device Agent Provisioning Toolkit</h3>

<p align="center">
  Control, test and inspect real Android phones from your computer, or let an AI agent do it.
</p>

<p align="center">
  <b>Alpha</b> &middot; MIT &middot; Python 3.11+ &middot; Windows and Linux
</p>

---

ADAPT is a command-line toolkit and local [MCP](https://modelcontextprotocol.io) server built on Google's Android Platform-Tools. It opens Samsung DeX or Android's built-in desktop on your computer, moves files between devices and replays app tests on real phones.

![What ADAPT can do: open your phone's desktop, transfer files and text, mirror and record screens, replay tests, diagnose app problems and give AI agents access through MCP.](docs/assets/capabilities.png)

## What you can do

### Open your phone's desktop

Your phone may already have a full desktop built in. ADAPT opens it in a window on your computer, with sound, mouse and keyboard. No monitor or adapter is needed.

- **Android's built-in desktop (Pixel):** use Android's own taskbar and run apps side by side in windows you can move and resize.
- **Samsung DeX (Galaxy):** use the DeX desktop on your computer in the same way.

```sh
adapt tools install scrcpy
adapt desktop open
adapt desktop app youtube --place left
adapt desktop app chrome --place right
```

`adapt desktop open` starts the desktop your phone has. `adapt desktop app` opens an app as a window and places it `left`, `right`, `full` or `center`.

| Phone | Desktop | Needs |
|---|---|---|
| Pixel, Android 17 or newer | Android's full desktop | Freeform windows turned on in Developer options, scrcpy 5.1+ |
| Pixel, Android 16 | Basic Android desktop: a taskbar, and windows without title bars | Freeform windows turned on in Developer options, scrcpy 5.1+ |
| Samsung, One UI 8 or newer | Samsung DeX | scrcpy 3.1+ |

Unlock the phone and connect it for debugging by cable or Wi-Fi. Closing the window ends the desktop. [Desktop setup](docs/desktop-testing.md)

### Move files and text

Send and get files from the terminal. On Windows, drag recent downloads, photos and screenshots out of the desktop shelf or drop files onto it to send them. The desktop shares copied text both ways. File transfers never replace an existing file on the phone.

```sh
adapt files send report.pdf
adapt files get report.pdf
```

### See and record the screen

Mirror and control a phone, tablet or watch with scrcpy 2.0+, or record the screen to a new MP4. Use the serial from `adapt devices`.

```sh
adapt mirror -s SERIAL --yes
adapt record -s SERIAL --output clip.mp4
```

### Test and diagnose an app

| Command | What it does |
|---|---|
| `adapt flow run` | Replay saved steps on one or several phones. |
| `adapt desktop test` | Try your app in windows of several sizes on the phone's desktop, with a picture of each, your test steps and a crash check. |
| `adapt compare` | See what changed between two pictures, or between two desktop tests. |
| `adapt flow matrix` | Run a flow at different font sizes, screen widths, animation speeds or themes. |
| `adapt app network-trial` | Compare a flow at normal speed and on a measured slow connection. |
| `adapt app resilience` | Check whether unfinished work survives leaving the app or Android closing it in the background. |
| `adapt rapid run` | Compare a flow with and without one setting, then restore it. |
| `adapt app crash` | Read the last crash or freeze and find the first stack frame in your app. |
| `adapt app perf` | Measure frame times, startup and memory use. |
| `adapt app trace-flow` | Trace slow frames and main-thread activity by flow step with `trace_processor_shell`. |
| `adapt app memory-trend` | See whether memory use grows across repeated runs. |
| `adapt app memory-limit` | See how much memory Android allows an app before closing it. |
| `adapt app memory-trial` | Run a flow as if the phone had less memory. |
| `adapt app heap` | See which Java and Kotlin classes use an app's memory, and what grew since last time. |
| `adapt app backup-check` | Check that a test app's data survives a backup and restore. |
| `adapt app links` | Find out why a web link opens the browser instead of the app. |
| `adapt app native-check` | Check native libraries for 16 KB memory pages. |
| `adapt app functions` | List the functions an app offers to assistants, and run one. |
| `adapt flow journey` | Turn a Google Journey test into a starting ADAPT flow. |
| `adapt logs bug-report` | Save an Android bug report and read a short summary of crashes, restarts and battery use. |
| `adapt app compat` | See what changes at the next Android target version and try a change on a debuggable build. |

### Check a phone and its system

| Command | What it does |
|---|---|
| `adapt detect attest` | Ask the secure hardware whether the bootloader is really locked. |
| `adapt ota inspect` | See what an update file holds before you install it, and whether it is older than the phone's system. |
| `adapt app disable` | Switch off preinstalled apps, and switch them back on from a saved file. |
| `adapt detect shizuku` | See whether Shizuku is installed and running. |

See the [command reference](docs/command-reference.md) for arguments and requirements.

## Why ADAPT

- ADAPT checks the ADB server's owner and version before using it. It never kills the server or runs adb with sudo.
- Name the phones you want in test flows and AI actions. Developer Options profiles save settings so you can restore them.
- Errors come with an explanation and a next step. Use `adapt explain` to look up a failure offline.

## Download and install

Install **Python 3.11 or newer** and [pipx](https://pipx.pypa.io/stable/how-to/install-pipx.html).

```sh
pipx install "https://github.com/primary-null/ADAPT/releases/download/v0.10.0/adapt_adb-0.10.0-py3-none-any.whl"
pipx ensurepath
adapt --help
```

For the local MCP server, use the install command with the `mcp` extra.

```sh
pipx install "adapt-adb[mcp] @ https://github.com/primary-null/ADAPT/releases/download/v0.10.0/adapt_adb-0.10.0-py3-none-any.whl"
```

[Release notes and downloads](https://github.com/primary-null/ADAPT/releases/tag/v0.10.0) · [Changelog](CHANGELOG.md)

### Upgrading

With pipx, close any AI clients running ADAPT's MCP server, then repeat your install command with `--force` and the new release URL. With uv, use `adapt upgrade --dry-run` to preview and `adapt upgrade` to install. It names any running ADAPT servers and puts the old version back if the new one fails its checks.

### Install from a checkout (contributors)

```text
git clone https://github.com/primary-null/ADAPT.git
cd ADAPT
python -m venv .venv
# PowerShell: .\.venv\Scripts\Activate.ps1      bash/zsh: source .venv/bin/activate
python -m pip install -e ".[mcp]"
```

## Quick start

```sh
adapt doctor
adapt setup
adapt devices
```

`doctor` checks your computer, `setup` installs Platform-Tools for your user after confirmation, and `devices` lists connected phones. Enable USB debugging on the phone for a cable connection.

On Android 11 or newer, enable Wireless debugging and use the IP address and two ports shown on the phone. You can also pair with `adapt pair --qr` using Platform-Tools 37.0.3 or newer.

```text
adapt pair 192.0.2.10:PAIR_PORT
adapt connect 192.0.2.10:CONNECT_PORT
adapt find --connect
```

Use `adapt find --connect` to reconnect to paired phones later.

## For AI agents

Tell your agent to run `adapt agent primer` for first steps, safety rules and the installed command and tool list. With the `mcp` extra, preview registration for a client such as Claude Code. Replace `SERIAL` with the phone you want to allow and swap `--dry-run` for `--yes` to apply.

```sh
adapt agent install claude-code --device SERIAL --dry-run
```

ADAPT changes a client's settings only when you run `adapt agent install`, shows the change first, and keeps a backup.

You can also add the server to your client manually.

```json
{
  "mcpServers": {
    "adapt": { "command": "adapt", "args": ["mcp", "--read-only", "--device", "SERIAL"] }
  }
}
```

The local stdio server has 40 MCP tools. `--read-only` keeps 24 tools, and `--device` limits which phones the server can use. Read-only mode still lets a model see screens and logs, so treat it as sensitive.

Add `--allow-actions` to `adapt agent install` to also register the tools that act on the phone. An agent can act and see the resulting screen in one call with `observe`, run up to 20 steps on one phone with `run_steps`, or install an APK on up to 8 phones with `install_apk`. [MCP access](docs/mcp-access.md) · [Client examples](examples/README.md)

## Commands by area

ADAPT has 117 visible commands, excluding command groups. The [command reference](docs/command-reference.md) lists their options.

| Area | Commands |
|---|---|
| Setup and updates | `doctor`, `setup`, `tools`, `everything`, `upgrade` |
| Connections | `devices`, `find`, `pair`, `connect`, `adb`, `tailscale`, `ssh` |
| Device inspection | `android`, `detect` |
| Desktop, screen and files | `desktop`, `dex`, `mirror`, `record`, `files` |
| App testing and diagnosis | `app`, `flow`, `dev-options`, `rapid`, `debug`, `logs`, `input` |
| Agents and help | `agent`, `mcp`, `stats`, `guide`, `help-me`, `explain`, `tips`, `console` |

## Wireless Samsung DeX receiver (beta)

Build the Windows receiver yourself to use wireless Samsung DeX with mouse and keyboard. It is derived from MIT-licensed [DeXDesk](https://github.com/adirh3/DeXDesk), asks before a new phone connects, and has experimental sound that is off by default. Use `adapt dex receiver-check` to check your computer and `adapt dex receiver-plan` for build and startup steps. [Receiver guide](native/windows-receiver/README.md)

## Status

ADAPT is **alpha** and commands and output may change between releases. It supports Windows and Linux. macOS is unsupported. Treat `adapt adb` as a guarded passthrough. It blocks a short list of destructive commands and runs the rest as typed, without sandboxing.

## Documentation

| Guide | Reference |
|---|---|
| [Features](docs/features.md), [Doctor and setup](docs/doctor.md) | [Command reference](docs/command-reference.md), [Architecture](docs/architecture.md) |
| [Saved flows](docs/flows.md), [App and debug validation](docs/development-validation.md) | [Android support](docs/android-support.md) |
| [Desktop](docs/desktop-testing.md), [app test in windows](docs/desktop-test.md), [comparing pictures](docs/compare.md), [Samsung DeX](docs/dex.md) | [Tools catalog](docs/tools.md), [scrcpy](docs/scrcpy.md) |
| [Developer options](docs/dev-options.md), [Rapid ADAPT](docs/rapid-adapt.md) | [Tailscale](docs/tailscale.md), [SSH workers](docs/ssh-workers.md) |
| [AI clients](docs/clients.md), [MCP access](docs/mcp-access.md) | [Windows packaging](packaging/windows/README.md), [Linux packaging](packaging/linux/README.md) |

## Contributing and license

See the [contribution guide](CONTRIBUTING.md). ADAPT is released under the [MIT License](LICENSE) with [third-party notices](THIRD-PARTY-NOTICES.md). It is not affiliated with Google, Samsung, Microsoft or Tailscale.
