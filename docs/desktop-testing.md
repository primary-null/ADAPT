# Android desktop and multi-display app testing

## Open the phone's own desktop

```text
adapt desktop open
adapt desktop open pixel
adapt desktop open s25 --size 4k --fullscreen
```

This opens the desktop your phone shows on an external screen, in a window on your
computer, with sound, mouse and keyboard. No monitor or adapter is needed.

| Device | Desktop | Needs |
|---|---|---|
| Samsung | DeX | One UI 8 or newer, scrcpy 3.1+ |
| Pixel | Android's desktop | Android 17 or newer, freeform windows on in Developer options, scrcpy 5.1+ |
| Pixel | Taskbar, and windows without title bars | Android 16, freeform windows on in Developer options, scrcpy 5.1+ |

The phone must be unlocked and connected for debugging, by cable or Wi-Fi. No phone
setting changes, and closing the window ends the desktop. If a Pixel shows no taskbar,
turn on desktop experience features in Developer options and restart it.

### Open and place windows

```text
adapt desktop app youtube --place left
adapt desktop app chrome --place right
```

This opens an app as a window on the desktop, or moves its window: `left`, `right`, `full`
or `center`. On Android 16, an app that is already running stays full screen. Add
`--restart` to make it a window; this closes the app first, so save your work in it.

### Move files and text

- **To the phone:** drag files from your computer onto the window. They go to the phone's
  Download folder, and nothing there is replaced. An APK file is installed instead.
- **To your computer:** on Windows, a shelf opens beside the desktop with the phone's newest downloads,
  photos and screenshots. Drag them into any folder or program, or choose files and copy them to
  `Downloads\ADAPT`. When there is no room beside the desktop, for example in full screen, a small
  handle on its right edge opens the shelf.
- **Text:** copy on one side and paste on the other, with Ctrl+C and Ctrl+V.

The shelf only copies: it cannot move, change or delete anything on the phone. You can also drop files
on it to send them. If you close it, `adapt files shelf` opens it again; `--no-shelf` opens a desktop
without it.

`adapt files send`, `adapt files get` and `adapt files shelf` also work without the desktop.

## Test an app in a separate display

```text
adapt desktop inspect -s SERIAL --json
adapt desktop plan -s SERIAL --app com.example.app --size 1920x1080 --dpi 160
adapt desktop enable -s SERIAL --snapshot desktop.json --yes
adapt desktop start -s SERIAL --app com.example.app --yes
adapt dev-options restore -s SERIAL --snapshot desktop.json
```

Inspection reports API eligibility, advertised freeform/secondary-display
features, two developer settings and recognized logical displays. No SDK number,
feature flag or stored setting is treated as a working desktop shell or DeX.

`plan` validates and shows argv offline, without binary resolution or device
access. `start` requires `--yes`, observed API 29–37 and scrcpy 3.1+. It creates
one separate app test display at the requested resolution/DPI, using ADAPT's
selected ADB through the `ADB` environment variable. Existing mirrors remain
open. It does not install the app, force-stop it, modify settings, change
transport, restart ADB or invoke root. The required package avoids depending on
a secondary-display launcher. Some apps refuse or redirect secondary launches.

`--view-only` disables control but still launches the app/display after consent.
`--audio` plays the phone's sound on your computer instead of the phone (Android 11 or
newer). Right-click opens menus and the mouse's back button goes back.
Without it, sound stays on the phone. On normal close, scrcpy removes its display; the
`--no-vd-destroy-content` flag requests moving apps back to the phone. This flag
is available in 3.1+, though basic virtual displays appeared in 3.0. Process
creation reports `process_started` and stream health `not_verified`, not proven
rendering/input. Protected content can remain blank; app lifecycle/state can
change when moving displays.

`enable` is separate and optional. The `desktop-testing` profile requests `1`
for `global enable_freeform_support` and
`global force_desktop_mode_on_external_displays`. The existing transaction saves
original/absent values before writes, verifies readback, attempts partial-failure
rollback and offers conflict-aware restoration. Physical device/build/user
identity and a per-device lock protect recovery. It never reboots. A manual
reboot may be needed after enabling/restoring settings. A written value proves
storage only; OEMs may ignore it. The profile does not supply missing desktop
firmware, force app resizing or modify privileged ROM configuration overlays.

## Research and testing scope

Android 10 introduced developer-oriented multi-display/freeform desktop testing.
Its documented Force desktop workflow includes a reboot and simulated or physical
display. [AOSP testing guidance](https://source.android.com/docs/core/display/multi_display/testing-dev-environment)
describes it. ADAPT does not replace `overlay_display_devices` or reboot.

Connected-display desktop support reached general availability on supported
devices with Android 16 QPR3. [Android's release explanation](https://developer.android.com/blog/posts/android-devices-extend-seamlessly-to-connected-displays)
describes resizeable windows, taskbar and keyboard/mouse interaction. Android 17
adds per-display eligibility. [AOSP multi-window configuration](https://source.android.com/docs/core/display/multi-window)
and [desktop windowing](https://source.android.com/docs/core/display/desktop-windowing)
show that OEM configuration, display trust/capabilities, available space and
low-RAM status matter. Ordinary settings cannot make every virtual display
eligible for the native desktop shell.

scrcpy's [virtual-display documentation](https://github.com/Genymobile/scrcpy/blob/master/doc/virtual-display.md)
describes the separate app-display surface; it is useful even without a full
desktop shell. It is distinct from physical DisplayPort desktop sessions and
activating Samsung DeX. Compare layout/text at different sizes and densities,
state restoration, keyboard traversal, mouse hover/scroll, dialogs and returning
to the phone. Use actual desktop window controls to test window resizing where
available. Follow Android's [desktop app guidance](https://developer.android.com/develop/ui/compose/layouts/adaptive/support-desktop-windowing).

Enabling/starting remains explicit CLI work, never automatic in `everything` or
MCP. Checked 2026-11-12 with primary sources and offline tests. Physical desktop
rendering/input, Samsung DeX activation and native Debian acceptance remain
untested in this pass.
