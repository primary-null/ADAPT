# Trace one app journey

Use `adapt app trace-flow` to measure frames and main-thread scheduling during a disposable test flow. Put your app in the foreground or begin the flow by launching it. Keep the selected phone awake and unlocked.

```text
adapt app trace-flow -s SERIAL --package com.example.app --flow scroll.json --seconds 10
adapt app trace-flow -s SERIAL --package com.example.app --flow scroll.json --seconds 10 --yes
```

The first command checks the phone, the installed package, the flow, Perfetto, and the active tracing session count. The second command approves one run. The flow must declare your exact package and any app actions must name it. Review its steps with `adapt flow check scroll.json`. Use test content and actions that are safe to repeat.

Choose a duration from 3 to 30 seconds. ADAPT records one capture of at most 32 MiB using Android's frame timeline, scheduling, and view, graphics, input, and activity manager events. An active tracing session blocks the run. ADAPT lets its own capture end at the configured time, then verifies the copy and checks that its temporary file on the phone is gone. Ctrl+C cancels the flow and allows this cleanup to finish.

Trace Processor runs locally. Install the Perfetto executable `trace_processor_shell` and make it available on your PATH. Run `adapt tools info perfetto` for the download information.

## Read the report

Illustrative output for one step

```text
Step 3 (swipe): 42 frames presented, 6 missed (5 by your app, 1 by Android), longest 48 ms.
  Main thread ran 20 ms, waited for a CPU 10 ms, was blocked 60 ms, and waited on disk 31 ms.
This trace cannot prove why a step was slow or how your app performs in other runs.
```

ADAPT matches host step times to the phone's boot clock and checks that clock against snapshots in the trace. It reports the clock uncertainty, including the connection delay and rounding of the phone's clock readout. It uses frames whose starts fall inside the step after allowing for that uncertainty. The longest frame is the longest such Android frame-timeline duration. Misses use Android's explicit drop and deadline evidence. A frame can be attributed to both the app and Android, or to neither. Unknown Android labels are counted separately. A known non-animating record without a presentation adds no presented frame.

Main-thread totals describe scheduler states observed inside that same window. Blocked time includes sleeping and uninterruptible waits. Disk time uses the I/O-wait annotation on uninterruptible waits and is unknown when that annotation is unavailable. A gap in the scheduler track can leave the measured time shorter than the step. A frame drawn after a step finishes can fall outside that step's window.

A step in which your app drew nothing says so and counts as neither smooth nor slow. Steps with no frame data for your app, an off display, unusable frame data, or unusable clock alignment report unknown. Perfetto data-loss indications invalidate the measurements. ADAPT reports zero animation scales as a caveat. Use `--json` for the step intervals, metrics and cleanup status in one report.

## Keep or remove the trace

ADAPT deletes the temporary local trace by default. To retain a copy, pass `--output trace.pftrace` with a new file path. The raw trace can contain other apps' process names and should be treated as private. The report contains only measurements for the exact target process and Android user.

If the phone disconnects and removal cannot be confirmed, the report gives the exact temporary path. Reconnect the same phone and wait until the capture duration has elapsed. Replace the full filename below with the exact path from the report. Use the named file only.

```text
adapt adb -- -s SERIAL shell rm -f /data/misc/perfetto-traces/adapt-flow-EXACT_ID.pftrace
adapt adb -- -s SERIAL shell test ! -e /data/misc/perfetto-traces/adapt-flow-EXACT_ID.pftrace
adapt adb -- -s SERIAL shell test ! -L /data/misc/perfetto-traces/adapt-flow-EXACT_ID.pftrace
```

The last two commands confirm the specified path contains neither a file nor a symbolic link.
