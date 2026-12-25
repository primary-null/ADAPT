# Crashes, performance and recordings

Three commands collect evidence about an app on a phone.

```text
adapt app crash -s SERIAL --package com.example.app
adapt app perf -s SERIAL --package com.example.app
adapt app perf -s SERIAL --package com.example.app --cold-start
adapt record -s SERIAL --output clip.mp4 --duration 15
```

Add `--json` to any of them for one machine-readable report.

## `adapt app crash`

Reports the app's most recent crash or freeze: when it happened, the exception or
signal, the message, up to 30 stack frames, and the first frame that belongs to
your app. It combines Android's exit records (Android 11 and newer) with the
phone's crash log, and it changes nothing on the phone.

`kind` is one of:

| Value | Meaning |
| --- | --- |
| `java_crash` | An uncaught Java or Kotlin exception |
| `native_crash` | A crash in native code, with its signal |
| `anr` | The app stopped responding |
| `none_found` | Both sources were read and hold no crash for this app |
| `unknown` | A source could not be read, so a crash cannot be ruled out |

`--since "MM-DD HH:MM:SS.mmm"` ignores anything earlier, in the phone's own time.
The MCP tool `log_mark` returns a value in this form. `--lines` sets how much of
the crash log is read (500 lines by default, at most 2,000).

Phones clear old crash records, so `none_found` covers only what the phone still
holds.

## `adapt app perf`

Shows how many frames the app drew, how many were slow, the frame times at the
50th, 90th, 95th and 99th percentile, and how much memory the app uses. The app
must be running. A value the phone does not report is `null` with a reason, never
zero.

Frame counts add up from the moment the app's process starts. To measure one
action:

1. `adapt app perf -s SERIAL --package com.example.app --reset-frames`
2. Do the action on the phone.
3. `adapt app perf -s SERIAL --package com.example.app`

`--cold-start` closes the app, opens it again and reports how long Android took to
start it. `--activity .MainActivity` chooses the screen to open. App data is kept.

`--reset-frames` and `--cold-start` act on the phone, so they need `-s`.

## `adapt record`

Records the screen to a new MP4 file on your computer. `--duration` is 1 to 60
seconds (10 by default) and `--bit-rate` is in bits per second (4,000,000 by
default). ADAPT checks that the result is an MP4 file, deletes the temporary copy
from the phone, and never overwrites a file.

The recording shows everything on the screen, including notifications and typed
text. Check it before you share it.
