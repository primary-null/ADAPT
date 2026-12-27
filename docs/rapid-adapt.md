# Rapid ADAPT option

Rapid ADAPT is an option inside the ADAPT application, reached with `adapt rapid`.
It uses the same package, launcher, tools and recovery system as the rest of ADAPT.

It has two commands. `adapt rapid plan` prints the steps of a test loop for you to run.
`adapt rapid run` runs one flow with and without a setting, and puts the setting back.

## Plan a test loop

The plan groups the short development test loop: **check → prepare → reproduce
→ capture → restore**. It is a curated command plan, not an automatic batch runner.
It contacts no device, creates no files and executes no planned commands.

```text
adapt rapid plan -s SERIAL --package com.example.app
adapt rapid plan -s SERIAL --package com.example.app --session-dir NEW_SESSION --json
adapt rapid plan -s SERIAL --package com.example.app --fast-ui
```

The plan includes device capability/settings observations, an optional installed
app check, recoverable USB-powered stay-awake, one deliberate test journey,
focused logs, and explicit restoration commands. Fast UI is opt-in: disabling
animations can hide bugs and changes what performance measurements mean.
Without a package, the capture step selects window component logs instead of
guessing an app identity.

Execute only the chosen steps. Use new snapshot paths; apply refuses to overwrite
existing snapshots. Restore only profiles that were actually applied, including
after a later step fails. This plan does not supervise failures or automatically
roll back a whole workflow. Each individual profile retains its own guarded
recovery record.

Samsung/vendor verbose logging, full bug reports, debugger selection, desktop
activation and tool installation stay in deeper diagnostics. They are not
automatically enabled by Rapid ADAPT or Give Me Everything.

## Compare a flow with and without a setting

```text
adapt flow check draft.flow.json
adapt rapid run -s SERIAL --package com.example.app --flow draft.flow.json --trial touches --snapshot run.json --yes
adapt rapid run -s SERIAL --package com.example.app --flow draft.flow.json --trial animations-off --snapshot run2.json --yes --json
```

The command runs your [flow](flows.md), changes one thing, runs the same flow again
and puts the original value back. Without `--yes` it only shows
what it would do and does not contact the phone. Use a test screen: a flow's taps and typing are real, and restoring the setting does not undo them.

| Trial | What changes |
|---|---|
| `touches` | Show touches is turned on. |
| `animations-off` | The window, transition and animator scales are set to 0. Each one gets its own original back. |

The flow must name the same app in its `package` field and must not need variables.
Start it with `app_stop` and `app_launch`, so both runs begin on the same screen.
Each run may take up to 120 seconds.

**Before anything changes**, ADAPT checks the phone, its Android build and current user,
the installed app and its version, the flow file and the snapshot path. It stops if the
snapshot file exists or its folder cannot be written, if another ADAPT command or AI
session is using the phone, or if an earlier ADAPT change is still waiting to be restored.
That includes a `stay-awake` profile: restore it first. ADAPT finds the snapshots of its
AI tools and those in the same folder as `--snapshot`, not ones you saved elsewhere.

**The original value**, including "not set", is saved to the snapshot file before the
first write. It is put back and read again when the flow passes, fails or runs out of
time, and when you press Ctrl+C. Ctrl+C waits while a setting is being written or restored.

| Result | Meaning | Exit code |
|---|---|---|
| `preview` | You did not pass `--yes`, so nothing was run. | 0 |
| `passed` | Both runs passed, no new crash of your app was found, and the original is back. | 0 |
| `failed` | The second run failed or your app crashed in it. The original is back. | 1 |
| `blocked` | The first run did not pass, or the change could not be made. There was no comparison. | 1 |
| `restore_conflict` | Something else changed the setting, so ADAPT left that value alone. | 1 |
| `not_restored` | ADAPT could not confirm the original value on the phone. | 1 |
| `unchanged` | The phone already had the trial value. The flow was not run. | 2 |
| `inconclusive` | Both runs passed, but a check is missing, such as the crash records. | 2 |
| `refused` | A check failed before the first run. | 2 |
| `cancelled` | You pressed Ctrl+C. The report says whether a setting had to be put back. | 130 |

After `restore_conflict` and `not_restored` the report shows the exact recovery command,
and the snapshot file is kept. If the phone disconnected, connect the same phone and run it.
ADAPT does not wait for the phone and does not try another one. The same command works when
the test was cut off, for example because you closed the terminal window:

```text
adapt dev-options restore -s SERIAL --snapshot run.json --accept-uncertain
```

After a conflict, set the listed value by hand to its original or to the trial value first.

One run of each shows only whether the results differed. It does not prove that the
setting caused it. Run the trial again to see whether the difference repeats.
This command is offline-tested only; it has not been run on a device yet.

## Stay awake for USB testing

```text
adapt dev-options inspect -s SERIAL --json
adapt dev-options apply --profile stay-awake -s SERIAL --snapshot awake.json
adapt dev-options restore -s SERIAL --snapshot awake.json
```

The profile reads `Settings.Global.stay_on_while_plugged_in`, adds the USB power
bit (`2`), and preserves existing AC/wireless/dock charging bits. A setting already
including USB is left unchanged. Unknown/non-integer bitmasks are refused. As
with other profiles, a device/build/user-bound snapshot precedes writes, readback
is checked, absent originals are restored by deletion, and external changes
cause a restoration conflict instead of being overwritten.

This requests staying awake **while USB-powered**, not an indefinite battery
wake lock. It does not unlock a phone or bypass enterprise/device lock policies.
Readback establishes the requested value, not that the screen will effectively
remain awake. Restore after testing; there is no timed automatic restore.

