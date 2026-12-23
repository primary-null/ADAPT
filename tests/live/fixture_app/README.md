# ADAPT live-test fixture app

`dev.adapt.fixture`: one activity of plain Android framework views (no AndroidX, no Kotlin,
no Gradle), minSdk 29, targetSdk 35. The live suite in `tests/live/` drives it through ADAPT's
MCP server.

| Resource id | What it does |
|---|---|
| `input` | EditText (no suggestions, single line) |
| `echo` | TextView that mirrors `input` exactly on every change, no trimming |
| `counter_button` | Button "Tap me": increments `counter` ("Count: N") and logs `tap count=N` |
| `clear_button` | Button "Clear": empties `input` |
| `busy_toggle` | Button "Busy: off" / "Busy: on": changes `busy_text` on every frame, so `uiautomator dump` reports "could not get idle state" |
| `busy_text` | The text busy mode rewrites each frame |
| `link_text` | Shows `<word>` from the deep link `adaptfixture://open/<word>` |
| `row_1` .. `row_5` | Labelled rows "Row N: Alpha" .. "Row 5: Echo" |

Log tag `AdaptFixture`: `created`, `tap count=N`, `clear`, `link <word>`, `busy on`/`busy off`,
`row <label>`.

Busy mode uses a Choreographer frame callback rather than an animator, so it still runs when
the phone's animator duration scale is 0.

## Build

```
python scripts/build_fixture_app.py --sdk PATH_TO_ANDROID_SDK
```

Needs a local JDK (java, javac, keytool), SDK build-tools 36.0.0 and platform android-36. It
runs aapt2, javac, D8, zipalign and apksigner; nothing is downloaded. It writes
`adapt-fixture.apk` and `build.json`, the receipt the suite checks before installing
(`apk_sha256`, plus `source_sha256` over the sorted source files listed in the receipt).

Each build is signed with a new throwaway debug key, so a rebuilt APK cannot update an older
installed copy. The suite then uninstalls `dev.adapt.fixture` (and only that package) and
installs again.
