# Check your app against the next Android target version

Android turns some behavior changes on only when an app raises its target version (`targetSdk`).
`adapt app compat` shows which ones are waiting for your app on a connected phone, and can try one of
them on a test build before you raise the target.

## See which changes are waiting

```text
adapt app compat -s SERIAL --package com.example.app
adapt app compat -s SERIAL --package com.example.app --target 38
```

This only reads. Without `--target`, ADAPT compares with the version after your app's own target. It
works for release builds too.

Illustrative output

```text
App: com.example.app, version code 42, test build, targets 36
Turn on when your app targets 37: 2
  135634846 EXAMPLE_STRICT_LINKS, on from target 37
  135634999 EXAMPLE_FREE_RESIZE, on from target 37
Overrides already set for your app: 0
Other changes: 301 already on, 14 for a later target, 93 off for every app, 2 held back by Android, 5 only logged, 0 unknown
To try one, add --change with its number, --flow and --snapshot.
```

An override is a choice someone made for one app: it wins over the target version. ADAPT shows only the
overrides of the app you named, never those of other apps. A change that the phone describes in a way
ADAPT does not know counts as `unknown`.

If the phone has an older Android than the target you compare with, ADAPT also says how many changes
need a newer phone.

## Try one change

```text
adapt flow check save.flow.json
adapt app compat -s SERIAL --package com.example.app --change 135634846 --flow save.flow.json --snapshot change.json
adapt app compat -s SERIAL --package com.example.app --change 135634846 --flow save.flow.json --snapshot change.json --yes
```

Without `--yes`, ADAPT shows the plan and does not contact the phone. With it, ADAPT:

1. checks the app and the change,
2. runs the [flow](flows.md) with your app as it is,
3. saves the original state in the snapshot file,
4. turns on this one change for this one app, reads back that it is on, and runs the flow again,
5. removes the override and reads back that it is gone.

Illustrative output

```text
As it is now: passed, 4 of 4 steps, 3.1 s
Change 135634846 on for your app: failed at step 3 (Save). Override removed again.
Result: failed. The first run passed and the second one did not.
```

You need:

- A debuggable build of your app that you installed yourself. Android refuses this for release builds.
- Android 11 or later.
- A change that is off now and has no override for your app.
- A flow that opens your app. Start it with `app_stop` and `app_launch`, so both runs begin the same way.

Android closes your app each time a change is turned on or off. ADAPT does not count that as a crash,
but work that was not saved in the app is lost. Use a test screen.

If your app is installed for several users of the phone, such as a work profile or private space,
the change applies to it in all of them until it is removed. The report says for how many.

Apps that share a user ID with your app are closed too when the change is turned on or off.

| Result | Meaning | Exit code |
|---|---|---|
| `observed` | The list was read. | 0 |
| `preview` | You did not pass `--yes`, so nothing was run. | 0 |
| `passed` | Both runs passed, and the change was on before and after the second run. | 0 |
| `failed` | The flow passed without the change and did not pass with it. | 1 |
| `blocked` | The first run did not pass, or Android refused the change. | 1 |
| `restore_conflict`, `not_restored` | The override is not confirmed as removed. The report shows the recovery command. | 1 |
| `inconclusive` | ADAPT could not confirm that the change was the only difference. | 2 |
| `refused` | The app, the change or an option cannot be used. Nothing was changed. | 2 |
| `cancelled` | You pressed Ctrl+C. The override is removed first. | 130 |

## If the run was cut off

The snapshot file is written before the change is turned on. Connect the same phone and run:

```text
adapt dev-options restore -s SERIAL --snapshot change.json --accept-uncertain
```

ADAPT refuses another phone, another Android build and another user. It removes only the override of
this change for this app, and leaves an override that someone else has changed alone.

If you uninstalled the app, run the command anyway: Android 12 and later keep the override and would
use it again after the next installation. If a release build replaced your test build, Android may
refuse to remove the override. Install a debuggable build again and repeat the command.

## What a result does not prove

- One change alone is not the same as raising the target version. Some changes only work together, and
  some are checked only when an app is built or installed.
- Android reports that the change is on. That does not prove that your app reached the changed code.
- Android documents more behavior changes than this list has. Read the behavior changes page of the
  Android version too.
- Each run is done once. Chance, or something left over from the first run, can also explain a difference.

Android describes the list and its rules in
[Compatibility framework tools](https://developer.android.com/guide/app-compatibility/test-debug).