Android documents charging-dependent Stay awake; its Settings implementation
also accounts for administrator lock restrictions. ADAPT does not modify those
restrictions. Sources: [Developer options](https://developer.android.com/studio/debug/dev-options),
[AOSP StayAwakePreferenceController](https://android.googlesource.com/platform/packages/apps/Settings/+/refs/heads/main/src/com/android/settings/development/StayAwakePreferenceController.java).

## More profiles for the test loop

Ten more recoverable profiles cover the common test goals. Each uses the same
guarded snapshot, readback and restore as stay-awake, and each one you apply is a
step you run yourself: `adapt rapid plan` prints commands and executes none.

```text
adapt dev-options profiles -s SERIAL
adapt dev-options apply --profile layout-debug -s SERIAL --snapshot layout.json
adapt dev-options apply --profile lifecycle-stress -s SERIAL --snapshot lifecycle.json
adapt dev-options apply --profile debugger-attach -s SERIAL --snapshot debug.json --package com.example.app
adapt dev-options restore -s SERIAL --snapshot layout.json
```

- `layout-debug` (layout bounds, view attribute inspection), `lifecycle-stress`
  (Don't keep activities, background ANRs, crash dialog; killing the app and
  rotating stay your steps), `performance-capture` (`--package`; compiles the app
  with speed-profile and keeps the screen on while USB-powered; leave animations
  at 1, so do not combine it with `fast-ui`), `battery-doze` (unplugged battery
  state and forced Doze; USB only), `rtl-large-font`, `accessibility-display`,
  `input-visualization` (key presses on Android 15 and later),
  `network-degraded` (download rate limit; USB only), `background-restricted` and
  `debugger-attach` (`--package`).
- `profiles` says which of them fit the phone (Android version, maker layer, USB
  or wireless transport, package) and why not. Network-cutting profiles are refused
  over wireless adb.
- Property changes take effect when the app restarts. A stored value is not proof
  of effect: the apply result names the profiles that need an effect check (a
  screenshot after an app restart, or a lifecycle log line).
- Restore is approximate for `performance-capture` (`compile --reset`),
  `battery-doze` (Doze) and `background-restricted` (app op); the result says so.
- On Samsung phones with One UI 6 or later, Auto Blocker can block commands over
  USB; a failed write points to Settings > Security and privacy > Auto Blocker.
  `adapt dev-options pixel-16kb-check` reads the page size. All of this is
  offline-tested only; no profile has been run on a device yet. See
  [Developer Options](dev-options.md).

## Deeper logging diagnostics

```text
adapt logs guide --topic samsung
adapt logs guide --topic all --json
adapt logs diagnostic -s SERIAL --topic window --minutes 2 --output window.json
adapt logs diagnostic -s SERIAL --topic dex --minutes 2 --output dex.json
adapt logs diagnostic -s SERIAL --topic print --minutes 2 --output print.json
```

Samsung verbose debug logging is treated as the exact label reported by the
owner, with an **unverified firmware-specific automation mapping**. Record model,
Android/One UI and original switch state, enable it manually for a short
reproduction if needed, then restore that original state. It is not equated with
Select debug app, AOSP verbose vendor logging, or Samsung SysDump debug level.
No arbitrary Settings key, property, Binder call or service menu is used.

AOSP's verbose vendor logging controller talks to the dumpstate HAL; it is not
a universal `settings put` switch. Samsung separately documents support-oriented
SysDump workflows, some of which change debug level and restart a device. Those
instructions do not establish how the owner's exact verbose switch works, and
ADAPT does not execute them. Sources:
[AOSP vendor controller](https://android.googlesource.com/platform/packages/apps/Settings/+/refs/heads/main/src/com/android/settings/development/EnableVerboseVendorLoggingPreferenceController.java),
[Samsung support log workflows](https://docs.samsungknox.com/admin/knox-manage/original-console/monitor/collect-bug-reports/).

Window logs help investigate focus, resizing, lifecycle and multi-display issues.
Print logs concern print framework/spooler/service problems. Binary window traces
are separate from text logcat, and their formats/permissions vary by OS. Enabling
one does not guarantee text output. See [Winscope capture](https://source.android.com/docs/core/graphics/winscope/capture/adb).

The diagnostic command reads existing main/system/crash buffers for fixed topic
tags over the last 1–10 minutes, using the **device's clock**, and returns at most
500 lines/128 KiB. It uses a time cursor rather than a global last-N cursor,
which can miss a quieter subsystem on a noisy phone. Reading is file-backed with
a monitored 2 MiB input budget and 10-second deadline; overflow/failure discards
the capture without widening the query. Device/build/user identity is checked
before and after. No buffers are cleared and no producer verbosity is enabled.
OEM tags can differ; empty output is inconclusive. Sources:
[Logcat](https://developer.android.com/tools/logcat),
[AOSP time cursor/filter syntax](https://android.googlesource.com/platform/system/core.git/+/979f3d0116ee62b1461c94899ad7d82d2c00cd3e/logcat/logcat.cpp).

System component logs can include multiple apps/users, identifiers, document
titles or secrets. They are not automatically redacted. Export is optional,
user-scoped, hashed and refuses overwriting existing paths. Review locally before
sharing or sending logs to an AI service. For one installed app, retain the
existing `adapt logs capture --package ...` UID filter. `--level V` reads verbose
records already produced; it cannot enable missing producer logs.

The read-only MCP tools `logging_guide(topic?)` and
`diagnostic_logs(device, topic, minutes?, lines?, level?)` expose these functions.
Exact device restrictions apply to diagnostic capture. No logging-switch or
stay-awake mutations were added to MCP.
