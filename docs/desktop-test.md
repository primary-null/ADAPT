# Test your app in resizable windows

`adapt desktop test` opens a temporary desktop in a window on your computer. It opens your app on the left,
on the right, in the center and across the full work area. It then resizes the last window while the app is running.

```text
adapt desktop test -s SERIAL --package com.example.app --output desktop-pictures
adapt desktop test -s SERIAL --package com.example.app --output desktop-pictures --yes
```

The first command previews the test without contacting the phone. **Save your work before adding `--yes`.**
ADAPT closes and reopens the app at each size. Unsaved work in the app will be lost.

Use an unlocked phone that supports [desktop windows](desktop-testing.md), with your app installed.
Close any other scrcpy desktop on that phone first. Choose an output folder that does not exist yet.
Pictures need Pillow, included in `adapt-adb[mcp]`.

To try just two sizes and run a [flow](flows.md) in each window, use

```text
adapt desktop test -s SERIAL --package com.example.app --sizes left,full --flow edit.flow.json --output edit-pictures --yes
```

The flow must name the same app and use no variables. Use `ui_tap_text` to select controls by label.
The steps really happen each time. Changes they make, such as saving a draft, can remain after the test.

To see what changed since an earlier test, use [`adapt compare`](compare.md) with the two output folders.

Open `overview.png` to compare the windows. The folder also holds each picture, a second picture after each
flow, the resize picture and `report.json`. Pictures may contain private information. Add `--json` to print the report.

| Result | Meaning | Exit code |
|---|---|---|
| `preview`, `passed` | You previewed the test or all checks passed. Android may have chosen a different window size. | 0 |
| `check_by_eye` | Compare the pictures. A window looked blank, stayed the same size or kept fewer than half its labels. | 0 |
| `failed` | A flow failed, the app crashed or froze, or it lost its process or top activity during the resize. | 1 |
| `refused`, `incomplete` | A requirement was missing or ADAPT could not confirm a result. | 2 |
| `cancelled` | You pressed Ctrl+C. | 130 |

ADAPT stops the app and closes its desktop even when you cancel. If it cannot confirm cleanup, follow the
instructions in the report's `cleanup` section.
