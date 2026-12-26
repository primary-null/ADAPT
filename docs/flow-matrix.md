# Try a flow at several display settings

`adapt flow matrix` runs one [flow](flows.md) at your phone's own value of a display
setting and at a few other values. It shows at which values the flow stops working, and
puts your own value back.

```text
adapt flow check form.flow.json
adapt flow matrix form.flow.json -s SERIAL --package com.example.app --axis font-size --snapshot run.json
adapt flow matrix form.flow.json -s SERIAL --package com.example.app --axis font-size --snapshot run.json --yes
adapt flow matrix form.flow.json -s SERIAL --package com.example.app --axis width --values 360,600 --snapshot run2.json --yes --json
```

Without `--yes` it only shows what it would do and does not contact the phone. Use a test
screen: a flow's taps and typing are real, and restoring the setting does not undo them.

```text
original 1.15: passed
font-size 0.85: passed
font-size 1.0: passed
font-size 1.3: passed
font-size 2.0: failed at step 4 (Submit), 1 control outside the safe area (Submit)
original 1.15 restored
```

## Settings and values

| `--axis` | What changes | Values without `--values` | Allowed |
|---|---|---|---|
| `font-size` | The system font size | 0.85, 1.0, 1.3, 2.0 | 0.85 to 2.0 |
| `animator` | The animator duration scale only. The window and transition scales stay as they are. | 0, 1, 2 | 0 to 10 |
| `dark-mode` | The light or dark theme | no, yes | yes or no |
| `width` | The display density, so that the screen becomes that many dp wide when the phone is upright. The size of the screen in pixels never changes. | 360, 411, 600 | whole numbers from 320 to 840 |

One command changes one setting, with at most six values. A value equal to your own is not
run again. Android 13 and older offer font sizes up to 1.3 in Settings, so 2.0 goes further
there than a person can.

`dark-mode` needs a phone that is set to light or dark. It refuses a theme that follows the
time of day or a schedule, and any answer it does not recognise.

A density is a whole number, so the screen can be a few dp wider than you asked,
never narrower.

The flow must name the same app in its `package` field and must not need variables. Start
it with `app_stop` and `app_launch`, so every run begins on the same screen. Prefer
`ui_tap_text` to `tap`: a fixed point can miss when the layout moves. Each run may take up
to 120 seconds, plus a few seconds to read the screen.

## What happens

1. ADAPT checks the phone, its Android build and current user, the app and its version, the
   flow, the values and the snapshot path. It stops if another ADAPT command or AI session is
   using the phone, or if an earlier ADAPT change is still waiting to be restored.
2. The flow runs once at your own value. If it does not pass, nothing is changed.
3. Your own value, including "not set", is saved to the snapshot file.
4. For each other value, ADAPT writes it, reads it back and runs the flow. A value at which
   the flow fails does not stop the others.
5. Your own value is put back once, at the end, and read again.

ADAPT stops early and restores when you press Ctrl+C, when the phone does not answer, when
the phone or your app changed, or when something else changed the setting.

## What is read from the screen

Where each run ended, at the failing step or the last one, ADAPT reads the screen's
description once and reports:

- controls of your app that reach outside the safe area: under the status bar, the navigation
  bar or the camera cutout, or past the edge of the window;
- clickable controls without a size.

A control that covers more than half the window counts as a background and is left out.
Text typed into a field is never shown.

These findings do not change the result, which comes from the flow. Compare them with the
line of your own value. Not checked: cut-off text, controls that Android leaves out because
they are off the screen, controls in scrolling lists or under the keyboard, and colours.
`controls not checked` means that the screen could not be read, for example because an
animation never stopped or another app was in front.

## Results

| Result | Meaning | Exit code |
|---|---|---|
| `preview` | You did not pass `--yes`, so nothing was run. | 0 |
| `passed` | The flow passed at every value, and your own value is back. | 0 |
| `failed` | The flow failed, or your app crashed, at one or more values. Your own value is back. | 1 |
| `blocked` | The first run did not pass, or a value could not be set. | 1 |
| `restore_conflict` | Something else changed the setting, so ADAPT left that value alone. | 1 |
| `not_restored` | ADAPT could not confirm your own value on the phone. | 1 |
| `unchanged` | The phone already had every value you gave. The flow was not run. | 2 |
| `inconclusive` | No run failed, but a check is missing or some values were not run. | 2 |
| `refused` | A check failed before the first run. | 2 |
| `cancelled` | You pressed Ctrl+C. The report says whether the setting had to be put back. | 130 |

Each value is run once. A different result can also be chance or something left over from an
earlier run, so run a failing value again before you look for a cause.

## Put the phone back after an interruption

After `restore_conflict` and `not_restored` the report shows the exact command, and the
snapshot file is kept. The same command works when the test was cut off, for example because
you closed the terminal window:

```text
adapt dev-options restore -s SERIAL --snapshot run.json --accept-uncertain
```

It restores the setting only when the phone still holds a value that ADAPT wrote. After a
conflict, set the value by hand in the phone's Settings.

This command is offline-tested only; it has not been run on a device yet.
