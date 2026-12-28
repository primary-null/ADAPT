# Changelog

User-visible changes to the `adapt` CLI and its MCP server. ADAPT is alpha: commands and output can
change between releases. The release workflow publishes the section for the tagged version as the
GitHub release notes.

## 0.10.0

### Added

- **Press and hold, and double tap.** The MCP tools `tap` and `ui_tap_text` take `hold_ms` and `count: 2`, also in saved
  flows.
- **Tap only when the screen is right.** `ui_tap_text` takes `require` and `forbid`: texts that must, or must not, be on
  the screen. If they do not match, nothing is tapped.
- **See whether a control is on, selected or switched off** in `ui_summary`. `ui_tap_text` warns when it tapped a control
  that is switched off.
- **Know which page is under an open menu or dialog.** The reading names the page that was there before.
- **Longer screen lists.** `ui_summary` says how many elements the screen has and lists up to 500 with `max_nodes`.
- **The current screen size, rotation and fold state** in `device_info`.
- **Several agents in one session can take turns on a phone** by giving their names with `agent`.

### Fixed

- Icon buttons in Jetpack Compose apps now have their name in `ui_summary`, and `ui_tap_text` finds them by it.
- After an action, ADAPT compares up to 500 elements while waiting for the screen to settle.

## 0.9.0

### Added

- **Type emoji, Chinese and every other script** with the MCP tool `type`, in saved flows and with `adapt input text`.
  ADAPT pastes the text Android's own typing cannot produce, then puts the phone's clipboard back as it was. No app is
  installed on the phone.
- **Key combinations such as Ctrl+C on Android 10 and 11,** as on newer phones.
- **Several screenshots in quick succession** with one `screenshot` call: `count` takes up to 8.
- **A picture after a step you choose.** Add `"screenshot": true` to a step in a saved flow or `run_steps`, and save the
  pictures of a flow with `adapt flow run --pictures NEW_FOLDER`.
- **A reminder after an install.** When another connected phone has the same app, `install_apk` names it, so that phone
  does not keep the old version unnoticed.

## 0.8.0

### Added

- **`adapt compare` shows what changed between two pictures,** or between two folders of pictures from
  `adapt desktop test`. It lists the places that changed and can save them outlined, before and after side by side.

## 0.7.0

### Added

- **Pinch and two-finger swipes.** The new MCP tool `pinch` zooms maps, photos and web pages, and `swipe` can use two
  fingers. Both also work as steps of a saved flow. The fingers always lift, even if the connection drops.
- **Many more keys, and combinations such as Ctrl+C,** with the MCP tool `key`, in saved flows and with
  `adapt input key`: Tab, Escape, arrows, function keys, letters and digits.
- **Tap the right one of several equal buttons.** `near` picks the button or switch in the row that carries a label you name.
- **Shorter screen lists.** `ui_summary` can filter and shorten its list, and a tappable row now shows the text inside it.
- **Screenshots of one part of the screen at full resolution,** with `region`.
- **Turn the screen with the Developer options profiles `landscape` and `portrait`,** and put the phone's own setting back afterwards.
- **`adapt ports` opens, lists and closes port links** between a phone and your computer, and closes only the ones ADAPT opened.
- **`adapt input text --stdin`** types text from standard input, so a password stays out of your shell history.
- **A `pause` step** in saved flows and `run_steps`.
- **`adapt app memory-limit` shows how much memory Android 17 allows an app before closing it,** how much it uses now, and
  whether that is why it closed last time.
- **`adapt app links` shows whether links to an app's websites open in the app,** and why not.
- **`adapt desktop test` tries your app in windows on the phone's desktop.** It opens the app at each window size, takes a
  picture, runs your saved test steps inside the window, checks for crashes and checks that the app keeps its place when the
  window changes size. Then it closes the desktop.
- **`adapt detect inspect` shows the security patch level,** and says when it is older than a fix that matters for a locked
  phone. It also recognizes a kernel with KernelSU, APatch or Magisk built in.
- **`adapt detect attest` asks the phone's secure hardware whether the bootloader is locked,** and checks the signed answer
  up to a key that belongs to Google. Altered software cannot simply claim a lock.
- **`adapt ota inspect` shows what an update file holds** before you install it, on your computer or at a web address: its
  build, patch level and partitions, whether it is older than the phone's system, and whether a Pixel can still go back to it.
- **`adapt logs bug-report` saves an Android bug report and sums it up:** crashes, freezes, restarts and battery use by app.
  `adapt logs bug-summary` does the same for a report you already have.
- **`adapt app heap` lists the Java and Kotlin classes that use an app's memory,** and what grew since an earlier snapshot.
- **`adapt app memory-trial` runs a flow as if the phone had less memory,** on Android 17.
- **`adapt app backup-check` checks that a test app's data survives a backup and restore.**
- **`adapt app functions` lists the functions an app offers to assistants,** and `adapt app function-run` runs one.
- **`adapt app disable` switches off preinstalled apps,** and `adapt app restore-disabled` switches them back on from a saved
  file. Apps the phone needs are refused.
