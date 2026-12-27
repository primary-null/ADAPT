"""Build the auditable on-device UI reader (AdaptUiBridge) using local javac and Android D8 only.

No Gradle and no downloads: javac compiles the single source file against the SDK platform's
android.jar (public APIs only; hidden APIs are reached by reflection at run time), D8 turns the
classes into a DEX jar, and build.json records the source and jar SHA-256 values that ADAPT
checks before it pushes the jar to a phone.
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

PLATFORM = "android-36"
MIN_API = 29


def build(folder, class_name, entry, jar_name):
    """Compile `resources/<folder>/<class_name>.java` into `<jar_name>` and write its receipt."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--build-tools", default="36.0.0")
    parser.add_argument("--platform", default=PLATFORM)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    resource = root / "src/adapt_adb/resources" / folder
    source = resource / f"{class_name}.java"
    d8jar = args.sdk / "build-tools" / args.build_tools / "lib/d8.jar"
    android = args.sdk / "platforms" / args.platform / "android.jar"
    java, javac = shutil.which("java"), shutil.which("javac")
    if not java or not javac or not d8jar.is_file() or not android.is_file():
        raise SystemExit(f"Local Java, SDK platform {args.platform} and build-tools {args.build_tools} D8 are required; "
                         "no downloads performed.")
    with tempfile.TemporaryDirectory(prefix="adapt-helper-build-") as temporary:
        classes = Path(temporary) / "classes"
        classes.mkdir()
        subprocess.run([javac, "--release", "8", "-nowarn", "-encoding", "UTF-8", "-classpath", str(android),
                        "-d", str(classes), str(source)], check=True, timeout=120)
        output = Path(temporary) / jar_name
        subprocess.run([java, "-cp", str(d8jar), "com.android.tools.r8.D8", "--release", "--min-api", str(MIN_API),
                        "--lib", str(android), "--output", str(output),
                        *map(str, sorted(classes.rglob("*.class")))], check=True, timeout=120)
        data = output.read_bytes()
        (resource / output.name).write_bytes(data)
    receipt = {"schema_version": 1, "entry": entry, "min_api": MIN_API,
               "platform": args.platform, "build_tools": args.build_tools,
               "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
               "jar_sha256": hashlib.sha256(data).hexdigest()}
    (resource / "build.json").write_bytes((json.dumps(receipt, indent=2) + "\n").encode("utf-8"))
    print(json.dumps(receipt))


if __name__ == "__main__":
    build("ui_bridge", "AdaptUiBridge", "org.adaptadb.ui.AdaptUiBridge", "adapt-ui-bridge.jar")
