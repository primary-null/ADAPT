# Check that half-finished work survives

`adapt app resilience` checks whether something half-finished in your app, such as a draft, is still
there after a person leaves the app and comes back. A [flow](flows.md) opens the screen and types the
text. ADAPT then presses HOME, returns to your app and looks for the text again.

```text
adapt flow check draft.flow.json
adapt app resilience -s SERIAL --package com.example.app --flow draft.flow.json --expect-text "Dear diary"
adapt app resilience -s SERIAL --package com.example.app --flow draft.flow.json --expect-text "Dear diary" --expect-id com.example.app:id/body --yes
```

Without `--yes` it only shows what it would do and does not contact the phone. Use a test screen:
the flow's taps and typing are real, and a lost draft does not come back.

Illustrative output

```text
Home and back: same process, same task. Your text: still there. Passed.
Closed in the background: yes, new process, same task. Your text: missing. Failed.
  Your text was gone.
Result: failed. Leaving and returning was fine. After Android closed the app: Your text was gone.
```

## The two checks

1. **Home and back.** The flow runs, ADAPT leaves your app with HOME, waits until it is no longer in
   front, and returns to it.
2. **Closed in the background.** The flow runs again and ADAPT leaves your app with HOME. When Android
   has stopped the screen and saved its state, ADAPT asks Android to end your app's background process,
   as Android does by itself when it needs memory. ADAPT confirms that the process is gone, and then
   returns to your app.

The second check runs only when the first one passes. ADAPT changes no setting and never clears data. It
only ends the app you named, only while that app is in the background, and never with a force stop.

ADAPT returns to the task that was left by starting it the way it was started before. If the flow
opened your app through a link, ADAPT uses your app's icon instead. An app can have several tasks, so
ADAPT compares the task and the screen with the ones that were left.

## The flow and the text

- The flow must name the same app in its `package` field and must not need variables.
- Start it with `app_stop` and `app_launch`, so both runs begin with one task on the same screen.
- End it on the half-finished screen, with your app in front.
- `--expect-text` must be the whole text of one element, on one line. Capital letters count.
- With `--expect-id`, that element must also have this resource ID. Use it when the same text can stand
  somewhere else, for example in a list of drafts.
- Text that is scrolled out of view, or hidden in a password field, counts as missing.

ADAPT reads the description of the screen that Android gives. Web pages and apps that draw their own
text often leave text out of it. If ADAPT cannot see the text before it leaves your app, the result is
`blocked`, which says nothing about your app.

## What the report says

For each check, the JSON report has:

| Field | Meaning |
|---|---|
| `closed` | Second check only: whether your app's process was confirmed gone |
| `process` | `same`, `new` or `unknown`, from the process ID and its start time |
| `task` | `same`, `new` or `unknown`: whether Android returned to the task that was left |
| `activity_record` | `same`, `new` or `unknown`: Android's own record of the screen |
| `first_screen` | Whether your app started again from its first screen |
| `text` | `present`, `missing` or `unknown` |
| `crash` | A crash or freeze of your app since the check started |

Android keeps the record of a screen while the app's process is gone. After a real return the record is
therefore the `same`. A `new` record means that your app opened the screen from the start.

Some Android versions drop an app's open screens when they close it. The app then starts again in a new
task. ADAPT reports `failed` when the old task and the text are both gone.

If your app's process ends by itself during the first check, the report says so. The second check is
still needed, because it confirms when and how the process ended.

| Result | Meaning | Exit code |
|---|---|---|
| `preview` | You did not pass `--yes`, so nothing was run. | 0 |
| `passed` | The text was there both times, and your app was confirmed left, closed and opened again in the same task. | 0 |
| `failed` | The text was gone, or your app crashed or froze. | 1 |
| `blocked` | The check could not start: the screen was locked, the flow failed, or ADAPT could not see the text. | 1 |
| `inconclusive` | A step could not be confirmed, so the check says nothing yet. The reason is in the report. | 2 |
| `refused` | An option, the app or the phone could not be used. | 2 |
| `cancelled` | You pressed Ctrl+C. There is no setting to put back. | 130 |

"Android kept the app running, so this was not tested" means that Android did not end the process. It
does that for an app that is doing something a person would notice, such as playing music.

## What is not tested

An app only has to bring back what people typed and where they were. Swiping an app away in recents is
something else and is not tested. Turning the phone, low memory and other processes of your app are not
tested either. Each check runs once.
