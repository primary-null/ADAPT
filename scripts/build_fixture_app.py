"""Build the live-test fixture APK with local Android SDK tools only: no Gradle, no downloads.

    python scripts/build_fixture_app.py --sdk PATH_TO_ANDROID_SDK

Steps: aapt2 compile/link (resources, manifest, R.java), javac, D8, zipalign, apksigner.
The APK is signed with a throwaway debug key made by keytool in a temporary folder; the key
is never kept. Writes tests/live/fixture_app/adapt-fixture.apk and build.json (receipt).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "tests/live/fixture_app"
APK_NAME = "adapt-fixture.apk"
PACKAGE = "dev.adapt.fixture"
MIN_SDK = 29
TARGET_SDK = 35


def source_files(app: Path = APP) -> list[Path]:
    """The files the APK is built from, in a stable order."""
    files = [app / "AndroidManifest.xml"]
    files += [p for p in (app / "src").rglob("*.java") if p.is_file()]
    files += [p for p in (app / "res").rglob("*") if p.is_file()]
    return sorted(set(files), key=lambda p: p.relative_to(app).as_posix())


def source_sha256(app: Path = APP) -> str:
    """SHA-256 over each source file's relative path and bytes, in sorted path order."""
    digest = hashlib.sha256()
    for path in source_files(app):
        digest.update(path.relative_to(app).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def _run(argv: list[str]) -> None:
    subprocess.run([str(a) for a in argv], check=True, timeout=300)


def _tool(build_tools: Path, name: str) -> Path:
    for candidate in (build_tools / f"{name}.exe", build_tools / name):
        if candidate.is_file():
            return candidate
    raise SystemExit(f"Missing {name} in {build_tools}; no downloads performed.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sdk", type=Path, required=True, help="Android SDK folder")
    parser.add_argument("--build-tools", default="36.0.0")
    parser.add_argument("--platform", default="android-36")
    args = parser.parse_args()

    build_tools = args.sdk / "build-tools" / args.build_tools
    android_jar = args.sdk / "platforms" / args.platform / "android.jar"
    d8_jar = build_tools / "lib/d8.jar"
    apksigner_jar = build_tools / "lib/apksigner.jar"
    aapt2 = _tool(build_tools, "aapt2")
    zipalign = _tool(build_tools, "zipalign")
    java, javac, keytool = shutil.which("java"), shutil.which("javac"), shutil.which("keytool")
    missing = [str(p) for p in (android_jar, d8_jar, apksigner_jar) if not p.is_file()]
    if not (java and javac and keytool) or missing:
        raise SystemExit(f"Need a local JDK (java, javac, keytool) and SDK files {missing or ''}; no downloads performed.")

    with tempfile.TemporaryDirectory(prefix="adapt-fixture-build-") as temporary:
        tmp = Path(temporary)
        compiled = tmp / "compiled.zip"
        _run([aapt2, "compile", "--dir", APP / "res", "-o", compiled])

        gen = tmp / "gen"
        gen.mkdir()
        unsigned = tmp / "unsigned.apk"
        _run([aapt2, "link", "-I", android_jar, "--manifest", APP / "AndroidManifest.xml",
              "--min-sdk-version", MIN_SDK, "--target-sdk-version", TARGET_SDK,
              "--java", gen, "-o", unsigned, compiled])

        classes = tmp / "classes"
        classes.mkdir()
        java_sources = sorted(str(p) for p in [*(APP / "src").rglob("*.java"), *gen.rglob("*.java")])
        _run([javac, "--release", "11", "-classpath", android_jar, "-encoding", "UTF-8",
              "-d", classes, *java_sources])

        dex_dir = tmp / "dex"
        dex_dir.mkdir()
        _run([java, "-cp", d8_jar, "com.android.tools.r8.D8", "--release", "--min-api", MIN_SDK,
              "--lib", android_jar, "--output", dex_dir, *sorted(str(p) for p in classes.rglob("*.class"))])

        with zipfile.ZipFile(unsigned, "a", compression=zipfile.ZIP_DEFLATED) as apk:
            apk.write(dex_dir / "classes.dex", "classes.dex")

        aligned = tmp / "aligned.apk"
        _run([zipalign, "-p", "-f", "4", unsigned, aligned])

        keystore = tmp / "debug.jks"
        _run([keytool, "-genkeypair", "-keystore", keystore, "-storepass", "android", "-keypass", "android",
              "-alias", "fixture", "-keyalg", "RSA", "-keysize", "2048", "-validity", "3650",
              "-dname", "CN=ADAPT live-test fixture (throwaway key)", "-noprompt"])
        signed = tmp / APK_NAME
        _run([java, "-jar", apksigner_jar, "sign", "--ks", keystore, "--ks-pass", "pass:android",
              "--ks-key-alias", "fixture", "--key-pass", "pass:android", "--out", signed, aligned])
        _run([java, "-jar", apksigner_jar, "verify", signed])

        data = signed.read_bytes()
        (APP / APK_NAME).write_bytes(data)

    receipt = {
        "schema_version": 1,
        "package": PACKAGE,
        "min_sdk": MIN_SDK,
        "target_sdk": TARGET_SDK,
        "build_tools": args.build_tools,
        "platform": args.platform,
        "signing": "ephemeral debug key (not kept); uninstall the old copy before installing a rebuild",
        "source_files": [p.relative_to(APP).as_posix() for p in source_files()],
        "source_sha256": source_sha256(),
        "apk": APK_NAME,
        "apk_sha256": hashlib.sha256(data).hexdigest(),
    }
    (APP / "build.json").write_bytes((json.dumps(receipt, indent=2) + "\n").encode("utf-8"))
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
