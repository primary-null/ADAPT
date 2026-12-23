# Live tests on real phones

The offline suite fakes adb. The live suite (`tests/live/`) drives one real phone through
ADAPT's own MCP server, the way an agent does: it starts `python -m adapt_adb mcp` as a
subprocess, connects with the MCP client SDK (`ClientSession` over stdio) and calls tools
through the protocol. What it checks is what an agent sees.

## What it covers

On the fixture app `dev.adapt.fixture` (`tests/live/fixture_app/`):

1. `list_devices` includes the phone, in state `device`; `device_info` fills the report.
2. `install_apk` of the fixture APK, after checking it against its build receipt.
3. `app_launch`, then `ui_wait` for "Tap me".
4. `ui_summary` returns the fixture's resource ids.
5. `ui_tap_text` "Tap me", then `ui_wait` for "Count: 1".
6. `type` of `it's "ok" $HOME; a&b|c 50%s \x`, read back exactly from the `echo` label.
7. Paced `type` (`char_delay_ms=100`), read back exactly.
8. `key` DEL removes one character; `key` BACK closes the keyboard and keeps the app in front.
9. `app_open_link` `adaptfixture://open/hello`, then `ui_wait` for "hello".
10. `app_state`: running and in front.
11. `log_mark`, a tap, then `app_logs` since the mark contains the `AdaptFixture` tap line and
    not the earlier `created` line.
12. `screenshot` returns a JPEG image.
13. Busy mode (a view rewritten every frame): `ui_summary` must return nodes or fail with
    `reason` `idle_timeout` (or `timeout`), never an unclassified error. It is tried with the
    default reader and again in a second server with `ADAPT_UI_BACKEND=uiautomator`. The
    report records which outcome each gave.
14. `app_stop`, then `app_state` shows it stopped.

## Which phones

Only a phone set aside for testing. **Never point it at a phone someone uses every day**: the
suite types, taps, presses BACK and installs an app. The plan's goal is a pass on one Samsung
and one Pixel.

## What it changes on the phone

- Installs `dev.adapt.fixture`. If an older copy signed with a different throwaway key is
  installed, it uninstalls `dev.adapt.fixture` first. No other package is installed, cleared
  or removed.
- Launches, uses and stops the fixture. The fixture stays installed afterwards.
- Leaves the fixture on screen until `app_stop`; the phone then shows whatever was under it.
- Changes no settings and no developer options.

The phone must be unlocked with the screen on.

## Build the fixture APK

The APK and its receipt are committed. Rebuild only after changing the fixture's sources:

```
.venv\Scripts\python.exe scripts\build_fixture_app.py --sdk C:\path\to\Android\Sdk
```

It uses the SDK's build-tools 36.0.0 and platform android-36 and a local JDK; no Gradle and
no downloads. See `tests/live/fixture_app/README.md`.

## Run it

Find the transport with `adapt devices` (a USB serial, or `192.0.2.10:PORT` for wireless), then:

```
# PowerShell
$env:ADAPT_LIVE_DEVICE = "SERIAL"
$env:ADAPT_LIVE_REPORT = "live-report.json"   # optional
.venv\Scripts\python.exe -m pytest tests/live -v

# POSIX shell
ADAPT_LIVE_DEVICE=SERIAL ADAPT_LIVE_REPORT=live-report.json .venv/bin/python -m pytest tests/live -v
```

`pytest tests/live --live-report PATH` works too. Without `ADAPT_LIVE_DEVICE` every live test
is skipped, so the normal `pytest` run never touches a phone.

The MCP server inherits the environment, so `ADAPT_UI_BACKEND` and ADAPT's adb settings apply.
The server's stderr goes to a temporary `adapt-live-mcp-*.log` file.

## The report

A JSON file with the transport, model, Android release and SDK, the fixture's hashes, per-test
outcome and duration (with the failure text when one fails) and notes such as the busy-mode
outcome per reader and how long paced typing took. Keep reports to track a phone over time.

Tests run in order and share one MCP session; when an early step fails (no device, install
refused), the later tests are skipped with the step they needed.