- **`adapt flow journey` reads a Google Journey test** and writes a starting ADAPT flow from it.
- **`adapt detect shizuku` shows whether Shizuku is installed and running.**
- **The tool catalog and the agent guide cover Google's Android CLI,** and when to use it beside ADAPT.

### Changed

- **Log results say when the phone no longer has the start of the time you asked for,** and which part is missing.
- **ADAPT names the characters Android cannot type,** instead of showing a general error.
- **Apps that draw their own screen, such as terminals and games,** are judged finished by their picture. `settled_by`
  says how ADAPT decided.
- **`ui_wait` keeps to its time limit.**
- **AI clients can name a phone by its hardware serial** in every tool.

## 0.6.0

### Added

- **`adapt desktop open` opens your phone's own desktop on your computer,** with sound, mouse and keyboard, sized
  for your screen: DeX on Samsung with One UI 8 or newer, and Android's desktop on Pixel with Android 17 or newer.
  Pixels with Android 16 get a basic desktop: a taskbar, and windows without title bars.
  It works over a cable or Wi-Fi debugging. `adapt dex open` does the same for Samsung devices only.
- **`adapt desktop app` opens an app as a window on that desktop** and places it left, right, full or center.
- **Files and text move between your computer and the phone.** Files dropped on the desktop window go to the phone's
  Download folder, never replace one there, and show up in the gallery. `adapt files send`, `adapt files get` and
  `adapt files list` do the same without the window, and check every copy.
- **A shelf beside the desktop holds the phone's newest files** (Windows). Drag photos, screenshots and downloads
  from it into any folder or program, or drop files on it to send them. It opens with `adapt desktop open` and
  `adapt dex open`; `adapt files shelf` opens it on its own.
- **`adapt desktop start --audio` plays the phone's sound on your computer.**
- **`adapt desktop verify` measures where an app's window is on the open desktop,** and tells you when it is not where
  you asked for it.
- **`adapt dev-options explain-device` shows the Developer options that apply to your phone,** each stored value, and
  how it can be changed. Personal values are hidden. The catalog now covers Android 17 and One UI 9.
- **`adapt app memory-trend` shows whether an app's memory keeps growing,** also while a flow runs again and again.
- **`adapt app native-check` checks whether your app's native libraries are ready for phones with 16 KB memory pages.**
- **`adapt rapid run` runs a flow with and without one setting,** shows what differed, and puts the setting back, also
  when the flow fails or you press Ctrl+C.
- **`adapt app trace-flow` shows which step of a flow is slow:** late frames, whose fault Android says they were, and
  what your app's main thread was doing.
- **`adapt flow matrix` runs a flow at several font sizes, screen widths, animation speeds or themes,** shows where it
  stops working, and puts your setting back.
- **`adapt app network-trial` runs a flow at normal speed and again on a slow connection,** measures that the
  connection really was slow, and removes the limit.
- **`adapt app resilience` checks whether half-finished work survives** leaving your app, and Android closing it in
  the background.
- **`adapt app compat` shows which Android behavior changes reach your app at its next target version,** and tries
  one of them on a test build.

### Changed

- **The mouse works like a desktop mouse in `adapt desktop start`.** Right-click opens menus, and the back button
  goes back instead of showing recent apps.

### Fixed

- **ADAPT reads the version of preinstalled apps that were updated,** such as Chrome, instead of calling it unknown.
- **ADAPT says when a flow stopped because the phone was locked** or its screen was off.
- **ADAPT recognises debug builds** on Android versions that list an app's flags twice.
- **`adapt upgrade` no longer breaks when another program uses ADAPT at the same moment.** It waits for short
  commands to finish and keeps new ones from starting halfway through.
- **`adapt pair` no longer reports a failure after the phone has paired.**

## 0.5.2

### Added

- **A living sky while the wireless DeX receiver waits.** The planets of our solar system drift by and shooting
  stars cross the sky, both reflected in the water below.
- **Sound has its own switch in the receiver's settings.**

### Changed

- **The receiver has a new settings menu.** Everything is in one place: how the connection is doing, picture
  quality, sound, scrolling, the window and which phones may connect.

### Fixed

- **The last picture no longer stays on the screen after your phone disconnects.** The waiting screen returns.
- **A mouse button held down when the connection ends no longer stays pressed** in the next session.

### Security

- **Saving a setting can no longer loosen who may connect.** If the saved settings changed or were damaged in the
  meantime, the stricter choice wins.

Rebuild the receiver to get these changes.

## 0.5.1

### Fixed

- **Wireless DeX sound survives a lost picture packet.** The receiver used to drop the sound it was putting
  together whenever any packet went missing.
