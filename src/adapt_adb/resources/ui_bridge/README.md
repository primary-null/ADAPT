# ADAPT screen reader (UI bridge)

`AdaptUiBridge.java` is the auditable source for the small `app_process` helper that
`ui_summary`, `ui_tap_text` and `ui_wait` use to read the screen. It is covered by the
repository's MIT license. `adapt-ui-bridge.jar` is its locally compiled DEX archive, not an APK.
`build.json` binds the source and jar SHA-256 values; ADAPT refuses an inconsistent bundle and
downloads nothing at run time.

Build on a development host with a local JDK and Android SDK (no Gradle):

```text
python scripts/build_ui_bridge.py --sdk PATH_TO_ANDROID_SDK
```

The script compiles Java 8 bytecode against SDK platform `android-36` (public APIs only) and
runs D8 from build-tools 36.0.0 with `--min-api 29`. Hidden APIs are reached by reflection on
the phone. The receipt contains no workstation paths.

## What it does on the phone

ADAPT copies the jar to `/data/local/tmp/adapt-ui-bridge-<first 12 hex of its SHA-256>.jar`
once per version (a read-only `sha256sum` decides; the copy is checked after the push) and runs

```text
app_process -Djava.class.path=/data/local/tmp/adapt-ui-bridge-<sha>.jar / org.adaptadb.ui.AdaptUiBridge dump TIMEOUT_MS MAX_NODES
```

as the shell user. The helper:

- creates a `UiAutomationConnection` and a `UiAutomation` on its own looper thread, trying the
  `(Looper, IUiAutomationConnection)` constructor first, then the private
  `(int displayId, Looper, IUiAutomationConnection)` one (Android 14+), then
  `(Context, IUiAutomationConnection)` with a minimal context;
- connects with `FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES`, so the user's own accessibility
  services (TalkBack, switch access) keep running;
- asks for interactive windows, not-important views and view ids, then reads `getWindows()`
  and each window's root (falling back to `getRootInActiveWindow()`);
- never calls `waitForIdle`, so animations and live content do not stop it;
- prints one line, `ADAPT_UI_JSON {...}`, with windows (type, layer, bounds, title, package,
  active) and visible labelled or interactive nodes (its number, the numbers of the nodes around it, text, description, view id, class,
  clickable / long-clickable / checkable / editable / scrollable, whether it is switched off, checked or
  selected, bounds clipped to the window, window index);
- always calls `disconnect()`, and a watchdog thread unregisters and halts the process after
  `TIMEOUT_MS`, so it never leaves a UiAutomation registration behind. If the process is killed
  anyway, Android drops the registration with the dead process's binder.

It performs no input, writes no files and changes no settings. Exit codes: 0 ok, 2 usage,
3 another UiAutomation client is registered (`automation_busy`), 4 no window (`no_window`),
5 watchdog timeout (`timeout`), 6 connect failed, 1 other failure.

ADAPT never uses the helper in read-only MCP sessions (copying the jar is a device write);
those keep using `uiautomator dump`. `ADAPT_UI_BACKEND=uiautomator` forces the old path,
`ADAPT_UI_BACKEND=helper` forces the helper with no fallback.
