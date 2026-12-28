# ADAPT touch helper

`AdaptTouch.java` is the auditable source for the small `app_process` helper behind the `pinch` tool,
two-finger swipes and double taps. Android's own `input` command moves only one finger, and two
separate taps can arrive too far apart to count as a double tap. It is covered by the
repository's MIT license. `adapt-touch.jar` is its locally compiled DEX archive, not an APK.
`build.json` binds the source and jar SHA-256 values; ADAPT refuses an inconsistent bundle and
downloads nothing at run time.

Build on a development host with a local JDK and Android SDK (no Gradle):

```text
python scripts/build_touch.py --sdk PATH_TO_ANDROID_SDK
```

## What it does on the phone

ADAPT copies the jar to `/data/local/tmp` once per version, checks the copy, and runs it as the shell
user. The helper puts two fingers down, moves each along a straight line and lifts them. The gesture
lasts at most 5 seconds and must stay on the screen. For a double tap it presses one point twice,
100 ms apart.

- It always ends with the last finger up, or with a cancel when anything goes wrong.
- Once started, it does not depend on the connection to your computer.
- A watchdog cancels the gesture and ends the process if Android stops answering.

It sends no keys or text, reads no screen, writes no files and changes no settings. Read-only MCP
sessions never use it.
