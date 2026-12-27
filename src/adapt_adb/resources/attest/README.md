# ADAPT hardware lock check

`AdaptAttest.java` is the auditable source for the small `app_process` helper behind
`adapt detect attest`. It is covered by the repository's MIT license. `adapt-attest.jar` is its
locally compiled DEX archive, not an APK. `build.json` binds the source and jar SHA-256 values; ADAPT
refuses an inconsistent bundle.

Build on a development host with a local JDK and Android SDK (no Gradle):

```text
python scripts/build_attest.py --sdk PATH_TO_ANDROID_SDK
```

## What it does on the phone

ADAPT copies the jar to `/data/local/tmp` once per version, checks the copy, and runs it as the shell
user. The helper asks Android's key store for one temporary signing key, prints the certificates that
the phone's secure hardware issued for it, and deletes the key. It ends by itself after 30 seconds.

It asks for no serial number, IMEI or other device identifier, reads no app data and changes no
settings. ADAPT checks the certificates on your computer and does not keep them.