- **The picture recovers reliably when two losses come close together,** and a phone that turns down a request
  for a fresh picture no longer ends the session.
- **`adapt dex receiver-status` says when the receiver has stopped working,** for example after Wi-Fi was turned
  off, instead of "starting". A damaged status file no longer crashes it.
- **`adapt dex receiver-check` notices a missing Rust compiler.**

### Security

- **DeX detection reads only the display's real flags.** A display name that spells them, or an incomplete
  display list, is no longer taken for a DeX desktop.
- **`adapt dex pc-attach` checks the device and its Android user once more** right before the window opens.
- **Text a phone sends when it refuses a request stays out of the receiver's log and status file.**

Rebuild the receiver to get its fixes.

## 0.5.0

### Added

- **`adapt dex receiver-check` tells you whether your computer is ready for wireless Samsung DeX.** It checks
  Windows, Wi-Fi support for wireless displays, the port the receiver needs, a receiver that is already
  running, and Rust or the program you built. It changes nothing.
- **The receiver reports how well a session is going.** `status.json` counts lost packets, picture repairs and
  sound dropouts.

### Changed

- **Wireless Samsung DeX on your computer is now beta.** That covers finding a running DeX desktop, mirroring
  it, and the Windows receiver's picture, mouse and keyboard. Sound, and starting DeX from the computer, are
  still experimental. Rebuild the receiver to get these changes.
- **`adapt dex pc-probe` and `pc-attach` work on One UI 8 and One UI 9** for wireless DeX, and check the display
  again right before the window opens.
- **Fewer picture and sound dropouts.** A lost packet costs one packet instead of a run of them, and sound has
  more room to ride out a weak moment.
- **Errors from the receiver commands say what to do next.**

### Fixed

- **The receiver connects on Windows 11 26H2.** Phones used to time out while connecting.
- **A phone that drops off Wi-Fi ends the session at once** instead of leaving it open until a timeout.
- **A stopped receiver reports `stopped`** in its status, not `connected`.

## 0.4.1

### Changed

- **The wireless DeX receiver for Windows asks before a new phone connects.** Choose Allow on the PC, and
  tick "Don't ask again for this phone" to skip the question next time. No answer within 30 seconds means
  no. To admit any phone as before, turn the question off in the receiver's settings or start it with
  `adapt dex receiver-start --no-ask`. Rebuild the receiver to get this.

### Security

- **The `logcat_tail` tool for AI agents no longer accepts a `tag` that the phone could read as an option.**
  Such a tag could clear the phone's log or write a file on it, even in a `--read-only` session. It now
  returns `invalid_params`, and nothing runs on the phone.
- **`adapt upgrade` checks a release before installing it.** The download must come from GitHub and match
  the release's published SHA-256 checksum. If it does not, your current install stays as it is.
- **`adapt flow` hides typed text in every step.** A password that a step types is now also hidden where another
  step's label, `expect` or tap text repeats it, in `flow check`, previews and results.
- **`adapt app crash` reminds you to review a report before sharing it**, because an app's crash message can
  contain private content.

## 0.4.0

### Added

- **AI agents can act and see the result in one step.** `tap`, `swipe`, `key`, `type`, `ui_tap_text`,
  `app_launch` and `app_open_link` take `observe`, which waits for the screen to settle and returns it
  with the result.
- **AI agents can run several steps in one call.** `run_steps` runs up to 20 steps on one phone, can wait
  for the screen each step should lead to, and stops at the first step that fails, saying which steps were
  done.
- **Tapping by label is more forgiving.** `match` can ignore upper and lower case or find part of a
  label, `scroll_to` scrolls until the label shows, and a label that is not found returns the closest
  ones on the screen. Every element also has a short `ref` that can be tapped directly.
- **`install_apk` installs on up to 8 phones in one call** with `devices`.
- **`tap`, `swipe`, `key` and `type` can use another display**, such as a DeX desktop, with `display`.
- **`adapt flow`** saves a short list of steps in a file, checks it, and replays it on one or more phones.
- **`adapt find`** lists the wireless phones on your network and reconnects the ones you have paired.
- **`adapt app crash`** shows an app's last crash or freeze: the exception, the stack and the first line
  in the app's own code.
- **`adapt app perf`** shows an app's frame times and memory use, and how long it takes to open.
- **`adapt record`** records a phone's screen to an MP4 file.

### Changed

- **ADAPT is faster on Windows.** The safety check before each command takes milliseconds instead of
  up to a few seconds.
- The tool-call log holds the phone model for each call that uses a phone, and names the arguments that
  were wrong. It still holds no argument values.
- The MCP tool interface is version 1.2. Existing calls work as before.
- The Windows receiver uses a newer `serde_json` with security fixes.

### Fixed

- A phone that reconnects under a name ending in "(2)" is recognised, and its newest connection is used.

## 0.3.2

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
