# ADAPT Unicode paste and key combinations

`AdaptType.java` is the source for the shell helper ADAPT runs with `app_process`. The repository's
MIT license covers it. `adapt-type.jar` contains DEX bytecode, and `build.json` records the source
and jar hashes that ADAPT checks before using it.

Build with a local JDK and Android SDK.

```text
python scripts/build_type.py --sdk PATH_TO_ANDROID_SDK
```

`keys DISPLAY CODE...` presses the left modifiers and a key in order, then releases them in reverse.
`paste DISPLAY` reads up to 2,000 Unicode code points and 8,192 bytes of single-line UTF-8 from stdin.
It puts the text in a sensitive clipboard entry, sends the paste key to the focused view, and waits
400 ms before restoring the prior clip. Clipboard entries with URIs or intents cause
`clipboard_busy`. A new clip copied during the paste stays in place. Android handles clipboard reads
and writes as separate calls, so a copy made between the final check and the write can still race
with restoration.

Each run prints one `ADAPT_TYPE` result line. The worker handles cleanup after the ADB connection
drops. The watchdog attempts clipboard restoration and key release if a call stalls. A result
ending in `clipboard_not_restored` means restoration could not be confirmed. Clipboard contents
travel through stdin and Android's clipboard service.
