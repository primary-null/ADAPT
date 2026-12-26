# Test your app on a slow connection

`adapt app network-trial` runs a [flow](flows.md) at normal speed, limits the phone's downloads to 16 kB/s,
runs the flow again and removes the limit. It also measures a download each time, because a saved
setting does not prove that Android enforces it.

```text
adapt app network-trial -s SERIAL --package com.example.app --flow load.flow.json --measure-url http://files.example.com/test.bin --snapshot net.json
adapt app network-trial -s SERIAL --package com.example.app --flow load.flow.json --measure-url http://files.example.com/test.bin --snapshot net.json --yes
```

The first command only shows the plan. The second one runs it.

You need:

- A phone on a USB cable, with Android 13 or later. Wireless debugging is refused, because the limit would slow it too.
- A flow that loads something, starts with `app_stop` and waits for the result with `expect`. Allow enough time for a slow load.
- An `http://` address of a file of at least 400 kB that the phone can open without signing in. A file on your own
  computer or server works. `https://` addresses and redirects are not supported.

Illustrative output

```text
First run: passed, 2 of 2 steps, 1.4 s
Second run, downloads limited to 16 kB/s: passed, 2 of 2 steps, 6.2 s
Different: time 1.4 s -> 6.2 s
Measured download: before 8,752 kB/s, limited 12.2 kB/s, after 7,174 kB/s
Restore: 1 of 1 back to the original
Result: passed. The flow also passed on a connection that was measurably slow.
```

| Result | Meaning | Exit code |
|---|---|---|
| `preview` | You did not pass `--yes`, so nothing was run. | 0 |
| `passed` | Both runs passed, the limit was measured, and normal speed is back. | 0 |
| `failed` | The flow passed at normal speed and failed in the second run. The report says whether the limit was measured. | 1 |
| `blocked` | The first measurement or run did not pass, so nothing was changed. | 1 |
| `restore_conflict`, `not_restored` | The original value is not confirmed. The report shows the recovery command. | 1 |
| `inconclusive` | Both runs passed, but the slow speed or the return to normal was not proven. | 2 |
| `unchanged`, `refused` | The phone already had this limit, or a check failed before the first run. | 2 |
| `cancelled` | You pressed Ctrl+C. The original value is put back first. | 130 |

Good to know:

- The limit slows every app on the phone during the second run. Uploads are not limited.
- Measuring downloads up to about 5 MB over the phone's current connection, which can be mobile data.
- The speed is measured beside your app, not inside it. An app can be faster when it uses saved data.
- Recovery works as in [Rapid ADAPT](rapid-adapt.md): the original value is kept in the snapshot file.
